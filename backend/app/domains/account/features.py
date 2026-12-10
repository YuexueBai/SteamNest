"""付费服务上线开关。

使用框架层 `app_cache`（L1 短缓存 + L2 Redis，标签 `features`）加速高频读，
管理端修改开关时立即失效缓存，保持近实时一致。
"""

from dataclasses import dataclass
from datetime import datetime

from fastapi import Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from app.infra import events
from app.core.database import get_db
from app.core.domain_types import FeatureKey
from app.framework.cache import app_cache
from app.core.models import AdminUser, FeatureFlag
from app.core.security import utc_now

_FEATURE_CACHE_KEY = "features:map"
_FEATURE_CACHE_TAG = "features"
_FEATURE_CACHE_TTL_SECONDS = 30.0
_FEATURE_CACHE_L1_SECONDS = 3.0


@dataclass(frozen=True)
class FeatureDefinition:
    key: str
    name: str
    description: str
    default_enabled: bool = False


# 顺序即后台展示顺序；新增付费功能时必须同时在这里登记并在接口上使用 require_feature。
FEATURE_DEFINITIONS: tuple[FeatureDefinition, ...] = (
    FeatureDefinition(
        key=FeatureKey.GAME_SHOP.value,
        name="游戏出售",
        description=(
            "游戏商店的搜索、推荐、大全、详情与下单；关闭后已有订单仍可查看、支付、"
            "取消与重试赠送。"
        ),
        default_enabled=False,
    ),
    FeatureDefinition(
        key=FeatureKey.COMMUNITY_REWARDS.value,
        name="社区奖励",
        description="Steam 社区奖励购买；关闭后已有订单仍可查看、支付、取消与重试交付。",
        default_enabled=False,
    ),
)

FEATURE_DEFINITIONS_BY_KEY: dict[str, FeatureDefinition] = {
    definition.key: definition for definition in FEATURE_DEFINITIONS
}


def get_feature_definition(key: str) -> FeatureDefinition | None:
    return FEATURE_DEFINITIONS_BY_KEY.get(key)


def ensure_feature_defaults(db: Session) -> None:
    """只补齐缺失的 key，不覆盖数据库里已有的值（后台调整跨重启保留）。"""

    now = utc_now()
    for definition in FEATURE_DEFINITIONS:
        statement = (
            sqlite_insert(FeatureFlag)
            .values(
                key=definition.key,
                enabled=definition.default_enabled,
                updated_at=now,
            )
            .on_conflict_do_nothing(index_elements=[FeatureFlag.key])
        )
        db.execute(statement)
    db.commit()
    app_cache.invalidate(_FEATURE_CACHE_KEY, tags=(_FEATURE_CACHE_TAG,))


def get_feature_map(db: Session) -> dict[str, bool]:
    """单次 SQL + 多级缓存读取全部功能开关映射。"""

    def _load() -> dict[str, bool]:
        rows = {row.key: bool(row.enabled) for row in db.scalars(select(FeatureFlag)).all()}
        return {
            definition.key: rows.get(definition.key, definition.default_enabled)
            for definition in FEATURE_DEFINITIONS
        }

    return app_cache.get_or_load(
        _FEATURE_CACHE_KEY,
        _load,
        ttl=_FEATURE_CACHE_TTL_SECONDS,
        l1_ttl=_FEATURE_CACHE_L1_SECONDS,
        tags=(_FEATURE_CACHE_TAG,),
        use_redis=True,
    ).value


def is_feature_enabled(db: Session, key: str) -> bool:
    feature_map = get_feature_map(db)
    if key in feature_map:
        return feature_map[key]
    definition = get_feature_definition(key)
    return bool(definition.default_enabled) if definition is not None else False


def list_feature_states(db: Session) -> list[dict[str, object]]:
    """按 FEATURE_DEFINITIONS 的顺序返回后台展示所需的全部状态。"""

    rows = {row.key: row for row in db.scalars(select(FeatureFlag)).all()}
    admin_ids = {
        row.updated_by_admin_id
        for row in rows.values()
        if row.updated_by_admin_id is not None
    }
    admin_names: dict[int, str] = {}
    if admin_ids:
        for admin in db.scalars(
            select(AdminUser).where(AdminUser.id.in_(admin_ids))
        ).all():
            admin_names[admin.id] = admin.username

    states: list[dict[str, object]] = []
    for definition in FEATURE_DEFINITIONS:
        row = rows.get(definition.key)
        enabled = bool(row.enabled) if row is not None else definition.default_enabled
        updated_at: datetime | None = row.updated_at if row is not None else None
        updated_by = (
            admin_names.get(row.updated_by_admin_id)
            if row is not None and row.updated_by_admin_id is not None
            else None
        )
        states.append(
            {
                "key": definition.key,
                "name": definition.name,
                "description": definition.description,
                "enabled": enabled,
                "updated_at": updated_at,
                "updated_by": updated_by,
            }
        )
    return states


def set_feature_enabled(db: Session, key: str, enabled: bool, admin_id: int) -> FeatureFlag:
    """写入开关；只有 FEATURE_DEFINITIONS 中登记过的 key 允许修改。"""

    if get_feature_definition(key) is None:
        raise KeyError(key)

    now = utc_now()
    statement = sqlite_insert(FeatureFlag).values(
        key=key,
        enabled=enabled,
        updated_at=now,
        updated_by_admin_id=admin_id,
    )
    statement = statement.on_conflict_do_update(
        index_elements=[FeatureFlag.key],
        set_={
            "enabled": statement.excluded.enabled,
            "updated_at": statement.excluded.updated_at,
            "updated_by_admin_id": statement.excluded.updated_by_admin_id,
        },
    )
    db.execute(statement)
    db.commit()
    app_cache.invalidate(_FEATURE_CACHE_KEY, tags=(_FEATURE_CACHE_TAG,))

    row = db.get(FeatureFlag, key)
    if row is None:  # pragma: no cover
        raise RuntimeError(f"Feature flag was not persisted: {key}")

    events.publish_event(
        events.FEATURE_UPDATED,
        {"key": key, "enabled": bool(row.enabled), "admin_id": admin_id},
        key=key,
    )
    return row


def require_feature(key: str):
    """依赖工厂：功能关闭时返回 403，detail 固定为 Feature is disabled: <key>。"""

    def dependency(db: Session = Depends(get_db)) -> None:
        if not is_feature_enabled(db, key):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Feature is disabled: {key}",
            )

    return dependency
