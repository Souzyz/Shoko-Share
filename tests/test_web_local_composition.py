"""Composición de la investigación web con modelo local (research_model)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

import asuna.app as app_module
from asuna.app import build_app, build_local_provider
from asuna.config.settings import AsunaSettings
from asuna.llm.providers.fake import FakeProvider
from asuna.llm.providers.local import LocalProvider
from asuna.llm.providers.openai import OpenAIProvider
from asuna.storage.db import is_database_open

PERSONA_FILES = {
    "principios.md": "# Principios\nSoy ASUNA.",
    "comunicacion.md": "# Comunicación\nClara y cercana.",
    "preferencias.yaml": "idioma:\n  principal: es-MX\n",
    "limites.md": "# Límites\nNo invento hechos.",
}


@pytest.fixture
def persona_dir(tmp_path: Path) -> Path:
    directory = tmp_path / "persona"
    directory.mkdir()
    for name, content in PERSONA_FILES.items():
        (directory / name).write_text(content, encoding="utf-8")
    return directory


def make_settings(tmp_path: Path, persona_dir: Path, *, web: dict | None = None,
                  **llm: object) -> AsunaSettings:
    extra = {"web": web} if web is not None else {}
    return AsunaSettings(  # type: ignore[call-arg]
        _env_file=None,
        paths={"data_dir": tmp_path / "data", "persona_dir": persona_dir},
        llm={"provider": "fake", **llm},
        **extra,
    )


def openai_settings(tmp_path: Path, persona_dir: Path, **kwargs) -> AsunaSettings:
    return make_settings(tmp_path, persona_dir, provider="openai", api_key="clave-local", **kwargs)


class ClosingOpenAI(OpenAIProvider):
    """OpenAI sin red: cuenta cierres y puede fallar al cerrar."""

    def __init__(self, model: str, close_error: BaseException | None = None) -> None:
        super().__init__(SimpleNamespace(responses=None), model)
        self.closes = 0
        self.close_error = close_error

    async def close(self) -> None:
        self.closes += 1
        if self.close_error is not None:
            raise self.close_error


class FakeLocal(FakeProvider):
    """Sustituto del proveedor local: jamás abre un cliente HTTP."""

    def __init__(self, close_error: BaseException | None = None) -> None:
        super().__init__()
        self.closes = 0
        self.close_error = close_error

    @property
    def name(self) -> str:
        return "local"

    async def close(self) -> None:
        self.closes += 1
        if self.close_error is not None:
            raise self.close_error


@pytest.fixture
def recorder(monkeypatch):
    """Sustituye el constructor local y registra gateways y conversación."""
    state = SimpleNamespace(locals=[], gateways=[], conversation_kwargs=None,
                            local_close_error=None, local_error=None)

    def fake_build_local(settings):
        if state.local_error is not None:
            raise state.local_error
        provider = FakeLocal(state.local_close_error)
        state.locals.append(provider)
        return provider

    class RecordingGateway(app_module.LLMGateway):
        def __init__(self, provider, **kwargs) -> None:
            super().__init__(provider, **kwargs)
            state.gateways.append(self)

    class RecordingConversation(app_module.ConversationService):
        def __init__(self, **kwargs) -> None:
            state.conversation_kwargs = kwargs
            super().__init__(**kwargs)

    monkeypatch.setattr(app_module, "build_local_provider", fake_build_local)
    monkeypatch.setattr(app_module, "LLMGateway", RecordingGateway)
    monkeypatch.setattr(app_module, "ConversationService", RecordingConversation)
    return state


class TestResearchComposition:
    async def test_openai_primary_owns_separate_local_research(self, tmp_path, persona_dir, recorder):
        settings = openai_settings(tmp_path, persona_dir)
        primary = ClosingOpenAI(settings.llm.model)
        app = await build_app(settings, provider=primary)
        try:
            assert len(recorder.locals) == 1
            local = recorder.locals[0]
            assert app.research_provider is local
            chat = recorder.conversation_kwargs["gateway"]
            research = recorder.conversation_kwargs["research_gateway"]
            # El chat normal sigue en el gateway original de OpenAI.
            assert chat._provider is primary
            assert chat._cost_calculator is not None
            assert research is not chat
            assert research._provider is local
            assert research._budget is app.budget
            assert research._cost_calculator is None
            assert research._enforce_monetary_budget is False
            assert research._default_timeout_s == (
                settings.local.effective_profile().generation_timeout_s)
        finally:
            await app.close()
        assert local.closes == 1
        assert primary.closes == 1

    @pytest.mark.parametrize("llm_provider", ["local", "fake"])
    async def test_local_or_fake_primary_reuses_gateway(self, tmp_path, persona_dir, recorder,
                                                        llm_provider):
        settings = make_settings(tmp_path, persona_dir, provider=llm_provider)
        primary = FakeLocal() if llm_provider == "local" else FakeProvider()
        app = await build_app(settings, provider=primary)
        try:
            assert recorder.locals == []
            assert app.research_provider is None
            assert recorder.conversation_kwargs["research_gateway"] is recorder.conversation_kwargs["gateway"]
        finally:
            await app.close()
        if llm_provider == "local":
            assert primary.closes == 1  # nunca doble cierre

    async def test_chat_opt_out_keeps_original_gateway(self, tmp_path, persona_dir, recorder):
        settings = openai_settings(tmp_path, persona_dir, web={"research_model": "chat"})
        app = await build_app(settings, provider=ClosingOpenAI(settings.llm.model))
        try:
            assert recorder.locals == []
            assert app.research_provider is None
            assert recorder.conversation_kwargs["research_gateway"] is recorder.conversation_kwargs["gateway"]
        finally:
            await app.close()

    async def test_disabled_web_builds_no_local_client(self, tmp_path, persona_dir, recorder):
        settings = openai_settings(tmp_path, persona_dir, web={"enabled": False})
        app = await build_app(settings, provider=ClosingOpenAI(settings.llm.model))
        try:
            assert recorder.locals == []
            assert app.research_provider is None
        finally:
            await app.close()


class TestResearchLifecycle:
    @pytest.mark.parametrize("close_error", [None, RuntimeError("cierre roto"), asyncio.CancelledError()])
    async def test_partial_build_failure_closes_each_owned_resource(
            self, tmp_path, persona_dir, recorder, monkeypatch, close_error):
        recorder.local_close_error = close_error

        def explode(*args, **kwargs):
            raise RuntimeError("fallo de composición")

        monkeypatch.setattr(app_module, "WorkingMemoryService", explode)
        settings = openai_settings(tmp_path, persona_dir)
        primary = ClosingOpenAI(settings.llm.model, close_error=close_error)
        with pytest.raises(RuntimeError, match="fallo de composición"):
            await build_app(settings, provider=primary)
        assert primary.closes == 1
        assert recorder.locals[0].closes == 1
        assert is_database_open(settings.paths.db_file) is False

    async def test_local_constructor_failure_closes_primary_and_db(self, tmp_path, persona_dir, recorder):
        recorder.local_error = RuntimeError("local no construible")
        settings = openai_settings(tmp_path, persona_dir)
        primary = ClosingOpenAI(settings.llm.model)
        with pytest.raises(RuntimeError, match="local no construible"):
            await build_app(settings, provider=primary)
        assert primary.closes == 1
        assert is_database_open(settings.paths.db_file) is False

    @pytest.mark.parametrize("error", [RuntimeError("cierre roto"), asyncio.CancelledError()])
    async def test_close_attempts_research_even_if_primary_fails(self, tmp_path, persona_dir, recorder,
                                                                 error):
        settings = openai_settings(tmp_path, persona_dir)
        primary = ClosingOpenAI(settings.llm.model, close_error=error)
        app = await build_app(settings, provider=primary)
        with pytest.raises(type(error)):
            await app.close()
        assert primary.closes == 1
        assert recorder.locals[0].closes == 1
        assert is_database_open(settings.paths.db_file) is False

    @pytest.mark.parametrize("error", [RuntimeError("cierre roto"), asyncio.CancelledError()])
    async def test_close_attempts_db_if_research_fails(self, tmp_path, persona_dir, recorder, error):
        recorder.local_close_error = error
        settings = openai_settings(tmp_path, persona_dir)
        primary = ClosingOpenAI(settings.llm.model)
        app = await build_app(settings, provider=primary)
        with pytest.raises(type(error)):
            await app.close()
        assert primary.closes == 1
        assert recorder.locals[0].closes == 1
        assert is_database_open(settings.paths.db_file) is False


async def test_build_local_provider_is_independent_of_chat_provider(tmp_path, persona_dir):
    # Construir no conecta: httpx solo abre la conexión al primer pedido.
    provider = build_local_provider(openai_settings(tmp_path, persona_dir))
    try:
        assert isinstance(provider, LocalProvider)
        assert provider.name == "local"
    finally:
        await provider.close()
