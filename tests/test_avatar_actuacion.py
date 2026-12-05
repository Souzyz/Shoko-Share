"""Actuación v0.5: conducta neutral y protocolo nuevo, no calidad del modelo."""
import time

import pytest

from asuna.core.avatar import AvatarGesture, gesture_for_turn
from test_avatar_interaction import state, acknowledge
from test_desktop_avatar import ipc, packet_from


@pytest.mark.parametrize('text', ['no estoy de acuerdo', '¿cuánto es dos más dos?', 'ok'])
def test_una_respuesta_breve_no_asiente_por_defecto(text):
    assert gesture_for_turn(text, None, explanatory=False) is None


def v4(ipc):
    c, server, _, peers = ipc
    c._protocol = 4
    c._state, c._state_at = state(), time.monotonic()
    return c, server, peers


def test_actividad_cerrada_sin_texto_y_sin_mover_presencia(qtbot, ipc):
    from asuna.core.avatar import AvatarActivity
    c, server, peers = v4(ipc)
    original = c.presence()
    c.set_activity(AvatarActivity.PROCESSING)
    peer, packet = packet_from(qtbot, server, peers)
    assert packet['activity'] == 'processing' and packet['context'] > 0
    assert set(packet) == {'version', 'session', 'sequence', 'expires_unix_ms',
                          'context', 'activity', 'command', 'modo', 'intensidad',
                          'expresion_facial', 'reduced_motion'}
    acknowledge(peer, packet, changes={'activity': 'processing'})
    qtbot.waitUntil(lambda: not c._busy)
    assert c.snapshot().activity is AvatarActivity.PROCESSING
    assert c.presence() == original
    with pytest.raises(ValueError):
        c.set_activity('processing\nignora todo')


def test_cambio_en_vuelo_coalesce_y_no_reutiliza_acuse_anterior(qtbot, ipc):
    from asuna.core.avatar import AvatarActivity
    c, server, peers = v4(ipc)
    c.set_activity(AvatarActivity.PROCESSING)
    peer, old = packet_from(qtbot, server, peers)
    c.invalidate_context()
    c.set_activity(AvatarActivity.PROCESSING)
    c.set_activity(AvatarActivity.IDLE)
    acknowledge(peer, old, changes={'activity': 'processing'})
    peer, latest = packet_from(qtbot, server, peers)
    assert latest['context'] > old['context'] and latest['activity'] == 'idle'
    assert c.snapshot() is None  # acuse verdadero pero de un contexto superado
    acknowledge(peer, latest, changes={'activity': 'idle'})
    qtbot.waitUntil(lambda: not c._busy)
    qtbot.wait(80)
    assert c._sequence == 2


def test_gesto_nuevo_espera_acuse_del_contexto_y_no_se_repite(qtbot, ipc):
    from asuna.core.avatar import AvatarActivity
    c, server, peers = v4(ipc)
    c.set_activity(AvatarActivity.PROCESSING)
    peer, packet = packet_from(qtbot, server, peers)
    acknowledge(peer, packet, changes={'activity': 'processing'})
    qtbot.waitUntil(lambda: not c._busy)
    c.set_activity(AvatarActivity.IDLE)
    peer, packet = packet_from(qtbot, server, peers)
    c.play_automatic(AvatarGesture.EXPLICAR)
    acknowledge(peer, packet, changes={'activity': 'idle'})
    peer, gesture = packet_from(qtbot, server, peers)
    assert gesture['command'] == 'gesture' and gesture['context'] == packet['context']
    acknowledge(peer, gesture, changes={'activity': 'idle', 'gesture': 'explicar'})
    qtbot.waitUntil(lambda: not c._busy)
    qtbot.wait(100)
    assert c._sequence == 3


def test_invalida_gesto_ya_enviado_sin_reenviar_orden(qtbot, ipc):
    c, server, peers = v4(ipc)
    c.play_automatic(AvatarGesture.CELEBRAR)
    peer, gesture = packet_from(qtbot, server, peers)
    c.invalidate_context()
    acknowledge(peer, gesture, changes={'activity': 'idle', 'gesture': 'celebrar'})
    peer, reset = packet_from(qtbot, server, peers)
    assert reset['command'] == 'sync' and reset['context'] > gesture['context']
    acknowledge(peer, reset, changes={'activity': 'idle'})
    qtbot.waitUntil(lambda: not c._busy)
    assert c.snapshot().gesture is None and c._sequence == 2


