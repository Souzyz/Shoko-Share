-- Derivative semantic vectors are ciphertext, never a second memory authority.
CREATE TABLE memory_semantic (
    memory_id TEXT NOT NULL REFERENCES memories(id) ON DELETE CASCADE,
    owner_id TEXT NOT NULL,
    row_version INTEGER NOT NULL,
    model_id TEXT NOT NULL,
    payload_ciphertext BLOB NOT NULL,
    PRIMARY KEY (memory_id, model_id)
);

CREATE INDEX memory_semantic_owner ON memory_semantic(owner_id, model_id);

-- Any mutation invalidates the derivative in the same transaction, including
-- correction, reclassification and restore paths that bypass a service hook.
CREATE TRIGGER memory_semantic_invalidate AFTER UPDATE ON memories
BEGIN
    DELETE FROM memory_semantic WHERE memory_id = OLD.id;
END;
