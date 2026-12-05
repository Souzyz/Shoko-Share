"""Contrato de notificaciones (Bloque 3B).

Semántica HONESTA de entrega (decisión 3 del usuario): un resultado exitoso del
adapter demuestra únicamente que el backend del sistema ACEPTÓ la solicitud
de notificación (`accepted_by_backend`). No demuestra que apareció
físicamente, ni que el usuario la vio, leyó o actuó. Ningún texto visible puede
afirmar más que eso.

Idempotencia (decisión 4): cada intento lleva un `occurrence_id` ESTABLE
(recordatorio + ocurrencia). Cuando el backend lo permite (tag/group en
Windows), una repetición SUSTITUYE la notificación anterior en lugar de
crear otra: la entrega es al-menos-una-vez y el ID estable minimiza el
duplicado visible. Jamás se sacrifica una notificación en silencio
fingiendo exactly-once.

Privacidad (decisión 2): el cuerpo lo decide quien construye la vista
según `notifications.show_content`; los adapters no descifran nada y no
registran contenido en logs ni excepciones.
"""

from __future__ import annotations

import enum
from abc import ABC, abstractmethod

from pydantic import BaseModel, ConfigDict, Field


class NotificationErrorKind(str, enum.Enum):
    TIMEOUT = "timeout"
    BACKEND_UNAVAILABLE = "backend_unavailable"
    BACKEND_ERROR = "backend_error"


class NotificationView(BaseModel):
    """Lo único que un adapter ve. El repr oculta el cuerpo (puede llevar
    contenido descifrado cuando show_content=true)."""

    model_config = ConfigDict(frozen=True)

    title: str = Field(min_length=1)
    body: str = Field(min_length=1)
    reminder_id: str = Field(min_length=1)
    occurrence_id: str = Field(min_length=1)  # estable por ocurrencia

    def __repr__(self) -> str:
        return (
            f"NotificationView(reminder_id={self.reminder_id!r}, "
            f"occurrence_id={self.occurrence_id!r})"
        )

    def __str__(self) -> str:
        return self.__repr__()


class DeliveryOutcome(BaseModel):
    """Resultado tipado del adapter. `accepted_by_backend=True` significa
    exactamente eso y nada más. Sin texto libre."""

    model_config = ConfigDict(frozen=True)

    accepted_by_backend: bool
    error_kind: NotificationErrorKind | None = None


class NotificationAdapter(ABC):
    """Contrato inyectable. Sin reintentos propios: el scheduler decide."""

    @property
    @abstractmethod
    def name(self) -> str:
        """Identificador estable del backend (p. ej. `fake`, `toast`)."""

    @abstractmethod
    async def notify(self, view: NotificationView) -> DeliveryOutcome:
        """Solicita la notificación. Jamás lanza por fallas del backend:
        devuelve un resultado tipado. La cancelación sí se propaga."""

    async def close(self) -> None:
        """Idempotente; no-op por defecto."""
        return None
