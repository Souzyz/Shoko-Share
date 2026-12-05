"""Pruebas de la coordinación global de propuestas: una por sesión entre
dominios, carrera memoria-vs-recordatorio, reconocimiento legacy, rate-limit
persistente y regresión del candado del Bloque 3B."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from asuna.core.reminders.service import (
    PendingProposalExistsError,
    ReminderService,
)
from asuna.security.crypto import FieldCrypto
from asuna.security.secrets import generate_master_key
from asuna.storage.db import Database, transaction
from asuna.storage.migrations_runner import apply_migrations
from asuna.storage.repos.pending_actions import (
    PendingActionRow,
    PendingActionsRepo,
    insert_pending_on_conn,
)
from asuna.storage.repos.proposal_reservations import ProposalReservationsRepo
from asuna.storage.repos.proposal_shown_events import (
    ProposalShownEventsRepo,
    count_shown_last_hour,
    insert_shown_event,
)
from asuna.storage.repos.reminders import RemindersRepo

NOW = datetime(2026, 7, 22, 16, 0, 0, tzinfo=timezone.utc)
KEY = generate_master_key().encode("ascii")


class Clock:
    def __init__(self, moment: datetime) -> None:
        self.moment = moment

    def __call__(self) -> datetime:
        return self.moment

    def advance(self, **kwargs: int) -> None:
        self.moment = self.moment + timedelta(**kwargs)


async def make_db(tmp_path: Path, name: str = "asuna.db") -> Database:
    db = Database(tmp_path / name)
    await apply_migrations(db)
    return db


def reminder_service(db: Database, clock: Clock) -> ReminderService:
    return ReminderService(
        RemindersRepo(db),
        PendingActionsRepo(db),
        FieldCrypto(KEY),
        timezone_name="America/Mexico_City",
        ttl_minutes=10,
        owner_id="max",
        reservations=ProposalReservationsRepo(db),
        clock=clock,
    )


async def fake_memory_reserve(
    reservations: ProposalReservationsRepo,
    memory_id: str,
    session: str,
    now: datetime,
) -> bool:
    """Simula la reserva de una propuesta de memoria (el insert real llega en
    el commit 3; aquí solo probamos la coordinación)."""

    def insert(conn):  # noqa: ANN001
        conn.execute(
            "INSERT INTO memories (id, owner_id, status, class, sensitivity,"
            " content_ciphertext, canonical_hmac, category_general,"
            " created_at, updated_at, session_id, idempotency_key,"
            " confirmation_stage) VALUES"
            " (?, 'max', 'proposed', 'preference', 'everyday', ?, ?,"
            " 'cotidiano', ?, ?, ?, ?, 'awaiting_confirmation')",
            (
                memory_id,
                b"c",
                b"h",
                now.isoformat(),
                now.isoformat(),
                session,
                f"mem:max:{memory_id}",
            ),
        )

    return await reservations.reserve(
        "max", session, "memory", memory_id, now, now + timedelta(minutes=10),
        insert_fn=insert,
    )


class TestGlobalSingleProposal:
    async def test_reminder_then_memory_same_session_blocked(
        self, tmp_path: Path
    ) -> None:
        db = await make_db(tmp_path)
        try:
            svc = reminder_service(db, Clock(NOW))
            await svc.propose("s1", "pagar la luz mañana a las 9 am")
            reservations = ProposalReservationsRepo(db)
            # Memoria no puede proponer en la misma sesión.
            assert await fake_memory_reserve(reservations, "m1", "s1", NOW) is False
            # Otra sesión sí.
            assert await fake_memory_reserve(reservations, "m2", "s2", NOW) is True
        finally:
            await db.close()

    async def test_memory_then_reminder_same_session_blocked(
        self, tmp_path: Path
    ) -> None:
        db = await make_db(tmp_path)
        try:
            reservations = ProposalReservationsRepo(db)
            assert await fake_memory_reserve(reservations, "m1", "s1", NOW) is True
            svc = reminder_service(db, Clock(NOW))
            with pytest.raises(PendingProposalExistsError):
                await svc.propose("s1", "pagar la luz mañana a las 9 am")
        finally:
            await db.close()

    async def test_release_on_confirm_frees_slot(self, tmp_path: Path) -> None:
        db = await make_db(tmp_path)
        try:
            clock = Clock(NOW)
            svc = reminder_service(db, clock)
            await svc.propose("s1", "pagar la luz mañana a las 9 am")
            await svc.confirm("s1")
            # Tras confirmar, la sesión queda libre para memoria.
            reservations = ProposalReservationsRepo(db)
            assert await fake_memory_reserve(reservations, "m1", "s1", NOW) is True
        finally:
            await db.close()

    async def test_release_on_reject_frees_slot(self, tmp_path: Path) -> None:
        db = await make_db(tmp_path)
        try:
            svc = reminder_service(db, Clock(NOW))
            await svc.propose("s1", "algo mañana a las 9 am")
            await svc.reject("s1")
            reservations = ProposalReservationsRepo(db)
            assert await fake_memory_reserve(reservations, "m1", "s1", NOW) is True
        finally:
            await db.close()


class TestRaceTwoProcesses:
    async def test_reminder_vs_memory_only_one_wins(
        self, tmp_path: Path
    ) -> None:
        path = tmp_path / "asuna.db"
        setup = Database(path)
        await apply_migrations(setup)
        await setup.close()
        db_a = Database(path)
        db_b = Database(path)
        try:
            clock = Clock(NOW)
            svc = reminder_service(db_a, clock)
            reservations_b = ProposalReservationsRepo(db_b)

            async def propose_reminder():
                try:
                    await svc.propose("s1", "pagar la luz mañana a las 9 am")
                    return "reminder"
                except PendingProposalExistsError:
                    return None

            async def propose_memory():
                ok = await fake_memory_reserve(reservations_b, "m1", "s1", NOW)
                return "memory" if ok else None

            results = await asyncio.gather(propose_reminder(), propose_memory())
            winners = [r for r in results if r is not None]
            assert len(winners) == 1  # BEGIN IMMEDIATE serializa
        finally:
            await db_a.close()
            await db_b.close()


class TestLegacyRecognition:
    async def test_legacy_pending_blocks_new_proposal(
        self, tmp_path: Path
    ) -> None:
        db = await make_db(tmp_path)
        try:
            # Propuesta legacy: pending_action sin reserva (base anterior).
            def seed(conn):  # noqa: ANN001
                with transaction(conn):
                    insert_pending_on_conn(
                        conn,
                        PendingActionRow(
                            id="legacy1",
                            tool_name="reminder.create",
                            params="x",
                            preview="generico",
                            idempotency_key="reminder:s1:legacy1",
                            created_at=NOW,
                            expires_at=NOW + timedelta(minutes=10),
                        ),
                    )

            await db.run(seed)
            reservations = ProposalReservationsRepo(db)
            # Memoria no puede proponer: reconoce la legacy (estado seguro).
            assert await fake_memory_reserve(reservations, "m1", "s1", NOW) is False
        finally:
            await db.close()

    async def test_multiple_legacy_inconsistent_stays_blocked(
        self, tmp_path: Path
    ) -> None:
        db = await make_db(tmp_path)
        try:
            def seed(conn):  # noqa: ANN001
                with transaction(conn):
                    for i in (1, 2):
                        insert_pending_on_conn(
                            conn,
                            PendingActionRow(
                                id=f"legacy{i}",
                                tool_name="reminder.create",
                                params="x",
                                preview="generico",
                                idempotency_key=f"reminder:s1:legacy{i}",
                                created_at=NOW,
                                expires_at=NOW + timedelta(minutes=10),
                            ),
                        )

            await db.run(seed)
            reservations = ProposalReservationsRepo(db)
            # Más de una legacy inconsistente: nunca se elige en silencio.
            assert await fake_memory_reserve(reservations, "m1", "s1", NOW) is False
        finally:
            await db.close()


class TestRateLimitPersists:
    async def test_two_per_hour_survives_outcomes(self, tmp_path: Path) -> None:
        db = await make_db(tmp_path)
        try:
            def show(conn):  # noqa: ANN001
                with transaction(conn):
                    insert_shown_event(conn, "max", "s1", NOW)

            await db.run(show)
            await db.run(show)
            count = await ProposalShownEventsRepo(db).count_last_hour("max", NOW)
            assert count == 2
            # Confirmar/rechazar/cancelar/borrar NO borra los eventos.
            await db.execute("DELETE FROM proposal_reservations")
            after = await ProposalShownEventsRepo(db).count_last_hour("max", NOW)
            assert after == 2

        finally:
            await db.close()

    async def test_events_expire_after_an_hour(self, tmp_path: Path) -> None:
        db = await make_db(tmp_path)
        try:
            def show(conn):  # noqa: ANN001
                with transaction(conn):
                    insert_shown_event(conn, "max", "s1", NOW)

            await db.run(show)
            later = NOW + timedelta(hours=1, minutes=1)
            assert await ProposalShownEventsRepo(db).count_last_hour("max", later) == 0
        finally:
            await db.close()
