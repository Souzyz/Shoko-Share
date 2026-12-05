-- One PDF per conversation. Name and extracted pages are encrypted together.
CREATE TABLE conversation_documents (
    session_id TEXT NOT NULL REFERENCES session_state(session_id) ON DELETE CASCADE,
    owner_id TEXT NOT NULL,
    payload BLOB NOT NULL,
    PRIMARY KEY (session_id, owner_id)
);
