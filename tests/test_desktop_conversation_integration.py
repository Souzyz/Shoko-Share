"""C6.3 (commit 3) — Integración y robustez de la conversación Desktop.

De extremo a extremo con la vista Qt REAL + binder + controller + FakeFacade
(offscreen), y la composición/cierre de app.py (`ensure_conversation`,
`close_conversation_and_lifecycle`). Sin red, sin proveedores reales.
"""

from __future__ import annotations

import asyncio

import pytest

pytest.importorskip("PySide6")

from PySide6.QtCore import QEvent  # noqa: E402
from PySide6.QtGui import QTextDocument  # noqa: E402
from PySide6.QtWidgets import (  # noqa: E402
    QApplication,
    QLabel,
    QPushButton,
    QWidget,
)

from asuna.interfaces.desktop.app import (  # noqa: E402
    close_conversation_and_lifecycle,
    ensure_conversation,
)
from asuna.interfaces.desktop.controllers.conversation import (  # noqa: E402
    ConversationState,
)
from asuna.interfaces.desktop.views.conversation import (  # noqa: E402
    ConversationView,
    CuerpoDeTurno,
)

# Dobles deterministas reutilizados del test del controlador.
from test_desktop_conversation_controller import (  # noqa: E402
    FakeFacade,
    card,
    reply,
    sess,
    turn,
)


class _Sig:
    def __init__(self) -> None:
        self._subs: list = []

    def connect(self, fn) -> None:
        self._subs.append(fn)

    def emit(self, *args) -> None:
        for fn in list(self._subs):
            fn(*args)


class FakeSignalView:
    """Vista duck-typed (sin Qt) para probar composición/cierre."""

    def __init__(self) -> None:
        self.send_requested = _Sig()
        self.new_session_requested = _Sig()
        self.delete_session_requested = _Sig()
        self.session_selected = _Sig()
        self.confirm_requested = _Sig()
        self.reject_requested = _Sig()
        self.snapshots: list = []
        self.cleared = 0
        self.followed = 0

    def render(self, snapshot) -> None:
        self.snapshots.append(snapshot)

    def clear_input(self) -> None:
        self.cleared += 1

    def follow_latest_on_send(self) -> None:
        self.followed += 1


class FakeLifecycle:
    def __init__(self) -> None:
        self.tracked: list[asyncio.Task] = []
        self.shutdown_ran = False

    def track_chat_task(self, task) -> None:
        self.tracked.append(task)

    async def shutdown(self) -> None:
        self.shutdown_ran = True


def _chat_spawn(lifecycle: FakeLifecycle):
    def spawn(coro):
        task = asyncio.ensure_future(coro)
        lifecycle.track_chat_task(task)
        return task
    return spawn


async def _drain(lifecycle: FakeLifecycle) -> None:
    for _ in range(200):
        pending = [t for t in lifecycle.tracked if not t.done()]
        if not pending:
            return
        await asyncio.gather(*pending, return_exceptions=True)


def _labels(widget) -> str:
    # UI-3: el cuerpo de un turno ya no es un QLabel —un QLabel no parte
    # cadenas sin espacios y las recorta—, así que el texto visible del hilo
    # se recoge también de los cuerpos. Del cuerpo se lee lo que PINTA, no su
    # `text()`: ese devuelve el dato que se le entregó, y comprobar con él que
    # «el turno aparece en el hilo» dejaría la prueba verde con el hilo vacío.
    piezas = [lbl.text() for lbl in widget.findChildren(QLabel)]
    piezas += [c.toPlainText() for c in widget.findChildren(QWidget)
               if c.objectName() == "threadBody"]
    return " ".join(piezas)


# ---------------------------------------------------------------------------
# Composición y cierre (sin Qt)
# ---------------------------------------------------------------------------


