"""Identidad de ASUNA y de Shoko (checkpoint visible Shoko; contrato C11 v1.2 I.1
e I.4).

- `NOMBRE_TECNICO` — ASUNA: paquete, ejecutables, CLI, variables `ASUNA_*`,
  mutex, rutas, base de datos, logs, packaging, manifiestos, tags y evidencia.
  Permanente; ningún identificador técnico se renombra.
- `NOMBRE_PERSONAJE` — Shoko: la asistente tal como se presenta y como la
  nombran las superficies visibles de escritorio (título de ventana, Gate,
  placeholder, bandeja, menú, avisos, accesibilidad).

Punto ÚNICO para el croma visible. No es un sistema de branding: dos
constantes tipadas e inmutables con consumidores reales en la interfaz. La
explicación dual de ambos nombres vive como dato de Persona
(`comunicacion.md`) y solo se usa ante la pregunta por los dos nombres; aquí
no se compone ningún texto.
"""

from __future__ import annotations

from typing import Final

NOMBRE_TECNICO: Final[str] = "ASUNA"
NOMBRE_PERSONAJE: Final[str] = "Shoko"

__all__ = ["NOMBRE_PERSONAJE", "NOMBRE_TECNICO"]
