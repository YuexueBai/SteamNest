"""Steam 集成底层传输：HTTP 请求、异常、Cookie 与 HTML 文本工具。

Steam 官方只提供好友列表/玩家资料的 Web API；余额读取、自动购买与赠送游戏
需要复用服务账号已登录 Steam 商店的会话。本模块是 `steam` 子包最底层，
不导入其它同级模块，供 store / social / billing / checkout 复用。
"""

import json
import re
from datetime import datetime, timezone
from html import unescape
from http.cookiejar import CookieJar
from urllib.parse import unquote
from urllib.request import Request

from app.core.config import STEAM_API_KEY, STEAM_HTTP_TIMEOUT_SECONDS
from app.framework.contracts import AppError
from app.framework.http_client import HttpTransportError, build_url as _build_url, http_gateway


# Steam 商店/社区页面会校验 UA，使用常见浏览器标识避免被当作爬虫拦截。
_BROWSER_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

class SteamServiceError(AppError):
    """可以直接转换为 HTTP 错误的 Steam 服务异常。"""

    def __init__(
        self,
        detail: str,
        status_code: int = 502,
        upstream_status: int | None = None,
        code: str | None = None,
        params: dict[str, object] | None = None,
        response_body: bytes | None = None,
    ) -> None:
        super().__init__(
            detail,
            status_code=status_code,
            upstream_status=upstream_status,
            code=code,
            params=params,
        )
        self.response_body = response_body


def steam_api_configured() -> bool:
    return bool(STEAM_API_KEY)


def _extract_cookie_jar(opener: object) -> CookieJar | None:
    handlers = getattr(opener, "handlers", None)
    if not handlers:
        return None
    for handler in handlers:
        jar = getattr(handler, "cookiejar", None)
        if isinstance(jar, CookieJar):
            return jar
    return None


def _request(
    request: Request,
    timeout: float | None = None,
    opener=None,
    *,
    cookie_jar: CookieJar | None = None,
    idempotent: bool | None = None,
) -> tuple[bytes, str]:
    """执行请求（底层复用 Keep-Alive 长连接池），统一转换为 SteamServiceError。"""

    jar = cookie_jar if cookie_jar is not None else _extract_cookie_jar(opener)
    try:
        return http_gateway.execute_urllib_request(
            request,
            timeout=timeout or STEAM_HTTP_TIMEOUT_SECONDS,
            cookie_jar=jar,
            idempotent=idempotent,
        )
    except HttpTransportError as exc:
        if exc.upstream_status is not None:
            raise SteamServiceError(
                f"Steam returned HTTP {exc.upstream_status}",
                status_code=502,
                upstream_status=exc.upstream_status,
                response_body=exc.response_body,
            ) from exc
        if exc.status_code == 504:
            raise SteamServiceError("Steam request timed out", status_code=504) from exc
        raise SteamServiceError(
            f"Unable to reach Steam: {exc.message}", status_code=502
        ) from exc


def _get_json(
    url: str,
    params: dict[str, object] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float | None = None,
    *,
    cookie_jar: CookieJar | None = None,
) -> object:
    request_headers = {"Accept": "application/json", "User-Agent": _BROWSER_USER_AGENT}
    if headers:
        request_headers.update(headers)
    request = Request(
        _build_url(url, params),
        headers=request_headers,
        method="GET",
    )
    body, _ = _request(request, timeout=timeout, cookie_jar=cookie_jar)
    try:
        return json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SteamServiceError("Steam returned an invalid JSON response", status_code=502) from exc


def _parse_unix_timestamp(value: object) -> datetime | None:
    try:
        timestamp = int(value)
        # Steam 用 0 表示未知/未提供；不能当作 1970 年，否则会被误判为老好友。
        if timestamp <= 0:
            return None
        return datetime.fromtimestamp(timestamp, tz=timezone.utc)
    except (TypeError, ValueError, OSError, OverflowError):
        return None

