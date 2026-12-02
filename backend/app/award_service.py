"""Steam 社区奖励（Community Awards / ILoyaltyRewardsService）访问层。

Steam 没有公开的社区奖励 API，本模块封装 ``ILoyaltyRewardsService`` 内部接口
（``GetSummary`` / ``GetReactionConfig`` / ``GetReactions`` / ``AddReaction``）
以及 ``webapi_token``（``web:store`` JWT）的提取、刷新与缓存。

服务账号配置与 CookieJar 构造已统一归口至 ``app.service_accounts``；本模块仅保留
兼容别名，聚焦于社区奖励协议本身。

安全约定：Cookie、webapi token 只在内部使用，绝不写入日志、异常文案或 API 响应。
"""

from __future__ import annotations

import base64
from datetime import datetime, timezone
from html import unescape
from http.cookiejar import CookieJar
import json
import logging
import re
import time
from urllib.parse import unquote

from app import service_accounts, steam_service
from app.config import (
    STEAM_AWARD_REQUEST_TIMEOUT_SECONDS,
    STEAM_STORE_BASE,
    STEAM_WEB_API_BASE,
)
from app.domain_types import parse_optional_int
from app.framework.cache import app_cache
from app.service_accounts import ServiceAccount, ServiceCookie
from app.steam_service import SteamServiceError

logger = logging.getLogger(__name__)

# 向后兼容别名：服务账号模型权威定义在 app.service_accounts。
AwardCookie = ServiceCookie
AwardProvider = ServiceAccount

_LOYALTY_BASE = f"{STEAM_WEB_API_BASE}/ILoyaltyRewardsService"
_LOYALTYSTORE_RE = re.compile(r'data-loyaltystore="([^"]*)"', re.IGNORECASE)
_PROFILE_TARGET_TYPE = 3

# webapi token 的有效期远长于单次请求；失败时（401/403）会主动失效并重新获取。
_TOKEN_CACHE_SECONDS = 1800.0
# GetReactionConfig 社区奖励目录极少变化；L1+L2 缓存 30 分钟，SWR 宽限 24 小时。
_REACTION_CONFIG_TTL_SECONDS = 1800.0
_REACTION_CONFIG_SWR_SECONDS = 86400.0
_CACHE_TAG = "award_service"

# 距离 JWT 过期不足该秒数时视为即将过期，主动触发 jwt/refresh 换发新 token。
_JWT_EXPIRY_LEEWAY_SECONDS = 60


def list_provider_accounts() -> list[ServiceAccount]:
    """兼容转发：读取启用列表中的服务账号（权威实现位于 service_accounts）。"""

    return service_accounts.list_accounts()


def find_provider(steam_id: str) -> ServiceAccount | None:
    """兼容转发：按 SteamID64 查找启用的服务账号。"""

    return service_accounts.find_account(steam_id)


def provider_api_key(steam_id: str) -> str | None:
    """兼容转发：读取指定服务账号的独立 Steam Web API Key。"""

    return service_accounts.account_api_key(steam_id)


def provider_cookie_jar(account: ServiceAccount) -> CookieJar:
    """兼容转发：构造带域名作用域的 CookieJar。"""

    return service_accounts.cookie_jar(account)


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


# --- webapi token 获取与刷新 ---


def _invalidate_token(steam_id: str) -> None:
    app_cache.invalidate(f"award:token:{steam_id}")


def _decode_jwt_payload(token: str) -> dict | None:
    """只解析 JWT payload（读取 exp/sub 校验有效期），不记录敏感值。"""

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


def _extract_store_jwt_from_jar(
    jar: CookieJar,
    expected_steam_id: str,
    *,
    min_ttl_seconds: int = _JWT_EXPIRY_LEEWAY_SECONDS,
) -> str | None:
    """从 CookieJar 的商店域 steamLoginSecure 中提取未过期的 web:store JWT。

    Steam 商店新版认证下，``store.steampowered.com`` 的 ``steamLoginSecure`` 形如
    ``<SteamID64>||<JWT>``（``aud: ["web:store"]``），可直接作为
    ``ILoyaltyRewardsService`` 的 ``access_token`` 使用。若存在多个同名 Cookie，
    按 ``exp`` 最大值挑选最新刷新的一份。
    """

    now = _now_timestamp()
    best_exp = -1
    best_token: str | None = None

    for cookie in jar:
        if cookie.name != "steamLoginSecure":
            continue
        domain = (cookie.domain or "").lower().lstrip(".")
        if domain not in ("store.steampowered.com", "steampowered.com"):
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


