"""Steam 集成逻辑：好友列表、钱包余额与游戏购买赠送。

Steam 官方只提供好友列表/玩家资料的 Web API；余额读取、自动购买与赠送游戏没有公开 API，
需要复用服务账号已登录 Steam 商店的会话（sessionid + steamLoginSecure）。
本模块把这些外部调用集中在一起，方便业务层做参数校验与持久化。
"""

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import json
import logging
import re
import time
from datetime import datetime, timezone
from html import unescape
from http.cookiejar import Cookie, CookieJar
from urllib.parse import unquote, urlencode, urlparse
from urllib.request import Request

from app.config import (
    STEAM_API_KEY,
    STEAM_COMMUNITY_BASE,
    STEAM_GAME_AUTO_PURCHASE_TIMEOUT_SECONDS,
    STEAM_HTTP_TIMEOUT_SECONDS,
    STEAM_STORE_BASE,
    STEAM_STORE_COUNTRY,
    STEAM_STORE_LANGUAGE,
    STEAM_WEB_API_BASE,
)
from app.domain_types import (
    SERVICE_STEAM_ID_NOT_CONFIGURED_DETAIL,
    is_valid_steam_id64,
    parse_optional_int,
)
from app.framework.contracts import AppError
from app.framework.http_client import HttpTransportError, build_url as _build_url, http_gateway

# Steam 商店/社区页面会校验 UA，使用常见浏览器标识避免被当作爬虫拦截。
_BROWSER_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)
_FRIEND_LIST_URL = f"{STEAM_WEB_API_BASE}/ISteamUser/GetFriendList/v1/"
_PLAYER_SUMMARIES_URL = f"{STEAM_WEB_API_BASE}/ISteamUser/GetPlayerSummaries/v2/"
_STORE_HOST = urlparse(STEAM_STORE_BASE).hostname or "store.steampowered.com"
logger = logging.getLogger(__name__)
# 结账页面与商店页分开部署；自动购买同时兼容 checkout 与 store 两个入口。
_STEAM_CHECKOUT_BASE = "https://checkout.steampowered.com"

# 商店接口：storesearch / featuredcategories / appdetails 是商店页面自身使用的
# 公开接口（无需 API Key），返回当前地区的实时价格。
_STORE_SEARCH_URL = f"{STEAM_STORE_BASE}/api/storesearch/"
_STORE_FEATURED_URL = f"{STEAM_STORE_BASE}/api/featuredcategories"
_STORE_APP_DETAILS_URL = f"{STEAM_STORE_BASE}/api/appdetails"
_STORE_BROWSE_GET_ITEMS_URL = f"{STEAM_WEB_API_BASE}/IStoreBrowseService/GetItems/v1/"
_STORE_BROWSE_BATCH_SIZE = 80
_STORE_ASSET_CDN_BASE = "https://shared.fastly.steamstatic.com/store_item_assets/"
_FEATURED_CATEGORIES = ("top_sellers", "new_releases", "specials")

_STORE_URL_RE = re.compile(
    r"(?:https?://)?(?:www\.)?store\.steampowered\.com/(app|sub|bundle)/(\d+)",
    re.IGNORECASE,
)
_STORE_PREFIX_RE = re.compile(
    r"^\s*(app|sub|package|bundle)\s*[:/\s]+\s*(\d+)\s*$",
    re.IGNORECASE,
)

