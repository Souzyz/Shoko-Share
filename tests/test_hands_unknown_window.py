"""A window grant is scoped to the reviewed task, not an app-wide bypass."""
import json
import asyncio
from dataclasses import replace

import pytest

from asuna.hands.models import ActionRequest, HandsError, InputWindow, ReadWindow, StepStatus, TaskIntent, TaskScope, TaskSpec, TaskState
from asuna.hands.intent import routes_for
from asuna.hands.planner import ModelPlanner, validate_interpretation
from asuna.hands.policy import HandsPolicy, PolicyContext
from asuna.hands.tools import validate
from asuna.llm.providers.fake import FakeProvider
from asuna.llm.gateway import LLMGateway
from test_conversation import NOW, db, persona_dir  # noqa: F401
from test_hands_completion import CHECKS, Form
from test_hands_conversation import compose, wait_done
from test_hands_policy_grants import _runner

GOAL = 'En la app Lumen, escribe «hola» en Texto, marca Listo y pulsa Contar. Comprueba «Guardado».'


def provider_for_task(value="hola"):
    actions = [("desktop.snapshot", {"window": "v1"}),
        ("desktop.set_value", {"window": "v1", "element": "e1.2", "text": value}),
        ("desktop.toggle", {"window": "v1", "element": "e1.5"}),
        ("desktop.invoke", {"window": "v1", "element": "e1.3"}), ("task.done", {})]
    return FakeProvider(script=[json.dumps({"is_pc_task": True, "steps": [{
        "intent": "general", "app": "", "app_hint": "Lumen", "operation": "completar formulario"}]}),
        json.dumps({"checks": [{**c, "expected": value} if c["property"] == "text" else c for c in CHECKS]}),
        *[json.dumps({"tool": t, "params": p}) for t, p in actions]],
        capture_requests=True)


async def setup_chat(db, persona_dir, value="hola"):
    provider = provider_for_task(value)
    chat, _, service, _ = compose(db, persona_dir, provider=provider, with_planner=True)
    desktop = Form()
    target = desktop.add_foreign("lumen.exe", "Lumen · formulario")
    other = desktop.add_foreign("other.exe", "Otra app")
    service.ports.desktop = desktop
    return chat, service, desktop, target, other


@pytest.mark.parametrize("value", ["hola", "El taller será el sábado."])
async def test_unknown_window_is_bound_before_yes_and_only_then_receives_input(db, persona_dir, value):
    chat, service, desktop, target, other = await setup_chat(db, persona_dir, value)
    try:
        reply = await chat.handle("s1", GOAL.replace("hola", value), now=NOW)
        assert reply.hands_task_id, reply.text
        assert target.title in reply.text
        assert desktop.calls == []  # Enumeration is not input or a content read.
        assert desktop.epoch == 0
        record = await service._journal.get(reply.hands_task_id)
        grants = record.data["scope"].get("input_windows", [])
        assert len(grants) == 1 and grants[0]["hwnd"] == target.hwnd and grants[0]["pid"] == target.pid
        assert record.data["scope"]["apps"] == []
        await chat.handle("s1", "sí", now=NOW)
        final = await wait_done(service, reply.hands_task_id)
        assert final.state is TaskState.COMPLETED, final.report
        assert desktop.wins[target.hwnd].value == value
        assert desktop.wins[other.hwnd].value == ""
        assert "launch" not in desktop.calls and desktop.saves == 1
    finally:
        await service.aclose()


def window_scope(window):
    return TaskScope(routes=("desktop",), input_windows=(InputWindow(
        hwnd=window.hwnd, pid=window.pid, app_pid=window.effective_pid,
        process=window.effective_process, class_name=window.class_name),))


@pytest.mark.parametrize("change", ["pid", "process", "class_name", "app_pid", "replacement"])
async def test_changed_identity_after_proposal_does_not_receive_input(db, persona_dir, change):
    chat, service, desktop, target, _ = await setup_chat(db, persona_dir)
    try:
        reply = await chat.handle("s1", GOAL, now=NOW)
        assert reply.hands_task_id, reply.text
        if change == "replacement":
            del desktop.wins[target.hwnd]
            desktop.add_foreign(target.process, target.title)
        else:
            value = {"pid": target.pid + 1, "process": "replacement.exe",
                     "class_name": "NewClass", "app_pid": target.pid + 100}[change]
            desktop.wins[target.hwnd].info = replace(target, **{change: value})
        await chat.handle("s1", "sí", now=NOW)
        final = await wait_done(service, reply.hands_task_id)
        assert final.state is not TaskState.COMPLETED
        assert not desktop.calls and not desktop.saves
    finally:
        await service.aclose()


