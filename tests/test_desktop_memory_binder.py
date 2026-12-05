"""C8.4: MemoryBinder, composición `ensure_memory`, despacho de visibilidad
multi-superficie con cableado ÚNICO, MainWindow (índice 4) y cierre a tres
controladores."""

from __future__ import annotations

import asyncio

import pytest

pytest.importorskip("PySide6")

from asuna.interfaces.desktop.app import (  # noqa: E402
    SURFACE_AREAS,
    close_ui_and_lifecycle,
    dispatch_area_changed,
    dispatch_window_hidden,
    dispatch_window_shown,
    ensure_memory,
    wire_visibility_once,
)
from asuna.interfaces.desktop.memory_binder import MemoryBinder  # noqa: E402
from asuna.interfaces.desktop.views.memory import MemoryView  # noqa: E402
from asuna.interfaces.presentation.dtos import MemoryInventoryPageDTO
from asuna.interfaces.presentation.events import EventBus  # noqa: E402


class RecorderController:
    """Controlador falso que registra llamadas de intención/visibilidad."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def __getattr__(self, name: str):
        def _record(*args):  # noqa: ANN002
            self.calls.append(name)

        return _record


class FakeFacadeMin:
    def __init__(self) -> None:
        self._events = EventBus()
        self.inventory_calls = 0

    @property
    def events(self) -> EventBus:
        return self._events

    async def get_memory_inventory(self, profile=None):  # noqa: ANN001
        self.inventory_calls += 1
        return ()

    async def get_memory_inventory_page(self, profile=None, cursor=None):  # noqa: ANN001
        self.inventory_calls += 1
        return MemoryInventoryPageDTO()


class Tracker:
    def __init__(self) -> None:
        self.tasks: list[asyncio.Task] = []

    def spawn(self, coro):  # noqa: ANN001
        task = asyncio.ensure_future(coro)
        self.tasks.append(task)
        return task


async def _drain(tr: Tracker, rounds: int = 10) -> None:
    for _ in range(rounds):
        await asyncio.sleep(0)


class TestBinder:
    def test_signals_wired_once(self, qtbot) -> None:
        view = MemoryView()
        qtbot.addWidget(view)
        ctrl = RecorderController()
        binder = MemoryBinder(view)
        binder.attach(ctrl)
        view.reveal_requested.emit("m1")
        view.confirm_access_requested.emit()
        view.preview_requested.emit("texto")
        view.confirm_requested.emit()
        view.begin_forget_requested.emit()
        view.reload_requested.emit()
        assert ctrl.calls == [
            "reveal", "confirm_access", "submit_preview", "confirm",
            "begin_forget", "refresh",
        ]

    def test_render_and_purge_isolated(self, qtbot) -> None:
        view = MemoryView()
        qtbot.addWidget(view)

        def boom(*_a):  # noqa: ANN002
            raise RuntimeError("boom")

        view.render = boom
        view.purge = boom
        binder = MemoryBinder(view)
        binder.render(object())  # no propaga
        binder.purge()           # no propaga


class TestEnsureMemory:
    async def test_idempotent_and_starts_hidden(self, qtbot) -> None:
        view = MemoryView()
        qtbot.addWidget(view)
        facade = FakeFacadeMin()
        tr = Tracker()
        state: dict[str, object] = {}
        c1 = ensure_memory(state, view=view, facade=facade, spawn=tr.spawn)
        c2 = ensure_memory(state, view=view, facade=facade, spawn=tr.spawn)
        assert c1 is c2
        await _drain(tr)
        assert facade.inventory_calls == 0  # oculto: sin consulta
        c1.on_shown()
        await _drain(tr)
        assert facade.inventory_calls == 1  # primera visita: una recarga


class TestVisibilityDispatch:
    def _state(self) -> tuple[dict, RecorderController, RecorderController]:
        rem = RecorderController()
        mem = RecorderController()
        return {"reminders": rem, "memory": mem}, rem, mem

    def test_area_changed_shows_only_target(self) -> None:
        state, rem, mem = self._state()
        dispatch_area_changed(state, "memoria")
        assert mem.calls == ["on_shown"]
        assert rem.calls == ["on_hidden"]

    def test_area_changed_to_neutral_hides_both(self) -> None:
        state, rem, mem = self._state()
        dispatch_area_changed(state, "hoy")
        assert rem.calls == ["on_hidden"] and mem.calls == ["on_hidden"]

    def test_window_hidden_hides_both(self) -> None:
        state, rem, mem = self._state()
        dispatch_window_hidden(state)
        assert rem.calls == ["on_hidden"] and mem.calls == ["on_hidden"]

    def test_window_shown_only_active_surface(self) -> None:
        state, rem, mem = self._state()
        dispatch_window_shown(state, "recordatorios")
        assert rem.calls == ["on_shown"] and mem.calls == []
        dispatch_window_shown(state, "hoy")
        assert rem.calls == ["on_shown"] and mem.calls == []  # nadie más

    def test_dispatch_tolerates_missing_controllers(self) -> None:
        dispatch_area_changed({}, "memoria")  # sin controladores: no-op
        dispatch_window_hidden({})
        dispatch_window_shown({}, "memoria")

    def test_surface_registry(self) -> None:
        assert SURFACE_AREAS == (
            ("conversacion", "notes"),
            ("hoy", "routine"),
            ("hoy", "agenda"),
            ("recordatorios", "reminders"),
            ("memoria", "memory"),
            ("estado", "status"),
        )


class TestWireOnce:
    def test_connects_exactly_once(self) -> None:
        state: dict[str, object] = {}
        count = {"n": 0}

        def connect() -> None:
            count["n"] += 1

        assert wire_visibility_once(state, (connect, connect)) is True
        assert count["n"] == 2
        # do_boot repetido: NO se duplican handlers.
        assert wire_visibility_once(state, (connect, connect)) is False
        assert count["n"] == 2


class TestMainWindowMemory:
    def test_memoria_index_and_show(self, qtbot) -> None:
        from asuna.interfaces.desktop.controllers.memory import (
            MemorySnapshot, MemoryState,
        )
        from asuna.interfaces.desktop.main_window import MainWindow

        window = MainWindow()
        qtbot.addWidget(window)
        assert window._area_index["memoria"] == 4
        assert window._area_index["recordatorios"] == 3  # intacto
        assert window._area_index["estado"] == 2         # vista real (C9)
        window.show_memory(MemorySnapshot(estado=MemoryState.READY))
        assert window.current_area() == "memoria"
        assert window._content.currentIndex() == 4

    def test_ctrl4_order_unchanged(self, qtbot) -> None:
        # El orden del riel/atajos sigue: hoy, conversacion, recordatorios,
        # memoria, estado (Ctrl+4 = memoria).
        from asuna.interfaces.desktop.widgets.nav_rail import AREAS

        keys = [a[0] for a in AREAS]
        assert keys == ["hoy", "conversacion", "recordatorios", "memoria"]


class TestCoordinatedClose:
    async def test_three_controllers_all_attempted(self) -> None:
        order: list[str] = []

        class Ctrl:
            def __init__(self, name: str, fail: bool = False) -> None:
                self._name = name
                self._fail = fail

            async def aclose(self) -> None:
                order.append(self._name)
                if self._fail:
                    raise RuntimeError("boom")

        class FakeLifecycle:
            def __init__(self) -> None:
                self.shutdown_ran = False

            async def shutdown(self) -> None:
                self.shutdown_ran = True

        life = FakeLifecycle()
        await close_ui_and_lifecycle(
            [Ctrl("memory", fail=True), Ctrl("reminders"), Ctrl("conversation")],
            life, set(), asyncio.current_task(),
        )
        # Todos se intentaron aunque el primero falló; el lifecycle cerró.
        assert order == ["memory", "reminders", "conversation"]
        assert life.shutdown_ran is True
