"""Real encrypted routine storage, dates, idempotence and versioned edits."""
from __future__ import annotations

import asyncio
import uuid
from datetime import date, datetime, timedelta, timezone

import pytest

from asuna.routine.models import RoutineConflict, RoutineDraft, RoutineError, RoutinePreferences
from asuna.routine.service import RoutineService
from asuna.routine.brief import daily_brief, is_daily_brief_request
from asuna.security.crypto import FieldCrypto
from asuna.security.secrets import generate_master_key
from asuna.storage.db import Database
from asuna.storage.migrations_runner import apply_migrations
from asuna.storage.repos.routine import RoutineRepo

NOW = datetime(2026, 9, 21, 2, 0, tzinfo=timezone.utc)  # Sept 20, 20:00 Mexico City
CRYPTO = FieldCrypto(generate_master_key().encode())


@pytest.fixture
async def db(tmp_path):
    db = Database(tmp_path / "routine.sqlite")
    await apply_migrations(db)
    yield db
    await db.close()


def service(db, owner="synthetic"):
    return RoutineService(RoutineRepo(db), CRYPTO, owner_id=owner,
                          timezone_name="America/Mexico_City", clock=lambda: NOW)


async def create(svc, title="Revisar binomios", **kwargs):
    return await svc.create(RoutineDraft(title=title, **kwargs), uuid.uuid4().hex)


async def test_local_day_counts_include_real_passed_reminder_count_without_copying(db):
    svc = service(db)
    await create(svc, due_date=date(2026, 9, 20))
    await create(svc, "Lectura atrasada", due_date=date(2026, 9, 19))
    await create(svc, "Sin fecha")
    await create(svc, "Futuro", due_date=date(2026, 9, 22))
    await create(svc, "Estudiar álgebra", kind="study", starts_at=NOW, minutes=30)
    today = await svc.snapshot(reminder_total=3)
    assert today.day == date(2026, 9, 20)
    assert (today.pending_tasks, today.study_minutes, today.overdue, today.reminder_total) == (3, 30, 1, 3)
    assert "3 recordatorios" in today.summary
    assert today.has_pending
    assert (await db.fetch_one("SELECT count(*) FROM reminders"))[0] == 0


async def test_edit_complete_reopen_remove_and_no_create_resurrection(db):
    svc = service(db)
    request = uuid.uuid4().hex
    draft = RoutineDraft(title="Primera entrega")
    item = await svc.create(draft, request)
    edited = await svc.update(item.ref, RoutineDraft(title="Entrega corregida", due_date=date(2026, 9, 20)))
    assert edited.version == 2
    with pytest.raises(RoutineConflict):
        await svc.update(item.ref, draft)
    done = await svc.finish(edited.ref)
    assert (await svc.snapshot()).total == 0
    reopened = await svc.finish(done.ref, done=False)
    assert (await svc.snapshot()).pending_tasks == 1
    await svc.remove(reopened.ref)
    await svc.remove(reopened.ref)  # retry is harmless
    with pytest.raises(RoutineConflict):
        await svc.create(draft, request)
    assert (await svc.snapshot()).total == 0


async def test_create_retry_and_concurrent_calls_are_one_item(db):
    svc = service(db)
    request = uuid.uuid4().hex
    draft = RoutineDraft(title="Solo una tarea")
    first, second = await asyncio.gather(svc.create(draft, request), svc.create(draft, request))
    assert first == second
    assert (await svc.snapshot()).total == 1
    with pytest.raises(RoutineConflict):
        await svc.create(RoutineDraft(title="Otra tarea"), request)


async def test_owner_isolation_and_old_reference_cannot_delete_new_data(db):
    a, b = service(db, "A"), service(db, "B")
    item = await create(a)
    assert (await b.snapshot()).total == 0
    with pytest.raises(RoutineConflict):
        await b.get(item.ref)
    edited = await a.update(item.ref, RoutineDraft(title="Nueva versión"))
    with pytest.raises(RoutineConflict):
        await a.remove(item.ref)
    assert (await a.get(edited.ref)).title == "Nueva versión"


