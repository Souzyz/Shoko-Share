"""Adapter de consola: imprime la notificación en stdout del proceso
scheduler. Respaldo universal y salida de diagnóstico; el cuerpo llega ya
decidido por la política de privacidad (show_content)."""

from __future__ import annotations

from asuna.interfaces.notifications.base import (
    DeliveryOutcome,
    NotificationAdapter,
    NotificationView,
)


class ConsoleNotificationAdapter(NotificationAdapter):
    @property
    def name(self) -> str:
        return "console"

    async def notify(self, view: NotificationView) -> DeliveryOutcome:
        print(f"[{view.title}] {view.body}")
        return DeliveryOutcome(accepted_by_backend=True)
