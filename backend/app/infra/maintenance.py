"""应用级后台维护与统一拉取调度器。

将原本散落在各业务模块中的周期性后台任务与外部 Steam 拉取策略统一汇聚到本模块，
由 30 秒常规维护循环按功能开关联动编排：

1. ``steam_maintenance_loop``：
   - 每日北京时间 04:00 定时拉取：游戏推荐列表、社区奖励目录、服务账号资料
   - 常规 30 分钟保底 + 订单脏标记 30 秒合并节流：服务账号钱包余额、服务账号 Steam 点数
   - 分频同步服务账号好友缓存：有 ``pending`` 好友请求时 30 秒核销，无请求时 30 分钟保底
   - 取消超时的服务账号好友请求，释放好友位
   - 取消超时的未支付游戏订单与社区奖励订单，释放钱包/点数预占
   - 补偿滞留的 ``paid`` / 超时 ``delivering`` 社区奖励订单
   - 清理过期邮箱验证码
2. ``game_order_retry_loop``：
   - 定期扫描已支付但尚未送出的游戏订单，覆盖回调后台任务丢失或进程重启场景
3. ``warmup_cached_snapshots``：
   - 应用启动时非阻塞把 L3 SQLite 已有快照预热进 L1 内存，实现零上游请求热恢复
"""

from __future__ import annotations

import asyncio
from datetime import timedelta, timezone
import json
import logging
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.integrations import alipay as alipay_service
from app.domains.awards import orders as award_orders
from app.integrations.steam import awards as award_service
from app.core import config
from app.domains.account import email_verification
from app.domains.account import features
from app.domains.steam import friend_requests
from app.domains.games import orders as game_orders
from app.domains.payments import lifecycle as payment_lifecycle
from app.integrations.steam import accounts as service_accounts
from app.integrations.steam import friends_cache as service_friends
from app.integrations.steam import store_cache as steam_store_cache
from app.core.config import STEAM_MAINTENANCE_INTERVAL_SECONDS
from app.core.database import SessionLocal
from app.core.domain_types import (
    AwardOrderStatus,
    FeatureKey,
    FriendRequestStatus,
    GameOrderStatus,
)
from app.framework.cache import app_cache
from app.framework.refresh import refresh_coordinator
from app.core.models import AwardOrder, CacheSnapshot, GameOrder, ServiceFriendRequest
from app.core.security import ensure_utc, utc_now
from app.integrations.steam.http import SteamServiceError

logger = logging.getLogger(__name__)

_VALID_REFRESH_TARGETS = frozenset(
    {
        "all",
        "featured",
        "award_catalog",
        "wallet_balance",
        "award_points",
        "provider_profiles",
        "service_friends",
    }
)


def _pending_friend_request_service_ids(db: Session) -> set[str]:
    rows = db.scalars(
        select(ServiceFriendRequest.service_steam_id)
        .where(ServiceFriendRequest.status == FriendRequestStatus.PENDING)
        .distinct()
    ).all()
    return {str(sid) for sid in rows if sid}


def _has_active_game_orders(db: Session) -> bool:
    return (
        db.scalar(
            select(GameOrder.id)
            .where(
                GameOrder.status.in_(
                    (GameOrderStatus.PENDING_PAYMENT, GameOrderStatus.PAID)
                )
            )
            .limit(1)
        )
        is not None
    )


def _has_active_award_orders(db: Session) -> bool:
    return (
        db.scalar(
            select(AwardOrder.id)
            .where(
                AwardOrder.status.in_(
                    (
                        AwardOrderStatus.PENDING_PAYMENT,
                        AwardOrderStatus.PAID,
                        AwardOrderStatus.DELIVERING,
                        AwardOrderStatus.PARTIALLY_DELIVERED,
                        AwardOrderStatus.FAILED,
                    )
                )
            )
            .limit(1)
        )
        is not None
    )


