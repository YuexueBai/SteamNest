"""Steam 集成逻辑：好友列表、礼物库存与游戏赠送。

Steam 官方只提供好友列表/玩家资料的 Web API；赠送游戏没有公开 API，
需要复用已登录 Steam 商店的会话（sessionid + steamLoginSecure）调用商店的
sendgift 表单。本模块把这些外部调用集中在一起，方便路由层做参数校验与持久化。
"""

import json
import re
from datetime import datetime, timezone
from html import unescape
from http.cookiejar import Cookie, CookieJar
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import unquote, urlencode, urlparse
from urllib.request import HTTPCookieProcessor, Request, build_opener

from app.config import (
    STEAM_API_KEY,
    STEAM_COMMUNITY_BASE,
    STEAM_HTTP_TIMEOUT_SECONDS,
    STEAM_SERVICE_COOKIE,
    STEAM_SERVICE_COOKIE_FILE,
    STEAM_SERVICE_STEAM_ID,
    STEAM_STORE_BASE,
    STEAM_STORE_LOGIN_SECURE,
    STEAM_STORE_SESSION_ID,
    STEAM_WEB_API_BASE,
)

# Steam 商店/社区页面会校验 UA，使用常见浏览器标识避免被当作爬虫拦截。
_BROWSER_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)
_FRIEND_LIST_URL = f"{STEAM_WEB_API_BASE}/ISteamUser/GetFriendList/v1/"
_PLAYER_SUMMARIES_URL = f"{STEAM_WEB_API_BASE}/ISteamUser/GetPlayerSummaries/v2/"
_INVENTORY_URL = f"{STEAM_COMMUNITY_BASE}/inventory/{{steam_id}}/753/1"
_STORE_HOST = urlparse(STEAM_STORE_BASE).hostname or "store.steampowered.com"

# 礼物在 Steam 库存中属于 app 753、context 1，详情里带有 sendgift 链接。
_GIFT_ID_RE = re.compile(r"(?:/checkout/sendgift/|gift_id=)(\d+)", re.IGNORECASE)
_GIFT_NAME_PREFIX_RE = re.compile(r"^\s*(?:Gift|礼物)\s*[:：]\s*", re.IGNORECASE)
_INVENTORY_ICON_BASE = "https://steamcommunity-a.akamaihd.net/economy/image/"
_MAX_INVENTORY_PAGES = 20

# 目标服务账号好友页：Steam 社区页面直接输出好友块，data-steamid 是稳定的好友标识。
_FRIEND_PAGE_URL = f"{STEAM_COMMUNITY_BASE}/profiles/{{steam_id}}/friends/"
_FRIEND_BLOCK_OPEN_RE = re.compile(r"<div\b[^>]*\bfriend_block_v2\b[^>]*>", re.IGNORECASE)
_STEAM_ID_ATTR_RE = re.compile(r'data-steamid="(\d{17})"', re.IGNORECASE)
_FRIEND_NAME_RE = re.compile(
    r'<span[^>]*class="[^"]*friend_block_name[^"]*"[^>]*>(.*?)</span>',
    re.IGNORECASE | re.DOTALL,
)
_FRIEND_PROFILE_HREF_RE = re.compile(
    r'href="(https?://steamcommunity\.com/(?:profiles/\d{17}|id/[^"?#]+))"',
    re.IGNORECASE,
)
_FRIEND_AVATAR_RE = re.compile(r'<img\b[^>]*\bsrc="([^"]+)"', re.IGNORECASE)

# 服务账号好友操作：Steam 社区页面使用的内部 AJAX 接口（非官方 Web API）。
_ADD_FRIEND_ACTION_URL = f"{STEAM_COMMUNITY_BASE}/actions/AddFriendAjax"
_REMOVE_FRIEND_ACTION_URL = f"{STEAM_COMMUNITY_BASE}/actions/RemoveFriendAjax"

# 判断赠送结果时使用的页面标记（Steam 会按账号语言返回不同文案）。
_GIFT_SUCCESS_MARKERS = ("sendgiftsuccess", "gift has been sent", "礼物已送出", "礼物已经送出")
_GIFT_FAILURE_MARKERS = (
    "there was a problem",
    "an error has occurred",
    "unable to send",
    "cannot send",
    "could not send",
    "无法赠送",
    "无法发送",
    "礼物发送失败",
)


