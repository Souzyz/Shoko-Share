"""Pruebas de la composición de la aplicación y del costo real en el gateway."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import httpx
import pytest

from asuna.app import (
    AppConfigurationError,
    build_app,
    build_provider,
)
from asuna.config.settings import AsunaSettings
from asuna.llm.pricing import UnknownModelPricingError
from asuna.llm.providers.fake import FakeProvider
from asuna.llm.providers.local import LocalProvider
from asuna.llm.providers.openai import OpenAIProvider
from asuna.storage.repos.usage_costs import UsageCostsRepo

NOW = datetime(2026, 7, 19, 12, 0, 0, tzinfo=timezone.utc)
MODEL = "gpt-5.4-mini-2026-03-17"


def mes_local(momento: datetime, settings: AsunaSettings) -> str:
    """Mes AAAA-MM del instante FIJO en la zona de LOS MISMOS settings del
    app bajo prueba: las expectativas derivan del reloj inyectado
    (`budget_clock`), jamás del calendario real de la máquina."""
    return momento.astimezone(ZoneInfo(settings.timezone)).strftime("%Y-%m")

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


def make_settings(
    tmp_path: Path, persona_dir: Path, **llm_overrides: object
) -> AsunaSettings:
    llm: dict[str, object] = {"provider": "fake"}
    llm.update(llm_overrides)
    return AsunaSettings(  # type: ignore[call-arg]
        _env_file=None,
        paths={"data_dir": tmp_path / "data", "persona_dir": persona_dir},
        llm=llm,
    )


def openai_fake_client(text: str = "hola desde openai falso"):
    class _Endpoint:
        def __init__(self) -> None:
            self.calls: list[dict] = []

        async def create(self, **kwargs):
            self.calls.append(kwargs)
            return SimpleNamespace(
                output=[
                    SimpleNamespace(
                        type="message",
                        content=[
                            SimpleNamespace(type="output_text", text=text)
                        ],
                    )
                ],
                usage=SimpleNamespace(
                    input_tokens=100,
                    output_tokens=20,
                    input_tokens_details=SimpleNamespace(cached_tokens=30),
                ),
                model=MODEL,
            )

    client = SimpleNamespace(responses=_Endpoint())
    return client


class TestStrictAccounting:
    def _client_with(self, response):
        class _Endpoint:
            def __init__(self) -> None:
                self.calls: list[dict] = []

            async def create(self, **kwargs):
                self.calls.append(kwargs)
                return response

        return SimpleNamespace(responses=_Endpoint())

    async def test_missing_usage_creates_no_free_row(
        self, tmp_path: Path, persona_dir: Path
    ) -> None:
        from asuna.llm.providers.base import LLMInvalidResponseError

        no_usage = SimpleNamespace(
            output=[
                SimpleNamespace(
                    type="message",
                    content=[SimpleNamespace(type="output_text", text="hola")],
                )
            ],
            usage=None,
            model=MODEL,
        )
        settings = make_settings(
            tmp_path, persona_dir, provider="openai", api_key="clave-local"
        )
        app = await build_app(
            settings,
            provider=OpenAIProvider(self._client_with(no_usage), MODEL),
            budget_clock=lambda: NOW,  # reloj fijo SOLO del presupuesto
        )
        try:
            with pytest.raises(LLMInvalidResponseError):
                await app.conversation.handle("cli", "hola", now=NOW)
            assert await UsageCostsRepo(app.db).list_month(mes_local(NOW, settings)) == []
        finally:
            await app.close()

    async def test_malformed_content_with_usage_records_exactly_once(
        self, tmp_path: Path, persona_dir: Path
    ) -> None:
        from asuna.llm.providers.base import LLMInvalidResponseError

        broken_with_usage = SimpleNamespace(
            output=[
                SimpleNamespace(
                    type="function_call", name="tool", arguments="{no json"
                )
            ],
            usage=SimpleNamespace(
                input_tokens=100,
                output_tokens=20,
                input_tokens_details=SimpleNamespace(cached_tokens=30),
            ),
            model=MODEL,
        )
        settings = make_settings(
            tmp_path, persona_dir, provider="openai", api_key="clave-local"
        )
        app = await build_app(
            settings,
            provider=OpenAIProvider(self._client_with(broken_with_usage), MODEL),
            budget_clock=lambda: NOW,
        )
        try:
            with pytest.raises(LLMInvalidResponseError):
                await app.conversation.handle("cli", "hola", now=NOW)
            rows = await UsageCostsRepo(app.db).list_month(mes_local(NOW, settings))
            assert len(rows) == 1  # el uso consumido se contabiliza una vez
            assert rows[0].cost_mxn == 0.002895
            assert rows[0].model == MODEL
        finally:
            await app.close()

    async def test_unknown_reported_model_keeps_text_and_locks_budget(
        self,
        tmp_path: Path,
        persona_dir: Path,
        caplog,
    ) -> None:
        import logging

        from asuna.llm.budget import BudgetUnavailableError

        unknown_model = SimpleNamespace(
            output=[
                SimpleNamespace(
                    type="message",
                    content=[
                        SimpleNamespace(
                            type="output_text", text="TEXTO-MODELO-RARO"
                        )
                    ],
                )
            ],
            usage=SimpleNamespace(
                input_tokens=100,
                output_tokens=20,
                input_tokens_details=None,
            ),
            model="gpt-9-desconocido",
        )
        settings = make_settings(
            tmp_path, persona_dir, provider="openai", api_key="clave-local"
        )
        provider = OpenAIProvider(self._client_with(unknown_model), MODEL)
        app = await build_app(
            settings, provider=provider, budget_clock=lambda: NOW
        )
        try:
            with caplog.at_level(logging.DEBUG):
                reply = await app.conversation.handle("cli", "hola", now=NOW)
            # El texto pagado se conserva; nada se registra ni se inventa.
            assert reply.text == "TEXTO-MODELO-RARO"
            assert reply.usage_recorded is False
            assert reply.accounting_error is not None
            assert "gpt-9-desconocido" in reply.accounting_error
            assert "TEXTO-MODELO-RARO" not in reply.accounting_error
            assert "TEXTO-MODELO-RARO" not in caplog.text
            assert await UsageCostsRepo(app.db).list_month(mes_local(NOW, settings)) == []
            # Presupuesto fail-closed: la siguiente llamada ni sale.
            with pytest.raises(BudgetUnavailableError):
                await app.conversation.handle("cli", "otra", now=NOW)
        finally:
            await app.close()


class TestResponseStatusEndToEnd:
    def _client_with(self, response):
        class _Endpoint:
            async def create(self, **kwargs):
                return response

        return SimpleNamespace(responses=_Endpoint())

    async def test_incomplete_reply_is_shown_counted_but_not_persisted(
        self, tmp_path: Path, persona_dir: Path
    ) -> None:
        from asuna.core.session import SessionService
        from asuna.storage.repos.session_state import SessionStateRepo

        incomplete = SimpleNamespace(
            output=[
                SimpleNamespace(
                    type="message",
                    content=[
                        SimpleNamespace(
                            type="output_text", text="respuesta cortad"
                        )
                    ],
                )
            ],
            usage=SimpleNamespace(
                input_tokens=100,
                output_tokens=20,
                input_tokens_details=None,
            ),
            model=MODEL,
            status="incomplete",
        )
        settings = make_settings(
            tmp_path, persona_dir, provider="openai", api_key="clave-local"
        )
        app = await build_app(
            settings,
            provider=OpenAIProvider(self._client_with(incomplete), MODEL),
            budget_clock=lambda: NOW,
        )
        try:
            reply = await app.conversation.handle("cli", "hola", now=NOW)
            assert reply.text == "respuesta cortad"
            assert reply.complete is False
            assert reply.persisted is False
            assert reply.usage_recorded is True
            # El uso se contabilizó una vez; la sesión quedó intacta.
            assert len(await UsageCostsRepo(app.db).list_month(mes_local(NOW, settings))) == 1
            snapshot = await SessionService(SessionStateRepo(app.db)).load("cli")
            assert snapshot.turns == ()
        finally:
            await app.close()

    async def test_failed_status_counts_usage_once_and_errors_safely(
        self, tmp_path: Path, persona_dir: Path
    ) -> None:
        from asuna.llm.providers.base import LLMInvalidResponseError

        failed = SimpleNamespace(
            output=[],
            usage=SimpleNamespace(
                input_tokens=100,
                output_tokens=20,
                input_tokens_details=None,
            ),
            model=MODEL,
            status="failed",
        )
        settings = make_settings(
            tmp_path, persona_dir, provider="openai", api_key="clave-local"
        )
        app = await build_app(
            settings,
            provider=OpenAIProvider(self._client_with(failed), MODEL),
            budget_clock=lambda: NOW,
        )
        try:
            with pytest.raises(LLMInvalidResponseError, match="failed"):
                await app.conversation.handle("cli", "hola", now=NOW)
            rows = await UsageCostsRepo(app.db).list_month(mes_local(NOW, settings))
            assert len(rows) == 1
            assert rows[0].model == MODEL
        finally:
            await app.close()

    async def test_refusal_is_persisted_as_complete_exchange(
        self, tmp_path: Path, persona_dir: Path
    ) -> None:
        from asuna.core.session import SessionService
        from asuna.storage.repos.session_state import SessionStateRepo

        refusal = SimpleNamespace(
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
            usage=SimpleNamespace(
                input_tokens=100,
                output_tokens=20,
                input_tokens_details=None,
            ),
            model=MODEL,
            status="completed",
        )
        settings = make_settings(
            tmp_path, persona_dir, provider="openai", api_key="clave-local"
        )
        app = await build_app(
            settings, provider=OpenAIProvider(self._client_with(refusal), MODEL)
        )
        try:
            reply = await app.conversation.handle("cli", "hola", now=NOW)
            assert reply.refused is True
            assert reply.complete is True
            assert reply.persisted is True
            assert reply.text == "No puedo ayudar con eso."
            snapshot = await SessionService(SessionStateRepo(app.db)).load("cli")
            assert len(snapshot.turns) == 2
        finally:
            await app.close()


class TestMandatoryReportedModel:
    def _client_with_model_field(self, model_value):
        response = SimpleNamespace(
            output=[
                SimpleNamespace(
                    type="message",
                    content=[
                        SimpleNamespace(
                            type="output_text", text="TEXTO-SIN-MODELO"
                        )
                    ],
                )
            ],
            usage=SimpleNamespace(
                input_tokens=100, output_tokens=20, input_tokens_details=None
            ),
            status="completed",
        )
        if model_value is not ...:
            response.model = model_value

        class _Endpoint:
            async def create(self, **kwargs):
                return response

        return SimpleNamespace(responses=_Endpoint())

    @pytest.mark.parametrize("model_value", [..., "", "   ", 123])
    async def test_invalid_reported_model_never_uses_configured_rates(
        self, tmp_path: Path, persona_dir: Path, model_value, caplog
    ) -> None:
        import logging

        from asuna.llm.budget import BudgetUnavailableError

        settings = make_settings(
            tmp_path, persona_dir, provider="openai", api_key="clave-local"
        )
        provider = OpenAIProvider(
            self._client_with_model_field(model_value), MODEL
        )
        app = await build_app(
            settings, provider=provider, budget_clock=lambda: NOW
        )
        try:
            with caplog.at_level(logging.DEBUG):
                reply = await app.conversation.handle("cli", "hola", now=NOW)
            # El texto pagado se conserva; nada se registra con la tarifa
            # configurada ni con ninguna otra.
            assert reply.text == "TEXTO-SIN-MODELO"
            assert reply.usage_recorded is False
            assert reply.accounting_error is not None
            assert "TEXTO-SIN-MODELO" not in reply.accounting_error
            assert "TEXTO-SIN-MODELO" not in caplog.text
            assert await UsageCostsRepo(app.db).list_month(mes_local(NOW, settings)) == []
            with pytest.raises(BudgetUnavailableError):
                await app.conversation.handle("cli", "otra", now=NOW)
        finally:
            await app.close()

    async def test_normal_path_with_reported_snapshot_still_works(
        self, tmp_path: Path, persona_dir: Path
    ) -> None:
        settings = make_settings(
            tmp_path, persona_dir, provider="openai", api_key="clave-local"
        )
        app = await build_app(
            settings,
            provider=OpenAIProvider(openai_fake_client(), settings.llm.model),
        )
        try:
            reply = await app.conversation.handle("cli", "hola", now=NOW)
            assert reply.usage_recorded is True
            assert reply.usage.estimated_cost_mxn == 0.002895
        finally:
            await app.close()


class TestRetryableProviderClose:
    class _FlakyClient:
        def __init__(self, failures: int = 0, delay_s: float = 0.0) -> None:
            self.failures = failures
            self.delay_s = delay_s
            self.attempts = 0
            self.completed = 0

        async def close(self) -> None:
            self.attempts += 1
            if self.delay_s:
                import asyncio

                await asyncio.sleep(self.delay_s)
            if self.failures > 0:
                self.failures -= 1
                raise RuntimeError("cierre fallido transitorio")
            self.completed += 1

    async def test_failed_close_can_be_retried(self) -> None:
        client = self._FlakyClient(failures=1)
        provider = OpenAIProvider(client, MODEL)
        with pytest.raises(RuntimeError, match="transitorio"):
            await provider.close()
        await provider.close()  # reintento exitoso
        await provider.close()  # ya cerrado: no-op
        assert client.attempts == 2
        assert client.completed == 1

    async def test_cancelled_close_can_be_retried(self) -> None:
        import asyncio

        client = self._FlakyClient(delay_s=0.2)
        provider = OpenAIProvider(client, MODEL)
        task = asyncio.create_task(provider.close())
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert client.completed == 0  # el primer cierre no terminó
        client.delay_s = 0.0
        await provider.close()  # reintento tras la cancelación
        assert client.completed == 1

    async def test_concurrent_closes_close_client_once(self) -> None:
        import asyncio

        client = self._FlakyClient(delay_s=0.05)
        provider = OpenAIProvider(client, MODEL)
        await asyncio.gather(provider.close(), provider.close())
        assert client.completed == 1
        assert client.attempts == 1


class TestBuildAppCleanupOnFailure:
    @pytest.mark.parametrize(
        "close_exception",
        [RuntimeError("cierre roto"), None],  # None => CancelledError
    )
    async def test_original_error_wins_and_db_always_closes(
        self, tmp_path: Path, persona_dir: Path, close_exception
    ) -> None:
        import asyncio

        from asuna.storage.db import is_database_open

        raised = close_exception or asyncio.CancelledError()

        class ExplodingCloseProvider(OpenAIProvider):
            async def close(self) -> None:
                raise raised

        settings = make_settings(
            tmp_path,
            persona_dir,
            provider="openai",
            api_key="clave-local",
            model="modelo-misterioso",  # fuerza el fallo de composición
        )
        provider = ExplodingCloseProvider(
            openai_fake_client(), "modelo-misterioso"
        )
        # El error ORIGINAL de composición es el que se propaga.
        with pytest.raises(UnknownModelPricingError):
            await build_app(settings, provider=provider)
        # Y la base quedó cerrada con su registro de ruta limpio.
        assert is_database_open(settings.paths.db_file) is False


class TestProviderFactory:
    def test_fake_provider_by_configuration(
        self, tmp_path: Path, persona_dir: Path
    ) -> None:
        settings = make_settings(tmp_path, persona_dir)
        assert isinstance(build_provider(settings), FakeProvider)

    def test_openai_provider_by_configuration_only(
        self, tmp_path: Path, persona_dir: Path
    ) -> None:
        settings = make_settings(
            tmp_path, persona_dir, provider="openai", api_key="clave-local"
        )
        provider = build_provider(settings)
        assert isinstance(provider, OpenAIProvider)
        assert provider.name == "openai"

    def test_missing_key_is_a_clear_error_without_secrets(
        self, tmp_path: Path, persona_dir: Path
    ) -> None:
        settings = make_settings(tmp_path, persona_dir, provider="openai")
        with pytest.raises(AppConfigurationError) as excinfo:
            build_provider(settings)
        message = str(excinfo.value)
        assert "ASUNA_LLM__API_KEY" in message
        assert "sk-" not in message

    def test_blank_key_counts_as_missing(
        self, tmp_path: Path, persona_dir: Path
    ) -> None:
        settings = make_settings(
            tmp_path, persona_dir, provider="openai", api_key="   "
        )
        with pytest.raises(AppConfigurationError):
            build_provider(settings)

    def test_gemini_not_supported_yet(
        self, tmp_path: Path, persona_dir: Path
    ) -> None:
        settings = make_settings(tmp_path, persona_dir, provider="gemini")
        with pytest.raises(AppConfigurationError, match="gemini"):
            build_provider(settings)

    async def test_local_provider_by_configuration_without_key(
        self, tmp_path: Path, persona_dir: Path
    ) -> None:
        # El proveedor local no exige clave de API: no hay secretos.
        settings = make_settings(tmp_path, persona_dir, provider="local")
        assert settings.llm.api_key is None
        provider = build_provider(settings)
        try:
            assert isinstance(provider, LocalProvider)
            assert provider.name == "local"
        finally:
            await provider.close()


def local_fake_client(text: str = "hola desde el runtime local"):
    """Cliente httpx real con transporte simulado de la API nativa."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "model": "qwen3.5:4b",
                "message": {"role": "assistant", "content": text},
                "done": True,
                "done_reason": "stop",
                "prompt_eval_count": 100,
                "eval_count": 20,
            },
        )

    return httpx.AsyncClient(
        base_url="http://127.0.0.1:11434",
        transport=httpx.MockTransport(handler),
    )


