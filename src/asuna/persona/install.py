"""Instalación de la Persona de FÁBRICA en el primer arranque (C10.3).

En una instalación nueva, `persona_dir` (p. ej. `%LOCALAPPDATA%\\ASUNA\\persona`)
no existe todavía. Este módulo copia la Persona de fábrica —un recurso
empaquetado en `asuna/persona/factory/`— a ese destino de forma ATÓMICA y SEGURA:

- Se instala SOLO si `persona_dir` no existe. Una Persona ya presente jamás se
  sobrescribe ni se fusiona (el usuario pudo haberla editado).
- La copia se prepara en un staging HERMANO administrado
  `persona.tmp-asuna-<uuid>` con un marcador interno `.asuna-staging`, y se
  publica con un `rename` atómico. Una cancelación a mitad nunca deja una
  Persona final parcial: el staging se borra y el destino no se crea.
- La recuperación de un staging previo es DEFENSIVA: solo se elimina un staging
  cuyo nombre, ubicación (hijo directo del padre) y marcador demuestran que es
  nuestro, verificado con `lstat` SIN seguir enlaces. Un symlink, un reparse
  point (junction), un directorio ajeno o algo fuera del padre se dejan
  INTACTOS: la seguridad gana sobre la limpieza.

La seguridad prima: nunca se sigue un enlace ni se borra nada dudoso.
"""

from __future__ import annotations

import logging
import os
import shutil
import stat
import uuid
from pathlib import Path

logger = logging.getLogger(__name__)

STAGING_PREFIX = "persona.tmp-asuna-"
STAGING_MARKER = ".asuna-staging"
_MARKER_CONTENT = "Staging temporal de la Persona de ASUNA. Se puede borrar.\n"

# Bit de reparse point de Windows (junctions, enlaces de directorio). En otras
# plataformas la máscara no existe; se degrada a 0 sin efecto.
_REPARSE = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)


class PersonaInstallError(RuntimeError):
    """La Persona de fábrica no pudo instalarse."""


def factory_persona_source() -> Path:
    """Directorio del recurso de Persona de fábrica empaquetado con ASUNA."""
    return Path(__file__).resolve().parent / "factory"


def _lstat_or_none(path: Path) -> os.stat_result | None:
    try:
        return path.lstat()
    except OSError:
        return None


def _is_reparse_or_symlink(st: os.stat_result) -> bool:
    if stat.S_ISLNK(st.st_mode):
        return True
    attributes = getattr(st, "st_file_attributes", 0)
    return bool(attributes & _REPARSE)


def _is_own_staging(entry: Path, parent: Path) -> bool:
    """True SOLO si `entry` es un staging nuestro, validado sin seguir enlaces:
    hijo directo del padre, directorio real (no symlink/reparse) y con el
    marcador administrado (archivo regular, tampoco un enlace)."""
    if entry.parent != parent:
        return False  # no es hijo directo del padre
    st = _lstat_or_none(entry)
    if st is None or _is_reparse_or_symlink(st) or not stat.S_ISDIR(st.st_mode):
        return False
    marker = entry / STAGING_MARKER
    mst = _lstat_or_none(marker)
    if mst is None or _is_reparse_or_symlink(mst) or not stat.S_ISREG(mst.st_mode):
        return False
    return True


def _cleanup_own_stale_staging(parent: Path) -> None:
    """Recupera stagings PROPIOS huérfanos de intentos previos. Cualquier entrada
    con el prefijo que no supere TODAS las validaciones se deja intacta y se
    registra el tipo de anomalía (nunca su contenido)."""
    try:
        entries = list(parent.iterdir())
    except OSError:
        return
    for entry in entries:
        if not entry.name.startswith(STAGING_PREFIX):
            continue
        if _is_own_staging(entry, parent):
            shutil.rmtree(entry, ignore_errors=True)
        else:
            logger.warning(
                "Staging de Persona con nombre reservado pero no validado; se "
                "deja intacto (posible enlace, reparse o directorio ajeno)."
            )


def _copy_factory_into(source: Path, staging: Path) -> None:
    """Crea el staging, escribe el marcador y copia los archivos de fábrica.
    `mkdir` sin `exist_ok`: un uuid colisionado (improbable) falla en vez de
    reutilizar un directorio ajeno."""
    if not source.is_dir():
        raise PersonaInstallError(
            f"El recurso de Persona de fábrica no existe: {source}"
        )
    staging.mkdir()
    (staging / STAGING_MARKER).write_text(_MARKER_CONTENT, encoding="utf-8")
    copied = 0
    for item in sorted(source.iterdir()):
        if item.is_file() and not item.is_symlink():
            shutil.copy2(item, staging / item.name)
            copied += 1
    if copied == 0:
        raise PersonaInstallError(
            f"El recurso de Persona de fábrica está vacío: {source}"
        )


def ensure_factory_persona(
    persona_dir: Path, *, factory_source: Path | None = None
) -> bool:
    """Instala la Persona de fábrica en `persona_dir` SOLO si no existe.

    Devuelve True si la instaló, False si ya había una Persona (o un enlace) en
    el destino. Atómica: publica con `os.rename`; una cancelación a mitad borra
    el staging y no deja una Persona final parcial. Nunca sobrescribe ni fusiona.
    """
    persona_dir = Path(persona_dir)
    # `exists()` sigue enlaces; `is_symlink()` cubre un symlink colgante. En
    # cualquiera de los dos casos el destino ya está "ocupado": no se toca.
    if persona_dir.exists() or persona_dir.is_symlink():
        return False

    parent = persona_dir.parent
    parent.mkdir(parents=True, exist_ok=True)
    _cleanup_own_stale_staging(parent)

    source = factory_source if factory_source is not None else factory_persona_source()
    staging = parent / f"{STAGING_PREFIX}{uuid.uuid4().hex}"
    try:
        _copy_factory_into(source, staging)
        # Reverificar justo antes de publicar: si el destino apareció mientras
        # copiábamos, NO se sobrescribe.
        if persona_dir.exists() or persona_dir.is_symlink():
            shutil.rmtree(staging, ignore_errors=True)
            return False
        os.rename(staging, persona_dir)
        # Publicado: retirar el marcador de staging del destino final. Se
        # conserva mientras el directorio ES un staging (para que un huérfano
        # siga siendo reconocible), y se limpia tras publicar (best-effort).
        try:
            (persona_dir / STAGING_MARKER).unlink()
        except OSError:
            pass
    except FileExistsError:
        # Otro proceso publicó el destino: no se sobrescribe.
        shutil.rmtree(staging, ignore_errors=True)
        return False
    except BaseException:
        # Cancelación o error a mitad: el staging se borra; el destino nunca
        # queda parcialmente escrito (aún no se hizo el rename).
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return True
