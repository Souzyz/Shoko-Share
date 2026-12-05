"""Referencias del chat: pestaña exacta y bytes del archivo, con consumidores reales."""
from dataclasses import replace
from datetime import timedelta
import asyncio
import hashlib

import pytest

from asuna.hands.files import WorkspaceFiles
from asuna.hands.models import TaskState
from asuna.hands.resource_context import parse_resource_followup
from test_hands_browser_chat import ConnectedTabs
from test_hands_conversation import compose, wait_done
from test_conversation import NOW, db, persona_dir  # noqa: F401


class ContextBrowser(ConnectedTabs):
    def __init__(self):
        super().__init__()
        self.reads = []
        self.race = False
    async def read_text(self, **kwargs):
        page = self.page
        self.reads.append(page.tab_id)
        if self.race:
            self.page = replace(page, nav_id="replacement", url="https://different.test/")
            self.pages[page.tab_id] = self.page
        return "Visible text of " + page.title, False


async def do(conversation, service, text, *, session="s1"):
    reply = await conversation.handle(session, text, now=NOW)
    assert reply.hands_task_id, reply.text
    await conversation.handle(session, "sí", now=NOW)
    return await wait_done(service, reply.hands_task_id)


def browser_setup(db, persona_dir):
    conversation, provider, service, _ = compose(db, persona_dir)
    browser = ContextBrowser()
    service.ports.browser = browser
    service._settings = service.settings.model_copy(update={"browser_mode": "personal"})
    return conversation, provider, service, browser


async def test_tab_reference_survives_another_selected_tab_and_reads_only_the_original(db, persona_dir):
    conversation, provider, service, browser = browser_setup(db, persona_dir)
    assert (await do(conversation, service, "Lee mi pestaña")).state is TaskState.COMPLETED
    browser.page = browser.pages["user-2"]
    proposal = await conversation.handle("s1", "Lee esa pestaña", now=NOW)
    assert proposal.hands_task_id and "One" in proposal.text and browser.reads == ["user-1"]
    await conversation.handle("s1", "sí", now=NOW)
    result = await wait_done(service, proposal.hands_task_id)
    assert result.state is TaskState.COMPLETED and "Visible text of One" in result.report
    assert browser.reads == ["user-1", "user-1"] and ("switch", "user-1") in browser.calls
    assert "Pestaña" in result.observed_target and "One" in result.observed_target
    assert provider.call_count == 0


@pytest.mark.parametrize("change", ["closed", "url", "loader", "during_read", "during_switch"])
async def test_tab_changes_never_substitute_another_page(db, persona_dir, monkeypatch, change):
    conversation, provider, service, browser = browser_setup(db, persona_dir)
    await do(conversation, service, "Lee mi pestaña")
    original = browser.pages["user-1"]
    if change == "closed":
        del browser.pages["user-1"]
        browser.page = browser.pages["user-2"]
    elif change in ("url", "loader"):
        browser.pages["user-1"] = replace(original, **({"url": "https://new.test/"} if change == "url" else {"nav_id": "n-new"}))
        browser.page = browser.pages["user-1"]
    elif change == "during_read":
        browser.race = True
    else:
        async def switched(tab_id):
            browser.page = replace(original, nav_id="n-new")
            browser.pages[tab_id] = browser.page
            return browser.page
        monkeypatch.setattr(browser, "switch_tab", switched)
    result = await do(conversation, service, "Lee esa pestaña")
    assert result.state is not TaskState.COMPLETED and "Visible text" not in result.report
    assert len(browser.reads) == (2 if change == "during_read" else 1)
    assert provider.call_count == 0


@pytest.mark.parametrize("kind,text", [("tab", "Lee esa pestaña"), ("file", "Lee ese archivo")])
@pytest.mark.parametrize("cause", ["missing", "session", "expired"])
async def test_references_are_short_lived_and_local_to_a_conversation(db, persona_dir, tmp_path, kind, text, cause):
    conversation, provider, service, _ = browser_setup(db, persona_dir)
    service.ports.files = WorkspaceFiles()
    file = tmp_path / "nota.txt"
    file.write_text("Texto ficticio", encoding="utf-8")
    try:
        if cause != "missing":
            await do(conversation, service, "Lee mi pestaña" if kind == "tab" else f'Lee "{file}"')
        if cause == "expired":
            later = service.now() + timedelta(minutes=16)
            service._clock = lambda: later
        result = await conversation.handle("s2" if cause == "session" else "s1", text, now=NOW)
        assert not result.hands_task_id and "referencia reciente" in result.text
        assert provider.call_count == 0
    finally:
        await service.aclose()


