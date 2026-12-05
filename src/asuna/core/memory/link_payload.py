"""Una sola interpretación del sobre de enlace (M2-B1 y M2-C).

El servicio de enlaces (confirmar, listar, reconfirmar) y la recuperación de
un salto abren la carga sellada con ESTAS comprobaciones y ninguna otra:

1. descifrar (Fernet) y validar el documento `memory_link_v1`;
2. exigir que `link_id` y propietario del documento sean los de la fila;
3. recalcular el par canónico de digests desde los ids AUTENTICADOS
   `a_id`/`b_id` y exigir que sea exactamente el par indexado.

El conjunto de errores es cerrado: cualquier discordancia —una carga que no
es binaria, que no abre, malformada, de otra fila, de otro propietario, que
relaciona un recuerdo consigo mismo o cuyo par no es el indexado— es
`LinkIntegrityError`. Nunca se reconstruye la relación desde las columnas.
Límite conocido, de M2-B1 y sin tocar: el servicio de enlaces carga antes la
fila con el modelo `MemoryLinkRow`, que rechaza una carga guardada como texto
con su propia excepción de validación antes de llegar aquí. La recuperación
lee filas en bruto y esa misma carga es aquí `LinkIntegrityError`.

La regla de vigencia es la misma en todas partes: un enlace es vigente solo
si sus dos extremos siguen activos con las versiones selladas.
`motivo_de_vigencia` la aplica el listado (que además da el motivo) y la
recuperación sobre su instantánea (que omite sin dar motivo). Confirmar y
resellar (M2-B1) comprueban esa misma condición como precondición en el
repositorio, con su propio vocabulario.

Sin E/S y sin estado mutable (Fernet y subclaves HKDF): puede usarse desde
cualquier hilo.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping

from asuna.core.memory.models import (
    LinkIntegrityError,
    MemoryLinkClarificationEnvelope,
    MemoryLinkEnvelope,
)
from asuna.security.crypto import DecryptionError, FieldCrypto
from asuna.security.keyed_digest import DOMAIN_LINK_ENDPOINT, KeyedDigest
from asuna.storage.repos.memory_links import MemoryLinkRow, canonical_pair

LINK_ENDPOINT_CLASS = "enlace"

# Motivos por los que un enlace activo no es vigente (vocabulario cerrado).
EXTREMO_DESAPARECIDO = "extremo_desaparecido"
EXTREMO_CAMBIADO = "extremo_cambiado"


def link_endpoint_digest(digest: KeyedDigest, owner_id: str, memory_id: str) -> bytes:
    """Digest keyed de un id de recuerdo como extremo de enlace."""
    return digest.digest(DOMAIN_LINK_ENDPOINT, owner_id, LINK_ENDPOINT_CLASS, memory_id)


def motivo_de_vigencia(
    envelope: MemoryLinkEnvelope,
    estado_a: tuple[str, int] | None,
    estado_b: tuple[str, int] | None,
) -> str | None:
    """None si el enlace es vigente. `estado_x` es `(status, row_version)` del
    extremo leído, o None si no existe. Un extremo que falta o no está activo
    manda sobre uno cambiado (la misma precedencia que el listado de M2-B1)."""
    motivo: str | None = None
    for estado, version in ((estado_a, envelope.a_version), (estado_b, envelope.b_version)):
        if estado is None or estado[0] != "active":
            return EXTREMO_DESAPARECIDO
        if estado[1] != version:
            motivo = EXTREMO_CAMBIADO
    return motivo


class LinkPayloadVerifier:
    """Abre y sella cargas de enlace con la misma clave que el resto de la
    memoria. El propietario se pasa en cada llamada: la recuperación lo toma
    del contexto del turno, el servicio de enlaces del suyo."""

    def __init__(self, crypto: FieldCrypto, digest: KeyedDigest) -> None:
        self._crypto = crypto
        self._digest = digest

    def endpoint_digest(self, owner_id: str, memory_id: str) -> bytes:
        return link_endpoint_digest(self._digest, owner_id, memory_id)

    def pair_of(self, owner_id: str, a_id: str, b_id: str) -> tuple[bytes, bytes]:
        """Par canónico de los dos extremos. `ValueError` si son el mismo."""
        return canonical_pair(
            self.endpoint_digest(owner_id, a_id), self.endpoint_digest(owner_id, b_id))

    def seal(self, envelope: MemoryLinkEnvelope) -> bytes:
        return self._crypto.encrypt(envelope.model_dump_json().encode("utf-8"))

    def open(
        self,
        owner_id: str,
        *,
        link_id: object,
        endpoint_low: object,
        endpoint_high: object,
        payload_ciphertext: object,
    ) -> MemoryLinkEnvelope:
        if not isinstance(payload_ciphertext, bytes):
            raise LinkIntegrityError("La carga del enlace no abre; no se muestra.")
        try:
            raw = self._crypto.decrypt(payload_ciphertext)
        except DecryptionError as error:
            raise LinkIntegrityError("La carga del enlace no abre; no se muestra.") from error
        try:
            envelope = MemoryLinkEnvelope.model_validate_json(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as error:
            raise LinkIntegrityError("La carga del enlace está malformada.") from error
        if envelope.link_id != link_id or envelope.owner_id != owner_id:
            raise LinkIntegrityError("La carga no corresponde a la fila (ligado roto).")
        try:
            par = self.pair_of(owner_id, envelope.a_id, envelope.b_id)
        except ValueError as error:
            raise LinkIntegrityError(
                "La carga relaciona un recuerdo consigo mismo; no se sigue.") from error
        if par != (endpoint_low, endpoint_high):
            raise LinkIntegrityError(
                "El par de digests indexado no corresponde a los extremos autenticados.")
        return envelope

    def open_row(
        self, owner_id: str, row: MemoryLinkRow | sqlite3.Row | Mapping[str, object]
    ) -> MemoryLinkEnvelope:
        """`open` sobre una fila del modelo o en bruto (`sqlite3.Row`)."""
        if isinstance(row, MemoryLinkRow):
            return self.open(owner_id, link_id=row.id, endpoint_low=row.endpoint_low,
                             endpoint_high=row.endpoint_high,
                             payload_ciphertext=row.payload_ciphertext)
        return self.open(owner_id, link_id=row["id"], endpoint_low=row["endpoint_low"],
                         endpoint_high=row["endpoint_high"],
                         payload_ciphertext=row["payload_ciphertext"])


class ClarificationPayloadVerifier:
    """Sella y abre la carga de una aclaración de enlace (M2-D2) con la misma
    clave que el resto de la memoria.

    Modelo de amenaza, dicho por escrito: confidencialidad en reposo de los
    ids, versiones y la elección, y ligado carga↔fila (id, propietario y
    sesión). No da integridad frente a quien tenga la clave. El conjunto de
    errores es cerrado (`LinkIntegrityError`) y sus textos son fijos: un
    error de validación de pydantic lleva los valores de entrada (ids), así
    que se descarta sin encadenarlo."""

    def __init__(self, crypto: FieldCrypto) -> None:
        self._crypto = crypto

    def seal(self, envelope: MemoryLinkClarificationEnvelope) -> bytes:
        return self._crypto.encrypt(envelope.model_dump_json().encode("utf-8"))

    def open(
        self,
        owner_id: str,
        *,
        clarification_id: object,
        session_id: object,
        payload_ciphertext: object,
    ) -> MemoryLinkClarificationEnvelope:
        if not isinstance(payload_ciphertext, bytes):
            raise LinkIntegrityError("La carga de la aclaración no abre.")
        try:
            raw = self._crypto.decrypt(payload_ciphertext)
        except DecryptionError:
            raise LinkIntegrityError("La carga de la aclaración no abre.") from None
        try:
            envelope = MemoryLinkClarificationEnvelope.model_validate_json(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise LinkIntegrityError("La carga de la aclaración está malformada.") from None
        if (envelope.clarification_id != clarification_id or envelope.owner_id != owner_id
                or envelope.session_id != session_id):
            raise LinkIntegrityError("La carga no corresponde a la aclaración (ligado roto).")
        return envelope
