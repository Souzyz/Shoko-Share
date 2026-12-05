"""C6.3 (commit 2) — Adapter Qt (ConversationBinder), sin Qt real.

Verifican el binder con dobles ligeros: conecta intenciones, limpia el input SOLO
cuando el controlador acepta (send devuelve True), empuja snapshots a la vista y
al riel (brasa/chip), aísla excepciones de render y mapea la brasa. Sin dominio.
"""

from __future__ import annotations

from asuna.interfaces.desktop.conversation_binder import ConversationBinder
from asuna.interfaces.desktop.controllers.conversation import (
    ConfirmationView,
    ConversationSnapshot,
    ConversationState,
    SessionItemView,
)


class _Sig:
    def __init__(self) -> None:
        self._subs: list = []

    def connect(self, fn) -> None:
        self._subs.append(fn)

    def emit(self, *args) -> None:
        for fn in list(self._subs):
            fn(*args)


class FakeView:
    def __init__(self, render_raises: bool = False) -> None:
        self.send_requested = _Sig()
        self.new_session_requested = _Sig()
        self.delete_session_requested = _Sig()
        self.session_selected = _Sig()
        self.confirm_requested = _Sig()
        self.reject_requested = _Sig()
        self.rendered: list = []
        self.cleared = 0
        self.followed = 0
        self._render_raises = render_raises

    def render(self, snapshot) -> None:
        if self._render_raises:
            raise RuntimeError("boom visual")
        self.rendered.append(snapshot)

    def clear_input(self) -> None:
        self.cleared += 1

    def follow_latest_on_send(self) -> None:
        self.followed += 1


class FakeController:
    def __init__(self, accept: bool = True) -> None:
        self.accept = accept
        self.sent: list[str] = []
        self.new_calls = 0
        self.selected: list[str] = []
        self.confirms = 0
        self.rejects = 0
        self.deleted = []

    def delete_session(self, sid):
        self.deleted.append(sid)

    def send(self, text: str) -> bool:
        self.sent.append(text)
        return self.accept

    def new_session(self) -> None:
        self.new_calls += 1

    def select_session(self, sid: str) -> None:
        self.selected.append(sid)

    def confirm(self) -> None:
        self.confirms += 1

    def reject(self) -> None:
        self.rejects += 1


def _snap(**kw) -> ConversationSnapshot:
    base = dict(
        estado=ConversationState.READY,
        sesiones=(SessionItemView(session_id="A", titulo="A", turnos=0, activa=True),),
        session_activa="A", turnos=(), confirmacion=None,
        disponibilidad="disponible", puede_enviar=True, pensando=False, aviso=None,
    )
    base.update(kw)
    return ConversationSnapshot(**base)


def _build(accept: bool = True, render_raises: bool = False):
    view = FakeView(render_raises=render_raises)
    embers: list[str] = []
    chips: list[str] = []
    binder = ConversationBinder(
        view, on_ember=embers.append, on_chip=chips.append
    )
    controller = FakeController(accept=accept)
    binder.attach(controller)
    return view, controller, binder, embers, chips


class TestIntents:
    def test_intents_reach_controller(self) -> None:
        view, controller, _binder, _e, _c = _build()
        view.new_session_requested.emit()
        view.session_selected.emit("B")
        view.confirm_requested.emit()
        view.reject_requested.emit()
        view.delete_session_requested.emit("B")
        assert controller.deleted == ["B"]
        assert controller.new_calls == 1
        assert controller.selected == ["B"]
        assert controller.confirms == 1
        assert controller.rejects == 1

    def test_accepted_send_clears_input(self) -> None:
        view, controller, _b, _e, _c = _build(accept=True)
        view.send_requested.emit("hola")
        assert controller.sent == ["hola"]
        assert view.cleared == 1  # limpia SOLO al aceptar
        assert view.followed == 1  # y solo entonces retoma el fondo del hilo

    def test_rejected_send_keeps_input(self) -> None:
        view, controller, _b, _e, _c = _build(accept=False)
        view.send_requested.emit("hola")
        assert controller.sent == ["hola"]
        assert view.cleared == 0  # NO limpia si el controlador rechazó
        assert view.followed == 0


class TestRender:
    def test_render_pushes_to_view_and_rail(self) -> None:
        view, _c, binder, embers, chips = _build()
        binder.render(_snap(disponibilidad="sin_conexion"))
        assert len(view.rendered) == 1
        assert chips == ["sin_conexion"]
        assert embers == ["sin_conexion"]

    def test_ember_state_mapping(self) -> None:
        _v, _c, binder, embers, _chips = _build()
        binder.render(_snap(pensando=True))
        binder.render(_snap(confirmacion=ConfirmationView(lineas=("x",))))
        binder.render(_snap(disponibilidad="no_disponible"))
        binder.render(_snap())
        assert embers == ["pensando", "atencion", "sin_conexion", "serena"]

    def test_render_exception_is_isolated(self) -> None:
        # Una excepción visual no debe propagarse (el Command ya se aplicó).
        view, _c, binder, embers, chips = _build(render_raises=True)
        binder.render(_snap())  # no lanza
        assert view.rendered == []       # el render falló...
        assert embers and chips          # ...pero el riel se actualizó igual
