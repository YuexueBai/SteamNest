"""Steam 社区奖励（Community Awards）访问层。

Steam 没有公开的社区奖励 API，但 Steam 商店/社区页面自身使用
``ILoyaltyRewardsService`` 的内部接口（GetSummary / GetReactionConfig /
GetReactions / AddReaction）。本模块集中封装账号配置、webapi token 获取、
点数与奖励查询，供 ``award_orders`` 复用。

安全约定：Cookie、webapi token 只在内部使用，绝不写入日志、异常文案或 API 响应。
"""

import json
import logging
import re
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from html import unescape
from http.cookiejar import Cookie, CookieJar
from pathlib import Path

from app.config import (
    STEAM_AWARD_ACCOUNT_CONFIG,
    STEAM_AWARD_PROVIDER_STEAM_IDS,
    STEAM_AWARD_REQUEST_TIMEOUT_SECONDS,
    STEAM_COMMUNITY_BASE,
    STEAM_STORE_BASE,
    STEAM_WEB_API_BASE,
)
from app.framework.cache import app_cache
from app.steam_service import SteamServiceError
from app import steam_service

logger = logging.getLogger(__name__)

_LOYALTY_BASE = f"{STEAM_WEB_API_BASE}/ILoyaltyRewardsService"
_LOYALTYSTORE_RE = re.compile(r'data-loyaltystore="([^"]*)"', re.IGNORECASE)
_PROFILE_TARGET_TYPE = 3

# webapi token 的有效期远长于单次请求；失败时（401/403）会主动失效并重新获取。
_TOKEN_CACHE_SECONDS = 1800.0
# GetReactionConfig 社区奖励目录极少变化；L1+L2 缓存 30 分钟，SWR 宽限 24 小时。
_REACTION_CONFIG_TTL_SECONDS = 1800.0
_REACTION_CONFIG_SWR_SECONDS = 86400.0
_CACHE_TAG = "award_service"

# 账号配置文件按 (path, mtime_ns, size) 热重载缓存，避免每次请求重复读盘解析 JSON。
_config_cache_lock = threading.Lock()
_config_cache_sig: tuple[str, int, int] | None = None
_config_cache_accounts: list["AwardProvider"] = []

_PROVIDER_NOT_CONFIGURED = "Steam award provider accounts are not configured"


@dataclass(frozen=True)
class AwardCookie:
    """配置文件中带域名作用域的 Cookie，用于像浏览器一样完成会话刷新。"""

    name: str
    value: str
    domain: str = ".steampowered.com"
    path: str = "/"
    secure: bool = True


@dataclass(frozen=True)
class AwardProvider:
    steam_id: str
    nickname: str | None
    cookie: str
    cookie_items: tuple[AwardCookie, ...] = ()
    api_key: str | None = None


def _as_int(value: object) -> int | None:
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _localized_text(value: object) -> str | None:
    """Steam 有时返回字符串，有时返回 {语言: 文案} 的字典。"""

    if isinstance(value, str):
        text = value.strip()
        return text or None
    if isinstance(value, dict):
        for key in ("schinese", "zh", "english", "en"):
            text = value.get(key)
            if isinstance(text, str) and text.strip():
                return text.strip()
        for text in value.values():
            if isinstance(text, str) and text.strip():
                return text.strip()
    return None


def _now_timestamp() -> int:
    return int(datetime.now(tz=timezone.utc).timestamp())


def _enabled_steam_ids() -> set[str]:
    return {
        item.strip()
        for item in STEAM_AWARD_PROVIDER_STEAM_IDS.split(",")
        if len(item.strip()) == 17 and item.strip().isdigit()
    }


def _cookie_header_from_payload(payload: object) -> str:
    """把配置文件中的 Cookie 负载（列表/字典/字符串）统一成请求头。"""

    if isinstance(payload, str):
        try:
            return steam_service.normalize_cookie_text(payload)
        except SteamServiceError:
            return ""

    if isinstance(payload, dict):
        # 参考脚本/浏览器导出的结构通常是 {"cookies": [{name, value}, ...]}。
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
        # 同一 Cookie 名可能在多个域名下重复（steamLoginSecure 等）。
        # 先按域名优先级挑出唯一值，再和原始字符串 Cookie 合并。
        pairs = _cookie_pairs_from_items(
            [item for item in payload if isinstance(item, dict)]
        )
        parts.extend(f"{name}={value}" for name, value in pairs.items())
        for item in payload:
            if isinstance(item, str):
                stripped = item.strip()
                if stripped:
                    # 完整 Cookie 串直接保留；单个 name=value 也直接保留。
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


