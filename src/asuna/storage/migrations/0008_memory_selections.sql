-- Seleccion pendiente de una operacion conversacional de memoria
-- (mostrar/corregir/olvidar) cuando hay varios candidatos o se requiere
-- confirmacion/contenido en varios turnos. Persistida para sobrevivir
-- reinicios y ser segura entre procesos. Solo identificadores y versiones:
-- candidates_json guarda [{"id":..,"v":..}], JAMAS contenido, titulo ni
-- fragmentos. A lo sumo una por (owner, session); se coordina con la reserva
-- global (proposal_reservations) para no encimarse con propuestas.

CREATE TABLE memory_selections (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    operation TEXT NOT NULL CHECK (operation IN ('show', 'correct', 'forget')),
    stage TEXT NOT NULL CHECK (stage IN ('awaiting_choice', 'awaiting_content', 'awaiting_confirm', 'awaiting_show_confirm', 'awaiting_show_reinforced')),
    candidates_json TEXT NOT NULL,
    chosen_id TEXT,
    chosen_version INTEGER,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    row_version INTEGER NOT NULL DEFAULT 0 CHECK (row_version >= 0),
    UNIQUE (owner_id, session_id)
);
