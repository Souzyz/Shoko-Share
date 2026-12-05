"""Encrypted per-chat PDFs and named study spaces, sharing the same extractor."""
import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timezone
import hashlib
import json
from uuid import uuid4

from asuna.config.pdf import PdfSettings
from asuna.documents.extraction import extract_pdf
from asuna.documents.models import PdfDocument, PdfError
from asuna.documents.ports import PdfExtractor
from asuna.documents.study import (
    PdfCollection, StudyDocument, StudyDocumentInfo, StudyLimits, StudyPage, StudySpace,
)
from asuna.security.crypto import FieldCrypto
from asuna.storage.repos.documents import DocumentsRepo
from asuna.storage.repos.study import StudyConflict, StudyLimit, StudyRepo, StudyRow


def _identifier(value: str) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 200 or any(ord(c) < 32 for c in value):
        raise PdfError("invalid_parameter")
    return value


def _name(value: str) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 180 or any(ord(c) < 32 for c in value):
        raise PdfError("invalid_parameter")
    return value.strip()


@asynccontextmanager
async def _safe_storage():
    try:
        yield
    except PdfError:
        raise
    except StudyLimit:
        raise PdfError("study_limit") from None
    except StudyConflict:
        raise PdfError("busy") from None
    except Exception:
        raise PdfError("storage") from None


async def _commit(operation):
    # Cancellation cannot undo SQLite already executing in its worker thread.
    # Finish the transaction before releasing the service lock; callers must
    # refresh after cancelling a mutation whose commit may have started.
    task = asyncio.create_task(operation)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        try:
            await asyncio.shield(task)
        finally:
            raise


