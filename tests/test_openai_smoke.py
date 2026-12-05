"""Smoke manual OPT-IN contra OpenAI real. JAMÁS corre en pytest normal.

Doble candado:
1. Marker `manual_smoke`, excluido por `addopts` en pyproject.toml.
2. Aunque se seleccione el marker, se omite salvo que existan
   ASUNA_SMOKE_OPENAI=1 y ASUNA_LLM__API_KEY en el entorno.

Ejecución manual (con la clave configurada localmente en `.env` o entorno,
nunca pegada en chats, commits ni archivos versionados):

    ASUNA_SMOKE_OPENAI=1 pytest -m manual_smoke tests/test_openai_smoke.py
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

pytestmark = pytest.mark.manual_smoke

REPO_PERSONA_DIR = Path(__file__).resolve().parent.parent / "persona"

_ENABLED = (
    os.environ.get("ASUNA_SMOKE_OPENAI") == "1"
    and bool(os.environ.get("ASUNA_LLM__API_KEY"))
)


@pytest.mark.skipif(
    not _ENABLED,
    reason=(
        "smoke real deshabilitado: exige ASUNA_SMOKE_OPENAI=1 y "
        "ASUNA_LLM__API_KEY en el entorno"
    ),
)
async def test_real_openai_conversation(tmp_path: Path) -> None:
    from asuna.app import build_app
    from asuna.config.settings import AsunaSettings

    settings = AsunaSettings(  # type: ignore[call-arg]
        paths={"data_dir": tmp_path / "data", "persona_dir": REPO_PERSONA_DIR},
        llm={"provider": "openai"},  # la clave llega del entorno
    )
    app = await build_app(settings)
    try:
        reply = await app.conversation.handle(
            "smoke-manual", "Responde únicamente: holal usuario"
        )
        assert reply.text
        assert reply.provider == "openai"
        assert reply.usage.input_tokens > 0
        assert reply.usage.output_tokens > 0
        assert reply.usage.estimated_cost_mxn > 0
        assert reply.usage_recorded is True
    finally:
        await app.close()
