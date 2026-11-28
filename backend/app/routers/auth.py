from datetime import timedelta

from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import events
from app.config import ACCESS_TOKEN_EXPIRE_DAYS
from app.database import get_db
from app.dependencies import get_current_user
from app.models import Token, User
from app.schemas import Credentials, TokenOut, UserOut
from app.security import create_access_token, hash_password, hash_token, utc_now, verify_password

router = APIRouter(prefix="/auth", tags=["auth"])


@router.post("/register", response_model=UserOut, status_code=status.HTTP_201_CREATED)
def register(payload: Credentials, db: Session = Depends(get_db)) -> User:
    existing = db.scalar(select(User).where(User.username == payload.username))
    if existing is not None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Username already exists")

    user = User(
        username=payload.username,
        password_hash=hash_password(payload.password),
    )
    db.add(user)
    try:
        db.commit()
    except IntegrityError:
        # The UNIQUE constraint also protects against two simultaneous registrations.
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Username already exists",
        ) from None

    db.refresh(user)
    events.publish_event(events.USER_REGISTERED, {"user_id": user.id}, key=user.id)
    return user


@router.post("/login", response_model=TokenOut)
def login(payload: Credentials, db: Session = Depends(get_db)) -> TokenOut:
    user = db.scalar(select(User).where(User.username == payload.username))
    if user is None or not verify_password(payload.password, user.password_hash):
        # Same response for unknown username and incorrect password.
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect username or password",
            headers={"WWW-Authenticate": "Bearer"},
        )

    raw_token = create_access_token()
    now = utc_now()
    expires_at = now + timedelta(days=ACCESS_TOKEN_EXPIRE_DAYS)

    # SQLite upsert keeps the one-token-per-user rule atomic on repeated/concurrent logins.
    statement = sqlite_insert(Token).values(
        user_id=user.id,
        token_hash=hash_token(raw_token),
        expires_at=expires_at,
        created_at=now,
    )
    statement = statement.on_conflict_do_update(
        index_elements=[Token.user_id],
        set_={
            "token_hash": statement.excluded.token_hash,
            "expires_at": statement.excluded.expires_at,
            "created_at": statement.excluded.created_at,
        },
    )
    db.execute(statement)
    db.commit()

    events.publish_event(events.USER_LOGGED_IN, {"user_id": user.id}, key=user.id)

    # Only the raw token is returned once; the database stores its SHA-256 digest.
    return TokenOut(access_token=raw_token, expires_at=expires_at)


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
def logout(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    token_row = db.get(Token, current_user.id)
    if token_row is not None:
        db.delete(token_row)
        db.commit()
    events.publish_event(
        events.USER_LOGGED_OUT, {"user_id": current_user.id}, key=current_user.id
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/me", response_model=UserOut)
def me(current_user: User = Depends(get_current_user)) -> User:
    return current_user
