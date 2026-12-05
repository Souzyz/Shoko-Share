"""Async popup supervision behind the native host's authenticated transport."""
from __future__ import annotations

import asyncio
import contextlib
import itertools
import threading

from .popups import PopupMonitor


class PopupHost:
    def __init__(self, send_extension, send_client):
        self.send_extension, self.send_client = send_extension, send_client
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True, name="ShokoPopupGuard")
        self.pending = {}
        self.ids = itertools.count(1)
        self.monitor = None
        self.identity = None
        self.policies = {}
        self.starts = {}
        self.lock = asyncio.Lock()
        self.thread.start()

    def feed(self, message):
        key = message.get("id")
        if not isinstance(key, str) or not key.startswith("popup-host:"):
            return False
        def received():
            entry = self.pending.get(key)
            if entry is None or entry[0] != message.get("bridge") or entry[1].done():
                return
            if "error" in message:
                entry[1].set_exception(ValueError("popup_extension_rejected"))
            else:
                entry[1].set_result(message.get("result", {}))
        self.loop.call_soon_threadsafe(received)
        return True

    def policy(self, identity, value):
        def update():
            self.policies[identity] = value
            if self.identity == identity and self.monitor:
                self.monitor.policy(value)
        self.loop.call_soon_threadsafe(update)

    async def _rpc(self, identity, method, params):
        key = "popup-host:" + str(next(self.ids))
        future = self.loop.create_future()
        self.pending[key] = (identity, future)
        try:
            self.send_extension({"id": key, "method": method, "params": params,
                "bridge": identity, "submitPolicy": self.policies.get(identity, {})})
            async with asyncio.timeout(12):
                return await future
        finally:
            self.pending.pop(key, None)

    def start(self, message):
        asyncio.run_coroutine_threadsafe(self._start_tracked(message), self.loop)

    async def _start_tracked(self, message):
        identity, job = message["bridge"], asyncio.current_task()
        self.starts.setdefault(identity, set()).add(job)
        try:
            await self._start(message)
        finally:
            self.starts[identity].discard(job)
            if not self.starts[identity]:
                self.starts.pop(identity)

    async def _start(self, message):
        identity = message["bridge"]
        async with self.lock:
            try:
                if self.identity != identity:
                    if self.monitor:
                        await self.monitor.stop(keep_connection=True)
                    self.identity = identity
                    rpc = lambda method, params: self._rpc(identity, method, params)
                    emit = lambda event: self.send_client({**event, "bridge": identity})
                    if self.monitor is None:
                        self.monitor = PopupMonitor(rpc, emit)
                    else:
                        self.monitor.rpc, self.monitor.emit = rpc, emit
                        self.monitor.guard.emit = emit
                self.monitor.policy(self.policies.get(identity, {}))
                await self.monitor.start(str(message.get("params", {}).get("portFile", "")))
                self.monitor.policy(self.policies.get(identity, {}))
                result = {"result": {"ready": True}}
            except Exception:
                if self.monitor:
                    await self.monitor.stop()
                self.monitor, self.identity = None, None
                result = {"error": {"code": -32000, "message": "popup_connection_unavailable"}}
            self.send_client({"id": message.get("id"), **result, "bridge": identity})

    def release(self, identity, message):
        return asyncio.run_coroutine_threadsafe(self._release(identity, message), self.loop)

    async def _release(self, identity, message=None, *, close=False):
        starts = tuple(self.starts.get(identity, ()))
        for job in starts:
            job.cancel()
        if starts:
            await asyncio.gather(*starts, return_exceptions=True)
        async with self.lock:
            if (self.identity == identity or close) and self.monitor:
                await self.monitor.stop(keep_connection=not close)
                if self.monitor.conn is None:
                    self.monitor = None
                self.identity = None
            self.policies.pop(identity, None)
            if message is not None:
                self.send_extension(message)

    def close(self):
        future = asyncio.run_coroutine_threadsafe(self._release(self.identity, close=True), self.loop)
        with contextlib.suppress(Exception):
            future.result(timeout=5)
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(timeout=1)
