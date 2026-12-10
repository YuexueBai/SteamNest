"""游戏订单与「服务账号余额预扣 + 自动购买赠送」流程。

用户从 Steam 游戏目录选择游戏并下单时，按所选服务账号的 Steam 钱包可用余额预扣
（``reserved_cents``），取消 / 超时 / 解绑 / 赠送成功时释放，不再依赖库存份数。
支付成功后，若服务账号已有待交付副本则直接赠送，否则用服务账号 Steam 钱包自动购买
成礼物副本并赠送给已加好友的收礼人；自动购买关闭或失败时订单保持 ``paid``，可重试。
"""

import asyncio
import json
import logging
import math
import secrets
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

import app.integrations.alipay as alipay_service
import app.domains.account.features as features
import app.domains.games.pricing as game_pricing
import app.domains.games.eligibility as gift_eligibility
import app.domains.payments.lifecycle as payment_lifecycle
import app.integrations.steam.accounts as service_accounts
import app.integrations.steam.friends_cache as service_friends
import app.integrations.steam.checkout as steam_checkout
import app.integrations.steam.store as steam_store
import app.integrations.steam.store_cache as steam_store_cache
from app.infra import redis_store
from app.core import config
from app.infra import events
from app.framework.cache import Singleflight, app_cache
from app.core.config import (
    STEAM_GAME_AUTO_PURCHASE,
    STEAM_GAME_AUTO_PURCHASE_COUNTRY,
    STEAM_GAME_AUTO_PURCHASE_DAILY_LIMIT_CENTS,
    STEAM_GAME_AUTO_PURCHASE_DRY_RUN,
    STEAM_GAME_AUTO_PURCHASE_MAX_CENTS,
    STEAM_GAME_AUTO_PURCHASE_MAX_ATTEMPTS,
    STEAM_GAME_AUTO_PURCHASE_MIN_INTERVAL_SECONDS,
    STEAM_GAME_AUTO_PURCHASE_RETRY_INTERVAL_SECONDS,
    STEAM_ORDER_HOLD_SECONDS,
)
from app.core.database import SessionLocal, begin_immediate
from app.core.domain_types import (
    FeatureKey,
    GameOrderStatus,
    GamePurchaseStatus,
    SERVICE_STEAM_ID_NOT_CONFIGURED_DETAIL,
    WalletBalanceStatus,
    extract_steam_id_from_login_secure,
    require_bound_steam_account,
)
from app.core.models import (
    GameOrder,
    ServiceFriend,
    SteamAccount,
)
from app.core.security import ensure_utc, utc_now
from app.integrations.steam.checkout import (
    SteamPurchaseNotCharged,
    SteamPurchaseUnconfirmed,
)
from app.integrations.steam.http import SteamServiceError

logger = logging.getLogger(__name__)

# 下单时「读余额 → 算预扣 → 写订单」必须串行，避免同一服务账号的余额被并发订单重复占用。
# 进程内用此锁串行化，SQLite 跨进程由 BEGIN IMMEDIATE 兜底；换 PostgreSQL 后应改为行锁或 SERIALIZABLE 事务。
_order_creation_lock = threading.Lock()

# 自动扣款同一时间只允许一个订单；同一账号两次扣款之间还要满足最小间隔。
_wallet_purchase_lock = threading.Lock()
_last_purchase_at: dict[str, float] = {}
_PURCHASE_STALE_SECONDS = 600

# Steam 服务账号同一时刻只有一个全局购物车；试算（quote）与正式扣款必须共用同一把互斥锁。
# 当前为单进程线程锁；后续多进程部署时应替换为 Redis 分布式锁。
_cart_locks_guard = threading.Lock()
_cart_locks: dict[str, threading.Lock] = {}

# 报价缓存（默认 300s 成功 / 60s 不可赠）与报价快照（600s），统一迁入 app_cache + Singleflight；
# 显式 refresh=True 增加 15s 单用户+标的冷却节流，防止重复点击穿透购物车试算。
_QUOTE_SNAPSHOT_TTL_SECONDS = 600
_QUOTE_REFRESH_COOLDOWN_SECONDS = 15.0
_QUOTE_CACHE_TAG = "game_quote"
_quote_flight = Singleflight()

_QUOTE_EXPIRED_ERROR = "The quote has expired; please refresh the price and try again"


def _cart_lock_for(service_steam_id: str) -> threading.Lock:
    """获取指定服务账号的购物车互斥锁，确保试算与自动购买不会并发污染同一购物车。"""

    with _cart_locks_guard:
        lock = _cart_locks.get(service_steam_id)
        if lock is None:
            lock = threading.Lock()
            _cart_locks[service_steam_id] = lock
        return lock


def _get_cached_quote(cache_key: str) -> dict | None:
    cached = app_cache.get(cache_key, clone=True)
    if isinstance(cached, dict):
        return cached
    remote = redis_store.get_json(f"steamnest:c:{cache_key}")
    if isinstance(remote, dict):
        ttl = (
            config.STEAM_QUOTE_CACHE_TTL_SECONDS
            if remote.get("giftable")
            else config.STEAM_QUOTE_BLOCKED_CACHE_TTL_SECONDS
        )
        app_cache.set(
            cache_key,
            remote,
            ttl=ttl,
            tags=(_QUOTE_CACHE_TAG,),
            use_redis=False,
        )
        return dict(remote)
    return None


def _set_cached_quote(cache_key: str, payload: dict, ttl_seconds: float) -> None:
    app_cache.set(
        cache_key,
        dict(payload),
        ttl=max(float(ttl_seconds), 1.0),
        tags=(_QUOTE_CACHE_TAG,),
        use_redis=True,
    )


def _store_quote_snapshot(quote_id: str, snapshot: dict, ttl_seconds: int) -> None:
    key = f"quote_snap:{quote_id}"
    app_cache.set(
        key,
        dict(snapshot),
        ttl=max(float(ttl_seconds), 1.0),
        tags=(_QUOTE_CACHE_TAG,),
        use_redis=True,
    )


def _load_quote_snapshot(quote_id: str) -> dict | None:
    key = f"quote_snap:{quote_id}"
    cached = app_cache.get(key, clone=True)
    if isinstance(cached, dict):
        return cached
    remote = redis_store.get_json(f"steamnest:c:{key}")
    if isinstance(remote, dict):
        return dict(remote)
    return None


def _clear_quote_memory_for_tests() -> None:
    """清理进程内报价缓存与快照（仅供单元测试隔离使用）。"""

    app_cache.invalidate(tags=(_QUOTE_CACHE_TAG,))

# 模块内短别名（权威定义位于 app.core.domain_types）。
PENDING_PAYMENT = GameOrderStatus.PENDING_PAYMENT.value
PAID = GameOrderStatus.PAID.value
GIFTED = GameOrderStatus.GIFTED.value
CANCELLED = GameOrderStatus.CANCELLED.value
REFUNDING = GameOrderStatus.REFUNDING.value
REFUNDED = GameOrderStatus.REFUNDED.value

PURCHASE_NONE = GamePurchaseStatus.NONE.value
PURCHASE_PURCHASING = GamePurchaseStatus.PURCHASING.value
PURCHASE_PURCHASED = GamePurchaseStatus.PURCHASED.value
PURCHASE_FAILED = GamePurchaseStatus.FAILED.value
PURCHASE_UNCONFIRMED = GamePurchaseStatus.UNCONFIRMED.value
PURCHASE_DRY_RUN = GamePurchaseStatus.DRY_RUN.value

# 未释放预扣计入可用余额的订单状态；gifted / cancelled / refunded 不再占用。
_RESERVING_STATUSES = (PENDING_PAYMENT, PAID, REFUNDING)

