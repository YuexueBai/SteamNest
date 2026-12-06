"""支付宝支付接入路由（``/payments/*``）。

同时支持游戏赠送订单（``game``）与社区荣誉订单（``award``）：
- ``GET /payments/config``：公开只读支付模式配置
- ``POST /payments/alipay/checkout``：向支付宝预下单（当面付扫码）并返回付款二维码内容
- ``POST /payments/alipay/orders/{order_type}/{order_id}/sync``：主动向支付宝查单并同步状态
- ``GET /payments/alipay/return``：支付宝同步回跳（RSA2 验签 + 服务端查单复核 + 跳转回前端）
- ``POST /payments/alipay/notify``：支付宝异步通知（RSA2 验签 + 幂等入账 + 后台履约）
"""

from __future__ import annotations

import logging
from typing import Literal
from urllib.parse import parse_qsl, urlencode, urlparse

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, status
from fastapi.responses import PlainTextResponse, RedirectResponse
from sqlalchemy.orm import Session

import app.alipay_service as alipay_service
import app.award_orders as award_orders
import app.game_orders as game_orders
from app import config
from app.alipay_service import AlipayClient, AlipayError, OrderType
from app.database import get_db
from app.dependencies import get_current_user
from app.domain_types import AwardOrderStatus, GameOrderStatus
from app.framework.contracts import AppError
from app.models import AwardOrder, GameOrder, User
from app.schemas import (
    AlipayCheckoutOut,
    AlipayCheckoutRequest,
    AlipaySyncOut,
    PaymentConfigOut,
)
from app.security import ensure_utc, utc_now
from app.steam_service import SteamServiceError

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/payments", tags=["payments"])

_LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost"})


def _is_allowed_origin(origin: str) -> bool:
    """仅允许本机开发地址或与已配置前端/回跳地址同源的 origin，避免开放重定向。"""

    parsed = urlparse(origin)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        return False

    host = parsed.hostname.lower()
    if host in _LOCAL_HOSTS:
        return True

    allowed_origins: set[str] = set()
    for configured in (config.ALIPAY_FRONTEND_URL, config.ALIPAY_RETURN_URL):
        if not configured:
            continue
        p = urlparse(configured)
        if p.scheme and p.netloc:
            allowed_origins.add(f"{p.scheme.lower()}://{p.netloc.lower()}")
    return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}" in allowed_origins


def _resolve_return_url(return_origin: str | None) -> str:
    if return_origin:
        candidate = return_origin.strip().rstrip("/")
        if _is_allowed_origin(candidate):
            return f"{candidate}/payments/alipay/return"
    return config.ALIPAY_RETURN_URL


def _resolve_frontend_base(request: Request) -> str:
    """根据配置或当前请求推导前端根地址，供回跳后重定向到 ``/account``。"""

    if config.ALIPAY_FRONTEND_URL:
        return config.ALIPAY_FRONTEND_URL.rstrip("/")
    scheme = (request.headers.get("x-forwarded-proto") or request.url.scheme or "http").split(",")[0].strip()
    host = (request.headers.get("x-forwarded-host") or request.headers.get("host") or "").split(",")[0].strip()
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


def _confirm_order_paid(
    db: Session,
    order_type: OrderType,
    order: GameOrder | AwardOrder,
    payment_reference: str,
    background: BackgroundTasks,
) -> GameOrder | AwardOrder:
    """幂等确认订单付款并在后台触发履约，避免阻塞支付宝回调/回跳。"""

    if _is_order_already_paid(order_type, order):
        return order

    if order_type == "game":
        assert isinstance(order, GameOrder)
        updated = game_orders.mark_paid(
            db, order, payment_reference, deliver=False
        )
        if game_orders.is_delivery_enabled():
            background.add_task(game_orders.deliver_order_by_id, updated.id)
        else:
            updated = game_orders.record_delivery_disabled(db, updated)
        return updated

    assert isinstance(order, AwardOrder)
    return award_orders.mark_paid(db, order, payment_reference)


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


@router.get("/config", response_model=PaymentConfigOut)
def get_payment_config() -> PaymentConfigOut:
    """公开支付配置：告知前端支付模式、沙箱环境标记及最终交货开关状态。"""

    return PaymentConfigOut(
        payment_mode=config.STEAM_PAYMENT_MODE,  # type: ignore[arg-type]
        alipay_enabled=alipay_service.is_alipay_enabled(),
        alipay_sandbox=config.ALIPAY_IS_SANDBOX,
        game_delivery_enabled=game_orders.is_delivery_enabled(),
        award_delivery_enabled=award_orders.is_delivery_enabled(),
    )


