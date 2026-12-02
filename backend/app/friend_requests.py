"""服务账号主动向站点账号绑定的 Steam 账号发起好友请求。

发出去的好友请求同样占用服务账号的好友位，因此每条 pending 请求都带有
expires_at；到期后由后台维护任务（以及相关接口的惰性检查）取消请求。
"""

import asyncio
import logging
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

import app.award_orders as award_orders
import app.features as features
import app.game_orders as game_orders
import app.steam_service as steam_service
from app import events, service_accounts, service_friends
from app.config import (
    STEAM_FRIEND_REQUEST_TIMEOUT_SECONDS,
    STEAM_MAINTENANCE_INTERVAL_SECONDS,
    STEAM_SERVICE_FRIEND_CACHE_TTL_SECONDS,
)
from app.database import SessionLocal
from app.models import ServiceFriend, ServiceFriendRequest, SteamAccount
from app.security import ensure_utc, utc_now
from app.steam_service import SteamServiceError

logger = logging.getLogger(__name__)

PENDING = "pending"
ACCEPTED = "accepted"
CANCELLED = "cancelled"
FAILED = "failed"

_SERVICE_STEAM_ID_ERROR = (
    "Steam service account SteamID64 is not configured; "
    "set STEAM_SERVICE_STEAM_ID or include steamLoginSecure in the cookie"
)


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


def _require_binding(db: Session, user_id: int) -> SteamAccount:
    binding = db.get(SteamAccount, user_id)
    if binding is None:
        raise SteamServiceError("Bind a Steam account first", status_code=409)
    return binding


def _resolve_service_account(service_steam_id: str | None = None):
    """按页面选择的服务账号取出配置；为空时用启用列表的第一个。"""

    from app import service_accounts

    account = service_accounts.resolve_account(service_steam_id)
    if account is None:
        raise SteamServiceError(_SERVICE_STEAM_ID_ERROR, status_code=503)
    return account


def _community_session(jar, account) -> str:
    """好友 AJAX 需要 steamcommunity.com 的 sessionid；先访问社区页拿新 Cookie。"""

    from app import service_accounts

    return service_accounts.ensure_community_session(jar, account.steam_id)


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
    """写入最新状态；每个站点账号只有一行记录。"""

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
            # 项目内记录成为好友时间，供需求 8 的赠送资格判断使用。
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
    """实时读取指定服务账号的好友；失败时返回 None，调用方应避免误删好友。"""

    from app import service_accounts

    try:
        account = _resolve_service_account(service_steam_id)
        friends = steam_service.fetch_service_friends(
            account.steam_id, cookie_jar=service_accounts.cookie_jar(account)
        )
        return {friend["steam_id"] for friend in friends}
    except SteamServiceError:
        return None


def _expire_request(
    db: Session,
    row: ServiceFriendRequest,
    now,
    friend_ids: set[str] | None = None,
) -> ServiceFriendRequest:
    """取消一条已超时的 pending 请求；若对方已接受则直接记为 accepted。"""

    previous_status = row.status
    if friend_ids is None:
        friend_ids = _fetch_friend_ids(row.service_steam_id)

    if friend_ids is not None and row.target_steam_id in friend_ids:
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
        _publish_status(row, previous_status)
        return row

    if friend_ids is None:
        # 无法确认对方是否已经接受时不要冒然 RemoveFriend，避免误删好友。
        row.error = "Unable to verify the service friend list; the request will be cancelled later"
        row.updated_at = now
        db.commit()
        db.refresh(row)
        return row

    try:
        account = _resolve_service_account(row.service_steam_id)
        jar = service_accounts.cookie_jar(account)
        steam_service.cancel_sent_friend_request(
            row.target_steam_id,
            cookie_jar=jar,
            session_id=_community_session(jar, account),
        )
    except SteamServiceError as exc:
        # 保留 pending，下一轮维护任务继续尝试取消（好友位仍被占用）。
        row.error = exc.detail[:500]
        row.updated_at = now
        db.commit()
        db.refresh(row)
        return row

    row.status = CANCELLED
    row.error = None
    row.expires_at = None
    row.resolved_at = now
    row.updated_at = now
    db.commit()
    db.refresh(row)
    _publish_status(row, previous_status)
    return row


