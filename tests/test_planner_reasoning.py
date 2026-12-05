"""Reasoning is explicit, metered normally and limited to planning requests."""
import json
import pytest

from asuna.hands.models import TaskScope
from asuna.hands.planner import ModelPlanner
from asuna.llm.gateway import LLMGateway
from asuna.llm.providers.base import LLMProviderError
from asuna.llm.providers.openai import OpenAIProvider
from test_openai_provider import FakeClient, MODEL, request, text_response
from test_hands_service import db  # noqa: F401


async def test_gateway_delivers_reasoning_without_changing_ordinary_chat():
    client = FakeClient(result=text_response('hola'))
    provider = OpenAIProvider(client, MODEL)
    gateway = LLMGateway(provider)
    plain = request()
    await gateway.complete(system=plain.system, messages=plain.messages, max_tokens=plain.max_tokens)
    await gateway.complete(system=plain.system, messages=plain.messages, max_tokens=4096, reasoning_effort='medium')
    assert 'reasoning' not in client.responses.calls[0]
    assert client.responses.calls[0]['max_output_tokens'] == 512
    assert client.responses.calls[1]['reasoning'] == {'effort': 'medium'}
    assert client.responses.calls[1]['max_output_tokens'] == 4096
    assert all(row['store'] is False for row in client.responses.calls)


async def test_planner_only_deliberates_on_work_plan_and_actions_not_chat_interpretation():
    client = FakeClient(result=text_response('{"is_pc_task":false,"steps":[]}'))
    planner = ModelPlanner(LLMGateway(OpenAIProvider(client, MODEL)), reasoning_effort='medium',
        reasoning_max_tokens=4096, work_planning=True)
    await planner.interpret('Hola', routes=('desktop',))
    assert 'reasoning' not in client.responses.calls[-1]
    client.responses.result = text_response('{"subgoals":["Revisar"]}')
    work = await planner.make_work_plan('Revisar')
    assert client.responses.calls[-1]['reasoning'] == {'effort': 'medium'}
    client.responses.result = text_response(json.dumps({'focus_index': 0, 'decision': {
        'tool': 'desktop.snapshot', 'params': {'window': 'v1'}}}))
    result = await planner.next_action(goal='Revisar', scope=TaskScope(routes=('desktop',)),
        history=[], observation={}, work=work)
    assert result.kind == 'action'
    assert client.responses.calls[-1]['reasoning'] == {'effort': 'medium'}
    assert client.responses.calls[-1]['max_output_tokens'] == 4096


async def test_unsupported_model_rejects_effort_without_sending_request():
    client = FakeClient(result=text_response())
    provider = OpenAIProvider(client, 'unverified-model')
    assert provider.supported_reasoning_efforts == ()
    with pytest.raises(LLMProviderError):
        await provider.complete(request(reasoning_effort='medium'))
    assert client.responses.calls == []


async def test_incomplete_reasoning_response_never_becomes_an_action():
    result = text_response('{"tool":"desktop.snapshot","params":{"window":"v1"}}')
    result.status = 'incomplete'
    result.incomplete_details = type('Incomplete', (), {'reason': 'max_output_tokens'})()
    provider = OpenAIProvider(FakeClient(result=result), MODEL)
    planner = ModelPlanner(LLMGateway(provider), reasoning_effort='medium')
    choice = await planner.next_action(goal='Revisar', scope=TaskScope(routes=('desktop',)), history=[], observation={})
    assert choice.kind == 'invalid' and choice.action is None


@pytest.mark.parametrize('supported', [True, False])
async def test_app_composition_enables_work_planning_and_only_supported_effort(db, tmp_path, supported):
    from cryptography.fernet import Fernet
    from asuna.config.settings import AsunaSettings
    from asuna.hands.composition import build_hands
    from asuna.hands.service import HandsPorts
    from hands_fakes import FakeDesktop
    provider = OpenAIProvider(FakeClient(result=text_response('{"subgoals":["Revisar"]}')),
        MODEL if supported else 'unverified-model')
    settings = AsunaSettings(_env_file=None, hands={'vision': False}, paths={'data_dir': tmp_path})
    service, _ = build_hands(settings, db, Fernet.generate_key(), gateway=LLMGateway(provider), provider=provider,
        ports=HandsPorts(desktop=FakeDesktop()))
    try:
        assert service._planner.work_planning
        await service._planner.make_work_plan('Revisar')
        payload = provider._client.responses.calls[-1]
        assert payload.get('reasoning') == ({'effort': 'medium'} if supported else None)
    finally:
        await service.aclose()
