"""Smoke manual OPT-IN contra el runtime local real (Ollama). JAMÁS corre
en pytest normal.

Doble candado:
1. Marker `local_smoke`, excluido por `addopts` en pyproject.toml.
2. Aunque se seleccione el marker, se omite salvo que exista
   ASUNA_SMOKE_LOCAL=1 en el entorno.

Requisitos previos (manuales, fuera de este repositorio): Ollama iniciado
en 127.0.0.1:11434 y el modelo configurado (`local.model`) ya descargado.
No necesita clave de API ni internet. Ejecución manual:

    ASUNA_SMOKE_LOCAL=1 pytest -m local_smoke tests/test_local_smoke.py
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

pytestmark = pytest.mark.local_smoke

REPO_PERSONA_DIR = Path(__file__).resolve().parent.parent / "persona"

_ENABLED = os.environ.get("ASUNA_SMOKE_LOCAL") == "1"


@pytest.mark.skipif(
    not _ENABLED,
    reason="smoke local deshabilitado: exige ASUNA_SMOKE_LOCAL=1 en el entorno",
)
async def test_real_local_conversation(tmp_path: Path) -> None:
    from asuna.app import build_app
    from asuna.config.settings import AsunaSettings
    from asuna.storage.repos.usage_costs import UsageCostsRepo

    settings = AsunaSettings(  # type: ignore[call-arg]
        paths={"data_dir": tmp_path / "data", "persona_dir": REPO_PERSONA_DIR},
        llm={"provider": "local"},  # el runtime corre en loopback
    )
    app = await build_app(settings)
    try:
        reply = await app.conversation.handle(
            "smoke-local", "Responde únicamente: holal usuario"
        )
        assert reply.text
        assert reply.provider == "local"
        assert reply.usage.input_tokens > 0
        assert reply.usage.output_tokens > 0
        assert reply.usage.estimated_cost_mxn == 0.0  # el local no factura
        assert reply.usage_recorded is True

        # Telemetría: la fila quedó con costo 0, modelo real y latencia.
        rows = await UsageCostsRepo(app.db).list_day(
            (await app.budget.snapshot()).day
        )
        assert len(rows) == 1
        assert rows[0].provider == "local"
        assert rows[0].cost_mxn == 0.0
        assert rows[0].model  # modelo reportado por el runtime
        assert rows[0].latency_ms is not None and rows[0].latency_ms >= 0
    finally:
        await app.close()
