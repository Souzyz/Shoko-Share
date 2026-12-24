"""Pruebas de tarifas configuradas y cálculo de costos con Decimal."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from asuna.config.settings import (
    AsunaSettings,
    ConversationSettings,
    ModelPricing,
    PricingSettings,
)
from asuna.llm.models import UsageMetadata
from asuna.llm.pricing import CostCalculator, UnknownModelPricingError

SNAPSHOT = "gpt-5.4-mini-2026-03-17"
ALIAS = "gpt-5.4-mini"


def pricing(**overrides: object) -> PricingSettings:
    values: dict[str, object] = {
        "version": "prueba-2026-07-20",
        "usd_to_mxn": 20.0,
        "models": {
            SNAPSHOT: ModelPricing(
                input_usd_per_mtok=0.75,
                cached_input_usd_per_mtok=0.075,
                output_usd_per_mtok=4.5,
            )
        },
    }
    values.update(overrides)
    return PricingSettings(**values)  # type: ignore[arg-type]


class TestConfiguredDefaults:
    def test_llm_model_and_conversation_limits(self) -> None:
        settings = AsunaSettings(_env_file=None)  # type: ignore[call-arg]
        assert settings.llm.model == SNAPSHOT
        assert settings.conversation.max_total_context_chars == 16000
        assert settings.conversation.max_session_context_chars == 6000
        assert settings.conversation.max_working_context_chars == 6000

    def test_pricing_version_is_mandatory(self) -> None:
        with pytest.raises(ValidationError):
            PricingSettings()  # type: ignore[call-arg]
        with pytest.raises(ValidationError):
            PricingSettings(version="")  # type: ignore[call-arg]

    def test_pricing_defaults_from_yaml(self) -> None:
        settings = AsunaSettings(_env_file=None)  # type: ignore[call-arg]
        assert settings.pricing.version == "openai-2026-07-20_claude-fish-2026-12-24"
        assert settings.pricing.usd_to_mxn == 20.0
        for model in (SNAPSHOT, ALIAS):
            rates = settings.pricing.models[model]
            assert rates.input_usd_per_mtok == 0.75
            assert rates.cached_input_usd_per_mtok == 0.075
            assert rates.output_usd_per_mtok == 4.5

    def test_negative_rates_rejected(self) -> None:
        with pytest.raises(ValidationError):
            ModelPricing(
                input_usd_per_mtok=-0.1,
                cached_input_usd_per_mtok=0.0,
                output_usd_per_mtok=0.0,
            )

    def test_usage_metadata_cached_field_compatible(self) -> None:
        usage = UsageMetadata(input_tokens=10, output_tokens=5)
        assert usage.cached_input_tokens == 0  # conservador por defecto
        with pytest.raises(ValidationError):
            UsageMetadata(cached_input_tokens=-1)


class TestCostCalculation:
    def test_exact_decimal_cost_without_cache(self) -> None:
        calculator = CostCalculator(pricing(), SNAPSHOT)
        usage = calculator.cost_for(
            UsageMetadata(input_tokens=1_000_000, output_tokens=0),
            reported_model=SNAPSHOT,
        )
        assert usage.estimated_cost_mxn == 15.0  # 0.75 USD * 20.0 exactos

    def test_exact_decimal_cost_with_cache_breakdown(self) -> None:
        calculator = CostCalculator(pricing(), SNAPSHOT)
        usage = calculator.cost_for(
            UsageMetadata(
                input_tokens=200_000,
                cached_input_tokens=100_000,
                output_tokens=50_000,
            ),
            reported_model=SNAPSHOT,
        )
        # No cacheada: 100k * 0.75 = 0.075 USD; cacheada: 100k * 0.075 =
        # 0.0075 USD; salida: 50k * 4.5 = 0.225 USD. Total 0.3075 * 20 = 6.15.
        assert usage.estimated_cost_mxn == 6.15
        assert usage.cached_input_tokens == 100_000

    def test_inconsistent_cache_never_reduces_the_cost(self) -> None:
        calculator = CostCalculator(pricing(), SNAPSHOT)
        inconsistent = calculator.cost_for(
            UsageMetadata(
                input_tokens=1_000, cached_input_tokens=5_000, output_tokens=0
            ),
            reported_model=SNAPSHOT,
        )
        all_non_cached = calculator.cost_for(
            UsageMetadata(input_tokens=1_000, output_tokens=0),
            reported_model=SNAPSHOT,
        )
        all_cached = calculator.cost_for(
            UsageMetadata(
                input_tokens=1_000, cached_input_tokens=1_000, output_tokens=0
            ),
            reported_model=SNAPSHOT,
        )
        # Reporte inconsistente => TODO cuenta como no cacheado (lo caro).
        assert inconsistent.estimated_cost_mxn == all_non_cached.estimated_cost_mxn
        assert inconsistent.estimated_cost_mxn > all_cached.estimated_cost_mxn

    def test_no_accumulated_float_drift(self) -> None:
        calculator = CostCalculator(pricing(), SNAPSHOT)
        usage = calculator.cost_for(
            UsageMetadata(input_tokens=100_000, output_tokens=0),
            reported_model=SNAPSHOT,
        )
        assert usage.estimated_cost_mxn == 1.5  # 0.075 USD * 20, exacto


class TestFailClosed:
    def test_unpriced_configured_model_blocks_construction(self) -> None:
        with pytest.raises(UnknownModelPricingError, match="sin-tarifa"):
            CostCalculator(pricing(), "modelo-sin-tarifa")

    def test_unpriced_reported_model_raises_no_equivalences(self) -> None:
        calculator = CostCalculator(pricing(), SNAPSHOT)
        with pytest.raises(UnknownModelPricingError, match="experimental-x"):
            calculator.cost_for(
                UsageMetadata(input_tokens=1_000_000),
                reported_model="gpt-5.4-mini-experimental-x",
            )

    def test_reported_none_never_falls_back_to_configured(self) -> None:
        # El configurado solo valida configuración; jamás tarifa fallback.
        calculator = CostCalculator(pricing(), SNAPSHOT)
        with pytest.raises(UnknownModelPricingError, match="no reportó"):
            calculator.cost_for(
                UsageMetadata(input_tokens=1_000_000), reported_model=None
            )

    def test_priced_reported_model_wins(self) -> None:
        table = pricing()
        table.models[ALIAS] = ModelPricing(
            input_usd_per_mtok=1.0,
            cached_input_usd_per_mtok=0.1,
            output_usd_per_mtok=9.0,
        )
        calculator = CostCalculator(table, SNAPSHOT)
        usage = calculator.cost_for(
            UsageMetadata(input_tokens=1_000_000), reported_model=ALIAS
        )
        assert usage.estimated_cost_mxn == 20.0  # 1.0 USD * 20


class TestConversationLimitsPromoted:
    async def test_conversation_service_uses_settings_limits(
        self, tmp_path
    ) -> None:
        from asuna.core.context_assembler import ContextAssemblyError
        from asuna.core.conversation import ConversationService
        from asuna.core.session import SessionService
        from asuna.llm.gateway import LLMGateway
        from asuna.llm.providers.fake import FakeProvider
        from asuna.memory.store import WorkingMemoryService
        from asuna.persona.loader import PersonaLoader
        from asuna.storage.db import Database
        from asuna.storage.migrations_runner import apply_migrations
        from asuna.storage.repos.memory_records import MemoryRecordsRepo
        from asuna.storage.repos.session_state import SessionStateRepo

        persona_dir = tmp_path / "persona"
        persona_dir.mkdir()
        for name, content in {
            "principios.md": "# Principios\nSoy ASUNA.",
            "comunicacion.md": "# Comunicación\nClara.",
            "preferencias.yaml": "idioma:\n  principal: es-MX\n",
            "limites.md": "# Límites\nNo invento.",
        }.items():
            (persona_dir / name).write_text(content, encoding="utf-8")
        db = Database(tmp_path / "asuna.db")
        try:
            await apply_migrations(db)
            service = ConversationService(
                persona_loader=PersonaLoader(persona_dir),
                session=SessionService(SessionStateRepo(db)),
                working_memory=WorkingMemoryService(
                    MemoryRecordsRepo(db), ttl_hours=36
                ),
                gateway=LLMGateway(FakeProvider()),
                conversation=ConversationSettings(max_total_context_chars=10),
            )
            with pytest.raises(ContextAssemblyError):
                await service.handle("s1", "hola")
        finally:
            await db.close()
