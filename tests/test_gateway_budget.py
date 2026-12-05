"""Pruebas de la integración presupuesto ↔ gateway."""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError

from asuna.config.settings import BudgetSettings
from asuna.llm.budget import BudgetExceededError, BudgetService
from asuna.llm.gateway import LLMGateway
from asuna.llm.models import ChatMessage, LLMResponse, UsageMetadata
from asuna.llm.providers.base import LLMProviderError, LLMTimeoutError
from asuna.llm.providers.fake import FakeProvider
from asuna.storage.db import Database
from asuna.storage.migrations_runner import apply_migrations
from asuna.storage.repos.usage_costs import UsageCostsRepo

TZ = "America/Mexico_City"
NOON_UTC = datetime(2026, 7, 19, 18, 0, tzinfo=timezone.utc)
USER_HELLO = (ChatMessage(role="user", content="hola"),)


def dia_local(momento: datetime) -> str:
    """Día AAAA-MM-DD del instante fijo en la MISMA zona del servicio (TZ):
    las expectativas derivan del reloj inyectado, jamás del calendario real."""
    return momento.astimezone(ZoneInfo(TZ)).strftime("%Y-%m-%d")


def mes_local(momento: datetime) -> str:
    """Mes AAAA-MM del instante fijo en la MISMA zona del servicio (TZ)."""
    return momento.astimezone(ZoneInfo(TZ)).strftime("%Y-%m")


def priced_response(cost: float) -> LLMResponse:
    return LLMResponse(
        text="respuesta",
        provider="fake",
        usage=UsageMetadata(
            input_tokens=100, output_tokens=50, estimated_cost_mxn=cost
        ),
    )


@pytest.fixture
async def repo(tmp_path: Path):
    database = Database(tmp_path / "asuna.db")
    await apply_migrations(database)
    yield UsageCostsRepo(database)
    await database.close()


def budget_service(
    repo: UsageCostsRepo,
    daily: float = 10.0,
    clock=None,
) -> BudgetService:
    """Con `clock=None` inyecta el RELOJ FIJO del archivo (NOON_UTC): ninguna
    prueba de este módulo depende del mes o día reales de ejecución (la bomba
    de fecha que estalló al cruzar julio→agosto 2026). Producción no pasa por
    aquí: `BudgetService` sin reloj sigue usando UTC real."""
    budget = BudgetSettings(
        daily_limit_mxn=daily, monthly_limit_mxn=1000.0, warn_ratio=0.8
    )
    reloj = clock if clock is not None else (lambda: NOON_UTC)
    return BudgetService(repo, budget, TZ, clock=reloj)


async def total_rows(repo: UsageCostsRepo) -> int:
    rows = await repo.list_month(mes_local(NOON_UTC))
    return len(rows)


