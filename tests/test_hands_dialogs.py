"""Modal decisions pass through the live task, exact question and policy."""
from __future__ import annotations

import asyncio
import json

import pytest

from asuna.hands.models import ActionRequest, Escalation, RiskKind, TaskScope
from asuna.hands.policy import HandsPolicy, PolicyContext
from asuna.hands.runner import TaskControl
from asuna.hands.tools import validate
from asuna.hands.deadline import WorkDeadline


def test_dialog_permission_cannot_be_invented_by_model_or_reused():
    action = ActionRequest(tool="browser.respond_dialog", params={"dialog_id": "a" * 32}, decided_by="model")
    spec, params = validate(action)
    ctx = PolicyContext(scope=TaskScope(routes=("browser",)))
    assert HandsPolicy().check(action, spec, params, ctx).verdict == "deny"
    ctx.extra["dialog_response_id"] = "b" * 32
    assert HandsPolicy().check(action, spec, params, ctx).verdict == "deny"
    ctx.extra["dialog_response_id"] = "a" * 32
    assert HandsPolicy().check(action, spec, params, ctx).allowed


async def test_prompt_needs_exact_question_and_explicit_text_even_if_empty():
    control = TaskControl()
    control.decision = asyncio.get_running_loop().create_future()
    control.escalation = Escalation(risk=RiskKind.EXTERNAL_SUBMIT, question="Site prompt", kind="dialog", text_response=True)
    identity = control.escalation.escalation_id
    assert not control.decide(True)
    assert not control.decide(True, "old", "answer")
    assert not control.decide(True, identity)
    assert not control.decide(True, identity, "x" * 2001)
    assert not control.decision.done()
    assert control.decide(True, identity, "")
    assert control.response_text == ""
    assert not control.decide(False, identity)


async def test_cancel_prompt_does_not_require_text():
    control = TaskControl()
    control.decision = asyncio.get_running_loop().create_future()
    control.escalation = Escalation(risk=RiskKind.NORMAL, question="Site", kind="dialog", text_response=True)
    assert control.decide(False, control.escalation.escalation_id)
    assert control.decision.result() is False


async def test_sensitive_dialog_can_only_be_cancelled_from_shoko():
    control = TaskControl()
    control.decision = asyncio.get_running_loop().create_future()
    control.escalation = Escalation(risk=RiskKind.CREDENTIALS, question="Site", kind="dialog", manual_only=True)
    assert not control.decide(True, control.escalation.escalation_id, "never transmit")
    assert control.decide(False, control.escalation.escalation_id)


async def test_human_wait_suspends_deadline_but_resumed_work_still_expires():
    with pytest.raises(TimeoutError):
        async with WorkDeadline(.04) as deadline:
            deadline.pause()
            await asyncio.sleep(.08)
            deadline.resume()
            await asyncio.sleep(.08)
    deadline.resume()  # no rescheduling an already completed scope


async def test_stopping_a_paused_deadline_remains_immediate():
    ready = asyncio.Event()
    async def work():
        async with WorkDeadline(.05) as deadline:
            deadline.pause()
            ready.set()
            await asyncio.Event().wait()
    job = asyncio.create_task(work())
    await ready.wait()
    job.cancel()
    with pytest.raises(asyncio.CancelledError):
        await job


async def test_dialog_wait_does_not_disable_network_guard_or_other_tab_deadlines():
    from asuna.hands.cdp.client import CdpConnection
    from asuna.hands.models import HandsError
    class Wire:
        def __init__(self):
            self.out = asyncio.Queue()
            self.incoming = asyncio.Queue()
        async def send_text(self, value):
            await self.out.put(json.loads(value))
        async def recv(self):
            return await self.incoming.get()
        async def close(self, **kwargs):
            pass
        def abort(self):
            pass
    wire = Wire()
    conn = CdpConnection(wire, default_timeout_s=.04)
    first = asyncio.create_task(conn.call("Runtime.evaluate", session_id="A"))
    message = await wire.out.get()
    conn.modal_wait("A", True)
    guard = asyncio.create_task(conn.call("Fetch.continueRequest", session_id="A"))
    other = asyncio.create_task(conn.call("Runtime.evaluate", session_id="B"))
    reply = asyncio.create_task(conn.call("Page.handleJavaScriptDialog", session_id="A"))
    try:
        for task in (guard, other, reply):
            with pytest.raises(HandsError) as err:
                await task
            assert err.value.code == "timeout"
        assert not first.done()
        conn.modal_wait("A", False)
        await wire.incoming.put(json.dumps({"id": message["id"], "result": {"answer": 81}}))
        assert await first == {"answer": 81}
        assert not conn._deadlines
    finally:
        await conn.close()


async def test_browser_question_cannot_replace_an_already_visible_permission():
    from test_hands_review_fixes import _runner
    runner, control = _runner()
    shown = asyncio.Queue()
    async def state_changed(state, reason, escalation):
        if escalation is not None:
            await shown.put(escalation)
    runner._set_state = state_changed
    first = Escalation(risk=RiskKind.EXTERNAL_SUBMIT, question="Existing permission")
    second = Escalation(risk=RiskKind.NORMAL, question="Browser dialog", kind="dialog")
    one = asyncio.create_task(runner._ask(first))
    assert (await shown.get()).escalation_id == first.escalation_id
    two = asyncio.create_task(runner._ask(second))
    try:
        await asyncio.sleep(0)  # let the second ask reach its lock/state boundary
        assert control.escalation.escalation_id == first.escalation_id
        assert control.decide(True, first.escalation_id)
        assert await one is True
        assert (await shown.get()).escalation_id == second.escalation_id
        assert not control.decide(True, first.escalation_id)
        assert control.decide(False, second.escalation_id)
        assert await two is False
    finally:
        one.cancel(); two.cancel()
        await asyncio.gather(one, two, return_exceptions=True)


async def test_manual_dialog_close_retains_no_user_input():
    from asuna.hands.cdp.dialogs import Dialogs, Pending
    from asuna.hands.ports import WebDialog
    class Conn:
        def modal_wait(self, sid, waiting):
            assert sid == "S" and waiting is False
    dialogs = Dialogs()
    item = Pending(WebDialog("a" * 32, "tab", "https://example.test", "prompt", "Password", True),
                   "S", asyncio.get_running_loop().create_future())
    dialogs.pending["S"] = item
    dialogs.closed(Conn(), {"result": True, "userInput": "fictitious private answer"}, "S")
    assert item.closed.result() == {"result": True}
    assert not dialogs.pending
