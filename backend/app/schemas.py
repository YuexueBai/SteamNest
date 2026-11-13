from datetime import datetime, timezone
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, StringConstraints, field_validator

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
