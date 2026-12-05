"""Actual study buttons → controller/facade/core → admitted text and export source."""
import json

import pytest

from test_study_desktop import compose_ui
from test_desktop_conversation_controller import drain
from test_pdf_documents import write_pdf, db, persona_dir


PRACTICE = {'questions': [
    {'question': 'Q1: What is 2 × 4?', 'answer': 'A1: 8.'},
    {'question': 'Q2: What is 8 / 4?', 'answer': 'A2: 2.'},
    {'question': 'Q3: What is 8 / 2?', 'answer': 'A3: 4.'},
]}
REVIEW = {'reading': 'Read the relation V = I × R.',
          'practice': 'Use two amperes and four ohms to calculate eight volts.',
          'recall': 'Explain the relationship without looking at the page.'}


async def ready(qtbot, db, persona_dir, tmp_path):
    (persona_dir / 'preferencias.yaml').write_text(
        'idioma:\n  principal: en\n  responder_en_idioma_del_mensaje: false\n', encoding='utf-8')
    values = await compose_ui(qtbot, db, persona_dir)
    window, desk, chat, study, tracker, facade, provider = values
    session = chat.current_snapshot().session_activa
    await facade.create_study_space(session, 'Física ficticia')
    doc = await facade.add_study_document(session, str(write_pdf(tmp_path / 'source.pdf',
        ('Ohm law: V = I x R. 2 amperes times 4 ohms gives 8 volts.',))))
    study.refresh()
    await drain(tracker)
    assert desk.isVisible() and desk.tasks[2].isEnabled()
    return values, session, doc


@pytest.mark.parametrize('button,payload', [(2, PRACTICE), (3, REVIEW)])
async def test_study_button_transports_task_and_exports_only_rendered_answer(
        qtbot, db, persona_dir, tmp_path, button, payload):
    values, session, doc = await ready(qtbot, db, persona_dir, tmp_path)
    window, desk, chat, study, tracker, facade, provider = values
    exports = []
    window.conversation.study_result.connect(exports.append)
    provider._script = [json.dumps(payload)]
    try:
        desk.tasks[button].click()
        await drain(tracker)
        assert provider.call_count == 1
        request = provider.captured_requests[0]
        assert 'Write the content in English.' in request.messages[-1].content
        thread = await facade.get_thread(session)
        assert len(thread.turnos) == 2
        answer = thread.turnos[-1].texto
        assert 'source.pdf' in answer and 'páginas 1 de 1' in answer
        assert '"questions"' not in answer and '"reading"' not in answer
        actual = [item for item in exports if item is not None]
        assert len(actual) == 1
        assert (actual[0].document_id, actual[0].page, actual[0].markdown) == (doc.id, 1, answer)
        if button == 2:
            assert answer.index('Q3:') < answer.index('A1:') < answer.index('A3:')
        else:
            assert all(value in answer for value in ('0–5 min', '5–15 min', '15–20 min', 'Total: 20 minutes.'))
    finally:
        await study.aclose()
        await chat.aclose()


async def test_invalid_structure_is_not_exported_or_persisted_and_next_button_recovers(
        qtbot, db, persona_dir, tmp_path):
    values, session, doc = await ready(qtbot, db, persona_dir, tmp_path)
    window, desk, chat, study, tracker, facade, provider = values
    exports = []
    window.conversation.study_result.connect(exports.append)
    private_marker = 'INVALID_SYNTHETIC_STUDY_PAYLOAD'
    provider._script = [json.dumps({'questions': [{'question': private_marker, 'answer': 'bad'}]}),
                        json.dumps(PRACTICE)]
    try:
        desk.tasks[2].click()
        await drain(tracker)
        assert provider.call_count == 1
        assert not (await facade.get_thread(session)).turnos
        assert not [item for item in exports if item is not None]
        assert all(private_marker not in turn.texto for turn in chat.current_snapshot().turnos)
        window.study_action.trigger()
        await drain(tracker)
        assert desk.tasks[2].isEnabled()
        desk.tasks[2].click()
        await drain(tracker)
        assert provider.call_count == 2
        assert len((await facade.get_thread(session)).turnos) == 2
        assert len([item for item in exports if item is not None]) == 1
    finally:
        await study.aclose()
        await chat.aclose()
