"""Regresiones de uso real: reacción breve, sincronización y entrega no perdida."""
import time
from datetime import timedelta

import pytest

from asuna.core.avatar import AvatarGesture
from asuna.core.presence.engine import aplicar_senal, estado_inicial
from asuna.core.presence.models import PresenceMode, PresenceSignal
from test_desktop_avatar import ipc, packet_from, NOW
from test_avatar_interaction import acknowledge, state
from test_presence_transaccional import db, persona_dir, build, Proveedor


def test_presencia_responde_a_los_seis_segundos_sin_esperar_un_minuto():
    base = estado_inicial(NOW)
    result = aplicar_senal(base, PresenceSignal.CANSANCIO, NOW + timedelta(seconds=6))
    assert result.modo is PresenceMode.TERNURA
    assert result.intensidad == 1
    # Sigue sin parpadear entre modos por mensajes consecutivos inmediatos.
    assert aplicar_senal(result, PresenceSignal.LOGRO, NOW + timedelta(seconds=11)).modo is PresenceMode.TERNURA
    assert aplicar_senal(result, PresenceSignal.LOGRO, NOW + timedelta(seconds=12)).modo is PresenceMode.ENTUSIASMO


def test_la_primera_senal_no_necesita_esperar():
    assert aplicar_senal(estado_inicial(NOW), PresenceSignal.CANSANCIO, NOW).modo is PresenceMode.TERNURA


def test_saludo_natural_con_signos_no_se_confunde_con_explicacion():
    from asuna.core.avatar import gesture_for_turn
    assert gesture_for_turn('Hola Shoko, ¿qué tal?', None, explanatory=True) is AvatarGesture.SALUDAR


def test_gesto_no_se_pierde_al_coincidir_con_sincronizacion(qtbot, ipc):
    c, server, _, peers = ipc
    c._protocol = 3
    c._state, c._state_at = state(), time.monotonic()
    c._tick()
    peer, packet = packet_from(qtbot, server, peers)
    c.play_automatic(AvatarGesture.ACOMPANAR)
    assert c._sequence == 1  # jamás dos paquetes simultáneos
    acknowledge(peer, packet)
    # Termina el heartbeat; el gesto sigue vigente y debe enviarse una vez.
    next_peer, next_packet = packet_from(qtbot, server, peers)
    assert next_packet['gesture'] == 'acompanar'
    acknowledge(next_peer, next_packet, changes={'gesture': 'acompanar'})
    qtbot.waitUntil(lambda: not c._busy)
    qtbot.wait(150)
    assert c._sequence == 2


@pytest.mark.parametrize('changes', [dict(paused=True), dict(reduced_motion=True), dict(gestures_enabled=False)])
def test_estado_nuevo_puede_vetar_el_gesto_que_esperaba(qtbot, ipc, changes):
    c, server, _, peers = ipc
    c._protocol = 3
    c._state, c._state_at = state(), time.monotonic()
    c._tick()
    peer, packet = packet_from(qtbot, server, peers)
    c.play_automatic(AvatarGesture.SALUDAR)
    acknowledge(peer, packet, changes=changes)
    qtbot.waitUntil(lambda: not c._busy)
    qtbot.wait(180)
    assert c._sequence == 1


@pytest.mark.parametrize('reason', ['expiry', 'context', 'stop', 'timeout', 'motion'])
def test_gesto_pendiente_se_invalida_sin_salida_tardia(qtbot, ipc, reason):
    from asuna.interfaces.desktop import motion
    c, server, _, peers = ipc
    c._protocol = 3
    c._state, c._state_at = state(), time.monotonic()
    c._tick(); peer, packet = packet_from(qtbot, server, peers)
    c.play_automatic(AvatarGesture.SALUDAR)
    assert c._pending_gesture is not None
    if reason == 'expiry': c._pending_gesture = (AvatarGesture.SALUDAR, time.monotonic()-1)
    elif reason == 'context': c.cancel_automatic()
    elif reason == 'stop': c._stopping = True
    elif reason == 'timeout': c._timeout()
    elif reason == 'motion': motion.set_reduced_motion(True)
    if reason != 'timeout': acknowledge(peer, packet)
    qtbot.waitUntil(lambda: not c._busy)
    qtbot.wait(160)
    assert c._pending_gesture is None and c._sequence == 1
    c._stopping = False


