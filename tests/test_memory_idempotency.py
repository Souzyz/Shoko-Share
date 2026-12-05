"""Pruebas de la idempotencia atómica de memoria (migración 0002)."""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from asuna.memory.store import InvalidMemoryContentError, WorkingMemoryService
from asuna.storage.db import Database
from asuna.storage.migrations_runner import (
    PACKAGED_MIGRATIONS_DIR,
    MigrationError,
    apply_migrations,
)
from asuna.storage.repos.memory_records import MemoryRecordRow, MemoryRecordsRepo

NOW = datetime(2026, 7, 19, 12, 0, 0, tzinfo=timezone.utc)


def record(record_id: str, origin_ref: str | None) -> MemoryRecordRow:
    return MemoryRecordRow(
        id=record_id,
        level="working",
        category="nota",
        content=f"contenido {record_id}",
        source="conversation",
        created_at=NOW,
        expires_at=NOW + timedelta(hours=1),
        origin_ref=origin_ref,
    )


class TestUniqueIndex:
    async def test_duplicate_origin_ref_is_rejected(self, tmp_path: Path) -> None:
        db = Database(tmp_path / "asuna.db")
        try:
            await apply_migrations(db)
            repo = MemoryRecordsRepo(db)
            await repo.insert(record("a", "working:k1"))
            with pytest.raises(sqlite3.IntegrityError):
                await repo.insert(record("b", "working:k1"))
        finally:
            await db.close()

    async def test_null_origin_ref_is_not_constrained(
        self, tmp_path: Path
    ) -> None:
        db = Database(tmp_path / "asuna.db")
        try:
            await apply_migrations(db)
            repo = MemoryRecordsRepo(db)
            await repo.insert(record("a", None))
            await repo.insert(record("b", None))
            assert len(await repo.list()) == 2
        finally:
            await db.close()


class TestAtomicGetOrCreate:
    async def test_concurrent_remember_with_two_service_instances(
        self, tmp_path: Path
    ) -> None:
        db_file = tmp_path / "asuna.db"
        db_a = Database(db_file)
        await apply_migrations(db_a)
        db_b = Database(db_file)  # segunda conexión real al mismo archivo
        try:
            service_a = WorkingMemoryService(
                MemoryRecordsRepo(db_a), ttl_hours=36
            )
            service_b = WorkingMemoryService(
                MemoryRecordsRepo(db_b), ttl_hours=36
            )
            results = await asyncio.gather(
                *(
                    service.remember(
                        "misma nota", idempotency_key="clave-x", now=NOW
                    )
                    for service in (service_a, service_b)
                    for _ in range(3)
                )
            )
            ids = {result.id for result in results}
            assert len(ids) == 1  # mismo registro para todos
            rows = await db_a.fetch_all(
                "SELECT COUNT(*) AS n FROM memory_records"
            )
            assert rows[0]["n"] == 1  # una sola fila
        finally:
            await db_a.close()
            await db_b.close()

    async def test_empty_idempotency_key_rejected(self, tmp_path: Path) -> None:
        db = Database(tmp_path / "asuna.db")
        try:
            await apply_migrations(db)
            service = WorkingMemoryService(MemoryRecordsRepo(db), ttl_hours=36)
            for empty in ("", "   "):
                with pytest.raises(
                    InvalidMemoryContentError, match="idempotency_key"
                ):
                    await service.remember("nota", idempotency_key=empty, now=NOW)
        finally:
            await db.close()

    async def test_get_or_create_requires_origin_ref(
        self, tmp_path: Path
    ) -> None:
        db = Database(tmp_path / "asuna.db")
        try:
            await apply_migrations(db)
            repo = MemoryRecordsRepo(db)
            with pytest.raises(ValueError, match="origin_ref"):
                await repo.insert_or_get_by_origin_ref(record("a", None))
        finally:
            await db.close()


class TestMigration0002:
    def _copy_packaged(self, target: Path, names: list[str]) -> None:
        target.mkdir(parents=True, exist_ok=True)
        for name in names:
            (target / name).write_text(
                (PACKAGED_MIGRATIONS_DIR / name).read_text(encoding="utf-8"),
                encoding="utf-8",
            )

    async def test_upgrade_over_existing_data_and_safe_rollback(
        self, tmp_path: Path
    ) -> None:
        only_first = tmp_path / "solo_0001"
        both = tmp_path / "ambas"
        self._copy_packaged(only_first, ["0001_init.sql"])
        self._copy_packaged(
            both, ["0001_init.sql", "0002_memory_origin_ref_unique.sql"]
        )

        db = Database(tmp_path / "asuna.db")
        try:
            assert await apply_migrations(db, only_first) == ["0001_init.sql"]
            repo = MemoryRecordsRepo(db)
            # Datos legados con origin_ref duplicado: la 0002 debe fallar y
            # revertirse por completo sin registrarse.
            await repo.insert(record("a", "working:dup"))
            await repo.insert(record("b", "working:dup"))
            with pytest.raises(MigrationError, match="0002"):
                await apply_migrations(db, both)
            indexes = await db.fetch_all(
                "SELECT name FROM sqlite_master WHERE type = 'index'"
                " AND name = ?",
                ("idx_memory_records_origin_ref_unique",),
            )
            assert indexes == []
            registered = await db.fetch_all(
                "SELECT name FROM schema_migrations ORDER BY name"
            )
            assert [r["name"] for r in registered] == ["0001_init.sql"]
            assert len(await repo.list()) == 2  # datos intactos

            # Resuelto el duplicado, la migración aplica sin pérdida.
            await repo.delete("b")
            assert await apply_migrations(db, both) == [
                "0002_memory_origin_ref_unique.sql"
            ]
            assert len(await repo.list()) == 1
        finally:
            await db.close()
