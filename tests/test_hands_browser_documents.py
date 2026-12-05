"""Selected browser PDF -> bounded bytes -> real local worker -> chat report."""
import base64
from dataclasses import replace
import hashlib

import pytest

from asuna.hands.cdp.documents import read_locked, selected_url, CHUNK_BYTES
from asuna.hands.intent import parse, routes_for
from asuna.hands.models import HandsError, TaskIntent, TaskState
from test_hands_browser_chat import ConnectedTabs
from test_hands_conversation import compose, wait_done, NOW, db, persona_dir  # noqa: F401
from test_pdf_documents import write_pdf


class DocumentReader:
    def __init__(self, data):
        self.data = data
        self.url = "https://docs.test/reading.pdf"
        self.main = ("frame", "loader", "https://docs.test/view")
        self.fail = None
        self.calls = []
        self.offsets = []
    async def _page(self, _): return "tab", "session"
    async def _main_frame(self, _): return self.main
    async def _world(self, *args): return 21
    async def _eval(self, *args): return {"value": {"urls": [self.url]}}
    def _require_conn(self): return self
    async def call(self, method, params, **kwargs):
        self.calls.append((method, params))
        return {"result": {"objectId": "resource"}}
    async def _call_fn(self, sid, obj, fn, *args):
        if not args: return {"length": len(self.data), "error": self.fail or ""}
        offset, size = args
        self.offsets.append(offset)
        return base64.b64encode(self.data[offset:offset + size]).decode("ascii")


@pytest.mark.parametrize("text,page", [("Lee el PDF de mi navegador", None),
    ("Lee la página 2 del PDF en esta pestaña", 2), ("Read the document in my browser", None),
    ("Read page 3 of the PDF in this tab", 3)])
def test_document_request_has_browser_scope_and_preserves_requested_page(text, page):
    result = parse(text)
    assert result.spec.intents == (TaskIntent.OBSERVE_BROWSER,)
    assert result.spec.params[0] == {"document": True, "document_page": page}
    assert routes_for(result.spec) == ("browser",)


@pytest.mark.parametrize("urls", [[], ["https://one.test/a.pdf", "https://two.test/b.pdf"],
    ["file:///C:/secret.pdf"], ["https://user:password@example.test/private.pdf"],
    ["blob:https://another.test/identifier"], ["javascript:alert(1)"]])
def test_ambiguous_or_protected_resource_is_not_fetched(urls):
    with pytest.raises(HandsError):
        selected_url({"urls": urls}, "https://example.test/document")


async def test_actual_worker_reads_selected_page_without_keeping_pdf(tmp_path):
    data = write_pdf(tmp_path / "document.pdf", ("First page fixture", "Second page fixture")).read_bytes()
    browser = DocumentReader(data)
    result = await read_locked(browser, page_number=2)
    assert "Second page fixture" in result["text"] and "First page fixture" not in result["text"]
    assert result["pages"] == 2 and result["size"] == len(data)
    assert result["sha256"] == hashlib.sha256(data).hexdigest()
    assert result["source"] == "fresh_browser_copy"
    assert browser.calls[-1][0] == "Runtime.releaseObjectGroup"
    assert browser.offsets == list(range(0, len(data), CHUNK_BYTES))


@pytest.mark.parametrize("failure", ["too_large", "fetch", "wrong_bytes", "truncated", "navigation", "replaced", "extract_navigation", "extract_replaced"])
async def test_failed_resource_never_produces_observed_document(tmp_path, failure, monkeypatch):
    data = write_pdf(tmp_path / "document.pdf", ("Fixture page",)).read_bytes()
    browser = DocumentReader(data)
    if failure in ("too_large", "fetch"):
        browser.fail = failure
    elif failure == "wrong_bytes": browser.data = b"<!doctype html><h1>Login required</h1>"
    elif failure == "truncated":
        original = browser._call_fn
        async def short(*args):
            value = await original(*args)
            return "" if isinstance(value, str) else value
        browser._call_fn = short
    elif failure in ("navigation", "replaced"):
        original = browser._call_fn
        async def changed(*args):
            value = await original(*args)
            if isinstance(value, str):
                if failure == "navigation": browser.main = ("frame", "new-loader", browser.main[2])
                else: browser.url = "https://docs.test/changed.pdf"
            return value
        browser._call_fn = changed
    else:
        from asuna.hands.cdp import documents
        original = documents.describe_bytes
        async def moved(*args, **kwargs):
            result = await original(*args, **kwargs)
            if failure == "extract_navigation": browser.main = ("frame", "new-loader", browser.main[2])
            else: browser.url = "https://docs.test/replaced-during-extraction.pdf"
            return result
        monkeypatch.setattr(documents, "describe_bytes", moved)
    with pytest.raises(HandsError):
        await read_locked(browser)
    assert browser.calls[-1][0] == "Runtime.releaseObjectGroup"


@pytest.mark.parametrize("race", [False, True])
async def test_chat_document_reads_real_pdf_and_rechecks_selected_page(db, persona_dir, tmp_path, race):
    data = write_pdf(tmp_path / "reading.pdf", ("First browser page", "Second browser page")).read_bytes()
    reader = DocumentReader(data)
    class Browser(ConnectedTabs):
        async def read_document(self, *, page=None):
            result = await read_locked(reader, page_number=page)
            if race:
                self.page = replace(self.page, nav_id="moved")
                self.pages[self.page.tab_id] = self.page
            return result
    conversation, provider, service, _ = compose(db, persona_dir)
    service.ports.browser = Browser()
    try:
        proposal = await conversation.handle("s1", "Lee la página 2 del PDF de mi navegador", now=NOW)
        assert proposal.hands_task_id, proposal.text
        assert not reader.calls
        await conversation.handle("s1", "sí", now=NOW)
        result = await wait_done(service, proposal.hands_task_id)
        assert (result.state is TaskState.COMPLETED) == (not race), result.report
        assert ("Second browser page" in result.report) == (not race)
        assert "First browser page" not in result.report and provider.call_count == 0
    finally:
        await service.aclose()


@pytest.mark.parametrize("reason,explanation", [("document_missing", "No encontré un PDF"),
    ("document_ambiguous", "Hay varios PDF"), ("document_too_large", "16 MiB"),
    ("document_fetch", "abriéndolo directamente"), ("document_not_pdf", "otro contenido")])
async def test_document_failure_reaches_chat_with_actionable_explanation(db, persona_dir, reason, explanation):
    class Browser(ConnectedTabs):
        async def read_document(self, *, page=None):
            raise HandsError("unsupported", "internal", detail={"reason": reason})
    conversation, provider, service, _ = compose(db, persona_dir)
    service.ports.browser = Browser()
    try:
        proposal = await conversation.handle("s1", "Lee el PDF de mi navegador", now=NOW)
        assert proposal.hands_task_id
        await conversation.handle("s1", "sí", now=NOW)
        result = await wait_done(service, proposal.hands_task_id)
        assert result.state is TaskState.FAILED and explanation in result.report, result.report
        assert provider.call_count == 0
    finally:
        await service.aclose()