def _refresh_service_friend_caches(db: Session) -> None:
    try:
        accounts = service_accounts.list_accounts()
    except SteamServiceError as exc:
        logger.info("Service friend cache refresh skipped: %s", exc.detail)
        return

    active_pending_ids = _pending_friend_request_service_ids(db)
    for account in accounts:
        try:
            ttl = (
                config.STEAM_SERVICE_FRIEND_ACTIVE_TTL_SECONDS
                if account.steam_id in active_pending_ids
                else config.STEAM_SERVICE_FRIEND_CACHE_TTL_SECONDS
            )
            if not service_friends.cache_needs_refresh(db, account.steam_id, ttl):
                continue
            friends, service_steam_id, _ = service_friends.sync_service_friends(
                db, account.steam_id
            )
            friend_requests.reconcile_accepted(
                db,
                service_steam_id,
                {friend.friend_steam_id for friend in friends},
            )
        except SteamServiceError as exc:
            logger.info(
                "Service friend cache refresh skipped for %s: %s",
                account.steam_id,
                exc.detail,
            )


def _refresh_daily_featured_games(db: Session, *, game_shop_enabled: bool) -> None:
    if not game_shop_enabled:
        return
    try:
        refreshed, reason = steam_store_cache.refresh_featured_games_if_due(db=db)
        if refreshed:
            logger.info("Refreshed daily Steam featured games (reason=%s)", reason)
    except SteamServiceError as exc:
        logger.info("Daily Steam featured games refresh skipped: %s", exc.detail)
    except Exception:  # noqa: BLE001
        logger.exception("Daily Steam featured games refresh failed")


def _refresh_wallet_balances(db: Session, *, active: bool) -> None:
    if not active:
        return
    try:
        accounts = service_accounts.list_accounts()
    except SteamServiceError as exc:
        logger.info("Wallet balance refresh skipped: %s", exc.detail)
        return

    for account in accounts:
        try:
            refreshed, reason = service_accounts.refresh_wallet_balance_if_due(
                account, db=db
            )
            if refreshed:
                logger.info(
                    "Refreshed wallet balance for %s (reason=%s)",
                    account.steam_id,
                    reason,
                )
        except SteamServiceError as exc:
            logger.info(
                "Wallet balance refresh skipped for %s: %s",
                account.steam_id,
                exc.detail,
            )
        except Exception:  # noqa: BLE001
            logger.exception("Wallet balance refresh failed for %s", account.steam_id)


def _refresh_award_catalog_and_points(
    db: Session, *, rewards_enabled: bool, has_active_orders: bool
) -> None:
    if not (rewards_enabled or has_active_orders):
        return
    try:
        accounts = service_accounts.list_accounts()
    except SteamServiceError as exc:
        logger.info("Award catalog/points refresh skipped: %s", exc.detail)
        return

    if rewards_enabled:
        try:
            refreshed, reason = award_service.refresh_awards_catalog_if_due(
                accounts, db=db
            )
            if refreshed:
                logger.info(
                    "Refreshed daily community award catalog (reason=%s)", reason
                )
                app_cache.invalidate(tags=("award_showcase",))
        except SteamServiceError as exc:
            logger.info("Daily award catalog refresh skipped: %s", exc.detail)
        except Exception:  # noqa: BLE001
            logger.exception("Daily award catalog refresh failed")

    points_changed = False
    for account in accounts:
        try:
            refreshed, reason = award_service.refresh_points_if_due(account, db=db)
            if refreshed:
                points_changed = True
                logger.info(
                    "Refreshed Steam points for %s (reason=%s)",
                    account.steam_id,
                    reason,
                )
        except SteamServiceError as exc:
            logger.info(
                "Steam points refresh skipped for %s: %s",
                account.steam_id,
                exc.detail,
            )
        except Exception:  # noqa: BLE001
            logger.exception("Steam points refresh failed for %s", account.steam_id)

    if points_changed:
        app_cache.invalidate(tags=("award_showcase",))


def _refresh_provider_profiles(db: Session, *, active: bool) -> None:
    if not active:
        return
    try:
        refreshed, reason = service_accounts.refresh_provider_profiles_if_due(db=db)
        if refreshed:
            logger.info("Refreshed daily provider profiles (reason=%s)", reason)
    except SteamServiceError as exc:
        logger.info("Daily provider profiles refresh skipped: %s", exc.detail)
    except Exception:  # noqa: BLE001
        logger.exception("Daily provider profiles refresh failed")


