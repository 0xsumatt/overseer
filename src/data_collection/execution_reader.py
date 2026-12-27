"""Live public order books for web requests."""
from __future__ import annotations

import asyncio
from concurrent.futures import Future
from datetime import datetime, timezone
from decimal import Decimal, localcontext
import threading
import time

from aiosonic.exceptions import BaseTimeout

from core.config import settings
from data_collection.background import LoopThread
from data_collection.execution import DecimalHttpClient, DepthUnavailable, ExecutionDepth, number
from data_collection.http import HttpError
from data_collection.ratelimit import RateLimiter

FX_URL = "https://api.coinbase.com/v2/exchange-rates"


class ReaderFailure(RuntimeError):
    pass


class ReaderBusy(ReaderFailure):
    pass


class ExecutionReader:
    """Books and margin rules on demand. Everyone asking for the same markets
    shares one capture: the one running, or one begun in the last
    `share_seconds`, so exchange reads grow with the assets being watched and
    not with the people watching. Nothing starts before the first capture()."""

    individual_timeout = 8   # seconds each venue has to answer
    share_seconds = 5
    max_waiting = 10         # request threads per worker; the rest stay free for stored data
    fx_ttl = 30

    def __init__(self, metadata_ttl: float = 60):
        self._metadata_ttl = metadata_ttl
        self._loop = LoopThread("execution-reader", self._close_clients)
        self._lock = threading.Lock()
        self._waiting = threading.BoundedSemaphore(self.max_waiting)
        self._captures: dict[tuple, tuple[float, Future]] = {}
        self._clients = {}
        self._provider = None
        self._fx_lock = asyncio.Lock()
        self._fx = None
        self._fx_at = 0.0

    async def _ensure_clients(self):
        if self._provider is not None:
            return
        # Separate venue buckets; Hyperliquid native and deployers share one.
        limits = {
            "binance_perp": RateLimiter.per_minute(1200, burst=80),
            "bybit_perp": RateLimiter.per_second(5, burst=10),
            "hyperliquid": RateLimiter.per_minute(600, burst=60),
            # Of the 60 a minute our IP gets, all the website's once the
            # scheduler has a token of its own (exchanges/lighter.py).
            "lighter": RateLimiter.per_minute(24 if settings.lighter_token else 12, burst=6),
            "extended": RateLimiter.per_second(5, burst=10),
            "rise": RateLimiter.per_minute(300, burst=20),
            "bullet": RateLimiter.per_second(5, burst=10),
            "bulk": RateLimiter.per_minute(300, burst=20),
            "phoenix": RateLimiter.per_minute(300, burst=20),
            "qfex": RateLimiter.per_minute(120, burst=10),
            "backpack": RateLimiter.per_minute(300, burst=20),
            "fx": RateLimiter.per_minute(60, burst=2),
        }
        self._clients = {
            venue: DecimalHttpClient(limiter=limiter, max_retries=0, connect_timeout=4, read_timeout=8,
                                     default_headers={"User-Agent": "overseer/0.1"})
            for venue, limiter in limits.items()
        }
        self._provider = ExecutionDepth(self._clients, self._metadata_ttl)

    def capture(self, listings: dict[str, str], *, margin: bool = False) -> dict:
        """Public books for each listed venue, with each venue's margin schedule
        when `margin` is set. A margin read never costs a venue its book. The
        result is shared: read it, never change it."""
        if not self._waiting.acquire(blocking=False):
            raise ReaderBusy
        try:
            # Every read gives up on its own well before this.
            return self._shared(listings, margin).result(timeout=self.individual_timeout * 2)
        except Exception:
            raise ReaderFailure from None
        finally:
            self._waiting.release()

    def _shared(self, listings, margin) -> Future:
        key = (margin, *sorted(listings.items()))
        now = time.monotonic()
        with self._lock:
            self._captures = {
                asked: (begun, future) for asked, (begun, future) in self._captures.items()
                if now - begun < (self.share_seconds if future.done() else self.individual_timeout * 2)
            }
            if key not in self._captures:
                self._captures[key] = (now, self._loop.submit(self._capture(listings, margin)))
            return self._captures[key][1]

    async def _attempt(self, subject, read, *args):
        """What `read` returns and no error, or None and a reason fit to show."""
        try:
            async with asyncio.timeout(self.individual_timeout):
                return await read(*args), None
        except TimeoutError:
            return None, f"{subject} request timed out."
        except DepthUnavailable as exc:
            return None, str(exc)
        except HttpError as exc:
            # Its text can hold upstream URLs, payloads or credentials; the
            # status and the transport cause say enough.
            if isinstance(exc.__cause__, (TimeoutError, BaseTimeout)):
                return None, f"{subject} request timed out."
            if exc.status == 429:
                return None, f"{subject} provider rate limited the request (HTTP 429)."
            if exc.status is not None:
                return None, f"{subject} provider returned HTTP {exc.status}."
            return None, f"{subject} request failed due to a network error."
        except Exception:
            return None, f"{subject} is unavailable from this provider."

    async def _usd_rates(self):
        async with self._fx_lock:
            if self._fx is None or time.monotonic() - self._fx_at >= self.fx_ttl:
                data = (await self._clients["fx"].get_json(FX_URL, params={"currency": "USD"}))["data"]
                if data["currency"] != "USD":
                    raise ValueError("Wrong FX base")
                missing = [currency for currency in ("USDC", "USDT") if currency not in data["rates"]]
                with localcontext() as context:
                    context.prec = 40
                    rates = {currency: str(Decimal(1) / number(data["rates"][currency]))
                             for currency in ("USDC", "USDT") if currency not in missing}
                self._fx = {
                    "rates": {"USD": "1", **rates}, "ts": datetime.now(timezone.utc).isoformat(),
                    "error": "Reference FX is missing for " + ", ".join(missing) + "." if missing else None,
                }
                self._fx_at = time.monotonic()
            return self._fx

    async def _capture(self, listings, margin):
        await self._ensure_clients()
        reads = [("Public depth", self._provider.fetch)]
        if margin:
            reads.append(("Public margin data", self._provider.margin))
        (fx, fx_error), *answers = await asyncio.gather(
            self._attempt("Current USD reference FX", self._usd_rates),
            *(self._attempt(subject, read, *market) for subject, read in reads for market in listings.items()))
        books, margins = answers[:len(listings)], answers[len(listings):]
        return {
            "completed_at": datetime.now(timezone.utc),
            # A failed read never passes off the previous rates as current.
            "fx": {**(fx or {"rates": {"USD": "1"}, "ts": None, "error": fx_error}),
                   "source": "Coinbase USD reference exchange rates", "source_url": FX_URL},
            "books": [book for book, _ in books if book is not None],
            "errors": {venue: error for venue, (_, error) in zip(listings, books) if error is not None},
            "margins": {venue: rules for venue, (rules, _) in zip(listings, margins) if rules is not None},
            "margin_errors": {venue: error for venue, (_, error) in zip(listings, margins) if error is not None},
        }

    async def _close_clients(self):
        if isinstance(self._provider, ExecutionDepth):
            self._provider.extended.close_books()    # streams kept open between reads
        await asyncio.gather(*(client.aclose() for client in self._clients.values()), return_exceptions=True)

    def close(self):
        self._loop.close()
