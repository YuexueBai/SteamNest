"""游戏订单与「服务账号余额预扣 + 自动购买赠送」流程。

用户从 Steam 游戏目录选择游戏并下单时，按所选服务账号的 Steam 钱包可用余额预扣
（``reserved_cents``），取消 / 超时 / 解绑 / 赠送成功时释放，不再依赖库存份数。
支付成功后，若服务账号已有待交付副本则直接赠送，否则用服务账号 Steam 钱包自动购买
成礼物副本并赠送给已加好友的收礼人；自动购买关闭或失败时订单保持 ``paid``，可重试。
"""

import asyncio
import logging
import threading
import time
from datetime import datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

import app.features as features
import app.gift_eligibility as gift_eligibility
import app.service_accounts as service_accounts
import app.service_friends as service_friends
import app.steam_service as steam_service
from app import events
from app.config import (
    STEAM_GAME_AUTO_PURCHASE,
    STEAM_GAME_AUTO_PURCHASE_COUNTRY,
    STEAM_GAME_AUTO_PURCHASE_DAILY_LIMIT_CENTS,
    STEAM_GAME_AUTO_PURCHASE_DRY_RUN,
    STEAM_GAME_AUTO_PURCHASE_GIFT_WAIT_SECONDS,
    STEAM_GAME_AUTO_PURCHASE_MAX_CENTS,
    STEAM_GAME_AUTO_PURCHASE_MAX_ATTEMPTS,
    STEAM_GAME_AUTO_PURCHASE_MIN_INTERVAL_SECONDS,
    STEAM_GAME_AUTO_PURCHASE_RETRY_INTERVAL_SECONDS,
    STEAM_ORDER_HOLD_SECONDS,
    STEAM_SERVICE_GIFT_CACHE_TTL_SECONDS,
)
from app.database import SessionLocal
from app.domain_types import (
    FeatureKey,
    GameOrderStatus,
    GamePurchaseStatus,
    SERVICE_STEAM_ID_NOT_CONFIGURED_DETAIL,
    ServiceGiftStatus,
    WalletBalanceStatus,
    extract_steam_id_from_login_secure,
    require_bound_steam_account,
)
from app.models import (
    GameOrder,
    ServiceFriend,
    ServiceGift,
    ServiceGiftSync,
    SteamAccount,
)
from app.security import ensure_utc, utc_now
from app.steam_service import SteamPurchaseUnconfirmed, SteamServiceError

logger = logging.getLogger(__name__)

# 下单时「读余额 → 算预扣 → 写订单」必须串行，避免同一服务账号的余额被并发订单重复占用。
# SQLite 单进程部署下足够；换 PostgreSQL 后应改为行锁或 SERIALIZABLE 事务。
_order_creation_lock = threading.Lock()

# 自动扣款同一时间只允许一个订单；同一账号两次扣款之间还要满足最小间隔。
_wallet_purchase_lock = threading.Lock()
_last_purchase_at: dict[str, float] = {}
_PURCHASE_STALE_SECONDS = 600

# 兼容常量别名（权威定义位于 app.domain_types）。
PENDING_PAYMENT = GameOrderStatus.PENDING_PAYMENT.value
PAID = GameOrderStatus.PAID.value
GIFTED = GameOrderStatus.GIFTED.value
CANCELLED = GameOrderStatus.CANCELLED.value

GIFT_AVAILABLE = ServiceGiftStatus.AVAILABLE.value
GIFT_RESERVED = ServiceGiftStatus.RESERVED.value
GIFT_SENT = ServiceGiftStatus.SENT.value

PURCHASE_NONE = GamePurchaseStatus.NONE.value
PURCHASE_PURCHASING = GamePurchaseStatus.PURCHASING.value
PURCHASE_PURCHASED = GamePurchaseStatus.PURCHASED.value
PURCHASE_FAILED = GamePurchaseStatus.FAILED.value
PURCHASE_UNCONFIRMED = GamePurchaseStatus.UNCONFIRMED.value
PURCHASE_DRY_RUN = GamePurchaseStatus.DRY_RUN.value

# 未释放预扣计入可用余额的订单状态；gifted / cancelled 不再占用。
_RESERVING_STATUSES = (PENDING_PAYMENT, PAID)

