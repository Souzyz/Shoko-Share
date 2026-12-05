import asyncio
from datetime import datetime
from types import SimpleNamespace

import pytest
from PySide6.QtCore import Qt

from asuna.interfaces.desktop.initiative import DailySuggestion, InitiativeController
from asuna.interfaces.desktop.main_window import MainWindow
from asuna.routine.models import RoutineDraft, RoutinePreferences
from test_daily_routine import db, service


class Facade:
    def __init__(self):
        self.calls = 0
        self.cards = (object(),)
        self.release = None
    async def get_today(self):
        self.calls += 1
        if self.release is not None:
            await self.release.wait()
        return SimpleNamespace(proximos=self.cards)


@pytest.fixture
def initiative(qtbot, tmp_path, monkeypatch):
    window = MainWindow()
    window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    qtbot.addWidget(window)
    window._on_area("conversacion")
    window.show()
    monkeypatch.setattr(window, "isActiveWindow", lambda: True)
    time = SimpleNamespace(ticks=0., now=datetime(2026, 9, 20, 14))
    facade = Facade()
    c = InitiativeController(window, facade, tmp_path, "America/Mexico_City",
                            clock=lambda: time.now, monotonic=lambda: time.ticks)
    c.on_snapshot(SimpleNamespace(session_activa="A", pensando=False, confirmacion=None,
                                 creando=False, eliminando=False, puede_enviar=True))
    return c, time, facade


async def test_opt_in_idle_real_reminder_and_once_per_day(initiative):
    c, time, facade = initiative
    time.ticks = 1000
    c.poll()
    assert c.task is None and facade.calls == 0
    c.window.initiative_action.setChecked(True)
    c.poll()
    assert c.task is None
    time.ticks += 301
    c.poll()
    await c.task
    assert c.card.isVisible() and facade.calls == 1
    c.open_button.click()
    assert c.window.current_area() == "hoy" and not c.card.isVisible()
    c.window._on_area("conversacion")
    time.ticks += 301
    c.poll()
    assert facade.calls == 1  # already shown today: no repeated reads of the reminders
    assert not DailySuggestion(c.allowance.path).claim("2026-09-20")
    assert DailySuggestion(c.allowance.path).claim("2026-09-21")
    assert not DailySuggestion(c.allowance.path).claim("2026-09-20")
    await c.aclose()


@pytest.mark.parametrize("blocked", ["night", "typing", "thinking", "confirmation", "hidden", "empty", "disabled"])
async def test_no_suggestion_while_busy_hidden_quiet_or_without_reminders(initiative, blocked):
    c, time, facade = initiative
    c.window.initiative_action.setChecked(True)
    time.ticks += 301
    if blocked == "night": time.now = time.now.replace(hour=22)
    if blocked == "typing": c.view.set_draft("unfinished")
    if blocked == "thinking": c.snapshot.pensando = True
    if blocked == "confirmation": c.snapshot.confirmacion = object()
    if blocked == "hidden": c.window.hide()
    if blocked == "empty": facade.cards = ()
    if blocked == "disabled": c.window.initiative_action.setChecked(False)
    c.poll()
    if c.task is not None: await c.task
    assert not c.card.isVisible() and not c.allowance.path.exists()
    assert facade.calls == (1 if blocked == "empty" else 0)
    await c.aclose()


async def test_activity_during_query_discards_stale_suggestion(initiative):
    c, time, facade = initiative
    facade.release = asyncio.Event()
    c.window.initiative_action.setChecked(True)
    time.ticks += 301
    c.poll()
    await asyncio.sleep(0)
    c.activity()
    facade.release.set()
    await c.task
    assert not c.card.isVisible() and not c.allowance.path.exists()
    await c.aclose()
    assert not c.timer.isActive()


def test_corrupt_allowance_does_not_spam(tmp_path):
    path = tmp_path / "daily-suggestion.json"
    path.write_text("broken")
    assert not DailySuggestion(path).claim("2026-09-20")


