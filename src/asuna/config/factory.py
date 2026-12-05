"""Fábrica ÚNICA de `AsunaSettings` con las ubicaciones del proceso inyectadas.

`build_settings` resuelve (o recibe ya resueltas) las ubicaciones —`.env`,
`data_dir`, `persona_dir`— y las inyecta EXPLÍCITAMENTE en `AsunaSettings`:

- `_env_file`: dónde buscar el `.env` (parámetro de pydantic-settings).
- `paths`: un `PathsSettings` COMPLETO (ambas rutas), de modo que la inyección
  no dependa de un merge parcial de fuentes.

La inyección por `__init__` tiene la precedencia MÁXIMA de pydantic-settings.
Es correcto: `resolve_locations` ya incorporó los overrides de entorno, así que
no hay doble fuente —el entorno decide UNA vez, dentro de locations— y el resto
de variables `ASUNA_*` (clave, proveedor, presupuesto…) siguen llegando por la
vía normal env/`.env`.

Todo arranque real (chat, scheduler, recordatorios, memoria, Desktop) construye
Settings por aquí; solo las pruebas construyen `AsunaSettings` directamente.
"""

from __future__ import annotations

from asuna.config.locations import AsunaLocations, current_locations
from asuna.config.settings import AsunaSettings, PathsSettings


def build_settings(locations: AsunaLocations | None = None) -> AsunaSettings:
    """Construye `AsunaSettings` con las ubicaciones ya resueltas inyectadas.

    Sin `locations`, las resuelve del entorno real (`current_locations`). Con
    `locations` fijas (p. ej. el lifecycle Desktop, que las congela para el
    proceso y RE-LEE Settings/clave en cada Reintentar del Gate), reconstruye
    Settings sobre las mismas rutas.
    """
    if locations is None:
        locations = current_locations()
    return AsunaSettings(  # type: ignore[call-arg]
        _env_file=locations.env_file,
        paths=PathsSettings(
            data_dir=locations.data_dir,
            persona_dir=locations.persona_dir,
        ),
    )
