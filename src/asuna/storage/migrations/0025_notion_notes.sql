CREATE TABLE notion_notes (
    owner_id TEXT NOT NULL,
    request_id TEXT NOT NULL,
    row_version INTEGER NOT NULL CHECK (row_version >= 1),
    stage TEXT NOT NULL CHECK (stage IN ('draft', 'sending', 'uncertain', 'verified')),
    payload_ciphertext BLOB NOT NULL,
    PRIMARY KEY (owner_id, request_id)
);
