"""SQLite 增量迁移回归：旧库补列/索引、清理遗留列，并保证重复启动幂等。"""

from __future__ import annotations

from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from sqlalchemy import create_engine

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.core import database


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
                "expires_at DATETIME, "
                "free_mode INTEGER)"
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

    def _column_info(self, table: str) -> dict[str, dict[str, object]]:
        with self.legacy_engine.begin() as connection:
            return {
                row[1]: {
                    "type": row[2],
                    "notnull": bool(row[3]),
                    "default": row[4],
                }
                for row in connection.exec_driver_sql(f"PRAGMA table_info({table})")
            }

    def _index_info(self, table: str) -> dict[str, dict[str, object]]:
        with self.legacy_engine.begin() as connection:
            info: dict[str, dict[str, object]] = {}
            for row in connection.exec_driver_sql(f"PRAGMA index_list({table})"):
                name = row[1]
                info[name] = {
                    "unique": bool(row[2]),
                    "partial": bool(row[4]),
                    "columns": [
                        column[2]
                        for column in connection.exec_driver_sql(
                            f"PRAGMA index_info({name})"
                        )
                    ],
                }
            return info

    def test_incremental_migration_adds_columns_indexes_and_drops_legacy(self) -> None:
        self._run_migration()

        game_columns = self._column_info("game_orders")
        self.assertIn("service_steam_id", game_columns)
        self.assertIn("purchase_status", game_columns)
        self.assertIn("refund_reference", game_columns)
        self.assertEqual("0", game_columns["reserved_cents"]["default"])
        self.assertEqual("'none'", game_columns["purchase_status"]["default"])
        self.assertEqual("0", game_columns["purchase_attempts"]["default"])
        self.assertEqual("'package'", game_columns["item_type"]["default"])

        game_indexes = self._index_info("game_orders")
        self.assertEqual(["service_steam_id"], game_indexes["ix_game_orders_service_steam_id"]["columns"])
        self.assertFalse(game_indexes["ix_game_orders_service_steam_id"]["unique"])
        self.assertEqual(
            {"unique": True, "partial": True, "columns": ["service_steam_id"]},
            game_indexes["uq_game_orders_active_purchase"],
        )

        award_columns = self._column_info("award_orders")
        self.assertIn("delivery_lease_token", award_columns)
        self.assertIn("refunded_cents", award_columns)
        self.assertNotIn("free_mode", award_columns)
        award_indexes = self._index_info("award_orders")
        self.assertEqual(
            {"unique": True, "partial": True, "columns": ["user_id"]},
            award_indexes["uq_award_orders_user_pending"],
        )

        user_columns = self._column_info("users")
        self.assertIn("email", user_columns)
        self.assertIn("email_verified_at", user_columns)
        self.assertTrue(self._index_info("users")["uq_users_email"]["unique"])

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
        fake_engine = MagicMock()
        with (
            patch.object(database, "engine", fake_engine),
            patch.object(database, "DATABASE_URL", "postgresql://example/db"),
        ):
            database.ensure_schema_updates()
        fake_engine.begin.assert_not_called()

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
        self.assertNotIn("free_mode", self._columns("award_orders"))


if __name__ == "__main__":
    unittest.main()
