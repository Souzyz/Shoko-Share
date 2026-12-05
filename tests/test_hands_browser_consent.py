"""Manual browser connection waits and authority release between real tasks."""
import asyncio
import queue

import pytest

from asuna.hands.models import HandsError, TaskState
from asuna.hands.personal_browser import popup_host as host_module
from asuna.hands.personal_browser.popups import PopupMonitor
from test_hands_popups import Connection, fixture, popup
from test_hands_review_fixes import _runner
from test_conversation import NOW, db, persona_dir  # noqa: F401


async def test_chat_resume_does_not_claim_to_approve_browser_connection(db, persona_dir):
    from test_hands_resource_context import browser_setup
    from test_hands_service import wait_state
    from test_hands_conversation import wait_done
    conversation, provider, service, browser = browser_setup(db, persona_dir)
    pending = asyncio.get_running_loop().create_future()
    handler = None
    def connect_handler(value):
        nonlocal handler
        handler = value
    async def ensure(**kwargs):
        assert handler is not None
        await handler(pending)
    browser.set_connection_handler = connect_handler
    browser.ensure = ensure
    try:
        proposal = await conversation.handle('s1', 'Lee mi pestaña', now=NOW)
        await conversation.handle('s1', 'sí', now=NOW)
        waiting = await wait_state(service, proposal.hands_task_id, TaskState.NEEDS_INTERVENTION)
        assert waiting.escalation.manual_only and not pending.done()
        reply = await conversation.handle('s1', 'continúa', now=NOW)
        assert all(e.action_kind != 'task_resumed' for e in reply.hands_evidence)
        assert waiting.escalation.question in reply.text
        for command in ('sí', 'cómo va la tarea'):
            reply = await conversation.handle('s1', command, now=NOW)
            assert waiting.escalation.question in reply.text
            assert '(sí / no)' not in reply.text and '(yes / no)' not in reply.text
        assert service.active_snapshot().state is TaskState.NEEDS_INTERVENTION
        assert not browser.reads and not pending.done() and provider.call_count == 0
        await conversation.handle('s1', 'detente', now=NOW)
        assert (await wait_done(service, proposal.hands_task_id)).state is TaskState.STOPPED
        assert not browser.reads
    finally:
        pending.cancel()
        await service.aclose()


async def test_native_host_reuses_consent_but_revalidates_each_task(tmp_path, monkeypatch):
    connections = []
    replies = queue.Queue()
    roots = {"one": "root-one", "two": "root-two"}
    async def connect(*args, **kwargs):
        conn = Connection(); connections.append(conn); return conn
    monkeypatch.setattr(host_module, "PopupMonitor", lambda rpc, emit: PopupMonitor(rpc, emit, connect=connect))
    def extension(message):
        if message["method"] == "Manos.popupRoots":
            host.feed({"id": message["id"], "bridge": message["bridge"],
                       "result": {"tabs": [{"targetId": roots[message["bridge"]]}]}})
    host = host_module.PopupHost(extension, replies.put)
    port = tmp_path / "DevToolsActivePort"; port.write_text("1234\n/devtools/browser/fixture")
    try:
        for identity in roots:
            host.policy(identity, {"origins": ["https://allowed.test"] if identity == "one" else []})
            host.start({"id": identity, "bridge": identity, "params": {"portFile": str(port)}})
            reply = await asyncio.to_thread(replies.get, True, 2)
            assert reply.get("result", {}).get("ready") is True
            assert host.monitor.roots == {roots[identity]}
            assert host.monitor.guard._allowed_origins == ({"https://allowed.test"} if identity == "one" else set())
            await asyncio.wrap_future(host.release(identity, {"method": "Manos.release", "bridge": identity}))
            assert not any(c.listeners for c in connections)
        # Public host start/release, not a mocked successful cache lookup.
        assert len(connections) == 1
        assert not connections[0].closed
        checked = [p["targetId"] for m,p,_ in connections[0].calls if m == "Target.getTargetInfo"]
        assert checked == ["root-one", "root-two"]
        assert not host.monitor.roots and not host.monitor.guard._allowed_origins
        assert len(connections[0].close_callbacks) == 1
    finally:
        await asyncio.to_thread(host.close)
    assert all(c.closed for c in connections)


