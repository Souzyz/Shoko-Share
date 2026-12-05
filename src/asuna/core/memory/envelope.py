"""Sellado/apertura del sobre cifrado de un recuerdo.

Fernet NO ofrece AAD. Sustituto honesto: el encabezado (memory_id, owner_id,
field, clase, sensibilidad, procedencia) va DENTRO del texto plano
autenticado por Fernet; al abrir se verifica que coincida con la fila. Un
ciphertext copiado a otra fila/campo falla la verificación de pertenencia
aunque Fernet lo descifre. No se diseña cripto: es FieldCrypto + verificación
de encabezado en la aplicación.
"""

from __future__ import annotations

from asuna.core.memory.models import (
    MemoryClass,
    MemoryEnvelope,
    MemoryError,
    Sensitivity,
)
from asuna.security.crypto import DecryptionError, FieldCrypto


class MemoryEnvelopeError(MemoryError):
    """El sobre no abre o no pertenece a la fila esperada."""


class MemoryEnvelopeCrypto:
    def __init__(self, crypto: FieldCrypto) -> None:
        self._crypto = crypto

    def seal(self, envelope: MemoryEnvelope) -> bytes:
        raw = envelope.model_dump_json().encode("utf-8")
        return self._crypto.encrypt(raw)

    def open(
        self,
        ciphertext: bytes,
        *,
        expected_memory_id: str,
        expected_owner: str,
        expected_class: MemoryClass,
        expected_sensitivity: Sensitivity,
    ) -> MemoryEnvelope:
        try:
            raw = self._crypto.decrypt(ciphertext)
        except DecryptionError as error:
            raise MemoryEnvelopeError(
                "No se pudo descifrar el recuerdo (clave incorrecta o "
                "ciphertext alterado); el contenido no se muestra."
            ) from error
        try:
            envelope = MemoryEnvelope.model_validate_json(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as error:
            raise MemoryEnvelopeError(
                "El sobre del recuerdo está malformado."
            ) from error
        # Ligado tipo-AAD: el sobre debe pertenecer a ESTA fila y owner Y a la
        # clase/sensibilidad de las columnas en claro. Fernet autentica el
        # sobre, así que alterar la columna `sensitivity` (p. ej. de
        # highly_sensitive a everyday para colar un recuerdo por la puerta
        # ambiental) rompe la coincidencia y el contenido NO se descifra.
        if (
            envelope.memory_id != expected_memory_id
            or envelope.owner_id != expected_owner
            or envelope.memory_class != expected_class
            or envelope.sensitivity != expected_sensitivity
        ):
            raise MemoryEnvelopeError(
                "El sobre no corresponde a la fila esperada (ligado roto)."
            )
        return envelope
