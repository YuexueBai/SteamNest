from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Integer, String, UniqueConstraint, func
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
