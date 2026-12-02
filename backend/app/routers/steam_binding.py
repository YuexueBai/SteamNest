"""用户 Steam 账号绑定与个人好友列表路由（``/steam/binding*``, ``/steam/friends``）。"""

from datetime import datetime
import re

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Response, status
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

import app.award_orders as award_orders
import app.friend_requests as friend_requests
import app.game_orders as game_orders
import app.steam_service as steam_service
from app import events
from app.config import STEAM_COMMUNITY_BASE
from app.database import get_db
from app.dependencies import get_current_user
from app.domain_types import require_bound_steam_account
from app.models import SteamAccount, SteamFriend, User
from app.schemas import (
    SteamAccountOut,
    SteamBindPreviewOut,
    SteamBindRequest,
    SteamBindingOut,
    SteamFriendOut,
    SteamFriendsOut,
    SteamIdInput,
)
from app.security import utc_now
from app.steam_service import SteamServiceError

router = APIRouter(prefix="/steam", tags=["steam"])

# SteamID64 是 17 位数字，个人账号以 7656 开头；其余格式在入库前统一换算。
_STEAM_ID64_BASE = 76561197960265728
_STEAM_ID64_RE = re.compile(r"7656\d{13}")
_PROFILE_URL_RE = re.compile(r"steamcommunity\.com/profiles/(\d{17})", re.IGNORECASE)
_STEAM_ID2_RE = re.compile(r"STEAM_[0-5]:([01]):(\d+)", re.IGNORECASE)
_STEAM_ID3_RE = re.compile(r"\[?U:1:(\d+)\]?", re.IGNORECASE)


def normalize_steam_id(raw: str) -> str:
    """把 SteamID64、个人资料链接、SteamID2/3 统一转换为 SteamID64。"""

    value = raw.strip()
    if (match := _PROFILE_URL_RE.search(value)) is not None:
        value = match.group(1)
    elif (match := _STEAM_ID2_RE.fullmatch(value)) is not None:
        value = str(_STEAM_ID64_BASE + int(match.group(2)) * 2 + int(match.group(1)))
    elif (match := _STEAM_ID3_RE.fullmatch(value)) is not None:
        value = str(_STEAM_ID64_BASE + int(match.group(1)))

    if _STEAM_ID64_RE.fullmatch(value) is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid SteamID64",
        )
    return value


def _safe_http_url(value: object) -> str | None:
    """只接受 http(s) URL：昵称/头像/资料链接来自 Steam，仍按不可信输入处理。"""

    if not isinstance(value, str):
        return None
    url = value.strip()
    return url if url.startswith(("http://", "https://")) else None


def _first_http_url(*values: object) -> str | None:
    """按优先级返回第一个合法的 http(s) URL。"""

    for value in values:
        if (url := _safe_http_url(value)) is not None:
            return url
    return None


def _friend_to_out(friend: SteamFriend) -> SteamFriendOut:
    return SteamFriendOut(
        steam_id=friend.friend_steam_id,
        relationship=friend.relationship_type,
        friend_since=friend.friend_since,
        personaname=friend.personaname,
        profile_url=friend.profile_url,
        avatar_url=friend.avatar_url,
        persona_state=friend.persona_state,
        game_id=friend.game_id,
        game_name=friend.game_name,
    )


def _sort_user_friends(friends: list[SteamFriend]) -> list[SteamFriend]:
    """在线好友排在前面，其次按昵称不区分大小写排序。"""

    return sorted(
        friends,
        key=lambda friend: (
            friend.persona_state in (None, 0),
            (friend.personaname or "").casefold(),
        ),
    )


def _sync_user_friends(
    db: Session, user_id: int, steam_id: str
) -> tuple[list[SteamFriend], datetime]:
    """从 Steam 拉取绑定用户的好友列表并同步到本地缓存，返回 (好友列表, 同步时间)。"""

    now = utc_now()
    remote_friends = steam_service.fetch_steam_friends(steam_id)
    existing = {
        friend.friend_steam_id: friend
        for friend in db.scalars(
            select(SteamFriend).where(SteamFriend.user_id == user_id)
        ).all()
    }

    seen: set[str] = set()
    for item in remote_friends:
        friend_steam_id = item["steam_id"]
        seen.add(friend_steam_id)
        friend = existing.get(friend_steam_id)
        if friend is None:
            friend = SteamFriend(user_id=user_id, friend_steam_id=friend_steam_id)
            db.add(friend)

        friend.relationship_type = item["relationship"]
        friend.friend_since = item["friend_since"]
        friend.personaname = item["personaname"]
        friend.profile_url = item["profile_url"]
        friend.avatar_url = item["avatar_url"]
        friend.persona_state = item["persona_state"]
        friend.game_id = item["game_id"]
        friend.game_name = item["game_name"]
        friend.synced_at = now

    # 已经不在好友列表里的缓存记录直接移除。
    for friend_steam_id, friend in existing.items():
        if friend_steam_id not in seen:
            db.delete(friend)

    try:
        db.commit()
    except IntegrityError:
        # 并发刷新时可能同时插入同一个好友，回滚后直接返回数据库中的现有缓存。
        db.rollback()

    synced = db.scalars(select(SteamFriend).where(SteamFriend.user_id == user_id)).all()
    return _sort_user_friends(list(synced)), now


