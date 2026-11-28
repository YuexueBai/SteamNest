"""Steam 社区奖励订单：定价、下单、点数占用与逐项交付。

奖励由服务账号使用 Steam 点数（loyalty points）赠送，AddReaction 不可撤销。
因此交付以「回查 GetReactions 确认」为准，而不是以接口返回值为准；失败项可以重试，
重试前先对账，避免重复赠送。
"""

import copy
import logging
import threading
import time
from collections import deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import timedelta

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

import app.award_service as award_service
import app.steam_service as steam_service
from app import events
from app.config import (
    STEAM_AWARD_DELIVERY_CONCURRENCY,
    STEAM_AWARD_DELIVERY_RETRIES,
    STEAM_AWARD_ORDER_HOLD_SECONDS,
)
from app.models import AwardOrder, AwardOrderItem, AwardPricing, SteamAccount
from app.security import ensure_utc, utc_now
from app.steam_service import SteamServiceError

logger = logging.getLogger(__name__)

PRODUCT_KEY = "community_award_set"

PENDING_PAYMENT = "pending_payment"
PAID = "paid"
DELIVERED = "delivered"
PARTIALLY_DELIVERED = "partially_delivered"
FAILED = "failed"
CANCELLED = "cancelled"

ITEM_PENDING = "pending"
ITEM_SENT = "sent"
ITEM_FAILED = "failed"

INCOMPLETE_STATUSES = (PENDING_PAYMENT, PAID, PARTIALLY_DELIVERED, FAILED)
TERMINAL_STATUSES = (DELIVERED, CANCELLED)

# 下单、交付与过期释放共享同一把进程内锁；当前按单进程部署。
_lock = threading.RLock()


def _publish_order_event(order: AwardOrder, event_type: str, **extra: object) -> None:
    """发布奖励订单领域事件；Kafka 未配置/不可用时自动降级。"""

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
    """按最终状态选择 delivered / partially_delivered / failed 事件。"""

    event_type = {
        DELIVERED: events.AWARD_ORDER_DELIVERED,
        PARTIALLY_DELIVERED: events.AWARD_ORDER_PARTIALLY_DELIVERED,
        FAILED: events.AWARD_ORDER_FAILED,
    }.get(order.status, events.AWARD_ORDER_FAILED)
    _publish_order_event(order, event_type, **extra)

_PROVIDER_REASON_MESSAGES = {
    "target_is_provider": "The target Steam account cannot be its own service account",
    "insufficient_points": "The selected service account does not have enough Steam points",
    "cookie_expired": "The service account cookie is invalid or expired",
    "points_unavailable": "Steam points are unavailable for the selected service account",
}

# 服务账号头像只用于前端选择器；Steam Web API 不可用时留空，页面回退到首字母头像。
_AVATAR_CACHE_TTL_SECONDS = 3600
_avatar_cache: dict[str, tuple[str | None, float]] = {}
_avatar_lock = threading.Lock()


def _provider_avatar_urls(steam_ids: list[str]) -> dict[str, str | None]:
    now = time.monotonic()
    result: dict[str, str | None] = {}
    missing: list[str] = []

    with _avatar_lock:
        for steam_id in dict.fromkeys(steam_ids):
            cached = _avatar_cache.get(steam_id)
            if cached is not None and now - cached[1] < _AVATAR_CACHE_TTL_SECONDS:
                result[steam_id] = cached[0]
            else:
                missing.append(steam_id)

    if missing and steam_service.steam_api_configured():
        try:
            summaries = steam_service.fetch_player_summaries(missing)
        except SteamServiceError as exc:
            logger.info("Reading service account avatars failed: %s", exc.detail)
            summaries = {}
        with _avatar_lock:
            for steam_id in missing:
                summary = summaries.get(steam_id) or {}
                avatar = (
                    summary.get("avatarfull")
                    or summary.get("avatarmedium")
                    or summary.get("avatar")
                )
                url = str(avatar) if avatar else None
                _avatar_cache[steam_id] = (url, now)
                result[steam_id] = url

    return result


def _provider_avatar(avatar_urls: dict[str, str | None], steam_id: str) -> str | None:
    return avatar_urls.get(steam_id)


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
        # 并发首次启动时可能同时插入默认行；回滚后读取已提交的那一行。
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
    return pricing


