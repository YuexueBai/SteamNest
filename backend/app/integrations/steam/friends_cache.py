"""服务账号 Steam 好友的长期缓存。

通过服务账号 Cookie 读取好友页的开销较大，而且好友关系不会频繁变化，
因此把结果持久化到数据库；接口默认直接读缓存，由后台任务按 TTL 刷新。
即使服务账号暂时没有好友，ServiceFriendSync 也会记录同步时间，避免反复回源。
"""

import logging
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

import app.core.config as config
import app.integrations.steam.http as steam_http
import app.integrations.steam.social as steam_social
from app.core.domain_types import SERVICE_STEAM_ID_NOT_CONFIGURED_DETAIL
from app.framework.cache import Singleflight, app_cache
from app.core.models import ServiceFriend, ServiceFriendship, ServiceFriendSync
from app.core.security import ensure_utc, utc_now
from app.integrations.steam.http import SteamServiceError

logger = logging.getLogger(__name__)
_friend_sync_flight = Singleflight()


def cached_service_steam_id(db: Session) -> str | None:
    """未配置服务账号时，回退到最近一次同步记录里的 SteamID64。"""

    return db.scalar(
        select(ServiceFriendSync.service_steam_id)
        .order_by(ServiceFriendSync.synced_at.desc())
        .limit(1)
    )


def get_friendship_tracking(
    db: Session, service_steam_id: str, friend_steam_id: str
) -> ServiceFriendship | None:
    """读取某段服务账号好友关系的时间记录（不存在时返回 None）。"""

    return db.scalar(
        select(ServiceFriendship).where(
            ServiceFriendship.service_steam_id == service_steam_id,
            ServiceFriendship.friend_steam_id == friend_steam_id,
        )
    )


def record_friendship_accepted(
    db: Session,
    service_steam_id: str,
    friend_steam_id: str,
    accepted_at: datetime | None = None,
) -> ServiceFriendship:
    """记录好友请求被接受/确认已是好友的时间；不提交事务，由调用方统一提交。

    只保留最早的一次接受时间：同一段好友关系被重复确认（例如再次调用
    ``ensure_friend_request``）时，不会把成为好友的时间不断往后推。
    """

    now = utc_now()
    accepted = ensure_utc(accepted_at or now)
    # 调用方可能刚把 ServiceFriendRequest 加到 session 里；这里禁止 autoflush，
    # 避免在好友请求状态行落库前提前触发唯一约束冲突。
    with db.no_autoflush:
        row = get_friendship_tracking(db, service_steam_id, friend_steam_id)
    if row is None:
        row = ServiceFriendship(
            service_steam_id=service_steam_id,
            friend_steam_id=friend_steam_id,
            first_seen_at=accepted,
            accepted_at=accepted,
            updated_at=now,
        )
        db.add(row)
        return row

    if row.accepted_at is None or ensure_utc(row.accepted_at) > accepted:
        row.accepted_at = accepted
    # 项目第一次知道这段好友关系不一定晚于请求被接受的时间，取更早的时间。
    if row.first_seen_at is None or ensure_utc(row.first_seen_at) > accepted:
        row.first_seen_at = accepted
    row.updated_at = now
    return row


def _fetch_friend_since_map(
    service_steam_id: str, *, api_key: str | None = None
) -> dict[str, datetime]:
    """通过 Steam Web API 读取服务账号好友的精确成为好友时间。

    ``GetFriendList`` 要求服务账号的好友列表公开；未配置 API Key 或读取失败时
    返回空字典，调用方会保留此前已知的 ``friend_since`` 并回退到项目内记录。
    """

    if not api_key and not steam_http.steam_api_configured():
        return {}
    try:
        friends = steam_social.fetch_friends(service_steam_id, api_key=api_key)
    except SteamServiceError as exc:
        # 好友页可能仍然可读，只是 API Key 缺失/好友列表未公开；回退到项目记录。
        logger.info("Unable to read Steam friend_since values: %s", exc.detail)
        return {}

    result: dict[str, datetime] = {}
    for friend in friends:
        friend_since = friend.get("friend_since")
        if friend_since is not None:
            result[friend["steam_id"]] = ensure_utc(friend_since)
    return result


