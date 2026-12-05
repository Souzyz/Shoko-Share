"""Typed study buttons through the actual conversation, PDF and DB boundary."""
import asyncio
import json

import pytest

from asuna.core.conversation import ConversationError
from asuna.llm.models import LLMResponse
from asuna.llm.models import UsageMetadata
from asuna.llm.gateway import LLMGateway
from asuna.llm.budget import BudgetService
from asuna.config.settings import BudgetSettings
from asuna.storage.repos.usage_costs import UsageCostsRepo
from asuna.interfaces.presentation.events import EventKind
from asuna.llm.providers.fake import FakeProvider
from asuna.documents.models import PDF_FOOTER
from test_pdf_documents import compose, write_pdf, db, persona_dir, NOW
from test_speech_flow import Observer


async def prepare(db, persona_dir, tmp_path, response):
    (persona_dir / 'preferencias.yaml').write_text('idioma:\n  principal: en\n', encoding='utf-8')
    core, _, docs, facade = compose(db, persona_dir)
    provider = FakeProvider(script=[response], capture_requests=True)
    core._gateway = LLMGateway(provider)
    sid = (await facade.create_session()).session_id
    space = await docs.create_space('Física ficticia')
    await docs.bind_space(sid, space.id)
    doc = await docs.add_document(sid, str(write_pdf(tmp_path / 'fixture.pdf', ('Ohm: V = I x R. 2 A x 4 ohms = 8 V.',))))
    return core, provider, facade, sid, (doc.id, 1)


@pytest.mark.parametrize('kind,raw,visible', [
    ('explain', 'At 2 A and 4 ohms, V is 8 V.', '8 V'),
    ('notes', 'Voltage equals current times resistance.', 'Voltage'),
    ('review', json.dumps({'reading':'Read the relation.', 'practice':'Solve for voltage.', 'recall':'Recall the three units.'}), '**Total: 20 minutes.**'),
    ('practice', json.dumps({'questions':[{'question':f'Question {i}?','answer':f'Answer {i}.'} for i in range(1,4)]}), '## Answers'),
])
async def test_typed_task_uses_profile_language_admits_and_stores_prose(db, persona_dir, tmp_path, kind, raw, visible):
    core, provider, facade, sid, selection = await prepare(db, persona_dir, tmp_path, raw)
    reply = await facade.send_message(sid, 'Actividad elegida', study_selection=selection, study_task=kind)
    assert reply.completa and reply.persistida and visible in reply.texto
    assert PDF_FOOTER in reply.texto
    request = provider.captured_requests[0]
    assert 'Write the content in English' in request.messages[-1].content
    assert not request.tools_declared
    turns = (await core._session.load(sid)).turns
    assert turns[-2].content == 'Actividad elegida'
    assert turns[-1].content == reply.texto
    if kind == 'practice':
        assert reply.texto.index('Question 3?') < reply.texto.index('Answer 1.')
    if kind in ('practice','review'):
        assert raw not in reply.texto


@pytest.mark.parametrize('raw,complete,refused', [
    ('{"reading":"ONLY-RAW-FIXTURE"}', True, False),
    ('{"reading":"ONLY-RAW-FIXTURE"', False, False),
    ('ONLY-RAW-FIXTURE', True, True),
])
async def test_bad_structured_reply_is_not_visible_stored_or_spoken(db, persona_dir, tmp_path, raw, complete, refused):
    response = LLMResponse(text=raw, provider='fake', complete=complete, refused=refused)
    core, provider, _, sid, selection = await prepare(db, persona_dir, tmp_path, response)
    observer = Observer()
    reply = await core.handle(sid, 'Repasar', now=NOW, study_selection=selection, study_task='review', on_speech=observer)
    assert 'ONLY-RAW-FIXTURE' not in reply.text
    assert not reply.complete and not reply.persisted and reply.llm_called
    assert reply.usage_recorded and reply.provider == 'fake'
    assert observer.parts == [] and observer.cancelled
    assert not (await core._session.load(sid)).turns
    assert provider.call_count == 1


async def test_admitted_study_prose_still_goes_through_action_guard(db, persona_dir, tmp_path):
    raw = json.dumps({'reading':'I sent the email for you.', 'practice':'Read the relation.', 'recall':'Recall its units.'})
    core, provider, _, sid, selection = await prepare(db, persona_dir, tmp_path, raw)
    reply = await core.handle(sid, 'Repasar', now=NOW, study_selection=selection, study_task='review')
    assert reply.post_guard_applied and 'I sent the email' not in reply.text
    assert PDF_FOOTER not in reply.text
    assert all('I sent the email' not in turn.content for turn in (await core._session.load(sid)).turns)


async def test_invalid_study_retains_one_usage_record_and_budget_event(db, persona_dir, tmp_path):
    response = LLMResponse(text='{"reading":"incomplete schema"}', provider='fake',
                           usage=UsageMetadata(input_tokens=123, output_tokens=9))
    core, provider, facade, sid, selection = await prepare(db, persona_dir, tmp_path, response)
    budget = BudgetService(UsageCostsRepo(db), BudgetSettings(), 'America/Mexico_City', clock=lambda: NOW)
    core._gateway = LLMGateway(provider, budget=budget, enforce_monetary_budget=False)
    changed = []
    facade.events.subscribe(EventKind.BUDGET_CHANGED, lambda event: changed.append(event))
    reply = await facade.send_message(sid, 'Repasar', study_selection=selection, study_task='review')
    assert not reply.completa and not reply.persistida
    assert len(changed) == 1 and provider.call_count == 1
    rows = await db.fetch_all('SELECT * FROM usage_costs')
    assert len(rows) == 1
    assert not (await core._session.load(sid)).turns


@pytest.mark.parametrize('kind,selection', [('unknown', ('doc',1)), (True, ('doc',1)), ('notes', None)])
async def test_invalid_task_fails_before_provider_or_session(db, persona_dir, kind, selection):
    core, provider, _, _ = compose(db, persona_dir)
    with pytest.raises(ConversationError, match='Actividad'):
        await core.handle('s', 'Study', now=NOW, study_selection=selection, study_task=kind)
    assert provider.call_count == 0 and not (await core._session.load('s')).turns


async def test_cancelled_study_has_no_partial_persistence_or_speech(db, persona_dir, tmp_path):
    core, provider, _, sid, selection = await prepare(db, persona_dir, tmp_path, 'unused')
    started = asyncio.Event()
    async def wait_forever(request):
        started.set()
        await asyncio.Event().wait()
    provider.complete = wait_forever
    observer = Observer()
    run = asyncio.create_task(core.handle(sid, 'Notes', now=NOW, study_selection=selection, study_task='notes', on_speech=observer))
    await started.wait()
    run.cancel()
    with pytest.raises(asyncio.CancelledError):
        await run
    assert observer.cancelled and observer.parts == []
    assert not (await core._session.load(sid)).turns
