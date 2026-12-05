"""Pruebas del LocalProvider con transporte httpx simulado. Sin red real."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, Callable

import httpx
import pytest

from asuna.llm.gateway import LLMGateway
from asuna.llm.models import ChatMessage, LLMRequest, ToolDeclaration
from asuna.llm.providers.base import (
    LLMConnectionError,
    LLMInvalidResponseError,
    LLMProviderError,
    LLMTimeoutError,
)
from asuna.llm.providers.local import CHAT_PATH, LocalProvider

MODEL = "qwen3.5:4b"
BASE_URL = "http://127.0.0.1:11434"


def chat_body(**overrides: Any) -> dict[str, Any]:
    """Respuesta típica de la API nativa `/api/chat` sin streaming."""
    body: dict[str, Any] = {
        "model": MODEL,
        "created_at": "2026-07-20T18:00:00Z",
        "message": {"role": "assistant", "content": "holal usuario"},
        "done": True,
        "done_reason": "stop",
        "prompt_eval_count": 100,
        "eval_count": 20,
    }
    body.update(overrides)
    return body


class Recorder:
    """Captura las peticiones que atraviesan el transporte simulado."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []

    def payload(self, index: int = 0) -> dict[str, Any]:
        return json.loads(self.requests[index].content.decode("utf-8"))


def make_provider(
    handler: Callable[[httpx.Request], httpx.Response],
    recorder: Recorder | None = None,
    **provider_kwargs: Any,
) -> LocalProvider:
    def recording_handler(request: httpx.Request) -> httpx.Response:
        if recorder is not None:
            recorder.requests.append(request)
        return handler(request)

    client = httpx.AsyncClient(
        base_url=BASE_URL, transport=httpx.MockTransport(recording_handler)
    )
    return LocalProvider(client, MODEL, **provider_kwargs)


def ok_handler(body: dict[str, Any]) -> Callable[[httpx.Request], httpx.Response]:
    return lambda request: httpx.Response(200, json=body)


def request(**overrides: Any) -> LLMRequest:
    values: dict[str, Any] = {
        "system": "# Persona de ASUNA\nBLOQUE-SISTEMA-TRAMPA",
        "messages": (
            ChatMessage(role="user", content="pregunta previa"),
            ChatMessage(role="assistant", content="respuesta previa"),
            ChatMessage(role="user", content="PROMPT-ACTUAL-TRAMPA"),
        ),
        "max_tokens": 512,
        "timeout_s": 12.5,
    }
    values.update(overrides)
    return LLMRequest(**values)  # type: ignore[arg-type]


def assert_no_private_content(rendered: str) -> None:
    for trap in (
        "BLOQUE-SISTEMA-TRAMPA",
        "PROMPT-ACTUAL-TRAMPA",
        "pregunta previa",
        "respuesta previa",
    ):
        assert trap not in rendered


