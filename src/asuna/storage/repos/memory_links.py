"""Repositorio de `memory_links` (M2-B1): enlaces explícitos `relacionado_con`
entre recuerdos activos del mismo propietario.

Transporta SOLO la carga sellada del enlace y los digests keyed de sus dos
extremos; jamás cifra, descifra ni conoce ids de recuerdos en claro. Toda
consulta y mutación se acota por `owner_id`. Las transiciones llevan
precondición de estado + `row_version` y sus efectos (liberar la reserva,
borrar la propuesta rechazada) van en la misma transacción. `repr` sin carga.

Búsqueda por extremo: dos búsquedas por índice unidas (`UNION`), porque el
extremo puede estar en cualquiera de las dos columnas del par canónico. Con
`(endpoint_low = ? OR endpoint_high = ?)` SQLite usaba el índice solo por
propietario y recorría todos sus enlaces; una prueba fija el plan. El límite
del recorrido acotado va EN la consulta, conservando el orden total; SQL
sigue examinando y ordenando todas las filas del extremo antes de limitar.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator

from asuna.storage.db import Database, transaction
from asuna.storage.repos.memory_confirm_ledger import (
    delete_link_confirm_ledger_on_conn,
    upsert_confirm_ledger_on_conn,
)
from asuna.storage.repos.proposal_reservations import release_reservation_on_conn
from asuna.storage.timefmt import from_utc_iso, to_utc_iso

TABLE = "memory_links"

_COLUMNS = (
    "id, owner_id, status, endpoint_low, endpoint_high, payload_ciphertext,"
    " created_at, updated_at, expires_at, session_id, row_version"
)

_UNIQUE_PAIR_MARK = "endpoint_low, memory_links.endpoint_high"


class MemoryLinkRow(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str
    owner_id: str
    status: str
    endpoint_low: bytes
    endpoint_high: bytes
    payload_ciphertext: bytes
    created_at: datetime
    updated_at: datetime
    expires_at: datetime | None = None
    session_id: str | None = None
    row_version: int = Field(default=0, ge=0)

    @field_validator("endpoint_low", "endpoint_high", "payload_ciphertext", mode="before")
    @classmethod
    def _bytes_only(cls, value: object) -> object:
        if not isinstance(value, bytes):
            raise ValueError("los digests y la carga deben ser bytes")
        return value

    def __repr__(self) -> str:  # sin carga ni digests
        return (
            f"MemoryLinkRow(id={self.id!r}, status={self.status!r}, "
            f"row_version={self.row_version})"
        )

    def __str__(self) -> str:
        return self.__repr__()


class LinkKeyset(BaseModel):
    """Cursor opaco del listado: posición exacta en (updated_at DESC, id)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    updated_at_iso: str = Field(min_length=1)
    id: str = Field(min_length=1)


def canonical_pair(digest_a: bytes, digest_b: bytes) -> tuple[bytes, bytes]:
    """Par canónico (menor, mayor) por orden de bytes. Un autoenlace no tiene
    par canónico."""
    if digest_a == digest_b:
        raise ValueError("un recuerdo no se relaciona consigo mismo")
    return (digest_a, digest_b) if digest_a < digest_b else (digest_b, digest_a)


def _dt(value: str | None) -> datetime | None:
    return None if value is None else from_utc_iso(value)


def _iso(value: datetime | None) -> str | None:
    return None if value is None else to_utc_iso(value)


def _row_to_model(row: sqlite3.Row) -> MemoryLinkRow:
    return MemoryLinkRow(
        id=row["id"], owner_id=row["owner_id"], status=row["status"],
        endpoint_low=row["endpoint_low"], endpoint_high=row["endpoint_high"],
        payload_ciphertext=row["payload_ciphertext"],
        created_at=from_utc_iso(row["created_at"]),
        updated_at=from_utc_iso(row["updated_at"]),
        expires_at=_dt(row["expires_at"]), session_id=row["session_id"],
        row_version=row["row_version"],
    )


