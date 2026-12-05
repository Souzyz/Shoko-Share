"""Repositorio de selecciones pendientes de memoria. Solo ids + versiones;
jamás contenido. Coordinado con la reserva global: crear una selección
adquiere la reserva (domain='memory') en la misma transacción, así que una
selección y una propuesta (memoria/recordatorio) no pueden encimarse.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime

from pydantic import BaseModel, ConfigDict

from asuna.storage.db import Database, transaction
from asuna.storage.repos.proposal_reservations import (
    ProposalReservationsRepo,
    release_reservation_on_conn,
)
from asuna.storage.timefmt import from_utc_iso, to_utc_iso


class SelectionCandidate(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str
    version: int


class SelectionRow(BaseModel):
    """Estado de una selección. Repr sin ids de más (no hay contenido)."""

    model_config = ConfigDict(frozen=True)

    id: str
    owner_id: str
    session_id: str
    operation: str
    stage: str
    candidates: tuple[SelectionCandidate, ...]
    chosen_id: str | None = None
    chosen_version: int | None = None
    created_at: datetime
    updated_at: datetime
    expires_at: datetime
    row_version: int = 0

    def __repr__(self) -> str:
        return (
            f"SelectionRow(op={self.operation!r}, stage={self.stage!r}, "
            f"candidates={len(self.candidates)})"
        )

    def __str__(self) -> str:
        return self.__repr__()


def _to_row(row: sqlite3.Row) -> SelectionRow:
    raw = json.loads(row["candidates_json"])
    return SelectionRow(
        id=row["id"],
        owner_id=row["owner_id"],
        session_id=row["session_id"],
        operation=row["operation"],
        stage=row["stage"],
        candidates=tuple(
            SelectionCandidate(id=c["id"], version=c["v"]) for c in raw
        ),
        chosen_id=row["chosen_id"],
        chosen_version=row["chosen_version"],
        created_at=from_utc_iso(row["created_at"]),
        updated_at=from_utc_iso(row["updated_at"]),
        expires_at=from_utc_iso(row["expires_at"]),
        row_version=row["row_version"],
    )


class MemorySelectionsRepo:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def create_with_reservation(
        self,
        reservations: ProposalReservationsRepo,
        *,
        selection_id: str,
        owner_id: str,
        session_id: str,
        operation: str,
        stage: str,
        candidates: tuple[SelectionCandidate, ...],
        chosen_id: str | None,
        chosen_version: int | None,
        now: datetime,
        expires_at: datetime,
    ) -> bool:
        """Adquiere la reserva global (domain='memory') e inserta la selección
        en la misma transacción. False si la sesión ya estaba ocupada."""
        candidates_json = json.dumps(
            [{"id": c.id, "v": c.version} for c in candidates]
        )

        def insert(conn: sqlite3.Connection) -> None:
            # Autocura: elimina una selección EXPIRADA de esta owner/session
            # antes de insertar la nueva (evita el choque con UNIQUE(owner,
            # session)). Solo la vencida; una vigente la protege su reserva.
            conn.execute(
                "DELETE FROM memory_selections WHERE owner_id = ?"
                " AND session_id = ? AND expires_at <= ?",
                (owner_id, session_id, to_utc_iso(now)),
            )
            conn.execute(
                "INSERT INTO memory_selections"
                " (id, owner_id, session_id, operation, stage,"
                "  candidates_json, chosen_id, chosen_version, created_at,"
                "  updated_at, expires_at, row_version)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)",
                (
                    selection_id, owner_id, session_id, operation, stage,
                    candidates_json, chosen_id, chosen_version,
                    to_utc_iso(now), to_utc_iso(now), to_utc_iso(expires_at),
                ),
            )

        return await reservations.reserve(
            owner_id, session_id, "memory", selection_id, now, expires_at,
            insert_fn=insert,
        )

    async def get_active(
        self, owner_id: str, session_id: str, now: datetime
    ) -> SelectionRow | None:
        row = await self._db.fetch_one(
            "SELECT * FROM memory_selections WHERE owner_id = ?"
            " AND session_id = ? AND expires_at > ?",
            (owner_id, session_id, to_utc_iso(now)),
        )
        return None if row is None else _to_row(row)

    async def advance(
        self,
        owner_id: str,
        session_id: str,
        expected_version: int,
        updates: dict[str, object],
    ) -> bool:
        allowed = {
            "stage", "chosen_id", "chosen_version", "candidates_json",
            "updated_at",
        }
        unknown = set(updates) - allowed
        if unknown:
            raise ValueError(f"Columnas no permitidas: {unknown}")

        def work(conn: sqlite3.Connection) -> bool:
            cols = ["row_version = row_version + 1"]
            vals: list[object] = []
            for key, value in updates.items():
                cols.append(f"{key} = ?")
                vals.append(
                    to_utc_iso(value) if isinstance(value, datetime) else value
                )
            with transaction(conn):
                cur = conn.execute(
                    f"UPDATE memory_selections SET {', '.join(cols)}"
                    " WHERE owner_id = ? AND session_id = ? AND row_version = ?",
                    (*vals, owner_id, session_id, expected_version),
                )
                return cur.rowcount == 1

        return await self._db.run(work)

    async def select_candidate(
        self,
        owner_id: str,
        session_id: str,
        selection_id: str,
        selection_version: int,
        candidate_id: str,
        candidate_version: int,
        next_stage: str,
        now: datetime,
    ) -> str:
        """Elige un candidato de una lista numerada validando TODO de forma
        atómica en UNA transacción: la selección por id + row_version + vigente,
        y el candidato por id + versión + activo. Solo entonces avanza la
        selección a `next_stage` fijando chosen_id/chosen_version (y sube su
        row_version). Devuelve 'ok' | 'selection_gone' | 'selection_changed' |
        'candidate_gone' | 'candidate_changed'. Ningún resultado distinto de
        'ok' muta nada."""
        now_iso = to_utc_iso(now)

        def work(conn: sqlite3.Connection) -> str:
            with transaction(conn, immediate=True):
                sel = conn.execute(
                    "SELECT row_version, expires_at FROM memory_selections"
                    " WHERE owner_id = ? AND session_id = ? AND id = ?",
                    (owner_id, session_id, selection_id),
                ).fetchone()
                if sel is None or sel["expires_at"] <= now_iso:
                    return "selection_gone"
                if sel["row_version"] != selection_version:
                    return "selection_changed"
                cand = conn.execute(
                    "SELECT row_version, status FROM memories"
                    " WHERE owner_id = ? AND id = ?",
                    (owner_id, candidate_id),
                ).fetchone()
                if cand is None or cand["status"] != "active":
                    return "candidate_gone"
                if cand["row_version"] != candidate_version:
                    return "candidate_changed"
                conn.execute(
                    "UPDATE memory_selections SET stage = ?, chosen_id = ?,"
                    " chosen_version = ?, row_version = row_version + 1,"
                    " updated_at = ? WHERE owner_id = ? AND session_id = ?"
                    " AND id = ?",
                    (next_stage, candidate_id, candidate_version, now_iso,
                     owner_id, session_id, selection_id),
                )
                return "ok"

        return await self._db.run(work)

    async def delete(self, owner_id: str, session_id: str) -> None:
        await self._db.execute(
            "DELETE FROM memory_selections WHERE owner_id = ? AND session_id = ?",
            (owner_id, session_id),
        )

    async def delete_with_release(self, owner_id: str, session_id: str) -> None:
        """Borra la selección y libera su reserva por token (proposal_ref =
        id de la selección) en UNA transacción: cancelar nunca deja la reserva
        colgada ni una selección sin reserva."""

        def work(conn: sqlite3.Connection) -> None:
            with transaction(conn, immediate=True):
                sel = conn.execute(
                    "SELECT id FROM memory_selections WHERE owner_id = ?"
                    " AND session_id = ?",
                    (owner_id, session_id),
                ).fetchone()
                conn.execute(
                    "DELETE FROM memory_selections WHERE owner_id = ?"
                    " AND session_id = ?",
                    (owner_id, session_id),
                )
                if sel is not None:
                    release_reservation_on_conn(
                        conn, owner_id, session_id, sel["id"]
                    )

        await self._db.run(work)
