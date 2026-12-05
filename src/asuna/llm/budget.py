"""Política de presupuesto del gateway LLM (decisión 7 y §G de la arquitectura).

- Límites diario y mensual vienen de Settings (`budget`), con umbral de
  advertencia configurable (80 % por defecto).
- Los periodos (día y mes) se calculan en la zona horaria configurada; las
  marcas de tiempo se almacenan y consultan siempre en UTC.
- Todo cálculo monetario usa `Decimal` sobre los valores individuales de
  `usage_costs`: nunca se acumula con float.
- El costo estimado llega en `UsageMetadata` desde el proveedor; este módulo
  no conoce precios de OpenAI, Gemini ni de nadie (las tablas de precios,
  si algún día existen, viven en los adaptadores).

Degradación en este bloque: cuando el presupuesto está agotado, el servicio
impide nuevas llamadas produciendo `BudgetExceededError`. El futuro
orquestador convertirá ese estado en una respuesta local mediante
plantillas, sin consumir API; aquí solo existe el error tipado.

Exclusión mutua: la sección crítica preflight → llamada → registro vive en
ESTE servicio (`exclusive()`), no en cada gateway: todos los gateways que
compartan un mismo `BudgetService` quedan serializados entre sí, de modo
que dos de ellos no pueden aprobar a la vez un presupuesto que solo
alcanza para una llamada. El `async with` libera el lock también ante
error, timeout o fallo del registro.

Honestidad sobre el límite: sin una reserva previa del costo estimado, el
presupuesto NO es un tope duro absoluto. El preflight decide con el gasto
ya registrado; una llamada que ya fue aprobada puede terminar costando más
de lo que restaba y dejar el acumulado por encima del límite. El límite
garantiza que no se INICIEN llamadas nuevas con el presupuesto agotado,
no que el gasto final quede matemáticamente por debajo del tope.
"""

from __future__ import annotations

import asyncio
import enum
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict

from asuna.config.settings import BudgetSettings
from asuna.llm.models import UsageMetadata
from asuna.storage.repos.usage_costs import UsageCostRow, UsageCostsRepo
from asuna.storage.timefmt import utc_now


class BudgetError(RuntimeError):
    """Error de dominio de la política de presupuesto."""


class InvalidUsageError(BudgetError):
    """Uso inválido: tokens o costos negativos."""


class BudgetExceededError(BudgetError):
    """El presupuesto está agotado; no se permiten nuevas llamadas."""


class AccountingFailureError(BudgetError):
    """El registro de uso falló; el servicio entra en modo fail-closed."""


class BudgetUnavailableError(BudgetError):
    """El servicio está en fail-closed tras una falla contable: se bloquean
    las llamadas hasta reiniciar o reparar (clear_accounting_failure)."""


class BudgetStatus(enum.Enum):
    ALLOWED = "permitido"
    WARNING = "advertencia"
    BLOCKED = "bloqueado"


class BudgetSnapshot(BaseModel):
    """Estado del presupuesto en un instante, en la zona configurada."""

    model_config = ConfigDict(frozen=True)

    day: str
    month: str
    daily_spent_mxn: Decimal
    monthly_spent_mxn: Decimal
    daily_limit_mxn: Decimal
    monthly_limit_mxn: Decimal
    status: BudgetStatus


def _to_decimal(value: float) -> Decimal:
    # str() evita heredar el ruido binario del float en el Decimal.
    return Decimal(str(value))


def _sum_costs(rows: list[UsageCostRow]) -> Decimal:
    total = Decimal("0")
    for row in rows:
        total += _to_decimal(row.cost_mxn)
    return total


