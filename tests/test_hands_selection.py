"""Named selection and expansion reach the public planner and executor."""
import json
from dataclasses import replace, asdict

import pytest

from asuna.hands.models import TaskScope, ActionRequest, TaskState, StepStatus, HandsError
from asuna.hands.planner import ModelPlanner
from asuna.llm.gateway import LLMGateway
from asuna.llm.providers.fake import FakeProvider
from hands_fakes import FakeDesktop
from test_conversation import NOW, db, persona_dir  # noqa: F401
from test_hands_conversation import compose, wait_done
from test_hands_policy_grants import _runner
from test_hands_unknown_window import window_scope


@pytest.mark.parametrize("tool,extra", [("desktop.select", {}), ("desktop.expand", {"expand": True}),
                                      ("desktop.click", {"double": True})])
async def test_planner_can_request_available_accessibility_patterns(tool, extra):
    provider = FakeProvider(script=[json.dumps({"tool": tool, "params": {
        "window": "v1", "element": "e1.2", **extra}})], capture_requests=True)
    result = await ModelPlanner(LLMGateway(provider)).next_action(
        goal="Selecciona Lecturas", scope=TaskScope(routes=("desktop",)), history=[],
        observation={"window": "v1", "elements": [{"ref": "e1.2", "role": "treeitem",
                     "name": "Lecturas", "can": ["selectionitem", "expandcollapse"]}]})
    assert result.kind == "action" and result.action.tool == tool
    assert all(result.action.params.get(key) == value for key, value in extra.items())


class Choices(FakeDesktop):
    selected = False
    expanded = "collapsed"
    ignore = False
    vanish = False
    changed = False

    def _elements(self, win):
        rows = list(super()._elements(win))
        rows[1] = replace(rows[1], role="treeitem", name="Lecturas", value=None,
            patterns=("selectionitem", "expandcollapse"), selected=self.selected, expand_state=self.expanded)
        return tuple(rows)

    async def element(self, *args, **kwargs):
        if self.vanish and self.changed:
            raise HandsError("target_gone")
        return await super().element(*args, **kwargs)

    async def select(self, ref, **kwargs):
        self._by_ref(ref, **kwargs)
        self._mut("select")
        self.changed = True
        if not self.ignore:
            self.selected = True

    async def expand(self, ref, expand=True, **kwargs):
        self._by_ref(ref, **kwargs)
        self._mut("expand")
        self.changed = True
        if not self.ignore:
            self.expanded = "expanded" if expand else "collapsed"


async def bound():
    desktop = Choices()
    target = desktop.add_foreign("archivo.exe", "Archivo")
    runner, asked = _runner(desktop, scope=window_scope(target))
    await runner.act(ActionRequest(tool="desktop.windows"))
    await runner.act(ActionRequest(tool="desktop.snapshot", params={"window": "v1"}))
    return desktop, runner, asked


async def test_named_double_click_reaches_host_and_requires_observation():
    desktop, runner, asked = await bound()
    received = []
    original = desktop.click
    async def click(hwnd, expect_pid, **kwargs):
        received.append(kwargs)
        await original(hwnd, expect_pid, **kwargs)
    desktop.click = click
    result = await runner.act(ActionRequest(tool="desktop.click", params={
        "window": "v1", "element": "e1.2", "double": True}))
    assert result.status is StepStatus.UNCERTAIN and result.attempted and not asked
    assert received == [{"ref": "e1.2", "double": True}]


@pytest.mark.parametrize("tool,extra,attribute,expected", [
    ("desktop.select", {}, "selected", True),
    ("desktop.expand", {"expand": True}, "expand_state", "expanded")])
async def test_known_pattern_executes_and_is_verified_without_repeat(tool, extra, attribute, expected):
    desktop, runner, asked = await bound()
    action = ActionRequest(tool=tool, params={"window": "v1", "element": "e1.2", **extra})
    out = await runner.act(action)
    assert out.status is StepStatus.VERIFIED and out.attempted and not asked
    assert out.detail[attribute] == expected
    before = list(desktop.calls)
    already = await runner.act(action)
    assert already.status is StepStatus.VERIFIED and not already.attempted and desktop.calls == before
    snap = await runner.act(ActionRequest(tool="desktop.snapshot", params={"window": "v1"}))
    assert next(e for e in snap.observation["elements"] if e["name"] == "Lecturas")[attribute] == expected


