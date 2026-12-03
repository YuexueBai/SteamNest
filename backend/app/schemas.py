from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from app.domain_types import (
    AwardOrderItemStatus,
    AwardOrderStatus,
    AwardProviderReason,
    FriendRequestStatus,
    FriendSinceSource,
    GameOrderStatus,
    GamePurchaseStatus,
    GiftEligibilityReason,
    WalletBalanceStatus,
)
from app.framework.contracts import UtcDatetime

Username = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True,
        min_length=3,
        max_length=32,
        pattern=r"^[A-Za-z0-9_.-]+$",
    ),
]
Password = Annotated[str, StringConstraints(min_length=8, max_length=128)]
EmailInput = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=3, max_length=255),
]
VerificationCodeInput = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True,
        min_length=6,
        max_length=6,
        pattern=r"^\d{6}$",
    ),
]


class Credentials(BaseModel):
    username: Username
    password: Password


class EmailCodeRequest(BaseModel):
    email: EmailInput


class EmailCodeOut(BaseModel):
    email: str
    expires_in_seconds: int
    cooldown_seconds: int


class RegisterRequest(Credentials):
    email: EmailInput | None = None
    verification_code: VerificationCodeInput | None = None


class AuthConfigOut(BaseModel):
    email_verification_required: bool
    code_length: int = 6
    code_ttl_seconds: int
    cooldown_seconds: int


class SteamAccountOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    steam_id: str
    bound_at: UtcDatetime


class UserOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    username: str
    email: str | None = None
    email_verified_at: UtcDatetime | None = None
    steam_account: SteamAccountOut | None = None


class TokenOut(BaseModel):
    access_token: str
    token_type: Literal["bearer"] = "bearer"
    expires_at: UtcDatetime


# --- 管理后台与功能开关 ---


class AdminOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    username: str


class FeatureOut(BaseModel):
    key: str
    name: str
    description: str
    enabled: bool
    updated_at: UtcDatetime | None = None
    updated_by: str | None = None


class FeatureListOut(BaseModel):
    features: list[FeatureOut]


class FeatureStatesOut(BaseModel):
    """公开只读接口：key 到是否启用的映射。"""

    features: dict[str, bool]


class FeatureUpdateIn(BaseModel):
    enabled: bool


class MailOutboundStatusOut(BaseModel):
    account_key: str
    source: str
    address_masked: str | None = None
    smtp_host: str
    smtp_port: int
    smtp_security: str
    imap_host: str | None = None
    imap_port: int
    daily_send_limit: int
    sent_count: int
    failed_count: int
    last_sent_at: UtcDatetime | None = None
    cooldown_until: UtcDatetime | None = None
    last_error: str | None = None


class ServiceMailboxBindingOut(BaseModel):
    steam_id: str
    nickname: str | None = None
    mailbox_source: str | None = None
    address_masked: str | None = None


class MailStatusOut(BaseModel):
    mail_mode: str
    email_verification_required: bool
    quota_date: str
    quota_timezone: str
    default_configured: bool
    default_address_masked: str | None = None
    service_default_configured: bool = False
    service_default_address_masked: str | None = None
    outbound_mailboxes: list[MailOutboundStatusOut]
    service_bindings: list[ServiceMailboxBindingOut]


SteamIdInput = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=256)
]


class SteamBindRequest(BaseModel):
    steam_id: SteamIdInput


class SteamBindingOut(BaseModel):
    bound: bool
    steam_account: SteamAccountOut | None = None


class SteamBindPreviewOut(BaseModel):
    """绑定前的 Steam 公开资料预览；只用于前端确认，不落库。"""

    steam_id: str
    personaname: str | None = None
    avatar_url: str | None = None
    profile_url: str | None = None


class SteamFriendOut(BaseModel):
    steam_id: str
    relationship: str = "friend"
    friend_since: UtcDatetime | None = None
    personaname: str | None = None
    profile_url: str | None = None
    avatar_url: str | None = None
    persona_state: int | None = None
    game_id: str | None = None
    game_name: str | None = None


class SteamFriendsOut(BaseModel):
    friends: list[SteamFriendOut]
    synced_at: UtcDatetime | None = None
    source: Literal["steam", "cache"] = "steam"


class ServiceFriendOut(BaseModel):
    """服务账号好友；若该 Steam 已被站点账号绑定，则带上站点账号信息。"""

    steam_id: str
    personaname: str | None = None
    profile_url: str | None = None
    avatar_url: str | None = None
    user_id: int | None = None
    username: str | None = None


