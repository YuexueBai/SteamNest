"""服务账号游戏赠送资格判断（基于好友关系时长）。

Steam 对新加好友的礼物发送存在时间限制（用户侧经验为成为好友满 1 个月），
但 Steam 没有公开接口可以直接查询「某个收礼人是否满足赠送资格」。因此这里采用
保守的本地判断：

1. 优先使用 Steam Web API ``ISteamUser/GetFriendList/v1`` 返回的 ``friend_since``；
2. 其次使用绑定账号好友缓存里服务账号的 ``friend_since``（同样来自 GetFriendList）；
3. 再使用项目记录的好友请求被接受时间；
4. 最后使用项目第一次在服务账号好友缓存中看到该好友的时间；
5. 以上都无法确认时，按 ``STEAM_GIFT_ALLOW_UNKNOWN_FRIEND_SINCE`` 决定放行或阻止。

第 3、4 项都是「项目观察到好友关系」的时间上界，真实成为好友时间不会晚于它，
因此用它们算出的好友时长只会偏短，不会把不满足条件的账号误判为满足条件。

现代购物车直发礼物不返回稳定的好友时长错误码，因此这里只做下单/赠送前的保守
本地判断；赠送失败时订单保持 paid，等待条件满足后重试或后续退款流程处理。
"""

from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

import app.integrations.steam.friends_cache as service_friends
from app.core.config import (
    STEAM_GIFT_ALLOW_UNKNOWN_FRIEND_SINCE,
    STEAM_GIFT_MIN_FRIEND_DAYS,
)
from app.core.domain_types import (
    FriendRequestStatus,
    FriendSinceSource,
    GiftEligibilityReason,
    SERVICE_STEAM_ID_NOT_CONFIGURED_DETAIL,
    require_bound_steam_account,
)
from app.core.models import (
    ServiceFriend,
    ServiceFriendRequest,
    ServiceFriendship,
    SteamFriend,
)
from app.core.security import ensure_utc, utc_now
from app.integrations.steam.http import SteamServiceError

# 资格判断结果（模块内短别名，权威定义位于 app.core.domain_types）
ELIGIBLE = GiftEligibilityReason.ELIGIBLE.value
NOT_FRIEND = GiftEligibilityReason.NOT_FRIEND.value
TOO_RECENT = GiftEligibilityReason.TOO_RECENT.value
UNKNOWN = GiftEligibilityReason.UNKNOWN.value
CHECK_DISABLED = GiftEligibilityReason.CHECK_DISABLED.value

# 成为好友时间的来源（模块内短别名，权威定义位于 app.core.domain_types）
SOURCE_STEAM_API = FriendSinceSource.STEAM_API.value
SOURCE_USER_FRIEND_LIST = FriendSinceSource.USER_FRIEND_LIST.value
SOURCE_FRIEND_REQUEST = FriendSinceSource.FRIEND_REQUEST.value
SOURCE_SERVICE_FRIEND_CACHE = FriendSinceSource.SERVICE_FRIEND_CACHE.value
SOURCE_UNKNOWN = FriendSinceSource.UNKNOWN.value

_SERVICE_NOT_FRIEND_ERROR = "The service account has not added this Steam account as a friend"
_FRIEND_SINCE_UNKNOWN_ERROR = (
    "Unable to confirm when the service account became friends with this Steam account"
)


@dataclass(frozen=True)
class GiftEligibility:
    eligible: bool
    reason: str
    service_steam_id: str | None
    friend_since: datetime | None
    friendship_days: int | None
    required_friend_days: int
    source: str
    eligible_at: datetime | None
    checked_at: datetime


def friendship_too_recent_detail(required_days: int | None = None) -> str:
    """下单/赠送接口返回给前端的固定格式错误文案。"""

    days = STEAM_GIFT_MIN_FRIEND_DAYS if required_days is None else required_days
    return (
        "The service account friendship is too recent to send gifts "
        f"(requires {days} days)"
    )


