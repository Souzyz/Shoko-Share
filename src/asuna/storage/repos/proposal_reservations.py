"""Coordinación global de propuestas entre memoria y recordatorios.

A lo sumo una propuesta viva por (owner, session) entre TODOS los dominios.
La adquisición vive en UNA transacción `BEGIN IMMEDIATE`: comprueba
ocupación y, si libre, inserta la reserva Y ejecuta el insert del dominio
(callback sobre la conexión), de modo que el candado global no depende de
dos consultas independientes.

Reconocimiento de propuestas legacy (recordatorios pendientes de una base
anterior sin reserva): la comprobación de ocupación también mira
`pending_actions` con clave `reminder:<session>:` viva. Así una propuesta
legacy bloquea nuevas propuestas (estado seguro) y se auto-cura cuando su
pending_action se resuelve; si hubiera más de una legacy inconsistente, la
sesión sigue ocupada (nunca se elige en silencio).
"""

from __future__ import annotations

import sqlite3
import uuid
from collections.abc import Callable
from datetime import datetime

from asuna.storage.db import Database, transaction
from asuna.storage.repos.memory_confirm_ledger import (
    delete_confirm_ledger_on_conn,
)
from asuna.storage.repos.pending_actions import _LIKE_ESCAPE, _like_prefix
from asuna.storage.timefmt import to_utc_iso

# Callback del dominio: inserta su payload (pending_action / propuesta de
# memoria) en la MISMA transacción de la reserva. Puede lanzar para abortar.
InsertFn = Callable[[sqlite3.Connection], None]


def _reminder_session_prefix(session_id: str) -> str:
    return f"reminder:{session_id}:"


def legacy_reminder_pending_count(
    conn: sqlite3.Connection, session_id: str, now_iso: str
) -> int:
    pattern = _like_prefix(_reminder_session_prefix(session_id))
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM pending_actions WHERE status = 'pending'"
        " AND idempotency_key LIKE ? ESCAPE ? AND expires_at > ?",
        (pattern, _LIKE_ESCAPE, now_iso),
    ).fetchone()
    return row["n"]


def _live_reservation(
    conn: sqlite3.Connection, owner_id: str, session_id: str, now_iso: str
) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT reservation_id, domain FROM proposal_reservations"
        " WHERE owner_id = ? AND session_id = ? AND expires_at > ?",
        (owner_id, session_id, now_iso),
    ).fetchone()


def release_reservation_on_conn(
    conn: sqlite3.Connection, owner_id: str, session_id: str, proposal_ref: str
) -> None:
    """Libera la reserva SOLO si su `proposal_ref` coincide con el token de la
    reserva adquirida. Así una liberación tardía de una reserva vieja no puede
    borrar una nueva (de memoria o recordatorio) de la misma sesión (carrera
    ABA). Dentro de una transacción existente."""
    conn.execute(
        "DELETE FROM proposal_reservations WHERE owner_id = ?"
        " AND session_id = ? AND proposal_ref = ?",
        (owner_id, session_id, proposal_ref),
    )


class ProposalReservationsRepo:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def reserve(
        self,
        owner_id: str,
        session_id: str,
        domain: str,
        proposal_ref: str,
        now: datetime,
        expires_at: datetime,
        insert_fn: InsertFn,
    ) -> bool:
        """True si reservó (y ejecutó `insert_fn`); False si la sesión ya
        estaba ocupada por cualquier dominio (incluida una legacy). Si
        `insert_fn` lanza, la transacción se revierte por completo."""
        now_iso = to_utc_iso(now)

        def work(conn: sqlite3.Connection) -> bool:
            with transaction(conn, immediate=True):
                # Limpia reservas vencidas de esta sesión (auto-cura).
                conn.execute(
                    "DELETE FROM proposal_reservations WHERE owner_id = ?"
                    " AND session_id = ? AND expires_at <= ?",
                    (owner_id, session_id, now_iso),
                )
                if _live_reservation(conn, owner_id, session_id, now_iso):
                    return False
                # Reconocimiento de propuestas legacy de recordatorio.
                if legacy_reminder_pending_count(conn, session_id, now_iso) > 0:
                    return False
                conn.execute(
                    "INSERT INTO proposal_reservations"
                    " (reservation_id, owner_id, session_id, domain,"
                    "  proposal_ref, created_at, expires_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        uuid.uuid4().hex,
                        owner_id,
                        session_id,
                        domain,
                        proposal_ref,
                        now_iso,
                        to_utc_iso(expires_at),
                    ),
                )
                # M2-D3: crear una interacción nueva en la sesión CIERRA la
                # ventana del «sí» anterior. Va aquí, y no en cada creador,
                # porque este es el único punto por el que pasan todos: si la
                # sesión estaba ocupada ya se devolvió False sin borrar, y si
                # `insert_fn` lanza, el ROLLBACK deshace también el borrado.
                # La reserva única solo TAPA la ventana mientras la propuesta
                # vive; esto la invalida de verdad.
                delete_confirm_ledger_on_conn(conn, owner_id, session_id)
                insert_fn(conn)
                return True

        return await self._db.run(work)

    async def release(
        self, owner_id: str, session_id: str, proposal_ref: str
    ) -> None:
        """Libera la reserva identificada por su token `proposal_ref` (no por
        (owner, session) a secas): una liberación tardía de una reserva vieja
        no puede borrar otra nueva de la misma sesión. Best-effort; el TTL la
        cura si el proceso muere antes de liberar."""
        await self._db.run(
            lambda conn: release_reservation_on_conn(
                conn, owner_id, session_id, proposal_ref
            )
        )

    async def active_domain(
        self, owner_id: str, session_id: str, now: datetime
    ) -> str | None:
        row = await self._db.fetch_one(
            "SELECT domain FROM proposal_reservations WHERE owner_id = ?"
            " AND session_id = ? AND expires_at > ?",
            (owner_id, session_id, to_utc_iso(now)),
        )
        return None if row is None else row["domain"]
