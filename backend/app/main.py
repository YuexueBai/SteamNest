"""SteamNest 后端 FastAPI 应用入口与生命周期装配。"""

import asyncio
from contextlib import asynccontextmanager, suppress
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles

from app import (  # noqa: F401 - models 注册 SQLAlchemy 元数据
    alipay_service,
    avatar_store,
    award_orders,
    cache as redis_store,
    events,
    features,
    maintenance,
    models,
    payment_lifecycle,
)
from app.database import (
    Base,
    SessionLocal,
    acquire_sqlite_single_process_lock,
    engine,
    ensure_schema_updates,
    release_sqlite_single_process_lock,
)
from app.framework.contracts import register_exception_handlers
from app.framework.http_client import http_gateway
from app.framework.metrics import MetricsMiddleware
from app.routers.admin_console import router as admin_console_router
from app.routers.auth import router as auth_router
from app.routers.award_admin import router as award_admin_router
from app.routers.awards import router as awards_router
from app.routers.features import router as features_router
from app.routers.payments import router as payments_router
from app.routers.steam_binding import router as steam_binding_router
from app.routers.steam_friends import router as steam_friends_router
from app.routers.steam_games import router as steam_games_router
from app.routers.system import router as system_router


@asynccontextmanager
async def lifespan(_app: FastAPI):
    # 启动安全护栏：SQLite 单进程锁 + 支付宝配置/沙箱禁真实交付校验。
    acquire_sqlite_single_process_lock()
    try:
        alipay_service.validate_payment_runtime_config()
    except Exception:
        release_sqlite_single_process_lock()
        raise

    # 首次启动自动建表；已有 SQLite 库通过 ensure_schema_updates 补齐增量列与索引。
    Base.metadata.create_all(bind=engine)
    ensure_schema_updates()

    # 初始化社区奖励默认定价与付费功能开关（仅补齐缺失键，不覆盖后台修改）。
    db = SessionLocal()
    try:
        award_orders.ensure_pricing(db)
        features.ensure_feature_defaults(db)
    finally:
        db.close()

    # 非阻塞预热 L3 SQLite 已有快照到进程内 L1 内存（零上游请求），再启动常规后台维护循环。
    warmup_task = asyncio.create_task(
        asyncio.to_thread(maintenance.warmup_cached_snapshots)
    )
    steam_maintenance_task = asyncio.create_task(maintenance.steam_maintenance_loop())
    game_retry_task = asyncio.create_task(maintenance.game_order_retry_loop())
    try:
        yield
    finally:
        warmup_task.cancel()
        steam_maintenance_task.cancel()
        game_retry_task.cancel()
        with suppress(asyncio.CancelledError):
            await warmup_task
        with suppress(asyncio.CancelledError):
            await steam_maintenance_task
        with suppress(asyncio.CancelledError):
            await game_retry_task
        # 优雅停机：刷出 Kafka 缓冲事件，关闭本地履约线程池、Redis、媒体管线与 HTTP 连接池。
        award_orders.shutdown()
        payment_lifecycle.shutdown()
        events.close_producer()
        redis_store.close()
        avatar_store.shutdown()
        http_gateway.close()
        release_sqlite_single_process_lock()


app = FastAPI(
    title="SteamNest Backend API",
    version="0.1.0",
    lifespan=lifespan,
)
register_exception_handlers(app)
app.add_middleware(MetricsMiddleware)

# 管理后台与独立用户端均使用 Authorization Bearer Token，不依赖 Cookie。
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# 站点账号与 Steam 业务路由
app.include_router(auth_router)
app.include_router(steam_binding_router)
app.include_router(steam_friends_router)
app.include_router(steam_games_router)
app.include_router(awards_router)
app.include_router(payments_router)

# 管理后台与运维观测路由
app.include_router(award_admin_router)
app.include_router(admin_console_router)
app.include_router(system_router)
app.include_router(features_router)


@app.get("/health", tags=["health"])
def health() -> dict[str, str]:
    return {"status": "ok"}


# 本地头像缓存：users/（收礼用户）与 providers/（服务账号）。
# 开发/联调由 FastAPI 直接托管；生产由 Nginx alias 到同一目录。
avatar_store.ensure_storage()
app.mount(
    "/avatars",
    StaticFiles(directory=avatar_store.AVATAR_STORAGE_DIR),
    name="avatars",
)

# 同源托管 frontend/ 下的管理后台（admin.html / admin.js / styles.css）。
# 用户端已拆分到独立项目，根路径直接跳转到管理后台。
FRONTEND_DIR = Path(__file__).resolve().parents[2] / "frontend"


@app.get("/", include_in_schema=False)
def root() -> RedirectResponse:
    return RedirectResponse(url="/admin.html")


app.mount("/", StaticFiles(directory=FRONTEND_DIR), name="frontend")
