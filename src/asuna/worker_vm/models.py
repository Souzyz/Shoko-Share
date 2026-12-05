"""Only copied UTF-8 notes are accepted; there is deliberately no command API."""
from dataclasses import dataclass, field
import hashlib
import json
import re
from uuid import uuid4


class WorkerError(RuntimeError):
    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)


@dataclass(frozen=True)
class NoteCopy:
    name: str
    text: str = field(repr=False)

    def __post_init__(self):
        if (not isinstance(self.name, str) or len(self.name) > 120
                or not self.name.strip() or self.name in (".", "..")
                or any(char in self.name for char in '/\\\x00\r\n')
                or any(ord(char) < 32 for char in self.name)
                or not self.name.lower().endswith((".txt", ".md"))):
            raise WorkerError("invalid_note", "Usa un nombre de apunte .txt o .md sin rutas.")
        if not isinstance(self.text, str) or not self.text.strip() or "\x00" in self.text:
            raise WorkerError("invalid_note", "El apunte debe contener texto UTF-8.")
        try:
            self.text.encode("utf-8")
            self.name.encode("utf-8")
        except UnicodeError as exc:
            raise WorkerError("invalid_note", "El apunte contiene caracteres inválidos.") from exc


@dataclass(frozen=True)
class NotesJob:
    notes: tuple[NoteCopy, ...] = field(repr=False)
    job_id: str = field(default_factory=lambda: uuid4().hex)

    def __post_init__(self):
        if not isinstance(self.job_id, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", self.job_id):
            raise WorkerError("invalid_job", "Identificador de trabajo inválido.")
        if not isinstance(self.notes, tuple) or not self.notes or not all(isinstance(x, NoteCopy) for x in self.notes):
            raise WorkerError("invalid_job", "Elige al menos un apunte copiado.")
        names = [x.name.casefold() for x in self.notes]
        if len(set(names)) != len(names):
            raise WorkerError("invalid_job", "Los nombres de los apuntes deben ser distintos.")

    def payload(self) -> dict:
        return {"protocol": 1, "job_id": self.job_id, "task": "notes_report",
                "notes": [{"name": item.name, "text": item.text} for item in self.notes]}

    @property
    def digest(self) -> str:
        return hashlib.sha256(json.dumps(self.payload(), sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class WorkerReport:
    job_id: str
    input_sha256: str
    markdown: str = field(repr=False)
    documents: tuple[dict, ...] = field(repr=False)
    checks: dict
    elapsed_seconds: float
