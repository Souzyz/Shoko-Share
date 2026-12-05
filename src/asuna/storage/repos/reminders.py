"""Repositorio tipado de `reminders` y `reminder_events` (Bloque 3B).

Reglas:
- Este repositorio transporta EXCLUSIVAMENTE ciphertext del contenido
  (`content_ciphertext: bytes`). El cifrado/descifrado vive en el servicio
  (vía `security/FieldCrypto`); aquí jamás entra texto plano del
  recordatorio, y los `repr` de las filas no exponen el ciphertext.
- Toda transición de estado y su evento se escriben EN LA MISMA
  TRANSACCIÓN (decisión 9 del usuario), con precondición de estado en el WHERE:
  rowcount 0 significa que otra parte ganó la carrera y NO se escribe
  evento alguno.
- El claim es un UPDATE condicional único: atómico dentro del proceso por
  el hilo dedicado de `Database` y entre procesos por el candado de
  escritura de SQLite (transacción explícita + busy_timeout).
- La deduplicación de entregas es el índice único parcial de
  `notification_submitted`: violarlo produce `DuplicateSubmissionError`.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator

from asuna.core.reminders.models import (
    DuplicateSubmissionError,
    ReminderEventKind,
    ReminderStatus,
)
from asuna.storage.db import Database, transaction
from asuna.storage.timefmt import from_utc_iso, to_utc_iso

_STATUS_VALUES = frozenset(status.value for status in ReminderStatus)
_EVENT_VALUES = frozenset(kind.value for kind in ReminderEventKind)


class ReminderRow(BaseModel):
    """Fila de `reminders`. Contenido SOLO cifrado."""

    model_config = ConfigDict(frozen=True)

    id: str = Field(min_length=1)
    content_ciphertext: bytes
    timezone: str = Field(min_length=1)
    local_time: str = Field(min_length=1)
    recurrence_kind: str
    time_local: str | None = None
    days_of_week: str | None = None  # "0,3" (0=lunes … 6=domingo)
    day_of_month: int | None = None
    monthly_policy: str | None = None
    interval_seconds: int | None = None
    until_utc: datetime | None = None
    next_fire_utc: datetime | None = None
    status: str
    attempt_count: int = Field(default=0, ge=0)
    claimed_by: str | None = None
    lease_expires_utc: datetime | None = None
    idempotency_key: str = Field(min_length=1)
    created_at: datetime
    updated_at: datetime
    # Optimistic concurrency (migración 0012): sube en cada mutación de la
    # fila; una tarjeta Desktop la exige para no actuar sobre otra ocurrencia.
    row_version: int = Field(default=0, ge=0)

    @field_validator("content_ciphertext", mode="before")
    @classmethod
    def _bytes_only(cls, value: object) -> object:
        if not isinstance(value, bytes):
            raise ValueError(
                "content_ciphertext debe ser bytes (ciphertext), nunca texto"
            )
        return value

    @field_validator("status")
    @classmethod
    def _valid_status(cls, value: str) -> str:
        if value not in _STATUS_VALUES:
            raise ValueError(f"status desconocido: {value!r}")
        return value

    def __repr__(self) -> str:  # sin ciphertext ni metadatos sensibles
        return f"ReminderRow(id={self.id!r}, status={self.status!r})"

    def __str__(self) -> str:
        return self.__repr__()


class ReminderEventRow(BaseModel):
    """Fila de `reminder_events`. `detail_kind` es un identificador tipado
    (p. ej. categoría de error del adapter), jamás texto libre."""

    model_config = ConfigDict(frozen=True)

    id: int | None = None
    reminder_id: str = Field(min_length=1)
    event_kind: str
    occurrence_utc: datetime | None = None
    detail_kind: str | None = None
    missed_count: int = Field(default=0, ge=0)
    occurred_at: datetime

    @field_validator("event_kind")
    @classmethod
    def _valid_kind(cls, value: str) -> str:
        if value not in _EVENT_VALUES:
            raise ValueError(f"event_kind desconocido: {value!r}")
        return value


# --- Paginación keyset del tablero activo (consolidación pre-voz) -----------
#
# La sección se calcula en SQL con los tres instantes fijados por la secuencia
# de páginas (ver `list_active_page`). `nf` ordena el próximo disparo con NULL
# al final ('~' es mayor que cualquier dígito en comparación binaria).
_SECCION_SQL = (
    "CASE WHEN status = 'delivered'"
    " OR (next_fire_utc IS NOT NULL AND next_fire_utc <= ?) THEN 0"
    " WHEN next_fire_utc IS NOT NULL AND next_fire_utc >= ?"
    " AND next_fire_utc < ? THEN 1 ELSE 2 END"
)
_NF_SQL = "COALESCE(next_fire_utc, '~')"


_FILTRO_VENTANA_SQL = (
    " FROM reminders"
    " WHERE status IN ('scheduled', 'claimed', 'delivered')"
    " AND next_fire_utc IS NOT NULL"
    " AND next_fire_utc >= ? AND next_fire_utc < ?"
)


def sql_pagina_activa_tablero(con_cursor: bool) -> str:
    """SQL del keyset del tablero ACTIVO (compartido con las pruebas que
    auditan el plan). La sección y `nf` se calculan en una CTE con la
    referencia; orden (sección, nf, id)."""
    sql = (
        "WITH activos AS ("
        f"SELECT *, {_SECCION_SQL} AS seccion, {_NF_SQL} AS nf FROM reminders"
        " WHERE status IN ('scheduled', 'claimed', 'delivered')"
        ") SELECT * FROM activos"
    )
    if con_cursor:
        sql += (
            " WHERE seccion > ? OR (seccion = ?"
            " AND (nf > ? OR (nf = ? AND id > ?)))"
        )
    return sql + " ORDER BY seccion, nf, id LIMIT ?"


def sql_ventana_activa() -> str:
    """SQL de la ventana de HOY (activos con próximo disparo en [ini, fin))."""
    return "SELECT *" + _FILTRO_VENTANA_SQL + " ORDER BY next_fire_utc, id LIMIT ?"


class RecordatorioKeyset(BaseModel):
    """Cursor keyset del tablero activo: posición EXACTA de la última fila
    entregada (sección, próximo disparo ISO UTC o '~', `id`). Tipado y
    estricto; opaco para la interfaz; jamás contiene contenido."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    seccion: int = Field(ge=0, le=2)
    nf: str = Field(min_length=1)
    id: str = Field(min_length=1)


