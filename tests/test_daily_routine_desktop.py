"""Real Qt controls → routine controller → encrypted SQLite (synthetic data)."""
from __future__ import annotations

import asyncio
from datetime import datetime, time
from zoneinfo import ZoneInfo

from PySide6.QtWidgets import QCheckBox, QDialogButtonBox
from shiboken6 import isValid

from test_daily_routine import db, service

from asuna.interfaces.desktop.controllers.routine import RoutineController
from asuna.interfaces.desktop.views.routine import RoutineCard, RoutineEditor, RoutinePreferencesEditor
from asuna.interfaces.desktop.views.today import TodayView
from asuna.interfaces.presentation.dtos import TodayDTO
from asuna.routine.models import RoutineDraft


class Port:
    def __init__(self, service):
        self.service = service

    async def get_routine_day(self, day=None):
        now = None if day is None else datetime.combine(day, time(12), ZoneInfo("America/Mexico_City"))
        return await self.service.snapshot(now=now, reminder_total=2)

    async def create_routine(self, draft, request_id):
        return await self.service.create(draft, request_id)

    async def update_routine(self, ref, draft):
        return await self.service.update(ref, draft)

    async def finish_routine(self, ref, done=True):
        return await self.service.finish(ref, done=done)

    async def remove_routine(self, ref):
        return await self.service.remove(ref)

    async def save_routine_preferences(self, values, expected_version):
        return await self.service.save_preferences(values, expected_version)


async def drain(controller):
    while controller._tasks:
        await asyncio.gather(*tuple(controller._tasks))


def view(qtbot):
    result = TodayView()
    qtbot.addWidget(result)
    result.render(TodayDTO(saludo="Hola", linea_contexto="Día de prueba"))
    result.resize(900, 600)
    result.show()
    return result


async def test_create_edit_complete_and_preferences_through_real_controls(qtbot, db):
    panel = view(qtbot)
    controller = RoutineController(panel, Port(service(db)))
    await controller.refresh()
    assert panel.findChild(RoutineCard) is not None
    panel.routine_create_requested.emit("task")
    dialog = next(d for d in controller._dialogs if isinstance(d, RoutineEditor))
    dialog.title_edit.setText("Terminar ejercicios de binomios")
    dialog.buttons.button(QDialogButtonBox.StandardButton.Save).click()
    await drain(controller)
    assert controller.snapshot.pending_tasks == 1
    item = controller.snapshot.items[0]
    panel.routine_edit_requested.emit(item.ref)
    dialog = next(d for d in controller._dialogs if isinstance(d, RoutineEditor))
    dialog.title_edit.setText("Comprobar los ejercicios resueltos")
    dialog.buttons.button(QDialogButtonBox.StandardButton.Save).click()
    await drain(controller)
    assert controller.snapshot.items[0].title == "Comprobar los ejercicios resueltos"
    row = panel.findChild(RoutineCard)
    row.findChild(QCheckBox).click()
    await drain(controller)
    assert controller.snapshot.pending_tasks == 0
    panel.routine_preferences_requested.emit()
    preferences = next(d for d in controller._dialogs if isinstance(d, RoutinePreferencesEditor))
    preferences.completed.setChecked(True)
    preferences.initiative.setChecked(True)
    preferences.minutes.setValue(25)
    preferences.buttons.button(QDialogButtonBox.StandardButton.Save).click()
    await drain(controller)
    assert controller.snapshot.preferences.values.initiative_enabled
    assert controller.snapshot.preferences.values.default_study_minutes == 25
    assert controller.snapshot.items[0].status == "done"
    await controller.aclose()


async def test_study_dialog_uses_configurable_minutes_and_timezone(qtbot, db):
    panel = view(qtbot)
    controller = RoutineController(panel, Port(service(db)))
    await controller.refresh()
    panel.routine_create_requested.emit("study")
    dialog = next(iter(controller._dialogs))
    dialog.title_edit.setText("Repasar álgebra")
    dialog.minutes_edit.setValue(50)
    dialog.buttons.button(QDialogButtonBox.StandardButton.Save).click()
    await drain(controller)
    item = controller.snapshot.items[0]
    assert item.kind == "study" and item.minutes == 50
    assert item.starts_at.utcoffset().total_seconds() == -6 * 3600
    assert controller.snapshot.study_minutes == 50
    await controller.aclose()


async def test_stale_refresh_after_close_cannot_repaint(qtbot, db):
    panel = view(qtbot)
    port = Port(service(db))
    controller = RoutineController(panel, port)
    await controller.refresh()
    entered, release = asyncio.Event(), asyncio.Event()
    real = port.get_routine_day

    async def delayed(day=None):
        result = await real(day)
        entered.set()
        await release.wait()
        return result

    port.get_routine_day = delayed
    pending = asyncio.create_task(controller.refresh())
    await entered.wait()
    await controller.aclose()
    release.set()
    await pending
    assert controller._closed


