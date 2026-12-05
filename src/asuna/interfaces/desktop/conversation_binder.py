"""Adapter Qt entre `ConversationController` (lógica pura) y la vista Brasa.

Es el `ConversationViewPort` del controlador: recibe `ConversationSnapshot` y los
empuja a la vista Y a la brasa/chip del riel. Conecta las señales de intención de
la vista a las acciones del controlador. Limpia el campo de entrada SOLO cuando
`controller.send()` acepta realmente (devuelve True). Una excepción de render se
aísla: jamás repite un Command ya aplicado ni rompe al controlador. No conserva
snapshots ni texto en atributos persistentes ni en logs.
"""

from __future__ import annotations

import logging
from collections.abc import Callable

from asuna.interfaces.desktop.controllers.conversation import ConversationSnapshot

logger = logging.getLogger(__name__)


class ConversationBinder:
    def __init__(
        self,
        view,  # noqa: ANN001 - ConversationView (Qt)
        *,
        on_ember: Callable[[str], None],
        on_chip: Callable[[str], None],
        log: logging.Logger | None = None,
    ) -> None:
        self._view = view
        self._on_ember = on_ember
        self._on_chip = on_chip
        self._log = log if log is not None else logger
        self._controller = None

    def attach(self, controller) -> None:  # noqa: ANN001
        """Conecta (una sola vez) las señales de la vista al controlador."""
        self._controller = controller
        self._view.send_requested.connect(self._on_send)
        self._view.new_session_requested.connect(controller.new_session)
        self._view.delete_session_requested.connect(controller.delete_session)
        self._view.session_selected.connect(controller.select_session)
        self._view.confirm_requested.connect(controller.confirm)
        self._view.reject_requested.connect(controller.reject)
        if hasattr(self._view, "attach_pdf_requested"):
            self._view.attach_pdf_requested.connect(controller.attach_pdf)
            self._view.remove_pdf_requested.connect(controller.remove_pdf)

    # ----- ConversationViewPort -----

    def render(self, snapshot: ConversationSnapshot) -> None:
        # Una excepción visual NO debe propagarse al controlador (el Command ya
        # se aplicó antes de renderizar). Se aísla y se registra sin contenido.
        try:
            self._view.render(snapshot)
        except Exception as error:  # noqa: BLE001 - aislamiento deliberado
            self._log.error(
                "Render de conversación falló (%s); se aísla.",
                type(error).__name__,
            )
        try:
            self._on_ember(self._ember_state(snapshot))
            self._on_chip(snapshot.disponibilidad)
        except Exception as error:  # noqa: BLE001
            self._log.error(
                "Actualización del riel falló (%s).", type(error).__name__
            )

    # ----- intención -----

    def present_study_result(self, source):
        self._view.study_result.emit(source)

    def present_avatar_gesture(self, gesture) -> None:
        # El boot entrega ESTE port al controlador, no la vista directamente.
        # No alterar ni repetir el turno si falla su actuación cosmética.
        try:
            consumer = getattr(self._view, 'present_avatar_gesture', None)
            if consumer is not None:
                consumer(gesture)
        except Exception as error:
            self._log.warning('Actuación visual no disponible (%s).', type(error).__name__)

    def _on_send(self, text: str) -> None:
        if self._controller is None:
            return
        accepted = self._controller.send(text)
        if accepted:
            voice = getattr(self._view, "_voice_output", None)
            if voice is not None:
                # Record the accepted draft before clearing changes its revision.
                # Diagnostics must never turn an already accepted send into a retry.
                try:
                    voice.note_send_accepted(self._view.draft_revision())
                except Exception as error:
                    self._log.warning("Medición de voz no disponible (%s).", type(error).__name__)
            self._view.clear_input()  # solo se limpia si el controlador aceptó
            self._view.follow_latest_on_send()

    def present_admitted_response(self, text: str) -> None:
        try:
            consumer = getattr(self._view, "present_admitted_response", None)
            if consumer is not None:
                consumer(text)
        except Exception as error:
            self._log.warning("Voz no disponible (%s).", type(error).__name__)

    def open_speech_turn(self):
        return self._view.open_speech_turn()

    @staticmethod
    def _ember_state(snapshot: ConversationSnapshot) -> str:
        if snapshot.pensando:
            return "pensando"
        if snapshot.confirmacion is not None:
            return "atencion"
        if snapshot.disponibilidad in ("sin_conexion", "no_disponible"):
            return "sin_conexion"
        return "serena"
