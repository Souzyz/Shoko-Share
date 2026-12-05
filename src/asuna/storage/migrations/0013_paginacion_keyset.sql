-- Consolidacion pre-voz: indices ADITIVOS para paginar por keyset el
-- inventario activo de memoria y el tablero de recordatorios activos sin
-- recorrer ni descifrar todo. No cambia datos ni esquema de tablas; es
-- compatible con bases existentes y reversible (solo indices).
--
-- Memoria: orden visual = (categoria en su orden cerrado, updated_at DESC,
-- id). El rango de categoria se calcula con CASE en la consulta; el indice
-- cubre el resto del recorrido por dueno/estado.
CREATE INDEX idx_memories_active_keyset
    ON memories (owner_id, status, category_general, updated_at DESC, id);

-- Recordatorios: la seccion (pendientes/hoy/proximos) se calcula con CASE en
-- la consulta; el indice acota el recorrido por estado y proximo disparo.
CREATE INDEX idx_reminders_active_keyset
    ON reminders (status, next_fire_utc, id);
