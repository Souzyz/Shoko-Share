"""Redacción de información sensible antes de que cualquier log se escriba.

`Redactor` transforma texto: correos, encabezados Authorization/Bearer,
claves de API, tokens, claves y tokens Fernet, números largos de tarjeta o
cuenta, códigos de verificación y cualquier secreto registrado explícitamente
(clave maestra, clave del proveedor LLM). `RedactionFilter` lo conecta a
`logging`: se instala en los *handlers*, de modo que corre para todo registro
que un handler vaya a escribir, incluidos los que llegan por propagación
desde loggers hijos, y cubre mensaje, argumentos ya interpolados, excepciones
y stack info.

El filtro reescribe campos del `LogRecord` (que es un objeto por evento,
creado por logging para este fin); los objetos originales pasados como
argumentos jamás se modifican.

Política sobre contenido privado: **ningún módulo debe registrar cuerpos de
mensajes, prompts, payloads privados ni contenido de memoria en texto
libre** — los logs registran que algo ocurrió y su resultado, no su
contenido (§F de la arquitectura). La redacción de campos etiquetados como
cuerpo (`body`, `message_body`, `email_body`, `cuerpo del mensaje`) es una
red de seguridad que sustituye el cuerpo COMPLETO aunque no contenga ningún
patrón sensible; no es permiso para loguearlos.
"""

from __future__ import annotations

import logging
import re
import traceback

REDACTED = "[REDACTADO]"

_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_AUTH_HEADER = re.compile(
    r"(?i)\bauthorization\b[\"']?\s*[:=]\s*[\"']?[^\s\"']+(?:\s+[^\s\"']+)?"
)
_BEARER = re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{4,}")
_KV_SECRET = re.compile(
    r"(?i)\b(api[_-]?key|apikey|token|secret|password|contraseña|passwd|clave)"
    r"[\"']?\s*[:=]\s*[\"']?[^\s\"']+"
)
# In study prose, these nouns make «clave» an adjective (key points/ideas),
# not a credential label. Only the colon form qualifies; «clave = ...» and
# standalone/multiline credential labels retain their existing protection.
_DESCRIPTIVE_CLAVE_PREFIX = re.compile(r"(?i)\b(?:puntos|conceptos|ideas|palabras)[ \t]+$")
_OPENAI_STYLE_KEY = re.compile(r"\bsk-[A-Za-z0-9_-]{8,}")
_GOOGLE_STYLE_KEY = re.compile(r"\bAIza[0-9A-Za-z_-]{10,}")
_FERNET_KEY = re.compile(r"[A-Za-z0-9_-]{43}=")
_FERNET_TOKEN = re.compile(r"\bgAAAAA[A-Za-z0-9_=-]{10,}")
_LONG_CARD_NUMBER = re.compile(r"\b(?:\d[ -]?){13,19}\b")
_VERIFICATION_CODE = re.compile(
    r"(?i)\b(c[oó]digo|code)(\s+de\s+verificaci[oó]n)?\s*[:#]?\s*\d{4,8}\b"
)
# Campos etiquetados como cuerpo: se redacta TODO el resto del mensaje,
# incluidos los saltos de línea (DOTALL), contenga o no patrones sensibles.
# `cuerpo` a secas se incluye a propósito (superconjunto seguro de `cuerpo
# del mensaje`).
_LABELED_BODY = re.compile(
    r"(?i)\b(body|message_body|email_body|cuerpo(?:\s+del\s+mensaje)?)"
    r"\b[\"']?\s*[:=]\s*.+",
    re.DOTALL,
)

# El orden importa: el cuerpo etiquetado primero (borra la línea completa),
# luego los patrones con nombre de campo (conservan la etiqueta), después
# los de forma pura.
_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (_LABELED_BODY, rf"\1={REDACTED}"),
    (_AUTH_HEADER, f"authorization={REDACTED}"),
    (_KV_SECRET, rf"\1={REDACTED}"),
    (_BEARER, f"Bearer {REDACTED}"),
    (_OPENAI_STYLE_KEY, REDACTED),
    (_GOOGLE_STYLE_KEY, REDACTED),
    (_FERNET_TOKEN, REDACTED),
    (_FERNET_KEY, REDACTED),
    (_EMAIL, REDACTED),
    (_LONG_CARD_NUMBER, REDACTED),
    (_VERIFICATION_CODE, rf"\1 {REDACTED}"),
)

