"""Cálculo determinista de ocurrencias (Bloque 3B).

Funciones puras: hora de pared local + zona IANA → instante UTC. Cada
ocurrencia se convierte por separado con ZoneInfo (decisión 1 del usuario:
jamás offsets fijos como -06:00).

Políticas deterministas de calendario (decisión 8, siempre visibles en la
confirmación, nunca aplicadas en silencio):
- Hora local INEXISTENTE (hueco DST) en una ocurrencia recurrente: se
  recorre al siguiente instante local válido.
- Hora local AMBIGUA (repetida al terminar DST): primera aparición
  (fold=0).
- Mensual con día 29–31 en mes corto: `clamp_last_day` (se recorre al
  último día real) o `skip_month` (se omite el mes), elegida
  explícitamente.
En el MOMENTO DE CREAR, una hora inexistente o ambigua no se resuelve
sola: produce un issue y ASUNA pregunta (decisión 4).

Todos los algoritmos están acotados: jamás iteración indefinida.
"""

from __future__ import annotations

import calendar
import enum
from datetime import datetime, date, time, timedelta, timezone
from zoneinfo import ZoneInfo

from asuna.core.reminders.models import (
    MonthlyPolicy,
    Recurrence,
    RecurrenceKind,
    ReminderError,
)

# Cotas de los algoritmos (decisión 7: límites explícitos).
_GAP_SEARCH_MINUTES = 181  # los huecos DST reales miden 30-120 minutos
_STEP_CAP = 20_000  # ~54 años de ocurrencias diarias
_MONTH_CAP = 6_000  # 500 años de meses


class WallClockIssue(enum.Enum):
    NONEXISTENT = "dst_nonexistent"
    AMBIGUOUS = "dst_ambiguous"


class RecurrenceComputationError(ReminderError):
    """El cálculo excedió sus cotas (datos corruptos o regla inválida)."""


def classify_wall_time(naive_local: datetime, zone: ZoneInfo) -> WallClockIssue | None:
    """Detecta si una hora de pared local es inexistente o ambigua."""
    if naive_local.tzinfo is not None:
        raise ValueError("classify_wall_time requiere un datetime ingenuo")
    fold0 = naive_local.replace(tzinfo=zone, fold=0)
    fold1 = naive_local.replace(tzinfo=zone, fold=1)
    if fold0.utcoffset() != fold1.utcoffset():
        # PEP 495: offsets distintos por fold = hora repetida (ambigua)
        # o inexistente; se distinguen por el roundtrip.
        roundtrip = fold0.astimezone(timezone.utc).astimezone(zone)
        if roundtrip.replace(tzinfo=None) != naive_local:
            return WallClockIssue.NONEXISTENT
        return WallClockIssue.AMBIGUOUS
    return None


def wall_to_utc_strict(
    naive_local: datetime, zone: ZoneInfo
) -> tuple[datetime | None, WallClockIssue | None]:
    """Conversión para el MOMENTO DE CREAR: una hora inexistente o ambigua
    NO se resuelve sola; se devuelve el issue para preguntar al usuario."""
    issue = classify_wall_time(naive_local, zone)
    if issue is not None:
        return None, issue
    return naive_local.replace(tzinfo=zone).astimezone(timezone.utc), None


def wall_to_utc_policy(naive_local: datetime, zone: ZoneInfo) -> datetime:
    """Conversión para OCURRENCIAS RECURRENTES futuras, con las políticas
    deterministas confirmadas: inexistente → siguiente instante válido;
    ambigua → primera aparición (fold=0)."""
    issue = classify_wall_time(naive_local, zone)
    if issue is WallClockIssue.NONEXISTENT:
        candidate = naive_local
        for _ in range(_GAP_SEARCH_MINUTES):
            candidate += timedelta(minutes=1)
            if classify_wall_time(candidate, zone) is not WallClockIssue.NONEXISTENT:
                return candidate.replace(tzinfo=zone, fold=0).astimezone(
                    timezone.utc
                )
        raise RecurrenceComputationError(
            "No se encontró un instante local válido tras un hueco DST."
        )
    return naive_local.replace(tzinfo=zone, fold=0).astimezone(timezone.utc)


def _parse_time_local(value: str) -> time:
    hour, minute = value.split(":")
    return time(int(hour), int(minute))


def _last_day(year: int, month: int) -> int:
    return calendar.monthrange(year, month)[1]


def _monthly_date(
    year: int, month: int, day: int, policy: MonthlyPolicy
) -> date | None:
    last = _last_day(year, month)
    if day <= last:
        return date(year, month, day)
    if policy is MonthlyPolicy.CLAMP_LAST_DAY:
        return date(year, month, last)
    return None  # skip_month