@router.post("/alipay/checkout", response_model=AlipayCheckoutOut)
def create_alipay_checkout(
    payload: AlipayCheckoutRequest,
    background: BackgroundTasks,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> AlipayCheckoutOut:
    """为指定待支付订单向支付宝预下单，返回扫码付款二维码内容（alipay.trade.precreate）。"""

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
    try:
        precreate = client.precreate_trade(
            out_trade_no=out_trade_no,
            total_amount_cents=int(order.price_cents),
            subject=subject,
            notify_url=config.ALIPAY_NOTIFY_URL or None,
            expires_at=order.expires_at,
        )
    except AlipayError as exc:
        if exc.code == "alipay_trade_has_success":
            # 支付宝侧已付款但本地尚未入账时，顺带查单确认入账并告知前端刷新。
            query_res = client.query_trade(out_trade_no=out_trade_no)
            if query_res.paid and query_res.total_amount_cents == int(order.price_cents):
                _confirm_order_paid(
                    db,
                    payload.order_type,
                    order,
                    query_res.trade_no or out_trade_no,
                    background,
                )
            raise AppError(
                "Order has already been paid in Alipay; refreshing order status",
                status_code=status.HTTP_409_CONFLICT,
                code="alipay_already_paid",
            ) from exc
        raise

    return AlipayCheckoutOut(
        order_type=payload.order_type,
        order_id=order.id,
        out_trade_no=precreate.out_trade_no,
        subject=alipay_service.sanitize_subject(subject),
        total_amount=alipay_service.format_amount_yuan(int(order.price_cents)),
        qr_code=precreate.qr_code,
        expires_at=order.expires_at,
        sandbox=client.settings.is_sandbox,
    )


@router.post(
    "/alipay/orders/{order_type}/{order_id}/sync",
    response_model=AlipaySyncOut,
)
def sync_alipay_order(
    order_type: Literal["game", "award"],
    order_id: int,
    background: BackgroundTasks,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> AlipaySyncOut:
    """向支付宝主动查单；确认已支付后幂等落库并触发后台履约。"""

    client = _require_alipay_ready()
    order = _load_order_for_user(db, current_user.id, order_type, order_id)
    out_trade_no = alipay_service.build_out_trade_no(order_type, order.id, order.created_at)

    if _is_order_already_paid(order_type, order):
        delivery_enabled = (
            game_orders.is_delivery_enabled()
            if order_type == "game"
            else award_orders.is_delivery_enabled()
        )
        already_paid_message = (
            "订单已支付。"
            if delivery_enabled
            else "订单已支付（当前已关闭最终交货步骤，未执行 Steam 实际交付）。"
        )
        return AlipaySyncOut(
            order_type=order_type,
            order_id=order.id,
            out_trade_no=out_trade_no,
            paid=True,
            order_status=order.status,
            trade_status="TRADE_SUCCESS",
            trade_no=order.payment_reference,
            message=already_paid_message,
        )

    if order.status in (GameOrderStatus.CANCELLED.value, AwardOrderStatus.CANCELLED.value):
        return AlipaySyncOut(
            order_type=order_type,
            order_id=order.id,
            out_trade_no=out_trade_no,
            paid=False,
            order_status=order.status,
            trade_status="TRADE_CLOSED",
            trade_no=None,
            message="订单已取消。",
        )

    query_res = client.query_trade(out_trade_no=out_trade_no)
    if not query_res.exists:
        return AlipaySyncOut(
            order_type=order_type,
            order_id=order.id,
            out_trade_no=out_trade_no,
            paid=False,
            order_status=order.status,
            trade_status=None,
            trade_no=None,
            message="支付宝尚未收到该订单付款，请在收银台完成支付。",
        )

    if query_res.paid:
        if query_res.total_amount_cents != int(order.price_cents):
            logger.error(
                "Alipay amount mismatch on sync: out_trade_no=%s expected=%s actual=%s",
                out_trade_no,
                order.price_cents,
                query_res.total_amount_cents,
            )
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Alipay paid amount does not match order amount",
            )
        payment_ref = query_res.trade_no or out_trade_no
        updated = _confirm_order_paid(db, order_type, order, payment_ref, background)
        delivery_enabled = (
            game_orders.is_delivery_enabled()
            if order_type == "game"
            else award_orders.is_delivery_enabled()
        )
        paid_message = (
            "支付已确认，正在处理交付。"
            if delivery_enabled
            else "支付已确认，当前已关闭最终交货步骤（本地调试模式），未执行 Steam 实际交付。"
        )
        return AlipaySyncOut(
            order_type=order_type,
            order_id=updated.id,
            out_trade_no=out_trade_no,
            paid=True,
            order_status=updated.status,
            trade_status=query_res.trade_status,
            trade_no=query_res.trade_no,
            message=paid_message,
        )

    return AlipaySyncOut(
        order_type=order_type,
        order_id=order.id,
        out_trade_no=out_trade_no,
        paid=False,
        order_status=order.status,
        trade_status=query_res.trade_status,
        trade_no=query_res.trade_no,
        message=f"当前支付宝交易状态：{query_res.trade_status or 'WAIT_BUYER_PAY'}，尚未支付完成。",
    )


@router.get("/alipay/return")
def alipay_return(
    request: Request,
    background: BackgroundTasks,
    db: Session = Depends(get_db),
) -> RedirectResponse:
    """支付宝同步回跳：RSA2 验签 + 主动查单复核 + 幂等确认付款 + 重定向回前端账号中心。"""

    frontend_base = _resolve_frontend_base(request)
    if not alipay_service.is_alipay_configured():
        return RedirectResponse(
            url=_build_frontend_redirect(
                frontend_base, payment="error", reason="not_configured"
            ),
            status_code=status.HTTP_302_FOUND,
        )

    client = alipay_service.get_alipay_client()
    params = dict(request.query_params)
    out_trade_no = params.get("out_trade_no", "").strip()
    parsed = alipay_service.parse_out_trade_no(out_trade_no)
    order_type = parsed[0] if parsed else None
    order_id = parsed[1] if parsed else None

    if not client.verify_callback_params(params):
        logger.warning("Alipay return signature verification failed: out_trade_no=%s", out_trade_no)
        return RedirectResponse(
            url=_build_frontend_redirect(
                frontend_base,
                order_type=order_type,
                order_id=order_id,
                payment="error",
                reason="invalid_signature",
            ),
            status_code=status.HTTP_302_FOUND,
        )

    if params.get("app_id", "").strip() != client.settings.app_id:
        logger.warning("Alipay return app_id mismatch: %s", params.get("app_id"))
        return RedirectResponse(
            url=_build_frontend_redirect(
                frontend_base,
                order_type=order_type,
                order_id=order_id,
                payment="error",
                reason="app_id_mismatch",
            ),
            status_code=status.HTTP_302_FOUND,
        )

    loaded = _load_order_by_out_trade_no(db, out_trade_no)
    if loaded is None:
        return RedirectResponse(
            url=_build_frontend_redirect(
                frontend_base,
                order_type=order_type,
                order_id=order_id,
                payment="error",
                reason="order_not_found",
            ),
            status_code=status.HTTP_302_FOUND,
        )

    loaded_type, order = loaded
    returned_cents = alipay_service.parse_amount_to_cents(params.get("total_amount"))
    if returned_cents is not None and returned_cents != int(order.price_cents):
        logger.warning(
            "Alipay return amount mismatch: out_trade_no=%s expected=%s actual=%s",
            out_trade_no,
            order.price_cents,
            returned_cents,
        )
        return RedirectResponse(
            url=_build_frontend_redirect(
                frontend_base,
                order_type=loaded_type,
                order_id=order.id,
                payment="error",
                reason="amount_mismatch",
            ),
            status_code=status.HTTP_302_FOUND,
        )

    try:
        query_res = client.query_trade(
            out_trade_no=out_trade_no,
            trade_no=params.get("trade_no") or None,
        )
    except AlipayError as exc:
        logger.warning("Alipay trade query failed during return: %s", exc.detail)
        return RedirectResponse(
            url=_build_frontend_redirect(
                frontend_base,
                order_type=loaded_type,
                order_id=order.id,
                payment="pending",
                reason="query_failed",
            ),
            status_code=status.HTTP_302_FOUND,
        )

    if not query_res.paid:
        return RedirectResponse(
            url=_build_frontend_redirect(
                frontend_base,
                order_type=loaded_type,
                order_id=order.id,
                payment="pending",
                reason="not_paid_yet",
            ),
            status_code=status.HTTP_302_FOUND,
        )

    if query_res.total_amount_cents != int(order.price_cents):
        logger.error(
            "Alipay query amount mismatch on return: out_trade_no=%s expected=%s actual=%s",
            out_trade_no,
            order.price_cents,
            query_res.total_amount_cents,
        )
        return RedirectResponse(
            url=_build_frontend_redirect(
                frontend_base,
                order_type=loaded_type,
                order_id=order.id,
                payment="error",
                reason="amount_mismatch",
            ),
            status_code=status.HTTP_302_FOUND,
        )

    payment_ref = query_res.trade_no or params.get("trade_no") or out_trade_no
    try:
        _confirm_order_paid(db, loaded_type, order, payment_ref, background)
    except SteamServiceError as exc:
        logger.warning(
            "Failed to mark order paid on Alipay return (%s #%s): %s",
            loaded_type,
            order.id,
            exc.detail,
        )
        return RedirectResponse(
            url=_build_frontend_redirect(
                frontend_base,
                order_type=loaded_type,
                order_id=order.id,
                payment="error",
                reason=exc.code or "confirm_failed",
            ),
            status_code=status.HTTP_302_FOUND,
        )

    return RedirectResponse(
        url=_build_frontend_redirect(
            frontend_base,
            order_type=loaded_type,
            order_id=order.id,
            payment="success",
        ),
        status_code=status.HTTP_302_FOUND,
    )


def _parse_alipay_form(raw_body: bytes) -> dict[str, str]:
    for encoding in ("utf-8", "gb18030"):
        try:
            text = raw_body.decode(encoding)
            return dict(parse_qsl(text, keep_blank_values=True))
        except UnicodeDecodeError:
            continue
    return dict(parse_qsl(raw_body.decode("utf-8", errors="replace"), keep_blank_values=True))


@router.post("/alipay/notify", response_class=PlainTextResponse)
async def alipay_notify(
    request: Request,
    background: BackgroundTasks,
    db: Session = Depends(get_db),
) -> PlainTextResponse:
    """支付宝服务器异步通知：验签 + 核对商户/金额 + 幂等确认付款，成功返回纯文本 ``success``。"""

    if not alipay_service.is_alipay_configured():
        return PlainTextResponse("failure", status_code=status.HTTP_503_SERVICE_UNAVAILABLE)

    client = alipay_service.get_alipay_client()
    params = _parse_alipay_form(await request.body())
    out_trade_no = params.get("out_trade_no", "").strip()

    if not client.verify_callback_params(params):
        logger.warning("Alipay notify signature verification failed: out_trade_no=%s", out_trade_no)
        return PlainTextResponse("failure", status_code=status.HTTP_400_BAD_REQUEST)

    if params.get("app_id", "").strip() != client.settings.app_id:
        logger.warning("Alipay notify app_id mismatch: %s", params.get("app_id"))
        return PlainTextResponse("failure", status_code=status.HTTP_400_BAD_REQUEST)

    if client.settings.seller_id and params.get("seller_id", "").strip() != client.settings.seller_id:
        logger.warning("Alipay notify seller_id mismatch: %s", params.get("seller_id"))
        return PlainTextResponse("failure", status_code=status.HTTP_400_BAD_REQUEST)

    loaded = _load_order_by_out_trade_no(db, out_trade_no)
    if loaded is None:
        logger.warning("Alipay notify for unknown out_trade_no: %s", out_trade_no)
        return PlainTextResponse("failure", status_code=status.HTTP_404_NOT_FOUND)

    order_type, order = loaded
    notified_cents = alipay_service.parse_amount_to_cents(params.get("total_amount"))
    if notified_cents != int(order.price_cents):
        logger.error(
            "Alipay notify amount mismatch: out_trade_no=%s expected=%s actual=%s",
            out_trade_no,
            order.price_cents,
            notified_cents,
        )
        return PlainTextResponse("failure", status_code=status.HTTP_400_BAD_REQUEST)

    trade_status = params.get("trade_status", "").strip().upper()
    if trade_status in alipay_service.PAID_TRADE_STATUSES:
        payment_ref = params.get("trade_no", "").strip() or out_trade_no
        try:
            _confirm_order_paid(db, order_type, order, payment_ref, background)
        except SteamServiceError as exc:
            logger.warning(
                "Alipay notify unable to confirm paid (%s #%s): %s",
                order_type,
                order.id,
                exc.detail,
            )
            return PlainTextResponse("failure", status_code=status.HTTP_409_CONFLICT)
        return PlainTextResponse("success")

    if trade_status == "TRADE_CLOSED":
        return PlainTextResponse("success")

    return PlainTextResponse("success")