def _fetch_remote_friends_via_api(
    service_steam_id: str, *, api_key: str | None = None
) -> tuple[list[dict], dict[str, datetime]]:
    """通过 Steam Web API 读取服务账号公开好友列表与玩家资料。

    仅依赖 ``api.steampowered.com``，在国内机房无法直连 ``steamcommunity.com``
    时依然可用，且一次请求即可拿到精确的 ``friend_since``。
    """

    api_friends = steam_social.fetch_friends(
        service_steam_id, api_key=api_key, require_friendslist=True
    )
    friend_since_map: dict[str, datetime] = {}
    friend_ids: list[str] = []
    for item in api_friends:
        fid = item["steam_id"]
        friend_ids.append(fid)
        friend_since = item.get("friend_since")
        if friend_since is not None:
            friend_since_map[fid] = ensure_utc(friend_since)

    summaries: dict[str, dict] = {}
    if friend_ids:
        try:
            summaries = steam_social.fetch_player_summaries(friend_ids, api_key=api_key)
        except SteamServiceError as exc:
            logger.info("Unable to enrich service friend summaries via Web API: %s", exc.detail)

    remote_friends: list[dict] = []
    for fid in friend_ids:
        summary = summaries.get(fid, {})
        avatar = (
            summary.get("avatarfull")
            or summary.get("avatarmedium")
            or summary.get("avatar")
        )
        remote_friends.append(
            {
                "steam_id": fid,
                "personaname": summary.get("personaname") or None,
                "profile_url": summary.get("profileurl") or None,
                "avatar_url": avatar or None,
            }
        )
    return remote_friends, friend_since_map


def get_cached_friends(
    db: Session, service_steam_id: str
) -> tuple[list[ServiceFriend], datetime | None]:
    friends = list(
        db.scalars(
            select(ServiceFriend)
            .where(ServiceFriend.service_steam_id == service_steam_id)
            .order_by(ServiceFriend.id)
        ).all()
    )
    state = db.get(ServiceFriendSync, service_steam_id)
    return friends, (ensure_utc(state.synced_at) if state is not None else None)


def has_synced_cache(db: Session, service_steam_id: str) -> bool:
    """该服务账号是否已经建立过本地好友缓存（即使好友数为 0 也返回 True）。"""

    return db.get(ServiceFriendSync, service_steam_id) is not None


def cache_needs_refresh(db: Session, service_steam_id: str, ttl_seconds: float) -> bool:
    state = db.get(ServiceFriendSync, service_steam_id)
    if state is None:
        return True
    return (utc_now() - ensure_utc(state.synced_at)).total_seconds() >= ttl_seconds


def sync_service_friends_throttled(
    db: Session,
    service_steam_id: str | None = None,
    *,
    cooldown_seconds: float | None = None,
) -> tuple[list[ServiceFriend], str, datetime, bool]:
    """带服务账号级冷却节流的手动刷新入口，返回 ``(friends, service_steam_id, synced_at, from_upstream)``。"""

    from app.integrations.steam import accounts as service_accounts

    account = service_accounts.resolve_account(service_steam_id)
    if account is None:
        raise SteamServiceError(SERVICE_STEAM_ID_NOT_CONFIGURED_DETAIL, status_code=503)
    resolved_id = account.steam_id
    cooldown = (
        config.STEAM_MANUAL_REFRESH_COOLDOWN_SECONDS
        if cooldown_seconds is None
        else cooldown_seconds
    )

    state = db.get(ServiceFriendSync, resolved_id)
    if (
        state is not None
        and cooldown > 0
        and (utc_now() - ensure_utc(state.synced_at)).total_seconds() < cooldown
    ):
        friends, synced_at = get_cached_friends(db, resolved_id)
        return friends, resolved_id, synced_at or ensure_utc(state.synced_at), False

    if (
        state is not None
        and cooldown > 0
        and not app_cache.try_acquire_cooldown(
            f"cooldown:service_friends:{resolved_id}", cooldown
        )
    ):
        friends, synced_at = get_cached_friends(db, resolved_id)
        return friends, resolved_id, synced_at or ensure_utc(state.synced_at), False

    friends, synced_id, synced_at = sync_service_friends(db, resolved_id)
    return friends, synced_id, synced_at, True


