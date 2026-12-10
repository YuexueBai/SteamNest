"""L3 持久化快照存储与统一后台拉取编排器（``RefreshCoordinator``）。

解决单机/无 Redis 部署下进程重启丢失长周期缓存的问题，并把全站外部 Steam 拉取
收敛为统一的策略原语：
1. ``DailySchedule``：按指定时区整点（默认北京时间 04:00）每日后台拉取一次，
   用户访问只读 L1/L2/L3 缓存，仅冷启动无任何快照时 Singleflight 首拉一次；
2. ``PeriodicWithDirtyThrottle``：常规周期（默认 30 分钟）保底刷新，业务事件
   触发 ``mark_dirty`` 后由后台按最小节流间隔（默认 30 秒）合并主动刷新；
3. 指数退避（60s -> 180s -> 600s）：上游故障或 Cookie 过期时避免后台高频刷请求；
4. 跨进程兼容：``dirty_at`` 落库在 ``cache_snapshots``，Kafka Worker 或多进程履约
   完成后置脏即可被主维护循环统一感知并合并刷新。
"""

from __future__ import annotations

import copy
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone, tzinfo
import json
import logging
import threading
from typing import Any, Callable, TypeVar
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import select
from sqlalchemy.exc import OperationalError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.infra import redis_store as redis_cache
from app.core.database import SessionLocal
from app.framework.cache import Singleflight, app_cache
from app.core.models import CacheSnapshot
from app.core.security import ensure_utc, utc_now

logger = logging.getLogger(__name__)

T = TypeVar("T")

_BACKOFF_SCHEDULE_SECONDS: tuple[float, ...] = (60.0, 180.0, 600.0)


@dataclass(frozen=True)
class SnapshotMeta:
    cache_key: str
    category: str
    payload: Any
    has_payload: bool
    fetched_at: datetime | None
    expires_at: datetime | None
    stale_until: datetime | None
    dirty_at: datetime | None
    dirty_reason: str | None
    error_count: int
    last_error: str | None
    last_error_at: datetime | None
    backoff_until: datetime | None
    updated_at: datetime | None


def resolve_timezone(tz_name: str) -> tzinfo:
    """解析 IANA 时区；Windows 环境缺少 tzdata 时对东八区优雅降级为 UTC+8。"""

    name = (tz_name or "").strip() or "Asia/Shanghai"
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError:
        if name.lower() in (
            "asia/shanghai",
            "asia/chongqing",
            "asia/beijing",
            "prc",
            "cst",
            "utc+8",
            "+08:00",
        ):
            return timezone(timedelta(hours=8))
        logger.warning("Timezone %s unavailable; falling back to UTC", name)
        return timezone.utc


def current_daily_window_start(
    now: datetime, *, tz_name: str, refresh_hour: int
) -> datetime:
    """计算当前时刻对应的最近一次「每日整点刷新窗口」起始时间（返回 UTC）。"""

    now_utc = ensure_utc(now)
    tz = resolve_timezone(tz_name)
    local_now = now_utc.astimezone(tz)
    window_local = local_now.replace(
        hour=max(0, min(23, int(refresh_hour))),
        minute=0,
        second=0,
        microsecond=0,
    )
    if local_now < window_local:
        window_local -= timedelta(days=1)
    return window_local.astimezone(timezone.utc)


def is_daily_due(
    fetched_at: datetime | None,
    now: datetime,
    *,
    tz_name: str,
    refresh_hour: int,
    max_age_seconds: float = 86400.0,
    backoff_until: datetime | None = None,
) -> tuple[bool, str]:
    """判断每日定时任务当前是否需要执行。"""

    now_utc = ensure_utc(now)
    if backoff_until is not None and now_utc < ensure_utc(backoff_until):
        return False, "backoff"
    if fetched_at is None:
        return True, "cold"
    fetched_utc = ensure_utc(fetched_at)
    window_start = current_daily_window_start(
        now_utc, tz_name=tz_name, refresh_hour=refresh_hour
    )
    if fetched_utc < window_start:
        return True, "daily_window"
    if max_age_seconds > 0 and (now_utc - fetched_utc).total_seconds() >= max_age_seconds:
        return True, "max_age"
    return False, "fresh"