_COUNTRY_CURRENCY_MAP: dict[str, str] = {
    "CN": "CNY",
    "US": "USD",
    "GB": "GBP",
    "UK": "GBP",
    "DE": "EUR",
    "FR": "EUR",
    "IT": "EUR",
    "ES": "EUR",
    "NL": "EUR",
    "JP": "JPY",
    "HK": "HKD",
    "TW": "TWD",
    "KR": "KRW",
    "CA": "CAD",
    "AU": "AUD",
    "NZ": "NZD",
    "SG": "SGD",
    "MY": "MYR",
    "TH": "THB",
    "ID": "IDR",
    "PH": "PHP",
    "VN": "VND",
    "IN": "INR",
    "RU": "RUB",
    "UA": "UAH",
    "BR": "BRL",
    "MX": "MXN",
    "PL": "PLN",
    "CH": "CHF",
    "NO": "NOK",
    "TR": "TRY",
}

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
        payload = _get_json(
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
                "friend_since": _parse_unix_timestamp(friend.get("friend_since")),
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
        payload = _get_json(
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


# --- 游戏目录与商店价格 ---


def _store_params(extra: dict[str, object] | None = None) -> dict[str, object]:
    params: dict[str, object] = {"cc": STEAM_STORE_COUNTRY, "l": STEAM_STORE_LANGUAGE}
    if extra:
        params.update(extra)
    return params


def _as_int(value: object) -> int | None:
    return parse_optional_int(value)


def _discount_percent(initial: int | None, final: int | None, explicit: object = None) -> int | None:
    if (percent := _as_int(explicit)) is not None:
        return percent
    if initial and final is not None and initial > 0 and final < initial:
        return round((initial - final) * 100 / initial)
    return None


def _normalize_price(
    *,
    currency: object,
    initial: object,
    final: object,
    discount: object = None,
    initial_formatted: object = None,
    final_formatted: object = None,
) -> dict | None:
    """把各商店接口的差异字段统一成前端使用的价格结构（金额单位为分）。"""

    initial_cents = _as_int(initial)
    final_cents = _as_int(final)
    if initial_cents is None and final_cents is None:
        return None
    return {
        "currency": str(currency) if currency else None,
        "initial_cents": initial_cents,
        "final_cents": final_cents,
        "discount_percent": _discount_percent(initial_cents, final_cents, discount),
        "initial_formatted": str(initial_formatted) if initial_formatted else None,
        "final_formatted": str(final_formatted) if final_formatted else None,
    }


def fetch_store_search(term: str) -> list[dict]:
    """按关键词搜索 Steam 商店，返回带价格的候选游戏。"""

    payload = _get_json(_STORE_SEARCH_URL, _store_params({"term": term}))
    if not isinstance(payload, dict):
        raise SteamServiceError("Steam returned an invalid search response", status_code=502)

    results: list[dict] = []
    for item in payload.get("items") or []:
        if not isinstance(item, dict):
            continue
        # storesearch 也会返回合辑/套装（type=sub/bundle），只有 app 能按 appid 赠送。
        if item.get("type") not in (None, "app"):
            continue
        app_id = _as_int(item.get("id"))
        name = str(item.get("name") or "").strip()
        if app_id is None or app_id <= 0 or not name:
            continue

        raw_price = item.get("price") if isinstance(item.get("price"), dict) else {}
        results.append(
            {
                "app_id": app_id,
                "name": name,
                "image_url": item.get("tiny_image") or item.get("header_image"),
                "price": _normalize_price(
                    currency=raw_price.get("currency"),
                    initial=raw_price.get("initial"),
                    final=raw_price.get("final"),
                ),
            }
        )
    return results


def fetch_featured_games() -> list[dict]:
    """读取 Steam 商店首页的热销、新品与特惠，作为默认推荐列表。"""

    payload = _get_json(_STORE_FEATURED_URL, {"cc": STEAM_STORE_COUNTRY, "l": STEAM_STORE_LANGUAGE})
    if not isinstance(payload, dict):
        raise SteamServiceError("Steam returned an invalid featured response", status_code=502)

    results: list[dict] = []
    seen: set[int] = set()
    for category in _FEATURED_CATEGORIES:
        section = payload.get(category)
        items = section.get("items") if isinstance(section, dict) else None
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            # type=0 表示单项应用；合辑/套装无法按 appid 赠送。
            if item.get("type") not in (None, 0):
                continue
            app_id = _as_int(item.get("id"))
            name = str(item.get("name") or "").strip()
            if app_id is None or app_id <= 0 or app_id in seen or not name:
                continue
            seen.add(app_id)
            results.append(
                {
                    "app_id": app_id,
                    "name": name,
                    "image_url": item.get("large_capsule_image")
                    or item.get("header_image")
                    or item.get("small_capsule_image"),
                    "price": _normalize_price(
                        currency=item.get("currency"),
                        initial=item.get("original_price"),
                        final=item.get("final_price"),
                        discount=item.get("discount_percent"),
                    ),
                    "category": category,
                }
            )
    return results


def fetch_game_details(app_id: int) -> dict:
    """读取单个游戏的详情与实时价格（下单时用于快照订单金额）。"""

    payload = _get_json(
        _STORE_APP_DETAILS_URL,
        _store_params({"appids": app_id}),
    )
    entry = payload.get(str(app_id)) if isinstance(payload, dict) else None
    if not isinstance(entry, dict) or not entry.get("success"):
        raise SteamServiceError(
            "Steam game details are not available for this app",
            status_code=404,
            code="app_unavailable",
        )

    data = entry.get("data")
    if not isinstance(data, dict):
        raise SteamServiceError(
            "Steam game details are not available for this app",
            status_code=502,
            code="app_unavailable",
        )

    price_overview = data.get("price_overview")
    price = None
    if isinstance(price_overview, dict) and not data.get("is_free"):
        price = _normalize_price(
            currency=price_overview.get("currency"),
            initial=price_overview.get("initial"),
            final=price_overview.get("final"),
            discount=price_overview.get("discount_percent"),
            initial_formatted=price_overview.get("initial_formatted"),
            final_formatted=price_overview.get("final_formatted"),
        )

    release_date = data.get("release_date") if isinstance(data.get("release_date"), dict) else {}
    # 自动购买需要 package id（addtocart 用 subid）。保留目录里每个 sub 的价格，
    # 便于下单后按订单价格挑选对应的 package，而不是盲买第一个。
    currency = (price or {}).get("currency") if price else None
    packages: list[dict] = []
    seen_packages: set[int] = set()
    for group in data.get("package_groups") or []:
        if not isinstance(group, dict):
            continue
        for sub in group.get("subs") or []:
            if not isinstance(sub, dict):
                continue
            package_id = _as_int(sub.get("packageid"))
            if package_id is None or package_id in seen_packages:
                continue
            seen_packages.add(package_id)
            packages.append(
                {
                    "package_id": package_id,
                    "final_cents": _as_int(sub.get("price_in_cents_with_discount")),
                    "currency": currency,
                }
            )
    for value in data.get("packages") or []:
        package_id = _as_int(value)
        if package_id is None or package_id in seen_packages:
            continue
        seen_packages.add(package_id)
        packages.append(
            {"package_id": package_id, "final_cents": None, "currency": currency}
        )

    dlc_ids: list[int] = []
    seen_dlc: set[int] = set()
    for raw_dlc in data.get("dlc") or []:
        dlc_id = _as_int(raw_dlc)
        if dlc_id is not None and dlc_id > 0 and dlc_id not in seen_dlc:
            seen_dlc.add(dlc_id)
            dlc_ids.append(dlc_id)

    fullgame = data.get("fullgame") if isinstance(data.get("fullgame"), dict) else {}
    fullgame_app_id = _as_int(fullgame.get("appid"))

    return {
        "app_id": app_id,
        "name": str(data.get("name") or "").strip() or f"App {app_id}",
        "type": str(data.get("type") or "").strip() or None,
        "is_free": bool(data.get("is_free")),
        "short_description": data.get("short_description") or None,
        "header_image": data.get("header_image") or None,
        "developers": ", ".join(str(item) for item in data.get("developers") or []) or None,
        "publishers": ", ".join(str(item) for item in data.get("publishers") or []) or None,
        "release_date": release_date.get("date") or None,
        "price": price,
        "packages": packages,
        "dlc": dlc_ids,
        "fullgame_app_id": fullgame_app_id,
    }


def parse_store_input(raw: str) -> tuple[str, int] | None:
    """解析用户输入的 Steam 商店链接或显式标识，普通搜索词返回 None。"""

    text = str(raw or "").strip()
    if not text:
        return None
    match = _STORE_URL_RE.search(text)
    if match is None:
        match = _STORE_PREFIX_RE.match(text)
    if match is None:
        return None
    kind = match.group(1).lower()
    entity_id = _as_int(match.group(2))
    if entity_id is None or entity_id <= 0:
        return None
    if kind in ("sub", "package"):
        return ("package", entity_id)
    if kind == "bundle":
        return ("bundle", entity_id)
    return ("app", entity_id)


def _infer_browse_currency(formatted: object = None) -> str:
    country = (STEAM_STORE_COUNTRY or "CN").strip().upper()
    if country in _COUNTRY_CURRENCY_MAP:
        return _COUNTRY_CURRENCY_MAP[country]
    text = str(formatted or "").strip()
    if "HK$" in text:
        return "HKD"
    if "NT$" in text:
        return "TWD"
    if "€" in text:
        return "EUR"
    if "£" in text:
        return "GBP"
    if "¥" in text or "￥" in text:
        return "CNY"
    if "$" in text:
        return "USD"
    return "CNY"


def _browse_item_image_url(item: dict) -> str | None:
    assets = item.get("assets") if isinstance(item.get("assets"), dict) else {}
    fmt = str(assets.get("asset_url_format") or "").strip()
    if fmt:
        if not fmt.startswith(("http://", "https://")):
            fmt = f"{_STORE_ASSET_CDN_BASE}{fmt.lstrip('/')}"
        for key in ("header", "main_capsule", "small_capsule", "library_capsule", "capsule"):
            filename = str(assets.get(key) or "").strip()
            if filename:
                return fmt.replace("${FILENAME}", filename)
    app_id = _as_int(item.get("appid"))
    if app_id is not None and app_id > 0:
        return f"{_STORE_ASSET_CDN_BASE}steam/apps/{app_id}/header.jpg"
    return None


def _browse_purchase_option_price(po: dict) -> dict | None:
    if not isinstance(po, dict):
        return None
    final_cents = _as_int(po.get("final_price_in_cents"))
    if final_cents is None:
        return None
    original_cents = _as_int(po.get("original_price_in_cents"))
    before_bundle_cents = _as_int(po.get("price_before_bundle_discount"))
    initial_cents = (
        original_cents if original_cents is not None else before_bundle_cents
    )
    if initial_cents is None:
        initial_cents = final_cents
    final_formatted = po.get("formatted_final_price")
    initial_formatted = (
        po.get("formatted_original_price")
        or po.get("formatted_price_before_bundle_discount")
    )
    discount = _as_int(po.get("combined_discount_pct"))
    if discount is None:
        discount = _as_int(po.get("discount_pct"))
    if discount is None:
        discount = _as_int(po.get("bundle_discount_pct"))
    return _normalize_price(
        currency=_infer_browse_currency(final_formatted),
        initial=initial_cents,
        final=final_cents,
        discount=discount,
        initial_formatted=initial_formatted,
        final_formatted=final_formatted,
    )


def _extract_browse_included_items(item: dict) -> list[dict]:
    raw_included = item.get("included_items")
    entries: list[dict] = []
    if isinstance(raw_included, dict):
        for bucket_key in ("included_apps", "included_packages"):
            bucket = raw_included.get(bucket_key)
            if isinstance(bucket, list):
                entries.extend(x for x in bucket if isinstance(x, dict))
    elif isinstance(raw_included, list):
        entries.extend(x for x in raw_included if isinstance(x, dict))

    result: list[dict] = []
    seen: set[tuple[int | None, int | None, str]] = set()
    for entry in entries:
        app_id = _as_int(entry.get("appid"))
        package_id = _as_int(entry.get("packageid"))
        name = str(entry.get("name") or "").strip()
        if not name:
            if app_id:
                name = f"App {app_id}"
            elif package_id:
                name = f"Package {package_id}"
            else:
                continue
        dedupe_key = (app_id, package_id, name)
        if dedupe_key in seen:
            continue
        seen.add(dedupe_key)
        result.append(
            {
                "app_id": app_id,
                "package_id": package_id,
                "name": name,
            }
        )
    return result


def fetch_store_browse_items(
    ids: list[dict[str, int]],
    *,
    include_basic_info: bool = True,
    include_assets: bool = True,
    include_all_purchase_options: bool = True,
    include_included_items: bool = False,
    include_release: bool = False,
    included_data_request: dict[str, object] | None = None,
) -> list[dict]:
    """调用 ``IStoreBrowseService/GetItems/v1/`` 批量获取商店条目与全部购买项。"""

    if not ids:
        return []

    data_request: dict[str, object] = {
        "include_basic_info": include_basic_info,
        "include_assets": include_assets,
        "include_all_purchase_options": include_all_purchase_options,
        "include_included_items": include_included_items,
        "include_release": include_release,
    }
    if included_data_request:
        data_request["included_data_request"] = included_data_request

    items: list[dict] = []
    for index in range(0, len(ids), _STORE_BROWSE_BATCH_SIZE):
        chunk = ids[index : index + _STORE_BROWSE_BATCH_SIZE]
        input_payload = {
            "ids": chunk,
            "context": {
                "language": STEAM_STORE_LANGUAGE,
                "country_code": STEAM_STORE_COUNTRY,
                "steam_realm": 1,
            },
            "data_request": data_request,
        }
        payload = _get_json(
            _STORE_BROWSE_GET_ITEMS_URL,
            {
                "input_json": json.dumps(
                    input_payload, ensure_ascii=False, separators=(",", ":")
                )
            },
        )
        if not isinstance(payload, dict):
            raise SteamServiceError(
                "Steam returned an invalid store browse response", status_code=502
            )
        response = payload.get("response")
        store_items = (
            response.get("store_items") if isinstance(response, dict) else None
        )
        if isinstance(store_items, list):
            items.extend(entry for entry in store_items if isinstance(entry, dict))
    return items


def _pick_default_option_key(
    editions: list[dict], bundles: list[dict], dlcs: list[dict]
) -> str | None:
    for group in (editions, bundles, dlcs):
        for option in group:
            if option.get("is_giftable"):
                return str(option["option_key"])
    for group in (editions, bundles, dlcs):
        if group:
            return str(group[0]["option_key"])
    return None


def _build_bundle_option_from_po(
    po: dict,
    *,
    parent_app_id: int | None,
    fallback_name: str,
    image_url: str | None,
    included_items: list[dict] | None = None,
) -> dict | None:
    bundle_id = _as_int(po.get("bundleid"))
    if bundle_id is None or bundle_id <= 0:
        return None
    price = _browse_purchase_option_price(po)
    final_cents = (price or {}).get("final_cents")
    if price is None or final_cents is None or final_cents <= 0:
        return None
    must_as_set = bool(po.get("must_purchase_as_set"))
    bundle_type = "must_purchase_together" if must_as_set else "complete_the_set"
    option_kind = "bundle_mpt" if must_as_set else "bundle_cts"
    name = str(po.get("purchase_option_name") or fallback_name).strip() or f"Bundle {bundle_id}"
    return {
        "option_key": f"bundle:{bundle_id}",
        "item_type": "bundle",
        "option_kind": option_kind,
        "package_id": None,
        "bundle_id": bundle_id,
        "target_app_id": None,
        "parent_app_id": parent_app_id,
        "name": name,
        "image_url": image_url,
        "price": price,
        "is_giftable": bool(po.get("user_can_purchase_as_gift", True)),
        "requires_base_game": False,
        "requires_recipient_quote": True,
        "bundle_type": bundle_type,
        "bundle_discount_pct": _as_int(po.get("bundle_discount_pct")),
        "included_items": list(included_items or []),
    }


def _load_store_page_sources(
    app_id: int,
) -> tuple[list[dict], dict | None, SteamServiceError | None]:
    browse_error: SteamServiceError | None = None
    browse_items: list[dict] = []

    def _load_browse() -> list[dict]:
        return fetch_store_browse_items(
            [{"appid": app_id}],
            include_basic_info=True,
            include_assets=True,
            include_all_purchase_options=True,
            include_included_items=True,
            include_release=True,
        )

    def _load_details() -> dict | None:
        from app import steam_store_cache

        try:
            return steam_store_cache.get_game_details(app_id)
        except SteamServiceError:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        browse_future = pool.submit(_load_browse)
        details_future = pool.submit(_load_details)
        try:
            browse_items = browse_future.result()
        except SteamServiceError as exc:
            browse_error = exc
        details = details_future.result()
    return browse_items, details, browse_error


def _select_main_store_item(
    browse_items: list[dict],
    details: dict | None,
    app_id: int,
    browse_error: SteamServiceError | None,
) -> dict | None:
    main_item = next(
        (item for item in browse_items if _as_int(item.get("appid")) == app_id),
        browse_items[0] if browse_items else None,
    )
    if main_item is None and details is None:
        if browse_error is not None:
            raise browse_error
        raise SteamServiceError(
            "Steam game details are not available for this app",
            status_code=404,
            code="app_unavailable",
        )
    if main_item is not None and not main_item.get("name") and not main_item.get("purchase_options") and details is None:
        raise SteamServiceError(
            "Steam game details are not available for this app",
            status_code=404,
            code="app_unavailable",
        )
    return main_item


def _build_edition_and_bundle_options(
    *,
    main_item: dict | None,
    details: dict | None,
    app_id: int,
    main_name: str,
    main_header_image: str | None,
    is_direct_dlc: bool,
    direct_parent_app_id: int | None,
) -> tuple[list[dict], list[dict], list[int], set[int]]:
    editions: list[dict] = []
    bundles: list[dict] = []
    edition_package_ids: set[int] = set()
    seen_bundle_ids: set[int] = set()
    bundle_ids_to_fetch: list[int] = []

    raw_purchase_options = (
        main_item.get("purchase_options") if main_item else None
    ) or []
    if not raw_purchase_options and main_item and isinstance(main_item.get("best_purchase_option"), dict):
        raw_purchase_options = [main_item["best_purchase_option"]]

    for po in raw_purchase_options:
        if not isinstance(po, dict):
            continue
        pkg_id = _as_int(po.get("packageid"))
        bnd_id = _as_int(po.get("bundleid"))
        if pkg_id is not None and pkg_id > 0:
            if pkg_id in edition_package_ids:
                continue
            price = _browse_purchase_option_price(po)
            final_cents = (price or {}).get("final_cents")
            if price is None or final_cents is None or final_cents <= 0:
                continue
            edition_package_ids.add(pkg_id)
            option_name = str(po.get("purchase_option_name") or main_name).strip() or main_name
            editions.append(
                {
                    "option_key": f"package:{pkg_id}",
                    "item_type": "package",
                    "option_kind": "dlc" if is_direct_dlc else "game_edition",
                    "package_id": pkg_id,
                    "bundle_id": None,
                    "target_app_id": app_id,
                    "parent_app_id": direct_parent_app_id,
                    "name": option_name,
                    "image_url": main_header_image,
                    "price": price,
                    "is_giftable": bool(po.get("user_can_purchase_as_gift", True)),
                    "requires_base_game": is_direct_dlc,
                    "requires_recipient_quote": False,
                    "bundle_type": None,
                    "bundle_discount_pct": None,
                    "included_items": [],
                }
            )
        elif bnd_id is not None and bnd_id > 0:
            if bnd_id in seen_bundle_ids:
                continue
            bundle_option = _build_bundle_option_from_po(
                po,
                parent_app_id=app_id,
                fallback_name=main_name,
                image_url=main_header_image,
            )
            if bundle_option is not None:
                seen_bundle_ids.add(bnd_id)
                bundle_ids_to_fetch.append(bnd_id)
                bundles.append(bundle_option)

    # 若 IStoreBrowseService 未返回选项但 appdetails 有价格与 package，则做兜底回退。
    if not editions and not bundles and details and not details.get("is_free") and details.get("price"):
        fallback_pkgs = details.get("packages") or []
        if fallback_pkgs:
            pkg_id = _as_int(fallback_pkgs[0].get("package_id"))
            if pkg_id is not None and pkg_id > 0:
                edition_package_ids.add(pkg_id)
                editions.append(
                    {
                        "option_key": f"package:{pkg_id}",
                        "item_type": "package",
                        "option_kind": "dlc" if is_direct_dlc else "game_edition",
                        "package_id": pkg_id,
                        "bundle_id": None,
                        "target_app_id": app_id,
                        "parent_app_id": direct_parent_app_id,
                        "name": main_name,
                        "image_url": main_header_image,
                        "price": details["price"],
                        "is_giftable": True,
                        "requires_base_game": is_direct_dlc,
                        "requires_recipient_quote": False,
                        "bundle_type": None,
                        "bundle_discount_pct": None,
                        "included_items": [],
                    }
                )
    return editions, bundles, bundle_ids_to_fetch, edition_package_ids


def _load_dlc_and_bundle_browse(
    dlc_ids: list[int],
    bundle_ids_to_fetch: list[int],
) -> tuple[list[dict], list[dict]]:
    dlc_browse_items: list[dict] = []
    bundle_browse_items: list[dict] = []
    if not dlc_ids and not bundle_ids_to_fetch:
        return dlc_browse_items, bundle_browse_items

    def _load_dlcs() -> list[dict]:
        if not dlc_ids:
            return []
        try:
            return fetch_store_browse_items(
                [{"appid": d} for d in dlc_ids],
                include_basic_info=True,
                include_assets=True,
                include_all_purchase_options=True,
                include_included_items=False,
                include_release=False,
            )
        except SteamServiceError:
            return []

    def _load_bundles() -> list[dict]:
        if not bundle_ids_to_fetch:
            return []
        try:
            return fetch_store_browse_items(
                [{"bundleid": b} for b in bundle_ids_to_fetch],
                include_basic_info=True,
                include_assets=True,
                include_all_purchase_options=True,
                include_included_items=True,
                include_release=False,
                included_data_request={"include_basic_info": True},
            )
        except SteamServiceError:
            return []

    with ThreadPoolExecutor(max_workers=2) as pool:
        dlc_future = pool.submit(_load_dlcs)
        bundle_future = pool.submit(_load_bundles)
        dlc_browse_items = dlc_future.result()
        bundle_browse_items = bundle_future.result()
    return dlc_browse_items, bundle_browse_items


def _merge_bundle_details(
    bundles: list[dict],
    bundle_browse_items: list[dict],
) -> None:
    if not bundle_browse_items:
        return
    bundle_map: dict[int, dict] = {}
    for item in bundle_browse_items:
        bid = _as_int(item.get("id")) or _as_int(item.get("bundleid"))
        if bid is not None and bid > 0:
            bundle_map[bid] = item
    for bundle_option in bundles:
        bid = bundle_option.get("bundle_id")
        detail_item = bundle_map.get(bid) if bid is not None else None
        if detail_item is not None:
            bundle_option["included_items"] = _extract_browse_included_items(detail_item)
            bundle_img = _browse_item_image_url(detail_item)
            if bundle_img:
                bundle_option["image_url"] = bundle_img


def _build_dlc_options(
    dlc_ids: list[int],
    dlc_browse_items: list[dict],
    edition_package_ids: set[int],
    app_id: int,
) -> list[dict]:
    dlc_by_id: dict[int, dict] = {}
    for item in dlc_browse_items:
        did = _as_int(item.get("appid")) or _as_int(item.get("id"))
        if did is not None and did > 0:
            dlc_by_id[did] = item

    dlcs: list[dict] = []
    seen_dlc_package_ids: set[int] = set()
    ordered_dlc_ids = [d for d in dlc_ids if d in dlc_by_id] + [
        d for d in dlc_by_id if d not in dlc_ids
    ]
    for dlc_appid in ordered_dlc_ids:
        dlc_item = dlc_by_id[dlc_appid]
        if dlc_item.get("is_free") is True:
            continue
        candidates: list[dict] = []
        best_po = dlc_item.get("best_purchase_option")
        if isinstance(best_po, dict):
            candidates.append(best_po)
        for po in dlc_item.get("purchase_options") or []:
            if isinstance(po, dict):
                candidates.append(po)

        chosen_po: dict | None = None
        chosen_pkg_id: int | None = None
        chosen_price: dict | None = None
        for po in candidates:
            pkg_id = _as_int(po.get("packageid"))
            if pkg_id is None or pkg_id <= 0:
                continue
            # 排除已在主游戏版本中出现过的 packageid（如主游戏豪华版/Dark Arisen 版）。
            if pkg_id in edition_package_ids or pkg_id in seen_dlc_package_ids:
                continue
            price = _browse_purchase_option_price(po)
            final_cents = (price or {}).get("final_cents")
            if price is None or final_cents is None or final_cents <= 0:
                continue
            chosen_po = po
            chosen_pkg_id = pkg_id
            chosen_price = price
            break

        if chosen_po is None or chosen_pkg_id is None or chosen_price is None:
            continue
        seen_dlc_package_ids.add(chosen_pkg_id)
        dlc_name = (
            str(
                dlc_item.get("name")
                or chosen_po.get("purchase_option_name")
                or f"DLC {dlc_appid}"
            ).strip()
        )
        dlcs.append(
            {
                "option_key": f"package:{chosen_pkg_id}",
                "item_type": "package",
                "option_kind": "dlc",
                "package_id": chosen_pkg_id,
                "bundle_id": None,
                "target_app_id": dlc_appid,
                "parent_app_id": app_id,
                "name": dlc_name,
                "image_url": _browse_item_image_url(dlc_item),
                "price": chosen_price,
                "is_giftable": bool(chosen_po.get("user_can_purchase_as_gift", True)),
                "requires_base_game": True,
                "requires_recipient_quote": False,
                "bundle_type": None,
                "bundle_discount_pct": None,
                "included_items": [],
            }
        )
    return dlcs


def fetch_store_page_options(app_id: int) -> dict:
    """聚合 Steam 商店单页全部可购项（游戏版本 / 捆绑包 / 页内 DLC）。"""

    if app_id <= 0:
        raise SteamServiceError("Invalid app_id", status_code=400, code="invalid_app_id")

    browse_items, details, browse_error = _load_store_page_sources(app_id)
    main_item = _select_main_store_item(browse_items, details, app_id, browse_error)

    main_name = (
        str((main_item or {}).get("name") or (details or {}).get("name") or "").strip()
        or f"App {app_id}"
    )
    main_header_image = (
        (details or {}).get("header_image")
        or (_browse_item_image_url(main_item) if main_item else None)
    )
    basic_info = (
        main_item.get("basic_info")
        if main_item and isinstance(main_item.get("basic_info"), dict)
        else {}
    )
    short_description = (
        (details or {}).get("short_description")
        or basic_info.get("short_description")
        or None
    )

    is_direct_dlc = (
        (_as_int((main_item or {}).get("type")) == 4)
        or ((details or {}).get("type") == "dlc")
    )
    direct_parent_app_id = (
        (details or {}).get("fullgame_app_id") if is_direct_dlc else app_id
    )

    editions, bundles, bundle_ids_to_fetch, edition_package_ids = (
        _build_edition_and_bundle_options(
            main_item=main_item,
            details=details,
            app_id=app_id,
            main_name=main_name,
            main_header_image=main_header_image,
            is_direct_dlc=is_direct_dlc,
            direct_parent_app_id=direct_parent_app_id,
        )
    )

    dlc_ids = list((details or {}).get("dlc") or [])
    dlc_browse_items, bundle_browse_items = _load_dlc_and_bundle_browse(
        dlc_ids, bundle_ids_to_fetch
    )
    _merge_bundle_details(bundles, bundle_browse_items)
    dlcs = _build_dlc_options(dlc_ids, dlc_browse_items, edition_package_ids, app_id)

    total_options = len(editions) + len(bundles) + len(dlcs)
    default_option_key = _pick_default_option_key(editions, bundles, dlcs)
    return {
        "app_id": app_id,
        "name": main_name,
        "header_image": main_header_image,
        "short_description": short_description,
        "store_url": f"{STEAM_STORE_BASE}/app/{app_id}/",
        "is_multi_option": total_options > 1,
        "default_option_key": default_option_key,
        "preselected_option_key": None,
        "groups": {
            "editions": editions,
            "bundles": bundles,
            "dlcs": dlcs,
        },
    }


def fetch_store_entity_options(entity_type: str, entity_id: int) -> dict:
    """按解析后的实体类型（app / package / bundle）返回商店可购项目录。"""

    if entity_id <= 0:
        raise SteamServiceError(
            "Invalid Steam store link or item identifier",
            status_code=400,
            code="invalid_store_input",
        )

    if entity_type == "app":
        return fetch_store_page_options(entity_id)

    if entity_type == "package":
        items = fetch_store_browse_items(
            [{"packageid": entity_id}],
            include_basic_info=True,
            include_assets=True,
            include_all_purchase_options=True,
            include_included_items=True,
            included_data_request={"include_basic_info": True},
        )
        item = items[0] if items else None
        if not isinstance(item, dict) or not item.get("name"):
            raise SteamServiceError(
                "Steam package details are not available",
                status_code=404,
                code="package_unavailable",
            )
        included = _extract_browse_included_items(item)
        first_app_id = next(
            (entry["app_id"] for entry in included if entry.get("app_id")),
            0,
        )
        po = item.get("best_purchase_option") if isinstance(item.get("best_purchase_option"), dict) else None
        if po is None:
            for candidate in item.get("purchase_options") or []:
                if isinstance(candidate, dict) and _as_int(candidate.get("packageid")) == entity_id:
                    po = candidate
                    break
        if po is None and (item.get("purchase_options") or []):
            first_po = item["purchase_options"][0]
            if isinstance(first_po, dict):
                po = first_po
        price = _browse_purchase_option_price(po) if po else None
        name = str(item.get("name") or f"Package {entity_id}").strip()
        image_url = _browse_item_image_url(item)
        if not image_url and first_app_id:
            image_url = f"{_STORE_ASSET_CDN_BASE}steam/apps/{first_app_id}/header.jpg"
        option_key = f"package:{entity_id}"
        editions: list[dict] = []
        if price is not None and (price.get("final_cents") or 0) > 0:
            editions.append(
                {
                    "option_key": option_key,
                    "item_type": "package",
                    "option_kind": "package",
                    "package_id": entity_id,
                    "bundle_id": None,
                    "target_app_id": first_app_id or None,
                    "parent_app_id": first_app_id or None,
                    "name": str((po or {}).get("purchase_option_name") or name).strip(),
                    "image_url": image_url,
                    "price": price,
                    "is_giftable": bool((po or {}).get("user_can_purchase_as_gift", True)),
                    "requires_base_game": False,
                    "requires_recipient_quote": False,
                    "bundle_type": None,
                    "bundle_discount_pct": None,
                    "included_items": included,
                }
            )
        return {
            "app_id": first_app_id,
            "name": name,
            "header_image": image_url,
            "short_description": None,
            "store_url": f"{STEAM_STORE_BASE}/sub/{entity_id}/",
            "is_multi_option": False,
            "default_option_key": option_key if editions else None,
            "preselected_option_key": option_key if editions else None,
            "groups": {
                "editions": editions,
                "bundles": [],
                "dlcs": [],
            },
        }

    if entity_type == "bundle":
        items = fetch_store_browse_items(
            [{"bundleid": entity_id}],
            include_basic_info=True,
            include_assets=True,
            include_all_purchase_options=True,
            include_included_items=True,
            included_data_request={"include_basic_info": True},
        )
        item = items[0] if items else None
        if not isinstance(item, dict) or not item.get("name"):
            raise SteamServiceError(
                "Steam bundle details are not available",
                status_code=404,
                code="bundle_unavailable",
            )
        included = _extract_browse_included_items(item)
        first_app_id = next(
            (entry["app_id"] for entry in included if entry.get("app_id")),
            0,
        )
        po = item.get("best_purchase_option") if isinstance(item.get("best_purchase_option"), dict) else None
        if po is None:
            for candidate in item.get("purchase_options") or []:
                if isinstance(candidate, dict) and _as_int(candidate.get("bundleid")) == entity_id:
                    po = candidate
                    break
        if po is None and (item.get("purchase_options") or []):
            first_po = item["purchase_options"][0]
            if isinstance(first_po, dict):
                po = first_po
        if po is not None and _as_int(po.get("bundleid")) is None:
            po = {**po, "bundleid": entity_id}
        name = str(item.get("name") or f"Bundle {entity_id}").strip()
        image_url = _browse_item_image_url(item)
        if not image_url and first_app_id:
            image_url = f"{_STORE_ASSET_CDN_BASE}steam/apps/{first_app_id}/header.jpg"
        bundle_option = (
            _build_bundle_option_from_po(
                po,
                parent_app_id=first_app_id or None,
                fallback_name=name,
                image_url=image_url,
                included_items=included,
            )
            if po is not None
            else None
        )
        option_key = f"bundle:{entity_id}"
        bundles = [bundle_option] if bundle_option is not None else []
        return {
            "app_id": first_app_id,
            "name": name,
            "header_image": image_url,
            "short_description": None,
            "store_url": f"{STEAM_STORE_BASE}/bundle/{entity_id}/",
            "is_multi_option": False,
            "default_option_key": option_key if bundles else None,
            "preselected_option_key": option_key if bundles else None,
            "groups": {
                "editions": [],
                "bundles": bundles,
                "dlcs": [],
            },
        }

    raise SteamServiceError(
        "Invalid Steam store link or item identifier",
        status_code=400,
        code="invalid_store_input",
    )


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
            "personaname": _html_text(name_html) if name_html else None,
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
            "User-Agent": _BROWSER_USER_AGENT,
        },
        method="GET",
    )
    body, final_url = _request(request, cookie_jar=cookie_jar)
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
        "User-Agent": _BROWSER_USER_AGENT,
        "X-Requested-With": "XMLHttpRequest",
    }
    request = Request(
        url,
        data=urlencode(form).encode("utf-8"),
        headers=headers,
        method="POST",
    )

    try:
        body, final_url = _request(request, cookie_jar=cookie_jar)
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


