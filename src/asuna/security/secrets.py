"""Carga de la clave maestra de cifrado (decisión 12 de la arquitectura).

Precedencia estricta:
1. Variable de entorno `ASUNA_MASTER_KEY` (vía Settings).
2. Archivo privado indicado por `ASUNA_MASTER_KEY_FILE` (Raspberry, permisos 600).

Si la variable existe pero su valor es inválido, el arranque falla con un
error claro: NO hay fallback silencioso al archivo. Un valor en blanco se
trata como ausente (caso típico: `.env` copiado de `.env.example` sin
completar). Si no se encuentra clave por ninguna vía, el runtime normal se
detiene con un error tipado y comprensible.

Este módulo jamás genera, escribe ni reemplaza una clave por sí mismo. La
única generación posible es `generate_master_key()`, que solo DEVUELVE el
valor para que el usuario lo instale y respalde con sus propias manos.

Los mensajes de error nunca incluyen el valor de la clave.
"""

from __future__ import annotations

import logging
import os
import stat
from pathlib import Path

from cryptography.fernet import Fernet

from asuna.config.settings import AsunaSettings
from asuna.security.crypto import (
    InvalidCryptoKeyError,
    decode_fernet_key_strict,
)

logger = logging.getLogger(__name__)

_KEY_HELP = (
    "Proporciona la clave en la variable de entorno ASUNA_MASTER_KEY o en un "
    "archivo privado cuya ruta indique ASUNA_MASTER_KEY_FILE. Puedes generar "
    "una con `asuna key generate`; ASUNA nunca genera ni escribe una clave "
    "por sí misma."
)


class SecretsError(RuntimeError):
    """Error de carga de secretos."""


class MissingMasterKeyError(SecretsError):
    """No se encontró la clave maestra por ninguna vía."""


class InvalidMasterKeyError(SecretsError):
    """Se encontró una clave maestra pero su valor no es válido."""


def generate_master_key() -> str:
    """Genera y DEVUELVE una clave Fernet nueva. No la escribe en ningún lado."""
    return Fernet.generate_key().decode("ascii")


class MasterKey:
    """Clave maestra RESUELTA y validada, FIJADA para un arranque concreto.

    Envoltura runtime segura e INMUTABLE: una vez construida, su material no se
    puede reasignar ni eliminar (`__setattr__`/`__delattr__` levantan
    `AttributeError`) y no admite atributos nuevos (`__slots__`). El material se
    guarda como `bytes` inmutable —un `bytearray`/`memoryview` se copia
    defensivamente a `bytes`, sin conservar la referencia mutable—. JAMÁS expone
    el valor por `repr`, `str`, igualdad ni hash: no define comparación por
    valor (usa identidad) y su repr va redactada. Solo lo entrega, explícito, a
    los constructores de cifrado (`FieldCrypto`, `KeyedDigest`) o al Redactor.

    Se resuelve UNA sola vez por intento de boot y todos los consumidores de ese
    boot reciben exactamente este valor; ninguno vuelve a leer
    `ASUNA_MASTER_KEY_FILE` durante el arranque."""

    __slots__ = ("_material",)

    def __init__(self, material: bytes) -> None:
        if isinstance(material, (bytearray, memoryview)):
            # Copia defensiva a bytes inmutable: no se conserva una referencia
            # mutable que alguien pudiera alterar tras construir la clave.
            material = bytes(material)
        elif not isinstance(material, bytes):
            # El mensaje NO incluye el valor recibido (podría ser un secreto).
            raise TypeError(
                "El material de MasterKey debe ser bytes inmutable."
            )
        object.__setattr__(self, "_material", material)

    def material(self) -> bytes:
        """Devuelve la clave validada en bytes ASCII (para cifrado y redacción)."""
        return self._material

    def __setattr__(self, name: str, value: object) -> None:
        raise AttributeError("MasterKey es inmutable: no se puede reasignar.")

    def __delattr__(self, name: str) -> None:
        raise AttributeError("MasterKey es inmutable: no se puede eliminar.")

    def __repr__(self) -> str:
        return "<MasterKey [oculta]>"

    __str__ = __repr__


def resolve_master_key(settings: AsunaSettings) -> MasterKey:
    """Resuelve y valida la clave maestra UNA vez y la fija en un `MasterKey`.

    Lee la clave (variable o archivo) exactamente una vez por llamada; el
    resultado se comparte con todo el arranque para que memoria, recordatorios,
    scheduler y Redactor usen el MISMO valor sin releer el archivo. Propaga
    `MissingMasterKeyError`/`InvalidMasterKeyError` sin exponer el valor."""
    return MasterKey(load_master_key(settings))


def _validate_master_key(raw: str, source: str) -> bytes:
    candidate = raw.strip()
    try:
        encoded = candidate.encode("ascii")
    except UnicodeEncodeError as error:
        raise InvalidMasterKeyError(
            f"La clave maestra encontrada en {source} no es válida: contiene "
            "caracteres no ASCII. El valor no se muestra por seguridad."
        ) from error
    # Validación ESTRICTA de Base64 URL-safe: longitud exacta, alfabeto y
    # relleno válidos, 32 bytes y forma canónica (ver decode_fernet_key_strict).
    try:
        decode_fernet_key_strict(encoded)
    except InvalidCryptoKeyError as error:
        raise InvalidMasterKeyError(
            f"La clave maestra encontrada en {source} no es válida: se "
            "esperaba una clave Fernet (32 bytes en Base64 URL-safe estricto). "
            "El valor no se muestra por seguridad."
        ) from error
    return encoded


def _permissions_too_open(mode: int) -> bool:
    """Un archivo de clave es aceptable solo sin permisos para grupo/otros."""
    return bool(mode & 0o077)


def _running_on_posix() -> bool:
    """Detección de plataforma como dependencia sustituible: las pruebas
    parchean esta función, nunca `os.name` global."""
    return os.name == "posix"


def _warn_if_permissions_too_open(path: Path) -> None:
    # Rama de plataforma exigida por la propia decisión 12: los bits de
    # permisos POSIX no significan nada en Windows, donde la clave llega por
    # variable de entorno. No se corrigen permisos automáticamente.
    if not _running_on_posix():
        return
    mode = stat.S_IMODE(path.stat().st_mode)
    if _permissions_too_open(mode):
        logger.warning(
            "El archivo de la clave maestra %s tiene permisos %s, más laxos "
            "que 600. Corrígelo con: chmod 600 %s",
            path,
            oct(mode),
            path,
        )


def load_master_key(settings: AsunaSettings) -> bytes:
    """Resuelve la clave maestra según la precedencia estricta y la valida."""
    if settings.master_key is not None:
        value = settings.master_key.get_secret_value()
        if value.strip():
            return _validate_master_key(
                value, "la variable de entorno ASUNA_MASTER_KEY"
            )
    if settings.master_key_file is not None:
        path = settings.master_key_file
        if not path.is_file():
            raise MissingMasterKeyError(
                f"No existe el archivo de clave maestra configurado: {path}. "
                + _KEY_HELP
            )
        _warn_if_permissions_too_open(path)
        return _validate_master_key(
            path.read_text(encoding="utf-8"), f"el archivo {path}"
        )
    raise MissingMasterKeyError(
        "No se encontró la clave maestra de cifrado. " + _KEY_HELP
    )
