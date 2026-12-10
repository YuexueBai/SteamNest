"""支付收付款生命周期编排：关单（close）、原子互斥退款（refund / refund.query）与持久化重试。

把「取消/超时关单」「Steam 涨价自动原路退款」「晚到支付兜底退款」「管理员/CLI 人工退款」
统一收敛在本模块，保证：
1. 退款通过 ``refunding`` 中间态 + 条件 ``UPDATE`` 原子领取，与游戏采购/社区奖励交付严格互斥，
   杜绝“Steam 已扣款发货 + 支付宝已全额退款”的钱货两失竞态；
2. 退款请求号 ``out_request_no`` 按订单确定性生成，并在发起外部请求前连同 ``payment_reference`` 落库；
3. 支付宝退款网络超时或 ``fund_change=N`` 未确认时，持久化写入 ``refund_tasks`` 交由后台指数退避重试，
   避免资金滞留；
4. 退款完成时使用条件 ``UPDATE`` 校验 ``status='refunding'``，释放预扣余额、刷新脏标记并发布领域事件。
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
import logging
import threading
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.integrations import alipay as alipay_service
from app.integrations.steam import awards as award_service
from app.core import config
from app.infra import events
from app.integrations.steam import accounts as service_accounts
from app.integrations.alipay import AlipayError, OrderType
from app.core.database import SessionLocal
from app.core.domain_types import (
    AwardOrderItemStatus,
    AwardOrderStatus,
    GameOrderStatus,
    GamePurchaseStatus,
    RefundTaskStatus,
)
from app.framework.cache import app_cache
from app.framework.contracts import AppError
from app.framework.metrics import metrics_registry
from app.core.models import AwardOrder, GameOrder, PaymentAuditLog, RefundTask
from app.core.security import ensure_utc, utc_now

logger = logging.getLogger(__name__)

_DEFAULT_PRICE_CHANGE_REFUND_REASON = "Steam 商店价格已变动（折扣结束），系统已中止采购并自动原路退款"
_DEFAULT_LATE_PAYMENT_REFUND_REASON = "订单已超时关闭，支付宝晚到付款已自动原路退款"
_DEFAULT_ADMIN_REFUND_REASON = "管理员审核原路退款"
_MAX_RETRY_BACKOFF_SECONDS = 3600.0
_BEIJING_TZ = timezone(timedelta(hours=8))

_close_lock = threading.Lock()
_close_executor: ThreadPoolExecutor | None = None
_in_flight_closes: set[str] = set()


@dataclass(frozen=True)
class RefundBreakdown:
    order_price_cents: int
    requested_refund_cents: int
    is_partial: bool
    delivered_items: int = 0
    undelivered_items: int = 0
    delivered_points: int = 0
    undelivered_points: int = 0


@dataclass(frozen=True)
class RefundOutcome:
    order_type: OrderType
    order_id: int
    order_status: str
    refund_reference: str | None
    refunded_cents: int
    refund_reason: str | None
    alipay_refunded: bool
    already_refunded: bool
    message: str
    refund_breakdown: RefundBreakdown | None = None


@dataclass(frozen=True)
class BillReconciliationDiscrepancy:
    kind: str
    out_trade_no: str
    order_type: str | None
    order_id: int | None
    alipay_amount_cents: int | None
    local_amount_cents: int | None
    detail: str


@dataclass(frozen=True)
class BillReconciliationSummary:
    bill_date: str
    bill_available: bool
    total_bill_records: int
    matched_count: int
    discrepancy_count: int
    discrepancies: tuple[BillReconciliationDiscrepancy, ...]


def record_payment_audit(
    db: Session,
    *,
    event_type: str,
    order_type: str | None = None,
    order_id: int | None = None,
    out_trade_no: str | None = None,
    out_request_no: str | None = None,
    amount_cents: int | None = None,
    operator: str | None = None,
    voucher: str | None = None,
    detail: str | None = None,
    commit: bool = False,
) -> PaymentAuditLog | None:
    """持久化写入支付/退款关键审计记录（使用 SAVEPOINT 隔离异常，绝不污染外层资金事务）。"""

    try:
        row = PaymentAuditLog(
            event_type=event_type[:64],
            order_type=order_type[:16] if order_type else None,
            order_id=order_id,
            out_trade_no=out_trade_no[:64] if out_trade_no else None,
            out_request_no=out_request_no[:64] if out_request_no else None,
            amount_cents=amount_cents,
            operator=(operator or "").strip()[:64] or None,
            voucher=(voucher or "").strip()[:128] or None,
            detail=(detail or "").strip()[:2048] or None,
            created_at=utc_now(),
        )
        if commit:
            db.add(row)
            db.commit()
            db.refresh(row)
        else:
            # 在外层业务事务中使用嵌套 SAVEPOINT：若审计表写入失败仅回滚该 savepoint，
            # 确保外层资金落库（如 status=refunded）不会被污染成需回滚状态。
            with db.begin_nested():
                db.add(row)
                db.flush()
        return row
    except Exception:  # noqa: BLE001 - 审计落库异常不应掩盖主资金事务，记录高优先级日志
        if commit:
            try:
                db.rollback()
            except Exception:  # noqa: BLE001
                pass
        logger.exception("Failed to write payment audit log: event_type=%s", event_type)
        return None


def emit_payment_alert(category: str, message: str, **context: Any) -> None:
    """记录支付高优先级告警指标、结构化日志并发布领域告警事件。"""

    metrics_registry.record_payment_event(f"alert:{category}")
    logger.error("PAYMENT_ALERT [%s] %s | context=%s", category, message, context)
    payload: dict[str, Any] = {"category": category, "message": message}
    payload.update(context)
    events.publish_event(events.PAYMENT_ALERT, payload, key=category)


def _get_close_executor() -> ThreadPoolExecutor:
    global _close_executor
    with _close_lock:
        if _close_executor is None:
            _close_executor = ThreadPoolExecutor(
                max_workers=max(1, int(config.ALIPAY_CLOSE_WORKERS)),
                thread_name_prefix="alipay-close",
            )
        return _close_executor


def shutdown() -> None:
    """应用退出时优雅关闭后台异步关单线程池。"""

    global _close_executor
    with _close_lock:
        executor = _close_executor
        _close_executor = None
        _in_flight_closes.clear()
    if executor is not None:
        executor.shutdown(wait=False, cancel_futures=False)


def _close_out_trade_no_best_effort(
    order_type: OrderType,
    order_id: int,
    out_trade_no: str,
    *,
    reason: str = "cancelled",
) -> bool:
    try:
        client = alipay_service.get_alipay_client()
        result = client.close_trade(out_trade_no=out_trade_no)
        if result.closed:
            metrics_registry.record_payment_event("trade_close_succeeded")
            logger.info(
                "Closed Alipay trade %s on %s (%s #%s)",
                out_trade_no,
                reason,
                order_type,
                order_id,
            )
            return True
        if not result.already_absent:
            logger.info(
                "Alipay trade %s not closed (%s): %s",
                out_trade_no,
                result.sub_code or result.code,
                result.sub_msg or result.msg,
            )
        return False
    except AlipayError as exc:
        metrics_registry.record_payment_event("trade_close_failed")
        logger.warning(
            "Best-effort Alipay close failed for %s (%s #%s): %s",
            out_trade_no,
            order_type,
            order_id,
            exc.detail,
        )
        return False
    except Exception:  # noqa: BLE001
        metrics_registry.record_payment_event("trade_close_failed")
        logger.exception(
            "Unexpected error closing Alipay trade %s (%s #%s)",
            out_trade_no,
            order_type,
            order_id,
        )
        return False


def close_alipay_trade_best_effort(
    order_type: OrderType,
    order: GameOrder | AwardOrder,
    *,
    reason: str = "cancelled",
) -> bool:
    """同步尽力关闭支付宝侧待付款交易（保留供直接调用或单测）。"""

    if not config.ALIPAY_CLOSE_ON_CANCEL:
        return False
    if not alipay_service.is_alipay_enabled():
        return False
    if int(order.price_cents or 0) <= 0:
        return False

    out_trade_no = alipay_service.build_out_trade_no(
        order_type, order.id, order.created_at
    )
    return _close_out_trade_no_best_effort(
        order_type, order.id, out_trade_no, reason=reason
    )


def enqueue_alipay_trade_close(
    order_type: OrderType,
    order: GameOrder | AwardOrder,
    *,
    reason: str = "cancelled",
) -> bool:
    """非阻塞投递支付宝关单任务到有界后台线程池（按 out_trade_no 去重），绝不阻塞订单查询/取消/维护主循环。"""

    if not config.ALIPAY_CLOSE_ON_CANCEL:
        return False
    if not alipay_service.is_alipay_enabled():
        return False
    if int(order.price_cents or 0) <= 0:
        return False

    out_trade_no = alipay_service.build_out_trade_no(
        order_type, order.id, order.created_at
    )
    order_id = int(order.id)

    with _close_lock:
        if out_trade_no in _in_flight_closes:
            return False
        _in_flight_closes.add(out_trade_no)

    def _run() -> None:
        try:
            _close_out_trade_no_best_effort(
                order_type, order_id, out_trade_no, reason=reason
            )
        finally:
            with _close_lock:
                _in_flight_closes.discard(out_trade_no)

    try:
        _get_close_executor().submit(_run)
        return True
    except Exception:  # noqa: BLE001
        with _close_lock:
            _in_flight_closes.discard(out_trade_no)
        logger.exception(
            "Failed to enqueue background Alipay close for %s (%s #%s)",
            out_trade_no,
            order_type,
            order_id,
        )
        return False


def compute_award_refundable_breakdown(order: AwardOrder) -> RefundBreakdown:
    """按社区奖励订单实际已送达/未送达项点数比例计算可退金额构成。"""

    order_price_cents = max(0, int(order.price_cents or 0))
    items = list(order.items or [])
    if not items:
        return RefundBreakdown(
            order_price_cents=order_price_cents,
            requested_refund_cents=order_price_cents,
            is_partial=False,
            delivered_items=0,
            undelivered_items=0,
            delivered_points=0,
            undelivered_points=max(0, int(order.required_points or 0)),
        )

    delivered_items = 0
    undelivered_items = 0
    delivered_points = 0
    undelivered_points = 0
    for item in items:
        cost = max(0, int(item.points_cost or 0))
        if item.status == AwardOrderItemStatus.SENT.value:
            delivered_items += 1
            delivered_points += cost
        else:
            undelivered_items += 1
            undelivered_points += cost

    total_points = delivered_points + undelivered_points
    if delivered_items == 0:
        refundable_cents = order_price_cents
    elif undelivered_items == 0 or total_points <= 0:
        refundable_cents = 0
    else:
        ratio_cents = (
            Decimal(order_price_cents) * Decimal(undelivered_points) / Decimal(total_points)
        ).to_integral_value(rounding=ROUND_HALF_UP)
        refundable_cents = max(0, min(order_price_cents, int(ratio_cents)))

    return RefundBreakdown(
        order_price_cents=order_price_cents,
        requested_refund_cents=refundable_cents,
        is_partial=(0 < refundable_cents < order_price_cents),
        delivered_items=delivered_items,
        undelivered_items=undelivered_items,
        delivered_points=delivered_points,
        undelivered_points=undelivered_points,
    )


def _validate_refundable(
    order_type: OrderType,
    order: GameOrder | AwardOrder,
    *,
    force: bool,
    allow_resume_refunding: bool = False,
    offline: bool = False,
    payment_reference: str | None = None,
) -> bool:
    """校验订单是否允许退款。返回 True 表示已处于 refunded 幂等终态。"""

    def _ensure_offline_payment_proof() -> None:
        if not offline:
            return
        has_proof = (
            order.paid_at is not None
            or bool((order.payment_reference or "").strip())
            or bool((payment_reference or "").strip())
        )
        if not has_proof:
            raise AppError(
                "Offline refund requires payment proof (paid_at or payment_reference); "
                "cannot record a refund for an unpaid order",
                status_code=409,
                code="offline_refund_missing_payment_proof",
            )

    if order_type == "game":
        assert isinstance(order, GameOrder)
        if order.status == GameOrderStatus.REFUNDED.value:
            return True
        if order.status == GameOrderStatus.REFUNDING.value:
            if allow_resume_refunding:
                _ensure_offline_payment_proof()
                return False
            raise AppError(
                "Refund is already in progress for this order",
                status_code=409,
                code="refund_in_progress",
            )
        if order.status == GameOrderStatus.GIFTED.value:
            raise AppError(
                "Order has already been gifted and cannot be refunded",
                status_code=409,
                code="order_already_delivered",
            )
        if order.status == GameOrderStatus.PENDING_PAYMENT.value:
            raise AppError(
                "Order has not been paid yet",
                status_code=409,
                code="order_not_paid",
            )
        if order.status == GameOrderStatus.CANCELLED.value and not force:
            raise AppError(
                "Cancelled order cannot be refunded without force=true",
                status_code=409,
                code="order_not_paid",
            )
        _ensure_offline_payment_proof()
        purchase_status = order.purchase_status or GamePurchaseStatus.NONE.value
        if (
            purchase_status
            in (
                GamePurchaseStatus.PURCHASING.value,
                GamePurchaseStatus.PURCHASED.value,
                GamePurchaseStatus.UNCONFIRMED.value,
            )
            and not force
        ):
            raise AppError(
                f"Cannot refund game order while purchase_status={purchase_status}; "
                "verify Steam wallet charge before forcing refund",
                status_code=409,
                code="purchase_not_refundable",
            )
        return False

    assert isinstance(order, AwardOrder)
    if order.status == AwardOrderStatus.REFUNDED.value:
        return True
    if order.status == AwardOrderStatus.REFUNDING.value:
        if allow_resume_refunding:
            _ensure_offline_payment_proof()
            return False
        raise AppError(
            "Refund is already in progress for this order",
            status_code=409,
            code="refund_in_progress",
        )
    if order.status == AwardOrderStatus.DELIVERED.value:
        raise AppError(
            "Award order has already been delivered and cannot be refunded",
            status_code=409,
            code="order_already_delivered",
        )
    if order.status == AwardOrderStatus.DELIVERING.value and not force:
        raise AppError(
            "Award order is currently delivering; wait or verify before forcing refund",
            status_code=409,
            code="order_delivering",
        )
    if order.status == AwardOrderStatus.PENDING_PAYMENT.value:
        raise AppError(
            "Order has not been paid yet",
            status_code=409,
            code="order_not_paid",
        )
    if order.status == AwardOrderStatus.CANCELLED.value and not force:
        raise AppError(
            "Cancelled order cannot be refunded without force=true",
            status_code=409,
            code="order_not_paid",
        )
    _ensure_offline_payment_proof()
    return False


def _deterministic_out_request_no(
    order_type: OrderType, order: GameOrder | AwardOrder
) -> str:
    existing = (order.refund_reference or "").strip()
    if existing and not existing.startswith("offline"):
        return existing
    return alipay_service.build_refund_request_no(order_type, order.id, order.created_at)


def _claim_refund_state(
    db: Session,
    order_type: OrderType,
    order: GameOrder | AwardOrder,
    *,
    force: bool,
    allow_resume_refunding: bool,
    offline: bool,
    out_trade_no: str,
    out_request_no: str,
    amount_cents: int,
    clean_reason: str,
    payment_reference: str | None,
    initial_retry_delay_seconds: float = 60.0,
) -> tuple[bool, str]:
    """用条件 UPDATE 原子将订单置为 ``refunding`` 并在同一事务内持久化 ``RefundTask``。

    返回 ``(already_refunded, previous_status)``。
    """

    db.refresh(order)
    if _validate_refundable(
        order_type,
        order,
        force=force,
        allow_resume_refunding=allow_resume_refunding,
        offline=offline,
        payment_reference=payment_reference,
    ):
        _mark_refund_task_succeeded(db, order_type, order.id, utc_now())
        db.commit()
        return True, order.status

    previous_status = order.status
    now = utc_now()
    clean_pay_ref = (payment_reference or "").strip()[:128] or None

    if order_type == "game":
        allowed_statuses = [GameOrderStatus.PAID.value]
        if force:
            allowed_statuses.append(GameOrderStatus.CANCELLED.value)
        if allow_resume_refunding:
            allowed_statuses.append(GameOrderStatus.REFUNDING.value)

        conditions = [
            GameOrder.id == order.id,
            GameOrder.status.in_(tuple(allowed_statuses)),
            GameOrder.status != GameOrderStatus.GIFTED.value,
        ]
        if not force:
            conditions.append(
                GameOrder.purchase_status.not_in(
                    (
                        GamePurchaseStatus.PURCHASING.value,
                        GamePurchaseStatus.PURCHASED.value,
                        GamePurchaseStatus.UNCONFIRMED.value,
                    )
                )
            )
        values: dict[str, object] = {
            "status": GameOrderStatus.REFUNDING.value,
            "refund_reason": clean_reason,
            "updated_at": now,
        }
        if not offline:
            values["refund_reference"] = func.coalesce(
                GameOrder.refund_reference, out_request_no
            )
        else:
            values["refund_reference"] = func.coalesce(
                GameOrder.refund_reference, "offline:pending"
            )
        if clean_pay_ref:
            values["payment_reference"] = func.coalesce(
                GameOrder.payment_reference, clean_pay_ref
            )

        claimed = db.execute(
            update(GameOrder)
            .where(*conditions)
            .values(**values)
            .execution_options(synchronize_session=False)
        )
    else:
        allowed_statuses = [
            AwardOrderStatus.PAID.value,
            AwardOrderStatus.PARTIALLY_DELIVERED.value,
            AwardOrderStatus.FAILED.value,
        ]
        if force:
            allowed_statuses.extend(
                (AwardOrderStatus.CANCELLED.value, AwardOrderStatus.DELIVERING.value)
            )
        if allow_resume_refunding:
            allowed_statuses.append(AwardOrderStatus.REFUNDING.value)

        values = {
            "status": AwardOrderStatus.REFUNDING.value,
            # 清空交付租约令牌，立刻使任何在途交付写回失效。
            "delivery_lease_token": None,
            "refund_reason": clean_reason,
            "updated_at": now,
        }
        if not offline:
            values["refund_reference"] = func.coalesce(
                AwardOrder.refund_reference, out_request_no
            )
        else:
            values["refund_reference"] = func.coalesce(
                AwardOrder.refund_reference, "offline:pending"
            )
        if clean_pay_ref:
            values["payment_reference"] = func.coalesce(
                AwardOrder.payment_reference, clean_pay_ref
            )

        claimed = db.execute(
            update(AwardOrder)
            .where(
                AwardOrder.id == order.id,
                AwardOrder.status.in_(tuple(allowed_statuses)),
                AwardOrder.status != AwardOrderStatus.DELIVERED.value,
            )
            .values(**values)
            .execution_options(synchronize_session=False)
        )

    if claimed.rowcount != 1:
        db.rollback()
        db.refresh(order)
        if _validate_refundable(
            order_type,
            order,
            force=force,
            allow_resume_refunding=allow_resume_refunding,
            offline=offline,
            payment_reference=payment_reference,
        ):
            _mark_refund_task_succeeded(db, order_type, order.id, utc_now())
            db.commit()
            return True, order.status
        raise AppError(
            "Order state changed concurrently; refund aborted",
            status_code=409,
            code="refund_conflict",
        )

    # 在线退款与 refunding 占位在同一个数据库事务内原子落库 RefundTask，
    # 杜绝“已进入 refunding 但进程崩溃/客户端初始化失败导致无 task 永久卡死”。
    # 同步发起方预设 60s 租约窗口（initial_retry_delay_seconds），防止并发请求或维护循环抢占在途退款。
    if not offline and amount_cents > 0:
        _upsert_refund_task(
            db,
            order_type,
            order,
            out_trade_no=out_trade_no,
            out_request_no=out_request_no,
            payment_reference=payment_reference,
            amount_cents=amount_cents,
            reason=clean_reason,
            force=force,
            increment_attempt=False,
            initial_delay_seconds=initial_retry_delay_seconds,
            commit=False,
        )

    db.commit()
    db.refresh(order)
    return False, previous_status


def _revert_refunding_state(
    db: Session,
    order_type: OrderType,
    order: GameOrder | AwardOrder,
    previous_status: str,
) -> None:
    """仅在尚未发起任何外部退款请求时（例如配置未启用），安全回滚 refunding 占位状态与未执行的退款任务。"""

    if previous_status in (
        GameOrderStatus.REFUNDING.value,
        AwardOrderStatus.REFUNDING.value,
    ):
        return
    now = utc_now()
    if order_type == "game":
        db.execute(
            update(GameOrder)
            .where(
                GameOrder.id == order.id,
                GameOrder.status == GameOrderStatus.REFUNDING.value,
            )
            .values(status=previous_status, updated_at=now)
            .execution_options(synchronize_session=False)
        )
    else:
        db.execute(
            update(AwardOrder)
            .where(
                AwardOrder.id == order.id,
                AwardOrder.status == AwardOrderStatus.REFUNDING.value,
            )
            .values(status=previous_status, updated_at=now)
            .execution_options(synchronize_session=False)
        )
    # 尚未发出外部退款调用，清理同事务预建的 0 次尝试任务。
    existing_task = db.scalar(
        select(RefundTask).where(
            RefundTask.order_type == order_type,
            RefundTask.order_id == order.id,
            RefundTask.attempts == 0,
            RefundTask.status == RefundTaskStatus.PENDING.value,
        )
    )
    if existing_task is not None:
        db.delete(existing_task)
    db.commit()
    db.refresh(order)


def _compute_retry_delay_seconds(attempts: int) -> float:
    base = max(1.0, float(config.ALIPAY_REFUND_RETRY_BASE_SECONDS))
    exponent = max(0, min(attempts - 1, 10))
    return min(_MAX_RETRY_BACKOFF_SECONDS, base * (2**exponent))


def _upsert_refund_task(
    db: Session,
    order_type: OrderType,
    order: GameOrder | AwardOrder,
    *,
    out_trade_no: str,
    out_request_no: str,
    payment_reference: str | None,
    amount_cents: int,
    reason: str,
    force: bool,
    error: str | None = None,
    increment_attempt: bool = False,
    initial_delay_seconds: float = 0.0,
    commit: bool = True,
) -> RefundTask:
    """持久化写入或更新退款重试任务，确保退款失败后可按指数退避自动收敛。"""

    now = utc_now()
    clean_pay_ref = (payment_reference or order.payment_reference or "").strip()[:128] or None
    task = db.scalar(
        select(RefundTask).where(
            RefundTask.order_type == order_type,
            RefundTask.order_id == order.id,
        )
    )
    if task is None:
        attempts = 1 if increment_attempt else 0
        max_attempts = max(1, int(config.ALIPAY_REFUND_RETRY_MAX_ATTEMPTS))
        exhausted = attempts >= max_attempts
        next_retry = (
            None
            if exhausted
            else (
                now + timedelta(seconds=_compute_retry_delay_seconds(attempts))
                if increment_attempt
                else now + timedelta(seconds=max(0.0, float(initial_delay_seconds)))
            )
        )
        task = RefundTask(
            order_type=order_type,
            order_id=order.id,
            out_trade_no=out_trade_no[:64],
            out_request_no=out_request_no[:64],
            payment_reference=clean_pay_ref,
            amount_cents=int(amount_cents),
            reason=reason[:256],
            force=bool(force),
            status=(
                RefundTaskStatus.EXHAUSTED.value
                if exhausted
                else RefundTaskStatus.PENDING.value
            ),
            attempts=attempts,
            max_attempts=max_attempts,
            last_error=(error or "")[:512] or None,
            next_retry_at=next_retry,
            created_at=now,
            updated_at=now,
        )
        db.add(task)
    else:
        if clean_pay_ref and not task.payment_reference:
            task.payment_reference = clean_pay_ref
        if int(amount_cents) > 0:
            task.amount_cents = int(amount_cents)
        if out_request_no:
            task.out_request_no = out_request_no[:64]
        task.force = bool(task.force or force)
        if reason:
            task.reason = reason[:256]
        if error:
            task.last_error = error[:512]
        if increment_attempt:
            task.attempts = int(task.attempts or 0) + 1
            if task.attempts >= int(task.max_attempts or 1):
                task.status = RefundTaskStatus.EXHAUSTED.value
                task.next_retry_at = None
                metrics_registry.record_payment_event("refund_exhausted")
                emit_payment_alert(
                    "refund_exhausted",
                    f"Refund task exhausted after {task.attempts} attempts for {order_type} order #{order.id}",
                    order_type=order_type,
                    order_id=order.id,
                    out_trade_no=out_trade_no,
                    out_request_no=out_request_no,
                    last_error=task.last_error,
                )
                record_payment_audit(
                    db,
                    event_type="refund_exhausted",
                    order_type=order_type,
                    order_id=order.id,
                    out_trade_no=out_trade_no,
                    out_request_no=out_request_no,
                    amount_cents=amount_cents,
                    detail=task.last_error,
                    commit=False,
                )
            else:
                task.status = RefundTaskStatus.PENDING.value
                task.next_retry_at = now + timedelta(
                    seconds=_compute_retry_delay_seconds(task.attempts)
                )
        elif task.status != RefundTaskStatus.SUCCEEDED.value:
            task.status = RefundTaskStatus.PENDING.value
            task.next_retry_at = now + timedelta(
                seconds=max(0.0, float(initial_delay_seconds))
            )
        task.updated_at = now

    if commit:
        db.commit()
        db.refresh(task)
    else:
        db.flush()
    return task


def _mark_refund_task_manual_review(
    db: Session,
    order_type: OrderType,
    order: GameOrder | AwardOrder,
    *,
    out_trade_no: str,
    out_request_no: str,
    payment_reference: str | None,
    amount_cents: int,
    reason: str,
    force: bool,
    error: str,
    audit_event_type: str,
    operator: str | None = None,
) -> None:
    """将存在金额/交易号核对异常的退款任务置为 ``manual_review``，停止自动重试并写入审计与告警。"""

    task = _upsert_refund_task(
        db,
        order_type,
        order,
        out_trade_no=out_trade_no,
        out_request_no=out_request_no,
        payment_reference=payment_reference,
        amount_cents=amount_cents,
        reason=reason,
        force=force,
        error=error,
        increment_attempt=False,
        commit=False,
    )
    task.status = RefundTaskStatus.MANUAL_REVIEW.value
    task.next_retry_at = None
    task.last_error = error[:512]
    task.updated_at = utc_now()
    record_payment_audit(
        db,
        event_type=audit_event_type,
        order_type=order_type,
        order_id=order.id,
        out_trade_no=out_trade_no,
        out_request_no=out_request_no,
        amount_cents=amount_cents,
        operator=operator,
        detail=error,
        commit=False,
    )
    db.commit()
    metrics_registry.record_payment_event(audit_event_type)
    emit_payment_alert(
        audit_event_type,
        error,
        order_type=order_type,
        order_id=order.id,
        out_trade_no=out_trade_no,
        out_request_no=out_request_no,
        requested_cents=amount_cents,
    )


def _mark_refund_task_succeeded(
    db: Session, order_type: OrderType, order_id: int, now
) -> None:
    db.execute(
        update(RefundTask)
        .where(
            RefundTask.order_type == order_type,
            RefundTask.order_id == order_id,
        )
        .values(
            status=RefundTaskStatus.SUCCEEDED.value,
            next_retry_at=None,
            completed_at=now,
            updated_at=now,
        )
        .execution_options(synchronize_session=False)
    )


@dataclass(frozen=True)
class _OnlineRefundResult:
    alipay_refunded: bool
    actual_refunded_cents: int


def _compute_refund_breakdown(
    order_type: OrderType,
    order: GameOrder | AwardOrder,
    *,
    order_price_cents: int,
    refund_amount_cents: int | None,
    force: bool,
    explicit_reason: str,
) -> RefundBreakdown:
    """按订单类型与交付状态计算可退金额；部分交付默认只退未送达部分。"""

    if order_type == "award":
        assert isinstance(order, AwardOrder)
        base_bd = compute_award_refundable_breakdown(order)
        if order.status == AwardOrderStatus.PARTIALLY_DELIVERED.value:
            if refund_amount_cents is None:
                if not force:
                    amount_cents = base_bd.requested_refund_cents
                else:
                    if not explicit_reason:
                        raise AppError(
                            "Forcing a full refund on a partially_delivered award order requires an explicit reason",
                            status_code=400,
                            code="refund_reason_required",
                        )
                    amount_cents = order_price_cents
            else:
                if refund_amount_cents <= 0 or refund_amount_cents > order_price_cents:
                    raise AppError(
                        "refund_amount_cents must be between 1 and order price_cents",
                        status_code=400,
                        code="invalid_refund_amount",
                    )
                if refund_amount_cents > base_bd.requested_refund_cents:
                    if not force:
                        raise AppError(
                            f"Partially delivered award order is eligible for up to "
                            f"{base_bd.requested_refund_cents} cents (undelivered portion); "
                            "pass force=true with an explicit reason to exceed it",
                            status_code=409,
                            code="partial_delivery_refund_exceeds_undelivered",
                        )
                    if not explicit_reason:
                        raise AppError(
                            "Forcing refund above undelivered portion requires an explicit reason",
                            status_code=400,
                            code="refund_reason_required",
                        )
                amount_cents = int(refund_amount_cents)
            if amount_cents <= 0:
                raise AppError(
                    "All award items have already been delivered; refundable undelivered amount is zero",
                    status_code=409,
                    code="order_already_delivered",
                )
        else:
            if refund_amount_cents is not None:
                if refund_amount_cents <= 0 or refund_amount_cents > order_price_cents:
                    raise AppError(
                        "refund_amount_cents must be between 1 and order price_cents",
                        status_code=400,
                        code="invalid_refund_amount",
                    )
                amount_cents = int(refund_amount_cents)
            else:
                amount_cents = order_price_cents
        return RefundBreakdown(
            order_price_cents=order_price_cents,
            requested_refund_cents=amount_cents,
            is_partial=(0 < amount_cents < order_price_cents),
            delivered_items=base_bd.delivered_items,
            undelivered_items=base_bd.undelivered_items,
            delivered_points=base_bd.delivered_points,
            undelivered_points=base_bd.undelivered_points,
        )

    if refund_amount_cents is not None:
        if refund_amount_cents <= 0 or refund_amount_cents > order_price_cents:
            raise AppError(
                "refund_amount_cents must be between 1 and order price_cents",
                status_code=400,
                code="invalid_refund_amount",
            )
        amount_cents = int(refund_amount_cents)
    else:
        amount_cents = order_price_cents
    return RefundBreakdown(
        order_price_cents=order_price_cents,
        requested_refund_cents=amount_cents,
        is_partial=(0 < amount_cents < order_price_cents),
    )


def _should_resume_refunding(
    db: Session,
    order_type: OrderType,
    order: GameOrder | AwardOrder,
    *,
    allow_resume_refunding: bool,
    force: bool,
) -> bool:
    """判断手动重试是否可续跑同一幂等退款单号；仍在途则拒绝并发重入。"""

    effective_resume = allow_resume_refunding or force
    if effective_resume or order.status not in (
        GameOrderStatus.REFUNDING.value,
        AwardOrderStatus.REFUNDING.value,
    ):
        return effective_resume

    existing_task = db.scalar(
        select(RefundTask).where(
            RefundTask.order_type == order_type,
            RefundTask.order_id == order.id,
        )
    )
    now_check = utc_now()
    if existing_task is not None and (
        existing_task.status == RefundTaskStatus.EXHAUSTED.value
        or (
            existing_task.status == RefundTaskStatus.PENDING.value
            and (
                int(existing_task.attempts or 0) > 0
                or existing_task.next_retry_at is None
                or ensure_utc(existing_task.next_retry_at) <= now_check
            )
        )
    ):
        return True
    return False


def _record_online_refund_failure(
    db: Session,
    order_type: OrderType,
    order: GameOrder | AwardOrder,
    *,
    out_trade_no: str,
    out_request_no: str,
    payment_reference: str | None,
    amount_cents: int,
    clean_reason: str,
    force: bool,
    clean_operator: str | None,
    exc: Exception,
) -> None:
    error_text = exc.detail if isinstance(exc, AppError) else f"{type(exc).__name__}: {exc}"
    metrics_registry.record_payment_event("refund_failed")
    _upsert_refund_task(
        db,
        order_type,
        order,
        out_trade_no=out_trade_no,
        out_request_no=out_request_no,
        payment_reference=payment_reference,
        amount_cents=amount_cents,
        reason=clean_reason,
        force=force,
        error=error_text,
        increment_attempt=True,
    )
    record_payment_audit(
        db,
        event_type="refund_failed",
        order_type=order_type,
        order_id=order.id,
        out_trade_no=out_trade_no,
        out_request_no=out_request_no,
        amount_cents=amount_cents,
        operator=clean_operator,
        detail=error_text,
        commit=True,
    )


def _raise_refund_mismatch(
    db: Session,
    order_type: OrderType,
    order: GameOrder | AwardOrder,
    *,
    out_trade_no: str,
    out_request_no: str,
    payment_reference: str | None,
    amount_cents: int,
    clean_reason: str,
    force: bool,
    clean_operator: str | None,
    message: str,
    audit_event_type: str,
    code: str,
) -> None:
    _mark_refund_task_manual_review(
        db,
        order_type,
        order,
        out_trade_no=out_trade_no,
        out_request_no=out_request_no,
        payment_reference=payment_reference,
        amount_cents=amount_cents,
        reason=clean_reason,
        force=force,
        error=message,
        audit_event_type=audit_event_type,
        operator=clean_operator,
    )
    raise AppError(message, status_code=409, code=code)


def _execute_online_refund(
    db: Session,
    order_type: OrderType,
    order: GameOrder | AwardOrder,
    *,
    out_trade_no: str,
    out_request_no: str,
    amount_cents: int,
    payment_reference: str | None,
    previous_status: str,
    clean_reason: str,
    clean_operator: str | None,
    force: bool,
) -> _OnlineRefundResult:
    """调用支付宝退款并复核结果；失败写入 refund_tasks，任何不符转人工核对。"""

    if not alipay_service.is_alipay_enabled():
        _revert_refunding_state(db, order_type, order, previous_status)
        raise AppError(
            "Alipay payment is not enabled; use offline=true after manual refund",
            status_code=409,
            code="alipay_not_enabled",
        )
    trade_no = (payment_reference or order.payment_reference or "").strip() or None
    if trade_no == out_trade_no:
        trade_no = None

    returned_out_trade_no: str | None = None
    returned_trade_no: str | None = None
    returned_out_request_no: str | None = None
    confirmed_cents: int | None = None
    alipay_refunded = False

    try:
        client = alipay_service.get_alipay_client()
        refund_res = client.refund_trade(
            out_trade_no=out_trade_no,
            trade_no=trade_no,
            refund_amount_cents=amount_cents,
            out_request_no=out_request_no,
            refund_reason=clean_reason,
        )
        if refund_res.fund_change:
            alipay_refunded = True
            returned_out_trade_no = refund_res.out_trade_no
            returned_trade_no = refund_res.trade_no
            returned_out_request_no = refund_res.out_request_no
            confirmed_cents = refund_res.refund_fee_cents
        else:
            # 幂等重试或异步入账时 fund_change 可能为 N，必须调用退款查询接口复核。
            query_res = client.query_refund(
                out_trade_no=out_trade_no,
                trade_no=trade_no,
                out_request_no=out_request_no,
            )
            if not query_res.refunded:
                raise AlipayError(
                    "Alipay refund request was accepted but funds have not been confirmed yet",
                    status_code=502,
                    code="alipay_refund_unconfirmed",
                )
            alipay_refunded = True
            returned_out_trade_no = query_res.out_trade_no
            returned_trade_no = query_res.trade_no
            returned_out_request_no = query_res.out_request_no
            confirmed_cents = query_res.refund_amount_cents
    except Exception as exc:
        _record_online_refund_failure(
            db,
            order_type,
            order,
            out_trade_no=out_trade_no,
            out_request_no=out_request_no,
            payment_reference=payment_reference,
            amount_cents=amount_cents,
            clean_reason=clean_reason,
            force=force,
            clean_operator=clean_operator,
            exc=exc,
        )
        raise

    # 严格校验支付宝返回的订单号、交易号与实退金额，防止部分退款或串单误标全额退款。
    if returned_out_trade_no and returned_out_trade_no != out_trade_no:
        _raise_refund_mismatch(
            db,
            order_type,
            order,
            out_trade_no=out_trade_no,
            out_request_no=out_request_no,
            payment_reference=payment_reference,
            amount_cents=amount_cents,
            clean_reason=clean_reason,
            force=force,
            clean_operator=clean_operator,
            message=(
                f"Alipay refund out_trade_no mismatch for {order_type} order #{order.id}: "
                f"expected={out_trade_no} actual={returned_out_trade_no}"
            ),
            audit_event_type="refund_trade_mismatch",
            code="alipay_refund_trade_mismatch",
        )
    if trade_no and returned_trade_no and returned_trade_no != trade_no:
        _raise_refund_mismatch(
            db,
            order_type,
            order,
            out_trade_no=out_trade_no,
            out_request_no=out_request_no,
            payment_reference=payment_reference,
            amount_cents=amount_cents,
            clean_reason=clean_reason,
            force=force,
            clean_operator=clean_operator,
            message=(
                f"Alipay refund trade_no mismatch for {order_type} order #{order.id}: "
                f"expected={trade_no} actual={returned_trade_no}"
            ),
            audit_event_type="refund_trade_mismatch",
            code="alipay_refund_trade_mismatch",
        )
    if returned_out_request_no and returned_out_request_no != out_request_no:
        _raise_refund_mismatch(
            db,
            order_type,
            order,
            out_trade_no=out_trade_no,
            out_request_no=out_request_no,
            payment_reference=payment_reference,
            amount_cents=amount_cents,
            clean_reason=clean_reason,
            force=force,
            clean_operator=clean_operator,
            message=(
                f"Alipay refund out_request_no mismatch for {order_type} order #{order.id}: "
                f"expected={out_request_no} actual={returned_out_request_no}"
            ),
            audit_event_type="refund_trade_mismatch",
            code="alipay_refund_trade_mismatch",
        )
    if confirmed_cents is None or confirmed_cents != amount_cents:
        _raise_refund_mismatch(
            db,
            order_type,
            order,
            out_trade_no=out_trade_no,
            out_request_no=out_request_no,
            payment_reference=payment_reference,
            amount_cents=amount_cents,
            clean_reason=clean_reason,
            force=force,
            clean_operator=clean_operator,
            message=(
                f"Alipay refunded amount mismatch for {order_type} order #{order.id}: "
                f"requested={amount_cents} actual={confirmed_cents}; moved to manual_review"
            ),
            audit_event_type="refund_amount_mismatch",
            code="alipay_refund_amount_mismatch",
        )
    return _OnlineRefundResult(
        alipay_refunded=alipay_refunded,
        actual_refunded_cents=int(confirmed_cents),
    )


def _finalize_game_refund(
    db: Session,
    order: GameOrder,
    *,
    out_trade_no: str,
    final_refund_ref: str,
    actual_refunded_cents: int,
    clean_reason: str,
    clean_pay_ref: str | None,
    clean_operator: str | None,
    clean_voucher: str | None,
    previous_status: str,
    alipay_refunded: bool,
    now: datetime,
) -> None:
    game_values: dict[str, object] = {
        "status": GameOrderStatus.REFUNDED.value,
        "refund_reference": final_refund_ref,
        "refunded_cents": actual_refunded_cents,
        "refunded_at": now,
        "refund_reason": clean_reason,
        "expires_at": None,
        "updated_at": now,
        "reservation_released_at": func.coalesce(
            GameOrder.reservation_released_at, now
        ),
    }
    if clean_pay_ref:
        game_values["payment_reference"] = func.coalesce(
            GameOrder.payment_reference, clean_pay_ref
        )
    finalized = db.execute(
        update(GameOrder)
        .where(
            GameOrder.id == order.id,
            GameOrder.status == GameOrderStatus.REFUNDING.value,
        )
        .values(**game_values)
        .execution_options(synchronize_session=False)
    )
    if finalized.rowcount != 1:
        db.rollback()
        db.refresh(order)
        emit_payment_alert(
            "refund_delivery_conflict",
            f"Refund finalized for game order #{order.id} (ref={final_refund_ref}) "
            f"but order status diverged to {order.status}; refusing to overwrite state",
            order_type="game",
            order_id=order.id,
            refund_reference=final_refund_ref,
            order_status=order.status,
        )
        raise AppError(
            "Order state changed while finalizing refund; manual reconciliation required",
            status_code=409,
            code="refund_delivery_conflict",
        )
    _mark_refund_task_succeeded(db, "game", order.id, now)
    record_payment_audit(
        db,
        event_type="refund_succeeded" if alipay_refunded else "refund_offline",
        order_type="game",
        order_id=order.id,
        out_trade_no=out_trade_no,
        out_request_no=final_refund_ref,
        amount_cents=actual_refunded_cents,
        operator=clean_operator,
        voucher=clean_voucher,
        detail=f"prev_status={previous_status}; reason={clean_reason}",
        commit=False,
    )
    db.commit()
    db.refresh(order)
    if order.service_steam_id:
        service_accounts.mark_wallet_balance_dirty(
            order.service_steam_id, "game_order_refunded", db=db
        )
    events.publish_event(
        events.GAME_ORDER_REFUNDED,
        {
            "order_id": order.id,
            "user_id": order.user_id,
            "app_id": order.app_id,
            "status": order.status,
            "price_cents": order.price_cents,
            "refunded_cents": actual_refunded_cents,
            "refund_reference": order.refund_reference,
            "refund_reason": clean_reason,
            "alipay_refunded": alipay_refunded,
        },
        key=order.user_id,
    )


def _finalize_award_refund(
    db: Session,
    order: AwardOrder,
    *,
    out_trade_no: str,
    final_refund_ref: str,
    actual_refunded_cents: int,
    clean_reason: str,
    clean_pay_ref: str | None,
    clean_operator: str | None,
    clean_voucher: str | None,
    previous_status: str,
    alipay_refunded: bool,
    breakdown: RefundBreakdown,
    now: datetime,
) -> None:
    award_values: dict[str, object] = {
        "status": AwardOrderStatus.REFUNDED.value,
        "delivery_lease_token": None,
        "refund_reference": final_refund_ref,
        "refunded_cents": actual_refunded_cents,
        "refunded_at": now,
        "refund_reason": clean_reason,
        "expires_at": None,
        "updated_at": now,
    }
    if clean_pay_ref:
        award_values["payment_reference"] = func.coalesce(
            AwardOrder.payment_reference, clean_pay_ref
        )
    finalized = db.execute(
        update(AwardOrder)
        .where(
            AwardOrder.id == order.id,
            AwardOrder.status == AwardOrderStatus.REFUNDING.value,
        )
        .values(**award_values)
        .execution_options(synchronize_session=False)
    )
    if finalized.rowcount != 1:
        db.rollback()
        db.refresh(order)
        emit_payment_alert(
            "refund_delivery_conflict",
            f"Refund finalized for award order #{order.id} (ref={final_refund_ref}) "
            f"but order status diverged to {order.status}; refusing to overwrite state",
            order_type="award",
            order_id=order.id,
            refund_reference=final_refund_ref,
            order_status=order.status,
        )
        raise AppError(
            "Order state changed while finalizing refund; manual reconciliation required",
            status_code=409,
            code="refund_delivery_conflict",
        )
    _mark_refund_task_succeeded(db, "award", order.id, now)
    record_payment_audit(
        db,
        event_type="refund_succeeded" if alipay_refunded else "refund_offline",
        order_type="award",
        order_id=order.id,
        out_trade_no=out_trade_no,
        out_request_no=final_refund_ref,
        amount_cents=actual_refunded_cents,
        operator=clean_operator,
        voucher=clean_voucher,
        detail=(
            f"prev_status={previous_status}; partial={breakdown.is_partial}; "
            f"delivered_items={breakdown.delivered_items}; "
            f"undelivered_items={breakdown.undelivered_items}; reason={clean_reason}"
        ),
        commit=False,
    )
    db.commit()
    db.refresh(order)
    if order.provider_steam_id:
        award_service.mark_points_dirty(
            order.provider_steam_id, "award_order_refunded", db=db
        )
    app_cache.invalidate(tags=("award_showcase",))
    events.publish_event(
        events.AWARD_ORDER_REFUNDED,
        {
            "order_id": order.id,
            "user_id": order.user_id,
            "status": order.status,
            "price_cents": order.price_cents,
            "refunded_cents": actual_refunded_cents,
            "refund_reference": order.refund_reference,
            "refund_reason": clean_reason,
            "alipay_refunded": alipay_refunded,
        },
        key=order.user_id,
    )


def refund_order(
    db: Session,
    order_type: OrderType,
    order: GameOrder | AwardOrder,
    *,
    reason: str | None = None,
    offline: bool = False,
    force: bool = False,
    payment_reference: str | None = None,
    allow_resume_refunding: bool = False,
    refund_amount_cents: int | None = None,
    operator: str | None = None,
    voucher: str | None = None,
) -> RefundOutcome:
    """对已支付订单执行原路退款（或线下人工退款记账），并释放预扣资源。

    - ``offline=False``（默认）：先原子进入 ``refunding``，再调用支付宝 ``alipay.trade.refund``；
      若 ``fund_change=N`` 则调用 ``alipay.trade.fastpay.refund.query`` 复核确认；
      严格核对支付宝返回的 ``out_trade_no`` / ``trade_no`` 与实退金额等于请求金额，不符则转 ``manual_review`` 绝不误标全额退款；
      外部调用失败或未确认时保留 ``refunding`` 并写入 ``refund_tasks`` 供后台指数退避重试。
    - ``offline=True``：用于已在支付宝商户后台人工退款后的本地状态闭环与预扣余额释放；
      必须存在付款凭证（``paid_at`` 或 ``payment_reference``），并持久化记录操作员、凭证与审计流水。
    - 社区奖励 ``partially_delivered`` 订单默认仅退未送达项对应金额；若需全额退款须显式传 ``force=True`` 并提供原因。
    """

    db.refresh(order)
    order_price_cents = int(order.price_cents or 0)
    explicit_reason = (reason or "").strip()
    clean_reason = (explicit_reason or _DEFAULT_ADMIN_REFUND_REASON)[:256]
    clean_voucher = (voucher or "").strip()[:120] or None
    clean_operator = (operator or "").strip()[:64] or None

    breakdown = _compute_refund_breakdown(
        order_type,
        order,
        order_price_cents=order_price_cents,
        refund_amount_cents=refund_amount_cents,
        force=force,
        explicit_reason=explicit_reason,
    )
    amount_cents = breakdown.requested_refund_cents

    out_trade_no = alipay_service.build_out_trade_no(
        order_type, order.id, order.created_at
    )
    out_request_no = _deterministic_out_request_no(order_type, order)

    effective_resume = _should_resume_refunding(
        db,
        order_type,
        order,
        allow_resume_refunding=allow_resume_refunding,
        force=force,
    )
    already_refunded, previous_status = _claim_refund_state(
        db,
        order_type,
        order,
        force=force,
        allow_resume_refunding=effective_resume,
        offline=offline,
        out_trade_no=out_trade_no,
        out_request_no=out_request_no,
        amount_cents=amount_cents,
        clean_reason=clean_reason,
        payment_reference=payment_reference,
    )
    if already_refunded:
        existing_ref = (order.refund_reference or "").strip()
        return RefundOutcome(
            order_type=order_type,
            order_id=order.id,
            order_status=order.status,
            refund_reference=order.refund_reference,
            refunded_cents=int(order.refunded_cents or order.price_cents or 0),
            refund_reason=order.refund_reason,
            alipay_refunded=bool(existing_ref and not existing_ref.startswith("offline")),
            already_refunded=True,
            message="订单已退款。",
            refund_breakdown=breakdown,
        )

    alipay_refunded = False
    actual_refunded_cents = amount_cents
    if not offline and amount_cents > 0:
        online = _execute_online_refund(
            db,
            order_type,
            order,
            out_trade_no=out_trade_no,
            out_request_no=out_request_no,
            amount_cents=amount_cents,
            payment_reference=payment_reference,
            previous_status=previous_status,
            clean_reason=clean_reason,
            clean_operator=clean_operator,
            force=force,
        )
        alipay_refunded = online.alipay_refunded
        actual_refunded_cents = online.actual_refunded_cents

    now = utc_now()
    if alipay_refunded:
        final_refund_ref = out_request_no
    elif clean_voucher:
        final_refund_ref = f"offline:{clean_voucher}"[:128]
    else:
        final_refund_ref = "offline"
    clean_pay_ref = (payment_reference or "").strip()[:128] or None

    if order_type == "game":
        assert isinstance(order, GameOrder)
        _finalize_game_refund(
            db,
            order,
            out_trade_no=out_trade_no,
            final_refund_ref=final_refund_ref,
            actual_refunded_cents=actual_refunded_cents,
            clean_reason=clean_reason,
            clean_pay_ref=clean_pay_ref,
            clean_operator=clean_operator,
            clean_voucher=clean_voucher,
            previous_status=previous_status,
            alipay_refunded=alipay_refunded,
            now=now,
        )
    else:
        assert isinstance(order, AwardOrder)
        _finalize_award_refund(
            db,
            order,
            out_trade_no=out_trade_no,
            final_refund_ref=final_refund_ref,
            actual_refunded_cents=actual_refunded_cents,
            clean_reason=clean_reason,
            clean_pay_ref=clean_pay_ref,
            clean_operator=clean_operator,
            clean_voucher=clean_voucher,
            previous_status=previous_status,
            alipay_refunded=alipay_refunded,
            breakdown=breakdown,
            now=now,
        )

    metrics_registry.record_payment_event(
        "refund_succeeded" if alipay_refunded else "refund_offline"
    )
    message = (
        "支付宝原路部分退款成功（仅退未送达部分），订单已关闭。"
        if alipay_refunded and breakdown.is_partial
        else (
            "支付宝原路退款成功，订单已关闭并释放预扣。"
            if alipay_refunded
            else "已标记为线下人工退款，订单已关闭并释放预扣。"
        )
    )
    logger.info(
        "Refunded %s order #%s (cents=%s partial=%s alipay=%s ref=%s operator=%s reason=%s)",
        order_type,
        order.id,
        actual_refunded_cents,
        breakdown.is_partial,
        alipay_refunded,
        order.refund_reference,
        clean_operator or "-",
        clean_reason,
    )
    return RefundOutcome(
        order_type=order_type,
        order_id=order.id,
        order_status=order.status,
        refund_reference=order.refund_reference,
        refunded_cents=actual_refunded_cents,
        refund_reason=clean_reason,
        alipay_refunded=alipay_refunded,
        already_refunded=False,
        message=message,
        refund_breakdown=breakdown,
    )

def schedule_late_payment_refund(
    db: Session,
    order_type: OrderType,
    order: GameOrder | AwardOrder,
    *,
    payment_reference: str,
    reason: str = _DEFAULT_LATE_PAYMENT_REFUND_REASON,
) -> bool:
    """毫秒级持久化晚到付款退款任务并原子置为 ``refunding``，不执行外部网络调用。

    供 ``/payments/alipay/notify`` 快速落库并立刻返回 ``success``，避免阻塞事件循环或因
    网络抖动丢单；实际退款由后台任务立刻执行，失败后由维护循环指数退避重试。
    """

    if not alipay_service.is_alipay_enabled():
        return False
    amount_cents = int(order.price_cents or 0)
    if amount_cents <= 0:
        return False

    out_trade_no = alipay_service.build_out_trade_no(
        order_type, order.id, order.created_at
    )
    out_request_no = _deterministic_out_request_no(order_type, order)

    try:
        already_refunded, _ = _claim_refund_state(
            db,
            order_type,
            order,
            force=True,
            allow_resume_refunding=True,
            offline=False,
            out_trade_no=out_trade_no,
            out_request_no=out_request_no,
            amount_cents=amount_cents,
            clean_reason=reason[:256],
            payment_reference=payment_reference,
            initial_retry_delay_seconds=0.0,
        )
    except AppError as exc:
        logger.warning(
            "Unable to schedule late-payment refund for %s order #%s: %s",
            order_type,
            order.id,
            exc.detail,
        )
        return False

    return True


def execute_refund_task_by_order(order_type: OrderType, order_id: int) -> None:
    """后台执行单笔已排队的持久化退款任务（独立会话）。"""

    db = SessionLocal()
    try:
        task = db.scalar(
            select(RefundTask).where(
                RefundTask.order_type == order_type,
                RefundTask.order_id == order_id,
                RefundTask.status == RefundTaskStatus.PENDING.value,
            )
        )
        if task is None:
            return
        order: GameOrder | AwardOrder | None = (
            db.get(GameOrder, order_id)
            if order_type == "game"
            else db.get(AwardOrder, order_id)
        )
        if order is None:
            return
        try:
            refund_order(
                db,
                order_type,
                order,
                reason=task.reason,
                offline=False,
                force=bool(task.force),
                payment_reference=task.payment_reference,
                allow_resume_refunding=True,
                refund_amount_cents=int(task.amount_cents) if int(task.amount_cents or 0) > 0 else None,
            )
        except (AlipayError, AppError) as exc:
            logger.warning(
                "Background refund task failed for %s order #%s: %s",
                order_type,
                order_id,
                exc.detail,
            )
        except Exception:  # noqa: BLE001
            logger.exception(
                "Unexpected error executing background refund task for %s order #%s",
                order_type,
                order_id,
            )
    finally:
        db.close()


def _heal_orphan_refunding_orders(db: Session, *, grace_seconds: float = 60.0) -> int:
    """兜底恢复：扫描停留在 ``refunding`` 超过宽限期却缺少活跃 ``RefundTask`` 的孤儿订单并补建任务。"""

    now = utc_now()
    cutoff = now - timedelta(seconds=grace_seconds)
    healed = 0
    for order_type, model, refunding_val in (
        ("game", GameOrder, GameOrderStatus.REFUNDING.value),
        ("award", AwardOrder, AwardOrderStatus.REFUNDING.value),
    ):
        stuck_orders = list(
            db.scalars(
                select(model)
                .where(model.status == refunding_val)
                .order_by(model.updated_at)
                .limit(20)
            ).all()
        )
        for order in stuck_orders:
            if ensure_utc(order.updated_at) > cutoff:
                continue
            # 线下退款占位（offline:pending / offline:...）绝不自动补建在线支付宝退款任务，防重复退款。
            if (order.refund_reference or "").strip().startswith("offline"):
                continue
            existing = db.scalar(
                select(RefundTask).where(
                    RefundTask.order_type == order_type,
                    RefundTask.order_id == order.id,
                )
            )
            if existing is not None and existing.status in (
                RefundTaskStatus.PENDING.value,
                RefundTaskStatus.EXHAUSTED.value,
                RefundTaskStatus.MANUAL_REVIEW.value,
            ):
                continue
            out_trade_no = alipay_service.build_out_trade_no(
                order_type, order.id, order.created_at
            )
            out_request_no = _deterministic_out_request_no(order_type, order)
            _upsert_refund_task(
                db,
                order_type,  # type: ignore[arg-type]
                order,
                out_trade_no=out_trade_no,
                out_request_no=out_request_no,
                payment_reference=order.payment_reference,
                amount_cents=int(order.price_cents or 0),
                reason=order.refund_reason or _DEFAULT_ADMIN_REFUND_REASON,
                force=True,
                error="Recovered orphan refunding order without active refund task",
                increment_attempt=False,
                commit=True,
            )
            healed += 1
            logger.warning(
                "Healed orphan refunding %s order #%s by creating pending RefundTask",
                order_type,
                order.id,
            )
    return healed


def process_pending_refund_tasks(db: Session, limit: int = 10) -> int:
    """后台维护补偿：先自愈孤儿 ``refunding`` 订单，再扫描到达重试窗口的 ``refund_tasks`` 继续完成原路退款。"""

    if not alipay_service.is_alipay_enabled():
        return 0

    _heal_orphan_refunding_orders(db)

    now = utc_now()
    candidates = list(
        db.scalars(
            select(RefundTask)
            .where(RefundTask.status == RefundTaskStatus.PENDING.value)
            .order_by(RefundTask.next_retry_at, RefundTask.id)
            .limit(limit * 2)
        ).all()
    )
    due_tasks = [
        task
        for task in candidates
        if task.next_retry_at is None or ensure_utc(task.next_retry_at) <= now
    ][:limit]
    if not due_tasks:
        return 0

    succeeded = 0
    for task in due_tasks:
        order: GameOrder | AwardOrder | None = (
            db.get(GameOrder, task.order_id)
            if task.order_type == "game"
            else db.get(AwardOrder, task.order_id)
        )
        if order is None:
            task.status = RefundTaskStatus.EXHAUSTED.value
            task.last_error = "Order no longer exists"
            task.next_retry_at = None
            task.updated_at = utc_now()
            db.commit()
            continue
        try:
            refund_order(
                db,
                task.order_type,  # type: ignore[arg-type]
                order,
                reason=task.reason,
                offline=False,
                force=bool(task.force),
                payment_reference=task.payment_reference,
                allow_resume_refunding=True,
                refund_amount_cents=int(task.amount_cents) if int(task.amount_cents or 0) > 0 else None,
            )
            succeeded += 1
        except (AlipayError, AppError) as exc:
            logger.warning(
                "Retry refund task #%s (%s order #%s) failed: %s",
                task.id,
                task.order_type,
                task.order_id,
                exc.detail,
            )
        except Exception:  # noqa: BLE001
            logger.exception(
                "Unexpected error retrying refund task #%s (%s order #%s)",
                task.id,
                task.order_type,
                task.order_id,
            )
    return succeeded


def reconcile_recent_cancelled_orders_once(
    db: Session, *, lookback_hours: float = 24.0, limit: int = 5
) -> int:
    """后台主动对账：节流查单近期已取消订单，发现通知丢失的晚到付款时自动发起原路退款。"""

    if not alipay_service.is_alipay_enabled():
        return 0

    now = utc_now()
    since = now - timedelta(hours=lookback_hours)
    client = alipay_service.get_alipay_client()
    refunded_count = 0
    checked = 0

    for order_type, model, cancelled_val in (
        ("game", GameOrder, GameOrderStatus.CANCELLED.value),
        ("award", AwardOrder, AwardOrderStatus.CANCELLED.value),
    ):
        if checked >= limit:
            break
        candidates = list(
            db.scalars(
                select(model)
                .where(
                    model.status == cancelled_val,
                    model.price_cents > 0,
                )
                .order_by(model.updated_at.desc())
                .limit(limit * 3)
            ).all()
        )
        for order in candidates:
            if checked >= limit:
                break
            if ensure_utc(order.updated_at) < since:
                continue
            cache_key = f"alipay:cancelled_reconcile:{order_type}:{order.id}"
            if app_cache.get(cache_key) is not None:
                continue
            checked += 1
            out_trade_no = alipay_service.build_out_trade_no(
                order_type, order.id, order.created_at
            )
            try:
                query_res = client.query_trade(out_trade_no=out_trade_no)
            except AlipayError as exc:
                logger.warning(
                    "Cancelled-order reconciliation query failed for %s #%s: %s",
                    order_type,
                    order.id,
                    exc.detail,
                )
                app_cache.set(cache_key, "retry", ttl=300.0, use_redis=False)
                continue

            if query_res.exists and query_res.paid:
                if query_res.total_amount_cents != int(order.price_cents):
                    logger.error(
                        "Cancelled-order reconciliation amount mismatch (%s #%s): expected=%s actual=%s",
                        order_type,
                        order.id,
                        order.price_cents,
                        query_res.total_amount_cents,
                    )
                    app_cache.set(cache_key, "mismatch", ttl=1800.0, use_redis=False)
                    continue
                payment_ref = query_res.trade_no or out_trade_no
                outcome = refund_late_payment_for_expired_order(
                    db,
                    order_type,  # type: ignore[arg-type]
                    order,
                    payment_reference=payment_ref,
                )
                if outcome is not None:
                    refunded_count += 1
                app_cache.set(cache_key, "handled", ttl=1800.0, use_redis=False)
            elif not query_res.exists or query_res.trade_status == "TRADE_CLOSED":
                app_cache.set(cache_key, "closed", ttl=1800.0, use_redis=False)
            else:
                app_cache.set(cache_key, "wait", ttl=300.0, use_redis=False)
    return refunded_count


def auto_refund_price_changed_game_order(
    db: Session, order: GameOrder
) -> RefundOutcome | None:
    """游戏订单因 Steam 涨价中止自动采购时，自动触发支付宝原路全额退款。

    仅在同时满足以下条件时触发：
    - 开启 ``ALIPAY_AUTO_REFUND_ON_PRICE_CHANGE``；
    - 支付宝模式已启用且订单金额 > 0；
    - 订单仍为 ``paid`` 且 ``purchase_status`` 确认为 ``failed``（绝未扣 Steam 钱包）。
    退款调用失败时自动持久化 ``refund_tasks`` 交由后台指数退避重试，并返回 None。
    """

    if not config.ALIPAY_AUTO_REFUND_ON_PRICE_CHANGE:
        return None
    if not alipay_service.is_alipay_enabled():
        return None
    if order.status != GameOrderStatus.PAID.value:
        return None
    if order.purchase_status != GamePurchaseStatus.FAILED.value:
        return None
    if int(order.price_cents or 0) <= 0:
        return None

    try:
        return refund_order(
            db,
            "game",
            order,
            reason=_DEFAULT_PRICE_CHANGE_REFUND_REASON,
            offline=False,
            force=False,
        )
    except (AlipayError, AppError) as exc:
        logger.warning(
            "Auto-refund after Steam price change failed for game order #%s: %s",
            order.id,
            exc.detail,
        )
        return None
    except Exception:  # noqa: BLE001
        logger.exception(
            "Unexpected error during auto-refund for game order #%s", order.id
        )
        return None


def refund_late_payment_for_expired_order(
    db: Session,
    order_type: OrderType,
    order: GameOrder | AwardOrder,
    *,
    payment_reference: str,
) -> RefundOutcome | None:
    """订单已超时/取消后才收到支付宝付款成功通知时的兜底原路退款（失败自动入队重试）。"""

    if not alipay_service.is_alipay_enabled():
        return None
    if int(order.price_cents or 0) <= 0:
        return None
    try:
        return refund_order(
            db,
            order_type,
            order,
            reason=_DEFAULT_LATE_PAYMENT_REFUND_REASON,
            offline=False,
            force=True,
            payment_reference=payment_reference,
            allow_resume_refunding=True,
        )
    except (AlipayError, AppError) as exc:
        logger.warning(
            "Auto-refund for late payment on %s order #%s failed (queued for retry): %s",
            order_type,
            order.id,
            exc.detail,
        )
        return None
    except Exception:  # noqa: BLE001
        logger.exception(
            "Unexpected error auto-refunding late payment for %s order #%s (queued for retry)",
            order_type,
            order.id,
        )
        return None


def _load_local_order_for_out_trade_no(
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


def reconcile_alipay_bill_for_date(
    db: Session, bill_date: str
) -> BillReconciliationSummary:
    """T+1 支付宝日账单自动对账：交叉核对支付宝收款/退款明细与本地订单流水并写入审计与告警。"""

    metrics_registry.record_payment_event("bill_reconcile_runs")
    client = alipay_service.get_alipay_client()
    bill_info = client.query_bill_download_url(bill_date, bill_type="trade")
    if not bill_info.available or not bill_info.download_url:
        logger.info("Alipay T+1 bill not available for %s (%s)", bill_date, bill_info.sub_code or bill_info.code)
        return BillReconciliationSummary(
            bill_date=bill_date,
            bill_available=False,
            total_bill_records=0,
            matched_count=0,
            discrepancy_count=0,
            discrepancies=(),
        )

    records = alipay_service.download_and_parse_bill_csv(bill_info.download_url)
    discrepancies: list[BillReconciliationDiscrepancy] = []
    matched_count = 0
    seen_trade_out_trade_nos: set[str] = set()

    for rec in records:
        parsed = alipay_service.parse_out_trade_no(rec.out_trade_no)
        if parsed is None:
            continue
        loaded = _load_local_order_for_out_trade_no(db, rec.out_trade_no)
        if loaded is None:
            discrepancies.append(
                BillReconciliationDiscrepancy(
                    kind="bill_order_not_found",
                    out_trade_no=rec.out_trade_no,
                    order_type=parsed[0],
                    order_id=parsed[1],
                    alipay_amount_cents=rec.amount_cents,
                    local_amount_cents=None,
                    detail=f"Alipay {rec.biz_type} record has no matching local order",
                )
            )
            continue

        order_type, order = loaded
        if rec.biz_type == "trade":
            seen_trade_out_trade_nos.add(rec.out_trade_no)
            if order.status in (
                GameOrderStatus.PENDING_PAYMENT.value,
                GameOrderStatus.CANCELLED.value,
                AwardOrderStatus.PENDING_PAYMENT.value,
                AwardOrderStatus.CANCELLED.value,
            ):
                discrepancies.append(
                    BillReconciliationDiscrepancy(
                        kind="alipay_paid_local_unpaid",
                        out_trade_no=rec.out_trade_no,
                        order_type=order_type,
                        order_id=order.id,
                        alipay_amount_cents=rec.amount_cents,
                        local_amount_cents=int(order.price_cents or 0),
                        detail=f"Alipay settled payment but local order status is {order.status}",
                    )
                )
                continue
            if rec.amount_cents != int(order.price_cents or 0):
                discrepancies.append(
                    BillReconciliationDiscrepancy(
                        kind="trade_amount_mismatch",
                        out_trade_no=rec.out_trade_no,
                        order_type=order_type,
                        order_id=order.id,
                        alipay_amount_cents=rec.amount_cents,
                        local_amount_cents=int(order.price_cents or 0),
                        detail="Alipay settled trade amount differs from local order price_cents",
                    )
                )
                continue
            matched_count += 1
        else:
            # refund row
            if order.status not in (
                GameOrderStatus.REFUNDED.value,
                AwardOrderStatus.REFUNDED.value,
            ):
                discrepancies.append(
                    BillReconciliationDiscrepancy(
                        kind="alipay_refunded_local_not_refunded",
                        out_trade_no=rec.out_trade_no,
                        order_type=order_type,
                        order_id=order.id,
                        alipay_amount_cents=rec.amount_cents,
                        local_amount_cents=order.refunded_cents,
                        detail=f"Alipay settled refund but local order status is {order.status}",
                    )
                )
                continue
            if order.refunded_cents is not None and rec.amount_cents != int(order.refunded_cents):
                discrepancies.append(
                    BillReconciliationDiscrepancy(
                        kind="refund_amount_mismatch",
                        out_trade_no=rec.out_trade_no,
                        order_type=order_type,
                        order_id=order.id,
                        alipay_amount_cents=rec.amount_cents,
                        local_amount_cents=int(order.refunded_cents),
                        detail="Alipay settled refund amount differs from local refunded_cents",
                    )
                )
                continue
            matched_count += 1

    # 反向检查：该北京自然日内本地已入账的订单是否缺失于支付宝交易账单（短款排查）。
    # SQL 侧按 paid_at 窗口（±1 天冗余兼容 SQLite/Postgres 时区存储）分页扫描，避免加载全量历史。
    day_start_bj = datetime.strptime(bill_date, "%Y-%m-%d").replace(tzinfo=_BEIJING_TZ)
    day_start_utc = day_start_bj.astimezone(timezone.utc)
    day_end_utc = (day_start_bj + timedelta(days=1)).astimezone(timezone.utc)
    sql_window_start = day_start_utc - timedelta(days=1)
    sql_window_end = day_end_utc + timedelta(days=1)
    paid_statuses_game = (
        GameOrderStatus.PAID.value,
        GameOrderStatus.GIFTED.value,
        GameOrderStatus.REFUNDING.value,
        GameOrderStatus.REFUNDED.value,
    )
    paid_statuses_award = (
        AwardOrderStatus.PAID.value,
        AwardOrderStatus.DELIVERING.value,
        AwardOrderStatus.DELIVERED.value,
        AwardOrderStatus.PARTIALLY_DELIVERED.value,
        AwardOrderStatus.FAILED.value,
        AwardOrderStatus.REFUNDING.value,
        AwardOrderStatus.REFUNDED.value,
    )
    page_size = 500
    for order_type, model, statuses in (
        ("game", GameOrder, paid_statuses_game),
        ("award", AwardOrder, paid_statuses_award),
    ):
        last_id = 0
        while True:
            local_orders = list(
                db.scalars(
                    select(model)
                    .where(
                        model.id > last_id,
                        model.status.in_(statuses),
                        model.price_cents > 0,
                        model.paid_at.is_not(None),
                        model.paid_at >= sql_window_start,
                        model.paid_at <= sql_window_end,
                    )
                    .order_by(model.id)
                    .limit(page_size)
                ).all()
            )
            if not local_orders:
                break
            last_id = local_orders[-1].id
            for order in local_orders:
                paid_at_utc = ensure_utc(order.paid_at)
                if not (day_start_utc <= paid_at_utc < day_end_utc):
                    continue
                out_trade_no = alipay_service.build_out_trade_no(
                    order_type, order.id, order.created_at  # type: ignore[arg-type]
                )
                if out_trade_no not in seen_trade_out_trade_nos:
                    discrepancies.append(
                        BillReconciliationDiscrepancy(
                            kind="local_paid_missing_in_bill",
                            out_trade_no=out_trade_no,
                            order_type=order_type,
                            order_id=order.id,
                            alipay_amount_cents=None,
                            local_amount_cents=int(order.price_cents or 0),
                            detail=f"Local order paid on {bill_date} is missing from Alipay trade bill",
                        )
                    )
            if len(local_orders) < page_size:
                break

    for disc in discrepancies:
        record_payment_audit(
            db,
            event_type=f"bill_reconcile:{disc.kind}",
            order_type=disc.order_type,
            order_id=disc.order_id,
            out_trade_no=disc.out_trade_no,
            amount_cents=disc.alipay_amount_cents or disc.local_amount_cents,
            detail=f"bill_date={bill_date}; {disc.detail}",
            commit=False,
        )
    if discrepancies:
        db.commit()
        metrics_registry.record_payment_event(
            "bill_reconcile_discrepancies", count=len(discrepancies)
        )
        emit_payment_alert(
            "bill_reconcile_discrepancies",
            f"Alipay T+1 bill reconciliation for {bill_date} found {len(discrepancies)} discrepancy(ies)",
            bill_date=bill_date,
            discrepancy_count=len(discrepancies),
        )
    else:
        record_payment_audit(
            db,
            event_type="bill_reconcile:ok",
            detail=f"bill_date={bill_date}; records={len(records)}; matched={matched_count}",
            commit=True,
        )

    return BillReconciliationSummary(
        bill_date=bill_date,
        bill_available=True,
        total_bill_records=len(records),
        matched_count=matched_count,
        discrepancy_count=len(discrepancies),
        discrepancies=tuple(discrepancies),
    )
