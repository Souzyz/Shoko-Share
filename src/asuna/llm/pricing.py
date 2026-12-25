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

El desglose separa entrada no cacheada, leída de caché, guardada en caché y
salida. Si el reporte de caché es inconsistente (caché > total), TODA la
entrada se cobra con la tarifa de entrada más alta: lo conservador es lo más
caro, jamás lo más barato.

La voz se cobra por byte de texto y su costo se conoce ANTES de enviarla
(`voice_cost_mxn`). El de una llamada cortada a medias no se conoce, así que
se cuenta de más (`worst_case_for`).
"""

from __future__ import annotations

from decimal import Decimal

from asuna.config.settings import ModelPricing, PricingSettings
from asuna.llm.models import LLMRequest, UsageMetadata
from asuna.llm.tokens import estimate_payload_tokens


class PricingError(RuntimeError):
    """Error de dominio del cálculo de costos."""


class UnknownModelPricingError(PricingError):
    """El modelo no tiene tarifa configurada; no se puede calcular su costo."""


def _decimal(value: float | int) -> Decimal:
    return Decimal(str(value))


_MTOK = Decimal(1_000_000)


def voice_cost_mxn(pricing: PricingSettings, model: str, size_bytes: int) -> Decimal:
    """Costo exacto en MXN de decir `size_bytes` bytes de texto con `model`."""
    rate = pricing.voice_usd_per_million_bytes.get(model)
    if rate is None:
        raise UnknownModelPricingError(
            f"La voz {model!r} no tiene tarifa en la configuración "
            "(pricing.voice_usd_per_million_bytes)."
        )
    return _decimal(size_bytes) * _decimal(rate) / _MTOK * _decimal(pricing.usd_to_mxn)


def hearing_cost_mxn(pricing: PricingSettings, model: str, seconds: int) -> Decimal:
    """Costo exacto en MXN de pasar a texto `seconds` segundos con `model`."""
    rate = pricing.hearing_usd_per_hour.get(model)
    if rate is None:
        raise UnknownModelPricingError(
            f"El modelo {model!r} no tiene tarifa en la configuración "
            "(pricing.hearing_usd_per_hour)."
        )
    return _decimal(seconds) * _decimal(rate) / 3600 * _decimal(pricing.usd_to_mxn)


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
        input_rate = _decimal(rates.input_usd_per_mtok)
        write_rate = input_rate if rates.cache_write_usd_per_mtok is None else (
            _decimal(rates.cache_write_usd_per_mtok))
        cached = usage.cached_input_tokens
        written = usage.cache_write_input_tokens
        if cached + written > usage.input_tokens:
            # Reporte inconsistente: toda la entrada a la tarifa más alta
            # (la de guardar en caché solo si el reporte dice que se guardó).
            if written:
                input_rate = max(input_rate, write_rate)
            cached = written = 0
        non_cached = usage.input_tokens - cached - written
        cost_usd = (
            _decimal(non_cached) * input_rate
            + _decimal(cached) * _decimal(rates.cached_input_usd_per_mtok)
            + _decimal(written) * write_rate
            + _decimal(usage.output_tokens) * _decimal(rates.output_usd_per_mtok)
        ) / _MTOK
        cost_mxn = cost_usd * _decimal(self._pricing.usd_to_mxn)
        return usage.model_copy(update={"estimated_cost_mxn": float(cost_mxn)})

    @property
    def configured_model(self) -> str:
        return self._configured_model

    def asked_model(self, request: LLMRequest) -> str:
        return request.model or self._configured_model

    def worst_case_for(self, request: LLMRequest) -> UsageMetadata:
        """Cuenta prudente de una petición de la que no llegó el uso real: la
        entrada estimada más TODA la salida permitida. Es la única que usa la
        tarifa del modelo que se pidió, porque no hubo respuesta."""
        estimate = estimate_payload_tokens({
            "messages": [{"content": request.system}, *(
                {"content": message.content, "images": message.images}
                for message in request.messages)],
            "tools": [tool.model_dump(mode="json") for tool in request.tools_declared],
            "format": request.response_schema,
        })
        return self.cost_for(
            UsageMetadata(input_tokens=estimate.total, output_tokens=request.max_tokens),
            self.asked_model(request),
        )
