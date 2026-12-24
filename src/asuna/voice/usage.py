"""What speaking costs, reserved before sending and never refunded.

`VoiceAllowance` is a byte allowance of the voice alone: only UTC month and
byte count persist in a separate local database, no voice/text/key.
`VoiceCharge` puts the same request in the one spending limit shared with the
language model, so a silent chat cannot leave the voice spending on its own.
"""
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from contextlib import closing
from decimal import Decimal
from pathlib import Path
import sqlite3

from asuna.config.settings import PricingSettings
from asuna.llm.budget import BudgetExceededError, BudgetUnavailableError
from asuna.llm.pricing import UnknownModelPricingError, voice_cost_mxn
from asuna.voice.fish import VoiceError

PROVIDER = "fish-audio"


class VoiceCharge:
    """`charge(cost_mxn, provider, model)` is `BudgetService.charge` or a wrapper."""

    def __init__(self, charge: Callable[[Decimal, str, str], Awaitable[None]],
                 pricing: PricingSettings, model: str) -> None:
        self._charge = charge
        self._pricing = pricing
        self._model = model

    async def __call__(self, size_bytes: int) -> None:
        try:
            await self._charge(voice_cost_mxn(self._pricing, self._model, size_bytes),
                               PROVIDER, self._model)
        except BudgetExceededError:
            raise VoiceError("spend_limit") from None
        except (BudgetUnavailableError, UnknownModelPricingError):
            raise VoiceError("budget_unavailable") from None


class VoiceAllowance:
    def __init__(self, path: Path, monthly_bytes: int):
        self.path = path
        self.limit = monthly_bytes

    def reserve(self, amount: int, *, now: datetime | None = None) -> None:
        if type(amount) is not int or amount <= 0 or amount > self.limit:
            raise VoiceError("budget")
        month = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime("%Y-%m")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with closing(sqlite3.connect(self.path, timeout=.2)) as conn, conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("CREATE TABLE IF NOT EXISTS voice_allowance (month TEXT PRIMARY KEY, bytes INTEGER NOT NULL CHECK(bytes >= 0))")
                row = conn.execute("SELECT bytes FROM voice_allowance WHERE month=?", (month,)).fetchone()
                used = row[0] if row else 0
                if type(used) is not int or used + amount > self.limit:
                    raise VoiceError("budget")
                conn.execute("INSERT INTO voice_allowance(month, bytes) VALUES(?,?) "
                             "ON CONFLICT(month) DO UPDATE SET bytes=excluded.bytes", (month, used + amount))
        except (OSError, sqlite3.Error):
            raise VoiceError("budget_unavailable") from None
