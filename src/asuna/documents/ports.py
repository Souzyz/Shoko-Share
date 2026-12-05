"""Extractor port for local PDF text and future local OCR adapters.

An adapter returns physical page order and page_methods (text/ocr/unreadable).
It must preserve empty pages, enforce PdfSettings bounds, support cancellation,
and raise PdfError without leaking source paths. OCR is not implemented by this
protocol. The current default is the existing bounded pypdf child process.
"""
from typing import Protocol

from asuna.config.pdf import PdfSettings
from asuna.documents.models import PdfDocument


class PdfExtractor(Protocol):
    async def __call__(self, path: str, settings: PdfSettings) -> PdfDocument: ...