_MIN_SECRET_LENGTH = 4

# Patrones que denotan credenciales o material secreto (subconjunto de los
# patrones de redacción: excluye correos y cuerpos, que pueden ser contenido
# legítimo en otros contextos).
_SECRET_MATERIAL_PATTERNS: tuple[re.Pattern[str], ...] = (
    _AUTH_HEADER,
    _BEARER,
    _KV_SECRET,
    _OPENAI_STYLE_KEY,
    _GOOGLE_STYLE_KEY,
    _FERNET_TOKEN,
    _FERNET_KEY,
)


def contains_secret_material(
    text: str, known_secrets: tuple[str, ...] | list[str] = ()
) -> bool:
    """Detecta credenciales o secretos (conocidos o por forma) en un texto.

    Para guardas de almacenamiento (p. ej. memoria): decide si un contenido
    debe rechazarse, sin transformarlo.
    """
    for secret in known_secrets:
        if secret and len(secret) >= _MIN_SECRET_LENGTH and secret in text:
            return True
    for pattern in _SECRET_MATERIAL_PATTERNS:
        if pattern is not _KV_SECRET:
            if pattern.search(text):
                return True
            continue
        # Inspect all matches: a harmless heading must not mask a credential
        # elsewhere in the same paragraph. Known secrets above and provider/
        # Fernet shapes below still win, including inside a descriptive heading.
        cursor = 0
        while (match := pattern.search(text, cursor)) is not None:
            descriptive = (
                match.group(1).casefold() == "clave"
                and text.startswith(":", match.end(1))
                and _DESCRIPTIVE_CLAVE_PREFIX.search(text[max(0, match.start() - 32):match.start()])
            )
            if not descriptive:
                return True
            # The heading's value can itself start with another labelled
            # credential. Resume after the noun, not after the consumed value.
            cursor = match.end(1)
    return False


class Redactor:
    """Redacta patrones sensibles y secretos registrados explícitamente."""

    def __init__(self) -> None:
        self._known_secrets: list[str] = []

    def __repr__(self) -> str:
        # Jamás expone los secretos registrados: solo cuántos hay.
        return f"<Redactor con {len(self._known_secrets)} secretos>"

    def add_secret(self, value: str | None) -> None:
        """Registra un secreto conocido para redactarlo donde aparezca."""
        if value is None:
            return
        value = value.strip()
        if len(value) < _MIN_SECRET_LENGTH or value in self._known_secrets:
            return
        self._known_secrets.append(value)
        # Los más largos primero, para no dejar residuos de secretos anidados.
        self._known_secrets.sort(key=len, reverse=True)

    def redact(self, text: str) -> str:
        for secret in self._known_secrets:
            text = text.replace(secret, REDACTED)
        for pattern, replacement in _PATTERNS:
            text = pattern.sub(replacement, text)
        return text


class RedactionFilter(logging.Filter):
    """Filtro de logging que redacta el registro completo antes de escribirse.

    Debe instalarse en cada handler (no solo en loggers), porque los filtros
    de logger no se aplican a los registros que llegan por propagación.
    """

    def __init__(self, redactor: Redactor) -> None:
        super().__init__()
        self._redactor = redactor

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:  # argumentos malformados: redactar lo crudo
            message = f"{record.msg!r} % {record.args!r}"
        record.msg = self._redactor.redact(message)
        # Los args ya quedaron interpolados en el mensaje; se sueltan las
        # referencias sin tocar los objetos originales.
        record.args = None

        if record.exc_text:
            record.exc_text = self._redactor.redact(record.exc_text)
        elif record.exc_info and record.exc_info is not True:
            exc_text = "".join(traceback.format_exception(*record.exc_info))
            record.exc_text = self._redactor.redact(exc_text)
            record.exc_info = None

        if record.stack_info:
            record.stack_info = self._redactor.redact(record.stack_info)
        return True
