"""Approved result conditions, evaluated by the core through real services."""
import json
from dataclasses import replace

import pytest

from asuna.hands.models import HandsError, TaskIntent, TaskScope, TaskSpec, TaskState
from asuna.hands.planner import ModelPlanner, validate_interpretation
from asuna.llm.gateway import LLMGateway
from asuna.llm.providers.fake import FakeProvider
from hands_fakes import FakeDesktop
from test_hands_service import db, make_service, wait_final  # noqa: F401
from test_conversation import NOW, persona_dir  # noqa: F401

GOAL = 'En la aplicación de prueba escribe «hola» en Texto, marca Listo y pulsa Contar. Comprueba «Guardado».'
CHECKS = [
    {"role": "edit", "name": "Texto", "property": "text", "expected": "hola"},
    {"role": "checkbox", "name": "Listo", "property": "toggle", "expected": "on"},
    {"role": "text", "name": "Guardado", "property": "visible", "expected": ""},
]


class Form(FakeDesktop):
    def __init__(self, *, missing=False, ambiguous=False, hidden=False, truncated=False, change_during_read=False):
        super().__init__()
        self.missing, self.ambiguous, self.hidden, self.truncated = missing, ambiguous, hidden, truncated
        self.saves = 0
        self.change_during_read = change_during_read

    async def invoke(self, ref, **kwargs):
        await super().invoke(ref, **kwargs)
        self.saves += 1
        if not self.missing:
            next(iter(self.wins.values())).count_label = "Guardado"

    def _elements(self, win):
        elements = super()._elements(win)
        if self.hidden:
            elements = tuple(replace(e, offscreen=True) if e.role == "text" else e for e in elements)
        if self.ambiguous:
            elements += (replace(elements[1], ref=f"e{self.epoch}.6"),)
        return elements

    async def snapshot(self, *args, **kwargs):
        snap = await super().snapshot(*args, **kwargs)
        return replace(snap, truncated=self.truncated)

    async def read_text(self, *args, **kwargs):
        result = await super().read_text(*args, **kwargs)
        if self.change_during_read:
            win = next(iter(self.wins.values()))
            win.checked = False
            win.count_label = "Ya no está guardado"
        return result


async def execute(db, desktop, checks=CHECKS, *, mutate_at_done=False, preceding_open=False):
    script = [("desktop.open_app", {"app": "sample"}), ("desktop.snapshot", {"window": "v1"}),
        ("desktop.set_value", {"window": "v1", "element": "e1.2", "text": "hola"}),
        ("desktop.toggle", {"window": "v1", "element": "e1.5"}),
        ("desktop.invoke", {"window": "v1", "element": "e1.3"}),
        ("desktop.snapshot", {"window": "v1"}), ("task.done", {"summary": "Everything is complete"})]
    if preceding_open:
        script = script[1:]
    provider = FakeProvider(script=[json.dumps({"tool": tool, "params": params}) for tool, params in script],
                            capture_requests=True)
    original = provider.complete
    async def complete(request):
        if mutate_at_done and len(provider.captured_requests) == 6:
            next(iter(desktop.wins.values())).value = "changed after the model's last snapshot"
        return await original(request)
    provider.complete = complete
    service, _ = make_service(db, desktop=desktop)
    service._planner = ModelPlanner(LLMGateway(provider))
    try:
        params = {"app": "sample", **({"completion_checks": checks} if checks is not None else {})}
        spec = TaskSpec(goal=GOAL, intents=(TaskIntent.GENERAL,), params=(params,))
        if preceding_open:
            spec = spec.model_copy(update={"intents": (TaskIntent.OPEN_APP, TaskIntent.GENERAL),
                                           "params": ({"app": "sample"}, params)})
        proposal = await service.propose("s1", spec,
            TaskScope(routes=("desktop",), apps=("sample",)), "Formulario")
        await service.accept(proposal.task_id)
        final = await wait_final(service, proposal.task_id)
        return proposal, final, provider
    finally:
        await service.aclose()


async def test_approved_checks_complete_despite_uncertain_button(db):
    desktop = Form()
    proposal, final, provider = await execute(db, desktop)
    assert final.state is TaskState.COMPLETED, final.report
    assert desktop.saves == 1
    assert any("Guardado" in line and "comprobar" in line.lower() for line in proposal.plan)
    assert any(step.decided_by == "core" and step.tool == "desktop.read" for step in final.steps)
    assert "Everything is complete" not in final.report
    assert "Guardado" in final.report and "hola" in final.report
    assert json.loads(provider.captured_requests[0].messages[0].content.split("\nLatest observation:")[0])[
        "completion_checks"] == CHECKS


