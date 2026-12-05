-- Corte de contexto persistente por owner. Al olvidar o corregir un
-- recuerdo, se avanza el corte: los turnos de conversacion anteriores dejan
-- de ensamblarse en solicitudes futuras (la conversacion sigue en SQLite
-- para auditoria, pero ContextAssembler no la vuelve a enviar). Frontera
-- tipada equivalente a context_epoch / cutoff_turn_id.

CREATE TABLE context_cutoffs (
    owner_id TEXT PRIMARY KEY,
    cutoff_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