async def test_ambiguous_window_requires_title_before_proposal_or_content_read(db, persona_dir):
    chat, service, desktop, _, _ = await setup_chat(db, persona_dir)
    desktop.add_foreign("lumen.exe", "Lumen · otro formulario")
    try:
        reply = await chat.handle("s1", GOAL, now=NOW)
        assert not reply.hands_task_id and "título completo" in reply.text
        assert not desktop.calls and desktop.epoch == 0
        answer = FakeProvider(script=[json.dumps({"is_pc_task": True, "steps": [{
            "intent": "general", "app_hint": "Lumen · formulario"}]}), json.dumps({"checks": CHECKS})])
        service._planner = ModelPlanner(LLMGateway(answer))
        chosen = await chat.handle("s1", "Lumen · formulario", now=NOW)
        assert chosen.hands_task_id, chosen.text
        record = await service._journal.get(chosen.hands_task_id)
        assert record.data["scope"]["input_windows"][0]["hwnd"] == next(iter(desktop.wins))
        assert record.data["spec"]["params"][0]["completion_checks"] == CHECKS
        assert not desktop.calls and desktop.epoch == 0
    finally:
        await service.aclose()


async def test_scope_cannot_hide_a_window_grant_from_review(db, persona_dir):
    _, service, _, target, _ = await setup_chat(db, persona_dir)
    try:
        with pytest.raises(HandsError, match="propuesta"):
            await service.propose("s1", TaskSpec(goal="Una tarea", intents=(TaskIntent.GENERAL,), params=({},)),
                                  window_scope(target), "Sin ventana revisada")
    finally:
        await service.aclose()


@pytest.mark.parametrize("hint", ["Inventada", "Lum", "men"])
def test_interpreter_cannot_invent_or_truncate_the_app_name(hint):
    assert validate_interpretation(GOAL, {"steps": [{"intent": "general", "app_hint": hint}]}) is None


@pytest.mark.parametrize("params, routes", [({"app_hint": "Lumen"}, ("desktop",)),
    ({"app": "sample"}, ("desktop",)), ({}, ("desktop", "browser", "files", "terminal"))])
def test_general_routes_match_requested_target(params, routes):
    assert routes_for(TaskSpec(goal=GOAL, intents=(TaskIntent.GENERAL,), params=(params,))) == routes


def policy_check(desktop, target, tool="desktop.set_value", params=None, *, scope=None, element=None):
    action = ActionRequest(tool=tool, params=params or {"window": "v1", "element": "e1.2", "text": "hola"})
    spec, parsed = validate(action)
    return HandsPolicy().check(action, spec, parsed, PolicyContext(
        scope=scope or window_scope(target), window=target,
        desktop_element=element or desktop._elements(desktop.wins[target.hwnd])[1]))


@pytest.mark.parametrize("process", ["cmd.exe", "opera.exe", "code.exe", "credentialuibroker.exe"])
def test_selected_window_does_not_bypass_dedicated_routes(process):
    desktop = Form()
    target = desktop.add_foreign(process, "Lumen")
    assert policy_check(desktop, target).verdict == "deny"


def test_exact_window_does_not_authorize_sibling_or_readonly_grant():
    desktop = Form()
    target = desktop.add_foreign("lumen.exe", "Lumen")
    sibling = desktop.add_foreign("lumen.exe", "Lumen")
    scope = window_scope(target)
    assert policy_check(desktop, target, scope=scope).allowed
    assert policy_check(desktop, sibling, scope=scope).verdict == "deny"
    read = TaskScope(routes=("desktop",), read_windows=(ReadWindow(hwnd=target.hwnd, pid=target.pid),))
    assert policy_check(desktop, target, scope=read).verdict == "deny"


@pytest.mark.parametrize("tool, params", [("desktop.keys", {"window": "v1", "keys": ["enter"]}),
    ("desktop.click_point", {"window": "v1", "x": 20, "y": 20, "capture": "cap1"}),
    ("desktop.type", {"window": "v1", "text": "hola"})])
def test_unknown_window_rejects_blind_input(tool, params):
    desktop = Form()
    target = desktop.add_foreign("lumen.exe", "Lumen")
    assert policy_check(desktop, target, tool, params).verdict == "deny"


