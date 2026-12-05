"""C7.3 — RemindersController (lógica pura, sin Qt).

Pruebas adversariales con fakes deterministas: carga, creación estructurada,
edición efímera versionada, confirmación, mutaciones de fila, concurrencia,
coalescing de eventos, purga/recarga, cierre y privacidad. Sin tráfico real.
"""

from __future__ import annotations

import asyncio
import collections
from datetime import date, time

from asuna.interfaces.desktop.controllers.reminders import (
    RemindersController,
    RemindersSnapshot,
    RemindersState,
)
from asuna.interfaces.presentation.dtos import (
    ConfirmCardDTO,
    ReminderCardDTO,
    ReminderPreviewDTO,
    ReminderQuestionDTO,
    ReminderQuestionKind,
    ReminderRecurrenceKind,
    RemindersBoardDTO,
    StructuredReminderDraft,
)
from asuna.interfaces.presentation.dtos import RemindersBoardPageDTO
from asuna.interfaces.presentation.events import EventBus, EventKind
from asuna.interfaces.presentation.refs import PendingActionRef, ReminderRef
from asuna.interfaces.presentation.results import CommandStatus
from asuna.interfaces.presentation.dtos import PendingActionResult


# --------------------------------------------------------------------------
# Builders y dobles
# --------------------------------------------------------------------------


def rcard(rid, estado="scheduled", **kw) -> ReminderCardDTO:
    base = dict(
        reminder_id=rid, row_version=1, contenido=f"CONTENIDO-{rid}",
        estado=estado, cuando="hoy · 17:00", recurrencia="una sola vez",
        puede_completar=(estado in ("scheduled", "delivered")),
        puede_posponer=(estado == "delivered"),
        puede_cancelar=(estado in ("scheduled", "delivered")),
        puede_editar=(estado in ("scheduled", "delivered")),
        atrasado=(estado == "delivered"),
        procesando=(estado == "claimed"),
    )
    base.update(kw)
    return ReminderCardDTO(**base)


def board(pendientes=(), hoy=(), proximos=(), historial=(), total=0):
    return RemindersBoardDTO(
        pendientes=tuple(pendientes), hoy=tuple(hoy), proximos=tuple(proximos),
        historial=tuple(historial), historial_total=total,
    )


def confirm_card() -> ConfirmCardDTO:
    return ConfirmCardDTO(
        ref=PendingActionRef(
            capability_kind="reminder", session_id="reminders-ui",
            action_id="a1", row_version=0, action_kind="create",
        ),
        lineas=("Operación: Crear recordatorio", "Contenido: «Pagar la renta»"),
    )


def question() -> ReminderQuestionDTO:
    return ReminderQuestionDTO(
        motivo=ReminderQuestionKind.PAST_DATETIME,
        texto="Esa fecha y hora ya pasaron; elige un momento futuro.",
    )


def preview_dto() -> ReminderPreviewDTO:
    return ReminderPreviewDTO(
        operacion="editar",
        lineas=("Operación: Editar recordatorio", "Contenido: «Nuevo»"),
        reminder_id="r1", expected_version=1,
    )


def draft(**kw) -> StructuredReminderDraft:
    base = dict(
        contenido="Pagar la renta", recurrencia=ReminderRecurrenceKind.ONCE,
        fecha=date(2026, 7, 23), hora=time(9, 0),
    )
    base.update(kw)
    return StructuredReminderDraft(**base)


def rref(rid="r1", version=1, estado="scheduled") -> ReminderRef:
    return ReminderRef(reminder_id=rid, row_version=version, expected_status=estado)


class FakeView:
    def __init__(self) -> None:
        self.snapshots: list[RemindersSnapshot] = []
        self.purges = 0

    def render(self, snapshot: RemindersSnapshot) -> None:
        self.snapshots.append(snapshot)

    def purge(self) -> None:
        self.purges += 1

    @property
    def last(self) -> RemindersSnapshot:
        return self.snapshots[-1]


class Tracker:
    def __init__(self) -> None:
        self.tasks: list[asyncio.Task] = []

    def spawn(self, coro):
        task = asyncio.ensure_future(coro)
        self.tasks.append(task)
        return task

    def all_done(self) -> bool:
        return all(t.done() for t in self.tasks)


