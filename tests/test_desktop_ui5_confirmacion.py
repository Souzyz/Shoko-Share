"""UI-5: dos decisiones en Conversación, sin cambiar las de Memoria."""
from dataclasses import replace

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QPushButton

from asuna.interfaces.desktop import fake_facade
from asuna.interfaces.desktop.app import ensure_conversation
from asuna.interfaces.desktop.views.conversation import ConversationView
from test_desktop_conversation_controller import FakeFacade, card, sess
from test_desktop_conversation_integration import FakeLifecycle, _chat_spawn, _drain


def vista(qtbot, *, habilitada=True):
    view = ConversationView()
    qtbot.addWidget(view)
    snap = fake_facade.conversation_with_confirmation()
    if not habilitada:
        snap = replace(snap, confirmacion=replace(snap.confirmacion, puede_confirmar=False))
    view.render(snap)
    view.resize(900, 600)
    view.show()
    view.activateWindow()
    qtbot.wait(10)
    return view


def test_exactamente_dos_decisiones(qtbot):
    view = vista(qtbot)
    assert [b.text() for b in view._confirm_card.findChildren(QPushButton)] == ["Sí", "No"]


@pytest.mark.parametrize("accion", ["si", "no"])
def test_espacio_entrega_una_intencion_y_tab_lleva_al_no(qtbot, accion):
    view = vista(qtbot)
    events = []
    view.confirm_requested.connect(lambda: events.append("si"))
    view.reject_requested.connect(lambda: events.append("no"))
    view._confirm_card.si.setFocus()
    assert view._confirm_card.si.hasFocus()  # control: la ventana ya está activa
    qtbot.keyClick(view._confirm_card.si, Qt.Key.Key_Tab)
    assert view._confirm_card.no.hasFocus()
    button = getattr(view._confirm_card, accion)
    button.setFocus()
    qtbot.keyClick(button, Qt.Key.Key_Space)
    assert events == [accion]


def test_deshabilitados_no_emiten(qtbot):
    view = vista(qtbot, habilitada=False)
    events = []
    view.confirm_requested.connect(lambda: events.append("si"))
    view.reject_requested.connect(lambda: events.append("no"))
    for button in view._confirm_card.findChildren(QPushButton):
        assert not button.isEnabled()
        button.click()
    assert events == []


@pytest.mark.parametrize("accion", ["si", "no"])
async def test_boton_cruza_binder_controlador_y_no_duplica(qtbot, accion):
    view = ConversationView()
    qtbot.addWidget(view)
    facade = FakeFacade()
    facade.sessions = [sess("A")]
    facade.pending["A"] = card("A")
    life = FakeLifecycle()
    controller = ensure_conversation(
        {}, view=view, facade=facade, availability="disponible",
        spawn=_chat_spawn(life), on_ember=lambda _: None, on_chip=lambda _: None,
    )
    await _drain(life)
    button = getattr(view._confirm_card, accion)
    button.click()
    button.click()  # mismo frame: el controlador reserva antes de programar
    await _drain(life)
    assert facade.calls["confirm" if accion == "si" else "reject"] == 1
    assert facade.calls["send"] == 0
    assert view._confirm_card is None
    await controller.aclose()
