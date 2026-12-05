"""Study UI contracts, separate from personal-memory DTOs.

Lists contain labels and counts only. Page text is revealed by an explicit
get_page call, is not part of inventory snapshots, and never appears in repr.
"""
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field

from asuna.documents.study import StudyDocumentInfo, StudyPage, StudySpace


class StudySpaceDTO(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    id: str
    name: str = Field(repr=False)


class StudyDocumentDTO(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    id: str
    space_id: str | None
    name: str = Field(repr=False)
    pages: int
    unreadable_pages: int = 0
    ocr_pages: int = 0


class StudyPageDTO(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    document_id: str
    document_name: str = Field(repr=False)
    page: int
    total_pages: int
    text: str = Field(repr=False)
    method: Literal["text", "ocr", "unreadable"]


def space_dto(space: StudySpace) -> StudySpaceDTO:
    return StudySpaceDTO(id=space.id, name=space.name)


def document_dto(document: StudyDocumentInfo) -> StudyDocumentDTO:
    return StudyDocumentDTO(id=document.id, space_id=document.space_id, name=document.name,
        pages=document.pages, unreadable_pages=document.unreadable_pages, ocr_pages=document.ocr_pages)


def page_dto(page: StudyPage) -> StudyPageDTO:
    return StudyPageDTO(document_id=page.document_id, document_name=page.document_name,
        page=page.page, total_pages=page.total_pages, text=page.text, method=page.method)
