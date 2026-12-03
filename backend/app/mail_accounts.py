"""统一邮箱凭据模型、站点发信池路由与 Steam 服务账号邮箱映射。

两类邮箱职责严格隔离：
1. 站点对外发信邮箱（``MAIL_DEFAULT_*``）：用于发送注册验证码等系统邮件；
2. Steam 服务账号绑定邮箱（``STEAM_SERVICE_MAIL_*`` / ``ServiceAccount.json`` 独立 ``mail``）：
   用于二期辅助校验服务账号 Steam 回执；未配置时返回 ``None``，绝不回落到站点发信邮箱。
   仅当显式开启 ``allow_outbound=true`` 时，服务账号邮箱才会参与对外发信池分流。

安全约定：``auth_code``（邮箱授权码/密码）仅在内部使用，绝不写入日志、异常或 API 响应。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone, tzinfo
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import config, service_accounts
from app.domain_types import MailMode
from app.framework.contracts import AppError
from app.models import MailDailyQuota
from app.security import ensure_utc, utc_now
from app.steam_service import SteamServiceError

_SHANGHAI_FALLBACK_NAMES = {"asia/shanghai", "asia/chongqing", "prc", "cst", "utc+8", "+08:00"}


@dataclass(frozen=True)
class MailAccount:
    """单个可用邮箱的完整凭据与协议配置（同时预留 SMTP 与二期 IMAP）。"""

    account_key: str
    address: str
    auth_code: str
    from_name: str
    smtp_host: str
    smtp_port: int
    smtp_security: Literal["ssl", "starttls"]
    daily_send_limit: int = 0
    allow_outbound: bool = True
    imap_host: str | None = None
    imap_port: int = 993
    source: Literal["default", "service_default", "service_account", "console"] = "default"


def normalize_email(address: str) -> str:
    return address.strip().lower()


def mask_email(address: str | None) -> str | None:
    """对邮箱地址脱敏，供日志与管理后台观测使用。"""

    if not address:
        return None
    normalized = normalize_email(address)
    if "@" not in normalized:
        return "***"
    local, _, domain = normalized.partition("@")
    if len(local) <= 1:
        masked_local = "*"
    elif len(local) == 2:
        masked_local = f"{local[0]}*"
    else:
        masked_local = f"{local[:2]}***"
    return f"{masked_local}@{domain}"


def quota_timezone() -> tzinfo:
    """解析发信日计数时区；Windows 无 tzdata 时对 Asia/Shanghai 与 UTC 做安全回退。"""

    tz_name = (config.MAIL_QUOTA_TIMEZONE or "Asia/Shanghai").strip()
    try:
        return ZoneInfo(tz_name)
    except ZoneInfoNotFoundError:
        lowered = tz_name.lower()
        if lowered in _SHANGHAI_FALLBACK_NAMES:
            return timezone(timedelta(hours=8))
        return timezone.utc


def quota_date_today(now: datetime | None = None) -> str:
    current = ensure_utc(now or utc_now())
    return current.astimezone(quota_timezone()).strftime("%Y-%m-%d")


def default_mailbox() -> MailAccount | None:
    """读取 .env 中的站点默认对外发信邮箱（MAIL_DEFAULT_*）；未配置时返回 None。"""

    address = normalize_email(config.MAIL_DEFAULT_ADDRESS)
    auth_code = config.MAIL_DEFAULT_AUTH_CODE.strip()
    if not address or not auth_code:
        return None
    security: Literal["ssl", "starttls"] = (
        "starttls" if config.MAIL_DEFAULT_SMTP_SECURITY == "starttls" else "ssl"
    )
    return MailAccount(
        account_key="default",
        address=address,
        auth_code=auth_code,
        from_name=config.MAIL_DEFAULT_FROM_NAME or "SteamNest",
        smtp_host=config.MAIL_DEFAULT_SMTP_HOST or "smtp.qq.com",
        smtp_port=config.MAIL_DEFAULT_SMTP_PORT,
        smtp_security=security,
        daily_send_limit=config.MAIL_DEFAULT_DAILY_LIMIT,
        allow_outbound=True,
        imap_host=config.MAIL_DEFAULT_IMAP_HOST or None,
        imap_port=config.MAIL_DEFAULT_IMAP_PORT,
        source="default",
    )


def default_service_mailbox() -> MailAccount | None:
    """读取 .env 中 Steam 服务账号共用绑定邮箱（STEAM_SERVICE_MAIL_*）；未配置时返回 None。"""

    address = normalize_email(config.STEAM_SERVICE_MAIL_ADDRESS)
    auth_code = config.STEAM_SERVICE_MAIL_AUTH_CODE.strip()
    if not address or not auth_code:
        return None
    security: Literal["ssl", "starttls"] = (
        "starttls" if config.STEAM_SERVICE_MAIL_SMTP_SECURITY == "starttls" else "ssl"
    )
    return MailAccount(
        account_key="service:default",
        address=address,
        auth_code=auth_code,
        from_name=config.STEAM_SERVICE_MAIL_FROM_NAME or config.MAIL_DEFAULT_FROM_NAME or "SteamNest",
        smtp_host=config.STEAM_SERVICE_MAIL_SMTP_HOST or config.MAIL_DEFAULT_SMTP_HOST or "smtp.qq.com",
        smtp_port=config.STEAM_SERVICE_MAIL_SMTP_PORT,
        smtp_security=security,
        daily_send_limit=config.STEAM_SERVICE_MAIL_DAILY_LIMIT,
        allow_outbound=config.STEAM_SERVICE_MAIL_ALLOW_OUTBOUND,
        imap_host=config.STEAM_SERVICE_MAIL_IMAP_HOST or None,
        imap_port=config.STEAM_SERVICE_MAIL_IMAP_PORT,
        source="service_default",
    )


def _mailbox_from_service_account(account: service_accounts.ServiceAccount) -> MailAccount | None:
    mail = account.mail
    if mail is None or not mail.address or not mail.auth_code:
        return None
    raw_security = (mail.smtp_security or config.STEAM_SERVICE_MAIL_SMTP_SECURITY).lower()
    security: Literal["ssl", "starttls"] = "starttls" if raw_security == "starttls" else "ssl"
    return MailAccount(
        account_key=f"service:{account.steam_id}",
        address=normalize_email(mail.address),
        auth_code=mail.auth_code,
        from_name=mail.from_name or config.STEAM_SERVICE_MAIL_FROM_NAME or "SteamNest",
        smtp_host=mail.smtp_host or config.STEAM_SERVICE_MAIL_SMTP_HOST or "smtp.qq.com",
        smtp_port=mail.smtp_port or config.STEAM_SERVICE_MAIL_SMTP_PORT,
        smtp_security=security,
        daily_send_limit=mail.daily_send_limit,
        allow_outbound=mail.allow_outbound,
        imap_host=mail.imap_host or config.STEAM_SERVICE_MAIL_IMAP_HOST or None,
        imap_port=mail.imap_port or config.STEAM_SERVICE_MAIL_IMAP_PORT,
        source="service_account",
    )


def resolve_service_mailbox(steam_id: str | None = None) -> MailAccount | None:
    """解析指定 Steam 服务账号绑定的邮箱。

    优先级：``ServiceAccount.json`` 独立 ``mail`` -> ``STEAM_SERVICE_MAIL_*`` 共用邮箱 -> ``None``。
    绝不回落到站点注册发信邮箱 ``MAIL_DEFAULT_*``。
    """

    if steam_id:
        try:
            account = service_accounts.find_account(steam_id)
        except SteamServiceError:
            account = None
        if account is not None:
            override = _mailbox_from_service_account(account)
            if override is not None:
                return override
    return default_service_mailbox()


def list_outbound_mailboxes() -> list[MailAccount]:
    """收集允许用于站点对外发信的邮箱列表（按邮箱地址去重，站点默认发信邮箱优先）。"""

    seen: set[str] = set()
    candidates: list[MailAccount] = []

    default_box = default_mailbox()
    if default_box is not None and default_box.allow_outbound:
        seen.add(default_box.address)
        candidates.append(default_box)

    service_default = default_service_mailbox()
    if (
        service_default is not None
        and service_default.allow_outbound
        and service_default.address not in seen
    ):
        seen.add(service_default.address)
        candidates.append(service_default)

    try:
        accounts = service_accounts.list_accounts()
    except SteamServiceError:
        accounts = []

    for account in accounts:
        box = _mailbox_from_service_account(account)
        if box is None or not box.allow_outbound or box.address in seen:
            continue
        seen.add(box.address)
        candidates.append(box)

    return candidates


def select_sender_mailbox(db: Session, *, now: datetime | None = None) -> MailAccount:
    """按当前模式、冷却状态与日配额选出一个可用的对外发信邮箱。"""

    mode = (config.MAIL_MODE or MailMode.DISABLED.value).strip().lower()
    if mode == MailMode.DISABLED.value:
        raise AppError(
            "Email delivery is not configured",
            status_code=503,
            code="mail_not_configured",
        )

    if mode == MailMode.CONSOLE.value:
        configured_default = default_mailbox()
        if configured_default is not None:
            return configured_default
        return MailAccount(
            account_key="console",
            address="console@localhost",
            auth_code="",
            from_name=config.MAIL_DEFAULT_FROM_NAME or "SteamNest",
            smtp_host="console",
            smtp_port=0,
            smtp_security="ssl",
            daily_send_limit=config.MAIL_DEFAULT_DAILY_LIMIT,
            allow_outbound=True,
            source="console",
        )

    candidates = list_outbound_mailboxes()
    if not candidates:
        raise AppError(
            "Email delivery is not configured",
            status_code=503,
            code="mail_not_configured",
        )

    current = ensure_utc(now or utc_now())
    today = quota_date_today(current)
    addresses = [box.address for box in candidates]
    rows = db.scalars(
        select(MailDailyQuota).where(
            MailDailyQuota.quota_date == today,
            MailDailyQuota.sender_address.in_(addresses),
        )
    ).all()
    quota_by_address = {row.sender_address: row for row in rows}

    eligible: list[tuple[int, int, MailAccount]] = []
    for index, box in enumerate(candidates):
        row = quota_by_address.get(box.address)
        sent_count = row.sent_count if row is not None else 0
        cooldown_until = (
            ensure_utc(row.cooldown_until)
            if row is not None and row.cooldown_until is not None
            else None
        )
        if cooldown_until is not None and cooldown_until > current:
            continue
        if box.daily_send_limit > 0 and sent_count >= box.daily_send_limit:
            continue
        eligible.append((sent_count, index, box))

    if not eligible:
        raise AppError(
            "Daily email sending limit has been reached; try again later",
            status_code=503,
            code="mail_daily_quota_exceeded",
        )

    # 优先选当日发送量最少的邮箱，二期多邮箱时自然负载均衡。
    eligible.sort(key=lambda item: (item[0], item[1]))
    return eligible[0][2]


def mailbox_status_snapshot(db: Session, *, now: datetime | None = None) -> dict[str, Any]:
    """返回脱敏后的邮箱配置与当日发信计数，供管理员排查与监控。"""

    current = ensure_utc(now or utc_now())
    today = quota_date_today(current)
    mode = (config.MAIL_MODE or MailMode.DISABLED.value).strip().lower()
    default_box = default_mailbox()
    service_default_box = default_service_mailbox()
    outbound = list_outbound_mailboxes()

    addresses = [box.address for box in outbound]
    if mode == MailMode.CONSOLE.value and not addresses:
        addresses = ["console@localhost"]

    rows = (
        db.scalars(
            select(MailDailyQuota).where(
                MailDailyQuota.quota_date == today,
                MailDailyQuota.sender_address.in_(addresses),
            )
        ).all()
        if addresses
        else []
    )
    quota_by_address = {row.sender_address: row for row in rows}

    outbound_items: list[dict[str, Any]] = []
    for box in outbound:
        row = quota_by_address.get(box.address)
        outbound_items.append(
            {
                "account_key": box.account_key,
                "source": box.source,
                "address_masked": mask_email(box.address),
                "smtp_host": box.smtp_host,
                "smtp_port": box.smtp_port,
                "smtp_security": box.smtp_security,
                "imap_host": box.imap_host,
                "imap_port": box.imap_port,
                "daily_send_limit": box.daily_send_limit,
                "sent_count": row.sent_count if row is not None else 0,
                "failed_count": row.failed_count if row is not None else 0,
                "last_sent_at": ensure_utc(row.last_sent_at)
                if row is not None and row.last_sent_at is not None
                else None,
                "cooldown_until": ensure_utc(row.cooldown_until)
                if row is not None and row.cooldown_until is not None
                else None,
                "last_error": row.last_error if row is not None else None,
            }
        )

    try:
        accounts = service_accounts.list_accounts()
    except SteamServiceError:
        accounts = []

    service_bindings: list[dict[str, Any]] = []
    for account in accounts:
        resolved = resolve_service_mailbox(account.steam_id)
        service_bindings.append(
            {
                "steam_id": account.steam_id,
                "nickname": account.nickname,
                "mailbox_source": resolved.source if resolved is not None else None,
                "address_masked": mask_email(resolved.address) if resolved is not None else None,
            }
        )

    return {
        "mail_mode": mode,
        "email_verification_required": config.AUTH_EMAIL_VERIFICATION_REQUIRED,
        "quota_date": today,
        "quota_timezone": config.MAIL_QUOTA_TIMEZONE,
        "default_configured": default_box is not None,
        "default_address_masked": mask_email(default_box.address) if default_box else None,
        "service_default_configured": service_default_box is not None,
        "service_default_address_masked": (
            mask_email(service_default_box.address) if service_default_box else None
        ),
        "outbound_mailboxes": outbound_items,
        "service_bindings": service_bindings,
    }