_SERVICE_NOT_FRIEND_ERROR = "The service account has not added this Steam account as a friend"
_SERVICE_STORE_SESSION_ERROR = (
    "Steam service store session is not configured "
    "(STEAM_SERVICE_STORE_SESSION_ID / STEAM_SERVICE_STORE_LOGIN_SECURE or STEAM_SERVICE_COOKIE)"
)
_BALANCE_UNAVAILABLE_ERROR = (
    "The service account wallet balance is unavailable; try again later"
)
_INSUFFICIENT_BALANCE_ERROR = (
    "The service account wallet balance is not enough for this order"
)
_BALANCE_CURRENCY_ERROR = (
    "The service account wallet currency does not match the game price"
)
_PURCHASE_REQUIRED_ERROR = (
    "The service account has not purchased this game yet; "
    "the order stays paid until a gift copy is available"
)
_PURCHASE_DISABLED_ERROR = (
    "Automatic purchase is disabled for this deployment"
)
_PURCHASE_LIMIT_ERROR = (
    "The order price exceeds the automatic purchase limit"
)
_PURCHASE_DAILY_LIMIT_ERROR = (
    "The service account reached its daily automatic purchase limit"
)
_PURCHASE_IN_PROGRESS_ERROR = (
    "The service account is already processing an automatic purchase; try again later"
)
_PURCHASE_RATE_LIMITED_ERROR = (
    "Automatic purchases are too frequent for this service account; try again later"
)
_PURCHASE_DRY_RUN_ERROR = (
    "Automatic purchase dry run completed; no wallet charge was made"
)
_PURCHASE_CONFIRMED_WAITING_ERROR = (
    "The game was purchased; waiting for the gift copy to appear in the account inventory"
)
_PURCHASE_UNCONFIRMED_ERROR = (
    "The automatic purchase result is unconfirmed; check the Steam account before retrying"
)
_PURCHASE_PRICE_CHANGED_ERROR = (
    "The Steam price changed after the order was created; automatic purchase aborted"
)
_PURCHASE_PACKAGE_ERROR = (
    "No matching Steam package was found for this game; automatic purchase aborted"
)
_PURCHASE_ATTEMPTS_ERROR = (
    "Automatic purchase attempts are exhausted for this order; verify Steam before resetting"
)


def _publish_order_event(order: GameOrder, event_type: str, **extra: object) -> None:
    """发布订单领域事件；Kafka 未配置/不可用时 publish_event 自身降级。"""

    payload: dict[str, object] = {
        "order_id": order.id,
        "user_id": order.user_id,
        "app_id": order.app_id,
        "status": order.status,
        "price_cents": order.price_cents,
        "currency": order.currency,
        "reserved_cents": order.reserved_cents,
        "reserved_currency": order.reserved_currency,
    }
    payload.update(extra)
    events.publish_event(event_type, payload, key=order.user_id)


def _require_service_account(service_steam_id: str | None = None):
    """按页面选择的服务账号（SteamID64）取出账号配置；为空时用启用列表的第一个。"""

    account = service_accounts.resolve_account(service_steam_id)
    if account is None:
        raise SteamServiceError(SERVICE_STEAM_ID_NOT_CONFIGURED_DETAIL, status_code=503)
    return account


def _require_service_store_session(account) -> tuple[str, str]:
    """服务账号必须持有可用的商店会话，否则无法执行赠送。

    返回 (sessionid, steamLoginSecure)；会话属于哪个账号由 steamLoginSecure 校验。
    """

    session_id, login_secure = service_accounts.store_credentials(account)
    if not session_id or not login_secure:
        raise SteamServiceError(_SERVICE_STORE_SESSION_ERROR, status_code=503)

    session_steam_id = extract_steam_id_from_login_secure(login_secure)
    if session_steam_id is not None and session_steam_id != account.steam_id:
        raise SteamServiceError(
            "Steam service store session does not belong to the service account",
            status_code=409,
            code="service_session_mismatch",
        )
    return session_id, login_secure


def _format_price(price: dict) -> str | None:
    cents = price.get("final_cents")
    if cents is None:
        return None
    currency = price.get("currency") or ""
    return f"{currency} {cents / 100:.2f}".strip()


# --- 余额预扣 ---


def currency_code(value: str | None) -> str | None:
    """把钱包页解析出的币种收敛成 3 位 ISO 代码。

    钱包页可能返回 ``¥`` / ``CN¥`` / ``RMB`` 这类非 ISO 文本；只有确认是三位字母
    代码时才用于币种校验与预扣分组，否则按未知处理，避免因为符号写法误拒下单。
    """

    text = (value or "").strip().upper()
    if text in ("RMB", "CN¥", "CNY¥"):
        return "CNY"
    return text if len(text) == 3 and text.isalpha() else None


