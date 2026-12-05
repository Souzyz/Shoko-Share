"""Acceptance for the explicit goal: compact controls, real signals and state."""
from dataclasses import replace

import pytest
from PySide6.QtCore import QPoint, Qt, QTimer

from asuna.interfaces.desktop.main_window import MainWindow
from asuna.interfaces.desktop.voice_widgets import VoiceBar
from asuna.interfaces.desktop.views.conversation import ConversationView
from asuna.interfaces.presentation.dtos import DocumentStatusDTO
from test_desktop_conversation_view import _snap


def prepare(qtbot, width=900):
    window = MainWindow()
    qtbot.addWidget(window)
    window.resize(width, 600)
    window.show_conversation_view()
    view = window.conversation
    bar = VoiceBar(view)
    view.install_voice_bar(bar)
    view.render(replace(_snap(), document=DocumentStatusDTO(available=True)))
    window.show()
    qtbot.wait(20)
    return window, view, bar


@pytest.mark.parametrize('width', [900, 1366, 1920])
def test_sessions_are_opt_in_and_survive_render_and_resize(qtbot, width):
    window, view, bar = prepare(qtbot, width)
    assert not view._panel.isVisible() and view._toggle.isVisible()
    qtbot.mouseClick(view._toggle, Qt.MouseButton.LeftButton)
    assert view._panel.isVisible() and view._toggle.isChecked()
    view.render(replace(_snap(), document=DocumentStatusDTO(available=True), aviso='Un aviso'))
    window.resize(1000, 600)
    qtbot.wait(10)
    assert view._panel.isVisible()
    qtbot.mouseClick(view._toggle, Qt.MouseButton.LeftButton)
    assert not view._panel.isVisible()


def test_idle_controls_use_same_send_and_preserve_draft(qtbot):
    window, view, bar = prepare(qtbot)
    bar.set_idle('Ayuda del dictado')
    assert not bar.stop.isVisible() and not bar.status.isVisible()
    assert not bar.speak.isVisible() and not bar.interrupt.isVisible()
    assert view._pdf_attach.isVisible() and view._send_button.isVisible()
    sent = []
    view.send_requested.connect(sent.append)
    view.set_draft('A draft to keep')
    view.render(replace(_snap(), document=DocumentStatusDTO(available=True), aviso='Estado nuevo'))
    assert view.input_text() == 'A draft to keep'
    qtbot.mouseClick(view._send_button, Qt.MouseButton.LeftButton)
    assert sent == ['A draft to keep']


def test_stop_only_appears_when_enabled_and_error_is_visible(qtbot):
    window, view, bar = prepare(qtbot)
    bar.stop.setEnabled(True)
    assert bar.stop.isVisible()
    stopped = []
    bar.stop.clicked.connect(lambda: stopped.append(True))
    qtbot.mouseClick(bar.stop, Qt.MouseButton.LeftButton)
    assert stopped == [True]
    bar.stop.setEnabled(False)
    assert not bar.stop.isVisible()
    bar.status.setText('Falló la salida de audio. Puedes reintentar.')
    assert bar.status.isVisible()
    bar.set_idle('Revisa antes de enviar')
    assert not bar.status.isVisible()


def test_voice_options_keyboard_toggle_and_escape(qtbot):
    window, view, bar = prepare(qtbot)
    observed = []
    def inspect_popup():
        observed.append(bar.menu.isVisible())
        bar.speak.setFocus()
        qtbot.keyClick(bar.speak, Qt.Key.Key_Space)
        qtbot.keyClick(bar.menu, Qt.Key.Key_Escape)
    QTimer.singleShot(20, inspect_popup)
    qtbot.mouseClick(bar.options, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: bool(observed), timeout=1000)
    assert observed == [True] and bar.speak.isChecked()
    assert 'nube' in bar.options.text() and not bar.menu.isVisible()
    assert not bar.stop.isVisible()


@pytest.mark.parametrize('width', [360, 700])
def test_toolbar_reflows_without_losing_actions(qtbot, width):
    view = ConversationView()
    qtbot.addWidget(view)
    bar = VoiceBar(view)
    view.install_voice_bar(bar)
    view.render(replace(_snap(), document=DocumentStatusDTO(available=True)))
    view.resize(width, 600)
    view.show()
    bar.stop.setEnabled(True)
    bar.speak.setChecked(True)
    qtbot.wait(30)
    for control in (view._pdf_attach, bar.options, bar.stop, bar.record, view._send_button):
        assert control.isVisible()
        bounds = control.geometry()
        assert bounds.width() >= control.sizeHint().width()
        position = control.mapTo(bar, QPoint(0, 0))
        assert position.x() >= 0 and position.x() + control.width() <= bar.width()
