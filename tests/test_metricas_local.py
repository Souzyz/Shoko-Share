"""CL-5 (cerebro local): métricas de transporte sin contenido.

`TransportMetrics` se deriva de los campos que reporta el runtime (nunca se
inventa), el gateway las registra sin prompt ni respuesta, y el script de
métricas produce un JSON sin contenido sobre la app completa."""

from __future__ import annotations

import importlib.util
import json
import logging
import sys
from pathlib import Path

import httpx
import pytest

from asuna.llm.gateway import LLMGateway
from asuna.llm.models import ChatMessage, LLMRequest, LLMResponse, TransportMetrics
from asuna.llm.providers.fake import FakeProvider
from asuna.llm.providers.local import LocalProvider

REPO = Path(__file__).resolve().parent.parent


def _modulo(nombre_corto: str):  # noqa: ANN202
    nombre = f"qa.{nombre_corto}"
    if nombre in sys.modules:
        return sys.modules[nombre]
    spec = importlib.util.spec_from_file_location(nombre, REPO / "qa" / f"{nombre_corto}.py")
    modulo = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[nombre] = modulo
    spec.loader.exec_module(modulo)
    return modulo


def peticion() -> LLMRequest:
    return LLMRequest(system="Persona sintetica PERSONA-TRAMPA.", messages=(ChatMessage(role="user", content="PROMPT-TRAMPA"),),
                      max_tokens=64, timeout_s=5.0)


class TestTransportMetrics:
    async def test_respuesta_unica(self) -> None:
        s = _modulo("ollama_sintetico")
        async with s.ServidorOllamaSintetico(guion=[s.Guion(load_ms=500, eval_ms=40, tokens_salida=20)]) as servidor:
            async with httpx.AsyncClient(base_url=servidor.base_url) as client:
                r = await LocalProvider(client, "qwen3.5:4b").complete(peticion())
        t = r.transport
        assert isinstance(t, TransportMetrics)
        assert t.requested_model == "qwen3.5:4b" and t.reported_model == "qwen3.5:4b"
        assert t.fallback_used is False and t.streamed is False and t.first_fragment_ms is None
        assert t.load_ms == 500 and t.load_reported is True and t.eval_ms == 40 and t.prompt_eval_ms == 5
        assert t.tokens_per_second == 500.0  # 20 tokens / 0.040 s
        assert t.total_ms == r.latency_ms

    async def test_reutilizacion_sin_carga(self) -> None:
        s = _modulo("ollama_sintetico")
        async with s.ServidorOllamaSintetico(guion=[s.Guion(load_ms=0)]) as servidor:
            async with httpx.AsyncClient(base_url=servidor.base_url) as client:
                r = await LocalProvider(client, "qwen3.5:4b").complete(peticion())
        assert r.transport is not None and r.transport.load_reported is False and r.transport.load_ms == 0

    async def test_stream_mide_primer_fragmento(self) -> None:
        s = _modulo("ollama_sintetico")
        async with s.ServidorOllamaSintetico(guion=[s.Guion(tipo="lenta", retardo_s=0.15, trozos=3)]) as servidor:
            async with httpx.AsyncClient(base_url=servidor.base_url) as client:
                r = await LocalProvider(client, "qwen3.5:4b", stream=True).complete(peticion())
        t = r.transport
        assert t is not None and t.streamed is True
        assert t.first_fragment_ms is not None and 100 <= t.first_fragment_ms < t.total_ms

    async def test_fallback_queda_reflejado(self) -> None:
        def handler(req: httpx.Request) -> httpx.Response:
            pedido = json.loads(req.content)["model"]
            if pedido == "qwen3.5:9b":
                return httpx.Response(404, json={"error": "not found"})
            return httpx.Response(200, json={"model": pedido, "message": {"role": "assistant", "content": "ok"}, "done": True,
                                             "done_reason": "stop", "prompt_eval_count": 1, "eval_count": 1})

        client = httpx.AsyncClient(base_url="http://127.0.0.1:11434", transport=httpx.MockTransport(handler))
        r = await LocalProvider(client, "qwen3.5:9b", fallback_model="qwen3.5:4b").complete(peticion())
        assert r.transport is not None
        assert r.transport.requested_model == "qwen3.5:4b" and r.transport.reported_model == "qwen3.5:4b"
        assert r.transport.fallback_used is True

    async def test_campos_ausentes_o_invalidos_quedan_en_none(self) -> None:
        def handler(req: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"model": "qwen3.5:4b", "message": {"role": "assistant", "content": "ok"}, "done": True,
                                             "done_reason": "stop", "prompt_eval_count": 3, "eval_count": 2,
                                             "eval_duration": "rapido", "load_duration": -5})

        client = httpx.AsyncClient(base_url="http://127.0.0.1:11434", transport=httpx.MockTransport(handler))
        r = await LocalProvider(client, "qwen3.5:4b").complete(peticion())
        t = r.transport
        assert t is not None
        assert t.eval_ms is None and t.tokens_per_second is None and t.load_ms is None and t.load_reported is None

    def test_proveedor_fake_no_lleva_transporte(self) -> None:
        assert LLMResponse(text="x", provider="fake").transport is None

    def test_metricas_sin_contenido_por_construccion(self) -> None:
        t = TransportMetrics(requested_model="a", reported_model="b", total_ms=1)
        assert all(isinstance(v, (int, float, bool, str, type(None))) for v in t.model_dump().values())
        with pytest.raises(Exception):
            TransportMetrics(requested_model="a", reported_model="b", total_ms=1, texto="x")  # type: ignore[call-arg]


