"""Pruebas del cálculo determinista de ocurrencias: zona IANA por
ocurrencia, políticas de calendario explícitas, DST, until y fast_forward
acotado. Sin reloj real: todos los instantes son fijos."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from asuna.core.reminders.models import (
    MonthlyPolicy,
    Recurrence,
    RecurrenceKind,
)
from asuna.core.reminders.recurrence import (
    WallClockIssue,
    classify_wall_time,
    fast_forward,
    next_occurrence,
    wall_to_utc_policy,
    wall_to_utc_strict,
)

CDMX = ZoneInfo("America/Mexico_City")
# CDMX no tiene DST desde 2022; los bordes DST se prueban con una zona que
# sí lo conserva (la zona de ASUNA es configurable y el diseño lo cubre).
MADRID = ZoneInfo("Europe/Madrid")

UTC = timezone.utc


def utc(y: int, mo: int, d: int, h: int = 0, mi: int = 0) -> datetime:
    return datetime(y, mo, d, h, mi, tzinfo=UTC)


class TestWallClock:
    def test_cdmx_normal_time_has_no_issue(self) -> None:
        naive = datetime(2026, 7, 22, 8, 0)
        assert classify_wall_time(naive, CDMX) is None
        moment, issue = wall_to_utc_strict(naive, CDMX)
        assert issue is None
        # CDMX es UTC-6 fijo desde 2022.
        assert moment == utc(2026, 7, 22, 14, 0)

    def test_nonexistent_spring_forward_detected(self) -> None:
        # Madrid 2026: el 29 de marzo las 02:30 no existe (salto 02→03).
        naive = datetime(2026, 3, 29, 2, 30)
        assert classify_wall_time(naive, MADRID) is WallClockIssue.NONEXISTENT
        moment, issue = wall_to_utc_strict(naive, MADRID)
        assert moment is None
        assert issue is WallClockIssue.NONEXISTENT

    def test_ambiguous_fall_back_detected(self) -> None:
        # Madrid 2026: el 25 de octubre las 02:30 ocurre dos veces.
        naive = datetime(2026, 10, 25, 2, 30)
        assert classify_wall_time(naive, MADRID) is WallClockIssue.AMBIGUOUS
        moment, issue = wall_to_utc_strict(naive, MADRID)
        assert moment is None
        assert issue is WallClockIssue.AMBIGUOUS

    def test_policy_nonexistent_moves_to_next_valid_instant(self) -> None:
        # Política determinista confirmada: siguiente instante válido.
        naive = datetime(2026, 3, 29, 2, 30)
        moment = wall_to_utc_policy(naive, MADRID)
        local = moment.astimezone(MADRID)
        assert local.hour == 3 and local.minute == 0  # 03:00, no 03:30

    def test_policy_ambiguous_takes_first_occurrence(self) -> None:
        naive = datetime(2026, 10, 25, 2, 30)
        moment = wall_to_utc_policy(naive, MADRID)
        # fold=0: primera aparición (todavía en horario de verano, UTC+2).
        assert moment == datetime(2026, 10, 25, 0, 30, tzinfo=UTC)


class TestNextOccurrence:
    def test_once_has_no_next(self) -> None:
        rec = Recurrence(kind=RecurrenceKind.ONCE)
        assert next_occurrence(rec, utc(2026, 7, 22), CDMX) is None

    def test_daily_today_or_tomorrow(self) -> None:
        rec = Recurrence(kind=RecurrenceKind.DAILY, time_local="08:00")
        # after = 07:00 local (13:00 UTC) → hoy a las 08:00 local.
        after = utc(2026, 7, 22, 13, 0)
        assert next_occurrence(rec, after, CDMX) == utc(2026, 7, 22, 14, 0)
        # after = 09:00 local → mañana.
        after = utc(2026, 7, 22, 15, 0)
        assert next_occurrence(rec, after, CDMX) == utc(2026, 7, 23, 14, 0)

    def test_weekly_specific_days(self) -> None:
        rec = Recurrence(
            kind=RecurrenceKind.WEEKLY,
            time_local="20:00",
            days_of_week=(0, 3),  # lunes y jueves
        )
        # Miércoles 22 de julio de 2026 → jueves 23 a las 20:00 CDMX.
        after = utc(2026, 7, 22, 12, 0)
        moment = next_occurrence(rec, after, CDMX)
        assert moment == utc(2026, 7, 24, 2, 0)  # jueves 20:00 = 02:00 UTC+1d
        local = moment.astimezone(CDMX)
        assert local.weekday() == 3 and local.hour == 20

    def test_monthly_clamp_to_last_day(self) -> None:
        rec = Recurrence(
            kind=RecurrenceKind.MONTHLY,
            time_local="09:00",
            day_of_month=31,
            monthly_policy=MonthlyPolicy.CLAMP_LAST_DAY,
        )
        # Tras el 31 de enero de 2026 → 28 de febrero (clamp).
        after = utc(2026, 1, 31, 16, 0)
        moment = next_occurrence(rec, after, CDMX)
        local = moment.astimezone(CDMX)
        assert (local.month, local.day, local.hour) == (2, 28, 9)

    def test_monthly_skip_month(self) -> None:
        rec = Recurrence(
            kind=RecurrenceKind.MONTHLY,
            time_local="09:00",
            day_of_month=31,
            monthly_policy=MonthlyPolicy.SKIP_MONTH,
        )
        # Tras el 31 de enero → febrero se OMITE → 31 de marzo.
        after = utc(2026, 1, 31, 16, 0)
        moment = next_occurrence(rec, after, CDMX)
        local = moment.astimezone(CDMX)
        assert (local.month, local.day) == (3, 31)

    def test_interval_simple(self) -> None:
        rec = Recurrence(kind=RecurrenceKind.INTERVAL, interval_seconds=3600)
        after = utc(2026, 7, 22, 12, 0)
        assert next_occurrence(rec, after, CDMX) == utc(2026, 7, 22, 13, 0)

    def test_until_exhausts_the_series(self) -> None:
        rec = Recurrence(
            kind=RecurrenceKind.DAILY,
            time_local="08:00",
            until_utc=utc(2026, 7, 23, 0, 0),
        )
        after = utc(2026, 7, 22, 15, 0)  # la siguiente sería el 23 a las 14 UTC
        assert next_occurrence(rec, after, CDMX) is None

    def test_daily_over_dst_gap_applies_policy(self) -> None:
        # Serie diaria a las 02:30 en Madrid: el 29 de marzo no existe y se
        # recorre al siguiente instante válido (03:00 local).
        rec = Recurrence(kind=RecurrenceKind.DAILY, time_local="02:30")
        after = datetime(2026, 3, 28, 2, 0, tzinfo=MADRID).astimezone(UTC)
        first = next_occurrence(rec, after, MADRID)
        assert first.astimezone(MADRID).hour == 2  # 28 de marzo normal
        second = next_occurrence(rec, first, MADRID)
        local = second.astimezone(MADRID)
        assert (local.day, local.hour, local.minute) == (29, 3, 0)


class TestFastForward:
    def test_single_due_occurrence_no_skips(self) -> None:
        rec = Recurrence(kind=RecurrenceKind.DAILY, time_local="08:00")
        due = utc(2026, 7, 22, 14, 0)
        now = due + timedelta(hours=2)
        deliver, following, skipped = fast_forward(rec, due, now, CDMX)
        assert deliver == due
        assert skipped == 0
        assert following == utc(2026, 7, 23, 14, 0)

    def test_months_off_delivers_most_recent_and_aggregates(self) -> None:
        # Decisión 7: apagada durante ~60 días → una sola entrega (la más
        # reciente) y el resto agregado, sin miles de filas.
        rec = Recurrence(kind=RecurrenceKind.DAILY, time_local="08:00")
        due = utc(2026, 5, 1, 14, 0)
        now = utc(2026, 6, 30, 20, 0)
        deliver, following, skipped = fast_forward(rec, due, now, CDMX)
        assert deliver == utc(2026, 6, 30, 14, 0)  # la más reciente vencida
        assert skipped == 60  # 2 de mayo .. 30 de junio, agregadas
        assert following == utc(2026, 7, 1, 14, 0)

    def test_interval_is_arithmetic_not_iterative(self) -> None:
        # Un año apagada con intervalo de 60 s: O(1), sin iterar 500k veces.
        rec = Recurrence(kind=RecurrenceKind.INTERVAL, interval_seconds=60)
        due = utc(2025, 7, 22, 0, 0)
        now = utc(2026, 7, 22, 0, 0)
        deliver, following, skipped = fast_forward(rec, due, now, CDMX)
        assert deliver == now  # cae exactamente en la malla
        assert following == now + timedelta(seconds=60)
        assert skipped == 525_600  # agregado, no filas

    def test_until_expired_while_off(self) -> None:
        rec = Recurrence(
            kind=RecurrenceKind.DAILY,
            time_local="08:00",
            until_utc=utc(2026, 7, 24, 0, 0),
        )
        due = utc(2026, 7, 22, 14, 0)
        now = utc(2026, 8, 1, 0, 0)
        deliver, following, skipped = fast_forward(rec, due, now, CDMX)
        assert deliver == utc(2026, 7, 23, 14, 0)  # última dentro de until
        assert following is None  # la serie terminó
        assert skipped == 1

    def test_future_due_is_rejected(self) -> None:
        rec = Recurrence(kind=RecurrenceKind.DAILY, time_local="08:00")
        with pytest.raises(ValueError):
            fast_forward(
                rec, utc(2026, 7, 25), utc(2026, 7, 22), CDMX
            )
