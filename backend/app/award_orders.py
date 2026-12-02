"""Steam 社区奖励订单：定价、下单、点数占用与逐项交付。

基于框架层改造：
- `TieredCache` 托管公开目录（SWR + 标签失效）、玩家资料缓存与对账节流
- `StripedLock` 按 provider / user / order 分段加锁，且所有外部 Steam HTTP 均在锁外执行
- 多服务账号点数并行拉取、下单仅刷新所选单账号点数、点数占用合并为单条 GROUP BY SQL
"""

from collections import deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, as_completed, wait
from datetime import timedelta
import logging
import threading
import time

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

import app.award_service as award_service
import app.avatar_store as avatar_store
import app.steam_service as steam_service
from app import events
from app.config import (
    STEAM_AWARD_DELIVERY_CONCURRENCY,
    STEAM_AWARD_DELIVERY_RETRIES,
    STEAM_AWARD_DELIVERY_STALE_SECONDS,
    STEAM_AWARD_DELIVERY_WORKERS,
    STEAM_AWARD_ORDER_HOLD_SECONDS,
)
from app.framework.cache import app_cache
from app.framework.locks import StripedLock
from app.models import AwardOrder, AwardOrderItem, AwardPricing, SteamAccount
from app.security import ensure_utc, utc_now
from app.steam_service import SteamServiceError

logger = logging.getLogger(__name__)

PRODUCT_KEY = "community_award_set"

PENDING_PAYMENT = "pending_payment"
PAID = "paid"
DELIVERING = "delivering"
DELIVERED = "delivered"
PARTIALLY_DELIVERED = "partially_delivered"
FAILED = "failed"
CANCELLED = "cancelled"

ITEM_PENDING = "pending"
ITEM_SENT = "sent"
ITEM_FAILED = "failed"

INCOMPLETE_STATUSES = (
    PENDING_PAYMENT,
    PAID,
    DELIVERING,
    PARTIALLY_DELIVERED,
    FAILED,
)
TERMINAL_STATUSES = (DELIVERED, CANCELLED)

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
_AVATAR_CACHE_TTL_SECONDS = 3600.0

# 细粒度分段锁：仅保护数据库状态变更，严禁在锁内执行慢速外部 HTTP。
_locks = StripedLock(stripes=64)

_PROVIDER_REASON_MESSAGES = {
    "target_is_provider": "The target Steam account cannot be its own service account",
    "insufficient_points": "The selected service account does not have enough Steam points",
    "cookie_expired": "The service account cookie is invalid or expired",
    "points_unavailable": "Steam points are unavailable for the selected service account",
}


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


# --- 玩家与服务账号资料 ---


def _profile_from_summary(summary: dict) -> dict[str, str | None]:
    avatar = (
        summary.get("avatarfull")
        or summary.get("avatarmedium")
        or summary.get("avatar")
    )
    name = summary.get("personaname")
    return {
        "avatar_url": str(avatar) if avatar else None,
        "personaname": str(name) if name else None,
    }


def _fetch_summaries_with_keys(
    kind: str,
    steam_ids: list[str],
    api_keys: dict[str, str] | None = None,
) -> dict[str, dict]:
    """按账号配置的 api-key（缺省回落全局 STEAM_API_KEY）批量读取玩家资料。"""

    global_key = steam_service.STEAM_API_KEY
    grouped: dict[str, list[str]] = {}
    for steam_id in steam_ids:
        key = ((api_keys or {}).get(steam_id) or "").strip() or global_key
        if key:
            grouped.setdefault(key, []).append(steam_id)

    summaries: dict[str, dict] = {}
    fallback_ids: list[str] = []
    for key, ids in grouped.items():
        try:
            fetched = steam_service.fetch_player_summaries(ids, api_key=key)
        except SteamServiceError as exc:
            logger.info("Reading %s profiles failed: %s", kind, exc.detail)
            if global_key and key != global_key:
                fallback_ids.extend(ids)
            continue
        summaries.update(fetched)
        if global_key and key != global_key:
            fallback_ids.extend(sid for sid in ids if sid not in fetched)

    if fallback_ids and global_key:
        try:
            summaries.update(
                steam_service.fetch_player_summaries(fallback_ids, api_key=global_key)
            )
        except SteamServiceError as exc:
            logger.info("Reading %s profiles with fallback key failed: %s", kind, exc.detail)

    return summaries


