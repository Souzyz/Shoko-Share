"""Qt controls -> agenda controller -> real parser/service/encrypted SQLite."""
import asyncio
from datetime import date

from PySide6.QtWidgets import QDialogButtonBox, QLineEdit, QMessageBox
from shiboken6 import isValid

from test_daily_routine import db
from test_daily_routine_desktop import view
from test_brightspace_agenda import Feed, SECRET_URL, event, feed, service
from asuna.interfaces.desktop.controllers.agenda import AgendaController
from asuna.interfaces.desktop.views.agenda import AgendaCard, AgendaConnectDialog


class Port:
    def __init__(self, svc):
        self.service, self.reads, self.syncs = svc, 0, 0

    async def get_agenda_day(self, day=None):
        self.reads += 1
        return await self.service.snapshot(day)

    async def connect_agenda(self, url, expected_version):
        return await self.service.connect(url, expected_version)

    async def sync_agenda(self):
        self.syncs += 1
        return await self.service.sync()

    async def disconnect_agenda(self, expected_version):
        return await self.service.disconnect(expected_version)


async def drain(controller):
    while controller._tasks:
        await asyncio.gather(*tuple(controller._tasks), return_exceptions=True)


async def test_connect_day_change_refresh_disconnect_through_controls(qtbot, db):
    panel = view(qtbot)
    source = Feed()
    port = Port(service(db, source))
    controller = AgendaController(panel, port)
    await controller.refresh()
    assert panel.findChild(AgendaCard) is not None and source.calls == 0
    panel.agenda_connect_requested.emit()
    dialog = next(iter(controller._dialogs))
    assert dialog.url_edit.echoMode() == QLineEdit.EchoMode.Password
    dialog.url_edit.setText(SECRET_URL)
    dialog.buttons.button(QDialogButtonBox.StandardButton.Save).click()
    await drain(controller)
    assert controller.snapshot.connected and len(controller.snapshot.events) == 1
    assert not isValid(dialog) or not dialog.url_edit.text()
    panel.routine_day_requested.emit(date(2026, 9, 21))
    await drain(controller)
    assert not controller.snapshot.events
    panel.routine_day_requested.emit(date(2026, 9, 20))
    await drain(controller)
    source.raw = feed(event(title="Fecha actualizada"))
    panel.agenda_sync_requested.emit()
    await drain(controller)
    assert controller.snapshot.events[0].title == "Fecha actualizada"
    panel.agenda_disconnect_requested.emit()
    box = next(d for d in controller._dialogs if isinstance(d, QMessageBox))
    assert box.defaultButton() == box.button(QMessageBox.StandardButton.Cancel)
    box.button(QMessageBox.StandardButton.Yes).click()
    await drain(controller)
    assert not controller.snapshot.connected and not controller.snapshot.events
    await controller.aclose()


async def test_invalid_url_keeps_editor_and_fresh_load_clears_its_own_error(qtbot, db):
    panel = view(qtbot)
    controller = AgendaController(panel, Port(service(db, Feed())))
    await controller.refresh()
    panel.agenda_connect_requested.emit()
    dialog = next(iter(controller._dialogs))
    dialog.url_edit.setText("https://localhost/private")
    dialog.buttons.button(QDialogButtonBox.StandardButton.Save).click()
    await drain(controller)
    assert dialog.isVisible() and "público" in dialog.error.text()
    assert "localhost" not in dialog.error.text()
    panel.show_agenda_error("Error anterior")
    panel.show_routine_error("Aviso de rutina")
    await controller.refresh()
    assert panel._agenda_error is None and panel._routine_error == "Aviso de rutina"
    await controller.aclose()


async def test_hidden_view_clears_secret_editor_and_shown_loads_once(qtbot, db):
    panel = view(qtbot)
    port = Port(service(db, Feed()))
    controller = AgendaController(panel, port)
    await controller.refresh()
    panel.agenda_connect_requested.emit()
    dialog = next(d for d in controller._dialogs if isinstance(d, AgendaConnectDialog))
    dialog.url_edit.setText(SECRET_URL)
    controller.on_hidden()
    assert controller.snapshot is None and panel._agenda is None
    assert panel.findChild(AgendaCard) is None
    assert not isValid(dialog) or (not dialog.isVisible() and not dialog.url_edit.text())
    before = port.reads
    controller.on_shown()
    controller.on_shown()
    await drain(controller)
    assert port.reads == before + 1 and not controller.snapshot.connected
    await controller.aclose()


async def test_late_read_after_hide_cannot_repopulate_agenda(qtbot, db):
    panel = view(qtbot)
    port = Port(service(db, Feed()))
    controller = AgendaController(panel, port)
    await controller.refresh()
    entered, release = asyncio.Event(), asyncio.Event()
    real = port.get_agenda_day

    async def slow(day=None):
        result = await real(day)
        entered.set()
        await release.wait()
        return result

    port.get_agenda_day = slow
    task = asyncio.create_task(controller.refresh())
    await entered.wait()
    controller.on_hidden()
    release.set()
    await task
    assert controller.snapshot is None and panel._agenda is None
    await controller.aclose()


async def test_repeated_refresh_clicks_are_one_inflight_fetch_and_hide_cancels(qtbot, db):
    panel = view(qtbot)
    source = Feed()
    port = Port(service(db, source))
    await port.service.connect(SECRET_URL, 0)
    controller = AgendaController(panel, port)
    await controller.refresh()
    source.entered, source.release = asyncio.Event(), asyncio.Event()
    panel.agenda_sync_requested.emit()
    panel.agenda_sync_requested.emit()
    await source.entered.wait()
    assert port.syncs == 1
    controller.on_hidden()
    await drain(controller)
    assert not controller._syncing and controller.snapshot is None
    source.release.set()
    await controller.aclose()
