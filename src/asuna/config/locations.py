"""Resolución de las ubicaciones base del proceso ASUNA (rutas y `.env`).

Único módulo que conoce si ASUNA corre congelada (ejecutable PyInstaller,
`sys.frozen`) o en desarrollo. Separa una función PURA (`resolve_locations`),
que no toca `sys`, `os` ni el disco y recibe todo por parámetro, de una envoltura
delgada (`current_locations`) que lee el entorno real una sola vez.

Precedencia de ubicaciones:

1. Overrides EXPLÍCITOS del entorno del proceso: `ASUNA_ENV_FILE`,
   `ASUNA_PATHS__DATA_DIR`, `ASUNA_PATHS__PERSONA_DIR`. Se leen SOLO del entorno,
   jamás del `.env`: decidir dónde está el `.env` a partir del propio `.env` sería
   circular. Los overrides de `data_dir`/`persona_dir` se leen también del
   entorno por la misma regla (así las tres ubicaciones se resuelven antes de
   abrir cualquier archivo de configuración).
2. Modo instalado (`frozen=True`): raíz de datos bajo `%LOCALAPPDATA%\\ASUNA`.
   Si `LOCALAPPDATA` falta o está vacío se FALLA cerrado (`LocationsError`): NO
   se cae a la carpeta del ejecutable, donde ASUNA no debe escribir datos del
   usuario. TODAS las rutas resultantes son absolutas; un override relativo se
   normaliza léxicamente y se resuelve de forma determinista contra el `cwd`
   inyectado.
3. Modo desarrollo (`frozen=False`): se conserva el comportamiento observable
   actual (rutas relativas `data`, `persona` y `.env`; un override se usa tal
   cual, sin forzar absolutos).

Las ubicaciones resueltas se INYECTAN en `AsunaSettings` (ver `config.factory`),
preservando la precedencia de pydantic-settings: como el entorno ya se consideró
aquí, la inyección no compite con una segunda fuente.
"""

from __future__ import annotations

import enum
import os
import sys
from dataclasses import dataclass
from pathlib import Path

# Nombres EXACTOS de los overrides de ubicación en el entorno del proceso.
# Coinciden con las variables `ASUNA_*` que pydantic-settings reconocería, de
# modo que las dos vías (entorno → pydantic y entorno → locations → inyección)
# resuelven al mismo valor sin discrepancias.
ENV_FILE_OVERRIDE = "ASUNA_ENV_FILE"
DATA_DIR_OVERRIDE = "ASUNA_PATHS__DATA_DIR"
PERSONA_DIR_OVERRIDE = "ASUNA_PATHS__PERSONA_DIR"

# Variable estándar de Windows para datos por usuario, sin admin.
LOCALAPPDATA = "LOCALAPPDATA"
INSTALLED_DIR_NAME = "ASUNA"

# Defaults de desarrollo: idénticos a los históricos (PathsSettings y
# SettingsConfigDict(env_file=".env")). No forzar absolutos aquí.
DEV_DATA_DIR = Path("data")
DEV_PERSONA_DIR = Path("persona")
DEV_ENV_FILE = Path(".env")


class LocationsError(RuntimeError):
    """No se pudo determinar una ubicación base requerida (p. ej. falta
    `LOCALAPPDATA` en modo instalado). El mensaje es SEGURO: sin rutas de datos
    ni valores sensibles."""


class LocationMode(enum.Enum):
    """Modo de resolución. `frozen` (PyInstaller) ⇒ instalado; si no, desarrollo."""

    DEVELOPMENT = "development"
    INSTALLED = "installed"


@dataclass(frozen=True)
class AsunaLocations:
    """Ubicaciones resueltas del proceso, listas para inyectarse en Settings."""

    mode: LocationMode
    env_file: Path
    data_dir: Path
    persona_dir: Path


def _absolute_against(candidate: Path, cwd: Path) -> Path:
    """Vuelve `candidate` absoluta de forma determinista y SIN tocar el disco:
    una ruta absoluta se conserva; una relativa se ancla al `cwd` inyectado.
    Además normaliza LÉXICAMENTE (`os.path.normpath`) para colapsar `.` y `..`
    sin depender del sistema de archivos; no se resuelven enlaces simbólicos
    (eso tocaría el disco y sería no determinista entre entornos)."""
    base = candidate if candidate.is_absolute() else (cwd / candidate)
    return Path(os.path.normpath(base))


