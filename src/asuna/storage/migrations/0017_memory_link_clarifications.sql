-- 0017 - Aclaraciones de enlace ligadas a la sesion (M2-D2). Solo aditiva:
-- una tabla nueva; ninguna tabla, CHECK ni indice anterior cambia.
--
-- Cuando una referencia de una orden de relacionar encaja con varios
-- recuerdos, la aclaracion guarda la lista que el usuario vio para poder responder
-- "la segunda" o "la de guitarra" sin repetir la orden. A lo sumo una por
-- (owner, session); se coordina con la reserva global (proposal_reservations,
-- domain 'memory', proposal_ref = id de la aclaracion), asi que no convive
-- con una seleccion, una propuesta de recuerdo, de enlace o de recordatorio.
--
-- Opcion C, como 0015: los ids y versiones de los candidatos, el orden
-- mostrado, que lado esta pendiente y la eleccion viven SOLO en la carga
-- sellada, ligada a id, propietario y sesion. En claro quedan estructura de
-- sesion y metadatos correlacionables (que hay una aclaracion, cuando, su
-- vencimiento, cuantas transiciones por row_version y el tamano de la carga):
-- no es anonimato. Sin FK a memories (los ids van sellados): un olvido no la
-- borra en cascada; se detecta al elegir, al volver a mostrar o al proponer.
--
-- expires_at limita la VIGENCIA (el mismo TTL que las propuestas); no
-- garantiza borrado inmediato. Una fila vencida deja de contar y se borra
-- cuando se la encuentra o al crear otra aclaracion del mismo propietario.

CREATE TABLE memory_link_clarifications (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    payload_ciphertext BLOB NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    row_version INTEGER NOT NULL DEFAULT 0 CHECK (row_version >= 0),
    UNIQUE (owner_id, session_id)
);
