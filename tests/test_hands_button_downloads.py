"""Button download transport, input/response concurrency and public grammar."""
import asyncio
import base64
from pathlib import Path
from types import SimpleNamespace

import pytest

from asuna.hands.intent import parse, routes_for
from asuna.hands.models import HandsError, TaskIntent
from asuna.hands.personal_browser.adapter import PersonalBrowser


@pytest.mark.parametrize("text", ['Descarga desde el botón «Exportar informe» de mi navegador',
    'Download using the button "Export report" in my browser', 'Descarga con el botón «Descargar y guardar»'])
def test_button_download_is_routed_without_model_and_preserves_button(text):
    request = parse(text)
    assert request.spec.intents == (TaskIntent.DOWNLOAD,)
    assert request.spec.params[0]["button"] in text
    assert routes_for(request.spec) == ("browser",)


class CaptureConnection:
    closed = False
    def __init__(self, data, failure=None):
        self.data, self.failure = data, failure
        self.calls, self.offset = [], 0
        self.clicked, self.released, self.reading = asyncio.Event(), asyncio.Event(), asyncio.Event()
    async def call(self, method, params=None, **kwargs):
        self.calls.append((method, params))
        if method == "Manos.captureBegin": return {"captureId": "owned"}
        assert params == {"captureId": "owned"}
        if method == "Manos.captureStatus":
            return {"ready": self.clicked.is_set(), "error": self.failure if self.failure in ("not_download", "multiple_downloads") else "",
                "url": "https://example.test/export", "disposition": "attachment; filename*=UTF-8''report%20fixture.bin",
                "expectedSize": len(self.data) + (1 if self.failure == "truncated" else 0)}
        if method == "Manos.captureRead":
            self.reading.set()
            if self.failure == "wait": await asyncio.Future()
            if self.failure == "broken": return {"data": "invalid base64?!", "eof": True, "base64Encoded": True}
            part = self.data[self.offset:self.offset + 7]; self.offset += len(part)
            return {"data": base64.b64encode(part).decode(), "eof": self.offset == len(self.data), "base64Encoded": True}
        if method == "Manos.captureDiscard": self.released.set(); return {}
        raise AssertionError(method)


def fixture_browser(data=b"binary fixture\x00\xff\x80", failure=None):
    conn = CaptureConnection(data, failure)
    browser = PersonalBrowser(); browser._conn = conn
    async def href(ref): return None
    async def resolve(ref): return SimpleNamespace(session_id="selected", frame_id="frame", group="owned", ref=SimpleNamespace(backend_id=101))
    async def click(ref, **kwargs):
        conn.clicked.set()
        # Mirrors Chromium input waiting until a held response is resolved.
        await conn.released.wait()
    browser._link_href, browser._revalidate, browser._click_locked = href, resolve, click
    browser._release = lambda *args: None
    return browser, conn


async def test_input_waiting_on_response_does_not_deadlock_and_collision_is_preserved(tmp_path):
    browser, conn = fixture_browser()
    prior = tmp_path / "report fixture.bin"; prior.write_bytes(b"keep previous")
    result = await browser.download(dest_dir=str(tmp_path), ref="button", timeout_s=2)
    assert Path(result.path).read_bytes() == conn.data
    assert result.renamed_for_collision and prior.read_bytes() == b"keep previous"
    assert conn.released.is_set()
    assert result.source_url == "https://example.test/export"
    assert len(list(tmp_path.iterdir())) == 2


@pytest.mark.parametrize("failure", ["not_download", "multiple_downloads", "broken", "truncated"])
async def test_failed_capture_cleans_its_partial_without_publishing_a_file(tmp_path, failure):
    browser, conn = fixture_browser(failure=failure)
    with pytest.raises(HandsError):
        await browser.download(dest_dir=str(tmp_path), ref="button", timeout_s=2)
    assert conn.released.is_set() and not list(tmp_path.iterdir())


async def test_stop_during_stream_releases_browser_and_partial_file(tmp_path):
    browser, conn = fixture_browser(failure="wait")
    task = asyncio.create_task(browser.download(dest_dir=str(tmp_path), ref="button", timeout_s=2))
    await asyncio.wait_for(conn.reading.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError): await task
    assert conn.released.is_set() and not list(tmp_path.iterdir())


async def test_click_failure_during_failed_stream_cleanup_is_consumed(tmp_path):
    import gc
    browser, conn = fixture_browser(failure="broken")
    original = conn.call
    failed = asyncio.Event()
    async def click(ref, **kwargs):
        conn.clicked.set()
        await conn.released.wait()
        failed.set()
        raise HandsError("timeout", "Input no longer available")
    async def call(method, params=None, **kwargs):
        result = await original(method, params, **kwargs)
        if method == "Manos.captureDiscard":
            await failed.wait()  # Input is already failed before cleanup returns.
        return result
    browser._click_locked, conn.call = click, call
    loop = asyncio.get_running_loop()
    prior, errors = loop.get_exception_handler(), []
    loop.set_exception_handler(lambda _, context: errors.append(context))
    try:
        with pytest.raises(HandsError, match="Bytes de descarga inválidos"):
            await browser.download(dest_dir=str(tmp_path), ref="button", timeout_s=2)
        gc.collect()
        await asyncio.sleep(0)
        assert not errors
        assert not list(tmp_path.iterdir())
    finally:
        loop.set_exception_handler(prior)


async def test_oversized_capture_never_moves_partial_into_destination(tmp_path, monkeypatch):
    from asuna.hands.personal_browser import capture
    monkeypatch.setattr(capture, "MAX_BYTES", 8)
    browser, conn = fixture_browser()
    with pytest.raises(HandsError) as error:
        await browser.download(dest_dir=str(tmp_path), ref="button", timeout_s=2)
    assert error.value.detail["reason"] == "download_too_large"
    assert conn.released.is_set() and not list(tmp_path.iterdir())


async def test_generated_file_digest_is_checked_before_publishing(tmp_path):
    browser, conn = fixture_browser()
    original = conn.call
    async def changed_digest(method, params=None, **kwargs):
        result = await original(method, params, **kwargs)
        if method == "Manos.captureStatus":
            result.update(generated=True, filename="generated.bin", sha256="0" * 64)
        return result
    conn.call = changed_digest
    with pytest.raises(HandsError, match="bytes recibidos"):
        await browser.download(dest_dir=str(tmp_path), ref="button", timeout_s=2)
    assert conn.released.is_set() and not list(tmp_path.iterdir())
