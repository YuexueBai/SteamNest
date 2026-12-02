"""服务账号选择（社区奖励 / 好友请求 / 游戏赠送共用的一份账号配置）。

账号来自 ``STEAM_AWARD_ACCOUNT_CONFIG`` 指向的 JSON 文件；``STEAM_AWARD_PROVIDER_STEAM_IDS``
控制启用哪些 SteamID64。奖励与赠送共用同一份文件，游戏赠送由用户在页面上选择其中一个
服务账号，不再用环境变量写死单个账号。
"""

from http.cookiejar import Cookie, CookieJar
import threading
import time

from app import award_service, steam_service
from app.config import (
    STEAM_SERVICE_BALANCE_CACHE_TTL_SECONDS,
    STEAM_SERVICE_STORE_LOGIN_SECURE,
    STEAM_SERVICE_STORE_SESSION_ID,
)
from app.steam_service import SteamServiceError

Account = award_service.AwardProvider

# 前端已收录该文案：所选服务账号不在启用列表中。
_SELECTED_ACCOUNT_ERROR = "The selected service account is not enabled"

# 商店会话按域名优先级挑：store > steampowered > checkout > 其它。
_STORE_DOMAIN_RANK = {
    "store.steampowered.com": 0,
    "steampowered.com": 1,
    ".steampowered.com": 1,
    "checkout.steampowered.com": 2,
}


def _domain_rank(domain: str) -> int:
    key = (domain or "").strip().lower()
    if key in _STORE_DOMAIN_RANK:
        return _STORE_DOMAIN_RANK[key]
    if key.endswith(".steampowered.com"):
        return 3
    return 4


def list_accounts() -> list[Account]:
    """启用列表中的服务账号；未配置任何账号时抛出 503。"""

    return award_service.list_provider_accounts()


def find_account(steam_id: str) -> Account | None:
    for account in list_accounts():
        if account.steam_id == steam_id:
            return account
    return None


def resolve_account(steam_id: str | None = None) -> Account | None:
    """按 SteamID64 选出服务账号；不指定时取启用列表的第一个。

    选中的账号不在配置/启用列表里时抛 409，避免静默换成别的账号赠送。
    """

    accounts = list_accounts()
    if not accounts:
        return None
    wanted = (steam_id or "").strip()
    if not wanted:
        return accounts[0]
    for account in accounts:
        if account.steam_id == wanted:
            return account
    raise SteamServiceError(
        _SELECTED_ACCOUNT_ERROR,
        status_code=409,
        code="service_account_disabled",
    )


def cookie_jar(account: Account) -> CookieJar:
    """带域名作用域的 CookieJar；Steam 的 jwt/refresh 需要它才能刷新会话。"""

    return award_service.provider_cookie_jar(account)


def _jar_session_id(jar: CookieJar, domains: tuple[str, ...]) -> str:
    """从 CookieJar 里取指定域名的 sessionid（社区 AJAX 需要）。"""

    wanted = {domain.lower().lstrip(".") for domain in domains}
    for cookie in jar:
        domain = (cookie.domain or "").lower().lstrip(".")
        if cookie.name == "sessionid" and domain in wanted:
            return cookie.value
    return ""


def ensure_community_session(jar: CookieJar, profile_steam_id: str) -> str:
    """确保 CookieJar 里有 steamcommunity.com 的 sessionid，返回它。

    浏览器访问社区页面时 Steam 会下发 ``sessionid``；配置里通常只有商店/帮助中心的
    sessionid，直接拿它发社区 AJAX 会被拒绝，所以先像浏览器一样打开一次社区页面，
    让 CookieJar 收下新 Cookie。
    """

    session_id = _jar_session_id(jar, ("steamcommunity.com",))
    if session_id:
        return session_id
    steam_service.request_text_get_with_jar(
        f"{steam_service.STEAM_COMMUNITY_BASE}/profiles/{profile_steam_id}/",
        jar,
        timeout=steam_service.STEAM_HTTP_TIMEOUT_SECONDS,
    )
    session_id = _jar_session_id(jar, ("steamcommunity.com",))
    if not session_id:
        raise SteamServiceError(
            "Steam service cookie is missing sessionid; cannot send friend requests",
            status_code=503,
            code="missing_sessionid",
        )
    return session_id


