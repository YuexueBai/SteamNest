import asyncio
from contextlib import asynccontextmanager, suppress
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

from app import award_orders, cache, events, features, friend_requests, models  # noqa: F401 - models register SQLAlchemy metadata
from app.database import Base, SessionLocal, engine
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
    try:
        yield
    finally:
        maintenance.cancel()
        with suppress(asyncio.CancelledError):
            await maintenance
        # 尽量把 Kafka 缓冲事件刷出去，并关闭 Redis 连接池。
        events.close_producer()
        cache.close()


app = FastAPI(
    title="FastAPI Auth Starter",
    version="0.1.0",
    lifespan=lifespan,
)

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


# 同源托管 frontend/ 下的注册、登录、退出验收页面（index.html / app.js / styles.css）。
FRONTEND_DIR = Path(__file__).resolve().parents[2] / "frontend"
app.mount("/", StaticFiles(directory=FRONTEND_DIR, html=True), name="frontend")