@pytest.mark.parametrize("changed", [False, True])
async def test_file_reference_reloads_the_same_bytes_or_stops(db, persona_dir, tmp_path, changed):
    conversation, provider, service, _ = compose(db, persona_dir)
    service.ports.files = WorkspaceFiles()
    file = tmp_path / "nota con espacios.txt"
    file.write_text("Contenido original", encoding="utf-8")
    try:
        first = await do(conversation, service, f'Lee el archivo "{file}"')
        assert first.state is TaskState.COMPLETED and "Contenido original" in first.report
        assert "nota con espacios.txt" in first.observed_target
        proposal = await conversation.handle("s1", "Lee ese archivo", now=NOW)
        assert proposal.hands_task_id and file.name in proposal.text
        if changed:
            file.write_text("Contenido reemplazado", encoding="utf-8")
        await conversation.handle("s1", "sí", now=NOW)
        result = await wait_done(service, proposal.hands_task_id)
        assert (result.state is TaskState.COMPLETED) is (not changed)
        assert "Contenido reemplazado" not in result.report
        assert provider.call_count == 0
    finally:
        await service.aclose()


async def test_pdf_is_read_by_the_real_bounded_worker_through_chat(db, persona_dir, tmp_path):
    from test_pdf_documents import write_pdf
    conversation, provider, service, _ = compose(db, persona_dir)
    service.ports.files = WorkspaceFiles()
    file = write_pdf(tmp_path / "lectura.pdf", ("First synthetic page", "Second synthetic page"))
    try:
        result = await do(conversation, service, f'Lee el documento "{file}"')
        assert result.state is TaskState.COMPLETED, result.report
        assert "First synthetic page" in result.report and "Second synthetic page" in result.report
        again = await do(conversation, service, "Lee ese documento")
        assert again.state is TaskState.COMPLETED and "Página 2" in again.report
        page = await do(conversation, service, "Lee la página 2 de ese documento")
        assert page.state is TaskState.COMPLETED and "Second synthetic page" in page.report
        assert "First synthetic page" not in page.report
        assert provider.call_count == 0
    finally:
        await service.aclose()


async def test_image_reference_uses_protected_file_bytes_and_a_fresh_local_description(db, persona_dir, tmp_path):
    from PIL import Image
    conversation, provider, service, _ = compose(db, persona_dir)
    service.ports.files = WorkspaceFiles()
    file = tmp_path / "imagen.png"
    Image.new("RGB", (140, 80), (180, 40, 70)).save(file)
    images = []
    async def vision(capture):
        assert capture.hwnd is None and (capture.width, capture.height) == (140, 80)
        images.append(capture.png)
        return "Rectángulo rosa ficticio."
    service.ports.describe_vision = vision
    try:
        result = await do(conversation, service, f'Mira la imagen "{file}"')
        assert result.state is TaskState.COMPLETED, result.report
        again = await do(conversation, service, "Describe esa imagen")
        assert again.state is TaskState.COMPLETED and len(images) == 2
        assert "puede equivocarse" in again.report and provider.call_count == 0
        reference = service.context.resources.unique("file", "s1", service.now())
        assert reference.sha256 == hashlib.sha256(file.read_bytes()).hexdigest()
        assert images[0] == images[1]
    finally:
        await service.aclose()


@pytest.mark.parametrize("text", ["no leas ese archivo", "mi amigo dijo: lee esa pestaña", "recuérdame mirar esa imagen",
                                  "lee esa pestaña mañana", 'lee "esa pestaña"', "cómo leo ese archivo"])
def test_quotes_negations_and_future_requests_are_not_references(text):
    assert parse_resource_followup(text) is None