def reserved_cents(
    db: Session, service_steam_id: str, currency: str | None = None
) -> int:
    """某服务账号当前被未释放订单占用的余额（最小货币单位）。

    已超过支付期限但还没被扫描取消的订单不再计入，避免浏览页因为一笔过期单而误判
    余额不足；真正的状态迁移仍由 ``expire_pending_orders`` 完成。
    """

    statement = select(GameOrder).where(
        GameOrder.service_steam_id == service_steam_id,
        GameOrder.reservation_released_at.is_(None),
        GameOrder.status.in_(_RESERVING_STATUSES),
    )
    if currency:
        statement = statement.where(GameOrder.reserved_currency == currency)

    now = utc_now()
    total = 0
    for order in db.scalars(statement).all():
        if (
            order.status == PENDING_PAYMENT
            and order.expires_at is not None
            and ensure_utc(order.expires_at) <= now
        ):
            continue
        total += int(order.reserved_cents or 0)
    return total


def _fetch_available_wallet_balance(
    db: Session, account, price_currency: str | None
) -> tuple[dict, int]:
    """强制回源读取钱包余额，返回 (余额结构, 扣除未释放预扣后的可用金额)。

    下单必须用实时余额：60 秒缓存可能已经低于上一单预扣后的真实余额。余额未知、
    币种不一致时直接拒绝下单，避免先收钱再发现付不出去。
    """

    balance = service_accounts.cached_wallet_balance(account, refresh=True)
    available = balance.get("balance_cents")
    if balance.get("balance_status") != WalletBalanceStatus.READY or available is None:
        raise SteamServiceError(
            _BALANCE_UNAVAILABLE_ERROR,
            status_code=503,
            code="balance_unavailable",
        )

    wallet_currency = currency_code(balance.get("balance_currency"))
    price_code = currency_code(price_currency)
    if wallet_currency and price_code and wallet_currency != price_code:
        raise SteamServiceError(
            _BALANCE_CURRENCY_ERROR,
            status_code=409,
            code="balance_currency_mismatch",
        )

    held = reserved_cents(db, account.steam_id, wallet_currency or price_code)
    return balance, max(0, int(available) - held)


def _release_reservation(order: GameOrder, now: datetime) -> None:
    """释放订单占用的余额；幂等，重复调用不会改变已写入的释放时间。"""

    if order.reservation_released_at is not None:
        return
    order.reservation_released_at = now
    order.updated_at = now


# --- 自动购买（Steam 钱包） ---


def _select_matching_store_package_id(details: dict, order: GameOrder) -> int:
    """按订单价格挑选对应的 Steam package，避免买到同 app 的其它版本。"""

    price = details.get("price") or {}
    if price.get("final_cents") != order.price_cents:
        raise SteamServiceError(
            _PURCHASE_PRICE_CHANGED_ERROR,
            status_code=409,
            code="purchase_price_changed",
        )

    packages = [
        item
        for item in details.get("packages") or []
        if isinstance(item, dict) and item.get("package_id") is not None
    ]
    matching = [item for item in packages if item.get("final_cents") == order.price_cents]
    if not matching and len(packages) == 1 and packages[0].get("final_cents") in (None, order.price_cents):
        matching = packages
    if not matching:
        raise SteamServiceError(
            _PURCHASE_PACKAGE_ERROR,
            status_code=409,
            code="purchase_package_unavailable",
        )
    return int(matching[0]["package_id"])


def _today_purchased_cents(db: Session, service_steam_id: str) -> int:
    """该服务账号今天（UTC）已经自动扣款的金额，用于日限额。"""

    start = utc_now().replace(hour=0, minute=0, second=0, microsecond=0)
    orders = db.scalars(
        select(GameOrder).where(
            GameOrder.service_steam_id == service_steam_id,
            GameOrder.purchase_status.in_((PURCHASE_PURCHASED, PURCHASE_UNCONFIRMED)),
            GameOrder.purchased_at.is_not(None),
        )
    ).all()
    total = 0
    for order in orders:
        if order.purchase_cents and ensure_utc(order.purchased_at) >= start:
            total += int(order.purchase_cents)
    return total


def _wait_for_gift_copy(
    db: Session, order: GameOrder, service_steam_id: str
) -> ServiceGift | None:
    """扣款成功后短时间轮询库存；副本是「已经买过」的最终证据。"""

    deadline = time.monotonic() + max(0.0, STEAM_GAME_AUTO_PURCHASE_GIFT_WAIT_SECONDS)
    while True:
        gift = _ensure_gift_for_delivery(db, order, service_steam_id)
        if gift is not None:
            return gift
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        time.sleep(min(2.0, remaining))


