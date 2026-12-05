-- Manos: diario de tareas y pasos. El objetivo, el alcance, los
-- parametros, las observaciones y los datos de reversion viven solo dentro
-- de payload_ciphertext; en claro quedan identificadores, estados y fechas.
CREATE TABLE hands_tasks (
    owner_id TEXT NOT NULL,
    id TEXT NOT NULL,
    session_id TEXT,
    state TEXT NOT NULL CHECK (state IN ('proposed', 'working', 'paused',
        'needs_intervention', 'completed', 'failed', 'uncertain', 'stopped',
        'rejected', 'expired')),
    row_version INTEGER NOT NULL CHECK (typeof(row_version) = 'integer' AND row_version > 0),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    payload_ciphertext BLOB NOT NULL,
    PRIMARY KEY (owner_id, id)
);

CREATE INDEX idx_hands_tasks_state ON hands_tasks (owner_id, state);

CREATE INDEX idx_hands_tasks_session ON hands_tasks (owner_id, session_id, created_at);

CREATE TABLE hands_steps (
    owner_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    seq INTEGER NOT NULL CHECK (typeof(seq) = 'integer' AND seq > 0),
    status TEXT NOT NULL CHECK (status IN ('planned', 'running', 'verified',
        'observed', 'failed', 'uncertain', 'blocked', 'skipped')),
    row_version INTEGER NOT NULL CHECK (typeof(row_version) = 'integer' AND row_version > 0),
    payload_ciphertext BLOB NOT NULL,
    PRIMARY KEY (owner_id, task_id, seq),
    FOREIGN KEY (owner_id, task_id) REFERENCES hands_tasks (owner_id, id) ON DELETE CASCADE
);

-- Un id de tarea borrado no se reutiliza.
CREATE TABLE hands_used_ids (
    owner_id TEXT NOT NULL,
    id TEXT NOT NULL,
    PRIMARY KEY (owner_id, id)
);

CREATE TRIGGER hands_task_delete_receipt AFTER DELETE ON hands_tasks
BEGIN
    INSERT OR IGNORE INTO hands_used_ids VALUES (OLD.owner_id, OLD.id);
END;

-- La reserva global de propuestas (una viva por sesion entre dominios)
-- incorpora el dominio 'hands'. SQLite no altera un CHECK: se reconstruye.
CREATE TABLE proposal_reservations_nueva (
    reservation_id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    domain TEXT NOT NULL CHECK (domain IN ('memory', 'reminder', 'hands')),
    proposal_ref TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    UNIQUE (owner_id, session_id)
);

INSERT INTO proposal_reservations_nueva
    (reservation_id, owner_id, session_id, domain, proposal_ref, created_at, expires_at)
SELECT reservation_id, owner_id, session_id, domain, proposal_ref, created_at, expires_at
FROM proposal_reservations;

DROP TABLE proposal_reservations;

ALTER TABLE proposal_reservations_nueva RENAME TO proposal_reservations;

CREATE INDEX idx_proposal_reservations_owner_session
    ON proposal_reservations (owner_id, session_id);
