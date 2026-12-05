"""CL-2 (cerebro local): perfiles locales tipados `ligero` / `calidad` /
`personalizado`, coherencia sin selección opaca, `num_ctx` acotado por el
presupuesto de contexto y opciones de generación aplicadas por el proveedor."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError

from asuna.app import build_provider
from asuna.config.settings import (
    CHARS_PER_TOKEN_CONSERVATIVE,
    LOCAL_PROFILES,
    AsunaSettings,
    LocalProfile,
    LocalSettings,
)
from asuna.llm.models import ChatMessage, LLMRequest
from asuna.llm.providers.local import LocalProvider

REPO = Path(__file__).resolve().parent.parent


def make_settings(**kwargs: object) -> AsunaSettings:
    kwargs.setdefault("_env_file", None)
    return AsunaSettings(**kwargs)  # type: ignore[arg-type]


def _sintetico():  # noqa: ANN202
    nombre = "qa.ollama_sintetico"
    if nombre in sys.modules:
        return sys.modules[nombre]
    spec = importlib.util.spec_from_file_location(nombre, REPO / "qa" / "ollama_sintetico.py")
    modulo = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[nombre] = modulo
    spec.loader.exec_module(modulo)
    return modulo


def peticion(max_tokens: int = 1024) -> LLMRequest:
    return LLMRequest(
        system="Persona sintetica.",
        messages=(ChatMessage(role="user", content="hola"),),
        max_tokens=max_tokens,
        timeout_s=5.0,
    )


class TestCatalogo:
    def test_defaults_yaml_usa_ligero_con_qwen35_4b(self) -> None:
        settings = make_settings()
        assert settings.local.perfil == "ligero"
        perfil = settings.local.effective_profile()
        assert perfil.model == "qwen3.5:4b"
        assert perfil.num_ctx == 8192
        assert (perfil.connect_timeout_s, perfil.generation_timeout_s) == (5.0, 120.0)
        assert perfil.think is False and perfil.images is False
        assert perfil.tool_policy == "suggest_memory_only"
        assert settings.local.fallback_model is None

    def test_calidad_queda_preparado_para_qwen35_9b_sin_validar(self) -> None:
        perfil = LocalSettings(perfil="calidad").effective_profile()
        assert perfil.model == "qwen3.5:9b"
        assert perfil.num_ctx == 8192  # presupuesto conservador para 8 GB
        assert perfil.generation_timeout_s == 180.0
        assert perfil.max_response_tokens == 768

    def test_catalogo_cerrado(self) -> None:
        assert set(LOCAL_PROFILES) == {"ligero", "calidad"}
        with pytest.raises(ValidationError):
            LocalSettings(perfil="turbo")  # type: ignore[arg-type]

    def test_opciones_de_generacion_explicitas(self) -> None:
        opciones = LOCAL_PROFILES["ligero"].generation_options()
        assert opciones == {
            "num_ctx": 8192, "temperature": 0.7, "top_p": 0.9, "top_k": 40,
            "repeat_penalty": 1.1,
        }
        con_semilla = LocalProfile(
            model="m", num_ctx=4096, connect_timeout_s=1, generation_timeout_s=10,
            keep_alive="0", temperature=0.0, top_p=1.0, top_k=1, repeat_penalty=1.0,
            seed=7, max_response_tokens=64, max_response_chars=256,
        )
        assert con_semilla.generation_options()["seed"] == 7


class TestPersonalizado:
    def test_claves_legadas_alimentan_personalizado(self) -> None:
        local = LocalSettings(model="qwen3:4b", timeout_s=240, think=True, keep_alive="5m")
        assert local.perfil == "personalizado"
        perfil = local.effective_profile()
        assert perfil.model == "qwen3:4b"
        assert perfil.generation_timeout_s == 240.0
        assert perfil.think is True and perfil.keep_alive == "5m"
        assert perfil.num_ctx == 8192

    def test_bloque_personalizado_manda_sobre_las_legadas(self) -> None:
        bloque = dict(
            model="granite4:3b", num_ctx=4096, connect_timeout_s=2, generation_timeout_s=60,
            keep_alive="0", temperature=0.2, top_p=0.8, top_k=20, repeat_penalty=1.0,
            max_response_tokens=256, max_response_chars=2000,
        )
        local = LocalSettings(perfil="personalizado", personalizado=bloque)  # type: ignore[arg-type]
        assert local.effective_profile().model == "granite4:3b"
        assert local.effective_profile().num_ctx == 4096

    def test_legada_fuera_de_rango_falla_al_cargar(self) -> None:
        with pytest.raises(ValidationError, match="personalizado inválido"):
            LocalSettings(timeout_s=5000)


class TestCoherenciaSinOpacidad:
    def test_catalogo_rechaza_claves_legadas_cambiadas(self) -> None:
        with pytest.raises(ValidationError, match="local.perfil=personalizado"):
            LocalSettings(perfil="ligero", model="qwen3:4b")
        with pytest.raises(ValidationError, match="timeout_s"):
            LocalSettings(perfil="calidad", timeout_s=240)

    def test_catalogo_admite_legadas_identicas_a_su_default(self) -> None:
        local = LocalSettings(perfil="ligero", model="qwen3.5:4b", timeout_s=120.0)
        assert local.effective_profile().model == "qwen3.5:4b"

    def test_bloque_personalizado_bajo_catalogo_es_error(self) -> None:
        with pytest.raises(ValidationError, match="local.personalizado solo"):
            LocalSettings(perfil="ligero", personalizado=LOCAL_PROFILES["calidad"])

    def test_env_model_bajo_ligero_no_se_ignora_en_silencio(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ASUNA_LOCAL__MODEL", "qwen3:4b")
        with pytest.raises(ValidationError, match="no se ignoran en silencio"):
            make_settings()

    def test_env_perfil_calidad_sin_tocar_legadas(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ASUNA_LOCAL__PERFIL", "calidad")
        assert make_settings().local.effective_profile().model == "qwen3.5:9b"

    def test_fallback_solo_explicito_y_distinto(self) -> None:
        assert LocalSettings(perfil="ligero").fallback_model is None
        with pytest.raises(ValidationError, match="distinto"):
            LocalSettings(perfil="ligero", fallback_model="qwen3.5:4b")
        local = LocalSettings(perfil="calidad", fallback_model="qwen3.5:4b")
        assert local.fallback_model == "qwen3.5:4b"
        assert local.effective_profile().model == "qwen3.5:9b"  # sin redirección


class TestLimitesDelPerfil:
    def test_imagenes_apagadas_por_politica(self) -> None:
        with pytest.raises(ValidationError, match="images=true"):
            LocalProfile(**{**LOCAL_PROFILES["ligero"].model_dump(), "images": True})

    def test_respuesta_debe_caber_en_la_ventana(self) -> None:
        with pytest.raises(ValidationError, match="menor que num_ctx"):
            LocalProfile(**{**LOCAL_PROFILES["ligero"].model_dump(), "num_ctx": 2048, "max_response_tokens": 2048})

    @pytest.mark.parametrize("campo,valor", [
        ("num_ctx", 1024), ("num_ctx", 65536), ("temperature", 2.5), ("top_p", 0.0),
        ("top_k", 501), ("repeat_penalty", 0.1), ("seed", -1), ("connect_timeout_s", 61),
        ("generation_timeout_s", 901), ("max_response_chars", 20001), ("keep_alive", "10x"),
    ])
    def test_cotas_cerradas(self, campo: str, valor: object) -> None:
        with pytest.raises(ValidationError):
            LocalProfile(**{**LOCAL_PROFILES["ligero"].model_dump(), campo: valor})

    def test_capacidad_de_entrada_es_estimacion_declarada(self) -> None:
        # RV-3: ya no es (num_ctx − respuesta) × 3; descuenta plantilla,
        # herramienta y margen (ver asuna.llm.tokens) y sigue siendo estimación.
        perfil = LOCAL_PROFILES["ligero"]
        assert perfil.estimated_input_capacity_chars() < (8192 - 512) * CHARS_PER_TOKEN_CONSERVATIVE
        assert perfil.input_capacity_chars() == perfil.estimated_input_capacity_chars()
        assert perfil.estimated_input_capacity_chars() >= make_settings().conversation.max_total_context_chars


class TestElLimiteProtegeAlProceso:
    def test_presupuesto_que_no_cabe_en_num_ctx_se_rechaza(self) -> None:
        estrecho = {**LOCAL_PROFILES["ligero"].model_dump(), "num_ctx": 4096, "max_response_tokens": 512}
        with pytest.raises(ValidationError, match="no cabe en la ventana de entrada"):
            make_settings(
                llm={"provider": "local"},
                local={"perfil": "personalizado", "personalizado": estrecho},
            )  # 16000 chars estimados no caben en 4096 − 512

    def test_presupuesto_reducido_cabe(self) -> None:
        estrecho = {**LOCAL_PROFILES["ligero"].model_dump(), "num_ctx": 4096, "max_response_tokens": 512}
        capacidad = LocalProfile(**estrecho).estimated_input_capacity_chars()
        settings = make_settings(
            llm={"provider": "local"},
            local={"perfil": "personalizado", "personalizado": estrecho},
            conversation={"max_total_context_chars": capacidad},
        )
        assert settings.local.effective_profile().num_ctx == 4096

    def test_sin_proveedor_local_no_se_aplica(self) -> None:
        estrecho = {**LOCAL_PROFILES["ligero"].model_dump(), "num_ctx": 4096, "max_response_tokens": 512}
        settings = make_settings(local={"perfil": "personalizado", "personalizado": estrecho})
        assert settings.llm.provider == "fake"

    def test_catalogo_cabe_con_los_presupuestos_por_defecto(self) -> None:
        for nombre in LOCAL_PROFILES:
            settings = make_settings(llm={"provider": "local"}, local={"perfil": nombre})
            assert settings.local.effective_profile().estimated_input_capacity_chars() >= 16000


class TestProveedorAplicaElPerfil:
    def test_build_provider_inyecta_opciones_y_topes(self) -> None:
        settings = make_settings(llm={"provider": "local"})
        proveedor = build_provider(settings)
        try:
            assert isinstance(proveedor, LocalProvider)
            payload = proveedor._build_payload(peticion(max_tokens=1024))
            assert payload["model"] == "qwen3.5:4b"
            assert payload["options"] == {
                "num_ctx": 8192, "temperature": 0.7, "top_p": 0.9, "top_k": 40,
                "repeat_penalty": 1.1, "num_predict": 512,  # min(1024, 512)
            }
            assert payload["keep_alive"] == "10m" and payload["think"] is False
            assert "images" not in payload
        finally:
            import asyncio

            asyncio.run(proveedor.close())

    def test_sin_perfil_conserva_el_payload_previo(self) -> None:
        proveedor = LocalProvider(object(), "qwen3.5:4b")
        assert proveedor._build_payload(peticion(max_tokens=64))["options"] == {"num_predict": 64}

    def test_num_predict_no_va_en_options(self) -> None:
        with pytest.raises(ValueError, match="num_predict"):
            LocalProvider(object(), "m", options={"num_predict": 5})

    @pytest.mark.asyncio
    async def test_tope_de_caracteres_recorta_y_marca_incompleta(self) -> None:
        s = _sintetico()
        largo = "x" * 500
        async with s.ServidorOllamaSintetico(guion=[s.Guion(texto=largo), s.Guion(texto="corto")]) as servidor:
            async with httpx.AsyncClient(base_url=servidor.base_url) as client:
                proveedor = LocalProvider(client, "qwen3.5:4b", max_response_chars=100)
                r = await proveedor.complete(peticion())
                assert r.text == "x" * 100 and r.complete is False
                r2 = await proveedor.complete(peticion())
                assert r2.text == "corto" and r2.complete is True

    def test_conexion_cabe_dentro_de_la_generacion(self) -> None:
        """El techo del gateway es el timeout de generación; el plazo de
        conexión es menor y vive dentro de él."""
        for perfil in LOCAL_PROFILES.values():
            assert perfil.connect_timeout_s < perfil.generation_timeout_s
