"""Repositorio de `memories` y `memory_terms` (memoria funcional).

Transporta SOLO ciphertext del contenido; jamás cifra/descifra. Toda
consulta y mutación se acota por `owner_id`. Las transiciones llevan
precondición de estado + `row_version` (optimistic concurrency) y sus
términos/eventos van en la misma transacción. `repr` sin contenido.
"""

from __future__ import annotations

import sqlite3
import uuid
from collections.abc import Callable, Sequence
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator

from asuna.storage.db import Database, transaction
from asuna.storage.repos.context_cutoff import advance_cutoff_on_conn
from asuna.storage.repos.memory_audit import MemoryAuditRepo
from asuna.storage.repos.memory_confirm_ledger import (
    delete_memory_confirm_ledger_on_conn,
    upsert_confirm_ledger_on_conn,
)
from asuna.storage.repos.memory_exclusions import upsert_exclusion_on_conn
from asuna.storage.repos.memory_links import delete_links_by_endpoint_on_conn
from asuna.storage.repos.proposal_reservations import (
    release_reservation_on_conn,
)
from asuna.storage.timefmt import from_utc_iso, to_utc_iso


def _delete_active_selection_on_conn(
    conn: sqlite3.Connection, owner_id: str, session_id: str
) -> None:
    """Borra la selección pendiente de la sesión (si existe) y libera su
    reserva por token, dentro de una transacción existente."""
    sel = conn.execute(
        "SELECT id FROM memory_selections WHERE owner_id = ? AND session_id = ?",
        (owner_id, session_id),
    ).fetchone()
    if sel is None:
        return
    conn.execute(
        "DELETE FROM memory_selections WHERE owner_id = ? AND session_id = ?",
        (owner_id, session_id),
    )
    release_reservation_on_conn(conn, owner_id, session_id, sel["id"])


class MemoryRow(BaseModel):
    model_config = ConfigDict(frozen=True, populate_by_name=True)

    id: str
    owner_id: str
    status: str
    class_: str = Field(alias="class")
    sensitivity: str
    confirmation_stage: str | None = None
    proposal_kind: str | None = None
    target_id: str | None = None
    target_version: int | None = None
    content_ciphertext: bytes
    canonical_hmac: bytes
    category_general: str
    created_at: datetime
    updated_at: datetime
    confirmed_at: datetime | None = None
    expires_at: datetime | None = None
    review_due_at: datetime | None = None
    row_version: int = 0
    session_id: str | None = None
    idempotency_key: str

    @field_validator("content_ciphertext", mode="before")
    @classmethod
    def _bytes_only(cls, value: object) -> object:
        if not isinstance(value, bytes):
            raise ValueError("content_ciphertext debe ser bytes (ciphertext)")
        return value

    def __repr__(self) -> str:
        return (
            f"MemoryRow(id={self.id!r}, status={self.status!r}, "
            f"class={self.class_!r}, sensitivity={self.sensitivity!r})"
        )

    def __str__(self) -> str:
        return self.__repr__()


def _dt(value: str | None) -> datetime | None:
    return None if value is None else from_utc_iso(value)


def _iso(value: datetime | None) -> str | None:
    return None if value is None else to_utc_iso(value)


def _row_to_model(row: sqlite3.Row) -> MemoryRow:
    return MemoryRow(
        id=row["id"],
        owner_id=row["owner_id"],
        status=row["status"],
        **{"class": row["class"]},
        sensitivity=row["sensitivity"],
        confirmation_stage=row["confirmation_stage"],
        proposal_kind=row["proposal_kind"],
        target_id=row["target_id"],
        target_version=row["target_version"],
        content_ciphertext=row["content_ciphertext"],
        canonical_hmac=row["canonical_hmac"],
        category_general=row["category_general"],
        created_at=from_utc_iso(row["created_at"]),
        updated_at=from_utc_iso(row["updated_at"]),
        confirmed_at=_dt(row["confirmed_at"]),
        expires_at=_dt(row["expires_at"]),
        review_due_at=_dt(row["review_due_at"]),
        row_version=row["row_version"],
        session_id=row["session_id"],
        idempotency_key=row["idempotency_key"],
    )


_COLUMNS = (
    "id, owner_id, status, class, sensitivity, confirmation_stage,"
    " proposal_kind, target_id, target_version, content_ciphertext,"
    " canonical_hmac, category_general, created_at, updated_at, confirmed_at,"
    " expires_at, review_due_at, row_version, session_id, idempotency_key"
)


def _insert_params(row: MemoryRow) -> tuple:
    return (
        row.id,
        row.owner_id,
        row.status,
        row.class_,
        row.sensitivity,
        row.confirmation_stage,
        row.proposal_kind,
        row.target_id,
        row.target_version,
        row.content_ciphertext,
        row.canonical_hmac,
        row.category_general,
        to_utc_iso(row.created_at),
        to_utc_iso(row.updated_at),
        _iso(row.confirmed_at),
        _iso(row.expires_at),
        _iso(row.review_due_at),
        row.row_version,
        row.session_id,
        row.idempotency_key,
    )


def _insert_stmt(conn: sqlite3.Connection, row: MemoryRow) -> None:
    placeholders = ", ".join("?" for _ in range(20))
    conn.execute(
        f"INSERT INTO memories ({_COLUMNS}) VALUES ({placeholders})",
        _insert_params(row),
    )


def _insert_terms(
    conn: sqlite3.Connection,
    owner_id: str,
    memory_id: str,
    term_hmacs: tuple[bytes, ...],
) -> None:
    for term in term_hmacs:
        conn.execute(
            "INSERT INTO memory_terms (id, owner_id, memory_id, term_hmac)"
            " VALUES (?, ?, ?, ?)",
            (uuid.uuid4().hex, owner_id, memory_id, term),
        )


