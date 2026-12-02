from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import events
from app.database import get_db
from app.dependencies import get_current_user, user_auth_service
from app.models import SteamAccount, User
from app.schemas import Credentials, SteamAccountOut, TokenOut, UserOut
from app.security import hash_password

router = APIRouter(prefix="/auth", tags=["auth"])


@router.post("/register", response_model=UserOut, status_code=status.HTTP_201_CREATED)
def register(payload: Credentials, db: Session = Depends(get_db)) -> User:
    existing = db.scalar(select(User).where(User.username == payload.username))
    if existing is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="Username already exists"
        )

    user = User(
        username=payload.username,
        password_hash=hash_password(payload.password),
    )
    db.add(user)
    try:
        db.commit()
    except IntegrityError:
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
    user = user_auth_service.authenticate_credentials(
        db, payload.username, payload.password
    )
    raw_token, expires_at = user_auth_service.issue_token(db, user.id)
    events.publish_event(events.USER_LOGGED_IN, {"user_id": user.id}, key=user.id)
    return TokenOut(access_token=raw_token, expires_at=expires_at)


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
def logout(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    user_auth_service.revoke_token(db, current_user.id)
    events.publish_event(
        events.USER_LOGGED_OUT, {"user_id": current_user.id}, key=current_user.id
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/me", response_model=UserOut)
def me(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> UserOut:
    binding = db.get(SteamAccount, current_user.id)
    return UserOut(
        id=current_user.id,
        username=current_user.username,
        steam_account=SteamAccountOut.model_validate(binding) if binding is not None else None,
    )