class SteamServiceError(RuntimeError):
    """可以直接转换为 HTTP 错误的 Steam 服务异常。"""

    def __init__(
        self,
        detail: str,
        status_code: int = 502,
        upstream_status: int | None = None,
        code: str | None = None,
    ) -> None:
        super().__init__(detail)
        self.detail = detail
        self.status_code = status_code
        self.upstream_status = upstream_status
        # 供业务层判断可恢复/可视为成功的具体原因，例如 already_friends。
        self.code = code


def steam_api_configured() -> bool:
    return bool(STEAM_API_KEY)


def store_session_configured() -> bool:
    return bool(STEAM_STORE_SESSION_ID and STEAM_STORE_LOGIN_SECURE)


def store_session_steam_id() -> str | None:
    """从 steamLoginSecure（<SteamID64>||<token>）中解析会话所属账号。"""

    steam_id = STEAM_STORE_LOGIN_SECURE.split("||", 1)[0].strip()
    if len(steam_id) == 17 and steam_id.isdigit():
        return steam_id
    return None


def _build_url(url: str, params: dict[str, object] | None = None) -> str:
    if not params:
        return url
    query = urlencode({key: value for key, value in params.items() if value is not None})
    return f"{url}?{query}" if query else url


def _request(request: Request) -> tuple[bytes, str]:
    """执行请求，把网络错误转换为统一的 SteamServiceError。"""

    try:
        with build_opener().open(request, timeout=STEAM_HTTP_TIMEOUT_SECONDS) as response:
            return response.read(), response.geturl()
    except HTTPError as exc:
        exc.close()
        raise SteamServiceError(
            f"Steam returned HTTP {exc.code}",
            status_code=502,
            upstream_status=exc.code,
        ) from exc
    except URLError as exc:
        raise SteamServiceError(f"Unable to reach Steam: {exc.reason}", status_code=502) from exc
    except TimeoutError as exc:
        raise SteamServiceError("Steam request timed out", status_code=504) from exc


def _get_json(url: str, params: dict[str, object] | None = None) -> object:
    request = Request(
        _build_url(url, params),
        headers={"Accept": "application/json", "User-Agent": _BROWSER_USER_AGENT},
        method="GET",
    )
    body, _ = _request(request)
    try:
        return json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SteamServiceError("Steam returned an invalid JSON response", status_code=502) from exc


def _require_api_key() -> None:
    if not steam_api_configured():
        raise SteamServiceError("STEAM_API_KEY is not configured", status_code=503)


def _parse_unix_timestamp(value: object) -> datetime | None:
    try:
        return datetime.fromtimestamp(int(value), tz=timezone.utc)
    except (TypeError, ValueError, OSError, OverflowError):
        return None


def fetch_friends(steam_id: str) -> list[dict]:
    """读取指定 Steam 账号的好友列表（不含玩家资料）。"""

    _require_api_key()
    try:
        payload = _get_json(
            _FRIEND_LIST_URL,
            {"key": STEAM_API_KEY, "steamid": steam_id, "relationship": "friend"},
        )
    except SteamServiceError as exc:
        if exc.upstream_status in (401, 403):
            raise SteamServiceError(
                "Steam friend list is not accessible; check STEAM_API_KEY or make the profile and friend list public",
                status_code=403,
                upstream_status=exc.upstream_status,
            ) from exc
        raise

    if not isinstance(payload, dict):
        return []

    friends = payload.get("friendslist", {}).get("friends", []) if isinstance(payload.get("friendslist"), dict) else []
    result: list[dict] = []
    for friend in friends or []:
        if not isinstance(friend, dict):
            continue
        friend_steam_id = friend.get("steamid")
        if not friend_steam_id:
            continue
        result.append(
            {
                "steam_id": str(friend_steam_id),
                "relationship": str(friend.get("relationship") or "friend"),
                "friend_since": _parse_unix_timestamp(friend.get("friend_since")),
            }
        )
    return result


