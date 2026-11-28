"""游戏订单与「服务账号赠送」流程。

需求 7 的履约方式是：用户从 Steam 游戏目录中选择游戏并完成站点侧支付，
再由已经与该用户成为好友的服务账号，从自己的库存中赠送一份游戏礼物副本。

Steam 没有「直接购买并赠送」的公开 API；``checkout/sendgift/<gift_id>`` 只能
赠送服务账号库存里已经存在的礼物副本。因此下单时必须先在服务账号库存中找到
对应 appid 的可用礼物并锁定，支付成功后再调用赠送接口。
"""

import logging
from datetime import datetime, timedelta

from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

import app.game_catalog as game_catalog
import app.gift_eligibility as gift_eligibility
import app.service_friends as service_friends
import app.steam_service as steam_service
from app import events
from app.config import STEAM_ORDER_HOLD_SECONDS, STEAM_SERVICE_GIFT_CACHE_TTL_SECONDS
from app.models import (
    GameOrder,
    ServiceFriend,
    ServiceGift,
    ServiceGiftSync,
    SteamAccount,
)
from app.security import ensure_utc, utc_now
from app.steam_service import SteamServiceError

logger = logging.getLogger(__name__)

PENDING_PAYMENT = "pending_payment"
PAID = "paid"
GIFTED = "gifted"
CANCELLED = "cancelled"

GIFT_AVAILABLE = "available"
GIFT_RESERVED = "reserved"
GIFT_SENT = "sent"

_SERVICE_STEAM_ID_ERROR = (
    "Steam service account SteamID64 is not configured; "
    "set STEAM_SERVICE_STEAM_ID or include steamLoginSecure in the cookie"
)
_SERVICE_NOT_FRIEND_ERROR = "The service account has not added this Steam account as a friend"
_SERVICE_STORE_SESSION_ERROR = (
    "Steam service store session is not configured "
    "(STEAM_SERVICE_STORE_SESSION_ID / STEAM_SERVICE_STORE_LOGIN_SECURE or STEAM_SERVICE_COOKIE)"
)
_OUT_OF_STOCK_ERROR = "No gift copy of this game is available in the service account inventory"


def _publish_order_event(order: GameOrder, event_type: str, **extra: object) -> None:
    """发布订单领域事件；Kafka 未配置/不可用时 publish_event 自身降级。"""

    payload: dict[str, object] = {
        "order_id": order.id,
        "user_id": order.user_id,
        "app_id": order.app_id,
        "status": order.status,
        "price_cents": order.price_cents,
        "currency": order.currency,
    }
    payload.update(extra)
    events.publish_event(event_type, payload, key=order.user_id)


def _require_binding(db: Session, user_id: int) -> SteamAccount:
    binding = db.get(SteamAccount, user_id)
    if binding is None:
        raise SteamServiceError("Bind a Steam account first", status_code=409)
    return binding


def _require_service_steam_id() -> str:
    steam_id = steam_service.service_account_steam_id()
    if not steam_id:
        raise SteamServiceError(_SERVICE_STEAM_ID_ERROR, status_code=503)
    return steam_id


def _require_service_store_session(service_steam_id: str) -> None:
    """服务账号必须持有可用的商店会话，否则无法执行赠送。"""

    if not steam_service.service_store_session_configured():
        raise SteamServiceError(_SERVICE_STORE_SESSION_ERROR, status_code=503)

    session_steam_id = steam_service.service_store_session_steam_id()
    if session_steam_id is not None and session_steam_id != service_steam_id:
        raise SteamServiceError(
            "Steam service store session does not belong to the service account",
            status_code=409,
            code="service_session_mismatch",
        )


def _format_price(price: dict) -> str | None:
    cents = price.get("final_cents")
    if cents is None:
        return None
    currency = price.get("currency") or ""
    return f"{currency} {cents / 100:.2f}".strip()


# --- 服务账号好友关系 ---


