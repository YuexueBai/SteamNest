from datetime import datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, String, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base


class User(Base):
    __tablename__ = "users"
    __table_args__ = (UniqueConstraint("username", name="uq_users_username"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    username: Mapped[str] = mapped_column(String(32), nullable=False)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)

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
    steam_gifts: Mapped[list["SteamGift"]] = relationship(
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
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending", index=True)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    error: Mapped[str | None] = mapped_column(String(512), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # pending 时为请求的自动取消时间；进入终态后清空。
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class SteamGame(Base):
    """Steam 游戏目录（来自 ISteamApps/GetAppList），下单时再取实时价格。"""

    __tablename__ = "steam_games"

    app_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(512), nullable=False, index=True)
    # appdetails 缓存字段；未查询过详情时为空。
    type: Mapped[str | None] = mapped_column(String(32), nullable=True)
    is_free: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    header_image: Mapped[str | None] = mapped_column(String(512), nullable=True)
    short_description: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    developers: Mapped[str | None] = mapped_column(String(512), nullable=True)
    publishers: Mapped[str | None] = mapped_column(String(512), nullable=True)
    release_date: Mapped[str | None] = mapped_column(String(64), nullable=True)
    price_currency: Mapped[str | None] = mapped_column(String(8), nullable=True)
    price_initial_cents: Mapped[int | None] = mapped_column(Integer, nullable=True)
    price_final_cents: Mapped[int | None] = mapped_column(Integer, nullable=True)
    price_discount_percent: Mapped[int | None] = mapped_column(Integer, nullable=True)
    price_initial_formatted: Mapped[str | None] = mapped_column(String(32), nullable=True)
    price_final_formatted: Mapped[str | None] = mapped_column(String(32), nullable=True)
    price_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    synced_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class SteamGameCatalogSync(Base):
    """本地游戏目录的同步状态；固定只有一行（id=1）。"""

    __tablename__ = "steam_game_catalog_syncs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    synced_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    app_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class ServiceGift(Base):
    """服务账号库存中未拆开的礼物副本，用于自动匹配用户下单的游戏。"""

    __tablename__ = "service_gifts"

    gift_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    service_steam_id: Mapped[str] = mapped_column(String(17), nullable=False, index=True)
    app_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    game_name: Mapped[str | None] = mapped_column(String(256), nullable=True)
    # available / reserved / sent
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="available", index=True)
    order_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    synced_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    reserved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ServiceGiftSync(Base):
    """服务账号礼物库存缓存状态；即使库存为 0 也能表示已经同步过。"""

    __tablename__ = "service_gift_syncs"

    service_steam_id: Mapped[str] = mapped_column(String(17), primary_key=True)
    synced_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    gift_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class GameOrder(Base):
    """游戏购买订单：用户选择游戏并支付后，由服务账号赠送一份库存礼物副本。"""

    __tablename__ = "game_orders"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    app_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    game_name: Mapped[str] = mapped_column(String(512), nullable=False)
    # 下单时绑定的 SteamID64 快照；赠送前会再次核对绑定关系。
    recipient_steam_id: Mapped[str] = mapped_column(String(17), nullable=False)
    price_cents: Mapped[int] = mapped_column(Integer, nullable=False)
    currency: Mapped[str] = mapped_column(String(8), nullable=False)
    price_formatted: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # pending_payment / paid / gifted / cancelled
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="pending_payment", index=True)
    error: Mapped[str | None] = mapped_column(String(512), nullable=True)
    message: Mapped[str | None] = mapped_column(String(512), nullable=True)
    signature: Mapped[str | None] = mapped_column(String(128), nullable=True)
    gift_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    payment_reference: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # 未支付订单的礼物锁定截止时间；支付或取消后清空。
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    gifted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class SteamGift(Base):
    __tablename__ = "steam_gifts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    # Steam 库存礼物副本的 ID（sendgift 链接里的数字）。
    gift_id: Mapped[str] = mapped_column(String(32), nullable=False)
    recipient_steam_id: Mapped[str] = mapped_column(String(17), nullable=False)
    recipient_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    message: Mapped[str | None] = mapped_column(String(512), nullable=True)
    signature: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # pending / sent / failed
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending", index=True)
    error: Mapped[str | None] = mapped_column(String(512), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.current_timestamp(),
    )
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    user: Mapped[User] = relationship(back_populates="steam_gifts")


class AdminUser(Base):
    """管理后台账号（需求 9）；与站点 users 表完全独立，不提供注册入口。"""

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
    """付费服务的上线开关（需求 9）；key 由代码中的 FEATURE_DEFINITIONS 固定。"""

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
    # 测试期默认免费：订单实收 0 元，但保留按定价计算的原价快照。
    free_mode: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    currency: Mapped[str] = mapped_column(String(8), nullable=False, default="CNY")
    # 每 1000 Steam 点数对应的价格（分）；默认 100 分即 1 元。
    price_cents_per_1000_points: Mapped[int] = mapped_column(
        Integer, nullable=False, default=100
    )
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class AwardOrder(Base):
    """Steam 社区奖励订单：按所选奖励点数计价，由服务账号逐项 AddReaction 交付。"""

    __tablename__ = "award_orders"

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
    free_mode: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    # pending_payment / paid / delivered / partially_delivered / failed / cancelled
    status: Mapped[str] = mapped_column(
        String(24), nullable=False, default="pending_payment", index=True
    )
    points_before: Mapped[int | None] = mapped_column(Integer, nullable=True)
    points_after: Mapped[int | None] = mapped_column(Integer, nullable=True)
    payment_reference: Mapped[str | None] = mapped_column(String(128), nullable=True)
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
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending", index=True)
    error: Mapped[str | None] = mapped_column(String(512), nullable=True)
    attempted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    order: Mapped[AwardOrder] = relationship(back_populates="items")
