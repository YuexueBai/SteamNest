"""用户 Steam 账号绑定路由（``/steam/binding*``）。"""

import re

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Response, status
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

import app.domains.awards.orders as award_orders
import app.domains.steam.friend_requests as friend_requests
import app.domains.games.orders as game_orders
import app.integrations.steam.accounts as service_accounts
import app.integrations.steam.http as steam_http
from app.infra import events
from app.core.config import STEAM_COMMUNITY_BASE
from app.core.database import get_db
from app.core.dependencies import get_current_user
from app.framework.contracts import AppError
from app.core.models import SteamAccount, SteamFriend, User
from app.core.schemas import (
    SteamAccountOut,
    SteamBindPreviewOut,
    SteamBindRequest,
    SteamBindingOut,
    SteamIdInput,
)
from app.core.security import utc_now
from app.integrations.steam.http import SteamServiceError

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
        raise AppError(
            "This account already has a bound Steam account",
            status_code=status.HTTP_409_CONFLICT,
            code="steam_account_already_bound",
        )

    owner = db.scalar(select(SteamAccount).where(SteamAccount.steam_id == normalized))
    if owner is not None:
        raise AppError(
            "This Steam account is already bound to another account",
            status_code=status.HTTP_409_CONFLICT,
            code="steam_id_bound_elsewhere",
        )

    if not steam_http.steam_api_configured():
        raise AppError(
            "Steam Web API is not configured; cannot verify the Steam account",
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            code="steam_api_not_configured",
        )

    try:
        player = service_accounts.fetch_cached_user_summary(normalized)
    except SteamServiceError as exc:
        if exc.upstream_status in (401, 403):
            raise AppError(
                "Steam Web API rejected the account lookup; check STEAM_API_KEY",
                status_code=status.HTTP_502_BAD_GATEWAY,
                code="steam_api_rejected",
            ) from exc
        if exc.status_code == status.HTTP_504_GATEWAY_TIMEOUT:
            raise AppError(
                "Unable to verify the Steam account with Steam right now; try again later",
                status_code=status.HTTP_504_GATEWAY_TIMEOUT,
                code="steam_verify_timeout",
            ) from exc
        raise AppError(
            "Unable to verify the Steam account with Steam right now; try again later",
            status_code=status.HTTP_502_BAD_GATEWAY,
            code="steam_verify_failed",
        ) from exc

    if not player:
        raise AppError(
            "Steam profile was not found",
            status_code=status.HTTP_404_NOT_FOUND,
            code="steam_profile_not_found",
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
        raise AppError(
            "This account already has a bound Steam account",
            status_code=status.HTTP_409_CONFLICT,
            code="steam_account_already_bound",
        )

    owner = db.scalar(select(SteamAccount).where(SteamAccount.steam_id == steam_id))
    if owner is not None:
        raise AppError(
            "This Steam account is already bound to another account",
            status_code=status.HTTP_409_CONFLICT,
            code="steam_id_bound_elsewhere",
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
        raise AppError(
            "Steam account binding conflict",
            status_code=status.HTTP_409_CONFLICT,
            code="steam_binding_conflict",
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
