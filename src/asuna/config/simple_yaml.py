"""Lector de un subconjunto estricto de YAML, sin dependencias externas.

Existe para leer `defaults.yaml` sin incorporar PyYAML (dependencia no aprobada).
Soporta exactamente: mapeos anidados por indentación con espacios, escalares
(cadena, entero, decimal, booleano, null), comentarios de línea completa y
comentarios al final de un valor sin comillas.

Cualquier construcción fuera del subconjunto (listas, anclas, alias, bloques
multilínea, colecciones de flujo, tabuladores, claves duplicadas) produce un
`SimpleYamlError` con archivo y número de línea. Nunca se interpreta en silencio.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

_KEY_RE = re.compile(r"^([A-Za-z0-9_.\-]+):(?:[ \t]+(.*))?$")
_INT_RE = re.compile(r"^-?\d+$")
_FLOAT_RE = re.compile(r"^-?\d+\.\d+$")
_FORBIDDEN_PREFIXES = ("&", "*", "|", ">", "{", "[", "!", "?")


class SimpleYamlError(ValueError):
    """Error de sintaxis o de subconjunto no soportado en un archivo YAML."""

    def __init__(self, message: str, path: Path, line_number: int) -> None:
        super().__init__(f"{path}:{line_number}: {message}")
        self.path = path
        self.line_number = line_number


def _strip_inline_comment(raw: str) -> str:
    """Recorta un comentario `` # ...`` en un escalar sin comillas."""
    index = raw.find(" #")
    if index != -1:
        return raw[:index].rstrip()
    return raw


def _parse_scalar(raw: str, path: Path, line_number: int) -> Any:
    raw = raw.strip()
    if raw.startswith(_FORBIDDEN_PREFIXES):
        raise SimpleYamlError(
            f"construcción YAML no soportada en el valor {raw!r}; "
            "este archivo solo admite escalares simples",
            path,
            line_number,
        )
    if raw.startswith(("'", '"')):
        quote = raw[0]
        # Se permite comentario tras la comilla de cierre.
        end = raw.find(quote, 1)
        if end == -1:
            raise SimpleYamlError("comilla sin cerrar", path, line_number)
        rest = raw[end + 1 :].strip()
        if rest and not rest.startswith("#"):
            raise SimpleYamlError(
                f"contenido inesperado tras la cadena entre comillas: {rest!r}",
                path,
                line_number,
            )
        return raw[1:end]
    raw = _strip_inline_comment(raw)
    if raw in ("null", "~"):
        return None
    if raw == "true":
        return True
    if raw == "false":
        return False
    if _INT_RE.match(raw):
        return int(raw)
    if _FLOAT_RE.match(raw):
        return float(raw)
    return raw


def load_simple_yaml(path: Path) -> dict[str, Any]:
    """Carga un archivo del subconjunto soportado y devuelve un dict anidado."""
    if not path.is_file():
        raise FileNotFoundError(
            f"No existe el archivo de configuración esperado: {path}"
        )
    text = path.read_text(encoding="utf-8")

    root: dict[str, Any] = {}
    # Pila de (indentación de las claves del mapeo, mapeo).
    stack: list[tuple[int, dict[str, Any]]] = [(0, root)]
    # Clave que abrió un mapeo y espera hijos: (indentación de la clave, dict nuevo).
    pending: tuple[int, dict[str, Any]] | None = None
    pending_line = 0

    for line_number, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.rstrip()
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        leading = line[: len(line) - len(line.lstrip())]
        if "\t" in leading:
            raise SimpleYamlError(
                "tabuladores en la indentación; usa espacios", path, line_number
            )
        indent = len(leading)

        if stripped in ("---", "..."):
            raise SimpleYamlError(
                "marcadores de documento no soportados", path, line_number
            )
        if stripped == "-" or stripped.startswith("- "):
            raise SimpleYamlError("listas no soportadas", path, line_number)

        if pending is not None:
            pending_indent, pending_dict = pending
            if indent > pending_indent:
                stack.append((indent, pending_dict))
                pending = None
            else:
                raise SimpleYamlError(
                    "mapeo vacío: la clave de la línea "
                    f"{pending_line} no tiene valor ni hijos",
                    path,
                    pending_line,
                )

        while indent < stack[-1][0]:
            stack.pop()
        if indent != stack[-1][0]:
            raise SimpleYamlError(
                f"indentación inconsistente ({indent} espacios)", path, line_number
            )

        match = _KEY_RE.match(stripped)
        if match is None:
            raise SimpleYamlError(
                f"línea no reconocida: {stripped!r}; se esperaba `clave: valor` "
                "o `clave:`",
                path,
                line_number,
            )
        key, value_raw = match.group(1), match.group(2)
        current = stack[-1][1]
        if key in current:
            raise SimpleYamlError(f"clave duplicada: {key!r}", path, line_number)

        if value_raw is None or not value_raw.strip() or value_raw.strip().startswith("#"):
            child: dict[str, Any] = {}
            current[key] = child
            pending = (indent, child)
            pending_line = line_number
        else:
            current[key] = _parse_scalar(value_raw, path, line_number)

    if pending is not None:
        raise SimpleYamlError(
            "mapeo vacío: la última clave no tiene valor ni hijos", path, pending_line
        )
    return root
