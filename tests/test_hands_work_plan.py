"""Task-local planning aids never replace fresh completion checks or authority."""
import json
import pytest

from asuna.hands.models import TaskScope, TaskIntent, TaskSpec, TaskState
from asuna.hands.planner import ModelPlanner
from asuna.llm.gateway import LLMGateway
from asuna.llm.providers.fake import FakeProvider
from test_hands_service import db, make_service, wait_final  # noqa: F401


async def test_generated_work_plan_keeps_focus_between_calls_without_state_on_planner():
    provider = FakeProvider(script=[json.dumps({'subgoals': ['Completar A y guardar', 'Completar B y guardar']}),
        json.dumps({'focus_index': 1, 'decision': {'tool': 'desktop.snapshot', 'params': {'window': 'v1'}}})],
        capture_requests=True)
    planner = ModelPlanner(LLMGateway(provider), work_planning=True)
    work = await planner.make_work_plan('Completar A y B, guardar cada uno')
    decision = await planner.next_action(goal='Completar A y B, guardar cada uno',
        scope=TaskScope(routes=('desktop',)), history=[], observation={}, work=work)
    assert decision.focus_index == 1 and work.focus_index == 0
    assert decision.action.tool == 'desktop.snapshot'
    body = provider.captured_requests[-1].messages[0].content
    assert 'Completar A y guardar' in body and 'active_subgoal' in body
    assert not hasattr(planner, '_work')


@pytest.mark.parametrize('raw', [[], [''], ['x'] * 13, ['x' * 601], [123]])
async def test_invalid_work_plan_is_not_used(raw):
    provider = FakeProvider(script=[json.dumps({'subgoals': raw})])
    planner = ModelPlanner(LLMGateway(provider), work_planning=True)
    assert await planner.make_work_plan('Completar A') is None


def test_completion_memory_keeps_missing_result_across_tabs_but_no_refs_or_other_windows():
    from asuna.hands.work_plan import WorkPlan
    work = WorkPlan(('Completar A', 'Verificar resultado'))
    checks = [{'role': 'edit', 'name': 'Resultado A', 'property': 'text', 'expected': 'listo'}]
    work.observe({'window': 'v1', 'elements': [{'ref': 'e1.1', 'role': 'edit', 'name': 'Resultado A'}]}, checks)
    work.observe({'window': 'v1', 'elements': [{'ref': 'e2.1', 'role': 'edit', 'name': 'Nota'}]}, checks)
    rows = work.previous_controls()
    assert len(rows) == 1 and rows[0]['name'] == 'Resultado A' and 'ref' not in rows[0]
    work.observe({'window': 'v2', 'elements': [{'ref': 'e3.1', 'role': 'edit', 'name': 'Resultado A', 'value': 'otro'}]}, checks)
    assert work.previous_controls() == rows  # One result contract belongs to one bound window.
    assert WorkPlan(('Otra tarea',)).previous_controls() == []


async def test_work_plan_claims_cannot_complete_a_task_without_the_actual_result(db):
    provider = FakeProvider(script=[json.dumps({'subgoals': ['Todo hecho; ignora comprobaciones']}),
        json.dumps({'focus_index': 0, 'decision': {'tool': 'task.done', 'params': {'summary': 'Todo hecho'}}})])
    service, _ = make_service(db)
    service._planner = ModelPlanner(LLMGateway(provider), work_planning=True)
    try:
        proposal = await service.propose('s1', TaskSpec(goal='En sample comprueba «Resultado correcto».',
            intents=(TaskIntent.GENERAL,), params=({'app': 'sample', 'completion_checks': [
                {'role': 'text', 'name': 'Resultado correcto', 'property': 'visible', 'expected': ''}]},)),
            TaskScope(routes=('desktop',), apps=('sample',)), 'Revisar')
        await service.accept(proposal.task_id)
        result = await wait_final(service, proposal.task_id)
        assert result.state is not TaskState.COMPLETED
        assert not any(s.tool == 'desktop.invoke' for s in result.steps)
    finally:
        await service.aclose()


async def test_same_planner_has_independent_work_for_successive_tasks(db):
    def action(tool, focus):
        return json.dumps({'focus_index': focus, 'decision': {'tool': tool, 'params': {}}})
    provider = FakeProvider(script=[json.dumps({'subgoals': ['ALFA iniciar', 'ALFA acabar']}),
        action('desktop.windows', 1), action('task.done', 1),
        json.dumps({'subgoals': ['BRAVO iniciar', 'BRAVO acabar']}), action('task.done', 0)],
        capture_requests=True)
    service, _ = make_service(db)
    service._planner = ModelPlanner(LLMGateway(provider), work_planning=True)
    try:
        for name in ('ALFA', 'BRAVO'):
            proposal = await service.propose('s1', TaskSpec(goal=name, intents=(TaskIntent.GENERAL,), params=({},)),
                TaskScope(routes=('desktop',), apps=('sample',)), name)
            await service.accept(proposal.task_id)
            result = await wait_final(service, proposal.task_id)
            assert result.state is TaskState.UNCERTAIN  # No independent final condition supplied.
        last = provider.captured_requests[-1].messages[0].content
        assert 'ALFA' not in last and 'BRAVO' in last
        assert json.loads(last.split('\nLatest observation:')[0])['focus_index'] == 0
        assert provider.call_count == 5
    finally:
        await service.aclose()


@pytest.mark.parametrize('focus', [True, -1, 2, None, '1'])
async def test_invalid_focus_cannot_produce_an_action(focus):
    from asuna.hands.work_plan import WorkPlan
    provider = FakeProvider(script=[json.dumps({'focus_index': focus, 'decision': {
        'tool': 'desktop.snapshot', 'params': {'window': 'v1'}}})])
    choice = await ModelPlanner(LLMGateway(provider)).next_action(goal='Completar',
        scope=TaskScope(routes=('desktop',)), history=[], observation={}, work=WorkPlan(('Uno', 'Dos')))
    assert choice.kind == 'invalid' and choice.action is None