def sql_active_by_terms(
    owner_id: str,
    term_hmacs: tuple[bytes, ...],
    limit: int,
    *,
    sensitivities: tuple[str, ...] | None = None,
    category_general: str | None = None,
    min_distinct_terms: int | None = None,
    ids: tuple[str, ...] | None = None,
) -> tuple[str, tuple[object, ...]] | None:
    """Sentencia real de `find_active_by_terms` y sus parámetros (las pruebas
    auditan su plan). None si no puede haber resultados: sin términos, con
    una tupla vacía de sensibilidades o con una tupla vacía de ids."""
    if not term_hmacs:
        return None
    if sensitivities is not None and not sensitivities:
        return None
    if ids is not None and not ids:
        return None
    placeholders = ", ".join("?" for _ in term_hmacs)
    clauses = [
        "m.owner_id = ?",
        "m.status = 'active'",
        f"t.term_hmac IN ({placeholders})",
    ]
    params: list[object] = [owner_id, *term_hmacs]
    if sensitivities is not None:
        marcas = ", ".join("?" for _ in sensitivities)
        clauses.append(f"m.sensitivity IN ({marcas})")
        params.extend(sensitivities)
    if category_general is not None:
        clauses.append("m.category_general = ?")
        params.append(category_general)
    if ids is not None:
        clauses.append(f"m.id IN ({', '.join('?' for _ in ids)})")
        params.extend(ids)
    having = ""
    if min_distinct_terms is not None:
        having = " HAVING COUNT(DISTINCT t.term_hmac) >= ?"
        params.append(min_distinct_terms)
    params.append(limit)
    sql = (
        "SELECT m.*, COUNT(t.id) AS hits FROM memories m"
        " JOIN memory_terms t ON t.memory_id = m.id AND t.owner_id = m.owner_id"
        " WHERE " + " AND ".join(clauses) +
        " GROUP BY m.id" + having +
        " ORDER BY hits DESC, m.updated_at DESC, m.id"
        " LIMIT ?"
    )
    return sql, tuple(params)


def delete_expired_proposals_on_conn(
    conn: sqlite3.Connection, owner_id: str, session_id: str, now: datetime
) -> None:
    """Autocura: elimina propuestas EXPIRADAS de esta owner/session dentro de
    una transacción existente, para que una propuesta nueva no choque con el
    índice UNIQUE parcial (una propuesta por sesión). Solo borra las vencidas
    (expires_at <= now); una propuesta vigente la protege su reserva viva."""
    conn.execute(
        "DELETE FROM memories WHERE owner_id = ? AND session_id = ?"
        " AND status = 'proposed'"
        " AND expires_at IS NOT NULL AND expires_at <= ?",
        (owner_id, session_id, to_utc_iso(now)),
    )


# --- Paginación keyset del inventario activo (consolidación pre-voz) --------
#
# Orden TOTAL y determinista, idéntico al orden visual del inventario Desktop:
# rango de categoría (orden cerrado de `CategoryGeneral`), `updated_at` DESC y
# `id` ASC como desempate. La consulta queda ACOTADA en SQL (LIMIT + 1 para
# saber si hay más); nada se descifra aquí.
CATEGORIAS_ORDEN: tuple[str, ...] = (
    "cotidiano", "personas", "salud", "finanzas", "relaciones", "ubicacion",
    "otros",
)
_RANGO_CATEGORIA_SQL = (
    "CASE category_general "
    + " ".join(f"WHEN '{c}' THEN {i}" for i, c in enumerate(CATEGORIAS_ORDEN))
    + f" ELSE {len(CATEGORIAS_ORDEN)} END"
)


def sql_pagina_activa(con_cursor: bool) -> str:
    """SQL del keyset del inventario ACTIVO (compartido con las pruebas que
    auditan el plan de consulta). Orden total: rango de categoría,
    `updated_at` DESC, `id`. Con cursor: solo filas estrictamente posteriores.
    El índice de expresión 0014 (`idx_memories_active_rango`) sirve el ORDER
    BY sin TEMP B-TREE porque usa la MISMA expresión de rango."""
    sql = (
        f"SELECT *, {_RANGO_CATEGORIA_SQL} AS rango FROM memories"
        " WHERE owner_id = ? AND status = 'active'"
    )
    if con_cursor:
        sql += (
            f" AND ({_RANGO_CATEGORIA_SQL} > ? OR ({_RANGO_CATEGORIA_SQL} = ?"
            " AND (updated_at < ? OR (updated_at = ? AND id > ?))))"
        )
    return sql + f" ORDER BY {_RANGO_CATEGORIA_SQL}, updated_at DESC, id LIMIT ?"


