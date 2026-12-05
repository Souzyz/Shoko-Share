"""C1 — Esquema y repositorios versionados (checkpoint Desktop).

Migraciones 0010 (`session_state.created_at`) y 0011
(`pending_actions.row_version`), backfills, incremento de versión y las
operaciones atómicas por id+versión que blindan las referencias contra el
patrón ABA: confirmar/rechazar propuesta, seleccionar candidato, olvidar y
leer/revelar por versión. Todo a nivel de repositorio, sin proveedor ni red.
"""

from __future__ import annotations

import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from asuna.storage.db import Database
from asuna.storage.migrations_runner import (
    PACKAGED_MIGRATIONS_DIR,
    apply_migrations,
)
from asuna.storage.repos.memories import MemoriesRepo, MemoryRow
from asuna.storage.repos.memory_selections import (
    MemorySelectionsRepo,
    SelectionCandidate,
)
from asuna.storage.repos.pending_actions import (
    PendingActionRow,
    PendingActionsRepo,
)
from asuna.storage.repos.proposal_reservations import ProposalReservationsRepo
from asuna.storage.repos.reminders import ReminderEventRow, ReminderRow, RemindersRepo
from asuna.storage.repos.session_state import SessionStateRepo, SessionStateRow
from asuna.storage.timefmt import to_utc_iso

