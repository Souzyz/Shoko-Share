"""Cheap relevance routing and short-lived clarification state, no PC access.

The relevance filter never chooses an action: the model interprets meaning,
then the normal proposal and policy validate it. No observed page text is a
user instruction, and no clarification is an authorization to execute.
"""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timedelta
import re

from asuna.hands import catalog, intent
from asuna.hands.models import TaskSpec


@dataclass(frozen=True)
class Understanding:
    spec: TaskSpec | None = None
    question: str = ""
    is_pc_task: bool = False
    called: bool = False
    replaces_task_id: str | None = None


@dataclass(frozen=True, repr=False)
class Clarification:
    messages: tuple[str, ...]
    question: str
    at: datetime
    task_context: dict | None = None


class Clarifications:
    def __init__(self):
        self.rows: OrderedDict[str, Clarification] = OrderedDict()

    def get(self, session: str, now: datetime) -> Clarification | None:
        row = self.rows.get(session)
        if row and not timedelta(0) <= now - row.at <= timedelta(minutes=10):
            self.rows.pop(session, None)
            return None
        return row

    def put(self, session, messages, question, now, task_context=None):
        self.rows[session] = Clarification(tuple(m[:2000] for m in messages[-3:]), question[:400], now, task_context)
        self.rows.move_to_end(session)
        while len(self.rows) > 32:
            self.rows.popitem(last=False)

    def clear(self, session):
        self.rows.pop(session, None)


_SUBJECT = re.compile(r"\b(?:musica|cancion|music|song|imagen|foto|image|picture|photo|pagina|page|"
    r"diseno|design|error|video|audio|pdf|app|apps|ordenador|computadora|compu|pc)\b")
_REFERENCE = re.compile(r"\b(?:esto|eso|este|esta|ese|esa|aqui|ahi|this|that|here|it)\b")
_CONTINUE = re.compile(r"\b(?:haz\s+lo\s+mismo|lo\s+mismo\s+con|igual\s+con|do\s+(?:the\s+)?same|same\s+(?:with|for))\b")
_REVISE = re.compile(r"^(?:(?:no|espera|wait)[,\s]+)?(?:mejor\b|en\s+vez\s+de\b|instead\b|actually\b|cambia\s+(?:la\s+tarea|el\s+plan)\b)")


def continuation_kind(text: str) -> str:
    norm = intent.normalize(text)
    if reported_instruction(text) or intent._CODE_BLOCK.search(text) or intent._NO_HANDS.search(norm) or intent.deferred_request(text):
        return ""
    if _REVISE.search(norm):
        return "revise"
    return "repeat" if _CONTINUE.search(norm) else ""


def repeats_selected_window(text: str) -> bool:
    """A pure repeat changes only the explicitly selected destination."""
    if continuation_kind(text) != "repeat":
        return False
    norm = intent._PREFIX.sub("", intent.normalize(text)).strip(" .!?")
    return bool(re.fullmatch(
        r"(?:haz lo mismo|lo mismo|igual|do (?:the )?same|same) "
        r"(?:con|en|with|for|in) (?:este|esta|esto|esta ventana|esta app|"
        r"this|this one|this window|this app)(?:,? (?:por favor|please))?", norm))


def explicitly_selected_window(text: str) -> bool:
    """A leading destination clause, not a field label or observed instruction."""
    if reported_instruction(text):
        return False
    norm = intent._PREFIX.sub("", intent.normalize(text))
    return bool(re.match(r"^(?:en|con|in|on) (?:esta (?:ventana|app)|this (?:window|app))(?=\W|$)", norm))


def missing_replacement_app(text: str) -> bool:
    """An explicitly different, unnamed app cannot inherit the previous target."""
    norm = intent.normalize(text)
    return catalog.find_app(text) is None and bool(re.search(
        r"\b(?:(?:otr[oa]|diferente)\s+(?:aplicacion|app|programa)|"
        r"(?:una?\s+)?(?:aplicacion|app|programa)\s+(?:diferente|distint[oa])|"
        r"(?:another|other|different)\s+(?:application|app|program))\b", norm))


_LOOK = re.compile(r"\b(?:mira|miralo|mirala|ves|ver|opinas|parece|entiendes|explica|mal|wrong|look|see|think|explain)\b")
_HOWTO = re.compile(r"^(?:como\s+(?:puedo|se|hago)|how\s+(?:do\s+i|can\s+i|to)|"
                    r"explicame\s+como|teach\s+me|que\s+es|what\s+is)\b")
_REPORTED = re.compile(r"^(?:mi\s+\w+\s+(?:me\s+)?(?:dijo|escribio)|"
                      r"(?:my\s+\w+|someone|he|she)\s+(?:said|wrote)|"
                      r"traduce|translate|cita|quote)\b")


def reported_instruction(text: str) -> bool:
    return bool(_REPORTED.search(intent.normalize(text)))


def relevant(text: str, *, pending: bool = False, reference: bool = False) -> bool:
    norm = intent.normalize(text)
    if not norm or intent._CODE_BLOCK.search(text) or intent._NO_HANDS.search(norm) or intent.deferred_request(text):
        return False
    if reported_instruction(text) or (_HOWTO.search(norm) and not _REFERENCE.search(norm)):
        return False
    if pending:
        return True
    if continuation_kind(text):
        return True
    if reference and norm in ("ahora", "y ahora", "now", "and now"):
        return True
    return bool(intent._PC_NOUNS.search(norm) or _SUBJECT.search(norm) or catalog.find_app(norm)
                or (_REFERENCE.search(norm) and (_LOOK.search(norm) or reference)))
