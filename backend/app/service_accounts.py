"""Steam 服务账号中心：账号配置加载、域名 CookieJar、社区会话缓存、商店凭据、钱包余额与资料头像。

社区奖励、好友请求、赠送资格校验与游戏自动购买共用同一份服务账号配置
（``STEAM_AWARD_ACCOUNT_CONFIG`` 指向的 JSON 文件，并由
``STEAM_AWARD_PROVIDER_STEAM_IDS`` 控制启用范围）。本模块作为服务账号的唯一
事实来源，避免游戏/好友模块反向依赖社区奖励订单模块。

安全约定：Cookie 与会话凭据只在内部使用，绝不写入日志、异常文案或 API 响应。
"""

from __future__ import annotations

import base64
from collections.abc import Callable
from dataclasses import dataclass
import hashlib
from http.cookiejar import Cookie, CookieJar
import json
import logging
from pathlib import Path
import threading
import time
from typing import Any
from urllib.parse import unquote

from app import avatar_store, config, game_pricing, steam_service
from app.config import (
    STEAM_AWARD_ACCOUNT_CONFIG,
    STEAM_AWARD_PROVIDER_STEAM_IDS,
    STEAM_STORE_BASE,
)
from app.domain_types import (
    WalletBalanceStatus,
    extract_steam_id_from_login_secure,
    is_valid_steam_id64,
    parse_optional_int,
    unknown_wallet_balance,
)
from app.framework.cache import Singleflight, app_cache
from app.framework.refresh import refresh_coordinator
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

CATEGORY_WALLET_BALANCE = "service_wallet_balance"
CATEGORY_PROVIDER_PROFILE = "provider_profiles"
_WALLET_BALANCE_TAG = "service_wallet_balance"
_PROVIDER_PROFILE_TAG = "provider_profiles"
_USER_SUMMARY_TAG = "steam_user_summary"
_PROFILE_STALE_SECONDS = 7 * 86400.0
_WALLET_STALE_SECONDS = 7 * 86400.0
_profile_flight = Singleflight()
_wallet_optimistic_lock = threading.Lock()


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


