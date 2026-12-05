"""Synthetic RFC5545 feeds → actual parser → encrypted repository; no accounts."""
import asyncio
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from test_daily_routine import db, CRYPTO
from asuna.agenda.models import AgendaError
from asuna.agenda.parser import parse_calendar
from asuna.agenda.service import AgendaService
from asuna.config.agenda import AgendaSettings
from asuna.storage.repos.agenda import AgendaRepo


NOW = datetime(2026, 9, 20, 16, tzinfo=timezone.utc)
SECRET_URL = "https://campus.example.edu/d2l/le/calendar/feed/user/PRIVATE-FEED-CANARY.ics"


def feed(*components):
    return ("BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//Synthetic calendar fixture//EN\r\n" +
        "\r\n".join(components) + "\r\nEND:VCALENDAR\r\n").encode()


def event(uid="one", title="Revisar entrega publicada", *, start="20260920T170000Z", extra="", kind="VEVENT"):
    return f"BEGIN:{kind}\r\nUID:{uid}\r\nSUMMARY:{title}\r\nDTSTART:{start}\r\n{extra}\r\nEND:{kind}"


def parse(raw, **kwargs):
    return parse_calendar(raw, window_start=date(2026, 9, 19), window_end=date(2026, 10, 1),
        timezone_name="America/Mexico_City", settings=AgendaSettings(**kwargs))


class Feed:
    def __init__(self, raw=None):
        self.raw = raw or feed(event())
        self.error = None
        self.calls = 0
        self.entered = self.release = None

    async def fetch(self, url):
        assert url == SECRET_URL
        self.calls += 1
        if self.entered is not None:
            self.entered.set()
            await self.release.wait()
        if self.error:
            raise self.error
        return self.raw


def service(db, fetcher, *, owner="synthetic", clock=None):
    return AgendaService(AgendaRepo(db), CRYPTO, owner_id=owner, timezone_name="America/Mexico_City",
                         fetcher=fetcher, clock=clock or (lambda: NOW))


def test_daily_weekly_exclusions_added_dates_override_and_cancelled_occurrence():
    raw = feed(
        event(extra="RRULE:FREQ=DAILY;COUNT=5\r\nEXDATE:20260921T170000Z\r\nRDATE:20260927T170000Z"),
        event(title="Entrega movida", start="20260923T210000Z", extra="RECURRENCE-ID:20260922T170000Z\r\nSEQUENCE:2"),
        "BEGIN:VEVENT\r\nUID:one\r\nRECURRENCE-ID:20260923T170000Z\r\nSTATUS:CANCELLED\r\nEND:VEVENT",
        event("cancel-all", extra="RRULE:FREQ=WEEKLY;COUNT=2\r\nSTATUS:CANCELLED"))
    values = parse(raw)
    assert [(e.starts_at.day, e.starts_at.hour) for e in values] == [(20, 17), (23, 21), (24, 17), (27, 17)]
    assert values[1].occurrence == "2026-09-22T17:00:00+00:00"
    assert values[1].title == "Entrega movida"


def test_duplicate_uid_occurrence_uses_sequence_then_timestamp():
    values = parse(feed(event(title="Old", extra="SEQUENCE:1"), event(title="New", extra="SEQUENCE:2"),
        event(title="Stale", extra="SEQUENCE:0"), event(title="Newest", extra="SEQUENCE:2\r\nDTSTAMP:20260919T000000Z")))
    assert len(values) == 1 and values[0].title == "Newest"


def test_all_day_end_exclusive_float_local_and_published_due():
    raw = feed("BEGIN:VEVENT\r\nUID:days\r\nSUMMARY:Congreso\r\nDTSTART;VALUE=DATE:20260920\r\nDTEND;VALUE=DATE:20260922\r\nEND:VEVENT",
        event("floating", start="20260920T093000"),
        "BEGIN:VTODO\r\nUID:due\r\nDUE;VALUE=DATE:20260920\r\nSUMMARY:Fecha publicada\r\nSTATUS:COMPLETED\r\nEND:VTODO",
        "BEGIN:VTODO\r\nUID:no-date\r\nSUMMARY:Sin fecha\r\nEND:VTODO")
    values = parse(raw)
    assert len(values) == 3
    by_uid = {e.uid: e for e in values}
    assert by_uid["days"].all_day and by_uid["days"].ends_at.day == 22
    assert by_uid["floating"].starts_at.hour == 9 and by_uid["floating"].starts_at.utcoffset() == timedelta(hours=-6)
    assert by_uid["due"].kind == "published_due"  # no fabricated submission-state field


