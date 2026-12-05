"""G6 composition: synthetic iCal transport, actual app/facade/core/SQLite.

No accounts, DNS, HTTP, model inference or private profile data are used.
Only the feed transport is replaced; parsing, encryption, clocks, daily intent
and cache decisions all follow the product route.
"""
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

from cryptography.fernet import Fernet
import pytest

from asuna.app import build_app
from asuna.interfaces.presentation.facade import PresentationFacade
from asuna.llm.providers.fake import FakeProvider
from asuna.routine.models import RoutineDraft
from asuna.security.secrets import MasterKey
from test_app_composition import make_settings, persona_dir


NOW = datetime(2026, 9, 21, 2, tzinfo=timezone.utc)  # Sep 20, 20:00 in Mexico City.
URL = "https://campus.example.edu/d2l/le/calendar/feed/SYNTHETIC-PRIVATE-CANARY.ics"


def calendar(*events):
    return ("BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//Synthetic composition//EN\r\n" +
            "\r\n".join(events) + "\r\nEND:VCALENDAR\r\n").encode()


def event(uid, title, start, *, extra=""):
    return (f"BEGIN:VEVENT\r\nUID:{uid}\r\nSUMMARY:{title}\r\n"
            f"DTSTART:{start}\r\n{extra}\r\nEND:VEVENT")


DEFAULT_FEED = calendar(
    event("private-uid-today", "SEMINARIO-FICTICIO", "20260921T020000Z"),
    event("private-uid-tomorrow", "MANANA-EXCLUIDO", "20260921T180000Z"),
    "BEGIN:VEVENT\r\nUID:private-uid-day\r\nSUMMARY:JORNADA-FICTICIA\r\n"
    "DTSTART;VALUE=DATE:20260920\r\nDTEND;VALUE=DATE:20260921\r\nEND:VEVENT",
    "BEGIN:VTODO\r\nUID:private-uid-due\r\nSUMMARY:FECHA-PUBLICADA-FICTICIA\r\n"
    "DUE;VALUE=DATE:20260920\r\nSTATUS:COMPLETED\r\nEND:VTODO",
)


class SyntheticTransport:
    def __init__(self):
        self.raw = DEFAULT_FEED
        self.calls = 0
        self.error = None

    async def fetch(self, url):
        assert url == URL
        self.calls += 1
        if self.error:
            raise self.error
        return self.raw


@pytest.fixture
async def composed(tmp_path, persona_dir):
    active = []

    async def factory(*, routine=True, agenda=True):
        settings = make_settings(tmp_path, persona_dir)
        settings.identity.owner_id = "synthetic-agenda-composition"
        settings.memory_functional.semantic_enabled = False
        settings.routine.enabled = routine
        settings.agenda.enabled = agenda
        clock = SimpleNamespace(now=NOW)
        transport = SyntheticTransport()
        provider = FakeProvider(capture_requests=True)
        key = MasterKey(Fernet.generate_key())
        app = await build_app(settings, provider=provider, master_key=key)
        active.append(app)
        facade = PresentationFacade.from_app(app)
        facade._clock = lambda: clock.now
        if app.agenda_service:
            app.agenda_service._clock = lambda: clock.now
            app.agenda_service._fetcher = transport
        if app.reminder_service:
            app.reminder_service._clock = lambda: clock.now
        return SimpleNamespace(app=app, facade=facade, settings=settings, key=key,
                               provider=provider, clock=clock, transport=transport)

    yield factory
    for app in reversed(active):
        await app.close()


async def ask(h):
    session = await h.facade.create_session()
    reply = await h.facade.send_message(session.session_id, "qué tengo hoy")
    assert reply.completa and reply.persistida
    assert not h.provider.captured_requests, "Published calendar must reach the local daily route"
    assert URL not in reply.texto and "private-uid" not in reply.texto
    return reply.texto


@pytest.mark.parametrize("routine", [True, False])
async def test_calendar_alone_or_with_routine_reaches_today_and_chat_for_local_day(composed, routine):
    h = await composed(routine=routine)
    assert (h.app.routine_service is not None) == routine
    initial = await h.facade.get_agenda_day()
    assert not initial.connected and initial.day == date(2026, 9, 20)
    connected = await h.facade.connect_agenda(URL, initial.version)
    assert connected.connected and len(connected.events) == 3
    today = await h.facade.get_today()
    assert not today.vacio and "3 fechas en Brightspace" in today.linea_contexto
    tomorrow = await h.facade.get_agenda_day(date(2026, 9, 21))
    assert [item.title for item in tomorrow.events] == ["MANANA-EXCLUIDO"]
    text = await ask(h)
    assert "20/09/2026" in text and "20:00 — SEMINARIO-FICTICIO" in text
    assert "All day — JORNADA-FICTICIA" in text and "FECHA-PUBLICADA-FICTICIA" in text
    assert "MANANA-EXCLUIDO" not in text
    assert "does not tell me whether an assignment has already been submitted" in text
    if not routine:
        assert "Local tasks and study blocks are disabled" in text
        assert "Your local plan has no pending" not in text
    assert h.transport.calls == 1  # Fresh cached feed is reused by both UI and chat.
    assert await h.app.db.fetch_one("SELECT 1 FROM routine_items") is None


