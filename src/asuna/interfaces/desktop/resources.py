"""Resolución ÚNICA de los assets empaquetados de la interfaz Desktop (C10.6).

Una sola vía para localizar los assets tanto en desarrollo (checkout) como en
el ejecutable congelado (PyInstaller onedir), sin duplicar lógica entre
ventana, bandeja, empaquetado o accesos directos:

- Independiente del directorio de trabajo: se ancla al módulo (desarrollo) o
  a la raíz del bundle (`sys._MEIPASS`, congelado), nunca al CWD.
- Compatible con Unicode y rutas con espacios (solo operaciones `Path`).
- Sin rutas privadas escritas en el código y con errores SEGUROS: un recurso
  ausente o desconocido se reporta por su NOMBRE de catálogo, jamás con la
  ruta absoluta de la máquina.
- Probeable: la resolución es una función PURA (`resolve_assets_dir`) y todas
  las funciones aceptan una base inyectada.

El módulo no importa Qt al cargarse (la CLI de consola puede importarlo sin
arrastrar PySide6); `load_app_icon` lo importa de forma perezosa.
"""

from __future__ import annotations

from pathlib import Path

from asuna.config.locations import frozen_bundle_root, is_frozen

ASSETS_SUBDIR = "assets"

# Catálogo CERRADO de recursos empaquetados. Nombres estables y semánticos;
# cualquier nombre fuera del catálogo se rechaza de forma tipada.
ICON_ICO = "asuna.ico"
ICON_SIZES = (256, 128, 64, 48, 40, 32, 24, 20, 16)
ICON_STATES = ("normal", "atencion", "sin_conexion")


def icon_png_name(size: int) -> str:
    """Nombre de catálogo del PNG del estado normal a `size` px."""
    return f"iconos/asuna_icono_normal_{size}.png"


def state_png_name(state: str) -> str:
    """Nombre de catálogo del PNG de 256 px de un estado del icono."""
    return f"iconos/asuna_icono_{state}_256.png"


CATALOG = frozenset(
    {ICON_ICO}
    | {icon_png_name(size) for size in ICON_SIZES}
    | {state_png_name(state) for state in ("atencion", "sin_conexion")}
)


class ResourceError(RuntimeError):
    """Recurso empaquetado ausente o desconocido. El mensaje SOLO contiene el
    nombre de catálogo: nunca rutas absolutas de la máquina del usuario."""


def resolve_assets_dir(
    *, frozen: bool, bundle_root: Path | None, module_dir: Path
) -> Path:
    """Resuelve la carpeta de assets de forma PURA (todo entra por parámetro).

    Congelado: los datos viajan dentro del bundle bajo la MISMA ruta relativa
    del paquete (`asuna/interfaces/desktop/assets`), de modo que una única
    regla cubre ambos mundos. Sin `bundle_root` (o en desarrollo) se ancla al
    directorio del módulo. No toca el disco.
    """
    if frozen and bundle_root is not None:
        return (
            Path(bundle_root)
            / "asuna"
            / "interfaces"
            / "desktop"
            / ASSETS_SUBDIR
        )
    return Path(module_dir) / ASSETS_SUBDIR


def assets_dir() -> Path:
    """Envoltura IMPURA: los detalles del modo congelado llegan YA resueltos
    desde `config.locations` (único módulo que consulta la bandera frozen y
    la raíz del bundle). Independiente del CWD; estable durante el proceso."""
    return resolve_assets_dir(
        frozen=is_frozen(),
        bundle_root=frozen_bundle_root(),
        module_dir=Path(__file__).resolve().parent,
    )


def resource_path(name: str, *, base: Path | None = None) -> Path:
    """Ruta real de un recurso del catálogo. Error tipado y SEGURO si el
    nombre no pertenece al catálogo o el archivo no está donde el paquete lo
    prometió (jamás incluye la ruta absoluta en el mensaje)."""
    if name not in CATALOG:
        raise ResourceError(f"Recurso desconocido para ASUNA: {name}")
    root = Path(base) if base is not None else assets_dir()
    path = root.joinpath(*name.split("/"))
    if not path.is_file():
        raise ResourceError(f"Falta el recurso empaquetado: {name}")
    return path


def load_app_icon(state: str = "normal", *, base: Path | None = None):  # noqa: ANN201 - QIcon
    """QIcon del icono de ASUNA para ventana/barra de tareas/bandeja.

    `normal` monta los NUEVE tamaños del sistema multirresolución (el shell
    recibe el píxel optimizado por rango); `atencion`/`sin_conexion` usan su
    retrato de 256 px (Qt lo reduce; solo se emplean como estados de interfaz
    sobre fuentes honestas ya existentes). Import de Qt perezoso: la CLI de
    consola nunca lo paga."""
    from PySide6.QtGui import QIcon

    if state not in ICON_STATES:
        raise ResourceError(f"Estado de icono desconocido: {state}")
    icon = QIcon()
    if state == "normal":
        for size in ICON_SIZES:
            icon.addFile(str(resource_path(icon_png_name(size), base=base)))
    else:
        icon.addFile(str(resource_path(state_png_name(state), base=base)))
    return icon
