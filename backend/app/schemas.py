from datetime import datetime, timezone
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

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


class Credentials(BaseModel):
    username: Username
    password: Password


class UserOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    username: str


class TokenOut(BaseModel):
    access_token: str
    token_type: Literal["bearer"] = "bearer"
    expires_at: datetime


# --- 管理后台与功能开关（需求 9） ---


class AdminOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    username: str


class FeatureOut(BaseModel):
    key: str
    name: str
    description: str
    enabled: bool
    updated_at: datetime | None = None
    updated_by: str | None = None

    @field_validator("updated_at", mode="before")
    @classmethod
    def _assume_utc(cls, value: object) -> object:
        # SQLite 会丢失 DateTime(timezone=True) 的时区信息，返回给前端前补回 UTC。
        if isinstance(value, datetime) and value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value


class FeatureListOut(BaseModel):
    features: list[FeatureOut]


class FeatureStatesOut(BaseModel):
    """公开只读接口：key 到是否启用的映射。"""

    features: dict[str, bool]


class FeatureUpdateIn(BaseModel):
    enabled: bool


SteamIdInput = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=256)]


class SteamBindRequest(BaseModel):
    steam_id: SteamIdInput


class SteamAccountOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    steam_id: str
    bound_at: datetime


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
    friend_since: datetime | None = None
    personaname: str | None = None
    profile_url: str | None = None
    avatar_url: str | None = None
    persona_state: int | None = None
    game_id: str | None = None
    game_name: str | None = None


class SteamFriendsOut(BaseModel):
    friends: list[SteamFriendOut]
    synced_at: datetime | None = None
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
    friend_count: int
    matched_count: int
    friends: list[ServiceFriendOut]
    synced_at: datetime | None = None
    # steam：本次实时回源；cache：来自长期好友缓存。
    source: Literal["steam", "cache"] = "cache"


class GiftEligibilityOut(BaseModel):
    """服务账号向当前绑定账号赠送游戏的资格判断结果（需求 8）。"""

    eligible: bool
    reason: Literal[
        "eligible",
        "not_friend",
        "friendship_too_recent",
        "friend_since_unknown",
        "check_disabled",
    ]
    service_steam_id: str | None = None
    friend_since: datetime | None = None
    friendship_days: int | None = None
    required_friend_days: int
    # steam_api / user_friend_list 是 Steam 返回的精确时间；
    # friend_request / service_friend_cache 是项目内记录的时间上界。
    source: Literal[
        "steam_api",
        "user_friend_list",
        "friend_request",
        "service_friend_cache",
        "unknown",
    ] = "unknown"
    # 好友时长满足要求的最早时间（未满足且时间已知时返回）。
    eligible_at: datetime | None = None
    checked_at: datetime

    @field_validator("friend_since", "eligible_at", "checked_at", mode="before")
    @classmethod
    def _assume_utc(cls, value: object) -> object:
        # SQLite 会丢失 DateTime(timezone=True) 的时区信息，返回给前端前补回 UTC。
        if isinstance(value, datetime) and value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value


class ServiceFriendRequestOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    target_steam_id: str
    service_steam_id: str
    status: Literal["pending", "accepted", "cancelled", "failed"]
    attempts: int
    error: str | None = None
    created_at: datetime
    updated_at: datetime
    expires_at: datetime | None = None
    resolved_at: datetime | None = None

    @field_validator("created_at", "updated_at", "expires_at", "resolved_at", mode="before")
    @classmethod
    def _assume_utc(cls, value: object) -> object:
        # SQLite 会丢失 DateTime(timezone=True) 的时区信息，返回给前端前补回 UTC。
        if isinstance(value, datetime) and value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value


GiftIdInput = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=32, pattern=r"^\d+$"),
]
GiftMessageInput = Annotated[str, StringConstraints(strip_whitespace=True, max_length=512)]
GiftSignatureInput = Annotated[str, StringConstraints(strip_whitespace=True, max_length=128)]


class SteamGiftCreate(BaseModel):
    gift_id: GiftIdInput
    recipient_steam_id: SteamIdInput
    message: GiftMessageInput = ""
    signature: GiftSignatureInput = ""


class SteamGiftOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    gift_id: str
    recipient_steam_id: str
    recipient_name: str | None = None
    message: str | None = None
    signature: str | None = None
    status: str
    error: str | None = None
    created_at: datetime
    sent_at: datetime | None = None


class SteamGiftInventoryItemOut(BaseModel):
    gift_id: str
    app_id: int | None = None
    game_name: str | None = None
    icon_url: str | None = None