def test_timezone_dst_weekly_and_folded_escaped_unicode():
    raw = feed("BEGIN:VEVENT\r\nUID:tz\r\nDTSTART;TZID=America/New_York:20261025T090000\r\nRRULE:FREQ=WEEKLY;COUNT=3\r\nSUMMARY:Álgebra\\, tema\r\n  largo\r\nEND:VEVENT")
    values = parse_calendar(raw, window_start=date(2026, 10, 24), window_end=date(2026, 11, 15),
        timezone_name="America/Mexico_City", settings=AgendaSettings())
    assert [v.starts_at.utcoffset() for v in values] == [timedelta(hours=-4), timedelta(hours=-5), timedelta(hours=-5)]
    assert all(v.starts_at.hour == 9 and v.title == "Álgebra, tema largo" for v in values)


def test_monthly_and_yearly_rules_are_finite():
    values = parse(feed(event("monthly", start="20260820T120000Z", extra="RRULE:FREQ=MONTHLY;COUNT=3"),
                        event("yearly", start="20250920T130000Z", extra="RRULE:FREQ=YEARLY;COUNT=3")))
    assert {e.uid for e in values} == {"monthly", "yearly"}
    assert len(values) == 2


def test_embedded_timezone_definition_and_all_day_recurrence():
    raw = feed("BEGIN:VTIMEZONE\r\nTZID:Synthetic/Fixed\r\nBEGIN:STANDARD\r\nDTSTART:19700101T000000\r\nTZOFFSETFROM:-0600\r\nTZOFFSETTO:-0600\r\nEND:STANDARD\r\nEND:VTIMEZONE",
        "BEGIN:VEVENT\r\nUID:fixed\r\nSUMMARY:Zona publicada\r\nDTSTART;TZID=Synthetic/Fixed:20260920T100000\r\nEND:VEVENT",
        "BEGIN:VEVENT\r\nUID:days\r\nSUMMARY:Repaso\r\nDTSTART;VALUE=DATE:20260920\r\nRRULE:FREQ=DAILY;COUNT=3\r\nEXDATE;VALUE=DATE:20260921\r\nEND:VEVENT")
    values = parse(raw)
    assert len(values) == 3
    assert next(v for v in values if v.uid == "fixed").starts_at.utcoffset() == timedelta(hours=-6)
    assert [v.starts_at.day for v in values if v.uid == "days"] == [20, 22]


def test_recurrence_budget_rejects_old_high_volume_series_and_folded_subdaily():
    with pytest.raises(AgendaError) as error:
        parse(feed(event(start="20200101T120000Z", extra="RRULE:FREQ=DAILY")), max_recurrence_steps=100)
    assert error.value.code == "limit"
    with pytest.raises(AgendaError) as error:
        parse(feed(event(extra="RRULE:FREQ=SEC\r\n ONDLY")))
    assert error.value.code == "unsupported"


@pytest.mark.parametrize("extra", ["RRULE:FREQ=SECONDLY", "EXRULE:FREQ=WEEKLY",
    "RDATE;VALUE=PERIOD:20260922T170000Z/20260922T180000Z", "RECURRENCE-ID;RANGE=THISANDFUTURE:20260920T170000Z"])
def test_unsupported_recurrence_never_becomes_silently_partial(extra):
    with pytest.raises(AgendaError) as error:
        parse(feed(event(extra=extra)))
    assert error.value.code == "unsupported"


@pytest.mark.parametrize("raw", [b"<html>sign in</html>", feed(event(start="INVALID")),
    feed("BEGIN:VEVENT\r\nUID:badzone\r\nDTSTART;TZID=NO-SUCH-ZONE:20260920T120000\r\nEND:VEVENT")])
def test_invalid_calendar_or_zone_returns_sanitized_error(raw):
    with pytest.raises(AgendaError) as error:
        parse(raw)
    assert error.value.code in ("format", "unsupported") and "NO-SUCH" not in str(error.value)


def test_limits_events_bytes_and_component_count():
    with pytest.raises(AgendaError):
        parse(feed(event("a"), event("b")), max_events=1)
    with pytest.raises(AgendaError):
        parse(feed(event("a"), event("b")), max_components=1)
    with pytest.raises(AgendaError):
        parse(feed(event(title="X" * 2000)), max_bytes=1024)


async def test_connect_sync_updates_without_duplicates_and_encrypts_every_field(db):
    source = Feed()
    svc = service(db, source)
    first = await svc.connect(SECRET_URL, 0)
    assert first.connected and not first.stale and len(first.events) == 1
    source.raw = feed(event(title="PRIVATE-CONTENT-CANARY", extra="SEQUENCE:3"))
    second = await svc.sync()
    assert len(second.events) == 1 and second.events[0].title == "PRIVATE-CONTENT-CANARY"
    assert second.version > first.version
    row = await db.fetch_one("SELECT payload_ciphertext FROM agenda_sources")
    assert b"PRIVATE-FEED-CANARY" not in row[0] and b"PRIVATE-CONTENT-CANARY" not in row[0]
    assert "PRIVATE-" not in repr(second) and "url" not in type(second).model_fields
    assert (await db.fetch_one("SELECT count(*) FROM routine_items"))[0] == 0
    assert (await db.fetch_one("SELECT count(*) FROM reminders"))[0] == 0


