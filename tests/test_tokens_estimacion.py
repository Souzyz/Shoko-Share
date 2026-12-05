"""RV-3 (cerebro local): presupuesto de contexto como ESTIMACIÓN declarada.

- El estimador es conservador y monótono en texto natural, Unicode con
  acentos, emojis, cadenas poco compresibles y esquemas de herramientas.
- La configuración valida el presupuesto en caracteres contra
  `num_ctx − max_response_tokens` con plantilla, herramienta y margen.
- El proveedor rechaza ANTES de enviar toda petición cuya estimación no cabe
  en la ventana (bordes exactos), y reporta llenado, razón estimación/real y
  posible truncado. Nunca se afirma ausencia garantizada de truncado.
"""

from __future__ import annotations

import importlib.util
import json
import math
import sys
from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError

from asuna.config.settings import LOCAL_PROFILES, AsunaSettings, LocalProfile
from asuna.core.memory.capability import SUGGEST_MEMORY_TOOL
from asuna.llm import tokens as tk
from asuna.llm.models import ChatMessage, LLMRequest
from asuna.llm.providers.base import LLMContextBudgetError, LLMProviderError
from asuna.llm.providers.local import LocalProvider

REPO = Path(__file__).resolve().parent.parent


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


def make_settings(**kwargs: object) -> AsunaSettings:
    kwargs.setdefault("_env_file", None)
    return AsunaSettings(**kwargs)  # type: ignore[arg-type]


ESPANOL = "Holal usuario, ¿cómo va la tarde? Si quieres repasamos el plan de mañana con calma y sin prisa."
ACENTOS = "Ñandú, pingüino, camión, José, María, Ángela, año, corazón, canción."
EMOJIS = "😀🎉🚀🍕❤️🔥🌧️🎂🐍🧠"
HEX = "9f8e7d6c5b4a39281706f5e4d3c2b1a0" * 2
BASE64 = "U2hva28gZXMgdW4gY2FuZGlkYXRvIHNpbnRldGljbyBkZSBwcnVlYmE="
URL = "https://example.invalid/ruta/larga/con/segmentos?x=1&y=2"


