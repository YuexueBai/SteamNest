"""Steam 商店目录、搜索、详情与可购项统一缓存层。

基于框架层 ``app_cache`` 与 ``refresh_coordinator`` 提供多级缓存与 Singleflight：
- 在无 Redis 的单机/测试部署（``REDIS_URL=""``）下依然拥有完整的 L1 + L3 缓存与 Singleflight；
- 游戏推荐（``featured``）采用 ``DailySchedule``（每日北京时间 04:00 后台拉取 + SQLite L3 持久化），
  用户访问直接读缓存，避免每次进店都打 Steam；
- 搜索、单页详情、可购项、链接解析与 package 信息全部迁入 ``app_cache``（L1 + 可选 Redis L2 + SWR + Singleflight），
  并让 ``options`` / ``detail`` / ``resolve`` / ``create_order`` 共享底层缓存避免重复回源。
"""

from __future__ import annotations

import hashlib
from typing import Any

from sqlalchemy.orm import Session

from app.core import config
from app.integrations.steam import store as steam_store
from app.framework.cache import app_cache
from app.framework.refresh import refresh_coordinator

CATEGORY_FEATURED = "steam_featured"
_STORE_CACHE_TAG = "steam_store"
_FEATURED_STALE_SECONDS = 7 * 86400.0
_SEARCH_SWR_SECONDS = 7200.0
_ITEM_SWR_SECONDS = 21600.0


def featured_cache_key() -> str:
    return f"steam:featured:{config.STEAM_STORE_COUNTRY}:{config.STEAM_STORE_LANGUAGE}"


def game_detail_cache_key(app_id: int) -> str:
    return (
        f"steam:app:{int(app_id)}:"
        f"{config.STEAM_STORE_COUNTRY}:{config.STEAM_STORE_LANGUAGE}"
    )


def store_options_cache_key(app_id: int) -> str:
    return (
        f"steam:options:{int(app_id)}:"
        f"{config.STEAM_STORE_COUNTRY}:{config.STEAM_STORE_LANGUAGE}"
    )


def store_entity_cache_key(entity_type: str, entity_id: int) -> str:
    return (
        f"steam:entity:{entity_type}:{int(entity_id)}:"
        f"{config.STEAM_STORE_COUNTRY}:{config.STEAM_STORE_LANGUAGE}"
    )


def package_browse_cache_key(package_id: int) -> str:
    return (
        f"steam:pkg_browse:{int(package_id)}:"
        f"{config.STEAM_STORE_COUNTRY}:{config.STEAM_STORE_LANGUAGE}"
    )


def get_featured_games(
    *, force: bool = False, db: Session | None = None
) -> list[dict[str, Any]]:
    """读取每日游戏推荐；默认纯读 L1/L2/L3 缓存，仅冷启动完全无快照时首拉一次。"""

    items, _ = refresh_coordinator.read_snapshot(
        featured_cache_key(),
        CATEGORY_FEATURED,
        steam_store.fetch_featured_games,
        ttl_seconds=config.STEAM_FEATURED_CACHE_TTL_SECONDS,
        stale_seconds=_FEATURED_STALE_SECONDS,
        tags=(_STORE_CACHE_TAG, "steam_featured"),
        use_redis=True,
        force=force,
        cache_only=True,
        clone=True,
        db=db,
    )
    return list(items) if isinstance(items, list) else []


def refresh_featured_games_if_due(
    *, force: bool = False, db: Session | None = None
) -> tuple[bool, str]:
    """每日北京时间 04:00 后台刷新游戏推荐列表。"""

    return refresh_coordinator.refresh_if_daily_due(
        featured_cache_key(),
        CATEGORY_FEATURED,
        steam_store.fetch_featured_games,
        ttl_seconds=config.STEAM_FEATURED_CACHE_TTL_SECONDS,
        tz_name=config.STEAM_DAILY_REFRESH_TIMEZONE,
        refresh_hour=config.STEAM_DAILY_REFRESH_HOUR,
        stale_seconds=_FEATURED_STALE_SECONDS,
        tags=(_STORE_CACHE_TAG, "steam_featured"),
        use_redis=True,
        force=force,
        db=db,
    )