class RoutineFacade(Facade):
    def __init__(self, routine):
        super().__init__()
        self.routine = routine
        self.routine_calls = 0
        self.delay_once = None

    async def get_routine_day(self):
        self.routine_calls += 1
        result = await self.routine.snapshot(reminder_total=0)
        if self.delay_once is not None:
            entered, release = self.delay_once
            self.delay_once = None
            entered.set()
            await release.wait()
        return result


async def test_persisted_opt_in_uses_real_task_without_duplicate_reminder(initiative, db):
    c, time, _ = initiative
    routine = service(db)
    c.facade = facade = RoutineFacade(routine)
    await routine.create(RoutineDraft(title="Revisar tarea pendiente"), "d" * 32)
    await c.refresh_preferences()
    time.ticks += 1000
    c.poll()
    assert c.task is None and not c.window.initiative_action.isChecked()
    await routine.save_preferences(RoutinePreferences(initiative_enabled=True,
        initiative_start_hour=12, initiative_end_hour=18, initiative_idle_minutes=2), 0)
    await c.refresh_preferences()
    assert c.window.initiative_action.isChecked() and c.timer.isActive()
    time.ticks += 119
    c.poll()
    assert c.task is None
    time.ticks += 2
    c.poll()
    await c.task
    assert c.card.isVisible() and facade.calls == 0
    assert (await db.fetch_one("SELECT count(*) FROM reminders"))[0] == 0
    c.dismiss()
    time.ticks += 300
    before = facade.routine_calls
    c.poll()
    assert facade.routine_calls == before
    await c.aclose()


async def test_session_override_is_explicit_and_persistent_edit_resets_it(initiative, db):
    c, _, _ = initiative
    routine = service(db)
    c.facade = RoutineFacade(routine)
    await routine.save_preferences(RoutinePreferences(initiative_enabled=True), 0)
    await c.refresh_preferences()
    c.window.initiative_action.setChecked(False)
    await c.refresh_preferences()
    assert not c.window.initiative_action.isChecked() and not c.timer.isActive()
    assert "esta sesión" in c.window.initiative_action.text()
    assert (await routine.preferences()).values.initiative_enabled
    await routine.save_preferences(RoutinePreferences(initiative_enabled=True, default_study_minutes=25), 1)
    await c.refresh_preferences()
    assert c.window.initiative_action.isChecked()
    await c.aclose()


@pytest.mark.parametrize("hour", [11, 18, 23])
async def test_custom_quiet_hours_prevent_suggestion(initiative, db, hour):
    c, time, _ = initiative
    routine = service(db)
    c.facade = RoutineFacade(routine)
    await routine.save_preferences(RoutinePreferences(initiative_enabled=True,
        initiative_start_hour=12, initiative_end_hour=18), 0)
    await c.refresh_preferences()
    time.now = time.now.replace(hour=hour)
    time.ticks += 1000
    c.poll()
    assert c.task is None and not c.allowance.path.exists()
    await c.aclose()


async def test_disabling_persisted_preference_discards_inflight_old_snapshot(initiative, db):
    c, time, _ = initiative
    routine = service(db)
    c.facade = facade = RoutineFacade(routine)
    await routine.create(RoutineDraft(title="Preparar repaso"), "e" * 32)
    await routine.save_preferences(RoutinePreferences(initiative_enabled=True), 0)
    await c.refresh_preferences()
    entered, release = asyncio.Event(), asyncio.Event()
    facade.delay_once = entered, release
    time.ticks += 301
    c.poll()
    await entered.wait()
    await routine.save_preferences(RoutinePreferences(initiative_enabled=False), 1)
    await c.refresh_preferences()
    release.set()
    await c.task
    assert not c.card.isVisible() and not c.allowance.path.exists()
    assert not c.window.initiative_action.isChecked() and not c.timer.isActive()
    await c.aclose()


async def test_preference_failure_is_silent_and_cannot_use_unknown_hours(initiative):
    c, time, facade = initiative

    async def unavailable():
        raise OSError("Synthetic unavailable preferences")

    facade.get_routine_day = unavailable
    c.window.initiative_action.setChecked(True)
    await c.refresh_preferences()
    time.ticks += 301
    c.poll()
    assert not c.window.initiative_action.isEnabled()
    assert c.task is None and not c.allowance.path.exists()
    await c.aclose()
