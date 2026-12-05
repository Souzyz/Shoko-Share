"""Contrato de conexión personal, IPC y recorrido real del chat con puerto simulado.

La extensión/Opera reales se comprueban aparte en qa/personal_browser_live.py.
"""
from __future__ import annotations
import asyncio
import base64
import hashlib
import io
import json
import os
from pathlib import Path
import sys

import pytest

from asuna.hands.intent import parse, routes_for
from asuna.hands.models import HandsError, TaskIntent, TaskState
from asuna.hands.personal_browser.adapter import NativeWire, PersonalBrowser
from asuna.hands.personal_browser.protocol import packet, read_message, size_of, MAX_MESSAGE
from hands_fakes import FakeBrowser
from test_hands_conversation import compose, wait_done, db, persona_dir, NOW  # noqa: F401


@pytest.mark.parametrize("text", ["Lee mi pestaña", "Mira esta página", "Read my tab", "Lee mi pestaña conectada"])
def test_read_tab_is_a_browser_task(text):
    request = parse(text)
    assert request.spec.intents == (TaskIntent.OBSERVE_BROWSER,)
    assert routes_for(request.spec) == ("browser",)


class ConnectedBrowser(FakeBrowser):
    personal = True
    connected = True
    released = False

    async def connection_status(self):
        return "connected" if self.connected else "disconnected"

    async def read_text(self, **kwargs):
        self.calls.append("read")
        return "Biblioteca de ejemplo: tres libros disponibles", False

    async def end_task(self):
        self.released = True


@pytest.mark.parametrize("text", ["Abre Opera GX", "Abre mi navegador", "Lee mi pestaña", "Open my browser"])
async def test_disconnected_chat_gives_setup_and_does_not_launch_another_browser(db, persona_dir, text):
    conversation, provider, service, _ = compose(db, persona_dir)
    service._settings = service.settings.model_copy(update={"browser_mode": "personal"})
    browser = ConnectedBrowser(); browser.connected = False
    service._ports.browser = browser
    try:
        reply = await conversation.handle("s1", text, now=NOW)
        assert not reply.llm_called and reply.hands_task_id is None
        assert "Conectar esta pestaña" in reply.text
        assert browser.calls == []
    finally:
        await service.aclose()


async def test_reading_through_chat_reaches_browser_and_releases_task(db, persona_dir):
    conversation, _, service, _ = compose(db, persona_dir)
    service._settings = service.settings.model_copy(update={"browser_mode": "personal"})
    browser = ConnectedBrowser(); service._ports.browser = browser
    try:
        proposed = await conversation.handle("s1", "Lee mi pestaña", now=NOW)
        assert proposed.hands_task_id
        assert browser.calls == []  # no reading before confirmation
        yes = await conversation.handle("s1", "sí", now=NOW)
        assert yes.hands_task_id == proposed.hands_task_id
        final = await wait_done(service, proposed.hands_task_id)
        assert final.state is TaskState.COMPLETED
        assert "tres libros disponibles" in final.report
        assert browser.calls == ["read"] and browser.released
    finally:
        await service.aclose()


async def test_personal_proposal_does_not_promise_a_separate_profile(db, persona_dir):
    conversation, _, service, _ = compose(db, persona_dir)
    service._settings = service.settings.model_copy(update={"browser_mode": "personal"})
    service._ports.browser = ConnectedBrowser()
    try:
        proposed = await conversation.handle("s1", "Abre mi navegador", now=NOW)
        assert proposed.hands_task_id
        assert "pestaña que conectaste" in proposed.text
        snap = await service.snapshot(proposed.hands_task_id)
        assert "sin tus sesiones" not in str(snap.plan)
    finally:
        await service.aclose()


def test_framing_counts_utf8_bytes_and_rejects_unbounded_messages():
    assert read_message(io.BytesIO(packet({"text": "pestaña 🎶"}))) == {"text": "pestaña 🎶"}
    with pytest.raises(ValueError): size_of((MAX_MESSAGE + 1).to_bytes(4, "little"))
    with pytest.raises(ValueError): read_message(io.BytesIO(b"\x02\0\0\0[]"))
    with pytest.raises(EOFError): read_message(io.BytesIO(b"\x04\0\0\0{}"))


async def test_unavailable_connection_never_launches_a_browser(tmp_path, monkeypatch):
    def forbidden(*args, **kwargs): raise AssertionError("must not launch a personal browser")
    monkeypatch.setattr("subprocess.Popen", forbidden)
    browser = PersonalBrowser(connection_path=tmp_path / "missing")
    with pytest.raises(HandsError) as exc: await browser.ensure()
    assert exc.value.detail["reason"] == "personal_browser_disconnected"
    await browser.close()


async def test_revoked_task_cannot_switch_to_a_new_selection(tmp_path, monkeypatch):
    browser = PersonalBrowser(connection_path=tmp_path / "missing")
    browser._task_selected = True
    with pytest.raises(HandsError) as exc: await browser.ensure()
    assert exc.value.detail["reason"] == "personal_browser_revoked"
    await browser.end_task()
    with pytest.raises(HandsError) as exc: await browser.ensure()
    assert exc.value.detail["reason"] == "personal_browser_disconnected"


async def test_native_host_authentication_probe_and_connection_identity(tmp_path):
    repo = Path(__file__).resolve().parents[1]
    manifest = json.loads((repo / "integrations/shoko_browser/manifest.json").read_text("utf-8"))
    digest = hashlib.sha256(base64.b64decode(manifest["key"])).hexdigest()[:32]
    eid = "".join(chr(97 + int(c, 16)) for c in digest)
    proc = await asyncio.create_subprocess_exec(sys.executable, "-B", "-m", "asuna.hands.personal_browser.native_host",
                    f"chrome-extension://{eid}/", env={**os.environ, "LOCALAPPDATA": str(tmp_path)},
                    stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    async def received():
        async with asyncio.timeout(4):
            size = size_of(await proc.stdout.readexactly(4))
            return json.loads(await proc.stdout.readexactly(size))
    wire = None
    state = tmp_path / "Shoko/browser/connection.json"
    try:
        assert (await received())["method"] == "Manos.ready"
        wire = await NativeWire.connect(state)
        await wire.send_text(json.dumps({"id": 1, "method": "Manos.info"}))
        request = await received()
        assert request["id"] == 1 and len(request["bridge"]) == 32
        probe = await NativeWire.connect(state, probe=True)
        await probe.close()
        with pytest.raises(HandsError): await NativeWire.connect(state)
        proc.stdin.write(packet({"id": 1, "result": {"title": "fixture"}, "bridge": request["bridge"]}))
        await proc.stdin.drain()
        assert json.loads(await wire.recv())["result"] == {"title": "fixture"}
        await wire.close()
        release = await received()
        assert release["method"] == "Manos.release" and release["bridge"] == request["bridge"]
        wire = await NativeWire.connect(state)
        await wire.send_text(json.dumps({"id": 1, "method": "Manos.info"}))
        new_request = await received()
        assert new_request["bridge"] != request["bridge"]
        # A delayed result of the former session must never satisfy the new id=1.
        proc.stdin.write(packet({"id": 1, "result": {"old": True}, "bridge": request["bridge"]}))
        proc.stdin.write(packet({"id": 1, "result": {"fresh": True}, "bridge": new_request["bridge"]}))
        await proc.stdin.drain()
        assert json.loads(await wire.recv())["result"] == {"fresh": True}
    finally:
        if wire: await wire.close()
        proc.stdin.close()
        await asyncio.wait_for(proc.wait(), 5)
    assert proc.returncode == 0
    assert not state.exists()
