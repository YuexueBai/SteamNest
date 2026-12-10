"""注册邮箱验证码领域逻辑：发码、频控、原子校验核销与后台清理。

采用两阶段短事务发信，避免在持有 SQLite 写锁期间阻塞等待外部 SMTP 响应；
核销验证码与创建 ``User`` 共享同一数据库事务，保证并发防重放且用户名冲突时不误消耗验证码。
"""

from __future__ import annotations

from datetime import datetime, timedelta
import hashlib
import logging
import math
import re
import secrets
from typing import Any

from fastapi import Request
from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import Session

from app.core import config
from app.infra import events
from app.infra.mail import accounts as mail_accounts
from app.infra.mail import sender as mail_service
from app.core.domain_types import EmailVerificationPurpose, EmailVerificationStatus
from app.framework.contracts import AppError
from app.infra.mail.accounts import mask_email, normalize_email, quota_timezone
from app.infra.mail.sender import MailSendError
from app.core.models import EmailVerificationCode, User
from app.core.security import ensure_utc, utc_now

logger = logging.getLogger("steamnest.email_verification")

VERIFICATION_CODE_LENGTH = 6
_EMAIL_PATTERN = re.compile(
    r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}@"
    r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+$"
)
_STUCK_SENDING_SECONDS = 300


def validate_and_normalize_email(raw_email: str) -> str:
    email = normalize_email(raw_email)
    if not email or len(email) > 255 or not _EMAIL_PATTERN.match(email):
        raise AppError(
            "Invalid email address",
            status_code=422,
            code="invalid_email",
        )
    return email


def generate_verification_code() -> str:
    return f"{secrets.randbelow(10 ** VERIFICATION_CODE_LENGTH):0{VERIFICATION_CODE_LENGTH}d}"


def hash_verification_code(
    code: str,
    *,
    salt: str,
    purpose: str,
    email: str,
) -> str:
    material = f"{salt}:{purpose}:{normalize_email(email)}:{code.strip()}"
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def extract_client_ip(request: Request) -> str | None:
    if config.TRUST_PROXY_HEADERS:
        real_ip = (request.headers.get("X-Real-IP") or "").strip()
        if real_ip:
            return real_ip[:64]
        forwarded = (request.headers.get("X-Forwarded-For") or "").strip()
        if forwarded:
            first = forwarded.split(",", 1)[0].strip()
            if first:
                return first[:64]
    if request.client and request.client.host:
        return str(request.client.host)[:64]
    return None


def _start_of_quota_day_utc(now: datetime) -> datetime:
    local_now = ensure_utc(now).astimezone(quota_timezone())
    local_midnight = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
    return local_midnight.astimezone(ensure_utc(now).tzinfo)


def _check_send_limits(
    db: Session,
    *,
    purpose: str,
    email: str,
    request_ip: str | None,
    now: datetime,
) -> None:
    countable_statuses = (
        EmailVerificationStatus.SENDING.value,
        EmailVerificationStatus.ACTIVE.value,
        EmailVerificationStatus.CONSUMED.value,
        EmailVerificationStatus.SUPERSEDED.value,
        EmailVerificationStatus.EXPIRED.value,
    )

    if config.EMAIL_CODE_COOLDOWN_SECONDS > 0:
        latest = db.scalar(
            select(EmailVerificationCode)
            .where(
                EmailVerificationCode.purpose == purpose,
                EmailVerificationCode.email == email,
                EmailVerificationCode.status.in_(countable_statuses),
            )
            .order_by(EmailVerificationCode.created_at.desc(), EmailVerificationCode.id.desc())
            .limit(1)
        )
        if latest is not None:
            elapsed = (now - ensure_utc(latest.created_at)).total_seconds()
            if elapsed < config.EMAIL_CODE_COOLDOWN_SECONDS:
                retry_after = max(1, math.ceil(config.EMAIL_CODE_COOLDOWN_SECONDS - elapsed))
                raise AppError(
                    f"Please wait {retry_after} seconds before requesting another verification code",
                    status_code=429,
                    code="email_code_cooldown",
                    params={"retry_after_seconds": retry_after},
                )

    if config.EMAIL_CODE_DAILY_LIMIT_PER_EMAIL > 0:
        day_start = _start_of_quota_day_utc(now)
        sent_today = int(
            db.scalar(
                select(func.count(EmailVerificationCode.id)).where(
                    EmailVerificationCode.purpose == purpose,
                    EmailVerificationCode.email == email,
                    EmailVerificationCode.status.in_(countable_statuses),
                    EmailVerificationCode.created_at >= day_start,
                )
            )
            or 0
        )
        if sent_today >= config.EMAIL_CODE_DAILY_LIMIT_PER_EMAIL:
            raise AppError(
                "Too many verification emails requested for this email address today",
                status_code=429,
                code="email_code_rate_limited",
            )

    if config.EMAIL_CODE_HOURLY_LIMIT_PER_IP > 0 and request_ip:
        hour_ago = now - timedelta(hours=1)
        sent_by_ip = int(
            db.scalar(
                select(func.count(EmailVerificationCode.id)).where(
                    EmailVerificationCode.request_ip == request_ip,
                    EmailVerificationCode.status.in_(countable_statuses),
                    EmailVerificationCode.created_at >= hour_ago,
                )
            )
            or 0
        )
        if sent_by_ip >= config.EMAIL_CODE_HOURLY_LIMIT_PER_IP:
            raise AppError(
                "Too many verification code requests from this IP; try again later",
                status_code=429,
                code="email_code_rate_limited",
            )


