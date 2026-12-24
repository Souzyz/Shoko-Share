"""`asuna gastos`: cuánto va del tope del mes y en qué se fue."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from decimal import Decimal

from asuna.config.settings import AsunaSettings
from asuna.llm.budget import BudgetService, BudgetStatus
from asuna.storage.db import Database
from asuna.storage.migrations_runner import apply_migrations
from asuna.storage.repos.usage_costs import UsageCostsRepo
from asuna.voice.usage import PROVIDER as VOICE_PROVIDER

_STATUS = {
    BudgetStatus.ALLOWED: "Hay margen.",
    BudgetStatus.WARNING: "Cerca del tope: al llegar, Shoko deja de gastar sola.",
    BudgetStatus.BLOCKED: "Tope alcanzado: Shoko no gasta más hasta que se renueve.",
}


async def spending_lines(
    settings: AsunaSettings, clock: Callable[[], datetime] | None = None
) -> list[str]:
    db = Database(settings.paths.db_file)
    try:
        await apply_migrations(db)
        budget = BudgetService(
            UsageCostsRepo(db), settings.budget, settings.timezone, clock=clock)
        snapshot = await budget.snapshot()
        by_provider = await budget.spent_by_provider()
    finally:
        await db.close()

    rate = Decimal(str(settings.pricing.usd_to_mxn))

    def progress(spent: Decimal, limit: Decimal) -> str:
        return (f"{spent:,.2f} de {limit:,.2f} MXN "
                f"({spent / rate:,.2f} de {limit / rate:,.2f} USD)")

    return [
        f"Mes {snapshot.month}: {progress(snapshot.monthly_spent_mxn, snapshot.monthly_limit_mxn)}",
        *(f"  {'voz (Fish Audio)' if name == VOICE_PROVIDER else name}: {spent:,.2f} MXN"
          for name, spent in sorted(by_provider.items(), key=lambda item: -item[1]) if spent),
        f"Hoy {snapshot.day}: {progress(snapshot.daily_spent_mxn, snapshot.daily_limit_mxn)}",
        _STATUS[snapshot.status],
        "Cuenta solo lo que gasta esta instalación. El tope de todas juntas se "
        "pone en la página de cada proveedor.",
    ]


async def run_spending(settings: AsunaSettings) -> int:
    print("\n".join(await spending_lines(settings)))
    return 0
