"""长连接池 HTTP 传输网关（零外部依赖，支持按域名分流 HTTP/HTTPS 代理）。

解决全链路 `urllib.request.build_opener()` 每次新建 TCP+TLS 握手的问题：
- 按 `(scheme, host, port, proxy)` 维护线程安全 Keep-Alive 连接池（`LifoQueue`）
- 遇到远端关闭的陈旧连接自动重建并透明重试一次（仅对复用连接上的未发出/幂等阶段）
- 原生支持 gzip 解压、`CookieJar` 域隔离重定向跟随（兼容 Steam `jwt/refresh`）
"""

from __future__ import annotations

import base64
from dataclasses import dataclass
from email.message import Message
import gzip
import http.client
from http.cookiejar import CookieJar
import logging
from queue import Empty, LifoQueue
import ssl
import threading
import time
from typing import Any
from urllib.parse import unquote, urlencode, urljoin, urlparse
from urllib.request import Request

from app.core import config
from app.framework.metrics import metrics_registry

logger = logging.getLogger(__name__)

_MAX_REDIRECTS = 10
_DEFAULT_POOL_SIZE = 16
_IDLE_CONN_TTL_SECONDS = 45.0
# 只有严格安全的只读方法才默认允许在复用陈旧 Keep-Alive 连接时透明重发一次；
# POST / PATCH / PUT / DELETE 等非安全或非幂等请求默认严禁底层透明重试，
# 防止「上游已扣款但读响应前断连」被放大成重复提交。
_DEFAULT_IDEMPOTENT_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


@dataclass(frozen=True)
class HttpResponse:
    status: int
    body: bytes
    url: str
    headers: dict[str, str]


class HttpTransportError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        status_code: int = 502,
        upstream_status: int | None = None,
        response_body: bytes | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.upstream_status = upstream_status
        self.response_body = response_body


class _CookieAdapterRequest:
    """把目标 URL + headers 适配给 `http.cookiejar.CookieJar` 使用。"""

    def __init__(self, url: str, headers: dict[str, str]) -> None:
        self._url = url
        self._parsed = urlparse(url)
        self._headers = dict(headers)
        self._unredirected: dict[str, str] = {}
        self.origin_req_host = self._parsed.hostname or ""
        self.unverifiable = False

    # `http.cookiejar.CookieJar.return_ok_secure()` 直接读取 `request.type`
    # （而不是调用 `get_type()`），缺少该属性会抛 AttributeError。
    @property
    def type(self) -> str:
        return self._parsed.scheme

    def get_full_url(self) -> str:
        return self._url

    def get_type(self) -> str:
        return self._parsed.scheme

    def get_host(self) -> str:
        return self._parsed.netloc

    def has_header(self, name: str) -> bool:
        lower = name.lower()
        return any(k.lower() == lower for k in self._headers) or any(
            k.lower() == lower for k in self._unredirected
        )

    def get_header(self, name: str, default: str | None = None) -> str | None:
        lower = name.lower()
        for src in (self._headers, self._unredirected):
            for k, v in src.items():
                if k.lower() == lower:
                    return v
        return default

    def add_unredirected_header(self, key: str, val: str) -> None:
        self._unredirected[key] = val

    def header_items(self) -> list[tuple[str, str]]:
        merged = dict(self._headers)
        merged.update(self._unredirected)
        return list(merged.items())


class _CookieAdapterResponse:
    def __init__(self, msg: Message) -> None:
        self._msg = msg

    def info(self) -> Message:
        return self._msg


@dataclass(frozen=True)
class _ProxyConfig:
    host: str
    port: int
    auth_header: str | None = None


def _parse_proxy_url(proxy_url: str | None) -> _ProxyConfig | None:
    raw = (proxy_url or "").strip()
    if not raw:
        return None
    if "://" not in raw:
        raw = f"http://{raw}"
    parsed = urlparse(raw)
    if parsed.scheme.lower() != "http" or not parsed.hostname:
        raise ValueError("STEAM_HTTP_PROXY must be an http://host:port URL")
    port = parsed.port or 80
    auth_header: str | None = None
    if parsed.username is not None:
        user = unquote(parsed.username)
        password = unquote(parsed.password or "")
        token = base64.b64encode(f"{user}:{password}".encode("utf-8")).decode("ascii")
        auth_header = f"Basic {token}"
    return _ProxyConfig(host=parsed.hostname, port=port, auth_header=auth_header)