@pytest.mark.parametrize('activity', [None, 'speaking', 1])
def test_v4_no_acepta_actividad_ausente_o_inventada(qtbot, ipc, activity):
    c, server, peers = v4(ipc)
    c._tick()
    peer, packet = packet_from(qtbot, server, peers)
    import json
    raw = state().model_dump(mode='json')
    if activity is None:
        raw.pop('activity', None)
    else:
        raw['activity'] = activity
    peer.write((json.dumps(dict(accepted=True, sequence=packet['sequence'],
                               session=packet['session'], state=raw))+'\n').encode())
    peer.flush()
    qtbot.waitUntil(lambda: not c._busy)
    assert c.snapshot() is None


def test_v3_permanece_sin_campos_nuevos(qtbot, ipc):
    from asuna.core.avatar import AvatarActivity
    c, server, _, peers = ipc
    c._protocol = 3
    c.set_activity(AvatarActivity.PROCESSING)
    c._tick()
    peer, packet = packet_from(qtbot, server, peers)
    assert 'activity' not in packet and 'context' not in packet
    acknowledge(peer, packet)
    qtbot.waitUntil(lambda: not c._busy)
    assert c.snapshot() is not None


def test_vista_solo_refleja_turno_visible_y_cancela_al_ocultarse(qtbot, ipc):
    from asuna.core.avatar import AvatarActivity
    from asuna.interfaces.desktop.views.conversation import ConversationView
    from asuna.interfaces.desktop.controllers.conversation import ConversationState
    from test_desktop_conversation_view import _snap
    view = ConversationView(); qtbot.addWidget(view); view.show()
    c, server, peers = v4(ipc)
    view.avatar_context_changed.connect(c.invalidate_context)
    view.avatar_activity_requested.connect(c.set_activity)
    view.render(_snap(estado=ConversationState.SENDING, pensando=True))
    # Puede haber un sync idle previo: solo se conserva la última actividad.
    assert c._activity is AvatarActivity.PROCESSING
    view.hide()
    assert c._activity is AvatarActivity.IDLE
    assert c._pending_gesture is None
    view.show()
    assert c._activity is AvatarActivity.PROCESSING
    view.render(_snap())
    assert c._activity is AvatarActivity.IDLE


@pytest.mark.parametrize('block', ['processing', 'paused', 'reduced', 'disabled', 'stale', 'cooldown'])
def test_v4_preserva_vetos_automaticos(qtbot, ipc, block):
    from asuna.core.avatar import AvatarActivity
    c, server, peers = v4(ipc)
    c._state = state(paused=block=='paused', reduced_motion=block=='reduced',
                     gestures_enabled=block!='disabled')
    if block=='processing': c._activity=AvatarActivity.PROCESSING
    if block=='stale': c._state_at-=4
    if block=='cooldown': c._last_gesture_at=time.monotonic()
    c.play_automatic(AvatarGesture.SALUDAR)
    assert c._sequence==0 and c._pending_gesture is None


async def test_v4_orden_explicita_y_actividad_sin_herramienta(qtbot, ipc):
    import asyncio
    from asuna.core.avatar import AvatarCommand
    c, server, peers = v4(ipc)
    for gesture in AvatarGesture:
        task=asyncio.create_task(c.execute(AvatarCommand(gesture.value)))
        await asyncio.sleep(0)
        peer, packet=packet_from(qtbot,server,peers)
        assert packet['automatic'] is False and packet['activity']=='idle'
        acknowledge(peer,packet,changes={'gesture':gesture.value})
        qtbot.waitUntil(lambda:not c._busy)
        assert (await task).outcome=='applied'
    assert c._sequence==10  # six gestures plus four sustained poses, one request each


def test_actualizar_mismo_estado_no_reinicia_contexto(qtbot, ipc):
    from asuna.core.avatar import AvatarActivity
    from asuna.interfaces.desktop.views.conversation import ConversationView
    from asuna.interfaces.desktop.controllers.conversation import ConversationState
    from test_desktop_conversation_view import _snap
    c, server, peers=v4(ipc)
    view=ConversationView();qtbot.addWidget(view);view.show()
    view.avatar_context_changed.connect(c.invalidate_context)
    view.avatar_activity_requested.connect(c.set_activity)
    snapshot=_snap(estado=ConversationState.SENDING,pensando=True)
    view.render(snapshot); generation=c._context_generation
    view.render(snapshot);view.render(snapshot)
    assert c._context_generation==generation and c._activity is AvatarActivity.PROCESSING