NOW = datetime(2026, 7, 22, 16, 0, 0, tzinfo=timezone.utc)
LATER = NOW + timedelta(hours=1)
CIPHER = b"\x80sobre-opaco-\x81"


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
    canonical: bytes = b"canon-1",
    **overrides: object,
) -> MemoryRow:
    values: dict[str, object] = {
        "id": memory_id,
        "owner_id": owner,
        "status": status,
        "class": "person",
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


def pending_row(action_id: str = "p1", session: str = "s1") -> PendingActionRow:
    return PendingActionRow(
        id=action_id,
        tool_name="reminder.create",
        params="token-fernet-opaco",
        preview="Propuesta pendiente.",
        risk="low",
        idempotency_key=f"reminder:{session}:{action_id}",
        created_at=NOW,
        expires_at=LATER,
    )


def reminder_row(reminder_id: str = "r1") -> ReminderRow:
    return ReminderRow(
        id=reminder_id,
        content_ciphertext=CIPHER,
        timezone="America/Mexico_City",
        local_time="2026-07-22 18:00",
        recurrence_kind="once",
        next_fire_utc=LATER,
        status="scheduled",
        idempotency_key=f"reminder:confirm:{reminder_id}",
        created_at=NOW,
        updated_at=NOW,
    )


# ---------------------------------------------------------------------------
# Migraciones y backfills
# ---------------------------------------------------------------------------


class TestMigrations:
    async def test_new_columns_present(self, db: Database) -> None:
        cols_session = {
            r["name"] for r in await db.fetch_all("PRAGMA table_info(session_state)")
        }
        assert "created_at" in cols_session
        cols_pending = {
            r["name"] for r in await db.fetch_all("PRAGMA table_info(pending_actions)")
        }
        assert "row_version" in cols_pending

    async def test_pending_row_version_defaults_to_zero(self, db: Database) -> None:
        await PendingActionsRepo(db).insert(pending_row())
        row = await db.fetch_one(
            "SELECT row_version FROM pending_actions WHERE id = ?", ("p1",)
        )
        assert row is not None and row["row_version"] == 0

    async def test_backfill_created_at_from_updated_at(
        self, tmp_path: Path
    ) -> None:
        # Aplica 0001–0009, inserta una sesión SIN created_at (columna aún
        # inexistente), luego aplica 0010 y verifica el backfill.
        mdir = tmp_path / "m"
        mdir.mkdir()
        for path in sorted(PACKAGED_MIGRATIONS_DIR.iterdir()):
            number = path.name[:4]
            if number.isdigit() and int(number) <= 9:
                shutil.copy(path, mdir / path.name)
        database = Database(tmp_path / "asuna.db")
        try:
            await apply_migrations(database, mdir)
            await database.execute(
                "INSERT INTO session_state"
                " (session_id, summary, recent_turns, language, updated_at)"
                " VALUES (?, '', '[]', 'es', ?)",
                ("vieja", to_utc_iso(NOW)),
            )
            # Ahora añade 0010 y 0011 y re-aplica.
            for name in (
                "0010_session_created_at.sql",
                "0011_pending_actions_row_version.sql",
            ):
                shutil.copy(PACKAGED_MIGRATIONS_DIR / name, mdir / name)
            applied = await apply_migrations(database, mdir)
            assert applied == [
                "0010_session_created_at.sql",
                "0011_pending_actions_row_version.sql",
            ]
            row = await database.fetch_one(
                "SELECT created_at, updated_at FROM session_state"
                " WHERE session_id = ?",
                ("vieja",),
            )
            assert row is not None
            assert row["created_at"] == row["updated_at"] == to_utc_iso(NOW)
        finally:
            await database.close()


# ---------------------------------------------------------------------------
# Sesiones: creación, listado, created_at estable
# ---------------------------------------------------------------------------


class TestSessionRepo:
    async def test_create_empty_is_listable_and_idempotent(
        self, db: Database
    ) -> None:
        repo = SessionStateRepo(db)
        assert await repo.create_empty("desktop-1", NOW) is True
        assert await repo.create_empty("desktop-1", LATER) is False  # ya existe
        sessions = await repo.list_sessions()
        assert [s.session_id for s in sessions] == ["desktop-1"]
        assert sessions[0].turn_count == 0
        assert sessions[0].created_at == NOW

    async def test_created_at_is_stable_across_updates(self, db: Database) -> None:
        repo = SessionStateRepo(db)
        await repo.create_empty("desktop-1", NOW)
        await repo.append_turns(
            "desktop-1",
            [{"role": "user", "content": "hola", "at": to_utc_iso(LATER)}],
            max_recent=20,
            updated_at=LATER,
        )
        stored = await repo.get("desktop-1")
        assert stored is not None
        assert stored.created_at == NOW  # nunca se reescribe
        assert stored.updated_at == LATER

    async def test_list_orders_recent_first_with_turn_counts(
        self, db: Database
    ) -> None:
        repo = SessionStateRepo(db)
        await repo.create_empty("vieja", NOW)
        await repo.append_turns(
            "nueva",
            [
                {"role": "user", "content": "a", "at": to_utc_iso(LATER)},
                {"role": "assistant", "content": "b", "at": to_utc_iso(LATER)},
            ],
            max_recent=20,
            updated_at=LATER,
        )
        sessions = await repo.list_sessions()
        assert [s.session_id for s in sessions] == ["nueva", "vieja"]
        assert sessions[0].turn_count == 2


# ---------------------------------------------------------------------------
# pending_actions: versión y refs de recordatorio
# ---------------------------------------------------------------------------


class TestPendingActionVersion:
    async def test_update_params_bumps_version(self, db: Database) -> None:
        repo = PendingActionsRepo(db)
        await repo.insert(pending_row())
        assert await repo.update_params("p1", "nuevo-token", NOW) is True
        row = await repo.get("p1")
        assert row is not None and row.row_version == 1

    async def test_reject_by_stale_version_is_noop(self, db: Database) -> None:
        repo = PendingActionsRepo(db)
        await repo.insert(pending_row())
        await repo.update_params("p1", "nuevo-token", NOW)  # ahora v=1
        # Ref vieja (v=0) no cancela.
        assert (
            await repo.transition("p1", "pending", "cancelled", NOW, expected_version=0)
            is False
        )
        assert (await repo.get("p1")).status == "pending"
        # Ref fresca (v=1) sí cancela.
        assert (
            await repo.transition("p1", "pending", "cancelled", NOW, expected_version=1)
            is True
        )
        assert (await repo.get("p1")).status == "cancelled"

    async def test_confirm_insert_by_stale_version_rejected(
        self, db: Database
    ) -> None:
        pending = PendingActionsRepo(db)
        reminders = RemindersRepo(db)
        await pending.insert(pending_row())
        await pending.update_params("p1", "nuevo-token", NOW)  # v=1
        event = ReminderEventRow(
            reminder_id="r1", event_kind="confirmed",
            occurrence_utc=LATER, occurred_at=NOW,
        )
        # Ref vieja (v=0): no confirma.
        assert (
            await reminders.confirm_insert(
                reminder_row(), event, "p1", NOW, expected_version=0
            )
            is False
        )
        assert await reminders.get("r1") is None
        # Ref fresca (v=1): confirma.
        assert (
            await reminders.confirm_insert(
                reminder_row(), event, "p1", NOW, expected_version=1
            )
            is True
        )
        assert await reminders.get("r1") is not None


# ---------------------------------------------------------------------------
# Olvido por id+versión
# ---------------------------------------------------------------------------


class TestForgetVersioned:
    async def test_forget_stale_version_leaves_row(self, db: Database) -> None:
        repo = MemoriesRepo(db)
        await repo.insert_proposal(memory_row("m1", status="active"), (b"t",))
        # La versión real es 0; una ref v=5 (obsoleta) no borra.
        assert (
            await repo.forget_one("max", "m1", "personas", NOW, expected_version=5)
            is False
        )
        assert await repo.get("max", "m1") is not None
        # La versión correcta sí borra.
        assert (
            await repo.forget_one("max", "m1", "personas", NOW, expected_version=0)
            is True
        )
        assert await repo.get("max", "m1") is None

    async def test_double_forget_is_idempotent(self, db: Database) -> None:
        repo = MemoriesRepo(db)
        await repo.insert_proposal(memory_row("m1", status="active"), (b"t",))
        assert (
            await repo.forget_one("max", "m1", "personas", NOW, expected_version=0)
            is True
        )
        # Segundo intento con la misma ref: ya no existe → False, sin excepción.
        assert (
            await repo.forget_one("max", "m1", "personas", NOW, expected_version=0)
            is False
        )


# ---------------------------------------------------------------------------
# Selección atómica de candidato
# ---------------------------------------------------------------------------


class TestSelectCandidate:
    async def _seed_selection(
        self, db: Database, candidates: tuple[SelectionCandidate, ...]
    ) -> MemorySelectionsRepo:
        repo = MemorySelectionsRepo(db)
        ok = await repo.create_with_reservation(
            ProposalReservationsRepo(db),
            selection_id="sel1",
            owner_id="max",
            session_id="s1",
            operation="forget",
            stage="awaiting_choice",
            candidates=candidates,
            chosen_id=None,
            chosen_version=None,
            now=NOW,
            expires_at=LATER,
        )
        assert ok
        return repo

    async def test_ok_advances_and_bumps_version(self, db: Database) -> None:
        mem = MemoriesRepo(db)
        await mem.insert_proposal(memory_row("m1", status="active"), (b"t",))
        repo = await self._seed_selection(
            db, (SelectionCandidate(id="m1", version=0),)
        )
        result = await repo.select_candidate(
            "max", "s1", "sel1", 0, "m1", 0, "awaiting_confirm", NOW
        )
        assert result == "ok"
        sel = await repo.get_active("max", "s1", NOW)
        assert sel is not None
        assert sel.stage == "awaiting_confirm"
        assert sel.chosen_id == "m1" and sel.chosen_version == 0
        assert sel.row_version == 1

    async def test_stale_selection_version(self, db: Database) -> None:
        mem = MemoriesRepo(db)
        await mem.insert_proposal(memory_row("m1", status="active"), (b"t",))
        repo = await self._seed_selection(
            db, (SelectionCandidate(id="m1", version=0),)
        )
        result = await repo.select_candidate(
            "max", "s1", "sel1", 9, "m1", 0, "awaiting_confirm", NOW
        )
        assert result == "selection_changed"

    async def test_candidate_changed(self, db: Database) -> None:
        mem = MemoriesRepo(db)
        await mem.insert_proposal(memory_row("m1", status="active"), (b"t",))
        repo = await self._seed_selection(
            db, (SelectionCandidate(id="m1", version=0),)
        )
        # El candidato cambió de versión (p. ej. lo corrigieron).
        result = await repo.select_candidate(
            "max", "s1", "sel1", 0, "m1", 7, "awaiting_confirm", NOW
        )
        assert result == "candidate_changed"

    async def test_candidate_gone(self, db: Database) -> None:
        repo = await self._seed_selection(
            db, (SelectionCandidate(id="m1", version=0),)
        )
        result = await repo.select_candidate(
            "max", "s1", "sel1", 0, "m1", 0, "awaiting_confirm", NOW
        )
        assert result == "candidate_gone"

    async def test_selection_gone(self, db: Database) -> None:
        mem = MemoriesRepo(db)
        await mem.insert_proposal(memory_row("m1", status="active"), (b"t",))
        repo = MemorySelectionsRepo(db)
        result = await repo.select_candidate(
            "max", "s1", "sel1", 0, "m1", 0, "awaiting_confirm", NOW
        )
        assert result == "selection_gone"


# ---------------------------------------------------------------------------
# Lectura versionada (revelado seguro)
# ---------------------------------------------------------------------------


class TestVersionedRead:
    async def test_matching_version_returns_row(self, db: Database) -> None:
        repo = MemoriesRepo(db)
        await repo.insert_proposal(memory_row("m1", status="active"), (b"t",))
        row = await repo.get_active_if_version("max", "m1", 0)
        assert row is not None and row.id == "m1"

    async def test_stale_version_returns_none(self, db: Database) -> None:
        repo = MemoriesRepo(db)
        await repo.insert_proposal(memory_row("m1", status="active"), (b"t",))
        assert await repo.get_active_if_version("max", "m1", 3) is None

    async def test_proposed_or_missing_returns_none(self, db: Database) -> None:
        repo = MemoriesRepo(db)
        await repo.insert_proposal(memory_row("m1", status="proposed"), (b"t",))
        assert await repo.get_active_if_version("max", "m1", 0) is None
        assert await repo.get_active_if_version("max", "inexistente", 0) is None
