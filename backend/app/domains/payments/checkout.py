"""支付结账域：配置、限流、终端校验、订单确认与结账创建。

本模块通过模块对象读取 ``app.core.config`` 与 ``app.integrations.alipay``，
保证测试中的 ``patch.object(config, ...)`` / ``patch.object(alipay_service, ...)``
能稳定生效。
"""

from collections import deque
from datetime import datetime
import re
import threading
import time
from typing import Literal
from urllib.parse import urlencode, urlparse

from fastapi import BackgroundTasks, HTTPException, Request, status
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

import app.domains.awards.orders as award_orders
import app.domains.games.orders as game_orders
import app.integrations.alipay as alipay_service
from app.core import config
from app.core.domain_types import AwardOrderStatus, GameOrderStatus
from app.core.models import AwardOrder, GameOrder, User
from app.core.schemas import (
    AlipayCheckoutOut,
    AlipayCheckoutRequest,
    PaymentConfigOut,
)
from app.core.security import ensure_utc, utc_now
from app.framework.contracts import AppError
from app.framework.metrics import metrics_registry
from app.integrations.alipay import AlipayCheckoutFlow, AlipayClient, OrderType


_LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost"})
_MOBILE_UA_RE = re.compile(
    r"(?:Mobile|Android|iPhone|iPad|iPod|HarmonyOS|Windows Phone)",
    re.IGNORECASE,
)

class _SlidingWindowRateLimiter:
    """线程安全的轻量滑动窗口限流器（固定上限防内存膨胀）。"""

    def __init__(self, *, window_seconds: float = 60.0, max_buckets: int = 4096) -> None:
        self._window = window_seconds
        self._max_buckets = max_buckets
        self._lock = threading.Lock()
        self._hits: dict[str, deque[float]] = {}

    def allow(self, key: str, limit: int) -> bool:
        if limit <= 0:
            return True
        now = time.monotonic()
        cutoff = now - self._window
        with self._lock:
            if len(self._hits) >= self._max_buckets and key not in self._hits:
                # 清理已过期的桶，防止大量随机 IP 撑爆内存。
                stale_keys = [
                    k for k, dq in self._hits.items() if not dq or dq[-1] <= cutoff
                ]
                for k in stale_keys:
                    self._hits.pop(k, None)
                if len(self._hits) >= self._max_buckets:
                    oldest_key = next(iter(self._hits))
                    self._hits.pop(oldest_key, None)
            dq = self._hits.get(key)
            if dq is None:
                dq = deque()
                self._hits[key] = dq
            while dq and dq[0] <= cutoff:
                dq.popleft()
            if len(dq) >= limit:
                return False
            dq.append(now)
            return True

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()


_payment_rate_limiter = _SlidingWindowRateLimiter(window_seconds=60.0)

def _enforce_rate_limit(bucket: str, limit: int) -> None:
    if not _payment_rate_limiter.allow(bucket, limit):
        metrics_registry.record_payment_event("rate_limited")
        raise AppError(
            "Too many payment requests; please try again shortly",
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            code="rate_limited",
        )

def _is_mobile_user_agent(user_agent: str | None) -> bool:
    return bool(user_agent and _MOBILE_UA_RE.search(user_agent))


def _resolve_checkout_flow(
    requested_channel: Literal["auto", "page", "wap"],
    user_agent: str | None,
) -> AlipayCheckoutFlow:
    """按请求通道、服务端配置与终端 UA 决策最终支付宝产品接口（电脑网站支付 / 手机网站支付）。"""

    if requested_channel == "page":
        return "page"
    if requested_channel == "wap":
        return "wap" if config.ALIPAY_WAP_ENABLED else "page"
    if config.ALIPAY_WAP_ENABLED and _is_mobile_user_agent(user_agent):
        return "wap"
    return "page"


def _resolve_quit_url(
    quit_url: str | None,
    frontend_base: str,
    order_type: OrderType,
    order_id: int,
) -> str:
    """校验手机网站支付的退出返回地址，防止开放重定向。"""

    if quit_url:
        candidate = quit_url.strip()
        parsed = urlparse(candidate)
        if (
            parsed.scheme in ("http", "https")
            and parsed.netloc
            and parsed.username is None
            and parsed.password is None
        ):
            origin = f"{parsed.scheme}://{parsed.netloc}"
            if _is_allowed_origin(origin):
                return candidate[:400]
    query = urlencode({"orders": order_type, "order_id": str(order_id)})
    return f"{frontend_base}/account?{query}"


