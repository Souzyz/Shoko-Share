"""Other-window references use observed identities, not arbitrary open apps."""
from datetime import timedelta
from dataclasses import replace

import pytest

from asuna.hands.models import TaskState
from test_hands_resource_context import do
from test_hands_conversation import compose
from test_conversation import NOW, db, persona_dir  # noqa: F401


@pytest.mark.parametrize('single_task', [True, False])
async def test_other_window_can_refer_across_tasks_without_repeating_app_names(db, persona_dir, monkeypatch, single_task):
    monkeypatch.setattr('asuna.hands.runner.GUARD_GRACE_S', 0)
    conversation, provider, service, desktop = compose(db, persona_dir)
    try:
        if single_task:
            await do(conversation, service, 'Abre la aplicación de prueba y abre el bloc de notas')
        else:
            await do(conversation, service, 'Abre la aplicación de prueba')
            await do(conversation, service, 'Abre el bloc de notas')
        sample = next(w.info for w in desktop.wins.values() if w.info.class_name == 'ShokoSampleApp')
        foreign = desktop.add_foreign('other.exe', 'Not part of this conversation')
        await desktop.focus(foreign.hwnd, foreign.pid)
        captured = []
        async def vision(capture):
            captured.append(capture.hwnd)
            return 'La ventana de prueba.'
        service.ports.describe_vision = vision
        result = await do(conversation, service, 'Mira la otra ventana')
        assert result.state is TaskState.COMPLETED and captured == [sample.hwnd]
        assert provider.call_count == 0
    finally:
        await service.aclose()


@pytest.mark.parametrize('cause', ['single', 'expired', 'other_chat', 'three', 'closed', 'replacement'])
async def test_other_window_requires_two_recent_observed_identities(db, persona_dir, monkeypatch, cause):
    monkeypatch.setattr('asuna.hands.runner.GUARD_GRACE_S', 0)
    conversation, provider, service, desktop = compose(db, persona_dir)
    try:
        await do(conversation, service, 'Abre la aplicación de prueba')
        sample = next(w.info for w in desktop.wins.values() if w.info.class_name == 'ShokoSampleApp')
        if cause != 'single':
            await do(conversation, service, 'Abre el bloc de notas')
        if cause == 'expired':
            later = service.now() + timedelta(minutes=16)
            service._clock = lambda: later
        elif cause == 'three':
            await do(conversation, service, 'Abre Spotify')
        elif cause == 'closed':
            del desktop.wins[sample.hwnd]
        elif cause == 'replacement':
            desktop.wins[sample.hwnd].info = replace(sample, pid=sample.pid + 1)
        reply = await conversation.handle('s2' if cause == 'other_chat' else 's1', 'Mueve la otra ventana al otro monitor', now=NOW)
        assert not reply.hands_task_id and provider.call_count == 0
    finally:
        await service.aclose()