class FakeFacade:
    def __init__(self) -> None:
        self._events = EventBus()
        self.board_value = board()
        self.propose_value = confirm_card()
        self.edit_draft_value = draft(recurrencia=ReminderRecurrenceKind.DAILY,
                                      fecha=None, hora=time(9, 0))
        self.preview_value = preview_dto()
        self.apply_value = CommandStatus.OK
        self.confirm_value = PendingActionResult(status=CommandStatus.OK)
        self.reject_value = PendingActionResult(status=CommandStatus.OK)
        self.complete_value = CommandStatus.OK
        self.cancel_value = CommandStatus.OK
        self.snooze_value = CommandStatus.OK
        self.calls = collections.Counter()
        # Gates.
        self.board_gate: asyncio.Event | None = None
        self.propose_gate: asyncio.Event | None = None
        # Errores.
        self.board_raises = False

    @property
    def events(self) -> EventBus:
        return self._events

    async def get_reminders_board(self):
        self.calls["board"] += 1
        if self.board_gate is not None:
            await self.board_gate.wait()
        if self.board_raises:
            raise RuntimeError("board boom")
        return self.board_value

    async def get_reminders_board_page(self, cursor=None):
        """Una sola página (sin cursor siguiente): el tablero completo."""
        board = await self.get_reminders_board()
        return RemindersBoardPageDTO(
            pendientes=board.pendientes, hoy=board.hoy, proximos=board.proximos,
            total_activos=(
                len(board.pendientes) + len(board.hoy) + len(board.proximos)
            ),
            totales=(len(board.pendientes), len(board.hoy), len(board.proximos)),
            cursor_siguiente=None,
            referencia_iso="2026-07-21T16:30:00Z",
            historial=board.historial, historial_total=board.historial_total,
        )

    async def propose_reminder(self, session_id, d):
        self.calls["propose"] += 1
        if self.propose_gate is not None:
            await self.propose_gate.wait()
        return self.propose_value

    async def get_reminder_draft(self, ref):
        self.calls["get_draft"] += 1
        return self.edit_draft_value

    async def preview_edit(self, ref, d):
        self.calls["preview_edit"] += 1
        return self.preview_value

    async def apply_edit(self, ref, d):
        self.calls["apply_edit"] += 1
        return self.apply_value

    async def confirm_pending_action(self, ref):
        self.calls["confirm"] += 1
        return self.confirm_value

    async def reject_pending_action(self, ref):
        self.calls["reject"] += 1
        return self.reject_value

    async def complete_reminder(self, ref):
        self.calls["complete"] += 1
        return self.complete_value

    async def cancel_reminder(self, ref):
        self.calls["cancel"] += 1
        return self.cancel_value

    async def snooze_reminder(self, ref, minutes):
        self.calls["snooze"] += 1
        return self.snooze_value


async def drain(tracker: Tracker) -> None:
    for _ in range(80):
        pending = [t for t in tracker.tasks if not t.done()]
        if not pending:
            return
        await asyncio.gather(*pending, return_exceptions=True)


def build(facade: FakeFacade, availability="disponible"):
    view = FakeView()
    tracker = Tracker()
    ctrl = RemindersController(
        facade, view, tracker.spawn, availability=availability
    )
    return ctrl, view, tracker


# --------------------------------------------------------------------------
# Carga
# --------------------------------------------------------------------------


class TestLoad:
    async def test_start_does_not_load(self) -> None:
        # La superficie arranca OCULTA: start no consulta ni renderiza.
        f = FakeFacade()
        f.board_value = board(hoy=[rcard("h1")])
        ctrl, view, tr = build(f)
        ctrl.start()
        await drain(tr)
        assert f.calls["board"] == 0
        assert view.snapshots == []  # ningún render antes de la primera visita

    async def test_on_shown_loads_once(self) -> None:
        f = FakeFacade()
        f.board_value = board(hoy=[rcard("h1")], total=0)
        ctrl, view, tr = build(f)
        ctrl.start()
        ctrl.on_shown()
        await drain(tr)
        assert f.calls["board"] == 1
        assert ctrl.state is RemindersState.READY
        assert len(view.last.hoy) == 1
        assert view.last.puede_crear is True

    async def test_load_error_shows_error_state(self) -> None:
        f = FakeFacade()
        f.board_raises = True
        ctrl, view, tr = build(f)
        ctrl.start()
        ctrl.on_shown()
        await drain(tr)
        assert ctrl.state is RemindersState.ERROR
        assert "No pude cargar" in view.last.aviso

    async def test_offline_still_functional(self) -> None:
        f = FakeFacade()
        f.board_value = board(hoy=[rcard("h1")])
        ctrl, view, tr = build(f, availability="sin_conexion")
        ctrl.start()
        ctrl.on_shown()
        await drain(tr)
        # La disponibilidad es cosmética: el tablero funciona y se puede crear.
        assert view.last.disponibilidad == "sin_conexion"
        assert view.last.puede_crear is True
        assert len(view.last.hoy) == 1


