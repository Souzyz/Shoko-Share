-- Unicidad de origin_ref cuando no es NULL. Es la base de la idempotencia
-- atomica de la memoria: las claves van namespaceadas por origen (p. ej.
-- working:<clave>), de modo que la unicidad global por valor no colisiona
-- entre origenes distintos. No modifica la migracion 0001.

CREATE UNIQUE INDEX idx_memory_records_origin_ref_unique
    ON memory_records (origin_ref)
    WHERE origin_ref IS NOT NULL;
