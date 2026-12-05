"""Repositorio tipado de `memory_records`."""

from __future__ import annotations

import sqlite3
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, model_validator

from asuna.storage.db import Database, transaction
from asuna.storage.timefmt import from_utc_iso, to_utc_iso

MemoryLevel = Literal["working", "daily", "durable"]
Sensitivity = Literal["normal", "sensitive"]
MemoryStatus = Literal["active", "proposed", "archived"]


class MemoryRecordRow(BaseModel):
    """Fila de `memory_records`. `content` llega ya cifrado cuando
    `sensitivity` es `sensitive`; este repositorio no cifra ni descifra."""

    model_config = ConfigDict(frozen=True)

    id: str
    level: MemoryLevel
    category: str
    content: str
    source: str
    created_at: datetime
    expires_at: datetime | None = None
    sensitivity: Sensitivity = "normal"
    status: MemoryStatus = "active"
    origin_ref: str | None = None

    @model_validator(mode="after")
    def _expires_required_outside_durable(self) -> "MemoryRecordRow":
        if self.level != "durable" and self.expires_at is None:
            raise ValueError(
                "expires_at solo puede ser NULL en el nivel durable"
            )
        return self


def _row_to_model(row: sqlite3.Row) -> MemoryRecordRow:
    return MemoryRecordRow(
        id=row["id"],
        level=row["level"],
        category=row["category"],
        content=row["content"],
        source=row["source"],
        created_at=from_utc_iso(row["created_at"]),
        expires_at=(
            from_utc_iso(row["expires_at"]) if row["expires_at"] is not None else None
        ),
        sensitivity=row["sensitivity"],
        status=row["status"],
        origin_ref=row["origin_ref"],
    )


_INSERT_SQL = (
    "INSERT INTO memory_records"
    " (id, level, category, content, source, created_at, expires_at,"
    "  sensitivity, status, origin_ref)"
    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
)


def _insert_params(record: MemoryRecordRow) -> tuple:
    return (
        record.id,
        record.level,
        record.category,
        record.content,
        record.source,
        to_utc_iso(record.created_at),
        to_utc_iso(record.expires_at) if record.expires_at is not None else None,
        record.sensitivity,
        record.status,
        record.origin_ref,
    )


class MemoryRecordsRepo:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def insert(self, record: MemoryRecordRow) -> None:
        await self._db.execute(_INSERT_SQL, _insert_params(record))

    async def insert_or_get_by_origin_ref(
        self, record: MemoryRecordRow
    ) -> MemoryRecordRow:
        """Get-or-create ATÓMICO por origin_ref: en una sola transacción se
        intenta insertar (OR IGNORE, respaldado por el índice único de la
        migración 0002) y se devuelve la fila ganadora. Dos llamadas
        simultáneas con la misma clave —incluso desde conexiones distintas—
        terminan con una sola fila y el mismo registro."""
        if record.origin_ref is None:
            raise ValueError(
                "insert_or_get_by_origin_ref requiere origin_ref no nulo"
            )
        params = _insert_params(record)
        origin_ref = record.origin_ref

        def work(conn: sqlite3.Connection) -> sqlite3.Row:
            with transaction(conn):
                conn.execute(
                    _INSERT_SQL.replace("INSERT", "INSERT OR IGNORE", 1), params
                )
                row = conn.execute(
                    "SELECT * FROM memory_records WHERE origin_ref = ?",
                    (origin_ref,),
                ).fetchone()
                if row is None:  # imposible salvo corrupción externa
                    raise RuntimeError(
                        "get-or-create no encontró la fila tras insertar"
                    )
                return row

        row = await self._db.run(work)
        return _row_to_model(row)

    async def get(self, record_id: str) -> MemoryRecordRow | None:
        row = await self._db.fetch_one(
            "SELECT * FROM memory_records WHERE id = ?", (record_id,)
        )
        return _row_to_model(row) if row is not None else None

    async def list(
        self,
        level: MemoryLevel | None = None,
        status: MemoryStatus | None = None,
    ) -> list[MemoryRecordRow]:
        sql = "SELECT * FROM memory_records"
        conditions: list[str] = []
        params: list[str] = []
        if level is not None:
            conditions.append("level = ?")
            params.append(level)
        if status is not None:
            conditions.append("status = ?")
            params.append(status)
        if conditions:
            sql += " WHERE " + " AND ".join(conditions)
        sql += " ORDER BY created_at"
        rows = await self._db.fetch_all(sql, params)
        return [_row_to_model(row) for row in rows]

    async def find_by_origin_ref(self, origin_ref: str) -> MemoryRecordRow | None:
        """Primer registro con ese origin_ref (clave de idempotencia de la
        capa de memoria), en orden de creación."""
        row = await self._db.fetch_one(
            "SELECT * FROM memory_records WHERE origin_ref = ?"
            " ORDER BY created_at, id LIMIT 1",
            (origin_ref,),
        )
        return _row_to_model(row) if row is not None else None

    async def update_status(self, record_id: str, status: MemoryStatus) -> bool:
        count = await self._db.execute(
            "UPDATE memory_records SET status = ? WHERE id = ?",
            (status, record_id),
        )
        return count == 1

    async def delete(self, record_id: str) -> bool:
        """Borrado real (hard delete): borrar es borrar."""
        count = await self._db.execute(
            "DELETE FROM memory_records WHERE id = ?", (record_id,)
        )
        return count == 1

    async def delete_expired(self, now: datetime) -> int:
        """Purga todo registro con expiración vencida. Devuelve cuántos borró."""
        return await self._db.execute(
            "DELETE FROM memory_records"
            " WHERE expires_at IS NOT NULL AND expires_at <= ?",
            (to_utc_iso(now),),
        )