class TestComposition:
    async def test_single_controller(self) -> None:
        facade = FakeFacade()
        facade.sessions = [sess("A")]
        life = FakeLifecycle()
        view = FakeSignalView()
        state: dict = {}
        c1 = ensure_conversation(
            state, view=view, facade=facade, availability="disponible",
            spawn=_chat_spawn(life), on_ember=lambda s: None, on_chip=lambda a: None,
        )
        c2 = ensure_conversation(
            state, view=view, facade=facade, availability="disponible",
            spawn=_chat_spawn(life), on_ember=lambda s: None, on_chip=lambda a: None,
        )
        assert c1 is c2  # un solo controlador
        await _drain(life)
        assert facade.calls["list"] == 1  # arrancó una sola vez

    async def test_tasks_registered_in_lifecycle(self) -> None:
        facade = FakeFacade()
        facade.sessions = [sess("A")]
        life = FakeLifecycle()
        view = FakeSignalView()
        ensure_conversation(
            {}, view=view, facade=facade, availability="disponible",
            spawn=_chat_spawn(life), on_ember=lambda s: None, on_chip=lambda a: None,
        )
        assert life.tracked  # el arranque pasó por track_chat_task
        await _drain(life)
        assert all(t.done() for t in life.tracked)

    async def test_close_during_send_no_orphans(self) -> None:
        facade = FakeFacade()
        facade.sessions = [sess("A")]
        facade.send_gate = asyncio.Event()
        life = FakeLifecycle()
        view = FakeSignalView()
        state: dict = {}
        controller = ensure_conversation(
            state, view=view, facade=facade, availability="disponible",
            spawn=_chat_spawn(life), on_ember=lambda s: None, on_chip=lambda a: None,
        )
        await _drain(life)
        view.send_requested.emit("hola")  # binder → controller.send (bloqueado)
        await asyncio.sleep(0)
        assert facade.calls["send"] == 1
        assert view.followed == 1
        await close_conversation_and_lifecycle(
            controller, life, set(life.tracked), asyncio.current_task()
        )
        assert controller.state is ConversationState.CLOSED
        assert all(t.done() for t in life.tracked)  # cero huérfanas
        assert life.shutdown_ran

    async def test_close_error_does_not_block_lifecycle(self) -> None:
        class BoomController:
            state = None

            async def aclose(self):
                raise RuntimeError("boom close")

        life = FakeLifecycle()
        await close_conversation_and_lifecycle(
            BoomController(), life, set(), asyncio.current_task()
        )
        # El error del controlador NO impide el shutdown del lifecycle.
        assert life.shutdown_ran is True


# ---------------------------------------------------------------------------
# Extremo a extremo con la vista Qt real
# ---------------------------------------------------------------------------


class TestBrasaCoherence:
    async def test_availability_event_updates_rail_and_today_brasa(
        self, qtbot
    ) -> None:
        from asuna.interfaces.desktop.fake_facade import today_empty
        from asuna.interfaces.desktop.main_window import MainWindow
        from asuna.interfaces.presentation.events import EventKind

        window = MainWindow()
        qtbot.addWidget(window)
        window.show_today(today_empty(), ember="serena")  # crea el bloque vacío
        facade = FakeFacade()
        facade.sessions = [sess("A")]
        life = FakeLifecycle()
        ensure_conversation(
            {}, view=window.conversation, facade=facade, availability="disponible",
            spawn=_chat_spawn(life), on_ember=window.set_ember,
            on_chip=lambda a: None,
        )
        await _drain(life)
        # Arranque disponible → riel y brasa de Hoy serenas.
        assert window.rail.ember._state == "serena"
        assert window.today._empty_ember._state == "serena"
        # Evento sin_conexion → AMBAS huecas (misma fuente de estado).
        facade.events.emit(
            EventKind.PROVIDER_AVAILABILITY_CHANGED, "sin_conexion"
        )
        assert window.rail.ember._state == "sin_conexion"
        assert window.today._empty_ember._state == "sin_conexion"
        # Evento disponible → ambas vuelven a serena.
        facade.events.emit(EventKind.PROVIDER_AVAILABILITY_CHANGED, "disponible")
        assert window.rail.ember._state == "serena"
        assert window.today._empty_ember._state == "serena"

    def test_later_today_render_keeps_availability(self, qtbot) -> None:
        """Un render posterior de Hoy SIN `ember` conserva la disponibilidad
        vigente (riel y Hoy); no revierte a serena. `set_ember` sigue siendo la
        única fuente de los cambios posteriores."""
        from asuna.interfaces.desktop.fake_facade import today_empty
        from asuna.interfaces.desktop.main_window import MainWindow

        window = MainWindow()
        qtbot.addWidget(window)
        # Hoy inicia serena de forma explícita.
        window.show_today(today_empty(), ember="serena")
        assert window.rail.ember._state == "serena"
        assert window.today._empty_ember._state == "serena"
        # Cambio de disponibilidad a sin_conexion (única fuente: set_ember).
        window.set_ember("sin_conexion")
        assert window.rail.ember._state == "sin_conexion"
        assert window.today._empty_ember._state == "sin_conexion"
        # Render posterior SIN ember: conserva sin_conexion en riel y en Hoy.
        window.show_today(today_empty())
        assert window.rail.ember._state == "sin_conexion"
        assert window.today._empty_ember._state == "sin_conexion"
        # Cambio posterior a serena + nuevo render sin ember: sigue coherente.
        window.set_ember("serena")
        window.show_today(today_empty())
        assert window.rail.ember._state == "serena"
        assert window.today._empty_ember._state == "serena"