class TestLocalComposition:
    async def test_end_to_end_local_zero_cost_telemetry(
        self, tmp_path: Path, persona_dir: Path
    ) -> None:
        from asuna.llm.budget import BudgetStatus

        settings = make_settings(tmp_path, persona_dir, provider="local")
        app = await build_app(
            settings,
            provider=LocalProvider(
                local_fake_client(), settings.local.model
            ),
            budget_clock=lambda: NOW,
        )
        try:
            reply = await app.conversation.handle("cli", "hola", now=NOW)
            assert reply.text == "hola desde el runtime local"
            assert reply.provider == "local"
            assert reply.usage.estimated_cost_mxn == 0.0
            assert reply.usage_recorded is True
            rows = await UsageCostsRepo(app.db).list_month(mes_local(NOW, settings))
            assert len(rows) == 1
            assert rows[0].provider == "local"
            assert rows[0].model == "qwen3.5:4b"
            assert rows[0].input_tokens == 100
            assert rows[0].output_tokens == 20
            assert rows[0].cost_mxn == 0.0  # telemetría, no gasto
            assert rows[0].latency_ms is not None
            assert rows[0].latency_ms >= 0
            # El uso local no consume el presupuesto monetario.
            snapshot = await app.budget.snapshot()
            assert snapshot.daily_spent_mxn == 0
            assert snapshot.status is BudgetStatus.ALLOWED
        finally:
            await app.close()

    async def test_gateway_uses_the_local_timeout(
        self, tmp_path: Path, persona_dir: Path
    ) -> None:
        settings = make_settings(tmp_path, persona_dir, provider="local")
        assert settings.local.timeout_s == 120.0
        assert settings.llm.timeout_s == 30.0
        app = await build_app(
            settings,
            provider=LocalProvider(
                local_fake_client(), settings.local.model
            ),
        )
        try:
            # Inspección interna deliberada: el timeout efectivo del gateway
            # debe ser el del runtime local, no el del proveedor de nube.
            gateway = app.conversation._gateway  # noqa: SLF001
            assert gateway._default_timeout_s == 120.0  # noqa: SLF001
        finally:
            await app.close()

    async def test_exhausted_cloud_budget_does_not_block_local(
        self, tmp_path: Path, persona_dir: Path
    ) -> None:
        from asuna.llm.models import UsageMetadata

        settings = make_settings(tmp_path, persona_dir, provider="local")
        app = await build_app(
            settings,
            provider=LocalProvider(
                local_fake_client(), settings.local.model
            ),
            budget_clock=lambda: NOW,
        )
        try:
            # La nube ya agotó el límite diario (20.0 MXN por defecto).
            await app.budget.record_usage(
                UsageMetadata(estimated_cost_mxn=20.0), "openai"
            )
            reply = await app.conversation.handle("cli", "hola", now=NOW)
            assert reply.text == "hola desde el runtime local"
            assert reply.usage_recorded is True
            rows = await UsageCostsRepo(app.db).list_month(mes_local(NOW, settings))
            local_rows = [r for r in rows if r.provider == "local"]
            assert len(local_rows) == 1
            assert local_rows[0].cost_mxn == 0.0
        finally:
            await app.close()

    async def test_fail_closed_budget_keeps_local_reply_unrecorded(
        self, tmp_path: Path, persona_dir: Path
    ) -> None:
        settings = make_settings(tmp_path, persona_dir, provider="local")
        app = await build_app(
            settings,
            provider=LocalProvider(
                local_fake_client(), settings.local.model
            ),
        )
        try:
            app.budget.enter_fail_closed()
            reply = await app.conversation.handle("cli", "hola", now=NOW)
            # El proveedor local sí respondió; la telemetría no pudo
            # registrarse y se reporta honestamente.
            assert reply.text == "hola desde el runtime local"
            assert reply.usage_recorded is False
            assert reply.accounting_error
        finally:
            await app.close()

    async def test_enforcement_flag_composed_per_provider(
        self, tmp_path: Path, persona_dir: Path
    ) -> None:
        # Inspección interna deliberada: solo el proveedor local queda
        # exento del límite monetario; fake y openai lo conservan.
        settings = make_settings(tmp_path, persona_dir, provider="local")
        local_app = await build_app(
            settings,
            provider=LocalProvider(
                local_fake_client(), settings.local.model
            ),
        )
        try:
            gateway = local_app.conversation._gateway  # noqa: SLF001
            assert gateway._enforce_monetary_budget is False  # noqa: SLF001
        finally:
            await local_app.close()
        fake_settings = make_settings(tmp_path, persona_dir)
        fake_app = await build_app(fake_settings)
        try:
            gateway = fake_app.conversation._gateway  # noqa: SLF001
            assert gateway._enforce_monetary_budget is True  # noqa: SLF001
        finally:
            await fake_app.close()

    async def test_composition_rejects_lan_base_url(
        self, tmp_path: Path, persona_dir: Path
    ) -> None:
        from pydantic import ValidationError

        with pytest.raises(ValidationError, match="loopback"):
            AsunaSettings(  # type: ignore[call-arg]
                _env_file=None,
                paths={
                    "data_dir": tmp_path / "data",
                    "persona_dir": persona_dir,
                },
                llm={"provider": "local"},
                local={"base_url": "http://192.168.0.10:11434"},
            )


