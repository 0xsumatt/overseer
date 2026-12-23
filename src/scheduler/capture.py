from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from datetime import datetime, timedelta, timezone

log = logging.getLogger("overseer.capture")

# A market whose newest settlement is older than this has no schedule.
_STALE_AFTER = timedelta(days=7)
# The schedule advances by itself; re-reading it only picks up new listings and
# changed intervals, the shortest of which is an hour.
_REFRESH_SECONDS = 300.0


class SettlementCapture:
    """Schedule + gate for funding-settlement tape capture.

    Asymmetric: the flatten-before behaviour builds over minutes while re-entry
    is usually quicker, and you can always narrow a window in analysis but can
    never recover data you did not capture.
    """

    pre_seconds = 120.0
    post_seconds = 60.0

    def __init__(self) -> None:
        # (exchange, symbol) -> one settlement's epoch seconds, seconds between settlements
        self._cadence: dict[tuple[str, str], tuple[float, float]] = {}

    async def reload(self, storage) -> None:
        """Rebuild from each market's newest settled funding."""
        rows = await storage.latest_funding_rows(datetime.now(timezone.utc) - _STALE_AFTER)
        self._cadence = {
            (row["exchange"], row["symbol"]): (row["ts"].timestamp(), row["interval_hours"] * 3600.0)
            for row in rows if row["interval_hours"] > 0
        }

    async def run(self, storage, stop: asyncio.Event) -> None:
        """Keep the schedule current until stopped."""
        while not stop.is_set():
            try:
                await self.reload(storage)
                log.info("capture schedule: %d symbol(s) across %d venue(s)",
                         self.tracked, len({exchange for exchange, _symbol in self._cadence}))
            except Exception:
                log.exception("capture schedule refresh failed; keeping previous")
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=_REFRESH_SECONDS)

    def is_open(self, exchange: str, symbol: str) -> bool:
        """Is the market inside a settlement's window now?"""
        cadence = self._cadence.get((exchange, symbol))
        if cadence is None:
            return False
        last, step = cadence
        now = time.time()
        # The nearest settlement, not the next: at 30 s past the hour the
        # relevant one is just gone, not an hour out.
        settlement = last + round((now - last) / step) * step
        return settlement - self.pre_seconds <= now < settlement + self.post_seconds

    @property
    def tracked(self) -> int:
        return len(self._cadence)
