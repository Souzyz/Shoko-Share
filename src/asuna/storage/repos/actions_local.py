"""Durable CAS ledger; the service encrypts every sensitive field."""
from dataclasses import dataclass, field

from asuna.storage.db import Database


@dataclass(frozen=True)
class ExportRow:
    owner_id: str
    request_id: str
    state: str
    version: int
    payload: bytes = field(repr=False)


class LocalExportsRepo:
    def __init__(self, db: Database):
        self._db = db

    async def get(self, owner: str, request_id: str) -> ExportRow | None:
        row = await self._db.fetch_one("SELECT * FROM local_exports WHERE owner_id = ? AND id = ?", (owner, request_id))
        return None if row is None else ExportRow(row["owner_id"], row["id"], row["state"], row["row_version"], row["payload_ciphertext"])

    async def create(self, row: ExportRow) -> bool:
        return await self._db.execute(
            "INSERT OR IGNORE INTO local_exports SELECT ?, ?, ?, ?, ? WHERE NOT EXISTS "
            "(SELECT 1 FROM local_export_used_ids WHERE owner_id = ? AND id = ?)",
            (row.owner_id, row.request_id, row.state, row.version, row.payload, row.owner_id, row.request_id)) == 1

    async def replace(self, row: ExportRow, expected_version: int) -> bool:
        return await self._db.execute(
            "UPDATE local_exports SET state = ?, row_version = ?, payload_ciphertext = ? "
            "WHERE owner_id = ? AND id = ? AND row_version = ?",
            (row.state, row.version, row.payload, row.owner_id, row.request_id, expected_version)) == 1
