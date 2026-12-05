"""Contratos de dominio de recordatorios (Bloque 3B).

Reglas:
- El contenido del recordatorio existe en claro SOLO en memoria; el
  almacenamiento transporta exclusivamente ciphertext (Fernet vía
  `security/FieldCrypto`). Ningún modelo de este módulo viaja a logs con
  contenido: los `repr` de los objetos que transportan contenido lo
  ocultan.
- La evidencia de herramienta (`ToolEvidence`) es estructurada: solo
  identificadores tipados, sin texto libre. `status="ok"` permite afirmar
  EXACTAMENTE la operación de `action_kind`, nada más.
- Semántica honesta de entrega: `NOTIFICATION_SUBMITTED` (y el estado
  `DELIVERED` que lo acompaña) significa que el backend de notificaciones
  aceptó la solicitud. No demuestra que la notificación apareció, ni que
  el usuario la vio, leyó o actuó.
"""

from __future__ import annotations

import enum
from datetime import date, datetime, time
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

# Alineado con el límite del asunto del ScopeGuard.
MAX_REMINDER_CONTENT_CHARS = 240

_TIME_LOCAL_PATTERN = r"^([01]\d|2[0-3]):[0-5]\d$"


class ReminderError(RuntimeError):
    """Error de dominio de recordatorios. Jamás transporta contenido."""


class ReminderNotFoundError(ReminderError):
    """El recordatorio no existe."""


class InvalidTransitionError(ReminderError):
    """La transición de estado solicitada no está permitida."""


class DuplicateSubmissionError(ReminderError):
    """Ya existe una aceptación registrada para esa ocurrencia (índice
    único de deduplicación)."""


class ReminderStatus(str, enum.Enum):
    SCHEDULED = "scheduled"
    CLAIMED = "claimed"
    # El backend aceptó la solicitud de notificación (semántica honesta).
    DELIVERED = "delivered"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    FAILED = "failed"


class ReminderEventKind(str, enum.Enum):
    PROPOSED = "proposed"
    CONFIRMED = "confirmed"
    REJECTED = "rejected"
    EXPIRED_CONFIRMATION = "expired_confirmation"
    EDITED = "edited"
    CANCELLED = "cancelled"
    CLAIMED = "claimed"
    LEASE_RECOVERED = "lease_recovered"
    NOTIFICATION_SUBMITTED = "notification_submitted"
    DUPLICATE_SUPPRESSED = "duplicate_suppressed"
    DELIVERY_FAILED = "delivery_failed"
    COMPLETED = "completed"
    SNOOZED = "snoozed"
    MISSED_SKIPPED = "missed_skipped"


class DeliveryOutcome(str, enum.Enum):
    """Desenlace del ÚLTIMO intento de aviso registrado (C9, enum cerrado).

    - ACEPTADO: el evento de entrega más reciente es `notification_submitted`
      — el backend ACEPTÓ la solicitud; jamás demuestra que la notificación
      apareció ni que el usuario la vio (semántica honesta de la migración 0004).
    - NO_ACEPTADO: el más reciente es `delivery_failed` — el último intento no
      fue aceptado, aunque exista un reintento futuro programado.
    - SIN_EVENTOS: aún no hay ningún intento registrado.
    """

    ACEPTADO = "aceptado"
    NO_ACEPTADO = "no_aceptado"
    SIN_EVENTOS = "sin_eventos"


class RecurrenceKind(str, enum.Enum):
    ONCE = "once"
    DAILY = "daily"
    # weekly cubre "días específicos de la semana" y "semanal" (un día).
    WEEKLY = "weekly"
    MONTHLY = "monthly"
    INTERVAL = "interval"


class MonthlyPolicy(str, enum.Enum):
    # Default: el día 31 en un mes corto se recorre al último día real.
    CLAMP_LAST_DAY = "clamp_last_day"
    SKIP_MONTH = "skip_month"


