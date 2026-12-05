from __future__ import annotations

from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class RoutineError(RuntimeError):
    """Domain error without the user's task text."""


class RoutineConflict(RoutineError):
    """Stale reference, missing item or reused create id with different data."""


class RoutineDraft(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    kind: Literal["task", "study"] = "task"
    title: str = Field(min_length=1, max_length=240, repr=False)
    course: str = Field(default="", max_length=160, repr=False)
    notes: str = Field(default="", max_length=2000, repr=False)
    due_date: date | None = None
    starts_at: datetime | None = None
    minutes: int = Field(default=45, ge=5, le=240)

    @field_validator("title", "course", "notes")
    @classmethod
    def trim(cls, value: str) -> str:
        return value.strip()

    @model_validator(mode="after")
    def validate_schedule(self):
        if not self.title:
            raise ValueError("A title is required")
        if self.kind == "study":
            if self.starts_at is None or self.starts_at.tzinfo is None or self.starts_at.utcoffset() is None:
                raise ValueError("Study blocks require an aware start time")
        elif self.starts_at is not None:
            raise ValueError("Tasks use a due date, not a study start time")
        return self


class RoutineRef(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    item_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    version: int = Field(ge=1)


class RoutineItem(RoutineDraft):
    item_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    version: int = Field(ge=1)
    status: Literal["pending", "done"] = "pending"
    created_at: datetime
    updated_at: datetime

    @property
    def ref(self) -> RoutineRef:
        return RoutineRef(item_id=self.item_id, version=self.version)

    def draft(self) -> RoutineDraft:
        return RoutineDraft.model_validate(self.model_dump(include=set(RoutineDraft.model_fields)))


class RoutinePreferences(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    include_overdue: bool = True
    show_completed: bool = False
    default_study_minutes: int = Field(default=45, ge=5, le=240)
    initiative_enabled: bool = False
    initiative_start_hour: int = Field(default=9, ge=0, le=23)
    initiative_end_hour: int = Field(default=22, ge=1, le=24)
    initiative_idle_minutes: int = Field(default=5, ge=1, le=120)

    @model_validator(mode="after")
    def validate_hours(self):
        if self.initiative_start_hour >= self.initiative_end_hour:
            raise ValueError("Initiative end must follow start")
        return self


class RoutinePreferencesSnapshot(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    version: int = Field(ge=0)
    values: RoutinePreferences


class RoutineDay(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    day: date
    timezone: str
    items: tuple[RoutineItem, ...] = Field(default=(), repr=False)
    total: int = Field(ge=0)
    pending_tasks: int = Field(ge=0)
    study_minutes: int = Field(ge=0)
    overdue: int = Field(ge=0)
    reminder_total: int = Field(default=0, ge=0)
    preferences: RoutinePreferencesSnapshot
    partial: bool = False

    @property
    def has_pending(self) -> bool:
        return bool(self.pending_tasks or self.study_minutes or self.reminder_total)

    @property
    def summary(self) -> str:
        parts = [f"{self.pending_tasks} tarea{'s' if self.pending_tasks != 1 else ''} pendiente{'s' if self.pending_tasks != 1 else ''}"]
        if self.study_minutes:
            parts.append(f"{self.study_minutes} min de estudio")
        if self.reminder_total:
            parts.append(f"{self.reminder_total} recordatorio{'s' if self.reminder_total != 1 else ''}")
        if self.overdue:
            parts.append(f"{self.overdue} pendiente{'s' if self.overdue != 1 else ''} de días anteriores")
        if self.partial:
            parts.append("vista parcial")
        return " · ".join(parts)
