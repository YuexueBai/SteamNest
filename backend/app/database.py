from collections.abc import Generator
import logging
import os
from pathlib import Path

from sqlalchemy import create_engine, event
from sqlalchemy.engine import make_url
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.config import DATABASE_URL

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


def ensure_schema_updates() -> None:
    """为已存在的 SQLite 数据库补齐新增列。

    ``Base.metadata.create_all`` 只建新表，不会给已有表加列；本地联调库因此需要
    这里的一小步迁移。其它数据库请使用正式的迁移工具。
    """

    if not DATABASE_URL.startswith("sqlite"):
        return

    with engine.begin() as connection:
        columns = {
            row[1]
            for row in connection.exec_driver_sql("PRAGMA table_info(game_orders)")
        }
        if columns:
            # 逐列补齐，避免只在缺 service_steam_id 时才迁移；新增列必须可空或带默认值。
            additions = {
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
            }
            for name, ddl in additions.items():
                if name not in columns:
                    connection.exec_driver_sql(
                        f"ALTER TABLE game_orders ADD COLUMN {name} {ddl}"
                    )
            connection.exec_driver_sql(
                "CREATE INDEX IF NOT EXISTS ix_game_orders_service_steam_id "
                "ON game_orders (service_steam_id)"
            )
            connection.exec_driver_sql(
                "CREATE INDEX IF NOT EXISTS ix_game_orders_purchase_status "
                "ON game_orders (purchase_status)"
            )

    # 同一服务账号只允许一个 purchasing 订单；历史数据若有重复，索引创建失败但
    # 业务层的原子 UPDATE 仍然生效，这里只记录日志，不阻塞启动。
    if columns:
        try:
            with engine.begin() as connection:
                connection.exec_driver_sql(
                    "CREATE UNIQUE INDEX IF NOT EXISTS uq_game_orders_active_purchase "
                    "ON game_orders (service_steam_id) WHERE purchase_status = 'purchasing'"
                )
        except Exception as exc:  # noqa: BLE001 - 迁移不能因历史脏数据阻塞启动
            logger.warning("Unable to create the active game purchase index: %s", exc)


    # 补齐 award_orders 新增列与高频查询复合索引（与 models.py 声明一致）。
    try:
        with engine.begin() as connection:
            order_cols = {
                row[1]
                for row in connection.exec_driver_sql("PRAGMA table_info(award_orders)")
            }
            if order_cols:
                award_additions = {
                    "delivery_lease_token": "VARCHAR(64)",
                    "refund_reference": "VARCHAR(128)",
                    "refunded_cents": "INTEGER",
                    "refunded_at": "DATETIME",
                    "refund_reason": "VARCHAR(256)",
                }
                for name, ddl in award_additions.items():
                    if name not in order_cols:
                        connection.exec_driver_sql(
                            f"ALTER TABLE award_orders ADD COLUMN {name} {ddl}"
                        )
                connection.exec_driver_sql(
                    "CREATE INDEX IF NOT EXISTS ix_award_orders_provider_status "
                    "ON award_orders (provider_steam_id, status)"
                )
                connection.exec_driver_sql(
                    "CREATE INDEX IF NOT EXISTS ix_award_orders_user_status "
                    "ON award_orders (user_id, status)"
                )
                connection.exec_driver_sql(
                    "CREATE INDEX IF NOT EXISTS ix_award_orders_target_provider_status "
                    "ON award_orders (target_steam_id, provider_steam_id, status)"
                )
                connection.exec_driver_sql(
                    "CREATE INDEX IF NOT EXISTS ix_award_orders_status_expires "
                    "ON award_orders (status, expires_at)"
                )
                try:
                    connection.exec_driver_sql(
                        "CREATE UNIQUE INDEX IF NOT EXISTS uq_award_orders_user_pending "
                        "ON award_orders (user_id) WHERE status = 'pending_payment'"
                    )
                except Exception as idx_exc:  # noqa: BLE001
                    logger.warning(
                        "Unable to create uq_award_orders_user_pending index: %s",
                        idx_exc,
                    )
    except Exception as exc:  # noqa: BLE001
        logger.warning("Unable to migrate award_orders columns/indexes: %s", exc)

    # 独立清理历史遗留 free_mode 列，避免旧版 SQLite 不支持 DROP COLUMN 时连带跳过上述新增列迁移。
    try:
        with engine.begin() as connection:
            pricing_cols = {
                row[1]
                for row in connection.exec_driver_sql("PRAGMA table_info(award_pricing)")
            }
            if "free_mode" in pricing_cols:
                connection.exec_driver_sql("ALTER TABLE award_pricing DROP COLUMN free_mode")
            order_cols = {
                row[1]
                for row in connection.exec_driver_sql("PRAGMA table_info(award_orders)")
            }
            if "free_mode" in order_cols:
                connection.exec_driver_sql("ALTER TABLE award_orders DROP COLUMN free_mode")
    except Exception as exc:  # noqa: BLE001
        logger.warning("Unable to drop legacy free_mode column: %s", exc)


    # 补齐 users 表新增邮箱绑定列与唯一索引（兼容存量老用户 email 为 NULL）。
    try:
        with engine.begin() as connection:
            user_columns = {
                row[1]
                for row in connection.exec_driver_sql("PRAGMA table_info(users)")
            }
            if user_columns:
                if "email" not in user_columns:
                    connection.exec_driver_sql(
                        "ALTER TABLE users ADD COLUMN email VARCHAR(255)"
                    )
                if "email_verified_at" not in user_columns:
                    connection.exec_driver_sql(
                        "ALTER TABLE users ADD COLUMN email_verified_at DATETIME"
                    )
                connection.exec_driver_sql(
                    "CREATE UNIQUE INDEX IF NOT EXISTS uq_users_email "
                    "ON users (email)"
                )
    except Exception as exc:  # noqa: BLE001
        logger.warning("Unable to migrate users email columns: %s", exc)

    # 确保 L3 缓存快照表索引齐全（兼容存量 SQLite 数据库）。
    try:
        with engine.begin() as connection:
            has_cache_snapshots = bool(
                connection.exec_driver_sql("PRAGMA table_info(cache_snapshots)").fetchall()
            )
            if has_cache_snapshots:
                connection.exec_driver_sql(
                    "CREATE INDEX IF NOT EXISTS ix_cache_snapshots_category "
                    "ON cache_snapshots (category)"
                )
                connection.exec_driver_sql(
                    "CREATE INDEX IF NOT EXISTS ix_cache_snapshots_dirty_at "
                    "ON cache_snapshots (dirty_at)"
                )
            has_refund_tasks = bool(
                connection.exec_driver_sql("PRAGMA table_info(refund_tasks)").fetchall()
            )
            if has_refund_tasks:
                connection.exec_driver_sql(
                    "CREATE INDEX IF NOT EXISTS ix_refund_tasks_status_next_retry "
                    "ON refund_tasks (status, next_retry_at)"
                )
            has_payment_audit_logs = bool(
                connection.exec_driver_sql("PRAGMA table_info(payment_audit_logs)").fetchall()
            )
            if has_payment_audit_logs:
                connection.exec_driver_sql(
                    "CREATE INDEX IF NOT EXISTS ix_payment_audit_logs_order "
                    "ON payment_audit_logs (order_type, order_id)"
                )
                connection.exec_driver_sql(
                    "CREATE INDEX IF NOT EXISTS ix_payment_audit_logs_event_created "
                    "ON payment_audit_logs (event_type, created_at)"
                )
    except Exception as exc:  # noqa: BLE001
        logger.warning("Unable to ensure cache_snapshots/refund_tasks/payment_audit_logs indexes: %s", exc)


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
