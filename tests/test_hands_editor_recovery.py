"""Real task, journal and policy; a changing editor port supplies the fault."""
from dataclasses import replace

import pytest

from asuna.hands.models import HandsError, TaskState
from hands_fakes import FakeDesktop
from test_hands_service import db, make_service, spec_of, scope_for, wait_final, wait_state  # noqa: F401


class ChangingEditor(FakeDesktop):
    def __init__(self):
        super().__init__()
        self.title_changed = False
        self.ambiguous = False
        self.truncated = False
        self.padding = 0
        self.changed_id = False
        self.written = []

    def _elements(self, win):
        elements = list(super()._elements(win))
        if self.title_changed:
            elements[1] = replace(elements[1], name="Otro documento")
        if self.changed_id:
            elements[1] = replace(elements[1], automation_id="different-document")
        elements.extend(replace(elements[3], ref=f"e{self.epoch}.{100 + i}") for i in range(self.padding))
        if self.ambiguous:
            elements.append(replace(elements[1], ref=f"e{self.epoch}.6"))
        return tuple(elements)

    async def snapshot(self, *args, **kwargs):
        return replace(await super().snapshot(*args, **kwargs), truncated=self.truncated)

    async def type_text(self, *args, **kwargs):
        self.written.append(args[2])
        return await super().type_text(*args, **kwargs)


async def start(service):
    spec = spec_of("abre la app de prueba y escribe «abcdefghij»")
    proposal = await service.propose("s1", spec, scope_for(spec), "Abrir y escribir")
    await service.accept(proposal.task_id)
    return proposal.task_id


@pytest.mark.parametrize("recreate", [False, True])
async def test_resume_rebinds_replaced_editor_and_only_types_remaining_text(db, recreate):
    desktop = ChangingEditor()
    desktop.interrupt_after = 4
    service, _ = make_service(db, desktop=desktop)
    try:
        task = await start(service)
        await wait_state(service, task, TaskState.PAUSED)
        win = next(iter(desktop.wins.values()))
        assert win.value == "abcd"
        if recreate:
            desktop.refs.clear()  # app discarded the old UIA object; window and content survive
        await service.resume(task)
        final = await wait_final(service, task)
        assert final.state is TaskState.COMPLETED, final.report
        assert win.value == "abcdefghij" and desktop.written == ["abcdefghij", "efghij"]
        assert desktop.calls.count("launch") == 1
    finally:
        await service.aclose()


@pytest.mark.parametrize("kind", ["renamed", "changed_id", "ambiguous", "truncated", "replaced_window"])
async def test_recovery_never_redirects_writes_to_a_different_or_ambiguous_target(db, kind):
    desktop = ChangingEditor()
    desktop.interrupt_after = 4
    service, _ = make_service(db, desktop=desktop)
    try:
        task = await start(service)
        await wait_state(service, task, TaskState.PAUSED)
        win = next(iter(desktop.wins.values()))
        desktop.refs.clear()
        if kind == "renamed":
            desktop.title_changed = True
        elif kind == "changed_id":
            desktop.changed_id = True
        elif kind == "ambiguous":
            desktop.ambiguous = True
        elif kind == "truncated":
            desktop.truncated = True
        else:
            win.info = replace(win.info, pid=win.info.pid + 100)
        await service.resume(task)
        final = await wait_final(service, task)
        assert final.state is not TaskState.COMPLETED
        assert win.value == "abcd" and len(desktop.written) == 1
    finally:
        await service.aclose()


@pytest.mark.parametrize("corrected", [False, True])
async def test_help_does_not_silently_adopt_partial_text_as_a_new_baseline(db, corrected):
    desktop = ChangingEditor()
    desktop.interrupt_after = 4
    service, _ = make_service(db, desktop=desktop)
    try:
        task = await start(service)
        await wait_state(service, task, TaskState.PAUSED)
        win = next(iter(desktop.wins.values()))
        win.value = "abcd [edición externa]"
        await service.resume(task)
        paused = await wait_state(service, task, TaskState.NEEDS_INTERVENTION)
        if corrected:
            win.value = "abcdef"  # user restores the expected document, with two more requested letters
        await service.decide(task, True, paused.escalation.escalation_id)
        final = await wait_final(service, task)
        if corrected:
            assert final.state is TaskState.COMPLETED
            assert win.value == "abcdefghij" and desktop.written[-1] == "ghij"
        else:
            assert final.state is not TaskState.COMPLETED
            assert win.value == "abcd [edición externa]" and len(desktop.written) == 1
    finally:
        await service.aclose()