def fetch_player_summaries(steam_ids: list[str]) -> dict[str, dict]:
    """批量读取玩家资料；Steam 单次最多接受 100 个 SteamID。"""

    _require_api_key()
    unique_ids = list(dict.fromkeys(steam_ids))
    result: dict[str, dict] = {}

    for index in range(0, len(unique_ids), 100):
        chunk = unique_ids[index : index + 100]
        payload = _get_json(
            _PLAYER_SUMMARIES_URL,
            {"key": STEAM_API_KEY, "steamids": ",".join(chunk)},
        )
        if not isinstance(payload, dict):
            continue
        players = payload.get("response", {}).get("players", []) if isinstance(payload.get("response"), dict) else []
        for player in players or []:
            if isinstance(player, dict) and player.get("steamid"):
                result[str(player["steamid"])] = player
    return result


def fetch_steam_friends(steam_id: str) -> list[dict]:
    """读取好友列表并补齐玩家资料，返回可直接入库的结构。"""

    friends = fetch_friends(steam_id)
    summaries = fetch_player_summaries([friend["steam_id"] for friend in friends])

    result: list[dict] = []
    for friend in friends:
        summary = summaries.get(friend["steam_id"], {})
        avatar = (
            summary.get("avatarfull")
            or summary.get("avatarmedium")
            or summary.get("avatar")
        )
        result.append(
            {
                **friend,
                "personaname": summary.get("personaname") or None,
                "profile_url": summary.get("profileurl") or None,
                "avatar_url": avatar or None,
                "persona_state": summary.get("personastate"),
                "game_id": str(summary["gameid"]) if summary.get("gameid") else None,
                "game_name": summary.get("gameextrainfo") or None,
            }
        )
    return result


def service_cookie_configured() -> bool:
    """目标服务账号 Cookie 是否可用。

    优先使用从 AutoTrade 拷贝的 Cookie；没有配置时回退到 Steam 商店会话配置，
    方便沿用已有部署环境。
    """

    return bool(
        STEAM_SERVICE_COOKIE
        or STEAM_SERVICE_COOKIE_FILE
        or (STEAM_STORE_SESSION_ID and STEAM_STORE_LOGIN_SECURE)
    )


def _read_service_cookie_file(path: str) -> str:
    try:
        return Path(path).expanduser().read_text(encoding="utf-8-sig", errors="replace")
    except OSError as exc:
        raise SteamServiceError(
            f"Unable to read Steam service cookie file: {path}",
            status_code=503,
        ) from exc


def _json_cookie_pairs(payload: object) -> dict[str, str]:
    pairs: dict[str, str] = {}
    if isinstance(payload, dict):
        cookies = payload.get("cookies")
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
    """把 AutoTrade 可能保存的 Cookie 原始串 / JSON / Netscape 文件统一成请求头。"""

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


def _service_cookie_header() -> str:
    if STEAM_SERVICE_COOKIE:
        raw = STEAM_SERVICE_COOKIE
    elif STEAM_SERVICE_COOKIE_FILE:
        raw = _read_service_cookie_file(STEAM_SERVICE_COOKIE_FILE)
    elif STEAM_STORE_SESSION_ID and STEAM_STORE_LOGIN_SECURE:
        raw = f"sessionid={STEAM_STORE_SESSION_ID}; steamLoginSecure={STEAM_STORE_LOGIN_SECURE}"
    else:
        raw = ""

    header = _normalize_cookie_text(raw)
    if not header:
        raise SteamServiceError(
            "Steam service cookie is not configured (STEAM_SERVICE_COOKIE / STEAM_SERVICE_COOKIE_FILE)",
            status_code=503,
        )
    return header


def _parse_cookie_header(header: str) -> dict[str, str]:
    cookies: dict[str, str] = {}
    for part in header.split(";"):
        name, separator, value = part.partition("=")
        name = name.strip()
        if separator and name:
            cookies[name] = unquote(value.strip().strip('"'))
    return cookies


