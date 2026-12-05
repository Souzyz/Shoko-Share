"""A bounded operation may wait for a human without consuming its deadline."""
from __future__ import annotations

import asyncio


class WorkDeadline:
    def __init__(self, seconds: float, *, paused: bool = False) -> None:
        self.remaining = max(0.0, seconds)
        self.paused = paused
        self.timer: asyncio.Timeout | None = None
        self.active = False

    async def __aenter__(self):
        self.timer = asyncio.timeout(None if self.paused else self.remaining)
        await self.timer.__aenter__()
        self.active = True
        return self

    async def __aexit__(self, *exc):
        self.active = False
        return await self.timer.__aexit__(*exc)

    def pause(self) -> None:
        if self.paused or not self.active or self.timer.expired():
            return
        when = self.timer.when()
        self.remaining = max(0.0, when - asyncio.get_running_loop().time()) if when is not None else self.remaining
        self.timer.reschedule(None)
        self.paused = True

    def resume(self) -> None:
        if not self.paused or not self.active or self.timer.expired():
            return
        self.paused = False
        self.timer.reschedule(asyncio.get_running_loop().time() + self.remaining)
