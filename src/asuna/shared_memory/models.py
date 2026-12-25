"""Contratos de la memoria compartida. Ningún `repr` enseña contenido."""

from __future__ import annotations

import enum
import json
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from asuna.core.memory.models import MAX_CONTENT_CHARS, MemoryClass, Sensitivity

# Una foto, un PDF o una nota de voz. El mismo tope que ya usan la Mac y el iPhone.
MAX_FILE_BYTES = 100 << 20
# La lista de tareas trae el texto de sus PDF; lo demás pesa unos cuantos KB.
MAX_BODY_CHARS = 8 << 20
MAX_BATCH = 200


class DeviceKind(str, enum.Enum):
    IPHONE = "iphone"
    MAC = "mac"
    PC = "pc"
    FAROL = "farol"

    @property
    def shares(self) -> bool:
        """El farol pregunta y platica, pero no guarda copia de nada."""
        return self is not DeviceKind.FAROL

    @property
    def sees_private(self) -> bool:
        """Solo la PC, donde ya vivían, copia los recuerdos privados completos."""
        return self is DeviceKind.PC

    @property
    def is_app(self) -> bool:
        return self in (DeviceKind.IPHONE, DeviceKind.MAC)


class Kind(str, enum.Enum):
    """Lo que se comparte. Lo que no está aquí no entra: ni las pláticas con otras
    personas, ni el audio de las clases, ni claves o sesiones."""

    KEEPSAKE = "keepsake"
    EXPENSE = "expense"
    LIMIT = "limit"
    HOMEWORK = "homework"
    ADDED = "added"
    COURSE = "course"
    CHANGE = "change"
    DECK = "deck"
    CHAPTER = "chapter"
    LESSON = "lesson"
    MISS = "miss"
    # Quién contestó cada mensaje, por día y por lugar. Solo cuentas.
    ANSWERS = "answers"
    # Lo que platicó con Shoko en un aparato, por día. Lo que cita chats de otras
    # personas se queda donde está.
    TALK = "talk"
    # Los exámenes que apuntó en la Mac.
    EXAMS = "exams"
    PLAN = "plan"
    SCHOOL = "school"
    PHONE = "phone"
    # Lo que se le pidió recordar. Es lo único que también escribe el servidor.
    FACT = "fact"
    # Las clases y entregas de estos días, ya con cambios y hora de salir.
    WEEK = "week"
    # Si trae puestas las gafas.
    WEAR = "wear"

    @property
    def can_be_gone(self) -> bool:
        return self in GONE_KINDS


# Lo que se borra por id. Lo demás cambia, pero no se borra.
GONE_KINDS = frozenset(
    {Kind.KEEPSAKE, Kind.EXPENSE, Kind.DECK, Kind.LESSON, Kind.MISS, Kind.FACT})


class SharedMemoryError(RuntimeError):
    """Error de la memoria compartida. Jamás lleva contenido."""


class RefusedError(SharedMemoryError):
    """Eso no se guarda aquí."""


class NoRoomError(SharedMemoryError):
    """Queda poco espacio en el disco."""


class DamagedFileError(SharedMemoryError):
    """El archivo guardado no está completo o no es el que dice ser."""


@dataclass(frozen=True)
class FileRef:
    """El archivo de una cosa: la huella de su contenido, su tipo y su tamaño."""

    sha256: str
    suffix: str
    size: int

    def __repr__(self) -> str:
        return f"FileRef({self.suffix}, {self.size})"


@dataclass(frozen=True)
class Thing:
    kind: Kind
    id: str = field(repr=False)
    # El JSON tal como lo escribió el aparato: se guarda y se devuelve igual.
    body: str = field(repr=False)
    file: FileRef | None = None


@dataclass(frozen=True)
class SharedThing(Thing):
    rev: int = 0
    device_id: str = ""
    changed_at: datetime | None = None
    print: bytes = field(default=b"", repr=False)


