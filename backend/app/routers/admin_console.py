"""管理后台接口（需求 9）：管理员登录与付费服务功能开关。

管理员账号使用独立的 admin_users 表，由运维通过 ``python -m app.admin_cli``
在数据库预先创建，不提供任何 HTTP 注册或管理员管理入口。

注意：``app/routers/admin.py`` 是需求 10 的社区奖励定价管理（X-Admin-Token），
本模块是需求 9 的正式管理后台，两者路径前缀不同但都位于 /admin 下。
"""

from datetime import timedelta

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from app import cache
from app.config import ACCESS_TOKEN_EXPIRE_DAYS
from app.database import get_db
from app.dependencies import get_current_admin
from app.features import (
    get_feature_definition,
    list_feature_states,
    set_feature_enabled,
)
from app.models import AdminToken, AdminUser
from app.schemas import (
    AdminOut,
    Credentials,
    FeatureListOut,
    FeatureOut,
    FeatureUpdateIn,
    TokenOut,
)
from app.security import (
    create_access_token,
    hash_token,
    utc_now,
    verify_password,
)

router = APIRouter(prefix="/admin", tags=["admin"])


@router.post("/login", response_model=TokenOut)
def admin_login(payload: Credentials, db: Session = Depends(get_db)) -> TokenOut:
    admin = db.scalar(select(AdminUser).where(AdminUser.username == payload.username))
    if admin is None or not verify_password(payload.password, admin.password_hash):
        # 用户名不存在与密码错误使用同一响应，避免枚举管理员账号。
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect admin username or password",
            headers={"WWW-Authenticate": "Bearer"},
        )

    raw_token = create_access_token()
    now = utc_now()
    expires_at = now + timedelta(days=ACCESS_TOKEN_EXPIRE_DAYS)

    # 每个管理员只保留一个有效 Token；重复登录使旧 Token 立即失效。
    statement = sqlite_insert(AdminToken).values(
        admin_id=admin.id,
        token_hash=hash_token(raw_token),
        expires_at=expires_at,
        created_at=now,
    )
    statement = statement.on_conflict_do_update(
        index_elements=[AdminToken.admin_id],
        set_={
            "token_hash": statement.excluded.token_hash,
            "expires_at": statement.excluded.expires_at,
            "created_at": statement.excluded.created_at,
        },
    )
    db.execute(statement)
    db.commit()

    return TokenOut(access_token=raw_token, expires_at=expires_at)


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
def admin_logout(
    current_admin: AdminUser = Depends(get_current_admin),
    db: Session = Depends(get_db),
) -> Response:
    token_row = db.get(AdminToken, current_admin.id)
    if token_row is not None:
        db.delete(token_row)
        db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/me", response_model=AdminOut)
def admin_me(current_admin: AdminUser = Depends(get_current_admin)) -> AdminUser:
    return current_admin


@router.get("/features", response_model=FeatureListOut)
def admin_features(
    _current_admin: AdminUser = Depends(get_current_admin),
    db: Session = Depends(get_db),
) -> FeatureListOut:
    return FeatureListOut(features=[FeatureOut(**state) for state in list_feature_states(db)])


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
