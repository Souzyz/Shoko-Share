"""C7.4 — Binder, composición y cierre coordinado de Recordatorios.

El binder y la composición se prueban sin Qt (fakes con señales-stub); un smoke
con la vista Qt real verifica que los snapshots se pinten sin reventar.
"""

from __future__ import annotations

import asyncio
import collections

import pytest

from asuna.interfaces.desktop.app import (
    close_ui_and_lifecycle,
    ensure_reminders,
)
from asuna.interfaces.desktop.controllers.reminders import (
    ReminderEditorView,
    ReminderItemView,
    ReminderPreviewView,
    RemindersSnapshot,
    RemindersState,
)
from asuna.interfaces.desktop.reminders_binder import RemindersBinder
from asuna.interfaces.presentation.dtos import RemindersBoardPageDTO
from asuna.interfaces.presentation.events import EventBus
from asuna.interfaces.presentation.dtos import RemindersBoardDTO


# --------------------------------------------------------------------------
# Dobles sin Qt
# --------------------------------------------------------------------------


class StubSignal:
    def __init__(self) -> None:
        self.slots: list = []

    def connect(self, slot) -> None:  # noqa: ANN001
        self.slots.append(slot)

    def emit(self, *args) -> None:
        for slot in self.slots:
            slot(*args)


_SIGNALS = (
    "create_requested", "edit_requested", "complete_requested",
    "cancel_requested", "snooze_requested", "preview_requested",
    "confirm_requested", "reject_requested", "cancel_editor_requested",
    "toggle_history_requested", "reload_requested", "load_more_requested",
)


class FakeReminderView:
    def __init__(self) -> None:
        for name in _SIGNALS:
            setattr(self, name, StubSignal())
        self.snapshots: list = []
        self.raise_on_render = False

    def render(self, snapshot) -> None:  # noqa: ANN001
        if self.raise_on_render:
            raise RuntimeError("render boom")
        self.snapshots.append(snapshot)

    def purge(self) -> None:
        self.purges = getattr(self, "purges", 0) + 1


class FakeController:
    def __init__(self) -> None:
        self.calls = collections.Counter()
        self.args: list = []

    def begin_create(self) -> None:
        self.calls["begin_create"] += 1

    def begin_edit(self, ref) -> None:  # noqa: ANN001
        self.calls["begin_edit"] += 1
        self.args.append(ref)

    def complete(self, ref) -> None:  # noqa: ANN001
        self.calls["complete"] += 1

    def cancel_reminder(self, ref) -> None:  # noqa: ANN001
        self.calls["cancel_reminder"] += 1

    def snooze(self, ref, minutes) -> None:  # noqa: ANN001
        self.calls["snooze"] += 1
        self.args.append(minutes)

    def submit_preview(self, draft) -> None:  # noqa: ANN001
        self.calls["submit_preview"] += 1

    def confirm(self) -> None:
        self.calls["confirm"] += 1

    def reject(self) -> None:
        self.calls["reject"] += 1

    def cancel_editor(self) -> None:
        self.calls["cancel_editor"] += 1

    def toggle_history(self) -> None:
        self.calls["toggle_history"] += 1

    def refresh(self) -> None:
        self.calls["refresh"] += 1

    def load_more(self) -> None:
        self.calls["load_more"] += 1


def _snap(**kw) -> RemindersSnapshot:
    base = dict(estado=RemindersState.READY)
    base.update(kw)
    return RemindersSnapshot(**base)


# --------------------------------------------------------------------------
# Binder
# --------------------------------------------------------------------------


class TestBinder:
    def test_wires_all_signals_once(self) -> None:
        view = FakeReminderView()
        ctrl = FakeController()
        RemindersBinder(view).attach(ctrl)
        view.create_requested.emit()
        view.edit_requested.emit("ref")
        view.complete_requested.emit("ref")
        view.cancel_requested.emit("ref")
        view.snooze_requested.emit("ref", 30)
        view.preview_requested.emit("draft")
        view.confirm_requested.emit()
        view.reject_requested.emit()
        view.cancel_editor_requested.emit()
        view.toggle_history_requested.emit()
        view.reload_requested.emit()
        view.load_more_requested.emit()
        for name in (
            "begin_create", "begin_edit", "complete", "cancel_reminder",
            "snooze", "submit_preview", "confirm", "reject", "cancel_editor",
            "toggle_history", "refresh", "load_more",
        ):
            assert ctrl.calls[name] == 1, name
        assert ctrl.args[1] == 30  # snooze propaga los minutos

    def test_render_pushes_snapshot(self) -> None:
        view = FakeReminderView()
        binder = RemindersBinder(view)
        binder.render(_snap())
        assert len(view.snapshots) == 1

    def test_render_exception_isolated(self) -> None:
        view = FakeReminderView()
        view.raise_on_render = True
        binder = RemindersBinder(view)
        binder.render(_snap())  # no propaga

    def test_purge_forwards_to_view(self) -> None:
        view = FakeReminderView()
        binder = RemindersBinder(view)
        binder.purge()
        assert view.purges == 1


