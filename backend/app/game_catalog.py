"""Steam 游戏目录：全量目录同步、本地分页检索与详情缓存。

游戏大全来自无需 API Key 的 ``ISteamApps/GetAppList/v2``。该接口只提供
appid 与名称，价格通过商店的 ``appdetails`` 在下单时实时获取；关键词搜索
则直接复用商店的 ``storesearch``，可以一次拿到名称、图片与当前地区价格。
"""

import threading
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

import app.steam_service as steam_service
from app.config import STEAM_GAME_CATALOG_TTL_SECONDS
from app.models import ServiceGift, SteamGame, SteamGameCatalogSync
from app.security import ensure_utc, utc_now

_CATALOG_ROW_ID = 1
_UPSERT_CHUNK_SIZE = 5000

# GetAppList 体积较大，同一进程内只允许一个同步任务，避免并发重复抓取。
_sync_lock = threading.Lock()


def catalog_synced_at(db: Session) -> datetime | None:
    state = db.get(SteamGameCatalogSync, _CATALOG_ROW_ID)
    return ensure_utc(state.synced_at) if state is not None else None


def catalog_needs_sync(db: Session, ttl_seconds: float | None = None) -> bool:
    synced_at = catalog_synced_at(db)
    if synced_at is None:
        return True
    ttl = STEAM_GAME_CATALOG_TTL_SECONDS if ttl_seconds is None else ttl_seconds
    return (utc_now() - synced_at).total_seconds() >= ttl


def catalog_size(db: Session) -> int:
    return int(db.scalar(select(func.count()).select_from(SteamGame)) or 0)


def sync_catalog(db: Session) -> tuple[int, datetime]:
    """拉取全量 Steam 应用目录并写入本地表，返回 (条目数, 同步时间)。"""

    with _sync_lock:
        apps = steam_service.fetch_app_list()
        now = utc_now()

        for start in range(0, len(apps), _UPSERT_CHUNK_SIZE):
            chunk = apps[start : start + _UPSERT_CHUNK_SIZE]
            if not chunk:
                continue
            statement = sqlite_insert(SteamGame).values(
                [
                    {
                        "app_id": item["app_id"],
                        "name": item["name"],
                        "synced_at": now,
                    }
                    for item in chunk
                ]
            )
            # 只刷新名称；详情缓存与价格字段由 appdetails 单独维护。
            statement = statement.on_conflict_do_update(
                index_elements=[SteamGame.app_id],
                set_={"name": statement.excluded.name, "synced_at": now},
            )
            db.execute(statement)
        db.commit()

        app_count = catalog_size(db)
        state = db.get(SteamGameCatalogSync, _CATALOG_ROW_ID)
        if state is None:
            state = SteamGameCatalogSync(id=_CATALOG_ROW_ID)
            db.add(state)
        state.synced_at = now
        state.app_count = app_count
        db.commit()

        return app_count, now


def ensure_catalog(db: Session) -> None:
    """首次访问或超过 TTL 时自动同步目录；同步失败时保留已有数据。"""

    if not catalog_needs_sync(db):
        return
    try:
        sync_catalog(db)
    except steam_service.SteamServiceError:
        # 已经有本地目录时，Steam 暂时不可用不应阻断浏览；完全为空时继续抛出。
        if catalog_size(db) == 0:
            raise


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def search_catalog(
    db: Session, query: str, page: int, page_size: int
) -> tuple[list[SteamGame], int]:
    """按名称分页检索本地游戏目录。"""

    statement = select(SteamGame)
    count_statement = select(func.count()).select_from(SteamGame)

    term = query.strip()
    if term:
        pattern = f"%{_escape_like(term)}%"
        condition = SteamGame.name.ilike(pattern, escape="\\")
        statement = statement.where(condition)
        count_statement = count_statement.where(condition)

    total = int(db.scalar(count_statement) or 0)
    rows = list(
        db.scalars(
            statement.order_by(SteamGame.name, SteamGame.app_id)
            .offset((page - 1) * page_size)
            .limit(page_size)
        ).all()
    )
    return rows, total


def save_game_details(db: Session, details: dict) -> SteamGame:
    """把 appdetails 的详情与价格快照写入目录表（不存在时创建）。"""

    now = utc_now()
    game = db.get(SteamGame, details["app_id"])
    if game is None:
        game = SteamGame(app_id=details["app_id"], name=details["name"], synced_at=now)
        db.add(game)

    game.name = details["name"]
    game.type = details.get("type")
    game.is_free = details.get("is_free")
    game.header_image = details.get("header_image")
    game.short_description = details.get("short_description")
    game.developers = details.get("developers")
    game.publishers = details.get("publishers")
    game.release_date = details.get("release_date")

    price = details.get("price")
    if price:
        game.price_currency = price.get("currency")
        game.price_initial_cents = price.get("initial_cents")
        game.price_final_cents = price.get("final_cents")
        game.price_discount_percent = price.get("discount_percent")
        game.price_initial_formatted = price.get("initial_formatted")
        game.price_final_formatted = price.get("final_formatted")
        game.price_updated_at = now
    else:
        game.price_currency = None
        game.price_initial_cents = None
        game.price_final_cents = None
        game.price_discount_percent = None
        game.price_initial_formatted = None
        game.price_final_formatted = None
        game.price_updated_at = now

    db.commit()
    db.refresh(game)
    return game


def game_price(game: SteamGame) -> dict | None:
    """把目录表里缓存的价格还原为响应结构；从未取过详情时返回 None。"""

    if game.price_updated_at is None:
        return None
    if game.price_final_cents is None and game.price_initial_cents is None:
        return None
    return {
        "currency": game.price_currency,
        "initial_cents": game.price_initial_cents,
        "final_cents": game.price_final_cents,
        "discount_percent": game.price_discount_percent,
        "initial_formatted": game.price_initial_formatted,
        "final_formatted": game.price_final_formatted,
    }


def available_gift_counts(db: Session, app_ids: list[int]) -> dict[int, int]:
    """统计服务账号库存中每个游戏当前可用的礼物副本数量。"""

    unique_ids = list(dict.fromkeys(app_ids))
    if not unique_ids:
        return {}

    statement = (
        select(ServiceGift.app_id, func.count())
        .where(
            ServiceGift.status == "available",
            ServiceGift.app_id.in_(unique_ids),
        )
        .group_by(ServiceGift.app_id)
    )
    # 只统计当前服务账号的库存；切换服务账号后旧库存不应展示给用户。
    service_steam_id = steam_service.service_account_steam_id()
    if service_steam_id:
        statement = statement.where(ServiceGift.service_steam_id == service_steam_id)

    rows = db.execute(statement).all()
    return {int(app_id): int(count) for app_id, count in rows if app_id is not None}
