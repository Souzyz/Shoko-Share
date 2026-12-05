"""Cálculo de costos del gateway LLM, separado de los proveedores.

La ÚNICA fuente de verdad de tarifas es la configuración
(`pricing` en Settings/defaults.yaml, versionada ahí con fecha); este módulo
no contiene otra copia de precios: solo modelos tipados, validación y
cálculo con Decimal.

Política fail-closed: si el modelo configurado no tiene tarifa, el
calculador ni siquiera se construye — la aplicación no debe iniciar una
llamada cuyo costo no pueda calcular. El modelo configurado sirve SOLO para
esa validación previa: el costo de una respuesta real SIEMPRE se calcula
con el modelo realmente reportado por el proveedor. Si la respuesta no
reporta modelo, o el reportado no tiene tarifa, NO se inventan
equivalencias ni se usa la tarifa configurada como fallback: se lanza
`UnknownModelPricingError` y la capa superior conserva la respuesta,
marca `usage_recorded=false` y deja el presupuesto en fail-closed.

El desglose separa entrada no cacheada, entrada cacheada y salida. Si el
reporte de caché es inconsistente (cacheada > total), TODA la entrada se
cobra como no cacheada: lo conservador es lo más caro, jamás lo más barato.
"""

from __future__ import annotations

from decimal import Decimal

from asuna.config.settings import ModelPricing, PricingSettings
from asuna.llm.models import UsageMetadata


class PricingError(RuntimeError):
    """Error de dominio del cálculo de costos."""


class UnknownModelPricingError(PricingError):
    """El modelo no tiene tarifa configurada; no se puede calcular su costo."""


def _decimal(value: float | int) -> Decimal:
    return Decimal(str(value))


_MTOK = Decimal(1_000_000)


class CostCalculator:
    """Convierte tokens reales reportados en costo MXN según la tarifa
    configurada. No conoce proveedores ni hace red."""

    def __init__(self, pricing: PricingSettings, configured_model: str) -> None:
        self._pricing = pricing
        self._configured_model = configured_model
        # Fail-closed en la composición: sin tarifa no hay calculador.
        self.ensure_model_priced(configured_model)

    def ensure_model_priced(self, model: str) -> None:
        if model not in self._pricing.models:
            raise UnknownModelPricingError(
                f"El modelo {model!r} no tiene tarifa en la configuración "
                "(pricing.models); agrega su tarifa antes de usarlo. No se "
                "inician llamadas cuyo costo no pueda calcularse."
            )

    def _rates_for(self, reported_model: str | None) -> ModelPricing:
        if reported_model is None:
            # El configurado NO es fallback para respuestas reales.
            raise UnknownModelPricingError(
                "La respuesta no reportó un modelo válido; sin modelo "
                "reportado no hay tarifa aplicable y el uso no puede "
                "contabilizarse."
            )
        if reported_model in self._pricing.models:
            return self._pricing.models[reported_model]
        # Sin equivalencias inventadas: modelo reportado sin tarifa es error.
        raise UnknownModelPricingError(
            f"El modelo reportado {reported_model!r} no tiene tarifa en la "
            "configuración (pricing.models); el uso no puede contabilizarse."
        )

    def cost_for(
        self, usage: UsageMetadata, reported_model: str | None = None
    ) -> UsageMetadata:
        """Devuelve un UsageMetadata con `estimated_cost_mxn` calculado."""
        rates = self._rates_for(reported_model)
        cached = usage.cached_input_tokens
        if cached > usage.input_tokens:
            # Reporte inconsistente: todo se cobra como no cacheado.
            cached = 0
        non_cached = usage.input_tokens - cached
        cost_usd = (
            _decimal(non_cached) * _decimal(rates.input_usd_per_mtok)
            + _decimal(cached) * _decimal(rates.cached_input_usd_per_mtok)
            + _decimal(usage.output_tokens) * _decimal(rates.output_usd_per_mtok)
        ) / _MTOK
        cost_mxn = cost_usd * _decimal(self._pricing.usd_to_mxn)
        return UsageMetadata(
            input_tokens=usage.input_tokens,
            cached_input_tokens=usage.cached_input_tokens,
            output_tokens=usage.output_tokens,
            estimated_cost_mxn=float(cost_mxn),
        )
