"""Pruebas de los contratos LLM: validación, campos prohibidos e
intercambiabilidad de proveedores."""

from __future__ import annotations

import pytest
from pydantic import SecretStr, ValidationError

from asuna.config.settings import AsunaSettings
from asuna.llm.models import (
    ChatMessage,
    LLMRequest,
    LLMResponse,
    ToolCallRequest,
    UsageMetadata,
)
from asuna.llm.providers.base import LLMProvider


def valid_request(**overrides: object) -> LLMRequest:
    values: dict[str, object] = {
        "system": "# Persona de ASUNA\nSoy ASUNA.",
        "messages": (ChatMessage(role="user", content="hola"),),
    }
    values.update(overrides)
    return LLMRequest(**values)  # type: ignore[arg-type]


class TestLLMRequest:
    def test_valid_request_builds_and_is_frozen(self) -> None:
        request = valid_request()
        assert request.max_tokens == 1024
        assert request.timeout_s == 30.0
        with pytest.raises(ValidationError):
            request.system = "otro"  # type: ignore[misc]

    def test_requires_messages(self) -> None:
        with pytest.raises(ValidationError):
            valid_request(messages=())

    def test_invalid_role_rejected(self) -> None:
        with pytest.raises(ValidationError):
            ChatMessage(role="system", content="x")  # type: ignore[arg-type]

    def test_generation_params_validated(self) -> None:
        with pytest.raises(ValidationError):
            valid_request(max_tokens=0)
        with pytest.raises(ValidationError):
            valid_request(timeout_s=0)


class TestForbiddenPayloads:
    def test_extra_fields_are_rejected(self) -> None:
        for forbidden in ("api_key", "settings", "credentials", "db_path"):
            with pytest.raises(ValidationError):
                valid_request(**{forbidden: "valor"})

    def test_settings_object_cannot_be_the_system_block(self) -> None:
        settings = AsunaSettings(_env_file=None)  # type: ignore[call-arg]
        with pytest.raises(ValidationError):
            valid_request(system=settings)

    def test_secretstr_is_rejected_as_content(self) -> None:
        with pytest.raises(ValidationError):
            ChatMessage(role="user", content=SecretStr("sk-secreto"))  # type: ignore[arg-type]
        with pytest.raises(ValidationError):
            valid_request(system=SecretStr("clave"))

    def test_non_string_system_is_rejected(self) -> None:
        with pytest.raises(ValidationError):
            valid_request(system={"config": "interna"})


class TestLLMResponse:
    def test_separates_text_tools_usage_and_metadata(self) -> None:
        response = LLMResponse(
            text="holal usuario",
            tool_calls=(ToolCallRequest(tool_name="calendar.list_events"),),
            usage=UsageMetadata(input_tokens=10, output_tokens=5),
            provider="fake",
            latency_ms=12,
        )
        assert response.text == "holal usuario"
        assert response.tool_calls[0].tool_name == "calendar.list_events"
        assert response.usage.output_tokens == 5

    def test_blank_text_rejected(self) -> None:
        with pytest.raises(ValidationError):
            LLMResponse(text="   ", provider="fake")

    def test_usage_rejects_negatives(self) -> None:
        with pytest.raises(ValidationError):
            UsageMetadata(input_tokens=-1)
        with pytest.raises(ValidationError):
            UsageMetadata(estimated_cost_mxn=-0.1)


class _ProviderA(LLMProvider):
    @property
    def name(self) -> str:
        return "prov-a"

    @property
    def supports_tools(self) -> bool:
        return True

    async def complete(self, request: LLMRequest) -> LLMResponse:
        return LLMResponse(text="respuesta A", provider=self.name)


class _ProviderB(LLMProvider):
    @property
    def name(self) -> str:
        return "prov-b"

    @property
    def supports_tools(self) -> bool:
        return False

    async def complete(self, request: LLMRequest) -> LLMResponse:
        return LLMResponse(text="respuesta B", provider=self.name)


class TestProviderInterface:
    def test_interface_cannot_be_instantiated(self) -> None:
        with pytest.raises(TypeError):
            LLMProvider()  # type: ignore[abstract]

    async def test_providers_are_interchangeable(self) -> None:
        async def use(provider: LLMProvider) -> str:
            response = await provider.complete(valid_request())
            assert response.provider == provider.name
            assert response.text is not None
            return response.text

        assert await use(_ProviderA()) == "respuesta A"
        assert await use(_ProviderB()) == "respuesta B"
