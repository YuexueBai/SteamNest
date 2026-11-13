"""服务账号 Steam 好友的长期缓存。

通过服务账号 Cookie 读取好友页的开销较大，而且好友关系不会频繁变化，
因此把结果持久化到数据库；接口默认直接读缓存，由后台任务按 TTL 刷新。
即使服务账号暂时没有好友，ServiceFriendSync 也会记录同步时间，避免反复回源。
"""

from datetime import datetime

from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

import app.steam_service as steam_service
from app.models import ServiceFriend, ServiceFriendSync
from app.security import ensure_utc, utc_now
from app.steam_service import SteamServiceError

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
    now = utc_now()

    existing = {
        friend.friend_steam_id: friend
        for friend in db.scalars(
            select(ServiceFriend).where(ServiceFriend.service_steam_id == service_steam_id)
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

    # 已不在服务账号好友列表中的缓存记录直接移除，避免展示过期关系。
    for friend_steam_id, friend in existing.items():
        if friend_steam_id not in seen:
            db.delete(friend)

    # 服务账号切换后，旧账号的缓存不再有意义。
    db.execute(
        delete(ServiceFriend).where(ServiceFriend.service_steam_id != service_steam_id)
    )
    db.execute(
        delete(ServiceFriendSync).where(ServiceFriendSync.service_steam_id != service_steam_id)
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
