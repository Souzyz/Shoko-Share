"""Estimación DECLARADA de tokens del prompt (RV-3). Sin tokenizer.

No existe conteo exacto local: no se descarga un tokenizer ni una
dependencia pesada. El conteo VERIFICABLE es el que reporta el runtime
después de cada llamada (`prompt_eval_count`), y se compara con esta
estimación en `TransportMetrics` (`estimate_ratio`) para calibrarla con el
modelo real. Mientras tanto, la estimación es deliberadamente conservadora
y sus supuestos son públicos:

- texto natural (español/inglés): `CHARS_PER_TOKEN_TEXT` caracteres por
  token (los tokenizadores de la familia Qwen rinden ≈3.3–4 en español);
- secuencias densas (hex, base64, URL, JSON con llaves/comillas, cadenas
  sin vocales o con dígitos): `CHARS_PER_TOKEN_DENSE`;
- cada carácter fuera del plano básico o símbolo/marca combinante (emojis,
  banderas, modificadores): `TOKENS_PER_ASTRAL_CHAR` tokens;
- cada mensaje añade `TOKENS_PER_MESSAGE` por la plantilla de chat (rol y
  marcadores), las herramientas añaden su esquema serializado más
  `TOKENS_TOOLS_SCAFFOLD`, y el prompt un marco base `TOKENS_BASE`;
- sobre la suma se aplica `MARGIN`.

Nada de esto garantiza ausencia de truncado: el runtime no lo señala. Lo
que sí se garantiza es que una petición cuya estimación excede la ventana
de entrada (`num_ctx − num_predict`) se rechaza ANTES de enviarse, en vez
de dejar que el runtime recorte en silencio (y con él, potencialmente, el
bloque de sistema). Los caracteres se cuentan como puntos de código, no
como bytes UTF-8.
"""

from __future__ import annotations

import json
import math
import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

CHARS_PER_TOKEN_TEXT = 3.0
CHARS_PER_TOKEN_DENSE = 1.5
TOKENS_PER_ASTRAL_CHAR = 2
TOKENS_PER_MESSAGE = 5
TOKENS_TOOLS_SCAFFOLD = 40
TOKENS_BASE = 10
MARGIN = 0.10
# Manos: cota prudente por imagen enviada al proveedor local con visión.
TOKENS_PER_IMAGE = 1600
# Supuestos para validar un PRESUPUESTO en caracteres (no una petición):
# mensajes máximos que el ensamblador puede emitir y coste de una herramienta.
TOKENS_PER_TOOL_ASSUMED = 400
_DENSE_MIN_LEN = 12
_VOWELS = re.compile(r"[aeiouáéíóúü]")
_DENSE_MARKERS = frozenset("{}[]\":/=+@#%")


def _es_astral(ch: str) -> bool:
    if ord(ch) > 0xFFFF:
        return True
    return unicodedata.category(ch) in ("So", "Sk", "Mn", "Cf")


def _es_denso(core: str) -> bool:
    if len(core) < _DENSE_MIN_LEN:
        return False
    if any(c in _DENSE_MARKERS for c in core):
        return True
    if sum(c.isdigit() for c in core) >= 2:
        return True
    return _VOWELS.search(core.lower()) is None


def estimate_text_tokens(text: str) -> int:
    """Tokens estimados de un texto (conservador; ver módulo)."""
    if not text:
        return 0
    tokens = 0
    for run in text.split():
        if run.isascii():
            # Camino rápido: ningún carácter ASCII es astral, símbolo ni
            # marca combinante. Mismo resultado, sin clasificar carácter a
            # carácter (coste medido en la línea base comparable, RV-5).
            astral = 0
            core = run
        else:
            # Solo los caracteres no ASCII pueden ser astrales; los demás
            # pasan sin clasificar (mismo resultado).
            marcas = [ord(ch) > 127 and _es_astral(ch) for ch in run]
            astral = sum(marcas)
            core = "".join(ch for ch, es in zip(run, marcas) if not es)
        tokens += astral * TOKENS_PER_ASTRAL_CHAR
        if core:
            rate = CHARS_PER_TOKEN_DENSE if _es_denso(core) else CHARS_PER_TOKEN_TEXT
            tokens += max(1, math.ceil(len(core) / rate))
    return tokens