def ensure_friend_request(
    db: Session, user_id: int, service_steam_id: str | None = None
) -> ServiceFriendRequest:
    """以指定服务账号向当前用户绑定的 Steam 账号发起好友请求（幂等）。

    ``service_steam_id`` 为空时使用启用列表的第一个账号；切换服务账号时，旧账号
    尚未处理的请求会先被撤回，避免同时占用多个好友位。
    """

    binding = _require_binding(db, user_id)
    account = _resolve_service_account(service_steam_id)
    service_steam_id = account.steam_id
    now = utc_now()

    row = db.get(ServiceFriendRequest, user_id)
    if row is not None and row.status == PENDING:
        if (
            row.target_steam_id == binding.steam_id
            and row.service_steam_id == service_steam_id
        ):
            if row.expires_at is not None and ensure_utc(row.expires_at) > now:
                return row
        # 超时请求、换绑账号或换服务账号时，先撤回旧请求，避免继续占用好友位。
        row = _expire_request(db, row, now)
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
        jar = service_accounts.cookie_jar(account)
        steam_service.send_friend_request(
            binding.steam_id,
            cookie_jar=jar,
            session_id=_community_session(jar, account),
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
        _expire_request(db, row, now, friend_ids=friend_ids_by_account[key])
        if before == PENDING and row.status == CANCELLED:
            cancelled += 1
    return cancelled


def cancel_friend_request(db: Session, user_id: int) -> ServiceFriendRequest:
    """用户手动取消当前 pending 的好友请求。"""

    row = db.get(ServiceFriendRequest, user_id)
    if row is None or row.status != PENDING:
        raise SteamServiceError("No pending friend request", status_code=409)

    previous_status = row.status
    now = utc_now()
    friend_ids = _fetch_friend_ids(row.service_steam_id)
    if friend_ids is None:
        raise SteamServiceError(
            "Unable to verify the service friend list; try again later",
            status_code=502,
            code="friend_list_unavailable",
        )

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
        _publish_status(row, previous_status)
        return row

    try:
        account = _resolve_service_account(row.service_steam_id)
        jar = service_accounts.cookie_jar(account)
        steam_service.cancel_sent_friend_request(
            row.target_steam_id,
            cookie_jar=jar,
            session_id=_community_session(jar, account),
        )
    except SteamServiceError as exc:
        row.error = exc.detail[:500]
        row.updated_at = now
        db.commit()
        raise

    row.status = CANCELLED
    row.error = None
    row.expires_at = None
    row.resolved_at = now
    row.updated_at = now
    db.commit()
    db.refresh(row)
    _publish_status(row, previous_status)
    return row


def cancel_pending_for_user(db: Session, user_id: int) -> None:
    """解绑时尽力撤回未处理的好友请求；失败时保留 pending 交给后台重试。"""

    row = db.get(ServiceFriendRequest, user_id)
    if row is None or row.status != PENDING:
        return

    now = utc_now()
    friend_ids = _fetch_friend_ids(row.service_steam_id)
    if friend_ids is None:
        # 无法确认好友关系时不贸然撤回；后台任务会在 Cookie 恢复后重试。
        row.error = "Unable to verify the service friend list; the request will be cancelled later"
        row.updated_at = now
        db.commit()
        return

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
        return

    try:
        account = _resolve_service_account(row.service_steam_id)
        jar = service_accounts.cookie_jar(account)
        steam_service.cancel_sent_friend_request(
            row.target_steam_id,
            cookie_jar=jar,
            session_id=_community_session(jar, account),
        )
    except SteamServiceError as exc:
        row.error = exc.detail[:500]
        row.updated_at = now
        db.commit()
        return

    row.status = CANCELLED
    row.error = None
    row.expires_at = None
    row.resolved_at = now
    row.updated_at = now
    db.commit()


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


def run_maintenance_once() -> None:
    """统一后台维护：按开关执行游戏好友同步与订单清理，并执行社区奖励过期与异步履约补偿。"""

    db = SessionLocal()
    try:
        game_shop_enabled = features.is_feature_enabled(db, "game_shop")

        # 仅在游戏出售功能开启时高频同步服务账号好友缓存，非游戏模式下零无效 Steam 请求。
        if game_shop_enabled:
            try:
                accounts = service_accounts.list_accounts()
            except SteamServiceError as exc:
                logger.info("Service friend cache refresh skipped: %s", exc.detail)
                accounts = []

            for account in accounts:
                try:
                    if not service_friends.cache_needs_refresh(
                        db,
                        account.steam_id,
                        STEAM_SERVICE_FRIEND_CACHE_TTL_SECONDS,
                    ):
                        continue
                    friends, service_steam_id, _ = service_friends.sync_service_friends(
                        db, account.steam_id
                    )
                    reconcile_accepted(
                        db,
                        service_steam_id,
                        {friend.friend_steam_id for friend in friends},
                    )
                except SteamServiceError as exc:
                    logger.info(
                        "Service friend cache refresh skipped for %s: %s",
                        account.steam_id,
                        exc.detail,
                    )

        # 好友请求过期与游戏订单超时：开启游戏开关或存在遗留待处理记录时才执行清理。
        has_pending_friend_req = (
            db.scalar(
                select(ServiceFriendRequest.user_id)
                .where(ServiceFriendRequest.status == PENDING)
                .limit(1)
            )
            is not None
        )
        if game_shop_enabled or has_pending_friend_req:
            try:
                cancelled = expire_pending_requests(db)
                if cancelled:
                    logger.info(
                        "Cancelled %s expired service friend request(s)", cancelled
                    )
            except SteamServiceError as exc:
                logger.info("Friend request expiry skipped: %s", exc.detail)

        if game_shop_enabled or game_orders.has_pending_orders(db):
            try:
                expired_orders = game_orders.expire_pending_orders(db)
                if expired_orders:
                    logger.info("Cancelled %s expired game order(s)", expired_orders)
            except Exception:
                logger.exception("Game order expiry failed")
                db.rollback()

        try:
            expired_award_orders = award_orders.expire_pending_orders(db)
            if expired_award_orders:
                logger.info(
                    "Cancelled %s expired community award order(s)",
                    expired_award_orders,
                )
        except Exception:
            logger.exception("Community award order expiry failed")
            db.rollback()

        try:
            recovered_awards = award_orders.recover_pending_deliveries(db)
            if recovered_awards:
                logger.info(
                    "Dispatched recovery delivery for %s community award order(s)",
                    recovered_awards,
                )
        except Exception:
            logger.exception("Community award delivery recovery failed")
            db.rollback()
    except Exception:
        logger.exception("Steam maintenance task failed")
        db.rollback()
    finally:
        db.close()


async def maintenance_loop() -> None:
    """应用生命周期内的后台维护循环。"""

    while True:
        await asyncio.to_thread(run_maintenance_once)
        await asyncio.sleep(STEAM_MAINTENANCE_INTERVAL_SECONDS)
