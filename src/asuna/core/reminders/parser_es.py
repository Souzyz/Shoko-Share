"""Parser determinista de recordatorios en español (Bloque 3B).

Reglas:
- Sin LLM y sin adivinar (decisión 10 del usuario): lo que no se reconoce
  produce un issue tipado y ASUNA pregunta. "mañana" sin hora pregunta la
  hora; "a las 8" sin AM/PM pregunta el meridiano; nada se rellena solo.
- Convención determinista documentada: una hora SIN fecha explícita se
  interpreta como HOY; si el instante resultante ya pasó, el servicio lo
  detecta y pide corrección (jamás se agenda en el pasado en silencio).
- Análisis sintáctico puro por tokens sobre el texto original (NFC), con
  comparación normalizada (sin acentos, casefold). El contenido del
  recordatorio son los tokens NO consumidos por fecha/hora/recurrencia,
  con las palabras exactas del usuario.
- Privacidad: `ParsedReminder.__repr__` oculta el contenido; este módulo
  no registra nada en logs.
"""

from __future__ import annotations

import enum
import unicodedata
from datetime import date, time, timedelta
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from asuna.core.reminders.models import RecurrenceKind

_WEEKDAYS = {
    "lunes": 0,
    "martes": 1,
    "miercoles": 2,
    "jueves": 3,
    "viernes": 4,
    "sabado": 5,
    "domingo": 6,
}

_MONTHS = {
    "enero": 1,
    "febrero": 2,
    "marzo": 3,
    "abril": 4,
    "mayo": 5,
    "junio": 6,
    "julio": 7,
    "agosto": 8,
    "septiembre": 9,
    "octubre": 10,
    "noviembre": 11,
    "diciembre": 12,
}

_AM_MARKERS = frozenset({"manana", "madrugada", "am"})
_PM_MARKERS = frozenset({"tarde", "noche", "pm"})

_UNIT_SECONDS = {
    "minuto": 60,
    "minutos": 60,
    "min": 60,
    "hora": 3600,
    "horas": 3600,
    "dia": 86400,
    "dias": 86400,
    "semana": 604800,
    "semanas": 604800,
}

# Muletillas que no forman parte del contenido del recordatorio.
_FILLERS = frozenset(
    {"que", "porfa", "porfis", "mejor", "entonces", "porfavor", "porfas"}
)
_EDGE_PUNCTUATION = ".,;:!?¡¿()\"'«»"


class ParseIssue(str, enum.Enum):
    NEEDS_CONTENT = "needs_content"
    NEEDS_DATE = "needs_date"
    NEEDS_TIME = "needs_time"
    NEEDS_MERIDIEM = "needs_meridiem"


class ParsedReminder(BaseModel):
    """Resultado sintáctico. El contenido jamás aparece en el repr."""

    model_config = ConfigDict(frozen=True)

    content: str | None = None
    date_local: date | None = None
    date_explicit: bool = False
    time_local: time | None = None
    pending_hour: int | None = None  # 1..12 esperando meridiano
    pending_minute: int = Field(default=0, ge=0, le=59)
    meridiem: Literal["am", "pm"] | None = None
    delta_seconds: int | None = None  # "en 2 horas" (one-shot relativo)
    recurrence_kind: RecurrenceKind | None = None
    days_of_week: tuple[int, ...] = ()
    day_of_month: int | None = None
    interval_seconds: int | None = None
    issues: tuple[ParseIssue, ...] = ()

    def __repr__(self) -> str:  # sin contenido
        return (
            f"ParsedReminder(issues={[i.value for i in self.issues]!r}, "
            f"recurrence={self.recurrence_kind})"
        )

    def __str__(self) -> str:
        return self.__repr__()


def _normalize_token(token: str) -> str:
    decomposed = unicodedata.normalize("NFKD", token)
    stripped = "".join(c for c in decomposed if not unicodedata.combining(c))
    return stripped.casefold()


