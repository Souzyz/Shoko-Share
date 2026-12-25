"""Repositorio de la memoria compartida (migración 0027).

Transporta SOLO ciphertext y digests; quien cifra es `asuna.shared_memory`.
Todo cambio —alta, cambio o borrado— toma el siguiente `rev` del dueño en la
misma transacción, así que «lo que cambió desde N» nunca se salta nada.

El borrado gana siempre: un id de `shared_gone` no vuelve a entrar.
"""

from __future__ import annotations

import sqlite3
import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime

from asuna.storage.db import Database, transaction
from asuna.storage.timefmt import from_utc_iso, to_utc_iso


@dataclass(frozen=True)
class SharedRow:
    """Una cosa tal como se guarda. `rev` es 0 mientras no se ha escrito."""

    key: bytes = field(repr=False)
    kind: str
    rev: int
    device_id: str
    changed_at: datetime
    print: bytes = field(repr=False)
    payload: bytes = field(repr=False)
    file_key: bytes | None = field(default=None, repr=False)
    file_info: bytes | None = field(default=None, repr=False)


@dataclass(frozen=True)
class Put:
    """Una cosa que quiere entrar, y sobre qué cambio se hizo."""

    row: SharedRow
    base: int
    # Su id, si es de las que se pueden borrar.
    gone_id: str | None = None


@dataclass(frozen=True)
class PutResult:
    # ok | conflict | gone | no_file
    status: str
    rev: int = 0
    current: SharedRow | None = None


@dataclass(frozen=True)
class GoneRow:
    id: str
    rev: int


@dataclass(frozen=True)
class DeviceRow:
    id: str
    kind: str
    name: bytes = field(repr=False)
    created_at: datetime = field()
    seen_at: datetime | None = None
    revoked_at: datetime | None = None


@dataclass(frozen=True)
class FactLink:
    """Hasta dónde coinciden un recuerdo de `memories` y su copia compartida."""

    memory_id: str
    seen_version: int
    fact_rev: int
    apart: bool = False


@dataclass(frozen=True)
class PeerState:
    epoch: str
    cursor: int = 0
    gone_cursor: int = 0
    caught_up_at: datetime | None = None


_COLUMNS = ("thing_key, kind, rev, device_id, changed_at, print, payload_ciphertext,"
            " file_key, file_ciphertext")


def _row(value: sqlite3.Row) -> SharedRow:
    return SharedRow(
        key=value["thing_key"], kind=value["kind"], rev=value["rev"],
        device_id=value["device_id"], changed_at=from_utc_iso(value["changed_at"]),
        print=value["print"], payload=value["payload_ciphertext"],
        file_key=value["file_key"], file_info=value["file_ciphertext"])


def _device(value: sqlite3.Row) -> DeviceRow:
    def moment(name: str) -> datetime | None:
        return None if value[name] is None else from_utc_iso(value[name])

    return DeviceRow(
        id=value["id"], kind=value["kind"], name=value["name_ciphertext"],
        created_at=from_utc_iso(value["created_at"]), seen_at=moment("seen_at"),
        revoked_at=moment("revoked_at"))


def _state(conn: sqlite3.Connection, owner: str) -> tuple[str, int]:
    """La época y el último cambio; la primera vez, estrena una época."""
    conn.execute(
        "INSERT OR IGNORE INTO shared_state (owner_id, epoch) VALUES (?, ?)",
        (owner, uuid.uuid4().hex))
    row = conn.execute(
        "SELECT epoch, last_rev FROM shared_state WHERE owner_id = ?", (owner,)).fetchone()
    return row["epoch"], row["last_rev"]


def _next_rev(conn: sqlite3.Connection, owner: str) -> int:
    _state(conn, owner)
    return conn.execute(
        "UPDATE shared_state SET last_rev = last_rev + 1 WHERE owner_id = ?"
        " RETURNING last_rev", (owner,)).fetchone()[0]


def _current(conn: sqlite3.Connection, owner: str, key: bytes) -> SharedRow | None:
    value = conn.execute(
        f"SELECT {_COLUMNS} FROM shared_things WHERE owner_id = ? AND thing_key = ?",
        (owner, key)).fetchone()
    return None if value is None else _row(value)


