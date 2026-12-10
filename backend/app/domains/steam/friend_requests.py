"""服务账号主动向站点账号绑定的 Steam 账号发起好友请求。

发出去的好友请求同样占用服务账号的好友位，因此每条 pending 请求都带有
``expires_at``；到期后由后台维护调度器（``app.infra.maintenance``）以及接口的惰性检查
负责核销或撤回。
"""

from collections.abc import Callable
from datetime import datetime, timedelta
import logging
import threading
import time

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

import app.integrations.steam.http as steam_http
import app.integrations.steam.social as steam_social
from app.infra import events
from app.integrations.steam import accounts as service_accounts
from app.integrations.steam import friends_cache as service_friends
from app.core.config import STEAM_FRIEND_REQUEST_TIMEOUT_SECONDS
from app.core.database import SessionLocal
from app.core.domain_types import (
    FriendRequestStatus,
    SERVICE_STEAM_ID_NOT_CONFIGURED_DETAIL,
    require_bound_steam_account,
)
from app.core.models import ServiceFriend, ServiceFriendRequest
from app.core.security import ensure_utc, utc_now
from app.integrations.steam.http import SteamServiceError

logger = logging.getLogger(__name__)

# 模块内短别名（权威定义位于 app.core.domain_types.FriendRequestStatus）。
PENDING = FriendRequestStatus.PENDING.value
ACCEPTED = FriendRequestStatus.ACCEPTED.value
CANCELLED = FriendRequestStatus.CANCELLED.value
FAILED = FriendRequestStatus.FAILED.value


def _publish_status(
    row: ServiceFriendRequest, previous_status: str | None
) -> None:
    """状态发生变化时发布 friend_request.updated；Kafka 未配置时自动降级。"""

    if previous_status == row.status:
        return
    events.publish_event(
        events.FRIEND_REQUEST_UPDATED,
        {
            "user_id": row.user_id,
            "service_steam_id": row.service_steam_id,
            "target_steam_id": row.target_steam_id,
            "status": row.status,
            "previous_status": previous_status,
            "error": (row.error or "")[:200] or None,
        },
        key=row.user_id,
    )


def _resolve_service_account(service_steam_id: str | None = None):
    """按页面选择的服务账号取出配置；为空时用启用列表的第一个。"""

    account = service_accounts.resolve_account(service_steam_id)
    if account is None:
        raise SteamServiceError(SERVICE_STEAM_ID_NOT_CONFIGURED_DETAIL, status_code=503)
    return account


# Web API GetFriendList 返回 401/403（好友列表私密或 Key 无效）时的负缓存时长，
# 避免私密服务账号每次核对都白发一次 401 请求后再降级。
_FRIEND_LIST_API_DENY_TTL_SECONDS = 600.0
_friend_list_api_deny_lock = threading.Lock()
_friend_list_api_deny_until: dict[str, float] = {}


def _is_friend_list_api_denied(service_steam_id: str) -> bool:
    now = time.monotonic()
    with _friend_list_api_deny_lock:
        until = _friend_list_api_deny_until.get(service_steam_id)
        if until is None:
            return False
        if now >= until:
            _friend_list_api_deny_until.pop(service_steam_id, None)
            return False
        return True


def _mark_friend_list_api_denied(service_steam_id: str) -> None:
    with _friend_list_api_deny_lock:
        _friend_list_api_deny_until[service_steam_id] = (
            time.monotonic() + _FRIEND_LIST_API_DENY_TTL_SECONDS
        )


def clear_friend_list_api_deny_cache() -> None:
    """清空 GetFriendList 负缓存（用于测试或隐私设置变更后强制恢复）。"""

    with _friend_list_api_deny_lock:
        _friend_list_api_deny_until.clear()


def _community_session(jar, account, *, force: bool = False) -> tuple[str, bool]:
    """获取 steamcommunity.com 的 sessionid（优先命中内存缓存）。"""

    return service_accounts.ensure_community_session_with_source(
        jar, account.steam_id, force=force
    )


def _should_retry_cached_session(exc: SteamServiceError) -> bool:
    """命中缓存会话后若因 Cookie/sessionid 失效被拒绝，允许强制刷新并重试一次。"""

    if exc.code == "cookie_expired" or exc.upstream_status in (401, 403):
        return True
    if exc.code == "rejected":
        lowered = (exc.detail or "").casefold()
        if (
            "session" in lowered
            or "not logged in" in lowered
            or "cookie" in lowered
            or lowered.endswith(": false")
            or lowered.endswith(": unknown error")
        ):
            return True
    return False