# --------------------------------------------------------------------------
# Creación estructurada
# --------------------------------------------------------------------------


class TestCreate:
    async def _ready(self):
        f = FakeFacade()
        ctrl, view, tr = build(f)
        ctrl.start()
        ctrl.on_shown()  # primera visita: carga el tablero
        await drain(tr)
        return f, ctrl, view, tr

    async def test_begin_create_opens_empty_editor(self) -> None:
        f, ctrl, view, tr = await self._ready()
        ctrl.begin_create()
        assert ctrl.state is RemindersState.EDITING
        assert view.last.editor is not None
        assert view.last.editor.modo == "crear"
        assert view.last.editor.contenido == ""

    async def test_preview_question_stays_in_editor_without_persist(self) -> None:
        f, ctrl, view, tr = await self._ready()
        f.propose_value = question()
        ctrl.begin_create()
        ctrl.submit_preview(draft())
        await drain(tr)
        assert ctrl.state is RemindersState.EDITING
        assert view.last.editor.aviso is not None
        assert view.last.confirmacion is None

    async def test_preview_confirmable_shows_preview(self) -> None:
        f, ctrl, view, tr = await self._ready()
        ctrl.begin_create()
        ctrl.submit_preview(draft())
        await drain(tr)
        assert ctrl.state is RemindersState.PENDING_CONFIRMATION
        assert view.last.confirmacion is not None
        assert view.last.confirmacion.operacion == "crear"

    async def test_confirm_ok_resets_and_refreshes(self) -> None:
        f, ctrl, view, tr = await self._ready()
        ctrl.begin_create()
        ctrl.submit_preview(draft())
        await drain(tr)
        before = f.calls["board"]
        ctrl.confirm()
        await drain(tr)
        assert ctrl.state is RemindersState.READY
        assert view.last.editor is None and view.last.confirmacion is None
        assert f.calls["confirm"] == 1
        assert f.calls["board"] > before  # refrescó una vez

    async def test_reject_reopens_editor_with_draft(self) -> None:
        f, ctrl, view, tr = await self._ready()
        ctrl.begin_create()
        ctrl.submit_preview(draft(contenido="Café"))
        await drain(tr)
        ctrl.reject()
        await drain(tr)
        assert ctrl.state is RemindersState.EDITING
        assert view.last.editor.contenido == "Café"  # borrador intacto
        assert f.calls["reject"] == 1

    async def test_cancel_editor_purges(self) -> None:
        f, ctrl, view, tr = await self._ready()
        ctrl.begin_create()
        ctrl.submit_preview(draft())
        await drain(tr)
        ctrl.cancel_editor()
        await drain(tr)
        assert ctrl.state is RemindersState.READY
        assert view.last.editor is None
        assert f.calls["reject"] == 1  # rechazó la propuesta viva


# --------------------------------------------------------------------------
# Edición efímera versionada
# --------------------------------------------------------------------------