def _installed_base(environ: dict[str, str]) -> Path:
    """Raíz de datos en modo instalado: `%LOCALAPPDATA%\\ASUNA`. Si la variable
    falta o está vacía, FALLA de forma tipada y segura: ASUNA instalada exige esa
    ubicación estándar de Windows y jamás cae a la carpeta del ejecutable (donde
    no debe escribir datos del usuario)."""
    localappdata = environ.get(LOCALAPPDATA, "").strip()
    if not localappdata:
        raise LocationsError(
            "No se pudo determinar la carpeta de datos del usuario: falta la "
            "variable de entorno LOCALAPPDATA. ASUNA instalada requiere esa "
            "ubicación estándar de Windows."
        )
    return Path(localappdata) / INSTALLED_DIR_NAME


def resolve_locations(
    *,
    environ: dict[str, str],
    frozen: bool,
    executable_dir: Path,
    cwd: Path,
) -> AsunaLocations:
    """Resuelve las ubicaciones base de forma PURA (todo entra por parámetro).

    No lee `sys`, `os.environ` ni el disco: `environ` es un dict explícito y las
    ubicaciones del sistema (`frozen`, `executable_dir`, `cwd`) también. Así es
    determinista y probable con entornos sintéticos.
    """
    env_override = environ.get(ENV_FILE_OVERRIDE)
    data_override = environ.get(DATA_DIR_OVERRIDE)
    persona_override = environ.get(PERSONA_DIR_OVERRIDE)

    if frozen:
        # `executable_dir` se conserva en la firma por estabilidad, pero YA no
        # se usa como raíz de datos: en instalado la única raíz válida es
        # LOCALAPPDATA (fail-closed si falta).
        base = _installed_base(environ)
        env_file = (
            _absolute_against(Path(env_override), cwd)
            if env_override
            else base / ".env"
        )
        data_dir = (
            _absolute_against(Path(data_override), cwd)
            if data_override
            else base / "data"
        )
        persona_dir = (
            _absolute_against(Path(persona_override), cwd)
            if persona_override
            else base / "persona"
        )
        return AsunaLocations(
            mode=LocationMode.INSTALLED,
            env_file=env_file,
            data_dir=data_dir,
            persona_dir=persona_dir,
        )

    # Desarrollo: conducta observable histórica. Un override se usa tal cual
    # (relativo o absoluto), como haría pydantic hoy; no se fuerzan absolutos.
    return AsunaLocations(
        mode=LocationMode.DEVELOPMENT,
        env_file=Path(env_override) if env_override else DEV_ENV_FILE,
        data_dir=Path(data_override) if data_override else DEV_DATA_DIR,
        persona_dir=Path(persona_override) if persona_override else DEV_PERSONA_DIR,
    )


def is_frozen() -> bool:
    """¿El proceso corre como ejecutable congelado (PyInstaller)? Único punto de
    todo el código que consulta `sys.frozen`; el resto lo recibe como dato."""
    return bool(getattr(sys, "frozen", False))


def frozen_bundle_root() -> Path | None:
    """Raíz del bundle PyInstaller (`sys._MEIPASS`) si el proceso corre
    congelado; None en desarrollo. Vive aquí por el mismo contrato que
    `is_frozen`: este módulo es el ÚNICO que conoce los detalles de la
    plataforma congelada; el resto (p. ej. los assets de Desktop) los recibe
    ya resueltos."""
    bundle = getattr(sys, "_MEIPASS", None)
    return Path(bundle) if bundle else None


def current_locations() -> AsunaLocations:
    """Envoltura IMPURA: lee el entorno real del proceso una sola vez. Único
    punto de todo el código que consulta `sys.frozen`, `sys.executable` y el
    directorio de trabajo. El resto del programa recibe ubicaciones ya resueltas.
    """
    return resolve_locations(
        environ=dict(os.environ),
        frozen=is_frozen(),
        executable_dir=Path(sys.executable).resolve().parent,
        cwd=Path.cwd(),
    )