class TestPreflight:
    async def test_blocked_budget_never_calls_the_provider(
        self, repo: UsageCostsRepo
    ) -> None:
        # Reloj fijo inyectado: registro y preflight observan exactamente el
        # mismo instante controlado, sin depender del reloj real.
        service = budget_service(repo, daily=5.0, clock=lambda: NOON_UTC)
        await service.record_usage(
            UsageMetadata(estimated_cost_mxn=5.0), "fake"
        )
        provider = FakeProvider()
        gateway = LLMGateway(provider, budget=service)
        with pytest.raises(BudgetExceededError):
            await gateway.complete(system="p", messages=USER_HELLO)
        assert provider.call_count == 0

    async def test_warning_allows_call_and_emits_safe_event(
        self,
        repo: UsageCostsRepo,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        # Reloj fijo inyectado, mismo instante controlado en todo el ciclo.
        service = budget_service(repo, daily=10.0, clock=lambda: NOON_UTC)
        await service.record_usage(
            UsageMetadata(estimated_cost_mxn=8.0), "fake"
        )
        provider = FakeProvider()
        gateway = LLMGateway(provider, budget=service)
        with caplog.at_level(logging.WARNING):
            response = await gateway.complete(
                system="BLOQUE-TRAMPA", messages=USER_HELLO
            )
        assert response.text is not None
        assert provider.call_count == 1
        assert "advertencia" in caplog.text
        assert "BLOQUE-TRAMPA" not in caplog.text
        assert "hola" not in caplog.text


class TestRecording:
    async def test_successful_response_recorded_exactly_once(
        self, repo: UsageCostsRepo
    ) -> None:
        service = budget_service(repo)
        provider = FakeProvider(script=[priced_response(1.25)])
        gateway = LLMGateway(provider, budget=service)
        await gateway.complete(system="p", messages=USER_HELLO)
        rows = await repo.list_month(mes_local(NOON_UTC))
        assert len(rows) == 1
        assert rows[0].cost_mxn == 1.25
        assert rows[0].provider == "fake"

    async def test_latency_recorded_with_zero_cost_row(
        self, repo: UsageCostsRepo
    ) -> None:
        # Telemetría estilo proveedor local: tokens y latencia con costo 0.
        service = budget_service(repo)
        response = priced_response(0.0).model_copy(
            update={"latency_ms": 1234}
        )
        gateway = LLMGateway(FakeProvider(script=[response]), budget=service)
        await gateway.complete(system="p", messages=USER_HELLO)
        rows = await repo.list_month(mes_local(NOON_UTC))
        assert len(rows) == 1
        assert rows[0].latency_ms == 1234
        assert rows[0].cost_mxn == 0.0  # no consume presupuesto monetario
        assert rows[0].input_tokens == 100

    async def test_provider_error_is_not_charged(
        self, repo: UsageCostsRepo
    ) -> None:
        service = budget_service(repo)
        provider = FakeProvider(script=[RuntimeError("falla")])
        gateway = LLMGateway(provider, budget=service)
        with pytest.raises(LLMProviderError):
            await gateway.complete(system="p", messages=USER_HELLO)
        assert await total_rows(repo) == 0

    async def test_timeout_is_not_charged(self, repo: UsageCostsRepo) -> None:
        service = budget_service(repo)
        provider = FakeProvider(delay_s=5.0)
        gateway = LLMGateway(provider, budget=service)
        with pytest.raises(LLMTimeoutError):
            await gateway.complete(
                system="p", messages=USER_HELLO, timeout_s=0.05
            )
        assert await total_rows(repo) == 0

    async def test_invalid_request_is_not_charged(
        self, repo: UsageCostsRepo
    ) -> None:
        service = budget_service(repo)
        provider = FakeProvider()
        gateway = LLMGateway(provider, budget=service)
        with pytest.raises(ValidationError):
            await gateway.complete(system="p", messages=())
        assert provider.call_count == 0
        assert await total_rows(repo) == 0


class TestConcurrency:
    async def test_two_concurrent_calls_only_one_reaches_provider(
        self, repo: UsageCostsRepo
    ) -> None:
        import asyncio

        # Presupuesto para exactamente una llamada: la primera cuesta el
        # límite completo.
        service = budget_service(repo, daily=1.0)
        provider = FakeProvider(
            script=[priced_response(1.0), priced_response(1.0)], delay_s=0.05
        )
        gateway = LLMGateway(provider, budget=service)

        results = await asyncio.gather(
            gateway.complete(system="p", messages=USER_HELLO),
            gateway.complete(system="p", messages=USER_HELLO),
            return_exceptions=True,
        )
        successes = [r for r in results if isinstance(r, LLMResponse)]
        blocked = [r for r in results if isinstance(r, BudgetExceededError)]
        assert len(successes) == 1
        assert len(blocked) == 1
        assert provider.call_count == 1
        assert await total_rows(repo) == 1

    async def test_lock_released_after_provider_error(
        self, repo: UsageCostsRepo
    ) -> None:
        service = budget_service(repo, daily=100.0)
        provider = FakeProvider(
            script=[RuntimeError("falla"), priced_response(0.5)]
        )
        gateway = LLMGateway(provider, budget=service)
        with pytest.raises(LLMProviderError):
            await gateway.complete(system="p", messages=USER_HELLO)
        follow_up = await gateway.complete(system="p", messages=USER_HELLO)
        assert follow_up.text is not None
        assert await total_rows(repo) == 1  # solo la exitosa

    async def test_lock_released_after_timeout(
        self, repo: UsageCostsRepo
    ) -> None:
        service = budget_service(repo, daily=100.0)
        provider = FakeProvider(delay_s=0.2)
        gateway = LLMGateway(provider, budget=service)
        with pytest.raises(LLMTimeoutError):
            await gateway.complete(
                system="p", messages=USER_HELLO, timeout_s=0.01
            )
        # Sin deadlock: la siguiente llamada entra y termina.
        response = await gateway.complete(
            system="p", messages=USER_HELLO, timeout_s=5.0
        )
        assert response.text is not None


class TestSharedBudgetAcrossGateways:
    async def test_two_gateways_one_budget_only_one_call(
        self, repo: UsageCostsRepo
    ) -> None:
        import asyncio

        service = budget_service(repo, daily=1.0)
        provider_a = FakeProvider(script=[priced_response(1.0)], delay_s=0.05)
        provider_b = FakeProvider(script=[priced_response(1.0)], delay_s=0.05)
        gateway_a = LLMGateway(provider_a, budget=service)
        gateway_b = LLMGateway(provider_b, budget=service)

        results = await asyncio.gather(
            gateway_a.complete(system="p", messages=USER_HELLO),
            gateway_b.complete(system="p", messages=USER_HELLO),
            return_exceptions=True,
        )
        successes = [r for r in results if isinstance(r, LLMResponse)]
        blocked = [r for r in results if isinstance(r, BudgetExceededError)]
        assert len(successes) == 1
        assert len(blocked) == 1
        assert provider_a.call_count + provider_b.call_count == 1
        assert await total_rows(repo) == 1  # exactamente un cargo

    async def test_no_deadlock_across_gateways_after_error_and_timeout(
        self, repo: UsageCostsRepo
    ) -> None:
        service = budget_service(repo, daily=100.0)
        failing = LLMGateway(
            FakeProvider(script=[RuntimeError("falla")]), budget=service
        )
        slow = LLMGateway(FakeProvider(delay_s=0.2), budget=service)
        healthy = LLMGateway(
            FakeProvider(script=[priced_response(0.5)]), budget=service
        )
        with pytest.raises(LLMProviderError):
            await failing.complete(system="p", messages=USER_HELLO)
        with pytest.raises(LLMTimeoutError):
            await slow.complete(system="p", messages=USER_HELLO, timeout_s=0.01)
        # El lock compartido quedó libre: otro gateway puede operar.
        response = await healthy.complete(system="p", messages=USER_HELLO)
        assert response.text is not None
        assert await total_rows(repo) == 1


class TestUsageRecordingFailure:
    def _break_repo(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import sqlite3

        async def broken(self, *args, **kwargs):  # noqa: ANN001
            raise sqlite3.OperationalError("disk I/O error")

        monkeypatch.setattr(UsageCostsRepo, "add", broken)

    async def test_response_preserved_and_error_is_safe(
        self,
        repo: UsageCostsRepo,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        import logging

        from asuna.llm.gateway import UsageRecordingError

        service = budget_service(repo)
        provider = FakeProvider(script=["TEXTO-PAGADO-TRAMPA"])
        gateway = LLMGateway(provider, budget=service)
        self._break_repo(monkeypatch)
        with caplog.at_level(logging.DEBUG):
            with pytest.raises(UsageRecordingError) as excinfo:
                await gateway.complete(system="p", messages=USER_HELLO)
        error = excinfo.value
        assert error.response.text == "TEXTO-PAGADO-TRAMPA"
        assert "TEXTO-PAGADO-TRAMPA" not in str(error)
        assert "TEXTO-PAGADO-TRAMPA" not in repr(error)
        assert "TEXTO-PAGADO-TRAMPA" not in caplog.text
        assert "AccountingFailureError" in str(error)

    async def test_fail_closed_blocks_later_calls_without_provider(
        self, repo: UsageCostsRepo, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from asuna.llm.budget import BudgetUnavailableError
        from asuna.llm.gateway import UsageRecordingError

        service = budget_service(repo)
        provider = FakeProvider()
        gateway = LLMGateway(provider, budget=service)
        other_gateway = LLMGateway(FakeProvider(), budget=service)
        self._break_repo(monkeypatch)
        with pytest.raises(UsageRecordingError):
            await gateway.complete(system="p", messages=USER_HELLO)
        assert provider.call_count == 1
        # Sin deadlock y sin tocar al proveedor: bloqueo en preflight.
        with pytest.raises(BudgetUnavailableError):
            await gateway.complete(system="p", messages=USER_HELLO)
        with pytest.raises(BudgetUnavailableError):
            await other_gateway.complete(system="p", messages=USER_HELLO)
        assert provider.call_count == 1

    async def test_clear_accounting_failure_restores_service(
        self, repo: UsageCostsRepo, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from asuna.llm.gateway import UsageRecordingError

        service = budget_service(repo)
        gateway = LLMGateway(
            FakeProvider(script=["uno", priced_response(0.5)]), budget=service
        )
        self._break_repo(monkeypatch)
        with pytest.raises(UsageRecordingError):
            await gateway.complete(system="p", messages=USER_HELLO)
        monkeypatch.undo()  # almacenamiento reparado
        service.clear_accounting_failure()
        response = await gateway.complete(system="p", messages=USER_HELLO)
        assert response.text is not None
        assert await total_rows(repo) == 1  # exactamente un cargo del éxito

    async def test_cancellation_during_recording_propagates(
        self, repo: UsageCostsRepo, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import asyncio

        service = budget_service(repo)
        gateway = LLMGateway(FakeProvider(), budget=service)

        async def cancelled(self, *args, **kwargs):  # noqa: ANN001
            raise asyncio.CancelledError()

        monkeypatch.setattr(BudgetService, "record_usage", cancelled)
        with pytest.raises(asyncio.CancelledError):
            await gateway.complete(system="p", messages=USER_HELLO)


class TestUnmeteredLocalPolicy:
    """enforce_monetary_budget=False: exención del límite monetario para
    proveedores que no facturan (el local), con telemetría intacta."""

    def _unmetered_gateway(
        self, service: BudgetService, provider: FakeProvider
    ) -> LLMGateway:
        return LLMGateway(
            provider, budget=service, enforce_monetary_budget=False
        )

    def _local_response(self, latency_ms: int = 42) -> LLMResponse:
        return LLMResponse(
            text="respuesta local",
            provider="fake",
            model="qwen3.5:4b",
            usage=UsageMetadata(
                input_tokens=100, output_tokens=50, estimated_cost_mxn=0.0
            ),
            latency_ms=latency_ms,
        )

    async def test_default_policy_keeps_blocking_behavior(
        self, repo: UsageCostsRepo
    ) -> None:
        # El default (True) conserva EXACTAMENTE el comportamiento actual:
        # presupuesto agotado bloquea sin llamar al proveedor.
        service = budget_service(repo, daily=5.0, clock=lambda: NOON_UTC)
        await service.record_usage(
            UsageMetadata(estimated_cost_mxn=5.0), "openai"
        )
        provider = FakeProvider()
        gateway = LLMGateway(provider, budget=service)
        with pytest.raises(BudgetExceededError):
            await gateway.complete(system="p", messages=USER_HELLO)
        assert provider.call_count == 0

    async def test_daily_exhausted_local_still_answers_with_zero_row(
        self, repo: UsageCostsRepo
    ) -> None:
        service = budget_service(repo, daily=5.0, clock=lambda: NOON_UTC)
        await service.record_usage(
            UsageMetadata(estimated_cost_mxn=5.0), "openai"
        )
        provider = FakeProvider(script=[self._local_response()])
        gateway = self._unmetered_gateway(service, provider)
        response = await gateway.complete(system="p", messages=USER_HELLO)
        assert response.text == "respuesta local"
        assert provider.call_count == 1
        rows = await repo.list_month(mes_local(NOON_UTC))
        local_rows = [r for r in rows if r.cost_mxn == 0.0]
        assert len(local_rows) == 1  # exactamente una fila por respuesta
        assert local_rows[0].model == "qwen3.5:4b"
        assert local_rows[0].input_tokens == 100
        assert local_rows[0].latency_ms == 42

    async def test_monthly_exhausted_local_still_answers(
        self, repo: UsageCostsRepo
    ) -> None:
        budget = BudgetSettings(
            daily_limit_mxn=1000.0, monthly_limit_mxn=3.0, warn_ratio=0.8
        )
        service = BudgetService(repo, budget, TZ, clock=lambda: NOON_UTC)
        await service.record_usage(
            UsageMetadata(estimated_cost_mxn=3.0), "openai"
        )
        provider = FakeProvider(script=[self._local_response()])
        gateway = self._unmetered_gateway(service, provider)
        response = await gateway.complete(system="p", messages=USER_HELLO)
        assert response.text == "respuesta local"

    async def test_spent_amount_never_changes_with_local_calls(
        self, repo: UsageCostsRepo
    ) -> None:
        service = budget_service(repo, clock=lambda: NOON_UTC)
        await service.record_usage(
            UsageMetadata(estimated_cost_mxn=2.5), "openai"
        )
        before = (await service.snapshot()).daily_spent_mxn
        provider = FakeProvider(
            script=[self._local_response(), self._local_response()]
        )
        gateway = self._unmetered_gateway(service, provider)
        await gateway.complete(system="p", messages=USER_HELLO)
        await gateway.complete(system="p", messages=USER_HELLO)
        after = (await service.snapshot()).daily_spent_mxn
        assert after == before  # el gasto monetario no se movió
        rows = await repo.list_month(mes_local(NOON_UTC))
        assert len(rows) == 3  # 1 de nube + exactamente 1 por respuesta local

    async def test_fail_closed_budget_keeps_response_and_reports_failure(
        self, repo: UsageCostsRepo
    ) -> None:
        from asuna.llm.gateway import UsageRecordingError

        service = budget_service(repo)
        service.enter_fail_closed()  # falla contable previa a la llamada
        provider = FakeProvider(script=[self._local_response()])
        gateway = self._unmetered_gateway(service, provider)
        with pytest.raises(UsageRecordingError) as excinfo:
            await gateway.complete(system="p", messages=USER_HELLO)
        # El proveedor SÍ se ejecutó y la respuesta pagada (en tiempo) se
        # conserva; la capa de conversación la reporta usage_recorded=False.
        assert provider.call_count == 1
        assert excinfo.value.response.text == "respuesta local"
        assert await total_rows(repo) == 0  # sin telemetría registrable

    async def test_no_monetary_warning_is_emitted(
        self, repo: UsageCostsRepo, caplog: pytest.LogCaptureFixture
    ) -> None:
        service = budget_service(repo, daily=10.0, clock=lambda: NOON_UTC)
        await service.record_usage(
            UsageMetadata(estimated_cost_mxn=9.0), "openai"
        )  # 90 %: zona de advertencia para el ciclo con límite
        provider = FakeProvider(script=[self._local_response()])
        gateway = self._unmetered_gateway(service, provider)
        with caplog.at_level(logging.WARNING):
            await gateway.complete(system="p", messages=USER_HELLO)
        assert "advertencia" not in caplog.text

    async def test_invalid_response_usage_still_recorded_once(
        self, repo: UsageCostsRepo
    ) -> None:
        from asuna.llm.providers.base import LLMInvalidResponseError

        service = budget_service(repo, clock=lambda: NOON_UTC)
        broken = LLMInvalidResponseError(
            "respuesta rota",
            usage=UsageMetadata(
                input_tokens=70, output_tokens=0, estimated_cost_mxn=0.0
            ),
            model="qwen3.5:4b",
        )
        provider = FakeProvider(script=[broken])
        gateway = self._unmetered_gateway(service, provider)
        with pytest.raises(LLMInvalidResponseError):
            await gateway.complete(system="p", messages=USER_HELLO)
        rows = await repo.list_month(mes_local(NOON_UTC))
        assert len(rows) == 1
        assert rows[0].input_tokens == 70
        assert rows[0].cost_mxn == 0.0

    async def test_billable_calculator_cannot_be_exempted(
        self, repo: UsageCostsRepo
    ) -> None:
        from asuna.config.settings import ModelPricing, PricingSettings
        from asuna.llm.pricing import CostCalculator

        pricing = PricingSettings(
            version="prueba-2026-07-20",
            usd_to_mxn=20.0,
            models={
                "m": ModelPricing(
                    input_usd_per_mtok=1.0,
                    cached_input_usd_per_mtok=0.1,
                    output_usd_per_mtok=2.0,
                )
            },
        )
        with pytest.raises(ValueError, match="facturable"):
            LLMGateway(
                FakeProvider(),
                budget=budget_service(repo),
                cost_calculator=CostCalculator(pricing, "m"),
                enforce_monetary_budget=False,
            )


class TestWithoutBudget:
    async def test_gateway_works_with_no_budget_injected(self) -> None:
        provider = FakeProvider(script=["sin presupuesto"])
        gateway = LLMGateway(provider)
        response = await gateway.complete(system="p", messages=USER_HELLO)
        assert response.text == "sin presupuesto"
