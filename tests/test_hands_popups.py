"""Popup ownership, bootstrap order and native-host lifecycle regressions."""
import asyncio
from pathlib import Path

import pytest

from asuna.hands.intent import parse
from asuna.hands.models import TaskIntent
from asuna.hands.personal_browser.popups import PopupMonitor, endpoint_from_file


@pytest.mark.parametrize("text", ["Abre y lee la ventana del botón «Reporte final»",
                                  'Open and read the popup from the button "Final report"'])
def test_popup_chat_has_one_explicit_task(text):
    request = parse(text)
    assert request.spec.intents == (TaskIntent.BROWSER_TABS,)
    assert request.spec.params[0]["operation"] == "popup"


@pytest.mark.parametrize("data", ["0\n/devtools/browser/id", "70000\n/devtools/browser/id",
                                     "55\n//external.test/", "55\n/devtools/page/id", "55\n/devtools/browser/id\nextra"])
def test_only_local_browser_endpoint_is_accepted(tmp_path, data):
    path = tmp_path / "DevToolsActivePort"; path.write_text(data)
    with pytest.raises(ValueError): endpoint_from_file(str(path))


class Connection:
    def __init__(self):
        self.calls = []; self.listeners = {}; self.closed = False
        self.fail_guard = False
        self.close_callbacks = []

    async def call(self, method, params=None, **kwargs):
        self.calls.append((method, params or {}, kwargs.get("session_id")))
        if self.fail_guard and method == "Fetch.enable":
            from asuna.hands.models import HandsError
            raise HandsError("internal", "fixture")
        if method == "Target.getTargetInfo":
            return {"targetInfo": {"targetId": params["targetId"]}}
        return {}

    def on(self, name, fn):
        self.listeners[name] = fn
        return lambda: self.listeners.pop(name, None)

    def on_close(self, fn): self.close_callbacks.append(fn)

    async def close(self, **kwargs):
        self.closed = True
        for callback in self.close_callbacks: callback()


async def fixture(tmp_path, *, rpc_hook=None):
    conn = Connection(); events = []; calls = []
    async def connect(url, **kw): return conn
    async def rpc(method, params):
        calls.append((method, params))
        if method == "Manos.popupRoots": return {"tabs": [{"targetId": "root", "tabId": 1}]}
        if rpc_hook: await rpc_hook()
        return {"tabId": 2, "sessionId": "tab:2", "url": "https://example.test/"}
    monitor = PopupMonitor(rpc, events.append, connect=connect)
    port = tmp_path / "DevToolsActivePort"; port.write_text("1234\n/devtools/browser/fixture")
    await monitor.start(str(port))
    return monitor, conn, events, calls


def popup(*, opener="root", waiting=True):
    return {"sessionId": "new-session", "waitingForDebugger": waiting,
            "targetInfo": {"type": "page", "targetId": "new-target", "openerId": opener,
                           "url": "https://example.test/"}}


@pytest.mark.parametrize("opener,waiting", [("unrelated", True), ("root", False)])
async def test_existing_or_unrelated_pages_are_not_read_or_adopted(tmp_path, opener, waiting):
    monitor, conn, events, calls = await fixture(tmp_path)
    try:
        await monitor._handle(popup(opener=opener, waiting=waiting), None)
        assert [c[0] for c in conn.calls[2:]] == ["Runtime.runIfWaitingForDebugger", "Target.detachFromTarget"]
        assert len(calls) == 1 and events == []
    finally: await monitor.stop()


async def test_guard_precedes_resume_and_same_popup_is_adopted_and_preserved(tmp_path):
    monitor, conn, events, calls = await fixture(tmp_path)
    await monitor._handle(popup(), None)
    names = [c[0] for c in conn.calls]
    assert names.index("Fetch.enable") < names.index("Runtime.runIfWaitingForDebugger")
    assert "Network.setBypassServiceWorker" not in names  # no paused-renderer deadlock
    assert calls[-1] == ("Manos.adoptPopup", {"targetId": "new-target", "openerTargetId": "root"})
    assert events[-1]["method"] == "Manos.popup"
    # Policy applies before extension handoff, including a worker-served page.
    request = {"requestId": "post", "request": {"url": "https://example.test/effect", "method": "POST"}}
    await monitor.guard._on_request_paused(request, "new-session")
    assert conn.calls[-1][0] == "Fetch.failRequest"
    monitor.policy({"origins": ["https://example.test"], "loopback": False})
    await monitor.guard._on_request_paused(request, "new-session")
    assert conn.calls[-1][0] == "Fetch.continueRequest"
    await monitor.stop()
    assert conn.closed and not any(c[0] == "Target.closeTarget" for c in conn.calls)