class TestLifecycle:
    async def test_appcontext_close_closes_db_even_if_provider_fails(
        self, tmp_path: Path, persona_dir: Path
    ) -> None:
        class BrokenCloseProvider(FakeProvider):
            async def close(self) -> None:
                raise RuntimeError("cierre roto")

        settings = make_settings(tmp_path, persona_dir)
        app = await build_app(settings, provider=BrokenCloseProvider())
        with pytest.raises(RuntimeError, match="cierre roto"):
            await app.close()
        assert app.db.closed is True  # la base se cerró de todos modos

    async def test_appcontext_close_propagates_cancellation_but_closes_db(
        self, tmp_path: Path, persona_dir: Path
    ) -> None:
        import asyncio

        class CancellingCloseProvider(FakeProvider):
            async def close(self) -> None:
                raise asyncio.CancelledError()

        settings = make_settings(tmp_path, persona_dir)
        app = await build_app(settings, provider=CancellingCloseProvider())
        with pytest.raises(asyncio.CancelledError):
            await app.close()
        assert app.db.closed is True

    async def test_build_app_failure_closes_created_resources(
        self, tmp_path: Path, persona_dir: Path
    ) -> None:
        closes = {"count": 0}

        class CountingProvider(OpenAIProvider):
            async def close(self) -> None:
                closes["count"] += 1
                await super().close()

        settings = make_settings(
            tmp_path,
            persona_dir,
            provider="openai",
            api_key="clave-local",
            model="modelo-misterioso",  # sin tarifa: la composición falla
        )
        from asuna.storage.db import is_database_open

        provider = CountingProvider(openai_fake_client(), "modelo-misterioso")
        with pytest.raises(UnknownModelPricingError):
            await build_app(settings, provider=provider)
        assert closes["count"] == 1
        assert is_database_open(settings.paths.db_file) is False


