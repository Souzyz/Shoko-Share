"""Local admission fixes structure, not semantic truth or language detection."""
import json

import pytest
from pydantic import ValidationError

from asuna.documents.study_tasks import StudyTask, StudyReplyError, instruction, admit


@pytest.mark.parametrize('kind', ['explain', 'notes', 'practice', 'review'])
@pytest.mark.parametrize('language', ['en', 'es'])
def test_closed_task_has_localized_programmatic_instruction(kind, language):
    task = StudyTask(kind=kind, language=language)
    text = instruction(task)
    assert ('Write the content in English' if language == 'en' else 'Escribe el contenido en español') in text
    assert 'cita la página' not in text
    if language == 'en':
        assert 'Hazme' not in text and 'Prepara' not in text and 'Explica esta' not in text


@pytest.mark.parametrize('kwargs', [
    {'kind': 'shell', 'language': 'en'}, {'kind': 'review', 'language': 'en\nINJECT'},
    {'kind': 'review', 'language': 'en', 'total_minutes': 15},
])
def test_task_does_not_accept_new_actions_or_model_assigned_durations(kwargs):
    with pytest.raises(ValidationError):
        StudyTask(**kwargs)


@pytest.mark.parametrize('language', ['en', 'es'])
def test_review_has_calculated_contiguous_twenty_minute_schedule(language):
    raw = json.dumps({'reading': 'Read V = I × R.', 'practice': 'Compute 2 × 4 = 8.', 'recall': 'Explain the relation.'})
    rendered = admit(StudyTask(kind='review', language=language), raw)
    assert '0–5 min' in rendered and '5–15 min' in rendered and '15–20 min' in rendered
    assert '(5 min)' in rendered and '(10 min)' in rendered
    assert ('Total: 20 minutes' if language == 'en' else 'Total: 20 minutos') in rendered
    assert 'Read V = I × R.' in rendered and 'Compute 2 × 4 = 8.' in rendered
    assert '{' not in rendered


@pytest.mark.parametrize('language', ['en', 'es'])
def test_three_questions_precede_every_answer(language):
    pairs = [{'question': f'QUESTION_{i}?', 'answer': f'ANSWER_{i}.'} for i in range(3)]
    rendered = admit(StudyTask(kind='practice', language=language), json.dumps({'questions': pairs}))
    assert rendered.index('QUESTION_2') < rendered.index('ANSWER_0')
    assert all(rendered.count(f'QUESTION_{i}') == rendered.count(f'ANSWER_{i}') == 1 for i in range(3))
    assert ('## Answers' if language == 'en' else '## Soluciones') in rendered


@pytest.mark.parametrize('raw', [
    '15 min of practice.', '```json\n{}\n```', '{"reading":"a","practice":"b"}',
    '{"reading":"a","practice":"b","recall":"c","minutes":15}',
    '{"reading":"a","practice":"b","recall":"c","reading":"d"}',
    '{"reading":false,"practice":"b","recall":"c"}',
    '{"reading":"a\\n## 15 minutes","practice":"b","recall":"c"}',
    '{"reading":" ","practice":"b","recall":"c"}', 'x' * 8001,
    json.dumps({'reading': 'x' * 801, 'practice': 'b', 'recall': 'c'}),
])
def test_invalid_review_is_not_rendered_and_error_never_echoes_input(raw):
    with pytest.raises(StudyReplyError) as error:
        admit(StudyTask(kind='review', language='en'), raw)
    assert str(error.value) == 'Study response did not satisfy the requested structure.'


@pytest.mark.parametrize('count', [0, 1, 2, 4])
def test_wrong_number_of_practice_items_is_rejected(count):
    raw = json.dumps({'questions': [{'question': 'What?', 'answer': 'Why.'}] * count})
    with pytest.raises(StudyReplyError):
        admit(StudyTask(kind='practice', language='en'), raw)


@pytest.mark.parametrize('kind', ['explain', 'notes'])
def test_plain_study_modes_preserve_reply_and_still_reject_empty(kind):
    task = StudyTask(kind=kind, language='en')
    text = '  V = I × R.\nAn example: 2 A × 4 Ω = 8 V.\n'
    assert admit(task, text) == text
    with pytest.raises(StudyReplyError):
        admit(task, ' \n')