def _profiles(
    kind: str,
    steam_ids: list[str],
    *,
    api_keys: dict[str, str] | None = None,
) -> dict[str, dict[str, str | None]]:
    """读取玩家资料（头像 + 昵称），先查多级缓存，缺失时批量回源。"""

    result: dict[str, dict[str, str | None]] = {}
    missing: list[str] = []

    for steam_id in dict.fromkeys(steam_ids):
        cached = app_cache.get(f"profile:{kind}:{steam_id}")
        if isinstance(cached, dict):
            result[steam_id] = dict(cached)
        else:
            missing.append(steam_id)

    if missing:
        summaries = _fetch_summaries_with_keys(kind, missing, api_keys=api_keys)
        for steam_id in missing:
            summary = summaries.get(steam_id)
            if summary:
                profile = _profile_from_summary(summary)
                app_cache.set(
                    f"profile:{kind}:{steam_id}",
                    profile,
                    ttl=_AVATAR_CACHE_TTL_SECONDS,
                    use_redis=True,
                )
                result[steam_id] = dict(profile)
            else:
                result[steam_id] = {
                    "avatar_url": avatar_store.cached_url(kind, steam_id),
                    "personaname": avatar_store.cached_name(kind, steam_id),
                }

    return result


def _remember_profile(
    kind: str,
    steam_id: str,
    summary: dict,
    *,
    name: str | None = None,
) -> dict[str, str | None]:
    """写入缓存并触发非阻塞头像本地化（绝不阻塞请求主路径）。"""

    profile = _profile_from_summary(summary)
    app_cache.set(
        f"profile:{kind}:{steam_id}",
        profile,
        ttl=_AVATAR_CACHE_TTL_SECONDS,
        use_redis=True,
    )
    resolved_name = name or profile.get("personaname")
    avatar_store.save_name(kind, steam_id, resolved_name)
    profile["avatar_url"] = avatar_store.localize_url(
        kind,
        steam_id,
        profile.get("avatar_url"),
        resolved_name,
    )
    return profile


def _provider_profiles(
    accounts: list[award_service.AwardProvider],
) -> dict[str, dict[str, str | None]]:
    api_keys = {
        account.steam_id: account.api_key
        for account in accounts
        if account.api_key
    }
    profiles = _profiles(
        avatar_store.KIND_PROVIDERS,
        [account.steam_id for account in accounts],
        api_keys=api_keys,
    )
    for account in accounts:
        profile = profiles.setdefault(
            account.steam_id, {"avatar_url": None, "personaname": None}
        )
        if not profile.get("personaname"):
            cached_name = avatar_store.cached_name(
                avatar_store.KIND_PROVIDERS, account.steam_id
            )
            if cached_name:
                profile["personaname"] = cached_name
        resolved_name = account.nickname or profile.get("personaname")
        avatar_store.save_name(
            avatar_store.KIND_PROVIDERS, account.steam_id, resolved_name
        )
        source_avatar = profile.get("avatar_url")
        if source_avatar and source_avatar.startswith(f"{avatar_store.PUBLIC_BASE}/"):
            profile["avatar_url"] = source_avatar
        else:
            profile["avatar_url"] = avatar_store.localize_url(
                avatar_store.KIND_PROVIDERS,
                account.steam_id,
                source_avatar,
                resolved_name,
            ) or avatar_store.cached_url(avatar_store.KIND_PROVIDERS, account.steam_id)
    return profiles


