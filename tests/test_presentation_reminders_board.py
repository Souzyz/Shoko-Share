"""C7.2 — Tablero de Recordatorios y comandos estructurados de la fachada.

Reutiliza el harness `make` de test_presentation_facade (misma base temporal,
cifrado real, reloj inyectado). Sin red ni tráfico real.
"""

from __future__ import annotations

from datetime import date, time, timedelta
from pathlib import Path

from asuna.interfaces.presentation.dtos import (
    ConfirmCardDTO,
    ReminderPreviewDTO,
    ReminderQuestionDTO,
    ReminderQuestionKind,
    ReminderRecurrenceKind,
    StructuredReminderDraft,
)
from asuna.interfaces.presentation.refs import ReminderRef
from asuna.interfaces.presentation.results import CommandStatus
from asuna.security.crypto import FieldCrypto
from asuna.storage.repos.reminders import (
    ReminderEventRow,
    ReminderRow,
    RemindersRepo,
)

from test_presentation_facade import KEY, NOW, TZ, make


async def _insert_reminder(
    db, rid, status, next_fire, updated_at=NOW, kind="once"
):  # noqa: ANN001
    crypto = FieldCrypto(KEY)
    row = ReminderRow(
        id=rid,
        content_ciphertext=crypto.encrypt(f"CONTENIDO-{rid}".encode("utf-8")),
        timezone=TZ,
        local_time="2026-07-21 12:00",
        recurrence_kind=kind,
        next_fire_utc=next_fire,
        status=status,
        idempotency_key=f"k:{rid}",
        created_at=NOW,
        updated_at=updated_at,
    )
    await RemindersRepo(db).insert(
        row,
        ReminderEventRow(
            reminder_id=rid, event_kind="confirmed", occurred_at=NOW
        ),
    )


def _ids(cards) -> set[str]:  # noqa: ANN001
    return {c.reminder_id for c in cards}


class TestRemindersBoard:
    async def test_groups_by_time_and_state(self, tmp_path: Path) -> None:
        db, facade, *_ = await make(tmp_path)
        try:
            await _insert_reminder(db, "d1", "delivered", None)
            await _insert_reminder(db, "h1", "scheduled", NOW + timedelta(hours=2))
            await _insert_reminder(db, "p1", "scheduled", NOW + timedelta(days=2))
            await _insert_reminder(db, "a1", "scheduled", NOW - timedelta(hours=1))
            await _insert_reminder(db, "c1", "claimed", NOW - timedelta(hours=1))
            board = await facade.get_reminders_board()
            assert _ids(board.pendientes) == {"d1", "a1", "c1"}
            assert _ids(board.hoy) == {"h1"}
            assert _ids(board.proximos) == {"p1"}
        finally:
            await db.close()

    async def test_delivered_flags_and_claimed_no_actions(
        self, tmp_path: Path
    ) -> None:
        db, facade, *_ = await make(tmp_path)
        try:
            await _insert_reminder(db, "d1", "delivered", None)
            await _insert_reminder(db, "c1", "claimed", NOW - timedelta(hours=1))
            board = await facade.get_reminders_board()
            cards = {c.reminder_id: c for c in board.pendientes}
            d = cards["d1"]
            assert d.estado == "delivered"
            assert d.puede_completar and d.puede_posponer and d.puede_cancelar
            assert d.atrasado is True and d.procesando is False
            c = cards["c1"]
            assert c.procesando is True
            assert not c.puede_completar and not c.puede_posponer
            assert not c.puede_cancelar and not c.puede_editar
        finally:
            await db.close()

    async def test_history_total_beyond_50(self, tmp_path: Path) -> None:
        db, facade, *_ = await make(tmp_path)
        try:
            for i in range(52):
                await _insert_reminder(
                    db, f"t{i:02d}", "cancelled", None,
                    updated_at=NOW + timedelta(minutes=i),
                )
            board = await facade.get_reminders_board()
            assert len(board.historial) == 50  # descifra a lo sumo 50
            assert board.historial_total == 52  # conteo real (SQL, sin descifrar)
            assert board.historial[0].reminder_id == "t51"  # más reciente primero
        finally:
            await db.close()

    async def test_card_repr_hides_content(self, tmp_path: Path) -> None:
        db, facade, *_ = await make(tmp_path)
        try:
            await _insert_reminder(db, "d1", "delivered", None)
            board = await facade.get_reminders_board()
            assert "CONTENIDO-d1" not in repr(board.pendientes[0])
            assert "CONTENIDO-d1" not in repr(board)
        finally:
            await db.close()


class TestReminderStructuredCommands:
    def _once(self, **kw) -> StructuredReminderDraft:  # noqa: ANN003
        base = dict(
            contenido="Pagar la renta",
            recurrencia=ReminderRecurrenceKind.ONCE,
            fecha=date(2026, 7, 22),  # mañana (NOW es 21 local)
            hora=time(9, 0),
        )
        base.update(kw)
        return StructuredReminderDraft(**base)

    def _daily(self, hora: time) -> StructuredReminderDraft:
        return StructuredReminderDraft(
            contenido="Tomar agua",
            recurrencia=ReminderRecurrenceKind.DAILY,
            hora=hora,
        )

    async def test_propose_confirmable_returns_card(self, tmp_path: Path) -> None:
        db, facade, *_ = await make(tmp_path)
        try:
            out = await facade.propose_reminder("reminders-ui", self._once())
            assert isinstance(out, ConfirmCardDTO)
            assert out.ref.capability_kind == "reminder"
            assert await facade.get_pending_confirmation("reminders-ui") is not None
        finally:
            await db.close()

    async def test_propose_past_returns_question_without_persisting(
        self, tmp_path: Path
    ) -> None:
        db, facade, *_ = await make(tmp_path)
        try:
            out = await facade.propose_reminder(
                "reminders-ui", self._once(fecha=date(2026, 7, 20))
            )
            assert isinstance(out, ReminderQuestionDTO)
            assert out.motivo == ReminderQuestionKind.PAST_DATETIME
            assert await facade.get_pending_confirmation("reminders-ui") is None
        finally:
            await db.close()

    async def test_apply_edit_versioned(self, tmp_path: Path) -> None:
        db, facade, mem, rem, session, clock = await make(tmp_path)
        try:
            await facade.propose_reminder("reminders-ui", self._daily(time(9, 0)))
            card = await facade.get_pending_confirmation("reminders-ui")
            await facade.confirm_pending_action(card.ref)
            view = (await rem.list_reminders())[0]
            good = ReminderRef(
                reminder_id=view.id, row_version=view.row_version,
                expected_status="scheduled",
            )
            preview = await facade.preview_edit(good, self._daily(time(20, 0)))
            assert isinstance(preview, ReminderPreviewDTO)
            assert await facade.apply_edit(
                good, self._daily(time(20, 0))
            ) is CommandStatus.OK
            # La misma referencia (versión vieja) ya no reemplaza.
            assert await facade.apply_edit(
                good, self._daily(time(7, 0))
            ) in (CommandStatus.STALE, CommandStatus.GONE)
        finally:
            await db.close()

    async def test_closing_blocks_structured_commands(
        self, tmp_path: Path
    ) -> None:
        db, facade, *_ = await make(tmp_path)
        try:
            facade.begin_closing()
            assert await facade.propose_reminder("reminders-ui", self._once()) is None
            ref = ReminderRef(
                reminder_id="x", row_version=0, expected_status="scheduled"
            )
            assert await facade.apply_edit(
                ref, self._once()
            ) is CommandStatus.UNAVAILABLE
        finally:
            await db.close()
