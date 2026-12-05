"""Live reproduction: two identical final messages broke the step planner."""
from copy import deepcopy
import json

import pytest

from asuna.hands.models import TaskScope
from asuna.hands.planner import ModelPlanner
from asuna.llm.gateway import LLMGateway
from asuna.llm.providers.openai import OpenAIProvider
from test_openai_provider import FakeClient, MODEL, request, text_response


def duplicated(first, second=None):
    response = text_response(first)
    one = response.output[-1]
    one.phase = "final_answer"
    two = deepcopy(one)
    two.content[0].text = first if second is None else second
    response.output.append(two)
    return response


async def test_duplicate_final_json_messages_reach_planner_as_one_action():
    payload = json.dumps({"tool": "desktop.open_app", "params": {"app": "sample"}})
    provider = OpenAIProvider(FakeClient(result=duplicated(payload)), MODEL)
    planner = ModelPlanner(LLMGateway(provider))
    decision = await planner.next_action(goal="Abre la aplicación de prueba", scope=TaskScope(
        routes=("desktop",), apps=("sample",)), history=[], observation={})
    assert decision.kind == "action"
    assert decision.action.tool == "desktop.open_app" and decision.action.params == {"app": "sample"}


async def test_duplicate_structured_response_keeps_all_reported_usage():
    provider = OpenAIProvider(FakeClient(result=duplicated('{"answer":"ficticio"}')), MODEL)
    result = await provider.complete(request(response_schema={"type": "object", "properties": {
        "answer": {"type": "string"}}, "required": ["answer"]}))
    assert json.loads(result.text) == {"answer": "ficticio"}
    assert result.usage.input_tokens == 100 and result.usage.output_tokens == 20
    assert result.usage.cached_input_tokens == 30


@pytest.mark.parametrize("first,second", [
    ('{"tool":"desktop.windows","params":{}}', '{"tool":"desktop.open_app","params":{"app":"sample"}}'),
    ('{"tool":', '{"tool":'),
])
async def test_conflicting_or_incomplete_messages_remain_invalid(first, second):
    provider = OpenAIProvider(FakeClient(result=duplicated(first, second)), MODEL)
    planner = ModelPlanner(LLMGateway(provider))
    decision = await planner.next_action(goal="Observa", scope=TaskScope(routes=("desktop",)),
                                        history=[], observation={})
    assert decision.kind == "invalid" and decision.action is None


async def test_ordinary_chat_repetition_is_preserved():
    provider = OpenAIProvider(FakeClient(result=duplicated("hola")), MODEL)
    assert (await provider.complete(request())).text == "hola\nhola"


async def test_refusal_is_not_removed_by_duplicate_normalization():
    from types import SimpleNamespace
    response = duplicated('{"tool":"desktop.windows","params":{}}')
    response.output.append(SimpleNamespace(type="message", content=[
        SimpleNamespace(type="refusal", refusal="No puedo hacerlo.")]))
    provider = OpenAIProvider(FakeClient(result=response), MODEL)
    planner = ModelPlanner(LLMGateway(provider))
    decision = await planner.next_action(goal="Observa", scope=TaskScope(routes=("desktop",)),
                                        history=[], observation={})
    assert decision.kind == "invalid" and decision.action is None
