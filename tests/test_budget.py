"""Pruebas de la política de presupuesto."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import ValidationError

from asuna.config.settings import BudgetSettings
from asuna.llm.budget import (
    BudgetExceededError,
    BudgetService,
    BudgetStatus,
    InvalidUsageError,
)
from asuna.llm.models import UsageMetadata
from asuna.storage.db import Database
from asuna.storage.migrations_runner import apply_migrations
from asuna.storage.repos.usage_costs import UsageCostsRepo

TZ = "America/Mexico_City"  # UTC-6, sin horario de verano desde 2022
NOON_UTC = datetime(2026, 7, 19, 18, 0, 0, tzinfo=timezone.utc)  # 12:00 local


@pytest.fixture
async def repo(tmp_path: Path):
    database = Database(tmp_path / "asuna.db")
    await apply_migrations(database)
    yield UsageCostsRepo(database)
    await database.close()


def service(
    repo: UsageCostsRepo,
    daily: float = 20.0,
    monthly: float = 400.0,
    warn_ratio: float = 0.8,
) -> BudgetService:
    budget = BudgetSettings(
        daily_limit_mxn=daily, monthly_limit_mxn=monthly, warn_ratio=warn_ratio
    )
    return BudgetService(repo, budget, TZ)


def usage(cost: float) -> UsageMetadata:
    return UsageMetadata(
        input_tokens=100, output_tokens=50, estimated_cost_mxn=cost
    )


class TestAccumulation:
    async def test_zero_spend(self, repo: UsageCostsRepo) -> None:
        snapshot = await service(repo).snapshot(NOON_UTC)
        assert snapshot.daily_spent_mxn == Decimal("0")
        assert snapshot.monthly_spent_mxn == Decimal("0")
        assert snapshot.status is BudgetStatus.ALLOWED

    async def test_daily_and_monthly_accumulation(
        self, repo: UsageCostsRepo
    ) -> None:
        budget_service = service(repo)
        await budget_service.record_usage(usage(1.5), "fake", now_utc=NOON_UTC)
        await budget_service.record_usage(usage(2.5), "fake", now_utc=NOON_UTC)
        earlier_same_month = datetime(2026, 7, 2, 18, 0, tzinfo=timezone.utc)
        await budget_service.record_usage(
            usage(10.0), "fake", now_utc=earlier_same_month
        )
        snapshot = await budget_service.snapshot(NOON_UTC)
        assert snapshot.daily_spent_mxn == Decimal("4.0")
        assert snapshot.monthly_spent_mxn == Decimal("14.0")

    async def test_decimal_precision_no_float_drift(
        self, repo: UsageCostsRepo
    ) -> None:
        budget_service = service(repo)
        for _ in range(3):
            await budget_service.record_usage(usage(0.1), "fake", now_utc=NOON_UTC)
        snapshot = await budget_service.snapshot(NOON_UTC)
        assert snapshot.daily_spent_mxn == Decimal("0.3")  # exacto, sin 0.30000000000000004


class TestPeriodsInConfiguredTimezone:
    async def test_utc_evening_belongs_to_local_previous_day(
        self, repo: UsageCostsRepo
    ) -> None:
        budget_service = service(repo)
        # 2026-07-20 03:00 UTC = 2026-07-19 21:00 en Ciudad de México.
        late_utc = datetime(2026, 7, 20, 3, 0, tzinfo=timezone.utc)
        await budget_service.record_usage(usage(5.0), "fake", now_utc=late_utc)
        same_local_day = await budget_service.snapshot(NOON_UTC)
        assert same_local_day.day == "2026-07-19"
        assert same_local_day.daily_spent_mxn == Decimal("5.0")
        next_local_day = await budget_service.snapshot(
            datetime(2026, 7, 20, 18, 0, tzinfo=timezone.utc)
        )
        assert next_local_day.day == "2026-07-20"
        assert next_local_day.daily_spent_mxn == Decimal("0")

    async def test_month_boundary_in_local_time(
        self, repo: UsageCostsRepo
    ) -> None:
        budget_service = service(repo)
        # 2026-08-01 03:00 UTC = 2026-07-31 21:00 local: sigue siendo julio.
        boundary = datetime(2026, 8, 1, 3, 0, tzinfo=timezone.utc)
        await budget_service.record_usage(usage(7.0), "fake", now_utc=boundary)
        july = await budget_service.snapshot(NOON_UTC)
        assert july.month == "2026-07"
        assert july.monthly_spent_mxn == Decimal("7.0")
        august = await budget_service.snapshot(
            datetime(2026, 8, 1, 18, 0, tzinfo=timezone.utc)
        )
        assert august.month == "2026-08"
        assert august.monthly_spent_mxn == Decimal("0")

    async def test_stored_timestamp_is_utc(self, repo: UsageCostsRepo) -> None:
        budget_service = service(repo)
        await budget_service.record_usage(usage(1.0), "fake", now_utc=NOON_UTC)
        row = (await repo.list_day("2026-07-19"))[0]
        assert row.occurred_at == NOON_UTC
        assert row.occurred_at.tzinfo == timezone.utc


def service_con_reloj(
    repo: UsageCostsRepo,
    reloj: datetime,
    daily: float = 20.0,
    monthly: float = 400.0,
) -> BudgetService:
    """Servicio con RELOJ INYECTADO: registro, preflight y snapshot observan
    exactamente ese instante sin tocar `now_utc` (la misma vía que usa el
    gateway en producción, con el reloj controlado)."""
    budget = BudgetSettings(
        daily_limit_mxn=daily, monthly_limit_mxn=monthly, warn_ratio=0.8
    )
    return BudgetService(repo, budget, TZ, clock=lambda: reloj)


class TestFronterasConRelojInyectado:
    """Regresiones adversariales de la bomba de fecha (estalló al cruzar
    julio→agosto 2026): el ciclo completo por la VÍA DEL RELOJ del servicio
    —la que usa el gateway, sin `now_utc` explícito— produce periodos
    correctos en cada frontera y JAMÁS consulta el calendario de la máquina."""

    async def test_cruce_julio_agosto(self, repo: UsageCostsRepo) -> None:
        # 2026-08-01 05:30 UTC = 31/07 23:30 local; 06:30 UTC = 01/08 00:30.
        fin_julio = datetime(2026, 8, 1, 5, 30, tzinfo=timezone.utc)
        inicio_agosto = datetime(2026, 8, 1, 6, 30, tzinfo=timezone.utc)
        julio = service_con_reloj(repo, fin_julio, daily=10.0)
        await julio.record_usage(usage(9.0), "fake")     # sin now_utc: reloj
        antes = await julio.snapshot()
        assert antes.day == "2026-07-31"
        assert antes.month == "2026-07"
        assert antes.daily_spent_mxn == Decimal("9.0")
        agosto = service_con_reloj(repo, inicio_agosto, daily=10.0)
        despues = await agosto.snapshot()
        assert despues.day == "2026-08-01"
        assert despues.month == "2026-08"
        assert despues.daily_spent_mxn == Decimal("0")   # día nuevo
        assert despues.monthly_spent_mxn == Decimal("0")  # mes nuevo

    async def test_cruce_diciembre_enero(self, repo: UsageCostsRepo) -> None:
        # 2027-01-01 05:30 UTC = 31/12/2026 23:30 local; 06:30 = 01/01/2027.
        fin_ano = datetime(2027, 1, 1, 5, 30, tzinfo=timezone.utc)
        inicio_ano = datetime(2027, 1, 1, 6, 30, tzinfo=timezone.utc)
        diciembre = service_con_reloj(repo, fin_ano)
        await diciembre.record_usage(usage(3.0), "fake")
        antes = await diciembre.snapshot()
        assert antes.day == "2026-12-31"
        assert antes.month == "2026-12"
        enero = service_con_reloj(repo, inicio_ano)
        despues = await enero.snapshot()
        assert despues.day == "2027-01-01"
        assert despues.month == "2027-01"
        assert despues.monthly_spent_mxn == Decimal("0")

    async def test_medianoche_utc_sigue_en_el_dia_local_anterior(
        self, repo: UsageCostsRepo
    ) -> None:
        # 2026-08-01 03:00 UTC ya es agosto en UTC, pero 31/07 21:00 local:
        # registro Y periodos deben quedarse en julio.
        instante = service_con_reloj(
            repo, datetime(2026, 8, 1, 3, 0, tzinfo=timezone.utc)
        )
        await instante.record_usage(usage(1.0), "fake")
        snap = await instante.snapshot()
        assert snap.day == "2026-07-31"
        assert snap.month == "2026-07"
        assert len(await repo.list_day("2026-07-31")) == 1
        assert await repo.list_month("2026-08") == []

    async def test_registro_y_preflight_mismo_instante(
        self, repo: UsageCostsRepo
    ) -> None:
        # El registro por reloj inyectado es VISIBLE para el preflight del
        # mismo servicio en el mismo instante (mismo reloj, mismo periodo).
        svc = service_con_reloj(repo, NOON_UTC, daily=5.0)
        await svc.record_usage(usage(5.0), "fake")
        with pytest.raises(BudgetExceededError):
            await svc.preflight()

    async def test_cero_dependencia_del_calendario_real(
        self, repo: UsageCostsRepo, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Con el reloj inyectado, NINGÚN camino consulta el reloj real: si lo
        # hiciera, este doble estallaría.
        import asuna.llm.budget as budget_module

        def _prohibido() -> datetime:
            raise AssertionError("se consultó el reloj real de la máquina")

        monkeypatch.setattr(budget_module, "utc_now", _prohibido)
        svc = service_con_reloj(repo, NOON_UTC, daily=20.0)
        await svc.record_usage(usage(1.0), "fake")
        snap = await svc.preflight()
        assert snap.day == "2026-07-19"
        assert snap.daily_spent_mxn == Decimal("1.0")


class TestThresholds:
    async def test_warning_at_80_percent(self, repo: UsageCostsRepo) -> None:
        budget_service = service(repo, daily=10.0)
        await budget_service.record_usage(usage(8.0), "fake", now_utc=NOON_UTC)
        snapshot = await budget_service.preflight(NOON_UTC)  # no bloquea
        assert snapshot.status is BudgetStatus.WARNING

    async def test_blocked_at_100_percent(self, repo: UsageCostsRepo) -> None:
        budget_service = service(repo, daily=10.0)
        await budget_service.record_usage(usage(10.0), "fake", now_utc=NOON_UTC)
        snapshot = await budget_service.snapshot(NOON_UTC)
        assert snapshot.status is BudgetStatus.BLOCKED
        with pytest.raises(BudgetExceededError, match="agotado"):
            await budget_service.preflight(NOON_UTC)

    async def test_monthly_limit_also_blocks(self, repo: UsageCostsRepo) -> None:
        budget_service = service(repo, daily=1000.0, monthly=15.0)
        await budget_service.record_usage(usage(15.0), "fake", now_utc=NOON_UTC)
        with pytest.raises(BudgetExceededError):
            await budget_service.preflight(NOON_UTC)

    async def test_custom_warn_ratio(self, repo: UsageCostsRepo) -> None:
        budget_service = service(repo, daily=10.0, warn_ratio=0.5)
        await budget_service.record_usage(usage(5.0), "fake", now_utc=NOON_UTC)
        snapshot = await budget_service.snapshot(NOON_UTC)
        assert snapshot.status is BudgetStatus.WARNING


class TestInjectableClock:
    async def test_midnight_crossing_with_controlled_clock(
        self, repo: UsageCostsRepo
    ) -> None:
        # 05:59 UTC del 20 de julio = 23:59 del 19 en Ciudad de México;
        # 06:01 UTC = 00:01 del 20. Reloj mutable controlado: la prueba no
        # consulta jamás el reloj real.
        before_midnight = datetime(2026, 7, 20, 5, 59, tzinfo=timezone.utc)
        after_midnight = datetime(2026, 7, 20, 6, 1, tzinfo=timezone.utc)
        current = {"now": before_midnight}
        budget = BudgetSettings(
            daily_limit_mxn=5.0, monthly_limit_mxn=1000.0, warn_ratio=0.8
        )
        service = BudgetService(repo, budget, TZ, clock=lambda: current["now"])

        # Gasto al límite a las 23:59 locales: bloqueado ese mismo día.
        await service.record_usage(usage(5.0), "fake")  # usa el reloj
        snapshot = await service.snapshot()
        assert snapshot.day == "2026-07-19"
        assert snapshot.status is BudgetStatus.BLOCKED
        with pytest.raises(BudgetExceededError):
            await service.preflight()

        # Dos minutos después (00:01 local): día nuevo, presupuesto limpio.
        current["now"] = after_midnight
        snapshot = await service.snapshot()
        assert snapshot.day == "2026-07-20"
        assert snapshot.daily_spent_mxn == Decimal("0")
        assert snapshot.status is BudgetStatus.ALLOWED
        await service.preflight()  # no lanza

    async def test_production_default_clock_is_utc(
        self, repo: UsageCostsRepo
    ) -> None:
        from asuna.storage.timefmt import utc_now

        assert service(repo)._clock is utc_now


class TestValidation:
    async def test_negative_values_rejected(self, repo: UsageCostsRepo) -> None:
        with pytest.raises(ValidationError):
            UsageMetadata(estimated_cost_mxn=-1.0)
        with pytest.raises(ValidationError):
            UsageMetadata(input_tokens=-1)
        with pytest.raises(ValidationError):
            BudgetSettings(daily_limit_mxn=-5.0)

    async def test_naive_reference_instant_rejected(
        self, repo: UsageCostsRepo
    ) -> None:
        with pytest.raises(InvalidUsageError, match="zona horaria"):
            await service(repo).snapshot(datetime(2026, 7, 19, 12, 0))

    async def test_invalid_month_rejected_by_repo(
        self, repo: UsageCostsRepo
    ) -> None:
        with pytest.raises(ValueError, match="AAAA-MM"):
            await repo.list_month("julio-2026")