class TestBuildApp:
    async def test_end_to_end_with_fake_provider(
        self, tmp_path: Path, persona_dir: Path
    ) -> None:
        settings = make_settings(tmp_path, persona_dir)
        app = await build_app(settings, budget_clock=lambda: NOW)
        try:
            reply = await app.conversation.handle("cli", "hola", now=NOW)
            assert reply.text
            assert reply.persisted is True
            rows = await UsageCostsRepo(app.db).list_month(mes_local(NOW, settings))
            assert len(rows) == 1  # un cargo (costo 0 del fake)
        finally:
            await app.close()

    async def test_end_to_end_openai_with_injected_fake_client(
        self, tmp_path: Path, persona_dir: Path
    ) -> None:
        settings = make_settings(
            tmp_path, persona_dir, provider="openai", api_key="clave-local"
        )
        client = openai_fake_client()
        app = await build_app(
            settings,
            provider=OpenAIProvider(client, settings.llm.model),
            budget_clock=lambda: NOW,
        )
        try:
            reply = await app.conversation.handle("cli", "hola", now=NOW)
            assert reply.text == "hola desde openai falso"
            # Costo real: 70k... no: 70 no cacheados * 0.75 + 30 cacheados *
            # 0.075 + 20 salida * 4.5, todo por millón, * 20 MXN/USD.
            assert reply.usage.estimated_cost_mxn == 0.002895
            assert reply.usage_recorded is True
            rows = await UsageCostsRepo(app.db).list_month(mes_local(NOW, settings))
            assert len(rows) == 1
            assert rows[0].cost_mxn == 0.002895
            assert rows[0].input_tokens == 100
            assert rows[0].output_tokens == 20
        finally:
            await app.close()

    async def test_unpriced_model_blocks_composition(
        self, tmp_path: Path, persona_dir: Path
    ) -> None:
        settings = make_settings(
            tmp_path,
            persona_dir,
            provider="openai",
            api_key="clave-local",
            model="modelo-misterioso",
        )
        with pytest.raises(UnknownModelPricingError):
            await build_app(settings)

    async def test_startup_purges_expired_working_memory(
        self, tmp_path: Path, persona_dir: Path
    ) -> None:
        from asuna.memory.store import WorkingMemoryService
        from asuna.storage.db import Database
        from asuna.storage.migrations_runner import apply_migrations
        from asuna.storage.repos.memory_records import MemoryRecordsRepo

        settings = make_settings(tmp_path, persona_dir)
        seed_db = Database(settings.paths.db_file)
        await apply_migrations(seed_db)
        memory = WorkingMemoryService(MemoryRecordsRepo(seed_db), ttl_hours=36)
        await memory.remember(
            "vencida", now=datetime.now(timezone.utc) - timedelta(hours=40)
        )
        await memory.remember("vigente")
        await seed_db.close()

        app = await build_app(settings)
        try:
            rows = await MemoryRecordsRepo(app.db).list()
            assert [r.content for r in rows] == ["vigente"]
        finally:
            await app.close()

    async def test_swap_to_fake_needs_only_configuration(
        self, tmp_path: Path, persona_dir: Path
    ) -> None:
        # Misma composición, dos configuraciones: la identidad no cambia.
        for provider_name in ("fake", "openai"):
            settings = make_settings(
                tmp_path,
                persona_dir,
                provider=provider_name,
                api_key="clave-local" if provider_name == "openai" else None,
            )
            provider = build_provider(settings)
            assert provider.name == provider_name
