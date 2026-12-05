"""Adapter Qt entre `StatusController` (lógica pura) y la vista Estado
«Serenidad». Es el `StatusViewPort` del controlador: recibe `StatusSnapshot`,
lo empuja a la vista y reenvía la purga. Conecta la ÚNICA intención de la
vista (`actualizar_requested` → `refresh`) exactamente una vez. Una excepción
de render/purga se aísla; jamás rompe al controlador. No conserva snapshots
ni cifras en atributos persistentes ni en logs."""

from __future__ import annotations

import logging

from asuna.interfaces.desktop.controllers.status import StatusSnapshot

logger = logging.getLogger(__name__)


class StatusBinder:
    def __init__(self, view, *, log: logging.Logger | None = None) -> None:  # noqa: ANN001
        self._view = view
        self._log = log if log is not None else logger
        self._controller = None

    def attach(self, controller) -> None:  # noqa: ANN001
        """Conecta (una sola vez) la intención de la vista al controlador."""
        self._controller = controller
        self._view.actualizar_requested.connect(controller.refresh)

    # ----- StatusViewPort -----

    def render(self, snapshot: StatusSnapshot) -> None:
        try:
            self._view.render(snapshot)
        except Exception as error:  # noqa: BLE001 - aislamiento deliberado
            self._log.error(
                "Render de Estado falló (%s); se aísla.", type(error).__name__
            )

    def purge(self) -> None:
        try:
            self._view.purge()
        except Exception as error:  # noqa: BLE001 - aislamiento deliberado
            self._log.error(
                "Purga de Estado falló (%s); se aísla.", type(error).__name__
            )
