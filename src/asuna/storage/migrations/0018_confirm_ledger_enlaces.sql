-- Ledger de confirmacion: admitir tambien enlaces (M2-D3).
--
-- El CHECK de `action_kind` de 0009 solo admite 'memory_saved' y
-- 'memory_corrected', y SQLite NO permite alterar un CHECK: hay que
-- reconstruir la tabla. Se reconstruye conservando sus filas tal cual
-- (identificadores y fechas; jamas contenido) y se anaden dos columnas que
-- solo tienen sentido para enlaces:
--
--   link_operation  'created' | 'reconfirmed'
--   link_version    version del enlace tras la operacion
--
-- Hacen falta porque la evidencia de crear y la de reconfirmar son
-- IDENTICAS (`link_saved` con el mismo `action_id`): sin ellas, recuperar
-- una confirmacion no podria decir que operacion recuerda.
--
-- Las dos columnas van acopladas al tipo en las dos direcciones: presentes
-- si y solo si la accion es de enlace. `link_version` se exige ENTERO
-- POSITIVO por `typeof`, no solo `> 0`: en SQLite una columna INTEGER
-- acepta 1.5, 'abc' y blobs por afinidad de tipos.
--
-- Sigue habiendo A LO SUMO UNA fila por (owner_id, session_id): la ultima
-- confirmacion de esa sesion. `expires_at` acota la ventana de
-- reproduccion (TTL de propuesta); limita la VIGENCIA, no promete borrado.

CREATE TABLE memory_confirm_ledger_nueva (
    owner_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    proposal_id TEXT NOT NULL,
    action_kind TEXT NOT NULL CHECK (action_kind IN
        ('memory_saved', 'memory_corrected', 'link_saved')),
    action_id TEXT NOT NULL,
    link_operation TEXT CHECK (link_operation IN ('created', 'reconfirmed')),
    link_version INTEGER CHECK (
        link_version IS NULL
        OR (typeof(link_version) = 'integer' AND link_version > 0)
    ),
    occurred_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    PRIMARY KEY (owner_id, session_id),
    CHECK ((action_kind = 'link_saved') = (link_operation IS NOT NULL)),
    CHECK ((action_kind = 'link_saved') = (link_version IS NOT NULL))
);

INSERT INTO memory_confirm_ledger_nueva
    (owner_id, session_id, proposal_id, action_kind, action_id,
     occurred_at, expires_at)
SELECT owner_id, session_id, proposal_id, action_kind, action_id,
       occurred_at, expires_at
FROM memory_confirm_ledger;

DROP TABLE memory_confirm_ledger;

ALTER TABLE memory_confirm_ledger_nueva RENAME TO memory_confirm_ledger;

CREATE INDEX idx_memory_confirm_ledger_expiry
    ON memory_confirm_ledger (owner_id, expires_at);
