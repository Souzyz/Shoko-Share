"""C9.6 — Composición de Estado: `ensure_status` idempotente, vista real en
el índice 2 del QStackedWidget, despacho de visibilidad a las TRES
superficies, cierre coordinado a cuatro controladores y brasa intacta."""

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
    ensure_status,
)
from asuna.interfaces.desktop.controllers.status import (  # noqa: E402
    snapshot_de,
)
from asuna.interfaces.presentation.dtos import (  # noqa: E402
    BudgetDTO,
    ProviderStatusDTO,
    StatusDTO,
)
from asuna.interfaces.presentation.events import EventBus  # noqa: E402


def dto() -> StatusDTO:
    return StatusDTO(
        proveedor=ProviderStatusDTO(
            proveedor="nube", disponibilidad="disponible"
        ),
        presupuesto=BudgetDTO(
            estado="permitido", dia="2026-07-22", mes="2026-07",
            gastado_dia_mxn="4.2", limite_dia_mxn="30",
            gastado_mes_mxn="58.7", limite_mes_mxn="300",
        ),
        cifrado_protegido=True, runtime_local="no_disponible",
        zona_horaria="America/Mexico_City",
        consultado_iso="2026-07-22T18:00:00+00:00",
    )


class FakeFacadeMin:
    def __init__(self) -> None:
        self._events = EventBus()
        self.status_calls = 0

    @property
    def events(self) -> EventBus:
        return self._events

    async def get_status(self) -> StatusDTO:
        self.status_calls += 1
        return dto()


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


class RecorderController:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def on_shown(self) -> None:
        self.calls.append("on_shown")

    def on_hidden(self) -> None:
        self.calls.append("on_hidden")


class TestEnsureStatus:
    async def test_idempotente_y_arranca_oculto(self, qtbot) -> None:
        from asuna.interfaces.desktop.views.status import StatusView

        view = StatusView()
        qtbot.addWidget(view)
        facade = FakeFacadeMin()
        tr = Tracker()
        state: dict[str, object] = {}
        c1 = ensure_status(state, view=view, facade=facade, spawn=tr.spawn)
        c2 = ensure_status(state, view=view, facade=facade, spawn=tr.spawn)
        assert c1 is c2
        await _drain(tr)
        assert facade.status_calls == 0  # oculto: sin consulta
        c1.on_shown()
        await _drain(tr)
        assert facade.status_calls == 1  # primera visita: una carga
        await c1.aclose()


class TestVisibilityDispatchTres:
    def _state(self):  # noqa: ANN202
        rem, mem, est = (
            RecorderController(), RecorderController(), RecorderController()
        )
        return (
            {"reminders": rem, "memory": mem, "status": est}, rem, mem, est
        )

    def test_estado_area_muestra_solo_estado(self) -> None:
        state, rem, mem, est = self._state()
        dispatch_area_changed(state, "estado")
        assert est.calls == ["on_shown"]
        assert rem.calls == ["on_hidden"] and mem.calls == ["on_hidden"]

    def test_window_hidden_oculta_las_tres(self) -> None:
        state, rem, mem, est = self._state()
        dispatch_window_hidden(state)
        assert (
            rem.calls == ["on_hidden"]
            and mem.calls == ["on_hidden"]
            and est.calls == ["on_hidden"]
        )

    def test_window_shown_solo_estado_activo(self) -> None:
        state, rem, mem, est = self._state()
        dispatch_window_shown(state, "estado")
        assert est.calls == ["on_shown"]
        assert rem.calls == [] and mem.calls == []

    def test_registro_despacha_cada_controlador_una_vez(self) -> None:
        state = {slot: RecorderController() for _, slot in SURFACE_AREAS}
        assert len(state) == len(SURFACE_AREAS)  # ningún slot duplicado
        dispatch_area_changed(state, "hoy")
        for slot, controller in state.items():
            assert controller.calls == ["on_shown" if slot in ("routine", "agenda") else "on_hidden"]
        dispatch_area_changed(state, "conversacion")
        for slot, controller in state.items():
            assert controller.calls[-1] == ("on_shown" if slot == "notes" else "on_hidden")


class TestMainWindowEstado:
    def test_indice_2_vista_real_y_show(self, qtbot) -> None:
        from asuna.interfaces.desktop.main_window import MainWindow
        from asuna.interfaces.desktop.views.status import StatusView

        window = MainWindow()
        qtbot.addWidget(window)
        assert isinstance(window.estado, StatusView)
        assert window._content.widget(2) is window.estado
        # Los índices previos permanecen byte a byte.
        assert window._area_index == {
            "hoy": 0, "conversacion": 1, "recordatorios": 3,
            "memoria": 4, "estado": 2,
        }
        window.show_estado(snapshot_de(dto()))
        assert window.current_area() == "estado"
        assert window._content.currentIndex() == 2

    def test_navegar_a_estado_no_cambia_brasa(self, qtbot) -> None:
        from asuna.interfaces.desktop.main_window import MainWindow

        window = MainWindow()
        qtbot.addWidget(window)
        window.set_ember("sin_conexion")
        window.show_estado(snapshot_de(dto()))
        assert window.rail.ember._state == "sin_conexion"  # intacta


class TestCierreCuatro:
    async def test_cuatro_controladores_todos_intentados(self) -> None:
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
            [
                Ctrl("status", fail=True), Ctrl("memory"),
                Ctrl("reminders"), Ctrl("conversation"),
            ],
            life, set(), asyncio.current_task(),
        )
        assert order == ["status", "memory", "reminders", "conversation"]
        assert life.shutdown_ran is True