def normalize_token_text(text: str) -> str:
    """Texto normalizado por tokens (sin acentos, casefold, sin puntuación
    de borde). Para intérpretes deterministas de confirmación."""
    _, norm = _tokenize(text)
    return " ".join(norm)


def _tokenize(text: str) -> tuple[list[str], list[str]]:
    """(tokens originales limpios de puntuación de borde, normalizados)."""
    original: list[str] = []
    for raw in unicodedata.normalize("NFC", text).split():
        cleaned = raw.strip(_EDGE_PUNCTUATION)
        if cleaned:
            original.append(cleaned)
    return original, [_normalize_token(token) for token in original]


def _next_weekday(today: date, weekday: int) -> date:
    # Para un recordatorio one-shot, "el lunes" nombra el PRÓXIMO lunes: si
    # hoy ya es ese día, se refiere al de la semana siguiente (nunca hoy).
    # "hoy" se maneja aparte; las recurrencias "cada lunes" no usan esto.
    ahead = (weekday - today.weekday()) % 7
    if ahead == 0:
        ahead = 7
    return today + timedelta(days=ahead)


def _weekday_of(token: str) -> int | None:
    """lunes..domingo, aceptando plurales (sábados); lunes/martes/etc. son
    invariantes en plural."""
    if token in _WEEKDAYS:
        return _WEEKDAYS[token]
    if token.endswith("s") and token[:-1] in _WEEKDAYS:
        return _WEEKDAYS[token[:-1]]
    return None


def _is_int(token: str) -> bool:
    return token.isdigit()


def _parse_clock(token: str) -> tuple[int, int] | None:
    """"8" → (8, 0); "8:30" → (8, 30). None si no es una hora válida."""
    if _is_int(token):
        hour = int(token)
        return (hour, 0) if hour <= 23 else None
    if ":" in token:
        parts = token.split(":")
        if len(parts) == 2 and all(_is_int(p) for p in parts):
            hour, minute = int(parts[0]), int(parts[1])
            if hour <= 23 and minute <= 59:
                return hour, minute
    return None


class _Scan:
    """Estado del barrido: tokens y marcas de consumo."""

    def __init__(self, text: str) -> None:
        self.original, self.norm = _tokenize(text)
        self.used = [False] * len(self.norm)

    def free(self, index: int) -> bool:
        return 0 <= index < len(self.norm) and not self.used[index]

    def take(self, *indexes: int) -> None:
        for index in indexes:
            self.used[index] = True

    def content_tokens(self) -> list[str]:
        return [
            self.original[i]
            for i in range(len(self.norm))
            if not self.used[i] and self.norm[i] not in _FILLERS
        ]