# --------------------------------------------------------------------------
# Composición y cierre
# --------------------------------------------------------------------------


class MiniFacade:
    def __init__(self) -> None:
        self._events = EventBus()
        self.board = RemindersBoardDTO()
        self.calls = collections.Counter()

    @property
    def events(self) -> EventBus:
        return self._events

    async def get_reminders_board(self):
        self.calls["board"] += 1
        return self.board

    async def get_reminders_board_page(self, cursor=None):
        self.calls["board"] += 1
        board = self.board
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


class Tracker:
    def __init__(self) -> None:
        self.tasks: list[asyncio.Task] = []

    def spawn(self, coro):
        task = asyncio.ensure_future(coro)
        self.tasks.append(task)
        return task


async def _drain(tracker: Tracker) -> None:
    for _ in range(40):
        pending = [t for t in tracker.tasks if not t.done()]
        if not pending:
            return
        await asyncio.gather(*pending, return_exceptions=True)


class TestComposition:
    async def test_ensure_reminders_idempotent(self) -> None:
        state: dict = {}
        facade = MiniFacade()
        tracker = Tracker()
        view = FakeReminderView()
        c1 = ensure_reminders(
            state, view=view, facade=facade, spawn=tracker.spawn,
            availability="disponible",
        )
        c2 = ensure_reminders(
            state, view=view, facade=facade, spawn=tracker.spawn,
            availability="disponible",
        )
        assert c1 is c2  # no se recrea
        # Arranca OCULTA: no carga hasta la primera visita.
        await _drain(tracker)
        assert facade.calls["board"] == 0
        c1.on_shown()
        await _drain(tracker)
        assert facade.calls["board"] >= 1  # cargó en la primera visita


class FakeLife:
    def __init__(self) -> None:
        self.shutdown_ran = False

    async def shutdown(self) -> None:
        self.shutdown_ran = True


class ClosableCtrl:
    def __init__(self, boom: bool = False) -> None:
        self.closed = False
        self.boom = boom

    async def aclose(self) -> None:
        self.closed = True
        if self.boom:
            raise RuntimeError("aclose boom")


class TestCoordinatedClose:
    async def test_closes_both_even_if_one_fails(self) -> None:
        a = ClosableCtrl(boom=True)   # Recordatorios revienta
        b = ClosableCtrl()            # Conversación
        life = FakeLife()
        await close_ui_and_lifecycle(
            [a, b], life, set(), asyncio.current_task()
        )
        assert a.closed and b.closed          # ambos intentados
        assert life.shutdown_ran is True      # lifecycle cerrado igual

    async def test_none_controllers_skipped(self) -> None:
        life = FakeLife()
        await close_ui_and_lifecycle(
            [None, None], life, set(), asyncio.current_task()
        )
        assert life.shutdown_ran is True


# --------------------------------------------------------------------------
# Smoke de la vista Qt real
# --------------------------------------------------------------------------


def _item(rid="r1", estado="scheduled", **kw) -> ReminderItemView:
    base = dict(
        reminder_id=rid, row_version=1, contenido=f"Contenido {rid}",
        cuando="hoy · 17:00", recurrencia="una sola vez", estado=estado,
        puede_completar=True, puede_cancelar=True, puede_editar=True,
    )
    base.update(kw)
    return ReminderItemView(**base)


class TestViewSmoke:
    def test_render_states_do_not_crash(self, qtbot) -> None:
        from asuna.interfaces.desktop.views.reminders import RemindersView

        view = RemindersView()
        qtbot.addWidget(view)
        # Lista poblada.
        view.render(_snap(
            pendientes=(_item("d1", "delivered", atrasado=True,
                              puede_posponer=True),),
            hoy=(_item("h1"),),
            proximos=(_item("p1"),),
            historial=(_item("t1", "completed", puede_completar=False,
                            puede_cancelar=False, puede_editar=False),),
            historial_total=1, mostrar_historial=True,
        ))
        # Vacío.
        view.render(_snap())
        # Editor.
        view.render(_snap(
            estado=RemindersState.EDITING,
            editor=ReminderEditorView(modo="crear", contenido="", recurrencia="once"),
        ))
        # Confirmación.
        view.render(_snap(
            estado=RemindersState.PENDING_CONFIRMATION,
            confirmacion=ReminderPreviewView(
                operacion="crear",
                lineas=("Operación: Crear recordatorio",
                        "Contenido: «Pagar la renta»"),
            ),
        ))
        # Error y offline.
        view.render(_snap(estado=RemindersState.ERROR, aviso="No pude cargar."))
        view.render(_snap(disponibilidad="sin_conexion", hoy=(_item("h1"),)))
        assert view is not None  # llegó hasta aquí sin excepción