def ensure_service_friend(
    db: Session, service_steam_id: str, target_steam_id: str
) -> ServiceFriend:
    """确认目标账号已经在服务账号好友列表中；缓存缺失时实时回源一次。"""

    friend = db.scalar(
        select(ServiceFriend).where(
            ServiceFriend.service_steam_id == service_steam_id,
            ServiceFriend.friend_steam_id == target_steam_id,
        )
    )
    if friend is not None:
        return friend

    friends, _, _ = service_friends.sync_service_friends(db)
    for candidate in friends:
        if candidate.friend_steam_id == target_steam_id:
            return candidate

    raise SteamServiceError(
        _SERVICE_NOT_FRIEND_ERROR,
        status_code=409,
        code="service_not_friend",
    )


# --- 服务账号礼物库存 ---


def _gift_cache_needs_refresh(db: Session, service_steam_id: str) -> bool:
    state = db.get(ServiceGiftSync, service_steam_id)
    if state is None:
        return True
    return (
        utc_now() - ensure_utc(state.synced_at)
    ).total_seconds() >= STEAM_SERVICE_GIFT_CACHE_TTL_SECONDS


def sync_service_gifts(db: Session, *, force: bool = False) -> list[ServiceGift]:
    """读取服务账号库存中的礼物副本并更新本地缓存。"""

    service_steam_id = _require_service_steam_id()
    if not force and not _gift_cache_needs_refresh(db, service_steam_id):
        return list(
            db.scalars(
                select(ServiceGift)
                .where(ServiceGift.service_steam_id == service_steam_id)
                .order_by(ServiceGift.app_id, ServiceGift.gift_id)
            ).all()
        )

    # 服务账号库存通常是私密的，读取时必须带上服务账号 Cookie。
    remote_gifts = steam_service.fetch_gift_inventory(
        service_steam_id, service_account=True
    )
    now = utc_now()
    existing = {
        gift.gift_id: gift
        for gift in db.scalars(
            select(ServiceGift).where(ServiceGift.service_steam_id == service_steam_id)
        ).all()
    }

    seen: set[str] = set()
    for item in remote_gifts:
        gift_id = item["gift_id"]
        seen.add(gift_id)
        gift = existing.get(gift_id)
        if gift is None:
            gift = ServiceGift(
                gift_id=gift_id,
                service_steam_id=service_steam_id,
                status=GIFT_AVAILABLE,
                synced_at=now,
            )
            db.add(gift)
        # 已被订单锁定或送出的礼物保留原状态，避免同步覆盖履约结果。
        if gift.status == GIFT_AVAILABLE:
            gift.app_id = item.get("app_id")
            gift.game_name = item.get("game_name")
        gift.synced_at = now

    # 可用礼物已经不在库存中（被拆开/转走）时移除；锁定与送出记录保留用于追溯。
    for gift_id, gift in existing.items():
        if gift_id not in seen and gift.status == GIFT_AVAILABLE:
            db.delete(gift)

    # 服务账号切换后，旧账号的可用库存不再有效。
    db.execute(
        delete(ServiceGift).where(
            ServiceGift.service_steam_id != service_steam_id,
            ServiceGift.status == GIFT_AVAILABLE,
        )
    )

    state = db.get(ServiceGiftSync, service_steam_id)
    if state is None:
        state = ServiceGiftSync(service_steam_id=service_steam_id)
        db.add(state)
    state.synced_at = now
    state.gift_count = len(seen)
    try:
        db.commit()
    except IntegrityError:
        # 并发同步可能同时插入同一份礼物，回滚后直接读取已提交的库存。
        db.rollback()

    return list(
        db.scalars(
            select(ServiceGift)
            .where(ServiceGift.service_steam_id == service_steam_id)
            .order_by(ServiceGift.app_id, ServiceGift.gift_id)
        ).all()
    )


