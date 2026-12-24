"""Política de presupuesto: UN solo freno para todo lo que cobra (decisión 7
y §G de la arquitectura): el modelo de lenguaje y la voz.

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

La voz cobra por texto enviado, así que su costo se conoce antes: `charge()`
lo apunta ANTES de enviarla y, si no cabe, no se envía. No usa `exclusive()`,
porque la voz habla mientras el modelo sigue escribiendo; la base comprueba y
apunta en una sola transacción.

Aviso previo: `take_warning()` da una sola vez el cruce del umbral MENSUAL,
para decirlo antes de llegar al tope.

Honestidad sobre el límite: sin una reserva previa del costo estimado, el
presupuesto NO es un tope duro absoluto para el modelo. El preflight decide
con el gasto ya registrado; una llamada que ya fue aprobada puede terminar
costando más de lo que restaba y dejar el acumulado por encima del límite. El límite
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
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict

from asuna.config.settings import BudgetSettings
from asuna.llm.models import UsageMetadata
from asuna.storage.repos.usage_costs import UsageCostRow, UsageCostsRepo
from asuna.storage.timefmt import utc_now


BudgetPeriod = Literal["dia", "mes"]


class BudgetError(RuntimeError):
    """Error de dominio de la política de presupuesto."""


class InvalidUsageError(BudgetError):
    """Uso inválido: tokens o costos negativos."""


class BudgetExceededError(BudgetError):
    """El presupuesto está agotado; no se permiten nuevas llamadas.

    `period` dice cuál tope se alcanzó, para explicar cuándo vuelve: «dia»
    (mañana) o «mes» (el día 1). Si fueron los dos, manda el del mes."""

    def __init__(self, message: str, period: BudgetPeriod = "mes") -> None:
        super().__init__(message)
        self.period = period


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


class BudgetService:
    def __init__(
        self,
        repo: UsageCostsRepo,
        budget: BudgetSettings,
        timezone_name: str,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._repo = repo
        self._tz = ZoneInfo(timezone_name)
        # Reloj inyectable para pruebas deterministas; en producción, UTC
        # real. Debe devolver datetimes conscientes de zona.
        self._clock: Callable[[], datetime] = clock if clock is not None else utc_now
        # Sección crítica compartida por todos los gateways que usen este
        # servicio (primitiva async; nunca locks de hilos en el event loop).
        self._lock = asyncio.Lock()
        # Fail-closed: tras una falla contable no se aprueban más llamadas.
        self._accounting_failed = False
        self._daily_limit = _to_decimal(budget.daily_limit_mxn)
        self._monthly_limit = _to_decimal(budget.monthly_limit_mxn)
        self._warn_ratio = _to_decimal(budget.warn_ratio)
        # Mes en el que este proceso ha visto el gasto por debajo del umbral:
        # sin eso no hubo cruce, y un reinicio no repite el aviso.
        self._month_below: str | None = None
        self._warning_due = False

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
        daily_spent, monthly_spent = await self._repo.spent(day)
        self._watch_month(month, monthly_spent)

        if daily_spent >= self._daily_limit or monthly_spent >= self._monthly_limit:
            status = BudgetStatus.BLOCKED
        elif (
            daily_spent >= self._daily_limit * self._warn_ratio
            or monthly_spent >= self._monthly_limit * self._warn_ratio
        ):
            status = BudgetStatus.WARNING
        else:
            status = BudgetStatus.ALLOWED

        return BudgetSnapshot(
            day=day,
            month=month,
            daily_spent_mxn=daily_spent,
            monthly_spent_mxn=monthly_spent,
            daily_limit_mxn=self._daily_limit,
            monthly_limit_mxn=self._monthly_limit,
            status=status,
        )

    def _watch_month(self, month: str, spent: Decimal) -> None:
        if spent < self._monthly_limit * self._warn_ratio:
            self._month_below = month
            self._warning_due = False
        elif spent >= self._monthly_limit:
            # Ya se acabó: toca explicar el tope, no avisar que se acerca.
            self._month_below = None
            self._warning_due = False
        elif self._month_below == month:
            self._month_below = None
            self._warning_due = True

    def take_warning(self) -> bool:
        """True una sola vez cuando el gasto del mes cruzó el umbral."""
        due, self._warning_due = self._warning_due, False
        return due

    async def spent_by_provider(self, now_utc: datetime | None = None) -> dict[str, Decimal]:
        """MXN de este mes por proveedor, para enseñar en qué se va."""
        _, month = self._local_periods(now_utc)
        return await self._repo.spent_by_provider(month)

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
                f"{snapshot.monthly_limit_mxn} MXN. No se llamará al proveedor.",
                period=self._period_reached(snapshot.monthly_spent_mxn),
            )
        return snapshot

    def _period_reached(self, monthly_total: Decimal) -> BudgetPeriod:
        return "mes" if monthly_total >= self._monthly_limit else "dia"

    async def charge(
        self,
        cost_mxn: Decimal,
        provider: str,
        model: str | None = None,
        now_utc: datetime | None = None,
    ) -> None:
        """Apunta un cargo de costo CONOCIDO antes de hacerlo. Si no cabe en lo
        que queda del día o del mes, no se apunta y lanza BudgetExceededError.
        No se devuelve si después falla el envío: pudo cobrarse."""
        if cost_mxn < 0:
            raise InvalidUsageError("El costo debe ser no negativo.")
        self._ensure_accounting_available()
        moment = now_utc if now_utc is not None else self._clock()
        day, month = self._local_periods(moment)
        row = UsageCostRow(
            occurred_at=moment, day=day, provider=provider, model=model,
            cost_mxn=float(cost_mxn),
        )
        try:
            fits, daily, monthly = await self._repo.add_within(
                row, self._daily_limit, self._monthly_limit)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            # Nada se gastó: se niega este cargo, sin bloquear los siguientes.
            raise BudgetUnavailableError(
                f"No se pudo apuntar el cargo ({type(error).__name__}); no se hará."
            ) from error
        if not fits:
            self._watch_month(month, monthly)
            raise BudgetExceededError(
                f"Este cargo de {cost_mxn} MXN no cabe: hoy {daily} de "
                f"{self._daily_limit} MXN; mes {monthly} de {self._monthly_limit} MXN.",
                period="mes" if monthly + cost_mxn > self._monthly_limit else "dia",
            )
        self._watch_month(month, monthly + cost_mxn)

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
