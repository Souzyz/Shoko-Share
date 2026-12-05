"""Ephemeral OCR and conservative pixel measurements; no network or persistence."""
from __future__ import annotations

import asyncio
from collections import Counter
import io
import math
import re
import threading
import unicodedata


def _luminance(rgb):
    linear = [v / 255 / 12.92 if v / 255 <= .04045 else ((v / 255 + .055) / 1.055) ** 2.4
              for v in rgb]
    return sum(a * b for a, b in zip(linear, (.2126, .7152, .0722)))


def contrast_ratio(a, b):
    low, high = sorted((_luminance(a), _luminance(b)))
    return (high + .05) / (low + .05)


def region_measurement(image, box):
    """Estimate ink/background only for an axis-aligned region with a flat rim.

    This is not CSS contrast, a minimum over every glyph, or a WCAG verdict.
    Photographs, gradients, rotations and noisy backgrounds abstain.
    """
    points = [[float(x), float(y)] for x, y in box]
    if len(points) != 4 or any(not math.isfinite(v) for p in points for v in p):
        return None
    if abs(points[0][1] - points[1][1]) > 4 or abs(points[2][1] - points[3][1]) > 4:
        return None
    xs, ys = zip(*points)
    x1, y1 = max(0, math.floor(min(xs)) - 2), max(0, math.floor(min(ys)) - 2)
    x2, y2 = min(image.width, math.ceil(max(xs)) + 2), min(image.height, math.ceil(max(ys)) + 2)
    w, h = x2 - x1, y2 - y1
    if w < 5 or h < 5 or w * h > 160000:
        return None
    with image.crop((x1, y1, x2, y2)) as crop:
        ring = [crop.getpixel((x, y)) for y in range(h) for x in range(w)
                if x < 2 or x >= w - 2 or y < 2 or y >= h - 2]
        background, n = Counter(ring).most_common(1)[0]
        if n / len(ring) < .85:
            return None
        raw = crop.tobytes()
        pixels = Counter(zip(raw[::3], raw[1::3], raw[2::3]))
    # The background must also dominate the interior, not merely frame a photo.
    if pixels[background] / (w * h) < .4:
        return None
    ink = sorted((contrast_ratio(color, background), color, count) for color, count in pixels.items()
                 if contrast_ratio(color, background) > 1.05)
    if not ink:
        return None
    ink_count = sum(count for _, _, count in ink)
    if ink_count < 12:
        return None
    accumulated = 0
    for ratio, foreground, count in ink:
        accumulated += count
        if accumulated >= ink_count * .95:
            break
    return {"region_px": [x1, y1, x2, y2], "estimated_ink_contrast": round(ratio, 2),
            "foreground_rgb": list(foreground), "background_rgb": list(background)}


