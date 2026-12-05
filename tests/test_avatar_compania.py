"""Nueva superficie: no son regresiones históricas ni pruebas de píxeles."""
from dataclasses import replace
from pathlib import Path

from asuna.core.avatar import AvatarActivity, AvatarGesture
from asuna.interfaces.desktop.controllers.conversation import ConversationSnapshot, ConversationState, TurnView
from asuna.interfaces.desktop.floating_avatar import CompanionPanel, FloatingAvatarHost, supports_floating
from asuna.interfaces.desktop.views.conversation import ConversationView


def snapshot(**changes):
    return replace(ConversationSnapshot(ConversationState.READY, (), 'a', (), None,
        'disponible', True, False, None), **changes)


def test_sin_marcador_no_se_ofrece_modo_a_player_viejo(tmp_path):
    exe = tmp_path / 'avatar.exe'; exe.touch()
    assert not supports_floating(exe)
    marker = tmp_path / 'shoko-floating-v1.json'
    marker.write_text('{"version":1}')
    assert supports_floating(exe)
    marker.write_text('{"version":true}')
    assert not supports_floating(exe)
    marker.write_text('{"version":1}'+' '*200)
    assert not supports_floating(exe)


def test_argumentos_transparencia_no_reparentan(qapp):
    host = FloatingAvatarHost()
    args = host.launch_arguments()
    assert '--floating' in args and '-force-d3d11-bitblt-model' in args
    assert '-parentHWND' not in args
    host.reset()


def test_panel_respuesta_real_formato_y_no_guardado(qapp):
    p = CompanionPanel(); p.show()
    p.render(snapshot(turnos=(TurnView('assistant', '**Hola** $x^2$', False),)))
    assert p.body.toPlainText() == 'Hola \ufffc'
    assert len(p.body.document().math_objects.renderers) == 1
    assert 'No guardado' in p.state.text()
    assert p.body.isReadOnly()
    p.close()
    assert not p.body.toPlainText()


def test_no_guardado_con_aviso_conserva_respuesta_recibida(qapp):
    p = CompanionPanel(); p.show()
    p.render(snapshot(aviso='Este intercambio no se guardó.',
        turnos=(TurnView('assistant', 'Respuesta que sí llegó', False),)))
    assert p.body.toPlainText() == 'Respuesta que sí llegó'
    assert 'No guardado' in p.state.text() and 'no se guardó' in p.state.toolTip()
    p.close()


def test_procesando_no_repite_respuesta_anterior(qapp):
    p = CompanionPanel(); p.show()
    p.render(snapshot(turnos=(TurnView('assistant', 'viejo'),)))
    p.render(snapshot(estado=ConversationState.SENDING, pensando=True))
    assert not p.body.toPlainText() and p.state.text() == 'Preparando respuesta…'
    p.close()


def test_pendiente_no_se_presenta_como_hecho_ni_confirma(qapp):
    from asuna.interfaces.desktop.controllers.conversation import ConfirmationView
    p = CompanionPanel(); p.show()
    p.render(snapshot(confirmacion=ConfirmationView(('secreto de vista previa',))))
    assert 'Revisa' in p.state.text() and not p.body.toPlainText()
    assert 'secreto' not in repr(p)
    p.close()


def test_cambio_sesion_cierre_y_error_purgan(qapp):
    p = CompanionPanel(); p.show()
    for end in [snapshot(session_activa='b'), snapshot(estado=ConversationState.CLOSED),
                snapshot(estado=ConversationState.LOADING_SESSION), snapshot(aviso='No se guardó.')]:
        p.render(snapshot(turnos=(TurnView('assistant', 'contenido privado'),)))
        p.render(end)
        assert not p.body.toPlainText()
    p.close()


def test_ultima_voz_no_es_buscar_una_respuesta_anterior(qapp):
    p = CompanionPanel(); p.show()
    p.render(snapshot(turnos=(TurnView('assistant', 'viejo'), TurnView('user', 'nuevo'))))
    assert not p.body.toPlainText()
    p.close()


def test_mismo_render_no_mueve_lectura_ni_seleccion(qapp):
    from PySide6.QtGui import QTextCursor
    p = CompanionPanel(); p.show()
    s = snapshot(turnos=(TurnView('assistant', 'Holal usuario'),))
    p.render(s); cur = p.body.textCursor(); cur.select(QTextCursor.SelectionType.Document)
    p.body.setTextCursor(cur); p.render(s)
    assert p.body.textCursor().selectedText() == 'Holal usuario'
    p.close()


def test_chat_oculto_solo_anima_si_compania_visible(qapp):
    v = ConversationView(); got = []; activities = []
    v.avatar_gesture_requested.connect(got.append)
    v.avatar_activity_requested.connect(activities.append)
    v.present_avatar_gesture(AvatarGesture.EXPLICAR); assert not got
    v.set_companion_visible(True)
    v.render(snapshot(estado=ConversationState.SENDING, pensando=True))
    assert activities[-1] is AvatarActivity.PROCESSING
    v.present_avatar_gesture(AvatarGesture.EXPLICAR)
    assert got == [AvatarGesture.EXPLICAR]
    v.set_companion_visible(False)
    assert activities[-1] is AvatarActivity.IDLE
    v.present_avatar_gesture(AvatarGesture.EXPLICAR); assert len(got) == 1


