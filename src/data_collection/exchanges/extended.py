from __future__ import annotations

import asyncio
import contextlib
import functools
import json
import re
import ssl
import time
from collections import defaultdict, deque
from collections.abc import Collection, Mapping, Sequence
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, ClassVar
from urllib.parse import quote

from picows import WSFrame, WSListener, WSMsgType, WSTransport, ws_connect

from core.enums import Exchange, MarketType, QuoteCurrency, Timeframe
from core.models import FundingRate, Listing, LiquiditySnapshot, OHLCV, TopOfBook
from data_collection.base import BaseExchangeScraper
from data_collection.http import HttpClient

_INTERVALS: dict[Timeframe, str] = {
    Timeframe.M1: "PT1M", Timeframe.M5: "PT5M", Timeframe.M15: "PT15M",
    Timeframe.M30: "PT30M", Timeframe.H1: "PT1H", Timeframe.H2: "PT2H",
    Timeframe.H4: "PT4H", Timeframe.D1: "P1D",
}

# Markets still listed: trading now, or announced and not yet launched.
# REDUCE_ONLY and DELISTED markets are on their way out or gone.
_LISTED_STATUSES = frozenset({"ACTIVE", "PRELISTED"})
# The trading-session suffix of equity markets, e.g. AAPL_24_5 (24h, 5 days).
_SESSION_SUFFIX = re.compile(r"_\d+_\d+$")


def _unwrap(payload: Any) -> Any:
    if str(payload.get("status", "")).upper() != "OK":
        err = payload.get("error") or {}
        raise RuntimeError(f"extended error {err.get('code')}: {err.get('message')}")
    return payload["data"]


@functools.cache
def _certificates() -> ssl.SSLContext:
    """The trusted certificates, loaded once: a copy for each open stream would
    cost most of a megabyte."""
    return ssl.create_default_context()


class _LiveBook(WSListener):
    """One market's order book, kept current from Extended's stream.

    Extended takes a full snapshot of each book once a minute, and that is all
    its REST endpoint serves. Its stream opens with the same snapshot, sends
    every change since right behind it, and then each new one. Messages arrive
    in order, so once a ping is answered the book holds everything that had
    happened when it was sent, however quiet the market."""

    # With a snapshot a minute, one this old means the stream has stopped moving.
    STALLED_AFTER = 180

    def __init__(self, symbol: str) -> None:
        self.symbol = symbol
        self._sides: dict[str, dict[Decimal, Decimal]] = {"b": {}, "a": {}}
        self._seq = 0
        self._snapshot_at = 0.0
        self._transport: WSTransport | None = None
        self._opened: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pings: deque[asyncio.Future] = deque()
        self._error: Exception | None = None

    async def read(self) -> dict[str, list[tuple[Decimal, Decimal]]]:
        await self._settled(self._opened)
        answered = asyncio.get_running_loop().create_future()
        self._pings.append(answered)
        self._transport.send_ping()
        await self._settled(answered)
        if time.time() - self._snapshot_at > self.STALLED_AFTER:
            raise RuntimeError("extended's order book stream has stalled")
        return {name: list(self._sides[side].items()) for name, side in (("bid", "b"), ("ask", "a"))}

    async def _settled(self, waiting: asyncio.Future) -> None:
        await waiting
        if self._error is not None:
            raise self._error

    def close(self, error: Exception | None = None) -> None:
        if self._error is not None:
            return
        self._error = error or ConnectionError("the order book stream was closed")
        for waiting in (self._opened, *self._pings):
            if not waiting.done():
                waiting.set_result(None)
        if self._transport is not None:
            self._transport.disconnect()

    def on_ws_connected(self, transport: WSTransport) -> None:
        self._transport = transport

    def on_ws_disconnected(self, transport: WSTransport) -> None:
        self.close(ConnectionError("extended closed the order book stream"))

    def on_ws_frame(self, transport: WSTransport, frame: WSFrame) -> None:
        if self._error is not None:
            return
        try:
            if frame.msg_type == WSMsgType.PONG:
                answered = self._pings.popleft()
                if not answered.done():
                    answered.set_result(None)
            elif frame.msg_type == WSMsgType.TEXT:
                self._apply(json.loads(frame.get_payload_as_bytes()))
        except Exception as error:
            self.close(error)

    def _apply(self, message: dict) -> None:
        data, snapshot = message["data"], message["type"] == "SNAPSHOT"
        if message["seq"] != self._seq + 1 or data["m"] != self.symbol or not (snapshot or self._seq):
            raise RuntimeError("extended's order book stream is out of sequence")
        self._seq = message["seq"]
        if snapshot:
            self._snapshot_at = message["ts"] / 1000
            self._sides = {"b": {}, "a": {}}
        for name, side in self._sides.items():
            for level in data.get(name) or ():
                # A change gives the level's new size as `c`; its `q` is only the difference.
                size = Decimal(level["q" if snapshot else "c"])
                if size > 0:
                    side[Decimal(level["p"])] = size
                else:
                    side.pop(Decimal(level["p"]), None)
        if not self._opened.done():
            self._opened.set_result(None)


