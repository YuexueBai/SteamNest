from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from app.core.domain_types import (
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


class GamePricingOut(BaseModel):
    """游戏赠送当前生效的站内折扣系数配置。"""

    rate_bps: int
    rate: float
    label: str
    mode: Literal["fixed", "dynamic"] = "fixed"


class SteamGamePriceOut(BaseModel):
    """商店价格快照；金额单位为最小货币单位（人民币为分）。"""

    currency: str | None = None
    initial_cents: int | None = None
    final_cents: int | None = None
    discount_percent: int | None = None
    initial_formatted: str | None = None
    final_formatted: str | None = None
    # 按站内折扣系数折算后的客户实付金额（按 0.01 向下取整）。
    payable_cents: int | None = None
    payable_formatted: str | None = None
    discount_rate_bps: int | None = None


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


class SteamBundleIncludedItemOut(BaseModel):
    app_id: int | None = None
    package_id: int | None = None
    name: str


class SteamPurchaseOptionOut(BaseModel):
    option_key: str
    item_type: Literal["package", "bundle"]
    option_kind: Literal["game_edition", "bundle_cts", "bundle_mpt", "dlc", "package"]
    package_id: int | None = None
    bundle_id: int | None = None
    target_app_id: int | None = None
    parent_app_id: int | None = None
    name: str
    image_url: str | None = None
    price: SteamGamePriceOut | None = None
    is_giftable: bool = True
    requires_base_game: bool = False
    requires_recipient_quote: bool = False
    bundle_type: Literal["complete_the_set", "must_purchase_together"] | None = None
    bundle_discount_pct: int | None = None
    included_items: list[SteamBundleIncludedItemOut] = Field(default_factory=list)
    purchasable: bool | None = None
    purchase_block_reason: str | None = None


class SteamStorePageOptionGroupsOut(BaseModel):
    editions: list[SteamPurchaseOptionOut] = Field(default_factory=list)
    bundles: list[SteamPurchaseOptionOut] = Field(default_factory=list)
    dlcs: list[SteamPurchaseOptionOut] = Field(default_factory=list)


class SteamStorePageOptionsOut(BaseModel):
    app_id: int
    name: str
    header_image: str | None = None
    short_description: str | None = None
    store_url: str | None = None
    is_multi_option: bool = False
    default_option_key: str | None = None
    preselected_option_key: str | None = None
    groups: SteamStorePageOptionGroupsOut


class SteamStoreResolveIn(BaseModel):
    input: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=512)
    ]
    provider_steam_id: str | None = None


class SteamGiftQuoteIn(BaseModel):
    item_type: Literal["package", "bundle"] = "package"
    package_id: int | None = Field(default=None, gt=0)
    bundle_id: int | None = Field(default=None, gt=0)
    app_id: int | None = Field(default=None, ge=0)
    target_app_id: int | None = Field(default=None, gt=0)
    option_name: str | None = Field(default=None, max_length=512)
    list_price_cents: int | None = Field(default=None, ge=0)
    provider_steam_id: str | None = None
    refresh: bool = False

    @model_validator(mode="after")
    def _validate_target(self) -> "SteamGiftQuoteIn":
        if self.item_type == "bundle":
            if self.bundle_id is None:
                raise ValueError("bundle_id is required when item_type is 'bundle'")
        else:
            if self.package_id is None:
                raise ValueError("package_id is required when item_type is 'package'")
        return self


class SteamQuotedPackageOut(BaseModel):
    package_id: int
    base_cents: int = 0
    discount_cents: int = 0
    final_cents: int = 0


class SteamGiftQuoteOut(BaseModel):
    giftable: bool
    block_reason: str | None = None
    block_message: str | None = None
    required_app_id: int | None = None
    quote_id: str | None = None
    expires_at: UtcDatetime | None = None
    price: SteamGamePriceOut | None = None
    base_cents: int | None = None
    discount_cents: int | None = None
    list_price_cents: int | None = None
    deducted_cents: int | None = None
    included_packages: list[SteamQuotedPackageOut] = Field(default_factory=list)
    purchasable: bool | None = None
    purchase_block_reason: str | None = None


class GameOrderCreate(BaseModel):
    app_id: int | None = Field(default=None, ge=0)
    item_type: Literal["package", "bundle"] = "package"
    package_id: int | None = Field(default=None, gt=0)
    bundle_id: int | None = Field(default=None, gt=0)
    target_app_id: int | None = Field(default=None, gt=0)
    option_name: str | None = Field(default=None, max_length=512)
    quote_id: str | None = Field(default=None, max_length=64)
    provider_steam_id: str | None = None

    @model_validator(mode="after")
    def _validate_item(self) -> "GameOrderCreate":
        has_app = self.app_id is not None and self.app_id > 0
        if not (has_app or self.package_id is not None or self.bundle_id is not None):
            raise ValueError("At least one of app_id, package_id, or bundle_id is required")
        if self.item_type == "bundle" and self.bundle_id is None:
            raise ValueError("bundle_id is required when item_type is 'bundle'")
        return self


class GameOrderOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    app_id: int
    game_name: str
    item_type: str = "package"
    package_id: int | None = None
    bundle_id: int | None = None
    target_app_id: int | None = None
    option_name: str | None = None
    recipient_steam_id: str
    service_steam_id: str | None = None
    price_cents: int
    steam_price_cents: int | None = None
    discount_rate_bps: int | None = None
    currency: str
    price_formatted: str | None = None
    reserved_cents: int = 0
    reserved_currency: str | None = None
    reservation_released_at: UtcDatetime | None = None
    status: GameOrderStatus
    error: str | None = None
    gift_id: str | None = None
    purchase_status: GamePurchaseStatus = GamePurchaseStatus.NONE
    purchase_attempts: int = 0
    purchase_reference: str | None = None
    purchase_cents: int | None = None
    purchase_currency: str | None = None
    purchased_at: UtcDatetime | None = None
    purchase_error: str | None = None
    refund_reference: str | None = None
    refunded_cents: int | None = None
    refunded_at: UtcDatetime | None = None
    refund_reason: str | None = None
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


class PaymentConfigOut(BaseModel):
    """公开支付配置：告知前端当前支付模式、PC 展示模式、沙箱标记与最终交货开关状态。"""

    payment_mode: Literal["alipay", "callback"]
    alipay_enabled: bool
    alipay_sandbox: bool
    alipay_pc_mode: Literal["embed", "redirect"] = "redirect"
    alipay_wap_enabled: bool = True
    game_delivery_enabled: bool = True
    award_delivery_enabled: bool = True


class AlipayCheckoutRequest(BaseModel):
    order_type: Literal["game", "award"]
    order_id: int = Field(gt=0)
    channel: Literal["auto", "page", "wap"] = "auto"
    qr_width: int | None = Field(default=None, ge=120, le=320)
    return_origin: str | None = Field(default=None, max_length=256)
    quit_url: str | None = Field(default=None, max_length=400)


class AlipayCheckoutOut(BaseModel):
    order_type: Literal["game", "award"]
    order_id: int
    out_trade_no: str
    subject: str
    total_amount: str
    flow: Literal["page", "wap"] = "page"
    pc_mode: Literal["embed", "redirect"] | None = None
    pay_url: str
    form_html: str
    form_action: str | None = None
    form_fields: dict[str, str] | None = None
    embed_pay_url: str | None = None
    embed_form_html: str | None = None
    expires_at: UtcDatetime | None = None
    sandbox: bool


class AlipaySyncOut(BaseModel):
    order_type: Literal["game", "award"]
    order_id: int
    out_trade_no: str
    paid: bool
    order_status: str
    trade_status: str | None = None
    trade_no: str | None = None
    message: str


class AdminRefundRequest(BaseModel):
    reason: str | None = Field(default=None, max_length=256)
    offline: bool = False
    force: bool = False
    voucher: str | None = Field(default=None, max_length=128)
    refund_amount_cents: int | None = Field(default=None, gt=0)


class RefundBreakdownOut(BaseModel):
    order_price_cents: int
    requested_refund_cents: int
    is_partial: bool
    delivered_items: int = 0
    undelivered_items: int = 0
    delivered_points: int = 0
    undelivered_points: int = 0


class AdminRefundOut(BaseModel):
    order_type: Literal["game", "award"]
    order_id: int
    order_status: str
    refund_reference: str | None = None
    refunded_cents: int
    refund_reason: str | None = None
    alipay_refunded: bool = False
    already_refunded: bool = False
    refund_breakdown: RefundBreakdownOut | None = None
    message: str


class PaymentAuditLogOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    event_type: str
    order_type: str | None = None
    order_id: int | None = None
    out_trade_no: str | None = None
    out_request_no: str | None = None
    amount_cents: int | None = None
    operator: str | None = None
    voucher: str | None = None
    detail: str | None = None
    created_at: UtcDatetime


class BillReconcileRequest(BaseModel):
    bill_date: Annotated[
        str,
        StringConstraints(
            strip_whitespace=True,
            pattern=r"^\d{4}-\d{2}-\d{2}$",
        ),
    ]


class BillReconcileDiscrepancyOut(BaseModel):
    kind: str
    out_trade_no: str
    order_type: str | None = None
    order_id: int | None = None
    alipay_amount_cents: int | None = None
    local_amount_cents: int | None = None
    detail: str


class BillReconcileOut(BaseModel):
    bill_date: str
    bill_available: bool
    total_bill_records: int
    matched_count: int
    discrepancy_count: int
    discrepancies: list[BillReconcileDiscrepancyOut] = Field(default_factory=list)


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
    currency: str
    price_cents_per_1000_points: int
    updated_at: UtcDatetime


class AwardPricingUpdate(BaseModel):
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
    status: AwardOrderStatus
    points_before: int | None = None
    points_after: int | None = None
    payment_reference: str | None = None
    refund_reference: str | None = None
    refunded_cents: int | None = None
    refunded_at: UtcDatetime | None = None
    refund_reason: str | None = None
    error: str | None = None
    created_at: UtcDatetime
    updated_at: UtcDatetime
    paid_at: UtcDatetime | None = None
    delivered_at: UtcDatetime | None = None
    expires_at: UtcDatetime | None = None
    items: list[AwardOrderItemOut] = Field(default_factory=list)
