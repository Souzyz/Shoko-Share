-- Anade created_at a session_state para titular sesiones de forma estable y
-- determinista, derivada SOLO del timestamp de creacion (jamas del contenido,
-- para no filtrar datos sensibles por el titulo). El listado y el titulado de
-- sesiones que consume la interfaz Desktop se apoyan en esta columna.
--
-- Backfill: las filas existentes toman created_at = updated_at (su ultima
-- actividad conocida es la mejor aproximacion disponible de su creacion). Las
-- filas nuevas fijan created_at explicitamente en el repositorio.

ALTER TABLE session_state ADD COLUMN created_at TEXT;

UPDATE session_state SET created_at = updated_at WHERE created_at IS NULL;