def _cookie_domain_priority(item: dict) -> int:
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


def _cookie_pairs_from_items(items: list[dict]) -> dict[str, str]:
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



def _steam_id_from_cookie(header: str) -> str | None:
    cookies = steam_service.parse_cookie_header(header)
    value = (
        cookies.get("steamLoginSecure")
        or cookies.get("steamid")
        or cookies.get("steamID")
    )
    if not value:
        return None
    steam_id = value.split("||", 1)[0].strip()
    return steam_id if len(steam_id) == 17 and steam_id.isdigit() else None


def _cookie_items_from_payload(payload: object) -> tuple[AwardCookie, ...]:
    """保留配置里的 name/value/domain，供 CookieJar 还原浏览器会话。"""

    if isinstance(payload, dict):
        items: list[object] = [payload]
    elif isinstance(payload, list):
        items = payload
    else:
        return ()

    cookies: list[AwardCookie] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        value = item.get("value")
        if not name or value is None:
            continue
        domain = str(item.get("domain") or "").strip() or ".steampowered.com"
        cookies.append(
            AwardCookie(
                name=name,
                value=str(value),
                domain=domain,
                path=str(item.get("path") or "/"),
                secure=bool(item.get("secure", True)),
            )
        )
    return tuple(cookies)


def _provider_from_reference_entry(entry: dict) -> AwardProvider | None:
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
    if not (len(steam_id) == 17 and steam_id.isdigit()):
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
    return AwardProvider(
        steam_id=steam_id,
        nickname=str(nickname).strip()[:128] if nickname else None,
        cookie=cookie,
        cookie_items=_cookie_items_from_payload(raw_cookies),
        api_key=api_key or None,
    )


def _parse_account_config(text: str) -> list[AwardProvider]:
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise SteamServiceError(
            "Steam award account config is not valid JSON",
            status_code=503,
        ) from exc

    accounts: list[AwardProvider] = []

    def add_from_list(items: object) -> None:
        if not isinstance(items, list):
            return
        for entry in items:
            if isinstance(entry, dict):
                provider = _provider_from_reference_entry(entry)
                if provider is not None:
                    accounts.append(provider)

    if isinstance(payload, list):
        # 参考脚本格式：[{nickname, steamid, cookie: [...]}, ...]
        add_from_list(payload)
    elif isinstance(payload, dict):
        accounts_payload = payload.get("accounts")
        if isinstance(accounts_payload, list):
            add_from_list(accounts_payload)
        else:
            # AutoTrade 格式：{"7656119...": [cookie...], ...}
            for key, value in payload.items():
                if not (isinstance(key, str) and len(key) == 17 and key.isdigit()):
                    continue
                if not isinstance(value, (list, dict)):
                    continue
                if isinstance(value, dict):
                    provider = _provider_from_reference_entry(
                        {**value, "steamid": key}
                    )
                    if provider is not None:
                        accounts.append(provider)
                    continue
                cookie = _cookie_header_from_payload(value)
                if cookie:
                    accounts.append(AwardProvider(steam_id=key, nickname=None, cookie=cookie))

    # 同一 SteamID 重复出现时保留第一条，避免重复展示与占用计算。
    deduped: dict[str, AwardProvider] = {}
    for account in accounts:
        deduped.setdefault(account.steam_id, account)
    return list(deduped.values())


def _legacy_provider() -> AwardProvider | None:
    """未配置账号文件时回退到现有服务账号 Cookie。"""

    if not steam_service.service_cookie_configured():
        return None
    try:
        header = steam_service.service_cookie_header()
    except SteamServiceError:
        return None
    steam_id = steam_service.service_account_steam_id() or _steam_id_from_cookie(header)
    if not steam_id or not header:
        return None
    return AwardProvider(steam_id=steam_id, nickname=None, cookie=header)


