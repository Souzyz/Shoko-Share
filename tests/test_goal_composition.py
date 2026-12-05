"""User-facing daily plan through the actual composed app and encrypted store."""
from datetime import date, datetime, time, timezone
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet

from asuna.app import build_app
from asuna.interfaces.presentation.facade import PresentationFacade
from asuna.routine.models import RoutineDraft, RoutineError
from asuna.security.secrets import MasterKey
from test_app_composition import make_settings, persona_dir


NOW = datetime(2026, 9, 21, 2, tzinfo=timezone.utc)


@pytest.fixture
async def composed(tmp_path, persona_dir):
    settings = make_settings(tmp_path, persona_dir)
    settings.memory_functional.semantic_enabled = False
    app = await build_app(settings, master_key=MasterKey(Fernet.generate_key()))
    facade = PresentationFacade.from_app(app)
    facade._clock = lambda: NOW
    yield app, facade
    await app.close()


async def test_daily_brief_uses_real_tasks_and_completed_edits_without_provider(composed):
    app, facade = composed
    session = await facade.create_session()
    task = await facade.create_routine(RoutineDraft(title='BIO-TAREA-FICTICIA', due_date=date(2026, 9, 20)), uuid4().hex)
    block = await facade.create_routine(RoutineDraft(title='ESTUDIO-FICTICIO', kind='study', starts_at=NOW, minutes=30), uuid4().hex)
    await facade.create_routine(RoutineDraft(title='FUTURO-EXCLUIDO', due_date=date(2026, 9, 22)), uuid4().hex)
    today = await facade.get_today()
    assert not today.vacio and '30 min' in today.linea_contexto
    reply = await app.conversation.handle(session.session_id, 'qué tengo hoy', now=NOW)
    assert reply.complete and reply.persisted and not reply.llm_called
    assert 'BIO-TAREA-FICTICIA' in reply.text and 'ESTUDIO-FICTICIO' in reply.text
    assert '20:00' in reply.text and 'FUTURO-EXCLUIDO' not in reply.text
    await facade.finish_routine(task.ref)
    await facade.remove_routine(block.ref)
    reply = await app.conversation.handle(session.session_id, 'what is my plan today', now=NOW)
    assert 'no pending' in reply.text and 'BIO-TAREA-FICTICIA' not in reply.text
    assert not app.provider.captured_requests
    assert (await facade.get_today()).vacio


async def test_daily_brief_contains_actual_confirmed_reminder(composed):
    from asuna.core.reminders.models import RecurrenceKind, StructuredReminderInput
    app, facade = composed
    app.reminder_service._clock = lambda: NOW
    session = await facade.create_session()
    proposal = await app.reminder_service.propose_structured(session.session_id,
        StructuredReminderInput(content='RECORDATORIO-FICTICIO', kind=RecurrenceKind.ONCE,
            date_local=date(2026, 9, 20), time_local=time(21)))
    assert proposal.stage == 'preview'
    await app.reminder_service.confirm(session.session_id)
    plan = await facade.get_routine_day()
    assert plan.reminder_total == 1
    reply = await app.conversation.handle(session.session_id, 'mi plan de hoy', now=NOW)
    assert 'RECORDATORIO-FICTICIO' in reply.text and '21:00' in reply.text
    assert not app.provider.captured_requests


async def test_routine_commands_fail_when_facade_closes(composed):
    app, facade = composed
    facade.begin_closing()
    with pytest.raises(RoutineError):
        await facade.create_routine(RoutineDraft(title='NO-CREAR'), uuid4().hex)
    assert (await app.routine_service.snapshot(now=NOW)).total == 0