def _is_allowed_origin(origin: str) -> bool:
    """仅允许已配置同源 origin（生产强制 HTTPS）；仅沙箱或显式允许时才放行 localhost。"""

    parsed = urlparse(origin)
    if (
        parsed.scheme.lower() not in ("http", "https")
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
    ):
        return False
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        return False

    allow_local = bool(config.ALIPAY_IS_SANDBOX or config.ALIPAY_ALLOW_LOCALHOST_ORIGINS)
    host = parsed.hostname.lower()
    if host in _LOCAL_HOSTS:
        return allow_local

    if not allow_local and parsed.scheme.lower() != "https":
        return False

    allowed_origins: set[str] = set()
    for configured in (config.ALIPAY_FRONTEND_URL, config.ALIPAY_RETURN_URL):
        if not configured:
            continue
        p = urlparse(configured)
        if not p.scheme or not p.netloc or p.username is not None or p.password is not None:
            continue
        if not allow_local and p.scheme.lower() != "https":
            continue
        allowed_origins.add(f"{p.scheme.lower()}://{p.netloc.lower()}")
    return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}" in allowed_origins


def _resolve_return_url(return_origin: str | None) -> str:
    if return_origin:
        candidate = return_origin.strip().rstrip("/")
        if _is_allowed_origin(candidate):
            return f"{candidate}/payments/alipay/return"
    return config.ALIPAY_RETURN_URL


def _resolve_frontend_base(request: Request) -> str:
    """根据配置或受信任请求头推导前端根地址（仅 TRUST_PROXY_HEADERS=true 时读取转发头）。"""

    if config.ALIPAY_FRONTEND_URL:
        return config.ALIPAY_FRONTEND_URL.rstrip("/")
    if config.TRUST_PROXY_HEADERS:
        scheme = (
            request.headers.get("x-forwarded-proto") or request.url.scheme or "http"
        ).split(",")[0].strip()
        host = (
            request.headers.get("x-forwarded-host")
            or request.headers.get("host")
            or request.url.netloc
            or ""
        ).split(",")[0].strip()
    else:
        scheme = (request.url.scheme or "http").strip()
        host = (request.headers.get("host") or request.url.netloc or "").split(",")[0].strip()
    if host:
        candidate = f"{scheme}://{host}"
        if _is_allowed_origin(candidate):
            return candidate.rstrip("/")
    return "http://127.0.0.1:5173"


def _build_frontend_redirect(
    frontend_base: str,
    *,
    order_type: OrderType | None = None,
    order_id: int | None = None,
    payment: str,
    reason: str | None = None,
) -> str:
    query: dict[str, str] = {"payment": payment}
    if order_type:
        query["orders"] = order_type
    if order_id is not None:
        query["order_id"] = str(order_id)
    if reason:
        query["reason"] = reason
    return f"{frontend_base}/account?{urlencode(query)}"


def _load_order_for_user(
    db: Session, user_id: int, order_type: OrderType, order_id: int
) -> GameOrder | AwardOrder:
    if order_type == "game":
        return game_orders.get_order(db, user_id, order_id)
    return award_orders.get_order(db, user_id, order_id)


def _load_order_by_out_trade_no(
    db: Session, out_trade_no: str
) -> tuple[OrderType, GameOrder | AwardOrder] | None:
    parsed = alipay_service.parse_out_trade_no(out_trade_no)
    if parsed is None:
        return None
    order_type, order_id, created_ts = parsed
    order: GameOrder | AwardOrder | None = (
        db.get(GameOrder, order_id)
        if order_type == "game"
        else db.get(AwardOrder, order_id)
    )
    if order is None:
        return None
    if int(ensure_utc(order.created_at).timestamp()) != created_ts:
        return None
    return order_type, order


def _is_order_already_paid(order_type: OrderType, order: GameOrder | AwardOrder) -> bool:
    if order_type == "game":
        return order.status in (GameOrderStatus.PAID.value, GameOrderStatus.GIFTED.value)
    return order.status in (
        AwardOrderStatus.PAID.value,
        AwardOrderStatus.DELIVERING.value,
        AwardOrderStatus.DELIVERED.value,
        AwardOrderStatus.PARTIALLY_DELIVERED.value,
        AwardOrderStatus.FAILED.value,
    )


def _is_order_refunded(order_type: OrderType, order: GameOrder | AwardOrder) -> bool:
    if order_type == "game":
        return order.status == GameOrderStatus.REFUNDED.value
    return order.status == AwardOrderStatus.REFUNDED.value


