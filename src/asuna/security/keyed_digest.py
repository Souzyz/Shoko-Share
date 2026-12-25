"""Digest keyed HMAC-SHA256 por dominio, derivado de la clave maestra.

No es cripto propia: HKDF-SHA256 + HMAC-SHA256 de `cryptography`. La clave
Fernet llega como Base64 URL-safe de 44 caracteres; se valida y se decodifica
a los 32 bytes reales ANTES de derivar. Tres subclaves con `info` distinto,
de modo que el mismo dato produce digests DISTINTOS para deduplicación,
exclusión y búsqueda (nunca se reutiliza el mismo digest entre dominios).

La entrada autenticada incluye `owner_id`, la clase y la versión del dominio,
así que el mismo texto para owner/clase/dominio distintos rinde digests
distintos. Ni la clave maestra ni las subclaves aparecen en `repr`/logs.
"""

from __future__ import annotations

from cryptography.hazmat.primitives import hashes, hmac
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from asuna.security.crypto import (
    InvalidCryptoKeyError,
    decode_fernet_key_strict,
)

DOMAIN_CANONICAL = "canonical"
DOMAIN_EXCLUSION = "exclusion"
DOMAIN_SEARCH = "search"
# Cuarto dominio (M2-B1, P3 autorizado por el usuario): digest keyed de un id de
# recuerdo como extremo de un enlace. Aditivo: los tres anteriores y la
# version de derivacion no cambian.
DOMAIN_LINK_ENDPOINT = "link_endpoint"
# Quinto dominio: ids, huellas y archivos de la memoria compartida. Aditivo.
DOMAIN_SHARED = "shared_memory"
_DOMAINS = (
    DOMAIN_CANONICAL,
    DOMAIN_EXCLUSION,
    DOMAIN_SEARCH,
    DOMAIN_LINK_ENDPOINT,
    DOMAIN_SHARED,
)

# Versión del esquema de derivación; cambiarla invalida los digests previos.
_DOMAIN_VERSION = b"v1"


class KeyedDigestError(RuntimeError):
    """Clave maestra inválida para derivar subclaves. Jamás muestra el valor."""


def _decode_fernet_key(master_key: bytes) -> bytes:
    # Validación ESTRICTA compartida con la carga de la clave maestra: longitud
    # exacta, alfabeto/relleno válidos, 32 bytes y forma canónica. Un valor con
    # caracteres insertados, prefijos o sufijos se rechaza (no se descartan en
    # silencio como en base64.urlsafe_b64decode).
    try:
        return decode_fernet_key_strict(master_key)
    except InvalidCryptoKeyError as error:
        raise KeyedDigestError(
            "La clave maestra no es una clave Fernet válida (Base64 URL-safe "
            "estricto de 32 bytes). El valor no se muestra por seguridad."
        ) from error


def _frame(*parts: bytes) -> bytes:
    """Enmarca sin ambigüedad: longitud (4 bytes big-endian) + bytes."""
    out = bytearray()
    for part in parts:
        out += len(part).to_bytes(4, "big")
        out += part
    return bytes(out)


class KeyedDigest:
    """Deriva subclaves por dominio y calcula HMAC keyed. Sin estado mutable."""

    def __init__(self, master_key: bytes) -> None:
        raw = _decode_fernet_key(master_key)
        self._subkeys = {
            domain: HKDF(
                algorithm=hashes.SHA256(),
                length=32,
                salt=None,
                info=f"asuna/memory/{domain}".encode("ascii"),
            ).derive(raw)
            for domain in _DOMAINS
        }

    def __repr__(self) -> str:  # jamás expone material de clave
        return "KeyedDigest(<subkeys ocultas>)"

    def __str__(self) -> str:
        return self.__repr__()

    def digest(
        self,
        domain: str,
        owner_id: str,
        memory_class: str,
        data: str,
    ) -> bytes:
        """HMAC-SHA256(subclave_dominio, owner || clase || versión || data).

        `memory_class` vacío ("") = digest agnóstico de clase (términos de
        búsqueda que deben encontrarse en cualquier clase)."""
        subkey = self._subkeys.get(domain)
        if subkey is None:
            raise KeyedDigestError(f"Dominio de digest desconocido: {domain!r}")
        message = _frame(
            owner_id.encode("utf-8"),
            memory_class.encode("utf-8"),
            _DOMAIN_VERSION,
            data.encode("utf-8"),
        )
        mac = hmac.HMAC(subkey, hashes.SHA256())
        mac.update(message)
        return mac.finalize()
