"""Pruebas de la capa única de conexión SQLite."""

from __future__ import annotations

import sqlite3
import threading
from pathlib import Path

import pytest

from asuna.storage.db import Database, transaction


@pytest.fixture
async def db(tmp_path: Path):
    database = Database(tmp_path / "asuna.db")
    yield database
    await database.close()


class TestConnection:
    async def test_creates_parent_directories(self, tmp_path: Path) -> None:
        database = Database(tmp_path / "sub" / "dir" / "asuna.db")
        try:
            await database.fetch_one("SELECT 1")
            assert (tmp_path / "sub" / "dir" / "asuna.db").is_file()
        finally:
            await database.close()

    async def test_pragmas(self, db: Database) -> None:
        journal = await db.fetch_one("PRAGMA journal_mode")
        foreign_keys = await db.fetch_one("PRAGMA foreign_keys")
        busy_timeout = await db.fetch_one("PRAGMA busy_timeout")
        assert journal is not None and journal[0] == "wal"
        assert foreign_keys is not None and foreign_keys[0] == 1
        assert busy_timeout is not None and busy_timeout[0] == 5000

    async def test_custom_busy_timeout(self, tmp_path: Path) -> None:
        database = Database(tmp_path / "asuna.db", busy_timeout_ms=1234)
        try:
            row = await database.fetch_one("PRAGMA busy_timeout")
            assert row is not None and row[0] == 1234
        finally:
            await database.close()

    async def test_all_work_runs_in_one_dedicated_thread(self, db: Database) -> None:
        first = await db.run(lambda conn: threading.get_ident())
        second = await db.run(lambda conn: threading.get_ident())
        assert first == second
        assert first != threading.get_ident()

    async def test_connection_bound_to_its_thread(self, db: Database) -> None:
        conn = await db.run(lambda c: c)
        # Usarla desde el hilo principal debe fallar: pertenece al hilo dedicado.
        with pytest.raises(sqlite3.ProgrammingError):
            conn.execute("SELECT 1")


class TestQueries:
    async def test_parametrized_roundtrip(self, db: Database) -> None:
        await db.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, name TEXT)")
        count = await db.execute(
            "INSERT INTO t (name) VALUES (?)", ("Robert'); DROP TABLE t;--",)
        )
        assert count == 1
        row = await db.fetch_one("SELECT name FROM t WHERE id = ?", (1,))
        assert row is not None
        assert row["name"] == "Robert'); DROP TABLE t;--"
        rows = await db.fetch_all("SELECT * FROM t")
        assert len(rows) == 1

    async def test_transaction_commits(self, db: Database) -> None:
        def work(conn: sqlite3.Connection) -> None:
            with transaction(conn):
                conn.execute("CREATE TABLE t (v INTEGER)")
                conn.execute("INSERT INTO t (v) VALUES (?)", (7,))

        await db.run(work)
        row = await db.fetch_one("SELECT v FROM t")
        assert row is not None and row["v"] == 7

    async def test_transaction_rolls_back_completely(self, db: Database) -> None:
        await db.execute("CREATE TABLE t (v INTEGER)")

        def work(conn: sqlite3.Connection) -> None:
            with transaction(conn):
                conn.execute("INSERT INTO t (v) VALUES (?)", (1,))
                conn.execute("INSERT INTO no_existe (v) VALUES (?)", (2,))

        with pytest.raises(sqlite3.OperationalError):
            await db.run(work)
        rows = await db.fetch_all("SELECT * FROM t")
        assert rows == []


class TestClose:
    async def test_close_is_idempotent_and_blocks_further_use(
        self, tmp_path: Path
    ) -> None:
        database = Database(tmp_path / "asuna.db")
        await database.fetch_one("SELECT 1")
        await database.close()
        await database.close()
        with pytest.raises(RuntimeError, match="cerrada"):
            await database.fetch_one("SELECT 1")