async def test_offline_keeps_dated_cache_and_empty_success_removes_cancelled_events(db):
    source = Feed()
    svc = service(db, source)
    first = await svc.connect(SECRET_URL, 0)
    source.error = AgendaError("unavailable")
    stale = await svc.sync()
    assert stale.stale and stale.last_sync == first.last_sync and stale.events == first.events
    assert stale.error_code == "unavailable" and "sin actualizar" in stale.summary
    source.error = None
    source.raw = feed(event(extra="STATUS:CANCELLED"))
    fresh = await svc.sync()
    assert not fresh.stale and not fresh.events


async def test_ttl_and_coverage_are_explicit_and_all_day_filter_is_exclusive(db):
    tick = SimpleNamespace(now=NOW)
    source = Feed(feed("BEGIN:VEVENT\r\nUID:days\r\nSUMMARY:Días\r\nDTSTART;VALUE=DATE:20260920\r\nDTEND;VALUE=DATE:20260922\r\nEND:VEVENT"))
    svc = service(db, source, clock=lambda: tick.now)
    await svc.connect(SECRET_URL, 0)
    assert len((await svc.snapshot(date(2026, 9, 21))).events) == 1
    assert not (await svc.snapshot(date(2026, 9, 22))).events
    assert "fuera" in (await svc.snapshot(date(2027, 1, 1))).summary
    tick.now += timedelta(minutes=31)
    assert (await svc.snapshot()).stale


async def test_owner_isolation_and_envelope_binding(db):
    source = Feed()
    svc = service(db, source)
    await svc.connect(SECRET_URL, 0)
    assert not (await service(db, source, owner="other").snapshot()).connected
    await db.execute("UPDATE agenda_sources SET owner_id = 'other'")
    with pytest.raises(AgendaError) as error:
        await service(db, source, owner="other").snapshot()
    assert error.value.code == "storage"


async def test_disconnect_during_sync_cannot_resurrect_connection_or_events(db):
    source = Feed()
    svc = service(db, source)
    first = await svc.connect(SECRET_URL, 0)
    source.entered, source.release = asyncio.Event(), asyncio.Event()
    pending = asyncio.create_task(svc.sync())
    await source.entered.wait()
    disconnected = await svc.disconnect(first.version)
    source.release.set()
    with pytest.raises(AgendaError) as error:
        await pending
    assert error.value.code == "changed"
    assert not (await svc.snapshot()).connected and not (await svc.snapshot()).events
    assert disconnected.version > first.version


async def test_cancelled_refresh_preserves_snapshot_and_unsupported_preserves_old_cache(db):
    source = Feed()
    svc = service(db, source)
    first = await svc.connect(SECRET_URL, 0)
    source.entered, source.release = asyncio.Event(), asyncio.Event()
    pending = asyncio.create_task(svc.sync())
    await source.entered.wait()
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending
    assert await svc.snapshot() == first
    source.entered = None
    source.raw = feed(event(extra="RRULE:FREQ=SECONDLY"))
    result = await svc.sync()
    assert result.events == first.events and result.stale and result.error_code == "unsupported"


async def test_version_tampering_and_stale_disconnect_are_rejected(db):
    source = Feed()
    svc = service(db, source)
    first = await svc.connect(SECRET_URL, 0)
    await svc.sync()
    with pytest.raises(AgendaError) as error:
        await svc.disconnect(first.version)
    assert error.value.code == "changed"
    await db.execute("UPDATE agenda_sources SET row_version = row_version + 1")
    with pytest.raises(AgendaError) as error:
        await svc.snapshot()
    assert error.value.code == "storage"


async def test_parse_deadline_preserves_previous_cache(db, monkeypatch):
    import threading
    import asuna.agenda.service as module
    source = Feed()
    svc = service(db, source)
    first = await svc.connect(SECRET_URL, 0)
    svc.settings = AgendaSettings(parse_timeout_seconds=.1)
    release = threading.Event()

    def stalled(*args, **kwargs):
        release.wait(2)
        return ()

    monkeypatch.setattr(module, "parse_calendar", stalled)
    try:
        result = await svc.sync()
        assert result.events == first.events and result.stale and result.error_code == "limit"
    finally:
        release.set()