def resolve_service_profile(steam_id: str | None) -> dict[str, str | None]:
    """读取单个服务账号的 Steam 昵称与头像（供好友/游戏模块复用）。"""

    if not steam_id:
        return {"personaname": None, "avatar_url": None}
    account_key = award_service.provider_api_key(steam_id)
    api_keys = {steam_id: account_key} if account_key else None
    profiles = _profiles(avatar_store.KIND_PROVIDERS, [steam_id], api_keys=api_keys)
    profile = profiles.get(steam_id) or {"avatar_url": None, "personaname": None}
    name = profile.get("personaname") or avatar_store.cached_name(
        avatar_store.KIND_PROVIDERS, steam_id
    )
    avatar_store.save_name(avatar_store.KIND_PROVIDERS, steam_id, name)
    source_avatar = profile.get("avatar_url")
    if source_avatar and source_avatar.startswith(f"{avatar_store.PUBLIC_BASE}/"):
        avatar_url = source_avatar
    else:
        avatar_url = avatar_store.localize_url(
            avatar_store.KIND_PROVIDERS,
            steam_id,
            source_avatar,
            name,
        ) or avatar_store.cached_url(avatar_store.KIND_PROVIDERS, steam_id)
    return {"personaname": name, "avatar_url": avatar_url}


def _avatar_of(profiles: dict[str, dict[str, str | None]], steam_id: str) -> str | None:
    return profiles.get(steam_id, {}).get("avatar_url")


def _nickname_of(
    account: award_service.AwardProvider,
    profiles: dict[str, dict[str, str | None]],
) -> str | None:
    return account.nickname or profiles.get(account.steam_id, {}).get("personaname")


def _currency_symbol(currency: str) -> str:
    return {"CNY": "¥", "USD": "$", "EUR": "€", "GBP": "£", "JPY": "¥"}.get(
        currency, f"{currency} "
    )


def format_price(cents: int, currency: str) -> str:
    return f"{_currency_symbol(currency)}{cents / 100:.2f}".strip()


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
        free_mode=True,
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
    free_mode: bool | None = None,
    price_cents_per_1000_points: int | None = None,
    currency: str | None = None,
) -> AwardPricing:
    pricing = ensure_pricing(db)
    if free_mode is not None:
        pricing.free_mode = bool(free_mode)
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
    # 改价/切免费模式后立即失效公开目录快照，避免最长 5 分钟价格不一致。
    app_cache.invalidate(tags=(_PRICING_CACHE_TAG,))
    return pricing


def is_free_mode(db: Session) -> bool:
    return bool(ensure_pricing(db).free_mode)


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
    return (
        db.scalar(
            select(AwardOrder.id).where(
                AwardOrder.user_id == user_id,
                AwardOrder.status.in_(INCOMPLETE_STATUSES),
            )
        )
        is not None
    )


# --- 并行上游读取助手 ---


def _require_binding(db: Session, user_id: int) -> SteamAccount:
    binding = db.get(SteamAccount, user_id)
    if binding is None:
        raise SteamServiceError("Bind a Steam account first", status_code=409)
    return binding


def _require_public_profile(target_steam_id: str) -> dict:
    summaries = steam_service.fetch_player_summaries([target_steam_id])
    summary = summaries.get(target_steam_id)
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


