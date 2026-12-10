"""Steam 玩家资料、好友列表与服务账号好友请求 / 撤回。"""

import json
import re
from http.cookiejar import CookieJar
from urllib.parse import urlencode
from urllib.request import Request

from app.core.config import STEAM_API_KEY, STEAM_COMMUNITY_BASE, STEAM_WEB_API_BASE
from app.core.domain_types import (
    SERVICE_STEAM_ID_NOT_CONFIGURED_DETAIL,
    is_valid_steam_id64,
    parse_optional_int,
)
from app.framework.http_client import build_url as _build_url
from app.integrations.steam import http as steam_http
from app.integrations.steam.http import SteamServiceError


_FRIEND_LIST_URL = f"{STEAM_WEB_API_BASE}/ISteamUser/GetFriendList/v1/"
_PLAYER_SUMMARIES_URL = f"{STEAM_WEB_API_BASE}/ISteamUser/GetPlayerSummaries/v2/"

# 目标服务账号好友页：Steam 社区页面直接输出好友块，data-steamid 是稳定的好友标识。
_FRIEND_PAGE_URL = f"{STEAM_COMMUNITY_BASE}/profiles/{{steam_id}}/friends/"
_FRIEND_BLOCK_OPEN_RE = re.compile(r"<div\b[^>]*\bfriend_block_v2\b[^>]*>", re.IGNORECASE)
_STEAM_ID_ATTR_RE = re.compile(r'data-steamid="(\d{17})"', re.IGNORECASE)
_FRIEND_NAME_RE = re.compile(
    r'(?:<span[^>]*class="[^"]*friend_block_name[^"]*"[^>]*>(.*?)</span>'
    r'|<div[^>]*class="[^"]*friend_block_content[^"]*"[^>]*>(.*?)(?:<br\s*/?>|</div>))',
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

def fetch_friends(
    steam_id: str,
    *,
    api_key: str | None = None,
    require_friendslist: bool = False,
) -> list[dict]:
    """读取指定 Steam 账号的好友列表（不含玩家资料）。"""

    key = (api_key or "").strip() or STEAM_API_KEY
    if not key:
        raise SteamServiceError("STEAM_API_KEY is not configured", status_code=503)
    try:
        payload = steam_http._get_json(
            _FRIEND_LIST_URL,
            {"key": key, "steamid": steam_id, "relationship": "friend"},
        )
    except SteamServiceError as exc:
        if exc.upstream_status in (401, 403):
            raise SteamServiceError(
                "Steam friend list is not accessible; check STEAM_API_KEY or make the profile and friend list public",
                status_code=403,
                upstream_status=exc.upstream_status,
                code="friend_list_private",
            ) from exc
        raise

    if not isinstance(payload, dict):
        if require_friendslist:
            raise SteamServiceError(
                "Steam returned an invalid friend list response",
                status_code=502,
            )
        return []

    friendslist = payload.get("friendslist")
    if not isinstance(friendslist, dict):
        if require_friendslist:
            raise SteamServiceError(
                "Steam friend list response is missing friendslist",
                status_code=502,
            )
        return []

    friends = friendslist.get("friends", [])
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
                "friend_since": steam_http._parse_unix_timestamp(friend.get("friend_since")),
            }
        )
    return result


def fetch_player_summaries(
    steam_ids: list[str],
    *,
    api_key: str | None = None,
) -> dict[str, dict]:
    """批量读取玩家资料；Steam 单次最多接受 100 个 SteamID。"""

    key = (api_key or "").strip() or STEAM_API_KEY
    if not key:
        raise SteamServiceError("STEAM_API_KEY is not configured", status_code=503)
    unique_ids = list(dict.fromkeys(steam_ids))
    result: dict[str, dict] = {}

    for index in range(0, len(unique_ids), 100):
        chunk = unique_ids[index : index + 100]
        payload = steam_http._get_json(
            _PLAYER_SUMMARIES_URL,
            {"key": key, "steamids": ",".join(chunk)},
        )
        if not isinstance(payload, dict):
            continue
        players = payload.get("response", {}).get("players", []) if isinstance(payload.get("response"), dict) else []
        for player in players or []:
            if isinstance(player, dict) and player.get("steamid"):
                result[str(player["steamid"])] = player
    return result