def should_refresh_periodic_or_dirty(
    fetched_at: datetime | None,
    dirty_at: datetime | None,
    backoff_until: datetime | None,
    now: datetime,
    *,
    base_interval: float,
    dirty_interval: float,
) -> tuple[bool, str]:
    """判断「周期保底 + 事件脏标记节流」资源当前是否应主动拉取。"""

    now_utc = ensure_utc(now)
    if backoff_until is not None and now_utc < ensure_utc(backoff_until):
        return False, "backoff"
    if fetched_at is None:
        return True, "cold"
    age = (now_utc - ensure_utc(fetched_at)).total_seconds()
    if dirty_at is not None and age >= max(dirty_interval, 0.0):
        return True, "dirty"
    if age >= max(base_interval, 1.0):
        return True, "periodic"
    return False, "fresh"


class SnapshotStore:
    """基于 SQLite/SQLAlchemy ``cache_snapshots`` 表的 L3 持久化快照存储。"""

    def __init__(self, session_factory: Callable[[], Session] | None = None) -> None:
        self._session_factory = session_factory or SessionLocal
        self._lock = threading.Lock()

    def set_session_factory(self, factory: Callable[[], Session]) -> None:
        self._session_factory = factory

    def _run_with_db(
        self,
        db: Session | None,
        fn: Callable[[Session], T],
        default: T,
    ) -> T:
        if db is not None:
            try:
                return fn(db)
            except OperationalError as exc:
                logger.debug("SnapshotStore skipped (schema unavailable): %s", exc)
                return default
            except SQLAlchemyError as exc:
                logger.warning("SnapshotStore operation failed: %s", exc)
                return default

        session = self._session_factory()
        try:
            return fn(session)
        except OperationalError as exc:
            logger.debug("SnapshotStore skipped (schema unavailable): %s", exc)
            session.rollback()
            return default
        except SQLAlchemyError as exc:
            logger.warning("SnapshotStore operation failed: %s", exc)
            session.rollback()
            return default
        finally:
            session.close()

    @staticmethod
    def _row_to_meta(row: CacheSnapshot) -> SnapshotMeta:
        has_payload = row.payload_json is not None
        payload: Any = None
        if has_payload and row.payload_json is not None:
            try:
                payload = json.loads(row.payload_json)
            except (TypeError, ValueError):
                has_payload = False
                payload = None
        return SnapshotMeta(
            cache_key=row.cache_key,
            category=row.category,
            payload=payload,
            has_payload=has_payload,
            fetched_at=ensure_utc(row.fetched_at) if row.fetched_at else None,
            expires_at=ensure_utc(row.expires_at) if row.expires_at else None,
            stale_until=ensure_utc(row.stale_until) if row.stale_until else None,
            dirty_at=ensure_utc(row.dirty_at) if row.dirty_at else None,
            dirty_reason=row.dirty_reason,
            error_count=int(row.error_count or 0),
            last_error=row.last_error,
            last_error_at=ensure_utc(row.last_error_at) if row.last_error_at else None,
            backoff_until=ensure_utc(row.backoff_until) if row.backoff_until else None,
            updated_at=ensure_utc(row.updated_at) if row.updated_at else None,
        )

    def get(
        self, cache_key: str, *, db: Session | None = None
    ) -> SnapshotMeta | None:
        def _op(session: Session) -> SnapshotMeta | None:
            row = session.get(CacheSnapshot, cache_key)
            if row is None:
                return None
            return self._row_to_meta(row)

        return self._run_with_db(db, _op, None)

    def put(
        self,
        cache_key: str,
        category: str,
        payload: Any,
        *,
        ttl_seconds: float,
        stale_seconds: float = 86400.0,
        fetched_at: datetime | None = None,
        clear_dirty: bool = True,
        db: Session | None = None,
    ) -> SnapshotMeta | None:
        now = ensure_utc(fetched_at or utc_now())
        serialized = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        expires = now + timedelta(seconds=max(ttl_seconds, 1.0))
        stale = expires + timedelta(seconds=max(stale_seconds, 0.0))

        def _op(session: Session) -> SnapshotMeta:
            with self._lock:
                row = session.get(CacheSnapshot, cache_key)
                if row is None:
                    row = CacheSnapshot(
                        cache_key=cache_key,
                        category=category[:64],
                        updated_at=now,
                    )
                    session.add(row)
                row.category = category[:64]
                row.payload_json = serialized
                row.fetched_at = now
                row.expires_at = expires
                row.stale_until = stale
                row.error_count = 0
                row.last_error = None
                row.last_error_at = None
                row.backoff_until = None
                row.updated_at = now
                if clear_dirty:
                    row.dirty_at = None
                    row.dirty_reason = None
                session.commit()
                return self._row_to_meta(row)

        return self._run_with_db(db, _op, None)

    def update_payload_optimistic(
        self,
        cache_key: str,
        category: str,
        payload: Any,
        *,
        dirty_reason: str | None = None,
        db: Session | None = None,
    ) -> SnapshotMeta | None:
        """乐观更新快照载荷（例如本地已扣减余额/点数），不推进 ``fetched_at`` 并保留/置脏。"""

        now = utc_now()
        serialized = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))

        def _op(session: Session) -> SnapshotMeta:
            with self._lock:
                row = session.get(CacheSnapshot, cache_key)
                if row is None:
                    row = CacheSnapshot(
                        cache_key=cache_key,
                        category=category[:64],
                        updated_at=now,
                    )
                    session.add(row)
                row.category = category[:64]
                row.payload_json = serialized
                if dirty_reason:
                    row.dirty_at = row.dirty_at or now
                    row.dirty_reason = dirty_reason[:128]
                    # 业务扣减已发生，解除被动错误退避以便 30s 窗口尽快对账校平。
                    row.backoff_until = None
                row.updated_at = now
                session.commit()
                return self._row_to_meta(row)

        return self._run_with_db(db, _op, None)

    def clear_dirty(
        self, cache_key: str, *, db: Session | None = None
    ) -> None:
        now = utc_now()

        def _op(session: Session) -> None:
            with self._lock:
                row = session.get(CacheSnapshot, cache_key)
                if row is None:
                    return
                row.dirty_at = None
                row.dirty_reason = None
                row.updated_at = now
                session.commit()

        self._run_with_db(db, _op, None)

    def mark_dirty(
        self,
        cache_key: str,
        category: str,
        reason: str,
        *,
        db: Session | None = None,
    ) -> None:
        now = utc_now()

        def _op(session: Session) -> None:
            with self._lock:
                row = session.get(CacheSnapshot, cache_key)
                if row is None:
                    row = CacheSnapshot(
                        cache_key=cache_key,
                        category=category[:64],
                        dirty_at=now,
                        dirty_reason=reason[:128],
                        updated_at=now,
                    )
                    session.add(row)
                else:
                    row.category = category[:64]
                    row.dirty_at = row.dirty_at or now
                    row.dirty_reason = reason[:128]
                    # 业务状态已变化，解除此前的被动退避以便尽早校平（若仍失败会重新退避）。
                    row.backoff_until = None
                    row.updated_at = now
                session.commit()

        self._run_with_db(db, _op, None)

    def record_error(
        self,
        cache_key: str,
        category: str,
        error_message: str,
        *,
        db: Session | None = None,
    ) -> datetime:
        now = utc_now()

        def _op(session: Session) -> datetime:
            with self._lock:
                row = session.get(CacheSnapshot, cache_key)
                if row is None:
                    row = CacheSnapshot(
                        cache_key=cache_key,
                        category=category[:64],
                        error_count=0,
                        updated_at=now,
                    )
                    session.add(row)
                count = int(row.error_count or 0) + 1
                idx = min(count - 1, len(_BACKOFF_SCHEDULE_SECONDS) - 1)
                backoff_until = now + timedelta(seconds=_BACKOFF_SCHEDULE_SECONDS[idx])
                row.category = category[:64]
                row.error_count = count
                row.last_error = (error_message or "unknown error")[:500]
                row.last_error_at = now
                row.backoff_until = backoff_until
                row.updated_at = now
                session.commit()
                return backoff_until

        return self._run_with_db(
            db,
            _op,
            now + timedelta(seconds=_BACKOFF_SCHEDULE_SECONDS[0]),
        )

    def list_snapshots(
        self, category: str | None = None, *, db: Session | None = None
    ) -> list[dict[str, Any]]:
        def _op(session: Session) -> list[dict[str, Any]]:
            stmt = select(CacheSnapshot).order_by(
                CacheSnapshot.category, CacheSnapshot.cache_key
            )
            if category:
                stmt = stmt.where(CacheSnapshot.category == category)
            rows = list(session.scalars(stmt).all())
            items: list[dict[str, Any]] = []
            for row in rows:
                items.append(
                    {
                        "cache_key": row.cache_key,
                        "category": row.category,
                        "has_payload": row.payload_json is not None,
                        "fetched_at": (
                            ensure_utc(row.fetched_at).isoformat()
                            if row.fetched_at
                            else None
                        ),
                        "expires_at": (
                            ensure_utc(row.expires_at).isoformat()
                            if row.expires_at
                            else None
                        ),
                        "stale_until": (
                            ensure_utc(row.stale_until).isoformat()
                            if row.stale_until
                            else None
                        ),
                        "dirty_at": (
                            ensure_utc(row.dirty_at).isoformat()
                            if row.dirty_at
                            else None
                        ),
                        "dirty_reason": row.dirty_reason,
                        "error_count": int(row.error_count or 0),
                        "last_error": row.last_error,
                        "last_error_at": (
                            ensure_utc(row.last_error_at).isoformat()
                            if row.last_error_at
                            else None
                        ),
                        "backoff_until": (
                            ensure_utc(row.backoff_until).isoformat()
                            if row.backoff_until
                            else None
                        ),
                    }
                )
            return items

        return self._run_with_db(db, _op, [])