def _steam_id_from_cookie_header(header: str) -> str | None:
    cookies = _parse_cookie_header(header)
    value = cookies.get("steamLoginSecure") or cookies.get("steamid") or cookies.get("steamID")
    if not value:
        return None
    steam_id = unquote(value).split("||", 1)[0].strip()
    return steam_id if len(steam_id) == 17 and steam_id.isdigit() else None


def service_account_steam_id() -> str | None:
    """目标服务账号的 SteamID64：优先显式配置，否则从 Cookie 的 steamLoginSecure 解析。"""

    configured = STEAM_SERVICE_STEAM_ID.strip()
    if len(configured) == 17 and configured.isdigit():
        return configured

    try:
        return _steam_id_from_cookie_header(_service_cookie_header())
    except SteamServiceError:
        return None


def _html_text(value: str) -> str | None:
    text = unescape(re.sub(r"<[^>]+>", " ", value))
    text = re.sub(r"\s+", " ", text).strip()
    return text or None


def _parse_service_friend_page(html: str, service_steam_id: str) -> list[dict]:
    blocks = list(_FRIEND_BLOCK_OPEN_RE.finditer(html))
    friends: dict[str, dict] = {}

    for index, match in enumerate(blocks):
        end = blocks[index + 1].start() if index + 1 < len(blocks) else len(html)
        block = html[match.start() : end]
        steam_id_match = _STEAM_ID_ATTR_RE.search(match.group(0)) or _STEAM_ID_ATTR_RE.search(block)
        if steam_id_match is None:
            continue

        steam_id = steam_id_match.group(1)
        if steam_id == service_steam_id or steam_id in friends:
            continue

        name_match = _FRIEND_NAME_RE.search(block)
        href_match = _FRIEND_PROFILE_HREF_RE.search(block)
        avatar_match = _FRIEND_AVATAR_RE.search(block)
        avatar_url = avatar_match.group(1) if avatar_match else None
        if avatar_url and avatar_url.startswith("//"):
            avatar_url = f"https:{avatar_url}"

        friends[steam_id] = {
            "steam_id": steam_id,
            "personaname": _html_text(name_match.group(1)) if name_match else None,
            "profile_url": href_match.group(1) if href_match else f"{STEAM_COMMUNITY_BASE}/profiles/{steam_id}",
            "avatar_url": avatar_url,
        }

    if not friends:
        # 页面结构变化时回退到所有 data-steamid 属性，至少保证 ID 匹配可用。
        for steam_id in _STEAM_ID_ATTR_RE.findall(html):
            if steam_id == service_steam_id or steam_id in friends:
                continue
            friends[steam_id] = {
                "steam_id": steam_id,
                "personaname": None,
                "profile_url": f"{STEAM_COMMUNITY_BASE}/profiles/{steam_id}",
                "avatar_url": None,
            }

    return list(friends.values())


def fetch_service_friends() -> list[dict]:
    """使用从 AutoTrade 拷贝的服务账号 Cookie 读取目标服务账号的 Steam 好友。"""

    cookie = _service_cookie_header()
    steam_id = STEAM_SERVICE_STEAM_ID.strip()
    if not (len(steam_id) == 17 and steam_id.isdigit()):
        steam_id = _steam_id_from_cookie_header(cookie) or ""
    if not steam_id:
        raise SteamServiceError(
            "Steam service account SteamID64 is not configured; set STEAM_SERVICE_STEAM_ID or include steamLoginSecure in the cookie",
            status_code=503,
        )

    request = Request(
        _build_url(_FRIEND_PAGE_URL.format(steam_id=steam_id), {"l": "english"}),
        headers={
            "Accept": "text/html,application/xhtml+xml",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            "Cookie": cookie,
            "Referer": f"{STEAM_COMMUNITY_BASE}/profiles/{steam_id}/",
            "User-Agent": _BROWSER_USER_AGENT,
        },
        method="GET",
    )
    body, final_url = _request(request)
    html = body.decode("utf-8", errors="replace")

    lowered_url = final_url.lower()
    if "/login/" in lowered_url or "login.steampowered.com" in lowered_url:
        raise SteamServiceError(
            "Steam service cookie is invalid or expired; update STEAM_SERVICE_COOKIE",
            status_code=502,
        )

    lowered_html = html.lower()
    if "profile_private_info" in lowered_html or "this profile is private" in lowered_html:
        raise SteamServiceError(
            "Steam service account friend list is not accessible; make the profile and friend list public",
            status_code=403,
        )
    if (
        "friend_block" not in lowered_html
        and "friendslist" not in lowered_html
        and "friends" not in lowered_html
    ):
        raise SteamServiceError(
            "Steam returned an unexpected friends page; the service cookie may be invalid",
            status_code=502,
        )

    return _parse_service_friend_page(html, steam_id)


