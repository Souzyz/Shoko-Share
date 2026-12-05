"""Task-scoped popup handoff, supervised by the native host process.

The browser connection pauses new pages; the extension alone decides which
tab belongs to the task. No existing unrelated page is inspected or adopted.
"""
from __future__ import annotations

import asyncio
import contextlib
from pathlib import Path
import re

from asuna.hands.cdp.browser import ShokoBrowser, normalize_origin
from asuna.hands.cdp.client import CdpConnection


def endpoint_from_file(filename: str) -> str:
    path = Path(filename)
    if not path.is_absolute() or path.name != "DevToolsActivePort":
        raise ValueError("invalid_debugging_file")
    with path.open("rb") as handle:
        raw = handle.read(513)
    if len(raw) > 512:
        raise ValueError("invalid_debugging_file")
    lines = raw.decode("ascii").splitlines()
    if len(lines) != 2 or not lines[0].isdigit() or not 1 <= int(lines[0]) <= 65535:
        raise ValueError("invalid_debugging_file")
    if not re.fullmatch(r"/devtools/browser/[A-Za-z0-9-]{1,128}", lines[1]):
        raise ValueError("invalid_debugging_file")
    return f"ws://127.0.0.1:{int(lines[0])}{lines[1]}"


class PopupGuard(ShokoBrowser):
    def __init__(self, emit):
        super().__init__(profile_dir="unused-popup-guard", allow_loopback_submit=False)
        self.emit = emit

    async def _prepare_target(self, conn, session, waiting):
        # Fetch/autoattach are browser-side. Renderer setup before resume can
        # deadlock a noopener popup; the extension does it after handoff.
        return

    def _record_blocked(self, url, method):
        self.emit({"method": "Manos.blocked", "params": {
            "origin": normalize_origin(url) or "unknown", "method": method.upper()[:16]}})

    def _kill_owned_now(self, reason):
        # This class never owns the user's browser process.
        return False