class Recurrence(BaseModel):
    """Regla de recurrencia validada por tipo. `days_of_week`: 0=lunes …
    6=domingo. `until_utc` agota la serie de forma determinista."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: RecurrenceKind
    time_local: str | None = Field(default=None, pattern=_TIME_LOCAL_PATTERN)
    days_of_week: tuple[int, ...] = ()
    day_of_month: int | None = Field(default=None, ge=1, le=31)
    monthly_policy: MonthlyPolicy | None = None
    interval_seconds: int | None = Field(default=None, ge=60)
    until_utc: datetime | None = None

    @field_validator("days_of_week")
    @classmethod
    def _valid_weekdays(cls, value: tuple[int, ...]) -> tuple[int, ...]:
        if any(day < 0 or day > 6 for day in value):
            raise ValueError("days_of_week debe contener valores 0..6")
        if len(set(value)) != len(value):
            raise ValueError("days_of_week no admite días repetidos")
        return tuple(sorted(value))

    @field_validator("until_utc")
    @classmethod
    def _until_aware(cls, value: datetime | None) -> datetime | None:
        if value is not None and value.tzinfo is None:
            raise ValueError("until_utc debe tener zona horaria (UTC)")
        return value

    @model_validator(mode="after")
    def _per_kind_invariants(self) -> "Recurrence":
        kind = self.kind
        if kind is RecurrenceKind.ONCE:
            if self.days_of_week or self.day_of_month or self.interval_seconds:
                raise ValueError("once no admite campos de recurrencia")
        elif kind is RecurrenceKind.DAILY:
            if self.time_local is None:
                raise ValueError("daily requiere time_local")
        elif kind is RecurrenceKind.WEEKLY:
            if self.time_local is None or not self.days_of_week:
                raise ValueError("weekly requiere time_local y days_of_week")
        elif kind is RecurrenceKind.MONTHLY:
            if (
                self.time_local is None
                or self.day_of_month is None
                or self.monthly_policy is None
            ):
                raise ValueError(
                    "monthly requiere time_local, day_of_month y una "
                    "monthly_policy explícita"
                )
        elif kind is RecurrenceKind.INTERVAL:
            if self.interval_seconds is None:
                raise ValueError("interval requiere interval_seconds")
        return self


class StructuredReminderInput(BaseModel):
    """Entrada ESTRUCTURADA de un recordatorio (formulario Desktop determinista).

    Validada por tipo, igual que `Recurrence`, pero con contenido y horario de
    pared local (fecha/hora ingenuas): el servicio la normaliza a un
    `ParsedReminder` y confluye con la ruta textual en `_evaluate`/`_preview_lines`
    (jamás se fabrica una frase para el parser). El `repr` oculta el contenido.

    `monthly_policy` NO se transporta: la evaluación usa el default auditado
    `CLAMP_LAST_DAY` (idéntico a la ruta textual)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    content: str = Field(min_length=1, max_length=MAX_REMINDER_CONTENT_CHARS)
    kind: RecurrenceKind
    date_local: date | None = None
    time_local: time | None = None
    days_of_week: tuple[int, ...] = ()
    day_of_month: int | None = Field(default=None, ge=1, le=31)
    interval_seconds: int | None = Field(default=None, ge=60)

    @field_validator("days_of_week")
    @classmethod
    def _valid_weekdays(cls, value: tuple[int, ...]) -> tuple[int, ...]:
        if any(day < 0 or day > 6 for day in value):
            raise ValueError("days_of_week debe contener valores 0..6")
        if len(set(value)) != len(value):
            raise ValueError("days_of_week no admite días repetidos")
        return tuple(sorted(value))

    @model_validator(mode="after")
    def _per_kind_invariants(self) -> "StructuredReminderInput":
        kind = self.kind
        if kind is RecurrenceKind.ONCE:
            if self.date_local is None or self.time_local is None:
                raise ValueError("once requiere fecha y hora")
        elif kind is RecurrenceKind.DAILY:
            if self.time_local is None:
                raise ValueError("daily requiere hora")
        elif kind is RecurrenceKind.WEEKLY:
            if self.time_local is None or not self.days_of_week:
                raise ValueError("weekly requiere hora y días")
        elif kind is RecurrenceKind.MONTHLY:
            if self.time_local is None or self.day_of_month is None:
                raise ValueError("monthly requiere hora y día del mes")
        elif kind is RecurrenceKind.INTERVAL:
            if self.interval_seconds is None:
                raise ValueError("interval requiere interval_seconds")
        return self

    def __repr__(self) -> str:  # sin contenido
        return f"StructuredReminderInput(kind={self.kind.value!r})"

    def __str__(self) -> str:
        return self.__repr__()


class ReminderActionKind(str, enum.Enum):
    REMINDER_CREATED = "reminder_created"
    REMINDER_EDITED = "reminder_edited"
    REMINDER_CANCELLED = "reminder_cancelled"
    REMINDER_COMPLETED = "reminder_completed"
    REMINDER_SNOOZED = "reminder_snoozed"
    REMINDER_NOTIFICATION_SUBMITTED = "reminder_notification_submitted"


class ToolEvidence(BaseModel):
    """Evidencia estructurada devuelta por un servicio real del núcleo.

    Sin texto libre: identificadores y estado tipado. `status="ok"` solo
    autoriza afirmar la operación exacta de `action_kind`; jamás amplía la
    evidencia ("ya la viste" no existe)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    action_kind: ReminderActionKind
    action_id: str = Field(min_length=1)
    status: Literal["ok", "failed"]
    occurred_at: datetime

    @field_validator("occurred_at")
    @classmethod
    def _aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None:
            raise ValueError("occurred_at debe tener zona horaria (UTC)")
        return value
