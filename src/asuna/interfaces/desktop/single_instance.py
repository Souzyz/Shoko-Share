"""Protección de una sola instancia Desktop, por usuario y sin admin.

En Windows usa un named mutex en el namespace de sesión `Local\\` (por login,
sin privilegios elevados), que el sistema libera automáticamente si el proceso
muere (sin lock huérfano). Una segunda instancia no puede adquirirlo y debe
salir limpiamente. Es inyectable/falsa en pruebas y la CLI JAMÁS lo usa.

Alcance honesto: acota instancias dentro de la sesión interactiva de Windows
del usuario; NO es una exclusión global entre sesiones RDP distintas.
"""

from __future__ import annotations

import sys
from typing import Protocol, runtime_checkable

from asuna.identidad import NOMBRE_PERSONAJE

# Texto VISIBLE del aviso de segunda instancia (personaje). El mutex de abajo
# conserva su nombre técnico `ASUNA-Desktop`: contrato del sistema.
ALREADY_OPEN_MESSAGE = f"{NOMBRE_PERSONAJE} ya está abierta."


@runtime_checkable
class SingleInstanceGuard(Protocol):
    def acquire(self) -> bool:
        """True si esta instancia tomó el candado; False si ya hay otra."""

    def release(self) -> None:
        """Libera el candado. Idempotente."""


class InMemoryGuard:
    """Guard falso para pruebas: comparte un registro (set) entre instancias
    para simular la exclusión sin tocar el sistema operativo."""

    def __init__(self, registry: set[str], name: str = "asuna-desktop") -> None:
        self._registry = registry
        self._name = name
        self._held = False

    def acquire(self) -> bool:
        if self._name in self._registry:
            return False
        self._registry.add(self._name)
        self._held = True
        return True

    def release(self) -> None:
        if self._held:
            self._registry.discard(self._name)
            self._held = False


class WindowsMutexGuard:
    """Named mutex por usuario (`Local\\ASUNA-Desktop`). En plataformas no
    Windows, `acquire()` devuelve True (la protección no aplica ahí)."""

    _ERROR_ALREADY_EXISTS = 183

    def __init__(self, name: str = "ASUNA-Desktop") -> None:
        self._name = f"Local\\{name}"
        self._handle: int | None = None

    def acquire(self) -> bool:
        if sys.platform != "win32":
            return True
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.windll.kernel32
        kernel32.CreateMutexW.restype = wintypes.HANDLE
        kernel32.CreateMutexW.argtypes = [
            wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR
        ]
        handle = kernel32.CreateMutexW(None, True, self._name)
        last_error = kernel32.GetLastError()
        if not handle:
            return False
        if last_error == self._ERROR_ALREADY_EXISTS:
            kernel32.CloseHandle(handle)
            return False
        self._handle = handle
        return True

    def release(self) -> None:
        if self._handle is not None:
            import ctypes

            ctypes.windll.kernel32.CloseHandle(self._handle)
            self._handle = None
