"""Pruebas del OpenAIProvider con cliente inyectado. Sin red real."""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace

import httpx
import openai as openai_sdk
import pytest

from asuna.llm.gateway import LLMGateway
from asuna.llm.models import ChatMessage, LLMRequest, ToolDeclaration
from asuna.llm.providers.base import (
    LLMAuthenticationError,
    LLMConnectionError,
    LLMInvalidResponseError,
    LLMProviderError,
    LLMRateLimitError,
    LLMTimeoutError,
)
from asuna.llm.providers.openai import OpenAIProvider

MODEL = "gpt-5.4-mini-2026-03-17"


def text_response(
    text: str = "holal usuario",
    model: str = MODEL,
    cached_tokens: int | None = 30,
) -> SimpleNamespace:
    details = (
        SimpleNamespace(cached_tokens=cached_tokens)
        if cached_tokens is not None
        else None
    )
    return SimpleNamespace(
        output=[
            SimpleNamespace(type="reasoning", content=[]),  # se ignora
            SimpleNamespace(
                type="message",
                content=[SimpleNamespace(type="output_text", text=text)],
            ),
        ],
        usage=SimpleNamespace(
            input_tokens=100,
            output_tokens=20,
            input_tokens_details=details,
        ),
        model=model,
    )


class FakeResponsesEndpoint:
    def __init__(self, result=None, error=None, delay_s: float = 0.0) -> None:
        self.result = result
        self.error = error
        self.delay_s = delay_s
        self.calls: list[dict] = []

    async def create(self, **kwargs):
        self.calls.append(kwargs)
        if self.delay_s:
            await asyncio.sleep(self.delay_s)
        if self.error is not None:
            raise self.error
        return self.result


class FakeClient:
    def __init__(self, **endpoint_kwargs) -> None:
        self.responses = FakeResponsesEndpoint(**endpoint_kwargs)