class TestEdit:
    async def _ready(self):
        f = FakeFacade()
        ctrl, view, tr = build(f)
        ctrl.start()
        ctrl.on_shown()  # primera visita: carga el tablero
        await drain(tr)
        return f, ctrl, view, tr

    async def test_begin_edit_prefills(self) -> None:
        f, ctrl, view, tr = await self._ready()
        ctrl.begin_edit(rref())
        await drain(tr)
        assert ctrl.state is RemindersState.EDITING
        assert view.last.editor.modo == "editar"
        assert f.calls["get_draft"] == 1

    async def test_edit_confirm_ok(self) -> None:
        f, ctrl, view, tr = await self._ready()
        ctrl.begin_edit(rref())
        await drain(tr)
        ctrl.submit_preview(draft())
        await drain(tr)
        assert ctrl.state is RemindersState.PENDING_CONFIRMATION
        ctrl.confirm()
        await drain(tr)
        assert ctrl.state is RemindersState.READY
        assert f.calls["apply_edit"] == 1

    async def test_edit_confirm_stale_shows_serene_notice(self) -> None:
        f, ctrl, view, tr = await self._ready()
        f.apply_value = CommandStatus.STALE
        ctrl.begin_edit(rref())
        await drain(tr)
        ctrl.submit_preview(draft())
        await drain(tr)
        ctrl.confirm()
        await drain(tr)
        assert ctrl.state is RemindersState.READY
        assert "cambió mientras lo editabas" in view.last.aviso

    async def test_begin_edit_gone_refreshes(self) -> None:
        f, ctrl, view, tr = await self._ready()
        f.edit_draft_value = None  # ya no existe
        ctrl.begin_edit(rref())
        await drain(tr)
        assert ctrl.state is RemindersState.READY
        assert "ya no está" in view.last.aviso


# --------------------------------------------------------------------------
# Mutaciones de fila
# --------------------------------------------------------------------------


class TestRowOps:
    async def _ready(self):
        f = FakeFacade()
        f.board_value = board(pendientes=[rcard("d1", "delivered")])
        ctrl, view, tr = build(f)
        ctrl.start()
        ctrl.on_shown()  # primera visita: carga el tablero
        await drain(tr)
        return f, ctrl, view, tr

    async def test_complete_ok_refreshes(self) -> None:
        f, ctrl, view, tr = await self._ready()
        before = f.calls["board"]
        ctrl.complete(rref("d1", estado="delivered"))
        await drain(tr)
        assert f.calls["complete"] == 1
        assert f.calls["board"] > before

    async def test_row_op_stale_notice(self) -> None:
        f, ctrl, view, tr = await self._ready()
        f.cancel_value = CommandStatus.STALE
        ctrl.cancel_reminder(rref("d1", estado="delivered"))
        await drain(tr)
        assert "acaba de cambiar" in view.last.aviso

    async def test_snooze_passes_minutes(self) -> None:
        f, ctrl, view, tr = await self._ready()
        ctrl.snooze(rref("d1", estado="delivered"), 30)
        await drain(tr)
        assert f.calls["snooze"] == 1


# --------------------------------------------------------------------------
# Concurrencia, eventos, purga, cierre
# --------------------------------------------------------------------------


class TestConcurrency:
    async def _shown(self, f):  # noqa: ANN001
        ctrl, view, tr = build(f)
        ctrl.start()
        ctrl.on_shown()
        await drain(tr)
        return ctrl, view, tr

    async def test_double_submit_blocked(self) -> None:
        f = FakeFacade()
        f.propose_gate = asyncio.Event()
        ctrl, view, tr = await self._shown(f)
        ctrl.begin_create()
        ctrl.submit_preview(draft())  # queda en vuelo (gate cerrado)
        ctrl.submit_preview(draft())  # bloqueado por `ocupado`
        f.propose_gate.set()
        await drain(tr)
        assert f.calls["propose"] == 1  # un solo envío global

    async def test_event_triggers_refresh(self) -> None:
        f = FakeFacade()
        ctrl, view, tr = await self._shown(f)
        before = f.calls["board"]
        f.events.emit(EventKind.REMINDERS_CHANGED)
        await drain(tr)
        assert f.calls["board"] == before + 1

    async def test_refresh_during_edit_keeps_draft(self) -> None:
        f = FakeFacade()
        ctrl, view, tr = await self._shown(f)
        ctrl.begin_create()
        ctrl.submit_preview(draft(contenido="Cita médica"))
        await drain(tr)  # ahora en PENDING_CONFIRMATION
        f.events.emit(EventKind.REMINDERS_CHANGED)
        await drain(tr)
        # El tablero se refresca por debajo; la confirmación/borrador siguen.
        assert ctrl.state is RemindersState.PENDING_CONFIRMATION
        assert view.last.confirmacion is not None

    async def test_availability_event_is_cosmetic(self) -> None:
        f = FakeFacade()
        ctrl, view, tr = await self._shown(f)
        f.events.emit(EventKind.PROVIDER_AVAILABILITY_CHANGED, "sin_conexion")
        assert view.last.disponibilidad == "sin_conexion"
        assert view.last.puede_crear is True  # sigue funcional

    async def test_aclose_cancels_and_is_reentrant(self) -> None:
        f = FakeFacade()
        f.board_gate = asyncio.Event()  # deja una carga en vuelo
        ctrl, view, tr = build(f)
        ctrl.start()
        ctrl.on_shown()  # dispara la carga con gate cerrado (en vuelo)
        await ctrl.aclose()
        assert ctrl.state is RemindersState.CLOSED
        assert tr.all_done()  # sin tareas huérfanas
        await ctrl.aclose()  # reentrante
        assert ctrl.state is RemindersState.CLOSED

    async def test_event_after_close_ignored(self) -> None:
        f = FakeFacade()
        ctrl, view, tr = await self._shown(f)
        await ctrl.aclose()
        before = f.calls["board"]
        f.events.emit(EventKind.REMINDERS_CHANGED)
        await drain(tr)
        assert f.calls["board"] == before  # ningún refresco tras cerrar


