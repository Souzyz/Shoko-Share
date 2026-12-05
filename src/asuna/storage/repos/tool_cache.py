"""Repositorio tipado de `tool_cache` (datos operativos con TTL, no recuerdos)."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from asuna.storage.db import Database
from asuna.storage.timefmt import from_utc_iso, to_utc_iso

CacheSource = Literal["live", "cache", "simulated"]


class ToolCacheRow(BaseModel):
    model_config = ConfigDict(frozen=True)

    cache_key: str
    payload: dict[str, Any]
    fetched_at: datetime
    expires_at: datetime
    source: CacheSource = "live"

    def is_expired(self, now: datetime) -> bool:
        return now >= self.expires_at


def _row_to_model(row: sqlite3.Row) -> ToolCacheRow:
    return ToolCacheRow(
        cache_key=row["cache_key"],
        payload=json.loads(row["payload"]),
        fetched_at=from_utc_iso(row["fetched_at"]),
        expires_at=from_utc_iso(row["expires_at"]),
        source=row["source"],
    )


class ToolCacheRepo:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def upsert(self, entry: ToolCacheRow) -> None:
        await self._db.execute(
            "INSERT INTO tool_cache"
            " (cache_key, payload, fetched_at, expires_at, source)"
            " VALUES (?, ?, ?, ?, ?)"
            " ON CONFLICT (cache_key) DO UPDATE SET"
            "  payload = excluded.payload,"
            "  fetched_at = excluded.fetched_at,"
            "  expires_at = excluded.expires_at,"
            "  source = excluded.source",
            (
                entry.cache_key,
                json.dumps(entry.payload, ensure_ascii=False),
                to_utc_iso(entry.fetched_at),
                to_utc_iso(entry.expires_at),
                entry.source,
            ),
        )

    async def get(self, cache_key: str) -> ToolCacheRow | None:
        """Devuelve la entrada aunque esté vencida: la política de `stale`
        (responder con datos viejos avisando su antigüedad) la decide la capa
        de herramientas, no el almacenamiento."""
        row = await self._db.fetch_one(
            "SELECT * FROM tool_cache WHERE cache_key = ?", (cache_key,)
        )
        return _row_to_model(row) if row is not None else None

    async def delete(self, cache_key: str) -> bool:
        count = await self._db.execute(
            "DELETE FROM tool_cache WHERE cache_key = ?", (cache_key,)
        )
        return count == 1

    async def delete_expired(self, now: datetime) -> int:
        return await self._db.execute(
            "DELETE FROM tool_cache WHERE expires_at <= ?",
            (to_utc_iso(now),),
        )