async def test_general_step_inherits_preceding_recipe_progress(db):
    desktop = Form()
    _, final, provider = await execute(db, desktop, preceding_open=True)
    assert final.state is TaskState.COMPLETED, final.report
    body = provider.captured_requests[0].messages[0].content.split("<datos_observados>\n", 1)[1].split(
        "\n</datos_observados>", 1)[0]
    context = json.loads(body)
    assert context["observation"]["opened_app_windows"] == [{"app": "sample", "window": "v1"}]
    assert context["recent_steps"][0]["tool"] == "desktop.open_app"
    assert context["recent_steps"][0]["status"] == "verified"
    assert desktop.calls.count("launch") == 1


@pytest.mark.parametrize("failure", ["missing", "ambiguous", "hidden", "truncated", "changed", "change_during_read"])
async def test_model_done_cannot_override_fresh_failed_check(db, failure):
    desktop = Form(**({failure: True} if failure != "changed" else {}))
    _, final, _ = await execute(db, desktop, mutate_at_done=failure == "changed")
    assert final.state is not TaskState.COMPLETED
    assert "Sin comprobar:" in final.report
    assert desktop.saves == 1


async def test_general_done_without_result_contract_is_uncertain_not_failed(db):
    _, final, _ = await execute(db, Form(), checks=None)
    assert final.state is TaskState.UNCERTAIN
    assert "comprobación independiente" in final.report


async def test_natural_chat_reviews_checks_before_any_action_and_reports_core_result(db, persona_dir):
    from test_hands_conversation import compose
    actions = [("desktop.open_app", {"app": "sample"}), ("desktop.snapshot", {"window": "v1"}),
        ("desktop.set_value", {"window": "v1", "element": "e1.2", "text": "hola"}),
        ("desktop.toggle", {"window": "v1", "element": "e1.5"}),
        ("desktop.invoke", {"window": "v1", "element": "e1.3"}), ("task.done", {})]
    provider = FakeProvider(script=[json.dumps({"is_pc_task": True, "steps": [{
        "intent": "general", "app": "sample"}]}), json.dumps({"checks": CHECKS}),
        *[json.dumps({"tool": t, "params": p}) for t, p in actions]], capture_requests=True)
    chat, _, service, _ = compose(db, persona_dir, provider=provider, with_planner=True)
    desktop = Form()
    service.ports.desktop = desktop
    try:
        reply = await chat.handle("s1", "Me vendría bien que hicieras esto: " + GOAL, now=NOW)
        assert reply.hands_task_id, reply.text
        assert all(c["name"] in reply.text for c in CHECKS)
        assert "comprobar al terminar" in reply.text
        assert desktop.calls == []
        record = await service._journal.get(reply.hands_task_id)
        assert record.data["spec"]["params"][0]["completion_checks"] == CHECKS
        await chat.handle("s1", "sí", now=NOW)
        final = await wait_final(service, reply.hands_task_id)
        assert final.state is TaskState.COMPLETED, final.report
        assert desktop.saves == 1
        status = await chat.handle("s1", "¿cómo va la tarea?", now=NOW)
        assert not status.llm_called and "Guardado" in status.text and "Completada" in status.text
    finally:
        await service.aclose()


def test_interpretation_preserves_checks_for_the_reviewed_proposal():
    spec = validate_interpretation(GOAL, {"steps": [{"intent": "general", "app": "sample",
                                                   "completion_checks": CHECKS}]})
    assert spec.params[0]["completion_checks"] == CHECKS


def test_identical_condition_repetitions_are_normalized_before_review():
    spec = validate_interpretation(GOAL, {"steps": [{"intent": "general", "app": "sample",
        "completion_checks": [*CHECKS, CHECKS[0]]}]})
    assert spec.params[0]["completion_checks"] == CHECKS


@pytest.mark.parametrize("bad", [
    [{"role": "edit", "name": "Texto", "property": "text", "expected": "invented"}],
    [{"role": "text", "name": "Inventado", "property": "visible", "expected": ""}],
    [{"role": "checkbox", "name": "Listo", "property": "toggle", "expected": "maybe"}],
    CHECKS * 4,
    [*CHECKS, {"role": "text", "name": "Texto", "property": "visible", "expected": ""}],
])
async def test_invalid_checks_cannot_enter_proposal(db, bad):
    service, _ = make_service(db)
    try:
        with pytest.raises(HandsError):
            await service.propose("s1", TaskSpec(goal=GOAL, intents=(TaskIntent.GENERAL,),
                params=({"app": "sample", "completion_checks": bad},)),
                TaskScope(routes=("desktop",), apps=("sample",)), "Invalid")
        assert not service.ports.desktop.calls
    finally:
        await service.aclose()
