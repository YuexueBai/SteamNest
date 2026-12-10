"""Steam 社区奖励订单：定价、下单、点数占用与逐项交付。

基于框架层改造：
- `TieredCache` 托管公开目录（SWR + 标签失效）、玩家资料缓存与对账节流
- `StripedLock` 按 provider / user / order 分段加锁，且所有外部 Steam HTTP 均在锁外执行
- 多服务账号点数并行拉取、下单仅刷新所选单账号点数、点数占用合并为单条 GROUP BY SQL
"""

from collections import deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, as_completed, wait
from datetime import datetime, timedelta
import logging
import math
import secrets
import threading
import time

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

import app.integrations.alipay as alipay_service
import app.integrations.steam.awards as award_service
import app.infra.avatar_store as avatar_store
import app.domains.payments.lifecycle as payment_lifecycle
import app.integrations.steam.accounts as service_accounts
from app.core import config
from app.infra import events
from app.core.config import (
    STEAM_AWARD_DELIVERY_CONCURRENCY,
    STEAM_AWARD_DELIVERY_HEARTBEAT_SECONDS,
    STEAM_AWARD_DELIVERY_RETRIES,
    STEAM_AWARD_DELIVERY_STALE_SECONDS,
    STEAM_AWARD_DELIVERY_WORKERS,
    STEAM_AWARD_ORDER_HOLD_SECONDS,
)
from app.core.database import begin_immediate
from app.core.domain_types import (
    AwardOrderItemStatus,
    AwardOrderStatus,
    AwardProviderReason,
    require_bound_steam_account,
)
from app.framework.cache import app_cache
from app.framework.locks import StripedLock
from app.core.models import AwardOrder, AwardOrderItem, AwardPricing
from app.core.security import ensure_utc, utc_now
from app.integrations.steam.accounts import ServiceAccount
from app.integrations.steam.http import SteamServiceError

logger = logging.getLogger(__name__)

PRODUCT_KEY = "community_award_set"

# 模块内短别名（权威定义位于 app.core.domain_types）。
PENDING_PAYMENT = AwardOrderStatus.PENDING_PAYMENT.value
PAID = AwardOrderStatus.PAID.value
DELIVERING = AwardOrderStatus.DELIVERING.value
DELIVERED = AwardOrderStatus.DELIVERED.value
PARTIALLY_DELIVERED = AwardOrderStatus.PARTIALLY_DELIVERED.value
FAILED = AwardOrderStatus.FAILED.value
CANCELLED = AwardOrderStatus.CANCELLED.value
REFUNDING = AwardOrderStatus.REFUNDING.value
REFUNDED = AwardOrderStatus.REFUNDED.value

ITEM_PENDING = AwardOrderItemStatus.PENDING.value
ITEM_SENT = AwardOrderItemStatus.SENT.value
ITEM_FAILED = AwardOrderItemStatus.FAILED.value

INCOMPLETE_STATUSES = (
    PENDING_PAYMENT,
    PAID,
    DELIVERING,
    PARTIALLY_DELIVERED,
    FAILED,
    REFUNDING,
)
TERMINAL_STATUSES = (DELIVERED, CANCELLED, REFUNDED)

# 后台补偿宽限期：订单处于 paid 超过该秒数仍未被 Worker 领取时，由本地有界线程池兜底执行。
_PAID_RECOVERY_GRACE_SECONDS = 15.0

# 本地异步履约有界线程池（未启用 Kafka 或 Kafka 不可用时降级承载交付，避免占满 FastAPI 线程池）。
_delivery_executor_lock = threading.Lock()
_delivery_executor: ThreadPoolExecutor | None = None
_inflight_order_ids: set[int] = set()

# 交付后回查：Steam 的奖励生效可能有延迟，短时间内多读几次并合并结果。
CONFIRM_ATTEMPTS = 3
CONFIRM_DELAY_SECONDS = 1.2
# 订单列表的轻量对账节流：同一服务账号 + 收礼账号 30 秒内只查询一次。
RECONCILE_INTERVAL_SECONDS = 30.0

SHOWCASE_FRESH_SECONDS = 60.0
SHOWCASE_CACHE_SECONDS = 300.0
_SHOWCASE_CACHE_KEY = f"award:showcase:{PRODUCT_KEY}"
_PRICING_CACHE_TAG = "award_pricing"

# 细粒度分段锁：仅保护数据库状态变更，严禁在锁内执行慢速外部 HTTP。
_locks = StripedLock(stripes=64)

_PROVIDER_REASON_MESSAGES = {
    AwardProviderReason.TARGET_IS_PROVIDER.value: (
        "The target Steam account cannot be its own service account"
    ),
    AwardProviderReason.INSUFFICIENT_POINTS.value: (
        "The selected service account does not have enough Steam points"
    ),
    AwardProviderReason.COOKIE_EXPIRED.value: (
        "The service account cookie is invalid or expired"
    ),
    AwardProviderReason.POINTS_UNAVAILABLE.value: (
        "Steam points are unavailable for the selected service account"
    ),
}


_DELIVERY_DISABLED_ERROR = (
    "Community award delivery is disabled by configuration; "
    "payment confirmed without sending Steam awards"
)


def is_delivery_enabled() -> bool:
    """是否执行社区奖励的最终交货步骤（Steam AddReaction）。

    沙箱支付宝模式下默认阻止真实 Steam 点数发放，除非显式开启
    ``STEAM_ALLOW_SANDBOX_REAL_DELIVERY=true``。
    """

    if not config.STEAM_AWARD_DELIVERY_ENABLED:
        return False
    if (
        alipay_service.is_alipay_enabled()
        and config.ALIPAY_IS_SANDBOX
        and not config.STEAM_ALLOW_SANDBOX_REAL_DELIVERY
    ):
        return False
    return True


def record_delivery_disabled(db: Session, order: AwardOrder) -> AwardOrder:
    """关闭交货开关时，在 paid 订单上记录明确提示且不触发 Steam 发放。"""

    with _locks.acquire(f"order:{order.id}"):
        db.refresh(order)
        if order.status in TERMINAL_STATUSES:
            return order
        _set_error(order, _DELIVERY_DISABLED_ERROR, utc_now())
        db.commit()
        db.refresh(order)
    logger.info(
        "Skipped final Steam community award delivery for order %s "
        "(STEAM_AWARD_DELIVERY_ENABLED=false)",
        order.id,
    )
    return order


def _publish_order_event(order: AwardOrder, event_type: str, **extra: object) -> None:
    payload: dict[str, object] = {
        "order_id": order.id,
        "user_id": order.user_id,
        "provider_steam_id": order.provider_steam_id,
        "target_steam_id": order.target_steam_id,
        "status": order.status,
        "price_cents": order.price_cents,
        "list_price_cents": order.list_price_cents,
        "currency": order.currency,
        "required_points": order.required_points,
    }
    payload.update(extra)
    events.publish_event(event_type, payload, key=order.user_id)


def _publish_delivery_event(order: AwardOrder, **extra: object) -> None:
    event_type = {
        DELIVERED: events.AWARD_ORDER_DELIVERED,
        PARTIALLY_DELIVERED: events.AWARD_ORDER_PARTIALLY_DELIVERED,
        FAILED: events.AWARD_ORDER_FAILED,
    }.get(order.status, events.AWARD_ORDER_FAILED)
    _publish_order_event(order, event_type, **extra)


# --- 服务账号资料与金额格式化（资料解析委托给 app.integrations.steam.accounts） ---

resolve_service_profile = service_accounts.resolve_service_profile


def _avatar_of(profiles: dict[str, dict[str, str | None]], steam_id: str) -> str | None:
    return profiles.get(steam_id, {}).get("avatar_url")


def _nickname_of(
    account: ServiceAccount,
    profiles: dict[str, dict[str, str | None]],
) -> str | None:
    return account.nickname or profiles.get(account.steam_id, {}).get("personaname")


def format_price(cents: int, currency: str) -> str:
    from app.domains.games.pricing import format_price_cents

    return format_price_cents(cents, currency)


def compute_price_cents(points: int, price_cents_per_1000_points: int) -> int:
    """price = ceil(points × 每 1000 点价格 ÷ 1000)，使用整数分避免浮点误差。"""

    if points <= 0:
        return 0
    numerator = points * max(price_cents_per_1000_points, 0)
    return (numerator + 999) // 1000


# --- 定价 ---


def ensure_pricing(db: Session) -> AwardPricing:
    pricing = db.get(AwardPricing, PRODUCT_KEY)
    if pricing is not None:
        return pricing

    now = utc_now()
    pricing = AwardPricing(
        product_key=PRODUCT_KEY,
        currency="CNY",
        price_cents_per_1000_points=100,
        updated_at=now,
    )
    db.add(pricing)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
    pricing = db.get(AwardPricing, PRODUCT_KEY)
    if pricing is None:
        raise SteamServiceError("Unable to initialize award pricing", status_code=500)
    return pricing