def readability_report(question: str, evidence: dict | None) -> str | None:
    """Render measured text contrast without asking the language model to redo it.

    Only a whole, simple readability question takes this shortcut. Matching a
    word such as "design" or "readable" inside a larger request would discard
    its other questions. Unrecognized phrasing retains the full visual path.
    This does not claim that a whole interface is usable or infer point sizes,
    deleted files, or missing content.
    """
    normalized = "".join(c for c in unicodedata.normalize("NFKD", question.casefold())
                         if not unicodedata.combining(c))
    normalized = " ".join(normalized.strip(" ¿?¡!.\n\t").split())
    subject_es = r"(?:(?:el|este|ese) texto|(?:la|esta|esa) pantalla)"
    subject_en = r"(?:this|that|the)(?: text|screen|page)?"
    simple_question = (
        rf"(?:(?:{subject_es} )?(?:es |parece )?(?:legible|facil de leer)"
        rf"|(?:es|resulta|te parece) (?:legible|facil de leer)(?: {subject_es})?"
        r"|(?:se|lo) lee bien"
        rf"|(?:{subject_es} )?(?:tiene|hay) (?:un )?(?:buen|suficiente|poco|mal) contraste"
        r"|(?:que tal|como esta|como ves) (?:el )?contraste"
        r"|que cambiarias para leerlo mejor"
        rf"|is {subject_en} (?:readable|easy to read|legible)"
        rf"|(?:does {subject_en} have|is there) (?:good|enough|sufficient|weak|strong) contrast"
        r"|how is (?:the )?contrast)"
    )
    if not re.fullmatch(simple_question, normalized):
        return None
    rows = [r for r in (evidence or {}).get("regions", []) if r.get("measurement")]
    if not rows:
        return None
    english = bool(re.search(r"\b(?:read|readable|readability|contrast|design|screen|page|look)\b", normalized))
    low = [r for r in rows if r["measurement"]["estimated_ink_contrast"] < 3]
    medium = [r for r in rows if 3 <= r["measurement"]["estimated_ink_contrast"] < 7]
    if low:
        directions = set()
        for row in low:
            background = row["measurement"]["background_rgb"]
            directions.add("lighter" if contrast_ratio((255, 255, 255), background)
                           > contrast_ratio((0, 0, 0), background) else "darker")
        if english:
            change = ("lighten the text" if directions == {"lighter"} else "darken the text"
                      if directions == {"darker"} else "lighten text on dark backgrounds and darken it on light backgrounds")
            return ("Some of the text has weak contrast against its background. I would " + change
                    + " while keeping the text at least its current size. This assessment covers the text regions "
                      "I could measure; it does not establish the legibility of the whole screen.")
        change = ("aclararía las letras" if directions == {"lighter"} else "oscurecería las letras"
                  if directions == {"darker"} else "aclararía las letras sobre fondos oscuros y las oscurecería sobre fondos claros")
        return ("Hay texto con poco contraste respecto al fondo. Para mejorarlo, " + change
                + " y mantendría como mínimo su tamaño actual. Esta valoración corresponde a las líneas "
                  "que pude medir; no permite juzgar la legibilidad de toda la pantalla.")
    if medium:
        return ("The measured text has intermediate contrast. That alone is not enough to call it easily readable; "
                "size and viewing conditions matter too. I would not make it smaller." if english else
                "El texto medido tiene un contraste intermedio. Eso por sí solo no basta para decir que se lee bien: "
                "también influyen el tamaño y las condiciones de lectura. No lo haría más pequeño.")
    return ("The text regions I could measure have strong contrast against their background. I do not see a contrast "
            "problem in those regions; that does not by itself guarantee the whole screen is legible." if english else
            "Las líneas que pude medir tienen un contraste alto respecto al fondo. No veo un problema de contraste "
            "en esos fragmentos; eso por sí solo no garantiza que toda la pantalla sea legible.")


class ScreenshotTextEvidence:
    def __init__(self, settings):
        self.settings = settings
        self._engine = None
        self._unavailable = False
        self._lock = threading.Lock()

    async def analyze(self, capture):
        if not self.settings.ocr_enabled or self._unavailable:
            return None
        try:
            return await asyncio.to_thread(self._analyze, capture.png)
        except Exception:
            # OCR is supplemental. Preserve the ordinary image path on a runtime
            # failure; cancellation (BaseException) still propagates normally.
            return None

    def _analyze(self, png):
        if len(png) > 16_000_000:
            return None
        from PIL import Image
        from asuna.documents.ocr import create_ocr_engine
        from asuna.documents.models import PdfError
        # A cancelled await cannot cause two callers to enter the same ONNX engine.
        with self._lock:
            try:
                with Image.open(io.BytesIO(png)) as source:
                    if source.width * source.height > min(4_000_000, self.settings.ocr_max_pixels):
                        return None
                    if "A" in source.getbands() and source.getchannel("A").getextrema() != (255, 255):
                        return None  # the display background behind transparency is unknown
                    if "transparency" in source.info:
                        return None
                    image = source.convert("RGB")
                with image:
                    if all(low == high for low, high in image.getextrema()):
                        return None
                    if self._engine is None:
                        self._engine = create_ocr_engine(self.settings)
                    result = self._engine(png)
                    if result.boxes is None or result.txts is None or result.scores is None:
                        return None
                    rows = []
                    for text, score, box in zip(result.txts, result.scores, result.boxes):
                        if not math.isfinite(float(score)) or score < max(.75, self.settings.ocr_min_score):
                            continue
                        measured = region_measurement(image, box)
                        rows.append({"text": str(text).strip()[:120], "ocr_score": round(float(score), 3),
                                     "measurement": measured})
                        if len(rows) == 20:
                            break
                    return {"source": "local_ocr_and_pixels", "regions": rows,
                            "partial": True, "not_font_sizes_or_accessibility_certification": True} if rows else None
            except (PdfError, ImportError):
                self._unavailable = True  # never download models as a side effect of looking
                return None
            except (OSError, ValueError, TypeError, Image.DecompressionBombError):
                return None
