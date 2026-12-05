"""Diario durable de Manos (tareas y pasos) con compare-and-set.

El repositorio nunca ve texto en claro: recibe y devuelve `payload`
cifrado por el servicio. Las transiciones usan `row_version` para que dos
escritores (p. ej. la parada y el ejecutor) no se pisen en silencio.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field

from asuna.storage.db import Database, transaction


@dataclass(frozen=True)
class TaskRow:
    owner_id: str
    task_id: str
    session_id: str | None
    state: str
    version: int
    created_at: str
    updated_at: str
    payload: bytes = field(repr=False)


@dataclass(frozen=True)
class StepRow:
    owner_id: str
    task_id: str
    seq: int
    status: str
    version: int
    payload: bytes = field(repr=False)


def _task(row: sqlite3.Row) -> TaskRow:
    return TaskRow(row["owner_id"], row["id"], row["session_id"], row["state"],
                   row["row_version"], row["created_at"], row["updated_at"],
                   row["payload_ciphertext"])


def _step(row: sqlite3.Row) -> StepRow:
    return StepRow(row["owner_id"], row["task_id"], row["seq"], row["status"],
                   row["row_version"], row["payload_ciphertext"])


class HandsRepo:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def get(self, owner: str, task_id: str) -> TaskRow | None:
        row = await self._db.fetch_one(
            "SELECT * FROM hands_tasks WHERE owner_id = ? AND id = ?", (owner, task_id))
        return None if row is None else _task(row)

    async def create(self, row: TaskRow) -> bool:
        return await self._db.execute(
            "INSERT OR IGNORE INTO hands_tasks (owner_id, id, session_id, state, row_version,"
            " created_at, updated_at, payload_ciphertext)"
            " SELECT ?, ?, ?, ?, ?, ?, ?, ? WHERE NOT EXISTS"
            " (SELECT 1 FROM hands_used_ids WHERE owner_id = ? AND id = ?)",
            (row.owner_id, row.task_id, row.session_id, row.state, row.version,
             row.created_at, row.updated_at, row.payload, row.owner_id, row.task_id)) == 1

    @staticmethod
    def insert_on_conn(conn: sqlite3.Connection, row: TaskRow) -> None:
        """Inserta dentro de una transacción ajena (la reserva global de
        propuestas). Lanza si el id existe o ya se usó: la reserva se revierte."""
        used = conn.execute("SELECT 1 FROM hands_used_ids WHERE owner_id = ? AND id = ?",
                            (row.owner_id, row.task_id)).fetchone()
        if used is not None:
            raise sqlite3.IntegrityError("id de tarea ya usado")
        conn.execute(
            "INSERT INTO hands_tasks (owner_id, id, session_id, state, row_version,"
            " created_at, updated_at, payload_ciphertext) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (row.owner_id, row.task_id, row.session_id, row.state, row.version,
             row.created_at, row.updated_at, row.payload))

    async def replace(self, row: TaskRow, expected_version: int) -> bool:
        return await self._db.execute(
            "UPDATE hands_tasks SET state = ?, row_version = ?, updated_at = ?,"
            " payload_ciphertext = ? WHERE owner_id = ? AND id = ? AND row_version = ?",
            (row.state, row.version, row.updated_at, row.payload, row.owner_id,
             row.task_id, expected_version)) == 1

    async def by_states(self, owner: str, states: tuple[str, ...]) -> list[TaskRow]:
        marks = ",".join("?" for _ in states)
        rows = await self._db.fetch_all(
            f"SELECT * FROM hands_tasks WHERE owner_id = ? AND state IN ({marks})"
            " ORDER BY created_at", (owner, *states))
        return [_task(r) for r in rows]

    async def latest(self, owner: str, session_id: str | None, limit: int = 5) -> list[TaskRow]:
        if session_id is None:
            rows = await self._db.fetch_all(
                "SELECT * FROM hands_tasks WHERE owner_id = ? ORDER BY created_at DESC LIMIT ?",
                (owner, limit))
        else:
            rows = await self._db.fetch_all(
                "SELECT * FROM hands_tasks WHERE owner_id = ? AND session_id = ?"
                " ORDER BY created_at DESC LIMIT ?", (owner, session_id, limit))
        return [_task(r) for r in rows]

    async def steps(self, owner: str, task_id: str) -> list[StepRow]:
        rows = await self._db.fetch_all(
            "SELECT * FROM hands_steps WHERE owner_id = ? AND task_id = ? ORDER BY seq",
            (owner, task_id))
        return [_step(r) for r in rows]

    async def put_step(self, row: StepRow, expected_version: int | None) -> bool:
        """Crea el paso (expected_version=None) o lo reemplaza con CAS."""
        if expected_version is None:
            return await self._db.execute(
                "INSERT OR IGNORE INTO hands_steps (owner_id, task_id, seq, status, row_version,"
                " payload_ciphertext) VALUES (?, ?, ?, ?, ?, ?)",
                (row.owner_id, row.task_id, row.seq, row.status, row.version, row.payload)) == 1
        return await self._db.execute(
            "UPDATE hands_steps SET status = ?, row_version = ?, payload_ciphertext = ?"
            " WHERE owner_id = ? AND task_id = ? AND seq = ? AND row_version = ?",
            (row.status, row.version, row.payload, row.owner_id, row.task_id, row.seq,
             expected_version)) == 1

    async def purge_before(self, owner: str, cutoff_iso: str, terminal: tuple[str, ...]) -> int:
        """Borra tareas terminadas anteriores al corte (sus pasos en cascada)."""
        marks = ",".join("?" for _ in terminal)

        def work(conn: sqlite3.Connection) -> int:
            with transaction(conn, immediate=True):
                cur = conn.execute(
                    f"DELETE FROM hands_tasks WHERE owner_id = ? AND updated_at < ?"
                    f" AND state IN ({marks})", (owner, cutoff_iso, *terminal))
                return cur.rowcount

        return await self._db.run(work)
