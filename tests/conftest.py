"""Fixtures compartidos. La suite corre sin red y sin credenciales reales."""

from __future__ import annotations

import logging
import os

import pytest

# Las pruebas de la interfaz Desktop corren con el plugin Qt headless
# `offscreen` (en Windows y en WSL). No afecta a la generación de capturas,
# que se ejecuta aparte con el plugin nativo. Se fija antes de crear cualquier
# QApplication (al importar los módulos de prueba).
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

# Loggers cuyo estado global se aísla entre pruebas.
_ISOLATED_LOGGERS = ("asuna", "asuna_prueba")


# Variables de CONTROL de los smokes reales (C10.7): son el doble candado y
# el pin del artefacto, así que las pruebas marcadas `desktop_smoke` las
# CONSERVAN (se leen en runtime, no en import); cualquier otra ASUNA_* se
# elimina igual en todas las pruebas.
SMOKE_CONTROL_VARS = (
    "ASUNA_SMOKE_CONFIRM",
    "ASUNA_SMOKE_EXE",
    "ASUNA_SMOKE_MANIFEST_SHA256",
)


def _vars_preservadas(request) -> tuple[str, ...]:  # noqa: ANN001
    """Qué variables ASUNA_* conserva el aislamiento para esta prueba:
    solo las de control de smokes y solo bajo el marker `desktop_smoke`."""
    if request.node.get_closest_marker("desktop_smoke") is not None:
        return SMOKE_CONTROL_VARS
    return ()


@pytest.fixture(autouse=True)
def clean_asuna_env(request, monkeypatch: pytest.MonkeyPatch) -> None:
    """Aísla cada prueba de variables ASUNA_* presentes en la máquina."""
    preservadas = _vars_preservadas(request)
    for name in list(os.environ):
        if name.startswith("ASUNA_") and name not in preservadas:
            monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def isolate_logging_state():
    """Restaura handlers, nivel y propagación de los loggers del proyecto
    después de cada prueba, para que ninguna dependa del orden de ejecución."""
    saved: dict[str, tuple[list[logging.Handler], int, bool]] = {}
    for name in _ISOLATED_LOGGERS:
        logger = logging.getLogger(name)
        saved[name] = (list(logger.handlers), logger.level, logger.propagate)
    yield
    for name, (handlers, level, propagate) in saved.items():
        logger = logging.getLogger(name)
        for handler in logger.handlers:
            if handler not in handlers:
                handler.close()
        logger.handlers = handlers
        logger.setLevel(level)
        logger.propagate = propagate
