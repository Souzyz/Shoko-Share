"""Los archivos de la memoria compartida, cifrados en disco.

Cada archivo va en pedazos: un token de Fernet por pedazo, para no cargar 100 MB
de golpe en una Raspberry. Dentro de cada pedazo va de qué archivo es, su número
y si es el último: mezclar, recortar o repetir pedazos se nota al abrirlo. No se
diseña cripto: es `FieldCrypto` más esa verificación.

El nombre en disco es el digest con clave del contenido, así que ver la carpeta
no dice qué archivos hay.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import uuid
from collections.abc import Iterator
from pathlib import Path

from asuna.security.crypto import DecryptionError, FieldCrypto
from asuna.shared_memory.models import DamagedFileError, NoRoomError, RefusedError

CHUNK = 1 << 20
# Lo que se deja libre siempre: SQLite y el respaldo también necesitan escribir.
SPARE_BYTES = 2 << 30
_LENGTH = 4
_HEADER = 32 + 8 + 1


class Vault:
    def __init__(self, folder: Path, crypto: FieldCrypto, spare: int = SPARE_BYTES) -> None:
        self.folder = folder
        self._crypto = crypto
        self._spare = spare

    def path(self, key: bytes) -> Path:
        name = key.hex()
        return self.folder / name[:2] / name

    def check_room(self, size: int) -> None:
        self.folder.mkdir(parents=True, exist_ok=True)
        # Fernet ocupa un tercio más de lo que guarda.
        if shutil.disk_usage(self.folder).free - size * 4 // 3 < self._spare:
            raise NoRoomError("Queda poco espacio.")

    def writer(self, sha256: str) -> Writer:
        self.folder.mkdir(parents=True, exist_ok=True)
        return Writer(self.folder / f".{uuid.uuid4().hex}.tmp", bytes.fromhex(sha256), self._crypto)

    def read(self, key: bytes, sha256: str) -> Iterator[bytes]:
        """Lo que guarda, pedazo por pedazo. Falla si algo no cuadra."""
        owner = bytes.fromhex(sha256)
        index = 0
        with self.path(key).open("rb") as handle:
            while True:
                length = handle.read(_LENGTH)
                if len(length) != _LENGTH:
                    raise DamagedFileError("Al archivo le falta un pedazo.")
                try:
                    plain = self._crypto.decrypt(handle.read(int.from_bytes(length, "big")))
                except DecryptionError:
                    raise DamagedFileError("El archivo está dañado.") from None
                is_last = plain[40:_HEADER] == b"\x01"
                if plain[:32] != owner or int.from_bytes(plain[32:40], "big") != index:
                    raise DamagedFileError("El archivo no es el que dice ser.")
                yield plain[_HEADER:]
                if is_last:
                    return
                index += 1

    def remove(self, key: bytes) -> None:
        self.path(key).unlink(missing_ok=True)

    def clean(self) -> None:
        """Lo que se quedó a medias si el servicio se apagó mientras llegaba."""
        for path in self.folder.glob(".*.tmp"):
            path.unlink(missing_ok=True)


class Writer:
    """Escribe un archivo que va llegando. Solo aparece en su lugar si está entero."""

    def __init__(self, path: Path, sha256: bytes, crypto: FieldCrypto) -> None:
        self._path = path
        self._expected = sha256
        self._crypto = crypto
        self._hash = hashlib.sha256()
        self._pending = bytearray()
        self._index = 0
        self.size = 0
        self._handle = path.open("xb")
        if os.name == "posix":
            os.chmod(path, 0o600)

    def write(self, data: bytes) -> None:
        self._hash.update(data)
        self.size += len(data)
        self._pending += data
        # El último pedazo lleva su marca, así que siempre se deja uno sin escribir.
        while len(self._pending) > CHUNK:
            self._seal(bytes(self._pending[:CHUNK]), is_last=False)
            del self._pending[:CHUNK]

    def _seal(self, data: bytes, is_last: bool) -> None:
        header = self._expected + self._index.to_bytes(8, "big") + (b"\x01" if is_last else b"\x00")
        token = self._crypto.encrypt(header + data)
        self._handle.write(len(token).to_bytes(_LENGTH, "big") + token)
        self._index += 1

    def finish(self, destination: Path) -> None:
        if self._hash.digest() != self._expected:
            raise RefusedError("El archivo llegó distinto de como salió.")
        self._seal(bytes(self._pending), is_last=True)
        self._handle.flush()
        os.fsync(self._handle.fileno())
        self._handle.close()
        destination.parent.mkdir(parents=True, exist_ok=True)
        os.replace(self._path, destination)

    def discard(self) -> None:
        self._handle.close()
        self._path.unlink(missing_ok=True)