def _run_community_action(account, action: Callable[[object, str], None]) -> None:
    """带社区会话缓存与失效自动刷新重试的好友 AJAX 执行器。"""

    jar = service_accounts.cookie_jar(account)
    session_id, from_cache = _community_session(jar, account)
    try:
        action(jar, session_id)
    except SteamServiceError as exc:
        if not from_cache or not _should_retry_cached_session(exc):
            raise
        logger.info(
            "Cached community session rejected for %s (%s); refreshing and retrying once",
            account.steam_id,
            exc.code or exc.detail,
        )
        service_accounts.invalidate_community_session(account.steam_id)
        fresh_jar = service_accounts.cookie_jar(account)
        fresh_session_id, _ = _community_session(fresh_jar, account, force=True)
        action(fresh_jar, fresh_session_id)


def _is_cached_friend(db: Session, service_steam_id: str, steam_id: str) -> bool:
    return (
        db.scalar(
            select(ServiceFriend.id).where(
                ServiceFriend.service_steam_id == service_steam_id,
                ServiceFriend.friend_steam_id == steam_id,
            )
        )
        is not None
    )


def _save_status(
    db: Session,
    *,
    user_id: int,
    service_steam_id: str,
    target_steam_id: str,
    status: str,
    error: str | None,
    attempt: bool,
) -> ServiceFriendRequest:
    """写入最新状态；每个站点账号只维护一行记录。"""

    now = utc_now()
    for _ in range(2):
        row = db.get(ServiceFriendRequest, user_id)
        if row is None:
            row = ServiceFriendRequest(user_id=user_id, attempts=0)
            db.add(row)

        previous_status = row.status
        previous_target = row.target_steam_id
        previous_service = row.service_steam_id

        row.service_steam_id = service_steam_id
        row.target_steam_id = target_steam_id
        row.status = status
        row.error = error[:500] if error else None
        row.updated_at = now
        if attempt:
            row.attempts = (row.attempts or 0) + 1
            row.created_at = now

        if status == PENDING:
            row.expires_at = now + timedelta(seconds=STEAM_FRIEND_REQUEST_TIMEOUT_SECONDS)
            row.resolved_at = None
        else:
            row.expires_at = None
            # 同一段好友关系被重复确认（例如再次调用 ensure_friend_request）时，
            # 保留最早的接受时间，避免成为好友时间被不断往后推。
            same_friendship = (
                previous_status == ACCEPTED
                and previous_target == target_steam_id
                and previous_service == service_steam_id
            )
            if not (same_friendship and row.resolved_at is not None):
                row.resolved_at = now

        if row.created_at is None:
            row.created_at = now

        if status == ACCEPTED:
            # 项目内记录成为好友时间，供赠送资格判断使用。
            service_friends.record_friendship_accepted(
                db, service_steam_id, target_steam_id, now
            )

        try:
            db.commit()
        except IntegrityError:
            # 并发插入同一用户的状态行时重试一次。
            db.rollback()
            continue
        db.refresh(row)
        _publish_status(row, previous_status)
        return row

    raise SteamServiceError("Unable to save the friend request state", status_code=500)


def _fetch_friend_ids(service_steam_id: str | None = None) -> set[str] | None:
    """实时读取指定服务账号的好友；失败时返回 None，调用方应避免误删好友。

    优先调用轻量的 Steam Web API ``ISteamUser/GetFriendList/v1``（纯 JSON）；
    未配置 API Key、好友列表私密（401/403）或接口异常时，自动降级回服务账号
    Cookie 抓取社区好友页 HTML。
    """

    try:
        account = _resolve_service_account(service_steam_id)
    except SteamServiceError:
        return None

    account_api_key = (getattr(account, "api_key", None) or "").strip() or None
    if (
        account_api_key or steam_http.steam_api_configured()
    ) and not _is_friend_list_api_denied(account.steam_id):
        try:
            friends = steam_social.fetch_friends(
                account.steam_id,
                api_key=account_api_key,
                require_friendslist=True,
            )
            return {friend["steam_id"] for friend in friends}
        except SteamServiceError as exc:
            if exc.upstream_status in (401, 403) or exc.status_code == 403:
                _mark_friend_list_api_denied(account.steam_id)
            logger.info(
                "Web API GetFriendList unavailable for %s (%s); falling back to community HTML",
                account.steam_id,
                exc.detail,
            )

    try:
        friends = steam_social.fetch_service_friends(
            account.steam_id,
            cookie_jar=service_accounts.prepare_community_cookie_jar(account),
        )
        return {friend["steam_id"] for friend in friends}
    except SteamServiceError:
        return None