def _reserve_gift(
    db: Session, order: GameOrder, service_steam_id: str
) -> ServiceGift | None:
    """原子地把一份同 appid 的可用礼物锁定到订单，避免并发重复出售。"""

    candidates = list(
        db.scalars(
            select(ServiceGift.gift_id)
            .where(
                ServiceGift.service_steam_id == service_steam_id,
                ServiceGift.app_id == order.app_id,
                ServiceGift.status == GIFT_AVAILABLE,
            )
            .order_by(ServiceGift.gift_id)
        ).all()
    )
    now = utc_now()
    for gift_id in candidates:
        result = db.execute(
            update(ServiceGift)
            .where(
                ServiceGift.gift_id == gift_id,
                ServiceGift.status == GIFT_AVAILABLE,
            )
            .values(status=GIFT_RESERVED, order_id=order.id, reserved_at=now)
        )
        if result.rowcount == 1:
            db.flush()
            return db.get(ServiceGift, gift_id)
    return None


def _release_gift(db: Session, order: GameOrder) -> None:
    """把订单锁定但尚未送出的礼物放回可用库存。"""

    if not order.gift_id:
        return
    db.execute(
        update(ServiceGift)
        .where(
            ServiceGift.gift_id == order.gift_id,
            ServiceGift.status == GIFT_RESERVED,
            ServiceGift.order_id == order.id,
        )
        .values(status=GIFT_AVAILABLE, order_id=None, reserved_at=None)
    )


def _set_error(order: GameOrder, message: str, now: datetime) -> None:
    order.error = message[:500]
    order.updated_at = now


# --- 订单 ---


def create_order(
    db: Session,
    user_id: int,
    app_id: int,
    message: str | None,
    signature: str | None,
) -> GameOrder:
    """创建待支付订单，并锁定服务账号库存中的一份礼物副本。"""

    binding = _require_binding(db, user_id)
    service_steam_id = _require_service_steam_id()
    _require_service_store_session(service_steam_id)
    # 需求 8：下单前确认服务账号已与绑定账号成为好友，且好友时长满足 Steam 的
    # 赠送限制；不满足时不创建订单、不锁定礼物，避免付款后无法赠送。
    gift_eligibility.ensure_service_gift_eligibility(db, user_id)

    details = steam_service.fetch_game_details(app_id)
    # 顺带把详情与价格写回目录，后续浏览游戏大全时可直接展示缓存价格。
    game_catalog.save_game_details(db, details)

    # GetAppList 也包含 DLC、工具与视频等条目，这些条目不适合作为游戏赠送。
    if details.get("type") not in (None, "game"):
        raise SteamServiceError(
            "Only Steam games can be purchased with this flow",
            status_code=400,
            code="not_a_game",
        )

    price = details.get("price")
    if details.get("is_free") or not price or price.get("final_cents") is None:
        raise SteamServiceError(
            "The game is free or has no purchasable price in the configured store region",
            status_code=400,
            code="not_purchasable",
        )

    # 先同步库存（内部会提交），再创建订单，避免无库存时留下脏订单。
    sync_service_gifts(db, force=True)

    now = utc_now()
    order = GameOrder(
        user_id=user_id,
        app_id=app_id,
        game_name=details["name"][:512],
        recipient_steam_id=binding.steam_id,
        price_cents=int(price["final_cents"]),
        currency=str(price.get("currency") or "CNY"),
        price_formatted=price.get("final_formatted") or _format_price(price),
        status=PENDING_PAYMENT,
        message=message or None,
        signature=signature or None,
        created_at=now,
        updated_at=now,
        expires_at=now + timedelta(seconds=STEAM_ORDER_HOLD_SECONDS),
    )
    db.add(order)
    db.flush()

    gift = _reserve_gift(db, order, service_steam_id)
    if gift is None:
        db.rollback()
        raise SteamServiceError(
            _OUT_OF_STOCK_ERROR,
            status_code=409,
            code="out_of_stock",
        )

    order.gift_id = gift.gift_id
    db.commit()
    db.refresh(order)
    _publish_order_event(order, events.GAME_ORDER_CREATED)
    return order


def get_order(db: Session, user_id: int, order_id: int) -> GameOrder:
    order = db.get(GameOrder, order_id)
    if order is None or order.user_id != user_id:
        raise SteamServiceError("Order not found", status_code=404)
    return order