def store_credentials(account: Account | None) -> tuple[str, str]:
    """服务账号的商店会话 (sessionid, steamLoginSecure)。

    优先账号配置里 store.steampowered.com 的 Cookie；没有时回退到扁平 Cookie 头，
    再回退到 STEAM_SERVICE_STORE_SESSION_ID / STEAM_SERVICE_STORE_LOGIN_SECURE。
    """

    if account is not None:
        best: dict[str, tuple[int, str]] = {}
        for item in account.cookie_items:
            if item.name not in ("sessionid", "steamLoginSecure"):
                continue
            rank = _domain_rank(item.domain)
            current = best.get(item.name)
            if current is None or rank < current[0]:
                best[item.name] = (rank, item.value)
        session_id = best.get("sessionid", (0, ""))[1]
        login_secure = best.get("steamLoginSecure", (0, ""))[1]
        if session_id and login_secure:
            return session_id, login_secure

        pairs = steam_service.parse_cookie_header(account.cookie)
        session_id = pairs.get("sessionid", "")
        login_secure = pairs.get("steamLoginSecure", "")
        if session_id and login_secure:
            return session_id, login_secure

    return STEAM_SERVICE_STORE_SESSION_ID, STEAM_SERVICE_STORE_LOGIN_SECURE


def add_domain_cookies(jar: CookieJar, domain: str, pairs: dict[str, str]) -> None:
    """把一组扁平 Cookie 挂到指定域名下（旧配置没有域名信息时的兜底）。"""

    normalized = domain.lower().lstrip(".")
    for name, value in pairs.items():
        jar.set_cookie(
            Cookie(
                version=0,
                name=name,
                value=value,
                port=None,
                port_specified=False,
                domain=normalized,
                domain_specified=True,
                domain_initial_dot=False,
                path="/",
                path_specified=True,
                secure=True,
                expires=None,
                discard=False,
                comment=None,
                comment_url=None,
                rest={},
                rfc2109=False,
            )
        )


# --- Steam 钱包余额 ---

_balance_lock = threading.Lock()
_balance_cache: dict[str, tuple[float, dict]] = {}
_BALANCE_ERROR_TTL_SECONDS = min(15.0, STEAM_SERVICE_BALANCE_CACHE_TTL_SECONDS)


def _unknown_balance(error: str) -> dict:
    return {
        "balance_status": "unknown",
        "balance_cents": None,
        "balance_currency": None,
        "balance_formatted": None,
        "balance_error": error,
    }


def cached_wallet_balance(account: Account, *, refresh: bool = False) -> dict:
    """服务账号 Steam 钱包余额，带短 TTL 缓存。

    余额读取失败不会抛给调用方：返回 ``balance_status=unknown``，路由照常返回
    其它字段，前端会隐藏余额行。失败结果只缓存十几秒，避免 Cookie 修好后仍被
    锁在长缓存里，也避免每次浏览都回源。
    """

    steam_id = account.steam_id
    now = time.monotonic()
    if not refresh:
        with _balance_lock:
            entry = _balance_cache.get(steam_id)
        if entry is not None and now - entry[0] < (
            STEAM_SERVICE_BALANCE_CACHE_TTL_SECONDS
            if entry[1].get("balance_status") == "ready"
            else _BALANCE_ERROR_TTL_SECONDS
        ):
            return entry[1]

    session_id, login_secure = store_credentials(account)
    if not session_id or not login_secure:
        result = _unknown_balance("Steam service store session is not configured")
        with _balance_lock:
            _balance_cache[steam_id] = (now, result)
        return result

    session_steam_id = login_secure.split("||", 1)[0].strip()
    if (
        len(session_steam_id) == 17
        and session_steam_id.isdigit()
        and session_steam_id != steam_id
    ):
        result = _unknown_balance("Steam service store session does not belong to the service account")
        with _balance_lock:
            _balance_cache[steam_id] = (now, result)
        return result

    try:
        raw = steam_service.fetch_wallet_balance(
            session_id,
            login_secure,
            cookie_jar=cookie_jar(account),
        )
    except SteamServiceError as exc:
        result = _unknown_balance(exc.detail)
        with _balance_lock:
            _balance_cache[steam_id] = (now, result)
        return result

    result = {
        "balance_status": "ready",
        "balance_cents": raw.get("balance_cents"),
        "balance_currency": raw.get("balance_currency"),
        "balance_formatted": raw.get("balance_formatted"),
        "balance_error": None,
    }
    with _balance_lock:
        _balance_cache[steam_id] = (now, result)
    return result