_SERVICE_NOT_FRIEND_ERROR = "The service account has not added this Steam account as a friend"
_SERVICE_STORE_SESSION_ERROR = (
    "Steam service store session is not configured; update STEAM_AWARD_ACCOUNT_CONFIG"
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
_DELIVERY_DISABLED_ERROR = (
    "Game delivery is disabled by configuration; "
    "payment confirmed without sending the Steam gift"
)


def is_delivery_enabled() -> bool:
    """是否执行游戏赠送的最终交货步骤（Steam 扣款与发礼物）。

    沙箱支付宝模式下默认阻止真实 Steam 扣款交付，除非显式开启
    ``STEAM_ALLOW_SANDBOX_REAL_DELIVERY=true``。
    """

    if not config.STEAM_GAME_DELIVERY_ENABLED:
        return False
    if (
        alipay_service.is_alipay_enabled()
        and config.ALIPAY_IS_SANDBOX
        and not config.STEAM_ALLOW_SANDBOX_REAL_DELIVERY
    ):
        return False
    return True


def record_delivery_disabled(db: Session, order: GameOrder) -> GameOrder:
    """关闭交货开关时，在 paid 订单上记录明确提示且不触发任何 Steam 交货调用。"""

    now = utc_now()
    _set_error(order, _DELIVERY_DISABLED_ERROR, now)
    db.commit()
    db.refresh(order)
    logger.info(
        "Skipped final Steam game delivery for order %s (STEAM_GAME_DELIVERY_ENABLED=false)",
        order.id,
    )
    return order


def _order_steam_price_cents(order: GameOrder) -> int:
    """订单对应的 Steam 商店实际结账金额（分）；旧订单无快照时回退取预扣或实收金额。"""

    if order.steam_price_cents is not None:
        return int(order.steam_price_cents)
    if order.reserved_cents:
        return int(order.reserved_cents)
    return int(order.price_cents)


def _publish_order_event(order: GameOrder, event_type: str, **extra: object) -> None:
    """发布订单领域事件；Kafka 未配置/不可用时 publish_event 自身降级。"""

    payload: dict[str, object] = {
        "order_id": order.id,
        "user_id": order.user_id,
        "app_id": order.app_id,
        "status": order.status,
        "price_cents": order.price_cents,
        "steam_price_cents": _order_steam_price_cents(order),
        "discount_rate_bps": order.discount_rate_bps,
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
    db: Session,
    account,
    price_currency: str | None,
    *,
    required_cents: int = 0,
) -> tuple[dict, int]:
    """方案 A 余额校验：默认信任「缓存快照 - 本地实时预扣」，仅缓存异常或余量吃紧时兜底回源。

    - 缓存可用且扣除预扣后的估算可用余额 >= ``ceil(required_cents * STEAM_ORDER_TIGHT_BALANCE_RATIO)``
      时直接放行，零同步 Steam 请求，随后由下单事件置脏、后台 30 秒合并校平；
    - 若缓存状态非 READY / 缺失，或估算可用余额吃紧，则强制回源一次防止超卖。
    """

    balance = service_accounts.cached_wallet_balance(account, refresh=False)
    cents = balance.get("balance_cents")
    wallet_currency = currency_code(balance.get("balance_currency"))
    price_code = currency_code(price_currency)

    needs_refresh = (
        balance.get("balance_status") != WalletBalanceStatus.READY or cents is None
    )
    if not needs_refresh:
        held = reserved_cents(db, account.steam_id, wallet_currency or price_code)
        estimated_available = max(0, int(cents) - held)
        tight_threshold = (
            int(math.ceil(required_cents * config.STEAM_ORDER_TIGHT_BALANCE_RATIO))
            if required_cents > 0
            else 0
        )
        if required_cents > 0 and estimated_available < tight_threshold:
            needs_refresh = True

    if needs_refresh:
        balance = service_accounts.cached_wallet_balance(account, refresh=True)
        cents = balance.get("balance_cents")
        wallet_currency = currency_code(balance.get("balance_currency"))

    if balance.get("balance_status") != WalletBalanceStatus.READY or cents is None:
        raise SteamServiceError(
            _BALANCE_UNAVAILABLE_ERROR,
            status_code=503,
            code="balance_unavailable",
        )

    if wallet_currency and price_code and wallet_currency != price_code:
        raise SteamServiceError(
            _BALANCE_CURRENCY_ERROR,
            status_code=409,
            code="balance_currency_mismatch",
        )

    held = reserved_cents(db, account.steam_id, wallet_currency or price_code)
    return balance, max(0, int(cents) - held)


# --- 自动购买（Steam 钱包） ---


def _select_matching_store_package_id(details: dict, order: GameOrder) -> int:
    """按订单的 Steam 下单价挑选对应的 Steam package，避免买到同 app 的其它版本。"""

    expected_steam_cents = _order_steam_price_cents(order)
    price = details.get("price") or {}
    if price.get("final_cents") != expected_steam_cents:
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
    matching = [item for item in packages if item.get("final_cents") == expected_steam_cents]
    if not matching and len(packages) == 1 and packages[0].get("final_cents") in (None, expected_steam_cents):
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


def _resolve_order_package_id(order: GameOrder) -> int:
    """优先复用商店详情缓存映射 package_id，缓存未命中或价格不符时回源刷新一次。

    真实结账金额仍会由现代购物车 AddItemsToCart + checkout/getfinalprice 双重权威核对。
    """

    try:
        cached = steam_store_cache.get_game_details(order.app_id)
        if isinstance(cached, dict):
            return _select_matching_store_package_id(cached, order)
    except SteamServiceError:
        pass
    details = steam_store_cache.get_game_details(order.app_id, force=True)
    return _select_matching_store_package_id(details, order)


def _resolve_order_target(order: GameOrder) -> tuple[int | None, int | None]:
    """解析订单锁定的 Steam 购买标的，返回 ``(package_id, bundle_id)``。

    新订单直接按持久化的 ``package_id`` / ``bundle_id`` 精准履约；
    仅当历史旧订单两列均为空时才回退到旧的按金额反查 ``package_id`` 逻辑。
    """

    if order.item_type == "bundle" and order.bundle_id is not None:
        return None, int(order.bundle_id)
    if order.package_id is not None:
        return int(order.package_id), None
    return _resolve_order_package_id(order), None


@dataclass
class _FinalizeState:
    started: bool = False
    transid: str | None = None


def _assert_purchase_not_started(order: GameOrder) -> None:
    purchase_status = order.purchase_status or PURCHASE_NONE
    if purchase_status == PURCHASE_PURCHASED:
        raise SteamServiceError(
            _PURCHASE_CONFIRMED_WAITING_ERROR,
            status_code=409,
            code="purchase_pending_gift",
        )
    if purchase_status == PURCHASE_UNCONFIRMED or order.purchase_reference:
        raise SteamServiceError(
            _PURCHASE_UNCONFIRMED_ERROR,
            status_code=409,
            code="purchase_unconfirmed",
        )


def _guard_auto_purchase_locked(
    db: Session,
    order: GameOrder,
    service_steam_id: str,
) -> tuple[int, float]:
    """持锁后复核订单状态、尝试次数、并发扣款、金额与频率限制。"""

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
    if order.purchase_reference:
        # 订单已记录 Steam 交易号（transid），说明曾进入或完成过最终扣款；
        # 严禁再次建单扣款，必须转入 unconfirmed 由人工核对。
        order.purchase_status = PURCHASE_UNCONFIRMED
        order.purchase_error = (order.purchase_error or _PURCHASE_UNCONFIRMED_ERROR)[:500]
        order.updated_at = utc_now()
        db.commit()
        raise SteamServiceError(
            _PURCHASE_UNCONFIRMED_ERROR,
            status_code=409,
            code="purchase_unconfirmed",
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

    expected_steam_cents = _order_steam_price_cents(order)
    if (
        STEAM_GAME_AUTO_PURCHASE_MAX_CENTS > 0
        and expected_steam_cents > STEAM_GAME_AUTO_PURCHASE_MAX_CENTS
    ):
        raise SteamServiceError(
            _PURCHASE_LIMIT_ERROR,
            status_code=409,
            code="purchase_limit_exceeded",
        )

    now_mono = time.monotonic()
    last = _last_purchase_at.get(service_steam_id, 0.0)
    if now_mono - last < STEAM_GAME_AUTO_PURCHASE_MIN_INTERVAL_SECONDS:
        raise SteamServiceError(
            _PURCHASE_RATE_LIMITED_ERROR,
            status_code=409,
            code="purchase_rate_limited",
        )
    return expected_steam_cents, now_mono


def _claim_purchase_attempt(
    db: Session,
    order: GameOrder,
    service_steam_id: str,
    expected_steam_cents: int,
) -> None:
    """在 BEGIN IMMEDIATE 内检查日限额并原子领取 purchasing 扣款权。"""

    try:
        begin_immediate(db)
        if STEAM_GAME_AUTO_PURCHASE_DAILY_LIMIT_CENTS > 0:
            spent = _today_purchased_cents(db, service_steam_id)
            if spent + expected_steam_cents > STEAM_GAME_AUTO_PURCHASE_DAILY_LIMIT_CENTS:
                db.rollback()
                raise SteamServiceError(
                    _PURCHASE_DAILY_LIMIT_ERROR,
                    status_code=409,
                    code="purchase_daily_limit",
                )

        claimed = db.execute(
            update(GameOrder)
            .where(
                GameOrder.id == order.id,
                GameOrder.status == PAID,
                GameOrder.purchase_status.in_(
                    (PURCHASE_NONE, PURCHASE_FAILED, PURCHASE_DRY_RUN)
                ),
                GameOrder.purchase_reference.is_(None),
            )
            .values(
                purchase_status=PURCHASE_PURCHASING,
                purchase_attempts=GameOrder.purchase_attempts + 1,
                purchase_error=None,
                updated_at=utc_now(),
            )
            .execution_options(synchronize_session=False)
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


def _resolve_purchase_credentials(
    db: Session,
    order: GameOrder,
    account,
) -> tuple[int | None, int | None, str]:
    try:
        package_id, bundle_id = _resolve_order_target(order)
        access_token = service_accounts.store_webapi_token(account)
    except SteamServiceError as exc:
        order.purchase_status = PURCHASE_FAILED
        order.purchase_error = exc.detail[:500]
        order.updated_at = utc_now()
        db.commit()
        raise
    return package_id, bundle_id, access_token


def _persist_purchase_transid(
    db: Session,
    order: GameOrder,
    state: _FinalizeState,
    *,
    expected_steam_cents: int,
    service_steam_id: str,
    transid: str,
    total_cents: int | None,
    currency: str | None,
) -> None:
    clean_transid = str(transid or "").strip()[:64] or None
    state.started = True
    state.transid = clean_transid
    now_ts = utc_now()
    db.execute(
        update(GameOrder)
        .where(
            GameOrder.id == order.id,
            GameOrder.purchase_status == PURCHASE_PURCHASING,
        )
        .values(
            purchase_reference=clean_transid,
            purchase_cents=total_cents,
            purchase_currency=(currency or order.currency),
            updated_at=now_ts,
        )
        .execution_options(synchronize_session=False)
    )
    payment_lifecycle.record_payment_audit(
        db,
        event_type="steam_purchase_finalize_begin",
        order_type="game",
        order_id=order.id,
        amount_cents=total_cents if total_cents is not None else expected_steam_cents,
        voucher=clean_transid,
        detail=json.dumps(
            {
                "service_steam_id": service_steam_id,
                "recipient_steam_id": order.recipient_steam_id,
                "transid": clean_transid,
                "total_cents": total_cents,
                "currency": currency or order.currency,
                "attempt": order.purchase_attempts,
            },
            ensure_ascii=False,
            separators=(",", ":"),
        ),
        commit=False,
    )
    db.commit()
    db.refresh(order)


def _record_purchase_finalize_audit(
    db: Session,
    order: GameOrder,
    state: _FinalizeState,
    *,
    expected_steam_cents: int,
    audit_record: dict[str, object],
) -> None:
    payment_lifecycle.record_payment_audit(
        db,
        event_type="steam_purchase_finalize_result",
        order_type="game",
        order_id=order.id,
        amount_cents=(
            audit_record.get("total_cents")
            if isinstance(audit_record.get("total_cents"), int)
            else expected_steam_cents
        ),
        voucher=str(audit_record.get("transid") or state.transid or "")[:128] or None,
        detail=json.dumps(
            audit_record,
            ensure_ascii=False,
            separators=(",", ":"),
        ),
        commit=True,
    )


def _run_purchase_gift_copy(
    db: Session,
    order: GameOrder,
    account,
    friend: ServiceFriend,
    *,
    package_id: int | None,
    bundle_id: int | None,
    access_token: str,
    expected_steam_cents: int,
    service_steam_id: str,
    session_id: str,
    login_secure: str,
    state: _FinalizeState,
) -> dict:
    with _cart_lock_for(service_steam_id):
        return steam_checkout.purchase_gift_copy(
            order.app_id,
            package_id=package_id,
            bundle_id=bundle_id,
            recipient_steam_id=order.recipient_steam_id,
            recipient_name=friend.personaname,
            access_token=access_token,
            refresh_access_token=lambda: service_accounts.store_webapi_token(
                account, force=True
            ),
            checkout_session_loader=lambda force: service_accounts.checkout_session(
                account, force=force
            ),
            session_id=session_id,
            login_secure=login_secure,
            cookie_jar=service_accounts.cookie_jar(account),
            country=STEAM_GAME_AUTO_PURCHASE_COUNTRY or "CN",
            language="english",
            expected_cents=expected_steam_cents,
            expected_currency=order.currency,
            dry_run=STEAM_GAME_AUTO_PURCHASE_DRY_RUN,
            on_transid_created=lambda transid, total, currency: _persist_purchase_transid(
                db,
                order,
                state,
                expected_steam_cents=expected_steam_cents,
                service_steam_id=service_steam_id,
                transid=transid,
                total_cents=total,
                currency=currency,
            ),
            on_finalize_audit=lambda record: _record_purchase_finalize_audit(
                db,
                order,
                state,
                expected_steam_cents=expected_steam_cents,
                audit_record=record,
            ),
        )


def _record_purchase_success(
    db: Session,
    order: GameOrder,
    service_steam_id: str,
    expected_steam_cents: int,
    result: dict,
) -> GameOrder:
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
    purchase_ref = str(result.get("transid") or "") or None
    purchase_cents_val = result.get("total_cents")
    purchase_currency_val = result.get("currency") or order.currency
    purchase_err_val = (
        None
        if result.get("verified")
        else "Purchase completed; Steam transaction verification is pending"
    )
    # 条件 UPDATE 落库 gifted，防止任何并发退款或异常状态被静默覆盖。
    finalized = db.execute(
        update(GameOrder)
        .where(
            GameOrder.id == order.id,
            GameOrder.status == PAID,
            GameOrder.purchase_status == PURCHASE_PURCHASING,
        )
        .values(
            purchase_status=PURCHASE_PURCHASED,
            purchase_reference=purchase_ref,
            purchase_cents=purchase_cents_val,
            purchase_currency=purchase_currency_val,
            purchased_at=now,
            purchase_error=purchase_err_val,
            updated_at=now,
            status=GIFTED,
            gifted_at=now,
            error=None,
            reservation_released_at=func.coalesce(
                GameOrder.reservation_released_at, now
            ),
        )
        .execution_options(synchronize_session=False)
    )
    if finalized.rowcount != 1:
        # Steam 已扣款但订单状态发生分歧：仅记录 purchase_status=purchased 与告警，不覆盖订单主状态。
        db.execute(
            update(GameOrder)
            .where(GameOrder.id == order.id)
            .values(
                purchase_status=PURCHASE_PURCHASED,
                purchase_reference=purchase_ref,
                purchase_cents=purchase_cents_val,
                purchase_currency=purchase_currency_val,
                purchased_at=now,
                updated_at=now,
            )
            .execution_options(synchronize_session=False)
        )
        db.commit()
        db.refresh(order)
        logger.critical(
            "Steam gift purchase succeeded for game order #%s (transid=%s) "
            "but order status diverged to %s; manual reconciliation required",
            order.id,
            purchase_ref,
            order.status,
        )
        return order
    db.commit()
    db.refresh(order)
    service_accounts.optimistic_deduct_wallet_balance(
        service_steam_id,
        order.purchase_cents or expected_steam_cents,
        reason="game_order_purchased",
        db=db,
    )
    _publish_order_event(order, events.GAME_ORDER_GIFTED)
    return order


def _auto_purchase_gift(
    db: Session,
    order: GameOrder,
    account,
    friend: ServiceFriend,
    session_id: str,
    login_secure: str,
) -> GameOrder:
    """用服务账号钱包通过现代账户购物车买下并直接赠送订单游戏。

    现代直发礼物流成功扣款后即由 Steam 直接送达收礼人。
    失败分两类：确定没有扣款（failed）与无法确认是否扣款（unconfirmed）。
    后者绝不允许再次自动扣款，只能由人工核对。
    """

    if not STEAM_GAME_AUTO_PURCHASE:
        raise SteamServiceError(
            _PURCHASE_DISABLED_ERROR, status_code=409, code="purchase_disabled"
        )

    # 进入扣款前先落库调用方可能存在的缓存/资格变更；后续并发失败需要 rollback。
    db.commit()

    service_steam_id = account.steam_id
    _assert_purchase_not_started(order)

    with _wallet_purchase_lock:
        expected_steam_cents, now_mono = _guard_auto_purchase_locked(
            db, order, service_steam_id
        )
        _claim_purchase_attempt(db, order, service_steam_id, expected_steam_cents)
        # 无论成败都记录本次尝试，避免失败后被立刻重复触发、频繁打 Steam。
        _last_purchase_at[service_steam_id] = now_mono

        package_id, bundle_id, access_token = _resolve_purchase_credentials(
            db, order, account
        )
        state = _FinalizeState()

        try:
            result = _run_purchase_gift_copy(
                db,
                order,
                account,
                friend,
                package_id=package_id,
                bundle_id=bundle_id,
                access_token=access_token,
                expected_steam_cents=expected_steam_cents,
                service_steam_id=service_steam_id,
                session_id=session_id,
                login_secure=login_secure,
                state=state,
            )
        except SteamPurchaseNotCharged as exc:
            # 经 Steam 账户账单核验明确确认未扣款：落库 failed 并保留 transid 凭证，
            # 凭证非空配合 MAX_ATTEMPTS=1 可保证不会自动发起第二次扣款，需人工排查后重置。
            order.purchase_status = PURCHASE_FAILED
            order.purchase_reference = (
                exc.transid or state.transid or order.purchase_reference
            )
            order.purchase_error = exc.detail[:500]
            order.updated_at = utc_now()
            db.commit()
            raise
        except SteamPurchaseUnconfirmed as exc:
            order.purchase_status = PURCHASE_UNCONFIRMED
            order.purchase_reference = (
                exc.transid or state.transid or order.purchase_reference
            )
            order.purchase_error = (exc.detail or _PURCHASE_UNCONFIRMED_ERROR)[:500]
            order.updated_at = utc_now()
            db.commit()
            raise SteamServiceError(
                _PURCHASE_UNCONFIRMED_ERROR,
                status_code=409,
                code="purchase_unconfirmed",
            ) from exc
        except SteamServiceError as exc:
            if state.started or state.transid or order.purchase_reference:
                # 已进入 finalizetransaction 阶段：严禁降级为可重试 failed，统一转 unconfirmed。
                order.purchase_status = PURCHASE_UNCONFIRMED
                order.purchase_reference = state.transid or order.purchase_reference
                order.purchase_error = (exc.detail or _PURCHASE_UNCONFIRMED_ERROR)[:500]
                order.updated_at = utc_now()
                db.commit()
                raise SteamServiceError(
                    _PURCHASE_UNCONFIRMED_ERROR,
                    status_code=409,
                    code="purchase_unconfirmed",
                ) from exc
            order.purchase_status = PURCHASE_FAILED
            order.purchase_error = exc.detail[:500]
            order.updated_at = utc_now()
            db.commit()
            raise
        except Exception as exc:  # noqa: BLE001 - 未预期异常也不能让订单卡在 purchasing
            if state.started or state.transid or order.purchase_reference:
                order.purchase_status = PURCHASE_UNCONFIRMED
                order.purchase_reference = state.transid or order.purchase_reference
                order.purchase_error = (
                    f"Automatic purchase unconfirmed after unexpected error: {type(exc).__name__}"
                )[:500]
                order.updated_at = utc_now()
                db.commit()
                raise SteamServiceError(
                    _PURCHASE_UNCONFIRMED_ERROR,
                    status_code=409,
                    code="purchase_unconfirmed",
                ) from exc
            order.purchase_status = PURCHASE_FAILED
            order.purchase_error = f"Automatic purchase failed: {type(exc).__name__}"[:500]
            order.updated_at = utc_now()
            db.commit()
            raise SteamServiceError(
                "Automatic purchase failed", status_code=502, code="purchase_failed"
            ) from exc

        return _record_purchase_success(
            db,
            order,
            service_steam_id,
            expected_steam_cents,
            result,
        )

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


def _set_error(order: GameOrder, message: str, now: datetime) -> None:
    order.error = message[:500]
    order.updated_at = now


# --- 订单与实时报价试算 ---


def _cached_purchasable_state(
    db: Session, account, steam_price_cents: int, price_currency: str | None
) -> tuple[bool | None, str | None]:
    balance = service_accounts.cached_wallet_balance(account)
    cents = balance.get("balance_cents")
    if balance.get("balance_status") != WalletBalanceStatus.READY or cents is None:
        return None, None
    held = reserved_cents(
        db,
        account.steam_id,
        currency_code(balance.get("balance_currency")) or currency_code(price_currency),
    )
    available = max(0, int(cents) - held)
    if available >= int(steam_price_cents):
        return True, None
    return False, "insufficient_balance"


def _resolve_recipient_display_name(
    db: Session, service_steam_id: str, binding: SteamAccount
) -> str | None:
    friend = db.scalar(
        select(ServiceFriend).where(
            ServiceFriend.service_steam_id == service_steam_id,
            ServiceFriend.friend_steam_id == binding.steam_id,
        )
    )
    if friend is not None and friend.personaname:
        return friend.personaname
    return None


def quote_gift_option(
    db: Session,
    user_id: int,
    *,
    item_type: str = "package",
    package_id: int | None = None,
    bundle_id: int | None = None,
    app_id: int | None = None,
    target_app_id: int | None = None,
    option_name: str | None = None,
    list_price_cents: int | None = None,
    service_steam_id: str | None = None,
    refresh: bool = False,
) -> dict:
    """按指定收礼人实时试算价格与可赠资格，签发短时有效 ``quote_id`` 快照。"""

    normalized_type = "bundle" if item_type == "bundle" else "package"
    if normalized_type == "bundle":
        if bundle_id is None or bundle_id <= 0:
            raise SteamServiceError(
                "Quote requires a valid bundle_id",
                status_code=400,
                code="purchase_item_required",
            )
        item_id = int(bundle_id)
        effective_package_id = None
        effective_bundle_id = item_id
    else:
        if package_id is None or package_id <= 0:
            raise SteamServiceError(
                "Quote requires a valid package_id",
                status_code=400,
                code="purchase_item_required",
            )
        item_id = int(package_id)
        effective_package_id = item_id
        effective_bundle_id = None

    binding = require_bound_steam_account(db, user_id)
    account = _require_service_account(service_steam_id)
    resolved_service_id = account.steam_id
    session_id, login_secure = _require_service_store_session(account)
    gift_eligibility.ensure_service_gift_eligibility(
        db, user_id, service_steam_id=resolved_service_id
    )
    recipient_name = _resolve_recipient_display_name(db, resolved_service_id, binding)

    cache_key = (
        f"steam:quote:{resolved_service_id}:"
        f"{binding.steam_id}:{normalized_type}:{item_id}"
    )
    allow_refresh = refresh
    if refresh:
        cooldown_key = f"cooldown:{cache_key}"
        if not app_cache.try_acquire_cooldown(
            cooldown_key, _QUOTE_REFRESH_COOLDOWN_SECONDS
        ):
            allow_refresh = False

    raw = None if allow_refresh else _get_cached_quote(cache_key)

    if raw is None:
        def _load_quote() -> dict:
            if not allow_refresh:
                again = _get_cached_quote(cache_key)
                if again is not None:
                    return again
            access_token = service_accounts.store_webapi_token(account)
            try:
                with _cart_lock_for(resolved_service_id):
                    quoted = steam_checkout.quote_gift_item(
                        app_id=int(app_id or 0),
                        package_id=effective_package_id,
                        bundle_id=effective_bundle_id,
                        recipient_steam_id=binding.steam_id,
                        recipient_name=recipient_name,
                        access_token=access_token,
                        refresh_access_token=lambda: service_accounts.store_webapi_token(
                            account, force=True
                        ),
                        checkout_session_loader=lambda force: service_accounts.checkout_session(
                            account, force=force
                        ),
                        session_id=session_id,
                        login_secure=login_secure,
                        cookie_jar=service_accounts.cookie_jar(account),
                        country=STEAM_GAME_AUTO_PURCHASE_COUNTRY or "CN",
                        language="english",
                    )
                result = {"giftable": True, **quoted}
                _set_cached_quote(
                    cache_key, result, config.STEAM_QUOTE_CACHE_TTL_SECONDS
                )
                return result
            except SteamServiceError as exc:
                if exc.code in ("missing_base_game", "recipient_already_owns", "not_giftable"):
                    required_app_id = None
                    if isinstance(exc.params, dict):
                        raw_req = exc.params.get("required_app_id")
                        if isinstance(raw_req, int) and raw_req > 0:
                            required_app_id = raw_req
                    result = {
                        "giftable": False,
                        "block_reason": exc.code,
                        "block_message": exc.detail,
                        "required_app_id": required_app_id,
                    }
                    _set_cached_quote(
                        cache_key, result, config.STEAM_QUOTE_BLOCKED_CACHE_TTL_SECONDS
                    )
                    return result
                raise

        raw = _quote_flight.do(cache_key, _load_quote)

    if not raw.get("giftable"):
        return {
            "giftable": False,
            "block_reason": raw.get("block_reason"),
            "block_message": raw.get("block_message"),
            "required_app_id": raw.get("required_app_id"),
            "quote_id": None,
            "expires_at": None,
            "price": None,
            "base_cents": None,
            "discount_cents": None,
            "list_price_cents": list_price_cents,
            "deducted_cents": None,
            "included_packages": [],
            "purchasable": False,
            "purchase_block_reason": raw.get("block_reason"),
        }

    total_cents = raw.get("total_cents")
    if total_cents is None or int(total_cents) <= 0:
        raise SteamServiceError(
            "Steam did not return a valid quoted price",
            status_code=502,
            code="purchase_quote_failed",
        )
    steam_price_cents = int(total_cents)
    currency = str(raw.get("currency") or "CNY").upper()
    base_cents = raw.get("base_cents")
    discount_cents = raw.get("discount_cents")
    effective_initial_cents = (
        int(list_price_cents)
        if list_price_cents is not None and int(list_price_cents) >= steam_price_cents
        else int(base_cents)
        if base_cents is not None and int(base_cents) >= steam_price_cents
        else steam_price_cents
    )
    deducted_cents: int | None = None
    if list_price_cents is not None and int(list_price_cents) > 0:
        deducted_cents = max(0, int(list_price_cents) - steam_price_cents)

    discount_percent = (
        round((effective_initial_cents - steam_price_cents) * 100 / effective_initial_cents)
        if effective_initial_cents > steam_price_cents and effective_initial_cents > 0
        else 0
    )
    base_price = {
        "currency": currency,
        "initial_cents": effective_initial_cents,
        "final_cents": steam_price_cents,
        "discount_percent": discount_percent,
        "initial_formatted": game_pricing.format_price_cents(
            effective_initial_cents, currency
        ),
        "final_formatted": raw.get("formatted_total")
        or game_pricing.format_price_cents(steam_price_cents, currency),
    }
    enriched_price = game_pricing.enrich_game_price(base_price)
    purchasable, purchase_block_reason = _cached_purchasable_state(
        db, account, steam_price_cents, currency
    )

    now = utc_now()
    expires_at = now + timedelta(seconds=_QUOTE_SNAPSHOT_TTL_SECONDS)
    quote_id = secrets.token_urlsafe(24)
    snapshot = {
        "user_id": user_id,
        "recipient_steam_id": binding.steam_id,
        "service_steam_id": resolved_service_id,
        "item_type": normalized_type,
        "package_id": effective_package_id,
        "bundle_id": effective_bundle_id,
        "app_id": int(app_id) if app_id is not None and app_id > 0 else None,
        "target_app_id": int(target_app_id) if target_app_id is not None and target_app_id > 0 else None,
        "option_name": (option_name or "").strip()[:512] or None,
        "steam_price_cents": steam_price_cents,
        "currency": currency,
        "expires_at": expires_at.isoformat(),
    }
    _store_quote_snapshot(quote_id, snapshot, _QUOTE_SNAPSHOT_TTL_SECONDS)

    return {
        "giftable": True,
        "block_reason": None,
        "block_message": None,
        "required_app_id": None,
        "quote_id": quote_id,
        "expires_at": expires_at,
        "price": enriched_price,
        "base_cents": int(base_cents) if base_cents is not None else None,
        "discount_cents": int(discount_cents) if discount_cents is not None else None,
        "list_price_cents": list_price_cents,
        "deducted_cents": deducted_cents,
        "included_packages": raw.get("quoted_packages") or [],
        "purchasable": purchasable,
        "purchase_block_reason": purchase_block_reason,
    }


def _raise_if_quote_blocked(quote_result: dict) -> None:
    if quote_result.get("giftable"):
        return
    reason = str(quote_result.get("block_reason") or "not_giftable")
    message = str(
        quote_result.get("block_message")
        or "Steam does not allow this game to be purchased as a gift"
    )
    required_app_id = quote_result.get("required_app_id")
    params = (
        {"required_app_id": required_app_id}
        if isinstance(required_app_id, int) and required_app_id > 0
        else None
    )
    raise SteamServiceError(message, status_code=409, code=reason, params=params)


def _lookup_package_catalog_info(package_id: int) -> tuple[int, str, str, int | None]:
    """查询单个 Steam package 的权威价格、币种、名称与关联主 app_id（复用商店目录缓存）。"""

    item = steam_store_cache.get_package_browse_item(package_id)
    if not isinstance(item, dict):
        raise SteamServiceError(
            "The game is free or has no purchasable price in the configured store region",
            status_code=400,
            code="not_purchasable",
        )
    po = (
        item.get("best_purchase_option")
        if isinstance(item.get("best_purchase_option"), dict)
        else None
    )
    if po is None:
        for candidate in item.get("purchase_options") or []:
            if (
                isinstance(candidate, dict)
                and steam_store._as_int(candidate.get("packageid")) == package_id
            ):
                po = candidate
                break
    if po is None and (item.get("purchase_options") or []):
        first_po = item["purchase_options"][0]
        if isinstance(first_po, dict):
            po = first_po
    if po is None:
        raise SteamServiceError(
            "The game is free or has no purchasable price in the configured store region",
            status_code=400,
            code="not_purchasable",
        )
    if po.get("user_can_purchase_as_gift") is False:
        raise SteamServiceError(
            "Steam does not allow this game to be purchased as a gift",
            status_code=409,
            code="not_giftable",
        )
    price = steam_store._browse_purchase_option_price(po)
    final_cents = (price or {}).get("final_cents")
    if item.get("is_free") is True or price is None or final_cents is None or final_cents <= 0:
        raise SteamServiceError(
            "The game is free or has no purchasable price in the configured store region",
            status_code=400,
            code="not_purchasable",
        )
    currency = str(price.get("currency") or "CNY").upper()
    name = (
        str(po.get("purchase_option_name") or item.get("name") or f"Package #{package_id}").strip()
    )
    included = steam_store._extract_browse_included_items(item)
    first_app_id = next(
        (entry["app_id"] for entry in included if entry.get("app_id")),
        None,
    )
    return int(final_cents), currency, name, first_app_id


@dataclass(frozen=True)
class _ResolvedGameOrderTarget:
    item_type: str
    package_id: int | None
    bundle_id: int | None
    target_app_id: int | None
    app_id: int
    option_name: str
    steam_price_cents: int
    currency: str | None


@dataclass(frozen=True)
class _GameOrderPayment:
    payable_cents: int
    currency: str
    reserved_currency: str
    rate_bps: int


def _validate_game_order_context(
    db: Session,
    user_id: int,
    service_steam_id: str | None,
) -> tuple[object, object, str]:
    """释放超时预扣，校验绑定、服务账号、商店会话与好友赠送资格。"""

    # 先取消本用户已超时的订单，释放它们占用的预扣，再计算可用余额。
    expire_pending_orders(db, user_id=user_id)

    binding = require_bound_steam_account(db, user_id)
    account = _require_service_account(service_steam_id)
    resolved_service_id = account.steam_id
    _require_service_store_session(account)
    # 下单前确认服务账号已与绑定账号成为好友，且好友时长满足 Steam 的
    # 赠送限制；不满足时不创建订单、不预扣余额，避免付款后无法赠送。
    gift_eligibility.ensure_service_gift_eligibility(
        db, user_id, service_steam_id=resolved_service_id
    )
    return binding, account, resolved_service_id


def _resolve_game_order_target(
    db: Session,
    user_id: int,
    binding,
    service_steam_id: str,
    *,
    app_id: int | None,
    normalized_type: str,
    package_id: int | None,
    bundle_id: int | None,
    target_app_id: int | None,
    option_name: str | None,
    quote_id: str | None,
) -> _ResolvedGameOrderTarget:
    """按 quote / bundle / package / 旧 app_id 四种入口解析精确购买标的与权威价。"""

    resolved_item_type = normalized_type
    resolved_package_id: int | None = package_id if normalized_type == "package" else None
    resolved_bundle_id: int | None = bundle_id if normalized_type == "bundle" else None
    resolved_target_app_id: int | None = target_app_id
    resolved_app_id: int = int(app_id) if app_id is not None and app_id > 0 else 0
    resolved_option_name: str = (option_name or "").strip()
    steam_price_cents: int
    price_currency: str | None

    if quote_id:
        snapshot = _load_quote_snapshot(quote_id)
        if not isinstance(snapshot, dict):
            raise SteamServiceError(
                _QUOTE_EXPIRED_ERROR, status_code=409, code="quote_expired"
            )
        try:
            snap_expires = ensure_utc(datetime.fromisoformat(str(snapshot["expires_at"])))
        except (KeyError, ValueError, TypeError):
            raise SteamServiceError(
                _QUOTE_EXPIRED_ERROR, status_code=409, code="quote_expired"
            )
        if snap_expires <= utc_now():
            raise SteamServiceError(
                _QUOTE_EXPIRED_ERROR, status_code=409, code="quote_expired"
            )

        snap_item_type = snapshot.get("item_type")
        snap_pkg_id = snapshot.get("package_id")
        snap_bnd_id = snapshot.get("bundle_id")
        if (
            snapshot.get("user_id") != user_id
            or snapshot.get("recipient_steam_id") != binding.steam_id
            or snapshot.get("service_steam_id") != service_steam_id
            or snap_item_type != resolved_item_type
            or (
                resolved_item_type == "bundle"
                and resolved_bundle_id is not None
                and snap_bnd_id != resolved_bundle_id
            )
            or (
                resolved_item_type == "package"
                and resolved_package_id is not None
                and snap_pkg_id != resolved_package_id
            )
        ):
            raise SteamServiceError(
                _QUOTE_EXPIRED_ERROR, status_code=409, code="quote_expired"
            )

        resolved_package_id = snap_pkg_id
        resolved_bundle_id = snap_bnd_id
        if not resolved_app_id and snapshot.get("app_id"):
            resolved_app_id = int(snapshot["app_id"])
        if resolved_target_app_id is None and snapshot.get("target_app_id"):
            resolved_target_app_id = int(snapshot["target_app_id"])
        if not resolved_option_name and snapshot.get("option_name"):
            resolved_option_name = str(snapshot["option_name"]).strip()
        steam_price_cents = int(snapshot["steam_price_cents"])
        price_currency = str(snapshot.get("currency") or "") or None

        if not resolved_option_name:
            if resolved_item_type == "bundle" and resolved_bundle_id:
                try:
                    entity = steam_store_cache.get_store_entity_options(
                        "bundle", resolved_bundle_id
                    )
                    resolved_option_name = entity.get("name") or f"Bundle #{resolved_bundle_id}"
                    if not resolved_app_id and entity.get("app_id"):
                        resolved_app_id = int(entity["app_id"])
                except SteamServiceError:
                    resolved_option_name = f"Bundle #{resolved_bundle_id}"
            elif resolved_package_id:
                resolved_option_name = f"Package #{resolved_package_id}"

    elif resolved_item_type == "bundle":
        assert resolved_bundle_id is not None
        quote_res = quote_gift_option(
            db,
            user_id,
            item_type="bundle",
            bundle_id=resolved_bundle_id,
            app_id=resolved_app_id or None,
            option_name=resolved_option_name or None,
            service_steam_id=service_steam_id,
        )
        _raise_if_quote_blocked(quote_res)
        quoted_price = quote_res.get("price") or {}
        steam_price_cents = int(quoted_price["final_cents"])
        price_currency = str(quoted_price.get("currency") or "") or None
        if not resolved_option_name or not resolved_app_id:
            try:
                entity = steam_store_cache.get_store_entity_options(
                    "bundle", resolved_bundle_id
                )
                if not resolved_option_name:
                    resolved_option_name = entity.get("name") or f"Bundle #{resolved_bundle_id}"
                if not resolved_app_id and entity.get("app_id"):
                    resolved_app_id = int(entity["app_id"])
            except SteamServiceError:
                if not resolved_option_name:
                    resolved_option_name = f"Bundle #{resolved_bundle_id}"

    elif resolved_package_id is not None:
        catalog_cents, catalog_currency, catalog_name, first_app_id = (
            _lookup_package_catalog_info(resolved_package_id)
        )
        if not resolved_option_name:
            resolved_option_name = catalog_name
        if not resolved_app_id:
            resolved_app_id = resolved_target_app_id or first_app_id or 0
        # 前置试算（复用 5 分钟缓存）：提前拦截 DLC 缺本体（detail=24）和已拥有（detail=70）。
        quote_res = quote_gift_option(
            db,
            user_id,
            item_type="package",
            package_id=resolved_package_id,
            app_id=resolved_app_id or None,
            target_app_id=resolved_target_app_id,
            option_name=resolved_option_name,
            service_steam_id=service_steam_id,
        )
        _raise_if_quote_blocked(quote_res)
        quoted_price = quote_res.get("price") or {}
        steam_price_cents = int(quoted_price.get("final_cents") or catalog_cents)
        price_currency = str(quoted_price.get("currency") or catalog_currency) or None

    else:
        # 向后兼容旧版仅传 app_id 的调用。
        if resolved_app_id <= 0:
            raise SteamServiceError(
                "Invalid app_id", status_code=400, code="invalid_app_id"
            )
        details = steam_store_cache.get_game_details(resolved_app_id)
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
        steam_price_cents = int(price["final_cents"])
        price_currency = str(price.get("currency") or "") or None
        if not resolved_option_name:
            resolved_option_name = str(details.get("name") or f"App {resolved_app_id}").strip()
        resolved_target_app_id = resolved_app_id
        # 若商店详情中可直接匹配到对应价格的 package_id，一并锁定入库。
        packages = [
            p
            for p in details.get("packages") or []
            if isinstance(p, dict) and p.get("package_id") is not None
        ]
        matched = [p for p in packages if p.get("final_cents") == steam_price_cents]
        if not matched and len(packages) == 1 and packages[0].get("final_cents") in (None, steam_price_cents):
            matched = packages
        if matched:
            resolved_package_id = int(matched[0]["package_id"])

    if resolved_app_id <= 0 and resolved_target_app_id:
        resolved_app_id = int(resolved_target_app_id)
    if not resolved_option_name:
        resolved_option_name = (
            f"Bundle #{resolved_bundle_id}"
            if resolved_bundle_id
            else f"Package #{resolved_package_id}"
            if resolved_package_id
            else f"App {resolved_app_id}"
        )
    return _ResolvedGameOrderTarget(
        item_type=resolved_item_type,
        package_id=resolved_package_id,
        bundle_id=resolved_bundle_id,
        target_app_id=resolved_target_app_id,
        app_id=resolved_app_id,
        option_name=resolved_option_name,
        steam_price_cents=steam_price_cents,
        currency=price_currency,
    )


def _compute_game_order_payment(
    db: Session,
    account,
    service_steam_id: str,
    target: _ResolvedGameOrderTarget,
) -> _GameOrderPayment:
    """校验缓存余额并在 BEGIN IMMEDIATE 内复核预扣后计算客户实付金额。"""

    balance, available = _fetch_available_wallet_balance(
        db, account, target.currency, required_cents=target.steam_price_cents
    )
    if available < target.steam_price_cents:
        raise SteamServiceError(
            _INSUFFICIENT_BALANCE_ERROR,
            status_code=409,
            code="insufficient_balance",
        )

    pricing = game_pricing.get_game_pricing()
    payable_cents = game_pricing.compute_payable_cents(
        target.steam_price_cents, pricing.rate_bps
    )
    currency = target.currency or "CNY"
    reserved_curr = (
        currency_code(balance.get("balance_currency"))
        or currency_code(target.currency)
        or "CNY"
    )
    wallet_balance_cents = balance.get("balance_cents")

    # SQLite 下升级为 BEGIN IMMEDIATE，确保“重算预扣总和 → 写入订单”跨进程严格串行，防超卖。
    begin_immediate(db)
    if wallet_balance_cents is not None:
        fresh_held = reserved_cents(db, service_steam_id, reserved_curr)
        if max(0, int(wallet_balance_cents) - fresh_held) < target.steam_price_cents:
            db.rollback()
            raise SteamServiceError(
                _INSUFFICIENT_BALANCE_ERROR,
                status_code=409,
                code="insufficient_balance",
            )
    return _GameOrderPayment(
        payable_cents=payable_cents,
        currency=currency,
        reserved_currency=reserved_curr,
        rate_bps=pricing.rate_bps,
    )


def _persist_game_order(
    db: Session,
    user_id: int,
    binding,
    service_steam_id: str,
    target: _ResolvedGameOrderTarget,
    payment: _GameOrderPayment,
) -> GameOrder:
    now = utc_now()
    display_name = target.option_name[:512]
    order = GameOrder(
        user_id=user_id,
        app_id=target.app_id,
        game_name=display_name,
        item_type=target.item_type,
        package_id=target.package_id,
        bundle_id=target.bundle_id,
        target_app_id=target.target_app_id,
        option_name=display_name,
        recipient_steam_id=binding.steam_id,
        service_steam_id=service_steam_id,
        price_cents=payment.payable_cents,
        steam_price_cents=target.steam_price_cents,
        discount_rate_bps=payment.rate_bps,
        currency=payment.currency,
        price_formatted=game_pricing.format_price_cents(payment.payable_cents, payment.currency),
        reserved_cents=target.steam_price_cents,
        reserved_currency=payment.reserved_currency,
        status=PENDING_PAYMENT,
        created_at=now,
        updated_at=now,
        expires_at=now + timedelta(seconds=STEAM_ORDER_HOLD_SECONDS),
    )
    db.add(order)
    db.commit()
    db.refresh(order)
    service_accounts.mark_wallet_balance_dirty(
        service_steam_id, "game_order_created", db=db
    )
    _publish_order_event(order, events.GAME_ORDER_CREATED)
    return order


def create_order(
    db: Session,
    user_id: int,
    app_id: int | None = None,
    service_steam_id: str | None = None,
    *,
    item_type: str = "package",
    package_id: int | None = None,
    bundle_id: int | None = None,
    target_app_id: int | None = None,
    option_name: str | None = None,
    quote_id: str | None = None,
) -> GameOrder:
    """创建待支付订单，锁定精确购买标的并按所选服务账号的 Steam 钱包余额预扣。

    支持 4 种入口：
    1. 携带 ``quote_id``：校验 Redis/本地报价快照并使用权威试算价；
    2. ``item_type == "bundle"`` 且未带 ``quote_id``：现场执行试算拿权威价与可赠校验；
    3. ``item_type == "package"`` 且指定 ``package_id``：支持版本/DLC/原声带并前置试算拦截缺本体/已拥有；
    4. 兼容旧客户端仅传 ``app_id``：沿用商店详情读取默认可赠包。
    """

    normalized_type = "bundle" if item_type == "bundle" or bundle_id is not None else "package"
    if normalized_type == "bundle" and (bundle_id is None or bundle_id <= 0):
        raise SteamServiceError(
            "Bundle order requires a valid bundle_id",
            status_code=400,
            code="purchase_item_required",
        )

    with _order_creation_lock:
        binding, account, resolved_service_id = _validate_game_order_context(
            db, user_id, service_steam_id
        )
        target = _resolve_game_order_target(
            db,
            user_id,
            binding,
            resolved_service_id,
            app_id=app_id,
            normalized_type=normalized_type,
            package_id=package_id,
            bundle_id=bundle_id,
            target_app_id=target_app_id,
            option_name=option_name,
            quote_id=quote_id,
        )
        payment = _compute_game_order_payment(
            db, account, resolved_service_id, target
        )
        return _persist_game_order(
            db,
            user_id,
            binding,
            resolved_service_id,
            target,
            payment,
        )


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


def deliver_order(db: Session, order: GameOrder) -> GameOrder:
    """通过服务账号钱包直发礼物履约订单。"""

    if order.status == GIFTED:
        return order
    if order.status != PAID:
        raise SteamServiceError("Order is not ready for gifting", status_code=409)
    if not is_delivery_enabled():
        record_delivery_disabled(db, order)
        raise SteamServiceError(
            _DELIVERY_DISABLED_ERROR,
            status_code=409,
            code="game_delivery_disabled",
        )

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

    if not STEAM_GAME_AUTO_PURCHASE:
        # 未开启自动购买：保留 paid，待开启或人工履约后重试。
        now = utc_now()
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

    try:
        return _auto_purchase_gift(
            db, order, account, friend, session_id, login_secure
        )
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
        # 确认因 Steam 涨价中止（绝未扣 Steam 钱包）时，自动原路退回支付宝款项并释放预扣。
        if exc.code == "purchase_price_changed":
            refunded = payment_lifecycle.auto_refund_price_changed_game_order(db, order)
            if refunded is not None:
                return order
        raise


def mark_paid(
    db: Session,
    order: GameOrder,
    payment_reference: str | None,
    *,
    deliver: bool = True,
    paid_at: datetime | None = None,
) -> GameOrder:
    """原子确认支付并触发赠送；``deliver=False`` 时只落支付状态，由调用方后台履约。"""

    db.refresh(order)
    if order.status == GIFTED:
        return order
    if order.status in (REFUNDED, REFUNDING):
        raise SteamServiceError(
            "Order has already been refunded", status_code=409, code="order_refunded"
        )
    if order.status == CANCELLED:
        raise SteamServiceError(
            "Order is not awaiting payment", status_code=409, code="order_cancelled"
        )
    if order.status == PENDING_PAYMENT:
        now = utc_now()
        effective_paid_at = ensure_utc(paid_at) if paid_at is not None else now
        grace = timedelta(seconds=config.ALIPAY_LATE_PAYMENT_GRACE_SECONDS)
        if order.expires_at is not None and effective_paid_at > ensure_utc(order.expires_at) + grace:
            expired = db.execute(
                update(GameOrder)
                .where(
                    GameOrder.id == order.id,
                    GameOrder.status == PENDING_PAYMENT,
                )
                .values(
                    status=CANCELLED,
                    reservation_released_at=func.coalesce(
                        GameOrder.reservation_released_at, now
                    ),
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
            if order.status == GIFTED:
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
                update(GameOrder)
                .where(
                    GameOrder.id == order.id,
                    GameOrder.status == PENDING_PAYMENT,
                )
                .values(
                    status=PAID,
                    paid_at=effective_paid_at,
                    updated_at=now,
                    expires_at=None,
                    payment_reference=clean_ref,
                    error=None,
                )
                .execution_options(synchronize_session=False)
            )
            if claimed.rowcount != 1:
                db.rollback()
                db.refresh(order)
                if order.status == GIFTED:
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
                # 另一并发请求已先完成 pending_payment -> paid，直接进入幂等路径。
            else:
                db.commit()
                db.refresh(order)
                service_accounts.mark_wallet_balance_dirty(
                    order.service_steam_id, "game_order_paid", db=db
                )
                _publish_order_event(order, events.GAME_ORDER_PAID)

    # paid（包括之前赠送失败后重试）继续执行赠送。
    if not deliver:
        return order
    if not is_delivery_enabled():
        return record_delivery_disabled(db, order)
    return deliver_order(db, order)


def deliver_order_by_id(order_id: int) -> None:
    """后台履约入口：使用独立会话，异常只写日志，不影响支付回调的响应。"""

    db = SessionLocal()
    try:
        order = db.get(GameOrder, order_id)
        if order is None or order.status != PAID:
            return
        if not is_delivery_enabled():
            record_delivery_disabled(db, order)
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

    if not is_delivery_enabled():
        return 0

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
            # 已有 Steam 交易号（transid）但未确认完成的订单绝不自动重试，防止重复扣款。
            if purchase_status != PURCHASE_PURCHASED and order.purchase_reference:
                continue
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
    now = utc_now()
    cancelled = db.execute(
        update(GameOrder)
        .where(
            GameOrder.id == order.id,
            GameOrder.user_id == user_id,
            GameOrder.status == PENDING_PAYMENT,
        )
        .values(
            status=CANCELLED,
            reservation_released_at=func.coalesce(
                GameOrder.reservation_released_at, now
            ),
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
    service_accounts.mark_wallet_balance_dirty(
        order.service_steam_id, "game_order_cancelled", db=db
    )
    _publish_order_event(order, events.GAME_ORDER_CANCELLED)
    payment_lifecycle.enqueue_alipay_trade_close("game", order, reason="user_cancel")
    return order


def retry_delivery(db: Session, user_id: int, order_id: int) -> GameOrder:
    order = get_order(db, user_id, order_id)
    if order.status != PAID:
        raise SteamServiceError("Order is not in a deliverable state", status_code=409)
    return deliver_order(db, order)


def expire_pending_orders(db: Session, user_id: int | None = None) -> int:
    """取消超过支付期限的订单并释放预扣余额（条件 UPDATE 防并发覆盖已支付订单）。"""

    now = utc_now()
    statement = select(GameOrder).where(GameOrder.status == PENDING_PAYMENT)
    if user_id is not None:
        statement = statement.where(GameOrder.user_id == user_id)

    candidates = [
        order
        for order in db.scalars(statement).all()
        if order.expires_at is None or ensure_utc(order.expires_at) <= now
    ]
    if not candidates:
        return 0

    actually_expired: list[GameOrder] = []
    for order in candidates:
        res = db.execute(
            update(GameOrder)
            .where(
                GameOrder.id == order.id,
                GameOrder.status == PENDING_PAYMENT,
            )
            .values(
                status=CANCELLED,
                reservation_released_at=func.coalesce(
                    GameOrder.reservation_released_at, now
                ),
                expires_at=None,
                updated_at=now,
                error="Order has expired",
            )
            .execution_options(synchronize_session=False)
        )
        if res.rowcount == 1:
            actually_expired.append(order)
    if not actually_expired:
        db.rollback()
        return 0

    db.commit()
    for order in actually_expired:
        db.refresh(order)
    for steam_id in {o.service_steam_id for o in actually_expired if o.service_steam_id}:
        service_accounts.mark_wallet_balance_dirty(
            steam_id, "game_order_expired", db=db
        )
    for order in actually_expired:
        _publish_order_event(
            order, events.GAME_ORDER_CANCELLED, reason="expired"
        )
        payment_lifecycle.enqueue_alipay_trade_close("game", order, reason="expired")
    return len(actually_expired)


def cancel_pending_orders_for_user(db: Session, user_id: int) -> int:
    """解绑 Steam 账号时取消尚未支付的订单，已支付订单保留由人工处理。"""

    now = utc_now()
    candidates = list(
        db.scalars(
            select(GameOrder).where(
                GameOrder.user_id == user_id,
                GameOrder.status == PENDING_PAYMENT,
            )
        ).all()
    )
    if not candidates:
        return 0

    actually_cancelled: list[GameOrder] = []
    for order in candidates:
        res = db.execute(
            update(GameOrder)
            .where(
                GameOrder.id == order.id,
                GameOrder.user_id == user_id,
                GameOrder.status == PENDING_PAYMENT,
            )
            .values(
                status=CANCELLED,
                reservation_released_at=func.coalesce(
                    GameOrder.reservation_released_at, now
                ),
                expires_at=None,
                updated_at=now,
                error="Steam account unbound",
            )
            .execution_options(synchronize_session=False)
        )
        if res.rowcount == 1:
            actually_cancelled.append(order)

    if not actually_cancelled:
        db.rollback()
        return 0

    db.commit()
    for order in actually_cancelled:
        db.refresh(order)
    for steam_id in {o.service_steam_id for o in actually_cancelled if o.service_steam_id}:
        service_accounts.mark_wallet_balance_dirty(
            steam_id, "game_order_unbound", db=db
        )
    for order in actually_cancelled:
        _publish_order_event(
            order, events.GAME_ORDER_CANCELLED, reason="steam_unbound"
        )
        payment_lifecycle.enqueue_alipay_trade_close(
            "game", order, reason="steam_unbound"
        )
    return len(actually_cancelled)