class TestEstimadorDeTexto:
    def test_espanol_llano_rinde_tres_chars_por_token(self) -> None:
        estimado = tk.estimate_text_tokens(ESPANOL)
        # Cota: cada palabra ≥ 1 token y ≈ len/3 en conjunto (conservador).
        palabras = len(ESPANOL.split())
        assert palabras <= estimado <= math.ceil(len(ESPANOL) / 2)
        assert estimado >= math.ceil(len(ESPANOL.replace(" ", "")) / tk.CHARS_PER_TOKEN_TEXT)

    def test_acentos_cuentan_como_puntos_de_codigo_no_bytes(self) -> None:
        sin = tk.estimate_text_tokens("Nandu, pinguino, camion, Jose, Maria, Angela, ano, corazon, cancion.")
        con = tk.estimate_text_tokens(ACENTOS)
        assert con == sin  # mismas longitudes en puntos de código

    def test_emojis_cuestan_al_menos_dos_tokens_cada_uno(self) -> None:
        estimado = tk.estimate_text_tokens(EMOJIS)
        n_emojis = sum(1 for ch in EMOJIS if ord(ch) > 0xFFFF)
        assert estimado >= 2 * n_emojis
        assert tk.estimate_text_tokens("🇪🇸 banderas 🇲🇽") > tk.estimate_text_tokens("es banderas mx")

    @pytest.mark.parametrize("denso", [HEX, BASE64, URL, "x9k2qz7w1p4m8n3v"])
    def test_cadenas_densas_a_ratio_denso(self, denso: str) -> None:
        assert tk.estimate_text_tokens(denso) >= math.ceil(len(denso) / tk.CHARS_PER_TOKEN_DENSE)
        assert tk.estimate_text_tokens(denso) > tk.estimate_text_tokens("a" * 0 + "palabra " * (len(denso) // 8))

    def test_esquema_de_herramienta_cuenta_denso(self) -> None:
        esquema = json.dumps({"type": "function", "function": {"name": SUGGEST_MEMORY_TOOL.name,
                              "description": SUGGEST_MEMORY_TOOL.description, "parameters": SUGGEST_MEMORY_TOOL.params_schema}}, ensure_ascii=False)
        assert tk.estimate_text_tokens(esquema) >= len(esquema) / tk.CHARS_PER_TOKEN_TEXT

    def test_monotono_y_vacio(self) -> None:
        assert tk.estimate_text_tokens("") == 0
        base = tk.estimate_text_tokens(ESPANOL)
        assert tk.estimate_text_tokens(ESPANOL + " y algo más.") > base
        assert tk.estimate_text_tokens(ESPANOL * 2) >= 2 * base - 1


class TestEstimadorDePayload:
    def _payload(self, *contenidos: str, tools: bool = False) -> dict:
        p = {"messages": [{"role": "user", "content": c} for c in contenidos], "options": {"num_predict": 64}}
        if tools:
            p["tools"] = [{"type": "function", "function": {"name": SUGGEST_MEMORY_TOOL.name, "description": SUGGEST_MEMORY_TOOL.description, "parameters": SUGGEST_MEMORY_TOOL.params_schema}}]
        return p

    def test_desglose_incluye_plantilla_base_y_margen(self) -> None:
        e = tk.estimate_payload_tokens(self._payload(ESPANOL, ESPANOL))
        assert e.messages == 2 and e.message_overhead == 2 * tk.TOKENS_PER_MESSAGE
        assert e.base_tokens == tk.TOKENS_BASE and e.tools_tokens == 0
        bruto = e.base_tokens + e.text_tokens + e.message_overhead
        assert e.total == math.ceil(bruto * (1 + tk.MARGIN)) and e.margin_tokens == e.total - bruto

    def test_herramientas_anaden_esquema_y_marco(self) -> None:
        sin = tk.estimate_payload_tokens(self._payload(ESPANOL))
        con = tk.estimate_payload_tokens(self._payload(ESPANOL, tools=True))
        assert con.tools_tokens >= tk.TOKENS_TOOLS_SCAFFOLD + 100
        assert con.total > sin.total + tk.TOKENS_TOOLS_SCAFFOLD

    def test_mensajes_vacios_solo_plantilla(self) -> None:
        e = tk.estimate_payload_tokens({"messages": []})
        assert e.text_tokens == 0 and e.total == math.ceil(tk.TOKENS_BASE * (1 + tk.MARGIN))


class TestConfiguracionComoEstimacion:
    def test_capacidad_es_estimacion_menor_que_la_formula_anterior(self) -> None:
        ligero = LOCAL_PROFILES["ligero"]
        cap = ligero.estimated_input_capacity_chars()
        assert cap < (8192 - 512) * 3
        assert cap >= make_settings().conversation.max_total_context_chars
        # Inversa coherente: el presupuesto igual a la capacidad cabe.
        assert tk.estimate_budget_tokens(cap, max_messages=22) <= 8192 - 512

    def test_presupuesto_por_defecto_cabe_en_ambos_perfiles(self) -> None:
        for nombre in LOCAL_PROFILES:
            settings = make_settings(llm={"provider": "local"}, local={"perfil": nombre})
            assert settings.local.effective_profile().num_ctx == 8192

    def test_ventana_estrecha_se_rechaza_con_mensaje_de_estimacion(self) -> None:
        estrecho = {**LOCAL_PROFILES["ligero"].model_dump(), "num_ctx": 4096, "max_response_tokens": 512}
        with pytest.raises(ValidationError, match="estimación declarada, no una garantía"):
            make_settings(llm={"provider": "local"}, local={"perfil": "personalizado", "personalizado": estrecho})

    def test_presupuesto_reducido_cabe(self) -> None:
        estrecho = {**LOCAL_PROFILES["ligero"].model_dump(), "num_ctx": 4096, "max_response_tokens": 512}
        cap = LocalProfile(**estrecho).estimated_input_capacity_chars()
        settings = make_settings(llm={"provider": "local"},
                                 local={"perfil": "personalizado", "personalizado": estrecho},
                                 conversation={"max_total_context_chars": cap})
        assert settings.conversation.max_total_context_chars == cap
        with pytest.raises(ValidationError):
            make_settings(llm={"provider": "local"},
                          local={"perfil": "personalizado", "personalizado": estrecho},
                          conversation={"max_total_context_chars": cap + 3 * 12})

    def test_mas_turnos_recientes_reducen_la_capacidad(self) -> None:
        estrecho = {**LOCAL_PROFILES["ligero"].model_dump(), "num_ctx": 6144, "max_response_tokens": 512}
        cap = LocalProfile(**estrecho).estimated_input_capacity_chars(max_messages=22)
        make_settings(llm={"provider": "local"}, local={"perfil": "personalizado", "personalizado": estrecho},
                      conversation={"max_total_context_chars": cap})
        with pytest.raises(ValidationError):
            make_settings(llm={"provider": "local"}, local={"perfil": "personalizado", "personalizado": estrecho},
                          conversation={"max_total_context_chars": cap}, session={"max_recent_turns": 200})


def peticion(texto: str, max_tokens: int = 64) -> LLMRequest:
    return LLMRequest(system="Persona sintetica.", messages=(ChatMessage(role="user", content=texto),),
                      max_tokens=max_tokens, timeout_s=5.0)


class TestPreflightDelProveedor:
    async def test_rechaza_antes_de_enviar_y_bordes_exactos(self) -> None:
        s = _sintetico()
        texto = "palabra " * 200
        async with s.ServidorOllamaSintetico() as servidor:
            async with httpx.AsyncClient(base_url=servidor.base_url) as client:
                sonda = LocalProvider(client, "qwen3.5:4b")
                estimacion = tk.estimate_payload_tokens(sonda._build_payload(peticion(texto)))  # noqa: SLF001
                num_predict = 64
                justo = LocalProvider(client, "qwen3.5:4b", options={"num_ctx": estimacion.total + num_predict})
                r = await justo.complete(peticion(texto, max_tokens=num_predict))
                assert r.transport is not None
                assert r.transport.prompt_tokens_estimated == estimacion.total
                assert r.transport.prompt_window_tokens == estimacion.total
                assert len(servidor.peticiones) == 1
                corto = LocalProvider(client, "qwen3.5:4b", options={"num_ctx": estimacion.total + num_predict - 1})
                with pytest.raises(LLMContextBudgetError, match="antes de enviar") as excinfo:
                    await corto.complete(peticion(texto, max_tokens=num_predict))
                assert isinstance(excinfo.value, LLMProviderError)
                assert "palabra" not in str(excinfo.value)
                assert len(servidor.peticiones) == 1  # nada viajó

    async def test_contenido_denso_y_emojis_rechazados_donde_el_texto_cabe(self) -> None:
        s = _sintetico()
        async with s.ServidorOllamaSintetico() as servidor:
            async with httpx.AsyncClient(base_url=servidor.base_url) as client:
                texto = ("hola que tal " * 60).strip()
                sonda = LocalProvider(client, "qwen3.5:4b")
                est = tk.estimate_payload_tokens(sonda._build_payload(peticion(texto)))  # noqa: SLF001
                proveedor = LocalProvider(client, "qwen3.5:4b", options={"num_ctx": est.total + 64})
                await proveedor.complete(peticion(texto))
                denso = HEX * (len(texto) // len(HEX))
                with pytest.raises(LLMContextBudgetError):
                    await proveedor.complete(peticion(denso))
                emojis = "😀" * (len(texto) // 2)
                with pytest.raises(LLMContextBudgetError):
                    await proveedor.complete(peticion(emojis))
                assert len(servidor.peticiones) == 1

    async def test_sin_num_ctx_no_hay_preflight_pero_si_estimacion(self) -> None:
        s = _sintetico()
        async with s.ServidorOllamaSintetico() as servidor:
            async with httpx.AsyncClient(base_url=servidor.base_url) as client:
                r = await LocalProvider(client, "qwen3.5:4b").complete(peticion("hola"))
                t = r.transport
                assert t is not None and t.prompt_tokens_estimated is not None
                assert t.prompt_window_tokens is None and t.possible_truncation is None and t.prompt_fill_ratio is None

    async def test_llenado_y_posible_truncado_desde_el_conteo_reportado(self) -> None:
        s = _sintetico()
        async with s.ServidorOllamaSintetico(guion=[s.Guion(tokens_entrada=1000), s.Guion(tokens_entrada=1936)]) as servidor:
            async with httpx.AsyncClient(base_url=servidor.base_url) as client:
                proveedor = LocalProvider(client, "qwen3.5:4b", options={"num_ctx": 2000})
                r1 = await proveedor.complete(peticion("hola", max_tokens=64))
                assert r1.transport is not None and r1.transport.prompt_window_tokens == 1936
                assert r1.transport.prompt_fill_ratio == round(1000 / 1936, 3)
                assert r1.transport.possible_truncation is False
                assert r1.transport.estimate_ratio == round(1000 / r1.transport.prompt_tokens_estimated, 3)
                r2 = await proveedor.complete(peticion("hola", max_tokens=64))
                assert r2.transport is not None and r2.transport.possible_truncation is True

    async def test_stream_tambien_hace_preflight(self) -> None:
        s = _sintetico()
        async with s.ServidorOllamaSintetico() as servidor:
            async with httpx.AsyncClient(base_url=servidor.base_url) as client:
                proveedor = LocalProvider(client, "qwen3.5:4b", stream=True, options={"num_ctx": 64})
                with pytest.raises(LLMContextBudgetError):
                    await proveedor.complete(peticion("palabra " * 100))
                assert servidor.peticiones == []
