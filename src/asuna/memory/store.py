"""Memoria working de ASUNA (nivel inmediato, TTL configurable, hoy 36 h).

Alcance del Bloque 2D, deliberadamente estrecho:
- Este servicio SOLO crea registros de nivel `working`. No crea, promueve ni
  convierte recuerdos daily o durable (eso llega en Memoria plena, con
  propuestas y aprobación del usuario).
- Ningún LLM decide qué se recuerda: quien llama decide explícitamente.
- Nunca se guardan credenciales ni secretos: el contenido pasa por la guarda
  de `security.redaction.contains_secret_material` y se rechaza si contiene
  material secreto, conocido o por forma.
- El contenido de los recuerdos jamás se registra en logs; solo eventos
  (categoría, id, conteos).
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta

from asuna.config.settings import MemorySettings
from asuna.security.redaction import contains_secret_material
from asuna.storage.repos.memory_records import MemoryRecordRow, MemoryRecordsRepo
from asuna.storage.timefmt import utc_now

logger = logging.getLogger(__name__)

# Prefijo interno de las claves de idempotencia de este servicio: evita
# colisiones con claves de otros orígenes que compartan origin_ref.
WORKING_IDEMPOTENCY_PREFIX = "working:"


class WorkingMemoryError(RuntimeError):
    """Error de dominio de la memoria working."""


class InvalidMemoryContentError(WorkingMemoryError):
    """Contenido vacío, demasiado grande o con material secreto."""


def _require_aware(moment: datetime, what: str) -> datetime:
    if moment.tzinfo is None:
        raise InvalidMemoryContentError(
            f"{what} debe tener zona horaria; los datetime ingenuos se rechazan."
        )
    return moment


class WorkingMemoryService:
    def __init__(
        self,
        repo: MemoryRecordsRepo,
        ttl_hours: int,
        memory: MemorySettings | None = None,
        max_content_chars: int | None = None,
        known_secrets: tuple[str, ...] = (),
    ) -> None:
        """El límite de contenido viene de la configuración (`memory`);
        `max_content_chars` es una inyección explícita SOLO para pruebas."""
        if ttl_hours <= 0:
            raise ValueError("ttl_hours debe ser positivo")
        if max_content_chars is None:
            max_content_chars = (
                memory if memory is not None else MemorySettings()
            ).max_working_content_chars
        if max_content_chars <= 0:
            raise ValueError("max_content_chars debe ser positivo")
        self._repo = repo
        self._ttl = timedelta(hours=ttl_hours)
        self._max_content_chars = max_content_chars
        self._known_secrets = known_secrets

    @staticmethod
    def _namespaced(key: str) -> str:
        """Antepone el namespace `working:` sin duplicarlo si ya viene."""
        if key.startswith(WORKING_IDEMPOTENCY_PREFIX):
            return key
        return WORKING_IDEMPOTENCY_PREFIX + key

    async def remember(
        self,
        content: str,
        category: str = "conversacion",
        source: str = "conversation",
        idempotency_key: str | None = None,
        now: datetime | None = None,
    ) -> MemoryRecordRow:
        """Crea un recuerdo working. Con `idempotency_key`, repetir la llamada
        devuelve el registro existente en lugar de duplicarlo."""
        cleaned = content.strip()
        if not cleaned:
            raise InvalidMemoryContentError("El contenido está vacío.")
        if len(cleaned) > self._max_content_chars:
            raise InvalidMemoryContentError(
                f"El contenido excede el máximo de {self._max_content_chars} "
                f"caracteres ({len(cleaned)})."
            )
        if contains_secret_material(cleaned, self._known_secrets):
            # Sin incluir el contenido: podría ser el secreto mismo.
            raise InvalidMemoryContentError(
                "El contenido parece incluir credenciales o material secreto; "
                "la memoria no guarda secretos."
            )
        moment = _require_aware(now, "now") if now is not None else utc_now()

        namespaced_key: str | None = None
        if idempotency_key is not None:
            if not idempotency_key.strip():
                raise InvalidMemoryContentError(
                    "idempotency_key no puede estar vacío."
                )
            namespaced_key = self._namespaced(idempotency_key)

        record = MemoryRecordRow(
            id=str(uuid.uuid4()),
            level="working",
            category=category,
            content=cleaned,
            source=source,
            created_at=moment,
            expires_at=moment + self._ttl,
            sensitivity="normal",
            status="active",
            origin_ref=namespaced_key,
        )
        if namespaced_key is not None:
            # Get-or-create atómico (índice único de la migración 0002):
            # dos remember() simultáneos con la misma clave devuelven el
            # mismo registro y dejan una sola fila.
            record = await self._repo.insert_or_get_by_origin_ref(record)
        else:
            await self._repo.insert(record)
        # Evento sin contenido.
        logger.debug(
            "Recuerdo working creado (categoria=%s, id=%s)",
            record.category,
            record.id,
        )
        return record

    async def recent(
        self, limit: int = 20, now: datetime | None = None
    ) -> list[MemoryRecordRow]:
        """Recuerdos working activos y no vencidos, en orden determinista:
        por fecha de creación ascendente y, a igual fecha, por id."""
        moment = _require_aware(now, "now") if now is not None else utc_now()
        rows = await self._repo.list(level="working", status="active")
        alive = [
            row
            for row in rows
            if row.expires_at is not None and row.expires_at > moment
        ]
        alive.sort(key=lambda row: (row.created_at, row.id))
        return alive[-limit:] if limit < len(alive) else alive

    async def forget(self, record_id: str) -> bool:
        """Borrado explícito y real (borrar es borrar)."""
        deleted = await self._repo.delete(record_id)
        logger.debug("Recuerdo working borrado (id=%s, existia=%s)", record_id, deleted)
        return deleted

    async def purge_expired(self, now: datetime | None = None) -> int:
        """Purga lo vencido (se invoca al arrancar y por retención)."""
        moment = _require_aware(now, "now") if now is not None else utc_now()
        purged = await self._repo.delete_expired(moment)
        logger.debug("Purga de memoria: %d registros vencidos eliminados", purged)
        return purged
