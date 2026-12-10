"""SteamNest 核心领域枚举、状态定义与跨模块基础工具。

将原本分散在各业务模块、Schema、ORM 模型与 CLI 中的魔法字符串和重复基础校验
统一收敛到本模块，消除状态歧义与隐式字符串约定。

所有枚举均继承 ``StrEnum``，与数据库字符串列、Pydantic 模型及 JSON 序列化
保持 100% 字节级兼容。
"""

from __future__ import annotations

from enum import StrEnum
from typing import Any

from sqlalchemy.orm import Session

from app.framework.contracts import AppError


# --- 功能开关 ---


class FeatureKey(StrEnum):
    """付费服务上线开关标识。"""

    GAME_SHOP = "game_shop"
    COMMUNITY_REWARDS = "community_rewards"


# --- 游戏赠送与自动购买领域状态 ---


class GameOrderStatus(StrEnum):
    """游戏订单生命周期状态。"""

    PENDING_PAYMENT = "pending_payment"
    PAID = "paid"
    GIFTED = "gifted"
    CANCELLED = "cancelled"
    REFUNDING = "refunding"
    REFUNDED = "refunded"


class GamePurchaseStatus(StrEnum):
    """服务账号 Steam 钱包自动购买子状态。

    ``PURCHASED`` 与 ``UNCONFIRMED`` 禁止再次自动扣款，避免重复消费钱包余额。
    """

    NONE = "none"
    PURCHASING = "purchasing"
    PURCHASED = "purchased"
    FAILED = "failed"
    UNCONFIRMED = "unconfirmed"
    DRY_RUN = "dry_run"


class WalletBalanceStatus(StrEnum):
    """服务账号 Steam 钱包余额可用状态。"""

    READY = "ready"
    UNKNOWN = "unknown"


# --- 好友请求与赠送资格领域状态 ---


class FriendRequestStatus(StrEnum):
    """服务账号发起的 Steam 好友请求状态。"""

    PENDING = "pending"
    ACCEPTED = "accepted"
    CANCELLED = "cancelled"
    FAILED = "failed"


class GiftEligibilityReason(StrEnum):
    """游戏赠送好友时长资格判断结论。"""

    ELIGIBLE = "eligible"
    NOT_FRIEND = "not_friend"
    TOO_RECENT = "friendship_too_recent"
    UNKNOWN = "friend_since_unknown"
    CHECK_DISABLED = "check_disabled"
    UNCHECKED = "unchecked"
    UNAVAILABLE = "unavailable"


class FriendSinceSource(StrEnum):
    """成为好友起始时间的数据来源（按可信度由高到低）。"""

    STEAM_API = "steam_api"
    USER_FRIEND_LIST = "user_friend_list"
    FRIEND_REQUEST = "friend_request"
    SERVICE_FRIEND_CACHE = "service_friend_cache"
    UNKNOWN = "unknown"


# --- 社区奖励领域状态 ---


class AwardOrderStatus(StrEnum):
    """社区奖励订单生命周期状态。"""

    PENDING_PAYMENT = "pending_payment"
    PAID = "paid"
    DELIVERING = "delivering"
    DELIVERED = "delivered"
    PARTIALLY_DELIVERED = "partially_delivered"
    FAILED = "failed"
    CANCELLED = "cancelled"
    REFUNDING = "refunding"
    REFUNDED = "refunded"


class RefundTaskStatus(StrEnum):
    """持久化异步退款重试任务状态。"""

    PENDING = "pending"
    SUCCEEDED = "succeeded"
    EXHAUSTED = "exhausted"
    MANUAL_REVIEW = "manual_review"


class AwardOrderItemStatus(StrEnum):
    """社区奖励订单中单项奖励的交付状态。"""

    PENDING = "pending"
    SENT = "sent"
    FAILED = "failed"


class AwardProviderReason(StrEnum):
    """社区奖励服务账号是否可选的原因码。"""

    OK = "ok"
    INSUFFICIENT_POINTS = "insufficient_points"
    TARGET_IS_PROVIDER = "target_is_provider"
    COOKIE_EXPIRED = "cookie_expired"
    POINTS_UNAVAILABLE = "points_unavailable"


# --- 邮箱验证与邮件基础设施领域状态 ---


class MailMode(StrEnum):
    """邮件发送运行模式。"""

    DISABLED = "disabled"
    CONSOLE = "console"
    SMTP = "smtp"


class EmailVerificationPurpose(StrEnum):
    """邮箱验证码用途（一期实现注册，预留换绑与找回密码）。"""

    REGISTER = "register"
    BIND_EMAIL = "bind_email"
    RESET_PASSWORD = "reset_password"


class EmailVerificationStatus(StrEnum):
    """单条邮箱验证码记录的生命周期状态。"""

    SENDING = "sending"
    ACTIVE = "active"
    CONSUMED = "consumed"
    SUPERSEDED = "superseded"
    EXPIRED = "expired"
    SEND_FAILED = "send_failed"


# --- 跨模块共享错误文案与基础校验 ---

SERVICE_STEAM_ID_NOT_CONFIGURED_DETAIL = (
    "Steam service account is not configured; configure STEAM_AWARD_ACCOUNT_CONFIG"
)

BIND_STEAM_FIRST_DETAIL = "Bind a Steam account first"


def is_valid_steam_id64(value: object) -> bool:
    """判断值是否为 17 位纯数字 SteamID64 字符串。"""

    if not isinstance(value, str):
        return False
    stripped = value.strip()
    return len(stripped) == 17 and stripped.isdigit()


def extract_steam_id_from_login_secure(value: str | None) -> str | None:
    """从 ``steamLoginSecure``（形如 ``<SteamID64>||<token>``）中解析 SteamID64。"""

    if not value:
        return None
    candidate = value.split("||", 1)[0].strip()
    return candidate if is_valid_steam_id64(candidate) else None


def parse_optional_int(value: object) -> int | None:
    """安全将外部接口字段转换为 int；非数字或布尔值返回 None。"""

    if isinstance(value, bool):
        return None
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def unknown_wallet_balance(error: str | None = None) -> dict[str, Any]:
    """构造统一的「钱包余额未知」结构，供服务账号与游戏路由复用。"""

    return {
        "balance_status": WalletBalanceStatus.UNKNOWN.value,
        "balance_cents": None,
        "balance_currency": None,
        "balance_formatted": None,
        "balance_error": error,
    }


def require_bound_steam_account(db: Session, user_id: int):
    """读取用户已绑定的 Steam 账号；未绑定时抛出 409 AppError。"""

    from app.core.models import SteamAccount
    from app.integrations.steam.http import SteamServiceError

    binding = db.get(SteamAccount, user_id)
    if binding is None:
        raise SteamServiceError(
            BIND_STEAM_FIRST_DETAIL, status_code=409, code="steam_not_bound"
        )
    return binding


__all__ = [
    "AppError",
    "AwardOrderItemStatus",
    "AwardOrderStatus",
    "AwardProviderReason",
    "BIND_STEAM_FIRST_DETAIL",
    "EmailVerificationPurpose",
    "EmailVerificationStatus",
    "FeatureKey",
    "FriendRequestStatus",
    "FriendSinceSource",
    "GameOrderStatus",
    "GamePurchaseStatus",
    "GiftEligibilityReason",
    "MailMode",
    "RefundTaskStatus",
    "SERVICE_STEAM_ID_NOT_CONFIGURED_DETAIL",
    "WalletBalanceStatus",
    "extract_steam_id_from_login_secure",
    "is_valid_steam_id64",
    "parse_optional_int",
    "require_bound_steam_account",
    "unknown_wallet_balance",
]
