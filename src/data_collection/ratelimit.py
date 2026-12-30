from __future__ import annotations

import asyncio
import fcntl
import struct
import time


class RateLimiter:
    """A weighted, async token-bucket limiter.

    Args:
        rate: sustained refill in tokens per second.
        capacity: maximum burst (bucket size). Defaults to ``rate`` — i.e. about
            one second of burst, a conservative default. Raise it for venues that
            tolerate larger bursts.
    """

    def __init__(self, rate: float, capacity: float | None = None) -> None:
        if rate <= 0:
            raise ValueError("rate must be > 0")
        self._rate = float(rate)
        self._capacity = float(capacity) if capacity is not None else float(rate)
        if self._capacity <= 0:
            raise ValueError("capacity must be > 0")
        self._tokens = self._capacity
        self._updated = time.monotonic()
        self._blocked_until = 0.0
        self._lock = asyncio.Lock()

    @classmethod
    def per_second(cls, n: float, burst: float | None = None) -> "RateLimiter":
        return cls(rate=n, capacity=burst)

    @classmethod
    def per_minute(cls, n: float, burst: float | None = None) -> "RateLimiter":
        return cls(rate=n / 60.0, capacity=burst)

    # -- server-signal feedback ---------------------------------------------------

    def pause(self, seconds: float) -> None:
        """Block all acquisitions for ``seconds`` (called on 429 / Retry-After)."""
        if seconds <= 0:
            return
        self._blocked_until = max(self._blocked_until, time.monotonic() + seconds)

    # -- the core -----------------------------------------------------------------

    async def acquire(self, weight: float = 1.0) -> None:
        """Block until ``weight`` tokens are available, then consume them."""
        if weight <= 0:
            raise ValueError("weight must be > 0")
        if weight > self._capacity:
            raise ValueError(
                f"weight {weight} exceeds bucket capacity {self._capacity}; "
                "a single request could never be admitted"
            )

        # Holding the lock across the wait serialises acquirers into a clean FIFO
        # schedule and prevents a thundering-herd resync. The actual HTTP work
        # happens after acquire() returns and the lock is released, so requests
        # still run concurrently up to whatever the bucket admits.
        async with self._lock:
            while True:
                # honour a server-imposed pause first
                if (paused := self._blocked_until - time.monotonic()) > 0:
                    await asyncio.sleep(paused)
                elif wait := self._take(weight):
                    await asyncio.sleep(wait)
                else:
                    return

    def _take(self, weight: float) -> float:
        """Take ``weight`` from the bucket, or say how many seconds until it holds that much."""
        now = time.monotonic()
        tokens = min(self._capacity, self._tokens + max(0.0, now - self._updated) * self._rate)
        enough = tokens >= weight
        self._tokens, self._updated = tokens - weight if enough else tokens, now
        return 0.0 if enough else (weight - tokens) / self._rate


class SharedRateLimiter(RateLimiter):
    """One bucket for several processes, kept in the file ``path``: an exchange counts
    everything our address sends, whichever process sends it."""

    def __init__(self, path: str, rate: float, capacity: float | None = None) -> None:
        super().__init__(rate, capacity)
        self._path = path

    def _take(self, weight: float) -> float:
        with open(self._path, "a+b") as file:
            fcntl.flock(file, fcntl.LOCK_EX)        # until it closes
            file.seek(0)
            saved = file.read()
            if len(saved) == struct.calcsize("dd"):
                self._tokens, self._updated = struct.unpack("dd", saved)
            wait = super()._take(weight)
            file.seek(0)
            file.truncate()
            file.write(struct.pack("dd", self._tokens, self._updated))
        return wait