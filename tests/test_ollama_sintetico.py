"""CL-0 (cerebro local): el servidor Ollama sintético en loopback sirve la
API nativa de forma determinista y el `LocalProvider` real lo atraviesa por
`httpx` sobre un socket real de 127.0.0.1 (sin MockTransport, sin internet)."""

from __future__ import annotations

import asyncio
import importlib.util
import json
from pathlib import Path

import httpx
import pytest

from asuna.llm.models import ChatMessage, LLMRequest, ToolDeclaration
from asuna.llm.providers.base import (
    LLMInvalidResponseError,
    LLMProviderError,
    LLMTimeoutError,
)
from asuna.llm.providers.local import LocalProvider

REPO = Path(__file__).resolve().parent.parent


def _sintetico():  # noqa: ANN202
    import sys

    nombre = "qa.ollama_sintetico"
    if nombre in sys.modules:
        return sys.modules[nombre]
    spec = importlib.util.spec_from_file_location(nombre, REPO / "qa" / "ollama_sintetico.py")
    modulo = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[nombre] = modulo
    spec.loader.exec_module(modulo)
    return modulo


def peticion(**kw) -> LLMRequest:  # noqa: ANN003
    base = dict(
        system="Persona sintetica de prueba.",
        messages=(ChatMessage(role="user", content="hola"),),
        max_tokens=64,
        timeout_s=5.0,
    )
    base.update(kw)
    return LLMRequest(**base)


class TestServidor:
    @pytest.mark.asyncio
    async def test_tags_y_chat_normal_por_socket_real(self) -> None:
        s = _sintetico()
        async with s.ServidorOllamaSintetico() as servidor:
            async with httpx.AsyncClient(base_url=servidor.base_url) as client:
                tags = (await client.get("/api/tags")).json()
                assert [m["name"] for m in tags["models"]] == ["qwen3.5:4b"]
                proveedor = LocalProvider(client, "qwen3.5:4b", keep_alive="10m")
                respuesta = await proveedor.complete(peticion())
                assert respuesta.text == s.TEXTO_POR_DEFECTO
                assert respuesta.complete and respuesta.model == "qwen3.5:4b"
                assert respuesta.usage.output_tokens > 0 and respuesta.usage.estimated_cost_mxn == 0.0
            enviado = servidor.peticiones[-1].payload
            assert enviado["model"] == "qwen3.5:4b" and enviado["stream"] is False
            assert enviado["messages"][0]["role"] == "system"
            assert enviado["options"] == {"num_predict": 64}

    @pytest.mark.asyncio
    async def test_guion_determinista(self) -> None:
        s = _sintetico()
        guion = [
            s.Guion(tipo="incompleta", texto="respuesta cortad"),
            s.Guion(tipo="tool_calls", tool_calls=[{"function": {"name": "suggest_memory", "arguments": {"content": "x", "kind": "practical_fact"}}}]),
            s.Guion(tipo="sin_usage"),
            s.Guion(tipo="sin_modelo"),
            s.Guion(tipo="json_invalido"),
            s.Guion(tipo="no_objeto"),
            s.Guion(tipo="http_error", http_status=500),
            s.Guion(tipo="modelo_no_existe"),
            s.Guion(tipo="vacia"),
        ]
        async with s.ServidorOllamaSintetico(guion=guion) as servidor:
            async with httpx.AsyncClient(base_url=servidor.base_url) as client:
                proveedor = LocalProvider(client, "qwen3.5:4b")
                r = await proveedor.complete(peticion())
                assert not r.complete and r.text == "respuesta cortad"
                r = await proveedor.complete(peticion(tools_declared=(
                    ToolDeclaration(name="suggest_memory", description="d"),
                )))
                assert r.text is None and r.tool_calls[0].tool_name == "suggest_memory"
                assert r.tool_calls[0].params["kind"] == "practical_fact"
                for esperado in (LLMInvalidResponseError, LLMInvalidResponseError,
                                 LLMInvalidResponseError, LLMInvalidResponseError,
                                 LLMProviderError, LLMProviderError, LLMInvalidResponseError):
                    with pytest.raises(esperado):
                        await proveedor.complete(peticion())
            assert len(servidor.peticiones) == 9

    @pytest.mark.asyncio
    async def test_lenta_agota_el_timeout_del_transporte(self) -> None:
        s = _sintetico()
        async with s.ServidorOllamaSintetico(guion=[s.Guion(tipo="lenta", retardo_s=1.5)]) as servidor:
            async with httpx.AsyncClient(base_url=servidor.base_url) as client:
                proveedor = LocalProvider(client, "qwen3.5:4b")
                with pytest.raises(LLMTimeoutError):
                    await proveedor.complete(peticion(timeout_s=0.3))

    @pytest.mark.asyncio
    async def test_redireccion_fuera_de_loopback_no_se_sigue(self) -> None:
        """Un 302 hacia una dirección remota es un error del proveedor: el
        cliente jamás sigue la redirección (defensa del perímetro loopback)."""
        s = _sintetico()
        async with s.ServidorOllamaSintetico(guion=[s.Guion(tipo="redireccion")]) as servidor:
            async with httpx.AsyncClient(base_url=servidor.base_url) as client:
                proveedor = LocalProvider(client, "qwen3.5:4b")
                with pytest.raises(LLMProviderError):
                    await proveedor.complete(peticion())
            assert len(servidor.peticiones) == 1  # ninguna segunda petición

    @pytest.mark.asyncio
    async def test_stream_ndjson_llega_en_trozos(self) -> None:
        """El servidor emite NDJSON en chunks cuando `stream=true` (base para
        el transporte incremental de CL-3); la suma de trozos es el texto."""
        s = _sintetico()
        async with s.ServidorOllamaSintetico(guion=[s.Guion(texto="uno dos tres cuatro", trozos=3)]) as servidor:
            async with httpx.AsyncClient(base_url=servidor.base_url) as client:
                async with client.stream("POST", "/api/chat", json={"model": "qwen3.5:4b", "messages": [], "stream": True}) as r:
                    lineas = [json.loads(l) async for l in r.aiter_lines() if l.strip()]
            assert "".join(l["message"]["content"] for l in lineas) == "uno dos tres cuatro"
            assert lineas[-1]["done"] is True and lineas[-1]["done_reason"] == "stop"
            assert all(l["done"] is False for l in lineas[:-1])

    @pytest.mark.asyncio
    async def test_no_escribe_nada_en_disco(self, tmp_path, monkeypatch) -> None:  # noqa: ANN001
        s = _sintetico()
        monkeypatch.chdir(tmp_path)
        async with s.ServidorOllamaSintetico() as servidor:
            async with httpx.AsyncClient(base_url=servidor.base_url) as client:
                await LocalProvider(client, "qwen3.5:4b").complete(peticion())
        assert list(tmp_path.iterdir()) == []

    @pytest.mark.asyncio
    async def test_cancelacion_cooperativa(self) -> None:
        s = _sintetico()
        async with s.ServidorOllamaSintetico(guion=[s.Guion(tipo="lenta", retardo_s=2.0)]) as servidor:
            async with httpx.AsyncClient(base_url=servidor.base_url) as client:
                proveedor = LocalProvider(client, "qwen3.5:4b")
                tarea = asyncio.ensure_future(proveedor.complete(peticion(timeout_s=10.0)))
                await asyncio.sleep(0.2)
                tarea.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await tarea