class DocumentService:
    def __init__(self, repo: DocumentsRepo, crypto: FieldCrypto, owner: str, settings: PdfSettings,
                 *, extractor: PdfExtractor | None = None, study_limits: StudyLimits | None = None):
        self.repo, self.crypto, self.owner, self.settings = repo, crypto, owner, settings
        self.study_repo = StudyRepo(repo.db)
        self.study_limits = study_limits or StudyLimits()
        self._extractor = extractor
        self._extract_lock = asyncio.Lock()

    @asynccontextmanager
    async def _mutation(self):
        if self._extract_lock.locked():
            raise PdfError("busy")
        async with self._extract_lock:
            async with _safe_storage():
                yield

    def _encrypt(self, data: dict) -> bytes:
        return self.crypto.encrypt(json.dumps(data, ensure_ascii=False).encode("utf-8"))

    def _validate_document(self, document: PdfDocument) -> PdfDocument:
        if (not isinstance(document, PdfDocument) or not isinstance(document.name, str)
                or not document.name or len(document.name) > 180
                or not isinstance(document.pages, tuple) or not 1 <= len(document.pages) <= self.settings.max_pages
                or not all(isinstance(page, str) for page in document.pages)
                or sum(map(len, document.pages)) > self.settings.max_text_chars
                or not isinstance(document.page_methods, tuple)
                or len(document.methods) != len(document.pages)
                or any(method not in ("text", "ocr", "unreadable") for method in document.methods)
                or any((method == "unreadable") != (not text.strip()) for method, text in zip(document.methods, document.pages))):
            raise ValueError("document shape")
        return document

    def _decode_document(self, data: dict) -> PdfDocument:
        if not isinstance(data.get("pages"), list) or not isinstance(data.get("methods", []), list):
            raise ValueError("document shape")
        return self._validate_document(PdfDocument(data["name"], tuple(data["pages"]), tuple(data.get("methods", ()))))

    def _decode_space(self, row: StudyRow) -> StudySpace:
        data = json.loads(self.crypto.decrypt(row.payload))
        if data.get("owner") != self.owner or data.get("id") != row.id or data.get("kind") != "study_space":
            raise ValueError("context")
        return StudySpace(row.id, _name(data["name"]))

    def _decode_study(self, row: StudyRow) -> StudyDocument:
        data = json.loads(self.crypto.decrypt(row.payload))
        if (data.get("owner") != self.owner or data.get("id") != row.id
                or data.get("space") != row.space_id or data.get("kind") != "study_document"):
            raise ValueError("context")
        document = self._decode_document(data)
        if sum(map(len, document.pages)) != row.text_chars:
            raise ValueError("document size")
        return StudyDocument(row.id, row.space_id, document)

    def _study_row(self, space_id: str, document: PdfDocument, *, document_id: str | None = None) -> StudyRow:
        document_id = document_id or str(uuid4())
        payload = self._encrypt({"kind": "study_document", "id": document_id, "space": space_id,
            "owner": self.owner, "name": document.name, "pages": document.pages, "methods": document.methods})
        return StudyRow(document_id, self.owner, payload, datetime.now(timezone.utc).isoformat(),
            space_id, sum(map(len, document.pages)))

    async def _legacy(self, session_id: str) -> tuple[bytes, PdfDocument] | None:
        raw = await self.repo.get(session_id, self.owner)
        if raw is None or await self.study_repo.legacy_imported(self.owner, session_id, raw):
            return None
        data = json.loads(self.crypto.decrypt(raw))
        if data.get("session") != session_id or data.get("owner") != self.owner:
            raise ValueError("context")
        return raw, self._decode_document(data)

    async def _extract(self, path: str) -> PdfDocument:
        if not isinstance(path, str) or not path.strip():
            raise PdfError("invalid_parameter")
        document = self._validate_document(await (self._extractor or extract_pdf)(path, self.settings))
        if not any(page.strip() for page in document.pages):
            raise PdfError("scanned")
        return document

    async def attach(self, session_id: str, path: str) -> PdfDocument:
        """Legacy replacement API. In a bound space replace only its first PDF."""
        _identifier(session_id)
        async with self._mutation():
            space_id = await self.study_repo.bound_space(self.owner, session_id)
            document = await self._extract(path)
            if space_id is None:
                payload = self._encrypt({"session": session_id, "owner": self.owner,
                    "name": document.name, "pages": document.pages, "methods": document.methods})
                await _commit(self.repo.put(session_id, self.owner, payload))
            else:
                rows = await self.study_repo.list_documents(self.owner, space_id)
                row = self._study_row(space_id, document, document_id=rows[0].id if rows else None)
                await _commit(self.study_repo.put_document(session_id, row,
                    max_documents=self.study_limits.max_documents, max_chars=self.study_limits.max_space_text_chars))
            return document

    async def get(self, session_id: str) -> PdfDocument | None:
        """Legacy reader API; the first PDF is the compatibility primary."""
        collection = await self.get_context(session_id)
        return collection.documents[0].document if collection and collection.documents else None

    async def remove(self, session_id: str) -> None:
        """Legacy removal API removes one primary PDF, never a whole subject."""
        _identifier(session_id)
        async with self._mutation():
            space_id = await self.study_repo.bound_space(self.owner, session_id)
            if space_id is None:
                await _commit(self.repo.remove(session_id, self.owner))
            else:
                rows = await self.study_repo.list_documents(self.owner, space_id)
                if rows:
                    await _commit(self.study_repo.remove_document(self.owner, session_id, space_id, rows[0].id))

    async def list_spaces(self) -> tuple[StudySpace, ...]:
        async with _safe_storage():
            return tuple(self._decode_space(row) for row in await self.study_repo.list_spaces(self.owner))

    async def create_space(self, name: str) -> StudySpace:
        name = _name(name)
        async with self._mutation():
            space_id = str(uuid4())
            payload = self._encrypt({"kind": "study_space", "id": space_id, "owner": self.owner, "name": name})
            row = StudyRow(space_id, self.owner, payload, datetime.now(timezone.utc).isoformat())
            await _commit(self.study_repo.create_space(row, self.study_limits.max_spaces))
            return StudySpace(space_id, name)

    async def get_space(self, session_id: str) -> StudySpace | None:
        _identifier(session_id)
        async with _safe_storage():
            space_id = await self.study_repo.bound_space(self.owner, session_id)
            if space_id is None:
                return None
            row = await self.study_repo.get_space(self.owner, space_id)
            if row is None:
                raise PdfError("not_found")
            return self._decode_space(row)

    async def bind_space(self, session_id: str, space_id: str | None) -> StudySpace | None:
        """Bind a chat, importing its active legacy PDF once without deleting it.

        Changing subjects never copies an already imported legacy version. The
        encrypted original remains in table 0019 but is no longer active.
        """
        _identifier(session_id)
        if space_id is not None:
            _identifier(space_id)
        async with self._mutation():
            space, legacy, imported = None, None, None
            if space_id is not None:
                row = await self.study_repo.get_space(self.owner, space_id)
                if row is None:
                    raise PdfError("not_found")
                space = self._decode_space(row)
                legacy = await self._legacy(session_id)
                if legacy is not None:
                    imported = self._study_row(space_id, legacy[1])
            await _commit(self.study_repo.bind(self.owner, session_id, space_id,
                legacy=legacy[0] if legacy else None, imported=imported,
                max_documents=self.study_limits.max_documents, max_chars=self.study_limits.max_space_text_chars))
            return space

    async def get_context(self, session_id: str) -> PdfCollection | None:
        _identifier(session_id)
        async with _safe_storage():
            space_id = await self.study_repo.bound_space(self.owner, session_id)
            if space_id is None:
                legacy = await self._legacy(session_id)
                if legacy is None:
                    return None
                identity = "legacy-" + hashlib.sha256(legacy[0]).hexdigest()[:32]
                collection = PdfCollection(None, (StudyDocument(identity, None, legacy[1]),))
            else:
                row = await self.study_repo.get_space(self.owner, space_id)
                if row is None:
                    raise PdfError("not_found")
                documents = tuple(self._decode_study(row) for row in await self.study_repo.list_documents(self.owner, space_id))
                collection = PdfCollection(self._decode_space(row), documents) if documents else None
            if await self.study_repo.bound_space(self.owner, session_id) != space_id:
                raise PdfError("busy")
            return collection

    async def list_documents(self, session_id: str) -> tuple[StudyDocumentInfo, ...]:
        collection = await self.get_context(session_id)
        return tuple(item.info for item in collection.documents) if collection else ()

    async def add_document(self, session_id: str, path: str) -> StudyDocumentInfo:
        _identifier(session_id)
        async with self._mutation():
            space_id = await self.study_repo.bound_space(self.owner, session_id)
            if space_id is None:
                raise PdfError("space")
            document = await self._extract(path)
            row = self._study_row(space_id, document)
            await _commit(self.study_repo.put_document(session_id, row,
                max_documents=self.study_limits.max_documents, max_chars=self.study_limits.max_space_text_chars))
            return StudyDocument(row.id, space_id, document).info

    async def remove_document(self, session_id: str, document_id: str) -> bool:
        _identifier(session_id)
        _identifier(document_id)
        async with self._mutation():
            space_id = await self.study_repo.bound_space(self.owner, session_id)
            if space_id is None:
                legacy = await self._legacy(session_id)
                if legacy is None or document_id != "legacy-" + hashlib.sha256(legacy[0]).hexdigest()[:32]:
                    return False
                await _commit(self.repo.remove(session_id, self.owner))
                return True
            return await _commit(self.study_repo.remove_document(self.owner, session_id, space_id, document_id))

    async def get_page(self, session_id: str, document_id: str, page_number: int) -> StudyPage:
        _identifier(document_id)
        if type(page_number) is not int or page_number < 1:
            raise PdfError("invalid_parameter")
        collection = await self.get_context(session_id)
        document = next((item.document for item in collection.documents if item.id == document_id), None) if collection else None
        if document is None:
            raise PdfError("not_found")
        if page_number > len(document.pages):
            raise PdfError("page")
        return StudyPage(document_id, document.name, page_number, len(document.pages),
            document.pages[page_number - 1], document.methods[page_number - 1])