async def test_that_image_can_reference_a_previous_window_capture_without_reusing_its_pixels(db, persona_dir, monkeypatch):
    from test_hands_context import open_sample
    conversation, provider, service, desktop = compose(db, persona_dir)
    window = await open_sample(conversation, service, desktop)
    captures = []
    acquired = []
    original_capture = desktop.capture
    async def fresh_capture(**kwargs):
        capture = await original_capture(**kwargs)
        acquired.append(kwargs["hwnd"])
        return replace(capture, capture_id=f"capture-{len(acquired)}", png=capture.png + bytes([len(acquired)]))
    monkeypatch.setattr(desktop, "capture", fresh_capture)
    async def describe(capture):
        captures.append((capture.hwnd, capture.png))
        return "Ventana ficticia observada."
    service.ports.describe_vision = describe
    assert (await do(conversation, service, "Mira esa ventana")).state is TaskState.COMPLETED
    desktop.add_foreign("notepad.exe", "Otra ventana")
    result = await do(conversation, service, "Describe esa imagen")
    assert result.state is TaskState.COMPLETED, result.report
    assert acquired == [window.hwnd, window.hwnd]
    assert len(captures) == 2 and all(hwnd == window.hwnd for hwnd, _ in captures)
    assert captures[0][1] != captures[1][1] and provider.call_count == 0


async def test_attached_pdf_keeps_its_chat_document_route(db, persona_dir, tmp_path):
    from test_pdf_documents import compose as compose_pdf, write_pdf
    from asuna.hands.capability import HandsCapability
    conversation, provider, documents, _ = compose_pdf(db, persona_dir)
    _, _, hands, _ = compose(db, persona_dir)
    conversation._hands = HandsCapability(hands)
    await conversation.handle("s1", "Hola", now=NOW)
    path = write_pdf(tmp_path / "adjunto.pdf", ("Selected PDF source.",))
    await documents.attach("s1", str(path))
    reply = await conversation.handle("s1", "Lee ese documento", now=NOW)
    assert reply.hands_task_id is None and reply.llm_called
    assert "Selected PDF source." in " ".join(message.content for message in provider.captured_requests[-1].messages)
    assert await hands.pending("s1") is None


@pytest.mark.parametrize("changed", [False, True])
async def test_attach_that_file_uses_the_read_identity_and_still_requests_send_approval(db, persona_dir, tmp_path, changed):
    conversation, provider, service, browser = browser_setup(db, persona_dir)
    service.ports.files = WorkspaceFiles()
    file = tmp_path / "elegido.txt"
    file.write_bytes(b"Previously read content")
    try:
        await do(conversation, service, f'Lee "{file}"')
        if changed:
            file.write_bytes(b"Replacement content")
        proposal = await conversation.handle("s1", "Adjunta ese archivo", now=NOW)
        assert proposal.hands_task_id and file.name in proposal.text
        await conversation.handle("s1", "sí", now=NOW)
        if changed:
            result = await wait_done(service, proposal.hands_task_id)
            assert result.state is TaskState.FAILED and "cambió" in result.report
            assert not any(isinstance(c, tuple) and c[0] == "upload" for c in browser.calls)
        else:
            for _ in range(300):
                pending = await service.snapshot(proposal.hands_task_id)
                if pending.state is TaskState.NEEDS_INTERVENTION:
                    break
                await asyncio.sleep(.01)
            assert pending.state is TaskState.NEEDS_INTERVENTION and pending.escalation
            assert "https://one.test" in pending.escalation.question
            assert not any(isinstance(c, tuple) and c[0] == "upload" for c in browser.calls)
            await service.decide(pending.task_id, True, pending.escalation.escalation_id)
            result = await wait_done(service, pending.task_id)
            assert result.state is TaskState.COMPLETED, result.report
            assert [c for c in browser.calls if isinstance(c, tuple) and c[0] == "upload"] == [
                ("upload", "w1.1", b"Previously read content", file.name)]
        assert provider.call_count == 0
    finally:
        await service.aclose()


