from dataclasses import dataclass, field


@dataclass(frozen=True)
class StudyNoteSource:
    session_id: str
    document_id: str
    page: int
    markdown: str = field(repr=False)
