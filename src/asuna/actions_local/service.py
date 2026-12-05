"""Reviewed Markdown export with durable attempts and evidence-based receipts."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
from pathlib import Path
import re
import secrets
from threading import Event
import time

from asuna.config.actions_local import LocalActionsSettings
from asuna.security.crypto import DecryptionError, FieldCrypto
from asuna.storage.repos.actions_local import ExportRow, LocalExportsRepo

from . import filesystem
from .models import ExportConflict, ExportError, ExportPreview, ExportReceipt, NotesSource


_MESSAGES = {
    "created": "Guardé los apuntes y comprobé el archivo y su contenido.",
    "verified": "Comprobé que el archivo contiene los apuntes esperados. No he creado otra copia.",
    "cancelled": "La exportación se canceló antes de crear el archivo.",
    "conflict": "El destino cambió o ya contiene otro archivo. No lo he sobrescrito.",
    "missing": "El archivo exportado ya no está. Este reintento no lo vuelve a crear.",
    "ambiguous": "No pude confirmar el resultado del intento. No lo repetiré automáticamente; puedes volver a comprobarlo.",
}


class LocalNotesExporter:
    def __init__(self, repo: LocalExportsRepo, crypto: FieldCrypto, *, owner_id: str,
                 settings: LocalActionsSettings | None = None, clock=None):
        if not owner_id:
            raise ValueError("Owner required")
        self._repo, self._crypto, self._owner = repo, crypto, owner_id
        self._settings = settings or LocalActionsSettings()
        self._clock = clock or time.time
        self._session = secrets.token_hex(16)
        self._lock = asyncio.Lock()
        self._stops: dict[str, Event] = {}
        self._jobs: set[asyncio.Task] = set()
        self._inspections: set[asyncio.Task] = set()
        self._closed = False

    def _request(self, request_id: str):
        if not isinstance(request_id, str) or not re.fullmatch(r"[a-f0-9]{32}", request_id):
            raise ExportError("La referencia de exportación no es válida.")

    def _source(self, source: NotesSource) -> bytes:
        if not isinstance(source, NotesSource) or not source.markdown.strip():
            raise ExportError("Selecciona unos apuntes completos antes de exportar.")
        try:
            content = source.markdown.encode("utf-8")
        except UnicodeEncodeError:
            raise ExportError("Los apuntes contienen texto que no puedo guardar como UTF-8.") from None
        if b"\x00" in content or len(content) > self._settings.max_note_bytes:
            raise ExportError("Estos apuntes exceden el límite de exportación o contienen datos no válidos.")
        return content

    def _seal(self, request_id, state, version, payload):
        envelope = dict(field="local_export", owner=self._owner, request_id=request_id,
                        state=state, version=version, values=payload)
        return ExportRow(self._owner, request_id, state, version,
                         self._crypto.encrypt(json.dumps(envelope, ensure_ascii=False).encode("utf-8")))

    def _open(self, row: ExportRow) -> dict:
        try:
            envelope = json.loads(self._crypto.decrypt(row.payload))
            if (envelope["field"] != "local_export" or envelope["owner"] != self._owner
                    or row.owner_id != self._owner or envelope["request_id"] != row.request_id
                    or envelope["state"] != row.state or envelope["version"] != row.version):
                raise ValueError
            data = envelope["values"]
            source = NotesSource.model_validate(data["source"])
            content = self._source(source)
            if hashlib.sha256(content).hexdigest() != data["sha256"] or len(content) != data["size"]:
                raise ValueError
            filesystem.validate_filename(data["filename"], self._settings.max_filename_chars)
            return data
        except (DecryptionError, KeyError, TypeError, ValueError):
            raise ExportError("No pude leer la referencia de exportación de forma segura.") from None

    async def _get(self, request_id):
        self._request(request_id)
        row = await self._repo.get(self._owner, request_id)
        if row is None:
            raise ExportError("No encontré esa exportación. Prepara una vista previa nueva.")
        return row, self._open(row)

    def _receipt(self, row, data, status, *, observed=None, cancelled=False):
        return ExportReceipt(row.request_id, status, Path(data["folder"]) / data["filename"],
                             data["sha256"], data["size"], _MESSAGES[status], observed, cancelled)

    async def _replace(self, row, data, state):
        new = self._seal(row.request_id, state, row.version + 1, data)
        if not await self._repo.replace(new, row.version):
            raise ExportConflict("La exportación cambió durante la operación. Comprueba su resultado.")
        return new

    async def prepare(self, request_id: str, source: NotesSource, folder: Path, filename: str) -> ExportPreview:
        self._request(request_id)
        if self._closed or not self._settings.enabled:
            raise ExportError("La exportación local no está disponible ahora.")
        content = self._source(source)
        filesystem.validate_filename(filename, self._settings.max_filename_chars)
        if not isinstance(folder, Path) or len(str(folder / filename)) > 240:
            raise ExportError("Elige una carpeta local y un nombre más corto para el archivo.")
        inspection = asyncio.create_task(asyncio.to_thread(filesystem.inspect_folder, folder))
        self._inspections.add(inspection)
        def inspected(task):
            self._inspections.discard(task)
            if not task.cancelled():
                task.exception()  # also consume a failure if the preview was cancelled
        inspection.add_done_callback(inspected)
        canonical, identity = await asyncio.shield(inspection)
        async with self._lock:
            if self._closed:
                raise ExportError("La exportación local está cerrándose.")
            row = await self._repo.get(self._owner, request_id)
            if row:
                data = self._open(row)
                if (data["source"] != source.model_dump() or data["folder"] != canonical
                        or data["filename"] != filename or data["folder_identity"] != identity):
                    raise ExportConflict("Esta referencia ya pertenece a otros apuntes o a otra carpeta.")
            else:
                data = dict(source=source.model_dump(), folder=canonical, filename=filename,
                            folder_identity=identity, sha256=hashlib.sha256(content).hexdigest(),
                            size=len(content), file_identity=None)
            token = secrets.token_hex(32)
            expiry = self._clock() + self._settings.preview_ttl_s
            # Only unattempted previews may receive fresh authority. A prior
            # filesystem attempt, cancellation or completed receipt is durable.
            if row is None or row.state == "prepared":
                data.update(review_hash=hashlib.sha256(token.encode()).hexdigest(),
                            review_session=self._session, expires_at=expiry)
                if row is None:
                    row = self._seal(request_id, "prepared", 1, data)
                    if not await self._repo.create(row):
                        raise ExportConflict("La referencia ya se utilizó. Comprueba la exportación anterior.")
                else:
                    row = await self._replace(row, data, "prepared")
            else:
                token, expiry = "", data.get("expires_at", 0)
            return ExportPreview(request_id, source, folder / filename, source.markdown,
                                 data["sha256"], token, expiry, row.state)

    async def _verify(self, row, data):
        if row.state in {"cancelled", "conflict"}:
            return self._receipt(row, data, row.state)
        if row.state == "prepared":
            raise ExportError("Los apuntes siguen en revisión; todavía no se ha intentado exportarlos.")
        try:
            result = await asyncio.to_thread(filesystem.verify_markdown, Path(data["folder"]),
                data["filename"], data["folder_identity"], data["sha256"], data["size"], data["file_identity"])
        except ExportError:
            return self._receipt(row, data, "conflict")
        status = result.status
        if status == "missing" and row.state == "attempted":
            status = "ambiguous"  # Crash before vs after create cannot be known.
        if status == "verified" and row.state == "attempted":
            data["file_identity"] = result.identity
            row = await self._replace(row, data, "complete")
        return self._receipt(row, data, status, observed=result.sha256)

    async def verify(self, request_id: str) -> ExportReceipt:
        """Read filesystem evidence; never create/recreate a file."""
        async with self._lock:
            if self._closed:
                raise ExportError("La exportación local está cerrándose.")
            row, data = await self._get(request_id)
            return await self._verify(row, data)

    async def _execute(self, request_id, review_token, current_source, stop):
        async with self._lock:
            row, data = await self._get(request_id)
            if row.state != "prepared":
                return await self._verify(row, data)
            if stop.is_set():
                row = await self._replace(row, data, "cancelled")
                return self._receipt(row, data, "cancelled")
            if (data["review_session"] != self._session or self._clock() >= data["expires_at"]
                    or not isinstance(review_token, str)
                    or not hmac.compare_digest(data["review_hash"], hashlib.sha256(review_token.encode()).hexdigest())):
                raise ExportConflict("La revisión caducó o pertenece a otra sesión. Abre una vista previa nueva.")
            content = self._source(current_source)
            if data["source"] != current_source.model_dump():
                raise ExportConflict("Los apuntes cambiaron desde la vista previa. Revisa el contenido actual.")
            # Commit the attempt BEFORE touching the target. Any crash from here
            # onward permits verification only, never a second creation attempt.
            row = await self._replace(row, data, "attempted")
            try:
                result = await asyncio.to_thread(filesystem.create_markdown, Path(data["folder"]),
                    data["filename"], data["folder_identity"], content, stop)
            except ExportError:
                result = filesystem.FileResult("conflict")
            if result.status == "created":
                data["file_identity"] = result.identity
                row = await self._replace(row, data, "complete")
            elif result.status in {"cancelled", "conflict"}:
                row = await self._replace(row, data, result.status)
            return self._receipt(row, data, result.status, observed=result.sha256, cancelled=stop.is_set())

    async def execute(self, request_id: str, review_token: str, current_source: NotesSource) -> ExportReceipt:
        """Call only from confirmation of the exact visible preview.

        Task cancellation requests a stop, then waits for the bounded owned
        operation to settle. Once CREATE_NEW succeeded, writing and recording
        the result finish; cancellation must not falsely promise rollback.
        """
        self._request(request_id)
        if self._closed or not self._settings.enabled:
            raise ExportError("La exportación local no está disponible ahora.")
        stop = self._stops.setdefault(request_id, Event())
        task = asyncio.create_task(self._execute(request_id, review_token, current_source, stop))
        self._jobs.add(task)
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            stop.set()
            # Repeated cancellation must not detach a live filesystem worker.
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    continue
                except Exception:
                    break
            if task.done() and not task.cancelled():
                task.exception()  # consume an owned failure; cancellation wins
            raise
        finally:
            self._jobs.discard(task)

    async def cancel(self, request_id: str) -> ExportReceipt:
        self._request(request_id)
        self._stops.setdefault(request_id, Event()).set()
        async with self._lock:
            if self._closed:
                raise ExportError("La exportación local está cerrándose.")
            row, data = await self._get(request_id)
            if row.state == "prepared":
                row = await self._replace(row, data, "cancelled")
                return self._receipt(row, data, "cancelled")
            return await self._verify(row, data)

    async def aclose(self):
        """Drain owned workers before the shared database closes."""
        self._closed = True
        for stop in self._stops.values():
            stop.set()
        pending = (*tuple(self._jobs), *tuple(self._inspections))
        if pending:
            joined = asyncio.gather(*pending, return_exceptions=True)
            while not joined.done():
                try:
                    await asyncio.shield(joined)
                except asyncio.CancelledError:
                    continue
        async with self._lock:
            pass  # any preparation/verification already using the DB has ended
