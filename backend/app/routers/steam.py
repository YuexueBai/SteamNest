import re
from datetime import datetime

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Response, status
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

import app.friend_requests as friend_requests
import app.service_friends as service_friends
import app.steam_service as steam_service
from app.database import get_db
from app.dependencies import get_current_user
from app.models import ServiceFriendRequest, SteamAccount, SteamFriend, SteamGift, User
from app.schemas import (
    ServiceFriendOut,
    ServiceFriendRequestOut,
    SteamAccountOut,
    SteamBindRequest,
    SteamBindingOut,
    SteamFriendOut,
    SteamFriendsOut,
    SteamGiftCreate,
    SteamGiftInventoryItemOut,
    SteamGiftInventoryOut,
    SteamGiftOut,
    SteamServiceFriendsOut,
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


def _get_binding(db: Session, user_id: int) -> SteamAccount | None:
    # user_id 是主键，直接按主键取即可。
    return db.get(SteamAccount, user_id)


def _require_binding(db: Session, user_id: int) -> SteamAccount:
    binding = _get_binding(db, user_id)
    if binding is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Bind a Steam account first",
        )
    return binding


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


def _sort_friends(friends: list[SteamFriend]) -> list[SteamFriend]:
    # 在线好友排在前面，其次按昵称排序。
    return sorted(
        friends,
        key=lambda friend: (
            friend.persona_state in (None, 0),
            (friend.personaname or "").casefold(),
        ),
    )


def _sync_friends(db: Session, user_id: int, steam_id: str) -> tuple[list[SteamFriend], datetime]:
    """从 Steam 拉取好友列表并同步到本地缓存，返回同步后的好友与同步时间。"""

    now = utc_now()
    remote_friends = steam_service.fetch_steam_friends(steam_id)
    existing = {
        friend.friend_steam_id: friend
        for friend in db.scalars(select(SteamFriend).where(SteamFriend.user_id == user_id)).all()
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
    return _sort_friends(list(synced)), now


def _resolve_gift_recipient(
    db: Session,
    user_id: int,
    account_steam_id: str,
    recipient_steam_id: str,
) -> SteamFriend | None:
    """确认收礼人是绑定账号的 Steam 好友，并返回缓存资料。

    Steam Web API Key 未配置或好友列表不可见时返回 None（由 Steam 商店最终校验）。
    """

    friend = db.scalar(
        select(SteamFriend).where(
            SteamFriend.user_id == user_id,
            SteamFriend.friend_steam_id == recipient_steam_id,
        )
    )
    if friend is not None:
        return friend

    if steam_service.steam_api_configured():
        try:
            friends, _ = _sync_friends(db, user_id, account_steam_id)
        except SteamServiceError:
            friends = None
        if friends is not None:
            for friend in friends:
                if friend.friend_steam_id == recipient_steam_id:
                    return friend
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Recipient is not in the Steam friend list",
            )

    cached_count = db.scalar(
        select(func.count()).select_from(SteamFriend).where(SteamFriend.user_id == user_id)
    )
    if cached_count:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Recipient is not in the Steam friend list",
        )
    return None