def is_free_mode(db: Session) -> bool:
    return bool(ensure_pricing(db).free_mode)


# --- 点数占用 ---


def reserved_points(db: Session, provider_steam_id: str) -> int:
    """未完成订单中 pending/failed 项占用的点数。"""

    total = db.scalar(
        select(func.coalesce(func.sum(AwardOrderItem.points_cost), 0))
        .select_from(AwardOrderItem)
        .join(AwardOrder, AwardOrder.id == AwardOrderItem.order_id)
        .where(
            AwardOrder.provider_steam_id == provider_steam_id,
            AwardOrder.status.in_(INCOMPLETE_STATUSES),
            AwardOrderItem.status.in_((ITEM_PENDING, ITEM_FAILED)),
        )
    )
    return int(total or 0)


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


# --- Offer ---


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


def build_offer(db: Session, user_id: int, *, force_points: bool = False) -> dict:
    """构建社区奖励购买预览；不创建订单、不调用 AddReaction。"""

    binding = _require_binding(db, user_id)
    accounts = award_service.list_provider_accounts()

    summary = _require_public_profile(binding.steam_id)
    awards, obtained = _read_target_awards(accounts, binding.steam_id)
    remaining = [award for award in awards if award["reactionid"] not in obtained]
    if not remaining:
        raise SteamServiceError(
            "This Steam profile has already received all available community awards",
            status_code=409,
            code="no_awards_remaining",
        )

    total_points = sum(award["points_cost"] for award in remaining)
    pricing = ensure_pricing(db)
    avatar_urls = _provider_avatar_urls([account.steam_id for account in accounts])
    target_avatar = (
        summary.get("avatarfull")
        or summary.get("avatarmedium")
        or summary.get("avatar")
    )

    providers: list[dict] = []
    points_available = False
    for account in accounts:
        reserved = reserved_points(db, account.steam_id)
        try:
            points = award_service.fetch_points(account, force=force_points)
        except SteamServiceError as exc:
            logger.info(
                "Reading Steam points for service account %s failed: %s",
                account.steam_id,
                exc.detail,
            )
            providers.append(
                {
                    "steam_id": account.steam_id,
                    "nickname": account.nickname,
                    "avatar_url": _provider_avatar(avatar_urls, account.steam_id),
                    "points": None,
                    "reserved_points": reserved,
                    "available_points": None,
                    "selectable": False,
                    "reason": (
                        "target_is_provider"
                        if account.steam_id == binding.steam_id
                        else "cookie_expired"
                        if exc.code == "cookie_expired"
                        else "points_unavailable"
                    ),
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
        providers.append(
            {
                "steam_id": account.steam_id,
                "nickname": account.nickname,
                "avatar_url": _provider_avatar(avatar_urls, account.steam_id),
                "points": points,
                "reserved_points": reserved,
                "available_points": available,
                "selectable": reason == "ok",
                "reason": reason,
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
            "avatar_url": str(target_avatar) if target_avatar else None,
            "profile_public": True,
        },
        "obtained_reactionids": sorted(obtained),
        # awards 只包含仍可赠送的奖励；award_catalog 保留全部个人资料奖励，
        # 让前端卡片可以像 Steam 一样把已获得的奖励灰显。
        "awards": remaining,
        "award_catalog": [
            {**award, "obtained": award["reactionid"] in obtained}
            for award in awards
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


# --- 公开目录 ---

# 公开目录不按用户区分：HTTP 响应仍声明 max-age=30，
# 但进程内快照保留 5 分钟；过期后先返回旧快照并在后台刷新，
# 避免一次 30 秒级的 Steam 回源重建阻塞页面请求。
SHOWCASE_CACHE_SECONDS = 300.0

_showcase_cache: dict[str, tuple[dict, float]] = {}
_showcase_last_good: dict[str, dict] = {}
_showcase_lock = threading.Lock()
_showcase_refresh_lock = threading.Lock()
_showcase_refreshing = False


def _refresh_showcase_async() -> None:
    """后台重建公开目录；失败时保留旧快照并推迟下一次重试。"""

    global _showcase_refreshing
    with _showcase_refresh_lock:
        if _showcase_refreshing:
            return
        _showcase_refreshing = True

    def run() -> None:
        global _showcase_refreshing
        # 后台线程使用独立 Session，避免跨线程复用请求的 Session。
        from app.database import SessionLocal

        db = SessionLocal()
        try:
            payload = _build_showcase_uncached(db)
            with _showcase_lock:
                _showcase_last_good[PRODUCT_KEY] = payload
                _showcase_cache[PRODUCT_KEY] = (payload, time.monotonic())
        except SteamServiceError as exc:
            logger.warning(
                "Refreshing community award showcase failed: %s", exc.detail
            )
            with _showcase_lock:
                cached = _showcase_cache.get(PRODUCT_KEY)
                if cached is not None:
                    # 保留旧快照，同时把时间戳推到当前，避免每个请求都回源。
                    _showcase_cache[PRODUCT_KEY] = (cached[0], time.monotonic())
        except Exception:  # noqa: BLE001 - 后台线程不能把异常抛到进程外
            logger.exception("Refreshing community award showcase failed")
        finally:
            db.close()
            with _showcase_refresh_lock:
                _showcase_refreshing = False

    threading.Thread(
        target=run, name="award-showcase-refresh", daemon=True
    ).start()


def _build_showcase_uncached(db: Session) -> dict:
    """读取定价、奖励目录与服务账号；单个账号点数失败只降级该账号。"""

    pricing = ensure_pricing(db)
    accounts = award_service.list_provider_accounts()

    awards: list[dict] | None = None
    last_error: SteamServiceError | None = None
    for account in accounts:
        try:
            awards = award_service.fetch_awards(account)
            break
        except SteamServiceError as exc:
            last_error = exc
            logger.info(
                "Reading community awards with service account %s failed: %s",
                account.steam_id,
                exc.detail,
            )
    if awards is None:
        raise SteamServiceError(
            "Unable to read community awards from the service accounts",
            status_code=503,
        ) from last_error

    total_points = sum(award["points_cost"] for award in awards)
    avatar_urls = _provider_avatar_urls([account.steam_id for account in accounts])

    providers: list[dict] = []
    for account in accounts:
        # 已占用点数只参与 available_points 计算，公开目录不返回该字段。
        reserved = reserved_points(db, account.steam_id)
        base = {
            "steam_id": account.steam_id,
            "nickname": account.nickname,
            "avatar_url": _provider_avatar(avatar_urls, account.steam_id),
        }
        try:
            points = award_service.fetch_points(account)
        except SteamServiceError as exc:
            logger.info(
                "Reading Steam points for service account %s failed: %s",
                account.steam_id,
                exc.detail,
            )
            providers.append(
                {
                    **base,
                    "points": None,
                    "available_points": None,
                    "selectable": False,
                    "reason": (
                        "cookie_expired"
                        if exc.code == "cookie_expired"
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


def build_showcase(db: Session) -> dict:
    """构建无需登录的公开目录；过期先返回旧快照并后台刷新。"""

    cached = _showcase_cache.get(PRODUCT_KEY)
    if cached is not None:
        payload, built_at = cached
        if time.monotonic() - built_at < SHOWCASE_CACHE_SECONDS:
            return copy.deepcopy(payload)
        _refresh_showcase_async()
        return {**copy.deepcopy(payload), "stale": True}

    with _showcase_lock:
        # 等锁期间其它请求可能已经构建完成。
        cached = _showcase_cache.get(PRODUCT_KEY)
        if cached is not None:
            payload, built_at = cached
            if time.monotonic() - built_at < SHOWCASE_CACHE_SECONDS:
                return copy.deepcopy(payload)
            _refresh_showcase_async()
            return {**copy.deepcopy(payload), "stale": True}

        try:
            payload = _build_showcase_uncached(db)
        except SteamServiceError as exc:
            snapshot = _showcase_last_good.get(PRODUCT_KEY)
            if snapshot is None:
                raise
            logger.warning(
                "Serving stale community award showcase after Steam error: %s",
                exc.detail,
            )
            payload = {**snapshot, "stale": True}
            # 快照也短暂缓存，避免失败期间反复回源 Steam。
            _showcase_cache[PRODUCT_KEY] = (payload, time.monotonic())
            return copy.deepcopy(payload)

        _showcase_last_good[PRODUCT_KEY] = payload
        _showcase_cache[PRODUCT_KEY] = (payload, time.monotonic())
        return copy.deepcopy(payload)


# --- 订单 ---


def _set_error(order: AwardOrder, message: str, now) -> None:
    order.error = message[:500]
    order.updated_at = now


def _provider_error(reason: str) -> SteamServiceError:
    detail = _PROVIDER_REASON_MESSAGES.get(reason, "The selected service account is unavailable")
    return SteamServiceError(detail, status_code=409, code=reason)


def create_order(
    db: Session,
    user_id: int,
    provider_steam_id: str,
    reactionids: list[str],
) -> AwardOrder:
    """复核 offer 条件后创建订单；免费模式立即标记 paid 并交付。"""

    with _lock:
        expire_pending_orders(db, user_id=user_id)
        offer = build_offer(db, user_id, force_points=True)

        provider = next(
            (
                item
                for item in offer["providers"]
                if item["steam_id"] == provider_steam_id
            ),
            None,
        )
        if provider is None:
            raise SteamServiceError(
                "The selected service account is not enabled",
                status_code=409,
                code="provider_not_enabled",
            )
        if not provider["selectable"] and provider["reason"] != "insufficient_points":
            # selectable 是按「全部剩余奖励」计算的；用户只勾选部分奖励时，
            # 点数不足的服务账号仍可能覆盖所选子集，交给下面的 required_points 校验。
            raise _provider_error(provider["reason"])

        selected = list(
            dict.fromkeys(
                str(reactionid).strip()
                for reactionid in reactionids
                if str(reactionid).strip()
            )
        )
        if not selected:
            raise SteamServiceError(
                "Select at least one community award",
                status_code=409,
                code="no_awards_selected",
            )

        awards_by_id = {award["reactionid"]: award for award in offer["awards"]}
        if any(reactionid not in awards_by_id for reactionid in selected):
            raise SteamServiceError(
                "Some selected community awards are no longer available",
                status_code=409,
                code="award_unavailable",
            )

        required_points = sum(awards_by_id[rid]["points_cost"] for rid in selected)
        available_points = provider["available_points"] or 0
        if available_points < required_points:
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
        target = offer["target"]

        order = AwardOrder(
            user_id=user_id,
            provider_steam_id=provider["steam_id"],
            provider_nickname=(provider.get("nickname") or "")[:128] or None,
            target_steam_id=target["steam_id"],
            target_personaname=(target.get("personaname") or "")[:128] or None,
            currency=pricing.currency,
            price_cents=price_cents,
            list_price_cents=list_price_cents,
            price_formatted=format_price(price_cents, pricing.currency),
            required_points=required_points,
            free_mode=bool(pricing.free_mode),
            status=PENDING_PAYMENT,
            points_before=provider.get("points"),
            created_at=now,
            updated_at=now,
        )
        db.add(order)
        db.flush()

        for reactionid in selected:
            award = awards_by_id[reactionid]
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
            # 免费订单不走待支付状态；实收 0 元，原价快照保留在 list_price_cents。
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
        return deliver_order(db, order)
    return order


def _incomplete_status(order: AwardOrder) -> str:
    """无法继续交付时，保留已经确认成功的项，避免把部分成功误记为全部失败。"""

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
    """并发交付：最多 N 个 AddReaction 在飞，有空位就补下一个，失败项重试。

    只有网络调用放在子线程，条目状态留在调用线程更新，避免 SQLAlchemy Session
    跨线程使用。返回 (实际调用次数, 最终失败项数)。
    """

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
        except Exception as exc:  # noqa: BLE001 - 子线程异常也要落成失败项
            return (str(exc)[:400] or "AddReaction failed")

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


def deliver_order(db: Session, order: AwardOrder) -> AwardOrder:
    """对账后并发交付（默认 2 个在飞），失败项按配置重试；最终失败信息留在条目上。"""

    with _lock:
        if order.status == DELIVERED:
            return order
        if order.status not in (PAID, PARTIALLY_DELIVERED, FAILED):
            raise SteamServiceError(
                "Order is not ready for community award delivery",
                status_code=409,
            )

        now = utc_now()
        try:
            account = _delivery_provider(order)
        except SteamServiceError as exc:
            order.status = _incomplete_status(order)
            _set_error(order, exc.detail, now)
            db.commit()
            db.refresh(order)
            _publish_delivery_event(order, error=exc.detail[:200])
            return order

        try:
            points_before = award_service.fetch_points(account, force=True)
            order.points_before = points_before
            obtained = award_service.fetch_target_reactions(account, order.target_steam_id)
        except SteamServiceError as exc:
            order.status = _incomplete_status(order)
            _set_error(order, exc.detail, now)
            db.commit()
            db.refresh(order)
            _publish_delivery_event(order, error=exc.detail[:200])
            return order

        # 交付前对账：目标已经获得的奖励直接记为 sent，绝不重复赠送。
        for item in order.items:
            if item.status == ITEM_SENT:
                continue
            if item.reactionid in obtained:
                item.status = ITEM_SENT
                item.error = None
                item.attempted_at = item.attempted_at or now
                item.sent_at = item.sent_at or now
        db.commit()

        # 先按条目顺序预留点数：点数不够的项不发请求。并发下失败的尝试不消耗点数，
        # 这里按预留保守计算，避免超卖。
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

        # 交付后回查：只有确认出现的 reactionid 才标记 sent。
        try:
            obtained_after = award_service.fetch_target_reactions(
                account, order.target_steam_id
            )
            confirm_error = None
        except SteamServiceError as exc:
            obtained_after = obtained
            confirm_error = exc.detail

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

        try:
            order.points_after = award_service.fetch_points(account, force=True)
        except SteamServiceError as exc:
            logger.info("Reading points after award delivery failed: %s", exc.detail)
            if order.points_before is not None:
                spent = sum(
                    item.points_cost
                    for item in order.items
                    if item.status == ITEM_SENT
                )
                order.points_after = max(order.points_before - spent, 0)

        sent_count = sum(1 for item in order.items if item.status == ITEM_SENT)
        item_count = len(order.items)
        order.updated_at = now
        order.expires_at = None
        if item_count and sent_count == item_count:
            order.status = DELIVERED
            order.delivered_at = now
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


def mark_paid(
    db: Session, order: AwardOrder, payment_reference: str | None
) -> AwardOrder:
    """确认支付并交付；已支付订单重复回调时继续/重试交付。"""

    if order.status == DELIVERED:
        return order
    if order.status == CANCELLED:
        raise SteamServiceError("Order is not awaiting payment", status_code=409)

    with _lock:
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
            order.payment_reference = payment_reference[:128] if payment_reference else None
            order.error = None
            db.commit()
            db.refresh(order)
            _publish_order_event(order, events.AWARD_ORDER_PAID)

    return deliver_order(db, order)


def get_order(db: Session, user_id: int, order_id: int) -> AwardOrder:
    order = db.get(AwardOrder, order_id)
    if order is None or order.user_id != user_id:
        raise SteamServiceError("Order not found", status_code=404)
    return order


def list_orders(db: Session, user_id: int) -> list[AwardOrder]:
    return list(
        db.scalars(
            select(AwardOrder)
            .where(AwardOrder.user_id == user_id)
            .order_by(AwardOrder.id.desc())
        ).all()
    )


def retry_delivery(db: Session, user_id: int, order_id: int) -> AwardOrder:
    order = get_order(db, user_id, order_id)
    if order.status not in (PAID, PARTIALLY_DELIVERED, FAILED):
        raise SteamServiceError(
            "Order is not in a deliverable state", status_code=409
        )
    return deliver_order(db, order)


def cancel_order(db: Session, user_id: int, order_id: int) -> AwardOrder:
    order = get_order(db, user_id, order_id)
    if order.status != PENDING_PAYMENT:
        raise SteamServiceError("Order is not awaiting payment", status_code=409)

    with _lock:
        now = utc_now()
        order.status = CANCELLED
        order.expires_at = None
        order.updated_at = now
        order.error = None
        db.commit()
        db.refresh(order)
        _publish_order_event(order, events.AWARD_ORDER_CANCELLED)
        return order


def expire_pending_orders(db: Session, user_id: int | None = None) -> int:
    """取消超时未支付订单并释放点数占用。"""

    with _lock:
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