async def test_idle_transport_has_no_page_authority_and_error_cleanup_closes_it(tmp_path):
    monitor, conn, events, calls = await fixture(tmp_path)
    await monitor._handle(popup(), None)
    await monitor.stop(keep_connection=True)
    assert not conn.closed and not conn.listeners and not monitor.active
    assert not monitor.roots and not monitor.adopted and not monitor.guard._sessions
    assert not monitor.guard._allowed_origins and not monitor.guard._allow_loopback
    count = len(events)
    await conn.close()  # revoking the browser while idle cannot announce a task event
    assert len(events) == count
    monitor, conn, _, _ = await fixture(tmp_path)
    original = conn.call
    async def fail_release(method, params=None, **kwargs):
        if method == "Target.setAutoAttach" and params.get("autoAttach") is False:
            raise HandsError("internal", "release failed")
        return await original(method, params, **kwargs)
    conn.call = fail_release
    await monitor.stop(keep_connection=True)
    assert conn.closed and monitor.conn is None


async def test_changed_browser_instance_replaces_idle_connection(tmp_path):
    monitor, old, _, _ = await fixture(tmp_path)
    await monitor.stop(keep_connection=True)
    new = Connection()
    async def connect(*args, **kwargs): return new
    monitor.connect = connect
    port = tmp_path / "DevToolsActivePort"; port.write_text("5678\n/devtools/browser/other")
    await monitor.start(str(port))
    assert old.closed and monitor.conn is new
    await monitor.stop()
    assert new.closed


@pytest.mark.parametrize("stop", [False, True])
async def test_connection_wait_pauses_work_deadline_and_never_accepts_from_chat(stop):
    from asuna.hands.deadline import WorkDeadline
    from asuna.hands.runner import TaskStopped
    runner, control = _runner()
    shown = asyncio.Event()
    async def state_changed(state, reason, escalation):
        if state == TaskState.NEEDS_INTERVENTION:
            assert escalation.manual_only and escalation.kind == "help"
            shown.set()
    runner._set_state = state_changed
    pending = asyncio.get_running_loop().create_future()
    async def work():
        async with WorkDeadline(.04) as deadline:
            runner._action_deadlines.add(deadline)
            try: await runner.handle_browser_connection(pending)
            finally: runner._action_deadlines.discard(deadline)
    job = asyncio.create_task(work())
    await asyncio.wait_for(shown.wait(), 1)
    assert not control.decide(True)
    await asyncio.sleep(.08)
    assert not job.done() and not pending.done()
    if stop:
        control.request_stop()
        with pytest.raises(TaskStopped): await asyncio.wait_for(job, 1)
        assert not pending.done()
        pending.cancel()
    else:
        pending.set_result({"ready": True})
        await asyncio.wait_for(job, 1)
    assert control.decision is None and not runner._action_deadlines


@pytest.mark.parametrize("result", ["success", "rejected", "stop"])
async def test_adapter_wait_reaches_real_runner_and_consumes_pending_call(result):
    from asuna.hands.personal_browser.adapter import PersonalBrowser
    from asuna.hands.runner import TaskStopped
    from asuna.hands.deadline import WorkDeadline
    runner, control = _runner()
    pending = asyncio.get_running_loop().create_future()
    shown = asyncio.Event()
    async def changed(state, reason, escalation):
        if state == TaskState.NEEDS_INTERVENTION: shown.set()
    runner._set_state = changed
    class Conn:
        closed = False
        async def call(self, method, params, **kwargs):
            assert method == "Manos.popupsStart"
            return await pending
    browser = PersonalBrowser(); browser._conn = Conn()
    browser.set_connection_handler(runner.handle_browser_connection)
    async def work():
        async with WorkDeadline(1) as deadline:
            runner._action_deadlines.add(deadline)
            try: await browser._start_popups()
            finally: runner._action_deadlines.discard(deadline)
    job = asyncio.create_task(work())
    await asyncio.wait_for(shown.wait(), 2)
    assert not control.decide(True)
    if result == "stop":
        control.request_stop()
        with pytest.raises(TaskStopped): await job
        assert pending.cancelled()
    elif result == "rejected":
        pending.set_exception(HandsError("internal", "fixture declined"))
        with pytest.raises(HandsError) as err: await job
        assert err.value.detail["reason"] == "popup_connection_unavailable"
    else:
        pending.set_result({"ready": True})
        await job
