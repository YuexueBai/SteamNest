import asyncio
from contextlib import asynccontextmanager, suppress
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

from app import friend_requests, models  # noqa: F401 - models register SQLAlchemy metadata
from app.database import Base, engine
from app.routers.auth import router as auth_router
from app.routers.steam import router as steam_router


@asynccontextmanager
async def lifespan(_app: FastAPI):
    # For this starter, create_all keeps first startup simple. Use Alembic for schema evolution.
    Base.metadata.create_all(bind=engine)
    # 长期好友缓存刷新与超时好友请求撤回；在后台线程中执行，不阻塞请求。
    maintenance = asyncio.create_task(friend_requests.maintenance_loop())
    try:
        yield
    finally:
        maintenance.cancel()
        with suppress(asyncio.CancelledError):
            await maintenance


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


@app.get("/health", tags=["health"])
def health() -> dict[str, str]:
    return {"status": "ok"}


# 同源托管 frontend/ 下的注册、登录、退出验收页面（index.html / app.js / styles.css）。
FRONTEND_DIR = Path(__file__).resolve().parents[2] / "frontend"
app.mount("/", StaticFiles(directory=FRONTEND_DIR, html=True), name="frontend")