def list_orders(db: Session, user_id: int) -> list[GameOrder]:
    return list(
        db.scalars(
            select(GameOrder)
            .where(GameOrder.user_id == user_id)
            .order_by(GameOrder.id.desc())
        ).all()
    )


def _ensure_gift_for_delivery(
    db: Session, order: GameOrder, service_steam_id: str
) -> ServiceGift | None:
    """支付完成后再确认礼物锁定状态；锁定丢失时尝试重新锁定一份。"""

    gift = db.get(ServiceGift, order.gift_id) if order.gift_id else None
    if gift is not None and gift.service_steam_id != service_steam_id:
        # 服务账号已切换，旧账号锁定的礼物不能再用新会话赠送。
        gift = None
    if gift is not None and gift.status == GIFT_RESERVED and gift.order_id == order.id:
        return gift
    if gift is not None and gift.status == GIFT_SENT:
        return gift

    # 锁定丢失或服务账号库存发生变化：重新同步并锁定。
    sync_service_gifts(db, force=True)
    gift = _reserve_gift(db, order, service_steam_id)
    if gift is None:
        return None
    order.gift_id = gift.gift_id
    db.commit()
    return gift


def deliver_order(db: Session, order: GameOrder) -> GameOrder:
    """把订单锁定的礼物由服务账号赠送给下单时绑定的 Steam 账号。"""

    if order.status == GIFTED:
        return order
    if order.status != PAID:
        raise SteamServiceError("Order is not ready for gifting", status_code=409)

    now = utc_now()
    binding = db.get(SteamAccount, order.user_id)
    if binding is None or binding.steam_id != order.recipient_steam_id:
        _set_error(order, "The bound Steam account changed; the gift cannot be delivered", now)
        db.commit()
        _publish_order_event(order, events.GAME_ORDER_FAILED, error=order.error)
        raise SteamServiceError(
            "The bound Steam account changed; the gift cannot be delivered",
            status_code=409,
            code="binding_changed",
        )

    try:
        service_steam_id = _require_service_steam_id()
        _require_service_store_session(service_steam_id)
        friend = ensure_service_friend(db, service_steam_id, order.recipient_steam_id)
        # 支付与下单之间可能过去较久，赠送前再确认一次好友时长。
        gift_eligibility.ensure_service_gift_eligibility(db, order.user_id)
    except SteamServiceError as exc:
        # 已支付订单保留 paid 状态，并把失败原因写回订单方便重试与排查。
        _set_error(order, exc.detail, now)
        db.commit()
        _publish_order_event(order, events.GAME_ORDER_FAILED, error=exc.detail[:200])
        raise

    gift = _ensure_gift_for_delivery(db, order, service_steam_id)
    if gift is None:
        _set_error(order, _OUT_OF_STOCK_ERROR, now)
        db.commit()
        _publish_order_event(order, events.GAME_ORDER_FAILED, error=_OUT_OF_STOCK_ERROR)
        raise SteamServiceError(
            _OUT_OF_STOCK_ERROR,
            status_code=409,
            code="out_of_stock",
        )
    if gift.status == GIFT_SENT:
        order.status = GIFTED
        order.gifted_at = now
        order.updated_at = now
        order.error = None
        db.commit()
        db.refresh(order)
        _publish_order_event(order, events.GAME_ORDER_GIFTED)
        return order

    try:
        steam_service.send_service_gift(
            gift.gift_id,
            order.recipient_steam_id,
            friend.personaname,
            order.message,
            order.signature,
        )
    except SteamServiceError as exc:
        # Steam 明确表示好友时长不足时，把订单错误统一成资格判断的文案；订单保持
        # paid，后续可等待好友时长满足后重试，或由外部退款流程处理。
        if exc.code == "friend_duration_restricted":
            detail = gift_eligibility.friendship_too_recent_detail()
            _set_error(order, detail, now)
            db.commit()
            _publish_order_event(
                order,
                events.GAME_ORDER_FAILED,
                error=detail,
                code="friendship_too_recent",
            )
            raise SteamServiceError(
                detail,
                status_code=409,
                code="friendship_too_recent",
            ) from exc
        _set_error(order, exc.detail, now)
        db.commit()
        _publish_order_event(order, events.GAME_ORDER_FAILED, error=exc.detail[:200])
        raise

    gift.status = GIFT_SENT
    gift.synced_at = now
    order.status = GIFTED
    order.gifted_at = now
    order.updated_at = now
    order.error = None
    db.commit()
    db.refresh(order)
    _publish_order_event(order, events.GAME_ORDER_GIFTED)
    return order


