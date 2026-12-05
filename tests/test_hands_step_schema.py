"""The live step planner emitted conflicting objects with free-form params."""
import json

import pytest

from asuna.hands.models import HandsError, TaskScope
from asuna.hands.planner import ModelPlanner
from asuna.hands.tools import REGISTRY, validate
from asuna.llm.gateway import LLMGateway
from asuna.llm.providers.openai import OpenAIProvider
from test_openai_provider import FakeClient, MODEL, text_response


async def run(payload, routes=("desktop",)):
    client = FakeClient(result=text_response(payload if isinstance(payload, str) else json.dumps(payload)))
    planner = ModelPlanner(LLMGateway(OpenAIProvider(client, MODEL)))
    result = await planner.next_action(goal="Completa el formulario ficticio", scope=TaskScope(routes=routes),
                                      history=[], observation={})
    return result, client.responses.calls[0]["text"]["format"]


async def test_action_schema_reaches_provider_strict_and_params_match_tool():
    decision, format_ = await run({"decision": {"tool": "desktop.set_value", "params": {
        "window": "v1", "element": "e1.2", "text": "hola"}}})
    assert format_["strict"] is True
    variants = format_["schema"]["properties"]["decision"]["anyOf"]
    by_tool = {v["properties"]["tool"]["enum"][0]: v for v in variants}
    params = by_tool["desktop.set_value"]["properties"]["params"]
    assert set(params["required"]) == {"window", "element", "text"}
    assert params["additionalProperties"] is False
    assert "browser.fill" not in by_tool and "task.done" in by_tool
    assert decision.kind == "action" and validate(decision.action)[1].text == "hola"


async def test_nullable_omitted_defaults_reach_existing_tool_validation():
    decision, _ = await run({"decision": {"tool": "files.list", "params": {
        "workspace": None, "path": None}}}, ("files",))
    assert decision.kind == "action"
    params = validate(decision.action)[1]
    assert params.workspace == 1 and params.path == ""


@pytest.mark.parametrize("payload", [
    {"decision": {"tool": "desktop.windows", "params": {}}, "tool": "desktop.open_app", "params": {"app": "sample"}},
    {"decision": {"tool": "desktop.windows", "params": []}},
    {"decision": {"tool": "browser.snapshot", "params": {}}},
    {"decision": {"tool": ["desktop.windows"], "params": {}}},
    '{"decision":{"tool":"desktop.set_value","params":{"window":"v1","element":"e1.2","text":"hola"},"params":{}}}',
    '{"tool":"desktop.set_value","params":{"window":"v1","element":"e1.2","text":"hola"},"params":{}}',
])
async def test_ambiguous_or_out_of_route_decision_has_no_action(payload):
    decision, _ = await run(payload)
    assert decision.kind == "invalid" and decision.action is None


async def test_all_registered_routes_have_closed_strict_schemas():
    _, format_ = await run({"decision": {"tool": "task.done", "params": {"summary": ""}}},
                           ("desktop", "browser", "files", "terminal"))
    assert format_["strict"] is True
    variants = format_["schema"]["properties"]["decision"]["anyOf"]
    assert {v["properties"]["tool"]["enum"][0] for v in variants} == set(REGISTRY)


@pytest.mark.parametrize("params", [
    {"window": None, "element": "e1.2", "text": "hola"},
    {"window": "v1", "element": "e1.2", "text": "hola", "unexpected": None},
    {"window": "v1", "element": "e1.2", "text": "x" * 20_001},
])
async def test_default_normalization_preserves_required_unknown_and_size_errors(params):
    decision, _ = await run({"decision": {"tool": "desktop.set_value", "params": params}})
    assert decision.kind == "action" and decision.action.params == params
    with pytest.raises(HandsError) as error:
        validate(decision.action)
    assert error.value.code == "invalid_args"


async def test_interpretation_schema_cannot_mix_catalog_app_with_named_window():
    client = FakeClient(result=text_response(json.dumps({"is_pc_task": True, "steps": [
        {"intent": "general", "app_hint": "Prisma"}]})))
    planner = ModelPlanner(LLMGateway(OpenAIProvider(client, MODEL)))
    result = await planner.understand("En Prisma escribe «hola»", routes=("desktop",))
    assert result.spec.params[0]["app_hint"] == "Prisma"
    format_ = client.responses.calls[0]["text"]["format"]
    assert format_["strict"] is True
    variants = format_["schema"]["properties"]["steps"]["items"]["anyOf"]
    general = [v for v in variants if v["properties"]["intent"]["enum"] == ["general"]]
    assert any("app_hint" in v["properties"] for v in general)
    assert any("app" in v["properties"] for v in general)
    assert all(not {"app", "app_hint"} <= v["properties"].keys() for v in general)


async def test_legacy_conflicting_target_is_still_rejected():
    client = FakeClient(result=text_response(json.dumps({"is_pc_task": True, "steps": [
        {"intent": "general", "app": "notepad", "app_hint": "Prisma"}]})))
    result = await ModelPlanner(LLMGateway(OpenAIProvider(client, MODEL))).understand(
        "En Prisma escribe «hola»", routes=("desktop",))
    assert result.spec is None


async def test_explicit_selected_window_schema_does_not_offer_a_field_name_as_app():
    client = FakeClient(result=text_response(json.dumps({"is_pc_task": True, "steps": [
        {"intent": "general", "reference": "live_window"}]})))
    result = await ModelPlanner(LLMGateway(OpenAIProvider(client, MODEL))).understand(
        'En esta ventana escribe «hola» en Nota', routes=("desktop",), references=("live_window",))
    assert result.spec.params[0]["reference"] == "live_window"
    variants = client.responses.calls[0]["text"]["format"]["schema"]["properties"]["steps"]["items"]["anyOf"]
    general = [v for v in variants if v["properties"]["intent"]["enum"] == ["general"]]
    assert len(general) == 1
    assert general[0]["properties"]["reference"]["enum"] == ["live_window"]
    assert "app" not in general[0]["properties"] and "app_hint" not in general[0]["properties"]


async def test_noncompliant_model_cannot_substitute_a_field_for_explicit_window():
    client = FakeClient(result=text_response(json.dumps({"is_pc_task": True, "steps": [
        {"intent": "general", "app_hint": "Nota"}]})))
    result = await ModelPlanner(LLMGateway(OpenAIProvider(client, MODEL))).understand(
        'En esta ventana escribe «hola» en Nota', routes=("desktop",), references=("live_window",))
    assert result.spec is None and result.question
