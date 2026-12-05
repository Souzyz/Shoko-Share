"""Typed export boundary. Values containing notes/paths hide their repr."""
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class ExportError(RuntimeError):
    pass


class ExportConflict(ExportError):
    pass


class NotesSource(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)
    source_id: str = Field(min_length=1, max_length=240, repr=False)
    revision: str = Field(min_length=1, max_length=160, repr=False)
    title: str = Field(min_length=1, max_length=200, repr=False)
    markdown: str = Field(min_length=1, max_length=1_048_576, repr=False)


@dataclass(frozen=True, repr=False)
class ExportPreview:
    request_id: str
    source: NotesSource
    path: Path
    markdown: str
    sha256: str
    review_token: str
    expires_at: float
    status: str


ExportStatus = Literal["created", "verified", "cancelled", "conflict", "missing", "ambiguous"]


@dataclass(frozen=True, repr=False)
class ExportReceipt:
    request_id: str
    status: ExportStatus
    path: Path
    sha256: str
    byte_count: int
    message: str
    observed_sha256: str | None = None
    cancellation_requested: bool = False

    @property
    def success(self) -> bool:
        return self.status in {"created", "verified"}
