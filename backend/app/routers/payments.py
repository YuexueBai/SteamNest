"""支付宝支付接入路由（``/payments/*``）。

同时支持游戏赠送订单（``game``）与社区荣誉订单（``award``），覆盖全链路：
- ``GET /payments/config``：公开只读支付模式、PC 展示模式（``embed`` / ``redirect``）与 WAP 开关
- ``POST /payments/alipay/checkout``：生成电脑网站支付（``alipay.trade.page.pay``，含 ``qr_pay_mode=4``
  暗色内嵌扫码链接与整页跳转兜底链接）或手机网站支付（``alipay.trade.wap.pay``）签名跳转参数
- ``POST /payments/alipay/orders/{order_type}/{order_id}/sync``：主动向支付宝查单并同步状态
- ``GET /payments/alipay/return``：支付宝同步回跳（RSA2 验签 + 服务端查单复核 + 跳转回前端）
- ``POST /payments/alipay/notify``：支付宝异步通知（RSA2 验签 + 幂等入账 + 后台履约 + 晚到自动退款）
"""

from __future__ import annotations

from datetime import datetime
import logging
import re
from typing import Literal
from urllib.parse import parse_qsl, urlencode, urlparse

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, status
from fastapi.responses import PlainTextResponse, RedirectResponse
from sqlalchemy.orm import Session

