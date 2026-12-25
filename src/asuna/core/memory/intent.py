"""Clasificación determinista de intenciones de memoria en el texto del usuario
(nunca del modelo). Espejo del enfoque del ScopeGuard: patrones normalizados
con id. Extrae el asunto/contenido del texto ORIGINAL (NFC), sanitizado.
"""

from __future__ import annotations

import enum
import re
import unicodedata

from asuna.core.memory.canonicalize import normalize_content
from asuna.core.memory.models import MemoryClass
from asuna.core.scope_guard import normalize_text, sanitize_reminder_subject


class MemoryIntentKind(str, enum.Enum):
    SAVE = "save"
    QUERY = "query"
    CORRECT = "correct"
    FORGET = "forget"


# (id, patrón sobre texto normalizado). Orden = prioridad. Los recordatorios
# ("recuerdame") se clasifican ANTES en el ScopeGuard, así que aquí "recuerda
# que" es memoria, no aviso.
_SAVE_RULES = (
    ("mem.save.recuerda_que", re.compile(r"\brecuerda (que|esto|lo siguiente)\b")),
    ("mem.save.guarda_que", re.compile(r"\bguarda (que|esto|en tu memoria)\b")),
    ("mem.save.quiero_recuerdes", re.compile(r"\bquiero que recuerdes\b")),
    ("mem.save.apunta_memoria", re.compile(r"\banota en tu memoria\b")),
    ("mem.save.ten_presente", re.compile(r"\bten presente que\b")),
)
_QUERY_RULES = (
    ("mem.query.de_mi", re.compile(r"\bque (recuerdas|sabes) de mi\b")),
    ("mem.query.guardado", re.compile(r"\bque tienes guardado\b")),
    ("mem.query.sobre", re.compile(r"\bque (recuerdas|sabes) (sobre|de)\b")),
    # "lo de" y su contracción natural "lo del".
    ("mem.query.muestrame", re.compile(r"\b(muestrame|ensename) lo del?\b")),
)
_CORRECT_RULES = (
    ("mem.correct.corrige", re.compile(r"\bcorrige lo (del?|que)\b")),
    ("mem.correct.cambia", re.compile(r"\bcambia lo que sabes de\b")),
    ("mem.correct.actualiza", re.compile(r"\bactualiza lo del?\b")),
)
_FORGET_RULES = (
    ("mem.forget.olvida_de", re.compile(r"\bolvida (todo )?lo (del?|que)\b")),
    ("mem.forget.borra_de", re.compile(r"\bborra lo (del?|que)\b")),
    ("mem.forget.ya_no", re.compile(r"\bya no recuerdes\b")),
)

# Extracción del asunto/contenido sobre el ORIGINAL (NFC).
_SUBJECT_PATTERNS = {
    MemoryIntentKind.SAVE: (
        re.compile(r"recuerda\s+(?:que|esto es|lo siguiente:?)?\s*(?P<s>.+)\Z", re.I | re.S),
        re.compile(r"guarda\s+(?:que|esto es)?\s*(?P<s>.+)\Z", re.I | re.S),
        re.compile(r"quiero que recuerdes\s+(?:que\s+)?(?P<s>.+)\Z", re.I | re.S),
        re.compile(r"ten presente que\s+(?P<s>.+)\Z", re.I | re.S),
        re.compile(r"anota en tu memoria\s+(?:que\s+)?(?P<s>.+)\Z", re.I | re.S),
    ),
    MemoryIntentKind.QUERY: (
        re.compile(r"(?:recuerdas|sabes)\s+(?:sobre|de)\s+(?P<s>.+)\Z", re.I | re.S),
        re.compile(r"(?:mu[eé]strame|ens[eé][ñn]ame)\s+lo\s+del?\s+(?P<s>.+)\Z", re.I | re.S),
    ),
    MemoryIntentKind.CORRECT: (
        re.compile(r"(?:corrige|actualiza)\s+lo\s+(?:del?|que)\s+(?P<s>.+)\Z", re.I | re.S),
        re.compile(r"cambia lo que sabes de\s+(?P<s>.+)\Z", re.I | re.S),
    ),
    MemoryIntentKind.FORGET: (
        re.compile(r"(?:olvida|borra)\s+(?:todo\s+)?lo\s+(?:del?|que)\s+(?P<s>.+)\Z", re.I | re.S),
    ),
}