async def test_download_reference_uses_actual_filename_not_the_display_label(db, persona_dir, tmp_path, monkeypatch):
    from asuna.hands.ports import DownloadResult
    conversation, provider, service, browser = browser_setup(db, persona_dir)
    service.ports.files = WorkspaceFiles()
    conversation._hands._downloads = str(tmp_path)
    chosen = tmp_path / "descarga «uno».txt"
    async def download(*, dest_dir, ref=None, url=None, **kwargs):
        assert dest_dir == str(tmp_path)
        chosen.write_bytes(b"Download content independently read")
        return DownloadResult(str(chosen), chosen.stat().st_size, hashlib.sha256(chosen.read_bytes()).hexdigest(),
                              chosen.name, chosen.name, source_url=url)
    monkeypatch.setattr(browser, "download", download)
    try:
        result = await do(conversation, service, "Descarga https://example.com/file.txt")
        assert result.state is TaskState.COMPLETED, result.report
        result = await do(conversation, service, "Lee ese archivo")
        assert result.state is TaskState.COMPLETED and "Download content independently read" in result.report
        assert provider.call_count == 0
    finally:
        await service.aclose()


async def test_tab_enumeration_does_not_invent_a_chosen_reference(db, persona_dir):
    conversation, provider, service, browser = browser_setup(db, persona_dir)
    try:
        await do(conversation, service, "Muestra mis pestañas")
        result = await conversation.handle("s1", "Lee esa pestaña", now=NOW)
        assert not result.hands_task_id and "referencia reciente" in result.text
        assert browser.reads == [] and provider.call_count == 0
    finally:
        await service.aclose()


async def test_a_task_using_two_tabs_requires_an_explicit_choice_for_that_tab(db, persona_dir):
    conversation, provider, service, browser = browser_setup(db, persona_dir)
    try:
        result = await do(conversation, service, "Cambia a la pestaña 1 y cambia a la pestaña 2")
        assert result.state is TaskState.COMPLETED, result.report
        assert "2 pestañas" in result.observed_target
        result = await conversation.handle("s1", "Lee esa pestaña", now=NOW)
        assert not result.hands_task_id and "referencia reciente y única" in result.text
        assert browser.reads == [] and provider.call_count == 0
    finally:
        await service.aclose()


async def test_a_task_reading_two_files_does_not_choose_the_last_one_arbitrarily(db, persona_dir, tmp_path):
    from asuna.hands.models import TaskIntent, TaskSpec, TaskScope, Workspace
    conversation, provider, service, _ = compose(db, persona_dir)
    service.ports.files = WorkspaceFiles()
    paths = ("primero.txt", "segundo.txt")
    for name in paths:
        (tmp_path / name).write_text(name, encoding="utf-8")
    try:
        spec = TaskSpec(goal="Leer los dos archivos elegidos", intents=(TaskIntent.READ_FILE,) * 2,
                        params=tuple({"path": name} for name in paths))
        scope = TaskScope(routes=("files",), workspaces=(Workspace(root=str(tmp_path), kind="folder"),))
        proposed = await service.propose("s1", spec, scope, "Dos archivos elegidos")
        await service.accept(proposed.task_id)
        result = await wait_done(service, proposed.task_id)
        assert result.state is TaskState.COMPLETED and "2 archivos" in result.observed_target
        result = await conversation.handle("s1", "Lee ese archivo", now=NOW)
        assert not result.hands_task_id and "referencia reciente y única" in result.text
        assert provider.call_count == 0
    finally:
        await service.aclose()


@pytest.mark.parametrize("kind", ["bad_image", "encrypted_pdf", "secret"])
async def test_failed_reads_never_establish_a_file_reference_or_call_vision(db, persona_dir, tmp_path, kind):
    conversation, provider, service, _ = compose(db, persona_dir)
    service.ports.files = WorkspaceFiles()
    if kind == "encrypted_pdf":
        from test_pdf_documents import write_pdf
        file = write_pdf(tmp_path / "privado.pdf", ("Private fixture",), password="fixture")
    else:
        file = tmp_path / ("imagen.png" if kind == "bad_image" else ".env")
        file.write_bytes(b"Not an image or safe text to read")
    async def no_vision(_):
        pytest.fail("a failed or protected input reached vision")
    service.ports.describe_vision = no_vision
    try:
        result = await do(conversation, service, f'Lee "{file}"')
        assert result.state is TaskState.FAILED and "Not an image" not in result.report
        assert service.context.resources.unique("file", "s1", service.now()) is None
        assert provider.call_count == 0
    finally:
        await service.aclose()
