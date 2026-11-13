from fastapi import Depends, HTTPException, Security, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import Token, User
from app.security import ensure_utc, hash_token, utc_now

_bearer_scheme = HTTPBearer(auto_error=False)


def get_current_user(
    credentials: HTTPAuthorizationCredentials | None = Security(_bearer_scheme),
    db: Session = Depends(get_db),
) -> User:
    unauthorized = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid or expired authentication token",
        headers={"WWW-Authenticate": "Bearer"},
    )

    if credentials is None or credentials.scheme.lower() != "bearer":
        raise unauthorized

    token_row = db.scalar(
        select(Token).where(Token.token_hash == hash_token(credentials.credentials))
    )
    if token_row is None:
        raise unauthorized

    if ensure_utc(token_row.expires_at) <= utc_now():
        db.delete(token_row)
        db.commit()
        raise unauthorized

    user = db.get(User, token_row.user_id)
    if user is None:
        # Defensive cleanup in case the database was modified outside the ORM.
        db.delete(token_row)
        db.commit()
        raise unauthorized

    return user
