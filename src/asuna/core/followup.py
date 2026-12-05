"""Bounded user-intent routing for future contact; never an output classifier.

Only the current, unquoted user request is inspected. This grammar deliberately
abstains on fiction/translation and unrecognized forms. It neither authorizes an
action nor creates a proposal. Explicit positive reminders keep the existing
parser -> preview -> confirmation path in ConversationService.
"""
from __future__ import annotations

import enum
import re
import unicodedata
from typing import Literal


class FollowupIntent(enum.Enum):
    SUPPORT = "support"
    NO_SCHEDULE = "no_schedule"


_QUOTED = re.compile(r'```.*?```|`[^`]*`|"[^"\n]*"|“[^”\n]*”|«[^»\n]*»', re.DOTALL)
_FICTION = re.compile(
    r"\b(?:pretend|translate|translation|roleplay|fiction|fictional|story|scene|"
    r"traduce|traduccion|finge|ficcion|fictici[oa]|historia|escena)\b"
)
_LATER = re.compile(
    r"\b(?:later|tomorrow|tonight|next|after|cuando|luego|despues|manana)\b"
    r"|\b(?:in|en)\s+\d+\s+(?:minutes?|hours?|minutos?|horas?)\b"
    r"|\b(?:mas tarde|esta noche|al terminar)\b"
)
_DIRECTED = re.compile(
    r"\b(?:how|when|can|could|will|would)\b[^.!?\n]{0,45}\byou\s+"
    r"(?:(?:help me|support me)(?!\s+(?:with|solve|understand|learn|prepare|practice)\b)|remind me|notify me|message me|contact me|"
    r"check (?:in|back)(?: with me)?|check on me|keep me on track)\b"
    r"|\b(?:check (?:in|back) with me|check on me|message me|contact me|notify me)\b"
    r"|\b(?:como|cuando)\s+(?:me\s+)?(?:ayudarias|ayudaras|apoyarias|apoyaras)\b"
    r"|\b(?:puedes|podrias|vas a)\s+(?:ayudarme|apoyarme|avisarme|escribirme|recordarme)\b"
    r"|\bme\s+(?:ayudaras|apoyaras|avisaras|escribiras|recordaras)\b"
    r"|\b(?:escribeme|contactame|avisame|recuerdame)\b"
)
_NO_SCHEDULE = re.compile(
    r"\b(?:do not|don't|dont|never)\s+(?:schedule|remind|notify|message|contact|"
    r"check in|(?:create|set|add) (?:a |any )?reminder)\b"
    r"|\bno\s+(?:me\s+)?(?:programes|agendes|recuerdes|avises|escribas|"
    r"contactes|(?:crees|pongas|agregues) (?:un |ningun )?recordatorio)\b"
    r"|\b(?:without scheduling|sin programar)\b"
)


def future_support_intent(text: str) -> FollowupIntent | None:
    normalized = unicodedata.normalize("NFKD", _QUOTED.sub(" ", text)).casefold()
    normalized = "".join(c for c in normalized if not unicodedata.combining(c)).replace("’", "'")
    if _FICTION.search(normalized):
        return None
    # Time belongs to the directed request, not a separate fact about an exam.
    clauses = re.split(r"[.!?\n]+", normalized)
    directed_later = any(_LATER.search(part) and _DIRECTED.search(part) for part in clauses)
    denied_later = any(_LATER.search(part) and _NO_SCHEDULE.search(part) for part in clauses)
    denied = bool(_NO_SCHEDULE.search(normalized))
    if directed_later or denied_later:
        return FollowupIntent.NO_SCHEDULE if denied else FollowupIntent.SUPPORT
    return None


def future_support_reply(
    intent: FollowupIntent, *, language: Literal["en", "es"], reminders_available: bool,
) -> str:
    """Closed operational copy: invitation to return, never a future promise."""
    if language == "en":
        text = (
            "Let's keep it manageable: choose one small task, work a short block, then take a break. "
            "If you get distracted, come back and tell me where you stopped; we can pick one next step together. "
            "I won't contact you automatically, and I haven't scheduled anything for this request."
        )
        if intent is FollowupIntent.SUPPORT and reminders_available:
            text += (
                ' For a real reminder, send “Recuérdame [task] [date and time]”. '
                "I'll show a preview for you to confirm before creating it."
            )
        return text
    text = (
        "Vamos por partes: elige una tarea pequeña, trabaja un bloque corto y descansa. "
        "Si te distraes, vuelve al chat y dime dónde te quedaste; podemos elegir el siguiente paso juntos. "
        "No te contactaré automáticamente y no he programado nada para esta petición."
    )
    if intent is FollowupIntent.SUPPORT and reminders_available:
        text += (
            ' Para un aviso real, escribe «Recuérdame [tarea] [fecha y hora]». '
            "Te mostraré una propuesta para que la confirmes antes de crearlo."
        )
    return text
