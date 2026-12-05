-- Memoria funcional (bloque de memoria). Decisiones del usuario: contenido,
-- titulo, etiquetas, razon y procedencia SOLO cifrados en content_ciphertext
-- (sobre autenticado, FieldCrypto). owner_id acota todo. category_general es
-- el unico descriptor no cifrado y de grano grueso (lista cerrada).
--
-- Estados: proposed -> active. Correccion reemplaza en sitio (sin copia del
-- contenido anterior). Olvidar borra fisicamente + stub de auditoria.

CREATE TABLE memories (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('proposed', 'active')),
    class TEXT NOT NULL CHECK (class IN ('preference', 'person', 'commitment', 'routine', 'project', 'decision', 'practical_fact', 'life_context')),
    sensitivity TEXT NOT NULL CHECK (sensitivity IN ('everyday', 'personal', 'private', 'highly_sensitive')),
    confirmation_stage TEXT CHECK (confirmation_stage IS NULL OR confirmation_stage IN ('awaiting_confirmation', 'awaiting_first', 'awaiting_reinforced')),
    proposal_kind TEXT CHECK (proposal_kind IS NULL OR proposal_kind IN ('create', 'correct')),
    target_id TEXT,
    target_version INTEGER,
    content_ciphertext BLOB NOT NULL,
    canonical_hmac BLOB NOT NULL,
    category_general TEXT NOT NULL CHECK (category_general IN ('cotidiano', 'personas', 'salud', 'finanzas', 'relaciones', 'ubicacion', 'otros')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    confirmed_at TEXT,
    expires_at TEXT,
    review_due_at TEXT,
    row_version INTEGER NOT NULL DEFAULT 0 CHECK (row_version >= 0),
    session_id TEXT,
    idempotency_key TEXT NOT NULL,
    UNIQUE (id, owner_id),
    UNIQUE (owner_id, idempotency_key),
    FOREIGN KEY (target_id) REFERENCES memories(id) ON DELETE CASCADE
);

-- Deduplicacion por dueno + clase, solo sobre recuerdos activos.
CREATE UNIQUE INDEX idx_memories_dedup
    ON memories (owner_id, class, canonical_hmac)
    WHERE status = 'active';

CREATE INDEX idx_memories_owner_status_class
    ON memories (owner_id, status, class);

-- Defensa en profundidad: a lo sumo una propuesta de memoria por sesion
-- (la exclusion global entre dominios la impone proposal_reservations).
CREATE UNIQUE INDEX idx_memories_one_proposed_session
    ON memories (owner_id, session_id)
    WHERE status = 'proposed';

CREATE INDEX idx_memories_review_due
    ON memories (owner_id, review_due_at)
    WHERE review_due_at IS NOT NULL;

-- Indice de busqueda: HMAC keyed de terminos, jamas texto plano. La FK
-- compuesta impide un termino con owner distinto al de su recuerdo.
CREATE TABLE memory_terms (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    memory_id TEXT NOT NULL,
    term_hmac BLOB NOT NULL,
    FOREIGN KEY (memory_id, owner_id) REFERENCES memories(id, owner_id) ON DELETE CASCADE
);

CREATE INDEX idx_memory_terms_lookup
    ON memory_terms (owner_id, term_hmac);

CREATE INDEX idx_memory_terms_memory
    ON memory_terms (memory_id);

-- Exclusiones de propuestas rechazadas: solo metadatos + HMAC del contenido
-- (dominio distinto al de dedup). Nunca texto, titulo, fragmentos ni tokens.
CREATE TABLE memory_exclusions (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    category_general TEXT NOT NULL CHECK (category_general IN ('cotidiano', 'personas', 'salud', 'finanzas', 'relaciones', 'ubicacion', 'otros')),
    content_hmac BLOB NOT NULL,
    rejected_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    UNIQUE (owner_id, content_hmac)
);

CREATE INDEX idx_memory_exclusions_expiry
    ON memory_exclusions (owner_id, expires_at);

-- Auditoria minima de borrado: id aleatorio, categoria general, fecha, tipo.
-- Jamas contenido, titulo ni hash del contenido.
-- (memory_audit ya existe desde 0001 para memoria durable; esta bitacora de
-- olvidos usa un nombre propio.)
CREATE TABLE memory_forget_audit (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    category_general TEXT NOT NULL CHECK (category_general IN ('cotidiano', 'personas', 'salud', 'finanzas', 'relaciones', 'ubicacion', 'otros')),
    occurred_at TEXT NOT NULL,
    operation TEXT NOT NULL CHECK (operation IN ('forgotten', 'category_forgotten', 'period_forgotten'))
);

CREATE INDEX idx_memory_forget_audit_owner
    ON memory_forget_audit (owner_id, occurred_at);
