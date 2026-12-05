"""Movimiento de Desktop, solo hilo GUI. Preferencia al arrancar y override
de esta ejecución; nunca escribe ajustes del sistema ni del perfil del usuario.
Windows: SPI_GETCLIENTAREAANIMATION. Otras plataformas: hint del estilo Qt,
que no certifica la integración de cada escritorio. Sin sondeo en segundo plano.
"""

from __future__ import annotations

_reduced = False
_events = None


def changes():
    """Bus Qt perezoso; sus conexiones a QObjects se retiran al destruirlos."""
    global _events
    if _events is None:
        from PySide6.QtCore import QObject, Signal

        class MotionEvents(QObject):
            changed = Signal(bool)

        _events = MotionEvents()
    return _events.changed


def set_reduced_motion(value: bool) -> None:
    global _reduced
    value = bool(value)
    if value != _reduced:
        _reduced = value
        if _events is not None:
            _events.changed.emit(value)


def reduced_motion() -> bool:
    return _reduced


def system_reduced_motion(app) -> bool:
    """Lectura local, sin SET. Ante fallo de detección, quieto por seguridad."""
    import sys

    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        enabled = wintypes.BOOL()
        try:
            api = ctypes.WinDLL("user32", use_last_error=True).SystemParametersInfoW
            api.argtypes = [wintypes.UINT, wintypes.UINT, ctypes.c_void_p, wintypes.UINT]
            api.restype = wintypes.BOOL
            if api(0x1042, 0, ctypes.byref(enabled), 0):  # GETCLIENTAREAANIMATION
                return not bool(enabled.value)
        except (OSError, AttributeError):
            pass
        return True
    from PySide6.QtWidgets import QStyle
    return not bool(app.style().styleHint(QStyle.StyleHint.SH_Widget_Animate))


def initialize(app) -> None:
    set_reduced_motion(system_reduced_motion(app))
