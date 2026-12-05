"""C5.0 — Referencias versionadas de recordatorios (defensa ABA).

Cada mutación real de una fila incrementa `row_version` exactamente una vez, y
una operación de tarjeta Desktop exige id + row_version atómicamente. El caso
clave: delivered(v1) → snoozed → scheduled → delivered(vN); una tarjeta de v1
no puede completar, cancelar ni posponer vN aunque el estado vuelva a
`delivered`. Sin red (adapter falso), reloj inyectado.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from asuna.core.reminders.service import ReminderService
from asuna.interfaces.notifications.fake import FakeNotificationAdapter
from asuna.scheduler.service import SchedulerService
from asuna.security.crypto import FieldCrypto
from asuna.security.secrets import generate_master_key
from asuna.storage.db import Database
from asuna.storage.migrations_runner import apply_migrations
from asuna.storage.repos.job_runs import JobRunsRepo
from asuna.storage.repos.pending_actions import PendingActionsRepo
from asuna.storage.repos.proposal_reservations import ProposalReservationsRepo
from asuna.storage.repos.reminders import (
    ReminderEventRow,
    ReminderRow,
    RemindersRepo,
)

KEY = generate_master_key().encode("ascii")
T0 = datetime(2026, 7, 23, 14, 0, 0, tzinfo=timezone.utc)
TZ = "America/Mexico_City"


class Clock:
    def __init__(self, m: datetime) -> None:
        self.m = m

    def __call__(self) -> datetime:
        return self.m

    def advance(self, **k: int) -> None:
        self.m = self.m + timedelta(**k)


class Harness:
    def __init__(self, db: Database, clock: Clock) -> None:
        self.db = db
        self.clock = clock
        self.crypto = FieldCrypto(KEY)
        self.repo = RemindersRepo(db)
        self.adapter = FakeNotificationAdapter()
        self.service = ReminderService(
            self.repo, PendingActionsRepo(db), self.crypto,
            timezone_name=TZ, owner_id="max",
            reservations=ProposalReservationsRepo(db), clock=clock,
        )
        self.scheduler = SchedulerService(
            self.repo, JobRunsRepo(db), self.crypto, self.adapter,
            timezone_name=TZ, lease_seconds=120, max_attempts=3,
            poll_cap_s=0.05, worker_id="w-test", clock=clock,
        )

    async def insert_scheduled(self, reminder_id: str, next_fire: datetime) -> None:
        row = ReminderRow(
            id=reminder_id,
            content_ciphertext=self.crypto.encrypt(b"llamar a Ana"),
            timezone=TZ, local_time="2026-07-23 08:00",
            recurrence_kind="once", next_fire_utc=next_fire,
            status="scheduled", idempotency_key=f"reminder:{reminder_id}",
            created_at=self.clock(), updated_at=self.clock(),
        )
        await self.repo.insert(
            row,
            ReminderEventRow(
                reminder_id=reminder_id, event_kind="confirmed",
                occurrence_utc=next_fire, occurred_at=self.clock(),
            ),
        )

    async def version(self, reminder_id: str) -> int:
        row = await self.repo.get(reminder_id)
        return row.row_version

    async def status(self, reminder_id: str) -> str:
        row = await self.repo.get(reminder_id)
        return row.status


@pytest.fixture
async def harness(tmp_path: Path):
    db = Database(tmp_path / "asuna.db")
    await apply_migrations(db)
    h = Harness(db, Clock(T0))
    yield h
    await db.close()


class TestVersionIncrements:
    async def test_each_mutation_bumps_version_once(self, harness: Harness) -> None:
        await harness.insert_scheduled("r1", T0 + timedelta(minutes=2))
        assert await harness.version("r1") == 0  # creación
        harness.clock.advance(minutes=3)
        await harness.scheduler.run_once()  # claim (+1) + entrega (+1)
        assert await harness.status("r1") == "delivered"
        assert await harness.version("r1") == 2


class TestAbaProtection:
    async def test_v1_card_cannot_act_on_vN(self, harness: Harness) -> None:
        await harness.insert_scheduled("r1", T0 + timedelta(minutes=2))
        # Primera entrega → delivered @ v_first.
        harness.clock.advance(minutes=3)
        await harness.scheduler.run_once()
        assert await harness.status("r1") == "delivered"
        v_first = await harness.version("r1")

        # La tarjeta captura (id, v_first). Se pospone (con la ref actual).
        assert await harness.service.snooze_ref("r1", 5, v_first) == "ok"
        assert await harness.status("r1") == "scheduled"

        # El scheduler la vuelve a entregar → delivered @ vN (vN != v_first).
        harness.clock.advance(minutes=6)
        await harness.scheduler.run_once()
        assert await harness.status("r1") == "delivered"
        v_n = await harness.version("r1")
        assert v_n != v_first

        # La tarjeta VIEJA (v_first) no puede actuar sobre vN, aunque el estado
        # volvió a 'delivered'. Ni completar, ni cancelar, ni posponer.
        assert await harness.service.complete_ref("r1", v_first) == "stale"
        assert await harness.service.cancel_ref("r1", v_first) == "stale"
        assert await harness.service.snooze_ref("r1", 5, v_first) == "stale"
        # Nada mutó: sigue delivered @ vN.
        assert await harness.status("r1") == "delivered"
        assert await harness.version("r1") == v_n

        # Una tarjeta FRESCA (vN) sí puede completar.
        assert await harness.service.complete_ref("r1", v_n) == "ok"
        assert await harness.status("r1") == "completed"

    async def test_stale_ref_writes_no_events(self, harness: Harness) -> None:
        await harness.insert_scheduled("r1", T0 + timedelta(minutes=2))
        harness.clock.advance(minutes=3)
        await harness.scheduler.run_once()  # delivered
        v_first = await harness.version("r1")
        # Cambia la versión (posponer con la ref fresca).
        await harness.service.snooze_ref("r1", 5, v_first)
        events_before = len(await harness.repo.list_events("r1"))
        # Ref obsoleta: no escribe eventos.
        assert await harness.service.cancel_ref("r1", v_first) == "stale"
        assert len(await harness.repo.list_events("r1")) == events_before


class TestDiagnostics:
    async def test_obsolete_when_state_invalid_same_version(
        self, harness: Harness
    ) -> None:
        await harness.insert_scheduled("r1", T0 + timedelta(hours=5))
        v = await harness.version("r1")  # scheduled, futuro
        # Posponer exige 'delivered'; misma versión, estado inválido → obsolete.
        assert await harness.service.snooze_ref("r1", 5, v) == "obsolete"

    async def test_gone_when_missing(self, harness: Harness) -> None:
        assert await harness.service.complete_ref("inexistente", 0) == "gone"

    async def test_ok_completes_current(self, harness: Harness) -> None:
        await harness.insert_scheduled("r1", T0 + timedelta(minutes=2))
        harness.clock.advance(minutes=3)
        await harness.scheduler.run_once()  # delivered
        v = await harness.version("r1")
        assert await harness.service.complete_ref("r1", v) == "ok"
        assert await harness.status("r1") == "completed"
