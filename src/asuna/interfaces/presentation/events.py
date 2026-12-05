"""Bus de eventos in-process mínimo (reactividad §7 del diseño).

Señales tipadas + un poll acotado (que vive en la capa de UI) cubren la
reactividad sin un event bus complejo. Este bus solo notifica QUÉ cambió; la
interfaz decide qué Query re-ejecutar. No transporta contenido.

Robustez: la excepción de UN subscriber (p. ej. un widget visual defectuoso)
JAMÁS convierte una mutación ya confirmada en un fallo aparente. `emit` aísla
cada callback: registra el tipo de error (sin contenido) y sigue notificando a
los demás. `unsubscribe` evita listeners huérfanos.
"""

from __future__ import annotations

import enum
import logging
from collections import defaultdict
from collections.abc import Callable

logger = logging.getLogger(__name__)


class EventKind(str, enum.Enum):
    REMINDERS_CHANGED = "reminders_changed"
    MEMORY_CHANGED = "memory_changed"
    PROPOSAL_PENDING_CHANGED = "proposal_pending_changed"
    BUDGET_CHANGED = "budget_changed"
    PROVIDER_AVAILABILITY_CHANGED = "provider_availability_changed"
    # C9: transición REAL del runtime Desktop (terminación inesperada de la
    # tarea del scheduler). Jamás un temporizador, sonda ni polling.
    RUNTIME_STATE_CHANGED = "runtime_state_changed"
    RESTORE_STATE_CHANGED = "restore_state_changed"
    WINDOW_STATE_CHANGED = "window_state_changed"
    # Manos: cambió una tarea de PC (estado, paso o informe). Payload: solo
    # el id de la tarea; se emite desde el hilo del bucle.
    HANDS_TASK_CHANGED = "hands_task_changed"


class EventBus:
    """Publicación/suscripción síncrona y aislada. Los callbacks se invocan en
    el hilo que emite; en la UI, el adaptador Qt los reenvía a señales."""

    def __init__(self) -> None:
        self._subs: dict[EventKind, list[Callable[[object], None]]] = (
            defaultdict(list)
        )

    def subscribe(
        self, kind: EventKind, callback: Callable[[object], None]
    ) -> Callable[[], None]:
        """Suscribe un callback y devuelve una función para desuscribirlo (evita
        listeners huérfanos cuando un widget se destruye)."""
        self._subs[kind].append(callback)

        def _unsubscribe() -> None:
            self.unsubscribe(kind, callback)

        return _unsubscribe

    def unsubscribe(
        self, kind: EventKind, callback: Callable[[object], None]
    ) -> None:
        subscribers = self._subs.get(kind)
        if subscribers is not None:
            try:
                subscribers.remove(callback)
            except ValueError:
                pass

    def emit(self, kind: EventKind, payload: object = None) -> None:
        """Notifica a todos los subscribers. Una excepción en uno se aísla: se
        registra su tipo (sin contenido) y se continúa con los demás. Nunca se
        propaga al Command que ya confirmó la mutación."""
        for callback in list(self._subs.get(kind, ())):
            try:
                callback(payload)
            except Exception as error:  # noqa: BLE001 - aislamiento deliberado
                logger.error(
                    "Subscriber de %s falló (%s); se aísla y se continúa.",
                    kind.value,
                    type(error).__name__,
                )
