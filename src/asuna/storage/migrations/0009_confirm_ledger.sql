-- Ledger de resultados de confirmacion de memoria (idempotencia).
-- Al confirmar una propuesta (guardado o correccion) se registra AQUI el
-- resultado en la MISMA transaccion que la mutacion. Si el usuario repite el "si"
-- cuando ya no hay propuesta viva, el servicio devuelve la MISMA evidencia
-- desde este ledger (dentro de la ventana de idempotencia), sin volver a
-- mutar ni fingir que no habia nada. Solo identificadores y marcas de
-- tiempo: jamas contenido, titulo ni hash del contenido.
--
-- A lo sumo un resultado por (owner, session): el ultimo confirm de esa
-- sesion. `expires_at` acota la ventana de reproduccion (TTL de propuesta).

CREATE TABLE memory_confirm_ledger (
    owner_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    proposal_id TEXT NOT NULL,
    action_kind TEXT NOT NULL CHECK (action_kind IN ('memory_saved', 'memory_corrected')),
    action_id TEXT NOT NULL,
    occurred_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    PRIMARY KEY (owner_id, session_id)
);

CREATE INDEX idx_memory_confirm_ledger_expiry
    ON memory_confirm_ledger (owner_id, expires_at);
