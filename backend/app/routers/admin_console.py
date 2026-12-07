"""管理后台控制台接口（管理员 Bearer Token 鉴权）：登录、功能开关与领域事件审计。"""

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app import cache, config, mail_accounts, maintenance, payment_lifecycle
from app.database import get_db
from app.dependencies import admin_auth_service, get_current_admin
from app.features import (
    get_feature_definition,
    list_feature_states,
    set_feature_enabled,
)
from app.framework.refresh import refresh_coordinator
from app.models import AdminUser, AwardOrder, GameOrder
from app.schemas import (
    AdminOut,
    AdminRefundOut,
    AdminRefundRequest,
    Credentials,
    FeatureListOut,
    FeatureOut,
    FeatureUpdateIn,
    MailStatusOut,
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
    reason = req.reason or f"管理员 {current_admin.username} 审核退款"
    outcome = payment_lifecycle.refund_order(
        db,
        order_type,
        order,
        reason=reason,
        offline=req.offline,
        force=req.force,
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
        message=outcome.message,
    )