def _service_session_id() -> str:
    """好友请求 AJAX 接口需要 Cookie 中的 sessionid。"""

    sessionid = _parse_cookie_header(_service_cookie_header()).get("sessionid")
    if not sessionid:
        raise SteamServiceError(
            "Steam service cookie is missing sessionid; cannot send friend requests",
            status_code=503,
            code="missing_sessionid",
        )
    return sessionid


def _friend_action_error(message: str) -> SteamServiceError:
    text = re.sub(r"\s+", " ", message).strip()[:300]
    lowered = text.casefold()

    if "rate" in lowered or "too many" in lowered or "slow down" in lowered:
        return SteamServiceError(
            "Steam rate limited the friend request; try again later",
            status_code=429,
            code="rate_limited",
        )
    if "already" in lowered and "friend" in lowered:
        return SteamServiceError(
            "Steam says this account is already a friend",
            status_code=409,
            code="already_friends",
        )
    if "full" in lowered or "limit" in lowered:
        return SteamServiceError(
            "Steam service account friend list is full",
            status_code=409,
            code="friend_list_full",
        )
    return SteamServiceError(
        f"Steam rejected the friend request: {text or 'unknown error'}",
        status_code=502,
        code="rejected",
    )


def _post_community_action(url: str, form: dict[str, str], referer: str) -> None:
    """调用 Steam 社区的好友 AJAX 动作；失败时抛出带 code 的异常。"""

    cookie = _service_cookie_header()
    request = Request(
        url,
        data=urlencode(form).encode("utf-8"),
        headers={
            "Accept": "application/json, text/javascript, */*; q=0.01",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
            "Cookie": cookie,
            "Origin": STEAM_COMMUNITY_BASE,
            "Referer": referer,
            "User-Agent": _BROWSER_USER_AGENT,
            "X-Requested-With": "XMLHttpRequest",
        },
        method="POST",
    )

    try:
        body, final_url = _request(request)
    except SteamServiceError as exc:
        if exc.upstream_status in (401, 403):
            raise SteamServiceError(
                "Steam service cookie is invalid or expired; update STEAM_SERVICE_COOKIE",
                status_code=502,
                upstream_status=exc.upstream_status,
            ) from exc
        raise

    if "/login/" in final_url.lower() or "login.steampowered.com" in final_url.lower():
        raise SteamServiceError(
            "Steam service cookie is invalid or expired; update STEAM_SERVICE_COOKIE",
            status_code=502,
        )

    text = body.decode("utf-8", errors="replace")
    payload: object | None
    try:
        payload = json.loads(text)
    except (UnicodeDecodeError, json.JSONDecodeError):
        payload = None

    if isinstance(payload, dict):
        if payload.get("success") in (True, 1, "1", "true"):
            return
        message = (
            payload.get("message")
            or payload.get("errmsg")
            or payload.get("error")
            or text
        )
    else:
        if (
            (isinstance(payload, str) and payload.strip().lower() in ("true", "1"))
            or text.strip().lower() in ("true", "1")
        ):
            return
        message = payload if isinstance(payload, str) else text

    raise _friend_action_error(str(message or ""))


def send_friend_request(target_steam_id: str) -> None:
    """以服务账号身份向目标 Steam 账号发起好友请求。"""

    _post_community_action(
        _ADD_FRIEND_ACTION_URL,
        {
            "sessionid": _service_session_id(),
            "steamid": target_steam_id,
            "accept_invite": "0",
        },
        referer=f"{STEAM_COMMUNITY_BASE}/profiles/{target_steam_id}/",
    )


