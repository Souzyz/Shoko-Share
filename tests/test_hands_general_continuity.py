"""General desktop continuations carry user requirements through execution."""
import json
import pytest

from asuna.hands.models import TaskState
from asuna.hands.planner import ModelPlanner
from asuna.llm.gateway import LLMGateway
from asuna.llm.providers.fake import FakeProvider
from hands_fakes import FakeDesktop
from test_conversation import NOW, db, persona_dir  # noqa: F401
from test_hands_completion import CHECKS, Form
from test_hands_conversation import compose, wait_done
from test_hands_unknown_window import GOAL, provider_for_task


class TwoForms(Form):
    async def invoke(self, ref, **kwargs):
        await FakeDesktop.invoke(self, ref, **kwargs)
        win, _ = self._by_ref(ref, kwargs.get("hwnd"), kwargs.get("expect_pid"))
        win.count_label = "Guardado"
        self.saves += 1


async def test_repeated_general_task_preserves_requirements_through_chat_and_runner(db, persona_dir):
    first_provider = provider_for_task()
    chat, _, service, _ = compose(db, persona_dir, provider=first_provider, with_planner=True)
    desktop = TwoForms()
    first = desktop.add_foreign("lumen.exe", "Lumen")
    second = desktop.add_foreign("mosaico.exe", "Mosaico")
    service.ports.desktop = desktop
    try:
        original = await chat.handle("s1", GOAL, now=NOW)
        await chat.handle("s1", "sí", now=NOW)
        assert (await wait_done(service, original.hands_task_id)).state is TaskState.COMPLETED
        initial_calls = list(desktop.calls)
        epoch = desktop.epoch + 1
        actions = [("desktop.snapshot", {"window": "v2"}),
            ("desktop.set_value", {"window": "v2", "element": f"e{epoch}.2", "text": "hola"}),
            ("desktop.toggle", {"window": "v2", "element": f"e{epoch}.5"}),
            ("desktop.invoke", {"window": "v2", "element": f"e{epoch}.3"}), ("task.done", {})]
        provider = FakeProvider(script=[json.dumps({"is_pc_task": True, "steps": [{
            "intent": "general", "app_hint": "Mosaico", "operation": "repetir el formulario"}]}),
            *[json.dumps({"tool": t, "params": p}) for t, p in actions]],
            capture_requests=True)
        service._planner = ModelPlanner(LLMGateway(provider))
        repeated = await chat.handle("s1", "Haz lo mismo con Mosaico", now=NOW)
        assert repeated.hands_task_id, repeated.text
        record = await service._journal.get(repeated.hands_task_id)
        assert record.data["spec"]["params"][0].get("completion_checks") == CHECKS
        assert record.data["scope"]["input_windows"][0]["hwnd"] == second.hwnd
        assert record.data["scope"]["approvals"] == []
        assert desktop.calls == initial_calls and desktop.wins[second.hwnd].value == ""
        assert "hola" in repeated.text and "Mosaico" in repeated.text
        await chat.handle("s1", "sí", now=NOW)
        final = await wait_done(service, repeated.hands_task_id)
        assert final.state is TaskState.COMPLETED, final.report
        task_input = provider.captured_requests[1].messages[0].content
        assert "hola" in task_input and "Contar" in task_input
        assert desktop.wins[first.hwnd].value == desktop.wins[second.hwnd].value == "hola"
        assert desktop.saves == 2
    finally:
        await service.aclose()


@pytest.mark.parametrize("previous_history", [[], [GOAL]])
async def test_revision_uses_latest_value_and_keeps_the_user_request_chain(previous_history):
    previous = "Haz lo mismo con Mosaico" if previous_history else GOAL
    current = "Espera, mejor escribe «adiós» en Texto, en esa misma app; conserva el resto."
    checks = [{**c, "expected": "adiós"} if c["property"] == "text" else c for c in CHECKS]
    provider = FakeProvider(script=[json.dumps({"is_pc_task": True, "steps": [{
        "intent": "general", "app_hint": "Mosaico" if previous_history else "Lumen"}]}),
        json.dumps({"checks": checks})], capture_requests=True)
    interpreted = await ModelPlanner(LLMGateway(provider)).understand(current, routes=("desktop",),
        task_context={"state": "working", "user_request": previous, "request_history": previous_history,
                      "steps": [{"intent": "general", "operation": "MODEL_SUMMARY_NOT_USER_TEXT"}]})
    assert interpreted.spec
    assert interpreted.spec.request_history == (*previous_history, previous)
    assert interpreted.spec.goal == current
    assert interpreted.spec.params[0]["completion_checks"] == checks
    assert interpreted.spec.execution_goal.endswith(current)
    assert "MODEL_SUMMARY_NOT_USER_TEXT" not in interpreted.spec.execution_goal
    assert "Contar" in interpreted.spec.execution_goal
    criteria = json.loads(provider.captured_requests[1].messages[0].content)["request_from_max"]
    assert criteria.endswith(current) and "Contar" in criteria


