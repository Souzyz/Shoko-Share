"""Repositorio del corte de contexto por owner. `advance_on_conn` se ejecuta
dentro de la transacción del olvido/corrección (commit 6) para que el corte
sea transaccional con la eliminación.

Dos conceptos, en la misma fila (correctivo de M2-C, migración 0016):

- **Corte temporal** (`cutoff_at`): qué antigüedad se excluye del contexto.
  Solo avanza al máximo; su semántica no cambia.
- **Revisión de invalidación** (`revision`): sube en 1 con CADA avance
  confirmado, en la misma sentencia que el corte, aunque el instante sea
  igual o anterior al corte vigente y el corte no se mueva. Como la sentencia
  va dentro de la transacción de la mutación, una transacción revertida no la
  mueve, y los que la llaman solo lo hacen tras un cambio real (un olvido que
  no borra nada o una corrección rechazada por conflicto no llegan aquí).
"""

from __future__ import annotations

import sqlite3
from datetime import datetime
from typing import NamedTuple

from asuna.storage.db import Database
from asuna.storage.timefmt import from_utc_iso, to_utc_iso


class ContextState(NamedTuple):
    """Corte y revisión leídos en UNA sentencia (una sola instantánea): nunca
    una pareja armada con dos momentos distintos. Sin fila: `(None, 0)`."""

    cutoff_at: datetime | None
    revision: int


def advance_cutoff_on_conn(
    conn: sqlite3.Connection, owner_id: str, at: datetime
) -> None:
    """Avanza el corte a `at` (nunca retrocede) y sube la revisión de
    invalidación en 1, en la MISMA sentencia, dentro de una transacción
    existente."""
    iso = to_utc_iso(at)
    conn.execute(
        "INSERT INTO context_cutoffs (owner_id, cutoff_at, updated_at, revision)"
        " VALUES (?, ?, ?, 1)"
        " ON CONFLICT(owner_id) DO UPDATE SET"
        "   cutoff_at = CASE WHEN excluded.cutoff_at > cutoff_at"
        "     THEN excluded.cutoff_at ELSE cutoff_at END,"
        "   updated_at = excluded.updated_at,"
        "   revision = revision + 1",
        (owner_id, iso, iso),
    )


class ContextCutoffRepo:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def get(self, owner_id: str) -> datetime | None:
        row = await self._db.fetch_one(
            "SELECT cutoff_at FROM context_cutoffs WHERE owner_id = ?",
            (owner_id,),
        )
        return None if row is None else from_utc_iso(row["cutoff_at"])

    async def get_state(self, owner_id: str) -> ContextState:
        """Corte temporal y revisión de invalidación, de la misma lectura."""
        row = await self._db.fetch_one(
            "SELECT cutoff_at, revision FROM context_cutoffs WHERE owner_id = ?",
            (owner_id,),
        )
        if row is None:
            return ContextState(None, 0)
        return ContextState(from_utc_iso(row["cutoff_at"]), int(row["revision"]))

    async def advance(self, owner_id: str, at: datetime) -> None:
        await self._db.run(
            lambda conn: advance_cutoff_on_conn(conn, owner_id, at)
        )
