"""CAS publication ledger; a started remote write is never automatically replayed."""
from dataclasses import dataclass, field


@dataclass(frozen=True)
class NotionNoteRow:
    owner_id: str
    request_id: str
    version: int
    stage: str
    payload: bytes = field(repr=False)


class NotionNotesRepo:
    def __init__(self, db):
        self._db = db

    async def get(self, owner, request_id):
        row = await self._db.fetch_one(
            'SELECT owner_id,request_id,row_version,stage,payload_ciphertext FROM notion_notes '
            'WHERE owner_id=? AND request_id=?', (owner, request_id))
        return NotionNoteRow(*row) if row else None

    async def create(self, row):
        return await self._db.execute('INSERT OR IGNORE INTO notion_notes VALUES (?,?,?,?,?)',
            (row.owner_id, row.request_id, row.version, row.stage, row.payload)) == 1

    async def advance(self, row, *, expected_version):
        return await self._db.execute('UPDATE notion_notes SET row_version=?,stage=?,payload_ciphertext=? '
            'WHERE owner_id=? AND request_id=? AND row_version=?',
            (row.version, row.stage, row.payload, row.owner_id, row.request_id, expected_version)) == 1