def test_cambio_modo_coalesce_y_ocultar_cancela_reapertura(qapp, monkeypatch):
    from asuna.interfaces.desktop.avatar import AvatarCompanion
    c = AvatarCompanion(Path('unused.exe'), lambda: None, host=object())
    c._floating_host = FloatingAvatarHost()
    monkeypatch.setattr(type(c), 'running', property(lambda _: True))
    monkeypatch.setattr(c, 'invalidate_context', lambda: None)
    monkeypatch.setattr(c, '_send', lambda _: None)
    c.set_floating(True)
    assert c._restart_requested and c._requested_host is c._floating_host
    assert c.host is c._dock_host  # no cambiar padre con el Player vivo
    c.set_floating(False)
    assert c._requested_host is c._dock_host
    c.stop()  # el usuario oculta durante el cambio, no se reabre a sus espaldas
    assert not c._restart_requested and c._requested_host is None
    c._closed = True; c.set_floating(True)
    assert not c._restart_requested


def test_reinicio_presentacion_solo_tras_final_y_una_vez(qapp, monkeypatch):
    from asuna.interfaces.desktop.avatar import AvatarCompanion
    c = AvatarCompanion(Path('unused.exe'), lambda: None, host=object())
    floating = object(); starts = []
    c._requested_host = floating; c._restart_requested = True
    monkeypatch.setattr(c, 'start', lambda: starts.append(c.host))
    c._restart_presentation(); c._restart_presentation()
    assert starts == [floating] and c.host is floating


def test_panel_oculto_no_recibe_contenido_y_copia_solo_texto(qapp):
    from PySide6.QtGui import QTextCursor
    p = CompanionPanel()
    s = snapshot(turnos=(TurnView('assistant', '**secreto**'),))
    p.render(s); assert not p.body.toPlainText()
    p.show(); p.render(s)
    cursor = p.body.textCursor(); cursor.select(QTextCursor.SelectionType.Document)
    p.body.setTextCursor(cursor)
    data = p.body.createMimeDataFromSelection()
    assert data.text() == 'secreto' and not data.hasHtml()
    p.hide(); p.render(s)
    assert not p.body.toPlainText() and p._last_turn is None
    p.close()


def test_apagar_y_encender_durante_preparacion_restaura_actividad(qapp):
    v = ConversationView(); got = []
    v.avatar_activity_requested.connect(got.append)
    v.render(snapshot(estado=ConversationState.SENDING, pensando=True))
    assert got[-1] is AvatarActivity.IDLE
    v.set_companion_visible(True)
    assert got[-1] is AvatarActivity.PROCESSING
    v.set_companion_visible(False)
    assert got[-1] is AvatarActivity.IDLE


def test_panel_botones_son_intenciones_no_operaciones(qapp):
    from PySide6.QtWidgets import QPushButton
    p = CompanionPanel(); got = []
    p.open_chat.connect(lambda:got.append('chat'))
    p.dock.connect(lambda:got.append('dock'))
    p.dismiss.connect(lambda:got.append('hide'))
    buttons = {b.text():b for b in p.findChildren(QPushButton)}
    for name in ('Chat','Acoplar','Ocultar'): buttons[name].click()
    assert got == ['chat','dock','hide']
    assert all(b.focusPolicy() != 0 and b.minimumHeight() >= 32 for b in buttons.values())
    p.hide()


def test_boton_chat_usa_navegacion_real_y_su_purga(qapp, tmp_path, monkeypatch):
    from types import SimpleNamespace
    from asuna.interfaces.desktop.main_window import MainWindow
    from asuna.interfaces.desktop.avatar import AvatarCompanion, attach_avatar
    exe = tmp_path / 'test.exe'; exe.touch()
    (tmp_path / 'shoko-floating-v1.json').write_text('{"version":1}')
    monkeypatch.setattr(FloatingAvatarHost, 'supported', staticmethod(lambda:True))
    monkeypatch.setattr(AvatarCompanion, 'start', lambda _:None)
    facade = SimpleNamespace(get_presence=lambda:None, bind_avatar=lambda _:None, set_avatar_integrated=lambda _:None)
    w = MainWindow(); c = attach_avatar(w, facade, executable=exe)
    w._on_area('memoria'); got = []; w.area_changed.connect(got.append)
    c._floating_host.panel.open_chat.emit()
    assert got == ['conversacion'] and w.current_area() == 'conversacion'
    w.hide(); w.companion_action.setChecked(True); got.clear()
    c._floating_host.panel.dock.emit()
    assert w.isVisible() and not w.companion_action.isChecked()
    assert got == ['conversacion']
    c._floating_host.reset(); w.hide()
