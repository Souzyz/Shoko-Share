"""Opaque daily routine storage with versioned writes and owner scoping."""
from __future__ import annotations

from dataclasses import dataclass, field

from asuna.storage.db import Database, transaction


@dataclass(frozen=True)
class RoutineRow:
    owner_id: str
    item_id: str
    kind: str
    status: str
    target_day: str | None
    version: int
    payload: bytes = field(repr=False)


def row(value) -> RoutineRow:
    return RoutineRow(value["owner_id"], value["id"], value["kind"], value["status"],
                      value["target_day"], value["row_version"], value["payload_ciphertext"])


class RoutineRepo:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def get(self, owner: str, item_id: str) -> RoutineRow | None:
        value = await self._db.fetch_one("SELECT * FROM routine_items WHERE owner_id = ? AND id = ?", (owner, item_id))
        return None if value is None else row(value)

    async def create(self, value: RoutineRow) -> bool:
        result = await self._db.execute(
            "INSERT OR IGNORE INTO routine_items SELECT ?, ?, ?, ?, ?, ?, ? "
            "WHERE NOT EXISTS(SELECT 1 FROM routine_deleted_ids WHERE owner_id = ? AND id = ?)",
            (value.owner_id, value.item_id, value.kind, value.status, value.target_day, value.version, value.payload,
             value.owner_id, value.item_id))
        return result == 1

    async def replace(self, value: RoutineRow, expected_version: int) -> bool:
        result = await self._db.execute(
            "UPDATE routine_items SET kind = ?, status = ?, target_day = ?, row_version = ?, payload_ciphertext = ? "
            "WHERE owner_id = ? AND id = ? AND row_version = ?",
            (value.kind, value.status, value.target_day, value.version, value.payload,
             value.owner_id, value.item_id, expected_version))
        return result == 1

    async def remove(self, owner: str, item_id: str, expected_version: int) -> bool:
        result = await self._db.execute(
            "DELETE FROM routine_items WHERE owner_id = ? AND id = ? AND row_version = ?",
            (owner, item_id, expected_version))
        return result == 1

    async def for_day(self, owner: str, day: str, *, overdue: bool, completed: bool,
                      limit: int) -> tuple[list[RoutineRow], int]:
        clauses = ["owner_id = ?"]
        params: list[object] = [owner]
        dates = ["target_day = ?", "(target_day IS NULL AND status = 'pending')"]
        params.append(day)
        if overdue:
            dates.append("(target_day < ? AND status = 'pending')")
            params.append(day)
        clauses.append("(" + " OR ".join(dates) + ")")
        if not completed:
            clauses.append("status = 'pending'")
        where = " AND ".join(clauses)
        def read(conn):
            with transaction(conn):
                values = conn.execute(
                    "SELECT * FROM routine_items WHERE " + where +
                    " ORDER BY target_day IS NULL, target_day, id LIMIT ?", (*params, limit)).fetchall()
                total = conn.execute("SELECT count(*) FROM routine_items WHERE " + where, tuple(params)).fetchone()
                return [row(value) for value in values], total[0]
        return await self._db.run(read)

    async def preferences(self, owner: str) -> tuple[int, bytes] | None:
        value = await self._db.fetch_one(
            "SELECT row_version, payload_ciphertext FROM routine_preferences WHERE owner_id = ?", (owner,))
        return None if value is None else (value[0], value[1])

    async def save_preferences(self, owner: str, expected_version: int, payload: bytes) -> bool:
        if expected_version == 0:
            result = await self._db.execute("INSERT OR IGNORE INTO routine_preferences VALUES(?, 1, ?)", (owner, payload))
        else:
            result = await self._db.execute(
                "UPDATE routine_preferences SET row_version = row_version + 1, payload_ciphertext = ? "
                "WHERE owner_id = ? AND row_version = ?", (payload, owner, expected_version))
        return result == 1