class TestTranslation:
    async def test_exact_payload_and_roles(self) -> None:
        recorder = Recorder()
        provider = make_provider(ok_handler(chat_body()), recorder)
        await provider.complete(request())
        assert recorder.requests[0].url.path == CHAT_PATH
        assert recorder.requests[0].url.host == "127.0.0.1"
        payload = recorder.payload()
        assert payload["model"] == MODEL
        assert payload["stream"] is False  # por defecto (sin stream)
        assert payload["think"] is False
        assert payload["keep_alive"] == "10m"
        assert payload["options"] == {"num_predict": 512}
        assert payload["messages"] == [
            {
                "role": "system",
                "content": "# Persona de ASUNA\nBLOQUE-SISTEMA-TRAMPA",
            },
            {"role": "user", "content": "pregunta previa"},
            {"role": "assistant", "content": "respuesta previa"},
            {"role": "user", "content": "PROMPT-ACTUAL-TRAMPA"},
        ]
        # Nada de contenido user elevado a system.
        assert "PROMPT-ACTUAL-TRAMPA" not in payload["messages"][0]["content"]
        assert "tools" not in payload

    async def test_think_and_keep_alive_are_configurable(self) -> None:
        recorder = Recorder()
        provider = make_provider(
            ok_handler(chat_body()), recorder, think=True, keep_alive="-1"
        )
        await provider.complete(request())
        payload = recorder.payload()
        assert payload["think"] is True
        assert payload["keep_alive"] == "-1"

    async def test_tool_declarations_and_tool_calls(self) -> None:
        recorder = Recorder()
        body = chat_body(
            message={
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "function": {
                            "name": "calendar.list_events",
                            "arguments": {"range": "hoy"},
                        }
                    }
                ],
            }
        )
        provider = make_provider(ok_handler(body), recorder)
        response = await provider.complete(
            request(
                tools_declared=(
                    ToolDeclaration(
                        name="calendar.list_events",
                        description="Lee la agenda",
                        params_schema={"type": "object"},
                    ),
                )
            )
        )
        assert recorder.payload()["tools"] == [
            {
                "type": "function",
                "function": {
                    "name": "calendar.list_events",
                    "description": "Lee la agenda",
                    "parameters": {"type": "object"},
                },
            }
        ]
        assert response.text is None
        assert response.tool_calls[0].tool_name == "calendar.list_events"
        assert response.tool_calls[0].params == {"range": "hoy"}

    async def test_string_arguments_are_parsed(self) -> None:
        body = chat_body(
            message={
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "function": {
                            "name": "t",
                            "arguments": '{"clave": "valor"}',
                        }
                    }
                ],
            }
        )
        response = await make_provider(ok_handler(body)).complete(request())
        assert response.tool_calls[0].params == {"clave": "valor"}

    async def test_usage_model_and_zero_cost(self) -> None:
        response = await make_provider(ok_handler(chat_body())).complete(
            request()
        )
        assert response.provider == "local"
        assert response.model == MODEL
        assert response.usage.input_tokens == 100
        assert response.usage.output_tokens == 20
        assert response.usage.cached_input_tokens == 0
        assert response.usage.estimated_cost_mxn == 0.0  # el local no factura
        assert response.latency_ms >= 0
        assert response.complete is True
        assert response.refused is False

    async def test_explicit_zero_counts_are_valid(self) -> None:
        # Un cero reportado explícitamente por el runtime es válido.
        response = await make_provider(
            ok_handler(chat_body(prompt_eval_count=0, eval_count=0))
        ).complete(request())
        assert response.usage.input_tokens == 0
        assert response.usage.output_tokens == 0

    @pytest.mark.parametrize("missing", ["prompt_eval_count", "eval_count"])
    async def test_missing_counts_are_invalid_never_fake_zero(
        self, missing: str
    ) -> None:
        # Conteos obligatorios (contrato de /api/chat): un conteo ausente
        # es respuesta inválida, jamás un falso "0 tokens" en telemetría.
        body = chat_body()
        del body[missing]
        with pytest.raises(LLMInvalidResponseError, match=missing) as excinfo:
            await make_provider(ok_handler(body)).complete(request())
        # El usage era inválido: no viaja nada que registrar.
        assert excinfo.value.usage is None

    async def test_thinking_field_is_never_exposed(self) -> None:
        body = chat_body(
            message={
                "role": "assistant",
                "content": "holal usuario",
                "thinking": "RAZONAMIENTO-TRAMPA",
            }
        )
        response = await make_provider(ok_handler(body)).complete(request())
        assert response.text == "holal usuario"
        assert "RAZONAMIENTO-TRAMPA" not in (response.text or "")


class TestCompleteness:
    async def test_length_cut_is_incomplete(self) -> None:
        body = chat_body(done_reason="length")
        body["message"]["content"] = "texto parcial cortado"
        response = await make_provider(ok_handler(body)).complete(request())
        assert response.complete is False
        assert response.text == "texto parcial cortado"
        assert response.usage.input_tokens == 100  # usage presente

    async def test_done_false_is_incomplete(self) -> None:
        response = await make_provider(
            ok_handler(chat_body(done=False, done_reason=None))
        ).complete(request())
        assert response.complete is False

    async def test_unknown_done_reason_is_conservatively_incomplete(
        self,
    ) -> None:
        response = await make_provider(
            ok_handler(chat_body(done_reason="unload"))
        ).complete(request())
        assert response.complete is False

    async def test_incomplete_without_text_is_allowed(self) -> None:
        body = chat_body(done=False, done_reason=None)
        body["message"]["content"] = ""
        response = await make_provider(ok_handler(body)).complete(request())
        assert response.complete is False
        assert response.text is None
        assert response.tool_calls == ()