class SharedMemoryRepo:
    def __init__(self, db: Database) -> None:
        self._db = db

    # --- Cosas -----------------------------------------------------------

    async def state(self, owner: str) -> tuple[str, int]:
        return await self._db.run(lambda conn: _state(conn, owner))

    async def set_epoch(self, owner: str, epoch: str) -> None:
        def work(conn: sqlite3.Connection) -> None:
            with transaction(conn, immediate=True):
                _state(conn, owner)
                conn.execute(
                    "UPDATE shared_state SET epoch = ? WHERE owner_id = ?", (epoch, owner))

        await self._db.run(work)

    async def get(self, owner: str, key: bytes) -> SharedRow | None:
        return await self._db.run(lambda conn: _current(conn, owner, key))

    async def of_kind(self, owner: str, kind: str) -> list[SharedRow]:
        rows = await self._db.fetch_all(
            f"SELECT {_COLUMNS} FROM shared_things WHERE owner_id = ? AND kind = ?"
            " ORDER BY rev", (owner, kind))
        return [_row(value) for value in rows]

    async def revs(self, owner: str, kinds: Sequence[str]) -> dict[bytes, int]:
        """En qué cambio va cada cosa, sin traer lo que dice."""
        rows = await self._db.fetch_all(
            "SELECT thing_key, rev FROM shared_things WHERE owner_id = ?"
            f" AND kind IN ({', '.join('?' * len(kinds))}) ORDER BY rev", (owner, *kinds))
        return {row["thing_key"]: row["rev"] for row in rows}

    async def counts(self, owner: str) -> dict[str, int]:
        rows = await self._db.fetch_all(
            "SELECT kind, COUNT(*) AS n FROM shared_things WHERE owner_id = ? GROUP BY kind",
            (owner,))
        return {row["kind"]: row["n"] for row in rows}

    async def changes(
        self, owner: str, since: int, limit: int, max_bytes: int
    ) -> tuple[list[SharedRow], list[GoneRow], int, bool]:
        """Lo que cambió después de `since`, en orden y acotado. Devuelve
        también hasta dónde llega esta entrega y si falta más."""

        def work(conn: sqlite3.Connection) -> tuple[list[SharedRow], list[GoneRow], int, bool]:
            with transaction(conn):
                things = conn.execute(
                    f"SELECT {_COLUMNS} FROM shared_things WHERE owner_id = ? AND rev > ?"
                    " ORDER BY rev LIMIT ?", (owner, since, limit + 1)).fetchall()
                gone = conn.execute(
                    "SELECT id, rev FROM shared_gone WHERE owner_id = ? AND rev > ?"
                    " ORDER BY rev LIMIT ?", (owner, since, limit + 1)).fetchall()
                last = _state(conn, owner)[1]
            merged = sorted([*things, *gone], key=lambda value: value["rev"])
            rows: list[SharedRow] = []
            ids: list[GoneRow] = []
            reached, size, taken = since, 0, 0
            for value in merged[:limit]:
                is_thing = "thing_key" in value.keys()
                size += len(value["payload_ciphertext"]) if is_thing else 0
                # Siempre al menos una, aunque ella sola pese más que el tope.
                if taken and size > max_bytes:
                    break
                if is_thing:
                    rows.append(_row(value))
                else:
                    ids.append(GoneRow(value["id"], value["rev"]))
                reached, taken = value["rev"], taken + 1
            more = taken < len(merged)
            return rows, ids, reached if more else max(last, since), more

        return await self._db.run(work)

    async def put(self, owner: str, puts: Sequence[Put]) -> list[PutResult]:
        """Mete varias cosas en UNA transacción. Cada una entra solo si se hizo
        sobre lo último; si no, se devuelve lo que hay para que se junten."""

        def one(conn: sqlite3.Connection, put: Put) -> PutResult:
            row = put.row
            if put.gone_id is not None and conn.execute(
                "SELECT 1 FROM shared_gone WHERE owner_id = ? AND id = ?",
                (owner, put.gone_id)).fetchone() is not None:
                return PutResult("gone")
            current = _current(conn, owner, row.key)
            has_same_file = row.file_key is None or (
                current is not None and current.file_key == row.file_key)
            if current is not None and current.print == row.print and has_same_file:
                return PutResult("ok", current.rev)
            if current is not None and current.rev != put.base:
                return PutResult("conflict", current.rev, current)
            if row.file_key is not None and conn.execute(
                "SELECT 1 FROM shared_files WHERE owner_id = ? AND file_key = ?",
                (owner, row.file_key)).fetchone() is None:
                return PutResult("no_file")
            # Un cambio llega sin archivo cuando el archivo es el de siempre.
            keeps = row.file_key is None and current is not None
            file_key = current.file_key if keeps else row.file_key
            file_info = current.file_info if keeps else row.file_info
            rev = _next_rev(conn, owner)
            conn.execute(
                "INSERT INTO shared_things (owner_id, thing_key, kind, rev, device_id,"
                " changed_at, print, payload_ciphertext, file_key, file_ciphertext)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT (owner_id, thing_key) DO UPDATE SET rev = excluded.rev,"
                " device_id = excluded.device_id, changed_at = excluded.changed_at,"
                " print = excluded.print, payload_ciphertext = excluded.payload_ciphertext,"
                " file_key = excluded.file_key, file_ciphertext = excluded.file_ciphertext",
                (owner, row.key, row.kind, rev, row.device_id, to_utc_iso(row.changed_at),
                 row.print, row.payload, file_key, file_info))
            return PutResult("ok", rev)

        def work(conn: sqlite3.Connection) -> list[PutResult]:
            with transaction(conn, immediate=True):
                return [one(conn, put) for put in puts]

        return await self._db.run(work)

    # --- Borrados --------------------------------------------------------

    async def forget(
        self, owner: str, gone: Sequence[tuple[str, Sequence[bytes]]], device_id: str, now: datetime
    ) -> tuple[list[GoneRow], list[bytes]]:
        """Borra por id. Cada uno trae las llaves con las que pudo guardarse,
        porque quien borra no siempre sabe qué era. Devuelve los borrados y los
        archivos que ya nadie usa."""

        def work(conn: sqlite3.Connection) -> tuple[list[GoneRow], list[bytes]]:
            done: list[GoneRow] = []
            files: set[bytes] = set()
            with transaction(conn, immediate=True):
                for gone_id, keys in gone:
                    known = conn.execute(
                        "SELECT rev FROM shared_gone WHERE owner_id = ? AND id = ?",
                        (owner, gone_id)).fetchone()
                    if known is not None:
                        done.append(GoneRow(gone_id, known["rev"]))
                        continue
                    for key in keys:
                        lost = conn.execute(
                            "DELETE FROM shared_things WHERE owner_id = ? AND thing_key = ?"
                            " RETURNING file_key", (owner, key)).fetchone()
                        if lost is not None and lost["file_key"] is not None:
                            files.add(lost["file_key"])
                    rev = _next_rev(conn, owner)
                    conn.execute(
                        "INSERT INTO shared_gone (owner_id, id, rev, device_id, gone_at)"
                        " VALUES (?, ?, ?, ?, ?)",
                        (owner, gone_id, rev, device_id, to_utc_iso(now)))
                    done.append(GoneRow(gone_id, rev))
                unused = [key for key in files if self._drop_unused(conn, owner, key)]
            return done, unused

        return await self._db.run(work)

    async def is_gone(self, owner: str, gone_id: str) -> bool:
        return await self._db.fetch_one(
            "SELECT 1 FROM shared_gone WHERE owner_id = ? AND id = ?",
            (owner, gone_id)) is not None

    async def gone_since(self, owner: str, since: int, limit: int) -> list[GoneRow]:
        rows = await self._db.fetch_all(
            "SELECT id, rev FROM shared_gone WHERE owner_id = ? AND rev > ? ORDER BY rev LIMIT ?",
            (owner, since, limit))
        return [GoneRow(row["id"], row["rev"]) for row in rows]

    # --- Archivos --------------------------------------------------------

    @staticmethod
    def _drop_unused(conn: sqlite3.Connection, owner: str, key: bytes) -> bool:
        return conn.execute(
            "DELETE FROM shared_files WHERE owner_id = ? AND file_key = ? AND NOT EXISTS"
            " (SELECT 1 FROM shared_things t WHERE t.owner_id = shared_files.owner_id"
            "  AND t.file_key = shared_files.file_key)", (owner, key)).rowcount == 1

    async def add_file(self, owner: str, key: bytes, size: int, now: datetime) -> None:
        await self._db.execute(
            "INSERT OR REPLACE INTO shared_files (owner_id, file_key, size, added_at)"
            " VALUES (?, ?, ?, ?)", (owner, key, size, to_utc_iso(now)))

    async def expect_file(self, owner: str, key: bytes, size: int, now: datetime) -> None:
        """Un aparato que copia apunta el archivo antes de tenerlo."""
        await self._db.execute(
            "INSERT OR IGNORE INTO shared_files (owner_id, file_key, size, added_at)"
            " VALUES (?, ?, ?, ?)", (owner, key, size, to_utc_iso(now)))

    async def file_size(self, owner: str, key: bytes) -> int | None:
        row = await self._db.fetch_one(
            "SELECT size FROM shared_files WHERE owner_id = ? AND file_key = ?", (owner, key))
        return None if row is None else row["size"]

    async def files(self, owner: str) -> dict[bytes, int]:
        rows = await self._db.fetch_all(
            "SELECT file_key, size FROM shared_files WHERE owner_id = ?", (owner,))
        return {row["file_key"]: row["size"] for row in rows}

    async def drop_unused_files(self, owner: str, before: datetime) -> list[bytes]:
        """Los que se subieron y nadie llegó a usar."""

        def work(conn: sqlite3.Connection) -> list[bytes]:
            with transaction(conn, immediate=True):
                old = conn.execute(
                    "SELECT file_key FROM shared_files WHERE owner_id = ? AND added_at < ?",
                    (owner, to_utc_iso(before))).fetchall()
                return [row["file_key"] for row in old
                        if self._drop_unused(conn, owner, row["file_key"])]

        return await self._db.run(work)

    # --- Aparatos --------------------------------------------------------

    async def add_device(
        self, owner: str, device: DeviceRow, token_digest: bytes
    ) -> None:
        await self._db.execute(
            "INSERT INTO shared_devices (owner_id, id, kind, name_ciphertext, token_digest,"
            " created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (owner, device.id, device.kind, device.name, token_digest,
             to_utc_iso(device.created_at)))

    async def device_by_token(self, owner: str, token_digest: bytes) -> DeviceRow | None:
        row = await self._db.fetch_one(
            "SELECT * FROM shared_devices WHERE owner_id = ? AND token_digest = ?"
            " AND revoked_at IS NULL", (owner, token_digest))
        return None if row is None else _device(row)

    async def devices(self, owner: str) -> list[DeviceRow]:
        rows = await self._db.fetch_all(
            "SELECT * FROM shared_devices WHERE owner_id = ? ORDER BY created_at, id", (owner,))
        return [_device(row) for row in rows]

    async def device_seen(self, owner: str, device_id: str, now: datetime) -> None:
        await self._db.execute(
            "UPDATE shared_devices SET seen_at = ? WHERE owner_id = ? AND id = ?",
            (to_utc_iso(now), owner, device_id))

    async def revoke_device(self, owner: str, device_id: str, now: datetime) -> bool:
        return await self._db.execute(
            "UPDATE shared_devices SET revoked_at = ? WHERE owner_id = ? AND id = ?"
            " AND revoked_at IS NULL", (to_utc_iso(now), owner, device_id)) == 1

    # --- Puente con `memories` -------------------------------------------

    async def fact_links(self, owner: str) -> dict[str, FactLink]:
        rows = await self._db.fetch_all(
            "SELECT * FROM shared_facts WHERE owner_id = ?", (owner,))
        return {row["memory_id"]: FactLink(
            row["memory_id"], row["seen_version"], row["fact_rev"], bool(row["apart"]))
            for row in rows}

    async def link_fact(self, owner: str, link: FactLink) -> None:
        await self._db.execute(
            "INSERT INTO shared_facts (owner_id, memory_id, seen_version, fact_rev, apart)"
            " VALUES (?, ?, ?, ?, ?) ON CONFLICT (owner_id, memory_id) DO UPDATE SET"
            " seen_version = excluded.seen_version, fact_rev = excluded.fact_rev,"
            " apart = excluded.apart",
            (owner, link.memory_id, link.seen_version, link.fact_rev, int(link.apart)))

    async def unlink_fact(self, owner: str, memory_id: str) -> None:
        await self._db.execute(
            "DELETE FROM shared_facts WHERE owner_id = ? AND memory_id = ?", (owner, memory_id))

    async def fact_news(self, owner: str, kind: str) -> bool:
        """¿Hay algo que pasar entre `memories` y lo compartido? Una sola
        consulta barata, para poder preguntarlo muy seguido."""
        row = await self._db.fetch_one(
            "SELECT EXISTS (SELECT 1 FROM memories m LEFT JOIN shared_facts f"
            "   ON f.owner_id = m.owner_id AND f.memory_id = m.id"
            "   WHERE m.owner_id = ? AND m.status = 'active'"
            "   AND (f.memory_id IS NULL OR f.seen_version != m.row_version))"
            " OR EXISTS (SELECT 1 FROM shared_facts f LEFT JOIN memories m"
            "   ON m.owner_id = f.owner_id AND m.id = f.memory_id AND m.status = 'active'"
            "   WHERE f.owner_id = ? AND f.apart = 0 AND m.id IS NULL)"
            " OR (SELECT COALESCE(MAX(rev), 0) FROM shared_things"
            "     WHERE owner_id = ? AND kind = ?)"
            "  > (SELECT COALESCE(MAX(fact_rev), 0) FROM shared_facts WHERE owner_id = ?)"
            " OR EXISTS (SELECT 1 FROM shared_facts f JOIN shared_gone g"
            "   ON g.owner_id = f.owner_id AND g.id = f.memory_id WHERE f.owner_id = ?)"
            " AS news", (owner, owner, owner, kind, owner, owner))
        return bool(row["news"])

    # --- Un aparato que copia a la Raspberry ------------------------------

    async def peer_state(self, owner: str) -> PeerState | None:
        row = await self._db.fetch_one(
            "SELECT * FROM shared_peer_state WHERE owner_id = ?", (owner,))
        if row is None:
            return None
        done = row["caught_up_at"]
        return PeerState(row["epoch"], row["cursor"], row["gone_cursor"],
                         None if done is None else from_utc_iso(done))

    async def save_peer_state(self, owner: str, state: PeerState) -> None:
        await self._db.execute(
            "INSERT OR REPLACE INTO shared_peer_state"
            " (owner_id, epoch, cursor, gone_cursor, caught_up_at) VALUES (?, ?, ?, ?, ?)",
            (owner, state.epoch, state.cursor, state.gone_cursor,
             None if state.caught_up_at is None else to_utc_iso(state.caught_up_at)))

    async def bases(self, owner: str) -> dict[bytes, tuple[int, bytes]]:
        rows = await self._db.fetch_all(
            "SELECT * FROM shared_peer_bases WHERE owner_id = ?", (owner,))
        return {row["thing_key"]: (row["base_rev"], row["base_print"]) for row in rows}

    async def save_base(self, owner: str, key: bytes, rev: int, print: bytes) -> None:
        await self._db.execute(
            "INSERT OR REPLACE INTO shared_peer_bases VALUES (?, ?, ?, ?)",
            (owner, key, rev, print))

    async def clear_bases(self, owner: str) -> None:
        await self._db.execute("DELETE FROM shared_peer_bases WHERE owner_id = ?", (owner,))

    async def drop_bases(self, owner: str, keys: Iterable[bytes]) -> None:
        def work(conn: sqlite3.Connection) -> None:
            with transaction(conn):
                for key in keys:
                    conn.execute(
                        "DELETE FROM shared_peer_bases WHERE owner_id = ? AND thing_key = ?",
                        (owner, key))

        await self._db.run(work)