async def test_lost_save_response_keeps_draft_and_retry_does_not_duplicate(qtbot, db):
    panel = view(qtbot)
    port = Port(service(db))
    real_create = port.create_routine
    attempts = []

    async def lose_once(draft, request_id):
        result = await real_create(draft, request_id)
        attempts.append(request_id)
        if len(attempts) == 1:
            raise OSError("Synthetic lost response")
        return result

    port.create_routine = lose_once
    controller = RoutineController(panel, port)
    await controller.refresh()
    panel.routine_create_requested.emit("task")
    dialog = next(iter(controller._dialogs))
    dialog.title_edit.setText("Preparar el repaso")
    save = dialog.buttons.button(QDialogButtonBox.StandardButton.Save)
    save.click()
    await drain(controller)
    assert dialog.isVisible() and dialog.title_edit.text() == "Preparar el repaso"
    assert "No pude confirmar" in dialog.error.text()
    save.click()
    await drain(controller)
    assert len(attempts) == 2 and attempts[0] == attempts[1]
    assert (await port.service.snapshot()).total == 1
    await controller.aclose()


async def test_shutdown_closes_editors(qtbot, db):
    panel = view(qtbot)
    controller = RoutineController(panel, Port(service(db)))
    await controller.refresh()
    panel.routine_create_requested.emit("task")
    dialog = next(iter(controller._dialogs))
    assert dialog.isVisible()
    await controller.aclose()
    assert not isValid(dialog) or not dialog.isVisible()


async def test_hidden_surface_purges_editor_and_reloads_once_on_show(qtbot, db):
    panel = view(qtbot)
    port = Port(service(db))
    controller = RoutineController(panel, port)
    await controller.refresh()
    panel.routine_create_requested.emit("task")
    dialog = next(iter(controller._dialogs))
    dialog.title_edit.setText("PRIVATE-DRAFT-CANARY")
    dialog.notes_edit.setPlainText("PRIVATE-NOTE-CANARY")
    controller.on_hidden()
    assert controller.snapshot is None and panel._routine is None
    assert not controller._dialogs and panel.findChild(RoutineCard) is None
    if isValid(dialog):
        assert not dialog.isVisible() and not dialog.title_edit.text() and not dialog.notes_edit.toPlainText()
    await port.service.create(RoutineDraft(title="Nuevo mientras estaba oculta"), "c" * 32)
    calls = []
    real = port.get_routine_day

    async def counted(day=None):
        calls.append(day)
        return await real(day)

    port.get_routine_day = counted
    controller.on_shown()
    controller.on_shown()
    await drain(controller)
    assert calls == [None]
    assert controller.snapshot.items[0].title == "Nuevo mientras estaba oculta"
    await controller.aclose()


async def test_hidden_write_finishes_without_repainting_and_reloads_actual_result(qtbot, db):
    panel = view(qtbot)
    port = Port(service(db))
    entered, release = asyncio.Event(), asyncio.Event()
    real = port.create_routine

    async def delayed(draft, request_id):
        entered.set()
        await release.wait()
        return await real(draft, request_id)

    port.create_routine = delayed
    notifications = []
    controller = RoutineController(panel, port, on_changed=lambda: notifications.append(True))
    await controller.refresh()
    panel.routine_create_requested.emit("task")
    dialog = next(iter(controller._dialogs))
    dialog.title_edit.setText("Guardar una sola vez")
    dialog.buttons.button(QDialogButtonBox.StandardButton.Save).click()
    await entered.wait()
    controller.on_hidden()
    release.set()
    await drain(controller)
    assert controller.snapshot is None and panel._routine is None
    assert notifications == [True]
    controller.on_shown()
    await drain(controller)
    assert controller.snapshot.total == 1
    await controller.aclose()


async def test_delayed_read_cannot_repopulate_hidden_surface(qtbot, db):
    panel = view(qtbot)
    port = Port(service(db))
    controller = RoutineController(panel, port)
    await controller.refresh()
    entered, release = asyncio.Event(), asyncio.Event()
    real = port.get_routine_day

    async def delayed(day=None):
        result = await real(day)
        entered.set()
        await release.wait()
        return result

    port.get_routine_day = delayed
    task = asyncio.create_task(controller.refresh())
    await entered.wait()
    controller.on_hidden()
    release.set()
    await task
    assert controller.snapshot is None and panel._routine is None
    await controller.aclose()
