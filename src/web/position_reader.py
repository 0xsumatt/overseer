from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import asdict
from datetime import datetime, timezone
from decimal import Decimal
import threading
import time

from core.positions import PositionReadError, number
from data_collection.background import LoopThread
from data_collection.http import HttpClient
from data_collection.ratelimit import RateLimiter
from data_collection.positions.bulk import BulkPositions
from data_collection.positions.hyperliquid import HyperliquidPositions
from data_collection.positions.lighter import LighterPositions
from data_collection.positions.risex import RisexPositions


class ReaderBusy(PositionReadError):
    pass


def json_value(value):
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {key: json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_value(item) for item in value]
    return value


class PositionReader:
    """Lazy process-local public clients; account reads exist only on the call stack."""

    deadline = 25

    def __init__(self, share: Callable[[str], RateLimiter]):
        self._share = share                 # exchange -> its limiter (web/limits.py)
        self._loop = LoopThread("position-reader", self._close_clients)
        self._slots = threading.BoundedSemaphore(2)
        self._clients = {}
        self._adapters = {}
        self._fx = None
        self._fx_at = 0.0

    def _call(self, operation, *args):
        if not self._slots.acquire(blocking=False):
            raise ReaderBusy("Position reader is busy. Try again shortly.")
        future = self._loop.submit(self._bounded(operation, args))
        # Freed when the read ends, not when its caller gives up waiting.
        future.add_done_callback(lambda _: self._slots.release())
        try:
            return future.result(timeout=self.deadline + 2)
        except PositionReadError:
            raise
        except TimeoutError:
            raise PositionReadError("Position read timed out. Try again shortly.") from None
        except Exception:
            # Provider bodies, URLs, credentials and tracebacks stay here.
            raise PositionReadError("Position data is unavailable. Try again shortly.") from None

    async def _bounded(self, operation, args):
        async with asyncio.timeout(self.deadline):
            if not self._clients:
                self._clients = {
                    exchange: HttpClient(limiter=self._share(exchange), max_retries=0, connect_timeout=3, read_timeout=20)
                    for exchange in ("hyperliquid", "lighter", "bulk", "rise", "fx")
                }
                self._adapters = {
                    "hyperliquid": HyperliquidPositions(self._clients["hyperliquid"]),
                    "lighter": LighterPositions(self._clients["lighter"]),
                    "bulk": BulkPositions(self._clients["bulk"]),
                    "risex": RisexPositions(self._clients["rise"]),
                }
            return await operation(*args)

    def read(self, venue, address, kind, since=None, until=None, cursor=None, token=None):
        return self._call(self._read, venue, address, kind, since, until, cursor, token)

    async def _read(self, venue, address, kind, since, until, cursor, token):
        adapter = self._adapters[venue]
        if kind == "positions":
            return json_value(asdict(await adapter.fetch_positions(address)))
        if cursor is not None:
            if cursor.get("address") != address:
                raise ValueError("Invalid cursor owner")
            if venue == "hyperliquid":
                start, end = int(since.timestamp() * 1000), int(until.timestamp() * 1000)
                if cursor.get("since") != start or cursor.get("end") != end or not start <= cursor.get("start", -1) <= end:
                    raise ValueError("Invalid cursor window")
            elif venue == "lighter":
                if cursor.get("since") != int(since.timestamp()) or cursor.get("until") != int(until.timestamp()):
                    raise ValueError("Invalid cursor window")
            elif venue == "bulk":
                if cursor.get("since") != since.isoformat() or cursor.get("until") != until.isoformat():
                    raise ValueError("Invalid cursor window")
            else:
                epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
                def ns(value):
                    delta = value - epoch
                    return str((delta.days * 86400 + delta.seconds) * 10**9 + delta.microseconds * 1000)
                if cursor.get("start") != ns(since) or cursor.get("end") != ns(until):
                    raise ValueError("Invalid cursor window")
        page = await adapter.fetch_funding(address, since, until, cursor=cursor, token=token)
        if not isinstance(page.complete, bool) or (page.complete and page.cursor is not None):
            raise ValueError("Invalid completion")
        if not page.complete and (not isinstance(page.cursor, dict) or not page.cursor or page.cursor == cursor):
            raise ValueError("Nonprogressing funding page")
        if page.coverage_since is not None and not since <= page.coverage_since <= until:
            raise ValueError("Invalid coverage")
        seen = {}
        for event in page.events:
            if not since <= event.ts <= until or not event.event_id:
                raise ValueError("Invalid event boundary")
            if event.event_id in seen and seen[event.event_id] != event:
                raise ValueError("Conflicting event")
            seen[event.event_id] = event
        return json_value({"events": [asdict(event) for event in seen.values()],
                           "cursor": page.cursor, "complete": page.complete,
                           "coverage_since": page.coverage_since, "coverage_note": page.coverage_note})

    def discover_accounts(self, venue, wallet, cursor=None):
        return self._call(self._resolve, venue, wallet, cursor)

    async def _resolve(self, venue, wallet, cursor):
        result = await self._adapters[venue].resolve_accounts(wallet, cursor=cursor)
        return {"venue": venue, **result}

    def fx(self):
        return self._call(self._exchange_rates)

    async def _exchange_rates(self):
        if self._fx is not None and time.monotonic() - self._fx_at < 300:
            return dict(self._fx, rates=dict(self._fx["rates"]))
        payload = await self._clients["fx"].get_json("https://api.coinbase.com/v2/exchange-rates", params={"currency": "USD"})
        if payload["data"]["currency"] != "USD":
            raise ValueError("Invalid FX base")
        rates = {}
        for currency, value in payload["data"]["rates"].items():
            rate = number(value)
            if rate <= 0 or abs(rate.adjusted()) > 60 or len(rate.as_tuple().digits) > 80:
                raise ValueError("Invalid FX rate")
            rates[currency] = str(Decimal(1) / rate)
        self._fx = {"ts": datetime.now(timezone.utc).isoformat(), "rates": rates,
                    "source": "Coinbase USD exchange rates"}
        self._fx_at = time.monotonic()
        return dict(self._fx, rates=dict(rates))

    async def _close_clients(self):
        await asyncio.gather(*(client.aclose() for client in self._clients.values()), return_exceptions=True)

    def close(self):
        self._loop.close()
