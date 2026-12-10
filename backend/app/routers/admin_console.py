"""管理后台控制台接口（管理员 Bearer Token 鉴权）：登录、功能开关与领域事件审计。"""

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.infra import redis_store as cache
from app.core import config
from app.infra.mail import accounts as mail_accounts
from app.infra import maintenance
from app.domains.payments import lifecycle as payment_lifecycle
from app.core.database import get_db
from app.core.dependencies import admin_auth_service, get_current_admin
from app.domains.account.features import (
    get_feature_definition,
    list_feature_states,
    set_feature_enabled,
)
from app.framework.refresh import refresh_coordinator
from app.core.models import AdminUser, AwardOrder, GameOrder, PaymentAuditLog
from app.core.schemas import (
    AdminOut,
    AdminRefundOut,
    AdminRefundRequest,
    BillReconcileDiscrepancyOut,
    BillReconcileOut,
    BillReconcileRequest,
    Credentials,
    FeatureListOut,
    FeatureOut,
    FeatureUpdateIn,
    MailStatusOut,
    PaymentAuditLogOut,
    RefundBreakdownOut,
    TokenOut,
)

router = APIRouter(prefix="/admin", tags=["admin"])


@router.post("/login", response_model=TokenOut)
def admin_login(payload: Credentials, db: Session = Depends(get_db)) -> TokenOut:
    admin = admin_auth_service.authenticate_credentials(
        db, payload.username, payload.password
    )
    raw_token, expires_at = admin_auth_service.issue_token(db, admin.id)
    return TokenOut(access_token=raw_token, expires_at=expires_at)


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
def admin_logout(
    current_admin: AdminUser = Depends(get_current_admin),
    db: Session = Depends(get_db),
) -> Response:
    admin_auth_service.revoke_token(db, current_admin.id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/me", response_model=AdminOut)
def admin_me(current_admin: AdminUser = Depends(get_current_admin)) -> AdminUser:
    return current_admin


@router.get("/features", response_model=FeatureListOut)
def admin_features(
    _current_admin: AdminUser = Depends(get_current_admin),
    db: Session = Depends(get_db),
) -> FeatureListOut:
    return FeatureListOut(
        features=[FeatureOut(**state) for state in list_feature_states(db)]
    )


@router.patch("/features/{key}", response_model=FeatureOut)
def admin_update_feature(
    key: str,
    payload: FeatureUpdateIn,
    current_admin: AdminUser = Depends(get_current_admin),
    db: Session = Depends(get_db),
) -> FeatureOut:
    definition = get_feature_definition(key)
    if definition is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Unknown feature: {key}",
        )

    row = set_feature_enabled(db, key, payload.enabled, current_admin.id)
    return FeatureOut(
        key=definition.key,
        name=definition.name,
        description=definition.description,
        enabled=bool(row.enabled),
        updated_at=row.updated_at,
        updated_by=current_admin.username,
    )


@router.get("/events")
def admin_events(
    limit: int = Query(default=20, ge=1, le=100),
    _current_admin: AdminUser = Depends(get_current_admin),
) -> dict[str, object]:
    """Kafka worker 写入 Redis 的最近领域事件，用于基础设施联调与审计。"""

    summary = cache.event_summary(limit=limit)
    return {
        "redis_configured": cache.configured(),
        "counts": summary["counts"],
        "last": summary["last"],
        "recent": summary["recent"],
    }


@router.get("/mail/status", response_model=MailStatusOut)
def admin_mail_status(
    _current_admin: AdminUser = Depends(get_current_admin),
    db: Session = Depends(get_db),
) -> MailStatusOut:
    """查看脱敏后的发信邮箱、服务账号邮箱映射与当日发信计数。"""

    return MailStatusOut(**mail_accounts.mailbox_status_snapshot(db))


class CacheRefreshRequest(BaseModel):
    target: str = "all"


