-- 0015 - Enlaces explicitos entre recuerdos (M2-B1). Opcion C aprobada por
-- el usuario: un registro por enlace con los dos extremos como digests keyed
-- (dominio link_endpoint) en columnas indexadas y TODO lo demas (ids, tipo,
-- versiones, procedencia) dentro de una carga sellada. Quedan visibles la
-- estructura entre identificadores y metadatos correlacionables (marcas de
-- tiempo, estado, version, tamano de la carga); no es anonimato ni
-- ocultacion del grafo. Solo aditivo: no altera tablas anteriores.
--
-- Par canonico: endpoint_low < endpoint_high (orden de bytes), de modo que
-- A-B y B-A son la misma fila y el indice unico parcial impide dos enlaces
-- activos del mismo par. Estados: proposed -> active. Un enlace jamas lleva
-- contenido de los recuerdos.

CREATE TABLE memory_links (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('proposed', 'active')),
    endpoint_low BLOB NOT NULL,
    endpoint_high BLOB NOT NULL,
    payload_ciphertext BLOB NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    expires_at TEXT,
    session_id TEXT,
    row_version INTEGER NOT NULL DEFAULT 0 CHECK (row_version >= 0),
    CHECK (endpoint_low < endpoint_high),
    UNIQUE (id, owner_id)
);

-- Localizar los enlaces de un extremo: dos busquedas por indice (UNION),
-- una por cada columna del par; nunca un recorrido del propietario.
CREATE INDEX idx_memory_links_low
    ON memory_links (owner_id, endpoint_low);

CREATE INDEX idx_memory_links_high
    ON memory_links (owner_id, endpoint_high);

-- Unicidad del par ACTIVO, tambien en la base y no solo en el codigo.
CREATE UNIQUE INDEX idx_memory_links_active_pair
    ON memory_links (owner_id, endpoint_low, endpoint_high)
    WHERE status = 'active';

-- Listado acotado por keyset (updated_at DESC, id).
CREATE INDEX idx_memory_links_active_list
    ON memory_links (owner_id, status, updated_at, id);