async def test_all_sensitive_content_is_ciphertext_and_tamper_fails_closed(db):
    svc = service(db)
    marker = "SYNTHETIC_CONTENT_CANARY_712"
    item = await create(svc, marker, notes=marker, course=marker)
    stored = await db.fetch_one("SELECT * FROM routine_items")
    assert marker not in repr(stored) and marker not in repr(item)
    assert all(marker not in str(value) for value in stored)
    await db.execute("UPDATE routine_items SET target_day = ?", ("2026-09-20",))
    with pytest.raises(RoutineError):
        await svc.get(item.ref)


async def test_preferences_persist_and_conflicts_do_not_overwrite(db):
    svc = service(db)
    await create(svc, due_date=date(2026, 9, 19))
    initial = await svc.preferences()
    changed = await svc.save_preferences(RoutinePreferences(include_overdue=False,
        initiative_enabled=True, initiative_start_hour=10, initiative_end_hour=18,
        default_study_minutes=25), initial.version)
    assert changed.version == 1
    assert (await service(db).snapshot()).pending_tasks == 0
    assert (await service(db).preferences()).values.default_study_minutes == 25
    with pytest.raises(RoutineConflict):
        await svc.save_preferences(RoutinePreferences(), initial.version)


async def test_completed_visible_only_when_requested(db):
    svc = service(db)
    item = await create(svc, due_date=date(2026, 9, 20))
    await svc.finish(item.ref)
    assert (await svc.snapshot()).items == ()
    await svc.save_preferences(RoutinePreferences(show_completed=True), 0)
    today = await svc.snapshot()
    assert len(today.items) == 1 and today.items[0].status == "done"
    assert today.pending_tasks == 0 and not today.has_pending


async def test_selecting_future_day_reveals_future_item(db):
    svc = service(db)
    await create(svc, due_date=date(2026, 9, 22))
    assert (await svc.snapshot()).total == 0
    assert (await svc.snapshot(now=NOW + timedelta(days=2))).total == 1


@pytest.mark.parametrize("kwargs", [dict(title=" "), dict(title="a", kind="study"),
    dict(title="a", kind="study", starts_at=datetime(2026, 9, 20)), dict(title="a", minutes=1)])
def test_invalid_or_naive_drafts_rejected(kwargs):
    with pytest.raises(ValueError):
        RoutineDraft(**kwargs)


def test_reversed_initiative_hours_rejected():
    with pytest.raises(ValueError):
        RoutinePreferences(initiative_start_hour=22, initiative_end_hour=9)


async def test_daily_brief_is_based_only_on_current_pending_items(db):
    svc = service(db)
    await create(svc, "Repasar polinomios", kind="study", starts_at=NOW, minutes=25)
    completed = await create(svc, "Ya está terminado", due_date=date(2026, 9, 20))
    await svc.finish(completed.ref)
    await svc.save_preferences(RoutinePreferences(show_completed=True), 0)
    day = await svc.snapshot(reminder_total=1)
    brief = daily_brief(day, reminder_lines=("Entregar la práctica — 21:00",))
    assert "Repasar polinomios" in brief and "25 min" in brief
    assert "Entregar la práctica" in brief
    assert "Ya está terminado" not in brief
    assert "1 reminder" in brief


@pytest.mark.parametrize("text", ["¿Qué tengo hoy?", "Shoko, mis planes de hoy", "what's my plan today"])
def test_daily_request_explicit(text):
    assert is_daily_brief_request(text)


@pytest.mark.parametrize("text", ["qué tengo que estudiar según este PDF", "busca en internet mi plan de hoy", "borra mis planes de hoy"])
def test_unrelated_or_mutating_intent_not_intercepted(text):
    assert not is_daily_brief_request(text)
