"""Steam 社区奖励（Community Awards / ILoyaltyRewardsService）访问层。

Steam 没有公开的社区奖励 API，本模块封装 ``ILoyaltyRewardsService`` 内部接口
（``GetSummary`` / ``GetReactionConfig`` / ``GetReactions`` / ``AddReaction``）
以及 ``webapi_token``（``web:store`` JWT）的提取、刷新与缓存。

服务账号配置、CookieJar 与商店 JWT 缓存已统一归口至 ``app.service_accounts``；
本模块聚焦于社区奖励协议本身与 legacy ``data-loyaltystore`` 回退钩子。

安全约定：Cookie、webapi token 只在内部使用，绝不写入日志、异常文案或 API 响应。
"""

from __future__ import annotations

from datetime import datetime, timezone
from html import unescape
import json
import logging
import re
import threading
import time

from app import config, service_accounts, steam_service
from app.config import (
    STEAM_AWARD_REQUEST_TIMEOUT_SECONDS,
    STEAM_WEB_API_BASE,
)
from app.domain_types import parse_optional_int
from app.framework.cache import app_cache
from app.framework.refresh import refresh_coordinator
from app.service_accounts import ServiceAccount
from app.steam_service import SteamServiceError

logger = logging.getLogger(__name__)

_LOYALTY_BASE = f"{STEAM_WEB_API_BASE}/ILoyaltyRewardsService"
_LOYALTYSTORE_RE = re.compile(r'data-loyaltystore="([^"]*)"', re.IGNORECASE)
_PROFILE_TARGET_TYPE = 3

_CACHE_TAG = "award_service"
CATEGORY_POINTS = "award_points"
CATEGORY_REACTION_CONFIG = "award_catalog"
REACTION_CONFIG_CACHE_KEY = "award:reaction_config"
_POINTS_STALE_SECONDS = 7 * 86400.0
_CATALOG_STALE_SECONDS = 7 * 86400.0
_points_optimistic_lock = threading.Lock()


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


# --- webapi token 获取与刷新（权威缓存归口于 service_accounts.store_webapi_token） ---


def _invalidate_token(steam_id: str) -> None:
    service_accounts.invalidate_store_webapi_token(steam_id)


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
    return service_accounts.store_webapi_token(
        account,
        force=force,
        timeout=STEAM_AWARD_REQUEST_TIMEOUT_SECONDS,
        max_attempts=2,
        html_fallback=_extract_legacy_store_token,
        invalid_detail="Steam service cookie is invalid or expired; update the award account config",
        invalid_code="cookie_expired",
        unavailable_detail="Steam loyalty store is unavailable; try again later",
        unavailable_code="token_unavailable",
    )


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
    # 延迟读取配置，避免测试替换配置模块属性后仍用旧值。
    return config.STEAM_AWARD_POINTS_CACHE_TTL_SECONDS


def points_cache_key(steam_id: str) -> str:
    return f"award:points:{steam_id}"


def _points_error_cache_key(steam_id: str) -> str:
    return f"award:points_err:{steam_id}"


def target_reactions_cache_key(target_steam_id: str) -> str:
    return f"award:target_reactions:{target_steam_id}"


def _fetch_points_upstream(account: ServiceAccount) -> int:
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
    return int(points)