def _resolve_or_cancel_pending_request(
    db: Session,
    row: ServiceFriendRequest,
    *,
    now: datetime,
    friend_ids: set[str] | None = None,
    raise_on_error: bool = False,
    publish_event: bool = True,
) -> ServiceFriendRequest:
    """统一处理 pending 好友请求的核销或撤回：

    1. 若对方已出现在服务账号好友列表中，直接标记为 ``accepted`` 并记录成为好友时间；
    2. 若无法读取好友列表，绝不贸然调用 RemoveFriend，避免误删已成好友的用户；
    3. 否则向 Steam 发起撤回请求，成功后标记为 ``cancelled``。
    """

    previous_status = row.status
    if friend_ids is None:
        friend_ids = _fetch_friend_ids(row.service_steam_id)

    if friend_ids is None:
        if raise_on_error:
            raise SteamServiceError(
                "Unable to verify the service friend list; try again later",
                status_code=502,
                code="friend_list_unavailable",
            )
        row.error = (
            "Unable to verify the service friend list; the request will be cancelled later"
        )
        row.updated_at = now
        db.commit()
        db.refresh(row)
        return row

    if row.target_steam_id in friend_ids:
        row.status = ACCEPTED
        row.error = None
        row.expires_at = None
        row.resolved_at = now
        row.updated_at = now
        service_friends.record_friendship_accepted(
            db, row.service_steam_id, row.target_steam_id, now
        )
        db.commit()
        db.refresh(row)
        if publish_event:
            _publish_status(row, previous_status)
        return row

    try:
        account = _resolve_service_account(row.service_steam_id)
        _run_community_action(
            account,
            lambda jar, sid: steam_social.cancel_sent_friend_request(
                row.target_steam_id,
                cookie_jar=jar,
                session_id=sid,
            ),
        )
    except SteamServiceError as exc:
        # 保留 pending，下一轮维护任务继续尝试取消（好友位仍被占用）。
        row.error = exc.detail[:500]
        row.updated_at = now
        db.commit()
        if raise_on_error:
            raise
        db.refresh(row)
        return row

    row.status = CANCELLED
    row.error = None
    row.expires_at = None
    row.resolved_at = now
    row.updated_at = now
    db.commit()
    db.refresh(row)
    if publish_event:
        _publish_status(row, previous_status)
    return row


def ensure_friend_request(
    db: Session, user_id: int, service_steam_id: str | None = None
) -> ServiceFriendRequest:
    """以指定服务账号向当前用户绑定的 Steam 账号发起好友请求（幂等）。

    ``service_steam_id`` 为空时使用启用列表的第一个账号；切换服务账号时，旧账号
    尚未处理的请求会先被撤回，避免同时占用多个好友位。
    """

    binding = require_bound_steam_account(db, user_id)
    account = _resolve_service_account(service_steam_id)
    service_steam_id = account.steam_id
    now = utc_now()

    row = db.get(ServiceFriendRequest, user_id)
    if row is not None and row.status == PENDING:
        if (
            row.target_steam_id == binding.steam_id
            and row.service_steam_id == service_steam_id
            and row.expires_at is not None
            and ensure_utc(row.expires_at) > now
        ):
            return row
        # 超时请求、换绑账号或换服务账号时，先撤回旧请求，避免继续占用好友位。
        row = _resolve_or_cancel_pending_request(db, row, now=now)
        if (
            row.status == ACCEPTED
            and row.target_steam_id == binding.steam_id
            and row.service_steam_id == service_steam_id
        ):
            return row

    if _is_cached_friend(db, service_steam_id, binding.steam_id):
        return _save_status(
            db,
            user_id=user_id,
            service_steam_id=service_steam_id,
            target_steam_id=binding.steam_id,
            status=ACCEPTED,
            error=None,
            attempt=False,
        )

    # 先记录 pending 再调用 Steam：即使进程在调用过程中退出，请求也有到期时间，
    # 后台任务仍会尝试撤回，不会永久占用服务账号好友位。
    _save_status(
        db,
        user_id=user_id,
        service_steam_id=service_steam_id,
        target_steam_id=binding.steam_id,
        status=PENDING,
        error=None,
        attempt=True,
    )

    try:
        _run_community_action(
            account,
            lambda jar, sid: steam_social.send_friend_request(
                binding.steam_id,
                cookie_jar=jar,
                session_id=sid,
            ),
        )
    except SteamServiceError as exc:
        if exc.code == "already_friends":
            return _save_status(
                db,
                user_id=user_id,
                service_steam_id=service_steam_id,
                target_steam_id=binding.steam_id,
                status=ACCEPTED,
                error=None,
                attempt=False,
            )
        _save_status(
            db,
            user_id=user_id,
            service_steam_id=service_steam_id,
            target_steam_id=binding.steam_id,
            status=FAILED,
            error=exc.detail,
            attempt=False,
        )
        raise

    row = db.get(ServiceFriendRequest, user_id)
    assert row is not None
    return row


