"""Pruebas del esquema inicial (migración 0001) aplicado con el runner real."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from asuna.storage.db import Database
from asuna.storage.migrations_runner import apply_migrations
from migraciones_esperadas import MIGRACIONES_PUBLICADAS, TABLAS_ESPERADAS


@pytest.fixture
async def db(tmp_path: Path):
    database = Database(tmp_path / "asuna.db")
    applied = await apply_migrations(database)
    assert applied == MIGRACIONES_PUBLICADAS
    yield database
    await database.close()


class TestSchema:
    async def test_fresh_database_has_exactly_the_expected_tables(
        self, db: Database
    ) -> None:
        rows = await db.fetch_all(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
            " AND name NOT LIKE ?",
            ("sqlite_%",),
        )
        assert {row["name"] for row in rows} == TABLAS_ESPERADAS

    async def test_second_run_is_idempotent(self, db: Database) -> None:
        assert await apply_migrations(db) == []
        rows = await db.fetch_all("SELECT name FROM schema_migrations ORDER BY name")
        assert [row["name"] for row in rows] == MIGRACIONES_PUBLICADAS

    async def test_oauth_tokens_only_has_ciphertext_ready_columns(
        self, db: Database
    ) -> None:
        rows = await db.fetch_all("PRAGMA table_info(oauth_tokens)")
        columns = {row["name"]: row["type"] for row in rows}
        # Ninguna columna para tokens en claro (access_token, refresh_token...).
        assert columns == {
            "provider": "TEXT",
            "ciphertext": "BLOB",
            "scopes": "TEXT",
            "updated_at": "TEXT",
        }

    async def test_memory_records_constraints(self, db: Database) -> None:
        # working sin expires_at viola el CHECK (solo durable puede ser NULL).
        with pytest.raises(sqlite3.IntegrityError):
            await db.execute(
                "INSERT INTO memory_records"
                " (id, level, category, content, source, created_at, expires_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("m1", "working", "charla", "x", "conversation", "2026-07-19", None),
            )
        with pytest.raises(sqlite3.IntegrityError):
            await db.execute(
                "INSERT INTO memory_records"
                " (id, level, category, content, source, created_at, expires_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("m2", "nivel_falso", "charla", "x", "conversation", "t", "t"),
            )
        # durable sin expires_at es válido.
        count = await db.execute(
            "INSERT INTO memory_records"
            " (id, level, category, content, source, created_at, expires_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("m3", "durable", "hechos", "x", "conversation", "t", None),
        )
        assert count == 1

    async def test_pending_actions_idempotency_key_is_unique(
        self, db: Database
    ) -> None:
        insert = (
            "INSERT INTO pending_actions"
            " (id, tool_name, params, preview, risk, idempotency_key,"
            "  created_at, expires_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
        )
        await db.execute(
            insert, ("p1", "t", "{}", "vista", "medium", "clave-1", "t", "t")
        )
        with pytest.raises(sqlite3.IntegrityError):
            await db.execute(
                insert, ("p2", "t", "{}", "vista", "medium", "clave-1", "t", "t")
            )

    async def test_invalid_enums_are_rejected(self, db: Database) -> None:
        with pytest.raises(sqlite3.IntegrityError):
            await db.execute(
                "INSERT INTO tool_cache"
                " (cache_key, payload, fetched_at, expires_at, source)"
                " VALUES (?, ?, ?, ?, ?)",
                ("k", "{}", "t", "t", "fuente_falsa"),
            )
        with pytest.raises(sqlite3.IntegrityError):
            await db.execute(
                "INSERT INTO usage_costs (occurred_at, day, provider, cost_mxn)"
                " VALUES (?, ?, ?, ?)",
                ("t", "2026-07-19", "fake", -1.0),
            )
