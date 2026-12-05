"""Smoke manual OPT-IN del toast real de Windows. JAMÁS corre en pytest
normal ni lanza PowerShell en la suite.

Doble candado:
1. Marker `manual_smoke`, excluido por `addopts` en pyproject.toml.
2. Aunque se seleccione el marker, se omite salvo ASUNA_SMOKE_TOAST=1.

Ejecución manual (solo en Windows, muestra un toast real genérico, sin
contenido personal):

    ASUNA_SMOKE_TOAST=1 pytest -m manual_smoke tests/test_toast_smoke.py
"""

from __future__ import annotations

import os

import pytest

pytestmark = pytest.mark.manual_smoke

_ENABLED = os.environ.get("ASUNA_SMOKE_TOAST") == "1" and os.name == "nt"


@pytest.mark.skipif(
    not _ENABLED,
    reason=(
        "smoke de toast deshabilitado: exige ASUNA_SMOKE_TOAST=1 y Windows"
    ),
)
async def test_real_windows_toast() -> None:
    from asuna.interfaces.notifications.base import NotificationView
    from asuna.interfaces.notifications.windows_toast import (
        WindowsToastAdapter,
    )

    adapter = WindowsToastAdapter()
    outcome = await adapter.notify(
        NotificationView(
            title="Shoko",
            body="Tienes un recordatorio de Shoko.",  # genérico a propósito
            reminder_id="smoke",
            occurrence_id="smoke:manual",
        )
    )
    # Semántica honesta: esto demuestra únicamente que Windows ACEPTÓ la
    # solicitud; verifica con tus ojos que el toast apareció.
    assert outcome.accepted_by_backend is True
