"""Bounds for explicitly reviewed exports, never a general file agent."""
from pydantic import BaseModel, ConfigDict, Field


class LocalActionsSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool = True
    max_note_bytes: int = Field(default=262_144, ge=1024, le=1_048_576)
    max_filename_chars: int = Field(default=100, ge=10, le=120)
    preview_ttl_s: int = Field(default=600, ge=10, le=600)