def get_pricing(db: Session) -> AwardPricing:
    return ensure_pricing(db)


def update_pricing(
    db: Session,
    *,
    price_cents_per_1000_points: int | None = None,
    currency: str | None = None,
) -> AwardPricing:
    pricing = ensure_pricing(db)
    if price_cents_per_1000_points is not None:
        if price_cents_per_1000_points < 0:
            raise SteamServiceError(
                "price_cents_per_1000_points must be zero or greater",
                status_code=400,
            )
        pricing.price_cents_per_1000_points = int(price_cents_per_1000_points)
    if currency is not None:
        if currency != "CNY":
            raise SteamServiceError("Only CNY is supported", status_code=400)
        pricing.currency = currency
    pricing.updated_at = utc_now()
    db.commit()
    db.refresh(pricing)
    # 改价后立即失效公开目录快照，避免最长 5 分钟价格不一致。
    app_cache.invalidate(tags=(_PRICING_CACHE_TAG,))
    return pricing


# --- 点数占用与历史赠送查询 ---


def reserved_points(db: Session, provider_steam_id: str) -> int:
    """单个服务账号在未完成订单中 pending/failed 项占用的点数。"""

    return reserved_points_map(db, [provider_steam_id]).get(provider_steam_id, 0)


def reserved_points_map(
    db: Session, provider_steam_ids: list[str]
) -> dict[str, int]:
    """单条 GROUP BY SQL 批量读取多个服务账号的已占用点数，消除 N+1 查询。"""

    unique_ids = list(dict.fromkeys(provider_steam_ids))
    result = {steam_id: 0 for steam_id in unique_ids}
    if not unique_ids:
        return result

    rows = db.execute(
        select(
            AwardOrder.provider_steam_id,
            func.coalesce(func.sum(AwardOrderItem.points_cost), 0),
        )
        .select_from(AwardOrderItem)
        .join(AwardOrder, AwardOrder.id == AwardOrderItem.order_id)
        .where(
            AwardOrder.provider_steam_id.in_(unique_ids),
            AwardOrder.status.in_(INCOMPLETE_STATUSES),
            AwardOrderItem.status.in_((ITEM_PENDING, ITEM_FAILED)),
        )
        .group_by(AwardOrder.provider_steam_id)
    ).all()
    for provider_steam_id, total in rows:
        result[str(provider_steam_id)] = int(total or 0)
    return result


def gifted_reactionids_by_provider(
    db: Session, target_steam_id: str, provider_steam_ids: list[str]
) -> dict[str, set[str]]:
    """本站已确认交付给该收礼人的奖励，按服务账号分组。"""

    result: dict[str, set[str]] = {steam_id: set() for steam_id in provider_steam_ids}
    if not result:
        return result

    rows = db.execute(
        select(AwardOrder.provider_steam_id, AwardOrderItem.reactionid)
        .join(AwardOrderItem, AwardOrderItem.order_id == AwardOrder.id)
        .where(
            AwardOrder.target_steam_id == target_steam_id,
            AwardOrder.provider_steam_id.in_(list(result)),
            AwardOrder.status.in_((DELIVERED, PARTIALLY_DELIVERED)),
            AwardOrderItem.status == ITEM_SENT,
        )
    ).all()
    for provider_steam_id, reactionid in rows:
        result[provider_steam_id].add(str(reactionid))
    return result


def _has_incomplete_order(db: Session, user_id: int) -> bool:
    statement = select(AwardOrder.id).where(
        AwardOrder.user_id == user_id,
        AwardOrder.status.in_(INCOMPLETE_STATUSES),
    )
    if not is_delivery_enabled():
        # 本地调试关闭最终交货开关时，已支付并主动跳过交货的订单不阻塞继续下单测试支付流程。
        statement = statement.where(
            or_(
                AwardOrder.status != PAID,
                AwardOrder.error.is_(None),
                AwardOrder.error != _DELIVERY_DISABLED_ERROR,
            )
        )
    return db.scalar(statement) is not None


# --- 并行上游读取助手 ---


def _require_public_profile(target_steam_id: str) -> dict:
    summary = service_accounts.fetch_cached_user_summary(target_steam_id)
    if not isinstance(summary, dict):
        raise SteamServiceError(
            "Steam profile was not found",
            status_code=404,
            code="profile_not_found",
        )
    try:
        visibility = int(summary.get("communityvisibilitystate") or 0)
    except (TypeError, ValueError):
        visibility = 0
    if visibility != 3:
        raise SteamServiceError(
            "Steam profile must be public to receive community awards",
            status_code=409,
            code="profile_private",
        )
    return summary


def _read_awards_catalog(accounts: list[ServiceAccount]) -> list[dict]:
    last_error: SteamServiceError | None = None
    for account in accounts:
        try:
            return award_service.fetch_awards(account)
        except SteamServiceError as exc:
            last_error = exc
            logger.info(
                "Reading community awards with service account %s failed: %s",
                account.steam_id,
                exc.detail,
            )
    raise SteamServiceError(
        "Unable to read community awards from the service accounts",
        status_code=503,
    ) from last_error


def _read_target_awards(
    accounts: list[ServiceAccount], target_steam_id: str
) -> tuple[list[dict], set[str]]:
    last_error: SteamServiceError | None = None
    for account in accounts:
        try:
            awards = award_service.fetch_awards(account)
            obtained = award_service.fetch_target_reactions(account, target_steam_id)
            return awards, obtained
        except SteamServiceError as exc:
            last_error = exc
            logger.info(
                "Reading community awards with service account %s failed: %s",
                account.steam_id,
                exc.detail,
            )
    raise SteamServiceError(
        "Unable to read community awards from the service accounts",
        status_code=503,
    ) from last_error


def _fetch_points_parallel(
    accounts: list[ServiceAccount], *, force: bool = False
) -> dict[str, tuple[int | None, SteamServiceError | None]]:
    """并行读取多个服务账号点数，将延迟从 O(N) 降至 O(1)。"""

    if not accounts:
        return {}
    if len(accounts) == 1:
        acc = accounts[0]
        try:
            return {acc.steam_id: (award_service.fetch_points(acc, force=force), None)}
        except SteamServiceError as exc:
            return {acc.steam_id: (None, exc)}

    results: dict[str, tuple[int | None, SteamServiceError | None]] = {}
    max_workers = min(8, len(accounts))

    def _one(acc: ServiceAccount) -> tuple[str, int | None, SteamServiceError | None]:
        try:
            return acc.steam_id, award_service.fetch_points(acc, force=force), None
        except SteamServiceError as exc:
            return acc.steam_id, None, exc

    with ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="award-pts") as pool:
        futures = [pool.submit(_one, acc) for acc in accounts]
        for fut in as_completed(futures):
            steam_id, pts, err = fut.result()
            results[steam_id] = (pts, err)
    return results


# --- Offer 与公开目录 ---