def _row_to_reminder(row: sqlite3.Row) -> ReminderRow:
    return ReminderRow(
        id=row["id"],
        content_ciphertext=row["content_ciphertext"],
        timezone=row["timezone"],
        local_time=row["local_time"],
        recurrence_kind=row["recurrence_kind"],
        time_local=row["time_local"],
        days_of_week=row["days_of_week"],
        day_of_month=row["day_of_month"],
        monthly_policy=row["monthly_policy"],
        interval_seconds=row["interval_seconds"],
        until_utc=_maybe_dt(row["until_utc"]),
        next_fire_utc=_maybe_dt(row["next_fire_utc"]),
        status=row["status"],
        attempt_count=row["attempt_count"],
        claimed_by=row["claimed_by"],
        lease_expires_utc=_maybe_dt(row["lease_expires_utc"]),
        idempotency_key=row["idempotency_key"],
        created_at=from_utc_iso(row["created_at"]),
        updated_at=from_utc_iso(row["updated_at"]),
        row_version=row["row_version"],
    )


def _row_to_event(row: sqlite3.Row) -> ReminderEventRow:
    return ReminderEventRow(
        id=row["id"],
        reminder_id=row["reminder_id"],
        event_kind=row["event_kind"],
        occurrence_utc=_maybe_dt(row["occurrence_utc"]),
        detail_kind=row["detail_kind"],
        missed_count=row["missed_count"],
        occurred_at=from_utc_iso(row["occurred_at"]),
    )


def _maybe_dt(value: str | None) -> datetime | None:
    return None if value is None else from_utc_iso(value)


