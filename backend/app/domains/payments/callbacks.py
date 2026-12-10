"""支付回调域：查单同步、同步回跳与异步通知编排。

外部服务与配置一律通过模块对象读取（``config`` / ``alipay_service`` /
``game_orders`` / ``award_orders`` / ``payment_lifecycle``），保证测试 mock 生效。
"""

from datetime import datetime
import logging
import re
import threading
import time
from typing import Literal
from urllib.parse import parse_qsl, unquote_plus

from fastapi import BackgroundTasks, HTTPException, Request, status
from fastapi.responses import PlainTextResponse, RedirectResponse
from sqlalchemy.orm import Session

import app.domains.account.email_verification as email_verification
import app.domains.awards.orders as award_orders
import app.domains.games.orders as game_orders
import app.domains.payments.lifecycle as payment_lifecycle
import app.integrations.alipay as alipay_service
from app.core import config
from app.core.domain_types import AwardOrderStatus, GameOrderStatus
from app.core.models import AwardOrder, GameOrder, User
from app.core.schemas import AlipaySyncOut
from app.core.security import ensure_utc, utc_now
from app.framework.contracts import AppError
from app.framework.metrics import metrics_registry
from app.domains.payments import checkout as payment_checkout
from app.integrations.alipay import AlipayError, OrderType
from app.integrations.steam.http import SteamServiceError

logger = logging.getLogger(__name__)

_RAW_CHARSET_RE = re.compile(rb"(?:^|&)charset=([^&]+)", re.IGNORECASE)
_CT_CHARSET_RE = re.compile(r"charset=([A-Za-z0-9_-]+)", re.IGNORECASE)
_MAX_NOTIFY_FIELDS = 128

_sync_throttle_lock = threading.Lock()
_sync_recent_cache: dict[tuple[int, str, int], tuple[float, AlipaySyncOut]] = {}
_SYNC_CACHE_MAX_ENTRIES = 2048


def reset_sync_cache() -> None:
    with _sync_throttle_lock:
        _sync_recent_cache.clear()


def _get_cached_sync_result(
    user_id: int, order_type: str, order_id: int
) -> AlipaySyncOut | None:
    min_interval = float(config.ALIPAY_SYNC_MIN_INTERVAL_SECONDS)
    if min_interval <= 0:
        return None
    now = time.monotonic()
    with _sync_throttle_lock:
        entry = _sync_recent_cache.get((user_id, order_type, order_id))
        if entry is None:
            return None
        cached_at, cached_result = entry
        if now - cached_at < min_interval:
            return cached_result
        _sync_recent_cache.pop((user_id, order_type, order_id), None)
        return None


def _store_cached_sync_result(
    user_id: int, order_type: str, order_id: int, result: AlipaySyncOut
) -> None:
    min_interval = float(config.ALIPAY_SYNC_MIN_INTERVAL_SECONDS)
    if min_interval <= 0:
        return
    now = time.monotonic()
    with _sync_throttle_lock:
        if len(_sync_recent_cache) >= _SYNC_CACHE_MAX_ENTRIES:
            cutoff = now - min_interval
            for k in [k for k, (ts, _) in _sync_recent_cache.items() if ts <= cutoff]:
                _sync_recent_cache.pop(k, None)
            if len(_sync_recent_cache) >= _SYNC_CACHE_MAX_ENTRIES:
                _sync_recent_cache.pop(next(iter(_sync_recent_cache)), None)
        _sync_recent_cache[(user_id, order_type, order_id)] = (now, result)

def _make_sync_out(
    order_type: OrderType,
    order: GameOrder | AwardOrder,
    out_trade_no: str,
    *,
    paid: bool,
    trade_status: str | None,
    trade_no: str | None,
    message: str,
    status_value: str | None = None,
) -> AlipaySyncOut:
    return AlipaySyncOut(
        order_type=order_type,
        order_id=order.id,
        out_trade_no=out_trade_no,
        paid=paid,
        order_status=status_value if status_value is not None else order.status,
        trade_status=trade_status,
        trade_no=trade_no,
        message=message,
    )


def _is_order_cancelled(order: GameOrder | AwardOrder) -> bool:
    return order.status in (
        GameOrderStatus.CANCELLED.value,
        AwardOrderStatus.CANCELLED.value,
    )


def _expire_overdue_sync_order(
    db: Session,
    order_type: OrderType,
    user_id: int,
) -> None:
    if order_type == "game":
        game_orders.expire_pending_orders(db, user_id=user_id)
    else:
        award_orders.expire_pending_orders(db, user_id=user_id)