class RefreshCoordinator:
    """统一编排 L1/L2/L3 缓存读取、后台定时刷新、脏标记合并刷新与运维观测。"""

    def __init__(self, store: SnapshotStore) -> None:
        self.store = store
        self._flight = Singleflight()
        self._stats_lock = threading.Lock()
        self._counters: dict[str, int] = {
            "l1_hits": 0,
            "l2_hits": 0,
            "l3_hits": 0,
            "upstream_fetches": 0,
            "upstream_errors": 0,
            "dirty_marks": 0,
        }

    def _inc(self, name: str) -> None:
        with self._stats_lock:
            self._counters[name] = self._counters.get(name, 0) + 1

    def stats(self) -> dict[str, int]:
        with self._stats_lock:
            return dict(self._counters)

    def reset_stats(self) -> None:
        with self._stats_lock:
            for key in self._counters:
                self._counters[key] = 0

    def _hydrate_l1_l2(
        self,
        cache_key: str,
        value: Any,
        *,
        ttl_seconds: float,
        stale_seconds: float,
        tags: tuple[str, ...],
        use_redis: bool,
    ) -> None:
        app_cache.set(
            cache_key,
            value,
            ttl=max(ttl_seconds, 1.0),
            swr_ttl=max(stale_seconds, 0.0),
            tags=tags,
            use_redis=use_redis,
        )

    def read_snapshot(
        self,
        cache_key: str,
        category: str,
        loader: Callable[[], T],
        *,
        ttl_seconds: float,
        stale_seconds: float = 86400.0,
        tags: tuple[str, ...] = (),
        use_redis: bool = True,
        force: bool = False,
        cache_only: bool = True,
        allow_cold_fetch: bool = True,
        clone: bool = False,
        db: Session | None = None,
    ) -> tuple[T, bool]:
        """读取三级持久化快照，返回 ``(value, from_cache)``。

        - ``cache_only=True``（推荐给用户浏览请求）：只要 L1/L2/L3 存在任何历史快照
          就直接返回，不阻塞用户请求去打上游；真正的周期刷新交由后台调度器负责；
        - 仅当冷启动三层全空（且 ``allow_cold_fetch=True``）或 ``force=True`` 时，
          通过 Singleflight 同步回源并同时回填 L1+L2+L3。
        """

        if not force:
            hit = app_cache.get_with_status(
                cache_key, clone=clone, allow_stale=cache_only
            )
            if hit is not None:
                self._inc("l1_hits")
                return hit[0], True

            if use_redis and redis_cache.configured():
                remote = redis_cache.get_json(f"steamnest:c:{cache_key}")
                if remote is not None:
                    self._inc("l2_hits")
                    self._hydrate_l1_l2(
                        cache_key,
                        remote,
                        ttl_seconds=ttl_seconds,
                        stale_seconds=stale_seconds,
                        tags=tags,
                        use_redis=False,
                    )
                    out = copy.deepcopy(remote) if clone else remote
                    return out, True

            meta = self.store.get(cache_key, db=db)
            if meta is not None and meta.has_payload:
                now = utc_now()
                remaining_ttl = ttl_seconds
                if meta.expires_at is not None:
                    remaining_ttl = max(
                        1.0, (meta.expires_at - now).total_seconds()
                    )
                if cache_only or (
                    meta.expires_at is not None and now < meta.expires_at
                ):
                    self._inc("l3_hits")
                    self._hydrate_l1_l2(
                        cache_key,
                        meta.payload,
                        ttl_seconds=remaining_ttl,
                        stale_seconds=stale_seconds,
                        tags=tags,
                        use_redis=use_redis,
                    )
                    out = copy.deepcopy(meta.payload) if clone else meta.payload
                    return out, True

            if not allow_cold_fetch:
                raise KeyError(f"Cache snapshot missing for {cache_key}")

        def _fetch_once() -> T:
            self._inc("upstream_fetches")
            try:
                loaded = loader()
            except Exception as exc:
                self._inc("upstream_errors")
                self.store.record_error(
                    cache_key, category, f"{type(exc).__name__}: {exc}", db=db
                )
                if not force:
                    fallback = app_cache.get_with_status(
                        cache_key, clone=clone, allow_stale=True
                    )
                    if fallback is not None:
                        return fallback[0]
                    meta_fb = self.store.get(cache_key, db=db)
                    if meta_fb is not None and meta_fb.has_payload:
                        return (
                            copy.deepcopy(meta_fb.payload)
                            if clone
                            else meta_fb.payload
                        )
                raise

            self.store.put(
                cache_key,
                category,
                loaded,
                ttl_seconds=ttl_seconds,
                stale_seconds=stale_seconds,
                clear_dirty=True,
                db=db,
            )
            self._hydrate_l1_l2(
                cache_key,
                loaded,
                ttl_seconds=ttl_seconds,
                stale_seconds=stale_seconds,
                tags=tags,
                use_redis=use_redis,
            )
            return loaded

        value = self._flight.do(f"snap:{cache_key}", _fetch_once)
        out = copy.deepcopy(value) if clone else value
        return out, False

    def put_snapshot(
        self,
        cache_key: str,
        category: str,
        value: Any,
        *,
        ttl_seconds: float,
        stale_seconds: float = 86400.0,
        tags: tuple[str, ...] = (),
        use_redis: bool = True,
        clear_dirty: bool = True,
        db: Session | None = None,
    ) -> None:
        self.store.put(
            cache_key,
            category,
            value,
            ttl_seconds=ttl_seconds,
            stale_seconds=stale_seconds,
            clear_dirty=clear_dirty,
            db=db,
        )
        self._hydrate_l1_l2(
            cache_key,
            value,
            ttl_seconds=ttl_seconds,
            stale_seconds=stale_seconds,
            tags=tags,
            use_redis=use_redis,
        )

    def update_optimistic(
        self,
        cache_key: str,
        category: str,
        value: Any,
        *,
        ttl_seconds: float,
        stale_seconds: float = 86400.0,
        tags: tuple[str, ...] = (),
        use_redis: bool = True,
        dirty_reason: str | None = None,
        db: Session | None = None,
    ) -> None:
        """乐观更新 L1/L2/L3 快照内容（如订单交付后立即扣减余额/点数），同时标脏待后台校平。"""

        if dirty_reason:
            self._inc("dirty_marks")
        self.store.update_payload_optimistic(
            cache_key,
            category,
            value,
            dirty_reason=dirty_reason,
            db=db,
        )
        self._hydrate_l1_l2(
            cache_key,
            value,
            ttl_seconds=ttl_seconds,
            stale_seconds=stale_seconds,
            tags=tags,
            use_redis=use_redis,
        )

    def mark_dirty(
        self,
        cache_key: str,
        category: str,
        reason: str,
        *,
        db: Session | None = None,
    ) -> None:
        self._inc("dirty_marks")
        self.store.mark_dirty(cache_key, category, reason, db=db)

    def clear_dirty(
        self,
        cache_key: str,
        *,
        db: Session | None = None,
    ) -> None:
        self.store.clear_dirty(cache_key, db=db)

    def refresh_if_daily_due(
        self,
        cache_key: str,
        category: str,
        loader: Callable[[], T],
        *,
        ttl_seconds: float,
        tz_name: str,
        refresh_hour: int,
        stale_seconds: float = 86400.0,
        tags: tuple[str, ...] = (),
        use_redis: bool = True,
        force: bool = False,
        db: Session | None = None,
    ) -> tuple[bool, str]:
        """检查每日整点窗口，到期则执行单飞回源并落盘 L1+L2+L3。"""

        now = utc_now()
        meta = self.store.get(cache_key, db=db)
        if not force:
            due, reason = is_daily_due(
                meta.fetched_at if meta else None,
                now,
                tz_name=tz_name,
                refresh_hour=refresh_hour,
                max_age_seconds=ttl_seconds,
                backoff_until=meta.backoff_until if meta else None,
            )
            if not due:
                # 若 L1 为空但 L3 有效（刚重启），直接从 L3 预热到 L1，零上游请求。
                if meta is not None and meta.has_payload and app_cache.get(cache_key) is None:
                    remaining = (
                        max(1.0, (meta.expires_at - now).total_seconds())
                        if meta.expires_at
                        else ttl_seconds
                    )
                    self._hydrate_l1_l2(
                        cache_key,
                        meta.payload,
                        ttl_seconds=remaining,
                        stale_seconds=stale_seconds,
                        tags=tags,
                        use_redis=use_redis,
                    )
                return False, reason
        else:
            reason = "manual"

        self.read_snapshot(
            cache_key,
            category,
            loader,
            ttl_seconds=ttl_seconds,
            stale_seconds=stale_seconds,
            tags=tags,
            use_redis=use_redis,
            force=True,
            db=db,
        )
        return True, reason

    def refresh_if_periodic_or_dirty(
        self,
        cache_key: str,
        category: str,
        loader: Callable[[], T],
        *,
        base_interval: float,
        dirty_interval: float,
        stale_seconds: float = 86400.0,
        tags: tuple[str, ...] = (),
        use_redis: bool = True,
        force: bool = False,
        db: Session | None = None,
    ) -> tuple[bool, str]:
        """检查「常规周期 + 脏标记节流」状态机，需要刷新时执行单飞回源。"""

        now = utc_now()
        meta = self.store.get(cache_key, db=db)
        if not force:
            due, reason = should_refresh_periodic_or_dirty(
                meta.fetched_at if meta else None,
                meta.dirty_at if meta else None,
                meta.backoff_until if meta else None,
                now,
                base_interval=base_interval,
                dirty_interval=dirty_interval,
            )
            if not due:
                if meta is not None and meta.has_payload and app_cache.get(cache_key) is None:
                    remaining = (
                        max(1.0, (meta.expires_at - now).total_seconds())
                        if meta.expires_at
                        else base_interval
                    )
                    self._hydrate_l1_l2(
                        cache_key,
                        meta.payload,
                        ttl_seconds=remaining,
                        stale_seconds=stale_seconds,
                        tags=tags,
                        use_redis=use_redis,
                    )
                return False, reason
        else:
            reason = "manual"

        self.read_snapshot(
            cache_key,
            category,
            loader,
            ttl_seconds=base_interval,
            stale_seconds=stale_seconds,
            tags=tags,
            use_redis=use_redis,
            force=True,
            db=db,
        )
        return True, reason

    def status_overview(
        self, *, category: str | None = None, db: Session | None = None
    ) -> dict[str, Any]:
        return {
            "stats": self.stats(),
            "snapshots": self.store.list_snapshots(category=category, db=db),
        }


snapshot_store = SnapshotStore()
refresh_coordinator = RefreshCoordinator(snapshot_store)