import app.alipay_service as alipay_service
import app.award_orders as award_orders
import app.game_orders as game_orders
import app.payment_lifecycle as payment_lifecycle
from app import config
from app.alipay_service import AlipayCheckoutFlow, AlipayClient, AlipayError, OrderType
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
_MOBILE_UA_RE = re.compile(
    r"(?:Mobile|Android|iPhone|iPad|iPod|HarmonyOS|Windows Phone)",
    re.IGNORECASE,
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
        if parsed.scheme in ("http", "https") and parsed.netloc:
            origin = f"{parsed.scheme}://{parsed.netloc}"
            if _is_allowed_origin(origin):
                return candidate[:400]
    query = urlencode({"orders": order_type, "order_id": str(order_id)})
    return f"{frontend_base}/account?{query}"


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


@router.get("/config", response_model=PaymentConfigOut)
def get_payment_config() -> PaymentConfigOut:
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


@router.post("/alipay/checkout", response_model=AlipayCheckoutOut)
def create_alipay_checkout(
    payload: AlipayCheckoutRequest,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> AlipayCheckoutOut:
    """为指定待支付订单发起支付宝官方收银台下单（电脑网站支付 / 手机网站支付）。"""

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
        qrcode_width=payload.qr_width or 220,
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
        embed_pay_url=embed_res.pay_url,
        embed_form_html=embed_res.form_html,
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

    if _is_order_refunded(order_type, order):
        return AlipaySyncOut(
            order_type=order_type,
            order_id=order.id,
            out_trade_no=out_trade_no,
            paid=False,
            order_status=order.status,
            trade_status="TRADE_CLOSED",
            trade_no=order.payment_reference,
            message=order.refund_reason or "订单已原路退款。",
        )

    if _is_order_refunding(order_type, order):
        return AlipaySyncOut(
            order_type=order_type,
            order_id=order.id,
            out_trade_no=out_trade_no,
            paid=False,
            order_status=order.status,
            trade_status="TRADE_CLOSED",
            trade_no=order.payment_reference,
            message=order.refund_reason or "订单正在自动原路退款处理中。",
        )

    if order.status in (GameOrderStatus.CANCELLED.value, AwardOrderStatus.CANCELLED.value):
        # 已取消订单仍向支付宝查单复核，防止通知丢失造成迟到支付资金滞留。
        try:
            cancelled_query = client.query_trade(out_trade_no=out_trade_no)
        except AlipayError as exc:
            logger.warning(
                "Alipay query failed while checking cancelled %s order #%s: %s",
                order_type,
                order.id,
                exc.detail,
            )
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
        if cancelled_query.exists and cancelled_query.paid:
            if cancelled_query.total_amount_cents != int(order.price_cents):
                logger.error(
                    "Alipay amount mismatch on cancelled-order sync: out_trade_no=%s expected=%s actual=%s",
                    out_trade_no,
                    order.price_cents,
                    cancelled_query.total_amount_cents,
                )
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Alipay paid amount does not match order amount",
                )
            late_ref = cancelled_query.trade_no or out_trade_no
            refunded = payment_lifecycle.refund_late_payment_for_expired_order(
                db, order_type, order, payment_reference=late_ref
            )
            if refunded is not None:
                return AlipaySyncOut(
                    order_type=order_type,
                    order_id=order.id,
                    out_trade_no=out_trade_no,
                    paid=False,
                    order_status=refunded.order_status,
                    trade_status="TRADE_CLOSED",
                    trade_no=cancelled_query.trade_no,
                    message="订单已取消，检测到支付宝晚到付款并已自动原路退回。",
                )
            db.refresh(order)
            msg = (
                "订单已取消，检测到支付宝晚到付款，系统已排队执行自动原路退款。"
                if _is_order_refunding(order_type, order)
                else "订单已取消，检测到支付宝晚到付款，但自动退款未能启动，请联系管理员核对。"
            )
            return AlipaySyncOut(
                order_type=order_type,
                order_id=order.id,
                out_trade_no=out_trade_no,
                paid=False,
                order_status=order.status,
                trade_status="TRADE_CLOSED",
                trade_no=cancelled_query.trade_no,
                message=msg,
            )
        return AlipaySyncOut(
            order_type=order_type,
            order_id=order.id,
            out_trade_no=out_trade_no,
            paid=False,
            order_status=order.status,
            trade_status=cancelled_query.trade_status or "TRADE_CLOSED",
            trade_no=cancelled_query.trade_no,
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
        try:
            updated = _confirm_order_paid(
                db,
                order_type,
                order,
                payment_ref,
                background,
                paid_at=query_res.send_pay_date,
            )
        except SteamServiceError as exc:
            if exc.code in ("order_expired", "order_cancelled") or order.status in (
                GameOrderStatus.CANCELLED.value,
                AwardOrderStatus.CANCELLED.value,
            ):
                refunded = payment_lifecycle.refund_late_payment_for_expired_order(
                    db, order_type, order, payment_reference=payment_ref
                )
                if refunded is not None:
                    return AlipaySyncOut(
                        order_type=order_type,
                        order_id=order.id,
                        out_trade_no=out_trade_no,
                        paid=False,
                        order_status=refunded.order_status,
                        trade_status="TRADE_CLOSED",
                        trade_no=query_res.trade_no,
                        message="订单已超时关闭，支付宝款项已自动原路退回。",
                    )
                db.refresh(order)
                if _is_order_refunding(order_type, order):
                    return AlipaySyncOut(
                        order_type=order_type,
                        order_id=order.id,
                        out_trade_no=out_trade_no,
                        paid=False,
                        order_status=order.status,
                        trade_status="TRADE_CLOSED",
                        trade_no=query_res.trade_no,
                        message="订单已超时关闭，系统已排队执行自动原路退款。",
                    )
            raise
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

    if _is_order_refunded(loaded_type, order):
        return RedirectResponse(
            url=_build_frontend_redirect(
                frontend_base,
                order_type=loaded_type,
                order_id=order.id,
                payment="error",
                reason="order_refunded",
            ),
            status_code=status.HTTP_302_FOUND,
        )

    if _is_order_refunding(loaded_type, order):
        return RedirectResponse(
            url=_build_frontend_redirect(
                frontend_base,
                order_type=loaded_type,
                order_id=order.id,
                payment="error",
                reason="order_refunding",
            ),
            status_code=status.HTTP_302_FOUND,
        )

    payment_ref = query_res.trade_no or params.get("trade_no") or out_trade_no
    try:
        _confirm_order_paid(
            db,
            loaded_type,
            order,
            payment_ref,
            background,
            paid_at=query_res.send_pay_date,
        )
    except SteamServiceError as exc:
        logger.warning(
            "Failed to mark order paid on Alipay return (%s #%s): %s",
            loaded_type,
            order.id,
            exc.detail,
        )
        reason = exc.code or "confirm_failed"
        if exc.code in ("order_expired", "order_cancelled") or order.status in (
            GameOrderStatus.CANCELLED.value,
            AwardOrderStatus.CANCELLED.value,
        ):
            scheduled = payment_lifecycle.schedule_late_payment_refund(
                db, loaded_type, order, payment_reference=payment_ref
            )
            if scheduled:
                background.add_task(
                    payment_lifecycle.execute_refund_task_by_order,
                    loaded_type,
                    order.id,
                )
                reason = "order_expired_refunded"
        return RedirectResponse(
            url=_build_frontend_redirect(
                frontend_base,
                order_type=loaded_type,
                order_id=order.id,
                payment="error",
                reason=reason,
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


async def _read_raw_request_body(request: Request) -> bytes:
    """异步读取原始请求体，随后把同步 DB / 验签逻辑交由 FastAPI 线程池执行，避免阻塞事件循环。"""

    return await request.body()


@router.post("/alipay/notify", response_class=PlainTextResponse)
def alipay_notify(
    background: BackgroundTasks,
    raw_body: bytes = Depends(_read_raw_request_body),
    db: Session = Depends(get_db),
) -> PlainTextResponse:
    """支付宝服务器异步通知：线程池内完成 RSA2 验签 + 核对商户/金额 + 原子入账，履约与晚到退款全异步。"""

    if not alipay_service.is_alipay_configured():
        return PlainTextResponse("failure", status_code=status.HTTP_503_SERVICE_UNAVAILABLE)

    client = alipay_service.get_alipay_client()
    params = _parse_alipay_form(raw_body)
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
        if _is_order_refunded(order_type, order) or _is_order_refunding(order_type, order):
            return PlainTextResponse("success")
        payment_ref = params.get("trade_no", "").strip() or out_trade_no
        gmt_payment = alipay_service.parse_alipay_beijing_time(params.get("gmt_payment"))
        try:
            _confirm_order_paid(
                db,
                order_type,
                order,
                payment_ref,
                background,
                paid_at=gmt_payment,
                defer_award_delivery=True,
            )
        except SteamServiceError as exc:
            logger.warning(
                "Alipay notify unable to confirm paid (%s #%s): %s",
                order_type,
                order.id,
                exc.detail,
            )
            if exc.code in ("order_expired", "order_cancelled") or order.status in (
                GameOrderStatus.CANCELLED.value,
                AwardOrderStatus.CANCELLED.value,
            ):
                scheduled = payment_lifecycle.schedule_late_payment_refund(
                    db, order_type, order, payment_reference=payment_ref
                )
                if scheduled:
                    background.add_task(
                        payment_lifecycle.execute_refund_task_by_order,
                        order_type,
                        order.id,
                    )
                    return PlainTextResponse("success")
            return PlainTextResponse("failure", status_code=status.HTTP_409_CONFLICT)
        return PlainTextResponse("success")

    if trade_status == "TRADE_CLOSED":
        return PlainTextResponse("success")

    return PlainTextResponse("success")
