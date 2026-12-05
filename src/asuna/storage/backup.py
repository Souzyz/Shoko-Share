"""Respaldo y restauración de la base SQLite de ASUNA (decisión 15).

Utilidad mínima y reutilizable sobre `sqlite3.Connection.backup()`:

- El respaldo se toma con la API de backup de SQLite (copia consistente
  aunque existan lectores), se escribe primero en un archivo temporal en el
  mismo directorio del destino, se verifica con `PRAGMA integrity_check` y
  solo entonces se coloca con reemplazo atómico (`os.replace`). Un destino
  existente se rechaza salvo `overwrite=True`; los directorios faltantes se
  crean.
- La restauración verifica el respaldo ANTES de tocar nada, rechaza por
  defecto sobrescribir una base existente y NUNCA restaura sobre una ruta
  abierta por alguna `Database` de este proceso: lo comprueba
  automáticamente contra el registro de `storage/db.py`, sin depender de
  que el llamador pase la instancia (`active_database` queda solo por
  compatibilidad). Usa archivo temporal + reemplazo atómico, aparta los
  sidecars `-wal`/`-shm`/`-journal` del destino (un WAL viejo jamás se
  aplica sobre la base restaurada) devolviéndolos íntegros ante cualquier
  fallo, verifica la integridad del resultado y jamás elimina el respaldo
  original.
- Los logs registran rutas, tamaños y resultados; nunca contenido.

ADVERTENCIA: el respaldo contiene la información de ASUNA tal cual (los
campos sensibles van cifrados por campos, pero el archivo completo NO está
cifrado todavía). Ver docs/backup_restore.md.

Fuera de alcance aquí (habilidad Rutina y posteriores): respaldos
automáticos, rotación, nube, cifrado de archivo completo, CLI general.
"""

from __future__ import annotations

import hashlib
import logging
import os
import sqlite3
import uuid
from datetime import datetime
from pathlib import Path

from pydantic import BaseModel, ConfigDict

from asuna.storage.db import (
    Database,
    DatabasePathInUseError,
    restore_reservation,
)
from asuna.storage.timefmt import utc_now

logger = logging.getLogger(__name__)

_SIDECAR_SUFFIXES = ("-wal", "-shm", "-journal")


class BackupError(RuntimeError):
    """Error de respaldo o restauración."""


class BackupDestinationExistsError(BackupError):
    """El destino ya existe y no se autorizó sobrescribir."""


class BackupIntegrityError(BackupError):
    """El archivo no supera PRAGMA integrity_check o no es una base SQLite."""


class RestoreTargetOpenError(BackupError):
    """El destino de la restauración es una Database actualmente abierta."""


class BackupMetadata(BaseModel):
    model_config = ConfigDict(frozen=True)

    path: Path
    size_bytes: int
    sha256: str
    created_at: datetime


def _sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _check_integrity(db_path: Path, what: str) -> None:
    try:
        connection = sqlite3.connect(db_path)
        try:
            row = connection.execute("PRAGMA integrity_check").fetchone()
        finally:
            connection.close()
    except sqlite3.DatabaseError as error:
        raise BackupIntegrityError(
            f"{what} no es una base SQLite legible: {type(error).__name__}."
        ) from error
    if row is None or row[0] != "ok":
        raise BackupIntegrityError(
            f"{what} no supera PRAGMA integrity_check."
        )


def _temp_path_next_to(destination: Path) -> Path:
    # En el mismo directorio: os.replace es atómico dentro del mismo volumen.
    return destination.parent / f".{destination.name}.tmp-{uuid.uuid4().hex}"


def _sidecars(path: Path) -> list[Path]:
    return [path.with_name(path.name + suffix) for suffix in _SIDECAR_SUFFIXES]


def _restrict_permissions(path: Path) -> None:
    # En POSIX, respaldos y bases restauradas quedan 0600 (dueño solamente).
    # En Windows los bits POSIX no aplican; rige la ACL del directorio.
    if os.name == "posix":
        os.chmod(path, 0o600)


def backup_database(
    source: Path, destination: Path, overwrite: bool = False
) -> BackupMetadata:
    """Crea una copia consistente de la base `source` en `destination`."""
    if not source.is_file():
        raise BackupError(f"No existe la base de origen: {source}")
    if destination.exists() and not overwrite:
        raise BackupDestinationExistsError(
            f"El destino de respaldo ya existe: {destination}. "
            "Usa overwrite=True solo si es intencional."
        )
    destination.parent.mkdir(parents=True, exist_ok=True)
    temp_path = _temp_path_next_to(destination)
    try:
        try:
            source_conn = sqlite3.connect(source)
            try:
                temp_conn = sqlite3.connect(temp_path)
                try:
                    # Copia consistente con la API de backup de SQLite.
                    source_conn.backup(temp_conn)
                finally:
                    temp_conn.close()
            finally:
                source_conn.close()
        except sqlite3.DatabaseError as error:
            raise BackupIntegrityError(
                f"La base de origen no es legible: {type(error).__name__}."
            ) from error
        _check_integrity(temp_path, "El respaldo recién creado")
        _restrict_permissions(temp_path)
        os.replace(temp_path, destination)
    except BaseException:
        temp_path.unlink(missing_ok=True)
        raise

    metadata = BackupMetadata(
        path=destination,
        size_bytes=destination.stat().st_size,
        sha256=_sha256_of(destination),
        created_at=utc_now(),
    )
    logger.info(
        "Respaldo creado: %s (%d bytes, sha256=%s)",
        metadata.path,
        metadata.size_bytes,
        metadata.sha256,
    )
    return metadata


