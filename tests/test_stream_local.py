"""CL-3b (cerebro local): streaming como transporte incremental hacia un
búfer validado. Nada se entrega antes de validar el conjunto; las reglas
son las mismas que para la respuesta única; la cancelación y el plazo de
lectura por fragmento se demuestran con el servidor sintético (socket real)."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
import time
from pathlib import Path
from typing import Any, Callable

import httpx
import pytest

from asuna.app import build_provider
from asuna.config.settings import AsunaSettings
from asuna.llm.models import ChatMessage, LLMRequest, ToolDeclaration
from asuna.llm.providers.base import (
    LLMConnectionError,
    LLMInvalidResponseError,
    LLMProviderError,
    LLMTimeoutError,
)
from asuna.llm.providers.local import LocalProvider

REPO = Path(__file__).resolve().parent.parent
MODEL = "qwen3.5:4b"
BASE_URL = "http://127.0.0.1:11434"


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


def peticion(**kw: Any) -> LLMRequest:
    base: dict[str, Any] = dict(
        system="Persona sintetica BLOQUE-TRAMPA.",
        messages=(ChatMessage(role="user", content="PROMPT-TRAMPA"),),
        max_tokens=128,
        timeout_s=5.0,
    )
    base.update(kw)
    return LLMRequest(**base)


def ndjson(*objetos: Any) -> bytes:
    return "".join((o if isinstance(o, str) else json.dumps(o)) + "\n" for o in objetos).encode("utf-8")


def parcial(texto: str, **extra: Any) -> dict[str, Any]:
    return {"model": MODEL, "message": {"role": "assistant", "content": texto}, "done": False, **extra}


def final(**extra: Any) -> dict[str, Any]:
    base = {
        "model": MODEL, "message": {"role": "assistant", "content": ""}, "done": True,
        "done_reason": "stop", "prompt_eval_count": 11, "eval_count": 7,
    }
    base.update(extra)
    return base


def proveedor_mock(handler: Callable[[httpx.Request], httpx.Response], **kw: Any) -> LocalProvider:
    client = httpx.AsyncClient(base_url=BASE_URL, transport=httpx.MockTransport(handler))
    return LocalProvider(client, MODEL, stream=True, **kw)


def cuerpo(*objetos: Any) -> Callable[[httpx.Request], httpx.Response]:
    return lambda r: httpx.Response(200, content=ndjson(*objetos), headers={"Content-Type": "application/x-ndjson"})


class TestBufferValidado:
    async def test_payload_pide_stream_y_el_texto_se_recompone(self) -> None:
        visto: list[dict[str, Any]] = []

        def handler(r: httpx.Request) -> httpx.Response:
            visto.append(json.loads(r.content))
            return cuerpo(parcial("Hola, "), parcial("el usuario"), parcial("."), final())(r)

        respuesta = await proveedor_mock(handler).complete(peticion())
        assert visto[0]["stream"] is True
        assert respuesta.text == "Hola, el usuario." and respuesta.complete
        assert respuesta.usage.input_tokens == 11 and respuesta.usage.output_tokens == 7
        assert respuesta.model == MODEL and respuesta.provider == "local"

    async def test_lineas_en_blanco_se_ignoran(self) -> None:
        respuesta = await proveedor_mock(cuerpo(parcial("a"), "", "   ", parcial("b"), final())).complete(peticion())
        assert respuesta.text == "ab"

    async def test_length_marca_incompleta(self) -> None:
        respuesta = await proveedor_mock(cuerpo(parcial("parcial"), final(done_reason="length"))).complete(peticion())
        assert respuesta.text == "parcial" and respuesta.complete is False

    async def test_tool_calls_en_cualquier_fragmento_con_orden(self) -> None:
        c1 = {"function": {"name": "suggest_memory", "arguments": {"content": "a", "kind": "practical_fact"}}}
        c2 = {"function": {"name": "otra", "arguments": {}}}
        respuesta = await proveedor_mock(cuerpo(
            {"model": MODEL, "message": {"role": "assistant", "content": "", "tool_calls": [c1]}, "done": False},
            final(message={"role": "assistant", "content": "", "tool_calls": [c2]}),
        )).complete(peticion(tools_declared=(ToolDeclaration(name="suggest_memory", description="d"),)))
        assert [c.tool_name for c in respuesta.tool_calls] == ["suggest_memory", "otra"]
        assert respuesta.text is None

    async def test_tope_de_caracteres_recorta_con_usage_real(self) -> None:
        respuesta = await proveedor_mock(cuerpo(parcial("x" * 80), parcial("y" * 80), final()), max_response_chars=100).complete(peticion())
        assert respuesta.text == "x" * 80 + "y" * 20 and respuesta.complete is False
        assert respuesta.usage.output_tokens == 7

    async def test_fragmentos_recibidos_se_cuentan(self) -> None:
        """RE-4: el número de fragmentos distingue una entrega incremental de
        una que el runtime mandó de golpe (con herramientas declaradas, el 4B
        real entrega 2 fragmentos: no es incremental)."""
        respuesta = await proveedor_mock(cuerpo(parcial("a"), parcial("b"), parcial("c"), final())).complete(peticion())
        assert respuesta.transport is not None and respuesta.transport.stream_chunks == 4
        de_golpe = await proveedor_mock(cuerpo(final(message={"role": "assistant", "content": "todo junto"}))).complete(peticion())
        assert de_golpe.transport is not None and de_golpe.transport.stream_chunks == 1

    async def test_sin_stream_no_hay_recuento_de_fragmentos(self) -> None:
        s = _sintetico()
        async with s.ServidorOllamaSintetico() as servidor:
            async with httpx.AsyncClient(base_url=servidor.base_url) as client:
                r = await LocalProvider(client, MODEL).complete(peticion())
        assert r.transport is not None and r.transport.stream_chunks is None

    async def test_modelo_solo_en_parciales_se_conserva(self) -> None:
        f = final()
        f.pop("model")
        respuesta = await proveedor_mock(cuerpo(parcial("ok"), f)).complete(peticion())
        assert respuesta.model == MODEL


class TestInvalidaTodoElFlujo:
    @pytest.mark.parametrize("objetos,motivo", [
        ((parcial("a"), "{roto CUERPO-TRAMPA"), "no es JSON"),
        ((parcial("a"), [1, 2], final()), "no es un objeto"),
        ((parcial("a"),), "sin fragmento final"),
        ((), "sin fragmento final"),
        ((parcial("a"), {"model": MODEL, "message": {"content": "b"}}, final()), "done"),
        ((parcial("a"), {**parcial("b"), "model": "otro-modelo"}, final()), "cambió de modelo"),
        ((parcial("a"), {"model": 5, "message": {"content": "b"}, "done": False}, final()), "modelo inválido"),
        ((parcial("a"), {"model": MODEL, "message": "texto", "done": False}, final()), "no es un objeto"),
        ((parcial("a"), {"model": MODEL, "message": {"content": 7}, "done": False}, final()), "no es texto"),
        ((parcial("a"), {"model": MODEL, "message": {"content": "", "tool_calls": "x"}, "done": False}, final()), "no es una lista"),
        ((parcial("a"), {k: v for k, v in final().items() if k != "eval_count"}), "eval_count"),
        (({k: v for k, v in final().items() if k != "model"},), "sin modelo"),
    ])
    async def test_fragmento_invalido(self, objetos: tuple[Any, ...], motivo: str) -> None:
        with pytest.raises(LLMInvalidResponseError, match=motivo) as excinfo:
            await proveedor_mock(cuerpo(*objetos)).complete(peticion())
        texto = str(excinfo.value)
        for trampa in ("BLOQUE-TRAMPA", "PROMPT-TRAMPA", "CUERPO-TRAMPA"):
            assert trampa not in texto

    async def test_vacia_completa_es_invalida(self) -> None:
        with pytest.raises(LLMInvalidResponseError, match="vacía"):
            await proveedor_mock(cuerpo(final())).complete(peticion())


class TestEstadosYFallback:
    @pytest.mark.parametrize("status", [301, 302, 307])
    async def test_redireccion_rechazada(self, status: int) -> None:
        peticiones = 0

        def handler(r: httpx.Request) -> httpx.Response:
            nonlocal peticiones
            peticiones += 1
            return httpx.Response(status, headers={"Location": "http://203.0.113.10/api/chat"})

        with pytest.raises(LLMProviderError, match="redirigir") as excinfo:
            await proveedor_mock(handler).complete(peticion())
        assert peticiones == 1 and "203.0.113.10" not in str(excinfo.value)

    async def test_404_con_fallback_reintenta_en_streaming(self) -> None:
        modelos: list[str] = []

        def handler(r: httpx.Request) -> httpx.Response:
            pedido = json.loads(r.content)["model"]
            modelos.append(pedido)
            if pedido == "qwen3.5:9b":
                return httpx.Response(404, json={"error": "not found"})
            return cuerpo(parcial("ok", model=pedido), final(model=pedido))(r)

        client = httpx.AsyncClient(base_url=BASE_URL, transport=httpx.MockTransport(handler))
        respuesta = await LocalProvider(client, "qwen3.5:9b", stream=True, fallback_model=MODEL).complete(peticion())
        assert modelos == ["qwen3.5:9b", MODEL] and respuesta.model == MODEL

    async def test_500_es_error_de_proveedor_sin_cuerpo(self) -> None:
        with pytest.raises(LLMProviderError) as excinfo:
            await proveedor_mock(lambda r: httpx.Response(500, text="CUERPO-TRAMPA")).complete(peticion())
        assert "CUERPO-TRAMPA" not in str(excinfo.value)


class TestSocketReal:
    async def test_fragmentos_por_chunked_se_recomponen(self) -> None:
        s = _sintetico()
        async with s.ServidorOllamaSintetico(guion=[s.Guion(texto="uno dos tres cuatro cinco", trozos=5)]) as servidor:
            async with httpx.AsyncClient(base_url=servidor.base_url) as client:
                respuesta = await LocalProvider(client, MODEL, stream=True).complete(peticion())
            assert respuesta.text == "uno dos tres cuatro cinco" and respuesta.complete
            assert servidor.peticiones[-1].payload["stream"] is True

    async def test_stream_corrupto_invalida(self) -> None:
        s = _sintetico()
        async with s.ServidorOllamaSintetico(guion=[s.Guion(tipo="stream_corrupto")]) as servidor:
            async with httpx.AsyncClient(base_url=servidor.base_url) as client:
                with pytest.raises(LLMInvalidResponseError):
                    await LocalProvider(client, MODEL, stream=True).complete(peticion())

    async def test_plazo_de_lectura_se_aplica_por_fragmento(self) -> None:
        """Un hueco entre fragmentos mayor que el plazo agota el timeout aunque
        la respuesta completa tardara menos que el techo total del gateway."""
        s = _sintetico()
        async with s.ServidorOllamaSintetico(guion=[s.Guion(tipo="lenta", retardo_s=0.6, trozos=3)]) as servidor:
            async with httpx.AsyncClient(base_url=servidor.base_url) as client:
                t0 = time.perf_counter()
                with pytest.raises(LLMTimeoutError):
                    await LocalProvider(client, MODEL, stream=True).complete(peticion(timeout_s=0.3))
                assert time.perf_counter() - t0 < 1.5

    async def test_cancelacion_a_mitad_del_flujo(self) -> None:
        s = _sintetico()
        async with s.ServidorOllamaSintetico(guion=[s.Guion(tipo="lenta", retardo_s=0.5, trozos=6)]) as servidor:
            async with httpx.AsyncClient(base_url=servidor.base_url) as client:
                tarea = asyncio.ensure_future(LocalProvider(client, MODEL, stream=True).complete(peticion(timeout_s=10.0)))
                await asyncio.sleep(0.8)  # ya llegó al menos un fragmento
                t0 = time.perf_counter()
                tarea.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await tarea
                assert time.perf_counter() - t0 < 0.5

    async def test_conexion_cortada_a_mitad_es_error_de_conexion(self) -> None:
        """El servidor cierra el socket tras el primer fragmento sin
        terminador chunked: error de conexión tipado, sin contenido."""
        async def atender(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            await reader.readuntil(b"\r\n\r\n")
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/x-ndjson\r\nTransfer-Encoding: chunked\r\n\r\n")
            linea = json.dumps(parcial("a")) + "\n"
            writer.write(f"{len(linea):X}\r\n{linea}\r\n".encode())
            await writer.drain()
            writer.close()

        server = await asyncio.start_server(atender, "127.0.0.1", 0)
        puerto = server.sockets[0].getsockname()[1]
        try:
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{puerto}") as client:
                with pytest.raises(LLMConnectionError) as excinfo:
                    await LocalProvider(client, MODEL, stream=True).complete(peticion())
            assert "PROMPT-TRAMPA" not in str(excinfo.value)
        finally:
            server.close()
            await server.wait_closed()


class TestComposicion:
    def test_build_provider_respeta_stream(self) -> None:
        proveedor = build_provider(make_settings(llm={"provider": "local"}, local={"perfil": "ligero", "stream": True}))
        try:
            assert proveedor._build_payload(peticion())["stream"] is True  # noqa: SLF001
        finally:
            asyncio.run(proveedor.close())

    def test_por_defecto_sin_stream(self) -> None:
        proveedor = build_provider(make_settings(llm={"provider": "local"}))
        try:
            assert proveedor._build_payload(peticion())["stream"] is False  # noqa: SLF001
        finally:
            asyncio.run(proveedor.close())
