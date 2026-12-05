"""Repositorio de `memory_link_clarifications` (M2-D2): la lista de candidatos
que el usuario vio al pedir una relación ambigua, para elegir sin repetir la orden.

Transporta SOLO la carga sellada; jamás cifra, descifra ni conoce ids de
recuerdos en claro (los recibe del servicio, que abrió la carga). Toda
consulta y mutación se acota por propietario y sesión, y lleva precondición
de id + `row_version` + carga: una operación que perdió la carrera no toca
nada, ni la fila ganadora ni su reserva.

Dos niveles que no se confunden:
- dentro de una transacción, TODAS las comprobaciones van antes de mutar;
  un fallo devuelve un resultado y no deja efectos (o la excepción del
  llamador deshace la transacción entera): el estado previo se conserva;
- la cancelación la decide después la capacidad, y solo borra si la fila
  sigue siendo exactamente la que leyó (id + `row_version`).
"""

from __future__ import annotations

import sqlite3
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator

from asuna.storage.db import Database, transaction
from asuna.storage.repos.proposal_reservations import release_reservation_on_conn
from asuna.storage.timefmt import from_utc_iso, to_utc_iso

TABLE = "memory_link_clarifications"

_COLUMNS = (
    "id, owner_id, session_id, payload_ciphertext, created_at, updated_at,"
    " expires_at, row_version"
)


class ClarificationRow(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str
    owner_id: str
    session_id: str
    payload_ciphertext: bytes
    created_at: datetime
    updated_at: datetime
    expires_at: datetime
    row_version: int = Field(default=0, ge=0)

    @field_validator("payload_ciphertext", mode="before")
    @classmethod
    def _bytes_only(cls, value: object) -> object:
        if not isinstance(value, bytes):
            raise ValueError("la carga debe ser bytes")
        return value

    def __repr__(self) -> str:  # sin carga
        return f"ClarificationRow(row_version={self.row_version})"

    def __str__(self) -> str:
        return self.__repr__()


def _row_to_model(row: sqlite3.Row) -> ClarificationRow:
    return ClarificationRow(
        id=row["id"], owner_id=row["owner_id"], session_id=row["session_id"],
        payload_ciphertext=row["payload_ciphertext"],
        created_at=from_utc_iso(row["created_at"]), updated_at=from_utc_iso(row["updated_at"]),
        expires_at=from_utc_iso(row["expires_at"]), row_version=row["row_version"],
    )


def insert_clarification_on_conn(conn: sqlite3.Connection, row: ClarificationRow) -> None:
    """Inserta dentro de una transacción existente (la de la reserva global)."""
    conn.execute(
        f"INSERT INTO {TABLE} ({_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            row.id, row.owner_id, row.session_id, row.payload_ciphertext,
            to_utc_iso(row.created_at), to_utc_iso(row.updated_at),
            to_utc_iso(row.expires_at), row.row_version,
        ),
    )


def purge_expired_clarifications_on_conn(
    conn: sqlite3.Connection, owner_id: str, now: datetime
) -> int:
    """Purga oportunista de las aclaraciones VENCIDAS del propietario (de
    cualquier sesión) al crear otra. Libera su reserva por token: si la
    reserva ya pertenece a otra cosa, su token es otro y no se toca."""
    now_iso = to_utc_iso(now)
    vencidas = conn.execute(
        f"SELECT id, session_id FROM {TABLE} WHERE owner_id = ? AND expires_at <= ?",
        (owner_id, now_iso),
    ).fetchall()
    for fila in vencidas:
        release_reservation_on_conn(conn, owner_id, fila["session_id"], fila["id"])
    conn.execute(f"DELETE FROM {TABLE} WHERE owner_id = ? AND expires_at <= ?", (owner_id, now_iso))
    return len(vencidas)


