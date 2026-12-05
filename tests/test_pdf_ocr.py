"""Local OCR with image-only synthetic PDFs; no service or model downloads.

Real OCR tests require the pdf-ocr extra and the explicit prepare_ocr command.
When unavailable they are reported as skipped, never counted as OCR evidence.
"""
import asyncio
import json
import os
from pathlib import Path
import sys

from pypdf import PdfReader, PdfWriter
import pytest

from asuna.config.pdf import PdfSettings, default_ocr_model_dir
from asuna.documents.extraction import extract_pdf
from asuna.documents.models import PdfError, select_excerpts, with_pdf_sources
from asuna.documents.ocr_models import MODELS, verified_models
from test_pdf_documents import write_pdf, compose, db, persona_dir


def write_scan(path, lines=None):
    Image = pytest.importorskip("PIL.Image")
    from PIL import ImageDraw, ImageFont
    image = Image.new("RGB", (1200, 700), "white")
    draw = ImageDraw.Draw(image)
    windows_font = Path("C:/Windows/Fonts/arial.ttf")
    font = ImageFont.truetype(str(windows_font), 42) if windows_font.exists() else ImageFont.load_default(size=42)
    for index, line in enumerate(lines or ("Biología celular", "La mitocondria produce energía.", "Repaso: membrana, núcleo y célula.")):
        draw.text((60, 70 + index * 100), line, font=font, fill="black")
    image.save(path, resolution=144)
    image.close()
    assert not PdfReader(path).pages[0].extract_text().strip()
    return path


@pytest.fixture
def ready_ocr():
    pytest.importorskip("rapidocr")
    pytest.importorskip("pypdfium2")
    try:
        return str(verified_models(PdfSettings().ocr_model_dir)[0].parent)
    except PdfError:
        pytest.skip("Pinned OCR models not prepared; run python -m asuna.documents.prepare_ocr explicitly")


async def test_real_spanish_scan_is_read_locally_and_encrypted_in_subject(db, persona_dir, tmp_path, ready_ocr):
    scan = write_scan(tmp_path / "scan.pdf")
    _, _, service, facade = compose(db, persona_dir)
    service.settings = PdfSettings(ocr_model_dir=ready_ocr)
    sid = (await facade.create_session()).session_id
    subject = await service.create_space("Biología")
    await service.bind_space(sid, subject.id)
    info = await service.add_document(sid, str(scan))
    assert info.ocr_pages == 1 and info.unreadable_pages == 0
    page = await service.get_page(sid, info.id, 1)
    assert page.method == "ocr"
    assert "biología celular" in page.text.casefold()
    assert "mitocondria produce energía" in page.text.casefold()
    assert "núcleo y célula" in page.text.casefold()
    row = await db.fetch_one("SELECT payload FROM study_documents WHERE id=?", (info.id,))
    assert "mitocondria".encode() not in row["payload"]


async def test_mixed_pdf_keeps_physical_pages_text_ocr_and_unreadable(tmp_path, ready_ocr):
    scan = write_scan(tmp_path / "scan.pdf")
    text = write_pdf(tmp_path / "text.pdf", ("Original text layer.",))
    writer = PdfWriter()
    writer.append(text)
    writer.append(scan)
    writer.add_blank_page(width=595, height=842)
    mixed = tmp_path / "mixed.pdf"
    writer.write(mixed)
    document = await extract_pdf(str(mixed), PdfSettings(ocr_model_dir=ready_ocr))
    assert document.methods == ("text", "ocr", "unreadable")
    assert document.pages[0] == "Original text layer."
    assert "Biología" in document.pages[1] and document.pages[2] == ""
    assert document.unreadable_pages == 1
    legacy_selection = select_excerpts(document, "page 2", 1500)
    assert legacy_selection.ocr_pages == (2,)
    assert json.loads(legacy_selection.reference())["ocr_pages"] == [2]
    assert "OCR" in with_pdf_sources("Explanation", legacy_selection)
    assert "ocr_pages" not in select_excerpts(document, "page 1", 1500).reference()


async def test_ocr_page_limit_leaves_remaining_page_explicitly_unreadable(tmp_path, ready_ocr):
    scan = write_scan(tmp_path / "scan.pdf")
    writer = PdfWriter()
    writer.append(scan)
    writer.append(scan)
    path = tmp_path / "two-scans.pdf"
    writer.write(path)
    document = await extract_pdf(str(path), PdfSettings(ocr_model_dir=ready_ocr, ocr_max_pages=1))
    assert document.methods == ("ocr", "unreadable") and document.pages[1] == ""