class PopupMonitor:
    def __init__(self, rpc, emit, *, connect=CdpConnection.connect):
        self.rpc, self.emit, self.connect = rpc, emit, connect
        self.conn = None
        self.endpoint = None
        self.guard = PopupGuard(emit)
        self.roots = set()
        self.pending = set()
        self.adopted = set()
        self.jobs = set()
        self.active = False
        self.unsubscribes = []

    def policy(self, value):
        value = value if isinstance(value, dict) else {}
        origins = value.get("origins", [])
        self.guard.set_submit_policy(tuple(o for o in origins if isinstance(o, str)))
        self.guard._allow_loopback = value.get("loopback") is True

    async def start(self, filename):
        selected = await self.rpc("Manos.popupRoots", {})
        roots = {t["targetId"] for t in selected.get("tabs", [])
                 if isinstance(t, dict) and isinstance(t.get("targetId"), str)}
        if not roots or len(roots) > 16:
            raise ValueError("no_shared_tabs")
        if self.active:
            self.roots = roots
            return
        endpoint = endpoint_from_file(filename)
        if self.conn is None or self.conn.closed or self.endpoint != endpoint:
            await self.stop()
            # The browser may be waiting for its own, manual permission UI.
            self.conn = await self.connect(endpoint, timeout_s=120)
            self.endpoint = endpoint
            self.guard._conn = self.conn
            self.conn.on_close(self._connection_lost)
        self.roots = roots
        try:
            # A stale or different profile's port must not claim readiness.
            # Only identifiers supplied by the selection authority are queried.
            for target in roots:
                info = await self.conn.call("Target.getTargetInfo", {"targetId": target}, timeout_s=5)
                if info.get("targetInfo", {}).get("targetId") != target:
                    raise ValueError("different_browser_instance")
            self.active = True
            self.unsubscribes = [
                self.conn.on("Fetch.requestPaused", self.guard._on_request_paused),
                self.conn.on("Target.detachedFromTarget", self.guard._on_detached),
                self.conn.on("Target.attachedToTarget", self._attached),
            ]
            await self.conn.call("Target.setAutoAttach", {"autoAttach": True,
                "waitForDebuggerOnStart": True, "flatten": True,
                "filter": [{"type": "page", "exclude": False}, {"exclude": True}]}, timeout_s=5)
        except BaseException:
            await self.stop()
            raise

    def _connection_lost(self):
        if self.active:
            self.active = False
            self.emit({"method": "Manos.popupFailed", "params": {"reason": "popup_connection_lost"}})

    def _attached(self, params, parent_sid):
        job = asyncio.create_task(self._handle(params, parent_sid))
        self.jobs.add(job)
        job.add_done_callback(self.jobs.discard)

    async def _handle(self, params, parent_sid):
        conn = self.conn
        if conn is None:
            return
        sid = params.get("sessionId")
        info = params.get("targetInfo") or {}
        target = info.get("targetId")
        if not isinstance(sid, str) or not isinstance(target, str):
            return
        if parent_sid in self.guard._sessions:
            if self.active:
                await self.guard._on_attached(params, parent_sid)
            return
        owned = (self.active and params.get("waitingForDebugger") is True
                 and info.get("type") == "page" and info.get("openerId") in self.roots)
        if not owned:
            # Resume existing and unrelated pages immediately. Never read DOM,
            # URLs or titles from them, nor send their metadata to the app.
            with contextlib.suppress(Exception):
                await conn.call("Runtime.runIfWaitingForDebugger", session_id=sid, timeout_s=2)
                await conn.call("Target.detachFromTarget", {"sessionId": sid}, timeout_s=2)
            return
        self.pending.add(target)
        stage = "guard"
        try:
            if len(self.roots) + len(self.pending) > 16:
                raise ValueError("tab_limit")
            await self.guard._on_attached(params, None)
            if not self.active or not self.guard._sessions[sid].guarded:
                raise ValueError("popup_guard_unavailable")
            stage = "adoption"
            tab = await self.rpc("Manos.adoptPopup", {
                "targetId": target, "openerTargetId": info["openerId"]})
            # Once the extension accepts it, preserve this tab on release.
            self.adopted.add(target)
            self.pending.discard(target)
            if self.active:
                self.roots.add(target)
                self.emit({"method": "Manos.popup", "params": tab})
        except (Exception, asyncio.CancelledError):
            if target not in self.adopted:
                with contextlib.suppress(Exception):
                    await conn.call("Target.closeTarget", {"targetId": target}, timeout_s=2)
            if self.active:
                self.emit({"method": "Manos.popupFailed", "params": {"reason": "popup_handoff_failed", "stage": stage}})
        finally:
            self.pending.discard(target)

    async def stop(self, *, keep_connection=False):
        self.active = False
        conn = self.conn
        if conn is None:
            return
        # Unadopted task-created windows are closed before removing the guard.
        # Existing tabs and successfully adopted windows remain open.
        for target in tuple(self.pending):
            with contextlib.suppress(Exception):
                await conn.call("Target.closeTarget", {"targetId": target}, timeout_s=2)
        for job in tuple(self.jobs):
            job.cancel()
        if self.jobs:
            await asyncio.gather(*tuple(self.jobs), return_exceptions=True)
        released = False
        try:
            await conn.call("Target.setAutoAttach", {"autoAttach": False,
                "waitForDebuggerOnStart": False, "flatten": True}, timeout_s=2)
            released = True
        except Exception:
            pass
        for unsubscribe in self.unsubscribes:
            unsubscribe()
        self.unsubscribes.clear()
        for job in tuple(self.jobs):
            job.cancel()
        if self.jobs:
            await asyncio.gather(*tuple(self.jobs), return_exceptions=True)
        # An idle transport carries no page sessions, observers or task grants.
        # A failed detach must close it, never preserve uncertain authority.
        if not keep_connection or not released or conn.closed:
            await conn.close(timeout_s=2)
            self.conn = self.guard._conn = None
            self.endpoint = None
        self.guard._reset_sessions()
        self.policy({})
        self.roots.clear()
        self.pending.clear()
        self.adopted.clear()
