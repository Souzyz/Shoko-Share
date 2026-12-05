-- Study material is separate from personal memory. Names and page text stay
-- encrypted; the old per-conversation table remains intact for lazy import.
CREATE TABLE study_spaces (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    payload BLOB NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (id, owner_id)
);

CREATE TABLE study_documents (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    space_id TEXT NOT NULL,
    payload BLOB NOT NULL,
    text_chars INTEGER NOT NULL CHECK (text_chars >= 0),
    created_at TEXT NOT NULL,
    FOREIGN KEY (space_id, owner_id) REFERENCES study_spaces(id, owner_id) ON DELETE CASCADE
);

CREATE INDEX idx_study_documents_space ON study_documents(owner_id, space_id, created_at, id);

CREATE TABLE study_session_spaces (
    session_id TEXT NOT NULL REFERENCES session_state(session_id) ON DELETE CASCADE,
    owner_id TEXT NOT NULL,
    space_id TEXT NOT NULL,
    PRIMARY KEY (session_id, owner_id),
    FOREIGN KEY (space_id, owner_id) REFERENCES study_spaces(id, owner_id) ON DELETE CASCADE
);

-- An imported legacy version never becomes active again after removing its
-- study copy. Retain this marker even when that copy is removed. Fingerprints
-- identify ciphertext versions, not the plaintext or the original file.
CREATE TABLE study_legacy_imports (
    session_id TEXT NOT NULL REFERENCES session_state(session_id) ON DELETE CASCADE,
    owner_id TEXT NOT NULL,
    payload_fingerprint TEXT NOT NULL,
    document_id TEXT NOT NULL,
    PRIMARY KEY (session_id, owner_id, payload_fingerprint)
);