def _is_order_refunding(order_type: OrderType, order: GameOrder | AwardOrder) -> bool:
    if order_type == "game":
        return order.status == GameOrderStatus.REFUNDING.value
    return order.status == AwardOrderStatus.REFUNDING.value


def _confirm_order_paid(
    db: Session,
    order_type: OrderType,
    order: GameOrder | AwardOrder,
    payment_reference: str,
    background: BackgroundTasks,
    *,
    paid_at: datetime | None = None,
    defer_award_delivery: bool = False,
) -> GameOrder | AwardOrder:
    """幂等确认订单付款并在后台触发履约，避免阻塞支付宝回调/回跳。"""

    if _is_order_already_paid(order_type, order):
        return order

    if order_type == "game":
        assert isinstance(order, GameOrder)
        updated = game_orders.mark_paid(
            db, order, payment_reference, deliver=False, paid_at=paid_at
        )
        if game_orders.is_delivery_enabled():
            background.add_task(game_orders.deliver_order_by_id, updated.id)
        else:
            updated = game_orders.record_delivery_disabled(db, updated)
        return updated

    assert isinstance(order, AwardOrder)
    if defer_award_delivery:
        updated_award = award_orders.mark_paid(
            db, order, payment_reference, paid_at=paid_at, deliver=False
        )
        if not award_orders.is_delivery_enabled():
            return award_orders.record_delivery_disabled(db, updated_award)
        if updated_award.status in (
            AwardOrderStatus.PAID.value,
            AwardOrderStatus.PARTIALLY_DELIVERED.value,
            AwardOrderStatus.FAILED.value,
        ):
            background.add_task(award_orders.deliver_order_by_id, updated_award.id)
        return updated_award
    return award_orders.mark_paid(db, order, payment_reference, paid_at=paid_at)


def _order_subject(order_type: OrderType, order: GameOrder | AwardOrder) -> str:
    if order_type == "game":
        assert isinstance(order, GameOrder)
        return f"SteamNest 游戏赠送 #{order.id} {order.option_name or order.game_name}"
    assert isinstance(order, AwardOrder)
    return f"SteamNest 社区荣誉 #{order.id} ({order.required_points}点)"


def _require_alipay_ready() -> AlipayClient:
    if config.STEAM_PAYMENT_MODE != "alipay":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Alipay payment mode is not active",
        )
    return alipay_service.get_alipay_client()

def _delivery_enabled_for(order_type: OrderType) -> bool:
    return (
        game_orders.is_delivery_enabled()
        if order_type == "game"
        else award_orders.is_delivery_enabled()
    )

def _payment_redirect(
    frontend_base: str,
    payment: str,
    *,
    reason: str | None = None,
    order_type: OrderType | None = None,
    order_id: int | None = None,
) -> RedirectResponse:
    return RedirectResponse(
        url=_build_frontend_redirect(
            frontend_base,
            order_type=order_type,
            order_id=order_id,
            payment=payment,
            reason=reason,
        ),
        status_code=status.HTTP_302_FOUND,
    )

def reset_payment_rate_limits() -> None:
    """清理进程内支付限流与 sync 节流缓存（供测试或运维重置）。"""

    _payment_rate_limiter.reset()
    # sync 缓存位于 callbacks 模块；延迟导入避免与 callbacks 的静态依赖形成环。
    from app.domains.payments import callbacks as payment_callbacks

    payment_callbacks.reset_sync_cache()


def get_payment_config_out() -> PaymentConfigOut:
    """公开支付配置：告知前端支付模式、PC 展示模式、沙箱环境标记及最终交货开关状态。"""

    return PaymentConfigOut(
        payment_mode=config.STEAM_PAYMENT_MODE,  # type: ignore[arg-type]
        alipay_enabled=alipay_service.is_alipay_enabled(),
        alipay_sandbox=config.ALIPAY_IS_SANDBOX,
        alipay_pc_mode=config.ALIPAY_PC_MODE,  # type: ignore[arg-type]
        alipay_wap_enabled=config.ALIPAY_WAP_ENABLED,
        game_delivery_enabled=game_orders.is_delivery_enabled(),
        award_delivery_enabled=award_orders.is_delivery_enabled(),
    )