async def test_failed_guard_closes_only_unadopted_task_window(tmp_path):
    monitor, conn, events, calls = await fixture(tmp_path); conn.fail_guard = True
    await monitor._handle(popup(), None)
    assert ("Target.closeTarget", {"targetId": "new-target"}, None) in conn.calls
    assert len(calls) == 1 and events[-1]["method"] == "Manos.popupFailed"
    assert not any(c[0] == "Runtime.runIfWaitingForDebugger" for c in conn.calls)
    await monitor.stop()


async def test_stop_during_handoff_closes_pending_window_before_releasing_guard(tmp_path):
    entered, waiting = asyncio.Event(), asyncio.Event()
    async def hold(): entered.set(); await waiting.wait()
    monitor, conn, events, calls = await fixture(tmp_path, rpc_hook=hold)
    monitor._attached(popup(), None); await entered.wait()
    await monitor.stop()
    close = next(i for i,c in enumerate(conn.calls) if c[0] == "Target.closeTarget")
    release = next(i for i,c in enumerate(conn.calls) if c[0] == "Target.setAutoAttach" and c[1]["autoAttach"] is False)
    assert close < release and not any(e["method"] == "Manos.popup" for e in events)
    assert not monitor.jobs


async def test_endpoint_for_another_browser_is_not_ready(tmp_path):
    conn = Connection()
    async def wrong_target(*args, **kwargs): return {"targetInfo": {"targetId": "other-browser"}}
    conn.call = wrong_target
    async def connect(*args, **kwargs): return conn
    async def rpc(*args): return {"tabs": [{"targetId": "selected-root"}]}
    monitor = PopupMonitor(rpc, lambda _: None, connect=connect)
    port = tmp_path / "DevToolsActivePort"; port.write_text("1234\n/devtools/browser/fixture")
    with pytest.raises(ValueError, match="different_browser_instance"):
        await monitor.start(str(port))
    assert not monitor.active and conn.closed


async def test_lost_supervision_revokes_connection_but_normal_release_does_not(tmp_path):
    monitor, conn, events, calls = await fixture(tmp_path)
    await conn.close()
    assert not monitor.active
    assert events[-1]["params"]["reason"] == "popup_connection_lost"
    from asuna.hands.personal_browser.adapter import PersonalBrowser
    class Wire:
        aborted = False
        def abort(self): self.aborted = True
    browser = PersonalBrowser(); browser._conn = wire = Wire()
    browser._popup_failed(events[-1]["params"], None)
    assert wire.aborted
    await monitor.stop()
    assert len(events) == 1


async def test_native_host_revocation_cancels_start_without_waiting_for_extension_timeout():
    from asuna.hands.personal_browser.popup_host import PopupHost
    sent = []
    host = PopupHost(sent.append, lambda _: None)
    try:
        host.start({"id": 1, "bridge": "task-a", "params": {"portFile": "unused"}})
        async with asyncio.timeout(2):
            while not sent: await asyncio.sleep(.01)
        assert sent[0]["method"] == "Manos.popupRoots"
        released = host.release("task-a", {"bridge": "task-a", "method": "Manos.release"})
        await asyncio.wait_for(asyncio.wrap_future(released), 2)
        assert sent[-1]["method"] == "Manos.release"
        assert host.monitor is None and not host.pending and not host.starts
        # Late replies are consumed but cannot restart the revoked monitor.
        host.feed({"id": sent[0]["id"], "bridge": "task-a", "result": {"tabs": [{"targetId": "root"}]}})
    finally:
        await asyncio.to_thread(host.close)