class TestGatewayRegistraSinContenido:
    async def test_log_debug_con_metricas_y_sin_prompt(self, caplog: pytest.LogCaptureFixture) -> None:
        s = _modulo("ollama_sintetico")
        caplog.set_level(logging.DEBUG)
        async with s.ServidorOllamaSintetico(guion=[s.Guion(load_ms=100, texto="RESPUESTA-TRAMPA sintetica")]) as servidor:
            async with httpx.AsyncClient(base_url=servidor.base_url) as client:
                gateway = LLMGateway(LocalProvider(client, "qwen3.5:4b"))
                await gateway.complete(system="Persona PERSONA-TRAMPA", messages=[ChatMessage(role="user", content="PROMPT-TRAMPA")])
        texto = caplog.text
        assert "modelo pedido qwen3.5:4b" in texto and "carga 100 ms" in texto
        for trampa in ("PERSONA-TRAMPA", "PROMPT-TRAMPA", "RESPUESTA-TRAMPA"):
            assert trampa not in texto

    async def test_log_sin_transporte_conserva_formato_previo(self, caplog: pytest.LogCaptureFixture) -> None:
        caplog.set_level(logging.DEBUG)
        await LLMGateway(FakeProvider()).complete(system="p", messages=[ChatMessage(role="user", content="hola")])
        assert "Llamada al proveedor fake completada en" in caplog.text
        assert "modelo pedido" not in caplog.text


class TestScriptDeMetricas:
    def test_sintetico_produce_json_sin_contenido(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        mm = _modulo("metricas_local")
        monkeypatch.setattr(mm, "_ollama_escucha", lambda: False)
        assert mm.main(["--salida", str(tmp_path), "--conversaciones", "4"]) == 0
        archivo = next(tmp_path.glob("metricas_sintetico_unico_*.json"))
        informe = json.loads(archivo.read_text(encoding="utf-8"))
        c = informe["conversaciones"]
        assert c["conversaciones"] == 4 and c["transporte_total_ms"]["n"] == 12
        assert c["cargas_reportadas"] == 1 and c["sin_carga_reportada"] == 11
        assert c["carga_ms"]["max"] == 800
        assert c["modelos_pedidos"] == ["qwen3.5:4b"] and c["modelos_reportados"] == ["qwen3.5:4b"]
        assert [x["intercambios_previos"] for x in informe["contextos"]] == [0, 10, 40]
        assert informe["contextos"][2]["contexto"]["truncated"] is True
        assert informe["contextos"][0]["contexto"]["truncated"] is False
        op = informe["operacion"]
        assert op["tool_call"] == {"propuesta_mostrada": True, "evidencia_tras_confirmar": 1, "llm_en_confirmacion": False}
        assert op["cancelacion"]["cancelada"] and op["cancelacion"]["presencia_generacion_intacta"]
        assert op["cancelacion"]["turnos_sesion_despues"] == op["cancelacion"]["turnos_sesion_antes"] == 0
        assert op["errores_por_categoria"] == {
            "json_invalido": "LLMInvalidResponseError", "http_500": "LLMProviderError",
            "modelo_no_existe": "LLMProviderError", "sin_usage": "LLMInvalidResponseError",
            "redireccion_remota": "LLMProviderError", "incompleta": "respuesta_incompleta_no_persistida",
        }
        assert op["keep_alive_enviado"] == "10m" and op["stream_enviado"] is False and op["num_ctx_enviado"] == 8192
        crudo = json.dumps(informe, ensure_ascii=False)
        for trampa in ("Respuesta sintética", "Aquí estoy", "jazz", "seguimos", "Shoko", "usuario-ejemplo"):
            assert trampa not in crudo

    def test_real_sin_runtime_no_arranca_nada(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        mm = _modulo("metricas_local")
        monkeypatch.setattr(mm, "_ollama_escucha", lambda: False)
        assert mm.main(["--salida", str(tmp_path), "--real"]) == 2
        informe = json.loads(next(tmp_path.glob("metricas_real_*.json")).read_text(encoding="utf-8"))
        assert informe["estado"] == "ollama_inactivo" and "ollama serve" in informe["orden_futura"]

    def test_stream_mide_primer_fragmento_en_la_app(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        mm = _modulo("metricas_local")
        monkeypatch.setattr(mm, "_ollama_escucha", lambda: False)
        assert mm.main(["--salida", str(tmp_path), "--conversaciones", "2", "--stream"]) == 0
        informe = json.loads(next(tmp_path.glob("metricas_sintetico_stream_*.json")).read_text(encoding="utf-8"))
        assert informe["conversaciones"]["primer_fragmento_ms"]["n"] == 6
        assert informe["operacion"]["stream_enviado"] is True