@pytest.mark.parametrize("name, password", [("", False), ("Contraseña", False),
    ("Nota", True), ("Comando", False), ("Dirección URL", False)])
def test_unknown_window_rejects_sensitive_or_unidentified_fields(name, password):
    desktop = Form()
    target = desktop.add_foreign("lumen.exe", "Lumen")
    element = replace(desktop._elements(desktop.wins[target.hwnd])[1], name=name, is_password=password)
    assert policy_check(desktop, target, element=element).verdict == "deny"


def test_sensitive_control_approval_names_and_binds_the_exact_control():
    desktop = Form()
    target = desktop.add_foreign("lumen.exe", "Lumen")
    element = replace(desktop._elements(desktop.wins[target.hwnd])[2], name="Enviar mensaje")
    params = {"window": "v1", "element": "e1.3"}
    first = policy_check(desktop, target, "desktop.invoke", params, element=element)
    assert first.verdict == "escalate" and "Enviar mensaje" in first.reason and "Lumen" in first.reason
    scope = window_scope(target).model_copy(update={"approvals": (first.grant,)})
    assert policy_check(desktop, target, "desktop.invoke", params, element=element, scope=scope).allowed
    assert policy_check(desktop, target, "desktop.invoke", params,
        element=replace(element, name="Enviar archivo"), scope=scope).verdict == "escalate"


@pytest.mark.parametrize("change", [False, True])
async def test_changed_control_during_approval_has_no_effect(change):
    class ChangingForm(Form):
        label = "Enviar mensaje"
        def _elements(self, win):
            return tuple(replace(e, name=self.label) if e.role == "button" else e
                         for e in super()._elements(win))
    desktop = ChangingForm()
    target = desktop.add_foreign("lumen.exe", "Lumen")
    runner, _ = _runner(desktop, scope=window_scope(target))
    runner.ctx.windows["v1"] = target
    await runner.act(ActionRequest(tool="desktop.snapshot", params={"window": "v1"}))
    waiting = asyncio.Event()
    async def set_state(state, message, escalation):
        if state is TaskState.NEEDS_INTERVENTION:
            waiting.set()
    runner._set_state = set_state
    pending = asyncio.create_task(runner.act(ActionRequest(tool="desktop.invoke", params={
        "window": "v1", "element": "e1.3"})))
    try:
        await asyncio.wait_for(waiting.wait(), 2)
        assert not desktop.calls
        if change:
            desktop.label = "Enviar archivo"
        assert runner.control.decide(True)
        result = await asyncio.wait_for(pending, 2)
        if change:
            assert result.error_code == "target_changed" and not result.attempted and not desktop.calls
        else:
            assert "invoke" in desktop.calls and result.status is StepStatus.UNCERTAIN
    finally:
        if not pending.done():
            runner.control.request_stop()
        await asyncio.gather(pending, return_exceptions=True)


async def test_renamed_control_after_planning_requires_new_observation():
    class ChangingForm(Form):
        label = "Continuar"
        def _elements(self, win):
            return tuple(replace(e, name=self.label) if e.role == "button" else e
                         for e in super()._elements(win))
    desktop = ChangingForm()
    target = desktop.add_foreign("lumen.exe", "Lumen")
    runner, _ = _runner(desktop, scope=window_scope(target))
    runner.ctx.windows["v1"] = target
    await runner.act(ActionRequest(tool="desktop.snapshot", params={"window": "v1"}))
    desktop.label = "Terminar"
    result = await runner.act(ActionRequest(tool="desktop.invoke", params={"window": "v1", "element": "e1.3"}))
    assert result.error_code == "target_changed" and not result.attempted and not desktop.calls
    await runner.act(ActionRequest(tool="desktop.snapshot", params={"window": "v1"}))
    result = await runner.act(ActionRequest(tool="desktop.invoke", params={"window": "v1", "element": "e2.3"}))
    assert result.status is StepStatus.UNCERTAIN and "invoke" in desktop.calls


@pytest.mark.parametrize("text", ["Mañana " + GOAL, "Recuérdame " + GOAL,
    "Traduce: " + GOAL, 'Tomorrow open Notepad and write "later"'])
def test_quoted_payload_does_not_turn_future_or_reported_requests_into_current_tasks(text):
    from asuna.hands.understanding import relevant
    assert not relevant(text)