def _extract_recurrence(scan: _Scan, fields: dict) -> None:
    norm = scan.norm
    for i, token in enumerate(norm):
        if scan.used[i]:
            continue
        # "todos los dias" / "todos los lunes"
        if token == "todos" and scan.free(i + 1) and norm[i + 1] == "los":
            if scan.free(i + 2) and norm[i + 2] in ("dias", "días"):
                fields["recurrence_kind"] = RecurrenceKind.DAILY
                scan.take(i, i + 1, i + 2)
                return
            weekday = (
                _weekday_of(norm[i + 2]) if scan.free(i + 2) else None
            )
            if weekday is not None:
                fields["recurrence_kind"] = RecurrenceKind.WEEKLY
                fields["days_of_week"] = (weekday,)
                scan.take(i, i + 1, i + 2)
                return
        if token in ("diario", "diariamente"):
            fields["recurrence_kind"] = RecurrenceKind.DAILY
            scan.take(i)
            return
        if token == "cada" and scan.free(i + 1):
            after = norm[i + 1]
            if after in ("dia", "dias"):
                fields["recurrence_kind"] = RecurrenceKind.DAILY
                scan.take(i, i + 1)
                return
            if after == "semana":
                fields["recurrence_kind"] = RecurrenceKind.WEEKLY
                scan.take(i, i + 1)
                return
            if after == "mes":
                fields["recurrence_kind"] = RecurrenceKind.MONTHLY
                scan.take(i, i + 1)
                # "cada mes el (dia)? N"
                j = i + 2
                if scan.free(j) and norm[j] == "el":
                    k = j + 1
                    if scan.free(k) and norm[k] == "dia":
                        k += 1
                    if scan.free(k) and _is_int(norm[k]):
                        day = int(norm[k])
                        if 1 <= day <= 31:
                            fields["day_of_month"] = day
                            scan.take(*range(j, k + 1))
                return
            first_day = _weekday_of(after)
            if first_day is not None:
                days = [first_day]
                scan.take(i, i + 1)
                j = i + 2
                while (
                    scan.free(j)
                    and norm[j] == "y"
                    and scan.free(j + 1)
                    and _weekday_of(norm[j + 1]) is not None
                ):
                    next_day = _weekday_of(norm[j + 1])
                    assert next_day is not None
                    days.append(next_day)
                    scan.take(j, j + 1)
                    j += 2
                fields["recurrence_kind"] = RecurrenceKind.WEEKLY
                fields["days_of_week"] = tuple(sorted(set(days)))
                return
            if _is_int(after) and scan.free(i + 2):
                unit = norm[i + 2]
                if unit in _UNIT_SECONDS:
                    fields["recurrence_kind"] = RecurrenceKind.INTERVAL
                    fields["interval_seconds"] = (
                        int(after) * _UNIT_SECONDS[unit]
                    )
                    scan.take(i, i + 1, i + 2)
                    return


def _extract_delta(scan: _Scan, fields: dict) -> None:
    norm = scan.norm
    for i, token in enumerate(norm):
        if scan.used[i] or token != "en":
            continue
        if (
            scan.free(i + 1)
            and _is_int(norm[i + 1])
            and scan.free(i + 2)
            and norm[i + 2] in _UNIT_SECONDS
        ):
            fields["delta_seconds"] = int(norm[i + 1]) * _UNIT_SECONDS[
                norm[i + 2]
            ]
            scan.take(i, i + 1, i + 2)
            return


def _extract_date(scan: _Scan, fields: dict, today: date) -> None:
    norm = scan.norm
    for i, token in enumerate(norm):
        if scan.used[i]:
            continue
        if token == "pasado" and scan.free(i + 1) and norm[i + 1] == "manana":
            fields["date_local"] = today + timedelta(days=2)
            fields["date_explicit"] = True
            scan.take(i, i + 1)
            return
        if token == "manana":
            # "de la manana" es meridiano, no fecha.
            if i >= 2 and norm[i - 1] == "la" and norm[i - 2] == "de":
                continue
            fields["date_local"] = today + timedelta(days=1)
            fields["date_explicit"] = True
            scan.take(i)
            return
        if token == "hoy":
            fields["date_local"] = today
            fields["date_explicit"] = True
            scan.take(i)
            return
        if token in _WEEKDAYS:
            fields["date_local"] = _next_weekday(today, _WEEKDAYS[token])
            fields["date_explicit"] = True
            scan.take(i)
            if i > 0 and scan.free(i - 1) and norm[i - 1] == "el":
                scan.take(i - 1)
            return
        # "el 15 de marzo (de 2026)?"
        if (
            token == "el"
            and scan.free(i + 1)
            and _is_int(norm[i + 1])
            and scan.free(i + 2)
            and norm[i + 2] == "de"
            and scan.free(i + 3)
            and norm[i + 3] in _MONTHS
        ):
            day, month = int(norm[i + 1]), _MONTHS[norm[i + 3]]
            year = today.year
            consumed = [i, i + 1, i + 2, i + 3]
            if (
                scan.free(i + 4)
                and norm[i + 4] == "de"
                and scan.free(i + 5)
                and _is_int(norm[i + 5])
                and len(norm[i + 5]) == 4
            ):
                year = int(norm[i + 5])
                consumed.extend([i + 4, i + 5])
            try:
                candidate = date(year, month, day)
            except ValueError:
                continue
            if candidate < today and year == today.year and len(consumed) == 4:
                candidate = date(year + 1, month, day)
            fields["date_local"] = candidate
            fields["date_explicit"] = True
            scan.take(*consumed)
            return
        # "15/03" o "15/03/2026"
        if "/" in token and not scan.used[i]:
            parts = token.split("/")
            if len(parts) in (2, 3) and all(_is_int(p) for p in parts):
                day, month = int(parts[0]), int(parts[1])
                year = int(parts[2]) if len(parts) == 3 else today.year
                if year < 100:
                    year += 2000
                try:
                    candidate = date(year, month, day)
                except ValueError:
                    continue
                if candidate < today and len(parts) == 2:
                    candidate = date(year + 1, month, day)
                fields["date_local"] = candidate
                fields["date_explicit"] = True
                scan.take(i)
                return


