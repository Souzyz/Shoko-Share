"""Repositorio tipado de `session_state`."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from asuna.storage.db import Database, transaction
from asuna.storage.timefmt import from_utc_iso, to_utc_iso


class SessionStateRow(BaseModel):
    """Estado mínimo de una sesión: resumen compacto, últimos turnos e idioma."""

    model_config = ConfigDict(frozen=True)

    session_id: str
    summary: str = ""
    recent_turns: list[dict[str, Any]] = Field(default_factory=list)
    language: str = "es"
    updated_at: datetime
    # Instante de creación (migración 0010). Estable: nunca se reescribe en un
    # ON CONFLICT. En filas legacy sin backfill se lee como updated_at.
    created_at: datetime | None = None


class SessionListRow(BaseModel):
    """Metadatos seguros de una sesión para listarla y titularla (jamás
    contenido): id estable, creación, última actividad y número de turnos."""

    model_config = ConfigDict(frozen=True)

    session_id: str
    created_at: datetime
    updated_at: datetime
    turn_count: int


def _row_to_model(row: sqlite3.Row) -> SessionStateRow:
    raw_created = row["created_at"]
    created = (
        from_utc_iso(raw_created)
        if raw_created is not None
        else from_utc_iso(row["updated_at"])
    )
    return SessionStateRow(
        session_id=row["session_id"],
        summary=row["summary"],
        recent_turns=json.loads(row["recent_turns"]),
        language=row["language"],
        updated_at=from_utc_iso(row["updated_at"]),
        created_at=created,
    )


class SessionStateRepo:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def upsert(self, state: SessionStateRow) -> None:
        # created_at solo se fija al INSERTAR (nunca se reescribe en conflicto):
        # es el ancla estable del título de la sesión.
        created = state.created_at if state.created_at is not None else state.updated_at
        await self._db.execute(
            "INSERT INTO session_state"
            " (session_id, summary, recent_turns, language, updated_at,"
            "  created_at)"
            " VALUES (?, ?, ?, ?, ?, ?)"
            " ON CONFLICT (session_id) DO UPDATE SET"
            "  summary = excluded.summary,"
            "  recent_turns = excluded.recent_turns,"
            "  language = excluded.language,"
            "  updated_at = excluded.updated_at",
            (
                state.session_id,
                state.summary,
                json.dumps(state.recent_turns, ensure_ascii=False),
                state.language,
                to_utc_iso(state.updated_at),
                to_utc_iso(created),
            ),
        )

    async def append_turns(
        self,
        session_id: str,
        new_turns: list[dict[str, Any]],
        max_recent: int,
        updated_at: datetime,
    ) -> SessionStateRow:
        """Anexa turnos de forma ATÓMICA: leer, fusionar, recortar y guardar
        ocurren dentro de una sola transacción en el hilo dedicado de la
        base. Dos instancias distintas del servicio (o del repositorio) no
        pueden perderse actualizaciones entre sí, y una excepción a mitad
        del ciclo no persiste nada (ROLLBACK completo)."""
        if max_recent < 1:
            raise ValueError("max_recent debe ser al menos 1")
        updated_iso = to_utc_iso(updated_at)
        turns_payload = list(new_turns)

        def work(conn: sqlite3.Connection) -> tuple[str, str, str]:
            with transaction(conn):
                row = conn.execute(
                    "SELECT summary, recent_turns, language FROM session_state"
                    " WHERE session_id = ?",
                    (session_id,),
                ).fetchone()
                if row is not None:
                    current = json.loads(row["recent_turns"])
                    if not isinstance(current, list):
                        raise ValueError(
                            "recent_turns almacenado no es una lista JSON"
                        )
                    summary = row["summary"]
                    language = row["language"]
                else:
                    current, summary, language = [], "", "es"
                merged = (current + turns_payload)[-max_recent:]
                # Intercambios completos: si el recorte dejó un assistant
                # huérfano al frente, se descarta también.
                while merged and merged[0].get("role") == "assistant":
                    merged.pop(0)
                merged_json = json.dumps(merged, ensure_ascii=False)
                conn.execute(
                    "INSERT INTO session_state"
                    " (session_id, summary, recent_turns, language, updated_at,"
                    "  created_at)"
                    " VALUES (?, ?, ?, ?, ?, ?)"
                    " ON CONFLICT (session_id) DO UPDATE SET"
                    "  recent_turns = excluded.recent_turns,"
                    "  updated_at = excluded.updated_at",
                    (session_id, summary, merged_json, language, updated_iso,
                     updated_iso),
                )
                return summary, merged_json, language

        summary, merged_json, language = await self._db.run(work)
        return SessionStateRow(
            session_id=session_id,
            summary=summary,
            recent_turns=json.loads(merged_json),
            language=language,
            updated_at=from_utc_iso(updated_iso),
        )

    async def update_summary(
        self, session_id: str, summary: str, updated_at: datetime
    ) -> None:
        """Actualiza SOLO summary y updated_at de forma atómica, sin leer ni
        reescribir recent_turns: un append concurrente no puede perderse."""
        updated_iso = to_utc_iso(updated_at)

        def work(conn: sqlite3.Connection) -> None:
            with transaction(conn):
                cursor = conn.execute(
                    "UPDATE session_state SET summary = ?, updated_at = ?"
                    " WHERE session_id = ?",
                    (summary, updated_iso, session_id),
                )
                if cursor.rowcount == 0:
                    conn.execute(
                        "INSERT INTO session_state"
                        " (session_id, summary, recent_turns, language,"
                        "  updated_at, created_at)"
                        " VALUES (?, ?, '[]', 'es', ?, ?)",
                        (session_id, summary, updated_iso, updated_iso),
                    )

        await self._db.run(work)

    async def get(self, session_id: str) -> SessionStateRow | None:
        row = await self._db.fetch_one(
            "SELECT * FROM session_state WHERE session_id = ?", (session_id,)
        )
        return _row_to_model(row) if row is not None else None

    async def delete(self, session_id: str) -> bool:
        count = await self._db.execute(
            "DELETE FROM session_state WHERE session_id = ?", (session_id,)
        )
        return count == 1

    async def create_empty(
        self, session_id: str, now: datetime
    ) -> bool:
        """Crea una sesión vacía visible de inmediato en el listado. Idempotente:
        si ya existe, no la altera (True solo si insertó). `created_at` queda
        fijado a `now` (ancla del título). Sin contenido: turnos vacíos."""
        now_iso = to_utc_iso(now)
        count = await self._db.execute(
            "INSERT INTO session_state"
            " (session_id, summary, recent_turns, language, updated_at,"
            "  created_at)"
            " VALUES (?, '', '[]', 'es', ?, ?)"
            " ON CONFLICT (session_id) DO NOTHING",
            (session_id, now_iso, now_iso),
        )
        return count == 1

    async def list_sessions(self, limit: int = 200) -> list[SessionListRow]:
        """Metadatos seguros de las sesiones, más recientes primero. Solo id,
        creación, última actividad y número de turnos: jamás contenido ni
        resumen. El conteo de turnos se calcula en Python (sin depender de la
        extensión JSON1 de SQLite)."""
        rows = await self._db.fetch_all(
            "SELECT session_id, recent_turns, updated_at, created_at"
            " FROM session_state ORDER BY updated_at DESC, session_id"
            " LIMIT ?",
            (limit,),
        )
        out: list[SessionListRow] = []
        for row in rows:
            try:
                turns = json.loads(row["recent_turns"])
                turn_count = len(turns) if isinstance(turns, list) else 0
            except (ValueError, TypeError):
                turn_count = 0
            raw_created = row["created_at"]
            created = (
                from_utc_iso(raw_created)
                if raw_created is not None
                else from_utc_iso(row["updated_at"])
            )
            out.append(
                SessionListRow(
                    session_id=row["session_id"],
                    created_at=created,
                    updated_at=from_utc_iso(row["updated_at"]),
                    turn_count=turn_count,
                )
            )
        return out