_STORE_CURRENCY_SYMBOLS = {
    "¥": "CNY",
    "￥": "CNY",
    "$": "USD",
    "€": "EUR",
    "£": "GBP",
    "₽": "RUB",
    "₩": "KRW",
    "₹": "INR",
    "R$": "BRL",
}
_WALLET_BALANCE_RE = re.compile(
    r'id="header_wallet_balance"[^>]*>([^<]*)<', re.IGNORECASE
)
_WALLET_AMOUNT_RE = re.compile(r"\d[\d,.\s]*")


def _parse_wallet_amount(text: str) -> tuple[int | None, str | None]:
    """把账户页的余额文案拆成最小货币单位与币种。

    英文账户页使用 ``$1,234.56``；中文页可能是 ``¥ 1,234.56``。没有小数点时
    按整数元处理。无法解析时返回 ``(None, symbol)``，由调用方决定是否降级。
    """

    cleaned = unescape(text).replace("\xa0", " ").strip()
    match = _WALLET_AMOUNT_RE.search(cleaned)
    if match is None:
        return None, None

    number = match.group(0).strip().rstrip(".,")
    symbol = cleaned.replace(match.group(0), "").strip() or None
    currency = _STORE_CURRENCY_SYMBOLS.get(symbol or "", symbol)

    if "," in number and "." in number:
        # 英文格式：逗号是千分位，点是小数点。
        normalized = number.replace(",", "")
    elif "," in number:
        # 只有逗号：``1,50`` 视为小数，``1,234`` 视为千分位。
        head, _, tail = number.rpartition(",")
        normalized = f"{head}.{tail}" if len(tail) in (1, 2) else number.replace(",", "")
    else:
        normalized = number

    try:
        cents = round(float(normalized) * 100)
    except ValueError:
        return None, currency
    return cents, currency