def _extract_legacy_store_token(html: str) -> str | None:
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


def _get_webapi_token(account: ServiceAccount, *, force: bool = False) -> str:
    def _load() -> str:
        jar = service_accounts.cookie_jar(account)

        # 非强制刷新时，若配置中商店域 steamLoginSecure 的 JWT 仍在有效期内，
        # 直接复用，零外部 HTTP 请求。
        if not force:
            direct_token = _extract_store_jwt_from_jar(jar, account.steam_id)
            if direct_token:
                return direct_token

        headers = {
            "Referer": f"{STEAM_STORE_BASE}/points/shop/",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        }
        html = ""
        final_url = ""
        for attempt in range(2):
            request_jar = jar if attempt == 0 else service_accounts.cookie_jar(account)
            try:
                # 用 CookieJar 跟随 Steam 的 jwt/refresh 流程：
                # 302 -> login.steampowered.com/jwt/refresh -> store.steampowered.com/login/settoken
                # 刷新后的新 web:store JWT 会写入 request_jar 的 store.steampowered.com steamLoginSecure。
                html, final_url = steam_service.request_text_get_with_jar(
                    f"{STEAM_STORE_BASE}/points/shop/c/awards/",
                    request_jar,
                    {"l": "schinese"},
                    headers=headers,
                    timeout=STEAM_AWARD_REQUEST_TIMEOUT_SECONDS,
                )
                jar = request_jar
                break
            except SteamServiceError as exc:
                if exc.upstream_status in (302, 401, 403):
                    raise SteamServiceError(
                        "Steam service cookie is invalid or expired; update the award account config",
                        status_code=502,
                        code="cookie_expired",
                    ) from exc
                if exc.upstream_status is None and attempt == 0:
                    time.sleep(0.2)
                    continue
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

        token = _extract_store_jwt_from_jar(
            jar, account.steam_id
        ) or _extract_legacy_store_token(html)
        if token:
            return token

        raise SteamServiceError(
            "Steam service cookie is invalid or expired; update the award account config",
            status_code=502,
            code="cookie_expired",
        )

    return app_cache.get_or_load(
        f"award:token:{account.steam_id}",
        _load,
        ttl=_TOKEN_CACHE_SECONDS,
        tags=(_CACHE_TAG,),
        force=force,
    ).value


# --- Steam Loyalty API ---


def _loyalty_request(
    account: ServiceAccount,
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


def _points_cache_ttl() -> float:
    # 延迟导入避免配置模块在测试中被替换后缓存旧值。
    from app.config import STEAM_AWARD_POINTS_CACHE_TTL_SECONDS

    return STEAM_AWARD_POINTS_CACHE_TTL_SECONDS


def fetch_points(account: ServiceAccount, *, force: bool = False) -> int:
    """读取服务账号当前 Steam 点数；走多级缓存 + Singleflight 防惊群。"""

    def _load() -> int:
        payload = _loyalty_request(account, "GetSummary")
        response = payload.get("response")
        source = response if isinstance(response, dict) else payload
        points = parse_optional_int(source.get("points"))
        if points is None and isinstance(source, dict):
            # 新版 ILoyaltyRewardsService/GetSummary 把点数放在 response.summary.points。
            summary = source.get("summary")
            if isinstance(summary, dict):
                points = parse_optional_int(summary.get("points"))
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


def fetch_awards(account: ServiceAccount, *, force: bool = False) -> list[dict]:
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
                parsed_type = parse_optional_int(value)
                if parsed_type is not None:
                    target_types.add(parsed_type)
            if _PROFILE_TARGET_TYPE not in target_types:
                continue
            available_until = parse_optional_int(item.get("available_until")) or 0
            if available_until and available_until <= now:
                continue

            reactionid = item.get("reactionid")
            if reactionid is None:
                reactionid = item.get("reaction_id")
            points_cost = parse_optional_int(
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


def fetch_target_reactions(account: ServiceAccount, target_steam_id: str) -> set[str]:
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
            code = parse_optional_int(eresult)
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


def add_reaction(account: ServiceAccount, target_steam_id: str, reactionid: str) -> None:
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
    service_accounts.clear_config_cache()
    app_cache.invalidate(tags=(_CACHE_TAG,))