def build_offer(db: Session, user_id: int, *, force_points: bool = False) -> dict:
    """构建社区奖励购买预览；不创建订单、不调用 AddReaction。"""

    binding = require_bound_steam_account(db, user_id)
    accounts = service_accounts.list_accounts()
    account_ids = [account.steam_id for account in accounts]

    # 先拉取用户公开资料，再并行拉取目标已得奖励、服务账号资料与各账号点数。
    summary = _require_public_profile(binding.steam_id)
    target_profile = service_accounts.remember_steam_profile(
        avatar_store.KIND_USERS,
        binding.steam_id,
        summary,
        name=summary.get("personaname"),
    )

    with ThreadPoolExecutor(max_workers=3, thread_name_prefix="award-offer") as pool:
        f_awards = pool.submit(_read_target_awards, accounts, binding.steam_id)
        f_profiles = pool.submit(service_accounts.resolve_service_profiles, accounts)
        f_points = pool.submit(_fetch_points_parallel, accounts, force=force_points)

        awards, obtained = f_awards.result()
        provider_profiles = f_profiles.result()
        points_map = f_points.result()

    gifted_by_provider = gifted_reactionids_by_provider(db, binding.steam_id, account_ids)
    reserved_map = reserved_points_map(db, account_ids)

    remaining = [award for award in awards if award["reactionid"] not in obtained]
    if not remaining:
        raise SteamServiceError(
            "This Steam profile has already received all available community awards",
            status_code=409,
            code="no_awards_remaining",
        )

    total_points = sum(award["points_cost"] for award in remaining)
    pricing = ensure_pricing(db)

    providers: list[dict] = []
    points_available = False
    for account in accounts:
        reserved = reserved_map.get(account.steam_id, 0)
        points, err = points_map.get(account.steam_id, (None, None))
        if err is not None or points is None:
            if err is not None:
                logger.info(
                    "Reading Steam points for service account %s failed: %s",
                    account.steam_id,
                    err.detail,
                )
            providers.append(
                {
                    "steam_id": account.steam_id,
                    "nickname": _nickname_of(account, provider_profiles),
                    "avatar_url": _avatar_of(provider_profiles, account.steam_id),
                    "points": None,
                    "reserved_points": reserved,
                    "available_points": None,
                    "selectable": False,
                    "reason": (
                        "target_is_provider"
                        if account.steam_id == binding.steam_id
                        else "cookie_expired"
                        if (err is not None and err.code == "cookie_expired")
                        else "points_unavailable"
                    ),
                    "giftable_reactionids": [],
                    "gifted_reactionids": sorted(gifted_by_provider[account.steam_id]),
                }
            )
            continue

        points_available = True
        available = points - reserved
        if account.steam_id == binding.steam_id:
            reason = "target_is_provider"
        elif available < total_points:
            reason = "insufficient_points"
        else:
            reason = "ok"
        gifted = gifted_by_provider[account.steam_id]
        giftable = (
            []
            if account.steam_id == binding.steam_id
            else [
                award["reactionid"]
                for award in remaining
                if award["reactionid"] not in gifted and award["points_cost"] <= available
            ]
        )
        providers.append(
            {
                "steam_id": account.steam_id,
                "nickname": _nickname_of(account, provider_profiles),
                "avatar_url": _avatar_of(provider_profiles, account.steam_id),
                "points": points,
                "reserved_points": reserved,
                "available_points": available,
                "selectable": reason == "ok",
                "reason": reason,
                "giftable_reactionids": giftable,
                "gifted_reactionids": sorted(gifted),
            }
        )

    if not points_available:
        raise SteamServiceError(
            "Steam points are unavailable for all service accounts",
            status_code=503,
            code="points_unavailable",
        )

    list_price_cents = compute_price_cents(
        total_points, pricing.price_cents_per_1000_points
    )
    price_cents = list_price_cents

    return {
        "product_key": PRODUCT_KEY,
        "target": {
            "steam_id": binding.steam_id,
            "personaname": summary.get("personaname") or None,
            "avatar_url": target_profile.get("avatar_url"),
            "profile_public": True,
        },
        "obtained_reactionids": sorted(obtained),
        "awards": remaining,
        "award_catalog": [
            {**award, "obtained": award["reactionid"] in obtained} for award in awards
        ],
        "total_points": total_points,
        "pricing": {
            "product_key": PRODUCT_KEY,
            "currency": pricing.currency,
            "price_cents_per_1000_points": pricing.price_cents_per_1000_points,
            "updated_at": pricing.updated_at,
        },
        "currency": pricing.currency,
        "price_cents_per_1000_points": pricing.price_cents_per_1000_points,
        "list_price_cents": list_price_cents,
        "price_cents": price_cents,
        "price_formatted": format_price(price_cents, pricing.currency),
        "list_price_formatted": format_price(list_price_cents, pricing.currency),
        "providers": providers,
    }


def _build_showcase_uncached(db: Session) -> dict:
    pricing = ensure_pricing(db)
    accounts = service_accounts.list_accounts()
    account_ids = [account.steam_id for account in accounts]

    with ThreadPoolExecutor(max_workers=3, thread_name_prefix="award-show") as pool:
        f_awards = pool.submit(_read_awards_catalog, accounts)
        f_profiles = pool.submit(service_accounts.resolve_service_profiles, accounts)
        f_points = pool.submit(_fetch_points_parallel, accounts, force=False)

        awards = f_awards.result()
        provider_profiles = f_profiles.result()
        points_map = f_points.result()

    reserved_map = reserved_points_map(db, account_ids)
    total_points = sum(award["points_cost"] for award in awards)

    providers: list[dict] = []
    for account in accounts:
        reserved = reserved_map.get(account.steam_id, 0)
        base = {
            "steam_id": account.steam_id,
            "nickname": _nickname_of(account, provider_profiles),
            "avatar_url": _avatar_of(provider_profiles, account.steam_id),
        }
        points, err = points_map.get(account.steam_id, (None, None))
        if err is not None or points is None:
            if err is not None:
                logger.info(
                    "Reading Steam points for service account %s failed: %s",
                    account.steam_id,
                    err.detail,
                )
            providers.append(
                {
                    **base,
                    "points": None,
                    "available_points": None,
                    "selectable": False,
                    "reason": (
                        "cookie_expired"
                        if (err is not None and err.code == "cookie_expired")
                        else "points_unavailable"
                    ),
                }
            )
            continue

        available = points - reserved
        reason = "insufficient_points" if available < total_points else "ok"
        providers.append(
            {
                **base,
                "points": points,
                "available_points": available,
                "selectable": reason == "ok",
                "reason": reason,
            }
        )

    return {
        "product_key": PRODUCT_KEY,
        "pricing": {
            "product_key": PRODUCT_KEY,
            "currency": pricing.currency,
            "price_cents_per_1000_points": pricing.price_cents_per_1000_points,
            "updated_at": pricing.updated_at,
        },
        "award_catalog": awards,
        "providers": providers,
        "updated_at": utc_now(),
        "stale": False,
    }


def _build_showcase_bg() -> dict:
    from app.core.database import SessionLocal

    db = SessionLocal()
    try:
        return _build_showcase_uncached(db)
    finally:
        db.close()


def build_showcase(db: Session) -> dict:
    """构建无需登录的公开目录；由 TieredCache 托管 SWR + 改价标签即时失效。"""

    result = app_cache.get_or_load(
        _SHOWCASE_CACHE_KEY,
        lambda: _build_showcase_uncached(db),
        bg_loader=_build_showcase_bg,
        ttl=SHOWCASE_FRESH_SECONDS,
        swr_ttl=SHOWCASE_CACHE_SECONDS,
        tags=(_PRICING_CACHE_TAG, "award_showcase"),
        clone=True,
    )
    payload = dict(result.value)
    payload["stale"] = bool(result.stale or payload.get("stale"))
    return payload


# --- 订单生命周期（两阶段锁：锁外外部 I/O + 锁内原子 DB 变更） ---


def _set_error(order: AwardOrder, message: str, now) -> None:
    order.error = message[:500]
    order.updated_at = now


def _provider_error(reason: str) -> SteamServiceError:
    detail = _PROVIDER_REASON_MESSAGES.get(
        reason, "The selected service account is unavailable"
    )
    return SteamServiceError(detail, status_code=409, code=reason)


def _validate_award_order_request(
    db: Session,
    user_id: int,
    provider_steam_id: str,
    reactionids: list[str],
) -> tuple[list[str], object, ServiceAccount]:
    selected = list(
        dict.fromkeys(
            str(rid).strip() for rid in reactionids if str(rid).strip()
        )
    )
    if not selected:
        raise SteamServiceError(
            "Select at least one community award",
            status_code=409,
            code="no_awards_selected",
        )

    binding = require_bound_steam_account(db, user_id)
    account = service_accounts.find_account(provider_steam_id)
    if account is None:
        raise SteamServiceError(
            "The selected service account is not enabled",
            status_code=409,
            code="provider_not_enabled",
        )
    if account.steam_id == binding.steam_id:
        raise _provider_error(AwardProviderReason.TARGET_IS_PROVIDER.value)
    return selected, binding, account


