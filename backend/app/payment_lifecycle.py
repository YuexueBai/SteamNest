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

from dataclasses import dataclass
from datetime import timedelta
import logging

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app import alipay_service, award_service, config, events, service_accounts
from app.alipay_service import AlipayError, OrderType
from app.database import SessionLocal
from app.domain_types import (
    AwardOrderStatus,
    GameOrderStatus,
    GamePurchaseStatus,
    RefundTaskStatus,
)
from app.framework.cache import app_cache
from app.framework.contracts import AppError
from app.models import AwardOrder, GameOrder, RefundTask
from app.security import ensure_utc, utc_now

logger = logging.getLogger(__name__)

_DEFAULT_PRICE_CHANGE_REFUND_REASON = "Steam 商店价格已变动（折扣结束），系统已中止采购并自动原路退款"
_DEFAULT_LATE_PAYMENT_REFUND_REASON = "订单已超时关闭，支付宝晚到付款已自动原路退款"
_DEFAULT_ADMIN_REFUND_REASON = "管理员审核原路退款"
_MAX_RETRY_BACKOFF_SECONDS = 3600.0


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


def close_alipay_trade_best_effort(
    order_type: OrderType,
    order: GameOrder | AwardOrder,
    *,
    reason: str = "cancelled",
) -> bool:
    """取消或超时关闭未支付订单时，尽力关闭支付宝侧待付款交易。

    网络异常或交易尚未在支付宝创建时只记日志不阻断本地取消，防止主流程受外部抖动影响。
    返回 True 表示支付宝侧已明确关闭该交易。
    """

    if not config.ALIPAY_CLOSE_ON_CANCEL:
        return False
    if not alipay_service.is_alipay_enabled():
        return False
    if int(order.price_cents or 0) <= 0:
        return False

    out_trade_no = alipay_service.build_out_trade_no(
        order_type, order.id, order.created_at
    )
    try:
        client = alipay_service.get_alipay_client()
        result = client.close_trade(out_trade_no=out_trade_no)
        if result.closed:
            logger.info(
                "Closed Alipay trade %s on %s (%s #%s)",
                out_trade_no,
                reason,
                order_type,
                order.id,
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
        logger.warning(
            "Best-effort Alipay close failed for %s (%s #%s): %s",
            out_trade_no,
            order_type,
            order.id,
            exc.detail,
        )
        return False
    except Exception:  # noqa: BLE001
        logger.exception(
            "Unexpected error closing Alipay trade %s (%s #%s)",
            out_trade_no,
            order_type,
            order.id,
        )
        return False


def _validate_refundable(
    order_type: OrderType,
    order: GameOrder | AwardOrder,
    *,
    force: bool,
    allow_resume_refunding: bool = False,
) -> bool:
    """校验订单是否允许退款。返回 True 表示已处于 refunded 幂等终态。"""

    if order_type == "game":
        assert isinstance(order, GameOrder)
        if order.status == GameOrderStatus.REFUNDED.value:
            return True
        if order.status == GameOrderStatus.REFUNDING.value:
            if allow_resume_refunding:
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
    return False


def _deterministic_out_request_no(
    order_type: OrderType, order: GameOrder | AwardOrder
) -> str:
    existing = (order.refund_reference or "").strip()
    if existing and existing != "offline":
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
                logger.critical(
                    "Refund task exhausted after %s attempts for %s order #%s "
                    "(out_trade_no=%s out_request_no=%s last_error=%s)",
                    task.attempts,
                    order_type,
                    order.id,
                    out_trade_no,
                    out_request_no,
                    task.last_error,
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
) -> RefundOutcome:
    """对已支付订单执行原路退款（或线下人工退款记账），并释放预扣资源。

    - ``offline=False``（默认）：先原子进入 ``refunding``，再调用支付宝 ``alipay.trade.refund``；
      若 ``fund_change=N`` 则调用 ``alipay.trade.fastpay.refund.query`` 复核确认；
      外部调用失败或未确认时保留 ``refunding`` 并写入 ``refund_tasks`` 供后台指数退避重试。
    - ``offline=True``：用于已在支付宝商户后台人工退款后的本地状态闭环与预扣余额释放。
    """

    amount_cents = int(order.price_cents or 0)
    clean_reason = (reason or _DEFAULT_ADMIN_REFUND_REASON).strip()[:256]
    out_trade_no = alipay_service.build_out_trade_no(
        order_type, order.id, order.created_at
    )
    out_request_no = _deterministic_out_request_no(order_type, order)

    # 若管理员/CLI 对此前已失败（attempts > 0）或超过在途租约窗口的 refunding 订单手动重试，
    # 或显式传 force=True，允许续跑同一幂等退款单号；仍在途（attempts == 0 且租约未到期）则拒绝并发重入。
    effective_resume = allow_resume_refunding or force
    if not effective_resume and order.status in (
        GameOrderStatus.REFUNDING.value,
        AwardOrderStatus.REFUNDING.value,
    ):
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
            effective_resume = True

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
        return RefundOutcome(
            order_type=order_type,
            order_id=order.id,
            order_status=order.status,
            refund_reference=order.refund_reference,
            refunded_cents=int(order.refunded_cents or order.price_cents or 0),
            refund_reason=order.refund_reason,
            alipay_refunded=bool(
                order.refund_reference and order.refund_reference != "offline"
            ),
            already_refunded=True,
            message="订单已退款。",
        )

    alipay_refunded = False
    actual_refunded_cents = amount_cents

    if not offline and amount_cents > 0:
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
                if (
                    refund_res.refund_fee_cents is not None
                    and refund_res.refund_fee_cents > 0
                ):
                    actual_refunded_cents = refund_res.refund_fee_cents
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
                if (
                    query_res.refund_amount_cents is not None
                    and query_res.refund_amount_cents > 0
                ):
                    actual_refunded_cents = query_res.refund_amount_cents
        except Exception as exc:
            error_text = exc.detail if isinstance(exc, AppError) else f"{type(exc).__name__}: {exc}"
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
            raise

    now = utc_now()
    final_refund_ref = out_request_no if alipay_refunded else "offline"
    clean_pay_ref = (payment_reference or "").strip()[:128] or None

    if order_type == "game":
        assert isinstance(order, GameOrder)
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
            "error": func.coalesce(GameOrder.error, clean_reason[:500]),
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
            logger.critical(
                "Refund finalized for game order #%s (ref=%s) but order status diverged to %s; "
                "refusing to overwrite state",
                order.id,
                final_refund_ref,
                order.status,
            )
            raise AppError(
                "Order state changed while finalizing refund; manual reconciliation required",
                status_code=409,
                code="refund_delivery_conflict",
            )
        _mark_refund_task_succeeded(db, "game", order.id, now)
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
    else:
        assert isinstance(order, AwardOrder)
        award_values: dict[str, object] = {
            "status": AwardOrderStatus.REFUNDED.value,
            "delivery_lease_token": None,
            "refund_reference": final_refund_ref,
            "refunded_cents": actual_refunded_cents,
            "refunded_at": now,
            "refund_reason": clean_reason,
            "expires_at": None,
            "updated_at": now,
            "error": func.coalesce(AwardOrder.error, clean_reason[:500]),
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
            logger.critical(
                "Refund finalized for award order #%s (ref=%s) but order status diverged to %s; "
                "refusing to overwrite state",
                order.id,
                final_refund_ref,
                order.status,
            )
            raise AppError(
                "Order state changed while finalizing refund; manual reconciliation required",
                status_code=409,
                code="refund_delivery_conflict",
            )
        _mark_refund_task_succeeded(db, "award", order.id, now)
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

    message = (
        "支付宝原路退款成功，订单已关闭并释放预扣。"
        if alipay_refunded
        else "已标记为线下人工退款，订单已关闭并释放预扣。"
    )
    logger.info(
        "Refunded %s order #%s (cents=%s alipay=%s ref=%s reason=%s)",
        order_type,
        order.id,
        actual_refunded_cents,
        alipay_refunded,
        order.refund_reference,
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
            existing = db.scalar(
                select(RefundTask).where(
                    RefundTask.order_type == order_type,
                    RefundTask.order_id == order.id,
                )
            )
            if existing is not None and existing.status in (
                RefundTaskStatus.PENDING.value,
                RefundTaskStatus.EXHAUSTED.value,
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