def check_clarification_candidates_on_conn(
    conn: sqlite3.Connection,
    owner_id: str,
    required: tuple[tuple[str, int], ...],
    allowed_sensitivities: tuple[str, ...],
) -> str | None:
    """Cada candidato exigido sigue ACTIVO, del propietario, con sensibilidad
    permitida y con la versión que se mostró. 'candidate_unavailable' (no
    existe, no está activo o ya no es relacionable: indistinguibles; manda
    sobre un cambio de versión en cualquier candidato) | 'candidate_changed' |
    None. Solo columnas en claro: aquí no se descifra nada."""
    cambiado = False
    for memory_id, version in required:
        r = conn.execute(
            "SELECT row_version, sensitivity, status FROM memories WHERE owner_id = ? AND id = ?",
            (owner_id, memory_id),
        ).fetchone()
        if r is None or r["status"] != "active" or r["sensitivity"] not in allowed_sensitivities:
            return "candidate_unavailable"
        if int(r["row_version"]) != version:
            cambiado = True
    return "candidate_changed" if cambiado else None


def _vigente_on_conn(
    conn: sqlite3.Connection,
    owner_id: str,
    session_id: str,
    clarification_id: str,
    expected_version: int,
    expected_payload: bytes,
    now_iso: str,
) -> str | None:
    r = conn.execute(
        f"SELECT row_version, payload_ciphertext, expires_at FROM {TABLE}"
        " WHERE owner_id = ? AND session_id = ? AND id = ?",
        (owner_id, session_id, clarification_id),
    ).fetchone()
    if r is None or r["expires_at"] <= now_iso:
        return "gone"
    if int(r["row_version"]) != expected_version or bytes(r["payload_ciphertext"]) != expected_payload:
        return "changed"
    return None


def consume_clarification_on_conn(
    conn: sqlite3.Connection,
    owner_id: str,
    session_id: str,
    clarification_id: str,
    expected_version: int,
    expected_payload: bytes,
    now: datetime,
    *,
    required: tuple[tuple[str, int], ...],
    allowed_sensitivities: tuple[str, ...],
    new_ref: str,
    new_expires_at: datetime,
) -> str:
    """Dentro de la transacción que crea la propuesta nacida de la aclaración.
    Comprueba TODO antes de mutar —la fila vigente con su versión y su carga,
    los candidatos exigidos y que la reserva de la sesión sea la de ESTA
    aclaración— y solo entonces borra la aclaración y re-liga la reserva al
    token nuevo, extendiendo su vencimiento al de la propuesta. 'ok' | 'gone'
    | 'changed' | 'candidate_unavailable' | 'candidate_changed' |
    'reservation_conflict'; nada distinto de 'ok' muta."""
    now_iso = to_utc_iso(now)
    fallo = _vigente_on_conn(
        conn, owner_id, session_id, clarification_id, expected_version, expected_payload, now_iso)
    if fallo is not None:
        return fallo
    fallo = check_clarification_candidates_on_conn(conn, owner_id, required, allowed_sensitivities)
    if fallo is not None:
        return fallo
    reserva = conn.execute(
        "SELECT reservation_id FROM proposal_reservations WHERE owner_id = ? AND session_id = ?"
        " AND domain = 'memory' AND proposal_ref = ? AND expires_at > ?",
        (owner_id, session_id, clarification_id, now_iso),
    ).fetchone()
    if reserva is None:
        return "reservation_conflict"
    conn.execute(
        f"DELETE FROM {TABLE} WHERE owner_id = ? AND session_id = ? AND id = ? AND row_version = ?",
        (owner_id, session_id, clarification_id, expected_version),
    )
    conn.execute(
        "UPDATE proposal_reservations SET proposal_ref = ?, expires_at = ? WHERE reservation_id = ?",
        (new_ref, to_utc_iso(new_expires_at), reserva["reservation_id"]),
    )
    return "ok"