def _host_matches_proxy(hostname: str, proxy_hosts: tuple[str, ...]) -> bool:
    host = hostname.strip().lower().rstrip(".")
    if not host:
        return False
    for pattern in proxy_hosts:
        rule = pattern.strip().lower().lstrip(".").rstrip(".")
        if not rule:
            continue
        if rule == "*" or host == rule or host.endswith(f".{rule}"):
            return True
    return False


class _HostPool:
    """单个 `(scheme, host, port, proxy)` 的 Keep-Alive 连接池。"""

    def __init__(
        self,
        scheme: str,
        host: str,
        port: int,
        ssl_context: ssl.SSLContext,
        max_size: int = _DEFAULT_POOL_SIZE,
        proxy: _ProxyConfig | None = None,
    ) -> None:
        self.scheme = scheme
        self.host = host
        self.port = port
        self._ssl_context = ssl_context
        self._proxy = proxy
        self._queue: LifoQueue[tuple[http.client.HTTPConnection, float]] = LifoQueue(
            maxsize=max_size
        )

    def _create(self, timeout: float) -> http.client.HTTPConnection:
        if self.scheme == "https":
            if self._proxy is not None:
                conn = http.client.HTTPSConnection(
                    self._proxy.host,
                    self._proxy.port,
                    timeout=timeout,
                    context=self._ssl_context,
                )
                tunnel_headers = (
                    {"Proxy-Authorization": self._proxy.auth_header}
                    if self._proxy.auth_header
                    else None
                )
                conn.set_tunnel(self.host, self.port, headers=tunnel_headers)
                return conn
            return http.client.HTTPSConnection(
                self.host, self.port, timeout=timeout, context=self._ssl_context
            )
        if self._proxy is not None:
            return http.client.HTTPConnection(
                self._proxy.host, self._proxy.port, timeout=timeout
            )
        return http.client.HTTPConnection(self.host, self.port, timeout=timeout)

    def acquire(
        self, timeout: float, *, allow_reuse: bool = True
    ) -> tuple[http.client.HTTPConnection, bool]:
        if not allow_reuse:
            return self._create(timeout), False
        now = time.monotonic()
        while True:
            try:
                conn, last_used = self._queue.get_nowait()
            except Empty:
                return self._create(timeout), False
            if now - last_used > _IDLE_CONN_TTL_SECONDS or conn.sock is None:
                try:
                    conn.close()
                except Exception:  # noqa: BLE001
                    pass
                continue
            conn.timeout = timeout
            if conn.sock is not None:
                conn.sock.settimeout(timeout)
            return conn, True

    def release(self, conn: http.client.HTTPConnection) -> None:
        try:
            self._queue.put_nowait((conn, time.monotonic()))
        except Exception:  # noqa: BLE001 - 池满则关闭多余连接
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass

    def close_all(self) -> None:
        while True:
            try:
                conn, _ = self._queue.get_nowait()
            except Empty:
                break
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass


class HttpGateway:
    """线程安全的长连接池 HTTP 客户端，支持重定向、CookieJar 域隔离与按域名分流代理。"""

    def __init__(
        self,
        *,
        pool_size: int = _DEFAULT_POOL_SIZE,
        proxy_url: str | None = None,
        proxy_hosts: tuple[str, ...] | list[str] = (),
    ) -> None:
        self._pool_size = pool_size
        self._ssl_context = ssl.create_default_context()
        self._proxy = _parse_proxy_url(proxy_url)
        self._proxy_hosts = tuple(
            item.strip().lower().lstrip(".") for item in proxy_hosts if item and item.strip()
        )
        self._pools_lock = threading.Lock()
        self._pools: dict[tuple[str, str, int, str, int], _HostPool] = {}

    def _proxy_for_host(self, hostname: str) -> _ProxyConfig | None:
        if self._proxy is None or not self._proxy_hosts:
            return None
        if _host_matches_proxy(hostname, self._proxy_hosts):
            return self._proxy
        return None

    def _pool_for(
        self,
        scheme: str,
        host: str,
        port: int,
        proxy: _ProxyConfig | None,
    ) -> _HostPool:
        key = (
            scheme,
            host,
            port,
            proxy.host if proxy is not None else "",
            proxy.port if proxy is not None else 0,
        )
        pool = self._pools.get(key)
        if pool is not None:
            return pool
        with self._pools_lock:
            pool = self._pools.get(key)
            if pool is None:
                pool = _HostPool(
                    scheme,
                    host,
                    port,
                    self._ssl_context,
                    max_size=self._pool_size,
                    proxy=proxy,
                )
                self._pools[key] = pool
            return pool

    def _send_once(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        body: bytes | None,
        timeout: float,
        *,
        idempotent: bool | None = None,
    ) -> tuple[int, Message, bytes]:
        parsed = urlparse(url)
        scheme = parsed.scheme.lower()
        if scheme not in ("http", "https") or not parsed.hostname:
            raise HttpTransportError(f"Unsupported URL: {url}", status_code=502)
        port = parsed.port or (443 if scheme == "https" else 80)
        proxy = self._proxy_for_host(parsed.hostname)

        req_headers = dict(headers)
        if not any(k.lower() == "connection" for k in req_headers):
            req_headers["Connection"] = "keep-alive"
        if not any(k.lower() == "accept-encoding" for k in req_headers):
            req_headers["Accept-Encoding"] = "gzip"

        if scheme == "http" and proxy is not None:
            target = url
            if proxy.auth_header and not any(
                k.lower() == "proxy-authorization" for k in req_headers
            ):
                req_headers["Proxy-Authorization"] = proxy.auth_header
        else:
            target = parsed.path or "/"
            if parsed.query:
                target = f"{target}?{parsed.query}"

        pool = self._pool_for(scheme, parsed.hostname, port, proxy)
        allow_retry = (
            bool(idempotent)
            if idempotent is not None
            else (method.upper() in _DEFAULT_IDEMPOTENT_METHODS)
        )
        max_attempts = 2 if allow_retry else 1

        for attempt in range(max_attempts):
            # 非幂等请求（allow_retry=False，如所有 POST）直接新建干净连接，
            # 既杜绝复用陈旧 Keep-Alive 连接导致的 RemoteDisconnected，又杜绝底层透明重发。
            conn, reused = (
                pool.acquire(timeout)
                if allow_retry
                else pool.acquire(timeout, allow_reuse=False)
            )
            try:
                conn.request(method, target, body=body, headers=req_headers)
                resp = conn.getresponse()
                raw = resp.read()
                status_code = resp.status
                msg = resp.msg
                will_close = resp.will_close
                if will_close:
                    conn.close()
                else:
                    pool.release(conn)
                return status_code, msg, raw
            except (http.client.RemoteDisconnected, http.client.BadStatusLine, ConnectionResetError, BrokenPipeError) as exc:
                try:
                    conn.close()
                except Exception:  # noqa: BLE001
                    pass
                # 仅当请求允许幂等重试且复用了陈旧 Keep-Alive 连接时才透明重连一次。
                if allow_retry and reused and attempt == 0:
                    continue
                raise HttpTransportError(f"Unable to reach upstream: {exc}", status_code=502) from exc
            except TimeoutError as exc:
                try:
                    conn.close()
                except Exception:  # noqa: BLE001
                    pass
                raise HttpTransportError("Upstream request timed out", status_code=504) from exc
            except (OSError, http.client.HTTPException) as exc:
                try:
                    conn.close()
                except Exception:  # noqa: BLE001
                    pass
                raise HttpTransportError(f"Unable to reach upstream: {exc}", status_code=502) from exc

        raise HttpTransportError("Upstream request failed", status_code=502)

    def request(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        data: bytes | None = None,
        timeout: float = 10.0,
        cookie_jar: CookieJar | None = None,
        follow_redirects: bool = True,
        idempotent: bool | None = None,
    ) -> HttpResponse:
        current_url = build_url(url, params)
        current_method = method.upper()
        current_body = data
        base_headers = dict(headers or {})
        started = time.perf_counter()
        final_status: int | None = None
        had_error = False

        try:
            for _ in range(_MAX_REDIRECTS + 1):
                req_headers = dict(base_headers)
                adapter: _CookieAdapterRequest | None = None
                if cookie_jar is not None:
                    # 若使用 CookieJar，移除裸 Cookie 头交由域隔离 Jar 计算。
                    req_headers = {
                        k: v for k, v in req_headers.items() if k.lower() != "cookie"
                    }
                    adapter = _CookieAdapterRequest(current_url, req_headers)
                    cookie_jar.add_cookie_header(adapter)
                    req_headers = dict(adapter.header_items())

                status_code, msg, raw = self._send_once(
                    current_method,
                    current_url,
                    req_headers,
                    current_body,
                    timeout,
                    idempotent=idempotent,
                )
                final_status = status_code
                if cookie_jar is not None and adapter is not None:
                    cookie_jar.extract_cookies(_CookieAdapterResponse(msg), adapter)

                if follow_redirects and status_code in (301, 302, 303, 307, 308):
                    location = msg.get("Location")
                    if location:
                        next_url = urljoin(current_url, location)
                        if status_code in (301, 302, 303) and current_method not in ("GET", "HEAD"):
                            current_method = "GET"
                            current_body = None
                        # 跨主机重定向时剥离敏感 Authorization / Host 头。
                        if urlparse(next_url).hostname != urlparse(current_url).hostname:
                            base_headers = {
                                k: v
                                for k, v in base_headers.items()
                                if k.lower() not in ("host", "authorization")
                            }
                        current_url = next_url
                        continue

                if (msg.get("Content-Encoding") or "").lower() == "gzip" and raw:
                    try:
                        raw = gzip.decompress(raw)
                    except OSError:
                        pass

                flat_headers = {k.lower(): v for k, v in msg.items()}
                if status_code >= 400:
                    had_error = status_code >= 500
                    raise HttpTransportError(
                        f"Steam returned HTTP {status_code}",
                        status_code=502,
                        upstream_status=status_code,
                        response_body=raw,
                    )
                return HttpResponse(
                    status=status_code,
                    body=raw,
                    url=current_url,
                    headers=flat_headers,
                )

            had_error = True
            raise HttpTransportError(
                "Steam returned HTTP 302", status_code=502, upstream_status=302
            )
        except HttpTransportError:
            had_error = True
            raise
        finally:
            metrics_registry.record_upstream(
                url,
                (time.perf_counter() - started) * 1000.0,
                status_code=final_status,
                error=had_error,
            )

    def execute_urllib_request(
        self,
        request: Request,
        *,
        timeout: float = 10.0,
        cookie_jar: CookieJar | None = None,
        idempotent: bool | None = None,
    ) -> tuple[bytes, str]:
        """兼容已有 `urllib.request.Request` 调用方，直接复用本长连接池。"""

        method = request.get_method()
        headers = dict(request.header_items())
        data = request.data
        body = data if isinstance(data, (bytes, bytearray)) else None
        resp = self.request(
            method,
            request.full_url,
            headers=headers,
            data=bytes(body) if body is not None else None,
            timeout=timeout,
            cookie_jar=cookie_jar,
            idempotent=idempotent,
        )
        return resp.body, resp.url

    def close(self) -> None:
        with self._pools_lock:
            pools = list(self._pools.values())
            self._pools.clear()
        for pool in pools:
            pool.close_all()


def build_url(url: str, params: dict[str, Any] | None = None) -> str:
    if not params:
        return url
    query = urlencode({k: v for k, v in params.items() if v is not None})
    return f"{url}?{query}" if query else url


# 全局共享 Steam 长连接池网关；进程退出时由 main.lifespan 统一关闭。
http_gateway = HttpGateway(
    proxy_url=config.STEAM_HTTP_PROXY,
    proxy_hosts=config.STEAM_PROXY_HOSTS,
)
