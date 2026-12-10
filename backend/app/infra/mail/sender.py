"""邮件发信基础设施：QQ SMTP SSL/STARTTLS 发信、console 联调模式、日计数与异常冷却。

安全与并发约定：
- 仅在调用方数据库事务外发起 SMTP 网络请求，避免阻塞 SQLite 写锁；
- 同一发信邮箱通过进程内节流锁串行微间隔发送，减少触发 QQ 连接数限制的概率；
- 绝不在日志、异常或数据库中写入邮箱授权码 ``auth_code``。
"""

from __future__ import annotations

from datetime import datetime, timedelta
from email.message import EmailMessage
from email.utils import formataddr
import logging
import smtplib
import ssl
import threading
import time

from sqlalchemy import or_, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from app.core import config
from app.infra.mail import accounts as mail_accounts
from app.core.domain_types import MailMode
from app.framework.contracts import AppError
from app.infra.mail.accounts import MailAccount, mask_email, quota_date_today
from app.core.models import MailDailyQuota
from app.core.security import ensure_utc, utc_now

logger = logging.getLogger("steamnest.mail")

_COOLDOWN_SMTP_CODES = {421, 450, 451, 452, 454, 535, 550, 554}

_throttle_registry_lock = threading.Lock()
_sender_locks: dict[str, threading.Lock] = {}
_sender_last_sent_monotonic: dict[str, float] = {}


class MailSendError(AppError):
    """上游 SMTP 投递失败异常；携带是否应触发发信邮箱冷却的标记。"""

    def __init__(
        self,
        detail: str,
        *,
        status_code: int = 502,
        code: str = "mail_send_failed",
        trigger_cooldown: bool = False,
    ) -> None:
        super().__init__(detail, status_code=status_code, code=code)
        self.trigger_cooldown = trigger_cooldown


def _sender_lock(address: str) -> threading.Lock:
    with _throttle_registry_lock:
        lock = _sender_locks.get(address)
        if lock is None:
            lock = threading.Lock()
            _sender_locks[address] = lock
        return lock


def _sanitize_error(text: str, *, auth_code: str = "") -> str:
    cleaned = (text or "").replace("\r", " ").replace("\n", " ").strip()
    if auth_code:
        cleaned = cleaned.replace(auth_code, "***")
    return cleaned[:512]


def reserve_daily_quota(
    db: Session,
    mailbox: MailAccount,
    *,
    now: datetime | None = None,
) -> str:
    """原子确保当日计数行存在并预占一次发信名额（不自动 commit，由调用方统一提交）。"""

    current = ensure_utc(now or utc_now())
    today = quota_date_today(current)

    bind = db.get_bind()
    dialect_name = bind.dialect.name if bind is not None else ""
    if dialect_name == "sqlite":
        db.execute(
            sqlite_insert(MailDailyQuota)
            .values(
                sender_address=mailbox.address,
                quota_date=today,
                sent_count=0,
                failed_count=0,
                updated_at=current,
            )
            .on_conflict_do_nothing(index_elements=["sender_address", "quota_date"])
        )
    else:
        existing = db.get(MailDailyQuota, (mailbox.address, today))
        if existing is None:
            db.add(
                MailDailyQuota(
                    sender_address=mailbox.address,
                    quota_date=today,
                    sent_count=0,
                    failed_count=0,
                    updated_at=current,
                )
            )
            db.flush()

    conditions = [
        MailDailyQuota.sender_address == mailbox.address,
        MailDailyQuota.quota_date == today,
        or_(
            MailDailyQuota.cooldown_until.is_(None),
            MailDailyQuota.cooldown_until <= current,
        ),
    ]
    if mailbox.daily_send_limit > 0:
        conditions.append(MailDailyQuota.sent_count < mailbox.daily_send_limit)

    result = db.execute(
        update(MailDailyQuota)
        .where(*conditions)
        .values(
            sent_count=MailDailyQuota.sent_count + 1,
            last_sent_at=current,
            updated_at=current,
        )
    )
    if (result.rowcount or 0) != 1:
        raise AppError(
            "Daily email sending limit has been reached; try again later",
            status_code=503,
            code="mail_daily_quota_exceeded",
        )
    return today


def record_send_failure(
    db: Session,
    mailbox: MailAccount,
    quota_date: str,
    error_summary: str,
    *,
    trigger_cooldown: bool = False,
    now: datetime | None = None,
) -> None:
    """记录一次发信失败并在配置了冷却时间时更新发信邮箱冷却截止时间。"""

    current = ensure_utc(now or utc_now())
    values: dict[str, object] = {
        "failed_count": MailDailyQuota.failed_count + 1,
        "last_error": _sanitize_error(error_summary, auth_code=mailbox.auth_code),
        "updated_at": current,
    }
    if trigger_cooldown and config.MAIL_ERROR_COOLDOWN_SECONDS > 0:
        values["cooldown_until"] = current + timedelta(
            seconds=config.MAIL_ERROR_COOLDOWN_SECONDS
        )
    db.execute(
        update(MailDailyQuota)
        .where(
            MailDailyQuota.sender_address == mailbox.address,
            MailDailyQuota.quota_date == quota_date,
        )
        .values(**values)
    )