def _load_award_order_context(
    db: Session,
    binding,
    account: ServiceAccount,
    selected: list[str],
) -> tuple[dict, dict[str, dict], int, bool]:
    """锁外并行复核资料、目录、已获得奖励与实时点数，必要时强刷一次防超卖。"""

    summary = _require_public_profile(binding.steam_id)
    service_accounts.remember_steam_profile(
        avatar_store.KIND_USERS,
        binding.steam_id,
        summary,
        name=summary.get("personaname"),
    )

    with ThreadPoolExecutor(max_workers=3, thread_name_prefix="award-create") as pool:
        f_awards = pool.submit(award_service.fetch_awards, account)
        f_obtained = pool.submit(
            award_service.fetch_target_reactions, account, binding.steam_id
        )
        # 方案 A：下单默认读取缓存点数 + 本地预占；仅余量吃紧时在锁外兜底强刷一次。
        f_points = pool.submit(award_service.fetch_points, account, force=False)

        awards = f_awards.result()
        obtained = f_obtained.result()
        try:
            points = f_points.result()
        except SteamServiceError as exc:
            reason = (
                "cookie_expired" if exc.code == "cookie_expired" else "points_unavailable"
            )
            raise _provider_error(reason) from exc

    remaining_by_id = {
        award["reactionid"]: award
        for award in awards
        if award["reactionid"] not in obtained
    }
    if not remaining_by_id:
        raise SteamServiceError(
            "This Steam profile has already received all available community awards",
            status_code=409,
            code="no_awards_remaining",
        )

    # 方案 A 临界兜底检查（锁外执行）：估算可用点数不足「所需 × 1.2」时强刷一次点数防超卖。
    did_force_refresh = False
    estimated_required = sum(
        remaining_by_id[rid]["points_cost"]
        for rid in selected
        if rid in remaining_by_id
    )
    if estimated_required > 0:
        estimated_reserved = reserved_points(db, account.steam_id)
        tight_threshold = int(
            math.ceil(estimated_required * config.STEAM_ORDER_TIGHT_BALANCE_RATIO)
        )
        if points - estimated_reserved < tight_threshold:
            try:
                points = award_service.fetch_points(account, force=True)
                did_force_refresh = True
            except SteamServiceError as exc:
                reason = (
                    "cookie_expired"
                    if exc.code == "cookie_expired"
                    else "points_unavailable"
                )
                raise _provider_error(reason) from exc
    return summary, remaining_by_id, points, did_force_refresh


def _refresh_award_order_points(account: ServiceAccount) -> tuple[int, bool]:
    try:
        return award_service.fetch_points(account, force=True), True
    except SteamServiceError as exc:
        reason = (
            "cookie_expired" if exc.code == "cookie_expired" else "points_unavailable"
        )
        raise _provider_error(reason) from exc


def _try_create_award_order_locked(
    db: Session,
    user_id: int,
    binding,
    account: ServiceAccount,
    selected: list[str],
    remaining_by_id: dict[str, dict],
    points: int,
    did_force_refresh: bool,
    provider_nickname: str | None,
    target_personaname: str | None,
) -> tuple[AwardOrder | None, bool]:
    """锁内原子校验点数、未完成订单并落库；余量吃紧时返回需要锁外强刷。"""

    expire_pending_orders(db, user_id=user_id)

    gifted = gifted_reactionids_by_provider(
        db, binding.steam_id, [account.steam_id]
    )[account.steam_id]
    if any(rid not in remaining_by_id or rid in gifted for rid in selected):
        raise SteamServiceError(
            "Some selected community awards are no longer available",
            status_code=409,
            code="award_unavailable",
        )

    required_points = sum(remaining_by_id[rid]["points_cost"] for rid in selected)
    reserved = reserved_points(db, account.steam_id)
    tight_threshold = int(
        math.ceil(required_points * config.STEAM_ORDER_TIGHT_BALANCE_RATIO)
    )
    if not did_force_refresh and (points - reserved) < tight_threshold:
        return None, True

    begin_immediate(db)
    reserved = reserved_points(db, account.steam_id)
    if points - reserved < required_points:
        db.rollback()
        raise _provider_error("insufficient_points")

    if _has_incomplete_order(db, user_id):
        db.rollback()
        raise SteamServiceError(
            "You already have an unfinished community award order",
            status_code=409,
            code="unfinished_order",
        )

    pricing = ensure_pricing(db)
    now = utc_now()
    list_price_cents = compute_price_cents(
        required_points, pricing.price_cents_per_1000_points
    )
    price_cents = list_price_cents

    order = AwardOrder(
        user_id=user_id,
        provider_steam_id=account.steam_id,
        provider_nickname=(provider_nickname or "")[:128] or None,
        target_steam_id=binding.steam_id,
        target_personaname=(target_personaname or "")[:128] or None,
        currency=pricing.currency,
        price_cents=price_cents,
        list_price_cents=list_price_cents,
        price_formatted=format_price(price_cents, pricing.currency),
        required_points=required_points,
        status=PENDING_PAYMENT,
        points_before=points,
        created_at=now,
        updated_at=now,
        expires_at=now + timedelta(seconds=STEAM_AWARD_ORDER_HOLD_SECONDS),
    )
    try:
        db.add(order)
        db.flush()

        for reactionid in selected:
            award = remaining_by_id[reactionid]
            db.add(
                AwardOrderItem(
                    order_id=order.id,
                    reactionid=reactionid,
                    title=award["title"],
                    points_cost=award["points_cost"],
                    status=ITEM_PENDING,
                )
            )

        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise SteamServiceError(
            "You already have an unfinished community award order",
            status_code=409,
            code="unfinished_order",
        ) from exc
    db.refresh(order)
    award_service.mark_points_dirty(
        account.steam_id, "award_order_created", db=db
    )
    app_cache.invalidate(tags=("award_showcase",))
    _publish_order_event(order, events.AWARD_ORDER_CREATED)
    return order, False


def create_order(
    db: Session,
    user_id: int,
    provider_steam_id: str,
    reactionids: list[str],
) -> AwardOrder:
    """复核所选单个服务账号条件后创建订单；锁外完成全部 Steam 回源，锁内仅做 DB 落库。"""

    selected, binding, account = _validate_award_order_request(
        db, user_id, provider_steam_id, reactionids
    )
    summary, remaining_by_id, points, did_force_refresh = _load_award_order_context(
        db, binding, account, selected
    )
    provider_nickname = (
        account.nickname
        or avatar_store.cached_name(avatar_store.KIND_PROVIDERS, account.steam_id)
    )

    # 锁内仅执行 DB 原子校验与落库（毫秒级，且只锁当前用户与当前服务账号）；
    # 若并发下单导致入锁后的真实可用点数落入 < 1.2x 吃紧区间，则先释放锁到锁外强刷一次再重试入锁。
    order: AwardOrder | None = None
    for _ in range(2):
        with _locks.acquire_many(f"user:{user_id}", f"provider:{account.steam_id}"):
            created, needs_refresh_outside_lock = _try_create_award_order_locked(
                db,
                user_id,
                binding,
                account,
                selected,
                remaining_by_id,
                points,
                did_force_refresh,
                provider_nickname,
                summary.get("personaname"),
            )
            if created is not None:
                return created
            order = created

        if needs_refresh_outside_lock:
            points, did_force_refresh = _refresh_award_order_points(account)

    assert order is not None
    return order


def _async_delivery_enabled() -> bool:
    from app.core.config import STEAM_AWARD_ASYNC_DELIVERY

    return bool(STEAM_AWARD_ASYNC_DELIVERY)


def _run_delivery_task(order_id: int) -> None:
    try:
        deliver_order_by_id(order_id)
    finally:
        with _delivery_executor_lock:
            _inflight_order_ids.discard(order_id)


def submit_local_delivery(order_id: int) -> bool:
    """投递订单到本地有界履约线程池（同订单去重，不阻塞 HTTP 线程）。"""

    global _delivery_executor
    with _delivery_executor_lock:
        if order_id in _inflight_order_ids:
            return False
        _inflight_order_ids.add(order_id)
        if _delivery_executor is None:
            _delivery_executor = ThreadPoolExecutor(
                max_workers=max(1, STEAM_AWARD_DELIVERY_WORKERS),
                thread_name_prefix="award-fulfill",
            )
        executor = _delivery_executor
    try:
        executor.submit(_run_delivery_task, order_id)
        return True
    except RuntimeError:
        with _delivery_executor_lock:
            _inflight_order_ids.discard(order_id)
        return False


def dispatch_delivery(order: AwardOrder, *, reason: str = "order") -> str:
    """派发异步履约：Kafka 可用时发事件给 worker，否则平滑降级到本地有界线程池。"""

    if events.kafka_configured() and events.kafka_available():
        published = events.publish_event(
            events.AWARD_ORDER_DELIVERY_REQUESTED,
            {
                "order_id": order.id,
                "user_id": order.user_id,
                "provider_steam_id": order.provider_steam_id,
                "target_steam_id": order.target_steam_id,
                "reason": reason,
            },
            key=order.provider_steam_id or order.id,
        )
        if published:
            return "kafka"

    submit_local_delivery(order.id)
    return "local"


def shutdown() -> None:
    """应用退出时关闭本地履约线程池。"""

    global _delivery_executor
    with _delivery_executor_lock:
        executor = _delivery_executor
        _delivery_executor = None
        _inflight_order_ids.clear()
    if executor is not None:
        executor.shutdown(wait=False, cancel_futures=False)


def _derive_fallback_delivery_status(order: AwardOrder) -> str:
    """按订单当前已送达项数推导非终态/失败时的收敛状态。"""

    sent_count = sum(1 for item in order.items if item.status == ITEM_SENT)
    if sent_count and sent_count == len(order.items):
        return DELIVERED
    return PARTIALLY_DELIVERED if sent_count else FAILED