# Señales ligeras de clase para guardado explícito (default practical_fact).
_CLASS_SIGNALS = (
    (MemoryClass.PERSON, re.compile(r"\b(mi (hermano|hermana|mama|papa|amigo|amiga|jefe|novi[ao]|pareja|hij[ao]|prim[ao]|ti[ao])|cumple|se llama)\b")),
    (MemoryClass.PREFERENCE, re.compile(r"\b(prefiero|me gusta|no me gusta|odio|me encanta|siempre pido)\b")),
    (MemoryClass.ROUTINE, re.compile(r"\b(cada|todos los|siempre) (dia|dias|lunes|martes|miercoles|jueves|viernes|sabado|domingo|semana|mes)\b")),
    (MemoryClass.DECISION, re.compile(r"\b(decidi|ya no voy a|voy a dejar de)\b")),
    (MemoryClass.PROJECT, re.compile(r"\b(estoy (ahorrando|construyendo|planeando)|mi proyecto|mi meta)\b")),
)


class MemoryIntent:
    __slots__ = ("kind", "rule_id", "subject")

    def __init__(self, kind: MemoryIntentKind, rule_id: str, subject: str | None) -> None:
        self.kind = kind
        self.rule_id = rule_id
        self.subject = subject

    def __repr__(self) -> str:  # seguro: sin asunto
        return f"MemoryIntent(kind={self.kind.value}, rule_id={self.rule_id!r})"


# Autorreferencias: "¿qué recuerdas de mí?" pide el INVENTARIO, no un tema.
_SELF_REFERENCE = frozenset({"mi", "mí", "mi persona", "mis cosas"})


def _extract_subject(kind: MemoryIntentKind, user_text: str) -> str | None:
    original = unicodedata.normalize("NFC", user_text)
    for pattern in _SUBJECT_PATTERNS.get(kind, ()):
        match = pattern.search(original)
        if match:
            subject = sanitize_reminder_subject(match.group("s"))
            if (
                kind is MemoryIntentKind.QUERY
                and subject is not None
                and normalize_text(subject) in {"mi"}  # "mí"->"mi" normalizado
            ):
                return None  # inventario completo
            return subject
    return None


_SAVE_IT = re.compile(r"(?:(?:si|ok|okay|va|sale|dale|claro|adelante) )?(?:guardalo|recuerdalo)")


def classify_memory_intent(user_text: str) -> MemoryIntent | None:
    """Clasifica la intención de memoria del texto del usuario. None si no aplica."""
    normalized = normalize_text(user_text)
    if not normalized:
        return None
    for kind, rules in (
        (MemoryIntentKind.QUERY, _QUERY_RULES),
        (MemoryIntentKind.FORGET, _FORGET_RULES),
        (MemoryIntentKind.CORRECT, _CORRECT_RULES),
        (MemoryIntentKind.SAVE, _SAVE_RULES),
    ):
        for rule_id, pattern in rules:
            if pattern.search(normalized):
                return MemoryIntent(kind, rule_id, _extract_subject(kind, user_text))
    return None


def says_save_it(user_text: str) -> bool:
    """True con «guárdalo» o «sí, recuérdalo»: contesta a algo ya propuesto."""
    return _SAVE_IT.fullmatch(normalize_text(user_text)) is not None


def infer_class(content: str) -> MemoryClass:
    normalized = normalize_text(content)
    for memory_class, pattern in _CLASS_SIGNALS:
        if pattern.search(normalized):
            return memory_class
    return MemoryClass.PRACTICAL_FACT