def fetch_points(account: ServiceAccount, *, force: bool = False) -> int:
    """读取服务账号当前 Steam 点数（L1+L2+L3 持久化 + Singleflight + 30m 常规 / 30s 脏刷新）。"""

    err_key = _points_error_cache_key(account.steam_id)
    ttl = _points_cache_ttl()
    if not force:
        cached_err = app_cache.get(err_key)
        if isinstance(cached_err, dict):
            raise SteamServiceError(
                str(cached_err.get("detail") or "Steam points are unavailable"),
                status_code=int(cached_err.get("status_code") or 502),
                code=cached_err.get("code"),
            )

    try:
        value, _ = refresh_coordinator.read_snapshot(
            points_cache_key(account.steam_id),
            CATEGORY_POINTS,
            lambda: _fetch_points_upstream(account),
            ttl_seconds=ttl,
            stale_seconds=_POINTS_STALE_SECONDS,
            tags=(_CACHE_TAG, CATEGORY_POINTS),
            use_redis=True,
            force=force,
            cache_only=not force,
        )
    except SteamServiceError as exc:
        if not force:
            app_cache.set(
                err_key,
                {
                    "detail": exc.detail,
                    "status_code": exc.status_code,
                    "code": exc.code,
                },
                ttl=min(60.0, ttl),
                tags=(_CACHE_TAG, CATEGORY_POINTS),
                use_redis=False,
            )
        raise

    app_cache.invalidate(err_key)
    return int(value)


def mark_points_dirty(
    steam_id: str | None, reason: str, *, db: object = None
) -> None:
    """标记服务账号点数为脏，由后台 30 秒节流窗口合并主动回源校平。"""

    if not steam_id:
        return
    refresh_coordinator.mark_dirty(
        points_cache_key(steam_id),
        CATEGORY_POINTS,
        reason,
        db=db,  # type: ignore[arg-type]
    )


def optimistic_deduct_points(
    steam_id: str | None,
    spent_points: int,
    *,
    reason: str = "award_order_delivered",
    db: object = None,
) -> int | None:
    """奖励交付完成后立即乐观扣减本地缓存点数，并标脏待 30 秒窗口回源 Steam 校平。"""

    if not steam_id:
        return None
    cache_key = points_cache_key(steam_id)
    with _points_optimistic_lock:
        current: int | None = None
        hit = app_cache.get_with_status(cache_key, allow_stale=True)
        if hit is not None:
            current = parse_optional_int(hit[0])
        if current is None:
            meta = refresh_coordinator.store.get(cache_key, db=db)  # type: ignore[arg-type]
            if meta is not None and meta.has_payload:
                current = parse_optional_int(meta.payload)

        if current is not None and spent_points >= 0:
            updated = max(0, int(current) - int(spent_points))
            refresh_coordinator.update_optimistic(
                cache_key,
                CATEGORY_POINTS,
                updated,
                ttl_seconds=_points_cache_ttl(),
                stale_seconds=_POINTS_STALE_SECONDS,
                tags=(_CACHE_TAG, CATEGORY_POINTS),
                use_redis=True,
                dirty_reason=reason,
                db=db,  # type: ignore[arg-type]
            )
            return updated

        mark_points_dirty(steam_id, reason, db=db)
        return None


def refresh_points_if_due(
    account: ServiceAccount, *, force: bool = False, db: object = None
) -> tuple[bool, str]:
    """后台调度入口：常规 30 分钟保底，有订单脏标记时按 30 秒节流刷新。"""

    refreshed, reason = refresh_coordinator.refresh_if_periodic_or_dirty(
        points_cache_key(account.steam_id),
        CATEGORY_POINTS,
        lambda: _fetch_points_upstream(account),
        base_interval=_points_cache_ttl(),
        dirty_interval=config.STEAM_AWARD_POINTS_DIRTY_INTERVAL_SECONDS,
        stale_seconds=_POINTS_STALE_SECONDS,
        tags=(_CACHE_TAG, CATEGORY_POINTS),
        use_redis=True,
        force=force,
        db=db,  # type: ignore[arg-type]
    )
    if refreshed:
        app_cache.invalidate(_points_error_cache_key(account.steam_id))
    return refreshed, reason


def _fetch_awards_upstream(account: ServiceAccount) -> list[dict]:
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


