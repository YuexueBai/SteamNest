"""泛型单活 Token 鉴权框架（统一普通用户与管理后台鉴权）。

特性：
- 单一实现同时服务 `User/Token` 与 `AdminUser/AdminToken`
- 鉴权查库合并为单条 `JOIN`，并接入 `TieredCache` 短期缓存（登出/重登即时失效）
- 统一的 SQLite 原子单活 Token upsert
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Generic, TypeVar

from fastapi import HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from app.core.config import ACCESS_TOKEN_EXPIRE_DAYS
from app.framework.cache import app_cache
from app.core.security import (
    create_access_token,
    ensure_utc,
    hash_token,
    utc_now,
    verify_password,
)

PrincipalT = TypeVar("PrincipalT")
TokenT = TypeVar("TokenT")

_TOKEN_CACHE_TTL_SECONDS = 30.0


class TokenAuthService(Generic[PrincipalT, TokenT]):
    """封装单活 Bearer Token 的登录、鉴权、登出与短期缓存失效。"""

    def __init__(
        self,
        *,
        principal_model: type[PrincipalT],
        token_model: type[TokenT],
        owner_id_attr: str,
        cache_prefix: str,
        unauthorized_detail: str,
        bad_credentials_detail: str,
    ) -> None:
        self.principal_model = principal_model
        self.token_model = token_model
        self.owner_id_attr = owner_id_attr
        self.cache_prefix = cache_prefix
        self.unauthorized_detail = unauthorized_detail
        self.bad_credentials_detail = bad_credentials_detail

    def _cache_key(self, token_digest: str) -> str:
        return f"auth:{self.cache_prefix}:{token_digest}"

    def _owner_tag(self, owner_id: int) -> str:
        return f"auth:{self.cache_prefix}:owner:{owner_id}"

    def invalidate_owner(self, owner_id: int) -> None:
        app_cache.invalidate(tags=(self._owner_tag(owner_id),))

    def authenticate_credentials(
        self, db: Session, username: str, password: str
    ) -> PrincipalT:
        principal = db.scalar(
            select(self.principal_model).where(
                getattr(self.principal_model, "username") == username
            )
        )
        if principal is None or not verify_password(
            password, getattr(principal, "password_hash")
        ):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=self.bad_credentials_detail,
                headers={"WWW-Authenticate": "Bearer"},
            )
        return principal

    def issue_token(self, db: Session, owner_id: int) -> tuple[str, datetime]:
        raw_token = create_access_token()
        now = utc_now()
        expires_at = now + timedelta(days=ACCESS_TOKEN_EXPIRE_DAYS)
        owner_col = getattr(self.token_model, self.owner_id_attr)

        statement = sqlite_insert(self.token_model).values(
            **{
                self.owner_id_attr: owner_id,
                "token_hash": hash_token(raw_token),
                "expires_at": expires_at,
                "created_at": now,
            }
        )
        statement = statement.on_conflict_do_update(
            index_elements=[owner_col],
            set_={
                "token_hash": statement.excluded.token_hash,
                "expires_at": statement.excluded.expires_at,
                "created_at": statement.excluded.created_at,
            },
        )
        db.execute(statement)
        db.commit()
        self.invalidate_owner(owner_id)
        return raw_token, expires_at

    def revoke_token(self, db: Session, owner_id: int) -> None:
        token_row = db.get(self.token_model, owner_id)
        if token_row is not None:
            db.delete(token_row)
            db.commit()
        self.invalidate_owner(owner_id)

    def resolve_principal(
        self,
        credentials: HTTPAuthorizationCredentials | None,
        db: Session,
    ) -> PrincipalT:
        unauthorized = HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=self.unauthorized_detail,
            headers={"WWW-Authenticate": "Bearer"},
        )
        if credentials is None or credentials.scheme.lower() != "bearer":
            raise unauthorized

        digest = hash_token(credentials.credentials)
        cache_key = self._cache_key(digest)
        cached: dict[str, Any] | None = app_cache.get(cache_key)
        if cached is not None:
            if cached["expires_ts"] > utc_now().timestamp():
                return self.principal_model(
                    id=cached["id"],
                    username=cached["username"],
                    password_hash="",
                )
            app_cache.invalidate(cache_key)

        token_col = getattr(self.token_model, "token_hash")
        owner_col = getattr(self.token_model, self.owner_id_attr)
        id_col = getattr(self.principal_model, "id")

        row = db.execute(
            select(self.token_model, self.principal_model)
            .outerjoin(self.principal_model, id_col == owner_col)
            .where(token_col == digest)
        ).first()
        if row is None:
            raise unauthorized

        token_row, principal = row
        expires_at = ensure_utc(getattr(token_row, "expires_at"))
        if expires_at <= utc_now() or principal is None:
            db.delete(token_row)
            db.commit()
            raise unauthorized

        remaining = max(0.0, (expires_at - utc_now()).total_seconds())
        ttl = min(_TOKEN_CACHE_TTL_SECONDS, remaining)
        if ttl > 0:
            app_cache.set(
                cache_key,
                {
                    "id": getattr(principal, "id"),
                    "username": getattr(principal, "username"),
                    "expires_ts": expires_at.timestamp(),
                },
                ttl=ttl,
                tags=(self._owner_tag(getattr(principal, "id")),),
            )
        return principal
