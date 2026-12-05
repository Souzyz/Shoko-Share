"""Límites y configuración de Manos de Shoko.

Manos solo actúa dentro de una tarea autorizada por el usuario. Estos valores acotan
cada tarea (pasos, duración, reintentos), el atajo global de parada, los
espacios de trabajo con nombre y el navegador dedicado. Ninguno concede por
sí mismo permiso para actuar: la autorización es por tarea.
"""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class HandsWorkspace(BaseModel):
    """Carpeta o proyecto con nombre, para pedirlo por su nombre en el chat."""

    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=60)
    path: Path
    kind: str = Field(default="project", pattern=r"^(project|folder)$")


class HandsSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    max_steps: int = Field(default=60, ge=1, le=500)
    max_duration_s: int = Field(default=1800, ge=10, le=14_400)
    max_retries_per_step: int = Field(default=2, ge=0, le=5)
    max_consecutive_failures: int = Field(default=4, ge=1, le=20)
    proposal_ttl_s: int = Field(default=600, ge=30, le=3600)
    stop_hotkey: str = Field(default="ctrl+alt+end", min_length=3, max_length=40)
    pause_on_user_input: bool = True
    # Tras una pausa por intervención, la tarea espera a que el usuario pulse
    # «Reanudar». 0 = nunca se reanuda sola.
    auto_resume_idle_s: int = Field(default=0, ge=0, le=600)
    workspaces: tuple[HandsWorkspace, ...] = ()
    # Navegador dedicado de Shoko (Edge o Chrome por CDP). None = automático.
    browser_mode: str = Field(default="dedicated", pattern=r"^(dedicated|personal)$")
    browser_executable: Path | None = None
    browser_profile_dir: Path | None = None
    browser_headless: bool = False
    # Archivo de conexión elegido para controlar ventanas nuevas de la sesión
    # personal. No activa depuración, descubre perfiles ni inicia navegadores.
    browser_debugging_port_file: Path | None = None
    search_url: str = "https://duckduckgo.com/?q={q}"
    # Carpeta de descargas por defecto (debe aparecer en la propuesta).
    downloads_dir: Path | None = None
    command_timeout_s: int = Field(default=600, ge=5, le=7200)
    service_ready_timeout_s: int = Field(default=90, ge=5, le=900)
    # Planificación con el modelo configurado (siempre bajo la misma política).
    planner_max_tokens: int = Field(default=700, ge=64, le=4096)
    planner_work_plan: bool = True
    planner_reasoning_effort: Literal["low", "medium", "high"] | None = "medium"
    planner_reasoning_max_tokens: int = Field(default=4096, ge=700, le=8192)
    planner_timeout_s: float = Field(default=120.0, ge=5.0, le=900.0)
    # Leer con el modelo una petición que la gramática no entendió ocurre en
    # el chat, mientras el usuario espera: plazo corto; al vencer, sigue la charla.
    interpret_timeout_s: float = Field(default=30.0, ge=3.0, le=300.0)
    # Visión: solo con proveedor local y solo durante una tarea.
    vision: bool = True
    retention_days: int = Field(default=30, ge=1, le=365)

    @field_validator("search_url")
    @classmethod
    def _search(cls, value: str) -> str:
        if not value.startswith("https://") or "{q}" not in value:
            raise ValueError("search_url debe ser https:// y contener {q}")
        return value

    @field_validator("workspaces")
    @classmethod
    def _unique(cls, value: tuple[HandsWorkspace, ...]) -> tuple[HandsWorkspace, ...]:
        names = [w.name.casefold() for w in value]
        if len(set(names)) != len(names):
            raise ValueError("nombres de espacios de trabajo repetidos")
        return value
