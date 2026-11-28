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
from pathlib import Path

from app.config import (
    STEAM_AWARD_ACCOUNT_CONFIG,
    STEAM_AWARD_PROVIDER_STEAM_IDS,
    STEAM_AWARD_REQUEST_TIMEOUT_SECONDS,
    STEAM_COMMUNITY_BASE,
    STEAM_STORE_BASE,
    STEAM_WEB_API_BASE,
)
from app.steam_service import SteamServiceError
from app import steam_service

logger = logging.getLogger(__name__)

_LOYALTY_BASE = f"{STEAM_WEB_API_BASE}/ILoyaltyRewardsService"
_LOYALTYSTORE_RE = re.compile(r'data-loyaltystore="([^"]*)"', re.IGNORECASE)
_PROFILE_TARGET_TYPE = 3

# webapi token 的有效期远长于单次请求；失败时（401/403）会主动失效并重新获取。
_TOKEN_CACHE_SECONDS = 1800

_token_cache: dict[str, tuple[str, float]] = {}
_points_cache: dict[str, tuple[int, float]] = {}
_cache_lock = threading.Lock()

_PROVIDER_NOT_CONFIGURED = "Steam award provider accounts are not configured"


@dataclass(frozen=True)
class AwardProvider:
    steam_id: str
    nickname: str | None
    cookie: str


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


def _provider_from_reference_entry(entry: dict) -> AwardProvider | None:
    cookie = _cookie_header_from_payload(
        entry.get("cookie")
        or entry.get("cookies")
        or entry.get("session")
        or entry.get("steam_cookie")
    )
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
    return AwardProvider(
        steam_id=steam_id,
        nickname=str(nickname).strip()[:128] if nickname else None,
        cookie=cookie,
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
    """读取并筛选启用列表中的服务账号；未配置任何账号时返回 503。"""

    accounts: list[AwardProvider] = []
    if STEAM_AWARD_ACCOUNT_CONFIG:
        try:
            raw = Path(STEAM_AWARD_ACCOUNT_CONFIG).expanduser().read_text(
                encoding="utf-8-sig", errors="replace"
            )
        except OSError as exc:
            raise SteamServiceError(
                "Unable to read the Steam award account config",
                status_code=503,
            ) from exc
        accounts = _parse_account_config(raw)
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


# --- webapi token ---


def _invalidate_token(steam_id: str) -> None:
    with _cache_lock:
        _token_cache.pop(steam_id, None)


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


def _get_webapi_token(account: AwardProvider, *, force: bool = False) -> str:
    now = time.monotonic()
    if not force:
        with _cache_lock:
            cached = _token_cache.get(account.steam_id)
        if cached is not None and now - cached[1] < _TOKEN_CACHE_SECONDS:
            return cached[0]

    headers = {
        "Cookie": account.cookie,
        "Referer": f"{STEAM_STORE_BASE}/points/shop/",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    }
    try:
        html, final_url = steam_service.request_text_get(
            f"{STEAM_STORE_BASE}/points/shop/c/awards/",
            {"l": "schinese"},
            headers=headers,
            timeout=STEAM_AWARD_REQUEST_TIMEOUT_SECONDS,
        )
    except SteamServiceError as exc:
        if exc.upstream_status in (401, 403):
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

    token = _extract_store_token(html)
    if not token:
        token = _chat_token(account)
    if not token:
        raise SteamServiceError(
            "Unable to obtain the Steam loyalty token for the service account",
            status_code=502,
            code="token_unavailable",
        )

    with _cache_lock:
        _token_cache[account.steam_id] = (token, time.monotonic())
    return token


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
    """读取服务账号当前 Steam 点数；默认走进程内短缓存。"""

    if not force:
        with _cache_lock:
            cached = _points_cache.get(account.steam_id)
        if cached is not None and time.monotonic() - cached[1] < _points_cache_ttl():
            return cached[0]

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
    with _cache_lock:
        _points_cache[account.steam_id] = (points, time.monotonic())
    return points


def _points_cache_ttl() -> float:
    # 延迟导入避免配置模块在测试中被替换后缓存旧值。
    from app.config import STEAM_AWARD_POINTS_CACHE_TTL_SECONDS

    return STEAM_AWARD_POINTS_CACHE_TTL_SECONDS


def fetch_awards(account: AwardProvider) -> list[dict]:
    """读取当前仍可购买、且适用于个人资料（target_type=3）的社区奖励。"""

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
            item.get("points_cost") if "points_cost" in item else item.get("point_cost")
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

    return sorted(result.values(), key=lambda award: (award["points_cost"], award["reactionid"]))


def fetch_target_reactions(account: AwardProvider, target_steam_id: str) -> set[str]:
    """读取目标个人资料已经获得的奖励 ID。"""

    payload = _loyalty_request(
        account,
        "GetReactions",
        {"target_type": _PROFILE_TARGET_TYPE, "targetid": target_steam_id},
    )
    response = payload.get("response")
    source = response if isinstance(response, dict) else payload
    reactions = source.get("reactions") if isinstance(source, dict) else []
    if not isinstance(reactions, list):
        return set()

    result: set[str] = set()
    for item in reactions:
        if isinstance(item, dict):
            reactionid = item.get("reactionid")
            if reactionid is None:
                reactionid = item.get("reaction_id")
            if reactionid is not None:
                result.add(str(reactionid))
        elif isinstance(item, (int, str)):
            # 少数版本直接把 reactionid 列表返回为标量。
            result.add(str(item))
    return result


def add_reaction(account: AwardProvider, target_steam_id: str, reactionid: str) -> None:
    """以服务账号身份给目标个人资料赠送一个社区奖励。

    先用 query 参数形式提交；失败后再用 Steam 的 ``input_json`` 形式重试一次。
    真正的交付结果由调用方回查 GetReactions 确认。
    """

    base = {
        "target_type": _PROFILE_TARGET_TYPE,
        "targetid": target_steam_id,
        "reactionid": reactionid,
    }
    try:
        _loyalty_request(account, "AddReaction", base, method="POST")
        return
    except SteamServiceError:
        pass

    input_json = json.dumps(
        {
            "reactionid": reactionid,
            "target_type": _PROFILE_TARGET_TYPE,
            "targetid": target_steam_id,
        }
    )
    _loyalty_request(
        account,
        "AddReaction",
        {"input_json": input_json},
        method="POST",
    )


def clear_caches() -> None:
    with _cache_lock:
        _token_cache.clear()
        _points_cache.clear()