def _read_awards_catalog(accounts: list[award_service.AwardProvider]) -> list[dict]:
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
    accounts: list[award_service.AwardProvider], target_steam_id: str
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
    accounts: list[award_service.AwardProvider], *, force: bool = False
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

    def _one(acc: award_service.AwardProvider) -> tuple[str, int | None, SteamServiceError | None]:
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

    binding = _require_binding(db, user_id)
    accounts = award_service.list_provider_accounts()
    account_ids = [account.steam_id for account in accounts]

    # 先拉取用户公开资料，再并行拉取目标已得奖励、服务账号资料与各账号点数。
    summary = _require_public_profile(binding.steam_id)
    target_profile = _remember_profile(
        avatar_store.KIND_USERS,
        binding.steam_id,
        summary,
        name=summary.get("personaname"),
    )

    with ThreadPoolExecutor(max_workers=3, thread_name_prefix="award-offer") as pool:
        f_awards = pool.submit(_read_target_awards, accounts, binding.steam_id)
        f_profiles = pool.submit(_provider_profiles, accounts)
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
    price_cents = 0 if pricing.free_mode else list_price_cents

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
            "free_mode": bool(pricing.free_mode),
            "currency": pricing.currency,
            "price_cents_per_1000_points": pricing.price_cents_per_1000_points,
            "updated_at": pricing.updated_at,
        },
        "free_mode": bool(pricing.free_mode),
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
    accounts = award_service.list_provider_accounts()
    account_ids = [account.steam_id for account in accounts]

    with ThreadPoolExecutor(max_workers=3, thread_name_prefix="award-show") as pool:
        f_awards = pool.submit(_read_awards_catalog, accounts)
        f_profiles = pool.submit(_provider_profiles, accounts)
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
            "free_mode": bool(pricing.free_mode),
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
    from app.database import SessionLocal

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


def create_order(
    db: Session,
    user_id: int,
    provider_steam_id: str,
    reactionids: list[str],
) -> AwardOrder:
    """复核所选单个服务账号条件后创建订单；锁外完成全部 Steam 回源，锁内仅做 DB 落库。"""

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

    binding = _require_binding(db, user_id)
    account = award_service.find_provider(provider_steam_id)
    if account is None:
        raise SteamServiceError(
            "The selected service account is not enabled",
            status_code=409,
            code="provider_not_enabled",
        )
    if account.steam_id == binding.steam_id:
        raise _provider_error("target_is_provider")

    # 锁外并行复核：目标资料、目录（已缓存）、目标已得奖励、仅所选 1 个服务账号的实时点数。
    summary = _require_public_profile(binding.steam_id)
    _remember_profile(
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
        f_points = pool.submit(award_service.fetch_points, account, force=True)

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

    provider_nickname = (
        account.nickname
        or avatar_store.cached_name(avatar_store.KIND_PROVIDERS, account.steam_id)
    )

    # 锁内仅执行 DB 原子校验与落库（毫秒级，且只锁当前用户与当前服务账号）。
    with _locks.acquire_many(f"user:{user_id}", f"provider:{account.steam_id}"):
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
        if points - reserved < required_points:
            raise _provider_error("insufficient_points")

        if _has_incomplete_order(db, user_id):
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
        price_cents = 0 if pricing.free_mode else list_price_cents

        order = AwardOrder(
            user_id=user_id,
            provider_steam_id=account.steam_id,
            provider_nickname=(provider_nickname or "")[:128] or None,
            target_steam_id=binding.steam_id,
            target_personaname=(summary.get("personaname") or "")[:128] or None,
            currency=pricing.currency,
            price_cents=price_cents,
            list_price_cents=list_price_cents,
            price_formatted=format_price(price_cents, pricing.currency),
            required_points=required_points,
            free_mode=bool(pricing.free_mode),
            status=PENDING_PAYMENT,
            points_before=points,
            created_at=now,
            updated_at=now,
        )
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

        if order.free_mode:
            order.status = PAID
            order.paid_at = now
            order.expires_at = None
            order.payment_reference = "free_mode"
        else:
            order.expires_at = now + timedelta(seconds=STEAM_AWARD_ORDER_HOLD_SECONDS)

        db.commit()
        db.refresh(order)
        _publish_order_event(order, events.AWARD_ORDER_CREATED)
        if order.free_mode:
            _publish_order_event(order, events.AWARD_ORDER_PAID, reason="free_mode")

    if order.free_mode:
        if _async_delivery_enabled():
            dispatch_delivery(order, reason="free_mode")
            return order
        return deliver_order(db, order)
    return order


def _async_delivery_enabled() -> bool:
    from app.config import STEAM_AWARD_ASYNC_DELIVERY

    return bool(STEAM_AWARD_ASYNC_DELIVERY)


def _get_delivery_executor() -> ThreadPoolExecutor:
    global _delivery_executor
    with _delivery_executor_lock:
        if _delivery_executor is None:
            _delivery_executor = ThreadPoolExecutor(
                max_workers=max(1, STEAM_AWARD_DELIVERY_WORKERS),
                thread_name_prefix="award-fulfill",
            )
        return _delivery_executor


def _run_delivery_task(order_id: int) -> None:
    try:
        deliver_order_by_id(order_id)
    finally:
        with _delivery_executor_lock:
            _inflight_order_ids.discard(order_id)


def submit_local_delivery(order_id: int) -> bool:
    """投递订单到本地有界履约线程池（同订单去重，不阻塞 HTTP 线程）。"""

    with _delivery_executor_lock:
        if order_id in _inflight_order_ids:
            return False
        _inflight_order_ids.add(order_id)
        if _delivery_executor is None:
            executor = ThreadPoolExecutor(
                max_workers=max(1, STEAM_AWARD_DELIVERY_WORKERS),
                thread_name_prefix="award-fulfill",
            )
            globals()["_delivery_executor"] = executor
        else:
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


def _incomplete_status(order: AwardOrder) -> str:
    sent_count = sum(1 for item in order.items if item.status == ITEM_SENT)
    if sent_count and sent_count == len(order.items):
        return DELIVERED
    return PARTIALLY_DELIVERED if sent_count else FAILED


def _delivery_provider(order: AwardOrder) -> award_service.AwardProvider:
    try:
        account = award_service.find_provider(order.provider_steam_id)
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
    account: "award_service.AwardProvider",
    target_steam_id: str,
    items: list[AwardOrderItem],
    now,
) -> tuple[int, int]:
    """并发交付：最多 N 个 AddReaction 在飞，失败项按配置重试。"""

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
            while pending and len(inflight) < workers:
                item = pending.popleft()
                attempts[id(item)] += 1
                calls += 1
                item.attempted_at = now
                inflight[pool.submit(_call, item)] = item

            done, _ = wait(list(inflight), return_when=FIRST_COMPLETED)
            for future in done:
                item = inflight.pop(future)
                error = future.result()
                if error is None:
                    item.status = ITEM_PENDING
                    item.error = None
                    continue
                if attempts[id(item)] < limit:
                    pending.append(item)
                    continue
                item.status = ITEM_FAILED
                item.error = (
                    f"{error} (failed after {attempts[id(item)]} attempts)"
                )[:500]

    failed = sum(1 for item in items if item.status == ITEM_FAILED)
    return calls, failed


