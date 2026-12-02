import hashlib
import re
import secrets
from datetime import datetime

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    Header,
    HTTPException,
    Response,
    status,
)
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

import app.award_orders as award_orders
import app.friend_requests as friend_requests
import app.game_catalog as game_catalog
import app.game_orders as game_orders
import app.gift_eligibility as gift_eligibility
import app.service_accounts as service_accounts
import app.service_friends as service_friends
import app.steam_service as steam_service
from app import cache, events
from app.config import (
    STEAM_COMMUNITY_BASE,
    STEAM_PAYMENT_CALLBACK_SECRET,
    STEAM_PAYMENT_MODE,
    STEAM_STORE_COUNTRY,
    STEAM_STORE_LANGUAGE,
)
from app.database import get_db
from app.dependencies import get_current_user
from app.features import require_feature
from app.models import (
    GameOrder,
    ServiceFriendRequest,
    SteamAccount,
    SteamFriend,
    User,
)
from app.schemas import (
    GameOrderCreate,
    GameOrderOut,
    GiftEligibilityOut,
    GiftProviderOut,
    PaymentCallbackIn,
    ServiceFriendOut,
    ServiceFriendRequestOut,
    SteamAccountOut,
    SteamBindPreviewOut,
    SteamBindRequest,
    SteamBindingOut,
    SteamFriendOut,
    SteamFriendsOut,
    SteamGameCatalogSyncOut,
    SteamGameDetailOut,
    SteamGameListOut,
    SteamGamePriceOut,
    SteamGameSummaryOut,
    SteamIdInput,
    SteamServiceFriendsOut,
)
from app.security import utc_now
from app.steam_service import SteamServiceError

router = APIRouter(prefix="/steam", tags=["steam"])

# SteamID64 是 17 位数字，个人账号以 7656 开头；其余格式在入库前统一换算。
_STEAM_ID64_BASE = 76561197960265728
_STEAM_ID64_RE = re.compile(r"7656\d{13}")
# GetAppList 不带图片；本地目录条目可用 Steam CDN 的 header 图作为封面。
_STEAM_HEADER_IMAGE_URL = "https://cdn.cloudflare.steamstatic.com/steam/apps/{app_id}/header.jpg"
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


def _safe_http_url(value: object) -> str | None:
    """只接受 http(s) URL：昵称/头像/资料链接来自 Steam，仍按不可信输入处理。"""

    if not isinstance(value, str):
        return None
    url = value.strip()
    if url.startswith(("http://", "https://")):
        return url
    return None


def _first_http_url(*values: object) -> str | None:
    """按优先级返回第一个合法的 http(s) URL。"""

    for value in values:
        if (url := _safe_http_url(value)) is not None:
            return url
    return None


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


def _unknown_balance() -> dict:
    return {
        "balance_status": "unknown",
        "balance_cents": None,
        "balance_currency": None,
        "balance_formatted": None,
        "balance_error": None,
    }


def _balance_for(db: Session, provider_steam_id: str | None) -> dict:
    """所选服务账号的余额与可用余额；未配置或已被禁用时按未知处理，不阻塞目录浏览。

    ``balance_cents`` 仍是钱包原始余额；``available_cents`` 额外扣除本站未释放的预扣，
    用于判断现在还能不能再下一单。前端只展示原始余额。
    """

    try:
        account = service_accounts.resolve_account(provider_steam_id)
    except SteamServiceError:
        return _unknown_balance()
    if account is None:
        return _unknown_balance()
    balance = service_accounts.cached_wallet_balance(account)
    cents = balance.get("balance_cents")
    if balance.get("balance_status") != "ready" or cents is None:
        return balance
    held = game_orders.reserved_cents(
        db, account.steam_id, game_orders.currency_code(balance.get("balance_currency"))
    )
    return {
        **balance,
        "reserved_cents": held,
        "available_cents": max(0, int(cents) - held),
    }


def _purchase_state(
    price: dict | None, balance: dict
) -> tuple[bool | None, str | None]:
    """余额能否覆盖当前价格；未知时返回 null，让前端保持可点击。

    服务账号钱包与商店在同一地区部署，这里直接比较最小货币单位；币种不一致时
    由下单接口做最终校验，不在浏览阶段误禁用。
    """

    if not price:
        return None, None
    final_cents = price.get("final_cents")
    if final_cents is None:
        return None, None
    available = balance.get("available_cents")
    if available is None:
        available = balance.get("balance_cents")
    if balance.get("balance_status") != "ready" or available is None:
        return None, None
    if available >= int(final_cents):
        return True, None
    return False, "insufficient_balance"