def _require_order_provider(order: AwardOrder) -> ServiceAccount:
    try:
        account = service_accounts.find_account(order.provider_steam_id)
    except SteamServiceError as exc:
        raise SteamServiceError(exc.detail, status_code=exc.status_code) from exc
    if account is None:
        raise SteamServiceError(
            "The service account used by this order is no longer enabled",
            status_code=409,
            code="provider_not_enabled",
        )
    return account


def _delivery_attempt_limit() -> int:
    return 1 + max(0, STEAM_AWARD_DELIVERY_RETRIES)


def _run_delivery_pool(
    account: ServiceAccount,
    target_steam_id: str,
    items: list[AwardOrderItem],
    now,
    *,
    lease_lost: threading.Event | None = None,
) -> tuple[int, int]:
    """并发交付：最多 N 个 AddReaction 在飞，失败项按配置重试；租约失效时立刻中止新派发。"""

    if not items:
        return 0, 0

    limit = _delivery_attempt_limit()
    workers = max(1, STEAM_AWARD_DELIVERY_CONCURRENCY)
    attempts: dict[int, int] = {id(item): 0 for item in items}
    pending = deque(items)
    inflight: dict = {}
    calls = 0

    def _call(item: AwardOrderItem) -> str | None:
        try:
            award_service.add_reaction(account, target_steam_id, item.reactionid)
            return None
        except SteamServiceError as exc:
            return exc.detail[:400]
        except Exception as exc:  # noqa: BLE001
            return str(exc)[:400] or "AddReaction failed"

    with ThreadPoolExecutor(
        max_workers=workers, thread_name_prefix="award-delivery"
    ) as pool:
        while pending or inflight:
            if lease_lost is not None and lease_lost.is_set():
                pending.clear()
                if not inflight:
                    break
            while pending and len(inflight) < workers:
                if lease_lost is not None and lease_lost.is_set():
                    pending.clear()
                    break
                item = pending.popleft()
                attempts[id(item)] += 1
                calls += 1
                item.attempted_at = now
                inflight[pool.submit(_call, item)] = item

            if not inflight:
                break
            done, _ = wait(list(inflight), return_when=FIRST_COMPLETED)
            for future in done:
                item = inflight.pop(future)
                error = future.result()
                if error is None:
                    item.status = ITEM_PENDING
                    item.error = None
                    continue
                if attempts[id(item)] < limit and not (
                    lease_lost is not None and lease_lost.is_set()
                ):
                    pending.append(item)
                    continue
                item.status = ITEM_FAILED
                item.error = (
                    f"{error} (failed after {attempts[id(item)]} attempts)"
                )[:500]

    failed = sum(1 for item in items if item.status == ITEM_FAILED)
    return calls, failed


def _confirm_reactions(
    account: ServiceAccount,
    target_steam_id: str,
    expected: set[str],
) -> tuple[set[str], str | None]:
    seen: set[str] = set()
    last_error: str | None = None
    for attempt in range(CONFIRM_ATTEMPTS):
        try:
            seen |= award_service.fetch_target_reactions(
                account, target_steam_id, force=True
            )
            last_error = None
        except SteamServiceError as exc:
            last_error = exc.detail
        if expected and expected <= seen:
            break
        if attempt + 1 < CONFIRM_ATTEMPTS:
            time.sleep(CONFIRM_DELAY_SECONDS)
    return seen, last_error


def _is_stale_delivering(order: AwardOrder, now) -> bool:
    if order.status != DELIVERING:
        return False
    age = (now - ensure_utc(order.updated_at)).total_seconds()
    return age >= STEAM_AWARD_DELIVERY_STALE_SECONDS


def _claim_delivery(db: Session, order_id: int) -> str | None:
    """原子领取订单交付权并签发独占租约令牌（跨进程安全：防重复 AddReaction 与退款竞态）。"""

    now = utc_now()
    stale_before = now - timedelta(seconds=STEAM_AWARD_DELIVERY_STALE_SECONDS)
    lease_token = secrets.token_hex(16)
    claimed = db.execute(
        update(AwardOrder)
        .where(
            AwardOrder.id == order_id,
            or_(
                AwardOrder.status.in_((PAID, PARTIALLY_DELIVERED, FAILED)),
                and_(
                    AwardOrder.status == DELIVERING,
                    AwardOrder.updated_at <= stale_before,
                ),
            ),
        )
        .values(
            status=DELIVERING,
            delivery_lease_token=lease_token,
            updated_at=now,
        )
        .execution_options(synchronize_session=False)
    )
    if claimed.rowcount != 1:
        db.rollback()
        return None
    db.commit()
    return lease_token


class _DeliveryHeartbeat:
    """后台租约续期心跳：长耗时奖励交付期间定期刷新 updated_at，防止被误判僵死抢占。"""

    def __init__(
        self,
        bind,
        order_id: int,
        lease_token: str,
        *,
        interval_seconds: float | None = None,
    ) -> None:
        self._bind = bind
        self._order_id = order_id
        self._lease_token = lease_token
        default_interval = min(
            float(STEAM_AWARD_DELIVERY_HEARTBEAT_SECONDS),
            max(1.0, float(STEAM_AWARD_DELIVERY_STALE_SECONDS) / 3.0),
        )
        self._interval = max(0.05, float(interval_seconds or default_interval))
        self._stop = threading.Event()
        self.lease_lost = threading.Event()
        self._thread: threading.Thread | None = None

    def _beat_once(self) -> bool:
        if self._bind is None:
            return True
        session_factory = sessionmaker(
            bind=self._bind, class_=Session, autoflush=False, expire_on_commit=False
        )
        with session_factory() as hb_db:
            res = hb_db.execute(
                update(AwardOrder)
                .where(
                    AwardOrder.id == self._order_id,
                    AwardOrder.status == DELIVERING,
                    AwardOrder.delivery_lease_token == self._lease_token,
                )
                .values(updated_at=utc_now())
                .execution_options(synchronize_session=False)
            )
            hb_db.commit()
            return res.rowcount == 1

    def _run(self) -> None:
        consecutive_errors = 0
        while not self._stop.wait(self._interval):
            try:
                if not self._beat_once():
                    self.lease_lost.set()
                    logger.warning(
                        "Award delivery heartbeat lost lease for order %s",
                        self._order_id,
                    )
                    return
                consecutive_errors = 0
            except Exception:  # noqa: BLE001 - 连续心跳失败达到阈值时主动放弃租约
                consecutive_errors += 1
                logger.warning(
                    "Award delivery heartbeat error (%s/3) for order %s",
                    consecutive_errors,
                    self._order_id,
                    exc_info=True,
                )
                if consecutive_errors >= 3:
                    self.lease_lost.set()
                    logger.error(
                        "Award delivery heartbeat aborted after %s consecutive errors for order %s",
                        consecutive_errors,
                        self._order_id,
                    )
                    return

    def __enter__(self) -> "_DeliveryHeartbeat":
        # 仅对非内存库启用独立连接心跳；sqlite:///:memory: 多连接不共享内存库。
        url_str = str(getattr(self._bind, "url", "")) if self._bind is not None else ""
        if self._bind is not None and ":memory:" not in url_str:
            self._thread = threading.Thread(
                target=self._run,
                name=f"award-hb-{self._order_id}",
                daemon=True,
            )
            self._thread.start()
        return self

    def __exit__(self, *_exc_info) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)


def _write_back_with_lease(
    db: Session,
    order_id: int,
    lease_token: str,
    values: dict[str, object],
) -> bool:
    """校验租约令牌后写回订单状态；租约丢失时拒绝覆盖并发退款或新接管者的结果。"""

    updated = db.execute(
        update(AwardOrder)
        .where(
            AwardOrder.id == order_id,
            AwardOrder.status == DELIVERING,
            AwardOrder.delivery_lease_token == lease_token,
        )
        .values(**values)
        .execution_options(synchronize_session=False)
    )
    return updated.rowcount == 1


def deliver_order_by_id(order_id: int) -> AwardOrder | None:
    """供 Kafka Worker 或本地后台线程池调用的独立会话交付入口。"""

    from app.core.database import SessionLocal

    db = SessionLocal()
    try:
        order = db.get(AwardOrder, order_id)
        if order is None:
            logger.info("Async award delivery skipped: order %s not found", order_id)
            return None
        if order.status in TERMINAL_STATUSES:
            return order
        if order.status == PENDING_PAYMENT:
            return order
        if not is_delivery_enabled():
            if order.status == PAID:
                return record_delivery_disabled(db, order)
            logger.info(
                "Async award delivery skipped for order %s (STEAM_AWARD_DELIVERY_ENABLED=false)",
                order_id,
            )
            return order
        return deliver_order(db, order)
    except SteamServiceError as exc:
        logger.warning(
            "Async award delivery failed for order %s: %s", order_id, exc.detail
        )
        return None
    except Exception:  # noqa: BLE001 - 后台履约异常不能中断 Worker
        logger.exception("Unexpected error in async award delivery for order %s", order_id)
        db.rollback()
        return None
    finally:
        db.close()


