"""应用级后台维护调度器。

将原本散落在 ``friend_requests`` 与 ``game_orders`` 中的周期性后台任务统一汇聚到本模块，
使各业务领域模块专注于自身规则，由调度层显式编排生命周期内的定期维护：

1. ``steam_maintenance_loop``：
   - 游戏功能开启时按 TTL 刷新服务账号好友长期缓存并核销已接受的好友请求
   - 取消超时的服务账号好友请求，释放好友位
   - 取消超时的未支付游戏订单与社区奖励订单，释放钱包/点数预占
   - 补偿滞留的 ``paid`` / 超时 ``delivering`` 社区奖励订单
2. ``game_order_retry_loop``：
   - 定期扫描已支付但尚未送出的游戏订单，覆盖回调后台任务丢失或进程重启场景
"""

from __future__ import annotations

import asyncio
import logging

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import (
    award_orders,
    email_verification,
    features,
    friend_requests,
    game_orders,
    service_accounts,
    service_friends,
)
from app.config import (
    STEAM_MAINTENANCE_INTERVAL_SECONDS,
    STEAM_SERVICE_FRIEND_CACHE_TTL_SECONDS,
)
from app.database import SessionLocal
from app.domain_types import FeatureKey, FriendRequestStatus
from app.models import ServiceFriendRequest
from app.steam_service import SteamServiceError

logger = logging.getLogger(__name__)


def _refresh_service_friend_caches(db: Session) -> None:
    try:
        accounts = service_accounts.list_accounts()
    except SteamServiceError as exc:
        logger.info("Service friend cache refresh skipped: %s", exc.detail)
        return

    for account in accounts:
        try:
            if not service_friends.cache_needs_refresh(
                db,
                account.steam_id,
                STEAM_SERVICE_FRIEND_CACHE_TTL_SECONDS,
            ):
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


def run_steam_maintenance_once() -> None:
    """执行一轮全站后台维护：好友缓存刷新、超时清理与奖励异步履约补偿。"""

    db = SessionLocal()
    try:
        game_shop_enabled = features.is_feature_enabled(db, FeatureKey.GAME_SHOP)
        # 仅在游戏出售功能开启时高频同步服务账号好友缓存，非游戏模式下零无效 Steam 请求。
        if game_shop_enabled:
            _refresh_service_friend_caches(db)

        _expire_overdue_friend_requests(db, game_shop_enabled=game_shop_enabled)
        _expire_overdue_game_orders(db, game_shop_enabled=game_shop_enabled)
        _expire_overdue_award_orders(db)
        _recover_stalled_award_deliveries(db)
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
