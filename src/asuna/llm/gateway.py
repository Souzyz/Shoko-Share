"""Gateway LLM mínimo: punto único por el que el núcleo habla con el
proveedor activo.

- El proveedor llega por inyección (`LLMProvider`); el gateway no conoce
  OpenAI, Gemini ni ningún adaptador concreto. Sustituir el proveedor no
  toca persona, memoria ni núcleo.
- El bloque de sistema (persona + contexto) llega ya compuesto por quien
  llama; el gateway no lee archivos.
- Aplica timeout explícito por llamada y convierte fallos del proveedor en
  errores de dominio claros. No reintenta silenciosamente: un fallo es un
  fallo, y la degradación la decide el orquestador.
- Los logs registran el evento (proveedor, latencia, estado de presupuesto),
  nunca prompts, respuestas ni contenido de persona.

Presupuesto (opcional, por inyección): antes de llamar al proveedor se hace
un preflight; agotado el presupuesto, la llamada NO ocurre y se propaga
`BudgetExceededError`. En advertencia (≥80 %) la llamada procede y solo se
emite un evento seguro. El uso se registra exactamente una vez: con las
cifras reales si el proveedor respondió, o con una cuenta prudente si la
llamada se cortó a medias (timeout, cancelación o red caída), porque el
proveedor puede cobrarla igual y un gasto sin apuntar haría que el tope no
cortara. Los errores que el proveedor devuelve de entrada y los fallos de
conexión no se cobran ni se apuntan.

El ciclo preflight → proveedor → registro se serializa con la sección crítica
del PROPIO BudgetService (`exclusive()`), compartida por todos los gateways
que usen ese servicio: dos gateways no pueden aprobar a la vez un presupuesto
que alcanza para una sola llamada. El `async with` garantiza la liberación
también ante error, timeout o fallo del registro.
Nota honesta (ver budget.py): sin reserva previa del costo estimado, el
límite impide iniciar llamadas nuevas con presupuesto agotado, pero una
llamada ya iniciada puede superar el límite con su costo final. La
degradación consiste en impedir nuevas llamadas con ese error tipado; cada
interfaz lo explica con un aviso fijo (core/limit_notices.py), sin consumir
API. Sin presupuesto inyectado, el gateway funciona igual (pruebas unitarias
aisladas).

Escalones (opcional, por inyección): con una `ModelLadder` y un `need`, el
modelo se escoge aquí, después del preflight, porque cerca del tope toca bajar
uno. Quien no diga `need` —Manos— sigue con el modelo del proveedor.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Sequence
from typing import Any

from asuna.llm.budget import BudgetError, BudgetService, BudgetStatus
from asuna.llm.models import ChatMessage, LLMRequest, LLMResponse, ToolDeclaration, ReasoningEffort
from asuna.llm.streaming import TextCallback
from asuna.llm.pricing import CostCalculator, UnknownModelPricingError
from asuna.llm.routing import ModelLadder, Need
from asuna.llm.providers.base import (
    LLMError,
    LLMInvalidResponseError,
    LLMProvider,
    LLMProviderError,
    LLMTimeoutError,
)

logger = logging.getLogger(__name__)


class UsageRecordingError(LLMError):
    """El proveedor respondió, pero el registro de uso falló.

    Conserva la `LLMResponse` internamente (`.response`) para que la capa
    superior no pierda una respuesta ya pagada. Ni `str()` ni `repr()`
    exponen el texto de la respuesta."""

    def __init__(self, message: str, response: LLMResponse) -> None:
        super().__init__(message)
        self.response = response

    def __repr__(self) -> str:
        return f"{type(self).__name__}({self.args[0]!r})"

DEFAULT_TIMEOUT_S = 30.0
DEFAULT_MAX_TOKENS = 1024


class LLMGateway:
    def __init__(
        self,
        provider: LLMProvider,
        default_timeout_s: float = DEFAULT_TIMEOUT_S,
        budget: BudgetService | None = None,
        cost_calculator: CostCalculator | None = None,
        enforce_monetary_budget: bool = True,
        ladder: ModelLadder | None = None,
    ) -> None:
        # Política explícita: con False, el proveedor queda EXENTO del
        # límite monetario (sin preflight ni advertencias), pero su uso se
        # sigue registrando como telemetría de costo 0. Solo tiene sentido
        # para proveedores que no facturan: combinarla con un calculador
        # de costos facturable es un error de composición, no una opción.
        if not enforce_monetary_budget and cost_calculator is not None:
            raise ValueError(
                "enforce_monetary_budget=False solo es válido para "
                "proveedores sin facturación (sin CostCalculator): un "
                "proveedor facturable no puede eximirse del presupuesto."
            )
        if ladder is not None and cost_calculator is not None:
            # Fail-closed: ningún escalón sin tarifa.
            for model in ladder.models:
                cost_calculator.ensure_model_priced(model)
        self._ladder = ladder
        self._provider = provider
        self._default_timeout_s = default_timeout_s
        self._budget = budget
        # El costo se calcula aquí (tokens reales -> MXN por tarifa
        # configurada) ANTES de registrar el uso: un solo cargo, y el
        # proveedor nunca inventa dinero.
        self._cost_calculator = cost_calculator
        self._enforce_monetary_budget = enforce_monetary_budget

    def _apply_cost(self, response: LLMResponse) -> LLMResponse:
        if self._cost_calculator is None:
            return response
        priced_usage = self._cost_calculator.cost_for(
            response.usage, response.model
        )
        return response.model_copy(update={"usage": priced_usage})

    @property
    def provider_name(self) -> str:
        return self._provider.name

    @property
    def supports_tools(self) -> bool:
        return self._provider.supports_tools

    async def complete(
        self,
        *,
        system: str,
        messages: Sequence[ChatMessage],
        tools_declared: Sequence[ToolDeclaration] = (),
        max_tokens: int = DEFAULT_MAX_TOKENS,
        timeout_s: float | None = None,
        on_text: TextCallback | None = None,
        response_schema: dict[str, Any] | None = None,
        think: bool | None = None,
        reasoning_effort: ReasoningEffort | None = None,
        need: Need | None = None,
    ) -> LLMResponse:
        """Construye la petición validada y la envía al proveedor activo.
        `need` es cuánto pide la pregunta; solo cuenta si hay escalones."""
        effective_timeout = (
            timeout_s if timeout_s is not None else self._default_timeout_s
        )
        request = LLMRequest(
            system=system,
            messages=tuple(messages),
            tools_declared=tuple(tools_declared),
            max_tokens=max_tokens,
            timeout_s=effective_timeout,
            response_schema=response_schema,
            think=think,
            reasoning_effort=reasoning_effort,
        )
        if reasoning_effort is not None and reasoning_effort not in self._provider.supported_reasoning_efforts:
            raise LLMProviderError("El proveedor no admite el nivel de razonamiento solicitado.")
        if self._budget is None:
            request = self._on_rung(request, need)
            response = await self._call_provider(request, on_text)
            try:
                return self._apply_cost(response)
            except UnknownModelPricingError as error:
                raise UsageRecordingError(
                    "La respuesta se obtuvo, pero el modelo reportado "
                    f"({response.model!r}) no permite calcular el costo "
                    "(ausente o sin tarifa); el uso no se contabilizó.",
                    response=response,
                ) from error

        if not self._enforce_monetary_budget:
            return await self._complete_unmetered(request, on_text)

        # Ciclo atómico en la sección crítica del BudgetService, compartida
        # entre gateways. El async with libera el lock ante excepción.
        async with self._budget.exclusive():
            snapshot = await self._budget.preflight()
            if snapshot.status is BudgetStatus.WARNING:
                # Evento seguro: solo montos y porcentaje, sin contenido.
                logger.warning(
                    "Presupuesto en advertencia: hoy %s de %s MXN; mes %s de "
                    "%s MXN. La llamada procede.",
                    snapshot.daily_spent_mxn,
                    snapshot.daily_limit_mxn,
                    snapshot.monthly_spent_mxn,
                    snapshot.monthly_limit_mxn,
                )
            request = self._on_rung(request, need, saving=snapshot.status is BudgetStatus.WARNING)
            writing = False

            def watched(text: str) -> None:
                nonlocal writing
                writing = True
                on_text(text)

            try:
                response = await self._call_provider(
                    request, None if on_text is None else watched)
            except LLMError as error:
                if isinstance(error, LLMInvalidResponseError) and error.usage is not None:
                    # Contenido inservible pero uso YA consumido: se contabiliza
                    # exactamente una vez antes de propagar el error.
                    await self._record_consumed_usage(error)
                elif writing or isinstance(error, LLMTimeoutError):
                    await self._record_uncertain_call(request)
                raise
            except asyncio.CancelledError:
                # El registro termina aunque quien canceló ya no espere.
                await asyncio.shield(self._record_uncertain_call(request))
                raise
            try:
                response = self._apply_cost(response)
            except UnknownModelPricingError as error:
                # Sin equivalencias inventadas: la respuesta se conserva,
                # el uso no se registra y el presupuesto queda fail-closed.
                self._budget.enter_fail_closed()
                raise UsageRecordingError(
                    "La respuesta se obtuvo, pero el modelo reportado "
                    f"({response.model!r}) no permite calcular el costo "
                    "(ausente o sin tarifa); el uso no se registró y el "
                    "presupuesto queda en fail-closed.",
                    response=response,
                ) from error
            # Exactamente un registro, solo tras respuesta exitosa. Si el
            # registro falla, la respuesta ya pagada viaja en el error
            # tipado; el async with libera el lock compartido igualmente.
            try:
                await self._budget.record_usage(
                    response.usage,
                    provider=self._provider.name,
                    model=response.model,
                    latency_ms=response.latency_ms,
                )
            except asyncio.CancelledError:
                raise
            except BudgetError as error:
                raise UsageRecordingError(
                    "La respuesta del proveedor se obtuvo, pero el registro "
                    f"de uso falló ({type(error).__name__}); el presupuesto "
                    "queda en modo fail-closed.",
                    response=response,
                ) from error
            return response

    def _on_rung(self, request: LLMRequest, need: Need | None, *, saving: bool = False) -> LLMRequest:
        """La misma petición, con el modelo y el espacio que le tocan."""
        if self._ladder is None or need is None:
            return request
        rung = self._ladder.rung(need, saving=saving)
        effort = request.reasoning_effort
        if effort is None and rung.effort in self._provider.efforts_for(rung.model):
            effort = rung.effort
        return request.model_copy(update={
            "model": rung.model, "reasoning_effort": effort,
            "max_tokens": max(request.max_tokens, rung.max_tokens),
            "timeout_s": max(request.timeout_s, rung.timeout_s)})

    async def _complete_unmetered(
        self, request: LLMRequest, on_text: TextCallback | None = None,
    ) -> LLMResponse:
        """Ciclo para proveedores exentos del límite monetario (local).

        Sin preflight ni advertencias monetarias: el presupuesto agotado o
        en fail-closed jamás impide la llamada, porque no cuesta dinero. La
        telemetría (tokens, modelo, latencia, costo 0) SÍ se intenta
        registrar, dentro de la sección crítica compartida del
        BudgetService para serializar el registro con los ciclos de otros
        gateways. Si el registro falla, la respuesta ya obtenida se
        conserva vía UsageRecordingError. Sin fallback a ningún otro
        proveedor. El constructor garantiza que aquí no hay CostCalculator:
        el usage llega con costo 0 del propio proveedor."""
        assert self._budget is not None
        try:
            response = await self._call_provider(request, on_text)
        except LLMInvalidResponseError as error:
            # Contenido inservible con usage adjunto: telemetría exactamente
            # una vez; un fallo contable no reemplaza al error original.
            async with self._budget.exclusive():
                await self._record_consumed_usage(error)
            raise
        async with self._budget.exclusive():
            try:
                await self._budget.record_usage(
                    response.usage,
                    provider=self._provider.name,
                    model=response.model,
                    latency_ms=response.latency_ms,
                )
            except asyncio.CancelledError:
                raise
            except BudgetError as error:
                raise UsageRecordingError(
                    "La respuesta del proveedor se obtuvo, pero la "
                    f"telemetría de uso no pudo registrarse "
                    f"({type(error).__name__}).",
                    response=response,
                ) from error
        return response

    async def _record_consumed_usage(
        self, error: LLMInvalidResponseError
    ) -> None:
        """Contabiliza el uso adjunto a una respuesta inválida. Sin usage
        adjunto no hay fila (jamás cargos gratuitos inventados)."""
        assert self._budget is not None
        usage = error.usage
        if usage is None:
            return
        if self._cost_calculator is not None:
            try:
                usage = self._cost_calculator.cost_for(usage, error.model)
            except UnknownModelPricingError:
                # Sin tarifa para el modelo reportado: fail-closed y sin
                # inventar costos; el error original sigue mandando.
                self._budget.enter_fail_closed()
                return
        try:
            await self._budget.record_usage(
                usage, provider=self._provider.name, model=error.model
            )
        except asyncio.CancelledError:
            raise
        except BudgetError:
            # El registro falló: record_usage ya dejó el presupuesto en
            # fail-closed; el error de respuesta inválida sigue mandando.
            return

    async def _record_uncertain_call(self, request: LLMRequest) -> None:
        """Apunta una llamada cortada a medias. Nunca reemplaza al error que
        la cortó; sin calculador el proveedor no factura y no hay cargo."""
        assert self._budget is not None
        if self._cost_calculator is None:
            return
        try:
            await self._budget.record_usage(
                self._cost_calculator.worst_case_for(request),
                provider=self._provider.name,
                model=self._cost_calculator.asked_model(request),
            )
        except asyncio.CancelledError:
            raise
        except BudgetError:
            # record_usage ya dejó el presupuesto en fail-closed.
            return
        logger.warning(
            "Llamada a %s cortada a medias: se apuntó con una cuenta prudente.",
            self._provider.name,
        )

    async def _call_provider(
        self, request: LLMRequest, on_text: TextCallback | None = None,
    ) -> LLMResponse:
        started = time.monotonic()
        try:
            response = await asyncio.wait_for(
                (self._provider.complete_stream(request, on_text)
                 if on_text is not None and hasattr(self._provider, "complete_stream")
                 else self._provider.complete(request)), timeout=request.timeout_s
            )
        except TimeoutError as error:
            raise LLMTimeoutError(
                f"El proveedor {self._provider.name} no respondió dentro de "
                f"{request.timeout_s} s."
            ) from error
        except LLMError:
            raise
        except Exception as error:
            # Mensaje sin contenido de la petición ni de la respuesta.
            raise LLMProviderError(
                f"El proveedor {self._provider.name} falló: "
                f"{type(error).__name__}."
            ) from error
        elapsed_ms = int((time.monotonic() - started) * 1000)
        # Evento sin contenido: proveedor, latencia y, si el proveedor las
        # reporta (CL-5), métricas de transporte (nombres de modelo, tiempos,
        # tokens/s). Jamás prompt ni respuesta.
        transport = response.transport
        if transport is None:
            logger.debug(
                "Llamada al proveedor %s completada en %d ms",
                self._provider.name,
                elapsed_ms,
            )
        else:
            logger.debug(
                "Llamada al proveedor %s completada en %d ms (modelo pedido "
                "%s, reportado %s, primer fragmento %s ms, carga %s ms, "
                "tokens/s %s)",
                self._provider.name,
                elapsed_ms,
                transport.requested_model,
                transport.reported_model,
                transport.first_fragment_ms,
                transport.load_ms,
                transport.tokens_per_second,
            )
        return response
