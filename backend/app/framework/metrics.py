"""轻量级接口与上游 Steam 耗时观测（P50 / P95 / P99 与上游耗时占比）。

特性：
- 零外部依赖，固定长度滑动窗口（`deque(maxlen=512)`）防止内存增长
- 自动按 FastAPI 路由模板分组（如 `POST /steam/awards/orders/{order_id}/pay`），避免基数爆炸
- 通过 `ContextVar` 关联单次请求内的上游 `HttpGateway` 调用次数与累计耗时，输出 `Server-Timing` 与 `X-Process-Time-Ms` 响应头
- 不记录任何 URL query、Cookie、Token 或业务敏感字段
"""

from __future__ import annotations

from collections import deque
from contextvars import ContextVar
from dataclasses import dataclass, field
import math
import threading
import time
from typing import Any
from urllib.parse import urlparse

from starlette.types import ASGIApp, Message, Receive, Scope, Send

_WINDOW_SIZE = 512
_MAX_BUCKETS = 200


@dataclass
class _RequestUpstreamTrace:
    """挂在当前请求 ContextVar 下的上游 Steam 调用统计（线程安全，兼容线程池并发）。"""

    lock: threading.Lock = field(default_factory=threading.Lock)
    calls: int = 0
    total_ms: float = 0.0

    def add(self, duration_ms: float) -> None:
        with self.lock:
            self.calls += 1
            self.total_ms += duration_ms

    def snapshot(self) -> tuple[int, float]:
        with self.lock:
            return self.calls, self.total_ms


_current_trace: ContextVar[_RequestUpstreamTrace | None] = ContextVar(
    "steamnest_request_upstream_trace", default=None
)


def _percentile(sorted_values: list[float], p: float) -> float:
    if not sorted_values:
        return 0.0
    if len(sorted_values) == 1:
        return round(sorted_values[0], 2)
    rank = (len(sorted_values) - 1) * p
    low = math.floor(rank)
    high = math.ceil(rank)
    if low == high:
        return round(sorted_values[low], 2)
    weight = rank - low
    return round(sorted_values[low] * (1.0 - weight) + sorted_values[high] * weight, 2)


class _LatencyBucket:
    __slots__ = (
        "count",
        "errors",
        "durations",
        "upstream_calls",
        "upstream_ms",
        "total_ms",
    )

    def __init__(self) -> None:
        self.count: int = 0
        self.errors: int = 0
        self.durations: deque[float] = deque(maxlen=_WINDOW_SIZE)
        self.upstream_calls: int = 0
        self.upstream_ms: float = 0.0
        self.total_ms: float = 0.0

    def record(
        self,
        duration_ms: float,
        *,
        is_error: bool,
        upstream_calls: int = 0,
        upstream_ms: float = 0.0,
    ) -> None:
        self.count += 1
        if is_error:
            self.errors += 1
        self.durations.append(duration_ms)
        self.total_ms += duration_ms
        self.upstream_calls += upstream_calls
        self.upstream_ms += upstream_ms

    def summary(self, *, include_upstream: bool = False) -> dict[str, Any]:
        values = sorted(self.durations)
        avg = round(self.total_ms / self.count, 2) if self.count else 0.0
        data: dict[str, Any] = {
            "count": self.count,
            "errors": self.errors,
            "avg_ms": avg,
            "p50_ms": _percentile(values, 0.50),
            "p95_ms": _percentile(values, 0.95),
            "p99_ms": _percentile(values, 0.99),
            "max_ms": round(values[-1], 2) if values else 0.0,
        }
        if include_upstream:
            avg_calls = round(self.upstream_calls / self.count, 2) if self.count else 0.0
            # 并行 fan-out 时上游累计耗时可能大于墙钟时间，占比按 [0, 1] 归一化供参考。
            ratio = (
                round(min(self.upstream_ms / self.total_ms, 1.0), 4)
                if self.total_ms > 0
                else 0.0
            )
            data["upstream_calls_avg"] = avg_calls
            data["upstream_ms_avg"] = (
                round(self.upstream_ms / self.count, 2) if self.count else 0.0
            )
            data["upstream_ratio"] = ratio
        return data


