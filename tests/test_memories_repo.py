"""Pruebas de MemoriesRepo/exclusiones/auditoría: owner isolation, FK
compuesta de términos, dedup, transiciones con row_version, ciphertext-only."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from pydantic import ValidationError

from asuna.storage.db import Database
from asuna.storage.migrations_runner import apply_migrations
from asuna.storage.repos.memories import MemoriesRepo, MemoryRow
from asuna.storage.repos.memory_audit import MemoryAuditRepo
from asuna.storage.repos.memory_exclusions import MemoryExclusionsRepo

NOW = datetime(2026, 7, 22, 16, 0, 0, tzinfo=timezone.utc)
CIPHER = b"\x80sobre-opaco-\x81"
TRAP = "CONTENIDO-TRAMPA-REPO"


@pytest.fixture
async def db(tmp_path: Path):
    database = Database(tmp_path / "asuna.db")
    await apply_migrations(database)
    yield database
    await database.close()


def memory_row(
    memory_id: str = "m1",
    owner: str = "max",
    status: str = "active",
    class_: str = "person",
    canonical: bytes = b"canon-1",
    **overrides: object,
) -> MemoryRow:
    values: dict[str, object] = {
        "id": memory_id,
        "owner_id": owner,
        "status": status,
        "class": class_,
        "sensitivity": "personal",
        "content_ciphertext": CIPHER,
        "canonical_hmac": canonical,
        "category_general": "personas",
        "created_at": NOW,
        "updated_at": NOW,
        "idempotency_key": f"mem:{owner}:{memory_id}",
    }
    values.update(overrides)
    return MemoryRow(**values)  # type: ignore[arg-type]


class TestRowModel:
    def test_plaintext_ciphertext_rejected(self) -> None:
        with pytest.raises(ValidationError):
            memory_row(content_ciphertext=TRAP)  # type: ignore[arg-type]

    def test_repr_hides_ciphertext(self) -> None:
        row = memory_row()
        assert "sobre-opaco" not in repr(row) + str(row)


class TestInsertAndOwnerIsolation:
    async def test_insert_and_get_scoped_by_owner(self, db: Database) -> None:
        repo = MemoriesRepo(db)
        await repo.insert_proposal(
            memory_row("m1", owner="max"), (b"t-leo",)
        )
        assert await repo.get("max", "m1") is not None
        # Otro owner no ve el recuerdo de max.
        assert await repo.get("otro", "m1") is None

    async def test_two_owners_isolated_in_search(self, db: Database) -> None:
        repo = MemoriesRepo(db)
        await repo.insert_proposal(
            memory_row("m1", owner="max", status="active"), (b"t-x",)
        )
        await repo.insert_proposal(
            memory_row("m2", owner="ana", status="active",
                       idempotency_key="mem:ana:m2"), (b"t-x",)
        )
        max_hits = await repo.find_active_by_terms("max", (b"t-x",))
        assert [r.id for r in max_hits] == ["m1"]
        ana_hits = await repo.find_active_by_terms("ana", (b"t-x",))
        assert [r.id for r in ana_hits] == ["m2"]

    async def test_cross_owner_term_insert_fails(self, db: Database) -> None:
        # La FK compuesta (memory_id, owner_id) impide un término con owner
        # distinto al de su recuerdo.
        repo = MemoriesRepo(db)
        await repo.insert_proposal(memory_row("m1", owner="max"), ())

        def bad_insert(conn: sqlite3.Connection) -> None:
            conn.execute(
                "INSERT INTO memory_terms (id, owner_id, memory_id, term_hmac)"
                " VALUES (?, ?, ?, ?)",
                ("t-bad", "otro", "m1", b"t"),  # owner cruzado
            )

        with pytest.raises(sqlite3.IntegrityError):
            await db.run(bad_insert)

    async def test_no_plaintext_in_tables(self, db: Database) -> None:
        repo = MemoriesRepo(db)
        await repo.insert_proposal(memory_row("m1"), (b"t",))
        for table in ("memories", "memory_terms"):
            rows = await db.fetch_all(f"SELECT * FROM {table}")
            for row in rows:
                for key in row.keys():
                    assert TRAP not in str(row[key])


class TestDedupAndTransitions:
    async def test_dedup_unique_within_owner_class(self, db: Database) -> None:
        repo = MemoriesRepo(db)
        await repo.insert_proposal(
            memory_row("m1", status="active", canonical=b"dup"), ()
        )
        assert await repo.dedup_exists("max", "person", b"dup") is True
        # Segundo activo con el mismo canonical en la misma clase → viola el
        # índice único parcial.
        with pytest.raises(sqlite3.IntegrityError):
            await repo.insert_proposal(
                memory_row("m2", status="active", canonical=b"dup",
                           idempotency_key="mem:max:m2"),
                (),
            )

    async def test_transition_row_version_precondition(self, db: Database) -> None:
        repo = MemoriesRepo(db)
        await repo.insert_proposal(
            memory_row("m1", status="proposed",
                       confirmation_stage="awaiting_confirmation",
                       session_id="s1",
                       expires_at=NOW + timedelta(minutes=10)),
            (),
        )
        ok = await repo.transition(
            "max", "m1", expected_version=0,
            updates={"status": "active", "session_id": None,
                     "confirmed_at": NOW, "updated_at": NOW},
        )
        assert ok is True
        stored = await repo.get("max", "m1")
        assert stored.status == "active" and stored.row_version == 1
        # La misma versión ya no aplica (carrera perdida).
        again = await repo.transition(
            "max", "m1", expected_version=0,
            updates={"status": "active", "updated_at": NOW},
        )
        assert again is False


class TestExclusionsAndAudit:
    async def test_exclusion_idempotent_and_scoped(self, db: Database) -> None:
        repo = MemoryExclusionsRepo(db)
        await repo.add("max", "cotidiano", b"h1", NOW, NOW + timedelta(days=90))
        await repo.add("max", "cotidiano", b"h1", NOW, NOW + timedelta(days=90))
        assert await repo.is_excluded("max", b"h1", NOW) is True
        assert await repo.is_excluded("otro", b"h1", NOW) is False
        # Expirada ya no excluye.
        assert await repo.is_excluded("max", b"h1", NOW + timedelta(days=91)) is False
        metas = await repo.list_meta("max")
        assert len(metas) == 1

    async def test_audit_has_no_content(self, db: Database) -> None:
        repo = MemoryAuditRepo(db)
        await repo.add("max", "finanzas", NOW, "forgotten")
        entries = await repo.list_entries("max")
        assert len(entries) == 1
        assert entries[0].operation == "forgotten"
        # El modelo no tiene ningún campo de contenido.
        assert not hasattr(entries[0], "content")