def cancel_sent_friend_request(target_steam_id: str) -> None:
    """取消服务账号发给目标账号、尚未被处理的好友请求。

    Steam 没有公开的取消邀请接口；社区页面用 RemoveFriendAjax 处理好友移除和
    邀请撤回。若 Steam 表示双方已不是待处理关系，则视为撤回成功。
    """

    try:
        _post_community_action(
            _REMOVE_FRIEND_ACTION_URL,
            {
                "sessionid": _service_session_id(),
                "steamid": target_steam_id,
            },
            referer=f"{STEAM_COMMUNITY_BASE}/profiles/{target_steam_id}/",
        )
    except SteamServiceError as exc:
        lowered = exc.detail.casefold()
        if exc.code == "rejected" and (
            ("not" in lowered and "friend" in lowered)
            or "no pending" in lowered
            or "no friend request" in lowered
        ):
            return
        raise


def _extract_gift_id(description: dict) -> str | None:
    # 不同版本的库存接口把赠送链接放在 actions / owner_actions 中，
    # 直接在整个描述里搜索最稳妥。
    try:
        serialized = json.dumps(description, ensure_ascii=False)
    except (TypeError, ValueError):
        return None
    match = _GIFT_ID_RE.search(serialized)
    return match.group(1) if match else None


def _clean_gift_name(name: object) -> str | None:
    if not isinstance(name, str) or not name.strip():
        return None
    return _GIFT_NAME_PREFIX_RE.sub("", name).strip() or None


def _inventory_icon_url(icon: object) -> str | None:
    if not isinstance(icon, str) or not icon:
        return None
    if icon.startswith(("http://", "https://")):
        return icon
    return f"{_INVENTORY_ICON_BASE}{icon}"


def _normalize_inventory(payload: object) -> tuple[list[dict], list[dict], bool, str | None]:
    if not isinstance(payload, dict):
        raise SteamServiceError("Steam returned an invalid inventory response", status_code=502)

    success = payload.get("success")
    if success is False or success == 0:
        raise SteamServiceError(
            "Steam inventory is not accessible; it may be private",
            status_code=403,
        )

    assets = payload.get("assets") or []
    descriptions = payload.get("descriptions") or []
    if not isinstance(assets, list) or not isinstance(descriptions, list):
        raise SteamServiceError("Steam returned an invalid inventory response", status_code=502)

    last_assetid = payload.get("last_assetid")
    more_items = bool(payload.get("more_items"))
    return assets, descriptions, more_items, str(last_assetid) if last_assetid else None


def fetch_gift_inventory(steam_id: str) -> list[dict]:
    """读取 Steam 账号库存中未拆开的游戏礼物。"""

    url = _INVENTORY_URL.format(steam_id=steam_id)
    params: dict[str, object] = {"l": "schinese", "count": 2000}
    gifts: list[dict] = []
    seen_gift_ids: set[str] = set()

    for _ in range(_MAX_INVENTORY_PAGES):
        try:
            payload = _get_json(url, params)
        except SteamServiceError as exc:
            if exc.upstream_status in (401, 403):
                raise SteamServiceError(
                    "Steam inventory is not accessible; it may be private",
                    status_code=403,
                    upstream_status=exc.upstream_status,
                ) from exc
            raise

        assets, descriptions, more_items, last_assetid = _normalize_inventory(payload)
        description_map = {
            f"{description.get('appid')}_{description.get('classid')}_{description.get('instanceid')}": description
            for description in descriptions
            if isinstance(description, dict)
        }

        for asset in assets:
            if not isinstance(asset, dict):
                continue
            key = f"{asset.get('appid')}_{asset.get('classid')}_{asset.get('instanceid')}"
            description = description_map.get(key)
            if not description:
                continue
            gift_id = _extract_gift_id(description)
            if not gift_id or gift_id in seen_gift_ids:
                continue
            seen_gift_ids.add(gift_id)

            market_fee_app = description.get("market_fee_app")
            app_id = int(market_fee_app) if str(market_fee_app).isdigit() else 0
            gifts.append(
                {
                    "gift_id": gift_id,
                    "app_id": app_id if app_id > 0 else None,
                    "game_name": _clean_gift_name(description.get("market_name") or description.get("name")),
                    "icon_url": _inventory_icon_url(description.get("icon_url")),
                }
            )

        if not more_items or not last_assetid:
            break
        params["start_assetid"] = last_assetid

    return gifts


