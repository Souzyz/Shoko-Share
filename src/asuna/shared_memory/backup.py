"""El respaldo de cada noche, en otro disco y con su propia clave.

Son dos cosas en la carpeta:
- `shoko-AAAA-MM-DD-HHMM.respaldo`: la base completa, comprimida y cifrada con la
  clave de recuperación. Adentro va también la clave maestra: sin ella, los campos
  cifrados de la base no se abren en otra Raspberry.
- `archivos/`: los archivos tal como están guardados, ya cifrados. Solo se copian
  los nuevos, así que cada noche tarda poco.

Se quedan los de 7 días, 4 semanas y 2 meses. Un archivo que se borró en Shoko
sale de aquí cuando ya ningún respaldo lo necesita. Un respaldo se abre y se
revisa antes de darlo por bueno.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import shutil
import sqlite3
import tempfile
import uuid
import zlib
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

from asuna.security.crypto import DecryptionError, FieldCrypto
from asuna.shared_memory.models import SharedMemoryError
from asuna.storage.backup import backup_database

logger = logging.getLogger(__name__)

SUFFIX = ".respaldo"
_NAME = "shoko-%Y-%m-%d-%H%M" + SUFFIX
_MAGIC = b"SHOKO-RESPALDO-1\n"
_CHUNK = 1 << 20
_MARK = ".fuera"
DAYS, WEEKS, MONTHS = 7, 4, 2
# Lo que dura el más viejo de esos.
FILE_LIFE = timedelta(days=62)


class BackupProblem(SharedMemoryError):
    """El respaldo no se pudo hacer o no se pudo abrir."""


@dataclass(frozen=True)
class Made:
    path: Path
    size: int
    files: int


class BackupShelf:
    """Los respaldos de una carpeta."""

    def __init__(self, folder: Path, key: bytes) -> None:
        self.folder = folder
        self._crypto = FieldCrypto(key)

    @property
    def files_folder(self) -> Path:
        return self.folder / "archivos"

    def all(self) -> list[tuple[datetime, Path]]:
        """Del más nuevo al más viejo. Lo demás que haya en la carpeta no se toca."""
        found = []
        for path in self.folder.glob("shoko-*" + SUFFIX):
            try:
                found.append((datetime.strptime(path.name, _NAME), path))
            except ValueError:
                continue
        return sorted(found, reverse=True)

    def newest(self) -> Path | None:
        found = self.all()
        return found[0][1] if found else None

    def is_due(self, now: datetime, hour: int) -> bool:
        """Uno al día, desde la hora escogida. Si la Raspberry estuvo apagada, en
        cuanto se pueda."""
        found = self.all()
        if not found:
            return True
        last = found[0][0]
        today = now.replace(hour=hour, minute=0, second=0, microsecond=0, tzinfo=None)
        plain = now.replace(tzinfo=None)
        return last < today <= plain or (plain - last).days >= 1

    # --- Hacer ----------------------------------------------------------------

    def make(self, database: Path, vault: Path, master_key: bytes, now: datetime) -> Made:
        """Bloquea mientras trabaja: se llama desde otro hilo."""
        self.folder.mkdir(parents=True, exist_ok=True)
        copied = self._copy_files(vault)
        destination = self.folder / now.strftime(_NAME)
        partial = self.folder / f".{uuid.uuid4().hex}.tmp"
        with tempfile.TemporaryDirectory(prefix="shoko-", dir=database.parent) as scratch:
            plain = Path(scratch) / "copia.db"
            backup_database(database, plain)
            digest = _sha256(plain)
            try:
                self._write(partial, plain, digest, master_key)
                # Se abre como si se fuera a restaurar: uno que no abre no cuenta.
                self._unpack(partial, Path(scratch) / "prueba.db")
                os.replace(partial, destination)
            except BaseException:
                partial.unlink(missing_ok=True)
                raise
        self._prune()
        self._forget_files(vault, now)
        logger.info("Respaldo hecho: %d bytes, %d archivos nuevos.",
                    destination.stat().st_size, copied)
        return Made(destination, destination.stat().st_size, copied)

    def _copy_files(self, vault: Path) -> int:
        """Los nuevos. Lo que se borró en Shoko sale después, en `_forget_files`."""
        copied = 0
        for path in vault.glob("??/*"):
            target = self.files_folder / path.parent.name / path.name
            if target.exists() and target.stat().st_size == path.stat().st_size:
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            partial = target.with_name(f".{path.name}.tmp")
            try:
                shutil.copyfile(path, partial)
            except FileNotFoundError:
                partial.unlink(missing_ok=True)  # Se borró mientras se copiaba.
                continue
            os.replace(partial, target)
            copied += 1
        return copied

    def _forget_files(self, vault: Path, now: datetime) -> None:
        """Junto a un archivo que ya no está en Shoko se deja una marca con la
        fecha; cuando pasa su tiempo, se van los dos."""
        for path in self.files_folder.glob("??/*"):
            if path.suffix == _MARK or path.name.startswith("."):
                continue
            mark = path.with_name(path.name + _MARK)
            if (vault / path.parent.name / path.name).exists():
                mark.unlink(missing_ok=True)
            elif not mark.exists():
                mark.write_text(now.date().isoformat(), encoding="ascii")
            elif now.date() - date.fromisoformat(mark.read_text(encoding="ascii")) > FILE_LIFE:
                path.unlink(missing_ok=True)
                mark.unlink(missing_ok=True)

    def _write(self, path: Path, plain: Path, digest: str, master_key: bytes) -> None:
        header = json.dumps({"sha256": digest, "size": plain.stat().st_size,
                             "key": base64.b64encode(master_key).decode("ascii")}).encode("utf-8")
        with path.open("xb") as out:
            if os.name == "posix":
                os.chmod(path, 0o600)
            out.write(_MAGIC)
            packer = zlib.compressobj(6)
            self._put(out, header)
            with plain.open("rb") as source:
                while piece := source.read(_CHUNK):
                    if packed := packer.compress(piece):
                        self._put(out, packed)
            self._put(out, packer.flush())
            out.flush()
            os.fsync(out.fileno())

    def _put(self, out, data: bytes) -> None:  # noqa: ANN001
        token = self._crypto.encrypt(data)
        out.write(len(token).to_bytes(4, "big") + token)

    def _prune(self) -> None:
        kept: set[Path] = set()
        for limit, name in ((DAYS, "%Y-%m-%d"), (WEEKS, "%G-%V"), (MONTHS, "%Y-%m")):
            seen: set[str] = set()
            for made, path in self.all():
                period = made.strftime(name)
                if period not in seen and len(seen) < limit:
                    seen.add(period)
                    kept.add(path)
        for _, path in self.all():
            if path not in kept:
                path.unlink(missing_ok=True)

    # --- Abrir ----------------------------------------------------------------

    def _pieces(self, path: Path) -> Iterator[bytes]:
        with path.open("rb") as handle:
            if handle.read(len(_MAGIC)) != _MAGIC:
                raise BackupProblem("Eso no es un respaldo de Shoko.")
            while length := handle.read(4):
                try:
                    yield self._crypto.decrypt(handle.read(int.from_bytes(length, "big")))
                except DecryptionError:
                    raise BackupProblem(
                        "No se pudo abrir: la clave de recuperación no es la de este "
                        "respaldo, o el archivo está dañado.") from None

    def _unpack(self, path: Path, destination: Path) -> bytes:
        """Deja la base en `destination` y devuelve la clave maestra."""
        pieces = self._pieces(path)
        try:
            header = json.loads(next(pieces))
        except StopIteration:
            raise BackupProblem("El respaldo está vacío.") from None
        unpacker = zlib.decompressobj()
        with destination.open("xb") as out:
            for piece in pieces:
                out.write(unpacker.decompress(piece))
            out.write(unpacker.flush())
        if not unpacker.eof or _sha256(destination) != header["sha256"]:
            raise BackupProblem("El respaldo no está completo.")
        return base64.b64decode(header["key"])

    def open(self, path: Path, folder: Path) -> tuple[Path, bytes]:
        """Abre un respaldo en `folder`: la base y la clave maestra."""
        database = folder / "restaurada.db"
        key = self._unpack(path, database)
        connection = sqlite3.connect(database)
        try:
            if connection.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise BackupProblem("La base del respaldo está dañada.")
        finally:
            connection.close()
        return database, key

    def restore_files(self, vault: Path) -> int:
        """Regresa los archivos que falten."""
        copied = 0
        for path in self.files_folder.glob("??/*"):
            if path.suffix == _MARK or path.name.startswith("."):
                continue
            target = vault / path.parent.name / path.name
            if target.exists():
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            partial = target.with_name(f".{path.name}.tmp")
            shutil.copyfile(path, partial)
            os.replace(partial, target)
            copied += 1
        return copied


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while piece := handle.read(_CHUNK):
            digest.update(piece)
    return digest.hexdigest()
