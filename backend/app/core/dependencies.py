from fastapi import Depends, Security
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.framework.auth import TokenAuthService
from app.core.models import AdminToken, AdminUser, Token, User

_bearer_scheme = HTTPBearer(auto_error=False)

user_auth_service = TokenAuthService(
    principal_model=User,
    token_model=Token,
    owner_id_attr="user_id",
    cache_prefix="user",
    unauthorized_detail="Invalid or expired authentication token",
    bad_credentials_detail="Incorrect username or password",
)

admin_auth_service = TokenAuthService(
    principal_model=AdminUser,
    token_model=AdminToken,
    owner_id_attr="admin_id",
    cache_prefix="admin",
    unauthorized_detail="Invalid or expired admin token",
    bad_credentials_detail="Incorrect admin username or password",
)


def get_current_user(
    credentials: HTTPAuthorizationCredentials | None = Security(_bearer_scheme),
    db: Session = Depends(get_db),
) -> User:
    return user_auth_service.resolve_principal(credentials, db)


def get_optional_user(
    credentials: HTTPAuthorizationCredentials | None = Security(_bearer_scheme),
    db: Session = Depends(get_db),
) -> User | None:
    """可选用户鉴权：未携带凭证时返回 None；携带无效/过期凭证仍返回 401。"""
    if credentials is None:
        return None
    return user_auth_service.resolve_principal(credentials, db)


def get_current_admin(
    credentials: HTTPAuthorizationCredentials | None = Security(_bearer_scheme),
    db: Session = Depends(get_db),
) -> AdminUser:
    """管理后台鉴权；站点用户 Token 不属于 admin_tokens，因此会返回 401。"""
    return admin_auth_service.resolve_principal(credentials, db)