def _confirm_reactions(
    account: "award_service.AwardProvider",
    target_steam_id: str,
    expected: set[str],
) -> tuple[set[str], str | None]:
    seen: set[str] = set()
    last_error: str | None = None
    for attempt in range(CONFIRM_ATTEMPTS):
        try:
            seen |= award_service.fetch_target_reactions(account, target_steam_id)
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


def _claim_delivery(db: Session, order_id: int) -> bool:
    """原子领取订单交付权（跨进程安全：backend 与 Kafka worker 互斥，防止重复 AddReaction）。"""

    now = utc_now()
    stale_before = now - timedelta(seconds=STEAM_AWARD_DELIVERY_STALE_SECONDS)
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
        .values(status=DELIVERING, updated_at=now)
        .execution_options(synchronize_session=False)
    )
    if claimed.rowcount != 1:
        db.rollback()
        return False
    db.commit()
    return True


def deliver_order_by_id(order_id: int) -> AwardOrder | None:
    """供 Kafka Worker 或本地后台线程池调用的独立会话交付入口。"""

    from app.database import SessionLocal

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


def deliver_order(db: Session, order: AwardOrder) -> AwardOrder:
    """原子声明 `delivering` 后锁外执行全部 Steam HTTP 交付；跨进程防并发重复赠送。"""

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

        if not _claim_delivery(db, order.id):
            db.refresh(order)
            return order
        db.refresh(order)

    now = utc_now()
    try:
        try:
            account = _delivery_provider(order)
        except SteamServiceError as exc:
            with _locks.acquire(f"order:{order.id}"):
                order.status = _incomplete_status(order)
                _set_error(order, exc.detail, now)
                db.commit()
                db.refresh(order)
                _publish_delivery_event(order, error=exc.detail[:200])
                return order

        try:
            points_before = award_service.fetch_points(account, force=True)
            obtained = award_service.fetch_target_reactions(
                account, order.target_steam_id
            )
        except SteamServiceError as exc:
            with _locks.acquire(f"order:{order.id}"):
                order.status = _incomplete_status(order)
                _set_error(order, exc.detail, now)
                db.commit()
                db.refresh(order)
                _publish_delivery_event(order, error=exc.detail[:200])
                return order

        # 交付前对账：目标已经获得的奖励直接记为 sent，绝不重复赠送。
        with _locks.acquire(f"order:{order.id}"):
            order.points_before = points_before
            for item in order.items:
                if item.status == ITEM_SENT:
                    continue
                if item.reactionid in obtained:
                    item.status = ITEM_SENT
                    item.error = None
                    item.attempted_at = item.attempted_at or now
                    item.sent_at = item.sent_at or now
            db.commit()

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

        calls, failed = _run_delivery_pool(
            account, order.target_steam_id, deliverable, now
        )
        logger.info(
            "Award delivery order %s: %d items, %d AddReaction calls, %d failed",
            order.id,
            len(deliverable),
            calls,
            failed,
        )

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

        points_after: int | None = None
        try:
            points_after = award_service.fetch_points(account, force=True)
        except SteamServiceError as exc:
            logger.info("Reading points after award delivery failed: %s", exc.detail)

        # 阶段 3：锁内原子落库最终交付结果。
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

            if points_after is not None:
                order.points_after = points_after
            elif order.points_before is not None:
                spent = sum(
                    item.points_cost
                    for item in order.items
                    if item.status == ITEM_SENT
                )
                order.points_after = max(order.points_before - spent, 0)

            sent_count = sum(1 for item in order.items if item.status == ITEM_SENT)
            item_count = len(order.items)
            done_at = utc_now()
            order.updated_at = done_at
            order.expires_at = None
            if item_count and sent_count == item_count:
                order.status = DELIVERED
                order.delivered_at = done_at
                order.error = None
            elif sent_count:
                order.status = PARTIALLY_DELIVERED
                order.error = (
                    f"{item_count - sent_count} of {item_count} community awards could not "
                    f"be delivered (up to {_delivery_attempt_limit()} attempts each); "
                    "retry to resend or refund them"
                )
            else:
                order.status = FAILED
                order.error = (
                    f"All {item_count} community awards failed after up to "
                    f"{_delivery_attempt_limit()} attempts; retry to resend or refund them"
                )

            db.commit()
            db.refresh(order)
            _publish_delivery_event(order, error=(order.error or "")[:200] or None)
            return order
    except Exception as exc:  # noqa: BLE001 - 兜底防止订单永久滞留 delivering
        logger.exception("Award delivery crashed for order %s", order.id)
        with _locks.acquire(f"order:{order.id}"):
            db.rollback()
            db.refresh(order)
            if order.status == DELIVERING:
                order.status = _incomplete_status(order)
                _set_error(
                    order,
                    f"Community award delivery failed unexpectedly ({type(exc).__name__})",
                    utc_now(),
                )
                db.commit()
                db.refresh(order)
                _publish_delivery_event(order, error=(order.error or "")[:200] or None)
        raise