@pytest.mark.parametrize("tool", ["desktop.select", "desktop.expand"])
@pytest.mark.parametrize("mode", ["ignored", "gone"])
async def test_unconfirmed_pattern_effect_is_never_reported_verified(tool, mode):
    desktop, runner, _ = await bound()
    desktop.ignore, desktop.vanish = mode == "ignored", mode == "gone"
    out = await runner.act(ActionRequest(tool=tool, params={"window": "v1", "element": "e1.2"}))
    assert out.status is StepStatus.UNCERTAIN and out.attempted
    assert desktop.calls == [tool.removeprefix("desktop.")]


@pytest.mark.parametrize("tool", ["desktop.select", "desktop.expand"])
async def test_pattern_cannot_use_another_windows_reference(tool):
    desktop, runner, _ = await bound()
    foreign = desktop.add_foreign("other.exe", "Otra")
    other_tree = await desktop.snapshot(foreign.hwnd, foreign.pid)
    out = await runner.act(ActionRequest(tool=tool, params={"window": "v1", "element": other_tree.elements[1].ref}))
    assert out.status is StepStatus.FAILED and not out.attempted and desktop.calls == []


@pytest.mark.parametrize("tool", ["desktop.select", "desktop.expand"])
async def test_sensitive_selected_control_still_requires_its_own_decision(tool):
    desktop = Choices()
    original = desktop._elements
    desktop._elements = lambda w: tuple(replace(e, name="Eliminar cuenta") if e.role == "treeitem" else e for e in original(w))
    target = desktop.add_foreign("archivo.exe", "Archivo")
    runner, asked = _runner(desktop, scope=window_scope(target))
    await runner.act(ActionRequest(tool="desktop.windows"))
    await runner.act(ActionRequest(tool="desktop.snapshot", params={"window": "v1"}))
    result = await runner.act(ActionRequest(tool=tool, params={"window": "v1", "element": "e1.2"}))
    assert result.status is StepStatus.BLOCKED and asked and not desktop.calls


@pytest.mark.parametrize("actually_change", [True, False])
@pytest.mark.parametrize("tool,prop,expected,phrase,reviewed", [
    ("desktop.select", "selected", "true", "deja seleccionado", "seleccionado"),
    ("desktop.expand", "expanded", "expanded", "deja desplegado", "desplegado")])
async def test_conversation_reviews_and_checks_final_state(db, persona_dir, actually_change,
                                                          tool, prop, expected, phrase, reviewed):
    checks = [{"role": "treeitem", "name": "Lecturas", "property": prop, "expected": expected}]
    actions = [("desktop.snapshot", {"window": "v1"})]
    if actually_change:
        actions.append((tool, {"window": "v1", "element": "e1.2"}))
    actions.append(("task.done", {}))
    provider = FakeProvider(script=[json.dumps({"is_pc_task": True, "steps": [{"intent": "general", "app_hint": "Archivo"}]}),
        json.dumps({"checks": checks}), *[json.dumps({"tool": t, "params": p}) for t, p in actions]], capture_requests=True)
    chat, _, service, _ = compose(db, persona_dir, provider=provider, with_planner=True)
    desktop = Choices()
    desktop.add_foreign("archivo.exe", "Archivo")
    service.ports.desktop = desktop
    try:
        reply = await chat.handle("s1", f"En la app Archivo {phrase} Lecturas", now=NOW)
        assert reply.hands_task_id and reviewed in reply.text, reply.text
        assert not desktop.calls
        row = await service._journal.get(reply.hands_task_id)
        assert row.data["spec"]["params"][0]["completion_checks"] == checks
        await chat.handle("s1", "sí", now=NOW)
        final = await wait_done(service, reply.hands_task_id)
        assert (final.state is TaskState.COMPLETED) is actually_change, final.report
        for request in provider.captured_requests[2:]:
            envelope = json.loads(request.messages[0].content.split("\nLatest observation:", 1)[0])
            assert envelope["apps_allowed"] == []
            assert envelope["window_access"] == [{"window": "v1", "mode": "named_controls"}]
    finally:
        await service.aclose()


@pytest.mark.parametrize("selected,expanded,expected", [
    (True, "expanded", (True, "expanded")), (False, "collapsed", (False, "collapsed")),
    ("false", "invalid", (None, None)), (None, None, (None, None))])
def test_native_state_decoder_preserves_unknown_states(selected, expanded, expected):
    from asuna.hands.windows.host_client import element_from_dict
    desktop = Choices()
    win = desktop.add_foreign("archivo.exe", "Archivo")
    row = asdict(desktop._elements(desktop.wins[win.hwnd])[1])
    row.update(rect=None, selected=selected, expand_state=expanded)
    item = element_from_dict(row)
    assert (item.selected, item.expand_state) == expected