def fetch_wallet_balance(
    session_id: str,
    login_secure: str,
    *,
    cookie_jar: CookieJar | None = None,
    timeout: float | None = None,
) -> dict:
    """读取服务账号的 Steam 钱包余额。

    Steam 没有公开的钱包余额 API，账户页顶部的 ``#header_wallet_balance`` 是
    最直接的来源。``?l=english`` 让金额格式稳定为 ``1,234.56``；币种从符号
    反推，未知符号原样返回。会话失效或页面没有余额时抛出 503，由路由降级为
    ``balance_status=unknown``，不影响其它服务账号展示。
    """

    jar = cookie_jar if cookie_jar is not None else _store_cookie_jar(session_id, login_secure)
    request = Request(
        f"{STEAM_STORE_BASE}/account/?l=english",
        headers={
            "Accept": "text/html,application/xhtml+xml",
            "Accept-Language": "en-US,en;q=0.9",
            "User-Agent": _BROWSER_USER_AGENT,
        },
        method="GET",
    )
    body, final_url = _request(request, timeout=timeout, cookie_jar=jar)
    text = body.decode("utf-8", errors="replace")

    match = _WALLET_BALANCE_RE.search(text)
    if match is None:
        # 未登录时账户页会跳转登录；区分会话失效与页面结构变化，便于排查。
        if "/login" in (final_url or ""):
            raise SteamServiceError(
                "Steam service store session is not signed in",
                status_code=503,
                code="service_session_invalid",
            )
        raise SteamServiceError(
            "Steam account page did not expose a wallet balance",
            status_code=503,
            code="wallet_balance_unavailable",
        )

    formatted = unescape(match.group(1)).replace("\xa0", " ").strip()
    if not formatted:
        raise SteamServiceError(
            "Steam account page returned an empty wallet balance",
            status_code=503,
            code="wallet_balance_unavailable",
        )

    cents, currency = _parse_wallet_amount(formatted)
    return {
        "balance_formatted": formatted,
        "balance_cents": cents,
        "balance_currency": currency,
        "has_wallet": True,
    }


