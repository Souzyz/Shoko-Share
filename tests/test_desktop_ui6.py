"""UI-6: contratos observables del inventario, con controles de compatibilidad."""
import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QLabel, QPushButton

from asuna.interfaces.desktop import fake_facade, motion
from asuna.interfaces.desktop.main_window import MainWindow
from asuna.interfaces.desktop.theme import TOKENS
from asuna.interfaces.desktop.widgets.cards import ProviderChip
from asuna.interfaces.desktop.widgets.ember import EmberIndicator
from asuna.interfaces.desktop.views import memory, reminders, today


@pytest.mark.parametrize("collapsed", [True, False, True])
def test_riel_tiene_nombres_accesibles_sin_depender_del_tooltip(qtbot, collapsed):
    w = MainWindow()
    qtbot.addWidget(w)
    w.rail.set_collapsed(collapsed)
    assert {k: b.accessibleName() for k, b in w.rail._buttons.items()} == w.rail._labels


def test_movimiento_reducido_detiene_brasas_ya_creadas(qtbot):
    motion.set_reduced_motion(False)
    e = EmberIndicator()
    qtbot.addWidget(e)
    e.set_state("serena")
    assert e._timer.isActive()
    try:
        motion.set_reduced_motion(True)
        assert not e._timer.isActive()
        phase = e._phase
        qtbot.wait(80)
        assert e._phase == phase
        motion.set_reduced_motion(False)
        assert e._timer.isActive()
        e.set_reduce_motion(True)  # override estático de capturas prevalece
        motion.set_reduced_motion(True)
        motion.set_reduced_motion(False)
        assert not e._timer.isActive()
    finally:
        motion.set_reduced_motion(False)


def test_hoy_ofrece_navegacion_real_no_acciones_inertes(qtbot):
    w = MainWindow()
    qtbot.addWidget(w)
    w.show_today(fake_facade.today_with_data())
    events = []
    w.area_changed.connect(events.append)
    botones = w.today.findChildren(QPushButton)
    assert botones and all(b.text() == "Ver recordatorios" for b in botones)
    botones[0].click()
    assert w.current_area() == "recordatorios"
    assert w._content.currentWidget() is w.reminders
    assert events == ["recordatorios"]


@pytest.mark.parametrize("module", [today, reminders])
def test_separadores_consumen_token_compartido(qtbot, module):
    separator = module._separator()
    qtbot.addWidget(separator)
    assert TOKENS["line"] in separator.styleSheet()


def test_metrica_memoria_ya_estaba_unificada():
    from asuna.interfaces.desktop.widgets import metricas
    assert memory.COLUMN_MAX == metricas.COLUMNA_MAX


def test_chip_elide_por_ancho_real_y_conserva_nombre(qtbot):
    chip = ProviderChip()
    qtbot.addWidget(chip)
    chip.resize(105, 32)
    chip.show()
    chip.set_state("WWWWWWWWWWWW", "no_disponible")
    qtbot.wait(10)
    full = chip.toolTip()
    assert full == "Wwwwwwwwwwww · no disponible"
    assert chip.accessibleName() == full
    # contentsRect no incluye bordes/padding del QSS: el texto usa como mucho esto.
    assert chip.fontMetrics().horizontalAdvance(chip.text()) <= chip.contentsRect().width()
    chip.resize(208, 32)
    qtbot.wait(10)
    assert chip.toolTip() == full


def test_purga_retiro_de_sesion_limpia_fulltitle(qtbot):
    from asuna.interfaces.desktop.views.conversation import ConversationView
    from test_desktop_conversation_view import _snap
    from asuna.interfaces.desktop.controllers.conversation import SessionItemView
    v = ConversationView()
    qtbot.addWidget(v)
    v.render(_snap(sesiones=(SessionItemView("A", "MARCADOR_FICTICIO", 0, True),)))
    title = v.findChild(QLabel, "sessionTitle")
    assert title.property("fullTitle") == "MARCADOR_FICTICIO"
    v.render(_snap(sesiones=(), session_activa=None))
    # Referencia retenida, antes de DeferredDelete.
    assert title.text() == ""
    assert title.property("fullTitle") is None