class TestEndToEndQt:
    async def test_send_shows_persisted_turns(self, qtbot) -> None:
        view = ConversationView()
        qtbot.addWidget(view)
        facade = FakeFacade()
        facade.sessions = [sess("A")]
        life = FakeLifecycle()
        embers: list[str] = []
        controller = ensure_conversation(
            {}, view=view, facade=facade, availability="disponible",
            spawn=_chat_spawn(life), on_ember=embers.append,
            on_chip=lambda a: None,
        )
        await _drain(life)
        assert "Cuéntame." in _labels(view)  # estado vacío
        # El núcleo persistirá el intercambio.
        facade.send_replies = [reply(persistida=True)]
        facade.threads["A"] = [
            turn("user", "hola"), turn("assistant", "Claro, el usuario.")
        ]
        facade.sessions = [sess("A", turnos=2)]
        view._input.setPlainText("hola")
        view.send_requested.emit(view._input.toPlainText())
        assert view._input.toPlainText() == ""  # limpiado al aceptar
        await _drain(life)
        blob = _labels(view)
        assert "hola" in blob and "Claro, el usuario." in blob
        await controller.aclose()

    async def test_offline_updates_rail_and_banner(self, qtbot) -> None:
        view = ConversationView()
        qtbot.addWidget(view)
        facade = FakeFacade()
        facade.sessions = [sess("A")]
        facade.emit_availability_on_send = "sin_conexion"
        facade.send_replies = [
            reply(texto="No puedo conectar con el proveedor; ahora mismo no puedo conversar.", provider="core", persistida=False)
        ]
        life = FakeLifecycle()
        embers: list[str] = []
        controller = ensure_conversation(
            {}, view=view, facade=facade, availability="disponible",
            spawn=_chat_spawn(life), on_ember=embers.append,
            on_chip=lambda a: None,
        )
        await _drain(life)
        view.send_requested.emit("hola")
        await _drain(life)
        # El texto de la respuesta falsa llega al hilo; no prueba un banner.
        assert "no puedo conectar con el proveedor" in _labels(view).lower()
        assert embers[-1] == "sin_conexion"             # brasa del riel
        await controller.aclose()

    async def test_initial_offline_reaches_first_snapshot_and_rail(
        self, qtbot
    ) -> None:
        view = ConversationView()
        qtbot.addWidget(view)
        facade = FakeFacade()
        facade.sessions = [sess("A")]
        life = FakeLifecycle()
        embers: list[str] = []
        chips: list[str] = []
        controller = ensure_conversation(
            {}, view=view, facade=facade, availability="sin_conexion",
            spawn=_chat_spawn(life), on_ember=embers.append,
            on_chip=chips.append,
        )
        await _drain(life)
        # El primer chip/brasa/snapshot usan la disponibilidad REAL del boot.
        assert chips and chips[0] == "sin_conexion"
        assert embers[-1] == "sin_conexion"
        assert controller.state is ConversationState.PROVIDER_UNAVAILABLE
        assert "no puedo conectar con el proveedor" in _labels(view).lower()  # banner
        await controller.aclose()

    async def test_aclose_purges_draft_and_thread(self, qtbot) -> None:
        view = ConversationView()
        qtbot.addWidget(view)
        facade = FakeFacade()
        facade.sessions = [sess("A")]
        facade.threads["A"] = [turn("assistant", "SECRETO-EN-HILO")]
        life = FakeLifecycle()
        controller = ensure_conversation(
            {}, view=view, facade=facade, availability="disponible",
            spawn=_chat_spawn(life), on_ember=lambda s: None,
            on_chip=lambda a: None,
        )
        await _drain(life)
        view._input.setPlainText("BORRADOR PRIVADO")
        # Referencia fuerte a los cuerpos ANTES de cerrar: el contrato es que
        # queden vacíos mientras siguen vivos, no que se salven al destruirlos.
        cuerpos = list(view.findChildren(CuerpoDeTurno))
        assert cuerpos and any("SECRETO-EN-HILO" in c.text() for c in cuerpos)
        await controller.aclose()
        assert view._input.toPlainText() == ""  # borrador purgado al cerrar
        for cuerpo in cuerpos:                  # SIN cursar DeferredDelete
            assert cuerpo.text() == ""
            assert cuerpo.toPlainText() == ""
            assert not any("SECRETO-EN-HILO" in d.toPlainText()
                           for d in cuerpo.findChildren(QTextDocument))
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        for lbl in view.findChildren(QLabel):
            assert "SECRETO-EN-HILO" not in lbl.text()

    async def test_confirm_via_view_clears_card(self, qtbot) -> None:
        view = ConversationView()
        qtbot.addWidget(view)
        facade = FakeFacade()
        facade.sessions = [sess("A")]
        facade.pending["A"] = card("A")
        life = FakeLifecycle()
        controller = ensure_conversation(
            {}, view=view, facade=facade, availability="disponible",
            spawn=_chat_spawn(life), on_ember=lambda s: None,
            on_chip=lambda a: None,
        )
        await _drain(life)
        # La tarjeta se muestra con el botón «Sí».
        buttons = {
            b.text(): b for b in view.findChildren(QPushButton)
            if b.text() in ("Sí", "No", "Cancela")
        }
        assert "Sí" in buttons
        buttons["Sí"].click()  # → confirm_requested → controller.confirm
        await _drain(life)
        assert controller.state is ConversationState.READY
        # Fuerza los deleteLater diferidos (sin bucle de eventos Qt en marcha).
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        remaining = [
            b for b in view.findChildren(QPushButton)
            if b.text() in ("Sí", "No", "Cancela")
        ]
        assert remaining == []  # tarjeta retirada tras confirmar
        await controller.aclose()