def _add_months(year: int, month: int, count: int = 1) -> tuple[int, int]:
    index = year * 12 + (month - 1) + count
    return index // 12, index % 12 + 1


def next_occurrence(
    recurrence: Recurrence, after_utc: datetime, zone: ZoneInfo
) -> datetime | None:
    """Primera ocurrencia ESTRICTAMENTE posterior a `after_utc`. None si la
    serie no tiene más ocurrencias (once, o `until_utc` agotado)."""
    if after_utc.tzinfo is None:
        raise ValueError("after_utc debe tener zona horaria")
    candidate = _next_unbounded(recurrence, after_utc, zone)
    if candidate is None:
        return None
    if recurrence.until_utc is not None and candidate > recurrence.until_utc:
        return None
    return candidate


def _next_unbounded(
    recurrence: Recurrence, after_utc: datetime, zone: ZoneInfo
) -> datetime | None:
    kind = recurrence.kind
    if kind is RecurrenceKind.ONCE:
        return None
    if kind is RecurrenceKind.INTERVAL:
        assert recurrence.interval_seconds is not None
        return after_utc + timedelta(seconds=recurrence.interval_seconds)

    assert recurrence.time_local is not None
    at = _parse_time_local(recurrence.time_local)
    local_after = after_utc.astimezone(zone)

    if kind is RecurrenceKind.DAILY:
        day = local_after.date()
        for _ in range(4):  # hoy o mañana; margen por bordes DST
            moment = wall_to_utc_policy(datetime.combine(day, at), zone)
            if moment > after_utc:
                return moment
            day += timedelta(days=1)
        raise RecurrenceComputationError("daily no avanzó en 4 días.")

    if kind is RecurrenceKind.WEEKLY:
        day = local_after.date()
        for _ in range(9):  # a lo sumo una semana + bordes
            if day.weekday() in recurrence.days_of_week:
                moment = wall_to_utc_policy(datetime.combine(day, at), zone)
                if moment > after_utc:
                    return moment
            day += timedelta(days=1)
        raise RecurrenceComputationError("weekly no avanzó en 9 días.")

    assert kind is RecurrenceKind.MONTHLY
    assert recurrence.day_of_month is not None
    assert recurrence.monthly_policy is not None
    year, month = local_after.year, local_after.month
    for _ in range(_MONTH_CAP):
        target = _monthly_date(
            year, month, recurrence.day_of_month, recurrence.monthly_policy
        )
        if target is not None:
            moment = wall_to_utc_policy(datetime.combine(target, at), zone)
            if moment > after_utc:
                return moment
        year, month = _add_months(year, month)
    raise RecurrenceComputationError("monthly excedió la cota de meses.")


def fast_forward(
    recurrence: Recurrence,
    due_occurrence_utc: datetime,
    now_utc: datetime,
    zone: ZoneInfo,
) -> tuple[datetime, datetime | None, int]:
    """Tras un apagón (decisión 7): dado el vencimiento pendiente más
    antiguo, devuelve `(entregar, siguiente_futura, omitidas)`:

    - `entregar`: la ocurrencia vencida MÁS RECIENTE (la única que se
      notifica, marcada como atrasada);
    - `siguiente_futura`: primera ocurrencia > now (None si la serie se
      agotó por `until_utc`);
    - `omitidas`: cuántas ocurrencias vencidas anteriores se omiten; se
      registran AGREGADAS en un solo evento `missed_skipped`.

    Acotado siempre: interval se calcula aritméticamente (O(1)); el resto
    avanza bajo la cota de pasos. Un equipo apagado meses no genera miles
    de filas."""
    if due_occurrence_utc > now_utc:
        raise ValueError("fast_forward requiere un vencimiento ya ocurrido")
    horizon = now_utc
    if recurrence.until_utc is not None:
        horizon = min(horizon, recurrence.until_utc)

    if recurrence.kind is RecurrenceKind.INTERVAL:
        assert recurrence.interval_seconds is not None
        delta = timedelta(seconds=recurrence.interval_seconds)
        extra = int((horizon - due_occurrence_utc) // delta)
        deliver = due_occurrence_utc + extra * delta
        following: datetime | None = deliver + delta
        if (
            recurrence.until_utc is not None
            and following is not None
            and following > recurrence.until_utc
        ):
            following = None
        return deliver, following, extra

    deliver = due_occurrence_utc
    skipped = 0
    for _ in range(_STEP_CAP):
        following = next_occurrence(recurrence, deliver, zone)
        if following is None or following > now_utc:
            return deliver, following, skipped
        deliver = following
        skipped += 1
    raise RecurrenceComputationError(
        "fast_forward excedió la cota de pasos; revisa la regla almacenada."
    )