def list_provider_accounts() -> list[AwardProvider]:
    """读取并筛选启用列表中的服务账号（按文件 mtime/size 热重载缓存）；未配置时返回 503。"""

    global _config_cache_sig, _config_cache_accounts

    accounts: list[AwardProvider] = []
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
    else:
        legacy = _legacy_provider()
        if legacy is not None:
            accounts = [legacy]

    enabled = _enabled_steam_ids()
    if enabled:
        accounts = [account for account in accounts if account.steam_id in enabled]

    if not accounts:
        raise SteamServiceError(
            _PROVIDER_NOT_CONFIGURED,
            status_code=503,
            code="award_providers_not_configured",
        )
    return accounts


def find_provider(steam_id: str) -> AwardProvider | None:
    for account in list_provider_accounts():
        if account.steam_id == steam_id:
            return account
    return None


def provider_api_key(steam_id: str) -> str | None:
    """读取服务账号配置文件中为指定 SteamID 配置的 api-key；未配置时返回 None。"""

    try:
        account = find_provider(steam_id)
    except SteamServiceError:
        return None
    return account.api_key if account is not None else None


# --- webapi token ---


def _invalidate_token(steam_id: str) -> None:
    app_cache.invalidate(f"award:token:{steam_id}")


def _extract_store_token(html: str) -> str | None:
    match = _LOYALTYSTORE_RE.search(html)
    if match is None:
        return None
    try:
        payload = json.loads(unescape(match.group(1)))
    except (TypeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    token = payload.get("webapi_token") or payload.get("webapiToken")
    return str(token) if token else None


def _chat_token(account: AwardProvider) -> str | None:
    """商店页面解析失败时回退到社区聊天接口的 token。"""

    try:
        payload = steam_service.request_json_get(
            f"{STEAM_COMMUNITY_BASE}/chat/clientjstoken",
            headers={"Cookie": account.cookie},
            timeout=STEAM_AWARD_REQUEST_TIMEOUT_SECONDS,
        )
    except SteamServiceError:
        return None
    if not isinstance(payload, dict):
        return None
    if payload.get("success") in (False, 0, "0"):
        return None
    token = payload.get("token") or payload.get("webapi_token")
    return str(token) if token else None


def _account_cookie_jar(account: AwardProvider) -> CookieJar:
    """把账号配置还原成带域名作用域的 CookieJar。

    没有域名信息时（旧的纯字符串 Cookie）统一挂到 .steampowered.com；
    Steam 的 jwt/refresh 流程要靠浏览器式的域隔离才能拿到刷新后的会话。
    """

    jar = CookieJar()
    specs = account.cookie_items
    if not specs:
        specs = tuple(
            AwardCookie(name=name, value=value)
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


def provider_cookie_jar(account: AwardProvider) -> CookieJar:
    """公开的 CookieJar 构造：好友请求 / 游戏赠送复用同一套域名作用域。"""

    return _account_cookie_jar(account)


def _get_webapi_token(account: AwardProvider, *, force: bool = False) -> str:
    def _load() -> str:
        headers = {
            "Referer": f"{STEAM_STORE_BASE}/points/shop/",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        }
        try:
            # 用 CookieJar 跟随 Steam 的 jwt/refresh 流程；扁平 Cookie 头拿不到刷新后的
            # steamLoginSecure，会表现为 302 重定向循环。
            html, final_url = steam_service.request_text_get_with_jar(
                f"{STEAM_STORE_BASE}/points/shop/c/awards/",
                _account_cookie_jar(account),
                {"l": "schinese"},
                headers=headers,
                timeout=STEAM_AWARD_REQUEST_TIMEOUT_SECONDS,
            )
        except SteamServiceError as exc:
            if exc.upstream_status in (302, 401, 403):
                raise SteamServiceError(
                    "Steam service cookie is invalid or expired; update the award account config",
                    status_code=502,
                    code="cookie_expired",
                ) from exc
            raise SteamServiceError(
                "Steam loyalty store is unavailable; try again later",
                status_code=502,
                code="token_unavailable",
            ) from exc

        lowered_url = final_url.lower()
        if "/login/" in lowered_url or "login.steampowered.com" in lowered_url:
            raise SteamServiceError(
                "Steam service cookie is invalid or expired; update the award account config",
                status_code=502,
                code="cookie_expired",
            )

        token = _extract_store_token(html) or _chat_token(account)
        if not token:
            raise SteamServiceError(
                "Unable to obtain the Steam loyalty token for the service account",
                status_code=502,
                code="token_unavailable",
            )
        return token

    return app_cache.get_or_load(
        f"award:token:{account.steam_id}",
        _load,
        ttl=_TOKEN_CACHE_SECONDS,
        tags=(_CACHE_TAG,),
        force=force,
    ).value


# --- Steam Loyalty API ---


def _loyalty_request(
    account: AwardProvider,
    endpoint: str,
    params: dict[str, object] | None = None,
    *,
    method: str = "GET",
) -> dict:
    url = f"{_LOYALTY_BASE}/{endpoint}/v1/"
    last_error: SteamServiceError | None = None

    for attempt in range(3):
        token = _get_webapi_token(account, force=attempt > 0)
        query: dict[str, object] = {
            "access_token": token,
            "steamid": account.steam_id,
        }
        if params:
            query.update(params)
        try:
            if method == "POST":
                payload = steam_service.request_json_post(
                    url, query, timeout=STEAM_AWARD_REQUEST_TIMEOUT_SECONDS
                )
            else:
                payload = steam_service.request_json_get(
                    url, query, timeout=STEAM_AWARD_REQUEST_TIMEOUT_SECONDS
                )
        except SteamServiceError as exc:
            last_error = exc
            if exc.upstream_status in (401, 403):
                _invalidate_token(account.steam_id)
            if attempt < 2:
                time.sleep(0.4 * (attempt + 1))
                continue
            raise
        if not isinstance(payload, dict):
            raise SteamServiceError(
                "Steam returned an unexpected loyalty response", status_code=502
            )
        return payload

    raise last_error or SteamServiceError(
        "Steam loyalty request failed", status_code=502
    )


def fetch_points(account: AwardProvider, *, force: bool = False) -> int:
    """读取服务账号当前 Steam 点数；走多级缓存 + Singleflight 防惊群。"""

    def _load() -> int:
        payload = _loyalty_request(account, "GetSummary")
        response = payload.get("response")
        source = response if isinstance(response, dict) else payload
        points = _as_int(source.get("points"))
        if points is None and isinstance(source, dict):
            # 新版 ILoyaltyRewardsService/GetSummary 把点数放在 response.summary.points。
            summary = source.get("summary")
            if isinstance(summary, dict):
                points = _as_int(summary.get("points"))
        if points is None or points < 0:
            raise SteamServiceError(
                "Steam points are unavailable for the service account",
                status_code=502,
                code="points_unavailable",
            )
        return points

    return int(
        app_cache.get_or_load(
            f"award:points:{account.steam_id}",
            _load,
            ttl=_points_cache_ttl(),
            tags=(_CACHE_TAG,),
            use_redis=True,
            force=force,
        ).value
    )


def _points_cache_ttl() -> float:
    # 延迟导入避免配置模块在测试中被替换后缓存旧值。
    from app.config import STEAM_AWARD_POINTS_CACHE_TTL_SECONDS

    return STEAM_AWARD_POINTS_CACHE_TTL_SECONDS


def fetch_awards(account: AwardProvider, *, force: bool = False) -> list[dict]:
    """读取当前仍可购买、且适用于个人资料（target_type=3）的社区奖励（带 30 分钟多级缓存 + SWR）。"""

    def _load() -> list[dict]:
        payload = _loyalty_request(account, "GetReactionConfig")
        response = payload.get("response")
        source = response if isinstance(response, dict) else payload
        reactions = source.get("reactions")
        if not isinstance(reactions, list):
            raise SteamServiceError(
                "Steam returned an invalid community award config", status_code=502
            )

        now = _now_timestamp()
        result: dict[str, dict] = {}
        for item in reactions:
            if not isinstance(item, dict):
                continue
            if item.get("purchaseable") is not True:
                continue
            valid_types = item.get("valid_target_types") or []
            target_types: set[int] = set()
            for value in valid_types if isinstance(valid_types, list) else []:
                try:
                    target_types.add(int(value))
                except (TypeError, ValueError):
                    continue
            if _PROFILE_TARGET_TYPE not in target_types:
                continue
            available_until = _as_int(item.get("available_until")) or 0
            if available_until and available_until <= now:
                continue

            reactionid = item.get("reactionid")
            if reactionid is None:
                reactionid = item.get("reaction_id")
            points_cost = _as_int(
                item.get("points_cost")
                if "points_cost" in item
                else item.get("point_cost")
            )
            if reactionid is None or points_cost is None or points_cost < 0:
                continue

            key = str(reactionid)
            title = (
                _localized_text(item.get("localized_title"))
                or _localized_text(item.get("title"))
                or _localized_text(item.get("name"))
                or f"Award {key}"
            )
            result[key] = {
                "reactionid": key,
                "title": title[:256],
                "points_cost": points_cost,
            }

        return sorted(
            result.values(), key=lambda award: (award["points_cost"], award["reactionid"])
        )

    return app_cache.get_or_load(
        "award:reaction_config",
        _load,
        ttl=_REACTION_CONFIG_TTL_SECONDS,
        swr_ttl=_REACTION_CONFIG_SWR_SECONDS,
        tags=(_CACHE_TAG,),
        use_redis=True,
        force=force,
        clone=True,
    ).value


def fetch_target_reactions(account: AwardProvider, target_steam_id: str) -> set[str]:
    """读取目标个人资料已经获得的奖励 ID。

    Steam 当前返回 ``{"response": {"reactionids": [24, 26, ...]}}``；没有奖励时
    ``response`` 是空对象。这里只认 ``reactionids``，不再兼容旧的 ``response.reactions``。
    """

    payload = _loyalty_request(
        account,
        "GetReactions",
        {"target_type": _PROFILE_TARGET_TYPE, "targetid": target_steam_id},
    )
    response = payload.get("response")
    source = response if isinstance(response, dict) else payload
    reaction_ids = source.get("reactionids") if isinstance(source, dict) else None
    if not isinstance(reaction_ids, list):
        return set()

    result: set[str] = set()
    for value in reaction_ids:
        if isinstance(value, bool) or not isinstance(value, (int, str)):
            continue
        text = str(value).strip()
        if text:
            result.add(text)
    return result


def loyalty_failure_detail(payload: object) -> str | None:
    """识别 HTTP 200 但业务失败的 Loyalty 响应；成功返回 None。

    Steam 有些接口用 ``success: false`` / ``eresult != 1`` 表示拒绝，
    ``_loyalty_request`` 只负责传输层，这里补上业务层判断。
    """

    def _check(source: dict) -> str | None:
        failed = False
        success = source.get("success")
        if success is False or success == 0:
            failed = True
        elif isinstance(success, str) and success.strip().lower() in ("false", "0"):
            failed = True

        eresult = source.get("eresult")
        if eresult is not None:
            try:
                code = int(eresult)
            except (TypeError, ValueError):
                code = None
            if code is not None and code != 1:
                failed = True

        if not failed:
            return None
        message = source.get("message") or source.get("errmsg") or source.get("error")
        return str(message).strip() if message else ""

    if not isinstance(payload, dict):
        return None
    detail = _check(payload)
    if detail is not None:
        return detail
    response = payload.get("response")
    if isinstance(response, dict):
        return _check(response)
    return None


def add_reaction(account: AwardProvider, target_steam_id: str, reactionid: str) -> None:
    """以服务账号身份给目标个人资料赠送一个社区奖励。

    先用 query 参数形式提交；业务失败或传输失败后再用 Steam 的 ``input_json``
    形式重试一次。真正的交付结果由调用方回查 GetReactions 确认。
    """

    base = {
        "target_type": _PROFILE_TARGET_TYPE,
        "targetid": target_steam_id,
        "reactionid": reactionid,
    }
    try:
        payload = _loyalty_request(account, "AddReaction", base, method="POST")
    except SteamServiceError:
        pass
    else:
        if loyalty_failure_detail(payload) is None:
            return

    input_json = json.dumps(
        {
            "reactionid": reactionid,
            "target_type": _PROFILE_TARGET_TYPE,
            "targetid": target_steam_id,
        }
    )
    payload = _loyalty_request(
        account,
        "AddReaction",
        {"input_json": input_json},
        method="POST",
    )
    failure = loyalty_failure_detail(payload)
    if failure is not None:
        raise SteamServiceError(
            "Steam rejected the community award request"
            + (f": {failure}" if failure else ""),
            status_code=502,
            code="reaction_rejected",
        )


def clear_caches() -> None:
    global _config_cache_sig, _config_cache_accounts
    with _config_cache_lock:
        _config_cache_sig = None
        _config_cache_accounts = []
    app_cache.invalidate(tags=(_CACHE_TAG,))
