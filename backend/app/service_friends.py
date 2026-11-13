"""服务账号 Steam 好友的长期缓存。

通过服务账号 Cookie 读取好友页的开销较大，而且好友关系不会频繁变化，
因此把结果持久化到数据库；接口默认直接读缓存，由后台任务按 TTL 刷新。
即使服务账号暂时没有好友，ServiceFriendSync 也会记录同步时间，避免反复回源。
"""

import logging
from datetime import datetime

from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

import app.steam_service as steam_service
from app.models import ServiceFriend, ServiceFriendship, ServiceFriendSync
from app.security import ensure_utc, utc_now
from app.steam_service import SteamServiceError

logger = logging.getLogger(__name__)

_SERVICE_STEAM_ID_ERROR = (
    "Steam service account SteamID64 is not configured; "
    "set STEAM_SERVICE_STEAM_ID or include steamLoginSecure in the cookie"
)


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


def _fetch_friend_since_map(service_steam_id: str) -> dict[str, datetime]:
    """通过 Steam Web API 读取服务账号好友的精确成为好友时间。

    ``GetFriendList`` 要求服务账号的好友列表公开；未配置 API Key 或读取失败时
    返回空字典，调用方会保留此前已知的 ``friend_since`` 并回退到项目内记录。
    """

    if not steam_service.steam_api_configured():
        return {}
    try:
        friends = steam_service.fetch_friends(service_steam_id)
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


def cache_needs_refresh(db: Session, service_steam_id: str, ttl_seconds: float) -> bool:
    state = db.get(ServiceFriendSync, service_steam_id)
    if state is None:
        return True
    return (utc_now() - ensure_utc(state.synced_at)).total_seconds() >= ttl_seconds


def sync_service_friends(db: Session) -> tuple[list[ServiceFriend], str, datetime]:
    """实时读取服务账号好友并更新长期缓存，返回 (好友, 服务账号ID, 同步时间)。"""

    service_steam_id = steam_service.service_account_steam_id()
    if not service_steam_id:
        raise SteamServiceError(_SERVICE_STEAM_ID_ERROR, status_code=503)

    remote_friends = steam_service.fetch_service_friends()
    friend_since_map = _fetch_friend_since_map(service_steam_id)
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

    # 服务账号切换后，旧账号的缓存与好友时间记录不再有意义。
    db.execute(
        delete(ServiceFriend).where(ServiceFriend.service_steam_id != service_steam_id)
    )
    db.execute(
        delete(ServiceFriendSync).where(ServiceFriendSync.service_steam_id != service_steam_id)
    )
    db.execute(
        delete(ServiceFriendship).where(
            ServiceFriendship.service_steam_id != service_steam_id
        )
    )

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
