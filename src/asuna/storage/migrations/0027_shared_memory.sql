-- Memoria compartida: lo que Shoko guarda en el iPhone, la Mac y la PC, con la
-- copia principal en la Raspberry. El contenido, los nombres y los ids que
-- vienen de la escuela viven SOLO cifrados o como digest con clave; en claro
-- quedan el tipo de cosa, el numero de cambio y las fechas.
--
-- `rev` es un contador unico por dueno: cada cambio, alta o borrado, toma el
-- siguiente. Un aparato que estuvo apagado pide «lo que cambio desde N».

CREATE TABLE shared_state (
    owner_id TEXT PRIMARY KEY,
    -- Cambia al restaurar un respaldo: los aparatos vuelven a comparar todo.
    epoch TEXT NOT NULL,
    last_rev INTEGER NOT NULL DEFAULT 0 CHECK (last_rev >= 0)
);

CREATE TABLE shared_things (
    owner_id TEXT NOT NULL,
    thing_key BLOB NOT NULL,
    kind TEXT NOT NULL,
    rev INTEGER NOT NULL CHECK (rev > 0),
    device_id TEXT NOT NULL,
    changed_at TEXT NOT NULL,
    print BLOB NOT NULL,
    payload_ciphertext BLOB NOT NULL,
    file_key BLOB,
    file_ciphertext BLOB,
    PRIMARY KEY (owner_id, thing_key),
    CHECK ((file_key IS NULL) = (file_ciphertext IS NULL))
);

CREATE UNIQUE INDEX idx_shared_things_rev ON shared_things (owner_id, rev);

CREATE INDEX idx_shared_things_kind ON shared_things (owner_id, kind, rev);

CREATE INDEX idx_shared_things_file ON shared_things (owner_id, file_key)
    WHERE file_key IS NOT NULL;

-- Lo borrado se recuerda para siempre: un aparato que estuvo meses apagado no
-- lo revive. Solo el id, que es aleatorio; nunca que era.
CREATE TABLE shared_gone (
    owner_id TEXT NOT NULL,
    id TEXT NOT NULL,
    rev INTEGER NOT NULL CHECK (rev > 0),
    device_id TEXT NOT NULL,
    gone_at TEXT NOT NULL,
    PRIMARY KEY (owner_id, id)
);

CREATE UNIQUE INDEX idx_shared_gone_rev ON shared_gone (owner_id, rev);

-- Los archivos (fotos, PDF, notas de voz) viven cifrados en disco, con el
-- digest con clave de su contenido como nombre.
CREATE TABLE shared_files (
    owner_id TEXT NOT NULL,
    file_key BLOB NOT NULL,
    size INTEGER NOT NULL CHECK (size >= 0),
    added_at TEXT NOT NULL,
    PRIMARY KEY (owner_id, file_key)
);

-- Una clave por aparato, para poder quitar uno sin tocar a los demas. De la
-- clave solo queda su digest.
CREATE TABLE shared_devices (
    owner_id TEXT NOT NULL,
    id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('iphone', 'mac', 'pc', 'farol')),
    name_ciphertext BLOB NOT NULL,
    token_digest BLOB NOT NULL UNIQUE,
    created_at TEXT NOT NULL,
    seen_at TEXT,
    revoked_at TEXT,
    PRIMARY KEY (owner_id, id)
);

-- Que version de cada recuerdo de `memories` ya se compartio, y con que
-- cambio. `apart`: se comparte, pero no entra a `memories`.
CREATE TABLE shared_facts (
    owner_id TEXT NOT NULL,
    memory_id TEXT NOT NULL,
    seen_version INTEGER NOT NULL,
    fact_rev INTEGER NOT NULL,
    apart INTEGER NOT NULL DEFAULT 0 CHECK (apart IN (0, 1)),
    PRIMARY KEY (owner_id, memory_id)
);

-- Solo en un aparato que copia a la Raspberry, como la PC: hasta donde se puso
-- al dia y como quedo cada cosa la ultima vez que las dos coincidieron.
CREATE TABLE shared_peer_state (
    owner_id TEXT PRIMARY KEY,
    epoch TEXT NOT NULL,
    cursor INTEGER NOT NULL DEFAULT 0,
    gone_cursor INTEGER NOT NULL DEFAULT 0,
    caught_up_at TEXT
);

CREATE TABLE shared_peer_bases (
    owner_id TEXT NOT NULL,
    thing_key BLOB NOT NULL,
    base_rev INTEGER NOT NULL,
    base_print BLOB NOT NULL,
    PRIMARY KEY (owner_id, thing_key)
);