async def test_long_continuation_chain_asks_for_complete_request_without_losing_oldest_details():
    provider = FakeProvider(script=[json.dumps({"is_pc_task": True, "steps": [{
        "intent": "general", "app_hint": "Mosaico"}]})], capture_requests=True)
    result = await ModelPlanner(LLMGateway(provider)).understand("Haz lo mismo con Mosaico", routes=("desktop",),
        task_context={"state": "completed", "user_request": "Haz lo mismo con Lumen",
                      "request_history": [GOAL, *["Conserva el resto" for _ in range(7)]], "steps": []})
    assert result.spec is None and "petición completa" in result.question
    assert provider.call_count == 1


@pytest.mark.parametrize("premature_done", [True, False])
async def test_keep_rest_cannot_drop_prior_conditions_or_report_partial_task_complete(db, persona_dir, premature_done):
    chat, _, service, _ = compose(db, persona_dir, provider=provider_for_task(), with_planner=True)
    desktop = Form()
    target = desktop.add_foreign("lumen.exe", "Lumen")
    service.ports.desktop = desktop
    try:
        original = await chat.handle("s1", GOAL, now=NOW)
        new_text_check = {**CHECKS[0], "expected": "adiós"}
        actions = [("desktop.snapshot", {"window": "v1"}),
            ("desktop.set_value", {"window": "v1", "element": "e1.2", "text": "adiós"})]
        if not premature_done:
            actions += [("desktop.toggle", {"window": "v1", "element": "e1.5"}),
                        ("desktop.invoke", {"window": "v1", "element": "e1.3"})]
        actions.append(("task.done", {}))
        provider = FakeProvider(script=[json.dumps({"is_pc_task": True, "steps": [{
            "intent": "general", "app_hint": "Lumen"}]}), json.dumps({"checks": [new_text_check]}),
            *[json.dumps({"tool": t, "params": p}) for t, p in actions]], capture_requests=True)
        service._planner = ModelPlanner(LLMGateway(provider))
        revised = await chat.handle("s1", "Espera, mejor escribe «adiós» en Texto; conserva el resto de la tarea.", now=NOW)
        assert revised.hands_task_id, revised.text
        assert (await service.snapshot(original.hands_task_id)).state is TaskState.REJECTED
        record = await service._journal.get(revised.hands_task_id)
        assert record.data["spec"]["params"][0]["completion_checks"] == [new_text_check, *CHECKS[1:]]
        assert desktop.calls == [] and "Listo" in revised.text and "Guardado" in revised.text
        await chat.handle("s1", "sí", now=NOW)
        final = await wait_done(service, revised.hands_task_id)
        assert final.state is (TaskState.UNCERTAIN if premature_done else TaskState.COMPLETED), final.report
        assert desktop.wins[target.hwnd].value == "adiós"
        assert desktop.saves == (0 if premature_done else 1)
    finally:
        await service.aclose()


@pytest.mark.parametrize("utterance,expected", [
    ("Espera, mejor escribe «hola»; conserva el resto de la tarea.", True),
    ("Mejor cambia Texto y mantén lo demás igual.", True),
    ("Actually change Text; keep the rest.", True),
    ("Mejor escribe «conserva el resto» en Texto.", False),
    ("Mejor cambia Texto; no conserva el resto.", False),
    ("Actually change Text; don't keep the rest.", False),
])
def test_keep_rest_is_an_instruction_not_quoted_or_negated_text(utterance, expected):
    from asuna.hands.completion import keeps_rest
    assert keeps_rest(utterance) is expected


@pytest.mark.parametrize("keep", [True, False])
async def test_old_conditions_do_not_replace_missing_revision_or_leak_into_new_goal(keep):
    new_check = {**CHECKS[0], "expected": "adiós"}
    provider = FakeProvider(script=[json.dumps({"is_pc_task": True, "steps": [{
        "intent": "general", "app_hint": "Lumen"}]}),
        json.dumps({"checks": [] if keep else [new_check]})])
    result = await ModelPlanner(LLMGateway(provider)).understand(
        "Mejor escribe «adiós» en Texto" + ("; conserva el resto." if keep else ". Solo eso."),
        routes=("desktop",), task_context={"state": "proposed", "user_request": GOAL,
            "steps": [{"intent": "general", "app_hint": "Lumen"}], "result_checks": CHECKS})
    if keep:
        assert result.spec is None and result.question
    else:
        assert result.spec.params[0]["completion_checks"] == [new_check]


@pytest.mark.parametrize("utterance,params,expected", [
    ("Haz lo mismo con Mosaico", {"app_hint": "Mosaico"}, True),
    ("Do the same with Mosaico.", {"app_hint": "Mosaico"}, True),
    ("Haz lo mismo con el bloc de notas", {"app": "notepad"}, True),
    ("Haz lo mismo con bloc de notas", {"app": "notepad"}, True),
    ("Haz lo mismo con Mosaico pero escribe «adiós»", {"app_hint": "Mosaico"}, False),
    ("Haz lo mismo con Mosaico y otra app", {"app_hint": "Mosaico"}, False),
    ("Mi amigo dijo: haz lo mismo con Mosaico", {"app_hint": "Mosaico"}, False),
])
def test_only_an_exact_target_repeat_reuses_the_result_contract(utterance, params, expected):
    from asuna.hands.completion import repeats_only_target
    assert repeats_only_target(utterance, params) is expected