def _sync_terminal_response(
    order_type: OrderType,
    order: GameOrder | AwardOrder,
    out_trade_no: str,
) -> AlipaySyncOut | None:
    if payment_checkout._is_order_already_paid(order_type, order):
        delivery_enabled = payment_checkout._delivery_enabled_for(order_type)
        message = (
            "订单已支付。"
            if delivery_enabled
            else "订单已支付（当前已关闭最终交货步骤，未执行 Steam 实际交付）。"
        )
        return _make_sync_out(
            order_type,
            order,
            out_trade_no,
            paid=True,
            trade_status="TRADE_SUCCESS",
            trade_no=order.payment_reference,
            message=message,
        )
    if payment_checkout._is_order_refunded(order_type, order):
        return _make_sync_out(
            order_type,
            order,
            out_trade_no,
            paid=False,
            trade_status="TRADE_CLOSED",
            trade_no=order.payment_reference,
            message=order.refund_reason or "订单已原路退款。",
        )
    if payment_checkout._is_order_refunding(order_type, order):
        return _make_sync_out(
            order_type,
            order,
            out_trade_no,
            paid=False,
            trade_status="TRADE_CLOSED",
            trade_no=order.payment_reference,
            message=order.refund_reason or "订单正在自动原路退款处理中。",
        )
    return None


