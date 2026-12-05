"""Diario cifrado de tareas de Manos.

Guarda lo necesario para explicar qué ocurrió, comprobar tras una caída y
revertir cuando se pueda (movimientos, ediciones), sin credenciales ni
volcados innecesarios: sin capturas, sin texto de páginas, con salidas de
comandos recortadas y redactadas, y con el contenido original de archivos
editados solo cuando hace falta para revertir (acotado).

Cada fila va en un sobre cifrado ligado a sus columnas (dueño, id, estado y
versión): una fila cambiada de sitio o reproducida no se abre.
"""

from __future__ import annotations

import json
import secrets
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from asuna.hands.models import (
    StepRecord, StepStatus, TaskState, TERMINAL_STATES,
)
from asuna.security.crypto import DecryptionError, FieldCrypto
from asuna.security.redaction import Redactor
from asuna.storage.repos.hands import HandsRepo, StepRow, TaskRow
from asuna.storage.timefmt import from_utc_iso, to_utc_iso, utc_now

_MAX_TAIL = 2048
_REDACTOR = Redactor()


def redact_text(text: str, limit: int = _MAX_TAIL) -> str:
    """Recorta al final y redacta patrones de secretos conocidos por forma."""
    if not isinstance(text, str):
        return ""
    tail = text[-limit:] if len(text) > limit else text
    return _REDACTOR.redact(tail)


def new_task_id() -> str:
    return secrets.token_hex(16)


class JournalError(RuntimeError):
    """El diario no pudo leer o escribir de forma segura (sin contenido)."""


@dataclass(frozen=True, repr=False)
class TaskRecord:
    task_id: str
    session_id: str | None
    state: TaskState
    version: int
    created_at: datetime
    updated_at: datetime
    data: dict[str, Any] = field(repr=False)

    def __repr__(self) -> str:
        return f"TaskRecord({self.task_id[:8]}, {self.state.value}, v{self.version})"


class HandsJournal:
    def __init__(self, repo: HandsRepo, crypto: FieldCrypto, *, owner_id: str, clock=utc_now) -> None:
        self._repo = repo
        self._crypto = crypto
        self._owner = owner_id
        self._clock = clock
        self._step_versions: dict[tuple[str, int], int] = {}

    # --- sobres -------------------------------------------------------------
    def _seal(self, kind: str, ident: str, state: str, version: int, values: dict) -> bytes:
        envelope = {"field": kind, "owner": self._owner, "id": ident, "state": state,
                    "version": version, "values": values}
        return self._crypto.encrypt(json.dumps(envelope, ensure_ascii=False, default=str).encode("utf-8"))

    def _open(self, kind: str, ident: str, state: str, version: int, payload: bytes) -> dict:
        try:
            envelope = json.loads(self._crypto.decrypt(payload))
            if (envelope["field"] != kind or envelope["owner"] != self._owner
                    or envelope["id"] != ident or envelope["state"] != state
                    or envelope["version"] != version):
                raise ValueError
            values = envelope["values"]
            if not isinstance(values, dict):
                raise ValueError
            return values
        except (DecryptionError, KeyError, TypeError, ValueError):
            raise JournalError("No pude leer una entrada del diario de Manos de forma segura.") from None

    def _record(self, row: TaskRow) -> TaskRecord:
        data = self._open("hands_task", row.task_id, row.state, row.version, row.payload)
        return TaskRecord(row.task_id, row.session_id, TaskState(row.state), row.version,
                          from_utc_iso(row.created_at), from_utc_iso(row.updated_at), data)

    # --- tareas -------------------------------------------------------------
    def new_row(self, task_id: str, session_id: str | None, state: TaskState,
                data: dict[str, Any]) -> TaskRow:
        now = to_utc_iso(self._clock())
        return TaskRow(self._owner, task_id, session_id, state.value, 1, now, now,
                       self._seal("hands_task", task_id, state.value, 1, data))

    def record_of(self, row: TaskRow) -> TaskRecord:
        return self._record(row)

    async def create_task(self, task_id: str, session_id: str | None, state: TaskState,
                          data: dict[str, Any]) -> TaskRecord:
        row = self.new_row(task_id, session_id, state, data)
        if not await self._repo.create(row):
            raise JournalError("Ese identificador de tarea ya existe o fue usado.")
        return self._record(row)

    async def get(self, task_id: str) -> TaskRecord | None:
        row = await self._repo.get(self._owner, task_id)
        return None if row is None else self._record(row)

    async def update(self, record: TaskRecord, state: TaskState, data: dict[str, Any]) -> TaskRecord:
        version = record.version + 1
        row = TaskRow(self._owner, record.task_id, record.session_id, state.value, version,
                      to_utc_iso(record.created_at), to_utc_iso(self._clock()),
                      self._seal("hands_task", record.task_id, state.value, version, data))
        if not await self._repo.replace(row, record.version):
            raise JournalError("La tarea cambió mientras la actualizaba.")
        return self._record(row)

    async def by_states(self, states: tuple[TaskState, ...]) -> list[TaskRecord]:
        rows = await self._repo.by_states(self._owner, tuple(s.value for s in states))
        out = []
        for row in rows:
            try:
                out.append(self._record(row))
            except JournalError:
                continue  # una fila ilegible no bloquea a las demás
        return out

    async def latest(self, session_id: str | None, limit: int = 5) -> list[TaskRecord]:
        out = []
        for row in await self._repo.latest(self._owner, session_id, limit):
            try:
                out.append(self._record(row))
            except JournalError:
                continue
        return out

    # --- pasos ---------------------------------------------------------------
    async def put_step(self, task_id: str, step: StepRecord) -> None:
        key = (task_id, step.seq)
        previous = self._step_versions.get(key)
        version = 1 if previous is None else previous + 1
        values = step.model_dump(mode="json")
        row = StepRow(self._owner, task_id, step.seq, step.status.value, version,
                      self._seal("hands_step", f"{task_id}:{step.seq}", step.status.value, version, values))
        if not await self._repo.put_step(row, previous):
            raise JournalError("El paso cambió mientras lo registraba.")
        self._step_versions[key] = version

    async def steps(self, task_id: str) -> list[StepRecord]:
        out = []
        for row in await self._repo.steps(self._owner, task_id):
            values = self._open("hands_step", f"{task_id}:{row.seq}", row.status, row.version, row.payload)
            self._step_versions[(task_id, row.seq)] = row.version
            out.append(StepRecord.model_validate(values))
        return out

    def forget_versions(self, task_id: str) -> None:
        for key in [k for k in self._step_versions if k[0] == task_id]:
            del self._step_versions[key]

    async def purge(self, retention_days: int) -> int:
        cutoff = to_utc_iso(self._clock() - timedelta(days=retention_days))
        return await self._repo.purge_before(self._owner, cutoff,
                                             tuple(s.value for s in TERMINAL_STATES))


def step_counts(steps: list[StepRecord]) -> dict[str, int]:
    counts = {"verified": 0, "uncertain": 0, "failed": 0, "blocked": 0}
    for s in steps:
        if s.status is StepStatus.VERIFIED:
            counts["verified"] += 1
        elif s.status is StepStatus.UNCERTAIN:
            counts["uncertain"] += 1
        elif s.status is StepStatus.FAILED:
            counts["failed"] += 1
        elif s.status is StepStatus.BLOCKED:
            counts["blocked"] += 1
    return counts
