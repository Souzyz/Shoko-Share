"""Agenda UI uses cached data immediately and bounded background refreshes."""
import asyncio

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QMessageBox
from shiboken6 import isValid

from asuna.agenda.models import AgendaError
from asuna.interfaces.desktop.views.agenda import AgendaConnectDialog


class AgendaController:
    def __init__(self, view, facade, *, on_changed=None):
        self.view, self.facade, self.on_changed = view, facade, on_changed
        self.snapshot = None
        self.day = None
        self._visible = view.isVisible()
        self._closed = False
        self._generation = 0
        self._tasks, self._reads, self._dialogs = set(), set(), set()
        self._syncing = False
        view.agenda_connect_requested.connect(self.connect)
        view.agenda_sync_requested.connect(lambda: self._spawn(self.sync(), read=True))
        view.agenda_disconnect_requested.connect(self.disconnect)
        view.routine_day_requested.connect(self.select_day)

    def _spawn(self, coroutine, *, read=False):
        if self._closed or not self._visible:
            coroutine.close()
            return
        task = asyncio.create_task(coroutine)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        if read:
            self._reads.add(task)
            task.add_done_callback(self._reads.discard)

    def select_day(self, day):
        self.day = day
        self._spawn(self.refresh(), read=True)

    async def refresh(self, *, update_stale=False):
        if self._closed or not self._visible:
            return
        self._generation += 1
        generation = self._generation
        try:
            snapshot = await self.facade.get_agenda_day(day=self.day)
            if self._closed or not self._visible or generation != self._generation:
                return
            self.snapshot = snapshot
            self.view.set_agenda(snapshot)
            if update_stale and snapshot is not None and snapshot.connected and snapshot.stale:
                await self.sync()
        except asyncio.CancelledError:
            raise
        except Exception:
            if not self._closed and self._visible and generation == self._generation:
                self.view.show_agenda_error("No pude leer la agenda guardada. Puedes intentar actualizarla.")

    async def sync(self):
        if self._syncing or self._closed or not self._visible:
            return
        self._syncing = True
        try:
            await self.facade.sync_agenda()
            await self.refresh()
            if self.on_changed is not None and not self._closed:
                self.on_changed()
        except asyncio.CancelledError:
            raise
        except AgendaError:
            await self.refresh()
        except Exception:
            if not self._closed and self._visible:
                self.view.show_agenda_error("No pude actualizar la agenda. La última copia sigue guardada.")
        finally:
            self._syncing = False

    def _open(self, dialog):
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self._dialogs.add(dialog)
        dialog.finished.connect(lambda _: self._dialogs.discard(dialog))
        dialog.open()

    def connect(self):
        if self.snapshot is None or self._closed or not self._visible:
            return
        dialog = AgendaConnectDialog(self.view)
        version = self.snapshot.version
        dialog.submitted.connect(lambda url: self._spawn(self._connect(dialog, url, version)))
        self._open(dialog)

    async def _connect(self, dialog, url, version):
        if not isValid(dialog) or dialog._saving:
            return
        dialog.set_busy(True)
        try:
            await self.facade.connect_agenda(url, version)
            if isValid(dialog):
                dialog.clear_private_data()
                dialog.accept()
            await self.refresh()
            if self.on_changed is not None and not self._closed:
                self.on_changed()
        except asyncio.CancelledError:
            raise
        except AgendaError as error:
            if isValid(dialog) and self._visible and not self._closed:
                dialog.error.setText(str(error))
        except Exception:
            if isValid(dialog) and self._visible and not self._closed:
                dialog.error.setText("No pude confirmar la conexión. Actualiza la agenda para revisar su estado.")
        finally:
            if isValid(dialog):
                dialog.set_busy(False)

    def disconnect(self):
        if self.snapshot is None or not self.snapshot.connected or self._closed or not self._visible:
            return
        version = self.snapshot.version
        box = QMessageBox(QMessageBox.Icon.Question, "Desconectar Brightspace",
            "Se borrarán el enlace y la copia de fechas guardada en Shoko. Tu calendario de Brightspace no cambia.", parent=self.view)
        box.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel)
        box.button(QMessageBox.StandardButton.Yes).setText("Desconectar")
        box.button(QMessageBox.StandardButton.Cancel).setText("Conservar")
        box.setDefaultButton(QMessageBox.StandardButton.Cancel)
        box.finished.connect(lambda result: self._spawn(self._disconnect(version))
            if result == QMessageBox.StandardButton.Yes else None)
        self._open(box)

    async def _disconnect(self, version):
        try:
            await self.facade.disconnect_agenda(version)
            await self.refresh()
            if self.on_changed is not None and not self._closed:
                self.on_changed()
        except asyncio.CancelledError:
            raise
        except Exception:
            await self.refresh()
            if self._visible and not self._closed:
                self.view.show_agenda_error("La conexión cambió. Revisa el estado actual antes de desconectarla.")

    def _purge(self):
        self.snapshot = None
        self.view.set_agenda(None)
        for dialog in tuple(self._dialogs):
            if isValid(dialog):
                if isinstance(dialog, AgendaConnectDialog):
                    dialog.clear_private_data()
                    dialog.set_busy(False)
                dialog.reject()
        self._dialogs.clear()

    def on_shown(self):
        if self._closed or self._visible:
            return
        self._visible = True
        self._spawn(self.refresh(update_stale=True), read=True)

    def on_hidden(self):
        if self._closed:
            return
        self._visible = False
        self._generation += 1
        for task in tuple(self._reads):
            task.cancel()
        self._purge()

    async def aclose(self):
        self._closed, self._visible = True, False
        self._generation += 1
        for task in tuple(self._tasks):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*tuple(self._tasks), return_exceptions=True)
        self._purge()