def _expire_overdue_friend_requests(db: Session, *, game_shop_enabled: bool) -> None:
    has_pending_friend_request = (
        db.scalar(
            select(ServiceFriendRequest.user_id)
            .where(ServiceFriendRequest.status == FriendRequestStatus.PENDING)
            .limit(1)
        )
        is not None
    )
    if not (game_shop_enabled or has_pending_friend_request):
        return
    try:
        cancelled = friend_requests.expire_pending_requests(db)
        if cancelled:
            logger.info("Cancelled %s expired service friend request(s)", cancelled)
    except SteamServiceError as exc:
        logger.info("Friend request expiry skipped: %s", exc.detail)


def _expire_overdue_game_orders(db: Session, *, game_shop_enabled: bool) -> None:
    if not (game_shop_enabled or game_orders.has_pending_orders(db)):
        return
    try:
        expired_orders = game_orders.expire_pending_orders(db)
        if expired_orders:
            logger.info("Cancelled %s expired game order(s)", expired_orders)
    except Exception:
        logger.exception("Game order expiry failed")
        db.rollback()


def _expire_overdue_award_orders(db: Session) -> None:
    try:
        expired_award_orders = award_orders.expire_pending_orders(db)
        if expired_award_orders:
            logger.info(
                "Cancelled %s expired community award order(s)",
                expired_award_orders,
            )
    except Exception:
        logger.exception("Community award order expiry failed")
        db.rollback()


def _recover_stalled_award_deliveries(db: Session) -> None:
    try:
        recovered_awards = award_orders.recover_pending_deliveries(db)
        if recovered_awards:
            logger.info(
                "Dispatched recovery delivery for %s community award order(s)",
                recovered_awards,
            )
    except Exception:
        logger.exception("Community award delivery recovery failed")
        db.rollback()


def _process_pending_refund_tasks(db: Session) -> None:
    try:
        processed = payment_lifecycle.process_pending_refund_tasks(db)
        if processed:
            logger.info("Completed %s pending Alipay refund retry task(s)", processed)
    except Exception:
        logger.exception("Pending refund task retry failed")
        db.rollback()
    try:
        reconciled = payment_lifecycle.reconcile_recent_cancelled_orders_once(db)
        if reconciled:
            logger.info(
                "Auto-refunded %s late-paid cancelled order(s) during reconciliation",
                reconciled,
            )
    except Exception:
        logger.exception("Cancelled-order late payment reconciliation failed")
        db.rollback()
    _run_daily_alipay_bill_reconciliation(db)


def _run_daily_alipay_bill_reconciliation(db: Session) -> None:
    """每日北京时间整点后自动执行前一日（T+1）支付宝账单下载与本地订单流水交叉核对。"""

    if not config.ALIPAY_BILL_RECONCILE_ENABLED:
        return
    if not alipay_service.is_alipay_enabled():
        return

    beijing_now = utc_now().astimezone(timezone(timedelta(hours=8)))
    if beijing_now.hour < int(config.ALIPAY_BILL_RECONCILE_HOUR):
        return

    bill_date = (beijing_now.date() - timedelta(days=1)).isoformat()
    cache_key = f"alipay:daily_bill_reconciled:{bill_date}"
    if app_cache.get(cache_key) is not None:
        return

    try:
        summary = payment_lifecycle.reconcile_alipay_bill_for_date(db, bill_date)
        ttl = 86400.0 if summary.bill_available else 3600.0
        app_cache.set(cache_key, "done" if summary.bill_available else "pending", ttl=ttl, use_redis=False)
        logger.info(
            "Daily Alipay T+1 bill reconciliation (%s): available=%s records=%s matched=%s discrepancies=%s",
            bill_date,
            summary.bill_available,
            summary.total_bill_records,
            summary.matched_count,
            summary.discrepancy_count,
        )
    except Exception:  # noqa: BLE001
        logger.exception("Daily Alipay T+1 bill reconciliation failed for %s", bill_date)
        db.rollback()
        app_cache.set(cache_key, "retry", ttl=1800.0, use_redis=False)