@pytest.mark.parametrize("truncated,padding", [(False, 0), (False, 125), (True, 0)])
async def test_initial_incomplete_or_ambiguous_editor_selection_does_not_pick_first(db, truncated, padding):
    desktop = ChangingEditor()
    desktop.truncated = truncated
    desktop.ambiguous = not truncated
    desktop.padding = padding
    service, _ = make_service(db, desktop=desktop)
    try:
        final = await wait_final(service, await start(service))
        assert final.state is not TaskState.COMPLETED
        assert not desktop.written
    finally:
        await service.aclose()


@pytest.mark.parametrize("same_focused_editor,foreground", [(True, True), (False, True), (True, False)])
async def test_app_rebuilds_its_focused_editor_without_human_input(db, same_focused_editor, foreground):
    class RebuildWhileTyping(ChangingEditor):
        rebuilt = False

        def _elements(self, win):
            elements = list(super()._elements(win))
            elements[1] = replace(elements[1], focused=self.rebuilt and same_focused_editor)
            return tuple(elements)

        async def type_text(self, hwnd, expect_pid, text, **kwargs):
            if not self.rebuilt:
                self.rebuilt = True
                self.written.append(text)
                self._mut("type_text")
                self._check(hwnd, expect_pid).value += text[:4]
                self.wins[hwnd].info = replace(self.wins[hwnd].info, foreground=foreground)
                self.refs.clear()
                raise HandsError("target_changed", attempted=True,
                                 detail={"reason": "focus_changed", "sent": 4})
            return await super().type_text(hwnd, expect_pid, text, **kwargs)

    desktop = RebuildWhileTyping()
    service, _ = make_service(db, desktop=desktop)
    try:
        task = await start(service)
        if not (same_focused_editor and foreground):
            await wait_state(service, task, TaskState.PAUSED)
            assert desktop.written == ["abcdefghij"]
            await service.resume(task)
        final = await wait_final(service, task)
        assert final.state is TaskState.COMPLETED, final.report
        assert next(iter(desktop.wins.values())).value == "abcdefghij"
        assert desktop.written == ["abcdefghij", "efghij"]
    finally:
        await service.aclose()


@pytest.mark.parametrize("progress", [True, False])
async def test_many_interface_changes_keep_verified_progress_but_stalls_are_bounded(db, progress):
    class RepeatedRebuild(ChangingEditor):
        def _elements(self, win):
            elements = list(super()._elements(win))
            elements[1] = replace(elements[1], focused=True)
            return tuple(elements)

        async def type_text(self, hwnd, expect_pid, text, **kwargs):
            if progress and len(text) == 1:
                return await super().type_text(hwnd, expect_pid, text, **kwargs)
            self.written.append(text)
            self._mut("type_text")
            self._check(hwnd, expect_pid).value += text[:1] if progress else ""
            self.refs.clear()
            raise HandsError("target_changed", attempted=True,
                             detail={"reason": "focus_changed", "sent": int(progress)})

    desktop = RepeatedRebuild()
    service, _ = make_service(db, desktop=desktop)
    try:
        final = await wait_final(service, await start(service))
        if progress:
            assert final.state is TaskState.COMPLETED, final.report
            assert next(iter(desktop.wins.values())).value == "abcdefghij"
            assert desktop.written == ["abcdefghij"[i:] for i in range(10)]
        else:
            assert final.state is not TaskState.COMPLETED
            assert not next(iter(desktop.wins.values())).value
            assert len(final.steps) < 60  # stalled recovery stops before exhausting the entire task
    finally:
        await service.aclose()
