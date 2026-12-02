"""Redis 客户端封装与 Kafka 事件审计存储（基础设施层）。

与 ``app.framework.cache``（进程内 L1 + 可选 Redis L2 的 ``TieredCache``）职责区分：
- 本模块直接管理 Redis 连接池、JSON 键值读写，以及 Kafka Worker 的去重与事件计数；
- 业务模块若需要进程内 L1 缓存、Singleflight、SWR 或标签失效，请使用 ``app.framework.cache.app_cache``。

Redis 是可选基础设施：``REDIS_URL`` 为空、redis 客户端未安装或连接失败时，
所有函数都会安静降级（读取返回 None、写入返回 False），不会阻塞主业务流程。
"""

from __future__ import annotations

import json
import logging
import threading
import time
from collections.abc import Callable
from typing import Any

from app.config import (
    REDIS_CACHE_TTL_SECONDS,
    REDIS_EVENT_DEDUPE_TTL_SECONDS,
    REDIS_SOCKET_TIMEOUT_SECONDS,
    REDIS_URL,
)

logger = logging.getLogger(__name__)

EVENT_COUNTS_KEY = "steamnest:events:counts"
EVENT_LAST_KEY = "steamnest:events:last"
EVENT_RECENT_KEY = "steamnest:events:recent"
EVENT_RECENT_LIMIT = 200

_client: Any = None
_lock = threading.Lock()
_retry_after = 0.0
_RETRY_BACKOFF_SECONDS = 15.0
_MISSING = object()


def configured() -> bool:
    """是否配置了 Redis（不代表当前连接一定可用）。"""

    return bool(REDIS_URL)


def _mark_unavailable(exc: Exception) -> None:
    global _client, _retry_after
    _client = None
    _retry_after = time.monotonic() + _RETRY_BACKOFF_SECONDS
    logger.warning("Redis unavailable, falling back to direct reads: %s", exc)


def _get_client() -> Any:
    global _client
    if not REDIS_URL:
        return None
    if _client is not None:
        return _client
    if time.monotonic() < _retry_after:
        return None

    with _lock:
        if _client is not None:
            return _client
        if time.monotonic() < _retry_after:
            return None
        try:
            import redis  # 延迟导入：未安装或未配置时主流程不受影响。

            client = redis.Redis.from_url(
                REDIS_URL,
                decode_responses=True,
                socket_connect_timeout=REDIS_SOCKET_TIMEOUT_SECONDS,
                socket_timeout=REDIS_SOCKET_TIMEOUT_SECONDS,
                health_check_interval=30,
            )
            client.ping()
            _client = client
        except Exception as exc:  # noqa: BLE001 - 基础设施失败必须降级
            _mark_unavailable(exc)
            return None
    return _client


def _run(operation: Callable[[Any], Any], default: Any = None) -> Any:
    client = _get_client()
    if client is None:
        return default
    try:
        return operation(client)
    except Exception as exc:  # noqa: BLE001
        _mark_unavailable(exc)
        return default


# --- 通用缓存 ---


def ping() -> bool:
    return bool(_run(lambda client: client.ping(), False))


def get_json(key: str) -> Any | None:
    raw = _run(lambda client: client.get(key))
    if raw is None:
        return None
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return None


def set_json(key: str, value: Any, ttl_seconds: float | None = None) -> bool:
    seconds = REDIS_CACHE_TTL_SECONDS if ttl_seconds is None else ttl_seconds
    payload = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return bool(
        _run(
            lambda client: client.set(key, payload, ex=max(int(seconds), 1)),
            False,
        )
    )


def delete(*keys: str) -> int:
    if not keys:
        return 0
    return int(_run(lambda client: client.delete(*keys), 0) or 0)


def get_or_set_json(
    key: str,
    loader: Callable[[], Any],
    ttl_seconds: float | None = None,
) -> Any:
    """命中直接返回；未命中调用 loader 并回填。Redis 不可用时等价于直接调用 loader。"""

    cached = get_json(key)
    if cached is not None:
        return cached
    value = loader()
    # None 通常表示外部接口没有结果/调用失败，不缓存，避免把故障固化下来。
    if value is not None:
        set_json(key, value, ttl_seconds)
    return value


# --- Kafka worker 事件状态 ---


def claim_event(event_id: str) -> bool:
    """按 event_id 去重；Redis 不可用时返回 True，宁可重复处理也不丢事件。"""

    if not event_id:
        return True
    key = f"steamnest:events:seen:{event_id}"
    result = _run(
        lambda client: client.set(
            key,
            "1",
            nx=True,
            ex=max(REDIS_EVENT_DEDUPE_TTL_SECONDS, 1),
        ),
        _MISSING,
    )
    if result is _MISSING:
        return True
    return bool(result)


def record_event(event_type: str, envelope: dict[str, Any]) -> bool:
    """累计事件计数，并保留最近事件供 /admin/events 查询。"""

    payload = json.dumps(envelope, ensure_ascii=False, separators=(",", ":"))

    def operation(client: Any) -> bool:
        pipe = client.pipeline()
        pipe.hincrby(EVENT_COUNTS_KEY, event_type, 1)
        pipe.set(EVENT_LAST_KEY, payload)
        pipe.lpush(EVENT_RECENT_KEY, payload)
        pipe.ltrim(EVENT_RECENT_KEY, 0, EVENT_RECENT_LIMIT - 1)
        pipe.execute()
        return True

    return bool(_run(operation, False))


def event_summary(limit: int = 20) -> dict[str, Any]:
    """读取 worker 写入的事件统计；Redis 不可用时返回空结构。"""

    counts = _run(lambda client: client.hgetall(EVENT_COUNTS_KEY), {}) or {}
    last_raw = _run(lambda client: client.get(EVENT_LAST_KEY))
    recent_raw = (
        _run(lambda client: client.lrange(EVENT_RECENT_KEY, 0, max(limit, 0) - 1), [])
        if limit > 0
        else []
    )

    def _decode(raw: Any) -> Any:
        if isinstance(raw, (bytes, bytearray)):
            raw = raw.decode("utf-8", errors="replace")
        try:
            return json.loads(raw) if raw else None
        except (TypeError, ValueError):
            return None

    return {
        "counts": {str(key): int(value) for key, value in counts.items()},
        "last": _decode(last_raw),
        "recent": [_decode(item) for item in recent_raw if _decode(item) is not None],
    }


def close() -> None:
    """应用退出时关闭连接池。"""

    global _client
    client = _client
    _client = None
    if client is not None:
        try:
            client.close()
        except Exception:  # noqa: BLE001 - 关闭失败不影响退出
            pass
