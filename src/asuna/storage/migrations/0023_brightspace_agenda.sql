-- URL, event identities/content and cache timestamps live inside the encrypted payload.
CREATE TABLE agenda_sources (
    owner_id TEXT PRIMARY KEY,
    row_version INTEGER NOT NULL CHECK(row_version > 0),
    payload_ciphertext BLOB NOT NULL
);
