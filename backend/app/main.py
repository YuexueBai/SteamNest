import asyncio
from contextlib import asynccontextmanager, suppress
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles

from app import (  # noqa: F401 - models register SQLAlchemy metadata
    award_orders,
    avatar_store,
    cache,
    events,
    features,
    friend_requests,
    game_orders,
    models,
)
from app.database import Base, SessionLocal, engine, ensure_schema_updates
from app.framework.contracts import register_exception_handlers
from app.framework.http_client import http_gateway
from app.framework.metrics import MetricsMiddleware
from app.routers.admin import router as admin_router
from app.routers.admin_console import router as admin_console_router
from app.routers.auth import router as auth_router
from app.routers.awards import router as awards_router
from app.routers.features import router as features_router
from app.routers.steam import router as steam_router
from app.routers.system import router as system_router


@asynccontextmanager
async def lifespan(_app: FastAPI):
    # For this starter, create_all keeps first startup simple. Use Alembic for schema evolution.
    Base.metadata.create_all(bind=engine)
    # create_all 不会给已有表加列；本地 SQLite 库在这里补齐新增字段。
    ensure_schema_updates()
    # 社区奖励定价固定一行；首次启动时写入免费测试期默认值。
    db = SessionLocal()
    try:
        award_orders.ensure_pricing(db)
        # 功能开关只补齐缺失 key，不覆盖后台已经调整过的值。
        features.ensure_feature_defaults(db)
    finally:
        db.close()
    # 长期好友缓存刷新与超时好友请求撤回；在后台线程中执行，不阻塞请求。
    maintenance = asyncio.create_task(friend_requests.maintenance_loop())
    # 游戏订单补偿：回调后台任务丢失/进程重启后，paid 订单仍会被继续履约。
    game_maintenance = asyncio.create_task(game_orders.maintenance_loop())
    try:
        yield
    finally:
        maintenance.cancel()
        game_maintenance.cancel()
        with suppress(asyncio.CancelledError):
            await maintenance
        with suppress(asyncio.CancelledError):
            await game_maintenance
        # 尽量把 Kafka 缓冲事件刷出去，并关闭本地履约池、Redis 连接池、媒体刷盘与 HTTP 长连接池。
        award_orders.shutdown()
        events.close_producer()
        cache.close()
        avatar_store.shutdown()
        http_gateway.close()


app = FastAPI(
    title="FastAPI Auth Starter",
    version="0.1.0",
    lifespan=lifespan,
)
register_exception_handlers(app)
app.add_middleware(MetricsMiddleware)

# 验收页面允许通过 file:// 或其他本地端口打开；Token 走 Authorization 头，不依赖 Cookie。
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(auth_router)
app.include_router(steam_router)
app.include_router(awards_router)
app.include_router(admin_router)
app.include_router(admin_console_router)
# 基础设施状态（Redis / Kafka）与公开只读功能开关。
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
