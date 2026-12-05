"""CL-3a (cerebro local): transporte robusto del proveedor local.

Perímetro loopback léxico (sin DNS) compartido por configuración y
proveedor, cliente sin proxies de entorno ni redirecciones, plazos de
conexión y generación separados, fallback explícito y honesto, varias tool
calls con orden estable, y errores sin fugas de prompt, respuesta ni
destino de redirección."""

from __future__ import annotations

import json
import socket
from typing import Any, Callable

import httpx
import pytest

from asuna.app import build_provider
from asuna.config.settings import AsunaSettings, LocalSettings
from asuna.llm.loopback import LoopbackError, is_loopback_url, validate_loopback_url
from asuna.llm.models import ChatMessage, LLMRequest, ToolDeclaration
from asuna.llm.providers.base import (
    LLMInvalidResponseError,
    LLMProviderError,
    LLMTimeoutError,
)
from asuna.llm.providers.local import CHAT_PATH, LocalProvider

MODEL = "qwen3.5:4b"
BASE_URL = "http://127.0.0.1:11434"
TRAMPAS = ("BLOQUE-SISTEMA-TRAMPA", "PROMPT-ACTUAL-TRAMPA", "pregunta previa", "respuesta previa")


def make_settings(**kwargs: object) -> AsunaSettings:
    kwargs.setdefault("_env_file", None)
    return AsunaSettings(**kwargs)  # type: ignore[arg-type]


def chat_body(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "model": MODEL,
        "created_at": "2026-09-08T00:00:00Z",
        "message": {"role": "assistant", "content": "hola"},
        "done": True,
        "done_reason": "stop",
        "prompt_eval_count": 10,
        "eval_count": 2,
    }
    body.update(overrides)
    return body


class Recorder:
    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []

    def payload(self, index: int = 0) -> dict[str, Any]:
        return json.loads(self.requests[index].content.decode("utf-8"))


def make_provider(
    handler: Callable[[httpx.Request], httpx.Response],
    recorder: Recorder | None = None,
    **kw: Any,
) -> LocalProvider:
    def recording(request: httpx.Request) -> httpx.Response:
        if recorder is not None:
            recorder.requests.append(request)
        return handler(request)

    client = httpx.AsyncClient(base_url=BASE_URL, transport=httpx.MockTransport(recording))
    return LocalProvider(client, MODEL, **kw)


def request(**overrides: Any) -> LLMRequest:
    values: dict[str, Any] = {
        "system": "# Persona\nBLOQUE-SISTEMA-TRAMPA",
        "messages": (
            ChatMessage(role="user", content="pregunta previa"),
            ChatMessage(role="assistant", content="respuesta previa"),
            ChatMessage(role="user", content="PROMPT-ACTUAL-TRAMPA"),
        ),
        "max_tokens": 128,
        "timeout_s": 12.5,
    }
    values.update(overrides)
    return LLMRequest(**values)  # type: ignore[arg-type]


def sin_fugas(texto: str) -> None:
    for trampa in TRAMPAS:
        assert trampa not in texto


