"""Borrado explícito del historial, con perfiles ficticios y fachada real."""
import asyncio
import pytest
from test_presentation_facade import make, FakeConversation
from asuna.interfaces.presentation.results import CommandStatus


async def test_borra_solo_la_sesion_y_el_resumen(tmp_path):
    db, facade, mem, rem, session, clock = await make(tmp_path)
    try:
        a = await facade.create_session()
        b = await facade.create_session()
        await session.update_summary(a.session_id, 'Resumen ficticio')
        assert await facade.delete_session(a.session_id) == CommandStatus.OK
        assert [x.session_id for x in await facade.list_sessions()] == [b.session_id]
        assert await facade.delete_session(a.session_id) == CommandStatus.GONE
        reply = await facade.send_message(a.session_id, 'No resucitar')
        assert not reply.persistida and facade._conversation.calls == 0
    finally:
        await db.close()


async def test_no_borra_propuesta_pendiente(tmp_path):
    db, facade, mem, rem, session, clock = await make(tmp_path)
    try:
        a = await facade.create_session()
        await rem.propose(a.session_id, 'recuérdame llamar a mamá hoy a las 8 pm')
        assert await facade.get_pending_confirmation(a.session_id) is not None
        assert await facade.delete_session(a.session_id) == CommandStatus.UNAVAILABLE
        assert len(await facade.list_sessions()) == 1
    finally:
        await db.close()


async def test_no_borra_mientras_responde(tmp_path):
    entered, release = asyncio.Event(), asyncio.Event()
    class Slow(FakeConversation):
        async def handle(self, *a, **kw):
            entered.set()
            await release.wait()
            return await super().handle(*a, **kw)
    db, facade, *_ = await make(tmp_path, conversation=Slow())
    try:
        a = await facade.create_session()
        task = asyncio.create_task(facade.send_message(a.session_id, 'Hola'))
        await entered.wait()
        assert await facade.delete_session(a.session_id) == CommandStatus.UNAVAILABLE
        release.set()
        await task
        assert await facade.delete_session(a.session_id) == CommandStatus.OK
    finally:
        release.set()
        await task
        await db.close()


async def test_controlador_elimina_y_abre_otra_sin_resucitar(tmp_path):
    from asuna.interfaces.desktop.controllers.conversation import ConversationController
    from test_desktop_conversation_controller import FakeView, Tracker
    db, facade, *_ = await make(tmp_path)
    view, tracker = FakeView(), Tracker()
    controller = ConversationController(facade, view, tracker.spawn)
    async def settle():
        for _ in range(6):
            await asyncio.gather(*list(tracker.tasks))
            await asyncio.sleep(0)
    try:
        controller.start(); await settle()
        old = view.last.session_activa
        controller.delete_session('otra')  # no se borra una selección ajena
        assert len(tracker.tasks) == 1
        controller.delete_session(old)
        assert view.last.eliminando and not view.last.puede_enviar
        assert not controller.send('No debe salir')
        controller.new_session(); controller.select_session('otra')
        controller.delete_session(old)  # doble clic: no segunda operación
        await settle()
        assert view.last.session_activa != old
        assert len(view.last.sesiones) == 1
        assert not view.last.eliminando and view.last.puede_enviar
        assert not view.last.turnos
    finally:
        await controller.aclose(); await db.close()


def test_dialogo_eliminar_es_explicito_y_predeterminado_conservar(qapp, monkeypatch):
    from asuna.interfaces.desktop.views.conversation import ConversationView, QMessageBox
    from test_desktop_conversation_binder import _snap
    view = ConversationView(); view.render(_snap())
    sent = []; view.delete_session_requested.connect(sent.append)
    def choose_no(dialog):
        assert dialog.defaultButton() is dialog.button(QMessageBox.StandardButton.No)
        assert 'Cuaderno' in dialog.informativeText()
        return QMessageBox.StandardButton.No
    monkeypatch.setattr(QMessageBox, 'exec', choose_no)
    view._delete_button.click(); assert sent == []
    monkeypatch.setattr(QMessageBox, 'exec', lambda _: QMessageBox.StandardButton.Yes)
    view._delete_button.click(); assert sent == ['A']
    view.render(_snap(pensando=True, puede_enviar=False))
    view._delete_button.click(); assert sent == ['A']
    view.close()


async def test_fallo_de_borrado_no_se_convierte_en_exito_ni_recreacion(tmp_path, monkeypatch):
    db, facade, mem, rem, session, clock = await make(tmp_path)
    try:
        a = await facade.create_session()
        async def broken(_): raise OSError('fallo ficticio')
        monkeypatch.setattr(session, 'clear', broken)
        with pytest.raises(OSError): await facade.delete_session(a.session_id)
        assert await facade.delete_session(a.session_id) == CommandStatus.UNAVAILABLE
        assert not (await facade.send_message(a.session_id, 'hola')).persistida
        assert len(await facade.list_sessions()) == 1
    finally:
        await db.close()


async def test_borrar_no_olvida_memoria_guardada(tmp_path):
    from test_presentation_facade import save
    from asuna.core.memory.models import MemoryClass
    from asuna.storage.repos.memories import MemoriesRepo
    db, facade, mem, rem, session, clock = await make(tmp_path)
    try:
        a = await facade.create_session()
        mid = await save(mem, a.session_id, 'Me gusta el ajedrez', MemoryClass.PREFERENCE)
        assert await facade.delete_session(a.session_id) == CommandStatus.OK
        assert await MemoriesRepo(db).get('max', mid) is not None
    finally:
        await db.close()


async def test_no_borra_reserva_de_enlace_sin_tarjeta_desktop(tmp_path):
    from test_presentation_facade import save, KEY
    from asuna.core.memory.links import MemoryLinkService
    from asuna.core.memory.models import MemoryClass
    from asuna.security.crypto import FieldCrypto
    from asuna.security.keyed_digest import KeyedDigest
    from asuna.storage.repos.memory_links import MemoryLinksRepo
    from asuna.storage.repos.memories import MemoriesRepo
    from asuna.storage.repos.proposal_reservations import ProposalReservationsRepo

    db, facade, mem, rem, session, clock = await make(tmp_path)
    try:
        sid = (await facade.create_session()).session_id
        a = await save(mem, 'seed-a', 'Me gusta el piano', MemoryClass.PREFERENCE)
        b = await save(mem, 'seed-b', 'Me gusta el jazz', MemoryClass.PREFERENCE)
        links = MemoryLinkService(
            MemoryLinksRepo(db), MemoriesRepo(db), ProposalReservationsRepo(db),
            FieldCrypto(KEY), KeyedDigest(KEY), owner_id='max', clock=clock,
            max_proposals_per_hour=50,  # dos altas previas; no probar aquí la cuota
        )
        await links.propose(sid, a, b)
        # Una propuesta conversacional no tiene por qué tener tarjeta Desktop.
        assert await facade.get_pending_confirmation(sid) is None
        assert await facade.delete_session(sid) == CommandStatus.UNAVAILABLE
        assert sid in {item.session_id for item in await facade.list_sessions()}
        other = (await facade.create_session()).session_id
        assert await facade.delete_session(other) == CommandStatus.OK
        clock.advance(hours=24)  # la reserva vencida no bloquea el borrado
        assert await facade.delete_session(sid) == CommandStatus.OK
    finally:
        await db.close()
