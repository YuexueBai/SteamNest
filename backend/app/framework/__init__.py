"""SteamNest 后端通用框架层。

将多级缓存、分段锁、连接池 HTTP 网关、统一契约/鉴权与异步媒体管线收敛到本包，
业务模块只声明领域规则，减少重复样板与代码阅读成本。
"""

from app.framework.cache import CacheResult, Singleflight, TieredCache, app_cache
from app.framework.contracts import (
    AppError,
    UtcDatetime,
    register_exception_handlers,
    verify_payment_callback_secret,
)
from app.framework.locks import StripedLock
from app.framework.metrics import MetricsMiddleware, MetricsRegistry, metrics_registry

__all__ = [
    "AppError",
    "CacheResult",
    "MetricsMiddleware",
    "MetricsRegistry",
    "Singleflight",
    "StripedLock",
    "TieredCache",
    "UtcDatetime",
    "app_cache",
    "metrics_registry",
    "register_exception_handlers",
    "verify_payment_callback_secret",
]
