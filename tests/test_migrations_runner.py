"""Pruebas del runner de migraciones numeradas."""

from __future__ import annotations

from pathlib import Path

import pytest

from asuna.storage.db import Database
from asuna.storage.migrations_runner import (
    MigrationError,
    apply_migrations,
    discover_migrations,
)


@pytest.fixture
async def db(tmp_path: Path):
    database = Database(tmp_path / "asuna.db")
    yield database
    await database.close()


def write_migration(directory: Path, name: str, sql: str) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / name).write_text(sql, encoding="utf-8")


async def table_names(db: Database) -> set[str]:
    rows = await db.fetch_all(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE ?",
        ("sqlite_%",),
    )
    return {row["name"] for row in rows}


async def registered(db: Database) -> list[str]:
    rows = await db.fetch_all("SELECT name FROM schema_migrations ORDER BY name")
    return [row["name"] for row in rows]


class TestDiscovery:
    def test_rejects_invalid_names(self, tmp_path: Path) -> None:
        write_migration(tmp_path / "m", "001_corta.sql", "SELECT 1;")
        with pytest.raises(MigrationError, match="inválido"):
            discover_migrations(tmp_path / "m")

    def test_rejects_duplicate_numbers(self, tmp_path: Path) -> None:
        write_migration(tmp_path / "m", "0001_a.sql", "SELECT 1;")
        write_migration(tmp_path / "m", "0001_b.sql", "SELECT 1;")
        with pytest.raises(MigrationError, match="duplicados"):
            discover_migrations(tmp_path / "m")

    def test_missing_directory(self, tmp_path: Path) -> None:
        with pytest.raises(MigrationError, match="No existe"):
            discover_migrations(tmp_path / "no_existe")

    def test_orders_by_number(self, tmp_path: Path) -> None:
        write_migration(tmp_path / "m", "0002_b.sql", "SELECT 1;")
        write_migration(tmp_path / "m", "0001_a.sql", "SELECT 1;")
        names = [m.name for m in discover_migrations(tmp_path / "m")]
        assert names == ["0001_a.sql", "0002_b.sql"]


class TestApply:
    async def test_fresh_database_applies_in_order(
        self, db: Database, tmp_path: Path
    ) -> None:
        migrations = tmp_path / "m"
        write_migration(
            migrations,
            "0001_uno.sql",
            "-- comentario\nCREATE TABLE uno (id INTEGER PRIMARY KEY);\n",
        )
        write_migration(
            migrations,
            "0002_dos.sql",
            "CREATE TABLE dos (id INTEGER PRIMARY KEY);\n"
            "CREATE INDEX idx_dos ON dos (id);\n",
        )
        applied = await apply_migrations(db, migrations)
        assert applied == ["0001_uno.sql", "0002_dos.sql"]
        assert {"uno", "dos"} <= await table_names(db)
        assert await registered(db) == ["0001_uno.sql", "0002_dos.sql"]

    async def test_second_run_is_idempotent(
        self, db: Database, tmp_path: Path
    ) -> None:
        migrations = tmp_path / "m"
        write_migration(
            migrations, "0001_uno.sql", "CREATE TABLE uno (id INTEGER);\n"
        )
        first = await apply_migrations(db, migrations)
        second = await apply_migrations(db, migrations)
        assert first == ["0001_uno.sql"]
        assert second == []
        assert await registered(db) == ["0001_uno.sql"]

    async def test_failed_migration_rolls_back_and_is_not_registered(
        self, db: Database, tmp_path: Path
    ) -> None:
        migrations = tmp_path / "m"
        write_migration(
            migrations, "0001_ok.sql", "CREATE TABLE estable (id INTEGER);\n"
        )
        write_migration(
            migrations,
            "0002_falla.sql",
            "CREATE TABLE se_revierte (id INTEGER);\n"
            "INSERT INTO tabla_inexistente (v) VALUES (1);\n",
        )
        with pytest.raises(MigrationError, match="0002_falla.sql"):
            await apply_migrations(db, migrations)
        tables = await table_names(db)
        assert "estable" in tables
        assert "se_revierte" not in tables
        assert await registered(db) == ["0001_ok.sql"]

    async def test_new_migration_applies_over_existing_data(
        self, db: Database, tmp_path: Path
    ) -> None:
        migrations = tmp_path / "m"
        write_migration(
            migrations, "0001_uno.sql", "CREATE TABLE uno (id INTEGER);\n"
        )
        await apply_migrations(db, migrations)
        await db.execute("INSERT INTO uno (id) VALUES (?)", (42,))
        write_migration(
            migrations, "0002_dos.sql", "CREATE TABLE dos (id INTEGER);\n"
        )
        applied = await apply_migrations(db, migrations)
        assert applied == ["0002_dos.sql"]
        row = await db.fetch_one("SELECT id FROM uno")
        assert row is not None and row["id"] == 42

    async def test_full_line_comments_may_contain_semicolons(
        self, db: Database, tmp_path: Path
    ) -> None:
        migrations = tmp_path / "m"
        write_migration(
            migrations,
            "0001_comentada.sql",
            "-- comentario con punto y coma; y otro más; fin\n"
            "CREATE TABLE uno (id INTEGER);\n"
            "-- entre sentencias; también\n"
            "CREATE TABLE dos (id INTEGER);\n",
        )
        applied = await apply_migrations(db, migrations)
        assert applied == ["0001_comentada.sql"]
        assert {"uno", "dos"} <= await table_names(db)

    async def test_empty_migration_fails(self, db: Database, tmp_path: Path) -> None:
        migrations = tmp_path / "m"
        write_migration(migrations, "0001_vacia.sql", "-- solo comentario\n")
        with pytest.raises(MigrationError, match="no contiene sentencias"):
            await apply_migrations(db, migrations)


