"""Lectura puntual de texto, PDF o imagen desde los bytes del adaptador protegido."""
from __future__ import annotations

import asyncio
from dataclasses import replace
import io
import ntpath
from pathlib import Path
import re
import tempfile
import time

from asuna.hands.models import ActionRequest, Capture, HandsError, Rect, StepStatus, TaskIntent, TaskSpec

IMAGE_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".bmp"})


def parse_file_read(text: str) -> TaskSpec | None:
    match = re.fullmatch(r'(?:lee|leer|mira|describe|revisa|read|describe|look at|check)\s+'
                         r'(?:(?:(?:el|la|este|esta|the|this)\s+)?(?:archivo|documento|imagen|foto|file|document|image|picture)\s+)?'
                         r'[«"“]([A-Za-z]:\\[^«»"“”\r\n]+)[»"”][.!?]*', text.strip(), re.I)
    if not match:
        return None
    root, path = ntpath.split(match[1])
    if not path:
        return None
    return TaskSpec(goal=text[:2000], intents=(TaskIntent.READ_FILE,), params=({"folder": root, "path": path, "kind": "folder"},))


def image_capture(data: bytes, digest: str) -> Capture:
    from PIL import Image, ImageOps, UnidentifiedImageError
    try:
        with Image.open(io.BytesIO(data)) as original:
            if not 1 <= original.width * original.height <= 16_000_000:
                raise HandsError("unsupported", "La imagen supera el límite de 16 millones de píxeles.")
            frame = ImageOps.exif_transpose(original).convert("RGB")
            frame.thumbnail((1280, 1280))
            output = io.BytesIO()
            frame.save(output, format="PNG")
            return Capture("file-" + digest[:20], None, Rect(0, 0, frame.width, frame.height),
                           output.getvalue(), frame.width, frame.height, time.monotonic())
    except (OSError, ValueError, UnidentifiedImageError, Image.DecompressionBombError):
        raise HandsError("unsupported", "No pude decodificar esa imagen.") from None


async def describe_bytes(data: bytes, digest: str, path: str, vision, *, page: int | None = None,
                         question: str = "") -> dict:
    suffix = ntpath.splitext(path)[1].lower()
    if suffix in IMAGE_EXTENSIONS:
        if vision is None:
            raise HandsError("unsupported", "La visión local no está disponible para mirar esa imagen.")
        capture = await asyncio.to_thread(image_capture, data, digest)
        description = await vision(replace(capture, question=question[:2000]))
        if not description:
            raise HandsError("verification_failed", "El modelo no pudo describir la imagen.")
        return {"kind": "image", "text": description[:1800], "truncated": False,
                "width": capture.width, "height": capture.height, "source": "local_vision"}
    if suffix == ".pdf":
        from asuna.config.pdf import PdfSettings
        from asuna.documents.extraction import extract_pdf
        from asuna.documents.models import PdfError
        try:
            with tempfile.TemporaryDirectory(prefix="shoko-lectura-") as temporary:
                target = Path(temporary) / "documento.pdf"
                await asyncio.to_thread(target.write_bytes, data)
                document = await extract_pdf(str(target), PdfSettings())
            if page is not None and not 1 <= page <= len(document.pages):
                raise HandsError("invalid_args", "La página solicitada no existe en ese PDF.")
            selected = [(i, text) for i, text in enumerate(document.pages, 1) if page is None or i == page]
            content = "\n\n".join(f"Página {i}:\n{text}" for i, text in selected if text.strip())
            if not content:
                raise HandsError("unsupported", "No encontré texto legible en ese PDF.")
            return {"kind": "pdf", "text": content[:6000], "truncated": len(content) > 6000,
                    "pages": len(document.pages), "unreadable_pages": document.unreadable_pages,
                    "ocr_pages": sum(m == "ocr" for m in document.methods)}
        except PdfError as error:
            raise HandsError("unsupported", error.user_message) from None
    from asuna.hands.files import decode_text
    content = await asyncio.to_thread(decode_text, data, complete=True)
    return {"kind": "text", "text": content[:6000], "truncated": len(content) > 6000}


async def read_file(r, params, claims):
    action = ActionRequest(tool="files.describe", params={"workspace": 1, "path": params["path"],
        "expected_sha256": params.get("expected_sha256"), "page": params.get("page")}, decided_by="recipe")
    result = await r.act(action, describe="Leyendo el archivo elegido")
    if result.status is not StepStatus.OBSERVED:
        claims.append(("Leer el mismo archivo elegido; " + result.summary, False))
        return False
    data = result.observation or {}
    prefix = "Miré la imagen con el modelo local (su descripción puede equivocarse):\n" if data.get("kind") == "image" else "Leí este extracto del archivo elegido:\n"
    text = str(data.get("text", ""))
    suffix = "\nHay más contenido que no aparece en este extracto." if data.get("truncated") or len(text) > 2500 else ""
    if data.get("unreadable_pages"):
        suffix += f"\nPáginas sin texto legible: {data['unreadable_pages']}."
    claims.append((prefix + text[:2500] + suffix, True))
    return True