def mark_paid(
    db: Session,
    order: GameOrder,
    payment_reference: str | None,
) -> GameOrder:
    """确认支付并立即触发赠送；支付状态先落库，赠送失败时订单保持 paid。"""

    if order.status == GIFTED:
        return order
    if order.status == CANCELLED:
        raise SteamServiceError("Order is not awaiting payment", status_code=409)
    if order.status == PENDING_PAYMENT:
        now = utc_now()
        if order.expires_at is not None and ensure_utc(order.expires_at) <= now:
            _release_gift(db, order)
            order.status = CANCELLED
            order.expires_at = None
            order.updated_at = now
            _set_error(order, "Order has expired", now)
            db.commit()
            raise SteamServiceError("Order has expired", status_code=409, code="order_expired")

        order.status = PAID
        order.paid_at = now
        order.updated_at = now
        order.expires_at = None
        order.payment_reference = payment_reference[:128] if payment_reference else None
        order.error = None
        db.commit()
        db.refresh(order)
        _publish_order_event(order, events.GAME_ORDER_PAID)

    # paid（包括之前赠送失败后重试）继续执行赠送。
    return deliver_order(db, order)


def cancel_order(db: Session, user_id: int, order_id: int) -> GameOrder:
    order = get_order(db, user_id, order_id)
    if order.status != PENDING_PAYMENT:
        raise SteamServiceError("Order is not awaiting payment", status_code=409)

    now = utc_now()
    _release_gift(db, order)
    order.status = CANCELLED
    order.expires_at = None
    order.updated_at = now
    order.error = None
    db.commit()
    db.refresh(order)
    _publish_order_event(order, events.GAME_ORDER_CANCELLED)
    return order


def retry_delivery(db: Session, user_id: int, order_id: int) -> GameOrder:
    order = get_order(db, user_id, order_id)
    if order.status != PAID:
        raise SteamServiceError("Order is not in a deliverable state", status_code=409)
    return deliver_order(db, order)


def expire_pending_orders(db: Session, user_id: int | None = None) -> int:
    """取消超过支付期限的订单并释放锁定的礼物副本。"""

    now = utc_now()
    statement = select(GameOrder).where(GameOrder.status == PENDING_PAYMENT)
    if user_id is not None:
        statement = statement.where(GameOrder.user_id == user_id)

    expired = [
        order
        for order in db.scalars(statement).all()
        if order.expires_at is None or ensure_utc(order.expires_at) <= now
    ]
    if not expired:
        return 0

    for order in expired:
        _release_gift(db, order)
        order.status = CANCELLED
        order.expires_at = None
        order.updated_at = now
        _set_error(order, "Order has expired", now)
    db.commit()
    for order in expired:
        _publish_order_event(
            order, events.GAME_ORDER_CANCELLED, reason="expired"
        )
    return len(expired)


def cancel_pending_orders_for_user(db: Session, user_id: int) -> int:
    """解绑 Steam 账号时取消尚未支付的订单，已支付订单保留由人工处理。"""

    now = utc_now()
    orders = list(
        db.scalars(
            select(GameOrder).where(
                GameOrder.user_id == user_id,
                GameOrder.status == PENDING_PAYMENT,
            )
        ).all()
    )
    for order in orders:
        _release_gift(db, order)
        order.status = CANCELLED
        order.expires_at = None
        order.updated_at = now
        _set_error(order, "Steam account unbound", now)
    if orders:
        db.commit()
        for order in orders:
            _publish_order_event(
                order, events.GAME_ORDER_CANCELLED, reason="steam_unbound"
            )
    return len(orders)
