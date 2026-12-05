"""Dos correcciones de uso: autorreferencia y seguir el envío aceptado."""
import asyncio
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication, QWidget

from asuna.core.avatar import AvatarCommand, AvatarReceipt, avatar_reply
from asuna.interfaces.desktop.conversation_binder import ConversationBinder
from asuna.interfaces.desktop.controllers.conversation import ConversationController
from asuna.interfaces.desktop.views.conversation import ConversationView
from test_avatar_interaction import state
from test_desktop_conversation_controller import FakeFacade, Tracker, sess, turn, reply, drain
from test_desktop_conversation_view import _snap
from test_presence_transaccional import db, persona_dir, build, Proveedor, NOW


def test_persona_activa_y_factory_hablan_en_primera_persona():
    root=Path(__file__).resolve().parents[1]
    active=(root/'persona/comunicacion.md').read_bytes()
    assert active==(root/'src/asuna/persona/factory/comunicacion.md').read_bytes()
    text=active.decode('utf-8')
    assert 'conmigo' in text
    assert 'puedo decir «mi avatar»' not in text
    assert 'acotaciones teatrales' in text and 'ni digo que veo al usuario' in text


@pytest.mark.parametrize('integrated',[True,False])
async def test_guia_en_peticion_real_sin_inventar_visibilidad(db,persona_dir,integrated):
    provider=Proveedor();core=build(db,persona_dir,provider)
    core.set_avatar_integrated(integrated)
    result=await core.handle('ficticia','Hola, Shoko.',now=NOW)
    assert result.llm_called and provider.call_count==1
    text=provider.systems[0]
    assert 'puedes llamarlo mi avatar' not in text
    if integrated:
        assert 'el usuario puede verte' in text and 'Habla en primera persona' in text
    else:
        assert 'no afirmes que se muestra' in text
        assert 'el usuario puede verte' not in text


@pytest.mark.parametrize('command,changes,expected',[
    (AvatarCommand.PAUSAR,{'paused':True},'Me quedé quieta.'),
    (AvatarCommand.REANUDAR,{},'Volví a moverme.'),
    (AvatarCommand.ESTADO,{'paused':True},'Estoy en pausa.'),
])
def test_respuestas_locales_en_primera_persona(command,changes,expected):
    text=avatar_reply(command,AvatarReceipt(outcome='applied',state=state(**changes)))
    assert text.startswith(expected)
    assert 'mi avatar' not in text.casefold()
    # La falta de acuse sigue sin transformarse en una afirmación de acción.
    assert 'No pude comprobar' in avatar_reply(command,AvatarReceipt(outcome='unknown'))


def gui():
    for _ in range(8): QApplication.processEvents()


class Facade(FakeFacade):
    async def send_message(self,sid,text):
        response=await super().send_message(sid,text)
        if response.persistida:
            self.threads[sid].extend([turn('user',text),turn('assistant',response.texto)])
        return response


async def setup(qtbot):
    facade=Facade();facade.sessions=[sess('A',16)]
    facade.threads['A']=[turn('assistant',f'Entrada ficticia {i}. '+('Texto para probar la lectura. '*20)) for i in range(16)]
    facade.send_gate=asyncio.Event()
    facade.send_replies=[reply(texto='Respuesta nueva. '+('Paso explicado. '*80))]
    view=ConversationView();qtbot.addWidget(view);view.resize(900,600);view.show()
    tracker=Tracker()
    binder=ConversationBinder(view,on_ember=lambda _:None,on_chip=lambda _:None)
    controller=ConversationController(facade,binder,tracker.spawn,availability='disponible')
    binder.attach(controller);controller.start();await drain(tracker);gui()
    bar=view._scroll.verticalScrollBar()
    assert bar.maximum()>500  # evita un verde vacío con un hilo que cabe
    bar.setValue(0);gui();assert bar.value()==0
    return facade,view,controller,tracker,bar


@pytest.mark.parametrize('instant',[False,True])
async def test_enviar_desde_historial_baja_y_sigue_respuesta(qtbot,instant):
    facade,view,controller,tracker,bar=await setup(qtbot)
    try:
        if instant: facade.send_gate.set()
        view.set_draft('Explícame otro ejemplo.');view._send_button.click()
        if not instant:
            gui();assert bar.value()==bar.maximum() # el usuario + Pensando visibles
            facade.send_gate.set()
        await drain(tracker);gui()
        assert facade.calls['send']==1 and view.input_text()==''
        assert bar.value()==bar.maximum()
        bodies=[w for w in view.findChildren(QWidget) if w.objectName()=='threadBody']
        assert any('Respuesta nueva.' in w.toPlainText() for w in bodies)
    finally:
        facade.send_gate.set();await controller.aclose()


async def test_lectura_manual_durante_espera_no_es_arrastrada(qtbot):
    facade,view,controller,tracker,bar=await setup(qtbot)
    try:
        view.set_draft('Un ejemplo más.');view._send_button.click();gui()
        bar.setValue(0);gui()  # el usuario decide volver a leer después de enviar
        facade.send_gate.set();await drain(tracker);gui()
        assert bar.value()==0
    finally:
        facade.send_gate.set();await controller.aclose()


async def test_enviar_vacio_o_render_de_aviso_no_desplaza(qtbot):
    facade,view,controller,tracker,bar=await setup(qtbot)
    try:
        view.set_draft('  ');view._send_button.click();gui()
        assert facade.calls['send']==0 and bar.value()==0
        view.render(_snap(turnos=controller._turnos,aviso='Aviso ficticio.'));gui()
        assert bar.value()==0
    finally:
        await controller.aclose()


async def test_fondo_sigue_cambios_tardios_de_altura_y_lectura_manual(qtbot):
    facade, view, controller, tracker, bar = await setup(qtbot)
    try:
        view.set_draft('Explícame otro ejemplo.')
        view._send_button.click()
        facade.send_gate.set()
        await drain(tracker)
        gui()
        assert bar.value() == bar.maximum()
        previous_max = bar.maximum()
        view.resize(760, 550)
        gui()
        assert bar.maximum() > previous_max
        assert bar.value() == bar.maximum()
        # Cambiar geometría no anula una lectura manual hacia arriba.
        bar.setValue(0)
        view.resize(900, 600)
        gui()
        assert bar.value() == 0
        # Volver manualmente abajo reactiva el seguimiento del fondo.
        bar.setValue(bar.maximum())
        view.resize(760, 550)
        gui()
        assert bar.value() == bar.maximum()
    finally:
        facade.send_gate.set()
        await controller.aclose()


async def test_error_del_proveedor_se_muestra_al_final(qtbot):
    facade, view, controller, tracker, bar = await setup(qtbot)
    try:
        facade.send_raises = RuntimeError('fallo ficticio')
        view.set_draft('Otra pregunta.')
        view._send_button.click()
        facade.send_gate.set()
        await drain(tracker)
        gui()
        assert facade.calls['send'] == 1
        assert bar.value() == bar.maximum()
        assert not controller._snapshot().pensando
        assert not any('Respuesta nueva.' in t.texto for t in controller._turnos)
        assert controller._snapshot().aviso == 'No pude completar el envío; inténtalo de nuevo.'
    finally:
        facade.send_gate.set()
        await controller.aclose()
