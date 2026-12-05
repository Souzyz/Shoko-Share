"""Fast route for self-contained public lookups; references use contextual tools."""
import re
from asuna.web.models import WebIntent

_PREFIX = re.compile(r"^(?:(?:hey|oye|hola)[, ]+)?(?:shoko[, :]+)?(?:por favor[, ]+|please\s+)?"
                     r"(?:(?:puedes|podrías|podrias|can you|could you)\s+)?", re.I)
_SEARCH = re.compile(r"^(?:busca(?:me|r)?|búscame|investiga(?:r)?|investigate|search(?: for)?|look up)"
                     r"\s+(?:(?:en (?:internet|la web)|on (?:the )?(?:web|internet))\s*[:,]?\s*)?(.+)$", re.I)
_READ = re.compile(r"^(?:lee(?:r)?|mira(?:r)?|revisa(?:r)?|resume|resumir|explica(?:me|r)?|explícame|"
                   r"read|summarize|check|explain|look at)\b", re.I)
_URL = re.compile(r"https?://[^\s<>\"`]+", re.I)


def web_intent(text: str) -> WebIntent | None:
    clean = text.strip().lstrip("¿¡")
    if not clean or clean.startswith(('"', "'", "`", ">", "«")):
        return None
    clean = _PREFIX.sub("", clean, count=1)
    urls = tuple(dict.fromkeys(m[0].rstrip(".,;!?)\u3002]") for m in _URL.finditer(clean)))
    search = _SEARCH.fullmatch(clean)
    if urls and (_READ.match(clean) or search or _URL.fullmatch(clean)):
        return WebIntent(urls=urls)
    if search:
        query = search[1].strip().rstrip("?")
        # A referential query needs the conversation model to resolve its subject.
        if re.search(r"\b(?:it|this|that|those|these|same|again|eso|esto|esa|ese|mismo|misma|lo)\b", query, re.I):
            return None
        return WebIntent(query=query)
    return None


def scope_text(text: str, intent: WebIntent | None) -> str:
    """Public-page reading is authorized; unrelated action verbs still reach the guard.

    URL path words are data, not requests to access a private mail/calendar app.
    Remove only the leading summary verb for explicit link reading, since the
    historical work guard classified even a brief article summary as a deliverable.
    """
    if intent is None or not intent.urls:
        return text
    value = _URL.sub("", text.strip().lstrip("¿¡"))
    value = _PREFIX.sub("", value, count=1)
    return re.sub(r"^(?:resume|resumir|summarize)\b", "", value, count=1, flags=re.I)