async def test_stale_chat_refreshes_and_replaces_cache_once_then_reuses_it(composed):
    h = await composed()
    await h.facade.connect_agenda(URL, 0)
    h.clock.now += timedelta(minutes=h.settings.agenda.stale_after_minutes + 1)
    h.transport.raw = calendar(event("private-uid-today", "PUBLICACION-CORREGIDA", "20260921T023000Z", extra="SEQUENCE:2"))
    cached = await h.facade.get_agenda_day()
    assert cached.stale and h.transport.calls == 1
    assert "copia sin actualizar" in (await h.facade.get_today()).linea_contexto
    text = await ask(h)
    assert "PUBLICACION-CORREGIDA" in text and "20:30" in text
    assert "SEMINARIO-FICTICIO" not in text and "JORNADA-FICTICIA" not in text
    updated = await h.facade.get_agenda_day()
    assert not updated.stale and updated.last_sync == h.clock.now
    assert len(updated.events) == 1 and h.transport.calls == 2
    assert "1 fecha en Brightspace" in (await h.facade.get_today()).linea_contexto
    await ask(h)
    assert h.transport.calls == 2


async def test_refresh_failure_keeps_dated_cache_and_reports_uncertainty_without_url(composed):
    h = await composed()
    connected = await h.facade.connect_agenda(URL, 0)
    h.clock.now += timedelta(minutes=h.settings.agenda.stale_after_minutes + 1)
    h.transport.error = RuntimeError("Transport diagnostic " + URL)
    text = await ask(h)
    assert "SEMINARIO-FICTICIO" in text and "20/09 20:00" in text
    assert "older saved copy" in text and "could not confirm the latest dates" in text
    assert "Transport diagnostic" not in text
    snapshot = await h.facade.get_agenda_day()
    assert snapshot.last_sync == connected.last_sync and snapshot.error_code == "unavailable"
    assert snapshot.stale and len(snapshot.events) == 3 and h.transport.calls == 2
    assert "copia sin actualizar" in (await h.facade.get_today()).linea_contexto


async def test_first_fetch_failure_never_invents_a_calendar_or_submission_state(composed):
    h = await composed()
    h.transport.error = RuntimeError(URL)
    connected = await h.facade.connect_agenda(URL, 0)
    assert connected.connected and connected.last_sync is None and connected.stale
    text = await ask(h)
    assert "have not been able to read its calendar yet" in text
    assert "SEMINARIO-FICTICIO" not in text and "published dates for" not in text
    assert (await h.facade.get_today()).vacio


async def test_unreadable_agenda_does_not_hide_existing_local_plan(composed):
    h = await composed()
    await h.facade.create_routine(RoutineDraft(title="LOCAL-TASK-SURVIVES", due_date=date(2026, 9, 20)), uuid4().hex)
    await h.facade.connect_agenda(URL, 0)
    await h.app.db.execute("UPDATE agenda_sources SET payload_ciphertext=? WHERE owner_id=?",
                           (b"synthetic-corrupt-ciphertext", h.settings.identity.owner_id))
    text = await ask(h)
    assert "LOCAL-TASK-SURVIVES" in text and "could not read the Brightspace calendar" in text
    assert "SEMINARIO-FICTICIO" not in text
    today = await h.facade.get_today()
    assert not today.vacio and "1 tarea pendiente" in today.linea_contexto


async def test_disconnect_clears_both_today_and_next_daily_response(composed):
    h = await composed()
    connected = await h.facade.connect_agenda(URL, 0)
    await h.facade.disconnect_agenda(connected.version)
    assert (await h.facade.get_today()).vacio
    assert not (await h.facade.get_agenda_day()).connected
    text = await ask(h)
    assert "not connected yet" in text and "SEMINARIO-FICTICIO" not in text
    assert h.transport.calls == 1


async def test_disabled_agenda_keeps_local_daily_brief_available_without_transport(composed):
    h = await composed(agenda=False)
    assert h.app.agenda_service is None
    text = await ask(h)
    assert "Brightspace" not in text and "20/09/2026" in text
    assert h.transport.calls == 0


async def test_routine_disabled_preserves_actual_confirmed_reminders_and_calendar(composed):
    from datetime import time
    from asuna.core.reminders.models import RecurrenceKind, StructuredReminderInput

    h = await composed(routine=False)
    await h.facade.connect_agenda(URL, 0)
    session = await h.facade.create_session()
    proposal = await h.app.reminder_service.propose_structured(session.session_id,
        StructuredReminderInput(content="CONFIRMED-REMINDER-FICTICIO", kind=RecurrenceKind.ONCE,
            date_local=date(2026, 9, 20), time_local=time(21)))
    assert proposal.stage == "preview"
    await h.app.reminder_service.confirm(session.session_id)
    text = await ask(h)
    assert "Local tasks and study blocks are disabled" in text
    assert "CONFIRMED-REMINDER-FICTICIO" in text and "21:00" in text
    assert "SEMINARIO-FICTICIO" in text and "no pending" not in text
    assert "1 recordatorio" in (await h.facade.get_today()).linea_contexto
