"""Atomic study operations. Only ciphertext and opaque identifiers enter SQL."""
from dataclasses import dataclass
import hashlib
import sqlite3

from asuna.storage.db import Database, transaction


class StudyConflict(Exception):
    pass


class StudyLimit(Exception):
    pass


@dataclass(frozen=True, repr=False)
class StudyRow:
    id: str
    owner: str
    payload: bytes
    created_at: str
    space_id: str | None = None
    text_chars: int = 0


def _row(row) -> StudyRow:
    return StudyRow(row["id"], row["owner_id"], bytes(row["payload"]),
        row["created_at"], row["space_id"] if "space_id" in row.keys() else None,
        row["text_chars"] if "text_chars" in row.keys() else 0)


def _insert_document(conn, row: StudyRow, max_documents: int, max_chars: int) -> None:
    existing = conn.execute("SELECT owner_id, space_id FROM study_documents WHERE id=?", (row.id,)).fetchone()
    if existing and (existing["owner_id"] != row.owner or existing["space_id"] != row.space_id):
        raise StudyConflict()
    usage = conn.execute("SELECT COUNT(*) AS n, COALESCE(SUM(text_chars),0) AS chars FROM study_documents "
        "WHERE owner_id=? AND space_id=? AND id<>?", (row.owner, row.space_id, row.id)).fetchone()
    if usage["n"] >= max_documents or usage["chars"] + row.text_chars > max_chars:
        raise StudyLimit()
    conn.execute("INSERT INTO study_documents(id, owner_id, space_id, payload, text_chars, created_at) "
        "VALUES(?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET payload=excluded.payload, text_chars=excluded.text_chars",
        (row.id, row.owner, row.space_id, row.payload, row.text_chars, row.created_at))


class StudyRepo:
    def __init__(self, db: Database):
        self.db = db

    async def create_space(self, row: StudyRow, max_spaces: int) -> None:
        def operation(conn):
            with transaction(conn, immediate=True):
                count = conn.execute("SELECT COUNT(*) FROM study_spaces WHERE owner_id=?", (row.owner,)).fetchone()[0]
                if count >= max_spaces:
                    raise StudyLimit()
                conn.execute("INSERT INTO study_spaces(id,owner_id,payload,created_at) VALUES(?,?,?,?)",
                    (row.id, row.owner, row.payload, row.created_at))
        await self.db.run(operation)

    async def list_spaces(self, owner: str) -> tuple[StudyRow, ...]:
        rows = await self.db.fetch_all("SELECT * FROM study_spaces WHERE owner_id=? ORDER BY created_at,id", (owner,))
        return tuple(_row(row) for row in rows)

    async def get_space(self, owner: str, space_id: str) -> StudyRow | None:
        row = await self.db.fetch_one("SELECT * FROM study_spaces WHERE owner_id=? AND id=?", (owner, space_id))
        return _row(row) if row else None

    async def bound_space(self, owner: str, session_id: str) -> str | None:
        row = await self.db.fetch_one("SELECT space_id FROM study_session_spaces WHERE owner_id=? AND session_id=?", (owner, session_id))
        return row["space_id"] if row else None

    async def legacy_imported(self, owner: str, session_id: str, payload: bytes) -> bool:
        row = await self.db.fetch_one("SELECT 1 FROM study_legacy_imports WHERE owner_id=? AND session_id=? AND payload_fingerprint=?",
            (owner, session_id, hashlib.sha256(payload).hexdigest()))
        return row is not None

    async def bind(self, owner: str, session_id: str, space_id: str | None, *,
                   legacy: bytes | None = None, imported: StudyRow | None = None,
                   max_documents: int, max_chars: int) -> None:
        def operation(conn):
            with transaction(conn, immediate=True):
                if not conn.execute("SELECT 1 FROM session_state WHERE session_id=?", (session_id,)).fetchone():
                    raise StudyConflict()
                if space_id is None:
                    conn.execute("DELETE FROM study_session_spaces WHERE owner_id=? AND session_id=?", (owner, session_id))
                    return
                if not conn.execute("SELECT 1 FROM study_spaces WHERE id=? AND owner_id=?", (space_id, owner)).fetchone():
                    raise StudyConflict()
                if legacy is not None and imported is not None:
                    current = conn.execute("SELECT payload FROM conversation_documents WHERE session_id=? AND owner_id=?", (session_id, owner)).fetchone()
                    if current is None or bytes(current["payload"]) != legacy:
                        raise StudyConflict()
                    fingerprint = hashlib.sha256(legacy).hexdigest()
                    already = conn.execute("SELECT 1 FROM study_legacy_imports WHERE session_id=? AND owner_id=? AND payload_fingerprint=?",
                        (session_id, owner, fingerprint)).fetchone()
                    if not already:
                        _insert_document(conn, imported, max_documents, max_chars)
                        conn.execute("INSERT INTO study_legacy_imports(session_id,owner_id,payload_fingerprint,document_id) VALUES(?,?,?,?)",
                            (session_id, owner, fingerprint, imported.id))
                conn.execute("INSERT INTO study_session_spaces(session_id,owner_id,space_id) VALUES(?,?,?) "
                    "ON CONFLICT(session_id,owner_id) DO UPDATE SET space_id=excluded.space_id", (session_id, owner, space_id))
        await self.db.run(operation)

    async def list_documents(self, owner: str, space_id: str) -> tuple[StudyRow, ...]:
        rows = await self.db.fetch_all("SELECT * FROM study_documents WHERE owner_id=? AND space_id=? ORDER BY created_at,id", (owner, space_id))
        return tuple(_row(row) for row in rows)

    async def put_document(self, session_id: str, row: StudyRow, *, max_documents: int, max_chars: int) -> None:
        def operation(conn):
            with transaction(conn, immediate=True):
                bound = conn.execute("SELECT space_id FROM study_session_spaces WHERE owner_id=? AND session_id=?", (row.owner, session_id)).fetchone()
                if bound is None or bound["space_id"] != row.space_id:
                    raise StudyConflict()
                _insert_document(conn, row, max_documents, max_chars)
        await self.db.run(operation)

    async def remove_document(self, owner: str, session_id: str, space_id: str, document_id: str) -> bool:
        def operation(conn):
            with transaction(conn, immediate=True):
                bound = conn.execute("SELECT space_id FROM study_session_spaces WHERE owner_id=? AND session_id=?", (owner, session_id)).fetchone()
                if bound is None or bound["space_id"] != space_id:
                    raise StudyConflict()
                removed = conn.execute("DELETE FROM study_documents WHERE owner_id=? AND space_id=? AND id=?", (owner, space_id, document_id)).rowcount == 1
                if removed:
                    # An explicit removal also removes the preserved legacy
                    # copy of THIS imported version. Never remove a later
                    # upload that replaced that chat's encrypted payload.
                    imports = conn.execute("SELECT session_id,payload_fingerprint FROM study_legacy_imports "
                        "WHERE owner_id=? AND document_id=?", (owner, document_id)).fetchall()
                    for imported in imports:
                        legacy = conn.execute("SELECT payload FROM conversation_documents WHERE owner_id=? AND session_id=?",
                            (owner, imported["session_id"])).fetchone()
                        if legacy and hashlib.sha256(bytes(legacy["payload"])).hexdigest() == imported["payload_fingerprint"]:
                            conn.execute("DELETE FROM conversation_documents WHERE owner_id=? AND session_id=?",
                                (owner, imported["session_id"]))
                return removed
        return await self.db.run(operation)
