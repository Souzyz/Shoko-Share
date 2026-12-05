"""Study data and bounded, local multi-document selection. No personal memory."""
from dataclasses import dataclass
import json
import re

from asuna.documents.models import PdfDocument, PdfError, PDF_FOOTER, _words


@dataclass(frozen=True)
class StudyLimits:
    max_spaces: int = 64
    max_documents: int = 20
    max_space_text_chars: int = 2_000_000

    def __post_init__(self):
        for value in (self.max_spaces, self.max_documents, self.max_space_text_chars):
            if type(value) is not int or value < 1:
                raise ValueError("Study limits must be positive integers")


@dataclass(frozen=True, repr=False)
class StudySpace:
    id: str
    name: str


@dataclass(frozen=True, repr=False)
class StudyDocument:
    id: str
    space_id: str | None
    document: PdfDocument

    @property
    def info(self) -> "StudyDocumentInfo":
        return StudyDocumentInfo(self.id, self.space_id, self.document.name,
            len(self.document.pages), self.document.unreadable_pages,
            self.document.methods.count("ocr"))


@dataclass(frozen=True, repr=False)
class StudyDocumentInfo:
    id: str
    space_id: str | None
    name: str
    pages: int
    unreadable_pages: int = 0
    ocr_pages: int = 0


@dataclass(frozen=True, repr=False)
class StudyPage:
    document_id: str
    document_name: str
    page: int
    total_pages: int
    text: str
    method: str


@dataclass(frozen=True, repr=False)
class PdfCollection:
    space: StudySpace | None
    documents: tuple[StudyDocument, ...]


@dataclass(frozen=True, repr=False)
class StudyExcerpt:
    document_id: str
    document_name: str
    page: int
    total_pages: int
    unreadable_pages: int
    text: str
    method: str


@dataclass(frozen=True, repr=False)
class PdfCollectionSelection:
    excerpts: tuple[StudyExcerpt, ...]

    def reference(self) -> str:
        documents = {}
        for item in self.excerpts:
            document = documents.setdefault(item.document_id, {
                "document_id": item.document_id, "name": item.document_name,
                "total_pages": item.total_pages, "pages_without_text": item.unreadable_pages,
                "excerpts": []})
            document["excerpts"].append({"page": item.page, "text": item.text, "method": item.method})
        return json.dumps({"study_documents": list(documents.values())}, ensure_ascii=False).replace("<", "\\u003c").replace(">", "\\u003e")


def select_collection_excerpts(collection: PdfCollection, query: str, budget: int, *,
                               document_id: str | None = None, page_number: int | None = None) -> PdfCollectionSelection:
    """At most four excerpts, with identity and physical page kept together.

    An unqualified page number across several PDFs is ambiguous. A document ID
    supplied by the reader or an exact, unique filename in the question resolves
    it. Same-name documents still require an ID; no guessing by list position.
    """
    if not isinstance(query, str) or type(budget) is not int or budget < 1:
        raise PdfError("invalid_parameter")
    if page_number is not None and (type(page_number) is not int or page_number < 1):
        raise PdfError("invalid_parameter")
    documents = list(collection.documents)
    if document_id is not None:
        documents = [item for item in documents if item.id == document_id]
        if not documents:
            raise PdfError("not_found")
    else:
        named = [item for item in documents if re.search(r"(?<!\w)" + re.escape(item.document.name) + r"(?!\w)", query, re.I)]
        if named:
            documents = named
    page_match = re.search(r"\b(?:p[áa]gina|p[áa]g\.?|page)\s+(\d{1,4})\b", query, re.I)
    requested = page_number if page_number is not None else int(page_match[1]) if page_match else None
    if requested is not None and len(documents) > 1:
        raise PdfError("ambiguous_page")
    words, chunks = _words(query), []
    for index, item in enumerate(documents):
        document = item.document
        if requested is not None and (requested < 1 or requested > len(document.pages) or not document.pages[requested - 1].strip()):
            raise PdfError("page")
        for number, (page, method) in enumerate(zip(document.pages, document.methods), 1):
            if requested is not None and number != requested:
                continue
            for offset in range(0, len(page), 1000):
                text = page[offset:offset + 1200].strip()
                if text:
                    excerpt = StudyExcerpt(item.id, document.name, number, len(document.pages),
                        document.unreadable_pages, text, method)
                    chunks.append((len(words & _words(text)), index, number, offset, excerpt))
    chunks.sort(key=lambda item: (-item[0], item[1], item[2], item[3]))
    if chunks and chunks[0][0] == 0 and requested is None:
        # Generic summaries first sample the first chunk of each document.
        chunks.sort(key=lambda item: (item[3], item[2], item[1]))
    selected = []
    for _, _, _, _, excerpt in chunks:
        if len(selected) == 4:
            break
        text = excerpt.text
        while text:
            candidate = StudyExcerpt(excerpt.document_id, excerpt.document_name, excerpt.page,
                excerpt.total_pages, excerpt.unreadable_pages, text, excerpt.method)
            if len(PdfCollectionSelection(tuple(selected + [candidate])).reference()) <= budget:
                selected.append(candidate)
                break
            if len(text) <= 180:
                break
            text = text[:-180]
    if not selected:
        raise PdfError("context")
    return PdfCollectionSelection(tuple(selected))


def with_study_sources(text: str, selection: PdfCollectionSelection) -> str:
    documents = {}
    for item in selection.excerpts:
        entry = documents.setdefault(item.document_id, {"name": item.document_name, "total": item.total_pages, "pages": set(), "ocr": False})
        entry["pages"].add(item.page)
        entry["ocr"] = entry["ocr"] or item.method == "ocr"
    lines = []
    names = [entry["name"] for entry in documents.values()]
    for identity, entry in documents.items():
        name = re.sub(r"[\[\]<>*`_\\]", "", " ".join(entry["name"].split()))
        if names.count(entry["name"]) > 1:
            name += f" (id {identity[:8]})"
        pages = ", ".join(str(page) for page in sorted(entry["pages"]))
        method = " Incluye texto reconocido por OCR; puede contener errores." if entry["ocr"] else ""
        lines.append(f"{name} · páginas {pages} de {entry['total']}. Fragmentos seleccionados.{method}")
    return text.split(PDF_FOOTER, 1)[0].rstrip() + PDF_FOOTER + "\n".join(lines)