async def test_white_scanned_page_produces_no_invented_text(tmp_path, ready_ocr):
    scan = write_scan(tmp_path / "white-scan.pdf", lines=("",))
    with pytest.raises(PdfError, match="scanned"):
        await extract_pdf(str(scan), PdfSettings(ocr_model_dir=ready_ocr))


def test_default_model_location_is_absolute_even_when_environment_is_relative(tmp_path, monkeypatch):
    name = "LOCALAPPDATA" if os.name == "nt" else "XDG_CACHE_HOME"
    monkeypatch.setenv(name, "relative-cache")
    monkeypatch.chdir(tmp_path)
    location = Path(default_ocr_model_dir())
    assert location.is_absolute() and not location.is_relative_to(tmp_path)
    settings = PdfSettings()
    assert settings.ocr_model_dir == str(location)
    # The child receives the parent's resolved location, not a new default.
    monkeypatch.setenv(name, str(tmp_path / "another-profile"))
    assert PdfSettings.model_validate(settings.model_dump()).ocr_model_dir == str(location)


async def test_disabled_or_missing_ocr_does_not_download_models(tmp_path):
    scan = write_scan(tmp_path / "scan.pdf")
    missing = tmp_path / "missing-models"
    with pytest.raises(PdfError, match="scanned"):
        await extract_pdf(str(scan), PdfSettings(ocr_enabled=False, ocr_model_dir=str(missing)))
    with pytest.raises(PdfError, match="ocr_unavailable"):
        await extract_pdf(str(scan), PdfSettings(ocr_model_dir=str(missing)))
    assert not missing.exists()
    text = write_pdf(tmp_path / "text.pdf")
    assert (await extract_pdf(str(text), PdfSettings(ocr_model_dir=str(missing)))).methods == ("text",)


def test_corrupt_model_fails_sha256_before_inference(tmp_path):
    (tmp_path / MODELS[0].name).write_bytes(b"invalid model")
    with pytest.raises(PdfError, match="ocr_unavailable"):
        verified_models(str(tmp_path))


async def test_real_ocr_worker_timeout_and_cancellation_reap_owned_child(tmp_path, ready_ocr, monkeypatch):
    import asuna.documents.extraction as module
    scan = write_scan(tmp_path / "scan.pdf")
    writer = PdfWriter()
    for _ in range(20):
        writer.append(scan)
    path = tmp_path / "many-pages.pdf"
    writer.write(path)
    children = []
    real_spawn = module.asyncio.create_subprocess_exec
    async def tracked(*args, **kwargs):
        child = await real_spawn(*args, **kwargs)
        children.append(child)
        return child
    monkeypatch.setattr(module.asyncio, "create_subprocess_exec", tracked)
    with pytest.raises(PdfError, match="timeout"):
        await extract_pdf(str(path), PdfSettings(ocr_model_dir=ready_ocr, extraction_timeout_s=1))
    assert children[-1].returncode is not None
    task = asyncio.create_task(extract_pdf(str(path), PdfSettings(ocr_model_dir=ready_ocr)))
    while len(children) < 2:
        await asyncio.sleep(0.01)
    await asyncio.sleep(0.1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert children[-1].returncode is not None


async def test_worker_network_and_memory_limits_are_enforced_in_real_process():
    code = """
import json, socket
from asuna.documents.worker_limits import deny_network, limit_memory
deny_network()
network = False
try:
    socket.create_connection(('127.0.0.1', 9), timeout=1)
except PermissionError:
    network = True
limit_memory(128)
memory = False
try:
    allocation = bytearray(256 * 1024 * 1024)
except MemoryError:
    memory = True
print(json.dumps({'network_blocked': network, 'memory_bounded': memory}))
"""
    if os.name != "nt" and not sys.platform.startswith("linux"):
        pytest.skip("Memory limits currently target Windows and Linux")
    child = await asyncio.create_subprocess_exec(sys.executable, "-c", code,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        stdout, stderr = await asyncio.wait_for(child.communicate(), 10)
        assert child.returncode == 0, stderr.decode(errors="replace")
        assert json.loads(stdout) == {"network_blocked": True, "memory_bounded": True}
    finally:
        if child.returncode is None:
            child.kill()
            await child.wait()
