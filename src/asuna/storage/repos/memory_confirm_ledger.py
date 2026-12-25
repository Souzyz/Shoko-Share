"""Ledger de resultados de confirmación (idempotencia).

Se escribe DENTRO de la transacción de la operación confirmada (helper
`upsert_confirm_ledger_on_conn`), de modo que la evidencia nunca falta tras
una acción consumada. `get_active` permite RECUPERAR la misma evidencia si
el usuario repite la confirmación cuando ya no hay propuesta viva y la ventana
sigue abierta. Solo identificadores y fechas; jamás contenido.

A lo sumo una fila por `(owner_id, session_id)`. Desde M2-D3 la tabla
comparte tres tipos de acción —`memory_saved`, `memory_corrected` y
`link_saved`—, así que **toda lectura exige los tipos que espera**: no hay
valor por defecto que devuelva «lo que haya». Sin ese filtro, la ruta de
recuerdos consumiría una fila de enlace (`MemoryActionKind('link_saved')` es
un valor válido del enum) y respondería «Listo, ya lo recuerdo.».

Una fila desaparece cuando la sustituye el siguiente confirm de la sesión,
cuando se crea cualquier interacción nueva de esa sesión (dentro de la
transacción de la reserva), cuando desaparece el enlace o el recuerdo al que
apunta, o cuando la barre la purga oportunista de vencidas. `expires_at` limita la
VIGENCIA, no promete borrado.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime

from pydantic import BaseModel, ConfigDict

from asuna.storage.db import Database, transaction
from asuna.storage.timefmt import from_utc_iso, to_utc_iso

TABLE = "memory_confirm_ledger"

MEMORY_KINDS: tuple[str, ...] = ("memory_saved", "memory_corrected")
LINK_KINDS: tuple[str, ...] = ("link_saved",)


class ConfirmLedgerRow(BaseModel):
    model_config = ConfigDict(frozen=True)

    owner_id: str
    session_id: str
    proposal_id: str
    action_kind: str
    action_id: str
    occurred_at: datetime
    expires_at: datetime
    link_operation: str | None = None
    link_version: int | None = None


def purge_expired_confirm_ledger_on_conn(
    conn: sqlite3.Connection, owner_id: str, now: datetime
) -> int:
    """Purga oportunista de ventanas vencidas del propietario. Sin ella una
    fila vencida se queda hasta que esa sesión vuelva a usarse."""
    cur = conn.execute(
        f"DELETE FROM {TABLE} WHERE owner_id = ? AND expires_at <= ?",
        (owner_id, to_utc_iso(now)),
    )
    return cur.rowcount


def upsert_confirm_ledger_on_conn(
    conn: sqlite3.Connection,
    owner_id: str,
    session_id: str,
    proposal_id: str,
    action_kind: str,
    action_id: str,
    occurred_at: datetime,
    expires_at: datetime,
    *,
    link_operation: str | None = None,
    link_version: int | None = None,
) -> None:
    """Registra (o reemplaza) el último resultado de confirmación de la
    sesión dentro de una transacción existente. El `UPDATE` del conflicto
    escribe TODAS las columnas: una fila de recuerdo que sustituye a una de
    enlace no puede heredar su `link_operation` ni su `link_version`.

    Y aquí, y solo aquí, ocurre la **purga oportunista**: antes de escribir se
    barren las filas VENCIDAS de ese propietario. Es el punto productivo de
    la limpieza —lo llaman las cuatro rutas de confirmación, de recuerdos y
    de enlaces— y va en la misma transacción, así que se deshace con ella si
    la operación que la dispara falla. Sin temporizadores ni tareas de fondo,
    y sin limpieza encubierta en la recuperación, que solo lee: mientras no
    haya otra confirmación del mismo propietario, una fila vencida puede
    seguir en la base (su vencimiento limita la VIGENCIA, no promete
    borrado)."""
    purge_expired_confirm_ledger_on_conn(conn, owner_id, occurred_at)
    conn.execute(
        f"INSERT INTO {TABLE}"
        " (owner_id, session_id, proposal_id, action_kind, action_id,"
        "  link_operation, link_version, occurred_at, expires_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
        " ON CONFLICT(owner_id, session_id) DO UPDATE SET"
        "   proposal_id = excluded.proposal_id,"
        "   action_kind = excluded.action_kind,"
        "   action_id = excluded.action_id,"
        "   link_operation = excluded.link_operation,"
        "   link_version = excluded.link_version,"
        "   occurred_at = excluded.occurred_at,"
        "   expires_at = excluded.expires_at",
        (
            owner_id, session_id, proposal_id, action_kind, action_id,
            link_operation, link_version,
            to_utc_iso(occurred_at), to_utc_iso(expires_at),
        ),
    )


def delete_confirm_ledger_on_conn(
    conn: sqlite3.Connection, owner_id: str, session_id: str
) -> None:
    """Retira el último resultado de confirmación de la sesión dentro de una
    transacción existente. Lo llama la reserva de propuesta (M2-D3): crear
    CUALQUIER interacción nueva en la sesión cierra la ventana del «sí»
    anterior. Va dentro de esa transacción, así que un fallo posterior la
    deshace y la ventana no se pierde por accidente."""
    conn.execute(
        f"DELETE FROM {TABLE} WHERE owner_id = ? AND session_id = ?",
        (owner_id, session_id),
    )


def delete_link_confirm_ledger_on_conn(
    conn: sqlite3.Connection, owner_id: str, link_ids: tuple[str, ...]
) -> int:
    """Retira los registros de confirmación de ENLACE que apuntan a enlaces
    que acaban de desaparecer (olvido de un extremo o desvinculación), en la
    misma transacción. Sin lápidas: no queda rastro de la asociación."""
    if not link_ids:
        return 0
    marcas = ", ".join("?" for _ in link_ids)
    cur = conn.execute(
        f"DELETE FROM {TABLE} WHERE owner_id = ? AND action_kind = 'link_saved'"
        f" AND action_id IN ({marcas})",
        (owner_id, *link_ids),
    )
    return cur.rowcount


def delete_memory_confirm_ledger_on_conn(
    conn: sqlite3.Connection, owner_id: str, memory_ids_sql: str,
    params: tuple[object, ...],
) -> int:
    """Retira los registros de confirmación de RECUERDO (`memory_saved` /
    `memory_corrected`) cuyos `action_id` devuelve la subconsulta
    `memory_ids_sql`: los recuerdos que el olvido está a punto de borrar, en
    la misma transacción. Igual que con los enlaces, sin registro no se
    «recuerda» haber guardado algo que ya no existe."""
    marcas = ", ".join("?" for _ in MEMORY_KINDS)
    cur = conn.execute(
        f"DELETE FROM {TABLE} WHERE owner_id = ? AND action_kind IN ({marcas})"
        f" AND action_id IN ({memory_ids_sql})",
        (owner_id, *MEMORY_KINDS, *params),
    )
    return cur.rowcount


def _coherente(row: sqlite3.Row) -> bool:
    """La fila cumple el acoplamiento tipo ↔ columnas de enlace y la versión
    es un entero positivo. El lector NO confía en el esquema: una fila
    incoherente se descarta, sin coerciones que fabriquen una versión válida
    y sin exponer sus datos."""
    es_enlace = row["action_kind"] in LINK_KINDS
    operacion, version = row["link_operation"], row["link_version"]
    if es_enlace != (operacion is not None) or es_enlace != (version is not None):
        return False
    if operacion is not None and operacion not in ("created", "reconfirmed"):
        return False
    if version is not None and (not isinstance(version, int) or version <= 0):
        return False
    return True


def _to_row(row: sqlite3.Row) -> ConfirmLedgerRow:
    return ConfirmLedgerRow(
        owner_id=row["owner_id"],
        session_id=row["session_id"],
        proposal_id=row["proposal_id"],
        action_kind=row["action_kind"],
        action_id=row["action_id"],
        occurred_at=from_utc_iso(row["occurred_at"]),
        expires_at=from_utc_iso(row["expires_at"]),
        link_operation=row["link_operation"],
        link_version=row["link_version"],
    )


class MemoryConfirmLedgerRepo:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def get_active(
        self, owner_id: str, session_id: str, now: datetime, *, kinds: tuple[str, ...]
    ) -> ConfirmLedgerRow | None:
        """Último resultado de confirmación vigente de esta sesión, **solo si
        su tipo está en `kinds`**. `kinds` es obligatorio: cada ruta declara
        lo que sabe atender y jamás cae en la del otro tipo. Una fila
        incoherente se descarta como si no estuviera."""
        if not kinds:
            return None
        marcas = ", ".join("?" for _ in kinds)
        row = await self._db.fetch_one(
            f"SELECT * FROM {TABLE} WHERE owner_id = ? AND session_id = ?"
            f" AND expires_at > ? AND action_kind IN ({marcas})",
            (owner_id, session_id, to_utc_iso(now), *kinds),
        )
        if row is None or not _coherente(row):
            return None
        return _to_row(row)

    async def close(self, owner_id: str, session_id: str) -> None:
        """Cierra la ventana del «sí» anterior de esta sesión."""

        def work(conn: sqlite3.Connection) -> None:
            with transaction(conn):
                delete_confirm_ledger_on_conn(conn, owner_id, session_id)

        await self._db.run(work)
