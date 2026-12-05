"""Encrypted derived index. No model, text extraction or decryption in storage."""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field

from asuna.storage.db import Database, transaction
from asuna.storage.repos.memories import MemoryRow, _row_to_model


@dataclass(frozen=True)
class SemanticRow:
    memory: MemoryRow
    payload: bytes | None = field(repr=False)


class MemorySemanticRepo:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def eligible_page(
        self, owner: str, model_id: str, *, sensitivities: tuple[str, ...],
        category: str | None = None, after_id: str = "", limit: int = 64,
    ) -> list[SemanticRow]:
        if not sensitivities:
            return []
        limit = max(1, min(limit, 128))
        clauses = ["m.owner_id = ?", "m.status = 'active'", "m.id > ?",
                   "m.sensitivity IN (" + ",".join("?" for _ in sensitivities) + ")"]
        params: list[object] = [model_id, owner, after_id, *sensitivities]
        if category is not None:
            clauses.append("m.category_general = ?")
            params.append(category)
        params.append(limit)
        rows = await self._db.fetch_all(
            "SELECT m.*, s.payload_ciphertext AS semantic_payload FROM memories m "
            "LEFT JOIN memory_semantic s ON s.memory_id = m.id AND s.owner_id = m.owner_id "
            "AND s.row_version = m.row_version AND s.model_id = ? "
            "WHERE " + " AND ".join(clauses) + " ORDER BY m.id LIMIT ?", tuple(params))
        return [SemanticRow(_row_to_model(row), row["semantic_payload"]) for row in rows]

    async def put_if_current(self, row: MemoryRow, model_id: str, payload: bytes) -> bool:
        """CAS against the complete source row: a late encode cannot resurrect it."""
        if not isinstance(payload, bytes):
            raise TypeError("Semantic payload must be ciphertext bytes")

        def work(conn: sqlite3.Connection) -> bool:
            with transaction(conn, immediate=True):
                cursor = conn.execute(
                    "INSERT INTO memory_semantic "
                    "(memory_id, owner_id, row_version, model_id, payload_ciphertext) "
                    "SELECT id, owner_id, row_version, ?, ? FROM memories "
                    "WHERE id = ? AND owner_id = ? AND row_version = ? AND status = 'active' "
                    "AND content_ciphertext = ? AND sensitivity = ? AND class = ? "
                    "AND category_general = ? "
                    "ON CONFLICT(memory_id, model_id) DO UPDATE SET "
                    "row_version = excluded.row_version, payload_ciphertext = excluded.payload_ciphertext",
                    (model_id, payload, row.id, row.owner_id, row.row_version,
                     row.content_ciphertext, row.sensitivity, row.class_, row.category_general))
                return cursor.rowcount == 1
        return await self._db.run(work)

    async def still_current(self, row: MemoryRow) -> bool:
        found = await self._db.fetch_one(
            "SELECT 1 FROM memories WHERE id = ? AND owner_id = ? AND row_version = ? "
            "AND status = 'active' AND content_ciphertext = ? AND sensitivity = ? "
            "AND class = ? AND category_general = ?",
            (row.id, row.owner_id, row.row_version, row.content_ciphertext,
             row.sensitivity, row.class_, row.category_general))
        return found is not None