def _extract_time(scan: _Scan, fields: dict) -> None:
    norm = scan.norm
    for i, token in enumerate(norm):
        if scan.used[i]:
            continue
        if token in ("mediodia", "mediodía"):
            fields["time_local"] = time(12, 0)
            scan.take(i)
            break
        if token == "medianoche":
            fields["time_local"] = time(0, 0)
            scan.take(i)
            break
        # "a las 8", "a la 1", "las 8:30"
        clock_index: int | None = None
        if token == "a" and scan.free(i + 1) and norm[i + 1] in ("las", "la"):
            if scan.free(i + 2) and _parse_clock(norm[i + 2]) is not None:
                clock_index = i + 2
                scan.take(i, i + 1)
        elif token in ("las", "la") and scan.free(i + 1):
            if _parse_clock(norm[i + 1]) is not None:
                clock_index = i + 1
                scan.take(i)
        if clock_index is None:
            continue
        parsed = _parse_clock(norm[clock_index])
        assert parsed is not None
        hour, minute = parsed
        scan.take(clock_index)
        # "y media" / "y cuarto" / "y NN"
        j = clock_index + 1
        if scan.free(j) and norm[j] == "y" and scan.free(j + 1):
            extra = norm[j + 1]
            if extra == "media":
                minute = 30
                scan.take(j, j + 1)
            elif extra == "cuarto":
                minute = 15
                scan.take(j, j + 1)
            elif _is_int(extra) and int(extra) <= 59:
                minute = int(extra)
                scan.take(j, j + 1)
        if hour == 0 or hour >= 13:
            fields["time_local"] = time(hour, minute)
        else:
            fields["pending_hour"] = hour
            fields["pending_minute"] = minute
        break
    _extract_meridiem(scan, fields)


def _extract_meridiem(scan: _Scan, fields: dict) -> None:
    norm = scan.norm
    for i, token in enumerate(norm):
        if scan.used[i]:
            continue
        # "de la manana/tarde/noche", "de la madrugada"
        if (
            token == "de"
            and scan.free(i + 1)
            and norm[i + 1] == "la"
            and scan.free(i + 2)
            and norm[i + 2] in (_AM_MARKERS | _PM_MARKERS)
        ):
            fields["meridiem"] = "am" if norm[i + 2] in _AM_MARKERS else "pm"
            scan.take(i, i + 1, i + 2)
            return
        if token in ("am", "pm"):
            fields["meridiem"] = token
            scan.take(i)
            return


def _apply_meridiem(fields: dict) -> None:
    hour = fields.get("pending_hour")
    meridiem = fields.get("meridiem")
    if hour is None or meridiem is None:
        return
    minute = fields.get("pending_minute", 0)
    if meridiem == "am":
        resolved = 0 if hour == 12 else hour
    else:
        resolved = hour if hour == 12 else hour + 12
    fields["time_local"] = time(resolved, minute)
    fields["pending_hour"] = None
    fields["pending_minute"] = 0


