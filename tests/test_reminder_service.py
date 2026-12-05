"""Pruebas de ReminderService: propuesta → confirmación, cifrado
obligatorio, TTL, evidencia y operaciones directas. Reloj inyectado."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from asuna.core.reminders.models import ReminderEventKind
from asuna.core.reminders.service import (
    GENERIC_PREVIEW,
    NoPendingProposalError,
    PendingProposalExistsError,
    ProposalIncompleteError,
    ProposalNotConfirmableError,
    ProposalQuestion,
    ReminderService,
)
from asuna.core.reminders.models import InvalidTransitionError
from asuna.security.crypto import FieldCrypto
from asuna.security.secrets import generate_master_key
from asuna.storage.db import Database
from asuna.storage.migrations_runner import apply_migrations
from asuna.storage.repos.pending_actions import PendingActionsRepo
from asuna.storage.repos.reminders import RemindersRepo

# Miércoles 22 de julio de 2026, 10:00 CDMX (16:00 UTC).
START = datetime(2026, 7, 22, 16, 0, 0, tzinfo=timezone.utc)
TRAP = "CONTENIDO-TRAMPA-RECORDATORIO"


class Clock:
    def __init__(self, moment: datetime) -> None:
        self.moment = moment

    def __call__(self) -> datetime:
        return self.moment

    def advance(self, **kwargs: int) -> None:
        self.moment = self.moment + timedelta(**kwargs)


class Harness:
    def __init__(
        self,
        db: Database,
        service: ReminderService,
        clock: Clock,
        crypto: FieldCrypto,
    ) -> None:
        self.db = db
        self.service = service
        self.clock = clock
        self.crypto = crypto
        self.reminders = RemindersRepo(db)


async def make_harness(
    tmp_path: Path,
    timezone_name: str = "America/Mexico_City",
    show_toast_content: bool = False,
) -> Harness:
    db = Database(tmp_path / "asuna.db")
    await apply_migrations(db)
    crypto = FieldCrypto(generate_master_key().encode("ascii"))
    clock = Clock(START)
    service = ReminderService(
        RemindersRepo(db),
        PendingActionsRepo(db),
        crypto,
        timezone_name=timezone_name,
        ttl_minutes=10,
        show_toast_content=show_toast_content,
        clock=clock,
    )
    return Harness(db, service, clock, crypto)


async def create_confirmed(
    h: Harness, session: str = "s1", text: str = f"{TRAP} mañana a las 8 am"
) -> str:
    outcome = await h.service.propose(session, text)
    assert outcome.stage == "preview", outcome
    view, evidence = await h.service.confirm(session)
    assert evidence.status == "ok"
    return view.id


class TestProposalFlow:
    async def test_question_answer_preview_confirm(
        self, tmp_path: Path
    ) -> None:
        h = await make_harness(tmp_path)
        try:
            first = await h.service.propose(
                "s1", "llamar al dentista mañana"
            )
            assert first.stage == "question"
            assert first.question is ProposalQuestion.NEEDS_TIME

            second = await h.service.answer("s1", "a las 8")
            assert second.question is ProposalQuestion.NEEDS_MERIDIEM

            third = await h.service.answer("s1", "de la mañana")
            assert third.stage == "preview"
            preview = "\n".join(third.preview_lines)
            assert "«llamar al dentista»" in preview
            assert "jueves 23 de julio de 2026, 08:00" in preview
            assert "America/Mexico_City" in preview
            assert "una sola vez" in preview
            assert "no mostrará el contenido" in preview
            assert "python -m asuna scheduler" in preview

            view, evidence = await h.service.confirm("s1")
            assert view.content == "llamar al dentista"
            assert view.status == "scheduled"
            assert evidence.action_kind.value == "reminder_created"
            stored = await h.reminders.get(view.id)
            assert stored is not None
            # 08:00 CDMX = 14:00 UTC del jueves 23.
            assert stored.next_fire_utc == datetime(
                2026, 7, 23, 14, 0, tzinfo=timezone.utc
            )
        finally:
            await h.db.close()

    async def test_encryption_no_plaintext_in_any_table(
        self, tmp_path: Path
    ) -> None:
        # Decisión 1: el contenido trampa no aparece en NINGUNA columna.
        h = await make_harness(tmp_path)
        try:
            await h.service.propose("s1", f"{TRAP} mañana a las 8 am")
            await h.service.confirm("s1")
            for table in (
                "reminders",
                "reminder_events",
                "pending_actions",
                "job_runs",
            ):
                rows = await h.db.fetch_all(f"SELECT * FROM {table}")
                for row in rows:
                    for key in row.keys():
                        assert TRAP not in str(row[key]), (table, key)
            # El preview persistido es genérico.
            row = await h.db.fetch_one("SELECT preview FROM pending_actions")
            assert row is not None and row["preview"] == GENERIC_PREVIEW
        finally:
            await h.db.close()

    async def test_one_active_proposal_per_session(
        self, tmp_path: Path
    ) -> None:
        h = await make_harness(tmp_path)
        try:
            await h.service.propose("s1", "pagar la luz mañana a las 9 am")
            with pytest.raises(PendingProposalExistsError):
                await h.service.propose("s1", "otra cosa mañana a las 3 pm")
            # Otra sesión es independiente.
            outcome = await h.service.propose(
                "s2", "sacar la basura mañana a las 7 am"
            )
            assert outcome.stage == "preview"
        finally:
            await h.db.close()

    async def test_confirm_requires_complete_proposal(
        self, tmp_path: Path
    ) -> None:
        h = await make_harness(tmp_path)
        try:
            await h.service.propose("s1", "llamar a mamá mañana")
            with pytest.raises(ProposalNotConfirmableError):
                await h.service.confirm("s1")
        finally:
            await h.db.close()

    async def test_reject_and_absent_pending(self, tmp_path: Path) -> None:
        h = await make_harness(tmp_path)
        try:
            with pytest.raises(NoPendingProposalError):
                await h.service.confirm("s1")
            await h.service.propose("s1", "meditar mañana a las 7 am")
            await h.service.reject("s1")
            with pytest.raises(NoPendingProposalError):
                await h.service.confirm("s1")
            assert await h.service.pending_outcome("s1") is None
        finally:
            await h.db.close()

    async def test_expired_proposal_never_revives(
        self, tmp_path: Path
    ) -> None:
        h = await make_harness(tmp_path)
        try:
            await h.service.propose("s1", "estirar mañana a las 6 pm")
            h.clock.advance(minutes=11)  # TTL de 10 minutos vencido
            assert await h.service.pending_outcome("s1") is None
            with pytest.raises(NoPendingProposalError):
                await h.service.confirm("s1")
            # Y la sesión queda libre para una propuesta nueva.
            outcome = await h.service.propose(
                "s1", "estirar mañana a las 6 pm"
            )
            assert outcome.stage == "preview"
        finally:
            await h.db.close()

    async def test_double_confirm_second_fails(self, tmp_path: Path) -> None:
        h = await make_harness(tmp_path)
        try:
            await h.service.propose("s1", "regar plantas mañana a las 7 pm")
            await h.service.confirm("s1")
            with pytest.raises(NoPendingProposalError):
                await h.service.confirm("s1")
            assert len(await h.service.list_reminders()) == 1
        finally:
            await h.db.close()

    async def test_past_datetime_asks_for_correction(
        self, tmp_path: Path
    ) -> None:
        h = await make_harness(tmp_path)
        try:
            # now es 10:00 CDMX; "hoy a las 8 am" ya pasó.
            outcome = await h.service.propose(
                "s1", "tomar la pastilla hoy a las 8 am"
            )
            assert outcome.stage == "question"
            assert outcome.question is ProposalQuestion.PAST_DATETIME
        finally:
            await h.db.close()

    async def test_dst_nonexistent_asks(self, tmp_path: Path) -> None:
        h = await make_harness(tmp_path, timezone_name="Europe/Madrid")
        try:
            h.clock.moment = datetime(2026, 3, 20, 12, 0, tzinfo=timezone.utc)
            outcome = await h.service.propose(
                "s1",
                "revisar el horno el 29 de marzo a las 2 y media de la "
                "madrugada",
            )
            assert outcome.stage == "question"
            assert outcome.question is ProposalQuestion.DST_NONEXISTENT
        finally:
            await h.db.close()

    async def test_monthly_preview_shows_policy(self, tmp_path: Path) -> None:
        h = await make_harness(tmp_path)
        try:
            outcome = await h.service.propose(
                "s1", "pagar la renta cada mes el día 31 a las 10 am"
            )
            assert outcome.stage == "preview"
            preview = "\n".join(outcome.preview_lines)
            assert "Política mensual" in preview
            assert "último día del mes" in preview
            assert "Cambio de horario (DST)" in preview
        finally:
            await h.db.close()

    async def test_toast_privacy_warning_when_visible(
        self, tmp_path: Path
    ) -> None:
        h = await make_harness(tmp_path, show_toast_content=True)
        try:
            outcome = await h.service.propose(
                "s1", "cita médica mañana a las 4 pm"
            )
            preview = "\n".join(outcome.preview_lines)
            assert "SERÁ VISIBLE" in preview
        finally:
            await h.db.close()


class TestDirectOperations:
    async def test_cancel_with_evidence(self, tmp_path: Path) -> None:
        h = await make_harness(tmp_path)
        try:
            reminder_id = await create_confirmed(h)
            evidence = await h.service.cancel(reminder_id)
            assert evidence.action_kind.value == "reminder_cancelled"
            view = await h.service.get_view(reminder_id)
            assert view.status == "cancelled"
            with pytest.raises(InvalidTransitionError):
                await h.service.cancel(reminder_id)
        finally:
            await h.db.close()

    async def test_complete_and_snooze_flow(self, tmp_path: Path) -> None:
        from asuna.storage.repos.reminders import ReminderEventRow

        h = await make_harness(tmp_path)
        try:
            reminder_id = await create_confirmed(h)
            # Simula que ya fue notificado (estado delivered).
            await h.reminders.transition(
                reminder_id,
                ("scheduled",),
                {"status": "delivered", "updated_at": h.clock()},
                ReminderEventRow(
                    reminder_id=reminder_id,
                    event_kind=ReminderEventKind.NOTIFICATION_SUBMITTED.value,
                    occurrence_utc=h.clock(),
                    occurred_at=h.clock(),
                ),
            )
            snooze = await h.service.snooze(reminder_id, 15)
            assert snooze.action_kind.value == "reminder_snoozed"
            view = await h.service.get_view(reminder_id)
            assert view.status == "scheduled"
            assert view.next_fire_utc == h.clock() + timedelta(minutes=15)
            # Posponer de nuevo exige que vuelva a sonar.
            with pytest.raises(InvalidTransitionError):
                await h.service.snooze(reminder_id, 5)
            evidence = await h.service.complete(reminder_id)
            assert evidence.action_kind.value == "reminder_completed"
        finally:
            await h.db.close()

    async def test_edit_replaces_with_trace(self, tmp_path: Path) -> None:
        h = await make_harness(tmp_path)
        try:
            old_id = await create_confirmed(h)
            with pytest.raises(ProposalIncompleteError):
                await h.service.edit_preview(old_id, "mejor pasado mañana")
            lines = await h.service.edit_preview(
                old_id, "llamar al dentista pasado mañana a las 9 am"
            )
            assert any("Editar recordatorio" in line for line in lines)
            evidence = await h.service.edit_apply(
                old_id, "llamar al dentista pasado mañana a las 9 am"
            )
            assert evidence.action_kind.value == "reminder_edited"
            new_id = evidence.action_id
            assert new_id != old_id
            old_view = await h.service.get_view(old_id)
            assert old_view.status == "cancelled"
            new_view = await h.service.get_view(new_id)
            assert new_view.status == "scheduled"
            old_events = [
                e.event_kind for e in await h.service.history(old_id)
            ]
            assert "edited" in old_events
        finally:
            await h.db.close()

    async def test_views_hide_content_in_repr(self, tmp_path: Path) -> None:
        h = await make_harness(tmp_path)
        try:
            reminder_id = await create_confirmed(h)
            view = await h.service.get_view(reminder_id)
            assert TRAP == view.content  # el contenido sí vive en memoria
            assert TRAP not in repr(view) + str(view)
            listing = await h.service.list_reminders()
            assert TRAP not in repr(listing)
        finally:
            await h.db.close()
