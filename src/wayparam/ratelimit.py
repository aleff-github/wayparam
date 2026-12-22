# SPDX-License-Identifier: GPL-3.0-only

from __future__ import annotations

import asyncio
import threading
import time


class _Schedule:
    """When the next request to one service may start."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.next_slot = 0.0
        #: Changes on every pause, so that waiters notice their slot is void.
        self.epoch = 0


_shared: dict[str, _Schedule] = {}


class RateLimiter:
    """Requests per second to one service, plus what is known about its health.

    Archives count requests per IP address, not per run. Limiters created with
    the same `service` therefore share one schedule, which matters in the web
    UI where several runs may be active at once, each on its own event loop.

    If rps <= 0 requests are not spaced, but pauses still apply.
    """

    def __init__(self, rps: float, *, service: str | None = None):
        self.rps = float(rps)
        self._schedule = _shared.setdefault(service, _Schedule()) if service else _Schedule()
        #: Whether the service has answered anything during this run.
        self.answered = False
        #: Requests given up on since the last one that worked.
        self.failures = 0
        #: Set once the service is not worth asking again during this run.
        self.outage: Exception | None = None

    async def wait(self) -> None:
        schedule = self._schedule
        delay = 1.0 / self.rps if self.rps > 0 else 0.0
        while True:
            with schedule.lock:
                now = time.monotonic()
                epoch = schedule.epoch
                slot = max(now, schedule.next_slot)
                if delay or slot > now:
                    schedule.next_slot = slot + delay
            if slot > now:
                await asyncio.sleep(slot - now)
            if schedule.epoch == epoch:
                return

    def pause(self, seconds: float) -> None:
        """Hold back every request to this service, including those waiting."""
        with self._schedule.lock:
            self._schedule.next_slot = max(self._schedule.next_slot, time.monotonic() + seconds)
            self._schedule.epoch += 1
