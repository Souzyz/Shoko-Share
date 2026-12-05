"""Only encrypted payloads cross this repository boundary."""
from asuna.storage.db import Database


class DocumentsRepo:
    def __init__(self, db: Database):
        self.db = db

    async def put(self, session_id: str, owner: str, payload: bytes) -> None:
        await self.db.execute("INSERT INTO conversation_documents(session_id, owner_id, payload) VALUES(?, ?, ?) "
            "ON CONFLICT(session_id, owner_id) DO UPDATE SET payload=excluded.payload", (session_id, owner, payload))

    async def get(self, session_id: str, owner: str) -> bytes | None:
        row = await self.db.fetch_one("SELECT payload FROM conversation_documents WHERE session_id=? AND owner_id=?", (session_id, owner))
        return bytes(row["payload"]) if row else None

    async def remove(self, session_id: str, owner: str) -> None:
        await self.db.execute("DELETE FROM conversation_documents WHERE session_id=? AND owner_id=?", (session_id, owner))