def mark_paid(
    db: Session, order: AwardOrder, payment_reference: str | None
) -> AwardOrder:
    if order.status == DELIVERED:
        return order
    if order.status == CANCELLED:
        raise SteamServiceError("Order is not awaiting payment", status_code=409)

    with _locks.acquire(f"order:{order.id}"):
        db.refresh(order)
        if order.status == PENDING_PAYMENT:
            now = utc_now()
            if order.expires_at is not None and ensure_utc(order.expires_at) <= now:
                order.status = CANCELLED
                order.expires_at = None
                order.updated_at = now
                _set_error(order, "Order has expired", now)
                db.commit()
                raise SteamServiceError(
                    "Order has expired", status_code=409, code="order_expired"
                )
            order.status = PAID
            order.paid_at = now
            order.expires_at = None
            order.updated_at = now
            order.payment_reference = (
                payment_reference[:128] if payment_reference else None
            )
            order.error = None
            db.commit()
            db.refresh(order)
            _publish_order_event(order, events.AWARD_ORDER_PAID)

    if _async_delivery_enabled():
        if order.status in (PAID, PARTIALLY_DELIVERED, FAILED):
            dispatch_delivery(order, reason="payment_confirmed")
        return order
    return deliver_order(db, order)


def reconcile_order(db: Session, order: AwardOrder) -> AwardOrder:
    """只读对账：锁外查 Steam，锁内更新状态。"""

    if order.status not in (PARTIALLY_DELIVERED, FAILED):
        return order

    account = _delivery_provider(order)
    obtained = award_service.fetch_target_reactions(account, order.target_steam_id)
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
        order.updated_at = now
        order.expires_at = None
        if item_count and sent_count == item_count:
            order.status = DELIVERED
            order.delivered_at = now
            order.error = None
        else:
            order.status = PARTIALLY_DELIVERED
            order.error = (
                f"{item_count - sent_count} of {item_count} community awards could not "
                f"be delivered (up to {_delivery_attempt_limit()} attempts each); "
                "retry to resend or refund them"
            )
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
            order.status = PAID
            order.error = None
            order.updated_at = now
            db.commit()
            db.refresh(order)
            dispatch_delivery(order, reason="manual_retry")
            return order
    return deliver_order(db, order)