def _auto_purchase_gift(
    db: Session,
    order: GameOrder,
    account,
    session_id: str,
    login_secure: str,
) -> ServiceGift | None:
    """尝试用服务账号钱包买下订单游戏；调用方负责把异常写回订单。

    失败分两类：确定没有扣款（failed）与无法确认是否扣款（unconfirmed）。
    后者绝不允许再次自动扣款，只能等礼物副本出现或人工核对。
    """

    if not STEAM_GAME_AUTO_PURCHASE:
        raise SteamServiceError(
            _PURCHASE_DISABLED_ERROR, status_code=409, code="purchase_disabled"
        )

    # 进入扣款前先落库调用方可能存在的缓存/资格变更；后续并发失败需要 rollback。
    db.commit()

    service_steam_id = account.steam_id
    purchase_status = order.purchase_status or PURCHASE_NONE

    if purchase_status == PURCHASE_PURCHASED:
        raise SteamServiceError(
            _PURCHASE_CONFIRMED_WAITING_ERROR,
            status_code=409,
            code="purchase_pending_gift",
        )
    if purchase_status == PURCHASE_UNCONFIRMED:
        raise SteamServiceError(
            _PURCHASE_UNCONFIRMED_ERROR,
            status_code=409,
            code="purchase_unconfirmed",
        )

    with _wallet_purchase_lock:
        # 持锁后重新确认状态，避免两个请求同时进入扣款。
        db.refresh(order)
        purchase_status = order.purchase_status or PURCHASE_NONE
        if purchase_status in (PURCHASE_PURCHASED, PURCHASE_UNCONFIRMED):
            message = (
                _PURCHASE_CONFIRMED_WAITING_ERROR
                if purchase_status == PURCHASE_PURCHASED
                else _PURCHASE_UNCONFIRMED_ERROR
            )
            raise SteamServiceError(
                message,
                status_code=409,
                code=(
                    "purchase_pending_gift"
                    if purchase_status == PURCHASE_PURCHASED
                    else "purchase_unconfirmed"
                ),
            )
        if purchase_status == PURCHASE_PURCHASING:
            age = utc_now() - ensure_utc(order.updated_at)
            if age.total_seconds() < _PURCHASE_STALE_SECONDS:
                raise SteamServiceError(
                    _PURCHASE_IN_PROGRESS_ERROR,
                    status_code=409,
                    code="purchase_in_progress",
                )
            # 上一次进程在扣款途中中断；不能假设没扣款，转为人工核对。
            order.purchase_status = PURCHASE_UNCONFIRMED
            order.purchase_error = _PURCHASE_UNCONFIRMED_ERROR
            order.updated_at = utc_now()
            db.commit()
            raise SteamServiceError(
                _PURCHASE_UNCONFIRMED_ERROR,
                status_code=409,
                code="purchase_unconfirmed",
            )

        if (
            STEAM_GAME_AUTO_PURCHASE_MAX_ATTEMPTS > 0
            and (order.purchase_attempts or 0) >= STEAM_GAME_AUTO_PURCHASE_MAX_ATTEMPTS
        ):
            raise SteamServiceError(
                _PURCHASE_ATTEMPTS_ERROR,
                status_code=409,
                code="purchase_attempt_limit",
            )

        # 同一服务账号同时只允许一笔扣款，避免 abortPendingTransactions 互相取消。
        for other in db.scalars(
            select(GameOrder).where(
                GameOrder.service_steam_id == service_steam_id,
                GameOrder.purchase_status == PURCHASE_PURCHASING,
                GameOrder.id != order.id,
            )
        ).all():
            age = utc_now() - ensure_utc(other.updated_at)
            if age.total_seconds() < _PURCHASE_STALE_SECONDS:
                raise SteamServiceError(
                    _PURCHASE_IN_PROGRESS_ERROR,
                    status_code=409,
                    code="purchase_in_progress",
                )

        if (
            STEAM_GAME_AUTO_PURCHASE_MAX_CENTS > 0
            and order.price_cents > STEAM_GAME_AUTO_PURCHASE_MAX_CENTS
        ):
            raise SteamServiceError(
                _PURCHASE_LIMIT_ERROR,
                status_code=409,
                code="purchase_limit_exceeded",
            )

        if STEAM_GAME_AUTO_PURCHASE_DAILY_LIMIT_CENTS > 0:
            spent = _today_purchased_cents(db, service_steam_id)
            if spent + order.price_cents > STEAM_GAME_AUTO_PURCHASE_DAILY_LIMIT_CENTS:
                raise SteamServiceError(
                    _PURCHASE_DAILY_LIMIT_ERROR,
                    status_code=409,
                    code="purchase_daily_limit",
                )

        now_mono = time.monotonic()
        last = _last_purchase_at.get(service_steam_id, 0.0)
        if now_mono - last < STEAM_GAME_AUTO_PURCHASE_MIN_INTERVAL_SECONDS:
            raise SteamServiceError(
                _PURCHASE_RATE_LIMITED_ERROR,
                status_code=409,
                code="purchase_rate_limited",
            )

        # 原子领取扣款权：即使多个进程/线程同时到达，也只有一个能把状态从
        # none/failed/dry_run 改成 purchasing，避免同一订单重复扣款。
        # 数据库的 uq_game_orders_active_purchase 还会保证同一服务账号只有一笔 purchasing。
        try:
            claimed = db.execute(
                update(GameOrder)
                .where(
                    GameOrder.id == order.id,
                    GameOrder.status == PAID,
                    GameOrder.purchase_status.in_(
                        (PURCHASE_NONE, PURCHASE_FAILED, PURCHASE_DRY_RUN)
                    ),
                )
                .values(
                    purchase_status=PURCHASE_PURCHASING,
                    purchase_attempts=GameOrder.purchase_attempts + 1,
                    purchase_error=None,
                    updated_at=utc_now(),
                )
            )
            if claimed.rowcount != 1:
                db.rollback()
                raise SteamServiceError(
                    _PURCHASE_IN_PROGRESS_ERROR,
                    status_code=409,
                    code="purchase_in_progress",
                )
            db.commit()
        except IntegrityError as exc:
            # 另一笔订单已经处于 purchasing；唯一索引兜底。
            db.rollback()
            raise SteamServiceError(
                _PURCHASE_IN_PROGRESS_ERROR,
                status_code=409,
                code="purchase_in_progress",
            ) from exc
        db.refresh(order)
        # 无论成败都记录本次尝试，避免失败后被立刻重复触发、频繁打 Steam。
        _last_purchase_at[service_steam_id] = now_mono

        try:
            details = steam_service.fetch_game_details(order.app_id)
            package_id = _select_matching_store_package_id(details, order)
        except SteamServiceError as exc:
            order.purchase_status = PURCHASE_FAILED
            order.purchase_error = exc.detail[:500]
            order.updated_at = utc_now()
            db.commit()
            raise

        try:
            result = steam_service.purchase_gift_copy(
                order.app_id,
                package_id,
                session_id=session_id,
                login_secure=login_secure,
                cookie_jar=service_accounts.cookie_jar(account),
                country=STEAM_GAME_AUTO_PURCHASE_COUNTRY or "CN",
                language="english",
                expected_cents=order.price_cents,
                expected_currency=order.currency,
                dry_run=STEAM_GAME_AUTO_PURCHASE_DRY_RUN,
            )
        except SteamPurchaseUnconfirmed as exc:
            order.purchase_status = PURCHASE_UNCONFIRMED
            order.purchase_reference = exc.transid
            order.purchase_error = _PURCHASE_UNCONFIRMED_ERROR
            order.updated_at = utc_now()
            db.commit()
            raise SteamServiceError(
                _PURCHASE_UNCONFIRMED_ERROR,
                status_code=409,
                code="purchase_unconfirmed",
            ) from exc
        except SteamServiceError as exc:
            order.purchase_status = PURCHASE_FAILED
            order.purchase_error = exc.detail[:500]
            order.updated_at = utc_now()
            db.commit()
            raise
        except Exception as exc:  # noqa: BLE001 - 未预期异常也不能让订单卡在 purchasing
            order.purchase_status = PURCHASE_FAILED
            order.purchase_error = f"Automatic purchase failed: {type(exc).__name__}"[:500]
            order.updated_at = utc_now()
            db.commit()
            raise SteamServiceError(
                "Automatic purchase failed", status_code=502, code="purchase_failed"
            ) from exc

        if result.get("dry_run"):
            order.purchase_status = PURCHASE_DRY_RUN
            order.purchase_error = _PURCHASE_DRY_RUN_ERROR
            order.updated_at = utc_now()
            db.commit()
            raise SteamServiceError(
                _PURCHASE_DRY_RUN_ERROR,
                status_code=409,
                code="purchase_dry_run",
            )

        now = utc_now()
        order.purchase_status = PURCHASE_PURCHASED
        order.purchase_reference = str(result.get("transid") or "") or None
        order.purchase_cents = result.get("total_cents")
        order.purchase_currency = result.get("currency") or order.currency
        order.purchased_at = now
        order.purchase_error = (
            None
            if result.get("verified")
            else "Purchase completed; Steam transaction verification is pending"
        )
        order.updated_at = now
        db.commit()

    gift = _wait_for_gift_copy(db, order, service_steam_id)
    if gift is None:
        order.purchase_error = _PURCHASE_CONFIRMED_WAITING_ERROR
        order.updated_at = utc_now()
        db.commit()
        raise SteamServiceError(
            _PURCHASE_CONFIRMED_WAITING_ERROR,
            status_code=409,
            code="purchase_pending_gift",
        )
    return gift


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

    friends, _, _ = service_friends.sync_service_friends(db, service_steam_id)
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