class TestPerimetroLoopbackLexico:
    @pytest.mark.parametrize("url", [
        "http://127.0.0.1:11434", "http://localhost:11434", "http://[::1]:11434",
        "https://127.0.0.1", "http://127.0.0.1:11434/", "http://LOCALHOST:11434",
    ])
    def test_acepta_loopback_literal(self, url: str) -> None:
        assert validate_loopback_url(url) == url
        assert is_loopback_url(url)

    @pytest.mark.parametrize("url", [
        "http://lvh.me:11434",             # nombre que resuelve a 127.0.0.1: NO
        "http://localhost.:11434",         # FQDN con punto final: NO
        "http://127.0.0.2:11434",          # rango loopback pero no literal: NO
        "http://0.0.0.0:11434",
        "http://[::ffff:127.0.0.1]:11434",
        "http://192.168.1.10:11434",
        "http://user:pw@127.0.0.1:11434",  # credenciales
        "http://user@127.0.0.1:11434",
        "http://127.0.0.1:11434/api",      # ruta
        "http://127.0.0.1:11434/?x=1",     # query
        "http://127.0.0.1:11434/#f",       # fragmento
        "ftp://127.0.0.1:11434",
        "http://127.0.0.1:abc",
        "127.0.0.1:11434",
        "",
    ])
    def test_rechaza_todo_lo_demas(self, url: str) -> None:
        with pytest.raises(LoopbackError):
            validate_loopback_url(url)
        assert not is_loopback_url(url)

    def test_no_resuelve_dns_ni_abre_sockets(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def prohibido(*a: object, **k: object) -> None:
            raise AssertionError("la validación no debe tocar la red")

        monkeypatch.setattr(socket, "getaddrinfo", prohibido)
        monkeypatch.setattr(socket, "gethostbyname", prohibido)
        monkeypatch.setattr(socket, "create_connection", prohibido)
        assert is_loopback_url("http://localhost:11434")
        assert not is_loopback_url("http://lvh.me:11434")

    def test_error_sin_credenciales(self) -> None:
        with pytest.raises(LoopbackError) as excinfo:
            validate_loopback_url("http://usuario:SECRETO-TRAMPA@127.0.0.1:11434")
        assert "SECRETO-TRAMPA" not in str(excinfo.value)

    def test_settings_usa_el_mismo_perimetro(self) -> None:
        with pytest.raises(Exception):
            LocalSettings(base_url="http://lvh.me:11434")
        assert LocalSettings(base_url="http://[::1]:11434").base_url == "http://[::1]:11434"


class TestClienteInyectado:
    def test_rechaza_cliente_fuera_de_loopback(self) -> None:
        client = httpx.AsyncClient(base_url="http://192.168.1.10:11434")
        with pytest.raises(ValueError, match="loopback"):
            LocalProvider(client, MODEL)

    def test_rechaza_cliente_que_sigue_redirecciones(self) -> None:
        client = httpx.AsyncClient(base_url=BASE_URL, follow_redirects=True)
        with pytest.raises(ValueError, match="redirecciones"):
            LocalProvider(client, MODEL)

    def test_build_provider_ignora_proxies_del_entorno(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Regresión: con HTTP(S)_PROXY en el entorno, un cliente por defecto
        monta un proxy y la petición a 127.0.0.1 saldría por él."""
        monkeypatch.setenv("HTTP_PROXY", "http://203.0.113.9:8080")
        monkeypatch.setenv("HTTPS_PROXY", "http://203.0.113.9:8080")
        monkeypatch.delenv("NO_PROXY", raising=False)
        proveedor = build_provider(make_settings(llm={"provider": "local"}))
        try:
            client = proveedor._client  # noqa: SLF001
            assert client.trust_env is False
            assert client.follow_redirects is False
            assert client._mounts == {}  # noqa: SLF001 - evidencia: sin proxy montado
            # El cliente por defecto SÍ montaría el proxy (demuestra el riesgo).
            por_defecto = httpx.AsyncClient(base_url=BASE_URL)
            assert por_defecto._mounts != {}  # noqa: SLF001
        finally:
            import asyncio

            asyncio.run(proveedor.close())


class TestPlazosSeparados:
    async def test_conexion_y_generacion_viajan_separados(self) -> None:
        visto: dict[str, Any] = {}

        def handler(req: httpx.Request) -> httpx.Response:
            visto.update(req.extensions.get("timeout", {}))
            return httpx.Response(200, json=chat_body())

        await make_provider(handler, connect_timeout_s=2.5).complete(request(timeout_s=40.0))
        assert visto["connect"] == 2.5
        assert visto["read"] == 40.0 and visto["write"] == 40.0 and visto["pool"] == 40.0

    async def test_sin_plazo_de_conexion_conserva_un_solo_valor(self) -> None:
        visto: dict[str, Any] = {}

        def handler(req: httpx.Request) -> httpx.Response:
            visto.update(req.extensions.get("timeout", {}))
            return httpx.Response(200, json=chat_body())

        await make_provider(handler).complete(request(timeout_s=12.5))
        assert set(visto.values()) == {12.5}

    async def test_connect_timeout_es_timeout_con_mensaje_de_arranque(self) -> None:
        def lento(req: httpx.Request) -> httpx.Response:
            raise httpx.ConnectTimeout("t", request=req)

        with pytest.raises(LLMTimeoutError, match="plazo de conexión"):
            await make_provider(lento, connect_timeout_s=1.0).complete(request())

    def test_plazo_de_conexion_invalido(self) -> None:
        with pytest.raises(ValueError, match="connect_timeout_s"):
            make_provider(lambda r: httpx.Response(200), connect_timeout_s=0)


class TestRedirecciones:
    @pytest.mark.parametrize("status", [301, 302, 307, 308])
    async def test_redireccion_rechazada_sin_segunda_peticion(self, status: int) -> None:
        recorder = Recorder()
        proveedor = make_provider(
            lambda r: httpx.Response(status, headers={"Location": "http://203.0.113.10:11434/api/chat"}),
            recorder,
        )
        with pytest.raises(LLMProviderError, match="redirigir") as excinfo:
            await proveedor.complete(request())
        assert len(recorder.requests) == 1
        assert "203.0.113.10" not in str(excinfo.value)
        sin_fugas(str(excinfo.value))


class TestFallbackExplicito:
    async def test_sin_fallback_el_404_es_error(self) -> None:
        recorder = Recorder()
        proveedor = make_provider(lambda r: httpx.Response(404, json={"error": "model not found"}), recorder)
        with pytest.raises(LLMProviderError):
            await proveedor.complete(request())
        assert len(recorder.requests) == 1

    async def test_fallback_reintenta_una_vez_y_reporta_el_modelo_real(self) -> None:
        recorder = Recorder()

        def handler(req: httpx.Request) -> httpx.Response:
            pedido = json.loads(req.content)["model"]
            if pedido == "qwen3.5:9b":
                return httpx.Response(404, json={"error": "model not found"})
            return httpx.Response(200, json=chat_body(model=pedido))

        client = httpx.AsyncClient(base_url=BASE_URL, transport=httpx.MockTransport(
            lambda r: (recorder.requests.append(r), handler(r))[1]))
        proveedor = LocalProvider(client, "qwen3.5:9b", fallback_model=MODEL)
        respuesta = await proveedor.complete(request())
        assert [recorder.payload(i)["model"] for i in range(2)] == ["qwen3.5:9b", MODEL]
        assert respuesta.model == MODEL  # honesto: el que respondió
        # Los mensajes del reintento son idénticos (orden y roles estables).
        assert recorder.payload(0)["messages"] == recorder.payload(1)["messages"]

    async def test_fallback_tambien_ausente_no_entra_en_bucle(self) -> None:
        recorder = Recorder()
        proveedor = make_provider(lambda r: httpx.Response(404, json={"error": "x"}), recorder, fallback_model="qwen3:4b")
        with pytest.raises(LLMProviderError):
            await proveedor.complete(request())
        assert len(recorder.requests) == 2

    async def test_fallback_no_se_usa_para_otros_errores(self) -> None:
        recorder = Recorder()
        proveedor = make_provider(lambda r: httpx.Response(500, json={"error": "x"}), recorder, fallback_model="qwen3:4b")
        with pytest.raises(LLMProviderError):
            await proveedor.complete(request())
        assert len(recorder.requests) == 1

    def test_fallback_igual_o_vacio_es_error(self) -> None:
        for malo in (MODEL, "  "):
            with pytest.raises(ValueError, match="fallback_model"):
                make_provider(lambda r: httpx.Response(200), fallback_model=malo)


class TestToolCallsMultiples:
    async def test_orden_estable_y_argumentos(self) -> None:
        calls = [
            {"function": {"name": "suggest_memory", "arguments": {"content": "a", "kind": "practical_fact"}}},
            {"function": {"name": "suggest_memory", "arguments": '{"content": "b", "kind": "preference"}'}},
            {"function": {"name": "otra", "arguments": {}}},
        ]
        body = chat_body(message={"role": "assistant", "content": "", "tool_calls": calls})
        respuesta = await make_provider(lambda r: httpx.Response(200, json=body)).complete(
            request(tools_declared=(ToolDeclaration(name="suggest_memory", description="d"),))
        )
        assert [c.tool_name for c in respuesta.tool_calls] == ["suggest_memory", "suggest_memory", "otra"]
        assert respuesta.tool_calls[1].params == {"content": "b", "kind": "preference"}
        assert respuesta.text is None

    @pytest.mark.parametrize("malos", [
        [{"function": {"name": "suggest_memory", "arguments": "{no json"}}],
        [{"function": {"name": "suggest_memory", "arguments": [1, 2]}}],
        [{"function": {"name": "", "arguments": {}}}],
        [{"nombre": "sin function"}],
        "no es lista",
    ])
    async def test_una_llamada_invalida_invalida_toda_la_respuesta(self, malos: Any) -> None:
        buena = {"function": {"name": "suggest_memory", "arguments": {"content": "a", "kind": "practical_fact"}}}
        lista = [buena, *malos] if isinstance(malos, list) else malos
        body = chat_body(message={"role": "assistant", "content": "", "tool_calls": lista})
        with pytest.raises(LLMInvalidResponseError) as excinfo:
            await make_provider(lambda r: httpx.Response(200, json=body)).complete(request())
        sin_fugas(str(excinfo.value))
        assert "practical_fact" not in str(excinfo.value)


class TestSinFugas:
    @pytest.mark.parametrize("respuesta", [
        httpx.Response(500, text="CUERPO-INTERNO-TRAMPA"),
        httpx.Response(404, json={"error": "model 'MODELO-TRAMPA' not found"}),
        httpx.Response(200, text="{roto CUERPO-TRAMPA"),
        httpx.Response(200, json={"message": {"content": "RESPUESTA-TRAMPA"}, "done": True, "model": MODEL}),
        httpx.Response(200, json=chat_body(message={"role": "assistant", "content": "RESPUESTA-TRAMPA", "tool_calls": "x"})),
    ])
    async def test_errores_sin_prompt_ni_cuerpo(self, respuesta: httpx.Response) -> None:
        with pytest.raises((LLMProviderError, LLMInvalidResponseError)) as excinfo:
            await make_provider(lambda r: respuesta).complete(request())
        texto = f"{excinfo.value!s} {excinfo.value!r}"
        sin_fugas(texto)
        for trampa in ("CUERPO-INTERNO-TRAMPA", "MODELO-TRAMPA", "CUERPO-TRAMPA", "RESPUESTA-TRAMPA"):
            assert trampa not in texto

    async def test_payload_sigue_estable(self) -> None:
        recorder = Recorder()
        await make_provider(lambda r: httpx.Response(200, json=chat_body()), recorder).complete(request())
        assert recorder.requests[0].url.path == CHAT_PATH
        roles = [m["role"] for m in recorder.payload()["messages"]]
        assert roles == ["system", "user", "assistant", "user"]
