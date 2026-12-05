"""Lecturas de la recuperación de un salto por enlaces explícitos (M2-C).

El id del otro extremo de un enlace está SELLADO en su carga: no se puede
leer el enlace y ese extremo en una sola sentencia. Por eso hay dos
lecturas, separadas a propósito:

- **`discover` · descubrimiento, NO confiable.** Una llamada a la base: por
  cada extremo pedido, la sentencia auditada `sql_links_of(limited=True)`
  (solo enlaces ACTIVOS, `LIMIT` en SQL, orden `updated_at DESC, id`). Las
  filas se devuelven en bruto: una fila corrupta no tumba a las demás.

- **`snapshot` · el PUNTO DE CONSISTENCIA.** Una sola llamada a la base
  dentro de `transaction(conn)` (`BEGIN` diferido): todas sus lecturas
  salen de UNA instantánea WAL, también frente a escritores de otro proceso
  (la CLI). Revalida cada directo (activo, misma versión y mismo sobre que
  leyó M1), relee cada enlace candidato por id (activo, misma versión,
  mismos bytes de carga y mismo par que se autenticaron fuera) y lee cada
  otro extremo por id con las puertas de sensibilidad y categoría en SQL.
  Corre siempre que corrió el descubrimiento y revalida TODOS los directos
  seleccionados con la puerta del turno. Todo relacionado aceptado procede
  de esta instantánea; los directos proceden de la lectura de M1 y aquí solo
  se confirman o se retiran.

El repositorio no descifra nada: los ids de recuerdo que recibe los obtuvo
el servicio de cargas autenticadas. Lecturas puntuales por clave primaria:
una lista `IN` con `status = 'active'` recorre el rango de todo el
propietario (medido). Las pruebas fijan los planes de las sentencias que
de verdad se ejecutan, capturadas en la conexión.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from asuna.storage.db import Database, transaction
from asuna.storage.repos.memories import MemoryRow, active_memory_row_on_conn
from asuna.storage.repos.memory_links import active_link_on_conn, links_of_on_conn


@dataclass(frozen=True)
class DiscoveredLink:
    """Fila de enlace ACTIVO tal como la devolvió SQL, sin interpretar."""

    id: str
    row_version: int
    endpoint_low: object
    endpoint_high: object
    payload_ciphertext: object

    def __repr__(self) -> str:  # sin carga
        return f"DiscoveredLink(id={self.id!r}, row_version={self.row_version})"


@dataclass(frozen=True)
class SnapshotDirect:
    """Directo tal como lo leyó M1: se revalida en la instantánea."""

    memory_id: str
    row_version: int
    content_ciphertext: bytes

    def __repr__(self) -> str:
        return f"SnapshotDirect(memory_id={self.memory_id!r}, row_version={self.row_version})"


@dataclass(frozen=True)
class SnapshotCandidate:
    """Enlace cuya carga ya se autenticó fuera: se relee por id y se exige
    que siga siendo EXACTAMENTE esa fila; `other_id` es el otro extremo."""

    direct_id: str
    link_id: str
    link_version: int
    payload_ciphertext: bytes
    endpoint_low: bytes
    endpoint_high: bytes
    other_id: str

    def __repr__(self) -> str:
        return f"SnapshotCandidate(link_id={self.link_id!r}, direct_id={self.direct_id!r})"


@dataclass(frozen=True)
class ExpansionSnapshot:
    """Lo que una sola instantánea confirmó."""

    directs_intact: frozenset[str]
    links_intact: frozenset[str]
    related: Mapping[str, MemoryRow]

    def __repr__(self) -> str:  # sin sobres
        return (f"ExpansionSnapshot(directs={len(self.directs_intact)}, "
                f"links={len(self.links_intact)}, related={len(self.related)})")


class LinkExpansionReader:
    """Lector de solo lectura para la recuperación de un salto. No muta nada
    y no guarda estado entre llamadas (sin cachés)."""

    def __init__(self, db: Database) -> None:
        self._db = db

    async def discover(
        self, owner_id: str, endpoints: Sequence[bytes], *, limit: int
    ) -> tuple[tuple[DiscoveredLink, ...], ...]:
        """Por cada digest de extremo, en orden, sus enlaces ACTIVOS más
        recientes (como mucho `limit`, en SQL)."""

        def work(conn: sqlite3.Connection) -> tuple[tuple[DiscoveredLink, ...], ...]:
            out = []
            for endpoint in endpoints:
                filas = links_of_on_conn(conn, owner_id, endpoint, limit=limit)
                out.append(tuple(
                    DiscoveredLink(
                        id=fila["id"], row_version=fila["row_version"],
                        endpoint_low=fila["endpoint_low"], endpoint_high=fila["endpoint_high"],
                        payload_ciphertext=fila["payload_ciphertext"])
                    for fila in filas))
            return tuple(out)

        return await self._db.run(work)

    async def snapshot(
        self,
        owner_id: str,
        *,
        directs: Sequence[SnapshotDirect],
        candidates: Sequence[SnapshotCandidate],
        direct_sensitivities: tuple[str, ...],
        sensitivities: tuple[str, ...],
        category_general: str | None,
    ) -> ExpansionSnapshot:
        """El punto de consistencia. Revalida TODOS los directos que se le
        pasan con la puerta del turno (`direct_sensitivities`) y la categoría
        pedida: uno olvidado, corregido o que dejó de estar autorizado no queda
        en `directs_intact`. Lee solo lo necesario del resto: los enlaces de
        directos intactos y los extremos de enlaces intactos, cada extremo una
        vez."""

        def work(conn: sqlite3.Connection) -> ExpansionSnapshot:
            with transaction(conn):
                intactos: set[str] = set()
                for directo in directs:
                    try:
                        fila = active_memory_row_on_conn(
                            conn, owner_id, directo.memory_id,
                            sensitivities=direct_sensitivities,
                            category_general=category_general)
                    except ValueError:
                        fila = None
                    if (fila is not None and fila.row_version == directo.row_version
                            and fila.content_ciphertext == directo.content_ciphertext):
                        intactos.add(directo.memory_id)
                enlaces: set[str] = set()
                for candidato in candidates:
                    if candidato.direct_id not in intactos or candidato.link_id in enlaces:
                        continue
                    fila = active_link_on_conn(conn, owner_id, candidato.link_id)
                    if (fila is not None and fila["row_version"] == candidato.link_version
                            and fila["payload_ciphertext"] == candidato.payload_ciphertext
                            and fila["endpoint_low"] == candidato.endpoint_low
                            and fila["endpoint_high"] == candidato.endpoint_high):
                        enlaces.add(candidato.link_id)
                relacionados: dict[str, MemoryRow] = {}
                leidos: set[str] = set()
                for candidato in candidates:
                    otro = candidato.other_id
                    if candidato.link_id not in enlaces or otro in leidos:
                        continue
                    leidos.add(otro)
                    try:
                        fila = active_memory_row_on_conn(
                            conn, owner_id, otro, sensitivities=sensitivities,
                            category_general=category_general)
                    except ValueError:
                        fila = None
                    if fila is not None:
                        relacionados[otro] = fila
                return ExpansionSnapshot(frozenset(intactos), frozenset(enlaces), relacionados)

        return await self._db.run(work)