def sync_service_gifts(
    db: Session, *, force: bool = False, service_steam_id: str | None = None
) -> list[ServiceGift]:
    """读取指定服务账号库存中的礼物副本并更新本地缓存。"""

    account = _require_service_account(service_steam_id)
    service_steam_id = account.steam_id
    if not force and not _gift_cache_needs_refresh(db, service_steam_id):
        return list(
            db.scalars(
                select(ServiceGift)
                .where(ServiceGift.service_steam_id == service_steam_id)
                .order_by(ServiceGift.app_id, ServiceGift.gift_id)
            ).all()
        )

    # 服务账号库存通常是私密的，读取时必须带上该账号的 Cookie。
    remote_gifts = steam_service.fetch_gift_inventory(
        service_steam_id,
        service_account=True,
        cookie_jar=service_accounts.cookie_jar(account),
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
    service_steam_id: str | None = None,
) -> GameOrder:
    """创建待支付订单，并按所选服务账号的 Steam 钱包余额预扣。

    不再读取或锁定服务账号库存：余额足够即可下单，支付后再匹配礼物副本。
    读余额、算预扣、写订单全程持模块锁，避免同一余额被并发订单重复占用。
    """

    with _order_creation_lock:
        # 先取消本用户已超时的订单，释放它们占用的预扣，再计算可用余额。
        expire_pending_orders(db, user_id=user_id)

        binding = require_bound_steam_account(db, user_id)
        account = _require_service_account(service_steam_id)
        service_steam_id = account.steam_id
        _require_service_store_session(account)
        # 下单前确认服务账号已与绑定账号成为好友，且好友时长满足 Steam 的
        # 赠送限制；不满足时不创建订单、不预扣余额，避免付款后无法赠送。
        gift_eligibility.ensure_service_gift_eligibility(
            db, user_id, service_steam_id=service_steam_id
        )

        details = steam_service.fetch_game_details(app_id)

        # 避免 DLC、工具与视频等非游戏条目走单品游戏赠送流程。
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

        price_cents = int(price["final_cents"])
        price_currency = str(price.get("currency") or "") or None
        balance, available = _fetch_available_wallet_balance(db, account, price_currency)
        if available < price_cents:
            raise SteamServiceError(
                _INSUFFICIENT_BALANCE_ERROR,
                status_code=409,
                code="insufficient_balance",
            )

        now = utc_now()
        order = GameOrder(
            user_id=user_id,
            app_id=app_id,
            game_name=details["name"][:512],
            recipient_steam_id=binding.steam_id,
            service_steam_id=service_steam_id,
            price_cents=price_cents,
            currency=price_currency or "CNY",
            price_formatted=price.get("final_formatted") or _format_price(price),
            reserved_cents=price_cents,
            reserved_currency=(
                currency_code(balance.get("balance_currency"))
                or currency_code(price_currency)
                or "CNY"
            ),
            status=PENDING_PAYMENT,
            message=message or None,
            signature=signature or None,
            created_at=now,
            updated_at=now,
            expires_at=now + timedelta(seconds=STEAM_ORDER_HOLD_SECONDS),
        )
        db.add(order)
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
    """支付后匹配可用于赠送的礼物副本；没有时返回 None，不再视为缺货失败。

    先复用订单已锁定的副本（旧流程订单），再同步库存尝试锁定一份新副本。
    找不到副本说明服务账号还没购买该游戏，由调用方保持 paid 并提示采购。
    """

    gift = db.get(ServiceGift, order.gift_id) if order.gift_id else None
    if gift is not None and gift.service_steam_id != service_steam_id:
        # 服务账号已切换，旧账号锁定的礼物不能再用新会话赠送。
        gift = None
    if gift is not None and gift.status == GIFT_RESERVED and gift.order_id == order.id:
        return gift
    if gift is not None and gift.status == GIFT_SENT:
        return gift

    # 锁定丢失或服务账号库存发生变化：重新同步并锁定。
    sync_service_gifts(db, force=True, service_steam_id=service_steam_id)
    gift = _reserve_gift(db, order, service_steam_id)
    if gift is None:
        return None
    order.gift_id = gift.gift_id
    db.commit()
    return gift


