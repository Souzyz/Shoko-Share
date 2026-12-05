"""Adapter falso de notificaciones para pruebas: determinista, con guion
de resultados y captura en memoria. Jamás toca el sistema."""

from __future__ import annotations

from collections.abc import Sequence

from asuna.interfaces.notifications.base import (
    DeliveryOutcome,
    NotificationAdapter,
    NotificationView,
)


class FakeNotificationAdapter(NotificationAdapter):
    def __init__(
        self, script: Sequence[DeliveryOutcome] | None = None
    ) -> None:
        self._script = list(script or [])
        self.views: list[NotificationView] = []

    @property
    def name(self) -> str:
        return "fake"

    async def notify(self, view: NotificationView) -> DeliveryOutcome:
        self.views.append(view)
        if self._script:
            return self._script.pop(0)
        return DeliveryOutcome(accepted_by_backend=True)
