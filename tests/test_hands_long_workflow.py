"""A valid task must use its reviewed budget, not a hidden 30-decision cap."""
import json
import pytest

from hands_fakes import FakeDesktop
from asuna.hands.models import TaskScope, TaskSpec, TaskIntent, TaskState, TaskLimits
from asuna.hands.planner import ModelPlanner
from asuna.llm.gateway import LLMGateway
from asuna.llm.providers.fake import FakeProvider
from test_hands_service import db, make_service, wait_final  # noqa: F401


class Records(FakeDesktop):
    def __init__(self):
        super().__init__()
        self.saved = []

    async def invoke(self, ref, **kwargs):
        win, index = self._by_ref(ref, **kwargs)
        assert index == "3"
        self._mut("invoke")
        self.saved.append(win.value)
        win.value = ""
        win.count_label = f"{len(self.saved)} guardados"


@pytest.mark.parametrize("limit", [20, 60])
async def test_more_than_thirty_decisions_completes_inside_the_authorized_step_limit(db, limit):
    records = [f"Registro {i}" for i in range(1, 12)]
    actions = [("desktop.open_app", {"app": "sample"})]
    for i, text in enumerate(records, 1):
        actions += [("desktop.snapshot", {"window": "v1"}),
            ("desktop.set_value", {"window": "v1", "element": f"e{i}.2", "text": text}),
            ("desktop.invoke", {"window": "v1", "element": f"e{i}.3"})]
    actions.append(("task.done", {}))
    provider = FakeProvider(script=[json.dumps({"tool": t, "params": p}) for t, p in actions])
    desktop = Records()
    service, _ = make_service(db, desktop=desktop)
    service._planner = ModelPlanner(LLMGateway(provider))
    spec = TaskSpec(goal="Guarda una vez estos registros: " + ", ".join(records) + '. Comprueba «11 guardados».',
        intents=(TaskIntent.GENERAL,), params=({"app": "sample", "completion_checks": [
            {"role": "text", "name": "11 guardados", "property": "visible", "expected": ""}]},))
    scope = TaskScope(routes=("desktop",), apps=("sample",), limits=TaskLimits(max_steps=limit))
    try:
        task = await service.propose("s1", spec, scope, "Once registros")
        await service.accept(task.task_id)
        final = await wait_final(service, task.task_id, timeout=10)
        assert len(final.steps) <= scope.limits.max_steps
        if limit == 60:
            assert final.state is TaskState.COMPLETED, final.report
            assert desktop.saved == records and provider.call_count == len(actions) > 30
        else:
            assert final.state is TaskState.FAILED and len(desktop.saved) < len(records)
            assert desktop.saved == records[:len(desktop.saved)]
    finally:
        await service.aclose()