def _finalize_failed_delivery(
    db: Session,
    order: AwardOrder,
    lease_token: str,
    now: datetime,
    error_detail: str,
) -> AwardOrder:
    """交付前置步骤失败时按当前已送达项回写状态并释放租约。"""

    with _locks.acquire(f"order:{order.id}"):
        fallback_status = _derive_fallback_delivery_status(order)
        if _write_back_with_lease(
            db,
            order.id,
            lease_token,
            {
                "status": fallback_status,
                "delivery_lease_token": None,
                "error": error_detail[:500],
                "updated_at": now,
            },
        ):
            db.commit()
            db.refresh(order)
            _publish_delivery_event(order, error=error_detail[:200])
        else:
            db.rollback()
            db.refresh(order)
        return order


def _load_delivery_context(account, order: AwardOrder) -> tuple[int | None, set[str]]:
    """读取点数余额与收礼人已获得奖励；余量吃紧时强制回源一次。"""

    pending_cost = sum(item.points_cost for item in order.items if item.status != ITEM_SENT)
    points_before = award_service.fetch_points(account, force=False)
    if (
        pending_cost > 0
        and points_before
        < int(math.ceil(pending_cost * config.STEAM_ORDER_TIGHT_BALANCE_RATIO))
    ):
        points_before = award_service.fetch_points(account, force=True)
    obtained = award_service.fetch_target_reactions(
        account, order.target_steam_id, force=True
    )
    return points_before, obtained


def _reconcile_delivered_items(
    db: Session,
    order: AwardOrder,
    lease_token: str,
    points_before: int | None,
    obtained: set[str],
    now: datetime,
) -> bool:
    """交付前对账：目标已经获得的奖励直接记为 sent；租约丢失时返回 False。"""

    with _locks.acquire(f"order:{order.id}"):
        if not _write_back_with_lease(
            db,
            order.id,
            lease_token,
            {"points_before": points_before, "updated_at": utc_now()},
        ):
            db.rollback()
            db.refresh(order)
            logger.warning(
                "Award delivery lease lost before AddReaction for order %s",
                order.id,
            )
            return False
        for item in order.items:
            if item.status == ITEM_SENT:
                continue
            if item.reactionid in obtained:
                item.status = ITEM_SENT
                item.error = None
                item.attempted_at = item.attempted_at or now
                item.sent_at = item.sent_at or now
        db.commit()
    return True


def _partition_deliverable_items(
    order: AwardOrder,
    points_before: int | None,
    now: datetime,
) -> list[AwardOrderItem]:
    """按剩余点数筛出可交付项；点数不足的项直接标记 failed。"""

    remaining_points = points_before
    deliverable: list[AwardOrderItem] = []
    for item in order.items:
        if item.status == ITEM_SENT:
            continue
        if remaining_points is not None and remaining_points < item.points_cost:
            item.status = ITEM_FAILED
            item.error = "The service account does not have enough Steam points"
            item.attempted_at = now
            continue
        deliverable.append(item)
        if remaining_points is not None:
            remaining_points -= item.points_cost
    return deliverable


def _run_delivery_batch(
    account,
    order: AwardOrder,
    deliverable: list[AwardOrderItem],
    now: datetime,
    lease_lost: threading.Event | None,
) -> None:
    calls, failed = _run_delivery_pool(
        account,
        order.target_steam_id,
        deliverable,
        now,
        lease_lost=lease_lost,
    )
    logger.info(
        "Award delivery order %s: %d items, %d AddReaction calls, %d failed",
        order.id,
        len(deliverable),
        calls,
        failed,
    )


def _confirm_delivered_items(
    account,
    order: AwardOrder,
    obtained: set[str],
) -> tuple[set[str], str | None]:
    """交付后回查并合并已获得集合，同时回写缓存。"""

    pending_ids = {
        item.reactionid for item in order.items if item.status == ITEM_PENDING
    }
    if pending_ids:
        obtained_after, confirm_error = _confirm_reactions(
            account, order.target_steam_id, pending_ids
        )
        obtained_after |= obtained
    else:
        obtained_after = obtained
        confirm_error = None

    award_service.update_target_reactions_cache(order.target_steam_id, obtained_after)
    return obtained_after, confirm_error


def _compute_delivery_points(
    deliverable: list[AwardOrderItem],
    obtained_after: set[str],
    points_before: int | None,
) -> tuple[int, int | None]:
    newly_sent_points = sum(
        item.points_cost for item in deliverable if item.reactionid in obtained_after
    )
    estimated_points_after = (
        max(points_before - newly_sent_points, 0)
        if points_before is not None
        else None
    )
    return newly_sent_points, estimated_points_after


def _finalize_delivery(
    db: Session,
    order: AwardOrder,
    lease_token: str,
    obtained_after: set[str],
    confirm_error: str | None,
    estimated_points_after: int | None,
    now: datetime,
) -> bool:
    """阶段 3：校验独占租约后锁内原子落库最终交付结果。返回租约是否保留。"""

    lease_preserved = False
    with _locks.acquire(f"order:{order.id}"):
        for item in order.items:
            if item.reactionid in obtained_after:
                item.status = ITEM_SENT
                item.error = None
                item.sent_at = item.sent_at or now
            elif item.status == ITEM_PENDING:
                item.status = ITEM_FAILED
                item.error = (
                    confirm_error
                    or "Steam did not confirm the community award was delivered"
                )[:500]

        final_points_after = estimated_points_after
        if final_points_after is None and order.points_before is not None:
            spent = sum(
                item.points_cost for item in order.items if item.status == ITEM_SENT
            )
            final_points_after = max(order.points_before - spent, 0)

        sent_count = sum(1 for item in order.items if item.status == ITEM_SENT)
        item_count = len(order.items)
        done_at = utc_now()
        if item_count and sent_count == item_count:
            final_status = DELIVERED
            final_delivered_at = done_at
            final_error = None
        elif sent_count:
            final_status = PARTIALLY_DELIVERED
            final_delivered_at = order.delivered_at
            final_error = (
                f"{item_count - sent_count} of {item_count} community awards could not "
                f"be delivered (up to {_delivery_attempt_limit()} attempts each); "
                "retry to resend or refund them"
            )
        else:
            final_status = FAILED
            final_delivered_at = order.delivered_at
            final_error = (
                f"All {item_count} community awards failed after up to "
                f"{_delivery_attempt_limit()} attempts; retry to resend or refund them"
            )

        lease_preserved = _write_back_with_lease(
            db,
            order.id,
            lease_token,
            {
                "status": final_status,
                "delivery_lease_token": None,
                "points_after": final_points_after,
                "delivered_at": final_delivered_at,
                "expires_at": None,
                "error": final_error,
                "updated_at": done_at,
            },
        )
        if not lease_preserved:
            db.rollback()
            db.refresh(order)
            logger.warning(
                "Award delivery finished for order %s but lease was lost "
                "(current status=%s); refusing to overwrite state",
                order.id,
                order.status,
            )
        else:
            db.commit()
            db.refresh(order)
            _publish_delivery_event(order, error=(order.error or "")[:200] or None)
    return lease_preserved


def _handle_delivery_crash(
    db: Session,
    order: AwardOrder,
    lease_token: str,
    exc: Exception,
) -> None:
    logger.exception("Award delivery crashed for order %s", order.id)
    with _locks.acquire(f"order:{order.id}"):
        db.rollback()
        db.refresh(order)
        if order.status == DELIVERING and order.delivery_lease_token == lease_token:
            fallback_status = _derive_fallback_delivery_status(order)
            if _write_back_with_lease(
                db,
                order.id,
                lease_token,
                {
                    "status": fallback_status,
                    "delivery_lease_token": None,
                    "error": f"Community award delivery failed unexpectedly ({type(exc).__name__})"[:500],
                    "updated_at": utc_now(),
                },
            ):
                db.commit()
                db.refresh(order)
                _publish_delivery_event(order, error=(order.error or "")[:200] or None)


