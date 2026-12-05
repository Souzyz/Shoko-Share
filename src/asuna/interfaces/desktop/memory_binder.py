"""Adapter Qt entre `MemoryController` (lógica pura) y la vista Brasa
«Confianza». Es el `MemoryViewPort` del controlador: recibe `MemorySnapshot`,
lo empuja a la vista y reenvía el scrub (`purge`). Conecta las señales de
intención de la vista a las acciones del controlador UNA sola vez. Una
excepción de render/purga se aísla: jamás repite un Command ya aplicado ni
rompe al controlador. No conserva snapshots ni contenido en atributos
persistentes ni en logs."""

from __future__ import annotations

import logging

from asuna.interfaces.desktop.controllers.memory import MemorySnapshot

logger = logging.getLogger(__name__)


class MemoryBinder:
    def __init__(self, view, *, log: logging.Logger | None = None) -> None:  # noqa: ANN001
        self._view = view
        self._log = log if log is not None else logger
        self._controller = None

    def attach(self, controller) -> None:  # noqa: ANN001
        """Conecta (una sola vez) las señales de la vista al controlador."""
        self._controller = controller
        v = self._view
        v.reveal_requested.connect(controller.reveal)
        v.draft_changed.connect(controller.update_editor_draft)
        v.confirm_access_requested.connect(controller.confirm_access)
        v.cancel_access_requested.connect(controller.cancel_access)
        v.hide_detail_requested.connect(controller.hide_detail)
        v.begin_correction_requested.connect(controller.begin_correction)
        v.preview_requested.connect(controller.submit_preview)
        v.cancel_editor_requested.connect(controller.cancel_editor)
        v.confirm_requested.connect(controller.confirm)
        v.reject_requested.connect(controller.reject)
        v.cancel_correction_requested.connect(controller.cancel_correction)
        v.begin_forget_requested.connect(controller.begin_forget)
        v.confirm_forget_requested.connect(controller.confirm_forget)
        v.cancel_forget_requested.connect(controller.cancel_forget)
        v.reload_requested.connect(controller.refresh)
        v.load_more_requested.connect(controller.load_more)

    # ----- MemoryViewPort -----

    def render(self, snapshot: MemorySnapshot) -> None:
        try:
            self._view.render(snapshot)
        except Exception as error:  # noqa: BLE001 - aislamiento deliberado
            self._log.error(
                "Render de memoria falló (%s); se aísla.", type(error).__name__
            )

    def purge(self) -> None:
        try:
            self._view.purge()
        except Exception as error:  # noqa: BLE001 - aislamiento deliberado
            self._log.error(
                "Purga de memoria falló (%s); se aísla.", type(error).__name__
            )