def fetch_awards(account: ServiceAccount, *, force: bool = False) -> list[dict]:
    """读取社区奖励目录（DailySchedule 24h + L1/L2/L3 持久化，用户访问纯读缓存）。"""

    value, _ = refresh_coordinator.read_snapshot(
        REACTION_CONFIG_CACHE_KEY,
        CATEGORY_REACTION_CONFIG,
        lambda: _fetch_awards_upstream(account),
        ttl_seconds=config.STEAM_REACTION_CONFIG_CACHE_TTL_SECONDS,
        stale_seconds=_CATALOG_STALE_SECONDS,
        tags=(_CACHE_TAG,),
        use_redis=True,
        force=force,
        cache_only=not force,
        clone=True,
    )
    return list(value) if isinstance(value, list) else []


def refresh_awards_catalog_if_due(
    accounts: list[ServiceAccount], *, force: bool = False, db: object = None
) -> tuple[bool, str]:
    """每日北京时间 04:00 后台刷新社区奖励目录。"""

    if not accounts:
        return False, "no_accounts"

    def _load_any() -> list[dict]:
        last_error: SteamServiceError | None = None
        for account in accounts:
            try:
                return _fetch_awards_upstream(account)
            except SteamServiceError as exc:
                last_error = exc
        raise last_error or SteamServiceError(
            "Unable to read community awards from the service accounts",
            status_code=503,
        )

    return refresh_coordinator.refresh_if_daily_due(
        REACTION_CONFIG_CACHE_KEY,
        CATEGORY_REACTION_CONFIG,
        _load_any,
        ttl_seconds=config.STEAM_REACTION_CONFIG_CACHE_TTL_SECONDS,
        tz_name=config.STEAM_DAILY_REFRESH_TIMEZONE,
        refresh_hour=config.STEAM_DAILY_REFRESH_HOUR,
        stale_seconds=_CATALOG_STALE_SECONDS,
        tags=(_CACHE_TAG,),
        use_redis=True,
        force=force,
        db=db,  # type: ignore[arg-type]
    )


def invalidate_target_reactions(target_steam_id: str) -> None:
    """精准失效指定收礼人的已得奖励缓存。"""

    if target_steam_id:
        app_cache.invalidate(target_reactions_cache_key(target_steam_id))


def update_target_reactions_cache(
    target_steam_id: str, reactionids: set[str]
) -> None:
    """交付或对账完成后回写收礼人已得奖励缓存，避免 Offer 页再次回源。"""

    if not target_steam_id:
        return
    app_cache.set(
        target_reactions_cache_key(target_steam_id),
        sorted(str(rid) for rid in reactionids),
        ttl=config.STEAM_TARGET_REACTIONS_CACHE_TTL_SECONDS,
        tags=(_CACHE_TAG, "award_target_reactions"),
        use_redis=True,
    )


def fetch_target_reactions(
    account: ServiceAccount,
    target_steam_id: str,
    *,
    force: bool = False,
) -> set[str]:
    """读取目标个人资料已经获得的奖励 ID（默认 5 分钟缓存 + Singleflight）。

    Steam 当前返回 ``{"response": {"reactionids": [24, 26, ...]}}``；没有奖励时
    ``response`` 是空对象。交付前、回查与对账调用方传 ``force=True`` 实时回源。
    """

    def _load() -> list[str]:
        payload = _loyalty_request(
            account,
            "GetReactions",
            {"target_type": _PROFILE_TARGET_TYPE, "targetid": target_steam_id},
        )
        response = payload.get("response")
        source = response if isinstance(response, dict) else payload
        reaction_ids = source.get("reactionids") if isinstance(source, dict) else None
        if not isinstance(reaction_ids, list):
            return []

        result: set[str] = set()
        for value in reaction_ids:
            if isinstance(value, bool) or not isinstance(value, (int, str)):
                continue
            text = str(value).strip()
            if text:
                result.add(text)
        return sorted(result)

    cached_list = app_cache.get_or_load(
        target_reactions_cache_key(target_steam_id),
        _load,
        ttl=config.STEAM_TARGET_REACTIONS_CACHE_TTL_SECONDS,
        tags=(_CACHE_TAG, "award_target_reactions"),
        use_redis=True,
        force=force,
        clone=True,
    ).value
    return set(cached_list) if isinstance(cached_list, list) else set()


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