def make_cookie(
    *,
    name: str,
    value: str,
    domain: str,
    domain_initial_dot: bool | None = None,
    path: str = "/",
    secure: bool = True,
    expires: int | None = None,
    discard: bool | None = None,
    rest: dict[str, Any] | None = None,
) -> Cookie:
    """统一构造 http.cookiejar.Cookie，避免多处重复填写样板参数。"""

    return Cookie(
        version=0,
        name=name,
        value=value,
        port=None,
        port_specified=False,
        domain=domain,
        domain_specified=True,
        domain_initial_dot=(
            domain.startswith(".") if domain_initial_dot is None else domain_initial_dot
        ),
        path=path or "/",
        path_specified=True,
        secure=secure,
        expires=expires,
        discard=(expires is None) if discard is None else discard,
        comment=None,
        comment_url=None,
        rest={} if rest is None else rest,
        rfc2109=False,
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
            make_cookie(
                name=spec.name,
                value=spec.value,
                domain=domain,
                path=spec.path or "/",
                secure=spec.secure,
                discard=False,
                rest={"HttpOnly": None},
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


def provider_profile_cache_key(steam_id: str) -> str:
    return f"profile:{avatar_store.KIND_PROVIDERS}:{steam_id}"


def fetch_cached_user_summary(
    steam_id: str, *, force: bool = False
) -> dict[str, Any] | None:
    """读取单个 Steam 用户的完整公开资料摘要（含 communityvisibilitystate）。

    - 公开资料缓存 ``STEAM_USER_PROFILE_CACHE_TTL_SECONDS``（默认 30 分钟）；
    - 私密资料或未找到短缓存 ``STEAM_USER_PROFILE_NEGATIVE_TTL_SECONDS``（默认 60 秒）；
    - 走 Singleflight + L1/L2，供社区荣誉公开性校验与绑定预览共用。
    """

    cache_key = f"steam:player_summary:{steam_id}"
    public_ttl = config.STEAM_USER_PROFILE_CACHE_TTL_SECONDS
    negative_ttl = config.STEAM_USER_PROFILE_NEGATIVE_TTL_SECONDS

    def _load() -> dict[str, Any]:
        summaries = steam_service.fetch_player_summaries([steam_id])
        summary = summaries.get(steam_id)
        if not isinstance(summary, dict):
            return {"found": False, "public": False, "summary": None}
        try:
            visibility = int(summary.get("communityvisibilitystate") or 0)
        except (TypeError, ValueError):
            visibility = 0
        return {"found": True, "public": visibility == 3, "summary": summary}

    envelope = app_cache.get_or_load(
        cache_key,
        _load,
        ttl=public_ttl,
        ttl_fn=lambda data: public_ttl if data.get("public") else negative_ttl,
        tags=(_USER_SUMMARY_TAG,),
        use_redis=True,
        force=force,
        clone=True,
    ).value
    summary = envelope.get("summary") if isinstance(envelope, dict) else None
    return dict(summary) if isinstance(summary, dict) else None


def fetch_cached_profiles(
    kind: str,
    steam_ids: list[str],
    *,
    api_keys: dict[str, str] | None = None,
    force: bool = False,
) -> dict[str, dict[str, str | None]]:
    """读取玩家资料（头像 + 昵称），先查 L1/L2/L3 多级缓存，缺失时单飞批量回源。

    - 服务账号资料（``providers``）按 ``DailySchedule`` 24h 持久化到 L3，重启不丢失；
    - 普通用户资料（``users``）走 L1+L2 30 分钟缓存。
    """

    is_provider = kind == avatar_store.KIND_PROVIDERS
    ttl = (
        config.STEAM_PROVIDER_PROFILE_CACHE_TTL_SECONDS
        if is_provider
        else config.STEAM_USER_PROFILE_CACHE_TTL_SECONDS
    )
    result: dict[str, dict[str, str | None]] = {}
    missing: list[str] = []

    for steam_id in dict.fromkeys(steam_ids):
        cache_key = f"profile:{kind}:{steam_id}"
        if not force:
            cached = app_cache.get_with_status(
                cache_key, clone=True, allow_stale=is_provider
            )
            if cached is not None and isinstance(cached[0], dict):
                result[steam_id] = dict(cached[0])
                continue
            if is_provider:
                meta = refresh_coordinator.store.get(cache_key)
                if meta is not None and meta.has_payload and isinstance(meta.payload, dict):
                    app_cache.set(
                        cache_key,
                        dict(meta.payload),
                        ttl=ttl,
                        swr_ttl=_PROFILE_STALE_SECONDS,
                        tags=(_PROVIDER_PROFILE_TAG,),
                        use_redis=True,
                    )
                    result[steam_id] = dict(meta.payload)
                    continue
        missing.append(steam_id)

    if missing:
        flight_key = f"profiles:{kind}:{','.join(sorted(missing))}:{'f' if force else 'm'}"

        def _batch_load() -> dict[str, dict[str, str | None]]:
            summaries = _fetch_player_summaries_with_account_keys(
                kind, missing, api_keys=api_keys
            )
            batch: dict[str, dict[str, str | None]] = {}
            for steam_id in missing:
                cache_key = f"profile:{kind}:{steam_id}"
                summary = summaries.get(steam_id)
                if summary:
                    profile = _profile_from_summary(summary)
                    if is_provider:
                        refresh_coordinator.put_snapshot(
                            cache_key,
                            CATEGORY_PROVIDER_PROFILE,
                            profile,
                            ttl_seconds=ttl,
                            stale_seconds=_PROFILE_STALE_SECONDS,
                            tags=(_PROVIDER_PROFILE_TAG,),
                            use_redis=True,
                        )
                    else:
                        app_cache.set(
                            cache_key,
                            profile,
                            ttl=ttl,
                            tags=(_USER_SUMMARY_TAG,),
                            use_redis=True,
                        )
                    batch[steam_id] = dict(profile)
                else:
                    fallback = {
                        "avatar_url": avatar_store.cached_url(kind, steam_id),
                        "personaname": avatar_store.cached_name(kind, steam_id),
                    }
                    if fallback["avatar_url"] or fallback["personaname"]:
                        app_cache.set(
                            cache_key,
                            fallback,
                            ttl=config.STEAM_USER_PROFILE_NEGATIVE_TTL_SECONDS,
                            tags=(_PROVIDER_PROFILE_TAG if is_provider else _USER_SUMMARY_TAG,),
                            use_redis=False,
                        )
                    batch[steam_id] = fallback
            return batch

        loaded = _profile_flight.do(flight_key, _batch_load)
        result.update(loaded)

    return result


def _localize_profile_entry(
    kind: str,
    steam_id: str,
    profile: dict[str, str | None],
    *,
    preferred_name: str | None = None,
    fill_cached_name: bool = False,
    fallback_to_cached_url: bool = True,
) -> tuple[str | None, str | None]:
    """统一解析昵称、写入名字缓存并将远端头像异步本地化。"""

    if fill_cached_name and not profile.get("personaname"):
        cached_name = avatar_store.cached_name(kind, steam_id)
        if cached_name:
            profile["personaname"] = cached_name
    resolved_name = preferred_name or profile.get("personaname")
    avatar_store.save_name(kind, steam_id, resolved_name)
    source_avatar = profile.get("avatar_url")
    if source_avatar and source_avatar.startswith(f"{avatar_store.PUBLIC_BASE}/"):
        avatar_url: str | None = source_avatar
    else:
        avatar_url = avatar_store.localize_url(kind, steam_id, source_avatar, resolved_name)
        if not avatar_url and fallback_to_cached_url:
            avatar_url = avatar_store.cached_url(kind, steam_id)
    profile["avatar_url"] = avatar_url
    return resolved_name, avatar_url


def refresh_provider_profiles_if_due(
    *, force: bool = False, db: Any = None
) -> tuple[bool, str]:
    """每日北京时间 04:00 后台刷新全部启用服务账号的昵称与本地化头像。"""

    accounts = list_accounts()
    if not accounts:
        return False, "no_accounts"

    marker_key = "profile:providers:__daily__"

    def _refresh_all() -> dict[str, dict[str, str | None]]:
        api_keys = {
            account.steam_id: account.api_key
            for account in accounts
            if account.api_key
        }
        profiles = fetch_cached_profiles(
            avatar_store.KIND_PROVIDERS,
            [account.steam_id for account in accounts],
            api_keys=api_keys,
            force=True,
        )
        for account in accounts:
            profile = profiles.get(account.steam_id) or {}
            _localize_profile_entry(
                avatar_store.KIND_PROVIDERS,
                account.steam_id,
                profile,
                preferred_name=account.nickname,
                fallback_to_cached_url=False,
            )
        return profiles

    return refresh_coordinator.refresh_if_daily_due(
        marker_key,
        CATEGORY_PROVIDER_PROFILE,
        _refresh_all,
        ttl_seconds=config.STEAM_PROVIDER_PROFILE_CACHE_TTL_SECONDS,
        tz_name=config.STEAM_DAILY_REFRESH_TIMEZONE,
        refresh_hour=config.STEAM_DAILY_REFRESH_HOUR,
        stale_seconds=_PROFILE_STALE_SECONDS,
        tags=(_PROVIDER_PROFILE_TAG,),
        use_redis=True,
        force=force,
        db=db,
    )


def remember_steam_profile(
    kind: str,
    steam_id: str,
    summary: dict[str, Any],
    *,
    name: str | None = None,
) -> dict[str, str | None]:
    """写入资料缓存并触发非阻塞头像本地化（绝不阻塞请求主路径）。"""

    profile = _profile_from_summary(summary)
    ttl = (
        config.STEAM_PROVIDER_PROFILE_CACHE_TTL_SECONDS
        if kind == avatar_store.KIND_PROVIDERS
        else config.STEAM_USER_PROFILE_CACHE_TTL_SECONDS
    )
    app_cache.set(
        f"profile:{kind}:{steam_id}",
        profile,
        ttl=ttl,
        use_redis=True,
    )
    _localize_profile_entry(
        kind,
        steam_id,
        profile,
        preferred_name=name,
        fallback_to_cached_url=False,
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
        _localize_profile_entry(
            avatar_store.KIND_PROVIDERS,
            account.steam_id,
            profile,
            preferred_name=account.nickname,
            fill_cached_name=True,
            fallback_to_cached_url=True,
        )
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
    profile = dict(profiles.get(steam_id) or {"avatar_url": None, "personaname": None})
    name, avatar_url = _localize_profile_entry(
        avatar_store.KIND_PROVIDERS,
        steam_id,
        profile,
        fill_cached_name=True,
        fallback_to_cached_url=True,
    )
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
    """提取 steamcommunity.com 域下的会话 Cookie（复用通用按域提取）。"""

    return _extract_domain_cookies(jar, "steamcommunity.com", before=before)


def _apply_community_cookies(
    jar: CookieJar, cookies: tuple[_CachedCommunityCookie, ...]
) -> None:
    """把缓存的 steamcommunity.com Cookie 注入新 CookieJar（复用通用按域注入）。"""

    _apply_domain_cookies(jar, "steamcommunity.com", cookies)


def invalidate_community_session(profile_steam_id: str) -> None:
    """主动清除指定服务账号的社区会话缓存（如 AJAX 遭遇 401/403 或 session 失效时）。"""

    with _community_session_lock:
        _community_session_cache.pop(profile_steam_id, None)


def clear_community_session_cache() -> None:
    """清空全部社区会话缓存（用于测试或全量重载）。"""

    with _community_session_lock:
        _community_session_cache.clear()


def _community_jwt_state(jar: CookieJar, expected_steam_id: str) -> str:
    """判断 CookieJar 中 steamcommunity.com 的 steamLoginSecure 状态。

    返回值：
    - ``valid``：存在未过期且归属一致的 JWT；
    - ``expired``：存在可解析的 JWT，但全部已过期或归属不匹配（需经 ``jwt/refresh`` 换发）；
    - ``opaque``：存在非 JWT 格式的旧/测试占位 Cookie；
    - ``missing``：缺少 ``steamcommunity.com`` 域下的 ``steamLoginSecure``。
    """

    now = int(time.time())
    saw_jwt = False
    saw_opaque = False

    for cookie in jar:
        if cookie.name != "steamLoginSecure":
            continue
        domain = (cookie.domain or "").lower().lstrip(".")
        if domain != "steamcommunity.com":
            continue
        raw_value = unquote(cookie.value or "").strip()
        if not raw_value:
            continue
        if "||" not in raw_value:
            saw_opaque = True
            continue
        steam_id, token = raw_value.split("||", 1)
        token = token.strip()
        payload = _decode_jwt_payload(token)
        if payload is None:
            saw_opaque = True
            continue
        saw_jwt = True
        if steam_id.strip() != expected_steam_id:
            continue
        sub = str(payload.get("sub") or "").strip()
        if sub and sub != expected_steam_id:
            continue
        exp = parse_optional_int(payload.get("exp"))
        if exp is not None and exp > now + _JWT_EXPIRY_LEEWAY_SECONDS:
            return "valid"

    if saw_jwt:
        return "expired"
    if saw_opaque:
        return "opaque"
    return "missing"


def _has_login_refresh_cookie(jar: CookieJar) -> bool:
    """判断 CookieJar 是否携带 login.steampowered.com 的 steamRefresh_steam。"""

    for cookie in jar:
        if cookie.name != "steamRefresh_steam":
            continue
        domain = (cookie.domain or "").lower().lstrip(".")
        if domain == "login.steampowered.com" and (cookie.value or "").strip():
            return True
    return False


def prepare_community_cookie_jar(account: ServiceAccount) -> CookieJar:
    """构造可供 steamcommunity.com 请求使用的 CookieJar；若社区 JWT 已过期则先换发。"""

    jar = cookie_jar(account)
    if (
        _community_jwt_state(jar, account.steam_id) in ("expired", "missing")
        and _has_login_refresh_cookie(jar)
    ):
        ensure_community_session_with_source(jar, account.steam_id)
    return jar


def ensure_community_session_with_source(
    jar: CookieJar,
    profile_steam_id: str,
    *,
    force: bool = False,
) -> tuple[str, bool]:
    """确保 CookieJar 具备 steamcommunity.com 会话，返回 ``(session_id, from_cache)``。

    浏览器访问社区页面时 Steam 会下发 ``sessionid``；但当 ``steamcommunity.com`` 的
    ``steamLoginSecure`` JWT 已过期时，直接访问公开的 ``/profiles/<id>/`` 页面可能只返回
    游客 ``sessionid`` 而不会自动重定向到 ``login.steampowered.com/jwt/refresh``。
    因此检测到社区 JWT 过期/缺失且持有 ``steamRefresh_steam`` 时，先显式走
    ``https://login.steampowered.com/jwt/refresh?redir=...`` 换发新鲜的社区登录态，
    再把 ``steamcommunity.com`` 域下的会话 Cookie 缓存在进程内存中复用。
    """

    if not force:
        session_id = _jar_session_id(jar, ("steamcommunity.com",))
        if session_id and _community_jwt_state(jar, profile_steam_id) in ("valid", "opaque"):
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
            probe_jar = CookieJar()
            for cookie in jar:
                probe_jar.set_cookie(cookie)
            _apply_community_cookies(probe_jar, entry.cookies)
            if _community_jwt_state(probe_jar, profile_steam_id) in ("valid", "opaque"):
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
        profile_url = f"{steam_service.STEAM_COMMUNITY_BASE}/profiles/{profile_steam_id}/"
        jwt_state_before = _community_jwt_state(jar, profile_steam_id)
        use_jwt_refresh = _has_login_refresh_cookie(jar) and (
            force or jwt_state_before in ("expired", "missing")
        )
        final_url = ""
        for attempt in range(2):
            if attempt > 0:
                jar.clear()
                for cookie in initial_cookies:
                    jar.set_cookie(cookie)
            try:
                if use_jwt_refresh:
                    _, final_url = steam_service.request_text_get_with_jar(
                        "https://login.steampowered.com/jwt/refresh",
                        jar,
                        params={"redir": profile_url},
                        headers={"Referer": f"{steam_service.STEAM_COMMUNITY_BASE}/"},
                        timeout=steam_service.STEAM_HTTP_TIMEOUT_SECONDS,
                    )
                else:
                    _, final_url = steam_service.request_text_get_with_jar(
                        profile_url,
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
        if use_jwt_refresh and not session_id:
            _, final_url = steam_service.request_text_get_with_jar(
                profile_url,
                jar,
                timeout=steam_service.STEAM_HTTP_TIMEOUT_SECONDS,
            )
            lowered_url = (final_url or "").lower()
            if "/login/" in lowered_url or "login.steampowered.com" in lowered_url:
                invalidate_community_session(profile_steam_id)
                raise SteamServiceError(
                    "Steam service cookie is invalid or expired; update STEAM_AWARD_ACCOUNT_CONFIG",
                    status_code=502,
                    code="cookie_expired",
                )
            session_id = _jar_session_id(jar, ("steamcommunity.com",))

        if _community_jwt_state(jar, profile_steam_id) == "expired":
            invalidate_community_session(profile_steam_id)
            raise SteamServiceError(
                "Steam service cookie is invalid or expired; update STEAM_AWARD_ACCOUNT_CONFIG",
                status_code=502,
                code="cookie_expired",
            )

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
            make_cookie(
                name=name,
                value=value,
                domain=normalized,
                domain_initial_dot=False,
                path="/",
                secure=True,
                discard=False,
            )
        )


def wallet_balance_cache_key(steam_id: str) -> str:
    return f"service:wallet_balance:{steam_id}"


def _balance_error_cache_key(steam_id: str) -> str:
    return f"service:wallet_balance_err:{steam_id}"


def _format_wallet_amount(cents: int, currency: str | None) -> str:
    return game_pricing.format_price_cents(cents, currency, thousands=True)


def _fetch_wallet_balance_upstream(account: ServiceAccount) -> dict[str, Any]:
    """实时向 Steam 商店账户页拉取钱包余额；失败抛 SteamServiceError 交由编排器记录退避。"""

    steam_id = account.steam_id
    session_id, login_secure = store_credentials(account)
    if not session_id or not login_secure:
        raise SteamServiceError(
            "Steam service store session is not configured",
            status_code=503,
            code="service_session_missing",
        )

    session_steam_id = extract_steam_id_from_login_secure(login_secure)
    if session_steam_id is not None and session_steam_id != steam_id:
        raise SteamServiceError(
            "Steam service store session does not belong to the service account",
            status_code=503,
            code="service_session_mismatch",
        )

    raw = steam_service.fetch_wallet_balance(
        session_id,
        login_secure,
        cookie_jar=cookie_jar(account),
    )
    return {
        "balance_status": WalletBalanceStatus.READY.value,
        "balance_cents": raw.get("balance_cents"),
        "balance_currency": raw.get("balance_currency"),
        "balance_formatted": raw.get("balance_formatted"),
        "balance_error": None,
    }


def cached_wallet_balance(
    account: ServiceAccount, *, refresh: bool = False
) -> dict[str, Any]:
    """服务账号 Steam 钱包余额（L1+L2+L3 持久化 + Singleflight + 30m 常规 / 30s 脏刷新）。

    - ``refresh=False``（浏览与默认读）：优先读 L1/L2/L3 缓存，不阻塞请求回源；
      仅冷启动无任何历史快照时通过 Singleflight 首拉一次，失败短缓存 60s 防止狂刷；
    - ``refresh=True``（方案 A 余量吃紧兜底 / 后台调度 / 管理端手动刷新）：单飞回源并更新三层快照。
    """

    steam_id = account.steam_id
    cache_key = wallet_balance_cache_key(steam_id)
    err_key = _balance_error_cache_key(steam_id)
    ttl = config.STEAM_SERVICE_BALANCE_CACHE_TTL_SECONDS

    if not refresh:
        cached_err = app_cache.get(err_key, clone=True)
        if isinstance(cached_err, dict):
            return cached_err

    try:
        value, _ = refresh_coordinator.read_snapshot(
            cache_key,
            CATEGORY_WALLET_BALANCE,
            lambda: _fetch_wallet_balance_upstream(account),
            ttl_seconds=ttl,
            stale_seconds=_WALLET_STALE_SECONDS,
            tags=(_WALLET_BALANCE_TAG,),
            use_redis=True,
            force=refresh,
            cache_only=not refresh,
            clone=True,
        )
        app_cache.invalidate(err_key)
        return dict(value) if isinstance(value, dict) else unknown_wallet_balance()
    except SteamServiceError as exc:
        result = unknown_wallet_balance(exc.detail)
        if not refresh:
            app_cache.set(
                err_key,
                result,
                ttl=min(60.0, ttl),
                tags=(_WALLET_BALANCE_TAG,),
                use_redis=False,
            )
        return result


def mark_wallet_balance_dirty(
    steam_id: str | None, reason: str, *, db: Any = None
) -> None:
    """标记指定服务账号钱包余额为脏，由后台 30 秒节流窗口合并主动刷新。"""

    if not steam_id:
        return
    refresh_coordinator.mark_dirty(
        wallet_balance_cache_key(steam_id),
        CATEGORY_WALLET_BALANCE,
        reason,
        db=db,
    )


def optimistic_deduct_wallet_balance(
    steam_id: str | None,
    spent_cents: int | None,
    *,
    reason: str = "game_order_purchased",
    db: Any = None,
) -> None:
    """自动购买扣款成功后立即乐观扣减本地缓存余额，并标脏待 30 秒窗口回源校平。"""

    if not steam_id:
        return
    cache_key = wallet_balance_cache_key(steam_id)
    ttl = config.STEAM_SERVICE_BALANCE_CACHE_TTL_SECONDS

    with _wallet_optimistic_lock:
        current: dict[str, Any] | None = None
        hit = app_cache.get_with_status(cache_key, clone=True, allow_stale=True)
        if hit is not None and isinstance(hit[0], dict):
            current = dict(hit[0])
        else:
            meta = refresh_coordinator.store.get(cache_key, db=db)
            if meta is not None and meta.has_payload and isinstance(meta.payload, dict):
                current = dict(meta.payload)

        if (
            current is not None
            and current.get("balance_status") == WalletBalanceStatus.READY
            and current.get("balance_cents") is not None
            and spent_cents is not None
            and int(spent_cents) > 0
        ):
            new_cents = max(0, int(current["balance_cents"]) - int(spent_cents))
            updated = {
                **current,
                "balance_cents": new_cents,
                "balance_formatted": _format_wallet_amount(
                    new_cents, current.get("balance_currency")
                ),
            }
            refresh_coordinator.update_optimistic(
                cache_key,
                CATEGORY_WALLET_BALANCE,
                updated,
                ttl_seconds=ttl,
                stale_seconds=_WALLET_STALE_SECONDS,
                tags=(_WALLET_BALANCE_TAG,),
                use_redis=True,
                dirty_reason=reason,
                db=db,
            )
            return

        mark_wallet_balance_dirty(steam_id, reason, db=db)


def refresh_wallet_balance_if_due(
    account: ServiceAccount, *, force: bool = False, db: Any = None
) -> tuple[bool, str]:
    """后台调度入口：常规 30 分钟保底，有订单脏标记时按 30 秒节流刷新。"""

    cache_key = wallet_balance_cache_key(account.steam_id)
    refreshed, reason = refresh_coordinator.refresh_if_periodic_or_dirty(
        cache_key,
        CATEGORY_WALLET_BALANCE,
        lambda: _fetch_wallet_balance_upstream(account),
        base_interval=config.STEAM_SERVICE_BALANCE_CACHE_TTL_SECONDS,
        dirty_interval=config.STEAM_SERVICE_BALANCE_DIRTY_INTERVAL_SECONDS,
        stale_seconds=_WALLET_STALE_SECONDS,
        tags=(_WALLET_BALANCE_TAG,),
        use_redis=True,
        force=force,
        db=db,
    )
    if refreshed:
        app_cache.invalidate(_balance_error_cache_key(account.steam_id))
    return refreshed, reason


# --- 商店 WebAPI Token（web:store JWT）与结账域会话缓存 ---

_JWT_EXPIRY_LEEWAY_SECONDS = 60
_TOKEN_DYNAMIC_TTL_LEEWAY_SECONDS = 300
_TOKEN_MAX_CACHE_SECONDS = 43200.0
_STORE_TOKEN_CACHE_SECONDS = 1800.0
_CHECKOUT_HOST = "checkout.steampowered.com"
_CHECKOUT_SESSION_TTL_SECONDS = 1800.0

_checkout_session_lock = threading.Lock()
_checkout_session_cache: dict[str, _CachedCommunitySession] = {}
_checkout_session_flight: Singleflight[tuple[tuple[_CachedCommunityCookie, ...], str]] = (
    Singleflight()
)


def _decode_jwt_payload(token: str) -> dict[str, Any] | None:
    parts = token.split(".")
    if len(parts) != 3 or not parts[1]:
        return None
    padding = "=" * (-len(parts[1]) % 4)
    try:
        raw = base64.urlsafe_b64decode(parts[1] + padding)
        payload = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def jwt_cache_ttl_seconds(
    token: str,
    *,
    default_ttl: float = _STORE_TOKEN_CACHE_SECONDS,
    leeway_seconds: int = _TOKEN_DYNAMIC_TTL_LEEWAY_SECONDS,
    max_ttl: float = _TOKEN_MAX_CACHE_SECONDS,
) -> float:
    """按 JWT ``exp`` 动态计算缓存时长：``min(max(exp - now - 300, 60), 43200)``。"""

    payload = _decode_jwt_payload(token)
    if payload is None:
        return default_ttl
    exp = parse_optional_int(payload.get("exp"))
    if exp is None:
        return default_ttl
    remaining = float(exp - int(time.time()) - leeway_seconds)
    return min(max(remaining, 60.0), max_ttl)


def _extract_domain_jwt_from_jar(
    jar: CookieJar,
    expected_steam_id: str,
    domains: tuple[str, ...],
    *,
    min_ttl_seconds: int = _JWT_EXPIRY_LEEWAY_SECONDS,
) -> str | None:
    """从 CookieJar 指定域名的 steamLoginSecure 中提取未过期 JWT，按 exp 取最新。"""

    wanted = {d.lower().lstrip(".") for d in domains}
    now = int(time.time())
    best_exp = -1
    best_token: str | None = None

    for cookie in jar:
        if cookie.name != "steamLoginSecure":
            continue
        domain = (cookie.domain or "").lower().lstrip(".")
        if domain not in wanted:
            continue
        raw_value = unquote(cookie.value or "")
        if "||" not in raw_value:
            continue
        steam_id, token = raw_value.split("||", 1)
        if steam_id.strip() != expected_steam_id:
            continue
        token = token.strip()
        payload = _decode_jwt_payload(token)
        if payload is None:
            continue
        sub = str(payload.get("sub") or "").strip()
        if sub and sub != expected_steam_id:
            continue
        exp = parse_optional_int(payload.get("exp"))
        if exp is None or exp <= now + min_ttl_seconds:
            continue
        if exp > best_exp:
            best_exp = exp
            best_token = token

    return best_token


def invalidate_store_webapi_token(steam_id: str) -> None:
    """主动失效指定服务账号缓存的 web:store JWT。"""

    app_cache.invalidate(f"award:token:{steam_id}")


def store_webapi_token(
    account: ServiceAccount,
    *,
    force: bool = False,
    timeout: float | None = None,
    max_attempts: int = 3,
    html_fallback: Callable[[str], str | None] | None = None,
    invalid_detail: str = "Steam store session is invalid or expired; update the service account cookies",
    invalid_code: str = "service_session_invalid",
    unavailable_detail: str | None = None,
    unavailable_code: str | None = None,
) -> str:
    """获取服务账号的商店 webapi_token（web:store JWT），供 IAccountCartService 与社区奖励共用。

    缓存键统一归口于 ``award:token:{steam_id}``；配置中商店域 JWT 未过期时
    零外部 HTTP 请求直接复用，否则访问商店页跟随 ``jwt/refresh`` 换发新 JWT。
    """

    def _load() -> str:
        jar = cookie_jar(account)
        store_domains = ("store.steampowered.com", "steampowered.com")
        if not force:
            direct = _extract_domain_jwt_from_jar(jar, account.steam_id, store_domains)
            if direct:
                return direct

        headers = {
            "Referer": f"{STEAM_STORE_BASE}/points/shop/",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        }
        html = ""
        final_url = ""
        attempts = max(1, max_attempts)
        for attempt in range(attempts):
            request_jar = jar if attempt == 0 else cookie_jar(account)
            try:
                html, final_url = steam_service.request_text_get_with_jar(
                    f"{STEAM_STORE_BASE}/points/shop/c/awards/",
                    request_jar,
                    {"l": "schinese"},
                    headers=headers,
                    timeout=timeout,
                )
                jar = request_jar
                break
            except SteamServiceError as exc:
                if exc.upstream_status in (302, 401, 403):
                    raise SteamServiceError(
                        invalid_detail,
                        status_code=502,
                        code=invalid_code,
                    ) from exc
                if exc.upstream_status is None and attempt < attempts - 1:
                    time.sleep(0.25 * (attempt + 1))
                    continue
                if unavailable_detail is not None:
                    raise SteamServiceError(
                        unavailable_detail,
                        status_code=502,
                        code=unavailable_code,
                    ) from exc
                raise

        lowered_url = (final_url or "").lower()
        if "/login/" in lowered_url or "login.steampowered.com" in lowered_url:
            raise SteamServiceError(
                invalid_detail,
                status_code=502,
                code=invalid_code,
            )

        token = _extract_domain_jwt_from_jar(jar, account.steam_id, store_domains)
        if not token and html_fallback is not None:
            token = html_fallback(html)
        if token:
            return token

        raise SteamServiceError(
            invalid_detail,
            status_code=502,
            code=invalid_code,
        )

    return app_cache.get_or_load(
        f"award:token:{account.steam_id}",
        _load,
        ttl=_STORE_TOKEN_CACHE_SECONDS,
        ttl_fn=jwt_cache_ttl_seconds,
        tags=("service_accounts", "award_service"),
        force=force,
    ).value


def _extract_domain_cookies(
    jar: CookieJar,
    target_domain: str,
    before: dict[tuple[str, str, str], str] | None = None,
) -> tuple[_CachedCommunityCookie, ...]:
    wanted = target_domain.lower().lstrip(".")
    chosen: dict[str, tuple[bool, _CachedCommunityCookie]] = {}
    for cookie in jar:
        domain = (cookie.domain or "").lower().lstrip(".")
        if domain != wanted:
            continue
        key = (cookie.domain or "", cookie.path or "/", cookie.name)
        value = cookie.value or ""
        is_updated = before is not None and before.get(key) != value
        item = _CachedCommunityCookie(
            name=cookie.name,
            value=value,
            domain=cookie.domain or wanted,
            domain_initial_dot=bool(cookie.domain_initial_dot),
            path=cookie.path or "/",
            secure=bool(cookie.secure),
            expires=cookie.expires,
        )
        existing = chosen.get(cookie.name)
        if existing is None or (is_updated and not existing[0]):
            chosen[cookie.name] = (is_updated, item)
    return tuple(entry[1] for entry in chosen.values())


def _apply_domain_cookies(
    jar: CookieJar,
    target_domain: str,
    cookies: tuple[_CachedCommunityCookie, ...],
) -> None:
    wanted = target_domain.lower().lstrip(".")
    names = {item.name for item in cookies}
    to_remove = [
        (cookie.domain, cookie.path, cookie.name)
        for cookie in jar
        if (cookie.domain or "").lower().lstrip(".") == wanted
        and cookie.name in names
    ]
    for domain, path, name in to_remove:
        try:
            jar.clear(domain, path, name)
        except KeyError:
            pass
    for item in cookies:
        jar.set_cookie(
            make_cookie(
                name=item.name,
                value=item.value,
                domain=item.domain,
                domain_initial_dot=item.domain_initial_dot,
                path=item.path,
                secure=item.secure,
                expires=item.expires,
            )
        )


def checkout_session(
    account: ServiceAccount,
    *,
    force: bool = False,
    timeout: float | None = None,
) -> tuple[CookieJar, str]:
    """返回持有有效 ``checkout.steampowered.com`` 会话的 ``(CookieJar, checkout_session_id)``。

    ``checkout.steampowered.com`` 使用独立的 ``sessionid`` 与 ``steamLoginSecure``；
    热态（缓存或配置里已带未过期 JWT + sessionid）零额外 HTTP 请求，
    冷态或过期时访问一次 ``/checkout/?accountcart=1`` 跟随 ``jwt/refresh`` 并缓存。
    """

    jar = cookie_jar(account)
    fingerprint = _community_cookie_fingerprint(jar)
    now = time.monotonic()

    if not force:
        with _checkout_session_lock:
            entry = _checkout_session_cache.get(account.steam_id)
        if (
            entry is not None
            and entry.fingerprint == fingerprint
            and now - entry.cached_at < _CHECKOUT_SESSION_TTL_SECONDS
        ):
            _apply_domain_cookies(jar, _CHECKOUT_HOST, entry.cookies)
            if _extract_domain_jwt_from_jar(jar, account.steam_id, (_CHECKOUT_HOST,)):
                return jar, entry.session_id

        # 配置文件自身已经带了有效的 checkout 域 JWT 与 sessionid 时，直接复用零请求。
        existing_sid = _jar_session_id(jar, (_CHECKOUT_HOST,))
        if existing_sid and _extract_domain_jwt_from_jar(
            jar, account.steam_id, (_CHECKOUT_HOST,)
        ):
            return jar, existing_sid

    def _bootstrap() -> tuple[tuple[_CachedCommunityCookie, ...], str]:
        boot_jar = cookie_jar(account)
        before = {
            (c.domain or "", c.path or "/", c.name): (c.value or "")
            for c in boot_jar
            if (c.domain or "").lower().lstrip(".") == _CHECKOUT_HOST
        }
        final_url = ""
        for attempt in range(3):
            request_jar = boot_jar if attempt == 0 else cookie_jar(account)
            try:
                _, final_url = steam_service.request_text_get_with_jar(
                    f"https://{_CHECKOUT_HOST}/checkout/?accountcart=1",
                    request_jar,
                    headers={"Referer": f"{STEAM_STORE_BASE}/cart/"},
                    timeout=timeout,
                )
                boot_jar = request_jar
                break
            except SteamServiceError as exc:
                if exc.upstream_status is None and attempt < 2:
                    time.sleep(0.25 * (attempt + 1))
                    continue
                raise
        lowered = (final_url or "").lower()
        if "/login/" in lowered or "login.steampowered.com" in lowered:
            raise SteamServiceError(
                "Steam checkout session is invalid or expired; update the service account cookies",
                status_code=502,
                code="service_session_invalid",
            )
        sid = _jar_session_id(boot_jar, (_CHECKOUT_HOST,))
        if not sid:
            raise SteamServiceError(
                "Steam checkout did not issue a sessionid; update the service account cookies",
                status_code=502,
                code="service_session_invalid",
            )
        cookies = _extract_domain_cookies(boot_jar, _CHECKOUT_HOST, before=before)
        with _checkout_session_lock:
            _checkout_session_cache[account.steam_id] = _CachedCommunitySession(
                cached_at=time.monotonic(),
                fingerprint=fingerprint,
                session_id=sid,
                cookies=cookies,
            )
        return cookies, sid

    flight_key = f"{account.steam_id}:{fingerprint}:{'force' if force else 'miss'}"
    cookies, sid = _checkout_session_flight.do(flight_key, _bootstrap)
    _apply_domain_cookies(jar, _CHECKOUT_HOST, cookies)
    return jar, sid
