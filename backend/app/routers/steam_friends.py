"""服务账号好友关系、好友请求与游戏赠送资格路由。

覆盖接口：
- ``GET /steam/service/friends``：服务账号好友列表与站点用户匹配
- ``GET / POST / DELETE /steam/friend-requests``：服务账号好友请求状态、发起与撤回
- ``GET /steam/gift-eligibility``：指定服务账号对当前用户的赠送资格与余额
- ``GET /steam/gift-providers``：全部可用赠送服务账号及各自资格与余额
"""

from fastapi import APIRouter, Depends, Response, status
from sqlalchemy import select
from sqlalchemy.orm import Session

import app.friend_requests as friend_requests
import app.gift_eligibility as gift_eligibility
import app.service_accounts as service_accounts
import app.service_friends as service_friends
from app.database import get_db
from app.dependencies import get_current_user
from app.domain_types import (
    GiftEligibilityReason,
    SERVICE_STEAM_ID_NOT_CONFIGURED_DETAIL,
    unknown_wallet_balance,
)
from app.models import ServiceFriendRequest, SteamAccount, User
from app.schemas import (
    GiftEligibilityOut,
    GiftProviderOut,
    ServiceFriendOut,
    ServiceFriendRequestOut,
    SteamServiceFriendsOut,
)
from app.steam_service import SteamServiceError

router = APIRouter(prefix="/steam", tags=["steam"])


@router.get("/service/friends", response_model=SteamServiceFriendsOut)
def list_service_friends(
    refresh: bool = False,
    service_steam_id: str | None = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> SteamServiceFriendsOut:
    """读取目标服务账号的好友，并匹配已绑定这些 Steam 账号的站点用户。

    ``service_steam_id`` 指定要查看的服务账号，为空时使用启用列表的第一个。
    默认读取长期好友缓存；``refresh=true`` 时实时回源并刷新缓存。
    """

    source = "cache"
    account = service_accounts.resolve_account(service_steam_id)
    if account is None:
        raise SteamServiceError(
            SERVICE_STEAM_ID_NOT_CONFIGURED_DETAIL,
            status_code=503,
        )
    resolved_service_steam_id = account.steam_id
    if refresh:
        cached_friends, resolved_service_steam_id, synced_at = (
            service_friends.sync_service_friends(db, resolved_service_steam_id)
        )
        source = "steam"
    else:
        cached_friends, synced_at = service_friends.get_cached_friends(
            db, resolved_service_steam_id
        )
        if synced_at is None:
            # 从未同步过：首次请求回源并建立缓存。
            cached_friends, resolved_service_steam_id, synced_at = (
                service_friends.sync_service_friends(db, resolved_service_steam_id)
            )
            source = "steam"

    # 缓存里出现的服务账号好友说明请求已被接受，顺带更新好友请求状态。
    if cached_friends:
        friend_requests.reconcile_accepted(
            db,
            resolved_service_steam_id,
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
        bindings = {
            steam_id: (user_id, username) for steam_id, user_id, username in rows
        }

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

    service_profile = service_accounts.resolve_service_profile(resolved_service_steam_id)

    return SteamServiceFriendsOut(
        service_steam_id=resolved_service_steam_id,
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

    return friend_requests.ensure_friend_request(
        db, current_user.id, provider_steam_id
    )


@router.delete("/friend-requests", status_code=status.HTTP_204_NO_CONTENT)
def cancel_friend_request(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    """手动取消尚未处理的服务账号好友请求。"""

    friend_requests.cancel_friend_request(db, current_user.id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/gift-eligibility", response_model=GiftEligibilityOut)
def get_gift_eligibility(
    refresh: bool = False,
    provider_steam_id: str | None = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> GiftEligibilityOut:
    """检查服务账号向当前绑定账号赠送游戏的资格与钱包余额。

    ``provider_steam_id`` 指定页面选中的服务账号；为空时使用启用列表的第一个。
    下单/赠送前需确认成为好友满 ``STEAM_GIFT_MIN_FRIEND_DAYS`` 天（默认 30 天）；
    ``refresh=true`` 时实时刷新好友缓存与 Steam Web API 的精确 ``friend_since``。
    """

    eligibility = gift_eligibility.check_service_gift_eligibility(
        db,
        current_user.id,
        refresh=refresh,
        service_steam_id=provider_steam_id,
    )
    service_profile = service_accounts.resolve_service_profile(
        eligibility.service_steam_id
    )
    account = (
        service_accounts.find_account(eligibility.service_steam_id)
        if eligibility.service_steam_id
        else None
    )
    balance = (
        service_accounts.cached_wallet_balance(account)
        if account
        else unknown_wallet_balance()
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
    """列出可选的赠送服务账号及各自的赠送资格（好友缓存优先，缺缓存时回源一次）。"""

    accounts = service_accounts.list_accounts()

    providers: list[GiftProviderOut] = []
    for account in accounts:
        profile = service_accounts.resolve_service_profile(account.steam_id)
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
                    reason=GiftEligibilityReason.UNAVAILABLE,
                    error=exc.detail,
                    **unknown_wallet_balance(),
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
