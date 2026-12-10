"""Alembic 环境：应用启动与 CLI 共用同一份迁移脚本。

- CLI：`cd backend && python -m alembic upgrade head`
- 临时库：`python -m alembic -x db_url=sqlite:///tmp.db upgrade head`
- 应用启动：`database.upgrade_database_schema()` 会用 config.DATABASE_URL 覆盖 URL。
"""

from __future__ import annotations

from pathlib import Path
import sys

from alembic import context
from sqlalchemy import create_engine, pool

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.core.config import DATABASE_URL  # noqa: E402
from app.core.database import Base  # noqa: E402
import app.core.models  # noqa: E402,F401 - 注册全部 ORM 表

config = context.config
target_metadata = Base.metadata


def _database_url() -> str:
    overrides = context.get_x_argument(as_dictionary=True)
    return (
        overrides.get("db_url")
        or config.get_main_option("sqlalchemy.url")
        or DATABASE_URL
    )


def run_migrations_offline() -> None:
    url = _database_url()
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        render_as_batch=url.startswith("sqlite"),
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    provided_connection = config.attributes.get("connection")
    if provided_connection is not None:
        # 应用启动时复用 database.engine 的连接，避免 in-memory/临时库被另开连接。
        context.configure(
            connection=provided_connection,
            target_metadata=target_metadata,
            render_as_batch=provided_connection.dialect.name == "sqlite",
        )
        with context.begin_transaction():
            context.run_migrations()
        return

    url = _database_url()
    connect_args = {"check_same_thread": False} if url.startswith("sqlite") else {}
    connectable = create_engine(
        url,
        connect_args=connect_args,
        poolclass=pool.NullPool,
    )
    try:
        with connectable.connect() as connection:
            context.configure(
                connection=connection,
                target_metadata=target_metadata,
                render_as_batch=url.startswith("sqlite"),
            )
            with context.begin_transaction():
                context.run_migrations()
    finally:
        connectable.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