def _json_cookie_pairs(payload: object) -> dict[str, str]:
    pairs: dict[str, str] = {}
    if isinstance(payload, dict):
        # 包装键：{"cookies": [...]} 与账号配置的 {"cookie": [...], "api-key": ""}。
        # 两种写法都指向同一份浏览器导出的 Cookie 数组。
        cookies = payload.get("cookies", payload.get("cookie"))
        if isinstance(cookies, (dict, list)):
            return _json_cookie_pairs(cookies)
        if "name" in payload and "value" in payload:
            name = str(payload["name"]).strip()
            if name:
                pairs[name] = str(payload["value"])
            return pairs

        for name, value in payload.items():
            if isinstance(value, str) and str(name).strip():
                pairs[str(name).strip()] = value
    elif isinstance(payload, list):
        for item in payload:
            pairs.update(_json_cookie_pairs(item))
    return pairs


def _normalize_cookie_text(raw: str) -> str:
    """把 Cookie 原始串 / JSON / Netscape 文件统一成请求头。"""

    text = raw.strip()
    if not text:
        return ""

    if text.startswith(("{", "[")):
        try:
            payload = json.loads(text)
        except json.JSONDecodeError:
            payload = None
        if payload is not None:
            pairs = _json_cookie_pairs(payload)
            return "; ".join(f"{name}={value}" for name, value in pairs.items())

    if "\t" in text:
        # 浏览器扩展导出的 Netscape cookies.txt：domain, flag, path, secure, expiry, name, value
        pairs: dict[str, str] = {}
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            if stripped.startswith("#HttpOnly_"):
                stripped = stripped[len("#HttpOnly_") :]
            elif stripped.startswith("#"):
                continue
            fields = stripped.split("\t")
            if len(fields) >= 7 and fields[5] and fields[5].lower() != "name":
                pairs[fields[5]] = fields[6]
        if pairs:
            return "; ".join(f"{name}={value}" for name, value in pairs.items())

    return text


def _parse_cookie_header(header: str) -> dict[str, str]:
    cookies: dict[str, str] = {}
    for part in header.split(";"):
        name, separator, value = part.partition("=")
        name = name.strip()
        if separator and name:
            cookies[name] = unquote(value.strip().strip('"'))
    return cookies


def _html_text(value: str) -> str | None:
    text = unescape(re.sub(r"<[^>]+>", " ", value))
    text = re.sub(r"\s+", " ", text).strip()
    return text or None

# --- 供其它模块（社区奖励 / 服务账号）复用的公开 HTTP 与 Cookie 助手 ---


def request_json_get(
    url: str,
    params: dict[str, object] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float | None = None,
) -> object:
    """公开的 JSON GET 助手；错误统一转换为 SteamServiceError。"""

    return _get_json(url, params, headers=headers, timeout=timeout)


def request_json_post(
    url: str,
    params: dict[str, object] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float | None = None,
) -> object:
    """公开的 JSON POST 助手：空 body + query 参数（Steam Loyalty 接口的调用方式）。"""

    request_headers = {"Accept": "application/json", "User-Agent": _BROWSER_USER_AGENT}
    if headers:
        request_headers.update(headers)
    request = Request(
        _build_url(url, params),
        data=b"",
        headers=request_headers,
        method="POST",
    )
    body, _ = _request(request, timeout=timeout)
    try:
        return json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SteamServiceError("Steam returned an invalid JSON response", status_code=502) from exc


def request_text_get_with_jar(
    url: str,
    jar: CookieJar,
    params: dict[str, object] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float | None = None,
) -> tuple[str, str]:
    """带 CookieJar 的文本 GET：跟随重定向并保存 Set-Cookie。

    Steam 在 access token 需要刷新时会 ``302 -> login.steampowered.com/jwt/refresh
    -> store.steampowered.com/login/settoken -> 原页面``；只有像浏览器一样保存
    中间的 Set-Cookie，才能在跟随重定向后拿到已登录的页面。扁平的 ``Cookie``
    请求头不保存新 Cookie，会在这里反复重定向。
    """

    request_headers = {
        "Accept": "text/html,application/xhtml+xml,application/json",
        "User-Agent": _BROWSER_USER_AGENT,
    }
    if headers:
        request_headers.update(headers)
    request = Request(_build_url(url, params), headers=request_headers, method="GET")
    body, final_url = _request(
        request,
        timeout=timeout,
        cookie_jar=jar,
    )
    return body.decode("utf-8", errors="replace"), final_url


def normalize_cookie_text(raw: str) -> str:
    """把原始 Cookie 串 / JSON / Netscape 文件统一成请求头。"""

    return _normalize_cookie_text(raw)


def parse_cookie_header(header: str) -> dict[str, str]:
    return _parse_cookie_header(header)
