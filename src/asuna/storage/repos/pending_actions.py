"""Repositorio tipado de `pending_actions` (propuesta → confirmación).

Reglas (decisión 1 del usuario, Bloque 3B):
- `params` transporta EXCLUSIVAMENTE el payload cifrado (token Fernet en
  texto); el contenido sensible jamás se guarda en JSON plano.
- `preview` persistido es GENÉRICO y no sensible; la vista de confirmación
  real se reconstruye en memoria tras descifrar.
- Las transiciones de estado usan precondición en el WHERE: confirmar dos
  veces o revivir una acción expirada es imposible por rowcount.
- La vinculación a la sesión viaja como prefijo de `idempotency_key`
  (p. ej. `reminder:<session>:<uuid>`): la clave identifica la OPERACIÓN,
  no es un hash del contenido (dos recordatorios iguales confirmados por
  separado son válidos).
"""

from __future__ import annotations

import sqlite3
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field

from asuna.storage.db import Database, transaction
from asuna.storage.timefmt import from_utc_iso, to_utc_iso

_STATUSES = ("pending", "confirmed", "executed", "cancelled", "expired")

# Carácter de escape para las búsquedas por prefijo de sesión con LIKE.
_LIKE_ESCAPE = "\\"


def _like_prefix(prefix: str) -> str:
    """Convierte un prefijo literal en un patrón LIKE seguro. Escapa `%`,
    `_` y el propio carácter de escape para que un session_id como `cli-%`
    o `cli-_` no pueda coincidir con la propuesta de otra sesión. Debe
    usarse SIEMPRE con `ESCAPE '\\'` en la consulta."""
    escaped = (
        prefix.replace(_LIKE_ESCAPE, _LIKE_ESCAPE + _LIKE_ESCAPE)
        .replace("%", _LIKE_ESCAPE + "%")
        .replace("_", _LIKE_ESCAPE + "_")
    )
    return escaped + "%"


class PendingActionRow(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str = Field(min_length=1)
    tool_name: str = Field(min_length=1)
    params: str  # token Fernet (payload cifrado), jamás JSON plano sensible
    preview: str  # genérico, no sensible
    risk: str = "low"
    idempotency_key: str = Field(min_length=1)
    created_at: datetime
    expires_at: datetime
    status: str = "pending"
    # Optimistic concurrency (migración 0011): sube en cada mutación del
    # payload; el confirm/reject por referencia versionada lo exige.
    row_version: int = 0

    def __repr__(self) -> str:  # sin params (ciphertext) en repr
        return (
            f"PendingActionRow(id={self.id!r}, tool={self.tool_name!r}, "
            f"status={self.status!r})"
        )

    def __str__(self) -> str:
        return self.__repr__()


def _to_row(row: sqlite3.Row) -> PendingActionRow:
    return PendingActionRow(
        id=row["id"],
        tool_name=row["tool_name"],
        params=row["params"],
        preview=row["preview"],
        risk=row["risk"],
        idempotency_key=row["idempotency_key"],
        created_at=from_utc_iso(row["created_at"]),
        expires_at=from_utc_iso(row["expires_at"]),
        status=row["status"],
        row_version=row["row_version"],
    )


def insert_pending_on_conn(
    conn: sqlite3.Connection, action: PendingActionRow
) -> None:
    """Inserta una pending_action dentro de una transacción existente (para
    componer con la reserva global en la misma transacción)."""
    conn.execute(
        "INSERT INTO pending_actions"
        " (id, tool_name, params, preview, risk, idempotency_key,"
        "  created_at, expires_at, status)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            action.id,
            action.tool_name,
            action.params,
            action.preview,
            action.risk,
            action.idempotency_key,
            to_utc_iso(action.created_at),
            to_utc_iso(action.expires_at),
            action.status,
        ),
    )


