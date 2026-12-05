"""Reauditoría de Pixel (2026-09-08), punto 1: entorno y configuración.

Defecto reproducido: el arnés construía `AsunaSettings(_env_file=None, ...)`
creyendo que así aislaba la corrida. `_env_file=None` solo desactiva el
`.env`; las variables `ASUNA_*` del proceso padre se siguen leyendo. Pixel
demostró que presencia, streaming y modelo de reserva cambian por herencia, y
un experimento cuyo bloque de sistema y transporte dependen del entorno del
que lanza no compara nada.

`AjustesQA` toma su valor SOLO de lo que se le pasa explícitamente. Estas
pruebas hacen ambas cosas: reproducen la herencia con `AsunaSettings` y
demuestran la invariancia de `AjustesQA` bajo variables padre adversarias.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest
from pydantic import SecretStr

from asuna.config.settings import LOCAL_PROFILES, AsunaSettings
from asuna.security.secrets import generate_master_key

REPO = Path(__file__).resolve().parent.parent

# Variables padre ADVERSARIAS, todas sintéticas. Ninguna es del usuario ni del
# entorno real: se inventan aquí para probar el aislamiento.
ENTORNO_ADVERSARIO = {
    "ASUNA_PRESENCE__ENABLED": "false",
    "ASUNA_LOCAL__FALLBACK_MODEL": "modelo-de-reserva-sintetico",
    "ASUNA_LOCAL__STREAM": "true",
    "ASUNA_LOCAL__THINK": "true",
    "ASUNA_TIMEZONE": "Antarctica/Troll",
    "ASUNA_SESSION__MAX_RECENT_TURNS": "4",
    "ASUNA_CONVERSATION__MAX_TOTAL_CONTEXT_CHARS": "1234",
    "ASUNA_MEMORY__MAX_CONTEXT_CHARS": "999",
}


def _mod(nombre_corto: str):  # noqa: ANN202
    nombre = f"qa.{nombre_corto}"
    if nombre in sys.modules:
        return sys.modules[nombre]
    spec = importlib.util.spec_from_file_location(nombre, REPO / "qa" / f"{nombre_corto}.py")
    modulo = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[nombre] = modulo
    spec.loader.exec_module(modulo)
    return modulo


@pytest.fixture(scope="module")
def aj():  # noqa: ANN201
    return _mod("ajustes_qa")


def _kwargs(tmp_path: Path) -> dict:
    perfil = LOCAL_PROFILES["ligero"].model_dump()
    return {
        "master_key": SecretStr(generate_master_key()),
        "paths": {"data_dir": str(tmp_path / "data"),
                  "persona_dir": str(tmp_path / "persona")},
        "llm": {"provider": "local"},
        "local": {"perfil": "personalizado", "personalizado": perfil},
    }


class TestHerenciaDelEntorno:
    """El defecto, sobre la construcción que usaba el arnés."""

    def test_env_file_none_no_aisla(self, tmp_path: Path,
                                    monkeypatch: pytest.MonkeyPatch) -> None:
        for clave, valor in ENTORNO_ADVERSARIO.items():
            monkeypatch.setenv(clave, valor)
        heredado = AsunaSettings(_env_file=None, **_kwargs(tmp_path))
        assert heredado.presence.enabled is False
        assert heredado.local.fallback_model == "modelo-de-reserva-sintetico"
        assert heredado.local.stream is True
        assert heredado.timezone == "Antarctica/Troll"


class TestAislamiento:
    def test_invariante_bajo_variables_padre_adversarias(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, aj,  # noqa: ANN001
    ) -> None:
        limpio = aj.AjustesQA(**_kwargs(tmp_path))
        for clave, valor in ENTORNO_ADVERSARIO.items():
            monkeypatch.setenv(clave, valor)
        contaminado = aj.AjustesQA(**_kwargs(tmp_path))
        # Mismo valor efectivo en todo lo que puede mover el experimento.
        for campo in ("presence", "local", "session", "conversation", "memory"):
            assert (getattr(limpio, campo).model_dump()
                    == getattr(contaminado, campo).model_dump()), campo
        assert limpio.timezone == contaminado.timezone

    def test_los_valores_los_pone_qa_no_el_entorno(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, aj,  # noqa: ANN001
    ) -> None:
        for clave, valor in ENTORNO_ADVERSARIO.items():
            monkeypatch.setenv(clave, valor)
        ajustes = aj.AjustesQA(**_kwargs(tmp_path))
        assert ajustes.presence.enabled is True
        assert ajustes.local.stream is False
        assert ajustes.local.think is False
        assert ajustes.timezone == "America/Mexico_City"

    def test_sin_modelo_de_reserva_al_comparar(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, aj,  # noqa: ANN001
    ) -> None:
        """Comparar modelos con fallback activo mide otro modelo sin avisar."""
        monkeypatch.setenv("ASUNA_LOCAL__FALLBACK_MODEL", "modelo-de-reserva-sintetico")
        assert aj.AjustesQA(**_kwargs(tmp_path)).local.fallback_model is None

    def test_no_toca_el_entorno_del_proceso(self, tmp_path: Path, aj) -> None:  # noqa: ANN001
        import os

        antes = dict(os.environ)
        aj.AjustesQA(**_kwargs(tmp_path))
        assert dict(os.environ) == antes

    def test_lo_explicito_manda(self, tmp_path: Path, aj) -> None:  # noqa: ANN001
        kwargs = _kwargs(tmp_path)
        kwargs["presence"] = {"enabled": False}
        assert aj.AjustesQA(**kwargs).presence.enabled is False

    def test_sigue_validando_como_produccion(self, tmp_path: Path, aj) -> None:  # noqa: ANN001
        """El aislamiento no relaja el modelo: un campo desconocido falla."""
        with pytest.raises(Exception):  # noqa: B017, PT011
            aj.AjustesQA(campo_inexistente=1, **_kwargs(tmp_path))


class TestRegistroDeAjustes:
    def test_registra_lo_que_puede_mover_el_resultado(
        self, tmp_path: Path, aj,  # noqa: ANN001
    ) -> None:
        registro = aj.ajustes_efectivos(aj.AjustesQA(**_kwargs(tmp_path)))
        for clave in ("timezone", "presencia_activa", "memoria_contexto_chars",
                      "turnos_recientes_max", "contexto_chars_max", "proveedor",
                      "perfil", "modelo_solicitado", "modelo_de_reserva",
                      "stream", "think", "tool_policy", "num_ctx",
                      "max_response_tokens", "temperatura"):
            assert clave in registro, clave
        assert registro["modelo_de_reserva"] is None
        assert registro["proveedor"] == "local"

    def test_no_publica_secretos(self, tmp_path: Path, aj) -> None:  # noqa: ANN001
        ajustes = aj.AjustesQA(**_kwargs(tmp_path))
        texto = repr(aj.ajustes_efectivos(ajustes))
        assert ajustes.master_key is not None
        assert ajustes.master_key.get_secret_value() not in texto
        assert "master_key" not in texto
        assert "base_url" not in texto

    def test_el_nombre_solicitado_no_sustituye_al_reportado(
        self, tmp_path: Path, aj,  # noqa: ANN001
    ) -> None:
        """El registro dice «solicitado». Lo que el runtime reporte se toma
        del transporte observado, no de la configuración."""
        registro = aj.ajustes_efectivos(aj.AjustesQA(**_kwargs(tmp_path)))
        assert registro["modelo_solicitado"] == LOCAL_PROFILES["ligero"].model
        assert "modelo_reportado" not in registro
