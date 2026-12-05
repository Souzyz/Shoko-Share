"""Non-blocking routine editors; mutations delegate to the presentation port."""
from __future__ import annotations

import asyncio
import uuid

from PySide6.QtWidgets import QMessageBox
from PySide6.QtCore import Qt
from shiboken6 import isValid

from asuna.interfaces.desktop.views.routine import RoutineEditor, RoutinePreferencesEditor
from asuna.routine.models import RoutineError


class RoutineController:
    def __init__(self, view, facade, *, on_changed=None):
        self.view, self.facade = view, facade
        self.on_changed = on_changed
        self.snapshot = None
        self.day = None
        self._generation = 0
        self._closed = False
        self._visible = view.isVisible()
        self._tasks = set()
        self._read_tasks = set()
        self._dialogs = set()
        view.routine_create_requested.connect(self.create)
        view.routine_edit_requested.connect(self.edit)
        view.routine_finish_requested.connect(lambda ref, done: self._spawn(self._finish(ref, done)))
        view.routine_preferences_requested.connect(self.preferences)
        view.routine_day_requested.connect(self.select_day)

    def _spawn(self, coroutine, *, read=False):
        if self._closed or not self._visible:
            coroutine.close()
            return
        task = asyncio.create_task(coroutine)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        if read:
            self._read_tasks.add(task)
            task.add_done_callback(self._read_tasks.discard)

    def select_day(self, day):
        self.day = day
        self._spawn(self.refresh(), read=True)

    async def refresh(self):
        if self._closed or not self._visible:
            return
        self._generation += 1
        generation = self._generation
        try:
            snapshot = await self.facade.get_routine_day(day=self.day)
            if not self._closed and self._visible and generation == self._generation:
                self.snapshot = snapshot
                self.view.set_routine(snapshot)
        except asyncio.CancelledError:
            raise
        except Exception:
            if not self._closed and self._visible and generation == self._generation:
                self.view.show_routine_error("No pude actualizar tu plan. Tus cambios guardados siguen ahí.")

    def _open(self, dialog):
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self._dialogs.add(dialog)
        dialog.finished.connect(lambda _: self._dialogs.discard(dialog))
        dialog.open()

    def create(self, kind):
        if self.snapshot is None or self._closed or not self._visible:
            return
        dialog = RoutineEditor(self.snapshot, kind=kind, parent=self.view)
        request_id = uuid.uuid4().hex  # reused if a successful response is lost
        dialog.saved.connect(lambda draft: self._spawn(self._save(dialog,
            lambda: self.facade.create_routine(draft, request_id))))
        self._open(dialog)

    def edit(self, ref):
        if self.snapshot is None or self._closed or not self._visible:
            return
        item = next((item for item in self.snapshot.items if item.ref == ref), None)
        if item is None:
            self._spawn(self.refresh(), read=True)
            return
        dialog = RoutineEditor(self.snapshot, item=item, parent=self.view)
        dialog.saved.connect(lambda draft: self._spawn(self._save(dialog,
            lambda: self.facade.update_routine(ref, draft))))
        dialog.remove_requested.connect(lambda: self._confirm_remove(dialog, ref))
        self._open(dialog)

    def _confirm_remove(self, editor, ref):
        box = QMessageBox(QMessageBox.Icon.Question, "Eliminar pendiente",
            "¿Quieres eliminar este pendiente de tu plan?", parent=editor)
        box.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel)
        box.button(QMessageBox.StandardButton.Yes).setText("Eliminar")
        box.button(QMessageBox.StandardButton.Cancel).setText("Conservar")
        box.setDefaultButton(QMessageBox.StandardButton.Cancel)
        box.finished.connect(lambda result: self._spawn(self._save(editor,
            lambda: self.facade.remove_routine(ref))) if result == QMessageBox.StandardButton.Yes else None)
        self._open(box)

    def preferences(self):
        if self.snapshot is None or self._closed or not self._visible:
            return
        current = self.snapshot.preferences
        dialog = RoutinePreferencesEditor(current.values, self.view)
        dialog.saved.connect(lambda values: self._spawn(self._save(dialog,
            lambda: self.facade.save_routine_preferences(values, current.version))))
        self._open(dialog)

    async def _save(self, dialog, operation):
        if not isValid(dialog) or getattr(dialog, "_saving", False):
            return
        dialog.set_busy(True)
        try:
            await operation()
            if not self._closed and self.on_changed is not None:
                self.on_changed()
            if self._closed or not self._visible:
                return
            if isValid(dialog):
                dialog.accept()
            await self.refresh()
        except asyncio.CancelledError:
            raise
        except RoutineError as error:
            if not self._closed and self._visible and isValid(dialog):
                dialog.error.setText(str(error))
        except Exception:
            if not self._closed and self._visible and isValid(dialog):
                dialog.error.setText("No pude confirmar el guardado. Puedes volver a intentarlo.")
        finally:
            if isValid(dialog):
                dialog.set_busy(False)

    async def _finish(self, ref, done):
        try:
            await self.facade.finish_routine(ref, done=done)
            if not self._closed and self._visible:
                await self.refresh()
                if self.on_changed is not None:
                    self.on_changed()
        except asyncio.CancelledError:
            raise
        except Exception:
            if not self._closed and self._visible:
                await self.refresh()
                self.view.show_routine_error("No pude aplicar ese cambio. Revisa el estado actual del pendiente.")

    def _purge(self):
        self.snapshot = None
        self.view.set_routine(None)
        for dialog in tuple(self._dialogs):
            if isValid(dialog):
                if isinstance(dialog, RoutineEditor):
                    dialog.clear_private_data()
                if hasattr(dialog, "set_busy"):
                    dialog.set_busy(False)
                dialog.reject()
        self._dialogs.clear()

    def on_shown(self):
        if self._closed or self._visible:
            return
        self._visible = True
        self._spawn(self.refresh(), read=True)

    def on_hidden(self):
        if self._closed:
            return
        self._visible = False
        self._generation += 1
        for task in tuple(self._read_tasks):
            task.cancel()
        # Submitted writes may finish, but cannot repaint a hidden surface.
        self._purge()

    async def aclose(self):
        self._closed = True
        self._visible = False
        self._generation += 1
        for task in tuple(self._tasks):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*tuple(self._tasks), return_exceptions=True)
        self._purge()