class PendingActionsRepo:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def insert(self, action: PendingActionRow) -> None:
        await self._db.execute(
            "INSERT INTO pending_actions"
            " (id, tool_name, params, preview, risk, idempotency_key,"
            "  created_at, expires_at, status)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                action.id,
                action.tool_name,
                action.params,
                action.preview,
                action.risk,
                action.idempotency_key,
                to_utc_iso(action.created_at),
                to_utc_iso(action.expires_at),
                action.status,
            ),
        )

    async def insert_if_no_active(
        self, action: PendingActionRow, key_prefix: str, now: datetime
    ) -> bool:
        """Inserta la acción SOLO si la sesión no tiene ya una pendiente
        vigente, todo en UNA transacción `BEGIN IMMEDIATE`. Devuelve True si
        insertó, False si ya había una activa. Es la garantía atómica de
        "una sola propuesta por sesión": ningún pre-check fuera de esta
        transacción cuenta (dos procesos que compiten quedan serializados
        por el candado de escritura; el segundo ve la fila del primero)."""
        pattern = _like_prefix(key_prefix)
        now_iso = to_utc_iso(now)

        def work(conn: sqlite3.Connection) -> bool:
            with transaction(conn, immediate=True):
                existing = conn.execute(
                    "SELECT 1 FROM pending_actions WHERE status = 'pending'"
                    " AND idempotency_key LIKE ? ESCAPE ? AND expires_at > ?"
                    " LIMIT 1",
                    (pattern, _LIKE_ESCAPE, now_iso),
                ).fetchone()
                if existing is not None:
                    return False
                conn.execute(
                    "INSERT INTO pending_actions"
                    " (id, tool_name, params, preview, risk,"
                    "  idempotency_key, created_at, expires_at, status)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        action.id,
                        action.tool_name,
                        action.params,
                        action.preview,
                        action.risk,
                        action.idempotency_key,
                        to_utc_iso(action.created_at),
                        to_utc_iso(action.expires_at),
                        action.status,
                    ),
                )
                return True

        return await self._db.run(work)

    async def get(self, action_id: str) -> PendingActionRow | None:
        row = await self._db.fetch_one(
            "SELECT * FROM pending_actions WHERE id = ?", (action_id,)
        )
        return None if row is None else _to_row(row)

    async def find_pending(
        self, key_prefix: str, now: datetime
    ) -> list[PendingActionRow]:
        """Acciones pendientes VIGENTES cuya clave inicia con el prefijo
        (p. ej. `reminder:<session>:`). Las expiradas no aparecen jamás."""
        rows = await self._db.fetch_all(
            "SELECT * FROM pending_actions WHERE status = 'pending'"
            " AND idempotency_key LIKE ? ESCAPE ? AND expires_at > ?"
            " ORDER BY created_at, id",
            (_like_prefix(key_prefix), _LIKE_ESCAPE, to_utc_iso(now)),
        )
        return [_to_row(row) for row in rows]

    async def update_params(
        self, action_id: str, params: str, now: datetime
    ) -> bool:
        """Actualiza el payload cifrado de una acción AÚN pendiente y
        vigente (para fusionar respuestas del usuario). Sube `row_version`: una
        tarjeta vieja capturada antes de esta fusión quedará obsoleta."""
        count = await self._db.execute(
            "UPDATE pending_actions SET params = ?,"
            " row_version = row_version + 1 WHERE id = ?"
            " AND status = 'pending' AND expires_at > ?",
            (params, action_id, to_utc_iso(now)),
        )
        return count == 1

    async def transition(
        self,
        action_id: str,
        from_status: str,
        to_status: str,
        now: datetime | None = None,
        expected_version: int | None = None,
    ) -> bool:
        """Transición con precondición. `pending → executed` exige además
        vigencia: una acción expirada jamás revive (decisión 6). Si se da
        `expected_version`, la transición exige además `row_version` exacto
        (rechazo por referencia versionada): una tarjeta vieja no cancela una
        propuesta que ya cambió."""
        if from_status not in _STATUSES or to_status not in _STATUSES:
            raise ValueError("Estado de pending_action desconocido.")

        def work(conn: sqlite3.Connection) -> bool:
            clauses = ["id = ?", "status = ?"]
            params: list[object] = [action_id, from_status]
            if from_status == "pending" and now is not None:
                clauses.append("expires_at > ?")
                params.append(to_utc_iso(now))
            if expected_version is not None:
                clauses.append("row_version = ?")
                params.append(expected_version)
            with transaction(conn):
                cursor = conn.execute(
                    "UPDATE pending_actions SET status = ?"
                    f" WHERE {' AND '.join(clauses)}",
                    (to_status, *params),
                )
                return cursor.rowcount == 1

        return await self._db.run(work)

    async def expire_stale(self, now: datetime) -> int:
        """Marca como `expired` lo pendiente ya vencido (limpieza)."""
        return await self._db.execute(
            "UPDATE pending_actions SET status = 'expired'"
            " WHERE status = 'pending' AND expires_at <= ?",
            (to_utc_iso(now),),
        )
