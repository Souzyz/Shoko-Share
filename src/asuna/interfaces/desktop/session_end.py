"""Coordinación del FIN DE SESIÓN de Windows (logout/apagado), agnóstica de Qt.

Contrato (F-3), separado del cierre normal:

- **Salida normal** (Cerrar, bandeja, ✕): cierre coordinado completo y esperado.
  No pasa por aquí.
- **Fin de sesión de Windows**: el sistema avisa que va a cerrar la sesión. La
  señal de Qt es SOLO un disparador: se marca `session_end` (idempotente), se
  PROGRAMA una vez el cierre asíncrono por el camino normal y se DEVUELVE el
  control a Windows de inmediato. Best-effort: corre lo que Windows permita; el
  proceso puede terminarse antes de acabar.

Prohibido aquí: bucles anidados de Qt, `processEvents`, esperas síncronas o
plazos bombeados (reentrancia con qasync). La integridad ante una terminación
abrupta NO se garantiza bloqueando, sino con transacciones + WAL en la base de
datos (ver la prueba de terminación forzada).
"""

from __future__ import annotations

from collections.abc import Callable


class SessionEndCoordinator:
    """Traduce el disparador de fin de sesión en una única solicitud de cierre
    asíncrono, sin bloquear ni ocultar la ventana."""

    def __init__(self, request_close: Callable[[], None]) -> None:
        # `request_close` PROGRAMA el cierre coordinado normal (p. ej. lanzar la
        # tarea `_shutdown_and_quit`). Nunca se espera aquí.
        self._request_close = request_close
        self._session_end = False
        self._close_scheduled = False

    @property
    def session_end(self) -> bool:
        """True desde el primer disparo de fin de sesión. Lo consulta la política
        de cierre para NO ocultar la ventana a la bandeja durante un logout."""
        return self._session_end

    def on_session_end(self) -> None:
        """Disparador del fin de sesión. Idempotente: n disparos ⇒ una sola
        programación de cierre. Retorna de inmediato (no bloquea, no bombea el
        loop, no oculta): el cierre real ocurre después, best-effort."""
        self._session_end = True
        if self._close_scheduled:
            return
        self._close_scheduled = True
        self._request_close()
