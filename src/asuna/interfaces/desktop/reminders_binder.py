"""Adapter Qt entre `RemindersController` (lógica pura) y la vista Brasa.

Es el `RemindersViewPort` del controlador: recibe `RemindersSnapshot` y los empuja
a la vista. Conecta (una sola vez) las señales de intención de la vista a las
acciones del controlador. Una excepción de render se aísla: jamás repite un
Command ya aplicado ni rompe al controlador. No conserva snapshots ni contenido
en atributos persistentes ni en logs.

No toca el riel (brasa/chip): la disponibilidad es global y la mantiene el binder
de Conversación (que también reacciona a `PROVIDER_AVAILABILITY_CHANGED`); la
atención de una confirmación de recordatorio se muestra en la tarjeta ámbar del
tablero, no en el riel.
"""

from __future__ import annotations

import logging

from asuna.interfaces.desktop.controllers.reminders import RemindersSnapshot

logger = logging.getLogger(__name__)


class RemindersBinder:
    def __init__(self, view, *, log: logging.Logger | None = None) -> None:  # noqa: ANN001
        self._view = view
        self._log = log if log is not None else logger
        self._controller = None

    def attach(self, controller) -> None:  # noqa: ANN001
        """Conecta (una sola vez) las señales de la vista al controlador."""
        self._controller = controller
        v = self._view
        v.create_requested.connect(controller.begin_create)
        v.edit_requested.connect(controller.begin_edit)
        v.complete_requested.connect(controller.complete)
        v.cancel_requested.connect(controller.cancel_reminder)
        v.snooze_requested.connect(controller.snooze)
        v.preview_requested.connect(controller.submit_preview)
        v.confirm_requested.connect(controller.confirm)
        v.reject_requested.connect(controller.reject)
        v.cancel_editor_requested.connect(controller.cancel_editor)
        v.toggle_history_requested.connect(controller.toggle_history)
        v.reload_requested.connect(controller.refresh)
        v.load_more_requested.connect(controller.load_more)

    # ----- RemindersViewPort -----

    def render(self, snapshot: RemindersSnapshot) -> None:
        try:
            self._view.render(snapshot)
        except Exception as error:  # noqa: BLE001 - aislamiento deliberado
            self._log.error(
                "Render de recordatorios falló (%s); se aísla.",
                type(error).__name__,
            )

    def purge(self) -> None:
        try:
            self._view.purge()
        except Exception as error:  # noqa: BLE001 - aislamiento deliberado
            self._log.error(
                "Purga de recordatorios falló (%s); se aísla.",
                type(error).__name__,
            )