def _store_cookie_jar() -> CookieJar:
    jar = CookieJar()
    for name, value in (
        ("sessionid", STEAM_STORE_SESSION_ID),
        ("steamLoginSecure", STEAM_STORE_LOGIN_SECURE),
    ):
        jar.set_cookie(
            Cookie(
                version=0,
                name=name,
                value=value,
                port=None,
                port_specified=False,
                domain=_STORE_HOST,
                domain_specified=True,
                domain_initial_dot=False,
                path="/",
                path_specified=True,
                secure=STEAM_STORE_BASE.startswith("https://"),
                expires=None,
                discard=True,
                comment=None,
                comment_url=None,
                rest={},
            )
        )
    return jar


def send_gift(
    gift_id: str,
    recipient_steam_id: str,
    recipient_name: str | None,
    message: str | None,
    signature: str | None,
) -> None:
    """把库存中的礼物副本赠送给好友。

    Steam 没有公开的赠送 API，这里走商店页面的 sendgift 表单：
    POST {STEAM_STORE_BASE}/checkout/sendgift/{gift_id}
    """

    if not store_session_configured():
        raise SteamServiceError(
            "Steam store session is not configured (STEAM_STORE_SESSION_ID / STEAM_STORE_LOGIN_SECURE)",
            status_code=503,
        )

    form = {
        "GiftRecipient": recipient_steam_id,
        "GiftRecipientName": recipient_name or "",
        "GiftRecipientEmail": "",
        "GiftMessage": message or "",
        "GiftSignature": signature or "",
        "GiftSentiment": "0",
        "sessionid": STEAM_STORE_SESSION_ID,
    }
    request = Request(
        f"{STEAM_STORE_BASE}/checkout/sendgift/{gift_id}",
        data=urlencode(form, encoding="utf-8").encode("utf-8"),
        headers={
            "Accept": "text/html,application/xhtml+xml",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            "Content-Type": "application/x-www-form-urlencoded",
            "Origin": STEAM_STORE_BASE,
            "Referer": f"{STEAM_STORE_BASE}/",
            "User-Agent": _BROWSER_USER_AGENT,
        },
        method="POST",
    )

    try:
        with build_opener(HTTPCookieProcessor(_store_cookie_jar())).open(
            request,
            timeout=STEAM_HTTP_TIMEOUT_SECONDS,
        ) as response:
            body = response.read().decode("utf-8", errors="replace")
            final_url = response.geturl()
    except HTTPError as exc:
        if exc.code in (401, 403):
            raise SteamServiceError(
                "Steam store session is invalid or expired; update STEAM_STORE_SESSION_ID / STEAM_STORE_LOGIN_SECURE",
                status_code=502,
                upstream_status=exc.code,
            ) from exc
        raise SteamServiceError(
            f"Steam gift request failed with HTTP {exc.code}",
            status_code=502,
            upstream_status=exc.code,
        ) from exc
    except URLError as exc:
        raise SteamServiceError(f"Unable to reach Steam: {exc.reason}", status_code=502) from exc
    except TimeoutError as exc:
        raise SteamServiceError("Steam request timed out", status_code=504) from exc

    lowered_url = final_url.lower()
    lowered_body = body.lower()

    if "/login/" in lowered_url or "login.steampowered.com" in lowered_url:
        raise SteamServiceError(
            "Steam store session is invalid or expired; update STEAM_STORE_SESSION_ID / STEAM_STORE_LOGIN_SECURE",
            status_code=502,
        )

    if any(marker in lowered_url or marker in lowered_body for marker in _GIFT_SUCCESS_MARKERS):
        return

    if any(marker in lowered_body for marker in _GIFT_FAILURE_MARKERS):
        raise SteamServiceError("Steam rejected the gift request", status_code=502)

    # 没拿到明确的成功页时不要误报成功，避免重复赠送。
    raise SteamServiceError("Steam did not confirm the gift was sent", status_code=502)