def restore_database(
    backup_path: Path,
    target: Path,
    overwrite: bool = False,
    active_database: Database | None = None,
) -> BackupMetadata:
    """Restaura un respaldo verificado hacia `target`. No borra el respaldo."""
    if not backup_path.is_file():
        raise BackupError(f"No existe el respaldo: {backup_path}")
    # El respaldo se verifica ANTES de tocar cualquier otra cosa.
    _check_integrity(backup_path, "El respaldo")

    if (
        active_database is not None
        and not active_database.closed
        and active_database.db_file.resolve() == target.resolve()
    ):
        raise RestoreTargetOpenError(
            f"El destino {target} corresponde a una Database abierta; "
            "ciérrala antes de restaurar."
        )
    target.parent.mkdir(parents=True, exist_ok=True)
    # Reserva exclusiva de la ruta durante TODA la operación (temporal,
    # apartado, reemplazo, integrity_check final y limpieza/rollback): se
    # adquiere solo si no hay conexiones abiertas ni aperturas en progreso
    # en este proceso, y mientras dura, ninguna Database nueva puede abrir
    # el target. Sin ventana TOCTOU: la coordinación vive en storage/db.py
    # bajo el mismo lock que la apertura de conexiones.
    try:
        with restore_reservation(target):
            return _restore_reserved(backup_path, target, overwrite)
    except DatabasePathInUseError as error:
        raise RestoreTargetOpenError(
            f"{error} (No se detectan procesos externos: detén ASUNA por "
            "completo antes de reemplazar su base.)"
        ) from error


def _restore_reserved(
    backup_path: Path, target: Path, overwrite: bool
) -> BackupMetadata:
    """Cuerpo de la restauración; corre con la ruta ya reservada."""
    occupied = [p for p in (target, *_sidecars(target)) if p.exists()]
    if occupied and not overwrite:
        raise BackupDestinationExistsError(
            f"El destino de restauración ya existe: {target}. Restaura a una "
            "ruta nueva o autoriza overwrite=True explícitamente."
        )
    temp_path = _temp_path_next_to(target)
    aside_token = uuid.uuid4().hex
    moved_aside: list[tuple[Path, Path]] = []
    replaced = False
    try:
        try:
            backup_conn = sqlite3.connect(backup_path)
            try:
                temp_conn = sqlite3.connect(temp_path)
                try:
                    backup_conn.backup(temp_conn)
                finally:
                    temp_conn.close()
            finally:
                backup_conn.close()
        except sqlite3.DatabaseError as error:
            raise BackupIntegrityError(
                f"El respaldo no es legible: {type(error).__name__}."
            ) from error
        _check_integrity(temp_path, "La copia temporal de restauración")
        _restrict_permissions(temp_path)
        # 1. Apartar (no borrar) la base anterior y sus sidecars -wal/-shm/
        #    -journal: un WAL viejo jamás debe aplicarse sobre la base
        #    restaurada.
        for original in occupied:
            aside = original.with_name(f"{original.name}.old-{aside_token}")
            os.replace(original, aside)
            moved_aside.append((original, aside))
        # 2. Colocar NEW.
        os.replace(temp_path, target)
        replaced = True
        # 3. Verificar NEW. La versión anterior sigue apartada, íntegra.
        _check_integrity(target, "La base restaurada")
    except BaseException:
        temp_path.unlink(missing_ok=True)
        if replaced:
            # Retirar el NEW fallido y los sidecars que su verificación
            # pudiera haber creado: no debe quedar target final parcial.
            target.unlink(missing_ok=True)
            for sidecar in _sidecars(target):
                sidecar.unlink(missing_ok=True)
        # Devolver OLD y todos sus sidecars, byte a byte.
        for original, aside in reversed(moved_aside):
            if not original.exists() and aside.exists():
                os.replace(aside, original)
        raise
    # 4. Solo con "ok" confirmado se descarta la versión anterior.
    for _, aside in moved_aside:
        aside.unlink(missing_ok=True)

    metadata = BackupMetadata(
        path=target,
        size_bytes=target.stat().st_size,
        sha256=_sha256_of(target),
        created_at=utc_now(),
    )
    logger.info(
        "Restauración completada: %s (%d bytes, sha256=%s)",
        metadata.path,
        metadata.size_bytes,
        metadata.sha256,
    )
    return metadata
