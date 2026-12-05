"""Repositorio de `memory_audit`: bitácora mínima de olvidos. Solo id
aleatorio, categoría general, fecha y tipo de operación. Jamás contenido,
título ni hash del contenido. Acotado por owner."""

from __future__ import annotations

import sqlite3
import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict

from asuna.storage.db import Database
from asuna.storage.timefmt import from_utc_iso, to_utc_iso


class AuditEntry(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str
    owner_id: str
    category_general: str
    occurred_at: datetime
    operation: str


def _to_entry(row: sqlite3.Row) -> AuditEntry:
    return AuditEntry(
        id=row["id"],
        owner_id=row["owner_id"],
        category_general=row["category_general"],
        occurred_at=from_utc_iso(row["occurred_at"]),
        operation=row["operation"],
    )


class MemoryAuditRepo:
    def __init__(self, db: Database) -> None:
        self._db = db

    def stub_params(
        self,
        owner_id: str,
        category_general: str,
        occurred_at: datetime,
        operation: str,
    ) -> tuple:
        """Parámetros del stub para insertarlo dentro de la MISMA
        transacción del borrado (ver MemoriesRepo/MemoryService)."""
        return (
            uuid.uuid4().hex,
            owner_id,
            category_general,
            to_utc_iso(occurred_at),
            operation,
        )

    @staticmethod
    def insert_stub(conn: sqlite3.Connection, params: tuple) -> None:
        conn.execute(
            "INSERT INTO memory_forget_audit"
            " (id, owner_id, category_general, occurred_at, operation)"
            " VALUES (?, ?, ?, ?, ?)",
            params,
        )

    async def add(
        self,
        owner_id: str,
        category_general: str,
        occurred_at: datetime,
        operation: str,
    ) -> None:
        await self._db.execute(
            "INSERT INTO memory_forget_audit"
            " (id, owner_id, category_general, occurred_at, operation)"
            " VALUES (?, ?, ?, ?, ?)",
            self.stub_params(owner_id, category_general, occurred_at, operation),
        )

    async def list_entries(self, owner_id: str) -> list[AuditEntry]:
        rows = await self._db.fetch_all(
            "SELECT * FROM memory_forget_audit WHERE owner_id = ?"
            " ORDER BY occurred_at DESC, id",
            (owner_id,),
        )
        return [_to_entry(row) for row in rows]
