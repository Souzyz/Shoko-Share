-- Daily tasks and study blocks; content encrypted, no cloned reminders.
CREATE TABLE routine_items (
    owner_id TEXT NOT NULL,
    id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('task', 'study')),
    status TEXT NOT NULL CHECK(status IN ('pending', 'done')),
    target_day TEXT,
    row_version INTEGER NOT NULL CHECK(row_version > 0),
    payload_ciphertext BLOB NOT NULL,
    PRIMARY KEY(owner_id, id)
);

CREATE INDEX routine_day ON routine_items(owner_id, target_day, status);

-- A retry of an old create request must not resurrect a removed item.
CREATE TABLE routine_deleted_ids (
    owner_id TEXT NOT NULL,
    id TEXT NOT NULL,
    PRIMARY KEY(owner_id, id)
);

CREATE TRIGGER routine_delete_receipt AFTER DELETE ON routine_items
BEGIN
    INSERT OR IGNORE INTO routine_deleted_ids VALUES(OLD.owner_id, OLD.id);
END;

CREATE TABLE routine_preferences (
    owner_id TEXT PRIMARY KEY,
    row_version INTEGER NOT NULL CHECK(row_version > 0),
    payload_ciphertext BLOB NOT NULL
);