class ExtendedScraper(BaseExchangeScraper):
    exchange: ClassVar[Exchange] = Exchange.EXTENDED
    base_url: ClassVar[str] = "https://api.starknet.extended.exchange"
    market_type: ClassVar[MarketType] = MarketType.PERP 
    quote_currency: ClassVar[QuoteCurrency] = QuoteCurrency.USDC
    rate_limit: ClassVar[tuple[int, int]] = (600, 60)
    MOVING: ClassVar[frozenset[str]] = frozenset({"marketStats"})

    WS_URL: ClassVar[str] = "wss://api.starknet.extended.exchange/stream.extended.exchange/v1"
    BOOK_TIMEOUT: ClassVar[float] = 7.0
    # A book nobody has read for this long is closed; the longest wait between
    # regular reads is the five minutes of the cheapest-venue history.
    KEEP_OPEN: ClassVar[float] = 400.0

    def __init__(self, http: HttpClient | None = None) -> None:
        super().__init__(http)
        self._books: dict[str, _LiveBook] = {}
        self._reading: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._closing: dict[str, asyncio.TimerHandle] = {}

    async def _get(self, path: str, **params: str) -> Any:
        return _unwrap(await self.http.get_json(
            f"{self.base_url}/api/v1/info{path}", params=params or None))

    @classmethod
    def market_type_for(cls, symbol: str) -> MarketType:
        return MarketType.SPOT if symbol.upper().endswith("SPOT") else MarketType.PERP

    async def fetch_book(self, symbol: str) -> dict[str, list[tuple[Decimal, Decimal]]]:
        """The whole order book as it stands now: (price, size) levels under
        "bid" and "ask", in no order. A market's first read opens its stream, a
        second or two as the exchange is in Tokyo; it stays open while reads
        keep coming, and those take one round trip."""
        async with asyncio.timeout(self.BOOK_TIMEOUT), self._reading[symbol]:
            if symbol in self._books:
                # Lost or broken since the last read: open it again below.
                with contextlib.suppress(Exception):
                    async with asyncio.timeout(self.BOOK_TIMEOUT / 3):
                        return await self._read_book(symbol)
                self._close_book(symbol)
            await self.http.admit()
            book = self._books[symbol] = _LiveBook(symbol)
            try:
                await ws_connect(lambda: book, f"{self.WS_URL}/orderbooks/{quote(symbol, safe='')}",
                                 ssl_context=_certificates(), extra_headers={"User-Agent": "overseer/0.1"})
                return await self._read_book(symbol)
            except BaseException:
                self._close_book(symbol)
                raise

    async def _read_book(self, symbol: str) -> dict[str, list[tuple[Decimal, Decimal]]]:
        if symbol in self._closing:
            self._closing.pop(symbol).cancel()
        self._closing[symbol] = asyncio.get_running_loop().call_later(self.KEEP_OPEN, self._close_book, symbol)
        return await self._books[symbol].read()

    def _close_book(self, symbol: str) -> None:
        if symbol in self._closing:
            self._closing.pop(symbol).cancel()
        if symbol in self._books:
            self._books.pop(symbol).close()

    def close_books(self) -> None:
        for symbol in list(self._books):
            self._close_book(symbol)

    async def aclose(self) -> None:
        self.close_books()
        await super().aclose()

    async def fetch_bbo(self, symbol: str) -> TopOfBook:
        # The stream's own best-price channel stays silent until a price moves,
        # which on a quiet market can take minutes.
        book = await self.fetch_book(symbol)
        return self._top_of_book(symbol, book["bid"], book["ask"])

    async def fetch_ohlcv(
        self, symbol: str, interval: Timeframe, since: datetime
    ) -> Sequence[OHLCV]:
        rows = await self._get(
            f"/candles/{symbol}/trades",
            interval=_INTERVALS[interval], limit=str(self._bars_since(since, interval, 1000)),
            endTime=str(self._to_ms(datetime.now(timezone.utc))),
        )
        since_ms = self._to_ms(since)
        out: list[OHLCV] = []
        for c in rows:
            ts = self._from_epoch(int(c["T"]))
            if self._to_ms(ts) >= since_ms:
                out.append(self._bar(symbol, interval, ts,
                                     c["o"], c["h"], c["l"], c["c"], c.get("v", 0)))
        out.sort(key=lambda b: b.ts)         
        return out

    async def fetch_funding(
        self, symbol: str, since: datetime
    ) -> Sequence[FundingRate]:
        rows = await self._get(
            f"/{symbol}/funding", startTime=str(self._to_ms(since)),
            endTime=str(self._to_ms(datetime.now(timezone.utc))), limit="1000",
        )
        out = [self._funding(r.get("m", symbol), self._from_epoch(int(r["T"])), r["f"], 1) for r in rows]
        out.sort(key=lambda r: r.ts)
        return out

    def _readings(self, rows: Sequence[dict], wanted: Collection[str]) -> list[LiquiditySnapshot]:
        now = datetime.now(timezone.utc)
        out: list[LiquiditySnapshot] = []
        for m in rows:
            if m["name"] not in wanted or m.get("type") != "PERPETUAL":
                continue
            stats = m.get("marketStats", {})
            next_funding = stats.get("nextFundingRate")
            with self._if_readable(m["name"]):
                out.append(self._snapshot(
                    m["name"], now,
                    open_interest=stats.get("openInterestBase", 0), volume=stats.get("dailyVolume", 0),
                    mark=stats.get("markPrice", 0), index=self._dec(stats["indexPrice"]),
                    rate=stats.get("fundingRate"), hours=1,
                    next_funding=self._from_epoch(int(next_funding)) if next_funding else None,
                ))
        return out

    async def fetch_liquidity(
        self, symbols: Sequence[str]
    ) -> Sequence[LiquiditySnapshot]:
        return self._readings(await self._get("/markets?" + "&".join(f"market={s}" for s in symbols)), symbols)

    async def fetch_liquidity_all(self) -> Sequence[LiquiditySnapshot]:
        # Naming them all makes too long an address: it answers 403.
        rows = await self._get("/markets")
        return self._readings(rows, {m["name"] for m in rows if self._is_listed(m)})

    async def fetch_rules(self) -> Mapping[str, Any]:
        return {m["name"]: self._fixed(m) for m in await self._get("/markets") if m["type"] == "PERPETUAL"}

    async def fetch_venue_volume(self) -> dict:
        perp = spot = 0
        for m in await self._get("/markets"):
            v = self._dec(m.get("marketStats", {}).get("dailyVolume", 0))
            if m.get("type") == "PERPETUAL":
                perp += v
            else:
                spot += v
        return {"spot": spot or None, "perp": perp or None}

    @staticmethod
    def _is_listed(m: dict) -> bool:
        return (
            m.get("type") == "PERPETUAL"
            and m.get("status") in _LISTED_STATUSES
            and m.get("collateralAssetName") == "USD"
        )

    async def fetch_markets(self) -> Sequence[Listing]:
        """Perpetuals, USD-collateralised, active or pre-listed. The base is
        the venue's asset name without its session suffix (AAPL_24_5 -> AAPL)."""
        out: list[Listing] = []
        for m in await self._get("/markets"):
            if self._is_listed(m):
                asset = m.get("assetName") or m["name"].rsplit("-", 1)[0]
                out.append(Listing(symbol=m["name"], base=_SESSION_SUFFIX.sub("", asset).upper()))
        return out
