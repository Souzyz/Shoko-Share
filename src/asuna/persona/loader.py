"""Carga, validación y composición de la persona de ASUNA.

La identidad vive en datos: cuatro archivos legibles y editables en Git
(`principios.md`, `comunicacion.md`, `preferencias.yaml`, `limites.md`).
Este módulo los valida y los compone en un único bloque de sistema con
orden fijo: límites → principios → comunicación → preferencias. Los
límites van PRIMERO deliberadamente (decisión del usuario, 2026-07-20): son
reglas operativas obligatorias y ninguna instrucción posterior de la
Persona debe competir con ellas.

Reglas:
- `preferencias.yaml` se procesa únicamente con el lector YAML estricto ya
  aprobado (`config/simple_yaml.py`); nada de PyYAML.
- El bloque compuesto contiene exclusivamente el contenido de esos cuatro
  archivos: jamás secretos, configuración interna ni credenciales.
- El contenido de la persona no se registra en logs; solo se registra el
  evento de carga con la ruta del directorio.
- `PersonaLoader.load()` relee los archivos en cada llamada: un cambio en
  disco se refleja en la siguiente composición sin reiniciar el proceso.
- La persona nunca se automodifica desde aquí: este módulo solo lee.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict

from asuna.config.simple_yaml import SimpleYamlError, load_simple_yaml

logger = logging.getLogger(__name__)

PRINCIPIOS_FILE = "principios.md"
COMUNICACION_FILE = "comunicacion.md"
PREFERENCIAS_FILE = "preferencias.yaml"
LIMITES_FILE = "limites.md"

PERSONA_FILES: tuple[str, ...] = (
    PRINCIPIOS_FILE,
    COMUNICACION_FILE,
    PREFERENCIAS_FILE,
    LIMITES_FILE,
)


class PersonaError(RuntimeError):
    """Un archivo de persona falta, está vacío o está malformado."""


def _render_value(value: Any) -> str:
    if value is True:
        return "sí"
    if value is False:
        return "no"
    if value is None:
        return "sin definir"
    return str(value)


def _render_preferences(data: dict[str, Any], indent: int = 0) -> list[str]:
    """Render determinista de las preferencias, en el orden del archivo."""
    lines: list[str] = []
    prefix = "  " * indent
    for key, value in data.items():
        if isinstance(value, dict):
            lines.append(f"{prefix}{key}:")
            lines.extend(_render_preferences(value, indent + 1))
        else:
            lines.append(f"{prefix}{key}: {_render_value(value)}")
    return lines


class Persona(BaseModel):
    """Persona validada. El bloque de sistema se deriva solo de estos campos."""

    model_config = ConfigDict(frozen=True)

    principios: str
    comunicacion: str
    preferencias: dict[str, Any]
    limites: str

    def system_block(self) -> str:
        """Composición determinista con orden fijo de secciones. Los
        límites van primero: son las reglas operativas obligatorias que
        gobiernan al resto de la Persona."""
        sections = (
            ("Límites", self.limites),
            ("Principios", self.principios),
            ("Comunicación", self.comunicacion),
            ("Preferencias", "\n".join(_render_preferences(self.preferencias))),
        )
        parts = ["# Persona de ASUNA"]
        for title, content in sections:
            parts.append(f"## {title}\n{content}")
        return "\n\n".join(parts)


class PersonaLoader:
    """Lee y valida los cuatro archivos de persona de un directorio."""

    def __init__(self, persona_dir: Path) -> None:
        self._persona_dir = persona_dir

    def load(self) -> Persona:
        """Relee los archivos desde disco; sirve también como recarga.

        Deja un evento DEBUG con el hecho de haber cargado, sin la ruta y sin
        el contenido: el directorio de persona incluye el perfil del usuario."""
        if not self._persona_dir.is_dir():
            raise PersonaError(
                f"No existe el directorio de persona: {self._persona_dir}"
            )
        persona = Persona(
            principios=self._read_markdown(PRINCIPIOS_FILE),
            comunicacion=self._read_markdown(COMUNICACION_FILE),
            preferencias=self._read_preferences(),
            limites=self._read_markdown(LIMITES_FILE),
        )
        # Solo el evento; jamás el contenido NI la ruta. El directorio de
        # persona lleva el perfil del usuario en su camino, y el redactor no
        # borra rutas de Windows: registrarlo en DEBUG nombraba a quien
        # ejecuta el programa. Las excepciones de configuración sí conservan
        # la ruta, a propósito: van a quien arregla su instalación.
        logger.debug("Persona cargada (%d archivos).", len(PERSONA_FILES))
        return persona

    def _path(self, name: str) -> Path:
        return self._persona_dir / name

    def _read_markdown(self, name: str) -> str:
        path = self._path(name)
        if not path.is_file():
            raise PersonaError(
                f"Falta el archivo de persona {name} en {self._persona_dir}. "
                "Los cuatro archivos son obligatorios: "
                + ", ".join(PERSONA_FILES)
            )
        try:
            content = path.read_text(encoding="utf-8")
        except UnicodeDecodeError as error:
            raise PersonaError(
                f"El archivo de persona {name} no es UTF-8 válido."
            ) from error
        if not content.strip():
            raise PersonaError(f"El archivo de persona {name} está vacío.")
        return content.strip()

    def _read_preferences(self) -> dict[str, Any]:
        path = self._path(PREFERENCIAS_FILE)
        try:
            data = load_simple_yaml(path)
        except FileNotFoundError as error:
            raise PersonaError(
                f"Falta el archivo de persona {PREFERENCIAS_FILE} en "
                f"{self._persona_dir}."
            ) from error
        except SimpleYamlError as error:
            raise PersonaError(
                f"El archivo de persona {PREFERENCIAS_FILE} está malformado: "
                f"{error}"
            ) from error
        if not data:
            raise PersonaError(
                f"El archivo de persona {PREFERENCIAS_FILE} está vacío: "
                "se esperaba al menos una preferencia."
            )
        return data