def create_alipay_checkout_out(
    payload: AlipayCheckoutRequest,
    request: Request,
    current_user: User,
    db: Session,
) -> AlipayCheckoutOut:
    """为指定待支付订单发起支付宝官方收银台下单（电脑网站支付 / 手机网站支付）。"""

    _enforce_rate_limit(
        f"checkout:u:{current_user.id}", config.ALIPAY_CHECKOUT_RATE_LIMIT_PER_MINUTE
    )
    client = _require_alipay_ready()
    order = _load_order_for_user(db, current_user.id, payload.order_type, payload.order_id)

    pending_status = (
        GameOrderStatus.PENDING_PAYMENT.value
        if payload.order_type == "game"
        else AwardOrderStatus.PENDING_PAYMENT.value
    )
    if order.status != pending_status:
        raise AppError(
            "Order is not awaiting payment",
            status_code=status.HTTP_409_CONFLICT,
            code="order_not_awaiting_payment",
        )

    now = utc_now()
    if order.expires_at is not None and ensure_utc(order.expires_at) <= now:
        if payload.order_type == "game":
            game_orders.expire_pending_orders(db, user_id=current_user.id)
        else:
            award_orders.expire_pending_orders(db, user_id=current_user.id)
        raise AppError(
            "Order has expired",
            status_code=status.HTTP_409_CONFLICT,
            code="order_expired",
        )

    if (order.currency or "").upper() != "CNY":
        raise AppError(
            f"Alipay only supports CNY orders (got {order.currency})",
            status_code=status.HTTP_409_CONFLICT,
            code="alipay_cny_only",
        )
    if int(order.price_cents or 0) <= 0:
        raise AppError(
            "Zero-amount order does not require Alipay checkout",
            status_code=status.HTTP_409_CONFLICT,
            code="alipay_zero_amount",
        )

    out_trade_no = alipay_service.build_out_trade_no(
        payload.order_type, order.id, order.created_at
    )
    subject = _order_subject(payload.order_type, order)
    flow = _resolve_checkout_flow(payload.channel, request.headers.get("user-agent"))
    total_amount = alipay_service.format_amount_yuan(int(order.price_cents))
    sanitized_subject = alipay_service.sanitize_subject(subject)
    return_url = _resolve_return_url(payload.return_origin)
    frontend_base = _resolve_frontend_base(request)

    if flow == "wap":
        quit_url = _resolve_quit_url(
            payload.quit_url, frontend_base, payload.order_type, order.id
        )
        wap_res = client.build_wap_pay(
            out_trade_no=out_trade_no,
            total_amount_cents=int(order.price_cents),
            subject=subject,
            return_url=return_url or None,
            notify_url=config.ALIPAY_NOTIFY_URL or None,
            quit_url=quit_url,
            expires_at=order.expires_at,
        )
        return AlipayCheckoutOut(
            order_type=payload.order_type,
            order_id=order.id,
            out_trade_no=wap_res.out_trade_no,
            subject=sanitized_subject,
            total_amount=total_amount,
            flow="wap",
            pc_mode=None,
            pay_url=wap_res.pay_url,
            form_html=wap_res.form_html,
            form_action=wap_res.form_action,
            form_fields=wap_res.params,
            embed_pay_url=None,
            embed_form_html=None,
            expires_at=order.expires_at,
            sandbox=client.settings.is_sandbox,
        )

    redirect_res = client.build_page_pay(
        out_trade_no=out_trade_no,
        total_amount_cents=int(order.price_cents),
        subject=subject,
        return_url=return_url or None,
        notify_url=config.ALIPAY_NOTIFY_URL or None,
        expires_at=order.expires_at,
    )
    # 同时签发 qr_pay_mode=4 纯二维码内嵌链接（省略 return_url，避免回跳页面挤进小框，由轮询与 notify 闭环）。
    embed_res = client.build_page_pay(
        out_trade_no=out_trade_no,
        total_amount_cents=int(order.price_cents),
        subject=subject,
        return_url="",
        notify_url=config.ALIPAY_NOTIFY_URL or None,
        expires_at=order.expires_at,
        qr_pay_mode="4",
        qrcode_width=payload.qr_width or 200,
    )
    return AlipayCheckoutOut(
        order_type=payload.order_type,
        order_id=order.id,
        out_trade_no=redirect_res.out_trade_no,
        subject=sanitized_subject,
        total_amount=total_amount,
        flow="page",
        pc_mode=config.ALIPAY_PC_MODE,  # type: ignore[arg-type]
        pay_url=redirect_res.pay_url,
        form_html=redirect_res.form_html,
        form_action=redirect_res.form_action,
        form_fields=redirect_res.params,
        embed_pay_url=embed_res.pay_url,
        embed_form_html=embed_res.form_html,
        expires_at=order.expires_at,
        sandbox=client.settings.is_sandbox,
    )