class BudgetService:
    def __init__(
        self,
        repo: UsageCostsRepo,
        budget: BudgetSettings,
        timezone_name: str,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._repo = repo
        self._budget = budget
        self._tz = ZoneInfo(timezone_name)
        # Reloj inyectable para pruebas deterministas; en producción, UTC
        # real. Debe devolver datetimes conscientes de zona.
        self._clock: Callable[[], datetime] = clock if clock is not None else utc_now
        # Sección crítica compartida por todos los gateways que usen este
        # servicio (primitiva async; nunca locks de hilos en el event loop).
        self._lock = asyncio.Lock()
        # Fail-closed: tras una falla contable no se aprueban más llamadas.
        self._accounting_failed = False

    def _ensure_accounting_available(self) -> None:
        if self._accounting_failed:
            raise BudgetUnavailableError(
                "El presupuesto está en modo fail-closed tras una falla "
                "contable: no se permiten llamadas nuevas hasta reiniciar el "
                "servicio o llamar a clear_accounting_failure() una vez "
                "reparado el almacenamiento."
            )

    def enter_fail_closed(self) -> None:
        """Entra en fail-closed explícitamente (p. ej. cuando un uso ya
        consumido no puede contabilizarse por falta de tarifa)."""
        self._accounting_failed = True

    def clear_accounting_failure(self) -> None:
        """Sale del modo fail-closed tras reparar el almacenamiento."""
        self._accounting_failed = False

    @asynccontextmanager
    async def exclusive(self) -> AsyncIterator[None]:
        """Sección crítica del ciclo preflight → proveedor → registro."""
        async with self._lock:
            yield

    def _local_periods(self, now_utc: datetime | None) -> tuple[str, str]:
        """(día AAAA-MM-DD, mes AAAA-MM) del instante UTC dado, en la zona
        configurada."""
        moment = now_utc if now_utc is not None else self._clock()
        if moment.tzinfo is None:
            raise InvalidUsageError(
                "El instante de referencia debe tener zona horaria (UTC)."
            )
        local = moment.astimezone(self._tz)
        return local.strftime("%Y-%m-%d"), local.strftime("%Y-%m")

    async def snapshot(self, now_utc: datetime | None = None) -> BudgetSnapshot:
        day, month = self._local_periods(now_utc)
        daily_spent = _sum_costs(await self._repo.list_day(day))
        monthly_spent = _sum_costs(await self._repo.list_month(month))
        daily_limit = _to_decimal(self._budget.daily_limit_mxn)
        monthly_limit = _to_decimal(self._budget.monthly_limit_mxn)
        warn_ratio = _to_decimal(self._budget.warn_ratio)

        if daily_spent >= daily_limit or monthly_spent >= monthly_limit:
            status = BudgetStatus.BLOCKED
        elif (
            daily_spent >= daily_limit * warn_ratio
            or monthly_spent >= monthly_limit * warn_ratio
        ):
            status = BudgetStatus.WARNING
        else:
            status = BudgetStatus.ALLOWED

        return BudgetSnapshot(
            day=day,
            month=month,
            daily_spent_mxn=daily_spent,
            monthly_spent_mxn=monthly_spent,
            daily_limit_mxn=daily_limit,
            monthly_limit_mxn=monthly_limit,
            status=status,
        )

    async def preflight(self, now_utc: datetime | None = None) -> BudgetSnapshot:
        """Verificación previa a una llamada: si está agotado o en
        fail-closed, la impide."""
        self._ensure_accounting_available()
        snapshot = await self.snapshot(now_utc)
        if snapshot.status is BudgetStatus.BLOCKED:
            raise BudgetExceededError(
                "Presupuesto agotado: gastado hoy "
                f"{snapshot.daily_spent_mxn} de {snapshot.daily_limit_mxn} MXN; "
                f"en el mes {snapshot.monthly_spent_mxn} de "
                f"{snapshot.monthly_limit_mxn} MXN. No se llamará al proveedor."
            )
        return snapshot

    async def record_usage(
        self,
        usage: UsageMetadata,
        provider: str,
        model: str | None = None,
        now_utc: datetime | None = None,
        latency_ms: int | None = None,
    ) -> None:
        """Registra el uso de una respuesta exitosa. Una llamada, un registro."""
        if (
            usage.input_tokens < 0
            or usage.output_tokens < 0
            or usage.estimated_cost_mxn < 0
        ):
            raise InvalidUsageError(
                "Tokens y costos deben ser no negativos para registrarse."
            )
        self._ensure_accounting_available()
        moment = now_utc if now_utc is not None else self._clock()
        day, _ = self._local_periods(moment)
        try:
            await self._repo.add(
                UsageCostRow(
                    occurred_at=moment,
                    day=day,
                    provider=provider,
                    model=model,
                    input_tokens=usage.input_tokens,
                    output_tokens=usage.output_tokens,
                    cost_mxn=usage.estimated_cost_mxn,
                    latency_ms=latency_ms,
                )
            )
        except asyncio.CancelledError:
            raise
        except Exception as error:
            # Sin reintentos silenciosos: fail-closed inmediato.
            self._accounting_failed = True
            raise AccountingFailureError(
                "No se pudo registrar el uso en usage_costs "
                f"({type(error).__name__}); el presupuesto queda en modo "
                "fail-closed."
            ) from error