class Fact(BaseModel):
    """Un «recuerda que…»."""

    model_config = ConfigDict(frozen=True, extra="ignore", populate_by_name=True,
                              hide_input_in_errors=True)

    id: uuid.UUID
    # `None`: va velado, porque es privado y ese aparato no lo guarda.
    text: str | None = Field(default=None, repr=False)
    # Milisegundos, como los escribe la app.
    date: int
    changed_at: int = Field(alias="changedAt")
    memory_class: MemoryClass | None = Field(default=None, alias="class")
    sensitivity: Sensitivity | None = None
    # Se dijo en el iPhone o en la Mac: aunque sea privado, los dos lo guardan completo.
    in_apps: bool = Field(default=False, alias="inApps")

    @property
    def fits_memory(self) -> bool:
        return self.text is not None and 0 < len(self.text.strip()) <= MAX_CONTENT_CHARS

    @property
    def is_private(self) -> bool:
        return self.sensitivity in (Sensitivity.PRIVATE, Sensitivity.HIGHLY_SENSITIVE)

    def body(self) -> str:
        """El mismo JSON que escribe la app: llaves en orden y sin espacios."""
        return dump({
            "changedAt": self.changed_at,
            "class": None if self.memory_class is None else self.memory_class.value,
            "date": self.date,
            "id": wire_id(self.id),
            "inApps": self.in_apps or None,
            "sensitivity": None if self.sensitivity is None else self.sensitivity.value,
            "text": self.text,
        })

    @staticmethod
    def read(body: str) -> Fact:
        try:
            return Fact.model_validate_json(body)
        except ValidationError:
            raise RefusedError("Ese recuerdo no viene completo.") from None


def dump(value: dict) -> str:
    """Sin las llaves vacías, igual que `JSONEncoder` en Swift."""
    return json.dumps({k: v for k, v in value.items() if v is not None},
                      ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def wire_id(value: uuid.UUID) -> str:
    """Como los escribe Swift."""
    return str(value).upper()


def outer_id(kind: Kind, inner: str) -> str:
    """El id como lo espera el aparato."""
    return wire_id(uuid.UUID(hex=inner)) if kind.can_be_gone else inner


def clean_id(kind: Kind, raw: str) -> str:
    """Lo que se puede borrar lleva un UUID, y Swift y Python lo escriben distinto:
    aquí queda de una sola forma. Lo demás se respeta tal cual."""
    if kind.can_be_gone:
        return gone_id(raw)
    if not 0 < len(raw) <= 500:
        raise RefusedError("Ese id no sirve.")
    return raw


def gone_id(raw: str) -> str:
    try:
        return uuid.UUID(raw).hex
    except ValueError:
        raise RefusedError("Ese id no sirve.") from None


def to_millis(moment: datetime) -> int:
    return round(moment.timestamp() * 1000)


def from_millis(value: int) -> datetime:
    try:
        return datetime.fromtimestamp(value / 1000, timezone.utc)
    except (ValueError, OverflowError, OSError):
        raise RefusedError("Esa fecha no sirve.") from None


def says_private(value: object) -> bool:
    """¿Trae algo marcado como privado, a cualquier profundidad?"""
    if isinstance(value, dict):
        return value.get("isPrivate") is True or any(says_private(v) for v in value.values())
    return isinstance(value, list) and any(says_private(v) for v in value)


def check_body(kind: Kind, body: str) -> None:
    """Última puerta: lo privado no debió salir del iPhone, pero si llega no entra."""
    if len(body) > MAX_BODY_CHARS:
        raise RefusedError("Eso pesa demasiado.")
    try:
        value = json.loads(body)
    except (ValueError, RecursionError):
        raise RefusedError("Eso no se entiende.") from None
    if not isinstance(value, dict):
        raise RefusedError("Eso no se entiende.")
    if says_private(value):
        raise RefusedError("Eso es privado y no sale de donde está.")
    if kind is Kind.FACT and Fact.read(body).text is None:
        raise RefusedError("Un recuerdo velado no se guarda: no trae lo que dice.")
