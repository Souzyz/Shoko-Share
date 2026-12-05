-- 0014 - Indice de EXPRESION para el keyset del inventario de memoria
-- (consolidacion pre-voz, auditoria final). Solo aditivo: no altera datos,
-- tablas ni migraciones anteriores.
--
-- Por que: el orden total del inventario es (rango de categoria, updated_at
-- DESC, id), donde el rango es un CASE sobre category_general en el orden
-- cerrado de CategoryGeneral. El indice 0013 (owner_id, status,
-- category_general, updated_at DESC, id) sirve al filtro y a los conteos, pero
-- SQLite no puede usarlo para ORDENAR por la expresion: cada pagina ordenaba
-- TODO el conjunto activo con un TEMP B-TREE (26 ms por pagina con 30 000
-- recuerdos). Un indice sobre la MISMA expresion deja que el planificador
-- entregue las filas ya ordenadas y se detenga en LIMIT: 0,3-1,5 ms por pagina
-- a esa escala. La expresion debe ser IDENTICA a `_RANGO_CATEGORIA_SQL`
-- (`asuna/storage/repos/memories.py`); una prueba lo comprueba.
CREATE INDEX IF NOT EXISTS idx_memories_active_rango ON memories (
    owner_id,
    status,
    (CASE category_general
        WHEN 'cotidiano' THEN 0
        WHEN 'personas' THEN 1
        WHEN 'salud' THEN 2
        WHEN 'finanzas' THEN 3
        WHEN 'relaciones' THEN 4
        WHEN 'ubicacion' THEN 5
        WHEN 'otros' THEN 6
        ELSE 7 END),
    updated_at DESC,
    id
);
