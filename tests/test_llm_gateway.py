"""Pruebas de FakeProvider y del gateway mínimo."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest
from pydantic import ValidationError

from asuna.llm.gateway import LLMGateway
from asuna.llm.models import ChatMessage, LLMRequest, LLMResponse
from asuna.llm.providers.base import (
    LLMProvider,
    LLMProviderError,
    LLMTimeoutError,
)
from asuna.llm.providers.fake import DEFAULT_TEXT, FakeProvider
from asuna.persona.loader import PersonaLoader

REPO_PERSONA_DIR = Path(__file__).resolve().parent.parent / "persona"

USER_HELLO = (ChatMessage(role="user", content="hola ASUNA"),)


class TestFakeProvider:
    async def test_deterministic_default_response(self) -> None:
        provider = FakeProvider()
        gateway = LLMGateway(provider)
        first = await gateway.complete(system="persona", messages=USER_HELLO)
        second = await gateway.complete(system="persona", messages=USER_HELLO)
        assert first.text == second.text == DEFAULT_TEXT
        assert first.provider == "fake"

    async def test_scripted_responses_in_order(self) -> None:
        provider = FakeProvider(
            script=[
                "primera",
                LLMResponse(text="segunda", provider="fake", latency_ms=7),
                "tercera",
            ]
        )
        gateway = LLMGateway(provider)
        texts = [
            (await gateway.complete(system="p", messages=USER_HELLO)).text
            for _ in range(4)
        ]
        assert texts == ["primera", "segunda", "tercera", DEFAULT_TEXT]

    async def test_call_counter(self) -> None:
        provider = FakeProvider()
        gateway = LLMGateway(provider)
        assert provider.call_count == 0
        for _ in range(3):
            await gateway.complete(system="p", messages=USER_HELLO)
        assert provider.call_count == 3

    async def test_scripted_error_becomes_domain_error(self) -> None:
        provider = FakeProvider(script=[RuntimeError("falla programada"), "bien"])
        gateway = LLMGateway(provider)
        with pytest.raises(LLMProviderError, match="fake"):
            await gateway.complete(system="p", messages=USER_HELLO)
        # Sin reintentos silenciosos: la falla consumió exactamente una llamada.
        assert provider.call_count == 1
        follow_up = await gateway.complete(system="p", messages=USER_HELLO)
        assert follow_up.text == "bien"
        assert provider.call_count == 2


class TestRequestCapture:
    async def test_capture_disabled_by_default(self) -> None:
        provider = FakeProvider()
        await LLMGateway(provider).complete(system="p", messages=USER_HELLO)
        assert provider.captured_requests == ()
        assert provider.call_count == 1

    async def test_capture_limit_discards_oldest(self) -> None:
        provider = FakeProvider(capture_requests=True, capture_limit=2)
        gateway = LLMGateway(provider)
        for text in ("uno", "dos", "tres"):
            await gateway.complete(
                system="p", messages=(ChatMessage(role="user", content=text),)
            )
        captured = provider.captured_requests
        assert len(captured) == 2
        assert [r.messages[0].content for r in captured] == ["dos", "tres"]

    async def test_capture_can_be_cleared(self) -> None:
        provider = FakeProvider(capture_requests=True)
        await LLMGateway(provider).complete(system="p", messages=USER_HELLO)
        assert len(provider.captured_requests) == 1
        provider.clear_captured_requests()
        assert provider.captured_requests == ()

    def test_capture_limit_must_be_positive(self) -> None:
        with pytest.raises(ValueError, match="capture_limit"):
            FakeProvider(capture_requests=True, capture_limit=0)

    async def test_captured_content_never_reaches_logs(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        provider = FakeProvider(capture_requests=True)
        gateway = LLMGateway(provider)
        with caplog.at_level(logging.DEBUG):
            await gateway.complete(
                system="BLOQUE-TRAMPA-CAPTURA",
                messages=(
                    ChatMessage(role="user", content="MENSAJE-TRAMPA-CAPTURA"),
                ),
            )
            provider.clear_captured_requests()
        assert "BLOQUE-TRAMPA-CAPTURA" not in caplog.text
        assert "MENSAJE-TRAMPA-CAPTURA" not in caplog.text


class TestGateway:
    async def test_timeout_becomes_domain_error(self) -> None:
        provider = FakeProvider(delay_s=5.0)
        gateway = LLMGateway(provider)
        with pytest.raises(LLMTimeoutError, match="no respondió"):
            await gateway.complete(
                system="p", messages=USER_HELLO, timeout_s=0.05
            )
        assert provider.call_count == 1  # una llamada, cero reintentos

    async def test_invalid_request_never_reaches_provider(self) -> None:
        provider = FakeProvider()
        gateway = LLMGateway(provider)
        with pytest.raises(ValidationError):
            await gateway.complete(system="p", messages=())
        with pytest.raises(ValidationError):
            await gateway.complete(system="", messages=USER_HELLO)
        assert provider.call_count == 0

    async def test_persona_block_reaches_the_provider(self) -> None:
        persona = PersonaLoader(REPO_PERSONA_DIR).load()
        provider = FakeProvider(capture_requests=True)
        gateway = LLMGateway(provider)
        await gateway.complete(
            system=persona.system_block(), messages=USER_HELLO
        )
        received = provider.captured_requests[0]
        assert received.system.startswith("# Persona de ASUNA")
        assert "## Límites" in received.system

    async def test_no_secrets_nor_settings_can_enter_the_request(self) -> None:
        from asuna.config.settings import AsunaSettings

        provider = FakeProvider()
        gateway = LLMGateway(provider)
        settings = AsunaSettings(_env_file=None)  # type: ignore[call-arg]
        with pytest.raises(ValidationError):
            await gateway.complete(system=settings, messages=USER_HELLO)  # type: ignore[arg-type]
        with pytest.raises(ValidationError):
            LLMRequest(
                system="p",
                messages=USER_HELLO,
                api_key="sk-secreto",  # type: ignore[call-arg]
            )
        assert provider.call_count == 0

    async def test_swapping_provider_instances_needs_no_gateway_changes(
        self,
    ) -> None:
        class OtherProvider(LLMProvider):
            @property
            def name(self) -> str:
                return "otro"

            @property
            def supports_tools(self) -> bool:
                return False

            async def complete(self, request: LLMRequest) -> LLMResponse:
                return LLMResponse(text="desde otro proveedor", provider=self.name)

        for provider, expected in (
            (FakeProvider(script=["desde fake"]), "desde fake"),
            (OtherProvider(), "desde otro proveedor"),
        ):
            gateway = LLMGateway(provider)
            response = await gateway.complete(system="p", messages=USER_HELLO)
            assert response.text == expected

    async def test_no_prompt_content_in_logs(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        provider = FakeProvider(script=["respuesta con dato privado interno"])
        gateway = LLMGateway(provider)
        secret_prompt = "PROMPT-PRIVADO-TRAMPA sobre la vida del usuario"
        with caplog.at_level(logging.DEBUG):
            await gateway.complete(
                system="# Persona de ASUNA\nBLOQUE-PERSONA-TRAMPA",
                messages=(ChatMessage(role="user", content=secret_prompt),),
            )
        assert "PROMPT-PRIVADO-TRAMPA" not in caplog.text
        assert "BLOQUE-PERSONA-TRAMPA" not in caplog.text
        assert "respuesta con dato privado interno" not in caplog.text
        assert "fake" in caplog.text  # el evento sí queda registrado
