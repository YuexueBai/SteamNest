from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.database import Base, engine
from app import models  # noqa: F401 - ensure models are registered in SQLAlchemy metadata
from app.routers.auth import router as auth_router


@asynccontextmanager
async def lifespan(_app: FastAPI):
    # For this starter, create_all keeps first startup simple. Use Alembic for schema evolution.
    Base.metadata.create_all(bind=engine)
    yield


app = FastAPI(
    title="FastAPI Auth Starter",
    version="0.1.0",
    lifespan=lifespan,
)
app.include_router(auth_router)


@app.get("/health", tags=["health"])
def health() -> dict[str, str]:
    return {"status": "ok"}