def test_solo_el_ultimo_gesto_espera(qtbot, ipc):
    c, server, _, peers = ipc
    c._protocol = 3
    c._state, c._state_at = state(), time.monotonic()
    c._tick(); peer, packet = packet_from(qtbot, server, peers)
    c.play_automatic(AvatarGesture.SALUDAR)
    c.play_automatic(AvatarGesture.ACOMPANAR)
    acknowledge(peer, packet)
    next_peer, sent = packet_from(qtbot, server, peers)
    assert sent['gesture'] == 'acompanar'
    acknowledge(next_peer, sent, changes={'gesture':'acompanar'})
    qtbot.waitUntil(lambda: not c._busy)
    qtbot.wait(150)
    assert c._sequence == 2


@pytest.mark.parametrize('changes,expected', [({}, 'sin que tengas que pedírmelos'),
    ({'paused':True}, 'en pausa'), ({'reduced_motion':True}, 'Movimiento reducido'),
    ({'gestures_enabled':False}, 'apagados')])
async def test_pregunta_por_inmovilidad_usa_estado_no_inventa_causa(db, persona_dir, changes, expected):
    from asuna.core.avatar import AvatarReceipt, AvatarCommand
    class Port:
        calls = []
        def snapshot(self): return state(**changes)
        async def execute(self, command):
            self.calls.append(command)
            return AvatarReceipt(outcome='applied',state=self.snapshot())
    provider=Proveedor(); core=build(db, persona_dir, provider); port=Port()
    core.bind_avatar(port)
    result=await core.handle('ficticia','¿Por qué casi no te mueves?',now=NOW)
    assert expected in result.text and not result.llm_called
    assert port.calls == [AvatarCommand.ESTADO] and provider.call_count == 0


@pytest.mark.parametrize('change', ['session', 'sending', 'hidden', 'closed'])
def test_vista_retira_el_gesto_que_aun_no_salio(qtbot, ipc, change):
    from asuna.interfaces.desktop.views.conversation import ConversationView
    from asuna.interfaces.desktop.controllers.conversation import ConversationState
    from test_desktop_conversation_view import _snap
    c, server, _, peers = ipc
    view=ConversationView(); qtbot.addWidget(view); view.show(); view.render(_snap())
    view.avatar_gesture_requested.connect(c.play_automatic)
    view.avatar_context_changed.connect(c.cancel_automatic)
    c._protocol=3; c._state, c._state_at=state(),time.monotonic()
    c._tick(); peer, packet=packet_from(qtbot,server,peers)
    view.present_avatar_gesture(AvatarGesture.SALUDAR)
    assert c._pending_gesture is not None
    if change=='session': view.render(_snap(session_activa='B'))
    elif change=='sending': view.render(_snap(estado=ConversationState.SENDING, pensando=True))
    elif change=='closed': view.render(_snap(estado=ConversationState.CLOSED))
    else: view.hide()
    assert c._pending_gesture is None
    acknowledge(peer,packet)
    qtbot.waitUntil(lambda:not c._busy)
    qtbot.wait(150)
    assert c._sequence==1


def test_render_interno_no_ofrece_identificadores_para_recitar():
    from asuna.core.avatar import render_avatar_status
    from asuna.core.presence.render import renderizar_presencia
    avatar=render_avatar_status(state())
    assert 'cafe' not in avatar and 'Player' not in avatar
    text=renderizar_presencia(PresenceMode.TERNURA,2)
    assert 'intensidad 2' not in text and '`ternura`' not in text
    assert 'La honestidad y los límites de la Persona siguen vigentes' in text
