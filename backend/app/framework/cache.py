"""统一多级缓存引擎（L1 进程内存 + 可选 L2 Redis）。

收敛全项目分散的手写 dict 缓存，统一提供：
- TTL 与负缓存（error_ttl）
- Singleflight 同 key 并发回源合并（防惊群）
- SWR（Stale-While-Revalidate）过期先返旧值 + 后台单飞刷新
- Tag 标签批量失效（管理端改价/改开关立即生效）
"""

from __future__ import annotations

import copy
from dataclasses import dataclass
import logging
import threading
import time
from typing import Any, Callable, Generic, TypeVar

from app.infra import redis_store as redis_cache

logger = logging.getLogger(__name__)

T = TypeVar("T")


@dataclass(frozen=True)
class CacheResult(Generic[T]):
    value: T
    stale: bool = False
    from_cache: bool = False


class _Flight:
    __slots__ = ("event", "value", "error")

    def __init__(self) -> None:
        self.event = threading.Event()
        self.value: Any = None
        self.error: BaseException | None = None


class Singleflight:
    """同 key 并发调用合并：并发请求只执行一次 loader，其余等待共享结果。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._inflight: dict[str, _Flight] = {}

    def do(self, key: str, loader: Callable[[], T]) -> T:
        with self._lock:
            existing = self._inflight.get(key)
            if existing is None:
                flight = _Flight()
                self._inflight[key] = flight
                leader = True
            else:
                flight = existing
                leader = False

        if not leader:
            flight.event.wait()
            if flight.error is not None:
                raise flight.error
            return flight.value

        try:
            value = loader()
            flight.value = value
            return value
        except BaseException as exc:
            flight.error = exc
            raise
        finally:
            with self._lock:
                self._inflight.pop(key, None)
            flight.event.set()


@dataclass
class _Entry:
    value: Any
    expires_at: float
    stale_until: float
    is_error: bool = False
    error: Exception | None = None


class TieredCache:
    """L1 进程内存 + L2 Redis 多级缓存（Redis 不可用时自动退化为纯 L1）。"""

    def __init__(self, namespace: str = "steamnest") -> None:
        self._namespace = namespace.strip(":")
        self._lock = threading.RLock()
        self._entries: dict[str, _Entry] = {}
        self._tags: dict[str, set[str]] = {}
        self._key_tags: dict[str, set[str]] = {}
        self._flight = Singleflight()
        self._swr_inflight: set[str] = set()

    def _redis_key(self, key: str) -> str:
        return f"{self._namespace}:c:{key}"

    def _register_tags(self, key: str, tags: tuple[str, ...]) -> None:
        if not tags:
            return
        old = self._key_tags.get(key)
        if old:
            for tag in old:
                members = self._tags.get(tag)
                if members is not None:
                    members.discard(key)
        tag_set = set(tags)
        self._key_tags[key] = tag_set
        for tag in tag_set:
            self._tags.setdefault(tag, set()).add(key)

    def _put_l1(
        self,
        key: str,
        value: Any,
        *,
        ttl: float,
        swr_ttl: float = 0.0,
        tags: tuple[str, ...] = (),
        is_error: bool = False,
        error: Exception | None = None,
    ) -> None:
        now = time.monotonic()
        expires_at = now + max(ttl, 0.0)
        stale_until = expires_at + max(swr_ttl, 0.0)
        with self._lock:
            self._entries[key] = _Entry(
                value=value,
                expires_at=expires_at,
                stale_until=stale_until,
                is_error=is_error,
                error=error,
            )
            self._register_tags(key, tags)

    def get(self, key: str, *, clone: bool = False) -> Any | None:
        now = time.monotonic()
        with self._lock:
            entry = self._entries.get(key)
            if entry is not None and not entry.is_error and now < entry.expires_at:
                return copy.deepcopy(entry.value) if clone else entry.value
        return None

    def get_with_status(
        self, key: str, *, clone: bool = False, allow_stale: bool = False
    ) -> tuple[Any, bool] | None:
        """读取 L1 缓存并返回 ``(value, is_stale)``；``allow_stale=True`` 允许命中过期但未清理的旧快照。"""

        now = time.monotonic()
        with self._lock:
            entry = self._entries.get(key)
            if entry is None or entry.is_error:
                return None
            if now < entry.expires_at:
                val = copy.deepcopy(entry.value) if clone else entry.value
                return val, False
            if allow_stale and (entry.stale_until <= entry.expires_at or now < entry.stale_until):
                val = copy.deepcopy(entry.value) if clone else entry.value
                return val, True
        return None

    def try_acquire_cooldown(self, key: str, cooldown_seconds: float) -> bool:
        """原子检查并写入冷却窗口；处于冷却期内返回 False，允许执行返回 True。"""

        if cooldown_seconds <= 0:
            return True
        now = time.monotonic()
        with self._lock:
            entry = self._entries.get(key)
            if entry is not None and now < entry.expires_at:
                return False
            self._entries[key] = _Entry(
                value=True,
                expires_at=now + cooldown_seconds,
                stale_until=now + cooldown_seconds,
            )
            return True

    def set(
        self,
        key: str,
        value: Any,
        *,
        ttl: float,
        swr_ttl: float = 0.0,
        tags: tuple[str, ...] = (),
        use_redis: bool = False,
    ) -> None:
        self._put_l1(key, value, ttl=ttl, swr_ttl=swr_ttl, tags=tags)
        if use_redis and redis_cache.configured():
            redis_cache.set_json(self._redis_key(key), value, ttl_seconds=ttl)

    def get_or_load(
        self,
        key: str,
        loader: Callable[[], T],
        *,
        ttl: float,
        swr_ttl: float = 0.0,
        l1_ttl: float | None = None,
        error_ttl: float = 0.0,
        tags: tuple[str, ...] = (),
        use_redis: bool = False,
        force: bool = False,
        clone: bool = False,
        bg_loader: Callable[[], T] | None = None,
        ttl_fn: Callable[[T], float] | None = None,
    ) -> CacheResult[T]:
        """读取缓存；支持 Singleflight、SWR 后台刷新、动态 TTL 与可选 Redis L2。"""

        effective_l1_ttl = ttl if l1_ttl is None else min(l1_ttl, ttl)
        now = time.monotonic()
        stale_candidate: _Entry | None = None

        if not force:
            with self._lock:
                entry = self._entries.get(key)
            if entry is not None:
                if now < entry.expires_at:
                    if entry.is_error and entry.error is not None:
                        raise entry.error
                    val = copy.deepcopy(entry.value) if clone else entry.value
                    return CacheResult(value=val, stale=False, from_cache=True)
                if not entry.is_error and swr_ttl > 0 and now < entry.stale_until:
                    stale_candidate = entry

            if stale_candidate is not None:
                self._trigger_swr(
                    key,
                    bg_loader or loader,
                    ttl=ttl,
                    l1_ttl=effective_l1_ttl,
                    swr_ttl=swr_ttl,
                    tags=tags,
                    use_redis=use_redis,
                    ttl_fn=ttl_fn,
                )
                val = (
                    copy.deepcopy(stale_candidate.value)
                    if clone
                    else stale_candidate.value
                )
                return CacheResult(value=val, stale=True, from_cache=True)

            if use_redis and redis_cache.configured():
                cached_remote = redis_cache.get_json(self._redis_key(key))
                if cached_remote is not None:
                    resolved_ttl = (
                        max(float(ttl_fn(cached_remote)), 1.0)
                        if ttl_fn is not None
                        else ttl
                    )
                    resolved_l1_ttl = (
                        resolved_ttl
                        if l1_ttl is None
                        else min(l1_ttl, resolved_ttl)
                    )
                    self._put_l1(
                        key,
                        cached_remote,
                        ttl=resolved_l1_ttl,
                        swr_ttl=swr_ttl,
                        tags=tags,
                    )
                    val = copy.deepcopy(cached_remote) if clone else cached_remote
                    return CacheResult(value=val, stale=False, from_cache=True)

        def _load_once() -> T:
            try:
                loaded = loader()
            except Exception as exc:
                # 同步回源失败时：优先回退到最后一次成功快照（若有 SWR），其次负缓存。
                with self._lock:
                    prev = self._entries.get(key)
                if prev is not None and not prev.is_error and swr_ttl > 0:
                    # 短暂延长旧快照，避免上游故障期间每个请求打爆上游。
                    self._put_l1(
                        key,
                        prev.value,
                        ttl=min(30.0, effective_l1_ttl),
                        swr_ttl=swr_ttl,
                        tags=tags,
                    )
                    return prev.value
                if error_ttl > 0:
                    self._put_l1(
                        key,
                        None,
                        ttl=error_ttl,
                        tags=tags,
                        is_error=True,
                        error=exc,
                    )
                raise

            resolved_ttl = max(float(ttl_fn(loaded)), 1.0) if ttl_fn is not None else ttl
            resolved_l1_ttl = (
                resolved_ttl if l1_ttl is None else min(l1_ttl, resolved_ttl)
            )
            self._put_l1(
                key,
                loaded,
                ttl=resolved_l1_ttl,
                swr_ttl=swr_ttl,
                tags=tags,
            )
            if use_redis and redis_cache.configured():
                redis_cache.set_json(
                    self._redis_key(key), loaded, ttl_seconds=resolved_ttl
                )
            return loaded

        value = self._flight.do(key, _load_once)
        out = copy.deepcopy(value) if clone else value
        return CacheResult(value=out, stale=False, from_cache=False)

    def _trigger_swr(
        self,
        key: str,
        loader: Callable[[], Any],
        *,
        ttl: float,
        l1_ttl: float,
        swr_ttl: float,
        tags: tuple[str, ...],
        use_redis: bool,
        ttl_fn: Callable[[Any], float] | None = None,
    ) -> None:
        with self._lock:
            if key in self._swr_inflight:
                return
            self._swr_inflight.add(key)

        def _run() -> None:
            try:
                loaded = loader()
                resolved_ttl = (
                    max(float(ttl_fn(loaded)), 1.0) if ttl_fn is not None else ttl
                )
                resolved_l1_ttl = min(l1_ttl, resolved_ttl)
                self._put_l1(
                    key,
                    loaded,
                    ttl=resolved_l1_ttl,
                    swr_ttl=swr_ttl,
                    tags=tags,
                )
                if use_redis and redis_cache.configured():
                    redis_cache.set_json(
                        self._redis_key(key), loaded, ttl_seconds=resolved_ttl
                    )
            except Exception as exc:  # noqa: BLE001 - 后台 SWR 失败保留旧快照
                logger.warning("Background SWR refresh failed for %s: %s", key, exc)
                with self._lock:
                    prev = self._entries.get(key)
                    if prev is not None and not prev.is_error:
                        # 推迟下次后台重试 30s，避免高频抖动。
                        prev.expires_at = time.monotonic() + min(30.0, l1_ttl)
            finally:
                with self._lock:
                    self._swr_inflight.discard(key)

        threading.Thread(
            target=_run, name=f"cache-swr-{key[:24]}", daemon=True
        ).start()

    def invalidate(self, *keys: str, tags: tuple[str, ...] = ()) -> int:
        to_remove: set[str] = set(keys)
        with self._lock:
            for tag in tags:
                members = self._tags.pop(tag, None)
                if members:
                    to_remove.update(members)
            for key in to_remove:
                self._entries.pop(key, None)
                old_tags = self._key_tags.pop(key, None)
                if old_tags:
                    for tag in old_tags:
                        members = self._tags.get(tag)
                        if members is not None:
                            members.discard(key)
        if to_remove and redis_cache.configured():
            redis_cache.delete(*(self._redis_key(key) for key in to_remove))
        return len(to_remove)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._tags.clear()
            self._key_tags.clear()


# 全局默认多级缓存实例；业务模块按命名空间前缀使用。
app_cache = TieredCache(namespace="steamnest")
