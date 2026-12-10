from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core import config
from app.domains.account import email_verification
from app.infra import events
from app.core.database import get_db
from app.core.dependencies import get_current_user, user_auth_service
from app.core.domain_types import EmailVerificationPurpose
from app.framework.contracts import AppError
from app.core.models import SteamAccount, User
from app.core.schemas import (
    AuthConfigOut,
    Credentials,
    EmailCodeOut,
    EmailCodeRequest,
    RegisterRequest,
    SteamAccountOut,
    TokenOut,
    UserOut,
)
from app.core.security import hash_password, utc_now

router = APIRouter(prefix="/auth", tags=["auth"])


@router.get("/config", response_model=AuthConfigOut)
def auth_config() -> AuthConfigOut:
    """公开只读：返回注册邮箱验证配置，供前端动态渲染验证码交互。"""

    return AuthConfigOut(
        email_verification_required=config.AUTH_EMAIL_VERIFICATION_REQUIRED,
        code_length=email_verification.VERIFICATION_CODE_LENGTH,
        code_ttl_seconds=config.EMAIL_CODE_TTL_SECONDS,
        cooldown_seconds=config.EMAIL_CODE_COOLDOWN_SECONDS,
    )


@router.post("/register/email-code", response_model=EmailCodeOut)
def send_register_email_code(
    payload: EmailCodeRequest,
    request: Request,
    db: Session = Depends(get_db),
) -> EmailCodeOut:
    result = email_verification.send_register_verification_code(
        db,
        payload.email,
        request_ip=email_verification.extract_client_ip(request),
    )
    return EmailCodeOut(**result)


@router.post("/register", response_model=UserOut, status_code=status.HTTP_201_CREATED)
def register(payload: RegisterRequest, db: Session = Depends(get_db)) -> User:
    existing = db.scalar(select(User).where(User.username == payload.username))
    if existing is not None:
        raise AppError(
            "Username already exists",
            status_code=status.HTTP_409_CONFLICT,
            code="username_already_exists",
        )

    has_email = bool(payload.email)
    has_code = bool(payload.verification_code)
    verified_email: str | None = None
    verified_at = None

    if config.AUTH_EMAIL_VERIFICATION_REQUIRED:
        if not (has_email and has_code):
            raise AppError(
                "Email and verification code are required to register",
                status_code=status.HTTP_400_BAD_REQUEST,
                code="email_verification_required",
            )
    elif has_email != has_code:
        raise AppError(
            "Email and verification code must be provided together",
            status_code=status.HTTP_400_BAD_REQUEST,
            code="email_verification_required",
        )

    if has_email and has_code:
        normalized_email = email_verification.validate_and_normalize_email(
            payload.email or ""
        )
        existing_email = db.scalar(
            select(User.id).where(User.email == normalized_email).limit(1)
        )
        if existing_email is not None:
            raise AppError(
                "Email is already registered",
                status_code=status.HTTP_409_CONFLICT,
                code="email_already_registered",
            )
        now = utc_now()
        verified_email, _ = email_verification.verify_and_consume_code(
            db,
            raw_email=normalized_email,
            verification_code=payload.verification_code or "",
            purpose=EmailVerificationPurpose.REGISTER,
            now=now,
        )
        verified_at = now

    user = User(
        username=payload.username,
        password_hash=hash_password(payload.password),
        email=verified_email,
        email_verified_at=verified_at,
    )
    db.add(user)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        if (
            verified_email is not None
            and db.scalar(select(User.id).where(User.email == verified_email).limit(1))
            is not None
        ):
            raise AppError(
                "Email is already registered",
                status_code=status.HTTP_409_CONFLICT,
                code="email_already_registered",
            ) from None
        raise AppError(
            "Username already exists",
            status_code=status.HTTP_409_CONFLICT,
            code="username_already_exists",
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
    # TokenAuthService 命中缓存时仅填充 id/username，这里读取完整 User 以返回 email 字段。
    row = db.execute(
        select(User, SteamAccount)
        .outerjoin(SteamAccount, SteamAccount.user_id == User.id)
        .where(User.id == current_user.id)
    ).first()
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired token",
            headers={"WWW-Authenticate": "Bearer"},
        )
    user_row, binding = row
    return UserOut(
        id=user_row.id,
        username=user_row.username,
        email=user_row.email,
        email_verified_at=user_row.email_verified_at,
        steam_account=SteamAccountOut.model_validate(binding) if binding is not None else None,
    )
