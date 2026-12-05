"""Bounded iCalendar expansion, without fetching URLs or trusting event text.

VEVENT daily/weekly/monthly/yearly recurrence, RDATE/EXDATE and individual
RECURRENCE-ID overrides are supported. Unsupported constructs reject the new
snapshot, so an incomplete import never silently replaces a good cache.
"""
from __future__ import annotations

from copy import deepcopy
from datetime import date, datetime, time, timedelta, timezone
import time as monotonic_time
from zoneinfo import ZoneInfo

from asuna.agenda.models import AgendaError, AgendaEvent
from asuna.config.agenda import AgendaSettings


def _text(value, limit):
    return " ".join(str(value or "").split())[:limit]


def _properties(component, name):
    value = component.get(name)
    return [] if value is None else value if isinstance(value, list) else [value]


def _date_value(prop):
    if prop is None or isinstance(prop, list) or not isinstance(getattr(prop, "dt", None), date):
        raise AgendaError("format")
    value = prop.dt
    if isinstance(value, datetime) and value.tzinfo is None and prop.params.get("TZID"):
        raise AgendaError("unsupported")  # Unknown explicit zone must not become local time.
    return value


def _aware(value, zone):
    if isinstance(value, datetime):
        return value.replace(tzinfo=zone) if value.tzinfo is None else value
    return datetime.combine(value, time.min, zone)


def _key(value, all_day):
    if all_day:
        return (value.date() if isinstance(value, datetime) else value).isoformat()
    return value.astimezone(timezone.utc).isoformat()