def deliver_order(db: Session, order: AwardOrder) -> AwardOrder:
    """原子声明 `delivering` 后锁外执行全部 Steam HTTP 交付；跨进程防并发重复赠送。"""

    if not is_delivery_enabled():
        record_delivery_disabled(db, order)
        raise SteamServiceError(
            _DELIVERY_DISABLED_ERROR,
            status_code=409,
            code="award_delivery_disabled",
        )

    # 阶段 1：锁内原子领取交付权（毫秒级），随后立即释放内存锁，锁外执行全部 Steam HTTP。
    with _locks.acquire(f"order:{order.id}"):
        db.refresh(order)
        if order.status == DELIVERED:
            return order
        if order.status == DELIVERING and not _is_stale_delivering(order, utc_now()):
            return order
        if order.status not in (PAID, DELIVERING, PARTIALLY_DELIVERED, FAILED):
            raise SteamServiceError(
                "Order is not ready for community award delivery",
                status_code=409,
            )

        lease_token = _claim_delivery(db, order.id)
        if lease_token is None:
            db.refresh(order)
            return order
        db.refresh(order)

    now = utc_now()
    try:
        with _DeliveryHeartbeat(db.get_bind(), order.id, lease_token) as heartbeat:
            try:
                account = _require_order_provider(order)
            except SteamServiceError as exc:
                return _finalize_failed_delivery(
                    db, order, lease_token, now, exc.detail
                )

            try:
                points_before, obtained = _load_delivery_context(account, order)
            except SteamServiceError as exc:
                return _finalize_failed_delivery(
                    db, order, lease_token, now, exc.detail
                )

            if not _reconcile_delivered_items(
                db, order, lease_token, points_before, obtained, now
            ):
                return order

            deliverable = _partition_deliverable_items(order, points_before, now)
            _run_delivery_batch(
                account, order, deliverable, now, heartbeat.lease_lost
            )
            obtained_after, confirm_error = _confirm_delivered_items(
                account, order, obtained
            )
            newly_sent_points, estimated_points_after = _compute_delivery_points(
                deliverable, obtained_after, points_before
            )

            # 阶段 3：校验独占租约令牌后锁内原子落库最终交付结果。
            lease_preserved = _finalize_delivery(
                db,
                order,
                lease_token,
                obtained_after,
                confirm_error,
                estimated_points_after,
                now,
            )

            if lease_preserved:
                # 订单事务已原子提交：使用独立短会话乐观扣减本地缓存点数并标脏，交由后台 30 秒窗口回源对账。
                award_service.optimistic_deduct_points(
                    account.steam_id,
                    newly_sent_points,
                    reason="award_order_delivered",
                )
                app_cache.invalidate(tags=("award_showcase",))
            return order
    except Exception as exc:  # noqa: BLE001 - 兜底防止订单永久滞留 delivering
        _handle_delivery_crash(db, order, lease_token, exc)
        raise

def mark_paid(
    db: Session,
    order: AwardOrder,
    payment_reference: str | None,
    *,
    paid_at: datetime | None = None,
    deliver: bool = True,
) -> AwardOrder:
    db.refresh(order)
    if order.status == DELIVERED:
        return order
    if order.status in (REFUNDED, REFUNDING):
        raise SteamServiceError(
            "Order has already been refunded", status_code=409, code="order_refunded"
        )
    if order.status == CANCELLED:
        raise SteamServiceError(
            "Order is not awaiting payment", status_code=409, code="order_cancelled"
        )

    with _locks.acquire(f"order:{order.id}"):
        db.refresh(order)
        if order.status == PENDING_PAYMENT:
            now = utc_now()
            effective_paid_at = ensure_utc(paid_at) if paid_at is not None else now
            grace = timedelta(seconds=config.ALIPAY_LATE_PAYMENT_GRACE_SECONDS)
            if (
                order.expires_at is not None
                and effective_paid_at > ensure_utc(order.expires_at) + grace
            ):
                expired = db.execute(
                    update(AwardOrder)
                    .where(
                        AwardOrder.id == order.id,
                        AwardOrder.status == PENDING_PAYMENT,
                    )
                    .values(
                        status=CANCELLED,
                        expires_at=None,
                        updated_at=now,
                        error="Order has expired",
                    )
                    .execution_options(synchronize_session=False)
                )
                if expired.rowcount == 1:
                    db.commit()
                    db.refresh(order)
                    raise SteamServiceError(
                        "Order has expired", status_code=409, code="order_expired"
                    )
                db.rollback()
                db.refresh(order)
                if order.status == DELIVERED:
                    return order
                if order.status in (REFUNDED, REFUNDING):
                    raise SteamServiceError(
                        "Order has already been refunded",
                        status_code=409,
                        code="order_refunded",
                    )
                if order.status == CANCELLED:
                    raise SteamServiceError(
                        "Order has expired", status_code=409, code="order_expired"
                    )
            else:
                clean_ref = payment_reference[:128] if payment_reference else None
                claimed = db.execute(
                    update(AwardOrder)
                    .where(
                        AwardOrder.id == order.id,
                        AwardOrder.status == PENDING_PAYMENT,
                    )
                    .values(
                        status=PAID,
                        paid_at=effective_paid_at,
                        expires_at=None,
                        updated_at=now,
                        payment_reference=clean_ref,
                        error=None,
                    )
                    .execution_options(synchronize_session=False)
                )
                if claimed.rowcount != 1:
                    db.rollback()
                    db.refresh(order)
                    if order.status == DELIVERED:
                        return order
                    if order.status in (REFUNDED, REFUNDING):
                        raise SteamServiceError(
                            "Order has already been refunded",
                            status_code=409,
                            code="order_refunded",
                        )
                    if order.status == CANCELLED:
                        raise SteamServiceError(
                            "Order is not awaiting payment",
                            status_code=409,
                            code="order_cancelled",
                        )
                else:
                    db.commit()
                    db.refresh(order)
                    award_service.mark_points_dirty(
                        order.provider_steam_id, "award_order_paid", db=db
                    )
                    _publish_order_event(order, events.AWARD_ORDER_PAID)

    if not deliver:
        return order
    if not is_delivery_enabled():
        return record_delivery_disabled(db, order)

    if _async_delivery_enabled():
        if order.status in (PAID, PARTIALLY_DELIVERED, FAILED):
            dispatch_delivery(order, reason="payment_confirmed")
        return order
    return deliver_order(db, order)


def reconcile_order(db: Session, order: AwardOrder) -> AwardOrder:
    """只读对账：锁外查 Steam，锁内更新状态。"""

    if order.status not in (PARTIALLY_DELIVERED, FAILED):
        return order

    account = _require_order_provider(order)
    obtained = award_service.fetch_target_reactions(
        account, order.target_steam_id, force=True
    )
    award_service.update_target_reactions_cache(order.target_steam_id, obtained)
    if not obtained:
        return order

    with _locks.acquire(f"order:{order.id}"):
        db.refresh(order)
        if order.status not in (PARTIALLY_DELIVERED, FAILED):
            return order

        now = utc_now()
        changed = False
        for item in order.items:
            if item.status == ITEM_SENT or item.reactionid not in obtained:
                continue
            item.status = ITEM_SENT
            item.error = None
            item.attempted_at = item.attempted_at or now
            item.sent_at = item.sent_at or now
            changed = True

        if not changed:
            return order

        sent_count = sum(1 for item in order.items if item.status == ITEM_SENT)
        item_count = len(order.items)
        if item_count and sent_count == item_count:
            next_status = DELIVERED
            next_delivered_at = now
            next_error = None
        else:
            next_status = PARTIALLY_DELIVERED
            next_delivered_at = order.delivered_at
            next_error = (
                f"{item_count - sent_count} of {item_count} community awards could not "
                f"be delivered (up to {_delivery_attempt_limit()} attempts each); "
                "retry to resend or refund them"
            )

        # 条件 UPDATE 落库对账状态，绝不覆盖并发退款写入的 refunding/refunded 或 delivering。
        updated = db.execute(
            update(AwardOrder)
            .where(
                AwardOrder.id == order.id,
                AwardOrder.status.in_((PARTIALLY_DELIVERED, FAILED)),
            )
            .values(
                status=next_status,
                delivered_at=next_delivered_at,
                expires_at=None,
                error=next_error,
                updated_at=now,
            )
            .execution_options(synchronize_session=False)
        )
        if updated.rowcount != 1:
            db.rollback()
            db.refresh(order)
            logger.warning(
                "Award order %s reconcile skipped writeback because status changed concurrently to %s",
                order.id,
                order.status,
            )
            return order
        db.commit()
        db.refresh(order)
        _publish_delivery_event(order, error=(order.error or "")[:200] or None)
        return order