def _store_cookie_jar(session_id: str, login_secure: str) -> CookieJar:
    jar = CookieJar()
    for name, value in (
        ("sessionid", session_id),
        ("steamLoginSecure", login_secure),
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


# --- 自动购买（现代 Steam 购物车 IAccountCartService + 直发礼物结账） ---
# Steam 已下线旧版 /api/getcart/ 与库存礼物副本流程；现行直发礼物流使用：
#   1. POST IAccountCartService/DeleteCart/v1/        清空服务账号购物车（1 次调用）
#   2. POST IAccountCartService/AddItemsToCart/v1/    加购并绑定收礼人（响应直接带实时价格）
#   3. POST checkout.steampowered.com/checkout/inittransaction  初始化钱包直发礼物交易
#   4. GET  checkout.steampowered.com/checkout/getfinalprice/   复核最终实扣金额与可支付状态
#   5. POST checkout.steampowered.com/checkout/finalizetransaction  完成钱包扣款并直接送出礼物
#   6. GET  store.steampowered.com/account/history/  以账户账单为权威核验交易状态（交易状态接口仅兜底）
# 调用方必须把提交后无法确认的失败视为「未完成」，保留订单与预扣，绝不自动重复扣款。

_ACCOUNT_CART_BASE = f"{STEAM_WEB_API_BASE}/IAccountCartService"
_STEAM_ID64_BASE = 76561197960265728

# Steam ECurrencyCode -> ISO 4217 币种代码（用于核对现代购物车与 getfinalprice 币种）。
_STEAM_CURRENCY_CODES: dict[int, str] = {
    1: "USD",
    2: "GBP",
    3: "EUR",
    4: "CHF",
    5: "RUB",
    6: "PLN",
    7: "BRL",
    8: "JPY",
    9: "NOK",
    10: "IDR",
    11: "MYR",
    12: "PHP",
    13: "SGD",
    14: "THB",
    15: "VND",
    16: "KRW",
    17: "TRY",
    18: "UAH",
    19: "MXN",
    20: "CAD",
    21: "AUD",
    22: "NZD",
    23: "CNY",
    24: "INR",
    25: "CLP",
    26: "PEN",
    27: "COP",
    28: "ZAR",
    29: "HKD",
    30: "TWD",
    31: "SAR",
    32: "AED",
    37: "KZT",
    38: "KWD",
    39: "QAR",
    40: "CRC",
    41: "UYU",
}


class SteamPurchaseUnconfirmed(SteamServiceError):
    """结账已提交但无法确认结果；调用方不得自动重试扣款。"""

    def __init__(
        self,
        detail: str,
        transid: str | None = None,
        *,
        finalize_payload: dict | None = None,
        status_payload: dict | None = None,
        billing_result: dict | None = None,
    ) -> None:
        super().__init__(detail, status_code=502, code="purchase_unconfirmed")
        self.transid = transid
        self.finalize_payload = (
            dict(finalize_payload) if isinstance(finalize_payload, dict) else None
        )
        self.status_payload = (
            dict(status_payload) if isinstance(status_payload, dict) else None
        )
        self.billing_result = (
            dict(billing_result) if isinstance(billing_result, dict) else None
        )


class SteamPurchaseNotCharged(SteamServiceError):
    """已执行一次结账提交，且经 Steam 账户账单核验确认未发生扣款。"""

    def __init__(
        self,
        detail: str,
        transid: str | None = None,
        *,
        finalize_payload: dict | None = None,
        billing_result: dict | None = None,
        code: str = "purchase_not_charged",
    ) -> None:
        super().__init__(detail, status_code=502, code=code)
        self.transid = transid
        self.finalize_payload = (
            dict(finalize_payload) if isinstance(finalize_payload, dict) else None
        )
        self.billing_result = (
            dict(billing_result) if isinstance(billing_result, dict) else None
        )


def _success_flag(value: object) -> bool:
    if isinstance(value, bool):
        return value
    try:
        return int(value) == 1
    except (TypeError, ValueError):
        return False


def _currency_code_to_iso(value: object) -> str | None:
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return None
        if stripped.isdigit():
            return _STEAM_CURRENCY_CODES.get(int(stripped))
        return stripped.upper()
    code = _as_int(value)
    if code is None:
        return None
    return _STEAM_CURRENCY_CODES.get(code)


def _steam_id64_to_account_id(steam_id: str) -> int:
    raw = str(steam_id or "").strip()
    if not is_valid_steam_id64(raw):
        raise SteamServiceError(
            "Invalid recipient SteamID64", status_code=400, code="invalid_recipient"
        )
    account_id = int(raw) - _STEAM_ID64_BASE
    if account_id <= 0:
        raise SteamServiceError(
            "Invalid recipient SteamID64", status_code=400, code="invalid_recipient"
        )
    return account_id


# Steam 结账返回的常见结果码；未收录的保留数字，便于人工对照。
_PURCHASE_RESULT_MESSAGES = {
    2: "Steam rejected the checkout because the account data is incomplete",
    4: "The Steam store session has expired; update the service account cookies",
    9: "A gift copy for this game already exists for the recipient",
    10: "Steam does not allow this game to be purchased as a gift",
    13: "The Steam wallet currency does not match the game price",
    14: "The Steam wallet country does not support this purchase",
    24: "Recipient does not own the required base game for this DLC",
    25: "Steam wallet country mismatch; the gift cannot be purchased in this region",
    26: "The Steam wallet balance is not enough to complete the purchase",
    53: "Steam temporarily rate-limited this service account due to too many recent purchase attempts; try again later or switch service accounts",
    70: "Recipient already owns this item or part of this bundle",
    73: "Steam rejected the gift checkout parameters or currency",
}


def _purchase_detail(payload: dict, fallback: str) -> str:
    text = payload.get("specificerrortext") or payload.get("error")
    if isinstance(text, str) and text.strip():
        cleaned = _html_text(text)
        if cleaned:
            return cleaned
    detail = _as_int(payload.get("purchaseresultdetail"))
    if detail is not None and detail != 0:
        return _PURCHASE_RESULT_MESSAGES.get(
            detail, f"{fallback} (Steam result {detail})"
        )
    return fallback


def _classify_checkout_error(
    payload: dict, fallback: str, *, default_code: str = "purchase_init_failed"
) -> SteamServiceError:
    """将 Steam checkout 错误码分类为语义化的 SteamServiceError（透传 detail=24/70/10/26/53）。"""

    detail_code = _as_int(payload.get("purchaseresultdetail"))
    if detail_code == 24:
        required_app_id = _as_int(payload.get("appcausingerror"))
        params: dict[str, object] | None = (
            {"required_app_id": required_app_id}
            if required_app_id is not None and required_app_id > 0
            else None
        )
        return SteamServiceError(
            _PURCHASE_RESULT_MESSAGES[24],
            status_code=409,
            code="missing_base_game",
            params=params,
        )
    if detail_code == 70:
        return SteamServiceError(
            _PURCHASE_RESULT_MESSAGES[70],
            status_code=409,
            code="recipient_already_owns",
        )
    if detail_code == 10:
        return SteamServiceError(
            _PURCHASE_RESULT_MESSAGES[10],
            status_code=409,
            code="not_giftable",
        )
    if detail_code == 26:
        return SteamServiceError(
            _PURCHASE_RESULT_MESSAGES[26],
            status_code=409,
            code="insufficient_balance",
        )
    if detail_code == 53:
        return SteamServiceError(
            _PURCHASE_RESULT_MESSAGES[53],
            status_code=429,
            code="steam_purchase_rate_limited",
        )
    return SteamServiceError(
        _purchase_detail(payload, fallback),
        status_code=502,
        code=default_code,
    )


def _money_to_cents(value: object) -> int | None:
    """解析 Steam 结账金额为最小货币单位（分）。

    ``checkout/getfinalprice`` 返回的 ``total`` / ``base`` / ``steamAccountTotal``
    本身就是整型分（如 ``3500`` 或 ``"3500"``）；仅在字符串包含小数点（如 ``"35.00"``）
    时才按主货币单位乘以 100。
    """

    if value in (None, "", 0, "0", False):
        return 0
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    text = str(value).strip().replace(",", "")
    if not text:
        return 0
    try:
        if "." in text:
            return int(round(float(text) * 100))
        return int(text)
    except (TypeError, ValueError):
        return None


def _quoted_total_cents(payload: dict) -> int | None:
    """优先取 Steam 返回的 ``total`` / ``steamAccountTotal``，否则按分项求和。"""

    for direct_key in ("total", "steamAccountTotal"):
        if direct_key in payload and payload.get(direct_key) not in (None, ""):
            parsed = _money_to_cents(payload.get(direct_key))
            if parsed is not None:
                return parsed

    parts = [
        _money_to_cents(payload.get(key))
        for key in ("base", "tax", "shipping", "importfee", "recyclingfee")
    ]
    if any(part is None for part in parts):
        return None
    discount = _money_to_cents(payload.get("discount"))
    if discount is None:
        return None
    return sum(parts) - discount


def _purchase_request_json(
    url: str,
    *,
    method: str = "POST",
    form: dict[str, object] | None = None,
    params: dict[str, object] | None = None,
    jar: CookieJar,
    timeout: float | None = None,
    idempotent: bool | None = None,
) -> dict:
    """带结账/商店 CookieJar 的 JSON 请求；登录跳转与非 JSON 响应统一视为失败。

    所有 POST 结账请求（inittransaction / finalizetransaction）默认 ``idempotent=False``，
    严禁底层 HTTP 连接池在断连时透明重发。
    """

    host = urlparse(url).hostname or _STORE_HOST
    headers = {
        "Accept": "application/json, text/javascript, */*; q=0.01",
        "Accept-Language": "en-US,en;q=0.9,zh-CN;q=0.8",
        "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
        "Origin": f"https://{host}",
        "Referer": f"https://{host}/checkout/?accountcart=1"
        if host == urlparse(_STEAM_CHECKOUT_BASE).hostname
        else f"{STEAM_STORE_BASE}/",
        "X-Requested-With": "XMLHttpRequest",
        "User-Agent": _BROWSER_USER_AGENT,
    }
    data = urlencode(form, encoding="utf-8").encode("utf-8") if form is not None else None
    request = Request(
        _build_url(url, params),
        data=data,
        headers=headers,
        method=method,
    )
    effective_idempotent = (
        idempotent if idempotent is not None else (method.upper() in ("GET", "HEAD"))
    )
    body, final_url = _request(
        request,
        timeout=timeout,
        cookie_jar=jar,
        idempotent=effective_idempotent,
    )
    if "/login" in (final_url or "") or "login.steampowered.com" in (final_url or ""):
        raise SteamServiceError(
            "Steam store session is invalid or expired; update the service account cookies",
            status_code=502,
            code="service_session_invalid",
        )
    text = body.decode("utf-8", errors="replace")
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise SteamServiceError(
            "Steam checkout returned a non-JSON response",
            status_code=502,
            code="checkout_invalid_response",
        ) from exc
    if not isinstance(payload, dict):
        raise SteamServiceError(
            "Steam checkout returned an unexpected response",
            status_code=502,
            code="checkout_invalid_response",
        )
    return payload


def _account_cart_post(
    endpoint: str,
    access_token: str,
    input_obj: dict[str, object] | None = None,
    *,
    timeout: float | None = None,
    idempotent: bool = False,
) -> dict:
    """调用 Steam 现代账户购物车接口 ``IAccountCartService/<endpoint>/v1/``。"""

    form: dict[str, object] = {"access_token": access_token}
    if input_obj is not None:
        form["input_json"] = json.dumps(
            input_obj, ensure_ascii=False, separators=(",", ":")
        )
    request = Request(
        f"{_ACCOUNT_CART_BASE}/{endpoint}/v1/",
        data=urlencode(form, encoding="utf-8").encode("utf-8"),
        headers={
            "Accept": "application/json",
            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
            "User-Agent": _BROWSER_USER_AGENT,
        },
        method="POST",
    )
    raw, _ = _request(
        request,
        timeout=timeout or STEAM_HTTP_TIMEOUT_SECONDS,
        idempotent=idempotent,
    )
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SteamServiceError(
            "Steam account cart returned an invalid JSON response",
            status_code=502,
            code="checkout_invalid_response",
        ) from exc
    if not isinstance(payload, dict):
        raise SteamServiceError(
            "Steam account cart returned an unexpected response",
            status_code=502,
            code="checkout_invalid_response",
        )
    response = payload.get("response")
    return response if isinstance(response, dict) else {}


def delete_account_cart(
    access_token: str, *, timeout: float | None = None
) -> None:
    """清空服务账号的现代 Steam 账户购物车（单次 WebAPI 调用）。"""

    _account_cart_post("DeleteCart", access_token, timeout=timeout)


def add_gift_to_account_cart(
    access_token: str,
    *,
    package_id: int | None = None,
    bundle_id: int | None = None,
    recipient_steam_id: str,
    recipient_name: str | None = None,
    country: str = "CN",
    timeout: float | None = None,
) -> dict:
    """向现代账户购物车加入一份指定收礼人的礼物项，并返回最新购物车快照。"""

    if package_id is None and bundle_id is None:
        raise SteamServiceError(
            "Automatic purchase requires a package_id or bundle_id",
            status_code=400,
            code="purchase_item_required",
        )
    account_id_giftee = _steam_id64_to_account_id(recipient_steam_id)
    item: dict[str, object] = {
        "flags": {"is_gift": True},
        "gift_info": {
            "accountid_giftee": account_id_giftee,
            "gift_message": {
                "gifteename": (recipient_name or "").strip(),
                "message": "",
                "sentiment": "",
                "signature": "",
            },
        },
    }
    if package_id is not None:
        item["packageid"] = package_id
    if bundle_id is not None:
        item["bundleid"] = bundle_id

    response = _account_cart_post(
        "AddItemsToCart",
        access_token,
        {
            "user_country": country,
            "items": [item],
        },
        timeout=timeout,
    )
    cart = response.get("cart")
    return cart if isinstance(cart, dict) else {}


def _jar_checkout_session_id(jar: CookieJar) -> str | None:
    checkout_host = urlparse(_STEAM_CHECKOUT_BASE).hostname or "checkout.steampowered.com"
    for cookie in jar:
        if (
            cookie.name == "sessionid"
            and (cookie.domain or "").lower().lstrip(".") == checkout_host
            and cookie.value
        ):
            return cookie.value
    return None


def _bootstrap_checkout_session(
    jar: CookieJar, *, timeout: float | None = None
) -> str:
    """访问 checkout/?accountcart=1 刷新 checkout 域 Cookie 并提取 sessionid。"""

    _, final_url = request_text_get_with_jar(
        f"{_STEAM_CHECKOUT_BASE}/checkout/?accountcart=1",
        jar,
        headers={"Referer": f"{STEAM_STORE_BASE}/cart/"},
        timeout=timeout,
    )
    lowered = (final_url or "").lower()
    if "/login/" in lowered or "login.steampowered.com" in lowered:
        raise SteamServiceError(
            "Steam checkout session is invalid or expired; update the service account cookies",
            status_code=502,
            code="service_session_invalid",
        )
    sid = _jar_checkout_session_id(jar)
    if not sid:
        raise SteamServiceError(
            "Steam checkout did not issue a sessionid; update the service account cookies",
            status_code=502,
            code="service_session_invalid",
        )
    return sid


def _extract_quoted_packages(price_payload: dict) -> list[dict]:
    """从 getfinalprice 的 alllineitems/lineitems 提取本次将实际补齐的子包清单。"""

    raw_items = price_payload.get("alllineitems") or price_payload.get("lineitems") or []
    if not isinstance(raw_items, list):
        return []
    packages: list[dict] = []
    seen: set[int] = set()
    for line in raw_items:
        if not isinstance(line, dict):
            continue
        pkg_id = _as_int(line.get("packageid"))
        if pkg_id is None or pkg_id <= 0 or pkg_id in seen:
            continue
        seen.add(pkg_id)
        base_cents = _money_to_cents(line.get("base")) or 0
        discount_cents = _money_to_cents(line.get("discount")) or 0
        packages.append(
            {
                "package_id": pkg_id,
                "base_cents": base_cents,
                "discount_cents": discount_cents,
                "final_cents": max(0, base_cents - discount_cents),
            }
        )
    return packages


_ACCOUNT_HISTORY_URL = f"{STEAM_STORE_BASE}/account/history/?l=english"
_HISTORY_ROW_RE = re.compile(
    r'<tr\b[^>]*class="[^"]*\bwallet_table_row\b[^"]*"[^>]*>.*?</tr>',
    re.IGNORECASE | re.DOTALL,
)
_HISTORY_TRANSID_RE = re.compile(r"transid=(\d+)", re.IGNORECASE)
_HISTORY_RECIPIENT_RE = re.compile(
    r"steamcommunity\.com/profiles/(\d{17})", re.IGNORECASE
)
_HISTORY_SIGNED_MONEY_RE = re.compile(r"([+-])?\s*[^\d+-]*(\d[\d,]*(?:\.\d{1,2})?)")


def _extract_history_cell(row_html: str, class_token: str) -> tuple[str, str]:
    """抽取账单行中指定 class 的 <td>，返回 ``(class_attr, inner_html)``。"""

    match = re.search(
        rf'<td\b[^>]*class="([^"]*\b{re.escape(class_token)}\b[^"]*)"[^>]*>(.*?)</td>',
        row_html,
        re.IGNORECASE | re.DOTALL,
    )
    if not match:
        return "", ""
    return match.group(1), match.group(2)


def _parse_signed_money_cents(text: str | None) -> int | None:
    """解析 Steam 账单中的带符号金额文本（如 '-¥ 228.00' -> -22800，'+¥ 69.00' -> 6900）。"""

    if not text:
        return None
    cleaned = _html_text(text) or ""
    if not cleaned:
        return None
    match = _HISTORY_SIGNED_MONEY_RE.search(cleaned)
    if not match:
        return None
    sign = -1 if match.group(1) == "-" else 1
    number_str = match.group(2).replace(",", "")
    if "." in number_str:
        cents = _money_to_cents(number_str)
    else:
        try:
            cents = int(number_str) * 100
        except ValueError:
            cents = None
    if cents is None:
        return None
    return sign * cents


def parse_account_purchase_history(html: str) -> tuple[list[dict[str, object]], bool]:
    """解析 Steam 商店账户账单页（``/account/history/?l=english``）。

    返回 ``(entries, table_found)``。``table_found`` 表示页面确实是有效的账单页
    （用于区分「有效账单里查无此交易」与「抓到了登录页/错误页」）。
    """

    if not html:
        return [], False
    rows = _HISTORY_ROW_RE.findall(html)
    table_found = bool(rows) or ("wallet_history_table" in html)
    entries: list[dict[str, object]] = []

    for row_html in rows:
        transid_match = _HISTORY_TRANSID_RE.search(row_html)
        transid = transid_match.group(1) if transid_match else None

        _, date_inner = _extract_history_cell(row_html, "wht_date")
        items_cls, items_inner = _extract_history_cell(row_html, "wht_items")
        type_cls, type_inner = _extract_history_cell(row_html, "wht_type")
        total_cls, total_inner = _extract_history_cell(row_html, "wht_total")
        _, change_inner = _extract_history_cell(row_html, "wht_wallet_change")
        _, balance_inner = _extract_history_cell(row_html, "wht_wallet_balance")

        first_item_div = re.search(r"<div\b[^>]*>(.*?)</div>", items_inner, re.IGNORECASE | re.DOTALL)
        item_title = (
            (_html_text(first_item_div.group(1)) or "")
            if first_item_div
            else (_html_text(items_inner) or "")
        )
        recipient_match = _HISTORY_RECIPIENT_RE.search(items_inner)
        recipient_steam_id = recipient_match.group(1) if recipient_match else None

        type_divs = re.findall(r"<div\b[^>]*>(.*?)</div>", type_inner, re.IGNORECASE | re.DOTALL)
        type_text = (_html_text(type_divs[0]) or "") if type_divs else (_html_text(type_inner) or "")
        payment_match = re.search(
            r'<div\b[^>]*class="[^"]*wth_payment[^"]*"[^>]*>(.*?)</div>',
            type_inner,
            re.IGNORECASE | re.DOTALL,
        )
        payment_text = (_html_text(payment_match.group(1)) or "") if payment_match else ""

        total_text = _html_text(total_inner) or ""
        wallet_change_text = _html_text(change_inner) or ""
        wallet_balance_text = _html_text(balance_inner) or ""
        wallet_change_cents = _parse_signed_money_cents(wallet_change_text)
        total_cents = _parse_signed_money_cents(total_text)
        if total_cents is not None:
            total_cents = abs(total_cents)

        status_divs = re.findall(
            r'<div\b[^>]*class="[^"]*(?:wth_status|wht_status|wth_item_refunded)[^"]*"[^>]*>(.*?)</div>',
            row_html,
            re.IGNORECASE | re.DOTALL,
        )
        status_texts = [_html_text(s) or "" for s in status_divs]
        status_tokens = " ".join(
            [type_text, payment_text, total_text] + status_texts
        ).lower()
        cls_tokens = f"{items_cls} {type_cls} {total_cls}".lower()

        is_refund_row = (
            type_text.strip().lower() == "refund"
            or "wallet credit" in payment_text.lower()
        )
        is_refunded_mark = (
            "wht_refunded" in cls_tokens
            or "wht_item_refunded" in cls_tokens
            or any("refund" in s.lower() for s in status_texts)
        )
        is_failed = any(
            word in status_tokens for word in ("failed", "canceled", "cancelled", "declined")
        )
        is_pending = any(word in status_tokens for word in ("pending", "processing"))
        is_gift = (
            "gift" in type_text.lower()
            or "gift sent to" in (_html_text(items_inner) or "").lower()
        )
        is_charged_purchase = (
            not is_refund_row
            and not is_failed
            and not is_pending
            and (
                (wallet_change_cents is not None and wallet_change_cents < 0)
                or "purchase" in type_text.lower()
            )
        )

        entries.append(
            {
                "transid": transid,
                "date": _html_text(date_inner) or "",
                "item_title": item_title,
                "recipient_steam_id": recipient_steam_id,
                "type": type_text,
                "payment": payment_text,
                "total_text": total_text,
                "total_cents": total_cents,
                "wallet_change_text": wallet_change_text,
                "wallet_change_cents": wallet_change_cents,
                "wallet_balance_text": wallet_balance_text,
                "is_gift": is_gift,
                "is_refund_row": is_refund_row,
                "is_refunded_mark": is_refunded_mark,
                "is_failed": is_failed,
                "is_pending": is_pending,
                "is_charged_purchase": is_charged_purchase,
            }
        )
    return entries, table_found


def fetch_account_purchase_history(
    cookie_jar: CookieJar, *, timeout: float = 15.0
) -> tuple[list[dict[str, object]], bool, str | None]:
    """拉取服务账号的 Steam 商店账单页并解析。

    返回 ``(entries, table_found, error_detail)``；绝不抛出异常掩盖外层流程。
    """

    try:
        html, final_url = request_text_get_with_jar(
            _ACCOUNT_HISTORY_URL,
            cookie_jar,
            headers={"Referer": f"{STEAM_STORE_BASE}/account/"},
            timeout=timeout,
        )
    except SteamServiceError as exc:
        return (
            [],
            False,
            f"http={exc.upstream_status or exc.status_code} detail={exc.detail}",
        )
    except Exception as exc:  # noqa: BLE001
        return [], False, f"{type(exc).__name__}: {exc}"

    lowered_url = (final_url or "").lower()
    if "/login" in lowered_url or "login.steampowered.com" in lowered_url:
        return [], False, "redirected_to_login"

    entries, table_found = parse_account_purchase_history(html)
    if not table_found:
        return [], False, "history_table_missing"
    return entries, True, None


def lookup_transaction_in_account_history(
    transid: str,
    *,
    cookie_jar: CookieJar,
    timeout: float = 15.0,
) -> dict[str, object]:
    """以 Steam 账户账单为权威账本，按 ``transid`` 确认该笔交易的真实执行状态。

    可能返回的 ``state``：
    - ``charged``：账单中存在该 ``transid`` 的有效扣款购买记录（礼物已送出）
    - ``refunded``：账单中该 ``transid`` 已退款
    - ``failed``：账单中明确标注该 ``transid`` 失败/取消（未扣款）
    - ``pending``：账单中标注该 ``transid`` 处理中
    - ``not_found``：成功读取到有效账单页，但其中不存在该 ``transid``
    - ``unavailable``：账单页读取失败（网络异常/会话过期/页面结构异常）
    """

    clean_transid = str(transid or "").strip()
    entries, table_found, error_detail = fetch_account_purchase_history(
        cookie_jar, timeout=timeout
    )
    if not table_found:
        return {
            "state": "unavailable",
            "transid": clean_transid,
            "error": error_detail,
            "row_count": 0,
        }

    matches = [entry for entry in entries if entry.get("transid") == clean_transid]
    if not matches:
        return {
            "state": "not_found",
            "transid": clean_transid,
            "row_count": len(entries),
        }

    refund_match = next(
        (m for m in matches if m.get("is_refund_row") or m.get("is_refunded_mark")),
        None,
    )
    if refund_match is not None:
        return {
            "state": "refunded",
            "transid": clean_transid,
            "matched_rows": len(matches),
            "entry": refund_match,
        }

    charged_match = next((m for m in matches if m.get("is_charged_purchase")), None)
    if charged_match is not None:
        return {
            "state": "charged",
            "transid": clean_transid,
            "matched_rows": len(matches),
            "entry": charged_match,
        }

    failed_match = next((m for m in matches if m.get("is_failed")), None)
    if failed_match is not None:
        return {
            "state": "failed",
            "transid": clean_transid,
            "matched_rows": len(matches),
            "entry": failed_match,
        }

    pending_match = next((m for m in matches if m.get("is_pending")), None)
    if pending_match is not None:
        return {
            "state": "pending",
            "transid": clean_transid,
            "matched_rows": len(matches),
            "entry": pending_match,
        }

    return {
        "state": "unknown",
        "transid": clean_transid,
        "matched_rows": len(matches),
        "entry": matches[0],
    }


def _summarize_checkout_payload(payload: dict | None) -> dict[str, object] | None:
    """抽取结账/交易状态响应中的关键审计字段，保留第一现场且避免敏感凭据泄露。"""

    if not isinstance(payload, dict):
        return None
    summary: dict[str, object] = {}
    for key in (
        "success",
        "purchaseresultdetail",
        "transid",
        "specificerrortext",
        "error",
        "appcausingerror",
        "strError",
        "status",
    ):
        if key not in payload:
            continue
        value = payload.get(key)
        if isinstance(value, str):
            summary[key] = _html_text(value)[:300]
        elif isinstance(value, (int, float, bool)) or value is None:
            summary[key] = value
        else:
            summary[key] = str(value)[:200]
    return summary


def _is_transaction_completed(status_payload: dict | None) -> bool:
    """仅当 Steam 交易状态接口明确返回 success=1 且 purchaseresultdetail=0/None 时判为已完成。"""

    if not isinstance(status_payload, dict):
        return False
    return _success_flag(status_payload.get("success")) and _as_int(
        status_payload.get("purchaseresultdetail")
    ) in (0, None)


def _query_transaction_status(
    transid: str,
    *,
    jar: CookieJar,
    country: str,
    language: str,
    timeout: float,
) -> tuple[dict | None, str | None, str | None]:
    """权威查询 Steam 结账交易状态，优先走 checkout 域（避免 store /api 返回 403）。

    返回 ``(payload, endpoint_url, error_detail)``。
    """

    candidates = (
        (
            f"{_STEAM_CHECKOUT_BASE}/checkout/gettransactionstatus/",
            {"count": 1, "transid": transid, "cc": country, "l": language},
        ),
        (
            f"{STEAM_STORE_BASE}/api/gettransactionstatus/",
            {"cc": country, "l": language, "transid": transid},
        ),
    )
    last_error: str | None = None
    last_url: str | None = None
    for url, params in candidates:
        last_url = url
        try:
            payload = _purchase_request_json(
                url,
                method="GET",
                params=params,
                jar=jar,
                timeout=timeout,
            )
            return payload, url, None
        except SteamServiceError as exc:
            last_error = f"http={exc.upstream_status or exc.status_code} detail={exc.detail}"
            # 仅当端点明确不支持（404/405）时回落到旧 store 入口；403 也尝试一次兼容路径。
            if exc.upstream_status in (403, 404, 405):
                continue
            break
    return None, last_url, last_error


@dataclass(frozen=True)
class _CartQuote:
    total_cents: int | None
    currency: str | None
    cart_subtotal_cents: int | None


@dataclass(frozen=True)
class _FinalPriceQuote:
    total_cents: int | None
    base_cents: int | None
    discount_cents: int | None
    currency: str | None
    formatted_total: str | None
    quoted_packages: list[dict]


@dataclass(frozen=True)
class _PurchaseResultContext:
    transid: str
    total_cents: int | None
    base_cents: int | None
    discount_cents: int | None
    currency: str | None
    formatted_total: str | None
    cart_subtotal_cents: int | None
    quoted_packages: list[dict]


_UNSET = object()


def _validate_purchase_request(
    *,
    package_id: int | None,
    bundle_id: int | None,
    access_token: str,
    expected_cents: int | None,
    allow_price_discovery: bool,
    dry_run: bool,
) -> bool:
    if (package_id is None) == (bundle_id is None):
        raise SteamServiceError(
            "Automatic purchase requires exactly one of package_id or bundle_id",
            status_code=400,
            code="purchase_item_required",
        )
    if allow_price_discovery:
        # 试算模式绝对不允许进入最终扣款。
        dry_run = True
    elif expected_cents is None:
        raise SteamServiceError(
            "Automatic purchase requires the order price",
            status_code=409,
            code="purchase_price_required",
        )
    if not access_token:
        raise SteamServiceError(
            "Steam store webapi token is required for account cart checkout",
            status_code=502,
            code="service_session_invalid",
        )
    return dry_run


def _prepare_gift_cart(
    *,
    package_id: int | None,
    bundle_id: int | None,
    recipient_steam_id: str,
    recipient_name: str,
    country: str,
    expected_cents: int | None,
    expected_currency: str | None,
    allow_price_discovery: bool,
    run_cart_call: Callable[[Callable[[str], object]], object],
    remaining: Callable[[], float],
    timeout_error: Callable[[], SteamServiceError],
    mark_cart_dirty: Callable[[], None],
) -> _CartQuote:
    """清空购物车、加入礼物项并按加购响应做价格/币种初检。"""

    run_cart_call(lambda tok: delete_account_cart(tok, timeout=remaining()))
    cart = run_cart_call(
        lambda tok: add_gift_to_account_cart(
            tok,
            package_id=package_id,
            bundle_id=bundle_id,
            recipient_steam_id=recipient_steam_id,
            recipient_name=recipient_name,
            country=country,
            timeout=remaining(),
        )
    )
    mark_cart_dirty()
    if not isinstance(cart, dict):
        raise SteamServiceError(
            "Steam could not add the game to the account cart",
            status_code=502,
            code="purchase_add_failed",
        )

    line_items = cart.get("line_items") or []
    if package_id is not None:
        entry = next(
            (
                item
                for item in line_items
                if isinstance(item, dict)
                and _as_int(item.get("packageid")) == package_id
            ),
            None,
        )
    else:
        entry = next(
            (
                item
                for item in line_items
                if isinstance(item, dict)
                and _as_int(item.get("bundleid")) == bundle_id
            ),
            None,
        )
    if entry is None or entry.get("is_valid") is False:
        raise SteamServiceError(
            "Steam did not expose a valid gift item in the account cart",
            status_code=502,
            code="purchase_cart_unavailable",
        )
    flags = entry.get("flags") if isinstance(entry.get("flags"), dict) else {}
    if not flags.get("is_gift"):
        raise SteamServiceError(
            "Steam did not mark the cart item as a gift",
            status_code=502,
            code="purchase_cart_unavailable",
        )

    subtotal_block = cart.get("subtotal") if isinstance(cart.get("subtotal"), dict) else {}
    cart_subtotal_cents = _money_to_cents(subtotal_block.get("amount_in_cents"))
    price_block = (
        entry.get("price_when_added")
        if isinstance(entry.get("price_when_added"), dict)
        else subtotal_block
    )
    total_cents = _money_to_cents(price_block.get("amount_in_cents"))
    if total_cents is None:
        total_cents = cart_subtotal_cents
    currency = (
        _currency_code_to_iso(price_block.get("currency_code"))
        or _currency_code_to_iso(subtotal_block.get("currency_code"))
        or expected_currency
    )
    if not allow_price_discovery:
        assert expected_cents is not None
        # 仅在涨价时中止；若因促销或 CTS 收礼人期间新购项导致更低价格则允许继续并如实记录扣款。
        if total_cents is None or total_cents > expected_cents:
            raise SteamServiceError(
                "The Steam cart price changed; automatic purchase aborted",
                status_code=409,
                code="purchase_price_changed",
            )
        if (
            expected_currency
            and isinstance(currency, str)
            and currency.strip().upper() != expected_currency.strip().upper()
        ):
            raise SteamServiceError(
                "The Steam cart currency does not match the order",
                status_code=409,
                code="purchase_currency_changed",
            )

    if remaining() <= 1.0:
        raise timeout_error()
    return _CartQuote(
        total_cents=total_cents,
        currency=currency,
        cart_subtotal_cents=cart_subtotal_cents,
    )


def _initialize_checkout_transaction(
    *,
    country: str,
    giftee_account_id: int,
    recipient_name: str,
    load_checkout: Callable[[bool], tuple[CookieJar, str]],
    remaining: Callable[[], float],
) -> tuple[CookieJar, str, str]:
    """初始化钱包直发礼物交易；结账会话过期时强制刷新并重试一次。"""

    jar, checkout_sid = load_checkout(False)
    init_form: dict[str, object] = {
        "gidShoppingCart": -1,
        "gidReplayOfTransID": -1,
        "bUseAccountCart": 1,
        "PaymentMethod": "steamaccount",
        "Country": country,
        "bUseRemainingSteamAccount": 1,
        "bIsGift": 1,
        "GifteeAccountID": giftee_account_id,
        "GifteeName": recipient_name,
        "GiftMessage": "",
        "GiftSentiment": "",
        "GiftSignature": "",
        "abortPendingTransactions": 1,
        "sessionid": checkout_sid,
    }
    init_payload = _purchase_request_json(
        f"{_STEAM_CHECKOUT_BASE}/checkout/inittransaction",
        form=init_form,
        jar=jar,
        timeout=remaining(),
    )
    if (
        not _success_flag(init_payload.get("success"))
        and _as_int(init_payload.get("purchaseresultdetail")) in (0, None)
        and not init_payload.get("transid")
    ):
        # checkout.steampowered.com 会话可能刚过期：强制刷新一次结账域会话并重试。
        jar, checkout_sid = load_checkout(True)
        init_form["sessionid"] = checkout_sid
        init_payload = _purchase_request_json(
            f"{_STEAM_CHECKOUT_BASE}/checkout/inittransaction",
            form=init_form,
            jar=jar,
            timeout=remaining(),
        )

    transid = str(init_payload.get("transid") or "").strip()
    if not _success_flag(init_payload.get("success")) or not transid:
        raise _classify_checkout_error(
            init_payload,
            "Steam could not initialize the wallet transaction",
            default_code="purchase_init_failed",
        )
    return jar, checkout_sid, transid


def _fetch_final_price_quote(
    *,
    jar: CookieJar,
    transid: str,
    giftee_account_id: int,
    expected_cents: int | None,
    expected_currency: str | None,
    allow_price_discovery: bool,
    current_total_cents: int | None,
    current_currency: str | None,
    remaining: Callable[[], float],
) -> _FinalPriceQuote:
    """获取权威结账报价并校验支付方式、币种、收礼人身份与最终总价。"""

    price_payload = _purchase_request_json(
        f"{_STEAM_CHECKOUT_BASE}/checkout/getfinalprice/",
        method="GET",
        params={
            "count": 1,
            "transid": transid,
            "purchasetype": "gift",
            "microtxnid": -1,
            "cart": -1,
            "gidReplayOfTransID": -1,
        },
        jar=jar,
        timeout=remaining(),
    )
    if not _success_flag(price_payload.get("success")) or price_payload.get(
        "purchaseresultdetail"
    ) not in (0, "0", None):
        raise _classify_checkout_error(
            price_payload,
            "Steam could not quote the final price",
            default_code="purchase_quote_failed",
        )
    if not allow_price_discovery:
        if _as_int(price_payload.get("requirecvv")) not in (None, 0):
            raise SteamServiceError(
                "Steam requires card verification; automatic wallet purchase is unavailable",
                status_code=409,
                code="purchase_payment_verification_required",
            )
        if price_payload.get("useexternalredirect") not in (None, 0, "0", False):
            raise SteamServiceError(
                "Steam requires an external payment provider; automatic wallet purchase is unavailable",
                status_code=409,
                code="purchase_external_payment_required",
            )
        if price_payload.get("hitminprovideramount") not in (None, 0, "0", False):
            raise SteamServiceError(
                "Steam requires another payment method to reach the minimum amount",
                status_code=409,
                code="purchase_minimum_payment_required",
            )
        if price_payload.get("priceOfASubChanged") is True:
            raise SteamServiceError(
                "The Steam checkout price changed; automatic purchase aborted",
                status_code=409,
                code="purchase_price_changed",
            )

    quoted_currency = _currency_code_to_iso(price_payload.get("currencycode"))
    currency = current_currency
    if (
        not allow_price_discovery
        and expected_currency
        and quoted_currency
        and quoted_currency != expected_currency.strip().upper()
    ):
        raise SteamServiceError(
            "The Steam checkout currency does not match the order",
            status_code=409,
            code="purchase_currency_changed",
        )
    if quoted_currency:
        currency = quoted_currency

    # Package 返回 lineitems，Bundle 返回 alllineitems（lineitems 为 null/缺失）。
    quoted_items = price_payload.get("lineitems") or price_payload.get("alllineitems")
    if isinstance(quoted_items, list) and quoted_items:
        matched_giftee = any(
            isinstance(item, dict)
            and _as_int(item.get("accountidgiftee")) == giftee_account_id
            for item in quoted_items
        )
        if not matched_giftee:
            raise SteamServiceError(
                "Steam checkout recipient did not match the order",
                status_code=409,
                code="purchase_recipient_mismatch",
            )

    total_cents = current_total_cents
    quoted_total = _quoted_total_cents(price_payload)
    if quoted_total is not None:
        if not allow_price_discovery and expected_cents is not None and quoted_total > expected_cents:
            raise SteamServiceError(
                "The Steam checkout total is higher than the order price; automatic purchase aborted",
                status_code=409,
                code="purchase_price_changed",
            )
        total_cents = quoted_total

    formatted_total = (
        str(
            price_payload.get("formattedTotal")
            or price_payload.get("formattedtotal")
            or ""
        ).strip()
        or None
    )
    return _FinalPriceQuote(
        total_cents=total_cents,
        base_cents=_money_to_cents(price_payload.get("base")),
        discount_cents=_money_to_cents(price_payload.get("discount")),
        currency=currency,
        formatted_total=formatted_total,
        quoted_packages=_extract_quoted_packages(price_payload),
    )


def _finalize_checkout_transaction(
    *,
    jar: CookieJar,
    checkout_sid: str,
    transid: str,
    remaining: Callable[[], float],
) -> tuple[dict | None, str | None, SteamServiceError | None]:
    """提交不可逆的 finalize；只在入口明确未受理时尝试兼容入口。"""

    finalize_form = {"sessionid": checkout_sid, "transid": transid}
    finalize_payload: dict | None = None
    finalize_endpoint: str | None = None
    last_error: SteamServiceError | None = None
    for base, path in (
        (_STEAM_CHECKOUT_BASE, "/checkout/finalizetransaction"),
        (STEAM_STORE_BASE, "/api/finalizetransaction"),
    ):
        finalize_endpoint = f"{base}{path}"
        try:
            finalize_payload = _purchase_request_json(
                finalize_endpoint,
                form=finalize_form,
                jar=jar,
                timeout=remaining(),
            )
            break
        except SteamServiceError as exc:
            last_error = exc
            # 401/403/404/405 说明这个入口没有受理交易，可以安全尝试下一个；
            # 超时/5xx/网络错误时交易可能已经提交，必须停止重发并走权威核验。
            if exc.upstream_status in (401, 403, 404, 405):
                continue
            break
    return finalize_payload, finalize_endpoint, last_error


def _build_purchase_result(
    context: _PurchaseResultContext,
    *,
    verified: bool,
    dry_run: bool,
    verification_source: str | None = None,
    billing_state: str | None = None,
    confirmed_via_status: bool | None = None,
    finalize_payload: object = _UNSET,
    total_cents: object = _UNSET,
) -> dict:
    result: dict[str, object] = {
        "transid": context.transid,
        "total_cents": context.total_cents if total_cents is _UNSET else total_cents,
        "base_cents": context.base_cents,
        "discount_cents": context.discount_cents,
        "currency": context.currency,
        "formatted_total": context.formatted_total,
        "cart_subtotal_cents": context.cart_subtotal_cents,
        "quoted_packages": context.quoted_packages,
        "verified": verified,
    }
    if verification_source is not None:
        result["verification_source"] = verification_source
    if billing_state is not None:
        result["billing_state"] = billing_state
    if confirmed_via_status is not None:
        result["confirmed_via_status"] = confirmed_via_status
    result["dry_run"] = dry_run
    result["direct_gift"] = True
    if finalize_payload is not _UNSET:
        result["finalize_payload"] = _summarize_checkout_payload(finalize_payload)
    return result


def _resolve_purchase_outcome(
    context: _PurchaseResultContext,
    *,
    jar: CookieJar,
    cookie_jar: CookieJar | None,
    country: str,
    language: str,
    finalize_payload: dict | None,
    finalize_endpoint: str | None,
    finalize_error: SteamServiceError | None,
    on_finalize_audit: Callable[[dict[str, object]], None] | None,
    remaining: Callable[[], float],
) -> dict:
    """以 Steam 账户账单为权威核验 finalize 结果；歧义一律转未确认。"""

    # 6. 权威核验：以 Steam 服务账号的真实账户账单（/account/history/?l=english）
    #    为准确认本次 transid 的实际执行状态，彻底摆脱对 finalize 响应码的死规则依赖。
    history_jar = cookie_jar if cookie_jar is not None else jar
    billing_timeout = min(max(remaining(), 5.0), 15.0)
    billing_result = lookup_transaction_in_account_history(
        context.transid,
        cookie_jar=history_jar,
        timeout=billing_timeout,
    )
    billing_checks = 1
    # Steam 账单落库可能有短暂延迟：首次为 not_found / pending 时短暂缓冲后复查一次。
    if billing_result.get("state") in ("not_found", "pending") and remaining() > 2.5:
        time.sleep(1.5)
        billing_result = lookup_transaction_in_account_history(
            context.transid,
            cookie_jar=history_jar,
            timeout=min(max(remaining(), 5.0), 15.0),
        )
        billing_checks = 2

    billing_state = str(billing_result.get("state") or "unavailable")
    finalize_ok = finalize_payload is not None and _success_flag(finalize_payload.get("success"))

    # 仅当账单暂不可读时，补充查询 checkout/gettransactionstatus/ 作为兜底信号。
    status_payload: dict | None = None
    status_url: str | None = None
    status_error: str | None = None
    status_completed = False
    if billing_state == "unavailable":
        status_timeout = min(max(remaining(), 3.0), 8.0)
        status_payload, status_url, status_error = _query_transaction_status(
            context.transid,
            jar=jar,
            country=country,
            language=language,
            timeout=status_timeout,
        )
        if (
            not finalize_ok
            and isinstance(status_payload, dict)
            and _as_int(status_payload.get("success")) == 22
            and remaining() > 2.5
        ):
            time.sleep(1.0)
            status_payload, status_url, status_error = _query_transaction_status(
                context.transid,
                jar=jar,
                country=country,
                language=language,
                timeout=min(max(remaining(), 3.0), 8.0),
            )
        status_completed = _is_transaction_completed(status_payload)

    def emit_finalize_audit(outcome: str, *, total_cents: object = _UNSET) -> None:
        billing_entry = billing_result.get("entry")
        billing_summary: dict[str, object] = {
            "state": billing_state,
            "checks": billing_checks,
            "row_count": billing_result.get("row_count"),
            "matched_rows": billing_result.get("matched_rows"),
            "error": billing_result.get("error"),
        }
        if isinstance(billing_entry, dict):
            billing_summary["entry"] = {
                "transid": billing_entry.get("transid"),
                "type": billing_entry.get("type"),
                "payment": billing_entry.get("payment"),
                "item_title": billing_entry.get("item_title"),
                "recipient_steam_id": billing_entry.get("recipient_steam_id"),
                "wallet_change_text": billing_entry.get("wallet_change_text"),
                "wallet_change_cents": billing_entry.get("wallet_change_cents"),
                "wallet_balance_text": billing_entry.get("wallet_balance_text"),
            }
        audit_record: dict[str, object] = {
            "transid": context.transid,
            "outcome": outcome,
            "finalize_endpoint": finalize_endpoint,
            "finalize_payload": _summarize_checkout_payload(finalize_payload),
            "finalize_error": (
                f"http={finalize_error.upstream_status or finalize_error.status_code} detail={finalize_error.detail}"
                if finalize_error is not None
                else None
            ),
            "billing": billing_summary,
            "status_endpoint": status_url,
            "status_payload": _summarize_checkout_payload(status_payload),
            "status_error": status_error,
            "total_cents": context.total_cents if total_cents is _UNSET else total_cents,
            "currency": context.currency,
        }
        if outcome in ("unconfirmed", "billing_not_charged"):
            logger.warning("Steam checkout finalize %s: %s", outcome, audit_record)
        elif outcome in ("confirmed_via_billing", "confirmed_via_status") and not finalize_ok:
            logger.warning(
                "Steam checkout finalize returned non-1 but confirmed (%s): %s",
                outcome,
                audit_record,
            )
        else:
            logger.info("Steam checkout finalize %s: %s", outcome, audit_record)
        if on_finalize_audit is not None:
            try:
                on_finalize_audit(audit_record)
            except Exception:  # noqa: BLE001 - 审计回调失败不能篡改资金结果判断
                logger.exception(
                    "Steam checkout finalize audit callback failed for transid=%s",
                    context.transid,
                )

    # 分支 A：Steam 账户账单确认该 transid 已扣款成交（权威真相，压倒 finalize 任意返回值）。
    if billing_state == "charged":
        billing_entry = billing_result.get("entry")
        charged_total = context.total_cents
        if isinstance(billing_entry, dict):
            charged_cents = billing_entry.get("wallet_change_cents")
            if isinstance(charged_cents, int) and charged_cents < 0:
                charged_total = abs(charged_cents)
        emit_finalize_audit("confirmed_via_billing", total_cents=charged_total)
        return _build_purchase_result(
            context,
            verified=True,
            dry_run=False,
            verification_source="account_history",
            billing_state=billing_state,
            confirmed_via_status=not finalize_ok,
            total_cents=charged_total,
            finalize_payload=finalize_payload,
        )

    # 分支 B：Steam 账户账单明确证明未扣款：
    #   1) 账单直接标注该 transid 为 failed；或
    #   2) finalize 明确返回非 1 响应（无传输断连）且两次读取有效账单均查无该 transid。
    if billing_state == "failed" or (
        billing_state == "not_found"
        and finalize_payload is not None
        and not finalize_ok
    ):
        emit_finalize_audit("billing_not_charged")
        reason_hint = (
            _purchase_detail(
                finalize_payload,
                f"finalize success={finalize_payload.get('success')}, "
                f"detail={finalize_payload.get('purchaseresultdetail')}",
            )
            if finalize_payload is not None
            else "transaction failed in Steam billing history"
        )
        detail_msg = (
            f"Steam billing history confirmed transaction {context.transid} was not charged "
            f"(billing_state={billing_state}, reason={reason_hint})"
        )
        raise SteamPurchaseNotCharged(
            detail_msg,
            transid=context.transid,
            finalize_payload=finalize_payload,
            billing_result=billing_result,
        )

    # 分支 C：账单页暂不可读（如网络抖动或纯接口单测），降级参考 finalize + gettransactionstatus。
    if billing_state == "unavailable":
        if finalize_ok:
            emit_finalize_audit("finalized")
            return _build_purchase_result(
                context,
                verified=status_completed,
                dry_run=False,
                verification_source="finalize_fallback",
                billing_state=billing_state,
                finalize_payload=finalize_payload,
            )
        if status_completed:
            emit_finalize_audit("confirmed_via_status")
            return _build_purchase_result(
                context,
                verified=True,
                dry_run=False,
                verification_source="transaction_status_fallback",
                billing_state=billing_state,
                confirmed_via_status=True,
                finalize_payload=finalize_payload,
            )

    # 分支 D：其余任何歧义情况（如传输超时/断连后账单未见、finalize=1 但账单未见、
    # 账单显示 pending / refunded / unknown、或账单不可读且 finalize 非 1），
    # 一律标记为未确认并停止，绝不盲猜、绝不自动重试扣款。
    emit_finalize_audit("unconfirmed")
    if finalize_payload is not None:
        raw_success = finalize_payload.get("success")
        raw_detail = finalize_payload.get("purchaseresultdetail")
        extra_text = _purchase_detail(
            finalize_payload,
            f"finalize success={raw_success}, purchaseresultdetail={raw_detail}",
        )
        detail_msg = (
            f"Steam checkout did not confirm transaction {context.transid} "
            f"(billing_state={billing_state}, success={raw_success}, detail={raw_detail}: {extra_text}); "
            "automatic retry stopped to prevent double charge"
        )
    else:
        err_hint = finalize_error.detail if finalize_error is not None else "no response"
        detail_msg = (
            f"Steam checkout did not confirm transaction {context.transid} "
            f"(billing_state={billing_state}, {err_hint}); "
            "automatic retry stopped to prevent double charge"
        )
    raise SteamPurchaseUnconfirmed(
        detail_msg,
        transid=context.transid,
        finalize_payload=finalize_payload,
        status_payload=status_payload,
        billing_result=billing_result,
    ) from finalize_error


def purchase_gift_copy(
    app_id: int,
    package_id: int | None = None,
    *,
    bundle_id: int | None = None,
    recipient_steam_id: str,
    recipient_name: str | None = None,
    access_token: str,
    refresh_access_token: Callable[[], str] | None = None,
    checkout_session_loader: Callable[[bool], tuple[CookieJar, str]] | None = None,
    session_id: str = "",
    login_secure: str = "",
    cookie_jar: CookieJar | None = None,
    country: str = "CN",
    language: str = "english",
    expected_cents: int | None = None,
    expected_currency: str | None = None,
    dry_run: bool = False,
    allow_price_discovery: bool = False,
    timeout: float | None = None,
    on_transid_created: Callable[[str, int | None, str | None], None] | None = None,
    on_finalize_audit: Callable[[dict[str, object]], None] | None = None,
) -> dict:
    """通过现代 Steam 账户购物车（IAccountCartService）用钱包直接购买并赠送游戏/DLC/捆绑包。

    返回 ``{"transid", "total_cents", "base_cents", "discount_cents", "currency",
    "formatted_total", "cart_subtotal_cents", "quoted_packages", "verified",
    "dry_run", "direct_gift"}``。
    ``dry_run=True`` 时会完整走完 ``DeleteCart -> AddItemsToCart -> inittransaction ->
    getfinalprice``（到最终扣款提交前一步），核对真实金额与收礼人后清空购物车，不扣款。
    结账提交后无法确认结果时抛出 ``SteamPurchaseUnconfirmed``，调用方不得重试扣款。
    """

    del app_id  # 当前购买粒度按 package_id 或 bundle_id 结账，保留签名便于日志/调用方对称。

    dry_run = _validate_purchase_request(
        package_id=package_id,
        bundle_id=bundle_id,
        access_token=access_token,
        expected_cents=expected_cents,
        allow_price_discovery=allow_price_discovery,
        dry_run=dry_run,
    )

    giftee_account_id = _steam_id64_to_account_id(recipient_steam_id)
    clean_recipient_name = (recipient_name or "").strip()

    # 整笔自动购买共享一个时间预算；超时前能安全退出的位置直接失败，已经提交结账
    # 之后超时则按「未确认」处理，绝不自动再扣一次。
    budget = timeout if timeout is not None else STEAM_GAME_AUTO_PURCHASE_TIMEOUT_SECONDS
    deadline = time.monotonic() + max(1.0, budget)

    def remaining() -> float:
        return max(0.5, deadline - time.monotonic())

    def timeout_error(pending: bool = False) -> SteamServiceError:
        detail = (
            "Steam checkout timed out before payment; the pending transaction will be aborted on retry"
            if pending
            else "Steam checkout timed out; automatic purchase aborted"
        )
        return SteamServiceError(detail, status_code=504, code="purchase_timeout")

    current_token = access_token

    def run_cart_call(fn: Callable[[str], object]) -> object:
        nonlocal current_token
        try:
            return fn(current_token)
        except SteamServiceError as exc:
            if exc.upstream_status in (401, 403) and refresh_access_token is not None:
                current_token = refresh_access_token()
                return fn(current_token)
            raise

    def safe_cleanup_cart() -> None:
        try:
            delete_account_cart(current_token, timeout=min(5.0, remaining()))
        except SteamServiceError:
            pass

    def load_checkout(force: bool) -> tuple[CookieJar, str]:
        if checkout_session_loader is not None:
            return checkout_session_loader(force)
        jar_local = (
            cookie_jar
            if cookie_jar is not None
            else _store_cookie_jar(session_id, login_secure)
        )
        sid = None if force else _jar_checkout_session_id(jar_local)
        if not sid:
            sid = _bootstrap_checkout_session(jar_local, timeout=remaining())
        return jar_local, sid

    cart_dirty = False

    def mark_cart_dirty() -> None:
        nonlocal cart_dirty
        cart_dirty = True

    try:
        # 1-2. 清空购物车、加入礼物项并做加购价格/币种初检。
        cart_quote = _prepare_gift_cart(
            package_id=package_id,
            bundle_id=bundle_id,
            recipient_steam_id=recipient_steam_id,
            recipient_name=clean_recipient_name,
            country=country,
            expected_cents=expected_cents,
            expected_currency=expected_currency,
            allow_price_discovery=allow_price_discovery,
            run_cart_call=run_cart_call,
            remaining=remaining,
            timeout_error=timeout_error,
            mark_cart_dirty=mark_cart_dirty,
        )

        # 3. 初始化钱包直发礼物交易（缓存热态零额外 HTML 请求；会话过期自动刷新一次）
        jar, checkout_sid, transid = _initialize_checkout_transaction(
            country=country,
            giftee_account_id=giftee_account_id,
            recipient_name=clean_recipient_name,
            load_checkout=load_checkout,
            remaining=remaining,
        )

        # 4. 最终提交前向 Steam 获取权威结账报价与风控/收礼人核验。
        quote = _fetch_final_price_quote(
            jar=jar,
            transid=transid,
            giftee_account_id=giftee_account_id,
            expected_cents=expected_cents,
            expected_currency=expected_currency,
            allow_price_discovery=allow_price_discovery,
            current_total_cents=cart_quote.total_cents,
            current_currency=cart_quote.currency,
            remaining=remaining,
        )
        context = _PurchaseResultContext(
            transid=transid,
            total_cents=quote.total_cents,
            base_cents=quote.base_cents,
            discount_cents=quote.discount_cents,
            currency=quote.currency,
            formatted_total=quote.formatted_total,
            cart_subtotal_cents=cart_quote.cart_subtotal_cents,
            quoted_packages=quote.quoted_packages,
        )

        if dry_run:
            # 演练/试算模式：已完整走完到最终扣款提交前，清空购物车并安全返回。
            safe_cleanup_cart()
            cart_dirty = False
            return _build_purchase_result(context, verified=False, dry_run=True)

        if remaining() <= 1.0:
            raise timeout_error(pending=False)

        # 在真正发起不可逆的 finalizetransaction 之前，通知调用方立即把 transid 落库并留痕。
        if on_transid_created is not None:
            on_transid_created(transid, context.total_cents, context.currency)

        # 5. 最终提交扣款并由 Steam 直接向收礼人发出礼物。
        finalize_payload, finalize_endpoint, finalize_error = _finalize_checkout_transaction(
            jar=jar,
            checkout_sid=checkout_sid,
            transid=transid,
            remaining=remaining,
        )

        # 一旦进入 finalizetransaction，不再在异常路径里动购物车，避免掩盖现场。
        cart_dirty = False
        return _resolve_purchase_outcome(
            context,
            jar=jar,
            cookie_jar=cookie_jar,
            country=country,
            language=language,
            finalize_payload=finalize_payload,
            finalize_endpoint=finalize_endpoint,
            finalize_error=finalize_error,
            on_finalize_audit=on_finalize_audit,
            remaining=remaining,
        )
    finally:
        if cart_dirty:
            safe_cleanup_cart()


def quote_gift_item(
    *,
    app_id: int = 0,
    package_id: int | None = None,
    bundle_id: int | None = None,
    recipient_steam_id: str,
    recipient_name: str | None = None,
    access_token: str,
    refresh_access_token: Callable[[], str] | None = None,
    checkout_session_loader: Callable[[bool], tuple[CookieJar, str]] | None = None,
    session_id: str = "",
    login_secure: str = "",
    cookie_jar: CookieJar | None = None,
    country: str = "CN",
    language: str = "english",
    timeout: float | None = None,
) -> dict:
    """按指定收礼人实时试算礼物价格与可赠资格（绝不触碰 finalizetransaction）。"""

    result = purchase_gift_copy(
        app_id,
        package_id=package_id,
        bundle_id=bundle_id,
        recipient_steam_id=recipient_steam_id,
        recipient_name=recipient_name,
        access_token=access_token,
        refresh_access_token=refresh_access_token,
        checkout_session_loader=checkout_session_loader,
        session_id=session_id,
        login_secure=login_secure,
        cookie_jar=cookie_jar,
        country=country,
        language=language,
        expected_cents=None,
        expected_currency=None,
        dry_run=True,
        allow_price_discovery=True,
        timeout=timeout,
    )
    return {
        "item_type": "bundle" if bundle_id is not None else "package",
        "package_id": package_id,
        "bundle_id": bundle_id,
        "total_cents": result.get("total_cents"),
        "base_cents": result.get("base_cents"),
        "discount_cents": result.get("discount_cents"),
        "currency": result.get("currency"),
        "formatted_total": result.get("formatted_total"),
        "quoted_packages": result.get("quoted_packages") or [],
        "cart_subtotal_cents": result.get("cart_subtotal_cents"),
    }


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
