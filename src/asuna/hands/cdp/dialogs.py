"""Task-bound JavaScript dialogs. Page text never chooses a response."""
from __future__ import annotations

import asyncio
import contextlib
import secrets
from dataclasses import dataclass

from asuna.hands.models import HandsError
from asuna.hands.ports import WebDialog


@dataclass(repr=False)
class Pending:
    dialog: WebDialog
    session: str
    closed: asyncio.Future


class Dialogs:
    def __init__(self):
        self.handler = None
        self.pending: dict[str, Pending] = {}
        self.jobs: set[asyncio.Task] = set()
        self.error = False

    def reset(self):
        current = asyncio.current_task()
        for job in tuple(self.jobs):
            if job is not current:
                job.cancel()
        for item in self.pending.values():
            if not item.closed.done():
                item.closed.set_result(None)
        self.pending.clear()
        self.error = False

    def opened(self, conn, params, sid, target):
        handler = self.handler
        if handler is None or target is None or params.get("type") not in ("alert", "confirm", "prompt", "beforeunload"):
            async def dismiss():
                with contextlib.suppress(HandsError):
                    await conn.call("Page.handleJavaScriptDialog", {"accept": False}, session_id=sid, timeout_s=5)
            return dismiss()
        from asuna.hands.cdp.browser import classify_sensitive_field
        message = str(params.get("message", ""))[:4000]
        sensitive = params["type"] == "prompt" and classify_sensitive_field(tag="input", label=message) is not None
        dialog = WebDialog(secrets.token_hex(16), target, str(params.get("url", ""))[:2000],
                           params["type"], message, sensitive)
        pending = Pending(dialog, sid, asyncio.get_running_loop().create_future())
        self.pending[sid] = pending
        conn.modal_wait(sid, True)

        async def handle():
            current = asyncio.current_task()
            self.jobs.add(current)
            try:
                await handler(dialog)
            except asyncio.CancelledError:
                raise
            except Exception:
                self.error = True
                # A failed decision must never turn into acceptance. Release
                # the renderer so the parent action can report uncertainty.
                with contextlib.suppress(HandsError):
                    if self.pending.get(sid) is pending:
                        await conn.call("Page.handleJavaScriptDialog", {"accept": False}, session_id=sid, timeout_s=5)
            finally:
                self.jobs.discard(current)
        return handle()

    def closed(self, conn, params, sid):
        pending = self.pending.pop(sid, None)
        conn.modal_wait(sid, False)
        if pending is not None and not pending.closed.done():
            # CDP also supplies userInput, including text entered manually.
            # Verification needs only the acceptance bit; retain no such text.
            pending.closed.set_result({"result": params.get("result")} if isinstance(params, dict) else None)

    def find(self, dialog_id):
        return next((p for p in self.pending.values() if p.dialog.dialog_id == dialog_id), None)

    async def wait_closed(self, dialog_id):
        pending = self.find(dialog_id)
        if pending is not None:
            await asyncio.shield(pending.closed)

    async def wait(self):
        # Event callbacks are scheduled by CDP in receive order.
        await asyncio.sleep(0)
        while self.jobs:
            await asyncio.gather(*tuple(self.jobs))
        if self.error:
            self.error = False
            raise HandsError("verification_failed", "no se resolvió el diálogo de la tarea", attempted=True)

    async def respond(self, conn, dialog_id, accept, text):
        pending = self.find(dialog_id)
        if pending is None:
            raise HandsError("target_changed", "el diálogo ya no está abierto")
        if type(accept) is not bool or not isinstance(text, str) or len(text) > 2000:
            raise HandsError("invalid_args", "respuesta de diálogo inválida")
        if accept and pending.dialog.manual_only:
            raise HandsError("policy_denied", "la respuesta sensible se introduce directamente en el navegador")
        params = {"accept": accept}
        if accept and pending.dialog.kind == "prompt":
            params["promptText"] = text
        await conn.call("Page.handleJavaScriptDialog", params, session_id=pending.session, timeout_s=5)
        try:
            async with asyncio.timeout(5):
                closed = await asyncio.shield(pending.closed)
        except TimeoutError:
            raise HandsError("verification_failed", "el navegador no confirmó el cierre", attempted=True) from None
        return isinstance(closed, dict) and closed.get("result") is accept