class MemoriaKeyset(BaseModel):
    """Cursor keyset del inventario activo: la posición EXACTA de la última fila
    entregada (rango de categoría, `updated_at` en ISO UTC tal como está
    almacenado, e `id`). Tipado y estricto; opaco para la interfaz; jamás
    contiene contenido."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    rango: int = Field(ge=0)
    updated_at_iso: str = Field(min_length=1)
    id: str = Field(min_length=1)


def insert_proposal_on_conn(
    conn: sqlite3.Connection, row: MemoryRow, term_hmacs: tuple[bytes, ...]
) -> None:
    """Inserta una propuesta + sus términos dentro de una transacción
    existente (para componer con la reserva global en la misma transacción)."""
    _insert_stmt(conn, row)
    _insert_terms(conn, row.owner_id, row.id, term_hmacs)


def _before_forget_on_conn(
    conn: sqlite3.Connection, owner_id: str, where: str, params: Sequence[object]
) -> list[str]:
    """Limpieza previa al borrado de los recuerdos que cumplen `where`, en la
    MISMA transacción:

    - retira los registros de confirmación que apuntan a ellos, para que un
      «sí» repetido no afirme recordar algo olvidado;
    - libera las reservas de las propuestas de corrección que los apuntan.
      Las propuestas caen por cascada (`target_id`), pero su reserva no: sin
      esto la sesión quedaba ocupada por una propuesta inexistente hasta que
      caducara.

    Devuelve las sesiones cuya propuesta de corrección cae con el borrado."""
    delete_memory_confirm_ledger_on_conn(
        conn, owner_id, f"SELECT id FROM memories WHERE {where}", tuple(params)
    )
    sessions: list[str] = []
    for pending in conn.execute(
        "SELECT id, session_id FROM memories WHERE owner_id = ?"
        " AND status = 'proposed' AND target_id IN"
        f" (SELECT id FROM memories WHERE {where})",
        (owner_id, *params),
    ).fetchall():
        if pending["session_id"] is not None:
            release_reservation_on_conn(
                conn, owner_id, pending["session_id"], pending["id"]
            )
            sessions.append(pending["session_id"])
    return sessions


def _active_duplicate_of_proposal(
    conn: sqlite3.Connection, owner_id: str, proposal_id: str, version: int
) -> bool:
    """¿Hay un recuerdo ACTIVO distinto con la misma clase y forma canónica
    que esta propuesta (en la versión esperada)? Lo que `idx_memories_dedup`
    rechazaría al activarla."""
    return conn.execute(
        "SELECT 1 FROM memories p JOIN memories d"
        " ON d.owner_id = p.owner_id AND d.class = p.class"
        " AND d.canonical_hmac = p.canonical_hmac AND d.id != p.id"
        " WHERE p.owner_id = ? AND p.id = ? AND p.row_version = ?"
        " AND p.status = 'proposed' AND d.status = 'active' LIMIT 1",
        (owner_id, proposal_id, version),
    ).fetchone() is not None


def active_version_on_conn(
    conn: sqlite3.Connection, owner_id: str, memory_id: str
) -> int | None:
    """`row_version` del recuerdo ACTIVO, sobre la MISMA conexión (para
    verificar una precondición de versión dentro de la transacción de la
    reserva). None si no existe o no está activo. Solo metadatos."""
    row = conn.execute(
        "SELECT row_version FROM memories WHERE owner_id = ? AND id = ?"
        " AND status = 'active'",
        (owner_id, memory_id),
    ).fetchone()
    return None if row is None else row["row_version"]



def sql_active_memory_by_id(n_sensitivities: int | None, with_category: bool) -> str:
    """Sentencia real de la lectura puntual de un recuerdo ACTIVO por id (M2-C;
    las pruebas auditan su plan). Parámetros: `(owner, id[, *sensibilidades]
    [, categoría])`. Es una búsqueda por la clave primaria, de uno en uno: una
    lista `IN` de ids con `status = 'active'` hace que SQLite recorra el rango
    de todos los recuerdos activos del propietario (medido)."""
    sql = (
        f"SELECT {_COLUMNS} FROM memories WHERE owner_id = ? AND id = ?"
        " AND status = 'active'"
    )
    if n_sensitivities is not None:
        sql += " AND sensitivity IN (" + ", ".join("?" * n_sensitivities) + ")"
    if with_category:
        sql += " AND category_general = ?"
    return sql


def active_memory_row_on_conn(
    conn: sqlite3.Connection,
    owner_id: str,
    memory_id: str,
    *,
    sensitivities: tuple[str, ...] | None = None,
    category_general: str | None = None,
) -> MemoryRow | None:
    """Recuerdo ACTIVO por id, sobre la MISMA conexión (M2-C), con las puertas
    en claro de sensibilidad y categoría aplicadas EN SQL antes de entregar el
    sobre. None si no existe, no está activo o no pasa las puertas: quien
    llama no puede distinguir los tres casos. `ValueError` si la fila está
    malformada (incluida una marca de tiempo guardada como BLOB, que al
    interpretarla daría `TypeError`)."""
    if sensitivities is not None and not sensitivities:
        return None
    params: list[object] = [owner_id, memory_id]
    if sensitivities is not None:
        params.extend(sensitivities)
    if category_general is not None:
        params.append(category_general)
    row = conn.execute(
        sql_active_memory_by_id(
            None if sensitivities is None else len(sensitivities),
            category_general is not None,
        ),
        params,
    ).fetchone()
    if row is None:
        return None
    try:
        return _row_to_model(row)
    except (TypeError, ValueError) as error:
        raise ValueError("fila de recuerdo malformada") from error


class MemoriesRepo:
    def __init__(self, db: Database) -> None:
        self._db = db

    @property
    def db(self) -> Database:
        """Misma Database compartida por los repos coordinados (p. ej. para
        construir el ledger de confirmación sin re-inyectarlo)."""
        return self._db

    async def get(self, owner_id: str, memory_id: str) -> MemoryRow | None:
        row = await self._db.fetch_one(
            "SELECT * FROM memories WHERE owner_id = ? AND id = ?",
            (owner_id, memory_id),
        )
        return None if row is None else _row_to_model(row)

    async def get_active_if_version(
        self, owner_id: str, memory_id: str, expected_version: int
    ) -> MemoryRow | None:
        """Lectura versionada para revelar/leer sin exponer una versión nueva:
        devuelve la fila SOLO si está activa Y su `row_version` coincide. None
        si desapareció o cambió (la interfaz lo trata como obsoleto y exige
        empezar de nuevo, jamás revela el contenido de la versión nueva)."""
        row = await self._db.fetch_one(
            "SELECT * FROM memories WHERE owner_id = ? AND id = ?"
            " AND status = 'active' AND row_version = ?",
            (owner_id, memory_id, expected_version),
        )
        return None if row is None else _row_to_model(row)

    async def list_active(
        self, owner_id: str, class_: str | None = None
    ) -> list[MemoryRow]:
        if class_ is None:
            rows = await self._db.fetch_all(
                "SELECT * FROM memories WHERE owner_id = ? AND status = 'active'"
                " ORDER BY updated_at DESC, id",
                (owner_id,),
            )
        else:
            rows = await self._db.fetch_all(
                "SELECT * FROM memories WHERE owner_id = ? AND status = 'active'"
                " AND class = ? ORDER BY updated_at DESC, id",
                (owner_id, class_),
            )
        return [_row_to_model(row) for row in rows]

    async def list_active_page(
        self,
        owner_id: str,
        *,
        limit: int,
        after: MemoriaKeyset | None = None,
    ) -> tuple[list[MemoryRow], MemoriaKeyset | None]:
        """Página del inventario ACTIVO por keyset (consolidación pre-voz).

        Devuelve a lo sumo `limit` filas en el orden total (rango de
        categoría, `updated_at` DESC, `id`) y el cursor de la siguiente
        página, o None si no hay más. Con `after`, solo filas estrictamente
        posteriores a esa posición: sin duplicados ni pérdidas aunque haya
        timestamps iguales (desempate por `id`). Consulta acotada en SQL
        (`LIMIT limit + 1`); sin descifrado."""
        if limit < 1:
            raise ValueError("limit debe ser al menos 1")
        sql = sql_pagina_activa(after is not None)
        params: list[object] = [owner_id]
        if after is not None:
            params += [
                after.rango, after.rango, after.updated_at_iso,
                after.updated_at_iso, after.id,
            ]
        params.append(limit + 1)
        raw = await self._db.fetch_all(sql, tuple(params))
        pagina = raw[:limit]
        siguiente: MemoriaKeyset | None = None
        if len(raw) > limit and pagina:
            ultimo = pagina[-1]
            siguiente = MemoriaKeyset(
                rango=int(ultimo["rango"]),
                updated_at_iso=str(ultimo["updated_at"]),
                id=str(ultimo["id"]),
            )
        return [_row_to_model(row) for row in pagina], siguiente

    async def count_active_by_category(self, owner_id: str) -> dict[str, int]:
        """Conteo de recuerdos ACTIVOS por categoría, en SQL y SIN descifrar:
        permite anunciar «visibles / total» sin cargar el inventario."""
        rows = await self._db.fetch_all(
            "SELECT category_general AS categoria, COUNT(*) AS n FROM memories"
            " WHERE owner_id = ? AND status = 'active' GROUP BY category_general",
            (owner_id,),
        )
        return {str(row["categoria"]): int(row["n"]) for row in rows}

    async def find_active_by_terms(
        self,
        owner_id: str,
        term_hmacs: tuple[bytes, ...],
        limit: int = 20,
        *,
        sensitivities: tuple[str, ...] | None = None,
        category_general: str | None = None,
        min_distinct_terms: int | None = None,
        ids: tuple[str, ...] | None = None,
    ) -> list[MemoryRow]:
        """Recuerdos activos con al menos un término coincidente, ordenados
        por número de coincidencias y recencia. Acotado por owner.

        Los filtros ELEGIBLES van en SQL, ANTES de `LIMIT` (M1-A): una fila
        que de todos modos no puede recuperarse —sensibilidad fuera de la
        puerta o categoría distinta de la pedida— no ocupa cupo ni desplaza a
        una permitida que sí coincide. Son columnas en claro (`sensitivity`,
        `category_general`); aquí no se descifra nada, y quien llama sigue
        comprobando la autorización antes de abrir el sobre. `None` = sin
        filtro (conducta previa); una tupla vacía de sensibilidades = nada.

        `min_distinct_terms` (M2-D) exige, también ANTES de `LIMIT`, que el
        recuerdo tenga al menos ese número de términos DISTINTOS de la
        consulta (`HAVING`); con el total de términos, todos. Se cuentan
        distintos para que una fila de término repetida no simule otro.

        `ids` (M2-D2) restringe, también ANTES de `LIMIT`, a esos recuerdos
        (los candidatos que el usuario vio en una aclaración): un término presente
        en más de `limit` recuerdos no deja fuera a uno mostrado. `None` = sin
        restricción; una tupla vacía = nada, sin consultar."""
        consulta = sql_active_by_terms(
            owner_id, term_hmacs, limit, sensitivities=sensitivities,
            category_general=category_general, min_distinct_terms=min_distinct_terms, ids=ids,
        )
        if consulta is None:
            return []
        rows = await self._db.fetch_all(*consulta)
        return [_row_to_model(row) for row in rows]

    async def find_pending_by_session(
        self, owner_id: str, session_id: str, now: datetime
    ) -> MemoryRow | None:
        row = await self._db.fetch_one(
            "SELECT * FROM memories WHERE owner_id = ? AND session_id = ?"
            " AND status = 'proposed' AND (expires_at IS NULL OR expires_at > ?)"
            " ORDER BY created_at LIMIT 1",
            (owner_id, session_id, to_utc_iso(now)),
        )
        return None if row is None else _row_to_model(row)

    async def dedup_exists(
        self, owner_id: str, class_: str, canonical_hmac: bytes
    ) -> bool:
        row = await self._db.fetch_one(
            "SELECT 1 FROM memories WHERE owner_id = ? AND class = ?"
            " AND canonical_hmac = ? AND status = 'active' LIMIT 1",
            (owner_id, class_, canonical_hmac),
        )
        return row is not None

    async def insert_proposal(
        self, row: MemoryRow, term_hmacs: tuple[bytes, ...]
    ) -> None:
        """Alta de una propuesta (status='proposed') con sus términos, en una
        transacción. La coordinación global vive en la reserva (commit 2);
        aquí solo la fila de memoria."""

        def work(conn: sqlite3.Connection) -> None:
            with transaction(conn):
                _insert_stmt(conn, row)
                _insert_terms(conn, row.owner_id, row.id, term_hmacs)

        await self._db.run(work)

    async def insert_correction_proposal_consuming_selection(
        self,
        owner_id: str,
        session_id: str,
        selection_id: str,
        selection_version: int,
        now: datetime,
        row: MemoryRow,
        term_hmacs: tuple[bytes, ...],
    ) -> str:
        """Convierte una selección VIGENTE en una propuesta de corrección en
        UNA transacción, exigiendo que la reserva re-ligada sea EXACTAMENTE la
        de esta selección de memoria. Devuelve 'ok' | 'selection_gone' |
        'selection_changed' | 'reservation_conflict'; en los tres últimos no
        muta nada (la reserva nueva de otro dominio jamás se toca).

        Todas las comprobaciones ocurren ANTES de mutar: leer y consumir la
        selección, exigirla vigente, comparar id + row_version, y re-ligar la
        reserva SOLO si es la de esta selección (owner+session+domain='memory'+
        proposal_ref=selection_id) con exactamente una fila afectada. Ante
        ausencia, expiración, versión distinta o token distinto: nada se
        inserta ni se modifica (rollback efectivo por no mutar)."""
        now_iso = to_utc_iso(now)

        def work(conn: sqlite3.Connection) -> str:
            with transaction(conn, immediate=True):
                sel = conn.execute(
                    "SELECT row_version, expires_at FROM memory_selections"
                    " WHERE owner_id = ? AND session_id = ? AND id = ?",
                    (owner_id, session_id, selection_id),
                ).fetchone()
                if sel is None:
                    return "selection_gone"
                if sel["expires_at"] <= now_iso:
                    return "selection_gone"  # expirada: no vigente
                if sel["row_version"] != selection_version:
                    return "selection_changed"
                # Re-liga la reserva SOLO si es la de ESTA selección de memoria.
                # El filtro por domain='memory' y proposal_ref=selection_id
                # impide reescribir el token de una reserva nueva de reminder
                # (carrera ABA con una selección expirada).
                updated = conn.execute(
                    "UPDATE proposal_reservations SET proposal_ref = ?"
                    " WHERE owner_id = ? AND session_id = ? AND domain = 'memory'"
                    " AND proposal_ref = ?",
                    (row.id, owner_id, session_id, selection_id),
                ).rowcount
                if updated != 1:
                    return "reservation_conflict"
                conn.execute(
                    "DELETE FROM memory_selections WHERE owner_id = ?"
                    " AND session_id = ? AND id = ?",
                    (owner_id, session_id, selection_id),
                )
                _insert_stmt(conn, row)
                _insert_terms(conn, owner_id, row.id, term_hmacs)
                return "ok"

        return await self._db.run(work)

    async def transition(
        self,
        owner_id: str,
        memory_id: str,
        expected_version: int,
        updates: dict[str, object],
    ) -> bool:
        """Actualiza con precondición (id + owner + row_version) y bump de
        versión. False si la precondición falló (carrera perdida)."""
        allowed = {
            "status",
            "confirmation_stage",
            "confirmed_at",
            "expires_at",
            "review_due_at",
            "session_id",
            "updated_at",
        }
        unknown = set(updates) - allowed
        if unknown:
            raise ValueError(f"Columnas no permitidas: {unknown}")

        def work(conn: sqlite3.Connection) -> bool:
            columns = ["row_version = row_version + 1"]
            values: list[object] = []
            for key, value in updates.items():
                columns.append(f"{key} = ?")
                values.append(
                    to_utc_iso(value) if isinstance(value, datetime) else value
                )
            with transaction(conn):
                cursor = conn.execute(
                    f"UPDATE memories SET {', '.join(columns)}"
                    " WHERE owner_id = ? AND id = ? AND row_version = ?",
                    (*values, owner_id, memory_id, expected_version),
                )
                return cursor.rowcount == 1

        return await self._db.run(work)

    async def delete_proposal(self, owner_id: str, memory_id: str) -> bool:
        """Borrado físico de una propuesta (sus términos caen por cascada)."""
        count = await self._db.execute(
            "DELETE FROM memories WHERE owner_id = ? AND id = ?"
            " AND status = 'proposed'",
            (owner_id, memory_id),
        )
        return count == 1

    async def activate_create(
        self,
        owner_id: str,
        session_id: str,
        memory_id: str,
        expected_version: int,
        review_due: datetime | None,
        now: datetime,
        ledger_expires: datetime,
    ) -> str:
        """Activa una propuesta de creación en UNA transacción: precondición
        de versión, libera la reserva por token (proposal_ref = memory_id) y
        escribe el ledger de idempotencia. Todo o nada: nunca queda un
        recuerdo activo con la reserva colgada ni sin evidencia registrada.
        Devuelve 'activated' | 'stale' (precondición de versión perdida) |
        'duplicate' (entre proponer y confirmar se activó uno igual en la
        misma clase: la propuesta se consume y se libera la reserva, sin
        ledger, en vez de chocar con `idx_memories_dedup`)."""

        def work(conn: sqlite3.Connection) -> str:
            with transaction(conn, immediate=True):
                if _active_duplicate_of_proposal(
                    conn, owner_id, memory_id, expected_version
                ):
                    conn.execute(
                        "DELETE FROM memories WHERE owner_id = ? AND id = ?"
                        " AND status = 'proposed'",
                        (owner_id, memory_id),
                    )
                    release_reservation_on_conn(
                        conn, owner_id, session_id, memory_id
                    )
                    return "duplicate"
                cursor = conn.execute(
                    "UPDATE memories SET status = 'active',"
                    " confirmation_stage = NULL, session_id = NULL,"
                    " confirmed_at = ?, review_due_at = ?,"
                    " row_version = row_version + 1, updated_at = ?"
                    " WHERE owner_id = ? AND id = ? AND row_version = ?"
                    " AND status = 'proposed'",
                    (to_utc_iso(now), _iso(review_due), to_utc_iso(now),
                     owner_id, memory_id, expected_version),
                )
                if cursor.rowcount != 1:
                    return "stale"
                release_reservation_on_conn(
                    conn, owner_id, session_id, memory_id
                )
                upsert_confirm_ledger_on_conn(
                    conn, owner_id, session_id, memory_id,
                    "memory_saved", memory_id, now, ledger_expires,
                )
                return "activated"

        return await self._db.run(work)

    async def apply_correction(
        self,
        owner_id: str,
        session_id: str,
        proposal_id: str,
        target_id: str,
        target_version: int,
        new_ciphertext: bytes,
        new_canonical: bytes,
        new_terms: tuple[bytes, ...],
        new_sensitivity: str,
        new_category_general: str,
        new_review_due: datetime | None,
        now: datetime,
        ledger_expires: datetime,
    ) -> str:
        """Aplica una corrección confirmada en UNA transacción: verifica el
        target activo con la versión esperada, reemplaza en sitio
        ciphertext/canonical/terms + sensibilidad/categoría/revisión (para que
        las columnas en claro sigan coincidiendo con el sobre autenticado) +
        bump de versión, borra físicamente la propuesta, avanza el corte de
        contexto, LIBERA la reserva por token y escribe el ledger de
        idempotencia. Devuelve 'applied' | 'target_gone' | 'target_changed' |
        'duplicate' (el texto nuevo coincide con otro recuerdo activo de la
        misma clase). En esos tres últimos también libera la reserva (la
        propuesta se consume) y no escribe ledger. No conserva el contenido anterior."""

        def work(conn: sqlite3.Connection) -> str:
            with transaction(conn, immediate=True):
                target = conn.execute(
                    "SELECT row_version, class FROM memories WHERE owner_id = ?"
                    " AND id = ? AND status = 'active'",
                    (owner_id, target_id),
                ).fetchone()
                if target is None:
                    conn.execute(
                        "DELETE FROM memories WHERE owner_id = ? AND id = ?",
                        (owner_id, proposal_id),
                    )
                    release_reservation_on_conn(
                        conn, owner_id, session_id, proposal_id
                    )
                    return "target_gone"
                if target["row_version"] != target_version:
                    conn.execute(
                        "DELETE FROM memories WHERE owner_id = ? AND id = ?",
                        (owner_id, proposal_id),
                    )
                    release_reservation_on_conn(
                        conn, owner_id, session_id, proposal_id
                    )
                    return "target_changed"
                # El texto nuevo ya es el de OTRO recuerdo activo de la misma
                # clase: se consume la propuesta sin tocar el target, en vez
                # de chocar con `idx_memories_dedup` y dejarla atascada.
                if conn.execute(
                    "SELECT 1 FROM memories WHERE owner_id = ? AND class = ?"
                    " AND canonical_hmac = ? AND status = 'active' AND id != ?"
                    " LIMIT 1",
                    (owner_id, target["class"], new_canonical, target_id),
                ).fetchone() is not None:
                    conn.execute(
                        "DELETE FROM memories WHERE owner_id = ? AND id = ?",
                        (owner_id, proposal_id),
                    )
                    release_reservation_on_conn(
                        conn, owner_id, session_id, proposal_id
                    )
                    return "duplicate"
                # Reemplazo en sitio (sin copia del contenido anterior). La
                # sensibilidad/categoría se recalculan del contenido nuevo y se
                # guardan aquí, para no dejar la columna en claro desalineada
                # del sobre (el ligado tipo-AAD lo verificaría al abrir).
                conn.execute(
                    "UPDATE memories SET content_ciphertext = ?,"
                    " canonical_hmac = ?, sensitivity = ?,"
                    " category_general = ?, review_due_at = ?,"
                    " row_version = row_version + 1, updated_at = ?"
                    " WHERE owner_id = ? AND id = ?",
                    (new_ciphertext, new_canonical, new_sensitivity,
                     new_category_general, _iso(new_review_due),
                     to_utc_iso(now), owner_id, target_id),
                )
                conn.execute(
                    "DELETE FROM memory_terms WHERE owner_id = ?"
                    " AND memory_id = ?",
                    (owner_id, target_id),
                )
                _insert_terms(conn, owner_id, target_id, new_terms)
                conn.execute(
                    "DELETE FROM memories WHERE owner_id = ? AND id = ?",
                    (owner_id, proposal_id),
                )
                # La versión anterior pudo mencionarse: avanza el corte de
                # contexto en la MISMA transacción (invalidación).
                advance_cutoff_on_conn(conn, owner_id, now)
                release_reservation_on_conn(
                    conn, owner_id, session_id, proposal_id
                )
                upsert_confirm_ledger_on_conn(
                    conn, owner_id, session_id, proposal_id,
                    "memory_corrected", target_id, now, ledger_expires,
                )
                return "applied"

        return await self._db.run(work)

    async def reject_and_exclude(
        self,
        owner_id: str,
        session_id: str,
        memory_id: str,
        category_general: str,
        content_hmac: bytes,
        rejected_at: datetime,
        expires_at: datetime,
        expected_version: int | None = None,
    ) -> bool:
        """Rechazo en UNA transacción: borra la propuesta, registra/renueva la
        exclusión (UPSERT) y libera la reserva por token. Nunca queda una
        exclusión creada con la propuesta todavía confirmable, ni viceversa.
        False si la propuesta ya no existía (igualmente libera la reserva).
        Con `expected_version`, exige `row_version` exacto: una tarjeta vieja
        (etapa anterior) devuelve False → la interfaz refresca en vez de
        rechazar a ciegas. El release por token nunca toca una reserva ajena."""

        def work(conn: sqlite3.Connection) -> bool:
            with transaction(conn, immediate=True):
                clauses = ["owner_id = ?", "id = ?", "status = 'proposed'"]
                params: list[object] = [owner_id, memory_id]
                if expected_version is not None:
                    clauses.append("row_version = ?")
                    params.append(expected_version)
                cursor = conn.execute(
                    f"DELETE FROM memories WHERE {' AND '.join(clauses)}",
                    tuple(params),
                )
                deleted = cursor.rowcount == 1
                if deleted:
                    upsert_exclusion_on_conn(
                        conn, owner_id, category_general, content_hmac,
                        rejected_at, expires_at,
                    )
                # Liberar por token solo si consumimos la propuesta, o en la
                # vía legacy sin versión (limpieza idempotente). En la vía
                # versionada obsoleta (row existe con otra versión) NO se
                # libera: la reserva puede pertenecer al estado más nuevo de
                # la MISMA propuesta y liberarla la dejaría huérfana.
                if deleted or expected_version is None:
                    release_reservation_on_conn(
                        conn, owner_id, session_id, memory_id
                    )
                return deleted

        return await self._db.run(work)

    async def cancel_proposal(
        self,
        owner_id: str,
        session_id: str,
        memory_id: str,
        expected_version: int | None = None,
    ) -> bool:
        """Cancela una propuesta (sin exclusión) y libera su reserva por token,
        en UNA transacción. Idempotente: si ya no existe, solo suelta la
        reserva. Con `expected_version`, solo cancela/libera si la versión
        coincide (referencia versionada); una obsoleta devuelve False sin tocar
        la reserva del estado nuevo. Devuelve si borró la propuesta."""

        def work(conn: sqlite3.Connection) -> bool:
            with transaction(conn, immediate=True):
                clauses = ["owner_id = ?", "id = ?", "status = 'proposed'"]
                params: list[object] = [owner_id, memory_id]
                if expected_version is not None:
                    clauses.append("row_version = ?")
                    params.append(expected_version)
                cursor = conn.execute(
                    f"DELETE FROM memories WHERE {' AND '.join(clauses)}",
                    tuple(params),
                )
                deleted = cursor.rowcount == 1
                if deleted or expected_version is None:
                    release_reservation_on_conn(
                        conn, owner_id, session_id, memory_id
                    )
                return deleted

        return await self._db.run(work)

    async def same_content(
        self, owner_id: str, canonical_hmacs: tuple[bytes, ...], except_id: str
    ) -> MemoryRow | None:
        """El más viejo de los recuerdos activos que dicen lo mismo, sin contar
        `except_id`. Uno por clase en `canonical_hmacs`, para comparar entre clases."""
        marks = ", ".join("?" for _ in canonical_hmacs)
        row = await self._db.fetch_one(
            "SELECT * FROM memories WHERE owner_id = ? AND status = 'active' AND id != ?"
            f" AND canonical_hmac IN ({marks}) ORDER BY created_at, id LIMIT 1",
            (owner_id, except_id, *canonical_hmacs),
        )
        return None if row is None else _row_to_model(row)

    async def take_shared(
        self,
        row: MemoryRow,
        term_hmacs: tuple[bytes, ...],
        expected_version: int | None,
        now: datetime,
    ) -> int | None:
        """Guarda un recuerdo que ya se confirmó en otro aparato (memoria
        compartida). Con `expected_version` reemplaza en sitio al activo de ese
        id, como una corrección: exige esa versión y avanza el corte de
        contexto. Sin ella, lo da de alta. Devuelve la versión que quedó, o None
        si cambió mientras tanto o ya hay otro igual en esa clase."""

        def work(conn: sqlite3.Connection) -> int | None:
            with transaction(conn, immediate=True):
                twin = conn.execute(
                    "SELECT 1 FROM memories WHERE owner_id = ? AND class = ?"
                    " AND canonical_hmac = ? AND status = 'active' AND id != ?",
                    (row.owner_id, row.class_, row.canonical_hmac, row.id),
                ).fetchone()
                if twin is not None:
                    return None
                current = conn.execute(
                    "SELECT row_version, status FROM memories WHERE owner_id = ? AND id = ?",
                    (row.owner_id, row.id),
                ).fetchone()
                if expected_version is None:
                    if current is not None:
                        return None
                    _insert_stmt(conn, row)
                    _insert_terms(conn, row.owner_id, row.id, term_hmacs)
                    return row.row_version
                if (current is None or current["status"] != "active"
                        or current["row_version"] != expected_version):
                    return None
                conn.execute(
                    "UPDATE memories SET content_ciphertext = ?, canonical_hmac = ?,"
                    " sensitivity = ?, category_general = ?, review_due_at = ?,"
                    " row_version = row_version + 1, updated_at = ?"
                    " WHERE owner_id = ? AND id = ?",
                    (row.content_ciphertext, row.canonical_hmac, row.sensitivity,
                     row.category_general, _iso(row.review_due_at),
                     to_utc_iso(row.updated_at), row.owner_id, row.id),
                )
                conn.execute(
                    "DELETE FROM memory_terms WHERE owner_id = ? AND memory_id = ?",
                    (row.owner_id, row.id),
                )
                _insert_terms(conn, row.owner_id, row.id, term_hmacs)
                advance_cutoff_on_conn(conn, row.owner_id, now)
                return expected_version + 1

        return await self._db.run(work)

    async def forget_one(
        self,
        owner_id: str,
        memory_id: str,
        category_general: str,
        now: datetime,
        *,
        expected_version: int,
        session_id: str | None = None,
        link_endpoint: bytes | None = None,
        released_sessions: list[str] | None = None,
    ) -> bool:
        """Olvido individual: borrado físico del recuerdo (terms y propuestas
        de corrección que lo apuntan caen por cascada) + stub de auditoría
        sin contenido + avance del corte de contexto, en UNA transacción. Si
        se da `session_id`, también consume en la MISMA transacción la
        selección pendiente de esa sesión y su reserva (para que nunca quede
        un recuerdo olvidado con la selección todavía activa).

        `expected_version` es OBLIGATORIO: el borrado exige `row_version`
        exacto, de modo que una referencia destructiva vieja no borre un
        recuerdo que fue corregido a otra versión (rowcount 0 → False, sin
        mutar nada). Los callers resuelven una referencia id + row_version.

        `link_endpoint` (M2-B1): digest keyed del recuerdo como extremo de
        enlace; con él, sus enlaces se retiran en ESTA transacción.

        `released_sessions`: si se da, recibe DESPUÉS del commit las sesiones
        cuya propuesta de corrección cayó con el olvido (para avisarlas)."""
        released: list[str] = []

        def work(conn: sqlite3.Connection) -> bool:
            with transaction(conn, immediate=True):
                released[:] = _before_forget_on_conn(
                    conn, owner_id,
                    "owner_id = ? AND id = ? AND status = 'active'"
                    " AND row_version = ?",
                    (owner_id, memory_id, expected_version),
                )
                cursor = conn.execute(
                    "DELETE FROM memories WHERE owner_id = ? AND id = ?"
                    " AND status = 'active' AND row_version = ?",
                    (owner_id, memory_id, expected_version),
                )
                if cursor.rowcount != 1:
                    released.clear()
                    return False
                MemoryAuditRepo.insert_stub(
                    conn,
                    MemoryAuditRepo(self._db).stub_params(
                        owner_id, category_general, now, "forgotten"
                    ),
                )
                advance_cutoff_on_conn(conn, owner_id, now)
                if link_endpoint is not None:
                    delete_links_by_endpoint_on_conn(conn, owner_id, link_endpoint)
                if session_id is not None:
                    _delete_active_selection_on_conn(conn, owner_id, session_id)
                return True

        done = await self._db.run(work)
        if done and released_sessions is not None:
            released_sessions.extend(released)
        return done

    async def forget_where(
        self,
        owner_id: str,
        now: datetime,
        operation: str,
        *,
        category_general: str | None = None,
        start_utc: datetime | None = None,
        end_utc: datetime | None = None,
        audit_category: str = "otros",
        link_endpoint_of: Callable[[str], bytes] | None = None,
    ) -> int:
        """Olvido por categoría o periodo: borra en bloque los activos que
        cumplan el filtro + stub agregado + corte, en UNA transacción.

        `link_endpoint_of` (M2-B1): digest keyed de extremo por id; con él,
        los enlaces de cada recuerdo borrado se retiran en ESTA transacción
        (los ids se leen antes del borrado, dentro de ella)."""

        def work(conn: sqlite3.Connection) -> int:
            clauses = ["owner_id = ?", "status = 'active'"]
            params: list[object] = [owner_id]
            if category_general is not None:
                clauses.append("category_general = ?")
                params.append(category_general)
            if start_utc is not None:
                clauses.append("created_at >= ?")
                params.append(to_utc_iso(start_utc))
            if end_utc is not None:
                clauses.append("created_at <= ?")
                params.append(to_utc_iso(end_utc))
            where = " AND ".join(clauses)
            with transaction(conn):
                borrados: list[str] = []
                if link_endpoint_of is not None:
                    borrados = [
                        r["id"] for r in conn.execute(
                            f"SELECT id FROM memories WHERE {where}", params
                        ).fetchall()
                    ]
                _before_forget_on_conn(
                    conn, owner_id, where, params
                )
                count = conn.execute(
                    f"DELETE FROM memories WHERE {where}", params
                ).rowcount
                for memory_id in borrados:
                    delete_links_by_endpoint_on_conn(
                        conn, owner_id, link_endpoint_of(memory_id)
                    )
                if count > 0:
                    MemoryAuditRepo.insert_stub(
                        conn,
                        MemoryAuditRepo(self._db).stub_params(
                            owner_id, audit_category, now, operation
                        ),
                    )
                    advance_cutoff_on_conn(conn, owner_id, now)
                return count

        return await self._db.run(work)

    async def count_active_where(
        self,
        owner_id: str,
        *,
        category_general: str | None = None,
        start_utc: datetime | None = None,
        end_utc: datetime | None = None,
    ) -> int:
        clauses = ["owner_id = ?", "status = 'active'"]
        params: list[object] = [owner_id]
        if category_general is not None:
            clauses.append("category_general = ?")
            params.append(category_general)
        if start_utc is not None:
            clauses.append("created_at >= ?")
            params.append(to_utc_iso(start_utc))
        if end_utc is not None:
            clauses.append("created_at <= ?")
            params.append(to_utc_iso(end_utc))
        row = await self._db.fetch_one(
            f"SELECT COUNT(*) AS n FROM memories WHERE {' AND '.join(clauses)}",
            params,
        )
        return row["n"]