def _resolve_friend_since(
    db: Session,
    user_id: int,
    service_steam_id: str,
    target_steam_id: str,
    tracking: ServiceFriendship | None,
) -> tuple[datetime | None, str]:
    """返回 (成为好友的起始时间, 来源)，无法确认时返回 (None, unknown)。"""

    # Steam Web API 的 friend_since 是最精确的数据源。
    if tracking is not None and tracking.friend_since is not None:
        return ensure_utc(tracking.friend_since), SOURCE_STEAM_API

    # 绑定账号自己的好友列表缓存里也能拿到服务账号的 friend_since。
    user_friend = db.scalar(
        select(SteamFriend).where(
            SteamFriend.user_id == user_id,
            SteamFriend.friend_steam_id == service_steam_id,
        )
    )
    if user_friend is not None and user_friend.friend_since is not None:
        return ensure_utc(user_friend.friend_since), SOURCE_USER_FRIEND_LIST

    # 项目内记录的都是「检测到好友关系」的时间上界，取其中最晚的一个作为保守估计：
    # 真实成为好友时间 <= 记录时间，因此估算出的好友时长只会更短。
    candidates: list[tuple[datetime, str]] = []
    if tracking is not None:
        # 好友时间记录表是权威项目内记录；这里不再混入好友请求行，
        # 避免历史请求状态被重新确认时把接受时间刷新到更晚。
        if tracking.accepted_at is not None:
            candidates.append(
                (ensure_utc(tracking.accepted_at), SOURCE_FRIEND_REQUEST)
            )
        if tracking.first_seen_at is not None:
            candidates.append(
                (ensure_utc(tracking.first_seen_at), SOURCE_SERVICE_FRIEND_CACHE)
            )
    else:
        # 兼容早期尚未写入 service_friendships 表的历史好友请求记录。
        request_row = db.get(ServiceFriendRequest, user_id)
        if (
            request_row is not None
            and request_row.status == FriendRequestStatus.ACCEPTED
            and request_row.service_steam_id == service_steam_id
            and request_row.target_steam_id == target_steam_id
            and request_row.resolved_at is not None
        ):
            candidates.append(
                (ensure_utc(request_row.resolved_at), SOURCE_FRIEND_REQUEST)
            )

    if not candidates:
        return None, SOURCE_UNKNOWN
    return max(candidates, key=lambda item: item[0])


def _load_friend_and_tracking(
    db: Session, service_steam_id: str, target_steam_id: str
) -> tuple[ServiceFriend | None, ServiceFriendship | None]:
    friend = db.scalar(
        select(ServiceFriend).where(
            ServiceFriend.service_steam_id == service_steam_id,
            ServiceFriend.friend_steam_id == target_steam_id,
        )
    )
    tracking = service_friends.get_friendship_tracking(
        db, service_steam_id, target_steam_id
    )
    return friend, tracking