class TestMalformedResponses:
    async def test_non_json_body(self) -> None:
        provider = make_provider(
            lambda request: httpx.Response(200, text="<html>no soy json")
        )
        with pytest.raises(LLMInvalidResponseError):
            await provider.complete(request())

    async def test_json_that_is_not_an_object(self) -> None:
        provider = make_provider(
            lambda request: httpx.Response(200, json=[1, 2, 3])
        )
        with pytest.raises(LLMInvalidResponseError):
            await provider.complete(request())

    @pytest.mark.parametrize(
        "mutation",
        [
            {"message": None},
            {"message": "no soy objeto"},
            {"message": {"role": "assistant", "content": 42}},
            {"model": None},
            {"model": "   "},
            {"done": None},
            {"done": "yes"},
            {"done_reason": 5},
            {
                "message": {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": "no soy lista",
                }
            },
            {
                "message": {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [{"function": {"name": "", "arguments": {}}}],
                }
            },
            {
                "message": {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {"function": {"name": "t", "arguments": "{roto"}}
                    ],
                }
            },
            {
                "message": {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {"function": {"name": "t", "arguments": [1, 2]}}
                    ],
                }
            },
        ],
    )
    async def test_invalid_structures_raise_domain_error(
        self, mutation: dict[str, Any]
    ) -> None:
        recorder = Recorder()
        provider = make_provider(
            ok_handler(chat_body(**mutation)), recorder
        )
        with pytest.raises(LLMInvalidResponseError) as excinfo:
            await provider.complete(request())
        assert_no_private_content(str(excinfo.value) + repr(excinfo.value))
        assert len(recorder.requests) == 1  # sin reintentos propios

    async def test_empty_complete_response_is_invalid(self) -> None:
        body = chat_body()
        body["message"]["content"] = "   "
        with pytest.raises(LLMInvalidResponseError, match="vacía"):
            await make_provider(ok_handler(body)).complete(request())

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("prompt_eval_count", -1),
            ("prompt_eval_count", True),
            ("prompt_eval_count", "100"),
            ("eval_count", -5),
            ("eval_count", False),
        ],
    )
    async def test_present_but_invalid_counts_are_rejected(
        self, field: str, value: Any
    ) -> None:
        with pytest.raises(LLMInvalidResponseError, match=field):
            await make_provider(
                ok_handler(chat_body(**{field: value}))
            ).complete(request())

    async def test_consumed_usage_travels_in_the_error(self) -> None:
        # Contenido inservible con usage válido: los tokens viajan en el
        # error para contabilizarse (con costo 0) exactamente una vez.
        body = chat_body(message=None)
        with pytest.raises(LLMInvalidResponseError) as excinfo:
            await make_provider(ok_handler(body)).complete(request())
        assert excinfo.value.usage is not None
        assert excinfo.value.usage.input_tokens == 100
        assert excinfo.value.usage.estimated_cost_mxn == 0.0
        assert excinfo.value.model == MODEL

    async def test_missing_model_attaches_usage_without_model(self) -> None:
        body = chat_body()
        del body["model"]
        with pytest.raises(LLMInvalidResponseError, match="modelo") as excinfo:
            await make_provider(ok_handler(body)).complete(request())
        assert excinfo.value.usage is not None
        assert excinfo.value.model is None


