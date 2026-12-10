from datetime import datetime

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base
from app.core.domain_types import (
    AwardOrderItemStatus,
    AwardOrderStatus,
    EmailVerificationPurpose,
    EmailVerificationStatus,
    FriendRequestStatus,
    GameOrderStatus,
    GamePurchaseStatus,
    RefundTaskStatus,
)


class User(Base):
    __tablename__ = "users"
    __table_args__ = (
        UniqueConstraint("username", name="uq_users_username"),
        UniqueConstraint("email", name="uq_users_email"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    username: Mapped[str] = mapped_column(String(32), nullable=False)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    # 规范化小写邮箱；存量老用户可为 NULL，新注册启用邮箱验证后非空且全局唯一。
    email: Mapped[str | None] = mapped_column(String(255), nullable=True)
    email_verified_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    token: Mapped["Token | None"] = relationship(
        back_populates="user",
        cascade="all, delete-orphan",
        passive_deletes=True,
        uselist=False,
    )
    steam_account: Mapped["SteamAccount | None"] = relationship(
        back_populates="user",
        cascade="all, delete-orphan",
        passive_deletes=True,
        uselist=False,
    )
    steam_friends: Mapped[list["SteamFriend"]] = relationship(
        back_populates="user",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )


class Token(Base):
    __tablename__ = "tokens"

    # user_id 同时是主键和外键：一个账号最多只有一个有效 Token。
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
    )
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.current_timestamp(),
    )

    user: Mapped[User] = relationship(back_populates="token")


class SteamAccount(Base):
    __tablename__ = "steam_accounts"

    # user_id 同时是主键和外键：一个账号最多只能绑定一个 Steam 账号。
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
    )
    # SteamID64 全局唯一：同一个 Steam 账号不能被多个站点账号绑定。
    steam_id: Mapped[str] = mapped_column(String(17), nullable=False, unique=True)
    bound_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.current_timestamp(),
    )

    user: Mapped[User] = relationship(back_populates="steam_account")


