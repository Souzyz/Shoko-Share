-- Esquema inicial de ASUNA (seccion I del documento de arquitectura).
-- Todas las marcas de tiempo se guardan en UTC, formato ISO 8601 (texto).
-- Restriccion del runner (via sqlite3.complete_statement): cada sentencia
-- termina con punto y coma al final de su linea. Se permiten puntos y coma
-- dentro de strings y de comentarios de linea o de bloque.

-- schema_migrations: el runner la crea antes de leer este archivo (huevo y
-- gallina); se declara aqui con IF NOT EXISTS para que el esquema completo
-- quede documentado en la migracion, como exige la seccion I.
CREATE TABLE IF NOT EXISTS schema_migrations (
    name TEXT PRIMARY KEY,
    applied_at TEXT NOT NULL
);

-- Estado persistente de la conversacion: lo minimo para sobrevivir un
-- reinicio (ultimos turnos como JSON, resumen compacto, idioma detectado).
CREATE TABLE session_state (
    session_id TEXT PRIMARY KEY,
    summary TEXT NOT NULL DEFAULT '',
    recent_turns TEXT NOT NULL DEFAULT '[]',
    language TEXT NOT NULL DEFAULT 'es',
    updated_at TEXT NOT NULL
);

-- Recuerdos en tres niveles. El contenido con sensitivity='sensitive' se
-- guarda cifrado por campos (Fernet); expires_at solo puede ser NULL en
-- el nivel durable.
CREATE TABLE memory_records (
    id TEXT PRIMARY KEY,
    level TEXT NOT NULL CHECK (level IN ('working', 'daily', 'durable')),
    category TEXT NOT NULL,
    content TEXT NOT NULL,
    source TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT,
    sensitivity TEXT NOT NULL DEFAULT 'normal'
        CHECK (sensitivity IN ('normal', 'sensitive')),
    status TEXT NOT NULL DEFAULT 'active'
        CHECK (status IN ('active', 'proposed', 'archived')),
    origin_ref TEXT,
    CHECK (level = 'durable' OR expires_at IS NOT NULL)
);

CREATE INDEX idx_memory_records_level_expires
    ON memory_records (level, expires_at);

CREATE INDEX idx_memory_records_category
    ON memory_records (category);

-- Auditoria de recuerdos durable/sensitive: creacion, edicion, promocion,
-- aprobacion, rechazo y borrado quedan registrados.
CREATE TABLE memory_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    record_id TEXT NOT NULL,
    action TEXT NOT NULL
        CHECK (action IN ('create', 'update', 'promote', 'approve', 'reject', 'delete')),
    detail TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX idx_memory_audit_record
    ON memory_audit (record_id);

-- Acciones pendientes de confirmacion (TTL 10 min). La clave de
-- idempotencia impide ejecuciones duplicadas incluso tras un crash.
CREATE TABLE pending_actions (
    id TEXT PRIMARY KEY,
    tool_name TEXT NOT NULL,
    params TEXT NOT NULL,
    preview TEXT NOT NULL,
    risk TEXT NOT NULL CHECK (risk IN ('low', 'medium', 'high', 'manual')),
    idempotency_key TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'confirmed', 'executed', 'cancelled', 'expired'))
);

CREATE INDEX idx_pending_actions_status_expires
    ON pending_actions (status, expires_at);

-- Cache de herramientas (agenda, estados) con TTL propio. Datos operativos,
-- no recuerdos: no aparecen en la revision de memoria.
CREATE TABLE tool_cache (
    cache_key TEXT PRIMARY KEY,
    payload TEXT NOT NULL,
    fetched_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'live'
        CHECK (source IN ('live', 'cache', 'simulated'))
);

CREATE INDEX idx_tool_cache_expires
    ON tool_cache (expires_at);

-- Tokens OAuth: unicamente material cifrado (Fernet produce texto base64
-- que se guarda como BLOB). Jamas tokens en claro; el descifrado ocurre
-- solo en security/ y el LLM nunca los ve.
CREATE TABLE oauth_tokens (
    provider TEXT PRIMARY KEY,
    ciphertext BLOB NOT NULL,
    scopes TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- Corridas de trabajos del scheduler (la logica llega en la habilidad
-- Rutina; la tabla existe desde 0001 por la seccion I).
CREATE TABLE job_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    rule_id TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    ok INTEGER CHECK (ok IN (0, 1)),
    skipped_reason TEXT
);

CREATE INDEX idx_job_runs_rule
    ON job_runs (rule_id, started_at);

-- Consumo del gateway LLM: cada llamada registra tokens y costo estimado.
-- 'day' (YYYY-MM-DD, zona configurada) permite sumar contra los limites
-- diario y mensual del presupuesto.
CREATE TABLE usage_costs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    occurred_at TEXT NOT NULL,
    day TEXT NOT NULL,
    provider TEXT NOT NULL,
    model TEXT,
    input_tokens INTEGER NOT NULL DEFAULT 0 CHECK (input_tokens >= 0),
    output_tokens INTEGER NOT NULL DEFAULT 0 CHECK (output_tokens >= 0),
    cost_mxn REAL NOT NULL DEFAULT 0 CHECK (cost_mxn >= 0)
);

CREATE INDEX idx_usage_costs_day
    ON usage_costs (day);