class TestStatementParser:
    async def test_semicolons_inside_string_literals(
        self, db: Database, tmp_path: Path
    ) -> None:
        migrations = tmp_path / "m"
        write_migration(
            migrations,
            "0001_strings.sql",
            "CREATE TABLE t (v TEXT);\n"
            "INSERT INTO t (v) VALUES ('a;b;c');\n"
            "INSERT INTO t (v) VALUES ('fin de línea; -- no es comentario');\n",
        )
        await apply_migrations(db, migrations)
        rows = await db.fetch_all("SELECT v FROM t ORDER BY rowid")
        assert [row["v"] for row in rows] == [
            "a;b;c",
            "fin de línea; -- no es comentario",
        ]

    async def test_inline_comments_with_semicolons(
        self, db: Database, tmp_path: Path
    ) -> None:
        migrations = tmp_path / "m"
        write_migration(
            migrations,
            "0001_inline.sql",
            "CREATE TABLE uno (id INTEGER); -- comentario inline; con más; puntos\n"
            "CREATE TABLE dos (id INTEGER);\n",
        )
        applied = await apply_migrations(db, migrations)
        assert applied == ["0001_inline.sql"]
        assert {"uno", "dos"} <= await table_names(db)

    async def test_block_comments_with_semicolons(
        self, db: Database, tmp_path: Path
    ) -> None:
        migrations = tmp_path / "m"
        write_migration(
            migrations,
            "0001_bloque.sql",
            "/* comentario de bloque; con punto y coma;\n"
            "   que abarca varias líneas; */\n"
            "CREATE TABLE uno (id INTEGER);\n"
            "CREATE TABLE dos (\n"
            "    id INTEGER /* inline de bloque; aquí */\n"
            ");\n"
            "/* comentario final; suelto */\n",
        )
        applied = await apply_migrations(db, migrations)
        assert applied == ["0001_bloque.sql"]
        assert {"uno", "dos"} <= await table_names(db)

    async def test_trailing_code_without_semicolon_fails(
        self, db: Database, tmp_path: Path
    ) -> None:
        migrations = tmp_path / "m"
        write_migration(
            migrations,
            "0001_incompleta.sql",
            "CREATE TABLE uno (id INTEGER);\n"
            "CREATE TABLE dos (id INTEGER)\n",
        )
        with pytest.raises(MigrationError, match="incompleta"):
            await apply_migrations(db, migrations)
        # Nada quedó aplicado ni registrado.
        assert await table_names(db) == {"schema_migrations"}

    async def test_multiline_statement_accumulates(
        self, db: Database, tmp_path: Path
    ) -> None:
        migrations = tmp_path / "m"
        write_migration(
            migrations,
            "0001_multilinea.sql",
            "CREATE TABLE t (\n"
            "    id INTEGER PRIMARY KEY,\n"
            "    v TEXT NOT NULL DEFAULT 'x;y'\n"
            ");\n",
        )
        await apply_migrations(db, migrations)
        await db.execute("INSERT INTO t DEFAULT VALUES")
        row = await db.fetch_one("SELECT v FROM t")
        assert row is not None and row["v"] == "x;y"