def deliver_order(db: Session, order: GameOrder) -> GameOrder:
    """用服务账号库存副本赠送；没有副本且开启自动购买时先扣款购买。"""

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

    session_id = ""
    login_secure = ""
    try:
        account = _require_service_account(order.service_steam_id)
        service_steam_id = account.steam_id
        session_id, login_secure = _require_service_store_session(account)
        friend = ensure_service_friend(db, service_steam_id, order.recipient_steam_id)
        # 支付与下单之间可能过去较久，赠送前再确认一次好友时长。
        gift_eligibility.ensure_service_gift_eligibility(
            db, order.user_id, service_steam_id=service_steam_id
        )
    except SteamServiceError as exc:
        # 已支付订单保留 paid 状态，并把失败原因写回订单方便重试与排查。
        _set_error(order, exc.detail, now)
        db.commit()
        _publish_order_event(order, events.GAME_ORDER_FAILED, error=exc.detail[:200])
        raise

    gift = _ensure_gift_for_delivery(db, order, service_steam_id)
    if gift is None and STEAM_GAME_AUTO_PURCHASE:
        try:
            gift = _auto_purchase_gift(db, order, account, session_id, login_secure)
        except SteamServiceError as exc:
            # 自动扣款失败（或无法确认）时保留 paid 与预扣，写回原因供排查/重试。
            _set_error(order, exc.detail, utc_now())
            db.commit()
            _publish_order_event(
                order,
                events.GAME_ORDER_FAILED,
                error=exc.detail[:200],
                code=exc.code,
            )
            raise
    # 自动购买可能耗时几十秒，后续时间戳必须重新取，不能沿用函数入口的 now。
    now = utc_now()
    if gift is None:
        # 未开启自动购买：保留 paid，等服务账号人工采购后重试赠送。
        _set_error(order, _PURCHASE_REQUIRED_ERROR, now)
        db.commit()
        _publish_order_event(
            order,
            events.GAME_ORDER_FAILED,
            error=_PURCHASE_REQUIRED_ERROR,
            code="purchase_required",
        )
        raise SteamServiceError(
            _PURCHASE_REQUIRED_ERROR,
            status_code=409,
            code="purchase_required",
        )
    if gift.status == GIFT_SENT:
        order.status = GIFTED
        order.gifted_at = now
        order.updated_at = now
        order.error = None
        _release_reservation(order, now)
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
            cookie_jar=service_accounts.cookie_jar(account),
            session_id=session_id,
            login_secure=login_secure,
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
    # 副本已经送出，钱包里的对应金额不再需要继续占用；余额缓存下次读取会反映实际扣款。
    _release_reservation(order, now)
    db.commit()
    db.refresh(order)
    _publish_order_event(order, events.GAME_ORDER_GIFTED)
    return order


