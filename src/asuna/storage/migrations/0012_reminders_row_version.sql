-- Anade row_version a reminders (optimistic concurrency), simetrico con
-- memories y pending_actions. Cierra la ventana ABA de la interfaz Desktop:
-- una tarjeta vieja de una ocurrencia entregada no puede actuar sobre una
-- ocurrencia posterior que haya vuelto al mismo estado (delivered v1 ->
-- snoozed -> scheduled -> delivered vN). Cada mutacion real de la fila
-- incrementa la version exactamente una vez; las operaciones de una tarjeta
-- exigen id + row_version (+ estado) de forma atomica. Las filas existentes
-- arrancan en 0.

ALTER TABLE reminders ADD COLUMN row_version INTEGER NOT NULL DEFAULT 0 CHECK (row_version >= 0);