def request(**overrides) -> LLMRequest:
    values = {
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


def http_error(kind, status: int):
    req = httpx.Request("POST", "https://api.openai.com/v1/responses")
    return kind(
        "error", response=httpx.Response(status, request=req), body=None
    )


class TestPrivacyAndLifecycle:
    async def test_store_false_is_always_sent(self) -> None:
        client = FakeClient(result=text_response())
        await OpenAIProvider(client, MODEL).complete(request())
        payload = client.responses.calls[0]
        assert payload["store"] is False  # literal, siempre

    async def test_close_closes_client_exactly_once(self) -> None:
        closes = {"count": 0}

        class ClosableClient(FakeClient):
            async def close(self) -> None:
                closes["count"] += 1

        provider = OpenAIProvider(
            ClosableClient(result=text_response()), MODEL
        )
        await provider.close()
        await provider.close()
        await provider.close()
        assert closes["count"] == 1

    async def test_close_is_noop_for_clients_without_close(self) -> None:
        provider = OpenAIProvider(FakeClient(result=text_response()), MODEL)
        await provider.close()  # no lanza

    async def test_fake_provider_inherits_noop_close(self) -> None:
        from asuna.llm.providers.fake import FakeProvider

        provider = FakeProvider()
        await provider.close()
        await provider.close()  # idempotente


class TestTranslation:
    async def test_exact_message_translation_and_safe_system(self) -> None:
        client = FakeClient(result=text_response())
        provider = OpenAIProvider(client, MODEL)
        await provider.complete(request())
        payload = client.responses.calls[0]
        assert payload["model"] == MODEL
        assert payload["instructions"].startswith("# Persona de ASUNA")
        assert payload["input"] == [
            {"role": "user", "content": "pregunta previa"},
            {"role": "assistant", "content": "respuesta previa"},
            {"role": "user", "content": "PROMPT-ACTUAL-TRAMPA"},
        ]
        # Nada de contenido user elevado a system.
        assert "PROMPT-ACTUAL-TRAMPA" not in payload["instructions"]
        assert "pregunta previa" not in payload["instructions"]
        assert payload["max_output_tokens"] == 512
        assert payload["timeout"] == 12.5
        assert "tools" not in payload

    async def test_tool_declarations_and_function_calls(self) -> None:
        function_call = SimpleNamespace(
            type="function_call",
            name="calendar.list_events",
            arguments='{"range": "hoy"}',
        )
        result = text_response()
        result.output.append(function_call)
        client = FakeClient(result=result)
        provider = OpenAIProvider(client, MODEL)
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
        tools = client.responses.calls[0]["tools"]
        assert tools == [
            {
                "type": "function",
                "name": "calendar.list_events",
                "description": "Lee la agenda",
                "strict": True,
                "parameters": {"type": "object"},
            }
        ]
        assert response.tool_calls[0].tool_name == "calendar.list_events"
        assert response.tool_calls[0].params == {"range": "hoy"}

    async def test_usage_and_reported_model_captured(self) -> None:
        client = FakeClient(result=text_response(model="gpt-5.4-mini"))
        response = await OpenAIProvider(client, MODEL).complete(request())
        assert response.provider == "openai"
        assert response.model == "gpt-5.4-mini"
        assert response.usage.input_tokens == 100
        assert response.usage.cached_input_tokens == 30
        assert response.usage.output_tokens == 20
        assert response.usage.estimated_cost_mxn == 0.0  # el dinero no es suyo

    async def test_missing_cache_details_is_conservative(self) -> None:
        client = FakeClient(result=text_response(cached_tokens=None))
        response = await OpenAIProvider(client, MODEL).complete(request())
        assert response.usage.cached_input_tokens == 0


class TestMalformedResponses:
    @pytest.mark.parametrize(
        "broken",
        [
            SimpleNamespace(output=None, usage=None, model=MODEL),
            SimpleNamespace(output=[], usage=None, model=MODEL),
            SimpleNamespace(
                output=[SimpleNamespace(type="function_call", name="t", arguments="{no json")],
                usage=None,
                model=MODEL,
            ),
            SimpleNamespace(
                output=[SimpleNamespace(type="function_call", name="t", arguments="[1, 2]")],
                usage=None,
                model=MODEL,
            ),
            SimpleNamespace(
                output=[SimpleNamespace(type="function_call", name="", arguments="{}")],
                usage=None,
                model=MODEL,
            ),
        ],
    )
    async def test_invalid_structures_raise_domain_error(self, broken) -> None:
        client = FakeClient(result=broken)
        with pytest.raises(LLMInvalidResponseError):
            await OpenAIProvider(client, MODEL).complete(request())
        assert len(client.responses.calls) == 1  # sin reintentos propios


class TestErrorMapping:
    @pytest.mark.parametrize(
        ("sdk_error", "expected"),
        [
            (
                lambda: http_error(openai_sdk.AuthenticationError, 401),
                LLMAuthenticationError,
            ),
            (
                lambda: http_error(openai_sdk.RateLimitError, 429),
                LLMRateLimitError,
            ),
            (
                lambda: openai_sdk.APIConnectionError(
                    request=httpx.Request("POST", "https://api.openai.com")
                ),
                LLMConnectionError,
            ),
            (
                lambda: openai_sdk.APITimeoutError(
                    request=httpx.Request("POST", "https://api.openai.com")
                ),
                LLMTimeoutError,  # timeout de transporte tipado como timeout
            ),
            (
                lambda: http_error(openai_sdk.InternalServerError, 500),
                LLMProviderError,
            ),
        ],
    )
    async def test_sdk_errors_become_safe_domain_errors(
        self, sdk_error, expected
    ) -> None:
        client = FakeClient(error=sdk_error())
        with pytest.raises(expected) as excinfo:
            await OpenAIProvider(client, MODEL).complete(request())
        message = str(excinfo.value)
        assert "BLOQUE-SISTEMA-TRAMPA" not in message
        assert "PROMPT-ACTUAL-TRAMPA" not in message
        assert "sk-" not in message
        assert len(client.responses.calls) == 1  # una llamada, cero retries


def usage_ns(cached: int | None = 30) -> SimpleNamespace:
    details = (
        SimpleNamespace(cached_tokens=cached) if cached is not None else None
    )
    return SimpleNamespace(
        input_tokens=100, output_tokens=20, input_tokens_details=details
    )


class TestStatusSemantics:
    async def test_completed_and_missing_status_are_normal(self) -> None:
        for status in ("completed", None):
            result = text_response()
            result.status = status
            response = await OpenAIProvider(
                FakeClient(result=result), MODEL
            ).complete(request())
            assert response.complete is True
            assert response.refused is False
            assert response.text == "holal usuario"

    async def test_incomplete_with_partial_text(self) -> None:
        result = text_response(text="texto parcial cortado")
        result.status = "incomplete"
        response = await OpenAIProvider(
            FakeClient(result=result), MODEL
        ).complete(request())
        assert response.complete is False
        assert response.text == "texto parcial cortado"
        assert response.usage.input_tokens == 100  # usage presente

    async def test_incomplete_without_text(self) -> None:
        result = SimpleNamespace(
            output=[], usage=usage_ns(), model=MODEL, status="incomplete"
        )
        response = await OpenAIProvider(
            FakeClient(result=result), MODEL
        ).complete(request())
        assert response.complete is False
        assert response.text is None
        assert response.tool_calls == ()

    async def test_refusal_is_visible_text_and_flagged(self) -> None:
        result = SimpleNamespace(
            output=[
                SimpleNamespace(
                    type="message",
                    content=[
                        SimpleNamespace(
                            type="refusal", refusal="No puedo ayudar con eso."
                        )
                    ],
                )
            ],
            usage=usage_ns(),
            model=MODEL,
            status="completed",
        )
        response = await OpenAIProvider(
            FakeClient(result=result), MODEL
        ).complete(request())
        assert response.refused is True
        assert response.complete is True
        assert response.text == "No puedo ayudar con eso."

    async def test_failed_status_raises_with_usage_attached(self) -> None:
        result = SimpleNamespace(
            output=[], usage=usage_ns(), model=MODEL, status="failed"
        )
        with pytest.raises(LLMInvalidResponseError) as excinfo:
            await OpenAIProvider(FakeClient(result=result), MODEL).complete(
                request()
            )
        assert excinfo.value.usage is not None
        assert excinfo.value.usage.input_tokens == 100
        assert excinfo.value.model == MODEL

    async def test_cancelled_status_without_usage_has_no_charge_payload(
        self,
    ) -> None:
        result = SimpleNamespace(
            output=[], usage=None, model=MODEL, status="cancelled"
        )
        with pytest.raises(LLMInvalidResponseError) as excinfo:
            await OpenAIProvider(FakeClient(result=result), MODEL).complete(
                request()
            )
        assert excinfo.value.usage is None  # sin usage no hay cargo

    async def test_impossible_status_is_rejected(self) -> None:
        result = SimpleNamespace(
            output=[], usage=usage_ns(), model=MODEL, status="quimera"
        )
        with pytest.raises(LLMInvalidResponseError, match="quimera"):
            await OpenAIProvider(FakeClient(result=result), MODEL).complete(
                request()
            )


class TestGatewayIntegration:
    async def test_timeout_and_cancellation(self) -> None:
        slow_client = FakeClient(result=text_response(), delay_s=0.5)
        provider = OpenAIProvider(slow_client, MODEL)
        gateway = LLMGateway(provider)
        with pytest.raises(LLMTimeoutError):
            await gateway.complete(
                system="p",
                messages=(ChatMessage(role="user", content="hola"),),
                timeout_s=0.02,
            )
        task = asyncio.create_task(
            gateway.complete(
                system="p",
                messages=(ChatMessage(role="user", content="hola"),),
                timeout_s=5.0,
            )
        )
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    async def test_no_content_in_logs(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        client = FakeClient(result=text_response(text="RESPUESTA-TRAMPA-OAI"))
        gateway = LLMGateway(OpenAIProvider(client, MODEL))
        with caplog.at_level(logging.DEBUG):
            await gateway.complete(
                system="BLOQUE-SISTEMA-TRAMPA",
                messages=(ChatMessage(role="user", content="PROMPT-ACTUAL-TRAMPA"),),
            )
        for trap in (
            "BLOQUE-SISTEMA-TRAMPA",
            "PROMPT-ACTUAL-TRAMPA",
            "RESPUESTA-TRAMPA-OAI",
        ):
            assert trap not in caplog.text