def recover_pending_deliveries(db: Session, *, limit: int = 5) -> int:
    """后台补偿扫描：把滞留的 paid / 超时 delivering 奖励订单投递到本地履约线程池。"""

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
        db.refresh(order)
        if order.status != PENDING_PAYMENT:
            raise SteamServiceError("Order is not awaiting payment", status_code=409)
        now = utc_now()
        order.status = CANCELLED
        order.expires_at = None
        order.updated_at = now
        order.error = None
        db.commit()
        db.refresh(order)
        _publish_order_event(order, events.AWARD_ORDER_CANCELLED)
        return order


def cancel_pending_orders_for_user(db: Session, user_id: int) -> int:
    """解绑 Steam 时取消该用户尚未支付的社区奖励订单，立即释放占用的服务账号点数。"""

    with _locks.acquire(f"user:{user_id}"):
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
        for order in pending:
            order.status = CANCELLED
            order.expires_at = None
            order.updated_at = now
            _set_error(order, "Steam account was unbound", now)
        db.commit()
        for order in pending:
            _publish_order_event(
                order, events.AWARD_ORDER_CANCELLED, reason="steam_unbound"
            )
        return len(pending)


def expire_pending_orders(db: Session, user_id: int | None = None) -> int:
    """取消超时未支付订单并释放点数占用。"""

    lock_key = f"user:{user_id}" if user_id is not None else "award:expire_all"
    with _locks.acquire(lock_key):
        now = utc_now()
        statement = select(AwardOrder).where(AwardOrder.status == PENDING_PAYMENT)
        if user_id is not None:
            statement = statement.where(AwardOrder.user_id == user_id)

        expired = [
            order
            for order in db.scalars(statement).all()
            if order.expires_at is None or ensure_utc(order.expires_at) <= now
        ]
        if not expired:
            return 0

        for order in expired:
            order.status = CANCELLED
            order.expires_at = None
            order.updated_at = now
            _set_error(order, "Order has expired", now)
        db.commit()
        for order in expired:
            _publish_order_event(
                order, events.AWARD_ORDER_CANCELLED, reason="expired"
            )
        return len(expired)
