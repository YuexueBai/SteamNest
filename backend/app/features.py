"""付费服务上线开关（需求 9）。

开关只覆盖有收费的服务：游戏出售（game_shop）与社区奖励（community_rewards）。
Steam 绑定、好友、好友请求、赠送自己库存礼物、赠送资格查询等免费功能不纳入开关。

feature_flags 每次请求实时读库，不做进程内缓存，后台修改后立即生效。
"""

from dataclasses import dataclass
from datetime import datetime

from fastapi import Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from app import events
from app.database import get_db
from app.models import AdminUser, FeatureFlag
from app.security import utc_now


@dataclass(frozen=True)
class FeatureDefinition:
    key: str
    name: str
    description: str
    default_enabled: bool = False


# 顺序即后台展示顺序；新增付费功能时必须同时在这里登记并在接口上使用 require_feature。
FEATURE_DEFINITIONS: tuple[FeatureDefinition, ...] = (
    FeatureDefinition(
        key="game_shop",
        name="游戏出售",
        description=(
            "游戏商店的搜索、推荐、大全、详情与下单；关闭后已有订单仍可查看、支付、"
            "取消与重试赠送。"
        ),
        default_enabled=False,
    ),
    FeatureDefinition(
        key="community_rewards",
        name="社区奖励",
        description="Steam 社区奖励购买；需求 10 上线后生效。",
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


def is_feature_enabled(db: Session, key: str) -> bool:
    row = db.get(FeatureFlag, key)
    if row is not None:
        return bool(row.enabled)
    # 理论上启动时会补齐所有 key；缺行时回退到代码中的默认值。
    definition = get_feature_definition(key)
    return bool(definition.default_enabled) if definition is not None else False


def list_feature_states(db: Session) -> list[dict[str, object]]:
    """按 FEATURE_DEFINITIONS 的顺序返回后台展示所需的全部状态。"""

    rows = {row.key: row for row in db.scalars(select(FeatureFlag)).all()}
    admin_cache: dict[int, AdminUser | None] = {}
    states: list[dict[str, object]] = []

    for definition in FEATURE_DEFINITIONS:
        row = rows.get(definition.key)
        enabled = bool(row.enabled) if row is not None else definition.default_enabled
        updated_at: datetime | None = row.updated_at if row is not None else None
        updated_by: str | None = None
        if row is not None and row.updated_by_admin_id is not None:
            if row.updated_by_admin_id not in admin_cache:
                admin_cache[row.updated_by_admin_id] = db.get(
                    AdminUser, row.updated_by_admin_id
                )
            admin = admin_cache[row.updated_by_admin_id]
            updated_by = admin.username if admin is not None else None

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

    row = db.get(FeatureFlag, key)
    if row is None:  # pragma: no cover - 正常 upsert 后必然存在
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
