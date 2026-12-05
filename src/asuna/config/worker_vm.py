"""Explicit, opt-in configuration for the dedicated WSL study worker."""
import os
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


def default_worker_vm_dir() -> str:
    configured = os.environ.get("LOCALAPPDATA")
    base = Path(configured) if configured and Path(configured).is_absolute() else Path.home() / "AppData" / "Local"
    return str(base / "ASUNA" / "worker-vm")


class WorkerVMSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    distro: Literal["ShokoWorker"] = "ShokoWorker"
    root_dir: str = Field(default_factory=default_worker_vm_dir)
    wall_seconds: float = Field(default=30, ge=1, le=120)
    cpu_seconds: int = Field(default=10, ge=1, le=30)
    memory_mb: int = Field(default=192, ge=64, le=512)
    max_input_bytes: int = Field(default=1_000_000, ge=1000, le=2_000_000)
    max_files: int = Field(default=20, ge=1, le=40)

    @field_validator("root_dir")
    @classmethod
    def absolute_root(cls, value: str) -> str:
        path = Path(value)
        if not path.is_absolute() or path == Path(path.anchor):
            raise ValueError("worker root must be an absolute directory, not a drive root")
        return str(path.resolve())