class SteamServiceFriendsOut(BaseModel):
    service_steam_id: str | None = None
    service_personaname: str | None = None
    service_avatar_url: str | None = None
    friend_count: int
    matched_count: int
    friends: list[ServiceFriendOut]
    synced_at: UtcDatetime | None = None
    source: Literal["steam", "cache"] = "cache"


class GiftEligibilityOut(BaseModel):
    """服务账号向当前绑定账号赠送游戏的资格判断结果。"""

    eligible: bool
    reason: Literal[
        GiftEligibilityReason.ELIGIBLE,
        GiftEligibilityReason.NOT_FRIEND,
        GiftEligibilityReason.TOO_RECENT,
        GiftEligibilityReason.UNKNOWN,
        GiftEligibilityReason.CHECK_DISABLED,
    ]
    service_steam_id: str | None = None
    service_personaname: str | None = None
    service_avatar_url: str | None = None
    friend_since: UtcDatetime | None = None
    friendship_days: int | None = None
    required_friend_days: int
    source: FriendSinceSource = FriendSinceSource.UNKNOWN
    eligible_at: UtcDatetime | None = None
    checked_at: UtcDatetime
    balance_status: WalletBalanceStatus = WalletBalanceStatus.UNKNOWN
    balance_cents: int | None = None
    balance_currency: str | None = None
    balance_formatted: str | None = None
    balance_error: str | None = None


class GiftProviderOut(BaseModel):
    """可选的游戏赠送服务账号，以及该账号对当前用户的赠送资格。"""

    steam_id: str
    nickname: str | None = None
    avatar_url: str | None = None
    eligible: bool = False
    reason: GiftEligibilityReason = GiftEligibilityReason.UNAVAILABLE
    friendship_days: int | None = None
    required_friend_days: int = 0
    error: str | None = None
    balance_status: WalletBalanceStatus = WalletBalanceStatus.UNKNOWN
    balance_cents: int | None = None
    balance_currency: str | None = None
    balance_formatted: str | None = None
    balance_error: str | None = None


class ServiceFriendRequestOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    target_steam_id: str
    service_steam_id: str
    status: FriendRequestStatus
    attempts: int
    error: str | None = None
    created_at: UtcDatetime
    updated_at: UtcDatetime
    expires_at: UtcDatetime | None = None
    resolved_at: UtcDatetime | None = None


GiftMessageInput = Annotated[str, StringConstraints(strip_whitespace=True, max_length=512)]
GiftSignatureInput = Annotated[str, StringConstraints(strip_whitespace=True, max_length=128)]


class SteamGamePriceOut(BaseModel):
    """商店价格快照；金额单位为最小货币单位（人民币为分）。"""

    currency: str | None = None
    initial_cents: int | None = None
    final_cents: int | None = None
    discount_percent: int | None = None
    initial_formatted: str | None = None
    final_formatted: str | None = None


class SteamGameSummaryOut(BaseModel):
    app_id: int
    name: str
    image_url: str | None = None
    price: SteamGamePriceOut | None = None
    purchasable: bool | None = None
    purchase_block_reason: str | None = None
    category: str | None = None


class SteamGameListOut(BaseModel):
    games: list[SteamGameSummaryOut]
    total: int
    source: Literal["steam"] = "steam"


class SteamGameDetailOut(BaseModel):
    app_id: int
    name: str
    type: str | None = None
    is_free: bool = False
    short_description: str | None = None
    header_image: str | None = None
    developers: str | None = None
    publishers: str | None = None
    release_date: str | None = None
    price: SteamGamePriceOut | None = None
    purchasable: bool | None = None
    purchase_block_reason: str | None = None


class GameOrderCreate(BaseModel):
    app_id: int = Field(gt=0)
    provider_steam_id: str | None = None
    message: GiftMessageInput = ""
    signature: GiftSignatureInput = ""


class GameOrderOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    app_id: int
    game_name: str
    recipient_steam_id: str
    service_steam_id: str | None = None
    price_cents: int
    currency: str
    price_formatted: str | None = None
    reserved_cents: int = 0
    reserved_currency: str | None = None
    reservation_released_at: UtcDatetime | None = None
    status: GameOrderStatus
    error: str | None = None
    message: str | None = None
    signature: str | None = None
    gift_id: str | None = None
    purchase_status: GamePurchaseStatus = GamePurchaseStatus.NONE
    purchase_attempts: int = 0
    purchase_reference: str | None = None
    purchase_cents: int | None = None
    purchase_currency: str | None = None
    purchased_at: UtcDatetime | None = None
    purchase_error: str | None = None
    created_at: UtcDatetime
    updated_at: UtcDatetime
    expires_at: UtcDatetime | None = None
    paid_at: UtcDatetime | None = None
    gifted_at: UtcDatetime | None = None


class PaymentCallbackIn(BaseModel):
    order_id: int = Field(gt=0)
    payment_reference: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)
    ]


# --- Steam 社区奖励 ---

AwardReactionId = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True,
        min_length=1,
        max_length=32,
        pattern=r"^\d+$",
    ),
]


class AwardPricingOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    product_key: str
    free_mode: bool
    currency: str
    price_cents_per_1000_points: int
    updated_at: UtcDatetime


class AwardPricingUpdate(BaseModel):
    free_mode: bool | None = None
    price_cents_per_1000_points: int | None = Field(default=None, ge=0)
    currency: Literal["CNY"] | None = None


class AwardProviderOut(BaseModel):
    steam_id: str
    nickname: str | None = None
    avatar_url: str | None = None
    points: int | None = None
    reserved_points: int
    available_points: int | None = None
    selectable: bool
    reason: AwardProviderReason
    giftable_reactionids: list[str]
    gifted_reactionids: list[str]


PublicAwardProviderReason = Literal[
    AwardProviderReason.OK,
    AwardProviderReason.INSUFFICIENT_POINTS,
    AwardProviderReason.POINTS_UNAVAILABLE,
    AwardProviderReason.COOKIE_EXPIRED,
]


class PublicAwardProviderOut(BaseModel):
    steam_id: str
    nickname: str | None = None
    avatar_url: str | None = None
    points: int | None = None
    available_points: int | None = None
    selectable: bool
    reason: PublicAwardProviderReason


class AwardOut(BaseModel):
    reactionid: str
    title: str | None = None
    points_cost: int


class AwardShowcaseOut(BaseModel):
    """无需登录的公开目录；不包含 target / obtained / orders / reserved_points。"""

    product_key: str
    pricing: AwardPricingOut
    award_catalog: list[AwardOut]
    providers: list[PublicAwardProviderOut]
    updated_at: UtcDatetime
    stale: bool = False


class AwardCatalogOut(AwardOut):
    obtained: bool = False


class AwardTargetOut(BaseModel):
    steam_id: str
    personaname: str | None = None
    avatar_url: str | None = None
    profile_public: bool


class AwardOfferOut(BaseModel):
    product_key: str
    target: AwardTargetOut
    obtained_reactionids: list[str]
    awards: list[AwardOut]
    award_catalog: list[AwardCatalogOut]
    total_points: int
    pricing: AwardPricingOut
    free_mode: bool
    currency: str
    price_cents_per_1000_points: int
    list_price_cents: int
    price_cents: int
    price_formatted: str
    list_price_formatted: str
    providers: list[AwardProviderOut]


class AwardOrderCreate(BaseModel):
    provider_steam_id: Annotated[
        str,
        StringConstraints(
            strip_whitespace=True,
            min_length=17,
            max_length=17,
            pattern=r"^\d{17}$",
        ),
    ]
    reactionids: list[AwardReactionId] = Field(min_length=1)


class AwardOrderItemOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    reactionid: str
    title: str | None = None
    points_cost: int
    status: AwardOrderItemStatus
    error: str | None = None
    attempted_at: UtcDatetime | None = None
    sent_at: UtcDatetime | None = None


class AwardOrderOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    provider_steam_id: str
    provider_nickname: str | None = None
    target_steam_id: str
    target_personaname: str | None = None
    currency: str
    price_cents: int
    list_price_cents: int
    price_formatted: str | None = None
    required_points: int
    free_mode: bool
    status: AwardOrderStatus
    points_before: int | None = None
    points_after: int | None = None
    payment_reference: str | None = None
    error: str | None = None
    created_at: UtcDatetime
    updated_at: UtcDatetime
    paid_at: UtcDatetime | None = None
    delivered_at: UtcDatetime | None = None
    expires_at: UtcDatetime | None = None
    items: list[AwardOrderItemOut] = Field(default_factory=list)