def sync_service_friends(
    db: Session, service_steam_id: str | None = None
) -> tuple[list[ServiceFriend], str, datetime]:
    """实时读取指定服务账号的好友并更新长期缓存，返回 (好友, 服务账号ID, 同步时间)。

    ``service_steam_id`` 为空时使用启用列表里的第一个账号；每个账号的缓存按
    SteamID64 分开保存，多个服务账号可以并行维护自己的好友列表。并发同步通过
    Singleflight 合并上游拉取。
    """

    from app.integrations.steam import accounts as service_accounts

    account = service_accounts.resolve_account(service_steam_id)
    if account is None:
        raise SteamServiceError(SERVICE_STEAM_ID_NOT_CONFIGURED_DETAIL, status_code=503)

    service_steam_id = account.steam_id
    api_key = account.api_key or None

    def _fetch_remote() -> tuple[list[dict], dict[str, datetime]]:
        fetched_friends: list[dict] | None = None
        since_map: dict[str, datetime] = {}

        if api_key or steam_http.steam_api_configured():
            try:
                fetched_friends, since_map = _fetch_remote_friends_via_api(
                    service_steam_id, api_key=api_key
                )
            except SteamServiceError as exc:
                logger.info(
                    "Service friend Web API sync unavailable for %s (%s); falling back to community HTML",
                    service_steam_id,
                    exc.detail,
                )

        if fetched_friends is None:
            fetched_friends = steam_social.fetch_service_friends(
                service_steam_id,
                cookie_jar=service_accounts.prepare_community_cookie_jar(account),
            )
            since_map = _fetch_friend_since_map(service_steam_id, api_key=api_key)
        return fetched_friends, since_map

    remote_friends, friend_since_map = _friend_sync_flight.do(
        f"service_friends:{service_steam_id}", _fetch_remote
    )
    now = utc_now()

    existing = {
        friend.friend_steam_id: friend
        for friend in db.scalars(
            select(ServiceFriend).where(ServiceFriend.service_steam_id == service_steam_id)
        ).all()
    }
    existing_tracking = {
        row.friend_steam_id: row
        for row in db.scalars(
            select(ServiceFriendship).where(
                ServiceFriendship.service_steam_id == service_steam_id
            )
        ).all()
    }

    seen: set[str] = set()
    for item in remote_friends:
        friend_steam_id = item["steam_id"]
        seen.add(friend_steam_id)
        friend = existing.get(friend_steam_id)
        if friend is None:
            friend = ServiceFriend(
                service_steam_id=service_steam_id,
                friend_steam_id=friend_steam_id,
            )
            db.add(friend)

        friend.personaname = item.get("personaname")
        friend.profile_url = item.get("profile_url")
        friend.avatar_url = item.get("avatar_url")
        friend.synced_at = now

        tracking = existing_tracking.get(friend_steam_id)
        if tracking is None:
            tracking = ServiceFriendship(
                service_steam_id=service_steam_id,
                friend_steam_id=friend_steam_id,
                first_seen_at=now,
                updated_at=now,
            )
            db.add(tracking)
            existing_tracking[friend_steam_id] = tracking
        friend_since = friend_since_map.get(friend_steam_id)
        if friend_since is not None:
            tracking.friend_since = friend_since
        tracking.updated_at = now

    # 已不在服务账号好友列表中的缓存记录直接移除，避免展示过期关系；
    # 好友时间记录同步删除，重新加好友后会重新计时。
    for friend_steam_id, friend in existing.items():
        if friend_steam_id not in seen:
            db.delete(friend)
    for friend_steam_id, tracking in existing_tracking.items():
        if friend_steam_id not in seen:
            db.delete(tracking)

    # 多个服务账号各自维护自己的缓存；这里只清理本账号已不在好友列表中的记录，
    # 不影响其它服务账号的好友与时间记录。

    state = db.get(ServiceFriendSync, service_steam_id)
    if state is None:
        state = ServiceFriendSync(service_steam_id=service_steam_id)
        db.add(state)
    state.synced_at = now
    state.friend_count = len(seen)

    try:
        db.commit()
    except IntegrityError:
        # 后台刷新与接口刷新并发时可能同时插入同一条好友，回滚后读取已提交的缓存。
        db.rollback()
        friends, synced_at = get_cached_friends(db, service_steam_id)
        return friends, service_steam_id, synced_at or now

    friends, synced_at = get_cached_friends(db, service_steam_id)
    return friends, service_steam_id, synced_at or now
