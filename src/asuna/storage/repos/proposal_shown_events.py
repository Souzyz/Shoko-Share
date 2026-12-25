"""Rate-limit persistente de propuestas mostradas (append-only). El evento
se registra al MOSTRAR una propuesta y jamás se borra al confirmarla,
rechazarla o cancelarla, de modo que el límite por hora sobrevive a
cualquier desenlace. Sin contenido, título, HMAC ni categoría sensible.
Un recuerdo que el usuario pide guardar o corregir no es una interrupción: ni
se registra ni obedece el límite.

La comprobación e inserción se hacen dentro de la transacción de creación de
la propuesta (helpers a nivel de conexión), para que sean atómicas entre
procesos.
"""

from __future__ import annotations

import sqlite3
import uuid
from datetime import datetime, timedelta

from asuna.storage.db import Database
from asuna.storage.timefmt import to_utc_iso

EVENT_PROPOSAL_SHOWN = "proposal_shown"


def count_shown_last_hour(
    conn: sqlite3.Connection, owner_id: str, now: datetime
) -> int:
    since = to_utc_iso(now - timedelta(hours=1))
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM proposal_shown_events"
        " WHERE owner_id = ? AND shown_at > ?",
        (owner_id, since),
    ).fetchone()
    return row["n"]


def insert_shown_event(
    conn: sqlite3.Connection, owner_id: str, session_id: str, now: datetime
) -> None:
    conn.execute(
        "INSERT INTO proposal_shown_events"
        " (id, owner_id, session_id, shown_at, event_type)"
        " VALUES (?, ?, ?, ?, ?)",
        (uuid.uuid4().hex, owner_id, session_id, to_utc_iso(now), EVENT_PROPOSAL_SHOWN),
    )


class ProposalShownEventsRepo:
    """Consulta de solo lectura (para diagnóstico/pruebas)."""

    def __init__(self, db: Database) -> None:
        self._db = db

    async def count_last_hour(self, owner_id: str, now: datetime) -> int:
        return await self._db.run(
            lambda conn: count_shown_last_hour(conn, owner_id, now)
        )
