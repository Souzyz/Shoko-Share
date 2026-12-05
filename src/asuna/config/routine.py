"""Bounds for local daily plans; notifications remain an explicit preference."""
from pydantic import BaseModel, ConfigDict, Field


class RoutineSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool = True
    max_day_items: int = Field(default=500, ge=20, le=2000)
