"""SQLite 增量迁移回归：旧库补列/索引、清理遗留列，并保证重复启动幂等。"""

from __future__ import annotations

from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from sqlalchemy import create_engine

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app import database


class SchemaMigrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmpdir.name) / "legacy.db"
        self.legacy_engine = create_engine(
            f"sqlite:///{self.db_path}",
            connect_args={"check_same_thread": False},
        )
        with self.legacy_engine.begin() as connection:
            connection.exec_driver_sql(
                "CREATE TABLE game_orders (id INTEGER PRIMARY KEY AUTOINCREMENT)"
            )
            connection.exec_driver_sql(
                "CREATE TABLE award_orders ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "provider_steam_id VARCHAR(17), "
                "user_id INTEGER, "
                "target_steam_id VARCHAR(17), "
                "status VARCHAR(32), "
                "expires_at DATETIME)"
            )
            connection.exec_driver_sql(
                "CREATE TABLE award_pricing (id INTEGER PRIMARY KEY, free_mode INTEGER)"
            )
            connection.exec_driver_sql(
                "CREATE TABLE users ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "username VARCHAR(32) NOT NULL UNIQUE, "
                "password_hash VARCHAR(255) NOT NULL)"
            )
            connection.exec_driver_sql(
                "INSERT INTO users (username, password_hash) VALUES ('old_u', 'hash')"
            )
            connection.exec_driver_sql(
                "CREATE TABLE cache_snapshots (id INTEGER PRIMARY KEY, category TEXT, dirty_at DATETIME)"
            )
            connection.exec_driver_sql(
                "CREATE TABLE refund_tasks (id INTEGER PRIMARY KEY, status TEXT, next_retry_at DATETIME)"
            )
            connection.exec_driver_sql(
                "CREATE TABLE payment_audit_logs ("
                "id INTEGER PRIMARY KEY, order_type TEXT, order_id INTEGER, "
                "event_type TEXT, created_at DATETIME)"
            )

    def tearDown(self) -> None:
        self.legacy_engine.dispose()
        self._tmpdir.cleanup()

    def _run_migration(self) -> None:
        with (
            patch.object(database, "engine", self.legacy_engine),
            patch.object(database, "DATABASE_URL", f"sqlite:///{self.db_path}"),
        ):
            database.ensure_schema_updates()
            # 重复启动必须幂等。
            database.ensure_schema_updates()

    def _columns(self, table: str) -> set[str]:
        with self.legacy_engine.begin() as connection:
            return {
                row[1]
                for row in connection.exec_driver_sql(f"PRAGMA table_info({table})")
            }

    def _indexes(self, table: str) -> set[str]:
        with self.legacy_engine.begin() as connection:
            return {
                row[1]
                for row in connection.exec_driver_sql(f"PRAGMA index_list({table})")
            }

    def test_incremental_migration_adds_columns_indexes_and_drops_legacy(self) -> None:
        self._run_migration()

        self.assertIn("service_steam_id", self._columns("game_orders"))
        self.assertIn("purchase_status", self._columns("game_orders"))
        self.assertIn("refund_reference", self._columns("game_orders"))
        self.assertIn("ix_game_orders_service_steam_id", self._indexes("game_orders"))
        self.assertIn("uq_game_orders_active_purchase", self._indexes("game_orders"))

        self.assertIn("delivery_lease_token", self._columns("award_orders"))
        self.assertIn("refunded_cents", self._columns("award_orders"))
        self.assertIn("uq_award_orders_user_pending", self._indexes("award_orders"))

        self.assertIn("email", self._columns("users"))
        self.assertIn("email_verified_at", self._columns("users"))
        self.assertIn("uq_users_email", self._indexes("users"))

        self.assertNotIn("free_mode", self._columns("award_pricing"))
        self.assertIn("ix_cache_snapshots_category", self._indexes("cache_snapshots"))
        self.assertIn("ix_refund_tasks_status_next_retry", self._indexes("refund_tasks"))
        self.assertIn("ix_payment_audit_logs_order", self._indexes("payment_audit_logs"))

        with self.legacy_engine.begin() as connection:
            rows = connection.exec_driver_sql(
                "SELECT username, email FROM users"
            ).fetchall()
            self.assertEqual(rows, [("old_u", None)])

    def test_non_sqlite_database_is_untouched(self) -> None:
        with patch.object(database, "DATABASE_URL", "postgresql://example/db"):
            database.ensure_schema_updates()
        # 没有异常即说明提前返回；旧库不会被 SQLite 迁移触达。

    def test_critical_migration_failure_aborts_startup(self) -> None:
        with (
            patch.object(database, "engine", self.legacy_engine),
            patch.object(database, "DATABASE_URL", f"sqlite:///{self.db_path}"),
            patch.object(database.logger, "exception"),
            patch.object(
                database,
                "_ensure_award_orders_columns",
                side_effect=RuntimeError("simulated column failure"),
            ),
        ):
            with self.assertRaises(database.SchemaMigrationError) as ctx:
                database.ensure_schema_updates()
        self.assertIsInstance(ctx.exception.__cause__, RuntimeError)

    def test_best_effort_migration_failure_continues(self) -> None:
        with (
            patch.object(database, "engine", self.legacy_engine),
            patch.object(database, "DATABASE_URL", f"sqlite:///{self.db_path}"),
            patch.object(database.logger, "exception"),
            patch.object(
                database,
                "_ensure_award_orders_indexes",
                side_effect=RuntimeError("simulated index failure"),
            ),
        ):
            database.ensure_schema_updates()

        # 索引步骤失败后，关键列迁移与遗留列清理仍应继续执行。
        self.assertIn("email", self._columns("users"))
        self.assertNotIn("free_mode", self._columns("award_pricing"))


if __name__ == "__main__":
    unittest.main()