def _game_summary(
    *,
    app_id: int,
    name: str,
    image_url: str | None,
    price: dict | None,
    category: str | None,
    balance: dict,
) -> SteamGameSummaryOut:
    purchasable, reason = _purchase_state(price, balance)
    return SteamGameSummaryOut(
        app_id=app_id,
        name=name,
        image_url=image_url,
        price=SteamGamePriceOut(**price) if price else None,
        purchasable=purchasable,
        purchase_block_reason=reason,
        category=category,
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

    if _get_binding(db, current_user.id) is not None:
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
    binding = _get_binding(db, current_user.id)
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
    service_steam_id: str | None = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> SteamServiceFriendsOut:
    """读取目标服务账号的好友，并匹配已绑定这些 Steam 账号的站点用户。

    好友来自服务账号配置文件（与社区奖励共用），``service_steam_id`` 指定要查看的
    服务账号，为空时使用启用列表的第一个。默认读取长期好友缓存；refresh=true 时
    实时回源并刷新缓存。
    """

    source = "cache"
    try:
        account = service_accounts.resolve_account(service_steam_id)
        if account is None:
            raise SteamServiceError(
                "Steam service account SteamID64 is not configured; "
                "set STEAM_SERVICE_STEAM_ID or include steamLoginSecure in the cookie",
                status_code=503,
            )
        service_steam_id = account.steam_id
        if refresh:
            cached_friends, service_steam_id, synced_at = service_friends.sync_service_friends(
                db, service_steam_id
            )
            source = "steam"
        else:
            cached_friends, synced_at = service_friends.get_cached_friends(db, service_steam_id)
            if synced_at is None:
                # 从未同步过：首次请求回源并建立缓存。
                cached_friends, service_steam_id, synced_at = service_friends.sync_service_friends(
                    db, service_steam_id
                )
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

    service_profile = award_orders.resolve_service_profile(service_steam_id)

    return SteamServiceFriendsOut(
        service_steam_id=service_steam_id,
        service_personaname=service_profile.get("personaname"),
        service_avatar_url=service_profile.get("avatar_url"),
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
    provider_steam_id: str | None = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> ServiceFriendRequest:
    """以选中的服务账号身份向当前账号绑定的 Steam 账号发起好友请求。

    5 分钟内未处理会自动取消，释放服务账号好友位；不指定服务账号时使用启用列表
    的第一个账号。
    """

    try:
        return friend_requests.ensure_friend_request(
            db, current_user.id, provider_steam_id
        )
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


@router.get("/gift-eligibility", response_model=GiftEligibilityOut)
def get_gift_eligibility(
    refresh: bool = False,
    provider_steam_id: str | None = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> GiftEligibilityOut:
    """服务账号向当前绑定账号赠送游戏的资格。

    ``provider_steam_id`` 指定页面选中的服务账号；为空时使用启用列表的第一个。
    需求 8：Steam 对好友时长有限制，下单/赠送前至少要确认成为好友满
    ``STEAM_GIFT_MIN_FRIEND_DAYS`` 天（默认 30 天）。refresh=true 时实时刷新
    服务账号好友缓存并从 Steam Web API 获取精确的 friend_since。
    """

    try:
        eligibility = gift_eligibility.check_service_gift_eligibility(
            db,
            current_user.id,
            refresh=refresh,
            service_steam_id=provider_steam_id,
        )
    except SteamServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    service_profile = award_orders.resolve_service_profile(eligibility.service_steam_id)
    account = (
        service_accounts.find_account(eligibility.service_steam_id)
        if eligibility.service_steam_id
        else None
    )
    balance = (
        service_accounts.cached_wallet_balance(account) if account else _unknown_balance()
    )
    return GiftEligibilityOut(
        **eligibility.__dict__,
        service_personaname=service_profile.get("personaname"),
        service_avatar_url=service_profile.get("avatar_url"),
        **balance,
    )


@router.get("/gift-providers", response_model=list[GiftProviderOut])
def list_gift_providers(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> list[GiftProviderOut]:
    """可选的赠送服务账号及各自的赠送资格（好友缓存优先，缺缓存时回源一次）。"""

    try:
        accounts = service_accounts.list_accounts()
    except SteamServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc

    providers: list[GiftProviderOut] = []
    for account in accounts:
        profile = award_orders.resolve_service_profile(account.steam_id)
        base = {
            "steam_id": account.steam_id,
            "nickname": account.nickname or profile.get("personaname"),
            "avatar_url": profile.get("avatar_url"),
        }
        try:
            eligibility = gift_eligibility.check_service_gift_eligibility(
                db, current_user.id, service_steam_id=account.steam_id
            )
        except SteamServiceError as exc:
            # 单个账号的 Cookie 失效不影响其它账号展示。
            providers.append(
                GiftProviderOut(
                    **base,
                    eligible=False,
                    reason="unavailable",
                    error=exc.detail,
                    **_unknown_balance(),
                )
            )
            continue
        providers.append(
            GiftProviderOut(
                **base,
                eligible=eligibility.eligible,
                reason=eligibility.reason,
                friendship_days=eligibility.friendship_days,
                required_friend_days=eligibility.required_friend_days,
                **service_accounts.cached_wallet_balance(account),
            )
        )
    return providers


@router.get("/games/featured", response_model=SteamGameListOut)
def list_featured_games(
    provider_steam_id: str | None = None,
    current_user: User = Depends(get_current_user),
    _feature: None = Depends(require_feature("game_shop")),
    db: Session = Depends(get_db),
) -> SteamGameListOut:
    """Steam 商店热销/新品/特惠，作为游戏选择页的默认推荐。"""

    cache_key = (
        f"steamnest:cache:steam:featured:"
        f"{STEAM_STORE_COUNTRY}:{STEAM_STORE_LANGUAGE}"
    )
    try:
        items = cache.get_or_set_json(
            cache_key, steam_service.fetch_featured_games
        )
    except SteamServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc

    balance = _balance_for(db, provider_steam_id)
    games = [
        _game_summary(
            app_id=item["app_id"],
            name=item["name"],
            image_url=item.get("image_url"),
            price=item.get("price"),
            category=item.get("category"),
            balance=balance,
        )
        for item in items
    ]
    return SteamGameListOut(games=games, total=len(games), source="steam")


@router.post("/games/sync", response_model=SteamGameCatalogSyncOut)
def sync_game_catalog(
    current_user: User = Depends(get_current_user),
    _feature: None = Depends(require_feature("game_shop")),
    db: Session = Depends(get_db),
) -> SteamGameCatalogSyncOut:
    """强制把 Steam 全量应用目录同步到本地（游戏大全的数据来源）。"""

    try:
        app_count, synced_at = game_catalog.sync_catalog(db)
    except SteamServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    return SteamGameCatalogSyncOut(app_count=app_count, synced_at=synced_at)


@router.get("/games", response_model=SteamGameListOut)
def list_games(
    query: str = "",
    page: int = 1,
    page_size: int = 20,
    provider_steam_id: str | None = None,
    current_user: User = Depends(get_current_user),
    _feature: None = Depends(require_feature("game_shop")),
    db: Session = Depends(get_db),
) -> SteamGameListOut:
    """选择游戏：带关键词时实时搜索商店；留空时分页浏览本地游戏大全。"""

    if page < 1:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="page must be >= 1")
    if page_size < 1 or page_size > 100:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="page_size must be between 1 and 100",
        )

    balance = _balance_for(db, provider_steam_id)
    term = query.strip()

    if term:
        digest = hashlib.sha256(term.lower().encode("utf-8")).hexdigest()[:16]
        search_key = (
            f"steamnest:cache:steam:search:"
            f"{STEAM_STORE_COUNTRY}:{STEAM_STORE_LANGUAGE}:{digest}"
        )
        try:
            items = cache.get_or_set_json(
                search_key,
                lambda: steam_service.fetch_store_search(term),
            )
        except SteamServiceError:
            # 商店搜索不可用时回退到本地全量目录，保证仍能选到游戏。
            items = None
        # 商店没有匹配结果时也回退到本地目录，避免冷门游戏被漏掉。
        if items:
            games = [
                _game_summary(
                    app_id=item["app_id"],
                    name=item["name"],
                    image_url=item.get("image_url"),
                    price=item.get("price"),
                    category=None,
                    balance=balance,
                )
                for item in items
            ]
            return SteamGameListOut(
                games=games,
                total=len(games),
                page=1,
                page_size=max(page_size, len(games)),
                source="steam",
            )

    try:
        game_catalog.ensure_catalog(db)
    except SteamServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc

    rows, total = game_catalog.search_catalog(db, term, page, page_size)
    games = [
        _game_summary(
            app_id=row.app_id,
            name=row.name,
            image_url=row.header_image
            or _STEAM_HEADER_IMAGE_URL.format(app_id=row.app_id),
            price=game_catalog.game_price(row),
            category=None,
            balance=balance,
        )
        for row in rows
    ]
    return SteamGameListOut(
        games=games,
        total=total,
        page=page,
        page_size=page_size,
        source="catalog",
    )


@router.get("/games/{app_id}", response_model=SteamGameDetailOut)
def get_game_detail(
    app_id: int,
    provider_steam_id: str | None = None,
    current_user: User = Depends(get_current_user),
    _feature: None = Depends(require_feature("game_shop")),
    db: Session = Depends(get_db),
) -> SteamGameDetailOut:
    """读取单个游戏的详情与实时价格，并缓存到本地目录。"""

    if app_id <= 0:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid app_id")

    detail_key = (
        f"steamnest:cache:steam:app:{app_id}:"
        f"{STEAM_STORE_COUNTRY}:{STEAM_STORE_LANGUAGE}"
    )
    try:
        details = cache.get_or_set_json(
            detail_key,
            lambda: steam_service.fetch_game_details(app_id),
        )
    except SteamServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc

    game_catalog.save_game_details(db, details)
    purchasable, reason = _purchase_state(
        details.get("price"), _balance_for(db, provider_steam_id)
    )
    return SteamGameDetailOut(
        **details,
        purchasable=purchasable,
        purchase_block_reason=reason,
    )


@router.get("/orders", response_model=list[GameOrderOut])
def list_game_orders(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> list[GameOrder]:
    """当前账号的购买/赠送订单（最新在前），顺带取消已超时的未支付订单。"""

    game_orders.expire_pending_orders(db, user_id=current_user.id)
    return game_orders.list_orders(db, current_user.id)


@router.post("/orders", response_model=GameOrderOut, status_code=status.HTTP_201_CREATED)
def create_game_order(
    payload: GameOrderCreate,
    current_user: User = Depends(get_current_user),
    _feature: None = Depends(require_feature("game_shop")),
    db: Session = Depends(get_db),
) -> GameOrder:
    """选择游戏并创建待支付订单，同时按所选服务账号的钱包余额预扣。"""

    try:
        return game_orders.create_order(
            db,
            current_user.id,
            payload.app_id,
            payload.message or None,
            payload.signature or None,
            payload.provider_steam_id,
        )
    except SteamServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc


@router.post("/orders/payment-callback", response_model=GameOrderOut)
def game_order_payment_callback(
    payload: PaymentCallbackIn,
    background: BackgroundTasks,
    x_payment_secret: str | None = Header(default=None, alias="X-Payment-Secret"),
    db: Session = Depends(get_db),
) -> GameOrder:
    """外部支付系统回调：确认付款后立即返回，赠送/扣款在后台完成。

    回调不依赖站点登录态，通过共享密钥（STEAM_PAYMENT_CALLBACK_SECRET）鉴权。
    """

    if not STEAM_PAYMENT_CALLBACK_SECRET:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Payment callback is not configured",
        )
    if not x_payment_secret or not secrets.compare_digest(
        x_payment_secret, STEAM_PAYMENT_CALLBACK_SECRET
    ):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid payment callback secret",
        )

    order = db.get(GameOrder, payload.order_id)
    if order is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Order not found")

    try:
        order = game_orders.mark_paid(
            db, order, payload.payment_reference, deliver=False
        )
        background.add_task(game_orders.deliver_order_by_id, order.id)
        return order
    except SteamServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc


@router.post("/orders/{order_id}/pay", response_model=GameOrderOut)
def pay_game_order(
    order_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> GameOrder:
    """确认支付并立即触发服务账号赠送。

    默认的 mock 模式用于本地验收；生产环境应设置 STEAM_PAYMENT_MODE=callback，
    由外部支付系统调用 /steam/orders/payment-callback 确认付款。
    """

    if STEAM_PAYMENT_MODE != "mock":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Payment must be confirmed by the payment provider",
        )

    try:
        order = game_orders.get_order(db, current_user.id, order_id)
        return game_orders.mark_paid(db, order, "mock")
    except SteamServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc


@router.post("/orders/{order_id}/gift", response_model=GameOrderOut)
def retry_game_delivery(
    order_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> GameOrder:
    """已支付但赠送失败的订单可以重试赠送。"""

    try:
        return game_orders.retry_delivery(db, current_user.id, order_id)
    except SteamServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc


@router.post("/orders/{order_id}/cancel", response_model=GameOrderOut)
def cancel_game_order(
    order_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> GameOrder:
    """取消尚未支付的订单并释放预扣余额。"""

    try:
        return game_orders.cancel_order(db, current_user.id, order_id)
    except SteamServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
