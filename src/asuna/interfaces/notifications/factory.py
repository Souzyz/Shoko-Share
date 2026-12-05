"""Selección del adapter de notificaciones por configuración.

`backend: auto` decide con una función de detección SUSTITUIBLE (regla
Pre-Pi: nada de ramas por plataforma dispersas en la lógica): Windows →
toast nativo; cualquier otro sistema → consola. La estrategia para
Raspberry (notify-send + systemd) llegará en su propio bloque con la
orden del usuario.
"""

from __future__ import annotations

import os

from asuna.config.settings import NotificationsSettings
from asuna.interfaces.notifications.base import NotificationAdapter
from asuna.interfaces.notifications.console import ConsoleNotificationAdapter
from asuna.interfaces.notifications.windows_toast import WindowsToastAdapter


def _running_on_windows() -> bool:
    """Detección de plataforma como dependencia sustituible."""
    return os.name == "nt"


def build_notification_adapter(
    notifications: NotificationsSettings,
) -> NotificationAdapter:
    if notifications.backend == "console":
        return ConsoleNotificationAdapter()
    if notifications.backend == "toast":
        return WindowsToastAdapter()
    # auto
    if _running_on_windows():
        return WindowsToastAdapter()
    return ConsoleNotificationAdapter()