@dataclass(frozen=True)
class PromptEstimate:
    """Desglose de la estimación (sin contenido)."""

    messages: int
    chars: int
    text_tokens: int
    message_overhead: int
    tools_tokens: int
    base_tokens: int
    margin_tokens: int
    total: int


def estimate_payload_tokens(payload: Mapping[str, Any]) -> PromptEstimate:
    """Estimación del prompt completo tal como viaja al runtime: mensajes
    (system incluido), plantilla por mensaje, esquemas de herramientas y
    margen. No inspecciona `options` ni `keep_alive`."""
    messages: Sequence[Mapping[str, Any]] = payload.get("messages") or ()
    contents = [str(m.get("content") or "") for m in messages]
    text_tokens = sum(estimate_text_tokens(c) for c in contents)
    message_overhead = TOKENS_PER_MESSAGE * len(messages)
    tools: Sequence[Any] = payload.get("tools") or ()
    tools_tokens = 0
    if tools:
        tools_tokens = TOKENS_TOOLS_SCAFFOLD + sum(
            estimate_text_tokens(json.dumps(tool, ensure_ascii=False)) for tool in tools
        )
    # Manos: esquema de salida (Ollama `format`) e imágenes. Cota prudente
    # por imagen (capturas de hasta ~1280 px de ancho), no una medición.
    schema = payload.get("format")
    if schema:
        tools_tokens += estimate_text_tokens(json.dumps(schema, ensure_ascii=False))
    images = sum(len(m.get("images") or ()) for m in messages)
    tools_tokens += images * TOKENS_PER_IMAGE
    raw = TOKENS_BASE + text_tokens + message_overhead + tools_tokens
    total = math.ceil(raw * (1.0 + MARGIN))
    return PromptEstimate(
        messages=len(messages),
        chars=sum(len(c) for c in contents),
        text_tokens=text_tokens,
        message_overhead=message_overhead,
        tools_tokens=tools_tokens,
        base_tokens=TOKENS_BASE,
        margin_tokens=total - raw,
        total=total,
    )


def estimate_budget_tokens(max_chars: int, *, max_messages: int, tools: int = 1) -> int:
    """Tokens estimados para un PRESUPUESTO de `max_chars` de texto natural
    con hasta `max_messages` mensajes y `tools` herramientas declaradas.
    Sirve para validar la configuración; una petición concreta con contenido
    denso puede superarlo y la rechaza el preflight del proveedor."""
    text = math.ceil(max_chars / CHARS_PER_TOKEN_TEXT)
    overhead = TOKENS_PER_MESSAGE * max_messages
    tools_tokens = (TOKENS_TOOLS_SCAFFOLD + TOKENS_PER_TOOL_ASSUMED * tools) if tools else 0
    return math.ceil((TOKENS_BASE + text + overhead + tools_tokens) * (1.0 + MARGIN))


def estimated_capacity_chars(window_tokens: int, *, max_messages: int, tools: int = 1) -> int:
    """Inversa de `estimate_budget_tokens`: caracteres de texto natural que
    caben, con los mismos supuestos, en `window_tokens`. Puede ser 0."""
    overhead = TOKENS_PER_MESSAGE * max_messages
    tools_tokens = (TOKENS_TOOLS_SCAFFOLD + TOKENS_PER_TOOL_ASSUMED * tools) if tools else 0
    text_tokens = math.floor(window_tokens / (1.0 + MARGIN)) - TOKENS_BASE - overhead - tools_tokens
    return max(0, math.floor(text_tokens * CHARS_PER_TOKEN_TEXT))
