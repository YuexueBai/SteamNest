"""Alembic 基线迁移与已有库接管回归。"""

from __future__ import annotations

from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

from sqlalchemy import create_engine

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from alembic import command

from app.core import database


class AlembicMigrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmpdir.name) / "alembic.db"
        self.url = f"sqlite:///{self.db_path.as_posix()}"
        self.engine = create_engine(
            self.url,
            connect_args={"check_same_thread": False},
        )

    def tearDown(self) -> None:
        self.engine.dispose()
        self._tmpdir.cleanup()

    def _connect_sqlite(self) -> sqlite3.Connection:
        return sqlite3.connect(self.db_path)

    def test_baseline_creates_full_schema_on_empty_database(self) -> None:
        config = database._alembic_config(self.url)
        command.upgrade(config, "head")

        connection = self._connect_sqlite()
        try:
            tables = {
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            self.assertIn("users", tables)
            self.assertIn("game_orders", tables)
            self.assertIn("award_orders", tables)
            self.assertIn("alembic_version", tables)
            version = connection.execute(
                "SELECT version_num FROM alembic_version"
            ).fetchall()
            self.assertEqual([(database.ALEMBIC_BASELINE_REVISION,)], version)

            partial_index_sql = connection.execute(
                "SELECT sql FROM sqlite_master WHERE name='uq_game_orders_active_purchase'"
            ).fetchone()[0]
            self.assertIn("WHERE purchase_status = 'purchasing'", partial_index_sql)
        finally:
            connection.close()

    def test_existing_database_is_stamped_and_keeps_data(self) -> None:
        with self.engine.begin() as connection:
            connection.exec_driver_sql(
                "CREATE TABLE users ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "username VARCHAR(32) NOT NULL UNIQUE, "
                "password_hash VARCHAR(255) NOT NULL)"
            )
            connection.exec_driver_sql(
                "INSERT INTO users (username, password_hash) VALUES ('old_u', 'hash')"
            )

        with (
            patch.object(database, "engine", self.engine),
            patch.object(database, "DATABASE_URL", self.url),
        ):
            database.upgrade_database_schema()
            # 重复启动必须幂等，且不能把已有库当成空库重放 baseline。
            database.upgrade_database_schema()

        connection = self._connect_sqlite()
        try:
            version = connection.execute(
                "SELECT version_num FROM alembic_version"
            ).fetchall()
            self.assertEqual([(database.ALEMBIC_BASELINE_REVISION,)], version)
            user_columns = {
                row[1] for row in connection.execute("PRAGMA table_info(users)")
            }
            self.assertIn("email", user_columns)
            self.assertIn("email_verified_at", user_columns)
            rows = connection.execute("SELECT username, email FROM users").fetchall()
            self.assertEqual([("old_u", None)], rows)
            self.assertTrue(
                connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='game_orders'"
                ).fetchone()
            )
        finally:
            connection.close()


if __name__ == "__main__":
    unittest.main()
