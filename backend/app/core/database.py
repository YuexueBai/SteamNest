from collections.abc import Generator
import logging
import os
from pathlib import Path

from sqlalchemy import create_engine, event
from sqlalchemy.engine import make_url
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.core.config import DATABASE_URL

logger = logging.getLogger(__name__)
_sqlite_process_lock_handle = None

_connect_args = {"check_same_thread": False} if DATABASE_URL.startswith("sqlite") else {}
engine = create_engine(
    DATABASE_URL,
    connect_args=_connect_args,
    pool_pre_ping=True,
)

if DATABASE_URL.startswith("sqlite"):
    @event.listens_for(engine, "connect")
    def _configure_sqlite_connection(dbapi_connection, _connection_record) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.execute("PRAGMA busy_timeout=5000")
        cursor.close()


SessionLocal = sessionmaker(bind=engine, class_=Session, autoflush=False, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


class SchemaMigrationError(RuntimeError):
    """SQLite 增量迁移失败；启动阶段应显式失败，而不是带着不一致 schema 运行。"""


def _run_critical_step(step: str, fn) -> None:
    try:
        fn()
    except Exception as exc:
        logger.exception("SQLite schema migration step failed: %s", step)
        raise SchemaMigrationError(f"SQLite schema migration failed: {step}") from exc


def _run_best_effort_step(step: str, fn) -> None:
    """索引/遗留列清理允许降级：记录完整异常栈后继续启动。"""

    try:
        fn()
    except Exception:
        logger.exception("SQLite schema migration step failed (continuing): %s", step)


def _table_columns(connection, table: str) -> set[str]:
    return {
        row[1]
        for row in connection.exec_driver_sql(f"PRAGMA table_info({table})")
    }


def _ensure_columns(
    connection,
    table: str,
    additions: dict[str, str],
    columns: set[str],
) -> None:
    for name, ddl in additions.items():
        if name not in columns:
            connection.exec_driver_sql(
                f"ALTER TABLE {table} ADD COLUMN {name} {ddl}"
            )


def _ensure_indexes(connection, statements: tuple[str, ...]) -> None:
    for statement in statements:
        connection.exec_driver_sql(statement)


def _ensure_game_orders_schema(bind=None) -> None:
    with (bind or engine).begin() as connection:
        columns = _table_columns(connection, "game_orders")
        if not columns:
            return
        # 逐列补齐，避免只在缺 service_steam_id 时才迁移；新增列必须可空或带默认值。
        _ensure_columns(
            connection,
            "game_orders",
            {
                "service_steam_id": "VARCHAR(17)",
                "steam_price_cents": "INTEGER",
                "discount_rate_bps": "INTEGER",
                "reserved_cents": "INTEGER NOT NULL DEFAULT 0",
                "reserved_currency": "VARCHAR(8)",
                "reservation_released_at": "DATETIME",
                "purchase_status": "VARCHAR(16) NOT NULL DEFAULT 'none'",
                "purchase_attempts": "INTEGER NOT NULL DEFAULT 0",
                "purchase_reference": "VARCHAR(64)",
                "purchase_cents": "INTEGER",
                "purchase_currency": "VARCHAR(8)",
                "purchased_at": "DATETIME",
                "purchase_error": "VARCHAR(512)",
                "item_type": "VARCHAR(16) NOT NULL DEFAULT 'package'",
                "package_id": "INTEGER",
                "bundle_id": "INTEGER",
                "target_app_id": "INTEGER",
                "option_name": "VARCHAR(512)",
                "refund_reference": "VARCHAR(128)",
                "refunded_cents": "INTEGER",
                "refunded_at": "DATETIME",
                "refund_reason": "VARCHAR(256)",
            },
            columns,
        )
        _ensure_indexes(
            connection,
            (
                "CREATE INDEX IF NOT EXISTS ix_game_orders_service_steam_id "
                "ON game_orders (service_steam_id)",
                "CREATE INDEX IF NOT EXISTS ix_game_orders_purchase_status "
                "ON game_orders (purchase_status)",
            ),
        )


def _ensure_game_orders_active_purchase_index(bind=None) -> None:
    # 同一服务账号只允许一个 purchasing 订单；历史数据若有重复，索引创建失败但
    # 业务层的原子 UPDATE 仍然生效，因此这里只记录完整异常栈，不阻塞启动。
    with (bind or engine).begin() as connection:
        if not _table_columns(connection, "game_orders"):
            return
        connection.exec_driver_sql(
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_game_orders_active_purchase "
            "ON game_orders (service_steam_id) WHERE purchase_status = 'purchasing'"
        )


def _ensure_award_orders_columns(bind=None) -> None:
    # 补齐 award_orders 新增列（与 models.py 声明一致）；列缺失会导致 ORM 查询失败。
    with (bind or engine).begin() as connection:
        order_cols = _table_columns(connection, "award_orders")
        if not order_cols:
            return
        _ensure_columns(
            connection,
            "award_orders",
            {
                "delivery_lease_token": "VARCHAR(64)",
                "refund_reference": "VARCHAR(128)",
                "refunded_cents": "INTEGER",
                "refunded_at": "DATETIME",
                "refund_reason": "VARCHAR(256)",
            },
            order_cols,
        )


def _ensure_award_orders_indexes(bind=None) -> None:
    with (bind or engine).begin() as connection:
        order_cols = _table_columns(connection, "award_orders")
        if not order_cols:
            return
        _ensure_indexes(
            connection,
            (
                "CREATE INDEX IF NOT EXISTS ix_award_orders_provider_status "
                "ON award_orders (provider_steam_id, status)",
                "CREATE INDEX IF NOT EXISTS ix_award_orders_user_status "
                "ON award_orders (user_id, status)",
                "CREATE INDEX IF NOT EXISTS ix_award_orders_target_provider_status "
                "ON award_orders (target_steam_id, provider_steam_id, status)",
                "CREATE INDEX IF NOT EXISTS ix_award_orders_status_expires "
                "ON award_orders (status, expires_at)",
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_award_orders_user_pending "
                "ON award_orders (user_id) WHERE status = 'pending_payment'",
            ),
        )


def _drop_legacy_award_columns(bind=None) -> None:
    # 独立清理历史遗留 free_mode 列，避免旧版 SQLite 不支持 DROP COLUMN 时连带跳过新增列迁移。
    with (bind or engine).begin() as connection:
        pricing_cols = _table_columns(connection, "award_pricing")
        if "free_mode" in pricing_cols:
            connection.exec_driver_sql("ALTER TABLE award_pricing DROP COLUMN free_mode")
        order_cols = _table_columns(connection, "award_orders")
        if "free_mode" in order_cols:
            connection.exec_driver_sql("ALTER TABLE award_orders DROP COLUMN free_mode")


def _ensure_users_columns(bind=None) -> None:
    # 补齐 users 表新增邮箱绑定列（兼容存量老用户 email 为 NULL）；列缺失会导致 ORM 查询失败。
    with (bind or engine).begin() as connection:
        user_columns = _table_columns(connection, "users")
        if not user_columns:
            return
        _ensure_columns(
            connection,
            "users",
            {
                "email": "VARCHAR(255)",
                "email_verified_at": "DATETIME",
            },
            user_columns,
        )


def _ensure_users_indexes(bind=None) -> None:
    with (bind or engine).begin() as connection:
        if not _table_columns(connection, "users"):
            return
        _ensure_indexes(
            connection,
            (
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_users_email "
                "ON users (email)",
            ),
        )


def _ensure_cache_and_payment_indexes(bind=None) -> None:
    # 确保 L3 缓存快照与支付相关表索引齐全（兼容存量 SQLite 数据库）。
    with (bind or engine).begin() as connection:
        if _table_columns(connection, "cache_snapshots"):
            _ensure_indexes(
                connection,
                (
                    "CREATE INDEX IF NOT EXISTS ix_cache_snapshots_category "
                    "ON cache_snapshots (category)",
                    "CREATE INDEX IF NOT EXISTS ix_cache_snapshots_dirty_at "
                    "ON cache_snapshots (dirty_at)",
                ),
            )
        if _table_columns(connection, "refund_tasks"):
            _ensure_indexes(
                connection,
                (
                    "CREATE INDEX IF NOT EXISTS ix_refund_tasks_status_next_retry "
                    "ON refund_tasks (status, next_retry_at)",
                ),
            )
        if _table_columns(connection, "payment_audit_logs"):
            _ensure_indexes(
                connection,
                (
                    "CREATE INDEX IF NOT EXISTS ix_payment_audit_logs_order "
                    "ON payment_audit_logs (order_type, order_id)",
                    "CREATE INDEX IF NOT EXISTS ix_payment_audit_logs_event_created "
                    "ON payment_audit_logs (event_type, created_at)",
                ),
            )


ALEMBIC_BASELINE_REVISION = "0001_baseline"


def ensure_schema_updates(
    bind=None,
    database_url: str | None = None,
) -> None:
    """为已存在的 SQLite 数据库补齐新增列。

    ``Base.metadata.create_all`` 只建新表，不会给已有表加列；本地联调库因此需要
    这里的一小步迁移。其它数据库请使用正式的迁移工具。
    关键列迁移失败会抛出 ``SchemaMigrationError`` 阻止启动；索引/遗留列清理失败只记录异常栈。
    """

    url = database_url or DATABASE_URL
    if not url.startswith("sqlite"):
        return

    _run_critical_step(
        "game_orders columns/indexes",
        lambda: _ensure_game_orders_schema(bind),
    )
    _run_best_effort_step(
        "game_orders active-purchase unique index",
        lambda: _ensure_game_orders_active_purchase_index(bind),
    )
    _run_critical_step(
        "award_orders columns",
        lambda: _ensure_award_orders_columns(bind),
    )
    _run_best_effort_step(
        "award_orders indexes",
        lambda: _ensure_award_orders_indexes(bind),
    )
    _run_best_effort_step(
        "legacy free_mode columns",
        lambda: _drop_legacy_award_columns(bind),
    )
    _run_critical_step(
        "users columns",
        lambda: _ensure_users_columns(bind),
    )
    _run_best_effort_step(
        "users unique email index",
        lambda: _ensure_users_indexes(bind),
    )
    _run_best_effort_step(
        "cache/payment indexes",
        lambda: _ensure_cache_and_payment_indexes(bind),
    )


def _alembic_config(database_url: str):
    from alembic.config import Config

    backend_dir = Path(__file__).resolve().parents[2]
    config = Config(str(backend_dir / "alembic.ini"))
    config.set_main_option("script_location", str(backend_dir / "migrations"))
    config.set_main_option("sqlalchemy.url", database_url.replace("%", "%%"))
    return config


def upgrade_database_schema(
    bind=None,
    database_url: str | None = None,
) -> None:
    """建表/补列后接入 Alembic：已有库 stamp 到 baseline，再统一 upgrade head。

    - 新库：``create_all`` + 补列后 stamp baseline（baseline 也可由 CLI 在空库上建全部表）；
    - 旧库：先补列/索引，再 stamp baseline，避免 baseline 的 CREATE TABLE 撞已有表；
    - 后续迁移只需新增 revision，启动时自动执行。
    """

    from alembic import command
    from alembic.runtime.migration import MigrationContext

    target_engine = bind or engine
    url = database_url or DATABASE_URL

    Base.metadata.create_all(bind=target_engine)
    ensure_schema_updates(bind=target_engine, database_url=url)

    config = _alembic_config(url)
    with target_engine.begin() as connection:
        config.attributes["connection"] = connection
        current_revision = MigrationContext.configure(connection).get_current_revision()
        if current_revision is None:
            # create_all + ensure_schema_updates 已把库带到当前 schema；只登记版本，不重放 baseline。
            command.stamp(config, ALEMBIC_BASELINE_REVISION)
        command.upgrade(config, "head")


def begin_immediate(db: Session) -> None:
    """在 SQLite 上升级为 BEGIN IMMEDIATE 事务，跨进程串行化读写临界区（防超卖与丢失更新）。

    在非 SQLite 引擎上为空操作（应由行锁/隔离级别保证）。
    """

    bind = db.get_bind()
    if bind is None or bind.dialect.name != "sqlite":
        return
    if db.in_transaction():
        db.commit()
    connection = db.connection()
    # SQLAlchemy pysqlite 默认会在首次 DML 时隐式开启事务；
    # 若底层 DBAPI 尚未处于事务中，显式执行 BEGIN IMMEDIATE 获取写锁。
    raw = connection.connection
    if not getattr(raw, "in_transaction", False):
        connection.exec_driver_sql("BEGIN IMMEDIATE")


def acquire_sqlite_single_process_lock() -> None:
    """SQLite 部署下强制单进程 API 护栏，阻止多 worker 并发破坏进程内锁与预扣假设。"""

    global _sqlite_process_lock_handle
    if not DATABASE_URL.startswith("sqlite"):
        return

    for env_key in ("WEB_CONCURRENCY", "UVICORN_WORKERS"):
        raw = os.getenv(env_key, "").strip()
        if raw.isdigit() and int(raw) > 1:
            raise RuntimeError(
                f"SQLite deployment does not support {env_key}={raw}; "
                "use a single worker process or migrate DATABASE_URL to PostgreSQL."
            )

    url = make_url(DATABASE_URL)
    db_path = url.database
    if not db_path or db_path == ":memory:":
        return

    lock_path = Path(f"{db_path}.api.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = lock_path.open("a+b")
    try:
        if os.name == "nt":
            import msvcrt

            handle.seek(0)
            if handle.tell() == 0 and lock_path.stat().st_size == 0:
                handle.write(b"0")
                handle.flush()
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        handle.close()
        raise RuntimeError(
            f"Another SteamNest API process already holds SQLite lock {lock_path}; "
            "SQLite deployment requires a single API worker process."
        ) from exc
    _sqlite_process_lock_handle = handle


def release_sqlite_single_process_lock() -> None:
    """应用退出时释放 SQLite 单进程文件锁。"""

    global _sqlite_process_lock_handle
    handle = _sqlite_process_lock_handle
    _sqlite_process_lock_handle = None
    if handle is None:
        return
    try:
        if os.name == "nt":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass
    finally:
        handle.close()


def get_db() -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