class MetricsRegistry:
    """线程安全的接口与上游 Steam 延迟注册表。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._routes: dict[str, _LatencyBucket] = {}
        self._upstream: dict[str, _LatencyBucket] = {}
        self._payment_counters: dict[str, int] = {}
        self._started_at = time.time()

    def _bucket(self, store: dict[str, _LatencyBucket], key: str) -> _LatencyBucket:
        bucket = store.get(key)
        if bucket is None:
            if len(store) >= _MAX_BUCKETS:
                key = "_other"
                bucket = store.get(key)
            if bucket is None:
                bucket = _LatencyBucket()
                store[key] = bucket
        return bucket

    def record_route(
        self,
        route_key: str,
        duration_ms: float,
        *,
        status_code: int,
        upstream_calls: int = 0,
        upstream_ms: float = 0.0,
    ) -> None:
        with self._lock:
            self._bucket(self._routes, route_key).record(
                duration_ms,
                is_error=status_code >= 500,
                upstream_calls=upstream_calls,
                upstream_ms=upstream_ms,
            )

    def record_upstream(
        self,
        url: str,
        duration_ms: float,
        *,
        status_code: int | None = None,
        error: bool = False,
    ) -> None:
        trace = _current_trace.get()
        if trace is not None:
            trace.add(duration_ms)

        parsed = urlparse(url)
        host = parsed.hostname or "unknown"
        # 剥离路径中可能出现的 17 位 SteamID 与查询参数，防止指标基数膨胀和信息泄露。
        parts = [
            "{id}" if (len(seg) == 17 and seg.isdigit()) else seg
            for seg in (parsed.path or "/").split("/")
            if seg
        ]
        endpoint = f"{host}/{'/'.join(parts[:4])}"
        is_error = error or (status_code is not None and status_code >= 500)
        with self._lock:
            self._bucket(self._upstream, endpoint).record(
                duration_ms, is_error=is_error
            )

    def record_payment_event(self, event_name: str, count: int = 1) -> None:
        key = (event_name or "").strip()
        if not key or count <= 0:
            return
        with self._lock:
            self._payment_counters[key] = self._payment_counters.get(key, 0) + count

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            routes = {
                key: bucket.summary(include_upstream=True)
                for key, bucket in sorted(
                    self._routes.items(), key=lambda kv: kv[1].count, reverse=True
                )
            }
            upstream = {
                key: bucket.summary(include_upstream=False)
                for key, bucket in sorted(
                    self._upstream.items(), key=lambda kv: kv[1].count, reverse=True
                )
            }
            payments = dict(sorted(self._payment_counters.items()))
        return {
            "uptime_seconds": round(max(0.0, time.time() - self._started_at), 1),
            "window_size": _WINDOW_SIZE,
            "routes": routes,
            "upstream": upstream,
            "payments": payments,
        }

    def reset(self) -> None:
        with self._lock:
            self._routes.clear()
            self._upstream.clear()
            self._payment_counters.clear()
            self._started_at = time.time()


metrics_registry = MetricsRegistry()


class MetricsMiddleware:
    """纯 ASGI 性能埋点中间件：记录路由 P50/P95/P99 与上游 Steam 占比，注入 Server-Timing。"""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path") or "/"
        # 静态资源不计入 API 延迟桶，避免稀释核心接口统计。
        if path.startswith("/avatars/") or path.startswith("/assets/"):
            await self.app(scope, receive, send)
            return

        method = scope.get("method", "GET").upper()
        trace = _RequestUpstreamTrace()
        token = _current_trace.set(trace)
        start = time.perf_counter()
        status_code = 500

        async def _send_wrapper(message: Message) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = int(message.get("status", 200))
                duration_ms = (time.perf_counter() - start) * 1000.0
                calls, up_ms = trace.snapshot()
                headers = list(message.get("headers") or [])
                headers.append(
                    (b"x-process-time-ms", f"{duration_ms:.2f}".encode("ascii"))
                )
                timing = f"app;dur={duration_ms:.2f}"
                if calls > 0:
                    timing += f', steam;dur={up_ms:.2f};desc="{calls} calls"'
                headers.append((b"server-timing", timing.encode("ascii")))
                message = {**message, "headers": headers}
            await send(message)

        try:
            await self.app(scope, receive, _send_wrapper)
        finally:
            duration_ms = (time.perf_counter() - start) * 1000.0
            calls, up_ms = trace.snapshot()
            _current_trace.reset(token)

            route = scope.get("route")
            route_path = getattr(route, "path", None) or path
            route_key = f"{method} {route_path}"
            metrics_registry.record_route(
                route_key,
                duration_ms,
                status_code=status_code,
                upstream_calls=calls,
                upstream_ms=up_ms,
            )
