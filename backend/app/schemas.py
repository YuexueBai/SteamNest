from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, StringConstraints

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
