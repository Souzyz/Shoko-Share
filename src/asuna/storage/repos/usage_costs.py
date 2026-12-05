"""Repositorio tipado de `usage_costs` (consumo del gateway LLM).

El campo `day` (AAAA-MM-DD, en la zona horaria configurada) existe para
sumar contra los límites diario y mensual del presupuesto; `occurred_at`
se guarda en UTC como el resto de las marcas de tiempo.
"""

from __future__ import annotations

import re
import sqlite3
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field

from asuna.storage.db import Database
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


class UsageCostsRepo:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def add(self, cost: UsageCostRow) -> int:
        """Registra una llamada y devuelve el id asignado."""

        def work(conn: sqlite3.Connection) -> int:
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

        return await self._db.run(work)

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