def parse_calendar(raw: bytes, *, window_start: date, window_end: date,
                   timezone_name: str, settings: AgendaSettings) -> tuple[AgendaEvent, ...]:
    if len(raw) > settings.max_bytes:
        raise AgendaError("limit")
    try:
        from icalendar import Calendar
        from dateutil.rrule import rrulestr
        from dateutil.tz import datetime_exists
    except ImportError:
        raise AgendaError("dependency") from None
    deadline = monotonic_time.monotonic() + settings.parse_timeout_seconds

    def check():
        if monotonic_time.monotonic() >= deadline:
            raise AgendaError("limit")

    try:
        zone = ZoneInfo(timezone_name)
        lower, upper = _aware(window_start, zone), _aware(window_end, zone)
        if not lower < upper or (window_end - window_start).days > 400:
            raise AgendaError("limit")
        if raw.count(b"\n") > 50000 or raw.upper().count(b"BEGIN:") > settings.max_components * 3:
            raise AgendaError("limit")
        # This also protects timezone expansion inside the parser itself.
        unfolded = raw.upper().replace(b"\r\n ", b"").replace(b"\r\n\t", b"").replace(b"\n ", b"").replace(b"\n\t", b"")
        if any(f"FREQ={freq}".encode() in unfolded for freq in ("SECONDLY", "MINUTELY", "HOURLY")):
            raise AgendaError("unsupported")
        calendar = Calendar.from_ical(raw)
        if calendar.name != "VCALENDAR":
            raise AgendaError("format")
        if str(calendar.get("METHOD", "")).upper() == "CANCEL":
            return ()
        components = calendar.walk()
        if len(components) > settings.max_components * 3 or any(c.errors for c in components):
            raise AgendaError("format")
        events = [c for c in components if c.name in ("VEVENT", "VTODO")]
        if len(events) > settings.max_components:
            raise AgendaError("limit")
        groups = {}
        for position, event in enumerate(events):
            check()
            uid = str(event.get("UID", ""))
            if not uid or len(uid) > 1024:
                raise AgendaError("format")
            rid = event.get("RECURRENCE-ID")
            if rid is not None and rid.params.get("RANGE"):
                raise AgendaError("unsupported")
            original = _date_value(rid) if rid is not None else None
            rid_key = None if original is None else _key(_aware(original, zone), not isinstance(original, datetime))
            sequence = int(event.get("SEQUENCE", 0))
            stamp = event.get("DTSTAMP")
            updated = _aware(_date_value(stamp), zone).timestamp() if stamp is not None else 0
            # SEQUENCE/DTSTAMP select the latest publication. Last duplicate wins an exact tie.
            priority = sequence, updated, position
            previous = groups.setdefault(uid, {}).get(rid_key)
            if previous is None or priority > previous[0]:
                groups[uid][rid_key] = priority, event

        expanded = {}
        steps = 0

        def add(event, start, end, all_day, uid, occurrence):
            check()
            if str(event.get("STATUS", "")).upper() == "CANCELLED":
                return
            if end < start:
                raise AgendaError("format")
            if (start < upper and end > lower) or (start == end and lower <= start < upper):
                expanded[(uid, occurrence)] = AgendaEvent(uid=uid, occurrence=occurrence,
                    title=_text(event.get("SUMMARY"), 240) or "Fecha publicada",
                    description=_text(event.get("DESCRIPTION"), 2000), location=_text(event.get("LOCATION"), 240),
                    starts_at=start, ends_at=end, all_day=all_day,
                    kind="published_due" if event.name == "VTODO" else "event")
                if len(expanded) > settings.max_events:
                    raise AgendaError("limit")

        def schedule(event):
            todo = event.name == "VTODO"
            if todo and any(event.get(name) is not None for name in ("RRULE", "RDATE", "RECURRENCE-ID")):
                raise AgendaError("unsupported")
            prop = event.get("DUE") if todo else event.get("DTSTART")
            if prop is None and todo:
                return None  # A task with no published due date is not an agenda date.
            raw_start = _date_value(prop)
            all_day = not isinstance(raw_start, datetime)
            start = _aware(raw_start, zone)
            raw_end = event.get("DTEND") if not todo else None
            duration = event.get("DURATION") if not todo else None
            if raw_end is not None and duration is not None:
                raise AgendaError("format")
            if raw_end is not None:
                value = _date_value(raw_end)
                if isinstance(value, datetime) == all_day:
                    raise AgendaError("format")
                end = _aware(value, zone)
            elif duration is not None:
                if not isinstance(duration.dt, timedelta):
                    raise AgendaError("format")
                end = start + duration.dt
            else:
                end = start + (timedelta(days=1) if all_day else timedelta())
            if end < start or end - start > timedelta(days=366):
                raise AgendaError("limit")
            return start, end, all_day

        for uid, publications in groups.items():
            check()
            master = publications.get(None)
            overrides = {key: value[1] for key, value in publications.items() if key is not None}
            if master is not None:
                event = master[1]
                if str(event.get("STATUS", "")).upper() == "CANCELLED":
                    continue
                span = schedule(event)
                if span is None:
                    continue
                start, end, all_day = span
                duration = end - start
                exclusions = set()
                for prop in _properties(event, "EXDATE"):
                    for item in prop.dts:
                        value = _date_value(item)
                        if isinstance(value, datetime) == all_day:
                            raise AgendaError("format")
                        exclusions.add(_key(_aware(value, zone), all_day))
                occurrences = {_key(start, all_day): (start, end)}
                rules = _properties(event, "RRULE")
                if len(rules) > 1 or event.get("EXRULE") is not None:
                    raise AgendaError("unsupported")
                for original_rule in rules:
                    rule = deepcopy(original_rule)
                    if str(rule.get("FREQ", [""])[0]).upper() not in ("DAILY", "WEEKLY", "MONTHLY", "YEARLY"):
                        raise AgendaError("unsupported")
                    if len(rule.to_ical()) > 4096:
                        raise AgendaError("limit")
                    count = rule.pop("COUNT", None)
                    count = int(count[0]) if count is not None else None
                    if count is not None and count < 1:
                        raise AgendaError("format")
                    bound = upper.astimezone(timezone.utc)
                    until = rule.get("UNTIL")
                    if until:
                        last = until[0]
                        if not isinstance(last, datetime):
                            last = _aware(last, zone) + timedelta(days=1, microseconds=-1)
                        bound = min(bound, _aware(last, zone).astimezone(timezone.utc))
                    # Enforce a finite horizon inside dateutil itself, even for an
                    # impossible BYMONTHDAY combination that yields no dates.
                    rule["UNTIL"] = [bound]
                    rule_count = 0
                    for occurrence in rrulestr(rule.to_ical().decode("ascii"), dtstart=start):
                        steps += 1
                        check()
                        if steps > settings.max_recurrence_steps:
                            raise AgendaError("limit")
                        if not datetime_exists(occurrence):
                            continue
                        rule_count += 1
                        if count is not None and rule_count > count:
                            break
                        if occurrence >= upper:
                            break
                        if occurrence + duration >= lower:
                            occurrences[_key(occurrence, all_day)] = occurrence, occurrence + duration
                for prop in _properties(event, "RDATE"):
                    for item in prop.dts:
                        if isinstance(item.dt, tuple):
                            raise AgendaError("unsupported")  # PERIOD requires per-instance durations.
                        value = _date_value(item)
                        if isinstance(value, datetime) == all_day:
                            raise AgendaError("format")
                        occurrence = _aware(value, zone)
                        occurrences[_key(occurrence, all_day)] = occurrence, occurrence + duration
                for key, (occurrence, finish) in occurrences.items():
                    if key not in exclusions and key not in overrides:
                        add(event, occurrence, finish, all_day, uid, key)
            for key, override in overrides.items():
                if str(override.get("STATUS", "")).upper() == "CANCELLED":
                    continue
                if override.get("RRULE") is not None or override.get("RDATE") is not None:
                    raise AgendaError("unsupported")
                span = schedule(override)
                if span is not None:
                    add(override, *span, uid, key)
        check()
        return tuple(sorted(expanded.values(), key=lambda e: (e.starts_at, e.uid, e.occurrence)))
    except AgendaError:
        raise
    except (ValueError, TypeError, AttributeError, KeyError, OverflowError, UnicodeError, RecursionError):
        raise AgendaError("format") from None