def expire_pending_requests(db: Session, user_id: int | None = None) -> int:
    """取消所有已超过 5 分钟仍未处理的好友请求，返回成功取消的数量。"""

    now = utc_now()
    statement = select(ServiceFriendRequest).where(ServiceFriendRequest.status == PENDING)
    if user_id is not None:
        statement = statement.where(ServiceFriendRequest.user_id == user_id)

    rows = list(db.scalars(statement).all())
    overdue = [
        row
        for row in rows
        if row.expires_at is None or ensure_utc(row.expires_at) <= now
    ]
    if not overdue:
        return 0

    # 不同服务账号的好友列表不同：按账号分别读取一次，避免把 A 账号的好友
    # 当成 B 账号的请求结果。
    friend_ids_by_account: dict[str, set[str] | None] = {}
    cancelled = 0
    for row in overdue:
        key = row.service_steam_id
        if key not in friend_ids_by_account:
            friend_ids_by_account[key] = _fetch_friend_ids(key)
        before = row.status
        _resolve_or_cancel_pending_request(
            db, row, now=now, friend_ids=friend_ids_by_account[key]
        )
        if before == PENDING and row.status == CANCELLED:
            cancelled += 1
    return cancelled


def cancel_friend_request(db: Session, user_id: int) -> ServiceFriendRequest:
    """用户手动取消当前 pending 的好友请求。"""

    row = db.get(ServiceFriendRequest, user_id)
    if row is None or row.status != PENDING:
        raise SteamServiceError("No pending friend request", status_code=409)

    return _resolve_or_cancel_pending_request(
        db, row, now=utc_now(), raise_on_error=True
    )


def cancel_pending_for_user(db: Session, user_id: int) -> None:
    """解绑时尽力撤回未处理的好友请求；失败时保留 pending 交给后台维护任务重试。"""

    row = db.get(ServiceFriendRequest, user_id)
    if row is None or row.status != PENDING:
        return

    _resolve_or_cancel_pending_request(
        db, row, now=utc_now(), raise_on_error=False, publish_event=False
    )


def reconcile_user_request(db: Session, user_id: int) -> ServiceFriendRequest | None:
    """用长期好友缓存刷新单个用户的 pending 状态（对方可能已接受）。"""

    row = db.get(ServiceFriendRequest, user_id)
    if row is None or row.status != PENDING:
        return row

    friend_ids = set(
        db.scalars(
            select(ServiceFriend.friend_steam_id).where(
                ServiceFriend.service_steam_id == row.service_steam_id
            )
        ).all()
    )
    reconcile_accepted(db, row.service_steam_id, friend_ids)
    return db.get(ServiceFriendRequest, user_id)


def reconcile_accepted(
    db: Session, service_steam_id: str, friend_ids: set[str]
) -> int:
    """好友缓存刷新后，把对方已接受的好友请求标记为 accepted。"""

    if not friend_ids:
        return 0

    rows = list(
        db.scalars(
            select(ServiceFriendRequest).where(
                ServiceFriendRequest.status == PENDING,
                ServiceFriendRequest.service_steam_id == service_steam_id,
                ServiceFriendRequest.target_steam_id.in_(friend_ids),
            )
        ).all()
    )
    if not rows:
        return 0

    now = utc_now()
    for row in rows:
        row.status = ACCEPTED
        row.error = None
        row.expires_at = None
        row.resolved_at = now
        row.updated_at = now
        service_friends.record_friendship_accepted(
            db, service_steam_id, row.target_steam_id, now
        )
    db.commit()
    return len(rows)


def auto_send_friend_request(user_id: int) -> None:
    """绑定 Steam 账号后由 FastAPI BackgroundTasks 调用；失败不影响绑定。"""

    db = SessionLocal()
    try:
        ensure_friend_request(db, user_id)
    except SteamServiceError as exc:
        logger.info("Auto friend request for user %s failed: %s", user_id, exc.detail)
    except Exception:
        logger.exception("Auto friend request for user %s crashed", user_id)
        db.rollback()
    finally:
        db.close()