def test_hoy_abre_la_sesion_de_la_propuesta_sin_confirmar(qtbot):
    w = MainWindow()
    qtbot.addWidget(w)
    dto = fake_facade.today_with_confirmation()
    w.show_today(dto)
    selected, executed = [], []
    w.conversation.session_selected.connect(selected.append)
    w.conversation.confirm_requested.connect(lambda: executed.append(1))
    botones = w.today.findChildren(QPushButton)
    revisar = [b for b in botones if b.text() == "Revisar en conversación"]
    assert len(revisar) == 1
    assert not {"Sí", "No", "Cancela"} & {b.text() for b in botones}
    revisar[0].click()
    assert w.current_area() == "conversacion"
    assert selected == [dto.confirmacion.ref.session_id]
    assert executed == []


def test_accion_movimiento_cambia_todas_y_nuevas_brasas(qtbot):
    motion.set_reduced_motion(False)
    w = MainWindow()
    qtbot.addWidget(w)
    w.set_ember("serena")
    w.reduced_motion_action.trigger()
    try:
        assert motion.reduced_motion() and w.reduced_motion_action.isChecked()
        assert all(not e._timer.isActive() for e in w.findChildren(EmberIndicator))
        w.show_today(fake_facade.today_empty())
        assert not w.today._empty_ember._timer.isActive()
    finally:
        motion.set_reduced_motion(False)


@pytest.mark.parametrize("preferencia", [True, False])
def test_inicio_consume_preferencia_sistema(qapp, monkeypatch, preferencia):
    monkeypatch.setattr(motion, "system_reduced_motion", lambda app: preferencia)
    try:
        motion.initialize(qapp)
        assert motion.reduced_motion() is preferencia
    finally:
        motion.set_reduced_motion(False)


def test_fallo_lectura_windows_queda_quieto(monkeypatch, qapp):
    import ctypes
    import sys
    monkeypatch.setattr(sys, "platform", "win32")
    def no_disponible(*a, **kw):
        raise OSError("ficticio")
    monkeypatch.setattr(ctypes, "WinDLL", no_disponible, raising=False)
    assert motion.system_reduced_motion(qapp) is True


@pytest.mark.parametrize("enabled", [True, False])
def test_lectura_windows_consulta_sin_escribir(monkeypatch, qapp, enabled):
    import ctypes
    import sys
    from types import SimpleNamespace
    calls = []
    class Consulta:
        def __call__(self, action, ui, pointer, flags):
            calls.append((action, ui, flags))
            pointer._obj.value = enabled
            return 1
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(ctypes, "WinDLL", lambda *a, **kw: SimpleNamespace(
        SystemParametersInfoW=Consulta()), raising=False)
    assert motion.system_reduced_motion(qapp) is (not enabled)
    assert calls == [(0x1042, 0, 0)]  # GET; nunca SET ni persistencia


def test_contraste_de_bordes_y_foco_primario():
    from asuna.interfaces.desktop.theme import build_qss
    def lum(color):
        rgb = [int(color[i:i+2], 16) / 255 for i in (1, 3, 5)]
        v = [x / 12.92 if x <= .04045 else ((x + .055) / 1.055) ** 2.4 for x in rgb]
        return sum(a*b for a, b in zip(v, (.2126, .7152, .0722)))
    def contraste(a, b):
        x, y = sorted((lum(a), lum(b)))
        return (y + .05) / (x + .05)
    qss = build_qss()
    ghost = qss.split("QPushButton#ghost {", 1)[1].split("}", 1)[0]
    assert f"border: 1px solid {TOKENS['text_disabled']}" in ghost
    for bg in ("bg_base", "bg_surface", "bg_raised"):
        assert contraste(TOKENS['text_disabled'], TOKENS[bg]) >= 3
    focus = qss.split("QPushButton#primary:focus {", 1)[1].split("}", 1)[0]
    assert TOKENS["ink"] in focus
    assert contraste(TOKENS["ink"], TOKENS["ember"]) >= 3