def get_store_search(term: str) -> list[dict[str, Any]]:
    """按归一化关键词查询商店搜索结果（L1+L2+SWR+Singleflight，空结果 5 分钟短缓存）。"""

    normalized = term.strip()
    if not normalized:
        return []
    digest = hashlib.sha256(normalized.lower().encode("utf-8")).hexdigest()[:16]
    cache_key = (
        f"steam:search:{config.STEAM_STORE_COUNTRY}:"
        f"{config.STEAM_STORE_LANGUAGE}:{digest}"
    )
    base_ttl = config.STEAM_STORE_SEARCH_CACHE_TTL_SECONDS
    empty_ttl = min(300.0, base_ttl)
    return app_cache.get_or_load(
        cache_key,
        lambda: steam_store.fetch_store_search(normalized),
        ttl=base_ttl,
        swr_ttl=_SEARCH_SWR_SECONDS,
        tags=(_STORE_CACHE_TAG, "steam_search"),
        use_redis=True,
        clone=True,
        ttl_fn=lambda items: empty_ttl if not items else base_ttl,
    ).value


def get_game_details(app_id: int, *, force: bool = False) -> dict[str, Any]:
    """读取单个游戏详情（1h TTL + 6h SWR + Singleflight），供详情页、可购项与下单复用。"""

    return app_cache.get_or_load(
        game_detail_cache_key(app_id),
        lambda: steam_store.fetch_game_details(app_id),
        ttl=config.STEAM_STORE_ITEM_CACHE_TTL_SECONDS,
        swr_ttl=_ITEM_SWR_SECONDS,
        tags=(_STORE_CACHE_TAG, "steam_app"),
        use_redis=True,
        force=force,
        clone=True,
    ).value


def get_store_page_options(app_id: int, *, force: bool = False) -> dict[str, Any]:
    """读取单个 Steam 商店页的全部可购项（1h TTL + 6h SWR + Singleflight）。"""

    return app_cache.get_or_load(
        store_options_cache_key(app_id),
        lambda: steam_store.fetch_store_page_options(app_id),
        ttl=config.STEAM_STORE_ITEM_CACHE_TTL_SECONDS,
        swr_ttl=_ITEM_SWR_SECONDS,
        tags=(_STORE_CACHE_TAG, "steam_options"),
        use_redis=True,
        force=force,
        clone=True,
    ).value


def get_store_entity_options(
    entity_type: str, entity_id: int, *, force: bool = False
) -> dict[str, Any]:
    """解析 /app/、/sub/、/bundle/ 可购项；app 类型直接复用 ``get_store_page_options``。"""

    if entity_type == "app":
        return get_store_page_options(entity_id, force=force)
    return app_cache.get_or_load(
        store_entity_cache_key(entity_type, entity_id),
        lambda: steam_store.fetch_store_entity_options(entity_type, entity_id),
        ttl=config.STEAM_STORE_ITEM_CACHE_TTL_SECONDS,
        swr_ttl=_ITEM_SWR_SECONDS,
        tags=(_STORE_CACHE_TAG, "steam_entity"),
        use_redis=True,
        force=force,
        clone=True,
    ).value


def get_package_browse_item(
    package_id: int, *, force: bool = False
) -> dict[str, Any] | None:
    """缓存单个 package 的 IStoreBrowseService 目录条目，减少下单重复回源。"""

    def _load() -> dict[str, Any] | None:
        items = steam_store.fetch_store_browse_items(
            [{"packageid": package_id}],
            include_basic_info=True,
            include_assets=False,
            include_all_purchase_options=True,
            include_included_items=True,
            included_data_request={"include_basic_info": True},
        )
        return items[0] if items and isinstance(items[0], dict) else None

    return app_cache.get_or_load(
        package_browse_cache_key(package_id),
        _load,
        ttl=config.STEAM_STORE_ITEM_CACHE_TTL_SECONDS,
        swr_ttl=_ITEM_SWR_SECONDS,
        tags=(_STORE_CACHE_TAG, "steam_package"),
        use_redis=True,
        force=force,
        clone=True,
    ).value
