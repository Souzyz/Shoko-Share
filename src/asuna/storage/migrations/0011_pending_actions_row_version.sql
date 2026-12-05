-- Anade row_version a pending_actions (optimistic concurrency), simetrico con
-- `memories`. Una tarjeta de propuesta de recordatorio vieja no puede confirmar
-- ni rechazar una propuesta que cambio (por ejemplo, tras fusionar una
-- respuesta del usuario con `update_params`): la version se incrementa en cada
-- mutacion del payload y se exige en el WHERE de confirmar/rechazar por
-- referencia versionada. Las filas existentes arrancan en 0.

ALTER TABLE pending_actions ADD COLUMN row_version INTEGER NOT NULL DEFAULT 0;