def check_service_gift_eligibility(
    db: Session,
    user_id: int,
    *,
    refresh: bool = False,
    service_steam_id: str | None = None,
) -> GiftEligibility:
    """判断当前用户绑定账号能否接收服务账号的礼物。

    ``service_steam_id`` 指定要检查的服务账号（页面上的选择）；为空时取启用列表
    里的第一个。``refresh=True`` 时会实时刷新该账号的好友缓存（含 Steam API 的
    friend_since）；默认优先使用长期缓存。
    """

    from app.integrations.steam import accounts as service_accounts

    binding = require_bound_steam_account(db, user_id)

    account = service_accounts.resolve_account(service_steam_id)
    if account is not None:
        service_steam_id = account.steam_id
    if not service_steam_id:
        service_steam_id = service_friends.cached_service_steam_id(db)
    if not service_steam_id:
        raise SteamServiceError(SERVICE_STEAM_ID_NOT_CONFIGURED_DETAIL, status_code=503)

    friend, tracking = _load_friend_and_tracking(
        db, service_steam_id, binding.steam_id
    )
    has_synced = service_friends.has_synced_cache(db, service_steam_id)

    # 仅在从未同步过、显式手动刷新（带 30 秒账号级冷却）或好友行存在但缺少时间记录时回源；
    # 已建立好友缓存但用户不是好友时直接信任本地缓存，避免非好友用户每次进页都穿透打 Steam。
    should_sync = refresh or (not has_synced) or (friend is not None and tracking is None)
    if should_sync:
        try:
            if refresh:
                friends, synced_service_steam_id, _, _ = (
                    service_friends.sync_service_friends_throttled(db, service_steam_id)
                )
            else:
                friends, synced_service_steam_id, _ = (
                    service_friends.sync_service_friends(db, service_steam_id)
                )
        except SteamServiceError:
            if friend is None and not has_synced:
                raise
        else:
            service_steam_id = synced_service_steam_id
            friend = next(
                (
                    item
                    for item in friends
                    if item.friend_steam_id == binding.steam_id
                ),
                None,
            )
            tracking = service_friends.get_friendship_tracking(
                db, service_steam_id, binding.steam_id
            )

    now = utc_now()
    if friend is None:
        return GiftEligibility(
            eligible=False,
            reason=NOT_FRIEND,
            service_steam_id=service_steam_id,
            friend_since=None,
            friendship_days=None,
            required_friend_days=max(STEAM_GIFT_MIN_FRIEND_DAYS, 0),
            source=SOURCE_UNKNOWN,
            eligible_at=None,
            checked_at=now,
        )

    if STEAM_GIFT_MIN_FRIEND_DAYS <= 0:
        # 明确关闭检查时，仍要求双方是好友（上面的 friend 判断已满足）。
        return GiftEligibility(
            eligible=True,
            reason=CHECK_DISABLED,
            service_steam_id=service_steam_id,
            friend_since=None,
            friendship_days=None,
            required_friend_days=0,
            source=SOURCE_UNKNOWN,
            eligible_at=None,
            checked_at=now,
        )

    friend_since, source = _resolve_friend_since(
        db,
        user_id,
        service_steam_id,
        binding.steam_id,
        tracking,
    )
    if friend_since is None:
        return GiftEligibility(
            eligible=STEAM_GIFT_ALLOW_UNKNOWN_FRIEND_SINCE,
            reason=UNKNOWN,
            service_steam_id=service_steam_id,
            friend_since=None,
            friendship_days=None,
            required_friend_days=STEAM_GIFT_MIN_FRIEND_DAYS,
            source=SOURCE_UNKNOWN,
            eligible_at=None,
            checked_at=now,
        )

    elapsed_seconds = (now - friend_since).total_seconds()
    friendship_days = max(0, int(elapsed_seconds // 86400))
    eligible = elapsed_seconds >= STEAM_GIFT_MIN_FRIEND_DAYS * 86400
    return GiftEligibility(
        eligible=eligible,
        reason=ELIGIBLE if eligible else TOO_RECENT,
        service_steam_id=service_steam_id,
        friend_since=friend_since,
        friendship_days=friendship_days,
        required_friend_days=STEAM_GIFT_MIN_FRIEND_DAYS,
        source=source,
        eligible_at=None
        if eligible
        else friend_since + timedelta(days=STEAM_GIFT_MIN_FRIEND_DAYS),
        checked_at=now,
    )


def ensure_service_gift_eligibility(
    db: Session,
    user_id: int,
    *,
    refresh: bool = False,
    service_steam_id: str | None = None,
) -> GiftEligibility:
    """下单/赠送前调用；不满足条件时抛出带明确原因的错误。"""

    eligibility = check_service_gift_eligibility(
        db, user_id, refresh=refresh, service_steam_id=service_steam_id
    )
    if eligibility.eligible:
        return eligibility

    if eligibility.reason == NOT_FRIEND:
        raise SteamServiceError(
            _SERVICE_NOT_FRIEND_ERROR,
            status_code=409,
            code="service_not_friend",
        )
    if eligibility.reason == TOO_RECENT:
        raise SteamServiceError(
            friendship_too_recent_detail(eligibility.required_friend_days),
            status_code=409,
            code="friendship_too_recent",
        )
    if eligibility.reason == UNKNOWN:
        raise SteamServiceError(
            _FRIEND_SINCE_UNKNOWN_ERROR,
            status_code=409,
            code="friend_since_unknown",
        )
    raise SteamServiceError(
        "Gift eligibility check failed",
        status_code=409,
        code="gift_ineligible",
    )