def mark_paid(
    db: Session,
    order: GameOrder,
    payment_reference: str | None,
    *,
    deliver: bool = True,
) -> GameOrder:
    """确认支付并触发赠送；``deliver=False`` 时只落支付状态，由调用方后台履约。"""

    if order.status == GIFTED:
        return order
    if order.status == CANCELLED:
        raise SteamServiceError("Order is not awaiting payment", status_code=409)
    if order.status == PENDING_PAYMENT:
        now = utc_now()
        if order.expires_at is not None and ensure_utc(order.expires_at) <= now:
            _release_gift(db, order)
            _release_reservation(order, now)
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
    if not deliver:
        return order
    return deliver_order(db, order)


def deliver_order_by_id(order_id: int) -> None:
    """后台履约入口：使用独立会话，异常只写日志，不影响支付回调的响应。"""

    db = SessionLocal()
    try:
        order = db.get(GameOrder, order_id)
        if order is None or order.status != PAID:
            return
        try:
            deliver_order(db, order)
        except SteamServiceError as exc:
            logger.warning(
                "Background game delivery failed for order %s: %s",
                order_id,
                exc.detail,
            )
        except Exception:  # noqa: BLE001 - 后台任务异常不能影响后续请求
            logger.exception("Unexpected error while delivering game order %s", order_id)
    finally:
        db.close()


