"""Cifrado por campos con Fernet (cryptography).

API explícita bytes → bytes. Este módulo es el único lugar del proceso que
cifra y descifra; los repositorios solo transportan ciphertext y el LLM no
ve jamás ni claves ni material descifrado.

Los errores de dominio nunca incluyen la clave ni el contenido: un fallo de
descifrado dice que falló y por qué categoría (clave incorrecta o datos
alterados), nada más.
"""

from __future__ import annotations

import base64
import binascii

from cryptography.fernet import Fernet, InvalidToken


class CryptoError(RuntimeError):
    """Error de cifrado o descifrado por campos."""


class InvalidCryptoKeyError(CryptoError):
    """La clave provista no es una clave Fernet utilizable."""


class DecryptionError(CryptoError):
    """El ciphertext no se pudo descifrar con la clave provista."""


# Una clave Fernet son 32 bytes en Base64 URL-safe: 43 caracteres del alfabeto
# más un único relleno '=' → 44 caracteres exactos.
FERNET_KEY_ENCODED_LEN = 44
FERNET_KEY_RAW_LEN = 32


def decode_fernet_key_strict(key: bytes) -> bytes:
    """Decodifica una clave Fernet (Base64 URL-safe) de forma ESTRICTA.

    A diferencia de `base64.urlsafe_b64decode`, que descarta en silencio los
    caracteres ajenos al alfabeto, aquí se exige:
      * longitud codificada exacta (44 bytes);
      * alfabeto y relleno válidos (`validate=True`, sin caracteres extra);
      * 32 bytes decodificados;
      * forma canónica: re-codificar debe reproducir la entrada byte a byte,
        de modo que prefijos, sufijos, inserciones o bits de relleno no
        canónicos se rechacen.

    El valor de la clave jamás aparece en el error. Lanza `InvalidCryptoKeyError`.
    """
    if not isinstance(key, bytes):
        raise InvalidCryptoKeyError(
            "La clave debe llegar como bytes. El valor no se muestra por "
            "seguridad."
        )
    if len(key) != FERNET_KEY_ENCODED_LEN:
        raise InvalidCryptoKeyError(
            "La clave no tiene la longitud de una clave Fernet (44 caracteres "
            "Base64 URL-safe). El valor no se muestra por seguridad."
        )
    try:
        decoded = base64.b64decode(key, altchars=b"-_", validate=True)
    except (binascii.Error, ValueError) as error:
        raise InvalidCryptoKeyError(
            "La clave no es Base64 URL-safe válida (alfabeto o relleno "
            "incorrectos). El valor no se muestra por seguridad."
        ) from error
    if len(decoded) != FERNET_KEY_RAW_LEN:
        raise InvalidCryptoKeyError(
            "La clave no decodifica a 32 bytes. El valor no se muestra por "
            "seguridad."
        )
    if base64.urlsafe_b64encode(decoded) != key:
        raise InvalidCryptoKeyError(
            "La clave no está en forma canónica (bits de relleno o caracteres "
            "no canónicos). El valor no se muestra por seguridad."
        )
    return decoded


class FieldCrypto:
    """Cifrador de campos con una clave Fernet validada al construir."""

    def __init__(self, key: bytes) -> None:
        if not isinstance(key, bytes):
            raise InvalidCryptoKeyError(
                "La clave de cifrado debe llegar como bytes. El valor no se "
                "muestra por seguridad."
            )
        try:
            self._fernet = Fernet(key)
        except (ValueError, TypeError) as error:
            raise InvalidCryptoKeyError(
                "La clave de cifrado no es una clave Fernet válida. El valor "
                "no se muestra por seguridad."
            ) from error

    def encrypt(self, plaintext: bytes) -> bytes:
        if not isinstance(plaintext, bytes):
            raise TypeError("encrypt() requiere bytes, no " + type(plaintext).__name__)
        return self._fernet.encrypt(plaintext)

    def decrypt(self, ciphertext: bytes) -> bytes:
        if not isinstance(ciphertext, bytes):
            raise TypeError("decrypt() requiere bytes, no " + type(ciphertext).__name__)
        try:
            return self._fernet.decrypt(ciphertext)
        except InvalidToken as error:
            raise DecryptionError(
                "No se pudo descifrar el campo: la clave no corresponde o el "
                "ciphertext fue alterado. El contenido no se muestra."
            ) from error