@router.get("/cache/status")
def admin_cache_status(
    category: str | None = Query(default=None),
    _current_admin: AdminUser = Depends(get_current_admin),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    """查看 L3 持久化快照的新鲜度、脏标记、错误退避与当前调度配置。"""

    overview = refresh_coordinator.status_overview(category=category, db=db)
    return {
        **overview,
        "schedule": {
            "daily_refresh_hour": config.STEAM_DAILY_REFRESH_HOUR,
            "daily_refresh_timezone": config.STEAM_DAILY_REFRESH_TIMEZONE,
            "featured_ttl_seconds": config.STEAM_FEATURED_CACHE_TTL_SECONDS,
            "balance_ttl_seconds": config.STEAM_SERVICE_BALANCE_CACHE_TTL_SECONDS,
            "balance_dirty_interval_seconds": config.STEAM_SERVICE_BALANCE_DIRTY_INTERVAL_SECONDS,
            "points_ttl_seconds": config.STEAM_AWARD_POINTS_CACHE_TTL_SECONDS,
            "points_dirty_interval_seconds": config.STEAM_AWARD_POINTS_DIRTY_INTERVAL_SECONDS,
            "order_tight_balance_ratio": config.STEAM_ORDER_TIGHT_BALANCE_RATIO,
            "service_friend_ttl_seconds": config.STEAM_SERVICE_FRIEND_CACHE_TTL_SECONDS,
            "service_friend_active_ttl_seconds": config.STEAM_SERVICE_FRIEND_ACTIVE_TTL_SECONDS,
        },
    }


@router.post("/cache/refresh")
def admin_cache_refresh(
    payload: CacheRefreshRequest | None = None,
    _current_admin: AdminUser = Depends(get_current_admin),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    """管理端手动触发指定类别的缓存刷新（带冷却保护）。"""

    target = payload.target if payload is not None else "all"
    try:
        return maintenance.trigger_manual_cache_refresh(db, target=target)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc


@router.post(
    "/orders/{order_type}/{order_id}/refund",
    response_model=AdminRefundOut,
)
def admin_refund_order(
    order_type: Literal["game", "award"],
    order_id: int,
    payload: AdminRefundRequest | None = None,
    current_admin: AdminUser = Depends(get_current_admin),
    db: Session = Depends(get_db),
) -> AdminRefundOut:
    """管理端对未交付的已支付订单发起支付宝原路退款或线下退款记账并释放预扣。"""

    order: GameOrder | AwardOrder | None = (
        db.get(GameOrder, order_id)
        if order_type == "game"
        else db.get(AwardOrder, order_id)
    )
    if order is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Order not found",
        )

    req = payload or AdminRefundRequest()
    reason = req.reason or (
        None
        if (order_type == "award" and order.status == "partially_delivered" and req.force)
        else f"管理员 {current_admin.username} 审核退款"
    )
    outcome = payment_lifecycle.refund_order(
        db,
        order_type,
        order,
        reason=reason,
        offline=req.offline,
        force=req.force,
        refund_amount_cents=req.refund_amount_cents,
        operator=f"admin:{current_admin.username}",
        voucher=req.voucher,
    )
    breakdown_out = (
        RefundBreakdownOut(
            order_price_cents=outcome.refund_breakdown.order_price_cents,
            requested_refund_cents=outcome.refund_breakdown.requested_refund_cents,
            is_partial=outcome.refund_breakdown.is_partial,
            delivered_items=outcome.refund_breakdown.delivered_items,
            undelivered_items=outcome.refund_breakdown.undelivered_items,
            delivered_points=outcome.refund_breakdown.delivered_points,
            undelivered_points=outcome.refund_breakdown.undelivered_points,
        )
        if outcome.refund_breakdown is not None
        else None
    )
    return AdminRefundOut(
        order_type=outcome.order_type,
        order_id=outcome.order_id,
        order_status=outcome.order_status,
        refund_reference=outcome.refund_reference,
        refunded_cents=outcome.refunded_cents,
        refund_reason=outcome.refund_reason,
        alipay_refunded=outcome.alipay_refunded,
        already_refunded=outcome.already_refunded,
        refund_breakdown=breakdown_out,
        message=outcome.message,
    )


@router.get("/payments/audit-logs", response_model=list[PaymentAuditLogOut])
def list_payment_audit_logs(
    event_type: str | None = Query(default=None, max_length=64),
    order_type: Literal["game", "award"] | None = Query(default=None),
    order_id: int | None = Query(default=None, gt=0),
    limit: int = Query(default=50, ge=1, le=200),
    _current_admin: AdminUser = Depends(get_current_admin),
    db: Session = Depends(get_db),
) -> list[PaymentAuditLog]:
    """管理端查询支付与退款审计日志（验签/金额异常、退款操作、账单对账差错）。"""

    stmt = select(PaymentAuditLog).order_by(PaymentAuditLog.id.desc())
    if event_type:
        stmt = stmt.where(PaymentAuditLog.event_type == event_type.strip())
    if order_type:
        stmt = stmt.where(PaymentAuditLog.order_type == order_type)
    if order_id is not None:
        stmt = stmt.where(PaymentAuditLog.order_id == order_id)
    return list(db.scalars(stmt.limit(limit)).all())


@router.post("/payments/reconcile-bill", response_model=BillReconcileOut)
def admin_reconcile_alipay_bill(
    payload: BillReconcileRequest,
    _current_admin: AdminUser = Depends(get_current_admin),
    db: Session = Depends(get_db),
) -> BillReconcileOut:
    """管理端手动触发指定日期的支付宝 T+1 账单下载与流水核对。"""

    summary = payment_lifecycle.reconcile_alipay_bill_for_date(db, payload.bill_date)
    return BillReconcileOut(
        bill_date=summary.bill_date,
        bill_available=summary.bill_available,
        total_bill_records=summary.total_bill_records,
        matched_count=summary.matched_count,
        discrepancy_count=summary.discrepancy_count,
        discrepancies=[
            BillReconcileDiscrepancyOut(
                kind=d.kind,
                out_trade_no=d.out_trade_no,
                order_type=d.order_type,
                order_id=d.order_id,
                alipay_amount_cents=d.alipay_amount_cents,
                local_amount_cents=d.local_amount_cents,
                detail=d.detail,
            )
            for d in summary.discrepancies
        ],
    )
