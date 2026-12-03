"""Steam 服务账号中心：账号配置加载、域名 CookieJar、社区会话缓存、商店凭据、钱包余额与资料头像。

社区奖励、好友请求、赠送资格校验与游戏自动购买共用同一份服务账号配置
（``STEAM_AWARD_ACCOUNT_CONFIG`` 指向的 JSON 文件，并由
``STEAM_AWARD_PROVIDER_STEAM_IDS`` 控制启用范围）。本模块作为服务账号的唯一
事实来源，避免游戏/好友模块反向依赖社区奖励订单模块。

安全约定：Cookie 与会话凭据只在内部使用，绝不写入日志、异常文案或 API 响应。
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
from http.cookiejar import Cookie, CookieJar
import json
import logging
from pathlib import Path
import threading
import time
from typing import Any

from app import avatar_store, steam_service
from app.config import (
    STEAM_AWARD_ACCOUNT_CONFIG,
    STEAM_AWARD_PROVIDER_STEAM_IDS,
    STEAM_SERVICE_BALANCE_CACHE_TTL_SECONDS,
)
from app.domain_types import (
    WalletBalanceStatus,
    extract_steam_id_from_login_secure,
    is_valid_steam_id64,
    unknown_wallet_balance,
)
from app.framework.cache import Singleflight, app_cache
from app.steam_service import SteamServiceError

logger = logging.getLogger(__name__)

# 前端已收录该文案：所选服务账号不在启用列表中。
_SELECTED_ACCOUNT_DISABLED_DETAIL = "The selected service account is not enabled"
_PROVIDERS_NOT_CONFIGURED_DETAIL = "Steam award provider accounts are not configured"

# 商店会话按域名优先级挑选：store > steampowered > checkout > 其它。
_STORE_DOMAIN_RANK = {
    "store.steampowered.com": 0,
    "steampowered.com": 1,
    ".steampowered.com": 1,
    "checkout.steampowered.com": 2,
}

# 账号配置文件按 (path, mtime_ns, size) 热重载缓存，避免每次请求重复读盘解析 JSON。
_config_cache_lock = threading.Lock()
_config_cache_sig: tuple[str, int, int] | None = None
_config_cache_accounts: list["ServiceAccount"] = []

_PROFILE_CACHE_TTL_SECONDS = 3600.0


@dataclass(frozen=True)
class ServiceCookie:
    """配置文件中带域名作用域的 Cookie，用于像浏览器一样完成会话刷新。"""

    name: str
    value: str
    domain: str = ".steampowered.com"
    path: str = "/"
    secure: bool = True


@dataclass(frozen=True)
class ServiceMailConfig:
    """服务账号可选的独立绑定邮箱配置（缺省回落 STEAM_SERVICE_MAIL_*，不回落站点发信邮箱）。"""

    address: str
    auth_code: str
    from_name: str | None = None
    smtp_host: str | None = None
    smtp_port: int | None = None
    smtp_security: str | None = None
    daily_send_limit: int = 0
    allow_outbound: bool = False
    imap_host: str | None = None
    imap_port: int | None = None


@dataclass(frozen=True)
class ServiceAccount:
    """单个 Steam 服务账号的配置快照（含昵称、Cookie、可选独立 API Key 与可选邮箱）。"""

    steam_id: str
    nickname: str | None
    cookie: str
    cookie_items: tuple[ServiceCookie, ...] = ()
    api_key: str | None = None
    mail: ServiceMailConfig | None = None


# 语义别名，兼容历史模块引用。
Account = ServiceAccount


# --- 账号配置解析与热加载 ---


def _enabled_steam_ids() -> set[str]:
    return {
        item.strip()
        for item in STEAM_AWARD_PROVIDER_STEAM_IDS.split(",")
        if is_valid_steam_id64(item)
    }


def _cookie_domain_priority(item: dict[str, Any]) -> int:
    """为同名 Cookie 选择正确域名：商店 > 父域 > 登录域 > 社区 > 其它。

    浏览器导出的 Cookie 会同时包含 store / community / checkout / help / steam.tv
    等多份 steamLoginSecure，它们的 JWT 过期时间不同。压平成单个请求头时
    必须优先使用 store.steampowered.com 的那一份，否则会把已过期的社区/电视
    Token 发给商店页面。
    """

    domain = str(item.get("domain") or "").strip().lower().lstrip(".")
    if domain == "store.steampowered.com":
        return 0
    if domain == "steampowered.com":
        return 1
    if domain == "login.steampowered.com":
        return 2
    if domain == "steamcommunity.com":
        return 3
    if domain.endswith(".steampowered.com"):
        return 4
    return 5


def _cookie_pairs_from_items(items: list[dict[str, Any]]) -> dict[str, str]:
    chosen: dict[str, tuple[int, int, str]] = {}
    for index, item in enumerate(items):
        name = str(item.get("name") or "").strip()
        value = item.get("value")
        if not name or value is None:
            continue
        priority = _cookie_domain_priority(item)
        current = chosen.get(name)
        if current is None or priority < current[0]:
            chosen[name] = (priority, index, str(value))
    return {name: entry[2] for name, entry in chosen.items()}


def _cookie_header_from_payload(payload: object) -> str:
    """把配置文件中的 Cookie 负载（列表/字典/字符串）统一成请求头。"""

    if isinstance(payload, str):
        try:
            return steam_service.normalize_cookie_text(payload)
        except SteamServiceError:
            return ""

    if isinstance(payload, dict):
        # 浏览器/参考脚本导出的结构通常是 {"cookies": [{name, value}, ...]}。
        try:
            normalized = steam_service.normalize_cookie_text(
                json.dumps(payload, ensure_ascii=False)
            )
        except (TypeError, ValueError):
            normalized = ""
        if normalized:
            return normalized
        pairs = _cookie_pairs_from_items([payload])
        return "; ".join(f"{name}={value}" for name, value in pairs.items())

    if isinstance(payload, list):
        parts: list[str] = []
        pairs = _cookie_pairs_from_items(
            [item for item in payload if isinstance(item, dict)]
        )
        parts.extend(f"{name}={value}" for name, value in pairs.items())
        for item in payload:
            if isinstance(item, str):
                stripped = item.strip()
                if stripped:
                    parts.append(stripped)
            elif isinstance(item, list):
                nested = _cookie_header_from_payload(item)
                if nested:
                    parts.append(nested)
        header = "; ".join(parts)
        try:
            return steam_service.normalize_cookie_text(header)
        except SteamServiceError:
            return header

    return ""


def _steam_id_from_cookie(header: str) -> str | None:
    cookies = steam_service.parse_cookie_header(header)
    value = (
        cookies.get("steamLoginSecure")
        or cookies.get("steamid")
        or cookies.get("steamID")
    )
    return extract_steam_id_from_login_secure(value)


def _cookie_items_from_payload(payload: object) -> tuple[ServiceCookie, ...]:
    """保留配置里的 name/value/domain，供 CookieJar 还原浏览器域隔离会话。"""

    if isinstance(payload, dict):
        items: list[object] = [payload]
    elif isinstance(payload, list):
        items = payload
    else:
        return ()

    cookies: list[ServiceCookie] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        value = item.get("value")
        if not name or value is None:
            continue
        domain = str(item.get("domain") or "").strip() or ".steampowered.com"
        cookies.append(
            ServiceCookie(
                name=name,
                value=str(value),
                domain=domain,
                path=str(item.get("path") or "/"),
                secure=bool(item.get("secure", True)),
            )
        )
    return tuple(cookies)


def _parse_service_mail(raw: object) -> ServiceMailConfig | None:
    """解析单个服务账号的可选 mail 配置块；缺省或缺少地址/授权码时返回 None（回落默认邮箱）。"""

    if not isinstance(raw, dict):
        return None
    address = str(raw.get("address") or raw.get("email") or "").strip().lower()
    auth_code = str(
        raw.get("auth_code") or raw.get("password") or raw.get("smtp_password") or ""
    ).strip()
    if not address or not auth_code:
        return None

    def _opt_str(key: str) -> str | None:
        value = raw.get(key)
        if value is None:
            return None
        text = str(value).strip()
        return text or None

    def _opt_int(key: str) -> int | None:
        value = raw.get(key)
        if value is None or isinstance(value, bool):
            return None
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    smtp_security = _opt_str("smtp_security")
    if smtp_security is not None:
        smtp_security = smtp_security.lower()
        if smtp_security not in ("ssl", "starttls"):
            smtp_security = None

    daily_limit = _opt_int("daily_send_limit")
    if daily_limit is None or daily_limit < 0:
        daily_limit = 0

    allow_outbound_raw = raw.get("allow_outbound", False)
    allow_outbound = (
        allow_outbound_raw
        if isinstance(allow_outbound_raw, bool)
        else str(allow_outbound_raw).strip().lower() in ("1", "true", "yes", "on")
    )

    return ServiceMailConfig(
        address=address,
        auth_code=auth_code,
        from_name=_opt_str("from_name"),
        smtp_host=_opt_str("smtp_host"),
        smtp_port=_opt_int("smtp_port"),
        smtp_security=smtp_security,
        daily_send_limit=daily_limit,
        allow_outbound=allow_outbound,
        imap_host=_opt_str("imap_host"),
        imap_port=_opt_int("imap_port"),
    )


def _account_from_config_entry(entry: dict[str, Any]) -> ServiceAccount | None:
    raw_cookies = (
        entry.get("cookie")
        or entry.get("cookies")
        or entry.get("session")
        or entry.get("steam_cookie")
    )
    cookie = _cookie_header_from_payload(raw_cookies)
    steam_id = str(
        entry.get("steamid")
        or entry.get("steam_id")
        or entry.get("steamID")
        or ""
    ).strip()
    if not is_valid_steam_id64(steam_id):
        steam_id = _steam_id_from_cookie(cookie) or ""
    if not steam_id or not cookie:
        return None

    nickname = (
        entry.get("nickname")
        or entry.get("name")
        or entry.get("persona_name")
        or entry.get("personaname")
    )
    raw_api_key = (
        entry.get("api-key")
        or entry.get("api_key")
        or entry.get("apikey")
    )
    api_key = str(raw_api_key).strip() if raw_api_key else None
    return ServiceAccount(
        steam_id=steam_id,
        nickname=str(nickname).strip()[:128] if nickname else None,
        cookie=cookie,
        cookie_items=_cookie_items_from_payload(raw_cookies),
        api_key=api_key or None,
        mail=_parse_service_mail(entry.get("mail")),
    )


def _parse_account_config(text: str) -> list[ServiceAccount]:
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise SteamServiceError(
            "Steam award account config is not valid JSON",
            status_code=503,
        ) from exc

    accounts: list[ServiceAccount] = []

    def add_from_list(items: object) -> None:
        if not isinstance(items, list):
            return
        for entry in items:
            if isinstance(entry, dict):
                account = _account_from_config_entry(entry)
                if account is not None:
                    accounts.append(account)

    if isinstance(payload, list):
        # 列表格式：[{nickname, steamid, cookie: [...]}, ...]
        add_from_list(payload)
    elif isinstance(payload, dict):
        accounts_payload = payload.get("accounts")
        if isinstance(accounts_payload, list):
            add_from_list(accounts_payload)
        else:
            # AutoTrade 字典格式：{"7656119...": [cookie...], ...}
            for key, value in payload.items():
                if not is_valid_steam_id64(key):
                    continue
                if not isinstance(value, (list, dict)):
                    continue
                if isinstance(value, dict):
                    account = _account_from_config_entry({**value, "steamid": key})
                    if account is not None:
                        accounts.append(account)
                    continue
                cookie = _cookie_header_from_payload(value)
                if cookie:
                    accounts.append(
                        ServiceAccount(steam_id=key, nickname=None, cookie=cookie)
                    )

    # 同一 SteamID 重复出现时保留第一条，避免重复展示与占用计算。
    deduped: dict[str, ServiceAccount] = {}
    for account in accounts:
        deduped.setdefault(account.steam_id, account)
    return list(deduped.values())


def clear_config_cache() -> None:
    """清空服务账号配置文件热加载缓存。"""

    global _config_cache_sig, _config_cache_accounts
    with _config_cache_lock:
        _config_cache_sig = None
        _config_cache_accounts = []


def list_accounts() -> list[ServiceAccount]:
    """读取并筛选启用列表中的服务账号（按文件 mtime/size 热重载）；未配置时抛出 503。"""

    global _config_cache_sig, _config_cache_accounts

    accounts: list[ServiceAccount] = []
    if STEAM_AWARD_ACCOUNT_CONFIG:
        config_path = Path(STEAM_AWARD_ACCOUNT_CONFIG).expanduser()
        try:
            stat = config_path.stat()
            sig = (str(config_path), stat.st_mtime_ns, stat.st_size)
        except OSError as exc:
            raise SteamServiceError(
                "Unable to read the Steam award account config",
                status_code=503,
            ) from exc

        with _config_cache_lock:
            if _config_cache_sig == sig:
                accounts = list(_config_cache_accounts)
            else:
                try:
                    raw = config_path.read_text(encoding="utf-8-sig", errors="replace")
                except OSError as exc:
                    raise SteamServiceError(
                        "Unable to read the Steam award account config",
                        status_code=503,
                    ) from exc
                parsed = _parse_account_config(raw)
                _config_cache_sig = sig
                _config_cache_accounts = parsed
                accounts = list(parsed)

    enabled = _enabled_steam_ids()
    if enabled:
        accounts = [account for account in accounts if account.steam_id in enabled]

    if not accounts:
        raise SteamServiceError(
            _PROVIDERS_NOT_CONFIGURED_DETAIL,
            status_code=503,
            code="award_providers_not_configured",
        )
    return accounts


def find_account(steam_id: str) -> ServiceAccount | None:
    for account in list_accounts():
        if account.steam_id == steam_id:
            return account
    return None


def account_api_key(steam_id: str) -> str | None:
    """读取服务账号配置文件中为指定 SteamID 配置的独立 api-key；未配置时返回 None。"""

    try:
        account = find_account(steam_id)
    except SteamServiceError:
        return None
    return account.api_key if account is not None else None


def resolve_account(steam_id: str | None = None) -> ServiceAccount | None:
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
        _SELECTED_ACCOUNT_DISABLED_DETAIL,
        status_code=409,
        code="service_account_disabled",
    )


def cookie_jar(account: ServiceAccount) -> CookieJar:
    """把账号配置还原成带域名作用域的 CookieJar。

    没有域名信息时（旧的纯字符串 Cookie）统一挂到 ``.steampowered.com``；
    Steam 的 ``jwt/refresh`` 流程需要浏览器式的域隔离才能拿到刷新后的会话。
    """

    jar = CookieJar()
    specs = account.cookie_items
    if not specs:
        specs = tuple(
            ServiceCookie(name=name, value=value)
            for name, value in steam_service.parse_cookie_header(account.cookie).items()
        )
    for spec in specs:
        domain = spec.domain or ".steampowered.com"
        jar.set_cookie(
            Cookie(
                version=0,
                name=spec.name,
                value=spec.value,
                port=None,
                port_specified=False,
                domain=domain,
                domain_specified=True,
                domain_initial_dot=domain.startswith("."),
                path=spec.path or "/",
                path_specified=True,
                secure=spec.secure,
                expires=None,
                discard=False,
                comment=None,
                comment_url=None,
                rest={"HttpOnly": None},
                rfc2109=False,
            )
        )
    return jar


# --- Steam 玩家与服务账号资料（昵称 + 本地化头像） ---


def _profile_from_summary(summary: dict[str, Any]) -> dict[str, str | None]:
    avatar = (
        summary.get("avatarfull")
        or summary.get("avatarmedium")
        or summary.get("avatar")
    )
    name = summary.get("personaname")
    return {
        "avatar_url": str(avatar) if avatar else None,
        "personaname": str(name) if name else None,
    }


def _fetch_player_summaries_with_account_keys(
    kind: str,
    steam_ids: list[str],
    api_keys: dict[str, str] | None = None,
) -> dict[str, dict[str, Any]]:
    """按账号配置的 api-key（缺省回落全局 STEAM_API_KEY）批量读取玩家资料。"""

    global_key = steam_service.STEAM_API_KEY
    grouped: dict[str, list[str]] = {}
    for steam_id in steam_ids:
        key = ((api_keys or {}).get(steam_id) or "").strip() or global_key
        if key:
            grouped.setdefault(key, []).append(steam_id)

    summaries: dict[str, dict[str, Any]] = {}
    fallback_ids: list[str] = []
    for key, ids in grouped.items():
        try:
            fetched = steam_service.fetch_player_summaries(ids, api_key=key)
        except SteamServiceError as exc:
            logger.info("Reading %s profiles failed: %s", kind, exc.detail)
            if global_key and key != global_key:
                fallback_ids.extend(ids)
            continue
        summaries.update(fetched)
        if global_key and key != global_key:
            fallback_ids.extend(sid for sid in ids if sid not in fetched)

    if fallback_ids and global_key:
        try:
            summaries.update(
                steam_service.fetch_player_summaries(fallback_ids, api_key=global_key)
            )
        except SteamServiceError as exc:
            logger.info(
                "Reading %s profiles with fallback key failed: %s", kind, exc.detail
            )

    return summaries


def fetch_cached_profiles(
    kind: str,
    steam_ids: list[str],
    *,
    api_keys: dict[str, str] | None = None,
) -> dict[str, dict[str, str | None]]:
    """读取玩家资料（头像 + 昵称），先查多级缓存，缺失时批量回源。"""

    result: dict[str, dict[str, str | None]] = {}
    missing: list[str] = []

    for steam_id in dict.fromkeys(steam_ids):
        cached = app_cache.get(f"profile:{kind}:{steam_id}")
        if isinstance(cached, dict):
            result[steam_id] = dict(cached)
        else:
            missing.append(steam_id)

    if missing:
        summaries = _fetch_player_summaries_with_account_keys(
            kind, missing, api_keys=api_keys
        )
        for steam_id in missing:
            summary = summaries.get(steam_id)
            if summary:
                profile = _profile_from_summary(summary)
                app_cache.set(
                    f"profile:{kind}:{steam_id}",
                    profile,
                    ttl=_PROFILE_CACHE_TTL_SECONDS,
                    use_redis=True,
                )
                result[steam_id] = dict(profile)
            else:
                result[steam_id] = {
                    "avatar_url": avatar_store.cached_url(kind, steam_id),
                    "personaname": avatar_store.cached_name(kind, steam_id),
                }

    return result


def remember_steam_profile(
    kind: str,
    steam_id: str,
    summary: dict[str, Any],
    *,
    name: str | None = None,
) -> dict[str, str | None]:
    """写入资料缓存并触发非阻塞头像本地化（绝不阻塞请求主路径）。"""

    profile = _profile_from_summary(summary)
    app_cache.set(
        f"profile:{kind}:{steam_id}",
        profile,
        ttl=_PROFILE_CACHE_TTL_SECONDS,
        use_redis=True,
    )
    resolved_name = name or profile.get("personaname")
    avatar_store.save_name(kind, steam_id, resolved_name)
    profile["avatar_url"] = avatar_store.localize_url(
        kind,
        steam_id,
        profile.get("avatar_url"),
        resolved_name,
    )
    return profile


def resolve_service_profiles(
    accounts: list[ServiceAccount],
) -> dict[str, dict[str, str | None]]:
    """批量解析服务账号的昵称与本地化头像 URL。"""

    api_keys = {
        account.steam_id: account.api_key
        for account in accounts
        if account.api_key
    }
    profiles = fetch_cached_profiles(
        avatar_store.KIND_PROVIDERS,
        [account.steam_id for account in accounts],
        api_keys=api_keys,
    )
    for account in accounts:
        profile = profiles.setdefault(
            account.steam_id, {"avatar_url": None, "personaname": None}
        )
        if not profile.get("personaname"):
            cached_name = avatar_store.cached_name(
                avatar_store.KIND_PROVIDERS, account.steam_id
            )
            if cached_name:
                profile["personaname"] = cached_name
        resolved_name = account.nickname or profile.get("personaname")
        avatar_store.save_name(
            avatar_store.KIND_PROVIDERS, account.steam_id, resolved_name
        )
        source_avatar = profile.get("avatar_url")
        if source_avatar and source_avatar.startswith(f"{avatar_store.PUBLIC_BASE}/"):
            profile["avatar_url"] = source_avatar
        else:
            profile["avatar_url"] = avatar_store.localize_url(
                avatar_store.KIND_PROVIDERS,
                account.steam_id,
                source_avatar,
                resolved_name,
            ) or avatar_store.cached_url(avatar_store.KIND_PROVIDERS, account.steam_id)
    return profiles


def resolve_service_profile(steam_id: str | None) -> dict[str, str | None]:
    """读取单个服务账号的 Steam 昵称与本地化头像（供好友/游戏/奖励模块共用）。"""

    if not steam_id:
        return {"personaname": None, "avatar_url": None}
    account_key = account_api_key(steam_id)
    api_keys = {steam_id: account_key} if account_key else None
    profiles = fetch_cached_profiles(
        avatar_store.KIND_PROVIDERS, [steam_id], api_keys=api_keys
    )
    profile = profiles.get(steam_id) or {"avatar_url": None, "personaname": None}
    name = profile.get("personaname") or avatar_store.cached_name(
        avatar_store.KIND_PROVIDERS, steam_id
    )
    avatar_store.save_name(avatar_store.KIND_PROVIDERS, steam_id, name)
    source_avatar = profile.get("avatar_url")
    if source_avatar and source_avatar.startswith(f"{avatar_store.PUBLIC_BASE}/"):
        avatar_url = source_avatar
    else:
        avatar_url = avatar_store.localize_url(
            avatar_store.KIND_PROVIDERS,
            steam_id,
            source_avatar,
            name,
        ) or avatar_store.cached_url(avatar_store.KIND_PROVIDERS, steam_id)
    return {"personaname": name, "avatar_url": avatar_url}


# --- 社区会话缓存（steamcommunity.com sessionid） ---

# 社区会话缓存（仅保存在进程内存，不落 Redis）：避免每次好友操作都重新 GET 社区主页 HTML。
_COMMUNITY_SESSION_CACHE_TTL_SECONDS = 1800.0
_community_session_lock = threading.Lock()
_community_session_flight = Singleflight()


@dataclass(frozen=True)
class _CachedCommunityCookie:
    name: str
    value: str
    domain: str
    domain_initial_dot: bool
    path: str
    secure: bool
    expires: int | None


@dataclass(frozen=True)
class _CachedCommunitySession:
    cached_at: float
    fingerprint: str
    session_id: str
    cookies: tuple[_CachedCommunityCookie, ...]


_community_session_cache: dict[str, _CachedCommunitySession] = {}


def _jar_session_id(jar: CookieJar, domains: tuple[str, ...]) -> str:
    """从 CookieJar 里取指定域名的 sessionid（社区 AJAX 需要）。"""

    wanted = {domain.lower().lstrip(".") for domain in domains}
    for cookie in jar:
        domain = (cookie.domain or "").lower().lstrip(".")
        if cookie.name == "sessionid" and domain in wanted:
            return cookie.value
    return ""


def _community_cookie_fingerprint(jar: CookieJar) -> str:
    """基于输入 CookieJar 中的核心登录态生成指纹，配置文件热更新时自动失效缓存。"""

    parts: list[str] = []
    for cookie in jar:
        domain = (cookie.domain or "").lower().lstrip(".")
        if cookie.name in (
            "steamLoginSecure",
            "steamRefresh_steam",
            "steamRememberLogin",
        ) and (
            domain in ("steamcommunity.com", "login.steampowered.com", "steampowered.com")
            or domain.endswith(".steampowered.com")
        ):
            parts.append(f"{domain}:{cookie.name}={cookie.value}")
    parts.sort()
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()[:16]


def _snapshot_community_cookie_values(
    jar: CookieJar,
) -> dict[tuple[str, str, str], str]:
    """记录 bootstrap 前 steamcommunity.com 域下已有的 Cookie 值，用于识别刷新后的新值。"""

    snapshot: dict[tuple[str, str, str], str] = {}
    for cookie in jar:
        if (cookie.domain or "").lower().lstrip(".") != "steamcommunity.com":
            continue
        snapshot[(cookie.domain or "", cookie.path or "/", cookie.name)] = (
            cookie.value or ""
        )
    return snapshot


def _extract_community_cookies(
    jar: CookieJar,
    before: dict[tuple[str, str, str], str] | None = None,
) -> tuple[_CachedCommunityCookie, ...]:
    """提取 steamcommunity.com 域下的会话 Cookie（同名去重，优先保留本次刷新产生的新值）。"""

    chosen: dict[str, tuple[bool, _CachedCommunityCookie]] = {}
    for cookie in jar:
        domain = (cookie.domain or "").lower().lstrip(".")
        if domain != "steamcommunity.com":
            continue
        key = (cookie.domain or "", cookie.path or "/", cookie.name)
        value = cookie.value or ""
        is_updated = before is not None and before.get(key) != value
        item = _CachedCommunityCookie(
            name=cookie.name,
            value=value,
            domain=cookie.domain or "steamcommunity.com",
            domain_initial_dot=bool(cookie.domain_initial_dot),
            path=cookie.path or "/",
            secure=bool(cookie.secure),
            expires=cookie.expires,
        )
        existing = chosen.get(cookie.name)
        if existing is None or (is_updated and not existing[0]):
            chosen[cookie.name] = (is_updated, item)
    return tuple(entry[1] for entry in chosen.values())


def _apply_community_cookies(
    jar: CookieJar, cookies: tuple[_CachedCommunityCookie, ...]
) -> None:
    """把缓存的 steamcommunity.com Cookie 注入新 CookieJar，先清除同名旧值避免重复头。"""

    names = {item.name for item in cookies}
    to_remove = [
        (cookie.domain, cookie.path, cookie.name)
        for cookie in jar
        if (cookie.domain or "").lower().lstrip(".") == "steamcommunity.com"
        and cookie.name in names
    ]
    for domain, path, name in to_remove:
        try:
            jar.clear(domain, path, name)
        except KeyError:
            pass

    for item in cookies:
        jar.set_cookie(
            Cookie(
                version=0,
                name=item.name,
                value=item.value,
                port=None,
                port_specified=False,
                domain=item.domain,
                domain_specified=True,
                domain_initial_dot=item.domain_initial_dot,
                path=item.path,
                path_specified=True,
                secure=item.secure,
                expires=item.expires,
                discard=item.expires is None,
                comment=None,
                comment_url=None,
                rest={},
                rfc2109=False,
            )
        )


def invalidate_community_session(profile_steam_id: str) -> None:
    """主动清除指定服务账号的社区会话缓存（如 AJAX 遭遇 401/403 或 session 失效时）。"""

    with _community_session_lock:
        _community_session_cache.pop(profile_steam_id, None)


def clear_community_session_cache() -> None:
    """清空全部社区会话缓存（用于测试或全量重载）。"""

    with _community_session_lock:
        _community_session_cache.clear()


def ensure_community_session_with_source(
    jar: CookieJar,
    profile_steam_id: str,
    *,
    force: bool = False,
) -> tuple[str, bool]:
    """确保 CookieJar 具备 steamcommunity.com 会话，返回 ``(session_id, from_cache)``。

    浏览器访问社区页面时 Steam 会下发 ``sessionid``（并可能经 ``jwt/refresh`` 刷新
    ``steamLoginSecure``）。配置里通常只有商店域的 sessionid，因此首次访问社区页后
    会把 ``steamcommunity.com`` 域下的会话 Cookie 缓存在进程内存中，TTL 内复用，
    避免每次发送/撤回好友请求都重复下载社区主页 HTML。
    """

    if not force:
        session_id = _jar_session_id(jar, ("steamcommunity.com",))
        if session_id:
            return session_id, False

    fingerprint = _community_cookie_fingerprint(jar)
    now = time.monotonic()

    if not force:
        with _community_session_lock:
            entry = _community_session_cache.get(profile_steam_id)
        if (
            entry is not None
            and entry.fingerprint == fingerprint
            and (now - entry.cached_at) < _COMMUNITY_SESSION_CACHE_TTL_SECONDS
        ):
            _apply_community_cookies(jar, entry.cookies)
            return entry.session_id, True

    def _bootstrap() -> _CachedCommunitySession:
        # force=True 时先清理可能陈旧的社区 sessionid，确保 Steam 下发新值。
        if force:
            stale = [
                (c.domain, c.path, c.name)
                for c in jar
                if (c.domain or "").lower().lstrip(".") == "steamcommunity.com"
                and c.name == "sessionid"
            ]
            for domain, path, name in stale:
                try:
                    jar.clear(domain, path, name)
                except KeyError:
                    pass

        before = _snapshot_community_cookie_values(jar)
        initial_cookies = list(jar)
        final_url = ""
        for attempt in range(2):
            if attempt > 0:
                jar.clear()
                for cookie in initial_cookies:
                    jar.set_cookie(cookie)
            try:
                _, final_url = steam_service.request_text_get_with_jar(
                    f"{steam_service.STEAM_COMMUNITY_BASE}/profiles/{profile_steam_id}/",
                    jar,
                    timeout=steam_service.STEAM_HTTP_TIMEOUT_SECONDS,
                )
                break
            except SteamServiceError as exc:
                if (
                    exc.upstream_status is None
                    and exc.status_code != 504
                    and attempt == 0
                ):
                    time.sleep(0.2)
                    continue
                raise
        lowered_url = (final_url or "").lower()
        if "/login/" in lowered_url or "login.steampowered.com" in lowered_url:
            invalidate_community_session(profile_steam_id)
            raise SteamServiceError(
                "Steam service cookie is invalid or expired; update STEAM_AWARD_ACCOUNT_CONFIG",
                status_code=502,
                code="cookie_expired",
            )

        session_id = _jar_session_id(jar, ("steamcommunity.com",))
        if not session_id:
            raise SteamServiceError(
                "Steam service cookie is missing sessionid; cannot send friend requests",
                status_code=503,
                code="missing_sessionid",
            )

        cached = _CachedCommunitySession(
            cached_at=time.monotonic(),
            fingerprint=fingerprint,
            session_id=session_id,
            cookies=_extract_community_cookies(jar, before=before),
        )
        with _community_session_lock:
            _community_session_cache[profile_steam_id] = cached
        return cached

    flight_key = f"{profile_steam_id}:{fingerprint}:{'force' if force else 'miss'}"
    cached = _community_session_flight.do(flight_key, _bootstrap)
    _apply_community_cookies(jar, cached.cookies)
    return cached.session_id, False


def ensure_community_session(
    jar: CookieJar,
    profile_steam_id: str,
    *,
    force: bool = False,
) -> str:
    """确保 CookieJar 里有 steamcommunity.com 的 sessionid，返回它。"""

    session_id, _ = ensure_community_session_with_source(
        jar, profile_steam_id, force=force
    )
    return session_id


# --- 商店会话凭据与钱包余额 ---


def _store_domain_rank(domain: str) -> int:
    key = (domain or "").strip().lower()
    if key in _STORE_DOMAIN_RANK:
        return _STORE_DOMAIN_RANK[key]
    if key.endswith(".steampowered.com"):
        return 3
    return 4


def store_credentials(account: ServiceAccount | None) -> tuple[str, str]:
    """服务账号的商店会话 (sessionid, steamLoginSecure)。

    优先取账号配置里 store.steampowered.com 的 Cookie；缺失时回退到该账号的扁平 Cookie 头。
    """

    if account is not None:
        best: dict[str, tuple[int, str]] = {}
        for item in account.cookie_items:
            if item.name not in ("sessionid", "steamLoginSecure"):
                continue
            rank = _store_domain_rank(item.domain)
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

    return "", ""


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


_balance_lock = threading.Lock()
_balance_cache: dict[str, tuple[float, dict[str, Any]]] = {}
_BALANCE_ERROR_TTL_SECONDS = min(15.0, STEAM_SERVICE_BALANCE_CACHE_TTL_SECONDS)


def cached_wallet_balance(
    account: ServiceAccount, *, refresh: bool = False
) -> dict[str, Any]:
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
            if entry[1].get("balance_status") == WalletBalanceStatus.READY
            else _BALANCE_ERROR_TTL_SECONDS
        ):
            return entry[1]

    session_id, login_secure = store_credentials(account)
    if not session_id or not login_secure:
        result = unknown_wallet_balance("Steam service store session is not configured")
        with _balance_lock:
            _balance_cache[steam_id] = (now, result)
        return result

    session_steam_id = extract_steam_id_from_login_secure(login_secure)
    if session_steam_id is not None and session_steam_id != steam_id:
        result = unknown_wallet_balance(
            "Steam service store session does not belong to the service account"
        )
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
        result = unknown_wallet_balance(exc.detail)
        with _balance_lock:
            _balance_cache[steam_id] = (now, result)
        return result

    result = {
        "balance_status": WalletBalanceStatus.READY.value,
        "balance_cents": raw.get("balance_cents"),
        "balance_currency": raw.get("balance_currency"),
        "balance_formatted": raw.get("balance_formatted"),
        "balance_error": None,
    }
    with _balance_lock:
        _balance_cache[steam_id] = (now, result)
    return result