def _build_email_message(
    mailbox: MailAccount,
    *,
    to_address: str,
    subject: str,
    body_text: str,
) -> EmailMessage:
    message = EmailMessage()
    # QQ SMTP 强制要求 From 地址与授权登录邮箱完全一致，否则返回 501。
    message["From"] = formataddr((mailbox.from_name, mailbox.address))
    message["To"] = to_address
    message["Subject"] = subject
    message.set_content(body_text, subtype="plain", charset="utf-8")
    return message


def _send_via_smtp(mailbox: MailAccount, message: EmailMessage, to_address: str) -> None:
    timeout = config.MAIL_SMTP_TIMEOUT_SECONDS
    ssl_context = ssl.create_default_context()

    lock = _sender_lock(mailbox.address)
    with lock:
        min_interval = config.MAIL_SMTP_MIN_INTERVAL_SECONDS
        if min_interval > 0:
            last_ts = _sender_last_sent_monotonic.get(mailbox.address)
            if last_ts is not None:
                wait_seconds = min_interval - (time.monotonic() - last_ts)
                if wait_seconds > 0:
                    time.sleep(wait_seconds)
        try:
            if mailbox.smtp_security == "starttls":
                with smtplib.SMTP(
                    mailbox.smtp_host,
                    mailbox.smtp_port,
                    timeout=timeout,
                ) as server:
                    server.ehlo()
                    server.starttls(context=ssl_context)
                    server.ehlo()
                    server.login(mailbox.address, mailbox.auth_code)
                    server.send_message(
                        message,
                        from_addr=mailbox.address,
                        to_addrs=[to_address],
                    )
            else:
                with smtplib.SMTP_SSL(
                    mailbox.smtp_host,
                    mailbox.smtp_port,
                    timeout=timeout,
                    context=ssl_context,
                ) as server:
                    server.login(mailbox.address, mailbox.auth_code)
                    server.send_message(
                        message,
                        from_addr=mailbox.address,
                        to_addrs=[to_address],
                    )
        finally:
            _sender_last_sent_monotonic[mailbox.address] = time.monotonic()


def send_email_message(
    mailbox: MailAccount,
    *,
    to_address: str,
    subject: str,
    body_text: str,
    console_note: str | None = None,
) -> None:
    """按当前 MAIL_MODE 发送纯文本邮件；失败时抛出脱敏后的 MailSendError。"""

    mode = (config.MAIL_MODE or MailMode.DISABLED.value).strip().lower()
    if mode == MailMode.DISABLED.value:
        raise AppError(
            "Email delivery is not configured",
            status_code=503,
            code="mail_not_configured",
        )

    if mode == MailMode.CONSOLE.value:
        logger.info(
            "[MAIL][console] from=%s to=%s subject=%s %s",
            mask_email(mailbox.address),
            mask_email(to_address),
            subject,
            console_note or "",
        )
        return

    message = _build_email_message(
        mailbox,
        to_address=to_address,
        subject=subject,
        body_text=body_text,
    )
    try:
        _send_via_smtp(mailbox, message, to_address)
    except smtplib.SMTPAuthenticationError as exc:
        logger.warning(
            "SMTP authentication failed for sender=%s: code=%s",
            mask_email(mailbox.address),
            exc.smtp_code,
        )
        raise MailSendError(
            "Failed to authenticate with the email server",
            status_code=502,
            code="mail_send_failed",
            trigger_cooldown=True,
        ) from None
    except smtplib.SMTPResponseException as exc:
        smtp_code = int(exc.smtp_code or 0)
        logger.warning(
            "SMTP rejected message sender=%s to=%s code=%s",
            mask_email(mailbox.address),
            mask_email(to_address),
            smtp_code,
        )
        raise MailSendError(
            f"Failed to send verification email (SMTP {smtp_code})",
            status_code=502,
            code="mail_send_failed",
            trigger_cooldown=smtp_code in _COOLDOWN_SMTP_CODES,
        ) from None
    except (smtplib.SMTPException, OSError) as exc:
        logger.warning(
            "SMTP transport error sender=%s to=%s: %s",
            mask_email(mailbox.address),
            mask_email(to_address),
            _sanitize_error(str(exc), auth_code=mailbox.auth_code),
        )
        raise MailSendError(
            "Failed to connect to the email server; try again later",
            status_code=502,
            code="mail_send_failed",
            trigger_cooldown=False,
        ) from None


def reset_sender_throttle_state() -> None:
    """仅供单元测试清理进程内发信节流时间戳。"""

    with _throttle_registry_lock:
        _sender_last_sent_monotonic.clear()


__all__ = [
    "MailSendError",
    "mail_accounts",
    "record_send_failure",
    "reserve_daily_quota",
    "reset_sender_throttle_state",
    "send_email_message",
]