def _render_register_email(code: str, ttl_seconds: int) -> tuple[str, str]:
    ttl_minutes = max(1, math.ceil(ttl_seconds / 60))
    subject = "SteamNest 注册邮箱验证码"
    body = (
        f"您好，\n\n"
        f"您正在注册 SteamNest 账号，本次邮箱验证码为：{code}\n\n"
        f"验证码在 {ttl_minutes} 分钟内有效，请勿向他人泄露。\n"
        f"如果这不是您本人的操作，请直接忽略此邮件。\n"
    )
    return subject, body


def send_register_verification_code(
    db: Session,
    raw_email: str,
    *,
    request_ip: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """发送注册邮箱 6 位验证码（两阶段短事务，发信期间不占 SQLite 写锁）。"""

    email = validate_and_normalize_email(raw_email)
    current = ensure_utc(now or utc_now())
    purpose = EmailVerificationPurpose.REGISTER.value

    # 短事务 1：校验邮箱可用性、频控、选择发信邮箱并预占当日计数、写入 sending 记录。
    existing_user = db.scalar(select(User.id).where(User.email == email).limit(1))
    if existing_user is not None:
        raise AppError(
            "Email is already registered",
            status_code=409,
            code="email_already_registered",
        )

    _check_send_limits(
        db,
        purpose=purpose,
        email=email,
        request_ip=request_ip,
        now=current,
    )

    mailbox = mail_accounts.select_sender_mailbox(db, now=current)
    quota_date = mail_service.reserve_daily_quota(db, mailbox, now=current)

    # 作废同一邮箱之前未使用的活跃验证码，确保同一时刻仅最新验证码有效。
    db.execute(
        update(EmailVerificationCode)
        .where(
            EmailVerificationCode.purpose == purpose,
            EmailVerificationCode.email == email,
            EmailVerificationCode.status == EmailVerificationStatus.ACTIVE.value,
        )
        .values(status=EmailVerificationStatus.SUPERSEDED.value)
    )

    code = generate_verification_code()
    salt = secrets.token_hex(16)
    code_hash = hash_verification_code(code, salt=salt, purpose=purpose, email=email)
    record = EmailVerificationCode(
        purpose=purpose,
        email=email,
        code_salt=salt,
        code_hash=code_hash,
        sender_address=mailbox.address,
        request_ip=request_ip,
        status=EmailVerificationStatus.SENDING.value,
        failed_attempts=0,
        max_attempts=config.EMAIL_CODE_MAX_ATTEMPTS,
        created_at=current,
        expires_at=current + timedelta(seconds=config.EMAIL_CODE_TTL_SECONDS),
    )
    db.add(record)
    db.commit()
    record_id = record.id

    # 事务外发信（SMTP 网络 I/O）。
    subject, body_text = _render_register_email(code, config.EMAIL_CODE_TTL_SECONDS)
    try:
        mail_service.send_email_message(
            mailbox,
            to_address=email,
            subject=subject,
            body_text=body_text,
            console_note=f"purpose={purpose} code={code}",
        )
    except AppError as exc:
        trigger_cooldown = isinstance(exc, MailSendError) and exc.trigger_cooldown
        db.execute(
            update(EmailVerificationCode)
            .where(EmailVerificationCode.id == record_id)
            .values(
                status=EmailVerificationStatus.SEND_FAILED.value,
                error=exc.detail[:512],
            )
        )
        mail_service.record_send_failure(
            db,
            mailbox,
            quota_date,
            exc.detail,
            trigger_cooldown=trigger_cooldown,
            now=utc_now(),
        )
        db.commit()
        raise

    # 短事务 2：标记验证码生效。
    db.execute(
        update(EmailVerificationCode)
        .where(EmailVerificationCode.id == record_id)
        .values(status=EmailVerificationStatus.ACTIVE.value)
    )
    db.commit()

    events.publish_event(
        events.EMAIL_VERIFICATION_SENT,
        {
            "purpose": purpose,
            "email_masked": mask_email(email),
            "sender_account_key": mailbox.account_key,
        },
        key=email,
    )
    return {
        "email": email,
        "expires_in_seconds": config.EMAIL_CODE_TTL_SECONDS,
        "cooldown_seconds": config.EMAIL_CODE_COOLDOWN_SECONDS,
    }


def verify_and_consume_code(
    db: Session,
    *,
    raw_email: str,
    verification_code: str,
    purpose: EmailVerificationPurpose = EmailVerificationPurpose.REGISTER,
    now: datetime | None = None,
) -> tuple[str, EmailVerificationCode]:
    """校验并原子消费最新活跃验证码（成功时不自动 commit，供调用方与建号共用单事务）。"""

    email = validate_and_normalize_email(raw_email)
    code = verification_code.strip()
    current = ensure_utc(now or utc_now())
    purpose_value = purpose.value

    record = db.scalar(
        select(EmailVerificationCode)
        .where(
            EmailVerificationCode.purpose == purpose_value,
            EmailVerificationCode.email == email,
            EmailVerificationCode.status == EmailVerificationStatus.ACTIVE.value,
        )
        .order_by(EmailVerificationCode.created_at.desc(), EmailVerificationCode.id.desc())
        .limit(1)
    )
    if record is None:
        raise AppError(
            "Verification code is invalid or has expired",
            status_code=400,
            code="email_code_invalid_or_expired",
        )

    if ensure_utc(record.expires_at) <= current:
        record.status = EmailVerificationStatus.EXPIRED.value
        db.commit()
        raise AppError(
            "Verification code is invalid or has expired",
            status_code=400,
            code="email_code_invalid_or_expired",
        )

    if record.failed_attempts >= record.max_attempts:
        record.status = EmailVerificationStatus.EXPIRED.value
        db.commit()
        raise AppError(
            "Too many invalid verification attempts; please request a new code",
            status_code=429,
            code="email_code_too_many_attempts",
        )

    expected_hash = hash_verification_code(
        code,
        salt=record.code_salt,
        purpose=purpose_value,
        email=email,
    )
    if not secrets.compare_digest(expected_hash, record.code_hash):
        record.failed_attempts += 1
        remaining = max(0, record.max_attempts - record.failed_attempts)
        if remaining == 0:
            record.status = EmailVerificationStatus.EXPIRED.value
            db.commit()
            raise AppError(
                "Too many invalid verification attempts; please request a new code",
                status_code=429,
                code="email_code_too_many_attempts",
            )
        db.commit()
        raise AppError(
            "Invalid verification code",
            status_code=400,
            code="email_code_invalid",
            params={"remaining_attempts": remaining},
        )

    # 原子条件消费，防止并发请求用同一验证码重复注册。
    result = db.execute(
        update(EmailVerificationCode)
        .where(
            EmailVerificationCode.id == record.id,
            EmailVerificationCode.status == EmailVerificationStatus.ACTIVE.value,
        )
        .values(
            status=EmailVerificationStatus.CONSUMED.value,
            consumed_at=current,
        )
    )
    if (result.rowcount or 0) != 1:
        raise AppError(
            "Verification code is invalid or has expired",
            status_code=400,
            code="email_code_invalid_or_expired",
        )

    record.status = EmailVerificationStatus.CONSUMED.value
    record.consumed_at = current
    return email, record


def cleanup_verification_codes(
    db: Session,
    *,
    now: datetime | None = None,
) -> tuple[int, int]:
    """标记已过期或僵死验证码，并清理超出保留期的历史记录。"""

    current = ensure_utc(now or utc_now())
    stuck_cutoff = current - timedelta(seconds=_STUCK_SENDING_SECONDS)
    retention_cutoff = current - timedelta(days=config.EMAIL_CODE_RETENTION_DAYS)

    expired_active = db.execute(
        update(EmailVerificationCode)
        .where(
            EmailVerificationCode.status == EmailVerificationStatus.ACTIVE.value,
            EmailVerificationCode.expires_at <= current,
        )
        .values(status=EmailVerificationStatus.EXPIRED.value)
    )
    expired_stuck = db.execute(
        update(EmailVerificationCode)
        .where(
            EmailVerificationCode.status == EmailVerificationStatus.SENDING.value,
            EmailVerificationCode.created_at <= stuck_cutoff,
        )
        .values(
            status=EmailVerificationStatus.EXPIRED.value,
            error="Timed out while sending",
        )
    )
    deleted_old = db.execute(
        delete(EmailVerificationCode).where(
            EmailVerificationCode.status.in_(
                (
                    EmailVerificationStatus.CONSUMED.value,
                    EmailVerificationStatus.SUPERSEDED.value,
                    EmailVerificationStatus.EXPIRED.value,
                    EmailVerificationStatus.SEND_FAILED.value,
                )
            ),
            EmailVerificationCode.created_at < retention_cutoff,
        )
    )
    expired_count = int(expired_active.rowcount or 0) + int(expired_stuck.rowcount or 0)
    deleted_count = int(deleted_old.rowcount or 0)
    if expired_count or deleted_count:
        db.commit()
    return expired_count, deleted_count
