"""Owner-scoped, opaque, atomic calendar snapshots with monotonic revisions."""
from asuna.storage.db import Database


class AgendaRepo:
    def __init__(self, db: Database):
        self._db = db

    async def get(self, owner: str) -> tuple[int, bytes] | None:
        value = await self._db.fetch_one(
            "SELECT row_version, payload_ciphertext FROM agenda_sources WHERE owner_id = ?", (owner,))
        return None if value is None else (value[0], value[1])

    async def replace(self, owner: str, expected_version: int, payload: bytes) -> bool:
        if expected_version == 0:
            changed = await self._db.execute("INSERT OR IGNORE INTO agenda_sources VALUES (?, 1, ?)", (owner, payload))
        else:
            changed = await self._db.execute(
                "UPDATE agenda_sources SET row_version = row_version + 1, payload_ciphertext = ? "
                "WHERE owner_id = ? AND row_version = ?", (payload, owner, expected_version))
        return changed == 1