class TestErrorMapping:
    async def test_runtime_down_is_connection_error(self) -> None:
        def refuse(req: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("connection refused", request=req)

        with pytest.raises(LLMConnectionError) as excinfo:
            await make_provider(refuse).complete(request())
        message = str(excinfo.value)
        assert "runtime local" in message
        assert_no_private_content(message)

    @pytest.mark.parametrize(
        "error_type", [httpx.ReadTimeout, httpx.ConnectTimeout]
    )
    async def test_transport_timeout_is_timeout_error(
        self, error_type: type[httpx.TimeoutException]
    ) -> None:
        def slow(req: httpx.Request) -> httpx.Response:
            raise error_type("timeout", request=req)

        with pytest.raises(LLMTimeoutError):
            await make_provider(slow).complete(request())

    @pytest.mark.parametrize("status", [404, 500])
    async def test_http_error_status_is_safe_provider_error(
        self, status: int
    ) -> None:
        recorder = Recorder()
        provider = make_provider(
            lambda request: httpx.Response(
                status, json={"error": "detalle interno del runtime"}
            ),
            recorder,
        )
        with pytest.raises(LLMProviderError, match=str(status)) as excinfo:
            await provider.complete(request())
        message = str(excinfo.value)
        assert_no_private_content(message)
        # El cuerpo de error del runtime no se copia al mensaje de dominio.
        assert "detalle interno" not in message
        assert len(recorder.requests) == 1  # una llamada, cero retries

    async def test_model_not_found_hint_on_404(self) -> None:
        provider = make_provider(
            lambda request: httpx.Response(404, json={"error": "x"})
        )
        with pytest.raises(LLMProviderError, match="descargado"):
            await provider.complete(request())

    async def test_cancellation_propagates(self) -> None:
        def cancel(req: httpx.Request) -> httpx.Response:
            raise asyncio.CancelledError()

        with pytest.raises(asyncio.CancelledError):
            await make_provider(cancel).complete(request())


class TestLifecycle:
    async def test_empty_model_is_rejected(self) -> None:
        client = httpx.AsyncClient(base_url=BASE_URL)
        try:
            with pytest.raises(ValueError):
                LocalProvider(client, "   ")
        finally:
            await client.aclose()

    async def test_name_and_tools(self) -> None:
        provider = make_provider(ok_handler(chat_body()))
        assert provider.name == "local"
        assert provider.supports_tools is True

    async def test_close_closes_client_exactly_once(self) -> None:
        closes = {"count": 0}

        class SpyClient:
            async def aclose(self) -> None:
                closes["count"] += 1

        provider = LocalProvider(SpyClient(), MODEL)
        await provider.close()
        await provider.close()
        await provider.close()
        assert closes["count"] == 1

    async def test_failed_close_can_be_retried(self) -> None:
        attempts = {"count": 0}

        class FlakyClient:
            async def aclose(self) -> None:
                attempts["count"] += 1
                if attempts["count"] == 1:
                    raise OSError("cierre fallido")

        provider = LocalProvider(FlakyClient(), MODEL)
        with pytest.raises(OSError):
            await provider.close()
        await provider.close()  # reintento exitoso
        await provider.close()  # ya cerrado: no-op
        assert attempts["count"] == 2


class TestGatewayIntegration:
    async def test_gateway_timeout_over_slow_runtime(self) -> None:
        async def slow(req: httpx.Request) -> httpx.Response:
            await asyncio.sleep(0.5)
            return httpx.Response(200, json=chat_body())

        client = httpx.AsyncClient(
            base_url=BASE_URL, transport=httpx.MockTransport(slow)
        )
        gateway = LLMGateway(LocalProvider(client, MODEL))
        try:
            with pytest.raises(LLMTimeoutError):
                await gateway.complete(
                    system="p",
                    messages=(ChatMessage(role="user", content="hola"),),
                    timeout_s=0.02,
                )
        finally:
            await client.aclose()

    async def test_no_content_in_logs(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        body = chat_body()
        body["message"]["content"] = "RESPUESTA-TRAMPA-LOCAL"
        gateway = LLMGateway(make_provider(ok_handler(body)))
        with caplog.at_level(logging.DEBUG):
            await gateway.complete(
                system="BLOQUE-SISTEMA-TRAMPA",
                messages=(
                    ChatMessage(role="user", content="PROMPT-ACTUAL-TRAMPA"),
                ),
            )
        assert_no_private_content(caplog.text)
        assert "RESPUESTA-TRAMPA-LOCAL" not in caplog.text