def _assemble(fields: dict, content: str | None, today: date) -> ParsedReminder:
    _apply_meridiem(fields)
    issues: list[ParseIssue] = []
    if not content:
        issues.append(ParseIssue.NEEDS_CONTENT)

    kind = fields.get("recurrence_kind")
    if kind is RecurrenceKind.WEEKLY and not fields.get("days_of_week"):
        # "cada semana" hereda el día de una fecha dada; sin ella, pregunta.
        explicit_date = fields.get("date_local")
        if explicit_date is not None:
            fields["days_of_week"] = (explicit_date.weekday(),)
        else:
            issues.append(ParseIssue.NEEDS_DATE)
    if kind is RecurrenceKind.MONTHLY and fields.get("day_of_month") is None:
        explicit_date = fields.get("date_local")
        if explicit_date is not None:
            fields["day_of_month"] = explicit_date.day
        else:
            issues.append(ParseIssue.NEEDS_DATE)

    needs_clock = kind in (
        RecurrenceKind.DAILY,
        RecurrenceKind.WEEKLY,
        RecurrenceKind.MONTHLY,
    ) or (kind is None and fields.get("delta_seconds") is None)
    if needs_clock:
        if fields.get("pending_hour") is not None:
            issues.append(ParseIssue.NEEDS_MERIDIEM)
        elif fields.get("time_local") is None:
            issues.append(ParseIssue.NEEDS_TIME)

    if kind is None and fields.get("delta_seconds") is None:
        # One-shot absoluto: convención determinista, sin fecha = HOY.
        if fields.get("date_local") is None:
            fields["date_local"] = today
            fields["date_explicit"] = False

    return ParsedReminder(content=content, issues=tuple(issues), **fields)


_FIELD_NAMES = (
    "date_local",
    "date_explicit",
    "time_local",
    "pending_hour",
    "pending_minute",
    "meridiem",
    "delta_seconds",
    "recurrence_kind",
    "days_of_week",
    "day_of_month",
    "interval_seconds",
)


def parse(text: str, *, today: date) -> ParsedReminder:
    """Analiza el asunto completo de un recordatorio."""
    scan = _Scan(text)
    fields: dict = {}
    _extract_recurrence(scan, fields)
    _extract_delta(scan, fields)
    _extract_date(scan, fields, today)
    _extract_time(scan, fields)
    content = " ".join(scan.content_tokens()).strip() or None
    return _assemble(fields, content, today)


def merge(previous: ParsedReminder, text: str, *, today: date) -> ParsedReminder:
    """Fusiona una respuesta del usuario ("a las 8", "de la mañana", "mejor el
    viernes") con la propuesta previa. Los campos nuevos pisan a los
    anteriores; el contenido original se conserva."""
    fragment = parse(text, today=today)
    fields: dict = {}
    for name in _FIELD_NAMES:
        fields[name] = getattr(previous, name)
    fragment_fields = {
        "date_local": fragment.date_local if fragment.date_explicit else None,
        "date_explicit": fragment.date_explicit or None,
        "time_local": fragment.time_local,
        "pending_hour": fragment.pending_hour,
        "meridiem": fragment.meridiem,
        "delta_seconds": fragment.delta_seconds,
        "recurrence_kind": fragment.recurrence_kind,
        "days_of_week": fragment.days_of_week or None,
        "day_of_month": fragment.day_of_month,
        "interval_seconds": fragment.interval_seconds,
    }
    for name, value in fragment_fields.items():
        if value:
            fields[name] = value
    if fragment.pending_hour is not None:
        fields["pending_minute"] = fragment.pending_minute
        fields["time_local"] = None  # una hora nueva reabre el meridiano
    if fragment.time_local is not None:
        fields["pending_hour"] = None
        fields["pending_minute"] = 0
    fields["date_explicit"] = bool(fields.get("date_explicit"))
    content = previous.content or fragment.content
    return _assemble(fields, content, today)