def has_pending_orders(db: Session) -> bool:
    return (
        db.scalar(
            select(GameOrder.id)
            .where(GameOrder.status == PENDING_PAYMENT)
            .limit(1)
        )
        is not None
    )


def retry_paid_orders_once(limit: int = 5) -> int:
    """补偿扫描：处理 paid 但未 gifted 的订单，覆盖回调后台任务丢失/进程重启。

    当 `game_shop` 关闭且无存量 `paid` 订单时立即跳过，避免非游戏模式下的空转开销。
    只处理 ``none`` / ``failed`` / ``dry_run`` / ``purchased``：
    ``purchasing`` 由正在执行的请求负责，``unconfirmed`` 必须人工核对。
    """

    db = SessionLocal()
    processed = 0
    try:
        if not features.is_feature_enabled(db, FeatureKey.GAME_SHOP):
            has_paid = (
                db.scalar(
                    select(GameOrder.id).where(GameOrder.status == PAID).limit(1)
                )
                is not None
            )
            if not has_paid:
                return 0
        orders = list(
            db.scalars(
                select(GameOrder)
                .where(
                    GameOrder.status == PAID,
                    GameOrder.purchase_status.in_(
                        (
                            PURCHASE_NONE,
                            PURCHASE_FAILED,
                            PURCHASE_DRY_RUN,
                            PURCHASE_PURCHASED,
                        )
                    ),
                )
                .order_by(GameOrder.updated_at)
                .limit(limit)
            ).all()
        )
        now = utc_now()
        for order in orders:
            purchase_status = order.purchase_status or PURCHASE_NONE
            if (
                purchase_status != PURCHASE_PURCHASED
                and STEAM_GAME_AUTO_PURCHASE_MAX_ATTEMPTS > 0
                and (order.purchase_attempts or 0)
                >= STEAM_GAME_AUTO_PURCHASE_MAX_ATTEMPTS
            ):
                continue
            age = now - ensure_utc(order.updated_at)
            if age.total_seconds() < STEAM_GAME_AUTO_PURCHASE_MIN_INTERVAL_SECONDS:
                continue
            # 已扣款但副本未入库：放慢到 5 分钟一次，避免日志与库存请求刷屏。
            if purchase_status == PURCHASE_PURCHASED and age.total_seconds() < 300:
                continue
            try:
                deliver_order(db, order)
            except SteamServiceError as exc:
                logger.info(
                    "Auto retry for game order %s failed: %s", order.id, exc.detail
                )
            except Exception:  # noqa: BLE001 - 单笔失败不能中断整轮扫描
                logger.exception("Unexpected auto retry error for game order %s", order.id)
            processed += 1
            db.expire_all()
        return processed
    finally:
        db.close()


def _game_maintenance_sleep_seconds() -> float:
    """非游戏模式下且无待履约游戏订单时拉长空转间隔，降低后台唤醒开销。"""

    db = SessionLocal()
    try:
        if features.is_feature_enabled(db, FeatureKey.GAME_SHOP):
            return STEAM_GAME_AUTO_PURCHASE_RETRY_INTERVAL_SECONDS
        has_paid = (
            db.scalar(select(GameOrder.id).where(GameOrder.status == PAID).limit(1))
            is not None
        )
        if has_paid:
            return STEAM_GAME_AUTO_PURCHASE_RETRY_INTERVAL_SECONDS
        return max(STEAM_GAME_AUTO_PURCHASE_RETRY_INTERVAL_SECONDS, 300.0)
    except Exception:  # noqa: BLE001
        return STEAM_GAME_AUTO_PURCHASE_RETRY_INTERVAL_SECONDS
    finally:
        db.close()


async def maintenance_loop() -> None:
    """后台补偿任务：定期重试 paid 订单；非游戏模式自动降频空转。"""

    while True:
        try:
            await asyncio.to_thread(retry_paid_orders_once)
        except Exception:  # noqa: BLE001 - 守护任务不能退出
            logger.exception("Game order maintenance scan failed")
        sleep_seconds = await asyncio.to_thread(_game_maintenance_sleep_seconds)
        await asyncio.sleep(sleep_seconds)


def cancel_order(db: Session, user_id: int, order_id: int) -> GameOrder:
    order = get_order(db, user_id, order_id)
    if order.status != PENDING_PAYMENT:
        raise SteamServiceError("Order is not awaiting payment", status_code=409)

    now = utc_now()
    _release_gift(db, order)
    _release_reservation(order, now)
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
    """取消超过支付期限的订单并释放预扣余额（以及旧流程锁定的礼物副本）。"""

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
        _release_reservation(order, now)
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
        _release_reservation(order, now)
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
