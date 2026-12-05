from dataclasses import dataclass
import json
import re
import unicodedata

ERRORS = {
    "unavailable": "El lector de PDF no está disponible en esta configuración.",
    "local_only": "Para consultar PDFs, selecciona el modelo local de Shoko.",
    "invalid": "No pude leer ese PDF. Comprueba que sea un archivo PDF válido.",
    "missing": "No pude abrir el archivo seleccionado. Comprueba que siga disponible.",
    "large": "Ese PDF supera el límite de tamaño, páginas o texto del lector.",
    "encrypted": "Ese PDF está protegido con contraseña. Adjunta una copia desbloqueada.",
    "scanned": "No encontré texto legible en ese PDF. Si es un PDF escaneado, prueba con una copia más nítida o comprueba que el OCR local esté activado.",
    "ocr_unavailable": "Falta preparar el OCR local para leer ese PDF escaneado. Los documentos con texto seleccionable siguen disponibles.",
    "memory": "El PDF superó el límite de memoria del lector. Prueba con un documento más pequeño.",
    "timeout": "El PDF tardó demasiado en procesarse. Prueba con un documento más pequeño.",
    "storage": "No pude recuperar o guardar el PDF de esta conversación.",
    "busy": "Espera a que termine la operación de esta conversación.",
    "page": "Esa página no tiene texto extraíble o está fuera del PDF adjunto.",
    "context": "No queda espacio suficiente para consultar el PDF. Prueba con una pregunta más corta.",
    "space": "Elige una materia antes de añadir documentos.",
    "not_found": "Ese documento o materia ya no está disponible en este espacio.",
    "study_limit": "Este espacio alcanzó su límite de documentos o texto. Quita material que ya no necesites o utiliza otra materia.",
    "invalid_parameter": "Revisa el nombre, documento o número de página seleccionado.",
    "ambiguous_page": "Hay varios documentos. Indica el nombre del PDF al pedir una página concreta.",
}


class PdfError(Exception):
    def __init__(self, code: str):
        self.code = code if code in ERRORS else "invalid"
        super().__init__(self.code)

    @property
    def user_message(self) -> str:
        return ERRORS[self.code]


@dataclass(frozen=True, repr=False)
class PdfDocument:
    name: str
    pages: tuple[str, ...]
    page_methods: tuple[str, ...] = ()

    @property
    def methods(self) -> tuple[str, ...]:
        return self.page_methods or tuple("text" if page.strip() else "unreadable" for page in self.pages)

    @property
    def unreadable_pages(self) -> int:
        return sum(not page.strip() for page in self.pages)


@dataclass(frozen=True, repr=False)
class PdfSelection:
    name: str
    total_pages: int
    excerpts: tuple[tuple[int, str], ...]
    unreadable_pages: int
    ocr_pages: tuple[int, ...] = ()

    def reference(self) -> str:
        data = {"attached_pdf": self.name, "total_pages": self.total_pages,
            "pages_without_text": self.unreadable_pages,
            "excerpts": [{"page": page, "text": text} for page, text in self.excerpts]}
        if self.ocr_pages:
            data["ocr_pages"] = self.ocr_pages
        return json.dumps(data,
            ensure_ascii=False).replace("<", "\\u003c").replace(">", "\\u003e")


_STOP = set("el la los las un una unos de del que en y o con por para sobre este esta eso pdf documento archivo the a an and of to in this that what how page pagina".split())


def _words(text: str) -> set[str]:
    plain = "".join(c for c in unicodedata.normalize("NFKD", text.lower()) if not unicodedata.combining(c))
    return {w for w in re.findall(r"\w+", plain) if len(w) > 2 and w not in _STOP}


def select_excerpts(document: PdfDocument, query: str, budget: int) -> PdfSelection:
    """Rank bounded overlapping chunks locally. A requested page wins explicitly."""
    page_match = re.search(r"\b(?:p[áa]gina|p[áa]g\.?|page)\s+(\d{1,4})\b", query, re.I)
    requested = int(page_match[1]) if page_match else None
    if requested is not None and (requested < 1 or requested > len(document.pages) or not document.pages[requested-1].strip()):
        raise PdfError("page")
    words = _words(query)
    chunks = []
    for number, page in enumerate(document.pages, 1):
        if requested is not None and number != requested:
            continue
        for offset in range(0, len(page), 1000):
            text = page[offset:offset+1200].strip()
            if text:
                score = len(words & _words(text))
                chunks.append((score, number, offset, text))
    chunks.sort(key=lambda c: (-c[0], c[1], c[2]))
    # Generic summaries sample different pages instead of using only page 1.
    if chunks and chunks[0][0] == 0 and requested is None:
        chunks.sort(key=lambda c: (c[2], c[1]))
    selected = []
    def ocr_pages(excerpts):
        return tuple(sorted({page for page, _ in excerpts if document.methods[page - 1] == "ocr"}))
    for _, page, _, text in chunks:
        if len(selected) == 4:
            break
        while text:
            excerpts = tuple(selected + [(page, text)])
            candidate = PdfSelection(document.name, len(document.pages), excerpts, document.unreadable_pages, ocr_pages(excerpts))
            if len(candidate.reference()) <= budget:
                selected.append((page, text))
                break
            if len(text) <= 180:
                break
            text = text[:-180]
    if not selected:
        raise PdfError("context")
    return PdfSelection(document.name, len(document.pages), tuple(selected), document.unreadable_pages, ocr_pages(selected))


PDF_FOOTER = "\n\n### Páginas consultadas del PDF\n"


def with_pdf_sources(text: str, selection: PdfSelection) -> str:
    # The footer attests only the pages supplied as context, not every claim.
    name = " ".join(selection.name.split())
    name = re.sub(r"[\[\]<>*`_\\]", "", name)
    pages = ", ".join(str(n) for n in sorted({n for n, _ in selection.excerpts}))
    method = " Incluye texto reconocido por OCR; puede contener errores." if selection.ocr_pages else ""
    return text.split(PDF_FOOTER, 1)[0].rstrip() + PDF_FOOTER + f"{name} · páginas {pages} de {selection.total_pages}. Fragmentos seleccionados.{method}"


def document_scope_text(text: str) -> str:
    # Permit reading/summarizing the attached document, leaving unrelated
    # action verbs and private-service access for the existing guard.
    return re.sub(r"^(?:(?:shoko|por favor)[, :]+)?(?:puedes\s+)?"
        r"(?:resume|resumir|summarize|haz(?:me)? un resumen|hazme un plan de estudio|"
        r"(?:lee|read|revisa)\s+(?:el|este|the|this)\s+(?:pdf|archivo|documento|document|file))\b",
        "consulta", text.strip().lstrip("¿"), count=1, flags=re.I)


def explicit_web_with_document(text: str) -> bool:
    """With a PDF attached, bare 'busca' searches the PDF, not the internet."""
    return re.search(r"https?://|\b(?:internet|online|en (?:la )?web|on (?:the )?web|en l[íi]nea)\b", text, re.I) is not None
