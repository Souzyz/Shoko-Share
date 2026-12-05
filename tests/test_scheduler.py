"""Pruebas del SchedulerService: claims, reintentos, catch-up, dedup,
concurrencia y privacidad. Reloj inyectado; adapter falso; sin red."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path

import logging

import pytest

from asuna.core.reminders.models import ReminderEventKind
from asuna.interfaces.notifications.base import (
    DeliveryOutcome,
    NotificationErrorKind,
)
from asuna.interfaces.notifications.fake import FakeNotificationAdapter
from asuna.scheduler.service import (
    GENERIC_BODY,
    GENERIC_LATE_BODY,
    SchedulerService,
)
from asuna.security.crypto import FieldCrypto
from asuna.security.secrets import generate_master_key
from asuna.storage.db import Database
from asuna.storage.migrations_runner import apply_migrations
from asuna.storage.repos.job_runs import JobRunsRepo
from asuna.storage.repos.reminders import (
    ReminderEventRow,
    ReminderRow,
    RemindersRepo,
)

NOW = datetime(2026, 7, 23, 14, 5, 0, tzinfo=timezone.utc)
FIRE = datetime(2026, 7, 23, 14, 0, 0, tzinfo=timezone.utc)
TRAP = "CONTENIDO-TRAMPA-SCHEDULER"


class Clock:
    def __init__(self, moment: datetime) -> None:
        self.moment = moment

    def __call__(self) -> datetime:
        return self.moment

    def advance(self, **kwargs: int) -> None:
        self.moment = self.moment + timedelta(**kwargs)


class Harness:
    def __init__(self, tmp_path: Path) -> None:
        self.db = Database(tmp_path / "asuna.db")
        self.crypto = FieldCrypto(generate_master_key().encode("ascii"))
        self.repo = RemindersRepo(self.db)
        self.adapter = FakeNotificationAdapter()
        self.clock = Clock(NOW)

    def scheduler(
        self, show_content: bool = False, max_attempts: int = 3
    ) -> SchedulerService:
        return SchedulerService(
            self.repo,
            JobRunsRepo(self.db),
            self.crypto,
            self.adapter,
            timezone_name="America/Mexico_City",
            lease_seconds=120,
            max_attempts=max_attempts,
            poll_cap_s=0.05,
            show_content=show_content,
            worker_id="w-test",
            clock=self.clock,
        )

    async def insert(
        self,
        reminder_id: str = "r1",
        next_fire: datetime = FIRE,
        recurrence_kind: str = "once",
        time_local: str | None = None,
        attempt_count: int = 0,
    ) -> None:
        row = ReminderRow(
            id=reminder_id,
            content_ciphertext=self.crypto.encrypt(TRAP.encode("utf-8")),
            timezone="America/Mexico_City",
            local_time="2026-07-23 08:00",
            recurrence_kind=recurrence_kind,
            time_local=time_local,
            next_fire_utc=next_fire,
            status="scheduled",
            attempt_count=attempt_count,
            idempotency_key=f"reminder:{reminder_id}",
            created_at=NOW - timedelta(days=1),
            updated_at=NOW - timedelta(days=1),
        )
        await self.repo.insert(
            row,
            ReminderEventRow(
                reminder_id=reminder_id,
                event_kind=ReminderEventKind.CONFIRMED.value,
                occurred_at=NOW - timedelta(days=1),
            ),
        )


@pytest.fixture
async def h(tmp_path: Path):
    harness = Harness(tmp_path)
    await apply_migrations(harness.db)
    yield harness
    await harness.db.close()


class TestDelivery:
    async def test_one_shot_submitted_with_private_body(self, h) -> None:
        await h.insert()
        result = await h.scheduler().run_once()
        assert result.claimed == 1 and result.submitted == 1
        stored = await h.repo.get("r1")
        assert stored is not None and stored.status == "delivered"
        assert len(h.adapter.views) == 1
        toast = h.adapter.views[0]
        # Decisión 2/4: sin contenido; NOW es 5 min tras FIRE -> atrasado.
        assert toast.body == GENERIC_LATE_BODY
        assert TRAP not in toast.body
        # ID estable por ocurrencia (decisión 4).
        assert toast.occurrence_id == f"r1:{FIRE.isoformat()}"
        kinds = [e.event_kind for e in await h.repo.list_events("r1")]
        assert "notification_submitted" in kinds

    async def test_show_content_true_includes_late_marker(self, h) -> None:
        await h.insert(next_fire=NOW - timedelta(hours=3))
        await h.scheduler(show_content=True).run_once()
        body = h.adapter.views[0].body
        assert TRAP in body
        assert "Atrasado" in body

    async def test_discreet_on_time_body(self, h) -> None:
        # Microfix 4: puntual y discreto -> genérico sin "atrasado".
        await h.insert(next_fire=NOW - timedelta(seconds=30))
        await h.scheduler().run_once()
        body = h.adapter.views[0].body
        assert body == GENERIC_BODY
        assert TRAP not in body

    async def test_discreet_late_body_has_no_content_or_time(self, h) -> None:
        # Microfix 4: atrasado y discreto -> indica atraso, SIN contenido,
        # fecha ni hora.
        await h.insert(next_fire=NOW - timedelta(hours=3))
        await h.scheduler().run_once()
        body = h.adapter.views[0].body
        assert body == GENERIC_LATE_BODY
        assert TRAP not in body
        assert "08:00" not in body and "11:00" not in body

    async def test_show_content_on_time_has_no_late_marker(self, h) -> None:
        await h.insert(next_fire=NOW - timedelta(seconds=30))
        await h.scheduler(show_content=True).run_once()
        body = h.adapter.views[0].body
        assert body == TRAP
        assert "Atrasado" not in body

    async def test_recurring_advances_after_submission(self, h) -> None:
        await h.insert(
            recurrence_kind="daily", time_local="08:00", next_fire=FIRE
        )
        result = await h.scheduler().run_once()
        assert result.submitted == 1
        stored = await h.repo.get("r1")
        assert stored is not None and stored.status == "scheduled"
        # 08:00 CDMX del día siguiente = 14:00 UTC.
        assert stored.next_fire_utc == FIRE + timedelta(days=1)

    async def test_catchup_after_two_months_off(self, h) -> None:
        await h.insert(
            recurrence_kind="daily",
            time_local="08:00",
            next_fire=FIRE - timedelta(days=60),
        )
        result = await h.scheduler().run_once()
        assert result.submitted == 1
        assert len(h.adapter.views) == 1  # UNA notificación, no 60
        events = await h.repo.list_events("r1")
        missed = [e for e in events if e.event_kind == "missed_skipped"]
        assert len(missed) == 1  # agregado, no una fila por ocurrencia
        # 60 omitidas: la vencida original y 59 intermedias; se entrega la
        # más reciente (la de hoy).
        assert missed[0].missed_count == 60
        submitted = [
            e for e in events if e.event_kind == "notification_submitted"
        ]
        assert submitted[0].occurrence_utc == FIRE  # la más reciente
        stored = await h.repo.get("r1")
        assert stored.next_fire_utc == FIRE + timedelta(days=1)

    async def test_job_runs_recorded(self, h) -> None:
        await h.insert()
        await h.scheduler().run_once()
        rows = await h.db.fetch_all("SELECT * FROM job_runs")
        assert len(rows) == 1
        assert rows[0]["rule_id"] == "scheduler_pass"
        assert rows[0]["ok"] == 1
        assert rows[0]["finished_at"] is not None

    async def test_no_content_in_logs(self, h, caplog) -> None:
        await h.insert()
        with caplog.at_level(logging.DEBUG):
            await h.scheduler(show_content=True).run_once()
        assert TRAP not in caplog.text


class TestRetries:
    async def test_failure_keeps_occurrence_and_backs_off(self, h) -> None:
        await h.insert()
        h.adapter = FakeNotificationAdapter(
            script=[
                DeliveryOutcome(
                    accepted_by_backend=False,
                    error_kind=NotificationErrorKind.BACKEND_ERROR,
                )
            ]
        )
        scheduler = h.scheduler()
        result = await scheduler.run_once()
        assert result.failed_attempts == 1
        stored = await h.repo.get("r1")
        assert stored.status == "scheduled"
        assert stored.next_fire_utc == FIRE  # la ocurrencia NO cambia
        assert stored.attempt_count == 1
        assert stored.lease_expires_utc > h.clock()  # backoff como "no antes"
        events = [e.event_kind for e in await h.repo.list_events("r1")]
        assert "delivery_failed" in events

        # Mismo instante: el backoff impide reclamar de nuevo.
        second = await scheduler.run_once()
        assert second.claimed == 0

        # Pasado el backoff: reintento exitoso con LA MISMA ocurrencia.
        h.clock.advance(seconds=31)
        third = await scheduler.run_once()
        assert third.submitted == 1
        submitted = [
            e
            for e in await h.repo.list_events("r1")
            if e.event_kind == "notification_submitted"
        ]
        assert submitted[0].occurrence_utc == FIRE

    async def test_exhausted_one_shot_fails_loudly(self, h) -> None:
        await h.insert(attempt_count=2)  # max_attempts=3: este es el último
        h.adapter = FakeNotificationAdapter(
            script=[
                DeliveryOutcome(
                    accepted_by_backend=False,
                    error_kind=NotificationErrorKind.TIMEOUT,
                )
            ]
        )
        await h.scheduler().run_once()
        stored = await h.repo.get("r1")
        assert stored.status == "failed"  # jamás perdido en silencio
        events = await h.repo.list_events("r1")
        final = [e for e in events if e.event_kind == "delivery_failed"][-1]
        assert final.detail_kind == "exhausted:timeout"


class TestMissedSkippedExactlyOnce:
    """Microfix 3: missed_skipped se registra EXACTAMENTE UNA VEZ, en la
    transacción del desenlace, nunca antes de saber cómo terminó."""

    def _fail(self) -> DeliveryOutcome:
        return DeliveryOutcome(
            accepted_by_backend=False,
            error_kind=NotificationErrorKind.BACKEND_ERROR,
        )

    async def _seed_late_daily(self, h) -> None:
        await h.insert(
            recurrence_kind="daily",
            time_local="08:00",
            next_fire=FIRE - timedelta(days=60),  # skipped=60
        )

    async def test_two_failures_then_success_records_once(self, h) -> None:
        await self._seed_late_daily(h)
        h.adapter = FakeNotificationAdapter(
            script=[self._fail(), self._fail()]  # luego éxito por defecto
        )
        scheduler = h.scheduler(max_attempts=5)
        await scheduler.run_once()  # fallo temporal 1
        assert [
            e.event_kind for e in await h.repo.list_events("r1")
        ].count("missed_skipped") == 0  # aún no
        h.clock.advance(seconds=31)
        await scheduler.run_once()  # fallo temporal 2
        assert [
            e.event_kind for e in await h.repo.list_events("r1")
        ].count("missed_skipped") == 0  # sigue sin registrarse
        h.clock.advance(seconds=61)
        result = await scheduler.run_once()  # éxito
        assert result.submitted == 1
        events = await h.repo.list_events("r1")
        missed = [e for e in events if e.event_kind == "missed_skipped"]
        assert len(missed) == 1
        assert missed[0].missed_count == 60

    async def test_exhausted_recurrence_records_once(self, h) -> None:
        await self._seed_late_daily(h)
        h.adapter = FakeNotificationAdapter(
            script=[self._fail(), self._fail(), self._fail()]
        )
        scheduler = h.scheduler(max_attempts=3)
        await scheduler.run_once()  # temporal 1
        h.clock.advance(seconds=31)
        await scheduler.run_once()  # temporal 2
        h.clock.advance(seconds=61)
        await scheduler.run_once()  # agotado
        events = await h.repo.list_events("r1")
        missed = [e for e in events if e.event_kind == "missed_skipped"]
        assert len(missed) == 1
        assert missed[0].missed_count == 60
        failed = [e for e in events if e.event_kind == "delivery_failed"]
        assert failed[-1].detail_kind.startswith("exhausted:")

    async def test_crash_recovery_does_not_multiply_count(self, h) -> None:
        await self._seed_late_daily(h)
        scheduler = h.scheduler()
        await scheduler.run_once()  # éxito: 1 missed_skipped, avanza
        # Simula recuperación equivocada de la MISMA ocurrencia entregada.
        await h.repo.transition(
            "r1",
            ("scheduled",),
            {
                "status": "scheduled",
                "next_fire_utc": FIRE - timedelta(days=60),
                "updated_at": NOW,
            },
            ReminderEventRow(
                reminder_id="r1",
                event_kind=ReminderEventKind.LEASE_RECOVERED.value,
                occurred_at=NOW,
            ),
        )
        await scheduler.run_once()  # dedup: no recuenta
        events = await h.repo.list_events("r1")
        assert [e.event_kind for e in events].count("missed_skipped") == 1


class TestDedupAndRaces:
    async def test_duplicate_occurrence_suppressed_visibly(self, h) -> None:
        await h.insert()
        scheduler = h.scheduler()
        await scheduler.run_once()
        assert len(h.adapter.views) == 1
        # Simula el crash tras el commit: regresa a scheduled con la MISMA
        # ocurrencia (como haría una recuperación equivocada).
        await h.repo.transition(
            "r1",
            ("delivered",),
            {"status": "scheduled", "next_fire_utc": FIRE, "updated_at": NOW},
            ReminderEventRow(
                reminder_id="r1",
                event_kind=ReminderEventKind.LEASE_RECOVERED.value,
                occurred_at=NOW,
            ),
        )
        result = await scheduler.run_once()
        assert result.duplicates == 1
        assert len(h.adapter.views) == 1  # NO se notificó otra vez
        kinds = [e.event_kind for e in await h.repo.list_events("r1")]
        assert "duplicate_suppressed" in kinds

    async def test_two_workers_one_notification(self, h) -> None:
        await h.insert()
        first = h.scheduler()
        second = h.scheduler()
        results = await asyncio.gather(first.run_once(), second.run_once())
        assert sum(r.submitted for r in results) == 1
        assert len(h.adapter.views) == 1  # cero dobles notificaciones

    async def test_cancelled_between_due_and_claim_never_fires(
        self, h
    ) -> None:
        await h.insert()
        # La cancelación gana antes del claim: precondición de estado.
        await h.repo.transition(
            "r1",
            ("scheduled",),
            {"status": "cancelled", "next_fire_utc": None, "updated_at": NOW},
            ReminderEventRow(
                reminder_id="r1",
                event_kind=ReminderEventKind.CANCELLED.value,
                occurred_at=NOW,
            ),
        )
        result = await h.scheduler().run_once()
        assert result.claimed == 0
        assert h.adapter.views == []

    async def test_lease_recovery_then_redelivery(self, h) -> None:
        await h.insert()
        # Claim de un proceso que murió (lease corto ya vencido).
        claimed = await h.repo.claim(
            "r1", "muerto", NOW, NOW + timedelta(seconds=1)
        )
        assert claimed is not None
        h.clock.advance(seconds=2)
        result = await h.scheduler().run_once()
        assert result.recovered_leases == 1
        assert result.submitted == 1  # al-menos-una-vez
        kinds = [e.event_kind for e in await h.repo.list_events("r1")]
        assert "lease_recovered" in kinds


class TestRunForever:
    async def test_loop_is_cancelable_and_stops(self, h) -> None:
        await h.insert()
        stop = asyncio.Event()
        scheduler = h.scheduler()
        task = asyncio.create_task(scheduler.run_forever(stop))
        await asyncio.sleep(0.1)  # al menos una pasada con poll_cap 0.05
        stop.set()
        await asyncio.wait_for(task, timeout=2)
        assert len(h.adapter.views) == 1

    async def test_on_pass_invoked_for_changed_pass(self, h) -> None:
        from asuna.scheduler.service import pass_changed

        await h.insert()  # recordatorio vencido: la pasada entregará
        stop = asyncio.Event()
        passes: list[object] = []

        def on_pass(result) -> None:  # noqa: ANN001
            passes.append(result)
            stop.set()  # detén el loop tras la primera pasada

        await asyncio.wait_for(
            h.scheduler().run_forever(stop, on_pass=on_pass), timeout=2
        )
        assert len(passes) == 1
        assert pass_changed(passes[0]) is True  # hubo entrega real

    async def test_on_pass_not_invoked_when_already_stopped(self, h) -> None:
        stop = asyncio.Event()
        stop.set()  # ya detenido antes de arrancar
        passes: list[object] = []
        await h.scheduler().run_forever(stop, on_pass=passes.append)
        assert passes == []  # sin pasadas → sin emisión tras cierre
