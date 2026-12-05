"""Estado de paginación compartido por los controladores de Memoria y
Recordatorios (consolidación pre-voz): metadatos SEGUROS (conteos y banderas),
jamás contenido. Lo consume el bloque «Cargar más» de las vistas.

Tamaño de página único: `TAMANO_PAGINA` de la capa de presentación (50).
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class PaginacionView:
    cargados: int = 0            # filas a la vista (todas las páginas cargadas)
    total: int = 0               # activos en almacenamiento (SQL, sin descifrar)
    hay_mas: bool = False        # existe cursor de siguiente página
    cargando: bool = False       # «Cargar más» en vuelo
    aviso: str | None = None     # fallo de la última página (las cargadas siguen)
    paginas: int = 0             # páginas cargadas
    puede_cargar: bool = False   # el control acepta la intención ahora

    @property
    def restantes(self) -> int:
        return max(self.total - self.cargados, 0)