def _cleanup_email_verification_codes(db: Session) -> None:
    try:
        expired_count, deleted_count = email_verification.cleanup_verification_codes(db)
        if expired_count or deleted_count:
            logger.info(
                "Email verification cleanup: expired=%s deleted=%s",
                expired_count,
                deleted_count,
            )
    except Exception:
        logger.exception("Email verification cleanup failed")
        db.rollback()


_WARMUP_CATEGORY_TAGS: dict[str, tuple[str, ...]] = {
    "steam_featured": ("steam_store", "steam_featured"),
    "service_wallet_balance": ("service_wallet_balance",),
    "award_points": ("award_service", "award_points"),
    "award_catalog": ("award_service", "award_catalog"),
    "provider_profiles": ("provider_profiles",),
}


def warmup_cached_snapshots() -> int:
    """启动时把 SQLite L3 已有快照加载进进程内 L1，零上游请求实现冷启动热恢复。"""

    db = SessionLocal()
    loaded = 0
    try:
        rows = list(
            db.scalars(
                select(CacheSnapshot).where(CacheSnapshot.payload_json.is_not(None))
            ).all()
        )
        now = utc_now()
        for row in rows:
            if not row.payload_json:
                continue
            try:
                payload = json.loads(row.payload_json)
            except (TypeError, ValueError):
                continue
            remaining_ttl = (
                max(1.0, (ensure_utc(row.expires_at) - now).total_seconds())
                if row.expires_at is not None
                else 300.0
            )
            stale_ttl = (
                max(
                    0.0,
                    (ensure_utc(row.stale_until) - now).total_seconds() - remaining_ttl,
                )
                if row.stale_until is not None
                else 86400.0
            )
            tags = _WARMUP_CATEGORY_TAGS.get(row.category, (row.category,))
            app_cache.set(
                row.cache_key,
                payload,
                ttl=remaining_ttl,
                swr_ttl=stale_ttl,
                tags=tags,
                use_redis=False,
            )
            loaded += 1
        if loaded:
            logger.info("Warmed up %s L3 cache snapshot(s) into L1 memory", loaded)
        return loaded
    except Exception:  # noqa: BLE001
        logger.exception("Cache snapshot warmup failed")
        return loaded
    finally:
        db.close()


