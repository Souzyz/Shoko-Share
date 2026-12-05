"""Budgets for awaited I/O only; never keep a timeout across a yielded chunk."""
import asyncio
from collections.abc import Awaitable
from typing import TypeVar

T = TypeVar("T")


class WaitBudget:
    def __init__(self, seconds: float):
        self.seconds = seconds
        self.elapsed = 0.0

    async def wait(self, operation: Awaitable[T], *, idle_s: float | None = None) -> T:
        remaining = max(0.0, self.seconds - self.elapsed)
        limit = remaining if idle_s is None else min(remaining, idle_s)
        loop = asyncio.get_running_loop()
        start = loop.time()
        try:
            async with asyncio.timeout(limit):
                return await operation
        finally:
            self.elapsed += loop.time() - start
