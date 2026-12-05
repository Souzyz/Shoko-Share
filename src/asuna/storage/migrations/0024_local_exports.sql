-- Notes, paths, hashes and review material remain inside encrypted payloads.
CREATE TABLE local_exports (
    owner_id TEXT NOT NULL,
    id TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('prepared', 'attempted', 'complete', 'cancelled', 'conflict')),
    row_version INTEGER NOT NULL CHECK(row_version > 0),
    payload_ciphertext BLOB NOT NULL,
    PRIMARY KEY(owner_id, id)
);

-- Deleting an exported file or ledger row must not reuse its old request id.
CREATE TABLE local_export_used_ids (
    owner_id TEXT NOT NULL,
    id TEXT NOT NULL,
    PRIMARY KEY(owner_id, id)
);

CREATE TRIGGER local_export_delete_receipt AFTER DELETE ON local_exports
BEGIN
    INSERT OR IGNORE INTO local_export_used_ids VALUES(OLD.owner_id, OLD.id);
END;