def _insert_stmt(conn: sqlite3.Connection, row: MemoryLinkRow) -> None:
    conn.execute(
        f"INSERT INTO {TABLE} ({_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            row.id, row.owner_id, row.status, row.endpoint_low, row.endpoint_high,
            row.payload_ciphertext, to_utc_iso(row.created_at), to_utc_iso(row.updated_at),
            _iso(row.expires_at), row.session_id, row.row_version,
        ),
    )


def insert_link_proposal_on_conn(conn: sqlite3.Connection, row: MemoryLinkRow) -> None:
    """Inserta una propuesta dentro de una transacción existente (la de la
    reserva global)."""
    if row.status != "proposed":
        raise ValueError("solo se insertan propuestas por esta vía")
    _insert_stmt(conn, row)


def delete_expired_link_proposals_on_conn(
    conn: sqlite3.Connection, owner_id: str, session_id: str, now: datetime
) -> None:
    conn.execute(
        f"DELETE FROM {TABLE} WHERE owner_id = ? AND session_id = ?"
        " AND status = 'proposed' AND expires_at IS NOT NULL AND expires_at <= ?",
        (owner_id, session_id, to_utc_iso(now)),
    )


def delete_links_by_endpoint_on_conn(
    conn: sqlite3.Connection, owner_id: str, endpoint: bytes
) -> int:
    """Retira TODOS los enlaces (propuestos o activos) en los que participa un
    extremo, dentro de la transacción del olvido del recuerdo. Dos borrados,
    uno por índice. Una propuesta retirada libera además su reserva global
    por token, para no dejar la sesión bloqueada hasta el TTL. Devuelve
    cuántas filas cayeron."""
    propuestas = conn.execute(
        f"SELECT id, session_id FROM {TABLE} WHERE owner_id = ? AND status = 'proposed'"
        " AND (endpoint_low = ? OR endpoint_high = ?)",
        (owner_id, endpoint, endpoint),
    ).fetchall()
    for propuesta in propuestas:
        if propuesta["session_id"] is not None:
            release_reservation_on_conn(conn, owner_id, propuesta["session_id"], propuesta["id"])
    # M2-D3: al desaparecer un enlace desaparece su registro de confirmación,
    # en la MISMA transacción y sin lápidas. Sin registro no se recuerda una
    # relación que ya no existe ni queda su asociación histórica.
    afectados = conn.execute(
        f"SELECT id FROM {TABLE} WHERE owner_id = ? AND (endpoint_low = ? OR endpoint_high = ?)",
        (owner_id, endpoint, endpoint),
    ).fetchall()
    delete_link_confirm_ledger_on_conn(
        conn, owner_id, tuple(fila["id"] for fila in afectados))
    low = conn.execute(
        f"DELETE FROM {TABLE} WHERE owner_id = ? AND endpoint_low = ?",
        (owner_id, endpoint),
    ).rowcount
    high = conn.execute(
        f"DELETE FROM {TABLE} WHERE owner_id = ? AND endpoint_high = ?",
        (owner_id, endpoint),
    ).rowcount
    return low + high


def check_proposal_endpoints_on_conn(
    conn: sqlite3.Connection,
    owner_id: str,
    endpoints: tuple[tuple[str, int, bytes], ...],
    allowed_sensitivities: tuple[str, ...],
) -> str | None:
    """Dentro de la transacción que reserva e inserta una propuesta: vuelve a
    comprobar que cada extremo que respalda la vista previa sigue ACTIVO, del
    propietario, con sensibilidad relacionable, con la MISMA versión y el
    MISMO sobre que se abrieron. 'endpoint_unavailable' (no existe, no está
    activo o ya no es relacionable: indistinguibles) | 'endpoint_changed' |
    None si todo sigue igual."""
    for memory_id, version, ciphertext in endpoints:
        r = conn.execute(
            "SELECT row_version, sensitivity, content_ciphertext FROM memories"
            " WHERE owner_id = ? AND id = ? AND status = 'active'",
            (owner_id, memory_id),
        ).fetchone()
        if r is None or r["sensitivity"] not in allowed_sensitivities:
            return "endpoint_unavailable"
        if int(r["row_version"]) != version or bytes(r["content_ciphertext"]) != ciphertext:
            return "endpoint_changed"
    return None


