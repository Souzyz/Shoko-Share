"""Chat -> scope -> runner -> browser/file adapters: everyday browser actions."""
import asyncio
import hashlib
from pathlib import Path

import pytest

from asuna.hands.files import WorkspaceFiles
from asuna.hands.intent import parse, routes_for
from asuna.hands.models import TaskIntent, TaskState
from asuna.hands.ports import PageInfo, WebActionResult, WebElement, WebSnapshot, DownloadResult
from test_hands_browser_tabs import TabBrowser
from test_hands_conversation import compose, wait_done, db, persona_dir, NOW  # noqa: F401


class ConnectedTabs(TabBrowser):
    async def connection_status(self):
        return "connected"

    async def snapshot(self, **kwargs):
        return WebSnapshot(self.page, (WebElement("w1.1", "button", "Adjunto", tag="input", input_type="file"),))

    async def upload(self, ref, path, *, expected_sha256):
        contents = Path(path).read_bytes()
        assert hashlib.sha256(contents).hexdigest() == expected_sha256
        self.calls.append(("upload", ref, contents, Path(path).name))
        return WebActionResult(self.page, value=Path(path).name)


@pytest.mark.parametrize("mode", ["read", "not_connected", "ambiguous", "empty"])
async def test_popup_chat_requires_connection_unique_control_and_observed_content(db, persona_dir, mode):
    class PopupTabs(ConnectedTabs):
        popup_control = mode != "not_connected"
        async def snapshot(self, **kwargs):
            elements = [WebElement("w1.1", "button", "Reporte")]
            if mode == "ambiguous": elements.append(WebElement("w1.2", "button", "Reporte"))
            return WebSnapshot(self.page, tuple(elements))
        async def click(self, ref, **kwargs):
            self.calls.append(("click", ref))
            self.pages["popup"] = PageInfo("popup", "https://one.test/report", "Reporte", "n-popup")
            return WebActionResult(self.page)
        async def read_text(self, **kwargs):
            assert self.page.tab_id == "popup"
            return ("" if mode == "empty" else "Contenido del informe 849"), False
    conversation, provider, service, _ = compose(db, persona_dir)
    browser = PopupTabs(); service._ports.browser = browser
    service._settings = service.settings.model_copy(update={"browser_mode": "personal"})
    try:
        proposal = await conversation.handle("s1", 'Abre y lee la ventana del botón «Reporte»', now=NOW)
        assert proposal.hands_task_id and not browser.calls
        await conversation.handle("s1", "sí", now=NOW)
        result = await wait_done(service, proposal.hands_task_id)
        assert (result.state is TaskState.COMPLETED) == (mode == "read"), result.report
        assert provider.call_count == 0
        if mode in ("not_connected", "ambiguous"):
            assert not any(isinstance(c, tuple) and c[0] == "click" for c in browser.calls)
        if mode == "read": assert "Contenido del informe 849" in result.report
    finally: await service.aclose()


@pytest.mark.parametrize("text,operation", [
    ("Muestra mis pestañas", "list"), ("Show shared tabs", "list"),
    ("Abre una nueva pestaña en https://example.com/CaseSensitive", "new"),
    ("Open a new tab", "new"), ("Cambia a la pestaña 2", "switch"),
    ("Vuelve atrás en mi navegador", "back"), ("Go forward in my browser", "forward"),
])
def test_tab_commands_are_typed_browser_tasks(text, operation):
    request = parse(text)
    assert request.spec.intents == (TaskIntent.BROWSER_TABS,)
    assert request.spec.params[0]["operation"] == operation
    assert routes_for(request.spec) == ("browser",)
    if "CaseSensitive" in text:
        assert request.spec.params[0]["url"].endswith("/CaseSensitive")


@pytest.mark.parametrize("text", ["Muestra mis pestañas", "Cambia a la pestaña 2", "Abre una nueva pestaña en https://example.com/"])
async def test_tab_command_completes_through_conversation_without_model(db, persona_dir, text):
    conversation, provider, service, _ = compose(db, persona_dir)
    browser = ConnectedTabs(); service._ports.browser = browser
    service._settings = service.settings.model_copy(update={"browser_mode": "personal"})
    try:
        proposed = await conversation.handle("s1", text, now=NOW)
        assert proposed.hands_task_id and not browser.calls
        await conversation.handle("s1", "sí", now=NOW)
        result = await wait_done(service, proposed.hands_task_id)
        assert result.state is TaskState.COMPLETED, result.report
        assert provider.call_count == 0
        if "Muestra" in text:
            assert "One" in result.report and "Two" in result.report
    finally:
        await service.aclose()


@pytest.mark.parametrize("decision", ["allow", "deny", "changed"])
async def test_chat_attachment_uses_chosen_file_and_exact_content_approval(db, persona_dir, tmp_path, decision):
    conversation, provider, service, _ = compose(db, persona_dir)
    browser = ConnectedTabs(); service._ports.browser = browser
    service._ports.files = WorkspaceFiles()
    service._settings = service.settings.model_copy(update={"browser_mode": "personal"})
    chosen = tmp_path / "reviewed file.txt"; chosen.write_bytes(b"reviewed bytes")
    try:
        proposed = await conversation.handle("s1", f'Adjunta «{chosen}» en esta página', now=NOW)
        assert proposed.hands_task_id, proposed.text
        assert not browser.calls
        await conversation.handle("s1", "sí", now=NOW)
        pending = None
        for _ in range(200):
            pending = await service.snapshot(proposed.hands_task_id)
            if pending.state is TaskState.NEEDS_INTERVENTION:
                break
            await asyncio.sleep(.01)
        assert pending.state is TaskState.NEEDS_INTERVENTION, pending.report
        assert not any(isinstance(c, tuple) and c[0] == "upload" for c in browser.calls)
        assert "https://one.test" in pending.escalation.question
        if decision == "changed":
            chosen.write_bytes(b"unapproved replacement")
        await service.decide(pending.task_id, decision != "deny", pending.escalation.escalation_id)
        result = await wait_done(service, pending.task_id)
        uploads = [c for c in browser.calls if isinstance(c, tuple) and c[0] == "upload"]
        if decision == "allow":
            assert result.state is TaskState.COMPLETED, result.report
            assert uploads == [("upload", "w1.1", b"reviewed bytes", chosen.name)]
        else:
            assert result.state is not TaskState.COMPLETED and uploads == []
        assert provider.call_count == 0
    finally:
        await service.aclose()


async def test_download_from_chat_connects_first_and_records_verified_result(db, persona_dir):
    conversation, provider, service, _ = compose(db, persona_dir)
    browser = ConnectedTabs(); service._ports.browser = browser
    service._settings = service.settings.model_copy(update={"browser_mode": "personal"})
    browser.next_download = DownloadResult("C:/fixture/report.pdf", 20, "a"*64, "report.pdf", "report.pdf",
                                           source_url="https://example.com/report.pdf")
    try:
        proposed = await conversation.handle("s1", "Descarga https://example.com/report.pdf", now=NOW)
        assert proposed.hands_task_id, proposed.text
        await conversation.handle("s1", "sí", now=NOW)
        result = await wait_done(service, proposed.hands_task_id)
        assert result.state is TaskState.COMPLETED, result.report
        assert browser.calls == ["download"] and provider.call_count == 0
    finally:
        await service.aclose()