class SteamFriend(Base):
    __tablename__ = "steam_friends"
    __table_args__ = (
        UniqueConstraint("user_id", "friend_steam_id", name="uq_steam_friends_user_friend"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    friend_steam_id: Mapped[str] = mapped_column(String(17), nullable=False)
    relationship_type: Mapped[str] = mapped_column(String(32), nullable=False, default="friend")
    friend_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    personaname: Mapped[str | None] = mapped_column(String(128), nullable=True)
    profile_url: Mapped[str | None] = mapped_column(String(512), nullable=True)
    avatar_url: Mapped[str | None] = mapped_column(String(512), nullable=True)
    persona_state: Mapped[int | None] = mapped_column(Integer, nullable=True)
    game_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    game_name: Mapped[str | None] = mapped_column(String(256), nullable=True)
    synced_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    user: Mapped[User] = relationship(back_populates="steam_friends")


class ServiceFriend(Base):
    """服务账号好友的长期缓存；与站点用户解绑无关，仅跟随服务账号变化。"""

    __tablename__ = "service_friends"
    __table_args__ = (
        UniqueConstraint(
            "service_steam_id",
            "friend_steam_id",
            name="uq_service_friends_account_friend",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    service_steam_id: Mapped[str] = mapped_column(String(17), nullable=False, index=True)
    friend_steam_id: Mapped[str] = mapped_column(String(17), nullable=False)
    personaname: Mapped[str | None] = mapped_column(String(128), nullable=True)
    profile_url: Mapped[str | None] = mapped_column(String(512), nullable=True)
    avatar_url: Mapped[str | None] = mapped_column(String(512), nullable=True)
    synced_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class ServiceFriendSync(Base):
    """服务账号好友缓存的同步状态；即使好友数为 0 也能表示缓存已同步。"""

    __tablename__ = "service_friend_syncs"

    service_steam_id: Mapped[str] = mapped_column(String(17), primary_key=True)
    synced_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    friend_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class ServiceFriendship(Base):
    """服务账号与某个 Steam 账号成为好友的时间记录。

    Steam 社区好友页只暴露好友 ID/昵称，不暴露成为好友的时间，因此这里同时记录
    项目首次观察到好友关系的时间、好友请求被接受的时间（项目内记录），以及
    Steam Web API ``GetFriendList`` 返回的精确 ``friend_since``，用于赠送资格判断。

    好友关系从服务账号好友列表消失时，对应记录会随缓存一起删除；重新加好友后
    会重新开始计时，避免旧的成为好友时间被错误复用。
    """

    __tablename__ = "service_friendships"
    __table_args__ = (
        UniqueConstraint(
            "service_steam_id",
            "friend_steam_id",
            name="uq_service_friendships_account_friend",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    service_steam_id: Mapped[str] = mapped_column(String(17), nullable=False, index=True)
    friend_steam_id: Mapped[str] = mapped_column(String(17), nullable=False, index=True)
    # 项目第一次确认这段好友关系的时间（好友缓存首次看到或好友请求被接受）。
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # 项目内发起的好友请求被接受（或确认已是好友）的时间。
    accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Steam Web API GetFriendList 的 friend_since（精确的成为好友时间）。
    friend_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class ServiceFriendRequest(Base):
    """服务账号发给站点账号所绑定 Steam 账号的好友请求。

    每个站点账号最多保留一条记录；status=pending 的请求会占用服务账号好友位，
    超过 expires_at 仍未处理时由后台任务取消。
    """

    __tablename__ = "service_friend_requests"

    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
    )
    service_steam_id: Mapped[str] = mapped_column(String(17), nullable=False)
    target_steam_id: Mapped[str] = mapped_column(String(17), nullable=False)
    # pending / accepted / cancelled / failed
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default=FriendRequestStatus.PENDING.value, index=True
    )
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    error: Mapped[str | None] = mapped_column(String(512), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # pending 时为请求的自动取消时间；进入终态后清空。
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class GameOrder(Base):
    """游戏购买订单：下单按服务账号钱包余额预扣，支付后由该账号采购并赠送。"""

    __tablename__ = "game_orders"
    __table_args__ = (
        # 同一服务账号同时只允许一个订单处于「扣款中」；跨进程并发时由数据库兜底，
        # 避免两笔订单互相 abortPendingTransactions 或重复扣款。
        Index(
            "uq_game_orders_active_purchase",
            "service_steam_id",
            unique=True,
            sqlite_where=text("purchase_status = 'purchasing'"),
            postgresql_where=text("purchase_status = 'purchasing'"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    app_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    game_name: Mapped[str] = mapped_column(String(512), nullable=False)
    # 精准购买标的：package（游戏版本/DLC/子包）或 bundle（捆绑包）。
    item_type: Mapped[str] = mapped_column(String(16), nullable=False, default="package")
    package_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    bundle_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    target_app_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    option_name: Mapped[str | None] = mapped_column(String(512), nullable=True)
    # 下单时绑定的 SteamID64 快照；赠送前会再次核对绑定关系。
    recipient_steam_id: Mapped[str] = mapped_column(String(17), nullable=False)
    # 下单时选中的服务账号（SteamID64）；赠送时使用该账号的库存与会话。
    # 旧订单为空时回落到配置里的默认服务账号。
    service_steam_id: Mapped[str | None] = mapped_column(
        String(17), nullable=True, index=True
    )
    # 客户实付金额（分，按折扣系数对 Steam 价格折算并向下取整）。
    price_cents: Mapped[int] = mapped_column(Integer, nullable=False)
    # 下单时 Steam 商店实际结账价快照（分，服务账号钱包实际扣款金额）；旧订单为空时回退取 reserved_cents/price_cents。
    steam_price_cents: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # 下单时锁定的折扣系数快照（万分比，如 8100 = 8.1 折）。
    discount_rate_bps: Mapped[int | None] = mapped_column(Integer, nullable=True)
    currency: Mapped[str] = mapped_column(String(8), nullable=False)
    price_formatted: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # 下单时从该服务账号钱包预扣的金额与币种；非空且未释放才占用可用余额。
    # 旧订单没有这份快照，reserved_cents 为 0，不参与余额计算。
    reserved_cents: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    reserved_currency: Mapped[str | None] = mapped_column(String(8), nullable=True)
    # 取消 / 超时 / 解绑 / 赠送成功时写入；非空表示预扣已释放。
    reservation_released_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # pending_payment / paid / gifted / cancelled / refunding / refunded
    status: Mapped[str] = mapped_column(
        String(24),
        nullable=False,
        default=GameOrderStatus.PENDING_PAYMENT.value,
        index=True,
    )
    error: Mapped[str | None] = mapped_column(String(512), nullable=True)
    message: Mapped[str | None] = mapped_column(String(512), nullable=True)
    signature: Mapped[str | None] = mapped_column(String(128), nullable=True)
    gift_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # 自动购买流水：none / purchasing / purchased / failed / unconfirmed / dry_run。
    # purchased / unconfirmed 表示不能再自动扣款一次，只能等副本或人工核对。
    purchase_status: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default=GamePurchaseStatus.NONE.value,
        index=True,
    )
    purchase_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    purchase_reference: Mapped[str | None] = mapped_column(String(64), nullable=True)
    purchase_cents: Mapped[int | None] = mapped_column(Integer, nullable=True)
    purchase_currency: Mapped[str | None] = mapped_column(String(8), nullable=True)
    purchased_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    purchase_error: Mapped[str | None] = mapped_column(String(512), nullable=True)
    payment_reference: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # 退款流水：支付宝 out_request_no、实际已退金额（分）、退款时间与原因。
    refund_reference: Mapped[str | None] = mapped_column(String(128), nullable=True)
    refunded_cents: Mapped[int | None] = mapped_column(Integer, nullable=True)
    refunded_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    refund_reason: Mapped[str | None] = mapped_column(String(256), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # 未支付订单的余额预扣截止时间；支付或取消后清空。
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    gifted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class AdminUser(Base):
    """管理后台账号；与站点 users 表完全独立，不提供 HTTP 注册入口。"""

    __tablename__ = "admin_users"
    __table_args__ = (UniqueConstraint("username", name="uq_admin_users_username"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    username: Mapped[str] = mapped_column(String(32), nullable=False)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.current_timestamp(),
    )
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    token: Mapped["AdminToken | None"] = relationship(
        back_populates="admin",
        cascade="all, delete-orphan",
        passive_deletes=True,
        uselist=False,
    )


class AdminToken(Base):
    __tablename__ = "admin_tokens"

    # admin_id 同时是主键和外键：一个管理员最多只有一个有效 Token。
    admin_id: Mapped[int] = mapped_column(
        ForeignKey("admin_users.id", ondelete="CASCADE"),
        primary_key=True,
    )
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.current_timestamp(),
    )

    admin: Mapped[AdminUser] = relationship(back_populates="token")


class FeatureFlag(Base):
    """付费服务的上线开关；key 由代码中的 FEATURE_DEFINITIONS 固定。"""

    __tablename__ = "feature_flags"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_by_admin_id: Mapped[int | None] = mapped_column(
        ForeignKey("admin_users.id", ondelete="SET NULL"),
        nullable=True,
    )


class AwardPricing(Base):
    """社区奖励商品定价；固定只有一行（product_key=community_award_set）。"""

    __tablename__ = "award_pricing"

    product_key: Mapped[str] = mapped_column(String(32), primary_key=True)
    currency: Mapped[str] = mapped_column(String(8), nullable=False, default="CNY")
    # 每 1000 Steam 点数对应的价格（分）；默认 100 分即 1 元。
    price_cents_per_1000_points: Mapped[int] = mapped_column(
        Integer, nullable=False, default=100
    )
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class AwardOrder(Base):
    """Steam 社区奖励订单：按所选奖励点数计价，由服务账号逐项 AddReaction 交付。"""

    __tablename__ = "award_orders"
    __table_args__ = (
        Index("ix_award_orders_provider_status", "provider_steam_id", "status"),
        Index("ix_award_orders_user_status", "user_id", "status"),
        Index(
            "ix_award_orders_target_provider_status",
            "target_steam_id",
            "provider_steam_id",
            "status",
        ),
        Index("ix_award_orders_status_expires", "status", "expires_at"),
        Index(
            "uq_award_orders_user_pending",
            "user_id",
            unique=True,
            sqlite_where=text("status = 'pending_payment'"),
            postgresql_where=text("status = 'pending_payment'"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    provider_steam_id: Mapped[str] = mapped_column(String(17), nullable=False, index=True)
    provider_nickname: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # 收礼人固定为下单时的绑定 SteamID 快照。
    target_steam_id: Mapped[str] = mapped_column(String(17), nullable=False)
    target_personaname: Mapped[str | None] = mapped_column(String(128), nullable=True)
    currency: Mapped[str] = mapped_column(String(8), nullable=False, default="CNY")
    # 实收金额与按定价计算的原价快照；改价不影响老订单。
    price_cents: Mapped[int] = mapped_column(Integer, nullable=False)
    list_price_cents: Mapped[int] = mapped_column(Integer, nullable=False)
    price_formatted: Mapped[str | None] = mapped_column(String(32), nullable=True)
    required_points: Mapped[int] = mapped_column(Integer, nullable=False)
    # pending_payment / paid / delivering / delivered / partially_delivered / failed / cancelled / refunding / refunded
    status: Mapped[str] = mapped_column(
        String(24),
        nullable=False,
        default=AwardOrderStatus.PENDING_PAYMENT.value,
        index=True,
    )
    # 交付期间的独占租约令牌，防止超时抢占或并发写回导致重复发放/旧结果覆盖。
    delivery_lease_token: Mapped[str | None] = mapped_column(String(64), nullable=True)
    points_before: Mapped[int | None] = mapped_column(Integer, nullable=True)
    points_after: Mapped[int | None] = mapped_column(Integer, nullable=True)
    payment_reference: Mapped[str | None] = mapped_column(String(128), nullable=True)
    refund_reference: Mapped[str | None] = mapped_column(String(128), nullable=True)
    refunded_cents: Mapped[int | None] = mapped_column(Integer, nullable=True)
    refunded_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    refund_reason: Mapped[str | None] = mapped_column(String(256), nullable=True)
    error: Mapped[str | None] = mapped_column(String(512), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    items: Mapped[list["AwardOrderItem"]] = relationship(
        back_populates="order",
        cascade="all, delete-orphan",
        passive_deletes=True,
        order_by="AwardOrderItem.id",
        lazy="selectin",
    )


class AwardOrderItem(Base):
    """奖励订单中的单个社区奖励；只有回查确认出现后才标记 sent。"""

    __tablename__ = "award_order_items"
    __table_args__ = (
        UniqueConstraint("order_id", "reactionid", name="uq_award_order_items_order_reaction"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    order_id: Mapped[int] = mapped_column(
        ForeignKey("award_orders.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    reactionid: Mapped[str] = mapped_column(String(32), nullable=False)
    title: Mapped[str | None] = mapped_column(String(256), nullable=True)
    points_cost: Mapped[int] = mapped_column(Integer, nullable=False)
    # pending / sent / failed
    status: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default=AwardOrderItemStatus.PENDING.value,
        index=True,
    )
    error: Mapped[str | None] = mapped_column(String(512), nullable=True)
    attempted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    order: Mapped[AwardOrder] = relationship(back_populates="items")


class EmailVerificationCode(Base):
    """邮箱验证码记录；仅存加盐哈希，不存明文，预留注册/换绑/找回密码多用途。"""

    __tablename__ = "email_verification_codes"
    __table_args__ = (
        Index("ix_email_codes_purpose_email_created", "purpose", "email", "created_at"),
        Index("ix_email_codes_ip_created", "request_ip", "created_at"),
        Index("ix_email_codes_status_expires", "status", "expires_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    purpose: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default=EmailVerificationPurpose.REGISTER.value,
    )
    email: Mapped[str] = mapped_column(String(255), nullable=False)
    code_salt: Mapped[str] = mapped_column(String(32), nullable=False)
    code_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    sender_address: Mapped[str | None] = mapped_column(String(255), nullable=True)
    request_ip: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # sending / active / consumed / superseded / expired / send_failed
    status: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default=EmailVerificationStatus.SENDING.value,
    )
    failed_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=5)
    error: Mapped[str | None] = mapped_column(String(512), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class MailDailyQuota(Base):
    """按发信邮箱与自然日统计的发信计数与冷却状态（一期共享邮箱，二期按邮箱独立统计）。"""

    __tablename__ = "mail_daily_quotas"

    sender_address: Mapped[str] = mapped_column(String(255), primary_key=True)
    quota_date: Mapped[str] = mapped_column(String(10), primary_key=True)
    sent_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    failed_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    cooldown_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(String(512), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class CacheSnapshot(Base):
    """通用 L3 持久化缓存快照表（支持无 Redis 跨重启持久化与跨进程脏标记同步）。"""

    __tablename__ = "cache_snapshots"
    __table_args__ = (
        Index("ix_cache_snapshots_category", "category"),
        Index("ix_cache_snapshots_dirty_at", "dirty_at"),
    )

    cache_key: Mapped[str] = mapped_column(String(255), primary_key=True)
    category: Mapped[str] = mapped_column(String(64), nullable=False)
    payload_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    fetched_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    stale_until: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    dirty_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    dirty_reason: Mapped[str | None] = mapped_column(String(128), nullable=True)
    error_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_error: Mapped[str | None] = mapped_column(String(512), nullable=True)
    last_error_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    backoff_until: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class RefundTask(Base):
    """持久化异步退款与失败重试任务表，防止网络抖动或晚到付款造成资金滞留。"""

    __tablename__ = "refund_tasks"
    __table_args__ = (
        UniqueConstraint("order_type", "order_id", name="uq_refund_tasks_order"),
        Index("ix_refund_tasks_status_next_retry", "status", "next_retry_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    order_type: Mapped[str] = mapped_column(String(16), nullable=False)
    order_id: Mapped[int] = mapped_column(Integer, nullable=False)
    out_trade_no: Mapped[str] = mapped_column(String(64), nullable=False)
    out_request_no: Mapped[str] = mapped_column(String(64), nullable=False)
    payment_reference: Mapped[str | None] = mapped_column(String(128), nullable=True)
    amount_cents: Mapped[int] = mapped_column(Integer, nullable=False)
    reason: Mapped[str] = mapped_column(String(256), nullable=False)
    force: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # pending / succeeded / exhausted
    status: Mapped[str] = mapped_column(
        String(24),
        nullable=False,
        default=RefundTaskStatus.PENDING.value,
    )
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=10)
    last_error: Mapped[str | None] = mapped_column(String(512), nullable=True)
    next_retry_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    completed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class PaymentAuditLog(Base):
    """支付与退款关键事件审计表（验签/金额异常、在线/离线退款、CLI 重置、T+1 账单对账）。"""

    __tablename__ = "payment_audit_logs"
    __table_args__ = (
        Index("ix_payment_audit_logs_order", "order_type", "order_id"),
        Index("ix_payment_audit_logs_event_created", "event_type", "created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    order_type: Mapped[str | None] = mapped_column(String(16), nullable=True)
    order_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    out_trade_no: Mapped[str | None] = mapped_column(String(64), nullable=True)
    out_request_no: Mapped[str | None] = mapped_column(String(64), nullable=True)
    amount_cents: Mapped[int | None] = mapped_column(Integer, nullable=True)
    operator: Mapped[str | None] = mapped_column(String(64), nullable=True)
    voucher: Mapped[str | None] = mapped_column(String(128), nullable=True)
    detail: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