class SteamGiftInventoryOut(BaseModel):
    gifts: list[SteamGiftInventoryItemOut]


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
    # 服务账号库存中当前可用的礼物副本数量。
    available_gifts: int = 0
    # featured 接口会带上所属分类（top_sellers / new_releases / specials）。
    category: str | None = None


class SteamGameListOut(BaseModel):
    games: list[SteamGameSummaryOut]
    total: int
    page: int = 1
    page_size: int = 20
    # steam：商店实时搜索/推荐；catalog：本地游戏大全。
    source: Literal["steam", "catalog"] = "catalog"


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
    available_gifts: int = 0


class SteamGameCatalogSyncOut(BaseModel):
    app_count: int
    synced_at: datetime


class GameOrderCreate(BaseModel):
    app_id: int = Field(gt=0)
    message: GiftMessageInput = ""
    signature: GiftSignatureInput = ""


class GameOrderOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    app_id: int
    game_name: str
    recipient_steam_id: str
    price_cents: int
    currency: str
    price_formatted: str | None = None
    status: Literal["pending_payment", "paid", "gifted", "cancelled"]
    error: str | None = None
    message: str | None = None
    signature: str | None = None
    gift_id: str | None = None
    created_at: datetime
    updated_at: datetime
    expires_at: datetime | None = None
    paid_at: datetime | None = None
    gifted_at: datetime | None = None

    @field_validator(
        "created_at",
        "updated_at",
        "expires_at",
        "paid_at",
        "gifted_at",
        mode="before",
    )
    @classmethod
    def _assume_utc(cls, value: object) -> object:
        # SQLite 会丢失 DateTime(timezone=True) 的时区信息，返回给前端前补回 UTC。
        if isinstance(value, datetime) and value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value


class PaymentCallbackIn(BaseModel):
    order_id: int = Field(gt=0)
    payment_reference: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)
    ]


# --- Steam 社区奖励（需求 10） ---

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
    updated_at: datetime

    @field_validator("updated_at", mode="before")
    @classmethod
    def _assume_utc(cls, value: object) -> object:
        if isinstance(value, datetime) and value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value


class AwardPricingUpdate(BaseModel):
    free_mode: bool | None = None
    price_cents_per_1000_points: int | None = Field(default=None, ge=0)
    currency: Literal["CNY"] | None = None


class AwardProviderOut(BaseModel):
    steam_id: str
    nickname: str | None = None
    # Steam 公开头像；未配置 Web API Key 或读取失败时为空，前端回退到首字母头像。
    avatar_url: str | None = None
    # Cookie 失效或查询失败时点数相关字段为空。
    points: int | None = None
    reserved_points: int
    available_points: int | None = None
    selectable: bool
    reason: Literal[
        "ok",
        "insufficient_points",
        "target_is_provider",
        "cookie_expired",
        "points_unavailable",
    ]


# 公开目录只描述服务账号的全局状态；target_is_provider 属于绑定后的个人化 offer。
PublicAwardProviderReason = Literal[
    "ok",
    "insufficient_points",
    "points_unavailable",
    "cookie_expired",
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
    updated_at: datetime
    stale: bool = False

    @field_validator("updated_at", mode="before")
    @classmethod
    def _assume_utc(cls, value: object) -> object:
        if isinstance(value, datetime) and value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value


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
    # 兼容管理端定价结构；同时保留扁平字段方便前端直接使用。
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
    status: Literal["pending", "sent", "failed"]
    error: str | None = None
    attempted_at: datetime | None = None
    sent_at: datetime | None = None

    @field_validator("attempted_at", "sent_at", mode="before")
    @classmethod
    def _assume_utc(cls, value: object) -> object:
        if isinstance(value, datetime) and value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value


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
    status: Literal[
        "pending_payment",
        "paid",
        "delivered",
        "partially_delivered",
        "failed",
        "cancelled",
    ]
    points_before: int | None = None
    points_after: int | None = None
    payment_reference: str | None = None
    error: str | None = None
    created_at: datetime
    updated_at: datetime
    paid_at: datetime | None = None
    delivered_at: datetime | None = None
    expires_at: datetime | None = None
    items: list[AwardOrderItemOut] = Field(default_factory=list)

    @field_validator(
        "created_at",
        "updated_at",
        "paid_at",
        "delivered_at",
        "expires_at",
        mode="before",
    )
    @classmethod
    def _assume_utc(cls, value: object) -> object:
        if isinstance(value, datetime) and value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value