def check_reconfirm_target_on_conn(
    conn: sqlite3.Connection,
    owner_id: str,
    target_id: str,
    version: int,
    payload: bytes,
    pair: tuple[bytes, bytes],
) -> str | None:
    """Dentro de la transacción de una propuesta de reconfirmación: el enlace
    objetivo sigue ACTIVO, con la versión, la carga y el par que se
    autenticaron al preparar la vista previa. 'link_gone' | 'link_changed' |
    'target_discordant' | None."""
    r = conn.execute(
        f"SELECT row_version, payload_ciphertext, endpoint_low, endpoint_high FROM {TABLE}"
        " WHERE owner_id = ? AND id = ? AND status = 'active'",
        (owner_id, target_id),
    ).fetchone()
    if r is None:
        return "link_gone"
    if int(r["row_version"]) != version:
        return "link_changed"
    if bytes(r["payload_ciphertext"]) != payload or (
        bytes(r["endpoint_low"]), bytes(r["endpoint_high"])
    ) != tuple(pair):
        return "target_discordant"
    return None


_SQL_LINKS_OF = (
    f"SELECT {_COLUMNS} FROM {TABLE}"
    " WHERE owner_id = ? AND status = 'active' AND endpoint_low = ?"
    " UNION "
    f"SELECT {_COLUMNS} FROM {TABLE}"
    " WHERE owner_id = ? AND status = 'active' AND endpoint_high = ?"
    " ORDER BY updated_at DESC, id"
)


def sql_links_of(limited: bool) -> str:
    """Sentencia real de la búsqueda por extremo (las pruebas auditan su plan).
    Parámetros: (owner, digest, owner, digest[, limit])."""
    return _SQL_LINKS_OF + (" LIMIT ?" if limited else "")



# Lectura puntual de un enlace ACTIVO por id (M2-C; las pruebas auditan su plan).
SQL_ACTIVE_LINK_BY_ID = (
    f"SELECT id, row_version, payload_ciphertext, endpoint_low, endpoint_high FROM {TABLE}"
    " WHERE owner_id = ? AND id = ? AND status = 'active'"
)


def links_of_on_conn(
    conn: sqlite3.Connection, owner_id: str, endpoint: bytes, *, limit: int
) -> list[sqlite3.Row]:
    """La MISMA sentencia auditada que `MemoryLinksRepo.links_of(limit=…)`,
    sobre la conexión dada y SIN mapear a modelo, para que una fila corrupta no
    tumbe a las demás. Solo enlaces ACTIVOS: una propuesta nunca se sigue.
    El límite va en SQL; SQL sigue examinando y ordenando todas las filas del
    extremo antes de limitar."""
    if limit < 1:
        raise ValueError("limit debe ser >= 1")
    return conn.execute(
        sql_links_of(True), (owner_id, endpoint, owner_id, endpoint, limit)
    ).fetchall()


def active_link_on_conn(
    conn: sqlite3.Connection, owner_id: str, link_id: str
) -> sqlite3.Row | None:
    """Enlace ACTIVO por id, sobre la MISMA conexión, en bruto."""
    return conn.execute(SQL_ACTIVE_LINK_BY_ID, (owner_id, link_id)).fetchone()


def _is_active_pair_conflict(error: sqlite3.IntegrityError) -> bool:
    """Solo la unicidad del par activo es «ya existe»; cualquier otra violación
    de integridad se propaga tal cual."""
    return "UNIQUE constraint failed" in str(error) and _UNIQUE_PAIR_MARK in str(error)


