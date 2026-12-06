from collections.abc import Generator
import logging

from sqlalchemy import create_engine, event
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.config import DATABASE_URL

logger = logging.getLogger(__name__)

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


    # 补齐 award_orders 高频查询的复合索引（与 models.py 声明一致），并清理历史 free_mode 列。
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
            if order_cols:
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
    except Exception as exc:  # noqa: BLE001
        logger.warning("Unable to migrate award_pricing/award_orders schema: %s", exc)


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
    except Exception as exc:  # noqa: BLE001
        logger.warning("Unable to ensure cache_snapshots indexes: %s", exc)


def get_db() -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
