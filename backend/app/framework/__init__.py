"""SteamNest 后端通用框架层。

将多级缓存、分段锁、连接池 HTTP 网关、统一契约/鉴权与异步媒体管线收敛到本包，
业务模块只声明领域规则，减少重复样板与代码阅读成本。
"""

from __future__ import annotations

from typing import Any

from app.framework.cache import CacheResult, Singleflight, TieredCache, app_cache
from app.framework.contracts import (
    AppError,
    UtcDatetime,
    register_exception_handlers,
    verify_payment_callback_secret,
)
from app.framework.locks import StripedLock
from app.framework.metrics import MetricsMiddleware, MetricsRegistry, metrics_registry

_LAZY_REFRESH_EXPORTS = frozenset(
    {
        "RefreshCoordinator",
        "SnapshotMeta",
        "SnapshotStore",
        "refresh_coordinator",
        "snapshot_store",
    }
)


def __getattr__(name: str) -> Any:
    """延迟导出依赖 ORM 模型的 refresh 符号，避免 app.core.domain_types <-> app.core.models 循环导入。"""

    if name in _LAZY_REFRESH_EXPORTS:
        from app.framework import refresh

        return getattr(refresh, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

__all__ = [
    "AppError",
    "CacheResult",
    "MetricsMiddleware",
    "MetricsRegistry",
    "RefreshCoordinator",
    "Singleflight",
    "SnapshotMeta",
    "SnapshotStore",
    "StripedLock",
    "TieredCache",
    "UtcDatetime",
    "app_cache",
    "metrics_registry",
    "refresh_coordinator",
    "register_exception_handlers",
    "snapshot_store",
    "verify_payment_callback_secret",
]
