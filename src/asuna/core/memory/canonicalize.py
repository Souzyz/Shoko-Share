"""Canonicalización y extracción de términos (memoria funcional).

Determinista, preserva significado (NFC + casefold, conserva acentos: no
aplana con NFKD). Sin caracteres de control, espacios colapsados,
puntuación de borde recortada, con tope estricto de tamaño. La clase NO
entra en la forma canónica del texto (va aparte en la entrada del HMAC),
pero sí distingue deduplicación y exclusión al derivar el digest.
"""

from __future__ import annotations

import unicodedata

from asuna.core.memory.models import (
    MAX_CONTENT_CHARS,
    InvalidMemoryContentError,
)

_EDGE = " .,;:!?¡¿()[]{}\"'«»-_"
MAX_TERMS = 32
MIN_TERM_LEN = 3


def normalize_content(text: str) -> str:
    """Contenido validado y recortado (para cifrar y mostrar). Lanza si
    queda vacío o excede el tope."""
    stripped = text.strip()
    if not stripped:
        raise InvalidMemoryContentError("El contenido está vacío.")
    if len(stripped) > MAX_CONTENT_CHARS:
        raise InvalidMemoryContentError(
            f"El contenido excede el máximo de {MAX_CONTENT_CHARS} caracteres."
        )
    return stripped


def canonicalize(text: str) -> str:
    """Forma canónica determinista para dedup/exclusión/búsqueda."""
    nfc = unicodedata.normalize("NFC", text)
    # Colapsa cualquier espacio (incluidos \t\n\r) a uno solo ANTES de
    # descartar los controles restantes (p. ej. \x00), para no pegar palabras.
    collapsed = " ".join(nfc.split())
    no_control = "".join(
        ch for ch in collapsed if not unicodedata.category(ch).startswith("C")
    )
    folded = no_control.casefold()
    return " ".join(folded.split()).strip(_EDGE)


def extract_terms(text: str) -> tuple[str, ...]:
    """Términos controlados y deduplicados para el índice de búsqueda
    (agnóstico de clase). Acotado a `MAX_TERMS`."""
    canon = canonicalize(text)
    terms: list[str] = []
    for token in canon.split():
        term = token.strip(_EDGE)
        if len(term) >= MIN_TERM_LEN and term not in terms:
            terms.append(term)
            if len(terms) >= MAX_TERMS:
                break
    return tuple(terms)
