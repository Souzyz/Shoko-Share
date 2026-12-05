from __future__ import annotations

from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator


ERRORS = {
    "url": "Usa el enlace HTTPS de suscripción iCal de Brightspace.",
    "private": "El enlace debe apuntar a un servidor público de Brightspace.",
    "redirect": "Ese enlace redirige a otra página. Copia el enlace directo de suscripción iCal.",
    "timeout": "La actualización tardó demasiado. Conservé la última copia disponible.",
    "unavailable": "No pude actualizar la agenda. Conservé la última copia disponible.",
    "authentication": "Brightspace rechazó el enlace. Revisa o renueva la suscripción iCal.",
    "format": "La respuesta no es un calendario iCal compatible. Conservé la última copia disponible.",
    "limit": "El calendario supera los límites de lectura. Conservé la última copia disponible.",
    "unsupported": "El calendario incluye una recurrencia que no puedo representar todavía. Conservé la última copia disponible.",
    "dependency": "La lectura iCal no está instalada en esta versión de Shoko.",
    "changed": "La conexión cambió durante la actualización. Revisa su estado actual.",
    "storage": "No pude leer la agenda guardada de forma segura.",
    "disabled": "La agenda está desactivada en la configuración.",
}


class AgendaError(RuntimeError):
    def __init__(self, code: str):
        self.code = code if code in ERRORS else "unavailable"
        super().__init__(ERRORS[self.code])


class AgendaEvent(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    uid: str = Field(repr=False, max_length=1024)
    occurrence: str = Field(repr=False, max_length=100)
    title: str = Field(repr=False, max_length=240)
    location: str = Field(default="", repr=False, max_length=240)
    description: str = Field(default="", repr=False, max_length=2000)
    starts_at: datetime
    ends_at: datetime
    all_day: bool = False
    kind: Literal["event", "published_due"] = "event"

    @model_validator(mode="after")
    def validate_times(self):
        if any(value.tzinfo is None or value.utcoffset() is None for value in (self.starts_at, self.ends_at)):
            raise ValueError("Aware times required")
        if self.ends_at < self.starts_at:
            raise ValueError("Invalid interval")
        return self


class AgendaStored(BaseModel):
    """Always encrypted as a whole; never returned to the UI or an LLM."""
    model_config = ConfigDict(frozen=True, extra="forbid")
    feed_id: str | None = None
    url: SecretStr | None = Field(default=None, repr=False)
    events: tuple[AgendaEvent, ...] = Field(default=(), repr=False)
    last_sync: datetime | None = None
    last_attempt: datetime | None = None
    coverage_start: date | None = None
    coverage_end: date | None = None
    error_code: str | None = None


class AgendaDay(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    connected: bool
    version: int
    day: date
    timezone: str
    events: tuple[AgendaEvent, ...] = Field(default=(), repr=False)
    last_sync: datetime | None = None
    stale: bool = False
    error_code: str | None = None
    coverage_start: date | None = None
    coverage_end: date | None = None

    @property
    def summary(self) -> str:
        if not self.connected:
            return "Conecta las fechas publicadas por Brightspace."
        if self.last_sync is None:
            return "Todavía no hay una copia del calendario."
        if self.coverage_start is None or not self.coverage_start <= self.day < self.coverage_end:
            return "Este día está fuera del periodo guardado. Actualiza la agenda."
        count = len(self.events)
        return f"{count} fecha{'s' if count != 1 else ''} publicada{'s' if count != 1 else ''}" + (" · copia sin actualizar" if self.stale else "")
