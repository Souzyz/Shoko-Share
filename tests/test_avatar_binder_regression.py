"""Regresión productiva: el controlador debe atravesar el binder del boot."""
import pytest
from asuna.core.avatar import AvatarGesture
from asuna.interfaces.desktop.app import ensure_conversation
from asuna.interfaces.desktop.views.conversation import ConversationView
from test_desktop_conversation_controller import FakeFacade, reply, sess
from test_desktop_conversation_integration import FakeLifecycle, _chat_spawn, _drain


@pytest.mark.parametrize('accepted', [True, False])
async def test_boot_binder_entrega_gesto_solo_si_corresponde(qapp, accepted):
    view = ConversationView(); view.show()
    gestures = []; view.avatar_gesture_requested.connect(gestures.append)
    facade = FakeFacade(); facade.sessions = [sess('A')]
    facade.send_replies = [reply().model_copy(update={'avatar_gesture': AvatarGesture.EXPLICAR, 'rechazada': not accepted})]
    life = FakeLifecycle()
    controller = ensure_conversation({}, view=view, facade=facade, availability='disponible',
        spawn=_chat_spawn(life), on_ember=lambda _:None, on_chip=lambda _:None)
    try:
        await _drain(life)
        assert controller.send('Ayúdame con binomios')
        await _drain(life)
        assert facade.calls['send'] == 1
        assert gestures == ([AvatarGesture.EXPLICAR] if accepted else [])
    finally:
        await controller.aclose(); view.close()


def test_error_visual_aislado_sin_contenido(caplog):
    from types import SimpleNamespace
    from asuna.interfaces.desktop.conversation_binder import ConversationBinder
    def fail(_): raise RuntimeError('contenido que no debe registrarse')
    binder = ConversationBinder(SimpleNamespace(present_avatar_gesture=fail), on_chip=lambda _:None, on_ember=lambda _:None)
    binder.present_avatar_gesture(AvatarGesture.EXPLICAR)
    assert 'RuntimeError' in caplog.text and 'contenido que' not in caplog.text


async def test_respuesta_no_persistida_por_controlador_real_llega_al_panel(qapp):
    from asuna.interfaces.desktop.floating_avatar import CompanionPanel
    view = ConversationView(); panel = CompanionPanel(); panel.show()
    view.companion_snapshot.connect(panel.render)
    facade = FakeFacade(); facade.sessions = [sess('A')]
    facade.send_replies = [reply().model_copy(update={'texto':'Respuesta recibida', 'persistida':False})]
    life = FakeLifecycle()
    controller = ensure_conversation({}, view=view, facade=facade, availability='disponible',
        spawn=_chat_spawn(life), on_ember=lambda _:None, on_chip=lambda _:None)
    try:
        await _drain(life); assert controller.send('Pregunta ficticia'); await _drain(life)
        assert facade.calls['send'] == 1
        assert panel.body.toPlainText() == 'Respuesta recibida'
        assert 'No guardado' in panel.state.text()
        assert 'no se guardó' in panel.state.toolTip()
    finally:
        await controller.aclose(); panel.close(); view.close()