@router.get("/binding", response_model=SteamBindingOut)
def get_binding(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> SteamBindingOut:
    binding = _get_binding(db, current_user.id)
    return SteamBindingOut(
        bound=binding is not None,
        steam_account=SteamAccountOut.model_validate(binding) if binding is not None else None,
    )


@router.post("/binding", response_model=SteamAccountOut, status_code=status.HTTP_201_CREATED)
def bind_steam_account(
    payload: SteamBindRequest,
    background_tasks: BackgroundTasks,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> SteamAccount:
    steam_id = normalize_steam_id(payload.steam_id)

    if _get_binding(db, current_user.id) is not None:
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

    binding = SteamAccount(user_id=current_user.id, steam_id=steam_id, bound_at=utc_now())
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
    # 服务账号主动向刚绑定的 Steam 账号发起好友请求；失败只记录状态，不影响绑定。
    background_tasks.add_task(friend_requests.auto_send_friend_request, current_user.id)
    return binding


@router.delete("/binding", status_code=status.HTTP_204_NO_CONTENT)
def unbind_steam_account(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    binding = _get_binding(db, current_user.id)
    if binding is not None:
        # 解绑前撤回仍占用服务账号好友位的待处理请求，避免好友位泄漏。
        friend_requests.cancel_pending_for_user(db, current_user.id)
        # 好友缓存属于这个绑定账号，解绑时一并清理；赠送记录作为历史保留。
        db.execute(delete(SteamFriend).where(SteamFriend.user_id == current_user.id))
        db.delete(binding)
        db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/friends", response_model=SteamFriendsOut)
def list_steam_friends(
    refresh: bool = True,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> SteamFriendsOut:
    """读取绑定账号的 Steam 好友列表。

    refresh=true（默认）实时调用 Steam Web API 并更新本地缓存；
    refresh=false 只返回上一次同步的缓存。
    """

    binding = _require_binding(db, current_user.id)

    if refresh:
        try:
            friends, synced_at = _sync_friends(db, current_user.id, binding.steam_id)
        except SteamServiceError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
        return SteamFriendsOut(
            friends=[_friend_to_out(friend) for friend in friends],
            synced_at=synced_at,
            source="steam",
        )

    friends = _sort_friends(
        list(db.scalars(select(SteamFriend).where(SteamFriend.user_id == current_user.id)).all())
    )
    synced_at = max((friend.synced_at for friend in friends), default=None)
    return SteamFriendsOut(
        friends=[_friend_to_out(friend) for friend in friends],
        synced_at=synced_at,
        source="cache",
    )


@router.get("/service/friends", response_model=SteamServiceFriendsOut)
def list_service_friends(
    refresh: bool = False,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> SteamServiceFriendsOut:
    """读取目标服务账号的好友，并匹配已绑定这些 Steam 账号的站点用户。

    好友来自从 AutoTrade 复用/拷贝的 Steam 社区 Cookie（见 STEAM_SERVICE_COOKIE /
    STEAM_SERVICE_COOKIE_FILE），因此不要求当前登录账号已绑定 Steam。
    默认读取长期好友缓存；refresh=true 时实时回源并刷新缓存。
    """

    source = "cache"
    try:
        service_steam_id = steam_service.service_account_steam_id()
        if refresh:
            cached_friends, service_steam_id, synced_at = service_friends.sync_service_friends(db)
            source = "steam"
        else:
            if not service_steam_id:
                # 未配置 Cookie 时仍可读取上一次同步留下的长期缓存。
                service_steam_id = service_friends.cached_service_steam_id(db)
            if not service_steam_id:
                raise SteamServiceError(
                    "Steam service account SteamID64 is not configured; "
                    "set STEAM_SERVICE_STEAM_ID or include steamLoginSecure in the cookie",
                    status_code=503,
                )
            cached_friends, synced_at = service_friends.get_cached_friends(db, service_steam_id)
            if synced_at is None:
                # 从未同步过：首次请求回源并建立缓存。
                cached_friends, service_steam_id, synced_at = service_friends.sync_service_friends(db)
                source = "steam"
    except SteamServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc

    # 缓存里出现的服务账号好友说明请求已被接受，顺带更新好友请求状态。
    if cached_friends:
        friend_requests.reconcile_accepted(
            db,
            service_steam_id,
            {friend.friend_steam_id for friend in cached_friends},
        )

    # 只查服务账号好友中确实出现在本站绑定表里的 SteamID64，避免全表扫描。
    friend_ids = [friend.friend_steam_id for friend in cached_friends]
    bindings: dict[str, tuple[int, str]] = {}
    if friend_ids:
        rows = db.execute(
            select(SteamAccount.steam_id, User.id, User.username)
            .join(User, User.id == SteamAccount.user_id)
            .where(SteamAccount.steam_id.in_(friend_ids))
        ).all()
        bindings = {steam_id: (user_id, username) for steam_id, user_id, username in rows}

    items: list[ServiceFriendOut] = []
    for friend in cached_friends:
        user_id, username = bindings.get(friend.friend_steam_id, (None, None))
        items.append(
            ServiceFriendOut(
                steam_id=friend.friend_steam_id,
                personaname=friend.personaname,
                profile_url=friend.profile_url,
                avatar_url=friend.avatar_url,
                user_id=user_id,
                username=username,
            )
        )

    # 已匹配站点账号的好友排在前面，其余按昵称排序，便于核对。
    items.sort(
        key=lambda item: (
            item.user_id is None,
            (item.personaname or item.steam_id).casefold(),
        )
    )

    return SteamServiceFriendsOut(
        service_steam_id=service_steam_id,
        friend_count=len(items),
        matched_count=sum(1 for item in items if item.user_id is not None),
        friends=items,
        synced_at=synced_at,
        source=source,
    )


@router.get("/friend-requests", response_model=ServiceFriendRequestOut | None)
def get_friend_request(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> ServiceFriendRequest | None:
    """当前账号的服务账号好友请求状态；顺带取消已超时的请求。"""

    friend_requests.expire_pending_requests(db, user_id=current_user.id)
    return friend_requests.reconcile_user_request(db, current_user.id)


@router.post("/friend-requests", response_model=ServiceFriendRequestOut)
def create_friend_request(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> ServiceFriendRequest:
    """以服务账号身份向当前账号绑定的 Steam 账号发起好友请求。

    5 分钟内未处理会自动取消，释放服务账号好友位。
    """

    try:
        return friend_requests.ensure_friend_request(db, current_user.id)
    except SteamServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc


@router.delete("/friend-requests", status_code=status.HTTP_204_NO_CONTENT)
def cancel_friend_request(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    """手动取消尚未处理的服务账号好友请求。"""

    try:
        friend_requests.cancel_friend_request(db, current_user.id)
    except SteamServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/gifts/inventory", response_model=SteamGiftInventoryOut)
def list_gift_inventory(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> SteamGiftInventoryOut:
    """列出绑定账号库存中可赠送的游戏礼物副本。"""

    binding = _require_binding(db, current_user.id)
    try:
        gifts = steam_service.fetch_gift_inventory(binding.steam_id)
    except SteamServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc

    return SteamGiftInventoryOut(
        gifts=[SteamGiftInventoryItemOut(**gift) for gift in gifts]
    )


@router.get("/gifts", response_model=list[SteamGiftOut])
def list_steam_gifts(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> list[SteamGift]:
    """返回当前账号的赠送记录（最新在前）。"""

    return list(
        db.scalars(
            select(SteamGift)
            .where(SteamGift.user_id == current_user.id)
            .order_by(SteamGift.id.desc())
        ).all()
    )


@router.post("/gifts", response_model=SteamGiftOut, status_code=status.HTTP_201_CREATED)
def create_steam_gift(
    payload: SteamGiftCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> SteamGift:
    """把绑定账号库存中的礼物副本赠送给 Steam 好友。"""

    binding = _require_binding(db, current_user.id)
    recipient_steam_id = normalize_steam_id(payload.recipient_steam_id)

    if recipient_steam_id == binding.steam_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot send a gift to yourself",
        )

    if not steam_service.store_session_configured():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Steam store session is not configured",
        )

    # steamLoginSecure 中带有账号 SteamID64；会话必须属于当前绑定的 Steam 账号。
    session_steam_id = steam_service.store_session_steam_id()
    if session_steam_id is not None and session_steam_id != binding.steam_id:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Steam store session does not belong to the bound Steam account",
        )

    friend = _resolve_gift_recipient(
        db,
        current_user.id,
        binding.steam_id,
        recipient_steam_id,
    )

    gift = SteamGift(
        user_id=current_user.id,
        gift_id=payload.gift_id,
        recipient_steam_id=recipient_steam_id,
        recipient_name=friend.personaname if friend is not None else None,
        message=payload.message or None,
        signature=payload.signature or None,
        status="pending",
        created_at=utc_now(),
    )
    db.add(gift)
    db.commit()
    db.refresh(gift)

    try:
        steam_service.send_gift(
            gift_id=gift.gift_id,
            recipient_steam_id=recipient_steam_id,
            recipient_name=gift.recipient_name,
            message=gift.message,
            signature=gift.signature,
        )
    except SteamServiceError as exc:
        gift.status = "failed"
        gift.error = exc.detail[:500]
        db.commit()
        db.refresh(gift)
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc

    gift.status = "sent"
    gift.sent_at = utc_now()
    gift.error = None
    db.commit()
    db.refresh(gift)
    return gift