def _maybe_iso(value: datetime | None) -> str | None:
    return None if value is None else to_utc_iso(value)


def _insert_event(conn: sqlite3.Connection, event: ReminderEventRow) -> None:
    conn.execute(
        "INSERT INTO reminder_events"
        " (reminder_id, event_kind, occurrence_utc, detail_kind,"
        "  missed_count, occurred_at)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        (
            event.reminder_id,
            event.event_kind,
            _maybe_iso(event.occurrence_utc),
            event.detail_kind,
            event.missed_count,
            to_utc_iso(event.occurred_at),
        ),
    )


class RemindersRepo:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def insert(
        self, reminder: ReminderRow, event: ReminderEventRow
    ) -> None:
        """Alta del recordatorio confirmado + su evento, atómicos."""

        def work(conn: sqlite3.Connection) -> None:
            with transaction(conn):
                conn.execute(
                    "INSERT INTO reminders"
                    " (id, content_ciphertext, timezone, local_time,"
                    "  recurrence_kind, time_local, days_of_week,"
                    "  day_of_month, monthly_policy, interval_seconds,"
                    "  until_utc, next_fire_utc, status, attempt_count,"
                    "  claimed_by, lease_expires_utc, idempotency_key,"
                    "  created_at, updated_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,"
                    " ?, ?, ?, ?)",
                    (
                        reminder.id,
                        reminder.content_ciphertext,
                        reminder.timezone,
                        reminder.local_time,
                        reminder.recurrence_kind,
                        reminder.time_local,
                        reminder.days_of_week,
                        reminder.day_of_month,
                        reminder.monthly_policy,
                        reminder.interval_seconds,
                        _maybe_iso(reminder.until_utc),
                        _maybe_iso(reminder.next_fire_utc),
                        reminder.status,
                        reminder.attempt_count,
                        reminder.claimed_by,
                        _maybe_iso(reminder.lease_expires_utc),
                        reminder.idempotency_key,
                        to_utc_iso(reminder.created_at),
                        to_utc_iso(reminder.updated_at),
                    ),
                )
                _insert_event(conn, event)

        await self._db.run(work)

    async def confirm_insert(
        self,
        reminder: ReminderRow,
        event: ReminderEventRow,
        pending_action_id: str,
        now: datetime,
        expected_version: int | None = None,
    ) -> bool:
        """Confirmación atómica (decisión 9): consumir la pending_action
        (solo si sigue pendiente y VIGENTE: una expirada jamás revive),
        crear el recordatorio y su evento — todo o nada. False si la
        acción ya no estaba disponible (expirada, consumida o carrera). Con
        `expected_version`, exige además `row_version` exacto: una tarjeta de
        propuesta vieja no confirma una propuesta que cambió tras una fusión."""

        def work(conn: sqlite3.Connection) -> bool:
            with transaction(conn):
                clauses = ["id = ?", "status = 'pending'", "expires_at > ?"]
                where_params: list[object] = [
                    pending_action_id, to_utc_iso(now)
                ]
                if expected_version is not None:
                    clauses.append("row_version = ?")
                    where_params.append(expected_version)
                cursor = conn.execute(
                    "UPDATE pending_actions SET status = 'executed'"
                    f" WHERE {' AND '.join(clauses)}",
                    tuple(where_params),
                )
                if cursor.rowcount != 1:
                    raise _AdvancePreconditionFailed()
                conn.execute(
                    "INSERT INTO reminders"
                    " (id, content_ciphertext, timezone, local_time,"
                    "  recurrence_kind, time_local, days_of_week,"
                    "  day_of_month, monthly_policy, interval_seconds,"
                    "  until_utc, next_fire_utc, status, attempt_count,"
                    "  claimed_by, lease_expires_utc, idempotency_key,"
                    "  created_at, updated_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,"
                    " ?, ?, ?, ?)",
                    (
                        reminder.id,
                        reminder.content_ciphertext,
                        reminder.timezone,
                        reminder.local_time,
                        reminder.recurrence_kind,
                        reminder.time_local,
                        reminder.days_of_week,
                        reminder.day_of_month,
                        reminder.monthly_policy,
                        reminder.interval_seconds,
                        _maybe_iso(reminder.until_utc),
                        _maybe_iso(reminder.next_fire_utc),
                        reminder.status,
                        reminder.attempt_count,
                        reminder.claimed_by,
                        _maybe_iso(reminder.lease_expires_utc),
                        reminder.idempotency_key,
                        to_utc_iso(reminder.created_at),
                        to_utc_iso(reminder.updated_at),
                    ),
                )
                _insert_event(conn, event)
                return True

        try:
            return await self._db.run(work)
        except _AdvancePreconditionFailed:
            return False
        except sqlite3.IntegrityError:
            # idempotency_key ya usada: otra confirmación ganó la carrera.
            return False

    async def replace(
        self,
        old_id: str,
        from_statuses: tuple[str, ...],
        replacement: ReminderRow,
        old_event: ReminderEventRow,
        new_event: ReminderEventRow,
        expected_version: int | None = None,
    ) -> bool:
        """Edición con nueva confirmación: el recordatorio anterior queda
        cancelado (evento `edited`) y el nuevo se crea, en UNA transacción.
        False si el anterior ya no estaba editable (carrera perdida). Con
        `expected_version`, el mismo UPDATE atómico exige `row_version` exacto:
        una edición Desktop sobre una versión vieja no reemplaza nada (ABA)."""

        def work(conn: sqlite3.Connection) -> bool:
            placeholders = ", ".join("?" for _ in from_statuses)
            clauses = [f"id = ?", f"status IN ({placeholders})"]
            where_params: list[object] = [old_id, *from_statuses]
            if expected_version is not None:
                clauses.append("row_version = ?")
                where_params.append(expected_version)
            with transaction(conn):
                cursor = conn.execute(
                    "UPDATE reminders SET status = 'cancelled',"
                    " next_fire_utc = NULL, claimed_by = NULL,"
                    " lease_expires_utc = NULL, updated_at = ?,"
                    " row_version = row_version + 1"
                    f" WHERE {' AND '.join(clauses)}",
                    (to_utc_iso(replacement.updated_at), *where_params),
                )
                if cursor.rowcount != 1:
                    raise _AdvancePreconditionFailed()
                conn.execute(
                    "INSERT INTO reminders"
                    " (id, content_ciphertext, timezone, local_time,"
                    "  recurrence_kind, time_local, days_of_week,"
                    "  day_of_month, monthly_policy, interval_seconds,"
                    "  until_utc, next_fire_utc, status, attempt_count,"
                    "  claimed_by, lease_expires_utc, idempotency_key,"
                    "  created_at, updated_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,"
                    " ?, ?, ?, ?)",
                    (
                        replacement.id,
                        replacement.content_ciphertext,
                        replacement.timezone,
                        replacement.local_time,
                        replacement.recurrence_kind,
                        replacement.time_local,
                        replacement.days_of_week,
                        replacement.day_of_month,
                        replacement.monthly_policy,
                        replacement.interval_seconds,
                        _maybe_iso(replacement.until_utc),
                        _maybe_iso(replacement.next_fire_utc),
                        replacement.status,
                        replacement.attempt_count,
                        replacement.claimed_by,
                        _maybe_iso(replacement.lease_expires_utc),
                        replacement.idempotency_key,
                        to_utc_iso(replacement.created_at),
                        to_utc_iso(replacement.updated_at),
                    ),
                )
                _insert_event(conn, old_event)
                _insert_event(conn, new_event)
                return True

        try:
            return await self._db.run(work)
        except _AdvancePreconditionFailed:
            return False

    async def get(self, reminder_id: str) -> ReminderRow | None:
        row = await self._db.fetch_one(
            "SELECT * FROM reminders WHERE id = ?", (reminder_id,)
        )
        return None if row is None else _row_to_reminder(row)

    async def list_by_status(
        self, statuses: tuple[str, ...]
    ) -> list[ReminderRow]:
        if not statuses:
            return []
        placeholders = ", ".join("?" for _ in statuses)
        rows = await self._db.fetch_all(
            f"SELECT * FROM reminders WHERE status IN ({placeholders})"
            " ORDER BY next_fire_utc IS NULL, next_fire_utc, id",
            statuses,
        )
        return [_row_to_reminder(row) for row in rows]

    async def list_active_page(
        self,
        *,
        now_iso: str,
        hoy_ini_iso: str,
        hoy_fin_iso: str,
        limit: int,
        after: RecordatorioKeyset | None = None,
    ) -> tuple[list[tuple[ReminderRow, int]], RecordatorioKeyset | None]:
        """Página de recordatorios ACTIVOS por keyset (consolidación pre-voz).

        Orden total idéntico al tablero: sección (0 = pendientes: entregados o
        vencidos respecto de `now_iso`; 1 = hoy: próximo disparo dentro de
        [`hoy_ini_iso`, `hoy_fin_iso`); 2 = próximos), próximo disparo ASC con
        NULL al final, `id` ASC. Los tres instantes son ISO UTC tal como se
        almacenan y deben venir FIJADOS por la secuencia de páginas (viajan en
        el cursor) para que la sección de una fila no cambie entre páginas.
        Devuelve (fila, sección) y el cursor siguiente o None. Acotada en SQL
        (`LIMIT limit + 1`); sin descifrado."""
        if limit < 1:
            raise ValueError("limit debe ser al menos 1")
        sql = sql_pagina_activa_tablero(after is not None)
        params: list[object] = [now_iso, hoy_ini_iso, hoy_fin_iso]
        if after is not None:
            params += [after.seccion, after.seccion, after.nf, after.nf, after.id]
        params.append(limit + 1)
        raw = await self._db.fetch_all(sql, tuple(params))
        pagina = raw[:limit]
        siguiente: RecordatorioKeyset | None = None
        if len(raw) > limit and pagina:
            ultimo = pagina[-1]
            siguiente = RecordatorioKeyset(
                seccion=int(ultimo["seccion"]),
                nf=str(ultimo["nf"]),
                id=str(ultimo["id"]),
            )
        return [
            (_row_to_reminder(row), int(row["seccion"])) for row in pagina
        ], siguiente

    async def count_active_by_section(
        self, *, now_iso: str, hoy_ini_iso: str, hoy_fin_iso: str
    ) -> tuple[int, int, int]:
        """Conteos de activos por sección (pendientes, hoy, próximos) con la
        MISMA clasificación y referencia que `list_active_page`; en SQL, sin
        descifrar."""
        rows = await self._db.fetch_all(
            f"SELECT {_SECCION_SQL} AS seccion, COUNT(*) AS n FROM reminders"
            " WHERE status IN ('scheduled', 'claimed', 'delivered')"
            " GROUP BY seccion",
            (now_iso, hoy_ini_iso, hoy_fin_iso),
        )
        conteos = [0, 0, 0]
        for row in rows:
            conteos[int(row["seccion"])] = int(row["n"])
        return conteos[0], conteos[1], conteos[2]

    async def list_active_in_window(
        self, *, ini_iso: str, fin_iso: str, limit: int
    ) -> tuple[list[ReminderRow], int]:
        """Activos (scheduled/claimed/delivered) con próximo disparo dentro de
        [ini, fin), ordenados por (`next_fire_utc`, `id`) y ACOTADOS en SQL
        (consolidación pre-voz: la superficie Hoy). El segundo valor es el
        conteo REAL de la ventana, sin descifrar."""
        if limit < 1:
            raise ValueError("limit debe ser al menos 1")
        rows = await self._db.fetch_all(
            sql_ventana_activa(), (ini_iso, fin_iso, limit),
        )
        conteo = await self._db.fetch_one(
            "SELECT COUNT(*) AS n" + _FILTRO_VENTANA_SQL, (ini_iso, fin_iso)
        )
        total = int(conteo["n"]) if conteo is not None else 0
        return [_row_to_reminder(row) for row in rows], total

    async def count_active(self) -> int:
        """Conteo TOTAL de activos (scheduled/claimed/delivered), en SQL y SIN
        descifrar contenido."""
        row = await self._db.fetch_one(
            "SELECT COUNT(*) AS n FROM reminders"
            " WHERE status IN ('scheduled', 'claimed', 'delivered')"
        )
        return int(row["n"]) if row is not None else 0

    async def list_terminal(self, limit: int = 50) -> list[ReminderRow]:
        """Recordatorios TERMINADOS (completed/cancelled/failed), los más
        recientes primero por `updated_at`, LIMITADOS en SQL: se descifran a lo
        sumo `limit` filas (nunca todo el historial)."""
        rows = await self._db.fetch_all(
            "SELECT * FROM reminders"
            " WHERE status IN ('completed', 'cancelled', 'failed')"
            " ORDER BY updated_at DESC, id LIMIT ?",
            (limit,),
        )
        return [_row_to_reminder(row) for row in rows]

    async def count_terminal(self) -> int:
        """Conteo TOTAL de terminados, en SQL, SIN descifrar contenido."""
        row = await self._db.fetch_one(
            "SELECT COUNT(*) AS n FROM reminders"
            " WHERE status IN ('completed', 'cancelled', 'failed')"
        )
        return 0 if row is None else int(row["n"])

    async def last_delivery_outcome(self) -> str | None:
        """`event_kind` del ÚLTIMO evento de entrega registrado (orden
        persistido `e.id`), o None sin eventos. SOLO transporta el kind: sin
        IDs, sin ciphertext, sin occurrence, sin detail_kind, sin contenido.

        El JOIN con `reminders` es la frontera REFERENCIAL de esta base de un
        solo dueño (el dominio de recordatorios no tiene columna owner): además
        excluye eventos huérfanos. `delivery_failed` más reciente = último
        intento NO aceptado aunque exista un reintento futuro;
        `notification_submitted` = el backend aceptó, jamás entrega física.
        Sin migración ni índice nuevo: `e.id` es el rowid y SQLite lo recorre
        descendente cortando en la primera coincidencia."""
        row = await self._db.fetch_one(
            "SELECT e.event_kind AS kind FROM reminder_events e"
            " JOIN reminders r ON r.id = e.reminder_id"
            " WHERE e.event_kind IN"
            " ('notification_submitted', 'delivery_failed')"
            " ORDER BY e.id DESC LIMIT 1"
        )
        return None if row is None else str(row["kind"])

    async def due(self, now: datetime, limit: int = 50) -> list[ReminderRow]:
        """Candidatos vencidos y reclamables (lease libre o expirado)."""
        rows = await self._db.fetch_all(
            "SELECT * FROM reminders WHERE status = 'scheduled'"
            " AND next_fire_utc IS NOT NULL AND next_fire_utc <= ?"
            " AND (lease_expires_utc IS NULL OR lease_expires_utc <= ?)"
            " ORDER BY next_fire_utc, id LIMIT ?",
            (to_utc_iso(now), to_utc_iso(now), limit),
        )
        return [_row_to_reminder(row) for row in rows]

    async def min_next_fire(self) -> datetime | None:
        """Primer instante REALMENTE reclamable entre los `scheduled`. Un
        recordatorio en backoff sigue `scheduled` pero con `next_fire_utc`
        en el pasado y `lease_expires_utc` en el futuro (el "no antes de"):
        su instante efectivo es el mayor de ambos, para que el loop no
        despierte cada 0.5 s durante los 30–600 s de espera. Las marcas UTC
        ISO comparten formato de ancho fijo, así que el MAX textual coincide
        con el orden cronológico."""
        row = await self._db.fetch_one(
            "SELECT MIN("
            "  MAX(next_fire_utc, COALESCE(lease_expires_utc, next_fire_utc))"
            ") AS moment FROM reminders"
            " WHERE status = 'scheduled' AND next_fire_utc IS NOT NULL"
        )
        if row is None or row["moment"] is None:
            return None
        return from_utc_iso(row["moment"])

    async def claim(
        self,
        reminder_id: str,
        worker_id: str,
        now: datetime,
        lease_until: datetime,
    ) -> ReminderRow | None:
        """Claim atómico: exactamente un ganador por vencimiento. Devuelve
        la fila reclamada o None si otro trabajador (u otra transición,
        p. ej. una cancelación) ganó la carrera."""

        def work(conn: sqlite3.Connection) -> ReminderRow | None:
            with transaction(conn):
                cursor = conn.execute(
                    "UPDATE reminders SET status = 'claimed',"
                    " claimed_by = ?, lease_expires_utc = ?, updated_at = ?,"
                    " row_version = row_version + 1"
                    " WHERE id = ? AND status = 'scheduled'"
                    " AND next_fire_utc IS NOT NULL AND next_fire_utc <= ?"
                    " AND (lease_expires_utc IS NULL OR"
                    "      lease_expires_utc <= ?)",
                    (
                        worker_id,
                        to_utc_iso(lease_until),
                        to_utc_iso(now),
                        reminder_id,
                        to_utc_iso(now),
                        to_utc_iso(now),
                    ),
                )
                if cursor.rowcount != 1:
                    return None
                stored = conn.execute(
                    "SELECT * FROM reminders WHERE id = ?", (reminder_id,)
                ).fetchone()
                assert stored is not None
                claimed = _row_to_reminder(stored)
                _insert_event(
                    conn,
                    ReminderEventRow(
                        reminder_id=reminder_id,
                        event_kind=ReminderEventKind.CLAIMED.value,
                        occurrence_utc=claimed.next_fire_utc,
                        occurred_at=now,
                    ),
                )
                return claimed

        return await self._db.run(work)

    async def transition(
        self,
        reminder_id: str,
        from_statuses: tuple[str, ...],
        updates: dict[str, object],
        event: ReminderEventRow,
        extra_events: tuple[ReminderEventRow, ...] = (),
        expected_version: int | None = None,
    ) -> bool:
        """Transición con precondición de estado + eventos, atómicos. False
        si la precondición falló (otra parte ganó): no se escribe NADA (ni
        el evento principal ni los extra). `extra_events` permite registrar
        (por ejemplo) `missed_skipped` en la MISMA transacción terminal.

        SIEMPRE incrementa `row_version` (una mutación real de la fila). Con
        `expected_version`, exige además `row_version` exacto en el WHERE: una
        tarjeta Desktop vieja no actúa sobre otra ocurrencia (defensa ABA)."""
        allowed = {
            "status",
            "next_fire_utc",
            "attempt_count",
            "claimed_by",
            "lease_expires_utc",
            "updated_at",
            "local_time",
        }
        unknown = set(updates) - allowed
        if unknown:
            raise ValueError(f"Columnas no permitidas en updates: {unknown}")

        def work(conn: sqlite3.Connection) -> bool:
            columns = ["row_version = row_version + 1"]
            values: list[object] = []
            for key, value in updates.items():
                columns.append(f"{key} = ?")
                values.append(
                    to_utc_iso(value) if isinstance(value, datetime) else value
                )
            placeholders = ", ".join("?" for _ in from_statuses)
            clauses = [f"id = ?", f"status IN ({placeholders})"]
            where_values: list[object] = [reminder_id, *from_statuses]
            if expected_version is not None:
                clauses.append("row_version = ?")
                where_values.append(expected_version)
            with transaction(conn):
                cursor = conn.execute(
                    f"UPDATE reminders SET {', '.join(columns)}"
                    f" WHERE {' AND '.join(clauses)}",
                    (*values, *where_values),
                )
                if cursor.rowcount != 1:
                    return False
                _insert_event(conn, event)
                for extra in extra_events:
                    _insert_event(conn, extra)
                return True

        return await self._db.run(work)

    async def submit_and_advance(
        self,
        reminder_id: str,
        occurrence_utc: datetime,
        updates: dict[str, object],
        event: ReminderEventRow,
        extra_events: tuple[ReminderEventRow, ...] = (),
    ) -> bool:
        """Registra la aceptación de la notificación, sus eventos extra
        (p. ej. `missed_skipped` agregado) Y avanza el estado en UNA
        transacción. El índice único de `notification_submitted` convierte
        un duplicado en `DuplicateSubmissionError` sin escribir nada (la
        transacción completa se revierte: tampoco los eventos extra)."""
        assert event.event_kind == ReminderEventKind.NOTIFICATION_SUBMITTED.value
        assert event.occurrence_utc == occurrence_utc

        def work(conn: sqlite3.Connection) -> bool:
            columns = ["row_version = row_version + 1"]
            values: list[object] = []
            for key, value in updates.items():
                columns.append(f"{key} = ?")
                values.append(
                    to_utc_iso(value) if isinstance(value, datetime) else value
                )
            try:
                with transaction(conn):
                    _insert_event(conn, event)
                    for extra in extra_events:
                        _insert_event(conn, extra)
                    cursor = conn.execute(
                        f"UPDATE reminders SET {', '.join(columns)}"
                        " WHERE id = ? AND status = 'claimed'",
                        (*values, reminder_id),
                    )
                    if cursor.rowcount != 1:
                        raise _AdvancePreconditionFailed()
            except _AdvancePreconditionFailed:
                return False
            except sqlite3.IntegrityError as error:
                raise DuplicateSubmissionError(
                    "Ya existe una aceptación registrada para esa "
                    "ocurrencia; no se registró un duplicado."
                ) from error
            return True

        return await self._db.run(work)

    async def has_submission(
        self, reminder_id: str, occurrence_utc: datetime
    ) -> bool:
        row = await self._db.fetch_one(
            "SELECT 1 FROM reminder_events WHERE reminder_id = ?"
            " AND occurrence_utc = ? AND event_kind = ?",
            (
                reminder_id,
                to_utc_iso(occurrence_utc),
                ReminderEventKind.NOTIFICATION_SUBMITTED.value,
            ),
        )
        return row is not None

    async def record_event(self, event: ReminderEventRow) -> None:
        def work(conn: sqlite3.Connection) -> None:
            with transaction(conn):
                _insert_event(conn, event)

        await self._db.run(work)

    async def recover_expired_leases(self, now: datetime) -> int:
        """Regresa a `scheduled` los claims con lease vencido (proceso
        muerto entre claim y entrega): al-menos-una-vez. Cada recuperación
        queda trazada con su evento, en la misma transacción."""

        def work(conn: sqlite3.Connection) -> int:
            with transaction(conn):
                rows = conn.execute(
                    "SELECT id, next_fire_utc FROM reminders"
                    " WHERE status = 'claimed' AND lease_expires_utc <= ?",
                    (to_utc_iso(now),),
                ).fetchall()
                for row in rows:
                    conn.execute(
                        "UPDATE reminders SET status = 'scheduled',"
                        " claimed_by = NULL, lease_expires_utc = NULL,"
                        " attempt_count = attempt_count + 1, updated_at = ?,"
                        " row_version = row_version + 1"
                        " WHERE id = ? AND status = 'claimed'",
                        (to_utc_iso(now), row["id"]),
                    )
                    _insert_event(
                        conn,
                        ReminderEventRow(
                            reminder_id=row["id"],
                            event_kind=ReminderEventKind.LEASE_RECOVERED.value,
                            occurrence_utc=_maybe_dt(row["next_fire_utc"]),
                            occurred_at=now,
                        ),
                    )
                return len(rows)

        return await self._db.run(work)

    async def list_events(self, reminder_id: str) -> list[ReminderEventRow]:
        rows = await self._db.fetch_all(
            "SELECT * FROM reminder_events WHERE reminder_id = ?"
            " ORDER BY id",
            (reminder_id,),
        )
        return [_row_to_event(row) for row in rows]


class _AdvancePreconditionFailed(Exception):
    """Interna: aborta la transacción de submit sin escribir nada."""