def reconcile_incomplete_orders(
    db: Session, orders: list[AwardOrder]
) -> list[AwardOrder]:
    """订单列表的轻量对账：按 (provider, target) 通过 TieredCache 节流 30 秒。"""

    for order in orders:
        if order.status not in (PARTIALLY_DELIVERED, FAILED):
            continue
        cache_key = (
            f"award:reconcile:{order.provider_steam_id or ''}:{order.target_steam_id or ''}"
        )
        if app_cache.get(cache_key) is not None:
            continue
        app_cache.set(cache_key, True, ttl=RECONCILE_INTERVAL_SECONDS)
        try:
            reconcile_order(db, order)
        except SteamServiceError as exc:
            logger.info("Award order %s reconcile skipped: %s", order.id, exc.detail)
        except Exception:  # noqa: BLE001
            logger.exception("Award order %s reconcile failed", order.id)
            db.rollback()
    return orders


def get_order(db: Session, user_id: int, order_id: int) -> AwardOrder:
    order = db.get(AwardOrder, order_id)
    if order is None or order.user_id != user_id:
        raise SteamServiceError("Order not found", status_code=404)
    return order


def list_orders(db: Session, user_id: int) -> list[AwardOrder]:
    orders = list(
        db.scalars(
            select(AwardOrder)
            .where(AwardOrder.user_id == user_id)
            .order_by(AwardOrder.id.desc())
        ).all()
    )
    return reconcile_incomplete_orders(db, orders)


def retry_delivery(db: Session, user_id: int, order_id: int) -> AwardOrder:
    order = get_order(db, user_id, order_id)
    if not is_delivery_enabled():
        record_delivery_disabled(db, order)
        raise SteamServiceError(
            _DELIVERY_DISABLED_ERROR,
            status_code=409,
            code="award_delivery_disabled",
        )
    with _locks.acquire(f"order:{order.id}"):
        db.refresh(order)
        now = utc_now()
        if order.status == DELIVERING and not _is_stale_delivering(order, now):
            raise SteamServiceError(
                "Order delivery is already in progress",
                status_code=409,
                code="delivery_in_progress",
            )
        if order.status not in (PAID, DELIVERING, PARTIALLY_DELIVERED, FAILED):
            raise SteamServiceError(
                "Order is not in a deliverable state", status_code=409
            )
        if _async_delivery_enabled():
            stale_before = now - timedelta(seconds=STEAM_AWARD_DELIVERY_STALE_SECONDS)
            # 条件 UPDATE 切回 paid，绝不覆盖并发退款写入的 refunding / refunded 或在途 delivering。
            reset = db.execute(
                update(AwardOrder)
                .where(
                    AwardOrder.id == order.id,
                    or_(
                        AwardOrder.status.in_((PAID, PARTIALLY_DELIVERED, FAILED)),
                        and_(
                            AwardOrder.status == DELIVERING,
                            AwardOrder.updated_at <= stale_before,
                        ),
                    ),
                )
                .values(
                    status=PAID,
                    delivery_lease_token=None,
                    error=None,
                    updated_at=now,
                )
                .execution_options(synchronize_session=False)
            )
            if reset.rowcount != 1:
                db.rollback()
                db.refresh(order)
                raise SteamServiceError(
                    "Order is not in a deliverable state", status_code=409
                )
            db.commit()
            db.refresh(order)
            dispatch_delivery(order, reason="manual_retry")
            return order
    return deliver_order(db, order)


def recover_pending_deliveries(db: Session, *, limit: int = 5) -> int:
    """后台补偿扫描：把滞留的 paid / 超时 delivering 奖励订单投递到本地履约线程池。"""

    if not is_delivery_enabled():
        return 0

    now = utc_now()
    paid_before = now - timedelta(seconds=_PAID_RECOVERY_GRACE_SECONDS)
    stale_before = now - timedelta(seconds=STEAM_AWARD_DELIVERY_STALE_SECONDS)

    orders = list(
        db.scalars(
            select(AwardOrder)
            .where(
                or_(
                    and_(
                        AwardOrder.status == PAID,
                        AwardOrder.updated_at <= paid_before,
                    ),
                    and_(
                        AwardOrder.status == DELIVERING,
                        AwardOrder.updated_at <= stale_before,
                    ),
                )
            )
            .order_by(AwardOrder.updated_at)
            .limit(limit)
        ).all()
    )
    dispatched = 0
    for order in orders:
        if submit_local_delivery(order.id):
            dispatched += 1
    return dispatched


def cancel_order(db: Session, user_id: int, order_id: int) -> AwardOrder:
    order = get_order(db, user_id, order_id)
    if order.status != PENDING_PAYMENT:
        raise SteamServiceError("Order is not awaiting payment", status_code=409)

    with _locks.acquire(f"order:{order.id}"):
        now = utc_now()
        cancelled = db.execute(
            update(AwardOrder)
            .where(
                AwardOrder.id == order.id,
                AwardOrder.user_id == user_id,
                AwardOrder.status == PENDING_PAYMENT,
            )
            .values(
                status=CANCELLED,
                expires_at=None,
                updated_at=now,
                error=None,
            )
            .execution_options(synchronize_session=False)
        )
        if cancelled.rowcount != 1:
            db.rollback()
            db.refresh(order)
            raise SteamServiceError("Order is not awaiting payment", status_code=409)
        db.commit()
        db.refresh(order)
        award_service.mark_points_dirty(
            order.provider_steam_id, "award_order_cancelled", db=db
        )
        app_cache.invalidate(tags=("award_showcase",))
        _publish_order_event(order, events.AWARD_ORDER_CANCELLED)
        payment_lifecycle.enqueue_alipay_trade_close(
            "award", order, reason="user_cancel"
        )
        return order


def cancel_pending_orders_for_user(db: Session, user_id: int) -> int:
    """解绑 Steam 时取消该用户尚未支付的社区奖励订单，立即释放占用的服务账号点数。"""

    pending = list(
        db.scalars(
            select(AwardOrder).where(
                AwardOrder.user_id == user_id,
                AwardOrder.status == PENDING_PAYMENT,
            )
        ).all()
    )
    if not pending:
        return 0

    now = utc_now()
    actually_cancelled: list[AwardOrder] = []
    for order in pending:
        with _locks.acquire(f"order:{order.id}"):
            res = db.execute(
                update(AwardOrder)
                .where(
                    AwardOrder.id == order.id,
                    AwardOrder.user_id == user_id,
                    AwardOrder.status == PENDING_PAYMENT,
                )
                .values(
                    status=CANCELLED,
                    expires_at=None,
                    updated_at=now,
                    error="Steam account was unbound",
                )
                .execution_options(synchronize_session=False)
            )
            if res.rowcount == 1:
                db.commit()
                db.refresh(order)
                actually_cancelled.append(order)
            else:
                db.rollback()

    if not actually_cancelled:
        return 0
    for pid in {o.provider_steam_id for o in actually_cancelled if o.provider_steam_id}:
        award_service.mark_points_dirty(pid, "award_order_unbound", db=db)
    app_cache.invalidate(tags=("award_showcase",))
    for order in actually_cancelled:
        _publish_order_event(
            order, events.AWARD_ORDER_CANCELLED, reason="steam_unbound"
        )
        payment_lifecycle.enqueue_alipay_trade_close(
            "award", order, reason="steam_unbound"
        )
    return len(actually_cancelled)


def expire_pending_orders(db: Session, user_id: int | None = None) -> int:
    """取消超时未支付订单并释放点数占用（统一订单级锁 + 条件 UPDATE 防覆盖已支付订单）。"""

    now = utc_now()
    statement = select(AwardOrder).where(AwardOrder.status == PENDING_PAYMENT)
    if user_id is not None:
        statement = statement.where(AwardOrder.user_id == user_id)

    candidates = [
        order
        for order in db.scalars(statement).all()
        if order.expires_at is None or ensure_utc(order.expires_at) <= now
    ]
    if not candidates:
        return 0

    actually_expired: list[AwardOrder] = []
    for order in candidates:
        with _locks.acquire(f"order:{order.id}"):
            res = db.execute(
                update(AwardOrder)
                .where(
                    AwardOrder.id == order.id,
                    AwardOrder.status == PENDING_PAYMENT,
                )
                .values(
                    status=CANCELLED,
                    expires_at=None,
                    updated_at=now,
                    error="Order has expired",
                )
                .execution_options(synchronize_session=False)
            )
            if res.rowcount == 1:
                db.commit()
                db.refresh(order)
                actually_expired.append(order)
            else:
                db.rollback()

    if not actually_expired:
        return 0
    for pid in {o.provider_steam_id for o in actually_expired if o.provider_steam_id}:
        award_service.mark_points_dirty(pid, "award_order_expired", db=db)
    app_cache.invalidate(tags=("award_showcase",))
    for order in actually_expired:
        _publish_order_event(
            order, events.AWARD_ORDER_CANCELLED, reason="expired"
        )
        payment_lifecycle.enqueue_alipay_trade_close(
            "award", order, reason="expired"
        )
    return len(actually_expired)
