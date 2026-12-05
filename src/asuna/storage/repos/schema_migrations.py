"""Repositorio tipado de SOLO LECTURA de `schema_migrations`.

La única escritura legítima en esta tabla la hace el runner de migraciones
(`migrations_runner.py`) dentro de la transacción de cada migración. Este
repositorio existe para consultar el estado (CLI, doctor, pruebas), no para
modificarlo: deliberadamente no expone insert, update ni delete.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime

from pydantic import BaseModel, ConfigDict

from asuna.storage.db import Database
from asuna.storage.timefmt import from_utc_iso


class SchemaMigrationRow(BaseModel):
    model_config = ConfigDict(frozen=True)

    name: str
    applied_at: datetime


def _row_to_model(row: sqlite3.Row) -> SchemaMigrationRow:
    return SchemaMigrationRow(
        name=row["name"],
        applied_at=from_utc_iso(row["applied_at"]),
    )


class SchemaMigrationsRepo:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def list_applied(self) -> list[SchemaMigrationRow]:
        rows = await self._db.fetch_all(
            "SELECT name, applied_at FROM schema_migrations ORDER BY name"
        )
        return [_row_to_model(row) for row in rows]

    async def is_applied(self, name: str) -> bool:
        row = await self._db.fetch_one(
            "SELECT 1 FROM schema_migrations WHERE name = ?", (name,)
        )
        return row is not None

    async def last_applied(self) -> SchemaMigrationRow | None:
        row = await self._db.fetch_one(
            "SELECT name, applied_at FROM schema_migrations"
            " ORDER BY name DESC LIMIT 1"
        )
        return _row_to_model(row) if row is not None else None