def _extract_friends_from_html(html: str, service_steam_id: str) -> list[dict]:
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

        name_html = None
        if name_match is not None:
            name_html = name_match.group(1) or name_match.group(2)

        friends[steam_id] = {
            "steam_id": steam_id,
            "personaname": steam_http._html_text(name_html) if name_html else None,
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


def fetch_service_friends(
    steam_id: str, *, cookie_jar: CookieJar
) -> list[dict]:
    """读取指定服务账号的 Steam 好友（使用带域名作用域的 CookieJar）。"""

    resolved = (steam_id or "").strip()
    if not is_valid_steam_id64(resolved):
        raise SteamServiceError(
            SERVICE_STEAM_ID_NOT_CONFIGURED_DETAIL,
            status_code=503,
        )
    request = Request(
        _build_url(_FRIEND_PAGE_URL.format(steam_id=resolved), {"l": "english"}),
        headers={
            "Accept": "text/html,application/xhtml+xml",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            "Referer": f"{STEAM_COMMUNITY_BASE}/profiles/{resolved}/",
            "User-Agent": steam_http._BROWSER_USER_AGENT,
        },
        method="GET",
    )
    body, final_url = steam_http._request(request, cookie_jar=cookie_jar)
    return _validate_and_parse_friends_page(body, final_url, resolved)


def _validate_and_parse_friends_page(
    body: bytes, final_url: str, steam_id: str
) -> list[dict]:
    html = body.decode("utf-8", errors="replace")

    lowered_url = final_url.lower()
    if "/login/" in lowered_url or "login.steampowered.com" in lowered_url:
        raise SteamServiceError(
            "Steam service cookie is invalid or expired; update STEAM_AWARD_ACCOUNT_CONFIG",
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

    return _extract_friends_from_html(html, steam_id)


# Steam 社区 AddFriendAjax 失败时在 JSON 的 failed_invites_result 中返回的 EResult 映射
# （参考 steamcommunity profile.js 的 AddFriend().fail 处理分支）。
_FRIEND_INVITE_ERESULT_ERRORS: dict[int, tuple[str, int, str]] = {
    25: ("Steam service account friend list is full", 409, "friend_list_full"),
    15: ("Target Steam account friend list is full", 409, "target_friend_list_full"),
    84: ("Steam rate limited the friend request; try again later", 429, "rate_limited"),
    40: (
        "Communication between the service account and this Steam account is blocked",
        409,
        "friend_blocked",
    ),
    41: (
        "Target Steam account is ignoring this service account",
        409,
        "friend_ignored",
    ),
    11: (
        "Steam service account is blocking communication with this account",
        409,
        "friend_blocked",
    ),
    24: (
        "Steam service account is limited and cannot send friend requests",
        409,
        "service_account_limited",
    ),
}


def _friend_action_error(
    message: str,
    *,
    upstream_status: int | None = None,
) -> SteamServiceError:
    text = re.sub(r"\s+", " ", message).strip()[:300]
    lowered = text.casefold()

    if "rate" in lowered or "too many" in lowered or "slow down" in lowered:
        return SteamServiceError(
            "Steam rate limited the friend request; try again later",
            status_code=429,
            upstream_status=upstream_status,
            code="rate_limited",
        )
    if "already" in lowered and "friend" in lowered:
        return SteamServiceError(
            "Steam says this account is already a friend",
            status_code=409,
            upstream_status=upstream_status,
            code="already_friends",
        )
    if "full" in lowered or "limit" in lowered:
        return SteamServiceError(
            "Steam service account friend list is full",
            status_code=409,
            upstream_status=upstream_status,
            code="friend_list_full",
        )
    return SteamServiceError(
        f"Steam rejected the friend request: {text or 'unknown error'}",
        status_code=502,
        upstream_status=upstream_status,
        code="rejected",
    )


def _friend_action_error_from_payload(
    payload: object | None,
    raw_text: str,
    *,
    upstream_status: int | None = None,
) -> SteamServiceError:
    """把 Steam 好友 AJAX 的 JSON/文本失败响应翻译成语义化的 SteamServiceError。"""

    if isinstance(payload, dict):
        failed_results = payload.get("failed_invites_result")
        if isinstance(failed_results, list) and failed_results:
            code_val = parse_optional_int(failed_results[0])
            mapped = (
                _FRIEND_INVITE_ERESULT_ERRORS.get(code_val)
                if code_val is not None
                else None
            )
            if mapped is not None:
                detail, status_code, error_code = mapped
                return SteamServiceError(
                    detail,
                    status_code=status_code,
                    upstream_status=upstream_status,
                    code=error_code,
                )
            if code_val is not None:
                return SteamServiceError(
                    f"Steam rejected the friend request (EResult {code_val})",
                    status_code=502,
                    upstream_status=upstream_status,
                    code="rejected",
                )
        message = (
            payload.get("message")
            or payload.get("errmsg")
            or payload.get("error")
            or raw_text
        )
    else:
        message = payload if isinstance(payload, str) else raw_text

    return _friend_action_error(str(message or ""), upstream_status=upstream_status)


def _post_community_action(
    url: str,
    form: dict[str, str],
    referer: str,
    *,
    cookie_jar: CookieJar,
) -> None:
    """调用 Steam 社区的好友 AJAX 动作；失败时抛出带 code 的异常。"""

    headers = {
        "Accept": "application/json, text/javascript, */*; q=0.01",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
        "Origin": STEAM_COMMUNITY_BASE,
        "Referer": referer,
        "User-Agent": steam_http._BROWSER_USER_AGENT,
        "X-Requested-With": "XMLHttpRequest",
    }
    request = Request(
        url,
        data=urlencode(form).encode("utf-8"),
        headers=headers,
        method="POST",
    )

    try:
        body, final_url = steam_http._request(request, cookie_jar=cookie_jar)
    except SteamServiceError as exc:
        if exc.upstream_status in (401, 403):
            raise SteamServiceError(
                "Steam service cookie is invalid or expired; update STEAM_AWARD_ACCOUNT_CONFIG",
                status_code=502,
                upstream_status=exc.upstream_status,
                code="cookie_expired",
            ) from exc
        # Steam 的 AddFriendAjax / RemoveFriendAjax 在业务拒绝或会话失效时也会返回
        # HTTP 400/500 并附带 JSON（如 {"failed_invites_result": [84]} 或 false）。
        if exc.upstream_status is not None and exc.response_body:
            err_text = exc.response_body.decode("utf-8", errors="replace").strip()
            try:
                err_payload = json.loads(err_text)
            except (UnicodeDecodeError, json.JSONDecodeError):
                err_payload = None
            if err_payload is not None:
                raise _friend_action_error_from_payload(
                    err_payload,
                    err_text,
                    upstream_status=exc.upstream_status,
                ) from exc
        raise

    if "/login/" in final_url.lower() or "login.steampowered.com" in final_url.lower():
        raise SteamServiceError(
            "Steam service cookie is invalid or expired; update STEAM_AWARD_ACCOUNT_CONFIG",
            status_code=502,
            code="cookie_expired",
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
    else:
        if (
            (isinstance(payload, str) and payload.strip().lower() in ("true", "1"))
            or text.strip().lower() in ("true", "1")
        ):
            return

    raise _friend_action_error_from_payload(payload, text)


def send_friend_request(
    target_steam_id: str,
    *,
    cookie_jar: CookieJar,
    session_id: str,
) -> None:
    """以指定服务账号身份向目标 Steam 账号发起好友请求。"""

    if not session_id:
        raise SteamServiceError(
            "Steam service cookie is missing sessionid; cannot send friend requests",
            status_code=503,
            code="missing_sessionid",
        )
    # Steam 社区 AddFriendAjax 严格要求驼峰字段名 sessionID（小写 sessionid 会返回 HTTP 400 false）。
    _post_community_action(
        _ADD_FRIEND_ACTION_URL,
        {
            "sessionID": session_id,
            "steamid": target_steam_id,
            "accept_invite": "0",
        },
        referer=f"{STEAM_COMMUNITY_BASE}/profiles/{target_steam_id}/",
        cookie_jar=cookie_jar,
    )


def cancel_sent_friend_request(
    target_steam_id: str,
    *,
    cookie_jar: CookieJar,
    session_id: str,
) -> None:
    """取消服务账号发给目标账号、尚未被处理的好友请求。

    Steam 没有公开的取消邀请接口；社区页面用 RemoveFriendAjax 处理好友移除和
    邀请撤回。若 Steam 表示双方已不是待处理关系，则视为撤回成功。
    """

    if not session_id:
        raise SteamServiceError(
            "Steam service cookie is missing sessionid; cannot send friend requests",
            status_code=503,
            code="missing_sessionid",
        )
    try:
        # Steam 社区 RemoveFriendAjax 同样要求驼峰字段名 sessionID。
        _post_community_action(
            _REMOVE_FRIEND_ACTION_URL,
            {
                "sessionID": session_id,
                "steamid": target_steam_id,
            },
            referer=f"{STEAM_COMMUNITY_BASE}/profiles/{target_steam_id}/",
            cookie_jar=cookie_jar,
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