def _sync_cancelled_order(
    client,
    db: Session,
    order_type: OrderType,
    order: GameOrder | AwardOrder,
    out_trade_no: str,
) -> AlipaySyncOut:
    """已取消订单仍向支付宝查单，检测迟到付款并触发兜底退款。"""

    try:
        cancelled_query = client.query_trade(out_trade_no=out_trade_no)
    except AlipayError as exc:
        logger.warning(
            "Alipay query failed while checking cancelled %s order #%s: %s",
            order_type,
            order.id,
            exc.detail,
        )
        return _make_sync_out(
            order_type,
            order,
            out_trade_no,
            paid=False,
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
            return _make_sync_out(
                order_type,
                order,
                out_trade_no,
                paid=False,
                trade_status="TRADE_CLOSED",
                trade_no=cancelled_query.trade_no,
                message="订单已取消，检测到支付宝晚到付款并已自动原路退回。",
                status_value=refunded.order_status,
            )
        db.refresh(order)
        message = (
            "订单已取消，检测到支付宝晚到付款，系统已排队执行自动原路退款。"
            if payment_checkout._is_order_refunding(order_type, order)
            else "订单已取消，检测到支付宝晚到付款，但自动退款未能启动，请联系管理员核对。"
        )
        return _make_sync_out(
            order_type,
            order,
            out_trade_no,
            paid=False,
            trade_status="TRADE_CLOSED",
            trade_no=cancelled_query.trade_no,
            message=message,
        )
    return _make_sync_out(
        order_type,
        order,
        out_trade_no,
        paid=False,
        trade_status=cancelled_query.trade_status or "TRADE_CLOSED",
        trade_no=cancelled_query.trade_no,
        message="订单已取消。",
    )


def _sync_paid_query(
    db: Session,
    order_type: OrderType,
    order: GameOrder | AwardOrder,
    out_trade_no: str,
    query_res,
    background: BackgroundTasks,
) -> AlipaySyncOut:
    """支付宝确认已付款：金额核对、幂等入账，必要时处理迟到退款。"""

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
        updated = payment_checkout._confirm_order_paid(
            db,
            order_type,
            order,
            payment_ref,
            background,
            paid_at=query_res.send_pay_date,
        )
    except SteamServiceError as exc:
        if exc.code in ("order_expired", "order_cancelled") or _is_order_cancelled(order):
            refunded = payment_lifecycle.refund_late_payment_for_expired_order(
                db, order_type, order, payment_reference=payment_ref
            )
            if refunded is not None:
                return _make_sync_out(
                    order_type,
                    order,
                    out_trade_no,
                    paid=False,
                    trade_status="TRADE_CLOSED",
                    trade_no=query_res.trade_no,
                    message="订单已超时关闭，支付宝款项已自动原路退回。",
                    status_value=refunded.order_status,
                )
            db.refresh(order)
            if payment_checkout._is_order_refunding(order_type, order):
                return _make_sync_out(
                    order_type,
                    order,
                    out_trade_no,
                    paid=False,
                    trade_status="TRADE_CLOSED",
                    trade_no=query_res.trade_no,
                    message="订单已超时关闭，系统已排队执行自动原路退款。",
                )
        raise
    delivery_enabled = payment_checkout._delivery_enabled_for(order_type)
    paid_message = (
        "支付已确认，正在处理交付。"
        if delivery_enabled
        else "支付已确认，当前已关闭最终交货步骤（本地调试模式），未执行 Steam 实际交付。"
    )
    return _make_sync_out(
        order_type,
        updated,
        out_trade_no,
        paid=True,
        trade_status=query_res.trade_status,
        trade_no=query_res.trade_no,
        message=paid_message,
    )

def sync_alipay_order_status(
    order_type: Literal["game", "award"],
    order_id: int,
    background: BackgroundTasks,
    current_user: User,
    db: Session,
) -> AlipaySyncOut:
    """向支付宝主动查单；确认已支付后幂等落库并触发后台履约。"""

    payment_checkout._enforce_rate_limit(
        f"sync:u:{current_user.id}", config.ALIPAY_SYNC_RATE_LIMIT_PER_MINUTE
    )
    client = payment_checkout._require_alipay_ready()
    order = payment_checkout._load_order_for_user(db, current_user.id, order_type, order_id)
    out_trade_no = alipay_service.build_out_trade_no(order_type, order.id, order.created_at)

    terminal = _sync_terminal_response(order_type, order, out_trade_no)
    if terminal is not None:
        return terminal

    if _is_order_cancelled(order):
        return _sync_cancelled_order(client, db, order_type, order, out_trade_no)

    is_locally_overdue = (
        order.expires_at is not None and ensure_utc(order.expires_at) <= utc_now()
    )
    if not is_locally_overdue:
        cached_sync = _get_cached_sync_result(current_user.id, order_type, order.id)
        if cached_sync is not None and cached_sync.order_status == order.status:
            return cached_sync

    query_res = client.query_trade(out_trade_no=out_trade_no)
    if not query_res.exists:
        if is_locally_overdue:
            _expire_overdue_sync_order(db, order_type, current_user.id)
            db.refresh(order)
            return _make_sync_out(
                order_type,
                order,
                out_trade_no,
                paid=False,
                trade_status="TRADE_CLOSED",
                trade_no=None,
                message="订单已超时关闭，请重新下单。",
            )
        unpaid_out = _make_sync_out(
            order_type,
            order,
            out_trade_no,
            paid=False,
            trade_status=None,
            trade_no=None,
            message="支付宝尚未收到该订单付款，请在收银台完成支付。",
        )
        _store_cached_sync_result(current_user.id, order_type, order.id, unpaid_out)
        return unpaid_out

    if query_res.paid:
        return _sync_paid_query(
            db, order_type, order, out_trade_no, query_res, background
        )

    if is_locally_overdue:
        _expire_overdue_sync_order(db, order_type, current_user.id)
        db.refresh(order)
        return _make_sync_out(
            order_type,
            order,
            out_trade_no,
            paid=False,
            trade_status=query_res.trade_status or "TRADE_CLOSED",
            trade_no=query_res.trade_no,
            message="订单已超时关闭，请重新下单。",
        )

    pending_out = _make_sync_out(
        order_type,
        order,
        out_trade_no,
        paid=False,
        trade_status=query_res.trade_status,
        trade_no=query_res.trade_no,
        message=f"当前支付宝交易状态：{query_res.trade_status or 'WAIT_BUYER_PAY'}，尚未支付完成。",
    )
    _store_cached_sync_result(current_user.id, order_type, order.id, pending_out)
    return pending_out

def _verify_return_request(
    *,
    client,
    params: dict[str, str],
    out_trade_no: str,
    db: Session,
    frontend_base: str,
    order_type: OrderType | None,
    order_id: int | None,
) -> RedirectResponse | None:
    """校验支付宝同步回跳的签名、应用与收款方；失败时返回错误重定向。"""

    if not client.verify_callback_params(params):
        logger.warning("Alipay return signature verification failed: out_trade_no=%s", out_trade_no)
        return payment_checkout._payment_redirect(
            frontend_base,
            "error",
            reason="invalid_signature",
            order_type=order_type,
            order_id=order_id,
        )

    if params.get("app_id", "").strip() != client.settings.app_id:
        logger.warning("Alipay return app_id mismatch: %s", params.get("app_id"))
        return payment_checkout._payment_redirect(
            frontend_base,
            "error",
            reason="app_id_mismatch",
            order_type=order_type,
            order_id=order_id,
        )

    if not client.settings.is_sandbox and not client.settings.seller_id:
        payment_lifecycle.emit_payment_alert(
            "missing_seller_id",
            "Production Alipay return received while ALIPAY_SELLER_ID is not configured",
            out_trade_no=out_trade_no,
        )
        return payment_checkout._payment_redirect(
            frontend_base,
            "error",
            reason="not_configured",
            order_type=order_type,
            order_id=order_id,
        )

    returned_seller_id = params.get("seller_id", "").strip()
    seller_mismatch = bool(
        client.settings.seller_id
        and (
            (not client.settings.is_sandbox and returned_seller_id != client.settings.seller_id)
            or (returned_seller_id and returned_seller_id != client.settings.seller_id)
        )
    )
    if seller_mismatch:
        logger.warning("Alipay return seller_id mismatch: %s", returned_seller_id)
        metrics_registry.record_payment_event("return_seller_mismatch")
        payment_lifecycle.record_payment_audit(
            db,
            event_type="return_seller_mismatch",
            order_type=order_type,
            order_id=order_id,
            out_trade_no=out_trade_no,
            detail=f"expected={client.settings.seller_id}; actual={returned_seller_id}",
            commit=True,
        )
        return payment_checkout._payment_redirect(
            frontend_base,
            "error",
            reason="seller_id_mismatch",
            order_type=order_type,
            order_id=order_id,
        )
    return None


def _confirm_return_payment(
    db: Session,
    loaded_type: OrderType,
    order: GameOrder | AwardOrder,
    payment_ref: str,
    background: BackgroundTasks,
    frontend_base: str,
    *,
    paid_at: datetime | None,
) -> RedirectResponse:
    try:
        payment_checkout._confirm_order_paid(
            db,
            loaded_type,
            order,
            payment_ref,
            background,
            paid_at=paid_at,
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
        return payment_checkout._payment_redirect(
            frontend_base,
            "error",
            reason=reason,
            order_type=loaded_type,
            order_id=order.id,
        )

    return payment_checkout._payment_redirect(
        frontend_base,
        "success",
        order_type=loaded_type,
        order_id=order.id,
    )

def process_alipay_return(
    request: Request,
    background: BackgroundTasks,
    db: Session,
) -> RedirectResponse:
    """支付宝同步回跳：RSA2 验签 + 主动查单复核 + 幂等确认付款 + 重定向回前端账号中心。"""

    frontend_base = payment_checkout._resolve_frontend_base(request)
    client_ip = email_verification.extract_client_ip(request) or "unknown"
    if not payment_checkout._payment_rate_limiter.allow(
        f"return:ip:{client_ip}", config.ALIPAY_RETURN_RATE_LIMIT_PER_MINUTE
    ):
        metrics_registry.record_payment_event("rate_limited")
        return payment_checkout._payment_redirect(frontend_base, "error", reason="rate_limited")
    if not alipay_service.is_alipay_configured():
        return payment_checkout._payment_redirect(frontend_base, "error", reason="not_configured")

    client = alipay_service.get_alipay_client()
    params = dict(request.query_params)
    out_trade_no = params.get("out_trade_no", "").strip()
    parsed = alipay_service.parse_out_trade_no(out_trade_no)
    order_type = parsed[0] if parsed else None
    order_id = parsed[1] if parsed else None

    verification_error = _verify_return_request(
        client=client,
        params=params,
        out_trade_no=out_trade_no,
        db=db,
        frontend_base=frontend_base,
        order_type=order_type,
        order_id=order_id,
    )
    if verification_error is not None:
        return verification_error

    loaded = payment_checkout._load_order_by_out_trade_no(db, out_trade_no)
    if loaded is None:
        return payment_checkout._payment_redirect(
            frontend_base,
            "error",
            reason="order_not_found",
            order_type=order_type,
            order_id=order_id,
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
        return payment_checkout._payment_redirect(
            frontend_base,
            "error",
            reason="amount_mismatch",
            order_type=loaded_type,
            order_id=order.id,
        )

    try:
        query_res = client.query_trade(
            out_trade_no=out_trade_no,
            trade_no=params.get("trade_no") or None,
        )
    except AlipayError as exc:
        logger.warning("Alipay trade query failed during return: %s", exc.detail)
        return payment_checkout._payment_redirect(
            frontend_base,
            "pending",
            reason="query_failed",
            order_type=loaded_type,
            order_id=order.id,
        )

    if not query_res.paid:
        return payment_checkout._payment_redirect(
            frontend_base,
            "pending",
            reason="not_paid_yet",
            order_type=loaded_type,
            order_id=order.id,
        )

    if query_res.total_amount_cents != int(order.price_cents):
        logger.error(
            "Alipay query amount mismatch on return: out_trade_no=%s expected=%s actual=%s",
            out_trade_no,
            order.price_cents,
            query_res.total_amount_cents,
        )
        return payment_checkout._payment_redirect(
            frontend_base,
            "error",
            reason="amount_mismatch",
            order_type=loaded_type,
            order_id=order.id,
        )

    if payment_checkout._is_order_refunded(loaded_type, order):
        return payment_checkout._payment_redirect(
            frontend_base,
            "error",
            reason="order_refunded",
            order_type=loaded_type,
            order_id=order.id,
        )

    if payment_checkout._is_order_refunding(loaded_type, order):
        return payment_checkout._payment_redirect(
            frontend_base,
            "error",
            reason="order_refunding",
            order_type=loaded_type,
            order_id=order.id,
        )

    payment_ref = query_res.trade_no or params.get("trade_no") or out_trade_no
    return _confirm_return_payment(
        db,
        loaded_type,
        order,
        payment_ref,
        background,
        frontend_base,
        paid_at=query_res.send_pay_date,
    )

def _parse_alipay_form(
    raw_body: bytes, content_type: str | None = None
) -> dict[str, str]:
    """按支付宝回调声明的 charset（表单字段或 Content-Type）解析表单参数，确保 GBK/GB18030 与 UTF-8 验签字节一致。"""

    declared: str | None = None
    match = _RAW_CHARSET_RE.search(raw_body)
    if match:
        try:
            declared = unquote_plus(match.group(1).decode("ascii", errors="ignore")).strip()
        except Exception:  # noqa: BLE001
            declared = None
    if not declared and content_type:
        ct_match = _CT_CHARSET_RE.search(content_type)
        if ct_match:
            declared = ct_match.group(1).strip()

    preferred = alipay_service.normalize_alipay_charset(declared) if declared else None
    ordered_encodings = list(dict.fromkeys(enc for enc in (preferred, "utf-8", "gb18030") if enc))

    for encoding in ordered_encodings:
        try:
            text = raw_body.decode(encoding)
            pairs = parse_qsl(
                text,
                keep_blank_values=True,
                encoding=encoding,
                errors="strict",
            )
            if len(pairs) > _MAX_NOTIFY_FIELDS:
                raise AppError(
                    "Too many form fields in Alipay notify",
                    status_code=status.HTTP_400_BAD_REQUEST,
                    code="alipay_notify_too_many_fields",
                )
            return dict(pairs)
        except UnicodeDecodeError:
            continue

    text = raw_body.decode("utf-8", errors="replace")
    pairs = parse_qsl(
        text, keep_blank_values=True, encoding="utf-8", errors="replace"
    )
    if len(pairs) > _MAX_NOTIFY_FIELDS:
        raise AppError(
            "Too many form fields in Alipay notify",
            status_code=status.HTTP_400_BAD_REQUEST,
            code="alipay_notify_too_many_fields",
        )
    return dict(pairs)

def process_alipay_notify(
    raw_body: bytes,
    content_type: str | None,
    background: BackgroundTasks,
    db: Session,
) -> PlainTextResponse:
    """支付宝服务器异步通知：线程池内完成 RSA2 验签 + 核对商户/金额 + 原子入账，履约与晚到退款全异步。"""

    metrics_registry.record_payment_event("notify_received")

    if len(raw_body) > int(config.ALIPAY_NOTIFY_MAX_BODY_BYTES):
        metrics_registry.record_payment_event("notify_payload_too_large")
        return PlainTextResponse("failure", status_code=status.HTTP_413_CONTENT_TOO_LARGE)

    if not alipay_service.is_alipay_configured():
        return PlainTextResponse("failure", status_code=status.HTTP_503_SERVICE_UNAVAILABLE)

    client = alipay_service.get_alipay_client()
    ct_header = content_type if isinstance(content_type, str) else None
    try:
        params = _parse_alipay_form(raw_body, content_type=ct_header)
    except AppError as exc:
        metrics_registry.record_payment_event("notify_malformed")
        logger.warning("Alipay notify rejected while parsing form: %s", exc.detail)
        return PlainTextResponse("failure", status_code=status.HTTP_400_BAD_REQUEST)

    out_trade_no = params.get("out_trade_no", "").strip()

    if not client.verify_callback_params(params):
        logger.warning("Alipay notify signature verification failed: out_trade_no=%s", out_trade_no)
        metrics_registry.record_payment_event("notify_sig_failed")
        payment_lifecycle.record_payment_audit(
            db,
            event_type="notify_sig_failed",
            out_trade_no=out_trade_no or None,
            detail=f"charset={params.get('charset') or 'utf-8'}",
            commit=True,
        )
        return PlainTextResponse("failure", status_code=status.HTTP_400_BAD_REQUEST)

    if params.get("app_id", "").strip() != client.settings.app_id:
        logger.warning("Alipay notify app_id mismatch: %s", params.get("app_id"))
        metrics_registry.record_payment_event("notify_app_id_mismatch")
        payment_lifecycle.record_payment_audit(
            db,
            event_type="notify_app_id_mismatch",
            out_trade_no=out_trade_no or None,
            detail=f"actual={params.get('app_id')}",
            commit=True,
        )
        return PlainTextResponse("failure", status_code=status.HTTP_400_BAD_REQUEST)

    if not client.settings.is_sandbox and not client.settings.seller_id:
        payment_lifecycle.emit_payment_alert(
            "missing_seller_id",
            "Production Alipay notify rejected because ALIPAY_SELLER_ID is not configured",
            out_trade_no=out_trade_no,
        )
        return PlainTextResponse("failure", status_code=status.HTTP_503_SERVICE_UNAVAILABLE)

    if client.settings.seller_id and params.get("seller_id", "").strip() != client.settings.seller_id:
        logger.warning("Alipay notify seller_id mismatch: %s", params.get("seller_id"))
        metrics_registry.record_payment_event("notify_seller_mismatch")
        payment_lifecycle.record_payment_audit(
            db,
            event_type="notify_seller_mismatch",
            out_trade_no=out_trade_no or None,
            detail=f"expected={client.settings.seller_id}; actual={params.get('seller_id')}",
            commit=True,
        )
        return PlainTextResponse("failure", status_code=status.HTTP_400_BAD_REQUEST)

    loaded = payment_checkout._load_order_by_out_trade_no(db, out_trade_no)
    if loaded is None:
        logger.warning("Alipay notify for unknown out_trade_no: %s", out_trade_no)
        metrics_registry.record_payment_event("notify_order_not_found")
        return PlainTextResponse("failure", status_code=status.HTTP_404_NOT_FOUND)

    order_type, order = loaded
    notified_cents = alipay_service.parse_amount_to_cents(params.get("total_amount"))
    if notified_cents != int(order.price_cents):
        metrics_registry.record_payment_event("notify_amount_mismatch")
        payment_lifecycle.record_payment_audit(
            db,
            event_type="notify_amount_mismatch",
            order_type=order_type,
            order_id=order.id,
            out_trade_no=out_trade_no,
            amount_cents=notified_cents,
            detail=f"expected={order.price_cents}; actual={notified_cents}",
            commit=True,
        )
        payment_lifecycle.emit_payment_alert(
            "notify_amount_mismatch",
            f"Alipay notify amount mismatch for {order_type} order #{order.id}",
            out_trade_no=out_trade_no,
            expected_cents=int(order.price_cents),
            actual_cents=notified_cents,
        )
        return PlainTextResponse("failure", status_code=status.HTTP_400_BAD_REQUEST)

    trade_status = params.get("trade_status", "").strip().upper()
    if trade_status in alipay_service.PAID_TRADE_STATUSES:
        if payment_checkout._is_order_refunded(order_type, order) or payment_checkout._is_order_refunding(order_type, order):
            metrics_registry.record_payment_event("notify_succeeded")
            return PlainTextResponse("success")
        payment_ref = params.get("trade_no", "").strip() or out_trade_no
        gmt_payment = alipay_service.parse_alipay_beijing_time(params.get("gmt_payment"))
        try:
            payment_checkout._confirm_order_paid(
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
                    metrics_registry.record_payment_event("notify_late_refund_scheduled")
                    return PlainTextResponse("success")
            metrics_registry.record_payment_event("notify_confirm_failed")
            return PlainTextResponse("failure", status_code=status.HTTP_409_CONFLICT)
        metrics_registry.record_payment_event("notify_succeeded")
        return PlainTextResponse("success")

    if trade_status == "TRADE_CLOSED":
        metrics_registry.record_payment_event("notify_succeeded")
        return PlainTextResponse("success")

    metrics_registry.record_payment_event("notify_succeeded")
    return PlainTextResponse("success")