class MemoryLinksRepo:
    def __init__(self, db: Database) -> None:
        self._db = db

    @property
    def db(self) -> Database:
        return self._db

    # --- altas y lecturas ---------------------------------------------------

    async def insert(self, row: MemoryLinkRow) -> None:
        """Alta directa (propuesta o activa) en su propia transacción. El
        servicio inserta las propuestas dentro de la reserva global con
        `insert_link_proposal_on_conn`; esta vía es para composición y
        pruebas."""

        def work(conn: sqlite3.Connection) -> None:
            with transaction(conn):
                _insert_stmt(conn, row)

        await self._db.run(work)

    async def get(self, owner_id: str, link_id: str) -> MemoryLinkRow | None:
        row = await self._db.fetch_one(
            f"SELECT {_COLUMNS} FROM {TABLE} WHERE owner_id = ? AND id = ?",
            (owner_id, link_id),
        )
        return None if row is None else _row_to_model(row)

    async def find_pending_by_session(
        self, owner_id: str, session_id: str, now: datetime
    ) -> MemoryLinkRow | None:
        row = await self._db.fetch_one(
            f"SELECT {_COLUMNS} FROM {TABLE} WHERE owner_id = ? AND session_id = ?"
            " AND status = 'proposed' AND (expires_at IS NULL OR expires_at > ?)"
            " ORDER BY created_at LIMIT 1",
            (owner_id, session_id, to_utc_iso(now)),
        )
        return None if row is None else _row_to_model(row)

    async def find_proposal_by_session(
        self, owner_id: str, session_id: str
    ) -> MemoryLinkRow | None:
        """La propuesta de la sesión, expirada o no: quien confirma decide si
        la da por vencida (y la retira) o la activa."""
        row = await self._db.fetch_one(
            f"SELECT {_COLUMNS} FROM {TABLE} WHERE owner_id = ? AND session_id = ?"
            " AND status = 'proposed' ORDER BY created_at LIMIT 1",
            (owner_id, session_id),
        )
        return None if row is None else _row_to_model(row)

    async def find_active_ids_by_prefix(self, owner_id: str, prefix: str) -> list[str]:
        """Ids de enlaces ACTIVOS que empiezan por `prefix` (solo hex): sin
        descifrar nada. Para resolver un prefijo de la CLI."""
        if not prefix or not all(c in "0123456789abcdef" for c in prefix.lower()):
            return []
        rows = await self._db.fetch_all(
            f"SELECT id FROM {TABLE} WHERE owner_id = ? AND status = 'active'"
            " AND id LIKE ? ORDER BY id",
            (owner_id, prefix.lower() + "%"),
        )
        return [str(r["id"]) for r in rows]

    async def find_active_by_pair(
        self, owner_id: str, low: bytes, high: bytes
    ) -> MemoryLinkRow | None:
        """El enlace ACTIVO del par canónico, si existe (el índice único parcial
        garantiza como mucho uno). M2-D: para saber si un duplicado sigue
        vigente o necesita reconfirmarse."""
        row = await self._db.fetch_one(
            f"SELECT {_COLUMNS} FROM {TABLE} WHERE owner_id = ? AND endpoint_low = ?"
            " AND endpoint_high = ? AND status = 'active' LIMIT 1",
            (owner_id, low, high),
        )
        return None if row is None else _row_to_model(row)

    async def active_pair_exists(self, owner_id: str, low: bytes, high: bytes) -> bool:
        row = await self._db.fetch_one(
            f"SELECT 1 FROM {TABLE} WHERE owner_id = ? AND endpoint_low = ?"
            " AND endpoint_high = ? AND status = 'active' LIMIT 1",
            (owner_id, low, high),
        )
        return row is not None

    # --- búsqueda por extremo y listado --------------------------------------

    async def links_of(
        self, owner_id: str, endpoint: bytes, *, limit: int | None = None
    ) -> list[MemoryLinkRow]:
        """Enlaces ACTIVOS de un extremo por sus índices, en el orden total
        (`updated_at` DESC, `id`). `limit=None` enumera todos (inventario,
        auditoría); con límite, SQL devuelve como mucho `limit`."""
        params: tuple = (owner_id, endpoint, owner_id, endpoint)
        if limit is not None:
            if limit < 1:
                raise ValueError("limit debe ser al menos 1")
            params += (limit,)
        rows = await self._db.fetch_all(sql_links_of(limit is not None), params)
        return [_row_to_model(r) for r in rows]

    async def count_links_of(self, owner_id: str, endpoint: bytes) -> int:
        """Grado del extremo: cota inferior de las filas que SQL examina."""
        row = await self._db.fetch_one(
            f"SELECT COUNT(*) AS n FROM (SELECT id FROM {TABLE} WHERE owner_id = ?"
            " AND status = 'active' AND endpoint_low = ? UNION"
            f" SELECT id FROM {TABLE} WHERE owner_id = ? AND status = 'active'"
            " AND endpoint_high = ?)",
            (owner_id, endpoint, owner_id, endpoint),
        )
        return int(row["n"])

    async def list_active_page(
        self, owner_id: str, *, limit: int, after: LinkKeyset | None = None
    ) -> tuple[list[MemoryLinkRow], LinkKeyset | None]:
        """Página del listado ACTIVO por keyset en (updated_at DESC, id): sin
        duplicados ni pérdidas aunque haya marcas de tiempo iguales."""
        if limit < 1:
            raise ValueError("limit debe ser al menos 1")
        sql = f"SELECT {_COLUMNS} FROM {TABLE} WHERE owner_id = ? AND status = 'active'"
        params: list[object] = [owner_id]
        if after is not None:
            sql += " AND (updated_at < ? OR (updated_at = ? AND id > ?))"
            params += [after.updated_at_iso, after.updated_at_iso, after.id]
        sql += " ORDER BY updated_at DESC, id LIMIT ?"
        params.append(limit + 1)
        raw = await self._db.fetch_all(sql, tuple(params))
        pagina = raw[:limit]
        siguiente: LinkKeyset | None = None
        if len(raw) > limit and pagina:
            ultimo = pagina[-1]
            siguiente = LinkKeyset(updated_at_iso=str(ultimo["updated_at"]), id=str(ultimo["id"]))
        return [_row_to_model(r) for r in pagina], siguiente

    # --- transiciones ---------------------------------------------------------

    def _check_endpoints(
        self, conn: sqlite3.Connection, owner_id: str,
        endpoints: tuple[tuple[str, int], tuple[str, int]],
    ) -> str | None:
        for memory_id, version in endpoints:
            r = conn.execute(
                "SELECT row_version FROM memories WHERE owner_id = ? AND id = ?"
                " AND status = 'active'",
                (owner_id, memory_id),
            ).fetchone()
            if r is None:
                return "endpoint_gone"
            if int(r["row_version"]) != version:
                return "endpoint_changed"
        return None

    @staticmethod
    def _drop_proposal(conn: sqlite3.Connection, owner_id: str, session_id: str, link_id: str) -> None:
        conn.execute(f"DELETE FROM {TABLE} WHERE owner_id = ? AND id = ?", (owner_id, link_id))
        release_reservation_on_conn(conn, owner_id, session_id, link_id)

    async def activate(
        self,
        owner_id: str,
        session_id: str,
        link_id: str,
        expected_version: int,
        *,
        a_id: str,
        a_version: int,
        b_id: str,
        b_version: int,
        pair: tuple[bytes, bytes],
        expected_payload: bytes,
        now: datetime,
        ledger_expires: datetime,
    ) -> str:
        """Activa una propuesta en UNA transacción, sin efectos parciales.

        'activated' | 'no_proposal' (no existe, otra sesión, otra versión o
        CAS perdido) | 'pair_mismatch' (los digests indexados no son los del
        par autenticado: no se toca nada) | 'discordant' (la carga ya no es
        la que el servicio validó: no se toca nada) | 'expired' |
        'endpoint_gone' | 'endpoint_changed' | 'already_exists'. En los
        cuatro últimos la propuesta se borra y su reserva se libera en la
        misma transacción. `expected_payload` liga la validación de la
        carga, hecha fuera, a esta escritura."""
        now_iso = to_utc_iso(now)

        def work(conn: sqlite3.Connection) -> str:
            try:
                with transaction(conn, immediate=True):
                    row = conn.execute(
                        f"SELECT {_COLUMNS} FROM {TABLE} WHERE owner_id = ? AND id = ?"
                        " AND session_id = ? AND status = 'proposed'",
                        (owner_id, link_id, session_id),
                    ).fetchone()
                    if row is None or int(row["row_version"]) != expected_version:
                        return "no_proposal"
                    if (row["endpoint_low"], row["endpoint_high"]) != tuple(pair):
                        return "pair_mismatch"
                    if bytes(row["payload_ciphertext"]) != expected_payload:
                        return "discordant"
                    if row["expires_at"] is not None and row["expires_at"] <= now_iso:
                        self._drop_proposal(conn, owner_id, session_id, link_id)
                        return "expired"
                    fallo = self._check_endpoints(
                        conn, owner_id, ((a_id, a_version), (b_id, b_version)))
                    if fallo is not None:
                        self._drop_proposal(conn, owner_id, session_id, link_id)
                        return fallo
                    if conn.execute(
                        f"SELECT 1 FROM {TABLE} WHERE owner_id = ? AND endpoint_low = ?"
                        " AND endpoint_high = ? AND status = 'active' LIMIT 1",
                        (owner_id, pair[0], pair[1]),
                    ).fetchone() is not None:
                        self._drop_proposal(conn, owner_id, session_id, link_id)
                        return "already_exists"
                    cur = conn.execute(
                        f"UPDATE {TABLE} SET status = 'active', session_id = NULL,"
                        " expires_at = NULL, row_version = row_version + 1, updated_at = ?"
                        " WHERE owner_id = ? AND id = ? AND status = 'proposed'"
                        " AND row_version = ? AND payload_ciphertext = ?",
                        (now_iso, owner_id, link_id, expected_version, expected_payload),
                    )
                    if cur.rowcount != 1:
                        return "no_proposal"
                    release_reservation_on_conn(conn, owner_id, session_id, link_id)
                    # M2-D3: el resultado se registra ATÓMICAMENTE con la
                    # operación, así que un «sí» repetido puede recordarlo sin
                    # volver a ejecutarlo. Solo identificadores y fechas.
                    upsert_confirm_ledger_on_conn(
                        conn, owner_id, session_id, link_id, "link_saved", link_id,
                        now, ledger_expires, link_operation="created",
                        link_version=expected_version + 1)
                    return "activated"
            except sqlite3.IntegrityError as error:
                # Carrera perdida contra otra activación del mismo par: el
                # índice único la rechazó y la transacción quedó deshecha.
                if _is_active_pair_conflict(error):
                    return "already_exists"
                raise

        return await self._db.run(work)

    async def reseal_active(
        self,
        owner_id: str,
        session_id: str,
        proposal_id: str,
        expected_proposal_version: int,
        target_id: str,
        expected_target_version: int,
        *,
        a_id: str,
        a_version: int,
        b_id: str,
        b_version: int,
        pair: tuple[bytes, bytes],
        new_payload: bytes,
        expected_proposal_payload: bytes,
        expected_target_payload: bytes,
        now: datetime,
        ledger_expires: datetime,
    ) -> str:
        """Reconfirmación: resella un enlace ACTIVO con la carga nueva (versiones
        vigentes de los dos extremos) y consume la propuesta, en UNA
        transacción. 'reconfirmed' | 'no_proposal' | 'pair_mismatch' |
        'discordant' | 'target_discordant' | 'expired' | 'link_gone' |
        'link_changed' | 'endpoint_gone' | 'endpoint_changed'.

        Las cargas de la propuesta y del objetivo tienen que seguir siendo
        las que el servicio autenticó (`expected_*_payload`): si no, no se
        resella ni se repara nada y la propuesta NO se consume."""
        now_iso = to_utc_iso(now)

        def work(conn: sqlite3.Connection) -> str:
            with transaction(conn, immediate=True):
                prop = conn.execute(
                    f"SELECT {_COLUMNS} FROM {TABLE} WHERE owner_id = ? AND id = ?"
                    " AND session_id = ? AND status = 'proposed'",
                    (owner_id, proposal_id, session_id),
                ).fetchone()
                if prop is None or int(prop["row_version"]) != expected_proposal_version:
                    return "no_proposal"
                if (prop["endpoint_low"], prop["endpoint_high"]) != tuple(pair):
                    return "pair_mismatch"
                if bytes(prop["payload_ciphertext"]) != expected_proposal_payload:
                    return "discordant"
                if prop["expires_at"] is not None and prop["expires_at"] <= now_iso:
                    self._drop_proposal(conn, owner_id, session_id, proposal_id)
                    return "expired"
                target = conn.execute(
                    f"SELECT {_COLUMNS} FROM {TABLE} WHERE owner_id = ? AND id = ?"
                    " AND status = 'active'",
                    (owner_id, target_id),
                ).fetchone()
                if target is None:
                    self._drop_proposal(conn, owner_id, session_id, proposal_id)
                    return "link_gone"
                if int(target["row_version"]) != expected_target_version:
                    self._drop_proposal(conn, owner_id, session_id, proposal_id)
                    return "link_changed"
                if (target["endpoint_low"], target["endpoint_high"]) != tuple(pair):
                    return "pair_mismatch"
                if bytes(target["payload_ciphertext"]) != expected_target_payload:
                    return "target_discordant"
                fallo = self._check_endpoints(
                    conn, owner_id, ((a_id, a_version), (b_id, b_version)))
                if fallo is not None:
                    self._drop_proposal(conn, owner_id, session_id, proposal_id)
                    return fallo
                cur = conn.execute(
                    f"UPDATE {TABLE} SET payload_ciphertext = ?, row_version = row_version + 1,"
                    " updated_at = ? WHERE owner_id = ? AND id = ? AND status = 'active'"
                    " AND row_version = ? AND payload_ciphertext = ?",
                    (new_payload, now_iso, owner_id, target_id, expected_target_version,
                     expected_target_payload),
                )
                if cur.rowcount != 1:
                    return "link_changed"
                self._drop_proposal(conn, owner_id, session_id, proposal_id)
                # La evidencia de reconfirmar es IDÉNTICA a la de crear
                # (`link_saved`, mismo id): la operación y la versión
                # resultante son lo único que las distingue después.
                upsert_confirm_ledger_on_conn(
                    conn, owner_id, session_id, proposal_id, "link_saved", target_id,
                    now, ledger_expires, link_operation="reconfirmed",
                    link_version=expected_target_version + 1)
                return "reconfirmed"

        return await self._db.run(work)

    async def delete_proposal(self, owner_id: str, session_id: str, link_id: str) -> bool:
        """Rechazo o cancelación: borra la propuesta y libera su reserva por
        token, en una transacción. False si no existía."""

        def work(conn: sqlite3.Connection) -> bool:
            with transaction(conn, immediate=True):
                cur = conn.execute(
                    f"DELETE FROM {TABLE} WHERE owner_id = ? AND id = ?"
                    " AND session_id = ? AND status = 'proposed'",
                    (owner_id, link_id, session_id),
                )
                release_reservation_on_conn(conn, owner_id, session_id, link_id)
                return cur.rowcount == 1

        return await self._db.run(work)

    async def delete_active(
        self, owner_id: str, link_id: str, *, expected_version: int
    ) -> bool:
        """Desvincular: borra un enlace ACTIVO con `row_version` exacto. No toca
        ningún recuerdo. False si no existe o cambió."""

        def work(conn: sqlite3.Connection) -> bool:
            with transaction(conn, immediate=True):
                cur = conn.execute(
                    f"DELETE FROM {TABLE} WHERE owner_id = ? AND id = ?"
                    " AND status = 'active' AND row_version = ?",
                    (owner_id, link_id, expected_version),
                )
                if cur.rowcount != 1:
                    return False
                # Con el enlace se va su registro de confirmación (M2-D3).
                delete_link_confirm_ledger_on_conn(conn, owner_id, (link_id,))
                return True

        return await self._db.run(work)
