"""服务账号好友请求与游戏赠送资格路由。

覆盖接口：
- ``GET / POST / DELETE /steam/friend-requests``：服务账号好友请求状态、发起与撤回
- ``GET /steam/gift-eligibility``：指定服务账号对当前用户的赠送资格与余额
- ``GET /steam/gift-providers``：全部可用赠送服务账号及各自资格与余额
"""

from fastapi import APIRouter, Depends, Response, status
from sqlalchemy.orm import Session

import app.domains.steam.friend_requests as friend_requests
import app.domains.games.eligibility as gift_eligibility
import app.integrations.steam.accounts as service_accounts
from app.core.config import STEAM_GIFT_MIN_FRIEND_DAYS
from app.core.database import get_db
from app.core.dependencies import get_current_user, get_optional_user
from app.core.domain_types import (
    GiftEligibilityReason,
    unknown_wallet_balance,
)
from app.core.models import ServiceFriendRequest, SteamAccount, User
from app.core.schemas import (
    GiftEligibilityOut,
    GiftProviderOut,
    ServiceFriendRequestOut,
)
from app.integrations.steam.http import SteamServiceError

router = APIRouter(prefix="/steam", tags=["steam"])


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
    current_user: User | None = Depends(get_optional_user),
    db: Session = Depends(get_db),
) -> list[GiftProviderOut]:
    """列出可选的赠送服务账号及余额；仅在已登录且已绑定 Steam 时查询好友赠送资格。"""

    accounts = service_accounts.list_accounts()
    has_bound_steam = (
        current_user is not None
        and db.get(SteamAccount, current_user.id) is not None
    )
    required_days = max(STEAM_GIFT_MIN_FRIEND_DAYS, 0)

    providers: list[GiftProviderOut] = []
    for account in accounts:
        profile = service_accounts.resolve_service_profile(account.steam_id)
        base = {
            "steam_id": account.steam_id,
            "nickname": account.nickname or profile.get("personaname"),
            "avatar_url": profile.get("avatar_url"),
        }
        if not has_bound_steam:
            # 未登录或未绑定 Steam 时只返回服务账号资料与可用余额，不主动查询好友状态。
            providers.append(
                GiftProviderOut(
                    **base,
                    eligible=False,
                    reason=GiftEligibilityReason.UNCHECKED,
                    friendship_days=None,
                    required_friend_days=required_days,
                    error=None,
                    **service_accounts.cached_wallet_balance(account),
                )
            )
            continue
        assert current_user is not None
        try:
            eligibility = gift_eligibility.check_service_gift_eligibility(
                db, current_user.id, service_steam_id=account.steam_id
            )
        except SteamServiceError as exc:
            # 单个账号的好友同步/Cookie 异常不影响其它账号，且仍独立读取商店钱包余额。
            providers.append(
                GiftProviderOut(
                    **base,
                    eligible=False,
                    reason=GiftEligibilityReason.UNAVAILABLE,
                    error=exc.detail,
                    **service_accounts.cached_wallet_balance(account),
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
