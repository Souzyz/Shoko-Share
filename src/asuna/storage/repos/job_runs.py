"""Repositorio mínimo de `job_runs`: bitácora de pasadas del scheduler.
`skipped_reason` es un identificador tipado, jamás texto libre."""

from __future__ import annotations

import sqlite3
from datetime import datetime

from asuna.storage.db import Database
from asuna.storage.timefmt import to_utc_iso


class JobRunsRepo:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def start(self, rule_id: str, started_at: datetime) -> int:
        def work(conn: sqlite3.Connection) -> int:
            cursor = conn.execute(
                "INSERT INTO job_runs (rule_id, started_at) VALUES (?, ?)",
                (rule_id, to_utc_iso(started_at)),
            )
            assert cursor.lastrowid is not None
            return cursor.lastrowid

        return await self._db.run(work)

    async def finish(
        self,
        run_id: int,
        ok: bool,
        finished_at: datetime,
        skipped_reason: str | None = None,
    ) -> None:
        await self._db.execute(
            "UPDATE job_runs SET finished_at = ?, ok = ?, skipped_reason = ?"
            " WHERE id = ?",
            (to_utc_iso(finished_at), 1 if ok else 0, skipped_reason, run_id),
        )
