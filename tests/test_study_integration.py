"""Production facade/core tests: explicit source identity, persistent subjects."""
import asyncio

import pytest

from asuna.documents.models import PdfError
from asuna.interfaces.desktop.controllers.study import TASKS
from test_pdf_documents import compose, write_pdf, db, persona_dir


async def setup_space(db, persona_dir, tmp_path):
    core, provider, documents, facade = compose(db, persona_dir)
    session = await facade.create_session()
    space = await facade.create_study_space(session.session_id, 'Biología')
    first = await facade.add_study_document(session.session_id, str(write_pdf(tmp_path / 'notes.pdf',
        ('FIRST-DOC-ENERGY: mitochondria provides energy.', 'SECOND-PAGE: chloroplasts capture light.'))))
    other = tmp_path / 'other'
    other.mkdir()
    second = await facade.add_study_document(session.session_id, str(write_pdf(other / 'notes.pdf',
        ('OTHER-DOC: membranes delimit cells.',))))
    return core, provider, documents, facade, session.session_id, space, first, second


@pytest.mark.parametrize('kind', list(TASKS))
async def test_study_actions_use_selected_document_and_page(db, persona_dir, tmp_path, kind):
    core, provider, documents, facade, session, space, first, second = await setup_space(db, persona_dir, tmp_path)
    reply = await facade.send_message(session, TASKS[kind], study_selection=(first.id, 2))
    assert reply.persistida and reply.completa
    assert len(provider.captured_requests) == 1, reply.texto
    messages = provider.captured_requests[0].messages
    reference = '\n'.join(message.content for message in messages if 'study_documents' in (message.content or ''))
    assert 'SECOND-PAGE' in reference and 'FIRST-DOC-ENERGY' not in reference and 'OTHER-DOC' not in reference
    assert first.id in reference and second.id not in reference
    assert 'páginas 2 de 2' in reply.texto
    assert (await facade.read_study_page(session, second.id, 1)).text.startswith('OTHER-DOC')


async def test_subjects_and_multiple_documents_reopen_without_crossing_sessions(db, persona_dir, tmp_path):
    core, provider, documents, facade, session, space, first, second = await setup_space(db, persona_dir, tmp_path)
    another = await facade.create_session()
    assert await facade.get_study_space(another.session_id) is None
    assert await facade.list_study_documents(another.session_id) == ()
    with pytest.raises(PdfError):
        await facade.read_study_page(another.session_id, first.id, 1)
    await facade.select_study_space(another.session_id, space.id)
    assert len(await facade.list_study_documents(another.session_id)) == 2
    assert await facade.remove_study_document(session, first.id)
    assert [item.id for item in await facade.list_study_documents(another.session_id)] == [second.id]
    with pytest.raises(PdfError):
        await facade.read_study_page(session, first.id, 1)


async def test_subject_mutation_is_excluded_by_accepted_chat_send(db, persona_dir, tmp_path):
    core, provider, documents, facade, session, space, first, second = await setup_space(db, persona_dir, tmp_path)
    started, release = asyncio.Event(), asyncio.Event()
    original = core.handle
    async def delayed(*args, **kwargs):
        started.set()
        await release.wait()
        return await original(*args, **kwargs)
    core.handle = delayed
    task = asyncio.create_task(facade.send_message(session, 'Explica la mitocondria'))
    await started.wait()
    try:
        with pytest.raises(PdfError, match='busy'):
            await facade.remove_study_document(session, first.id)
    finally:
        release.set()
        await task
    assert len(await facade.list_study_documents(session)) == 2


async def test_removed_selection_cannot_fall_back_to_another_document(db, persona_dir, tmp_path):
    core, provider, documents, facade, session, space, first, second = await setup_space(db, persona_dir, tmp_path)
    await facade.remove_study_document(session, first.id)
    reply = await facade.send_message(session, TASKS['explain'], study_selection=(first.id, 1))
    assert not provider.captured_requests
    assert 'ya no está disponible' in reply.texto
