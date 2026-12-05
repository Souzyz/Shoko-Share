"""Coordinador de arranque, agnóstico del framework y comprobable sin Qt.

Serializa los intentos de arranque (Reintentar del Gate): mientras hay un boot
en curso, un segundo intento se IGNORA (devuelve None), de modo que un doble
clic no lanza dos boots simultáneos. Cualquier excepción inesperada de arranque
se propaga con el flag ya liberado; la capa Qt hace la limpieza segura.
"""

from __future__ import annotations

from asuna.interfaces.desktop.lifecycle import DesktopLifecycle, StartResult


class BootController:
    def __init__(self, lifecycle: DesktopLifecycle) -> None:
        self._lifecycle = lifecycle
        self._booting = False

    @property
    def booting(self) -> bool:
        return self._booting

    async def boot(self) -> StartResult | None:
        """Arranca o reintenta. Devuelve el `StartResult`, o None si ya había un
        arranque en curso (doble clic ignorado). Una excepción de arranque se
        propaga; el flag queda liberado para poder reintentar."""
        if self._booting:
            return None
        self._booting = True
        try:
            return await self._lifecycle.start()
        finally:
            self._booting = False
