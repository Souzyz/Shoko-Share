-- Coordinacion global de propuestas entre dominios (memoria y recordatorios)
-- y rate-limit de propuestas mostradas. Sin contenido: solo identificadores,
-- sesion, dominio y marcas de tiempo.

-- A lo sumo una propuesta viva por (owner, session) entre TODOS los dominios.
-- El UNIQUE es el candado duro; la adquisicion en BEGIN IMMEDIATE serializa
-- entre procesos.
CREATE TABLE proposal_reservations (
    reservation_id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    domain TEXT NOT NULL CHECK (domain IN ('memory', 'reminder')),
    proposal_ref TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    UNIQUE (owner_id, session_id)
);

CREATE INDEX idx_proposal_reservations_owner_session
    ON proposal_reservations (owner_id, session_id);

-- Rate-limit persistente de propuestas mostradas (append-only): sobrevive
-- aunque la propuesta se confirme, rechace, cancele o borre. Sin titulo,
-- texto, HMAC del contenido ni categoria sensible.
CREATE TABLE proposal_shown_events (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    shown_at TEXT NOT NULL,
    event_type TEXT NOT NULL CHECK (event_type IN ('proposal_shown'))
);

CREATE INDEX idx_proposal_shown_owner_time
    ON proposal_shown_events (owner_id, shown_at);
