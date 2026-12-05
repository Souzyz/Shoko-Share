"""One-shot local PDF parser/OCR; no application secrets, network or scripts."""
import io
import json
import logging
from pathlib import Path
import sys

from asuna.config.pdf import PdfSettings
from asuna.documents.models import PdfError


def extract(path: str, limits: PdfSettings) -> dict:
    from pypdf import PdfReader, Configuration, overwrite_configuration
    file = Path(path)
    if file.suffix.lower() != ".pdf":
        raise PdfError("invalid")
    try:
        if not file.is_file():
            raise PdfError("missing")
        if file.stat().st_size > limits.max_file_bytes:
            raise PdfError("large")
        with file.open("rb") as handle:
            raw = handle.read(limits.max_file_bytes + 1)
    except OSError:
        raise PdfError("missing") from None
    if len(raw) > limits.max_file_bytes:
        raise PdfError("large")
    if not raw.startswith(b"%PDF-"):
        raise PdfError("invalid")
    config = Configuration(maximum_declared_stream_length=5_000_000,
        array_based_stream_maximum_output_length=5_000_000, zlib_maximum_output_length=5_000_000,
        lzw_maximum_output_length=5_000_000, run_length_maximum_output_length=5_000_000,
        page_tree_maximum_entries=limits.max_pages * 4, xform_maximum_invocations_per_extraction=100,
        jbig2dec_binary=None)
    # This process parses one document and exits; no shared library state.
    overwrite_configuration(config)
    reader = PdfReader(io.BytesIO(raw), strict=False)
    if reader.is_encrypted:
        raise PdfError("encrypted")
    if not 1 <= len(reader.pages) <= limits.max_pages:
        raise PdfError("large")
    pages, methods, total, ocr_count = [], [], 0, 0
    ocr, ocr_error = None, None
    try:
        for index, page in enumerate(reader.pages):
            contents = page.get_contents()
            if contents is not None and len(contents.get_data()) > 5_000_000:
                raise PdfError("large")
            text = (page.extract_text() or "").replace("\x00", "").strip()
            method = "text" if text else "unreadable"
            if not text and contents is not None and limits.ocr_enabled and ocr_count < limits.ocr_max_pages and ocr_error is None:
                ocr_count += 1
                try:
                    if ocr is None:
                        from asuna.documents.ocr import LocalPdfOcr
                        ocr = LocalPdfOcr(raw, limits)
                    text = ocr.read_page(index)
                    method = "ocr" if text else "unreadable"
                except MemoryError:
                    raise
                except PdfError as error:
                    ocr_error = error
                except Exception:
                    # One damaged/unreadable raster does not invent page text
                    # or discard the text layers from the rest of the PDF.
                    text = ""
            total += len(text)
            if total > limits.max_text_chars:
                raise PdfError("large")
            pages.append(text)
            methods.append(method)
    finally:
        if ocr is not None:
            ocr.close()
    if not any(page.strip() for page in pages):
        if ocr_error is not None:
            raise ocr_error
        raise PdfError("scanned")
    return {"name": file.name[:180], "pages": pages, "methods": methods}


def main() -> int:
    logging.disable(logging.CRITICAL)
    try:
        payload = json.loads(sys.stdin.buffer.readline(20000))
        limits = PdfSettings.model_validate(payload["limits"])
        from asuna.documents.worker_limits import deny_network, limit_memory
        deny_network()
        limit_memory(limits.worker_memory_mb)
        result = extract(payload["path"], limits)
    except MemoryError:
        result = {"error": "memory"}
    except PdfError as error:
        result = {"error": error.code}
    except Exception:
        result = {"error": "invalid"}
    sys.stdout.buffer.write(json.dumps(result, ensure_ascii=False).encode("utf-8") + b"\n")
    sys.stdout.buffer.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