class MemoryLinkClarificationsRepo:
    def __init__(self, db: Database) -> None:
        self._db = db

    @property
    def db(self) -> Database:
        return self._db

    async def get_by_session(self, owner_id: str, session_id: str) -> ClarificationRow | None:
        """La aclaración de la sesión, vigente o no: quien la atiende decide
        (una vencida no captura mensajes nuevos, pero se limpia al verla)."""
        row = await self._db.fetch_one(
            f"SELECT {_COLUMNS} FROM {TABLE} WHERE owner_id = ? AND session_id = ?",
            (owner_id, session_id),
        )
        return None if row is None else _row_to_model(row)

    async def exists_active(self, owner_id: str, session_id: str, now: datetime) -> bool:
        row = await self._db.fetch_one(
            f"SELECT 1 FROM {TABLE} WHERE owner_id = ? AND session_id = ? AND expires_at > ?",
            (owner_id, session_id, to_utc_iso(now)),
        )
        return row is not None

    async def choose(
        self,
        owner_id: str,
        session_id: str,
        clarification_id: str,
        expected_version: int,
        expected_payload: bytes,
        new_payload: bytes,
        now: datetime,
        *,
        required: tuple[tuple[str, int], ...],
        allowed_sensitivities: tuple[str, ...],
    ) -> str:
        """Registra una elección que NO completa la aclaración, en UNA
        transacción: la fila vigente con su versión y su carga exactas, los
        candidatos exigidos (la lista entera del lado elegido y la del que se
        mostrará) y solo entonces la carga nueva con `row_version + 1`. El
        vencimiento NO cambia. 'ok' | 'gone' | 'changed' |
        'candidate_unavailable' | 'candidate_changed'; nada distinto de 'ok'
        muta."""
        now_iso = to_utc_iso(now)

        def work(conn: sqlite3.Connection) -> str:
            with transaction(conn, immediate=True):
                fallo = _vigente_on_conn(
                    conn, owner_id, session_id, clarification_id, expected_version,
                    expected_payload, now_iso)
                if fallo is not None:
                    return fallo
                fallo = check_clarification_candidates_on_conn(
                    conn, owner_id, required, allowed_sensitivities)
                if fallo is not None:
                    return fallo
                cur = conn.execute(
                    f"UPDATE {TABLE} SET payload_ciphertext = ?, row_version = row_version + 1,"
                    " updated_at = ? WHERE owner_id = ? AND session_id = ? AND id = ?"
                    " AND row_version = ? AND payload_ciphertext = ?",
                    (new_payload, now_iso, owner_id, session_id, clarification_id,
                     expected_version, expected_payload),
                )
                return "ok" if cur.rowcount == 1 else "changed"

        return await self._db.run(work)

    async def check_choice(
        self,
        owner_id: str,
        session_id: str,
        clarification_id: str,
        expected_version: int,
        expected_payload: bytes,
        now: datetime,
        *,
        required: tuple[tuple[str, int], ...],
        allowed_sensitivities: tuple[str, ...],
    ) -> str:
        """Las mismas comprobaciones que `choose`, SIN mutar: la elección que
        completa la aclaración no persiste nada y aun así no puede aceptarse
        sobre una lista distinta de la que el usuario vio. Es una comprobación PREVIA,
        en su propia transacción: la de la transacción que consume la
        aclaración sigue siendo la que manda. 'ok' | 'gone' | 'changed' |
        'candidate_unavailable' | 'candidate_changed'."""
        now_iso = to_utc_iso(now)

        def work(conn: sqlite3.Connection) -> str:
            with transaction(conn):
                fallo = _vigente_on_conn(
                    conn, owner_id, session_id, clarification_id, expected_version,
                    expected_payload, now_iso)
                if fallo is not None:
                    return fallo
                return check_clarification_candidates_on_conn(
                    conn, owner_id, required, allowed_sensitivities) or "ok"

        return await self._db.run(work)

    async def delete_by_ref(
        self, owner_id: str, session_id: str, clarification_id: str, expected_version: int
    ) -> bool:
        """Cancelación condicionada: borra SOLO si la fila sigue siendo la que
        se leyó (id + `row_version`) y, en ese caso, libera su reserva por
        token, en una transacción. False si perdió la carrera: no toca nada."""

        def work(conn: sqlite3.Connection) -> bool:
            with transaction(conn, immediate=True):
                cur = conn.execute(
                    f"DELETE FROM {TABLE} WHERE owner_id = ? AND session_id = ? AND id = ?"
                    " AND row_version = ?",
                    (owner_id, session_id, clarification_id, expected_version),
                )
                if cur.rowcount != 1:
                    return False
                release_reservation_on_conn(conn, owner_id, session_id, clarification_id)
                return True

        return await self._db.run(work)