# --------------------------------------------------------------------------
# Visibilidad y privacidad al ocultar (COMMIT 1)
# --------------------------------------------------------------------------


class TestVisibility:
    async def _shown(self, f):  # noqa: ANN001
        ctrl, view, tr = build(f)
        ctrl.start()
        ctrl.on_shown()
        await drain(tr)
        return ctrl, view, tr

    async def test_hidden_during_blocked_load_does_not_reappear(self) -> None:
        f = FakeFacade()
        f.board_value = board(hoy=[rcard("h1")])
        f.board_gate = asyncio.Event()  # la carga queda bloqueada
        ctrl, view, tr = build(f)
        ctrl.start()
        ctrl.on_shown()          # dispara la carga (bloqueada)
        ctrl.on_hidden()         # oculta antes de que termine
        f.board_gate.set()       # libera la carga tardía
        await drain(tr)
        # La carga tardía NO repuebla el board oculto ni renderiza contenido.
        assert ctrl._board is None
        assert view.purges >= 1
        no_content = [s for s in view.snapshots if s.hoy]
        assert no_content == []  # nunca se pintó contenido

    async def test_hidden_during_row_op_completes_without_render(self) -> None:
        f = FakeFacade()
        f.board_value = board(pendientes=[rcard("d1", "delivered")])
        ctrl, view, tr = await self._shown(f)
        renders_before = len(view.snapshots)
        boards_before = f.calls["board"]
        ctrl.complete(rref("d1", estado="delivered"))  # mutación en vuelo
        ctrl.on_hidden()                                # oculta durante la op
        await drain(tr)
        assert f.calls["complete"] == 1                 # concluyó en almacenamiento
        # Pero NO recargó ni renderizó su resultado mientras está oculta.
        assert f.calls["board"] == boards_before        # sin recarga oculta
        assert ctrl._board is None

    async def test_scheduler_event_while_hidden_is_ignored(self) -> None:
        f = FakeFacade()
        ctrl, view, tr = await self._shown(f)
        ctrl.on_hidden()
        before = f.calls["board"]
        f.events.emit(EventKind.REMINDERS_CHANGED)
        await drain(tr)
        assert f.calls["board"] == before  # cero consulta oculta

    async def test_on_hidden_purges_and_on_shown_reloads(self) -> None:
        f = FakeFacade()
        f.board_value = board(hoy=[rcard("h1")])
        ctrl, view, tr = await self._shown(f)
        ctrl.begin_create()
        ctrl.on_hidden()
        assert view.purges >= 1            # scrub Qt solicitado
        assert ctrl._board is None         # board purgado
        before = f.calls["board"]
        ctrl.on_shown()
        await drain(tr)
        assert f.calls["board"] == before + 1  # exactamente una recarga
        assert len(view.last.hoy) == 1     # recargado desde almacenamiento

    async def test_visit_starts_calm_history_collapsed(self) -> None:
        f = FakeFacade()
        ctrl, view, tr = await self._shown(f)
        ctrl.toggle_history()
        assert ctrl._show_history is True
        ctrl.on_hidden()
        # Cada nueva visita empieza tranquila: historial colapsado.
        assert ctrl._show_history is False

    async def test_hide_then_immediate_show_reloads(self) -> None:
        """Carrera hide→show inmediato: la carga cancelada (generación vieja) no
        bloquea la visita nueva, sin depender de que su CancelledError procese
        primero."""
        f = FakeFacade()
        f.board_value = board(hoy=[rcard("h1")])
        f.board_gate = asyncio.Event()
        ctrl, view, tr = build(f)
        ctrl.start()
        ctrl.on_shown()
        await asyncio.sleep(0)   # la carga alcanza el await (dueña de su gen)
        assert f.calls["board"] == 1
        ctrl.on_hidden()         # cancela la lectura en vuelo
        ctrl.on_shown()          # ANTES de que la cancelación procese
        f.board_gate.set()
        await drain(tr)
        assert f.calls["board"] == 2        # exactamente una carga nueva
        assert len(view.last.hoy) == 1      # board visible
        assert tr.all_done()                # sin tareas huérfanas
        assert ctrl._refresh_pending is False

    async def test_on_shown_idempotent_same_tick(self) -> None:
        f = FakeFacade()
        ctrl, view, tr = build(f)
        ctrl.start()
        ctrl.on_shown()
        ctrl.on_shown()          # mismo tick: no-op
        await drain(tr)
        assert f.calls["board"] == 1
        assert ctrl._refresh_pending is False

    async def test_on_shown_idempotent_with_load_started(self) -> None:
        f = FakeFacade()
        f.board_gate = asyncio.Event()
        ctrl, view, tr = build(f)
        ctrl.start()
        ctrl.on_shown()
        await asyncio.sleep(0)   # la primera carga ya está iniciada
        ctrl.on_shown()          # shown→shown: no-op (sin refresh_pending)
        f.board_gate.set()
        await drain(tr)
        assert f.calls["board"] == 1
        assert ctrl._refresh_pending is False

    async def test_hidden_blocks_all_entry_points(self) -> None:
        """Arranca oculto: ninguna señal de UI consulta, descifra ni muta."""
        f = FakeFacade()
        ctrl, view, tr = build(f)
        ctrl.start()             # oculto (Desktop inicia en Hoy)
        ctrl.toggle_history()
        ctrl.begin_create()
        ctrl.begin_edit(rref("d1"))
        ctrl.submit_preview(draft())
        ctrl.confirm()
        ctrl.reject()
        ctrl.cancel_editor()
        ctrl.complete(rref("d1"))
        ctrl.cancel_reminder(rref("d1"))
        ctrl.snooze(rref("d1", estado="delivered"), 10)
        ctrl.refresh()
        await drain(tr)
        assert sum(f.calls.values()) == 0   # cero llamadas a la fachada
        assert view.snapshots == []         # cero renders ocultos

    async def test_queued_signals_after_hidden_zero_calls(self) -> None:
        f = FakeFacade()
        f.board_value = board(pendientes=[rcard("d1", "delivered")])
        ctrl, view, tr = await self._shown(f)
        ctrl.on_hidden()
        before = dict(f.calls)
        ctrl.begin_edit(rref("d1"))     # señales encoladas llegando ya oculta
        ctrl.complete(rref("d1", estado="delivered"))
        ctrl.toggle_history()
        ctrl.refresh()
        await drain(tr)
        assert dict(f.calls) == before  # cero get_reminder_draft ni mutaciones


# --------------------------------------------------------------------------
# Privacidad
# --------------------------------------------------------------------------


class TestPrivacy:
    async def test_snapshot_and_views_redact_content(self) -> None:
        f = FakeFacade()
        f.board_value = board(pendientes=[rcard("d1", "delivered")])
        ctrl, view, tr = build(f)
        ctrl.start()
        ctrl.on_shown()
        await drain(tr)
        snap = view.last
        assert "CONTENIDO-d1" not in repr(snap)
        assert "CONTENIDO-d1" not in repr(snap.pendientes[0])
        assert "CONTENIDO-d1" not in str(snap)
