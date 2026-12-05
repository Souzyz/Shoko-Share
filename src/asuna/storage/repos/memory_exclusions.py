"""Repositorio de `memory_exclusions`: metadatos de propuestas rechazadas.
Solo id, categoría general, HMAC del contenido (dominio exclusión), fecha de
rechazo y expiración (90 días). Nunca texto, título, fragmentos ni tokens.
Todo acotado por owner."""

from __future__ import annotations

import sqlite3
import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict

from asuna.storage.db import Database
from asuna.storage.timefmt import from_utc_iso, to_utc_iso


class ExclusionMeta(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str
    owner_id: str
    category_general: str
    rejected_at: datetime
    expires_at: datetime


def _to_meta(row: sqlite3.Row) -> ExclusionMeta:
    return ExclusionMeta(
        id=row["id"],
        owner_id=row["owner_id"],
        category_general=row["category_general"],
        rejected_at=from_utc_iso(row["rejected_at"]),
        expires_at=from_utc_iso(row["expires_at"]),
    )


def upsert_exclusion_on_conn(
    conn: sqlite3.Connection,
    owner_id: str,
    category_general: str,
    content_hmac: bytes,
    rejected_at: datetime,
    expires_at: datetime,
) -> None:
    """Alta o RENOVACIÓN de una exclusión dentro de una transacción existente.

    UPSERT explícito sobre UNIQUE(owner_id, content_hmac): rechazar de nuevo el
    mismo contenido (incluso después de que su exclusión previa expiró) renueva
    `rejected_at` y `expires_at` a la nueva ventana de 90 días. `INSERT OR
    IGNORE` dejaría la fila vencida sin renovar y el contenido volvería a ser
    proponible."""
    conn.execute(
        "INSERT INTO memory_exclusions"
        " (id, owner_id, category_general, content_hmac, rejected_at,"
        "  expires_at) VALUES (?, ?, ?, ?, ?, ?)"
        " ON CONFLICT(owner_id, content_hmac) DO UPDATE SET"
        "   category_general = excluded.category_general,"
        "   rejected_at = excluded.rejected_at,"
        "   expires_at = excluded.expires_at",
        (
            uuid.uuid4().hex,
            owner_id,
            category_general,
            content_hmac,
            to_utc_iso(rejected_at),
            to_utc_iso(expires_at),
        ),
    )


class MemoryExclusionsRepo:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def add(
        self,
        owner_id: str,
        category_general: str,
        content_hmac: bytes,
        rejected_at: datetime,
        expires_at: datetime,
    ) -> None:
        """Registra o RENUEVA una exclusión (UPSERT por UNIQUE(owner, hmac)):
        rechazar de nuevo lo mismo renueva las fechas (no duplica ni falla, y
        no deja una exclusión vencida sin renovar)."""
        await self._db.run(
            lambda conn: upsert_exclusion_on_conn(
                conn, owner_id, category_general, content_hmac,
                rejected_at, expires_at,
            )
        )

    async def is_excluded(
        self, owner_id: str, content_hmac: bytes, now: datetime
    ) -> bool:
        row = await self._db.fetch_one(
            "SELECT 1 FROM memory_exclusions WHERE owner_id = ?"
            " AND content_hmac = ? AND expires_at > ? LIMIT 1",
            (owner_id, content_hmac, to_utc_iso(now)),
        )
        return row is not None

    async def list_meta(self, owner_id: str) -> list[ExclusionMeta]:
        rows = await self._db.fetch_all(
            "SELECT * FROM memory_exclusions WHERE owner_id = ?"
            " ORDER BY rejected_at DESC, id",
            (owner_id,),
        )
        return [_to_meta(row) for row in rows]

    async def delete(self, owner_id: str, exclusion_id: str) -> bool:
        count = await self._db.execute(
            "DELETE FROM memory_exclusions WHERE owner_id = ? AND id = ?",
            (owner_id, exclusion_id),
        )
        return count == 1

    async def clear(self, owner_id: str) -> int:
        return await self._db.execute(
            "DELETE FROM memory_exclusions WHERE owner_id = ?", (owner_id,)
        )
