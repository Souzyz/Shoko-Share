"""C7.1 — Creación/edición ESTRUCTURADA e historial limitado.

Converge con la ruta textual en `ParsedReminder`; sin fabricar frases. Base
temporal, cifrado real, reloj inyectado; sin red ni tráfico real.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

import pytest

from asuna.core.reminders.models import (
    DeliveryOutcome,
    RecurrenceKind,
    ReminderEventKind,
    StructuredReminderInput,
)
from asuna.core.reminders.service import ReminderService
from asuna.security.crypto import FieldCrypto
from asuna.security.secrets import generate_master_key
from asuna.storage.db import Database
from asuna.storage.migrations_runner import apply_migrations
from asuna.storage.repos.pending_actions import PendingActionsRepo
from asuna.storage.repos.reminders import RemindersRepo

# Miércoles 22 de julio de 2026, 10:00 CDMX (16:00 UTC).
START = datetime(2026, 7, 22, 16, 0, 0, tzinfo=timezone.utc)


class Clock:
    def __init__(self, moment: datetime) -> None:
        self.moment = moment

    def __call__(self) -> datetime:
        return self.moment

    def advance(self, **kwargs: int) -> None:
        self.moment = self.moment + timedelta(**kwargs)


class Harness:
    def __init__(self, db, service, clock, crypto) -> None:  # noqa: ANN001
        self.db = db
        self.service = service
        self.clock = clock
        self.crypto = crypto
        self.reminders = RemindersRepo(db)


async def make_harness(tmp_path: Path) -> Harness:
    db = Database(tmp_path / "asuna.db")
    await apply_migrations(db)
    crypto = FieldCrypto(generate_master_key().encode("ascii"))
    clock = Clock(START)
    service = ReminderService(
        RemindersRepo(db),
        PendingActionsRepo(db),
        crypto,
        timezone_name="America/Mexico_City",
        clock=clock,
    )
    return Harness(db, service, clock, crypto)


@pytest.fixture
async def h(tmp_path: Path):
    harness = await make_harness(tmp_path)
    yield harness
    await harness.db.close()


# --------------------------------------------------------------------------
# StructuredReminderInput
# --------------------------------------------------------------------------


class TestStructuredInput:
    def test_valid_kinds_construct(self) -> None:
        StructuredReminderInput(
            content="Pagar la luz", kind=RecurrenceKind.ONCE,
            date_local=date(2026, 7, 23), time_local=time(9, 0),
        )
        StructuredReminderInput(
            content="Tomar agua", kind=RecurrenceKind.DAILY,
            time_local=time(9, 0),
        )
        StructuredReminderInput(
            content="Gimnasio", kind=RecurrenceKind.WEEKLY,
            time_local=time(19, 30), days_of_week=(0, 3),
        )
        StructuredReminderInput(
            content="Renta", kind=RecurrenceKind.MONTHLY,
            time_local=time(9, 0), day_of_month=31,
        )
        StructuredReminderInput(
            content="Estírate", kind=RecurrenceKind.INTERVAL,
            interval_seconds=5400,
        )

    def test_once_requires_date_and_time(self) -> None:
        with pytest.raises(ValueError):
            StructuredReminderInput(
                content="x", kind=RecurrenceKind.ONCE, time_local=time(9, 0)
            )

    def test_weekly_requires_days(self) -> None:
        with pytest.raises(ValueError):
            StructuredReminderInput(
                content="x", kind=RecurrenceKind.WEEKLY, time_local=time(9, 0)
            )

    def test_repr_hides_content(self) -> None:
        inp = StructuredReminderInput(
            content="SECRETO-TRAMPA", kind=RecurrenceKind.DAILY,
            time_local=time(9, 0),
        )
        assert "SECRETO-TRAMPA" not in repr(inp)
        assert "SECRETO-TRAMPA" not in str(inp)


# --------------------------------------------------------------------------
# propose_structured (convergencia)
# --------------------------------------------------------------------------


class TestProposeStructured:
    async def test_confirmable_persists_and_confirms(self, h) -> None:
        inp = StructuredReminderInput(
            content="Pagar la renta", kind=RecurrenceKind.MONTHLY,
            time_local=time(9, 0), day_of_month=31,
        )
        outcome = await h.service.propose_structured("reminders-ui", inp)
        assert outcome.stage == "preview"
        # Persistió una propuesta confirmable.
        ref = await h.service.pending_ref("reminders-ui")
        assert ref is not None
        result = await h.service.confirm_ref("reminders-ui", ref[0], ref[1])
        assert result.status == "ok"
        assert result.view is not None
        assert "cada mes el día 31" in result.view.recurrence_line

    async def test_past_datetime_asks_without_persisting(self, h) -> None:
        inp = StructuredReminderInput(
            content="Ayer", kind=RecurrenceKind.ONCE,
            date_local=date(2026, 7, 21), time_local=time(9, 0),  # pasado
        )
        outcome = await h.service.propose_structured("reminders-ui", inp)
        assert outcome.stage == "question"
        # NO se persistió ninguna PendingAction.
        assert await h.service.pending_ref("reminders-ui") is None
        assert await h.service.pending_outcome("reminders-ui") is None

    async def test_structured_converges_with_recurrence(self, h) -> None:
        inp = StructuredReminderInput(
            content="Gimnasio", kind=RecurrenceKind.WEEKLY,
            time_local=time(19, 30), days_of_week=(0, 3),
        )
        outcome = await h.service.propose_structured("reminders-ui", inp)
        assert outcome.stage == "preview"
        joined = "\n".join(outcome.preview_lines)
        assert "cada lunes, jueves a las 19:30" in joined


# --------------------------------------------------------------------------
# Edición estructurada versionada
# --------------------------------------------------------------------------


class TestEditStructured:
    async def _create(self, h, session="reminders-ui") -> str:  # noqa: ANN001
        inp = StructuredReminderInput(
            content="Original", kind=RecurrenceKind.DAILY, time_local=time(9, 0)
        )
        await h.service.propose_structured(session, inp)
        ref = await h.service.pending_ref(session)
        result = await h.service.confirm_ref(session, ref[0], ref[1])
        return result.view.id

    async def test_edit_apply_ref_ok(self, h) -> None:
        rid = await self._create(h)
        view = await h.service.get_view(rid)
        new = StructuredReminderInput(
            content="Editado", kind=RecurrenceKind.DAILY, time_local=time(20, 0)
        )
        status = await h.service.edit_apply_ref(rid, view.row_version, new)
        assert status == "ok"
        # El anterior quedó cancelado; existe uno nuevo Editado a las 20:00.
        actives = await h.service.list_reminders()
        assert any("20:00" in v.recurrence_line for v in actives)

    async def test_edit_apply_ref_stale_on_wrong_version(self, h) -> None:
        rid = await self._create(h)
        new = StructuredReminderInput(
            content="Editado", kind=RecurrenceKind.DAILY, time_local=time(20, 0)
        )
        status = await h.service.edit_apply_ref(rid, 999, new)
        assert status == "stale"
        # No mutó: sigue el original a las 09:00.
        view = await h.service.get_view(rid)
        assert view.status == "scheduled"

    async def test_edit_preview_structured_lines(self, h) -> None:
        rid = await self._create(h)
        new = StructuredReminderInput(
            content="Nuevo", kind=RecurrenceKind.DAILY, time_local=time(7, 0)
        )
        lines = await h.service.edit_preview_structured(rid, new)
        assert any("Editar recordatorio" in ln for ln in lines)


# --------------------------------------------------------------------------
# Historial limitado
# --------------------------------------------------------------------------


class TestHistory:
    async def _create_and_cancel(self, h, n: int) -> None:  # noqa: ANN001
        for i in range(n):
            inp = StructuredReminderInput(
                content=f"R{i}", kind=RecurrenceKind.DAILY, time_local=time(9, 0)
            )
            await h.service.propose_structured("reminders-ui", inp)
            ref = await h.service.pending_ref("reminders-ui")
            result = await h.service.confirm_ref("reminders-ui", ref[0], ref[1])
            h.clock.advance(minutes=1)
            await h.service.cancel(result.view.id)
            h.clock.advance(minutes=1)

    async def test_count_terminal_counts_all(self, h) -> None:
        await self._create_and_cancel(h, 4)
        assert await h.service.history_total() == 4

    async def test_history_recent_limits_decrypted(self, h) -> None:
        await self._create_and_cancel(h, 5)
        recent = await h.service.history_recent(limit=2)
        assert len(recent) == 2  # se descifran a lo sumo 2
        # Total real sigue siendo 5 (contado sin descifrar todo).
        assert await h.service.history_total() == 5
        # Orden por recencia: los últimos cancelados primero.
        assert recent[0].content == "R4"
        assert recent[1].content == "R3"


class TestDeliveryOutcome:
    """C9: pasarela tipada del último intento de aviso (sin descifrar)."""

    async def _record(self, h, kind: ReminderEventKind) -> None:  # noqa: ANN001
        from asuna.storage.repos.reminders import ReminderEventRow

        repo = RemindersRepo(h.db)
        await repo.record_event(ReminderEventRow(
            reminder_id="s1", event_kind=kind.value,
            occurrence_utc=None, occurred_at=START,
        ))

    async def _make_reminder(self, h) -> None:  # noqa: ANN001
        from asuna.storage.repos.reminders import ReminderEventRow, ReminderRow

        repo = RemindersRepo(h.db)
        await repo.insert(
            ReminderRow(
                id="s1", content_ciphertext=b"\x80opaco\x81",
                timezone="America/Mexico_City", local_time="2026-07-22 08:00",
                recurrence_kind="once", next_fire_utc=START,
                status="scheduled", idempotency_key="reminder:s1",
                created_at=START, updated_at=START,
            ),
            ReminderEventRow(
                reminder_id="s1", event_kind="confirmed",
                occurrence_utc=None, occurred_at=START,
            ),
        )

    async def test_sin_eventos(self, h) -> None:
        await self._make_reminder(h)
        assert await h.service.delivery_outcome() is DeliveryOutcome.SIN_EVENTOS

    async def test_aceptado(self, h) -> None:
        await self._make_reminder(h)
        await self._record(h, ReminderEventKind.NOTIFICATION_SUBMITTED)
        assert await h.service.delivery_outcome() is DeliveryOutcome.ACEPTADO

    async def test_no_aceptado(self, h) -> None:
        await self._make_reminder(h)
        await self._record(h, ReminderEventKind.NOTIFICATION_SUBMITTED)
        await self._record(h, ReminderEventKind.DELIVERY_FAILED)
        assert (
            await h.service.delivery_outcome() is DeliveryOutcome.NO_ACEPTADO
        )
