"""Repositorio tipado de `usage_costs` (consumo del gateway LLM).

El campo `day` (AAAA-MM-DD, en la zona horaria configurada) existe para
sumar contra los límites diario y mensual del presupuesto; `occurred_at`
se guarda en UTC como el resto de las marcas de tiempo.
"""

from __future__ import annotations

import re
import sqlite3
from datetime import datetime
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field

from asuna.storage.db import Database, transaction
from asuna.storage.timefmt import from_utc_iso, to_utc_iso

_DAY_PATTERN = r"^\d{4}-\d{2}-\d{2}$"
_MONTH_PATTERN = r"^\d{4}-\d{2}$"


class UsageCostRow(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: int | None = None
    occurred_at: datetime
    day: str = Field(pattern=_DAY_PATTERN)
    provider: str
    model: str | None = None
    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    cost_mxn: float = Field(default=0.0, ge=0)
    # Telemetría: latencia de la llamada en milisegundos. None cuando se
    # desconoce (p. ej. uso rescatado de una respuesta inválida).
    latency_ms: int | None = Field(default=None, ge=0)


def _row_to_model(row: sqlite3.Row) -> UsageCostRow:
    return UsageCostRow(
        id=row["id"],
        occurred_at=from_utc_iso(row["occurred_at"]),
        day=row["day"],
        provider=row["provider"],
        model=row["model"],
        input_tokens=row["input_tokens"],
        output_tokens=row["output_tokens"],
        cost_mxn=row["cost_mxn"],
        latency_ms=row["latency_ms"],
    )


def _insert(conn: sqlite3.Connection, cost: UsageCostRow) -> int:
    cursor = conn.execute(
        "INSERT INTO usage_costs"
        " (occurred_at, day, provider, model, input_tokens,"
        "  output_tokens, cost_mxn, latency_ms)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            to_utc_iso(cost.occurred_at),
            cost.day,
            cost.provider,
            cost.model,
            cost.input_tokens,
            cost.output_tokens,
            cost.cost_mxn,
            cost.latency_ms,
        ),
    )
    assert cursor.lastrowid is not None
    return cursor.lastrowid


def _spent(conn: sqlite3.Connection, day: str) -> tuple[Decimal, Decimal]:
    """(gastado ese día, gastado ese mes). Suma con Decimal, nunca en float, y
    lee solo las filas del mes por el índice de `day`."""
    month = day[:7]
    daily = monthly = Decimal("0")
    for row_day, cost in conn.execute(
        "SELECT day, cost_mxn FROM usage_costs WHERE day BETWEEN ? AND ?",
        (f"{month}-01", f"{month}-31"),
    ):
        # str() evita heredar el ruido binario del float en el Decimal.
        amount = Decimal(str(cost))
        monthly += amount
        if row_day == day:
            daily += amount
    return daily, monthly


class UsageCostsRepo:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def add(self, cost: UsageCostRow) -> int:
        """Registra una llamada y devuelve el id asignado."""
        return await self._db.run(lambda conn: _insert(conn, cost))

    async def spent(self, day: str) -> tuple[Decimal, Decimal]:
        """(gastado ese día, gastado en su mes), en MXN."""
        return await self._db.run(lambda conn: _spent(conn, day))

    async def add_within(
        self, cost: UsageCostRow, daily_limit: Decimal, monthly_limit: Decimal
    ) -> tuple[bool, Decimal, Decimal]:
        """Registra el cargo SOLO si cabe en los dos límites. Comprobar y
        apuntar van en una transacción: dos cargos a la vez no pasan los dos
        con el dinero de uno. Devuelve (se apuntó, día previo, mes previo)."""
        amount = Decimal(str(cost.cost_mxn))

        def work(conn: sqlite3.Connection) -> tuple[bool, Decimal, Decimal]:
            with transaction(conn, immediate=True):
                daily, monthly = _spent(conn, cost.day)
                fits = daily + amount <= daily_limit and monthly + amount <= monthly_limit
                if fits:
                    _insert(conn, cost)
            return fits, daily, monthly

        return await self._db.run(work)

    async def spent_by_provider(self, month: str) -> dict[str, Decimal]:
        """MXN gastados en el mes (AAAA-MM) por proveedor."""
        totals: dict[str, Decimal] = {}
        for row in await self.list_month(month):
            totals[row.provider] = totals.get(row.provider, Decimal("0")) + Decimal(str(row.cost_mxn))
        return totals

    async def list_day(self, day: str) -> list[UsageCostRow]:
        rows = await self._db.fetch_all(
            "SELECT * FROM usage_costs WHERE day = ? ORDER BY id", (day,)
        )
        return [_row_to_model(row) for row in rows]

    async def list_month(self, month: str) -> list[UsageCostRow]:
        """`month` en formato AAAA-MM. Devuelve los registros individuales
        para que el presupuesto sume con Decimal, sin acumular en float."""
        if re.match(_MONTH_PATTERN, month) is None:
            raise ValueError(f"Mes inválido: {month!r}; se esperaba AAAA-MM")
        rows = await self._db.fetch_all(
            "SELECT * FROM usage_costs WHERE day LIKE ? ORDER BY id",
            (f"{month}-%",),
        )
        return [_row_to_model(row) for row in rows]

    async def total_cost_for_day(self, day: str) -> float:
        row = await self._db.fetch_one(
            "SELECT COALESCE(SUM(cost_mxn), 0) AS total"
            " FROM usage_costs WHERE day = ?",
            (day,),
        )
        assert row is not None
        return float(row["total"])

    async def total_cost_for_month(self, month: str) -> float:
        """`month` en formato AAAA-MM."""
        if re.match(_MONTH_PATTERN, month) is None:
            raise ValueError(f"Mes inválido: {month!r}; se esperaba AAAA-MM")
        row = await self._db.fetch_one(
            "SELECT COALESCE(SUM(cost_mxn), 0) AS total"
            " FROM usage_costs WHERE day LIKE ?",
            (f"{month}-%",),
        )
        assert row is not None
        return float(row["total"])
