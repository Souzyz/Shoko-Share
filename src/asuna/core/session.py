"""Sesión persistente de conversación sobre `session_state` (§B core/session).

Guarda lo mínimo para sobrevivir un reinicio: últimos turnos y un resumen
compacto opcional. Reglas del Bloque 2E:

- Solo turnos `user` y `assistant`. Los mensajes de sistema no son turnos y
  se rechazan por rol. Esta capa NO conoce el contenido del bloque de
  Persona (ni importa el paquete `persona/`): la garantía de que el bloque
  de sistema jamás se persista como turno la da la capa de conversación,
  que solo entrega aquí el texto del usuario y el de la respuesta.
- El resumen lo entrega siempre quien llama; este módulo no genera
  resúmenes con LLM.
- Sin credenciales ni secretos conocidos: el contenido pasa por la guarda
  de `security.redaction.contains_secret_material`.
- El contenido de turnos y resúmenes jamás se registra en logs; solo
  eventos (session_id, conteos).
- Los datos se serializan a JSON estable (claves con orden fijo) y los
  timestamps se guardan en UTC. Datos corruptos en la base producen
  `CorruptSessionError`, nunca comportamiento raro silencioso.
- Los appends son ATÓMICOS en la capa de storage (una transacción en el
  hilo dedicado de `Database`): dos instancias distintas de este servicio
  escribiendo sobre el mismo `session_id` no se pierden actualizaciones, y
  una excepción jamás persiste medio intercambio. El `asyncio.Lock` local
  solo ordena las operaciones dentro de una misma instancia y se libera
  también ante excepción.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from asuna.config.settings import SessionSettings
from asuna.security.redaction import contains_secret_material
from asuna.storage.db import DatabaseClosedError
from asuna.storage.repos.session_state import SessionStateRepo, SessionStateRow
from asuna.storage.timefmt import from_utc_iso, to_utc_iso, utc_now

logger = logging.getLogger(__name__)


class SessionError(RuntimeError):
    """Error de dominio de la sesión persistente."""


class InvalidTurnError(SessionError):
    """Turno o resumen inválido: rol, contenido, tamaño o secretos."""


class CorruptSessionError(SessionError):
    """Los datos almacenados de la sesión no tienen la forma esperada."""


class SessionPersistenceError(SessionError):
    """Falla operativa del almacenamiento (SQLite/conexión) al escribir la
    sesión. El mensaje nunca incluye contenido privado."""


class SessionTurn(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    role: Literal["user", "assistant"]
    content: str = Field(min_length=1)
    at: datetime

    @field_validator("at")
    @classmethod
    def _at_must_be_aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None:
            raise ValueError("at debe tener zona horaria (UTC)")
        return value


class SessionSnapshot(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    session_id: str
    summary: str = ""
    turns: tuple[SessionTurn, ...] = ()
    updated_at: datetime


def _turn_to_json(turn: SessionTurn) -> dict[str, Any]:
    # Orden de claves fijo: serialización JSON estable.
    return {
        "role": turn.role,
        "content": turn.content,
        "at": to_utc_iso(turn.at),
    }


def _turn_from_json(data: dict[str, Any]) -> SessionTurn:
    return SessionTurn(
        role=data["role"],
        content=data["content"],
        at=from_utc_iso(data["at"]),
    )


def _row_to_snapshot(row: SessionStateRow) -> SessionSnapshot:
    try:
        turns = tuple(_turn_from_json(item) for item in row.recent_turns)
    except (KeyError, TypeError, ValueError, ValidationError) as error:
        raise CorruptSessionError(
            f"La sesión {row.session_id!r} tiene turnos almacenados con una "
            "forma inesperada; no se puede restaurar."
        ) from error
    return SessionSnapshot(
        session_id=row.session_id,
        summary=row.summary,
        turns=turns,
        updated_at=row.updated_at,
    )


class SessionService:
    def __init__(
        self,
        repo: SessionStateRepo,
        session: SessionSettings | None = None,
        known_secrets: tuple[str, ...] = (),
    ) -> None:
        self._repo = repo
        self._settings = session if session is not None else SessionSettings()
        self._known_secrets = known_secrets
        # Serializa leer→modificar→guardar entre appends concurrentes.
        self._lock = asyncio.Lock()

    async def load(self, session_id: str) -> SessionSnapshot:
        """Carga la sesión; si no existe, devuelve una vacía (sin persistir)."""
        try:
            row = await self._repo.get(session_id)
        except (ValueError, TypeError) as error:  # JSON ilegible en la base
            raise CorruptSessionError(
                f"La sesión {session_id!r} no se puede leer de la base."
            ) from error
        if row is None:
            return SessionSnapshot(session_id=session_id, updated_at=utc_now())
        return _row_to_snapshot(row)

    def validate_turn_text(self, content: str) -> str:
        """Valida un texto de turno SIN escribir nada: vacío, tamaño máximo
        y secretos. Para validación temprana antes de llamar al proveedor."""
        return self._validate_text(
            content, "El turno", self._settings.max_turn_chars
        )

    def _validate_text(self, text: str, what: str, max_chars: int) -> str:
        cleaned = text.strip()
        if not cleaned:
            raise InvalidTurnError(f"{what} está vacío.")
        if len(cleaned) > max_chars:
            raise InvalidTurnError(
                f"{what} excede el máximo de {max_chars} caracteres "
                f"({len(cleaned)})."
            )
        if contains_secret_material(cleaned, self._known_secrets):
            raise InvalidTurnError(
                f"{what} parece incluir credenciales o material secreto; "
                "la sesión no guarda secretos."
            )
        return cleaned

    async def append_turn(
        self,
        session_id: str,
        role: str,
        content: str,
        at: datetime | None = None,
    ) -> SessionSnapshot:
        if role not in ("user", "assistant"):
            raise InvalidTurnError(
                f"Rol inválido: {role!r}. Solo se guardan turnos user y "
                "assistant; los mensajes de sistema no son turnos."
            )
        cleaned = self._validate_text(
            content, "El turno", self._settings.max_turn_chars
        )
        moment = at if at is not None else utc_now()
        if moment.tzinfo is None:
            raise InvalidTurnError("at debe tener zona horaria (UTC).")

        turn = SessionTurn(role=role, content=cleaned, at=moment)
        updated = await self._append_atomic(session_id, [turn], moment)
        logger.debug(
            "Turno %s agregado a la sesión %s (turnos=%d)",
            role,
            session_id,
            len(updated.turns),
        )
        return updated

    async def append_exchange(
        self,
        session_id: str,
        user_text: str,
        assistant_text: str,
        at: datetime | None = None,
    ) -> SessionSnapshot:
        """Guarda el par usuario→asistente como UNA unidad lógica: ambos
        turnos se validan antes de escribir y se persisten en una sola
        operación atómica; una excepción no deja media conversación."""
        user_clean = self._validate_text(
            user_text, "El turno", self._settings.max_turn_chars
        )
        assistant_clean = self._validate_text(
            assistant_text, "El turno", self._settings.max_turn_chars
        )
        moment = at if at is not None else utc_now()
        if moment.tzinfo is None:
            raise InvalidTurnError("at debe tener zona horaria (UTC).")
        turns = [
            SessionTurn(role="user", content=user_clean, at=moment),
            SessionTurn(role="assistant", content=assistant_clean, at=moment),
        ]
        updated = await self._append_atomic(session_id, turns, moment)
        logger.debug(
            "Intercambio agregado a la sesión %s (turnos=%d)",
            session_id,
            len(updated.turns),
        )
        return updated

    async def _append_atomic(
        self,
        session_id: str,
        turns: list[SessionTurn],
        moment: datetime,
    ) -> SessionSnapshot:
        payload = [_turn_to_json(turn) for turn in turns]
        async with self._lock:
            try:
                row = await self._repo.append_turns(
                    session_id,
                    payload,
                    max_recent=self._settings.max_recent_turns,
                    updated_at=moment,
                )
            except asyncio.CancelledError:
                # La cancelación jamás se convierte en error de persistencia.
                raise
            except (ValueError, TypeError) as error:
                raise CorruptSessionError(
                    f"La sesión {session_id!r} tiene datos almacenados con "
                    "una forma inesperada; no se pudo anexar."
                ) from error
            except (sqlite3.Error, OSError, DatabaseClosedError) as error:
                # Falla operativa del storage: tipada y sin contenido. Un
                # RuntimeError arbitrario (bug de programación) NO se
                # convierte: se propaga intacto.
                raise SessionPersistenceError(
                    f"No se pudo escribir la sesión {session_id!r}: "
                    f"{type(error).__name__}. El intercambio no se guardó."
                ) from error
        return _row_to_snapshot(row)

    async def update_summary(
        self,
        session_id: str,
        summary: str,
        at: datetime | None = None,
    ) -> SessionSnapshot:
        """Guarda el resumen ENTREGADO por quien llama (nunca generado aquí).
        Una cadena vacía limpia el resumen."""
        cleaned = summary.strip()
        if cleaned:
            cleaned = self._validate_text(
                cleaned, "El resumen", self._settings.max_summary_chars
            )
        moment = at if at is not None else utc_now()
        if moment.tzinfo is None:
            raise InvalidTurnError("at debe tener zona horaria (UTC).")
        async with self._lock:
            # Atómico en storage: solo summary y updated_at; los turnos no
            # se leen ni se reescriben (un append concurrente no se pierde).
            await self._repo.update_summary(session_id, cleaned, moment)
        logger.debug("Resumen de la sesión %s actualizado", session_id)
        return await self.load(session_id)

    async def clear(self, session_id: str) -> bool:
        """Borra la sesión completa, explícitamente."""
        deleted = await self._repo.delete(session_id)
        logger.debug("Sesión %s limpiada (existía=%s)", session_id, deleted)
        return deleted

    async def list_sessions(self, limit: int = 200):
        """Metadatos seguros de las sesiones (id, creación, actividad, número de
        turnos): jamás contenido. Para listar y titular en la interfaz."""
        return await self._repo.list_sessions(limit=limit)

    async def create_session(
        self, session_id: str, at: datetime | None = None
    ) -> bool:
        """Crea una sesión vacía visible de inmediato en el listado. Idempotente
        (True solo si insertó). El título estable se ancla a `created_at`."""
        moment = at if at is not None else utc_now()
        if moment.tzinfo is None:
            raise InvalidTurnError("at debe tener zona horaria (UTC).")
        return await self._repo.create_empty(session_id, moment)