@router.get("/binding", response_model=SteamBindingOut)
def get_binding(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> SteamBindingOut:
    binding = db.get(SteamAccount, current_user.id)
    return SteamBindingOut(
        bound=binding is not None,
        steam_account=(
            SteamAccountOut.model_validate(binding) if binding is not None else None
        ),
    )


@router.get("/binding/preview", response_model=SteamBindPreviewOut)
def preview_steam_binding(
    steam_id: SteamIdInput,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> SteamBindPreviewOut:
    """绑定前的只读预览：读取 Steam 公开昵称与头像，供用户确认。

    只调用 ISteamUser/GetPlayerSummaries/v2；不写库、不触发好友请求，
    实际绑定仍由 POST /steam/binding 完成。
    """

    normalized = normalize_steam_id(steam_id)

    if db.get(SteamAccount, current_user.id) is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This account already has a bound Steam account",
        )

    owner = db.scalar(select(SteamAccount).where(SteamAccount.steam_id == normalized))
    if owner is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This Steam account is already bound to another account",
        )

    if not steam_service.steam_api_configured():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Steam Web API is not configured; cannot verify the Steam account",
        )

    try:
        summaries = steam_service.fetch_player_summaries([normalized])
    except SteamServiceError as exc:
        if exc.upstream_status in (401, 403):
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Steam Web API rejected the account lookup; check STEAM_API_KEY",
            ) from exc
        if exc.status_code == status.HTTP_504_GATEWAY_TIMEOUT:
            raise HTTPException(
                status_code=status.HTTP_504_GATEWAY_TIMEOUT,
                detail="Unable to verify the Steam account with Steam right now; try again later",
            ) from exc
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Unable to verify the Steam account with Steam right now; try again later",
        ) from exc

    player = summaries.get(normalized)
    if not player:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Steam profile was not found",
        )

    avatar_url = _first_http_url(
        player.get("avatarfull"),
        player.get("avatarmedium"),
        player.get("avatar"),
    )
    profile_url = _safe_http_url(player.get("profileurl")) or (
        f"{STEAM_COMMUNITY_BASE}/profiles/{normalized}"
    )
    personaname = player.get("personaname")

    return SteamBindPreviewOut(
        steam_id=normalized,
        personaname=str(personaname) if personaname else None,
        avatar_url=avatar_url,
        profile_url=profile_url,
    )


@router.post(
    "/binding",
    response_model=SteamAccountOut,
    status_code=status.HTTP_201_CREATED,
)
def bind_steam_account(
    payload: SteamBindRequest,
    background_tasks: BackgroundTasks,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> SteamAccount:
    steam_id = normalize_steam_id(payload.steam_id)

    if db.get(SteamAccount, current_user.id) is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This account already has a bound Steam account",
        )

    owner = db.scalar(select(SteamAccount).where(SteamAccount.steam_id == steam_id))
    if owner is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This Steam account is already bound to another account",
        )

    binding = SteamAccount(
        user_id=current_user.id, steam_id=steam_id, bound_at=utc_now()
    )
    db.add(binding)
    try:
        db.commit()
    except IntegrityError:
        # user_id / steam_id 上的 UNIQUE 约束兜住并发绑定。
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Steam account binding conflict",
        ) from None

    db.refresh(binding)
    events.publish_event(
        events.STEAM_BOUND,
        {"user_id": current_user.id, "steam_id": binding.steam_id},
        key=current_user.id,
    )
    # 服务账号主动向刚绑定的 Steam 账号发起好友请求；失败只记录状态，不影响绑定。
    background_tasks.add_task(friend_requests.auto_send_friend_request, current_user.id)
    return binding


@router.delete("/binding", status_code=status.HTTP_204_NO_CONTENT)
def unbind_steam_account(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    binding = db.get(SteamAccount, current_user.id)
    if binding is not None:
        steam_id = binding.steam_id
        # 解绑前撤回仍占用服务账号好友位的待处理请求，避免好友位泄漏。
        friend_requests.cancel_pending_for_user(db, current_user.id)
        # 未支付的游戏与社区奖励订单都要释放预占资源，已支付订单保留等待人工/重试处理。
        game_orders.cancel_pending_orders_for_user(db, current_user.id)
        award_orders.cancel_pending_orders_for_user(db, current_user.id)
        # 好友缓存属于这个绑定账号，解绑时一并清理。
        db.execute(delete(SteamFriend).where(SteamFriend.user_id == current_user.id))
        db.delete(binding)
        db.commit()
        events.publish_event(
            events.STEAM_UNBOUND,
            {"user_id": current_user.id, "steam_id": steam_id},
            key=current_user.id,
        )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/friends", response_model=SteamFriendsOut)
def list_steam_friends(
    refresh: bool = True,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> SteamFriendsOut:
    """读取绑定账号的 Steam 好友列表。

    ``refresh=true``（默认）实时调用 Steam Web API 并更新本地缓存；
    ``refresh=false`` 只返回上一次同步的缓存。
    """

    binding = require_bound_steam_account(db, current_user.id)

    if refresh:
        friends, synced_at = _sync_user_friends(db, current_user.id, binding.steam_id)
        return SteamFriendsOut(
            friends=[_friend_to_out(friend) for friend in friends],
            synced_at=synced_at,
            source="steam",
        )

    friends = _sort_user_friends(
        list(
            db.scalars(
                select(SteamFriend).where(SteamFriend.user_id == current_user.id)
            ).all()
        )
    )
    synced_at = max((friend.synced_at for friend in friends), default=None)
    return SteamFriendsOut(
        friends=[_friend_to_out(friend) for friend in friends],
        synced_at=synced_at,
        source="cache",
    )