def trigger_manual_cache_refresh(
    db: Session, target: str = "all"
) -> dict[str, Any]:
    """管理端手动触发缓存刷新（带冷却保护，防止误点高频穿透 Steam）。"""

    normalized = (target or "all").strip().lower()
    if normalized not in _VALID_REFRESH_TARGETS:
        raise ValueError(
            f"Unsupported refresh target: {target!r}. "
            f"Allowed: {', '.join(sorted(_VALID_REFRESH_TARGETS))}"
        )

    cooldown = config.STEAM_MANUAL_REFRESH_COOLDOWN_SECONDS
    if not app_cache.try_acquire_cooldown(
        f"cooldown:admin_refresh:{normalized}", cooldown
    ):
        raise SteamServiceError(
            f"Manual refresh for '{normalized}' is cooling down; try again in a few seconds",
            status_code=429,
            code="refresh_cooldown",
        )

    results: dict[str, Any] = {}
    targets = (
        [
            "featured",
            "award_catalog",
            "wallet_balance",
            "award_points",
            "provider_profiles",
            "service_friends",
        ]
        if normalized == "all"
        else [normalized]
    )

    try:
        accounts = service_accounts.list_accounts()
    except SteamServiceError as exc:
        accounts = []
        if normalized in (
            "award_catalog",
            "wallet_balance",
            "award_points",
            "provider_profiles",
            "service_friends",
        ):
            raise exc

    for item in targets:
        try:
            if item == "featured":
                steam_store_cache.refresh_featured_games_if_due(force=True, db=db)
                results[item] = {"ok": True}
            elif item == "award_catalog":
                award_service.refresh_awards_catalog_if_due(
                    accounts, force=True, db=db
                )
                app_cache.invalidate(tags=("award_showcase",))
                results[item] = {"ok": True}
            elif item == "wallet_balance":
                account_results: dict[str, str] = {}
                for acc in accounts:
                    try:
                        service_accounts.refresh_wallet_balance_if_due(
                            acc, force=True, db=db
                        )
                        account_results[acc.steam_id] = "ok"
                    except SteamServiceError as exc:
                        account_results[acc.steam_id] = exc.detail
                all_ok = all(v == "ok" for v in account_results.values())
                results[item] = {"ok": all_ok, "accounts": account_results}
            elif item == "award_points":
                point_results: dict[str, str] = {}
                for acc in accounts:
                    try:
                        award_service.refresh_points_if_due(acc, force=True, db=db)
                        point_results[acc.steam_id] = "ok"
                    except SteamServiceError as exc:
                        point_results[acc.steam_id] = exc.detail
                app_cache.invalidate(tags=("award_showcase",))
                all_ok = all(v == "ok" for v in point_results.values())
                results[item] = {"ok": all_ok, "accounts": point_results}
            elif item == "provider_profiles":
                service_accounts.refresh_provider_profiles_if_due(force=True, db=db)
                results[item] = {"ok": True}
            elif item == "service_friends":
                friend_results: dict[str, str] = {}
                for acc in accounts:
                    try:
                        friends, sid, _ = service_friends.sync_service_friends(
                            db, acc.steam_id
                        )
                        friend_requests.reconcile_accepted(
                            db, sid, {f.friend_steam_id for f in friends}
                        )
                        friend_results[acc.steam_id] = f"ok ({len(friends)})"
                    except SteamServiceError as exc:
                        friend_results[acc.steam_id] = exc.detail
                all_ok = all(v.startswith("ok ") for v in friend_results.values())
                results[item] = {"ok": all_ok, "accounts": friend_results}
        except SteamServiceError as exc:
            results[item] = {"ok": False, "error": exc.detail}

    return {
        "target": normalized,
        "results": results,
        "overview": refresh_coordinator.status_overview(db=db),
    }


def run_steam_maintenance_once() -> None:
    """执行一轮全站后台维护与统一拉取调度。"""

    db = SessionLocal()
    try:
        game_shop_enabled = features.is_feature_enabled(db, FeatureKey.GAME_SHOP)
        rewards_enabled = features.is_feature_enabled(
            db, FeatureKey.COMMUNITY_REWARDS
        )
        has_active_game = _has_active_game_orders(db)
        has_active_award = _has_active_award_orders(db)

        # 1. 每日定时拉取 + 30m/30s 脏刷新调度（严格受功能开关与活跃订单约束）。
        _refresh_daily_featured_games(db, game_shop_enabled=game_shop_enabled)
        _refresh_wallet_balances(db, active=game_shop_enabled or has_active_game)
        _refresh_award_catalog_and_points(
            db,
            rewards_enabled=rewards_enabled,
            has_active_orders=has_active_award,
        )
        _refresh_provider_profiles(
            db, active=game_shop_enabled or rewards_enabled
        )

        # 2. 好友缓存分频刷新（无 pending 30 分钟保底，有 pending 30 秒核销）。
        if game_shop_enabled:
            _refresh_service_friend_caches(db)

        # 3. 常规超时清理与履约补偿。
        _expire_overdue_friend_requests(db, game_shop_enabled=game_shop_enabled)
        _expire_overdue_game_orders(db, game_shop_enabled=game_shop_enabled)
        _expire_overdue_award_orders(db)
        _recover_stalled_award_deliveries(db)
        _process_pending_refund_tasks(db)
        _cleanup_email_verification_codes(db)
    except Exception:
        logger.exception("Steam maintenance task failed")
        db.rollback()
    finally:
        db.close()


async def steam_maintenance_loop() -> None:
    """应用生命周期内的常规后台维护循环。"""

    while True:
        await asyncio.to_thread(run_steam_maintenance_once)
        await asyncio.sleep(STEAM_MAINTENANCE_INTERVAL_SECONDS)


async def game_order_retry_loop() -> None:
    """已支付游戏订单的定期补偿履约循环。"""

    await game_orders.maintenance_loop()
