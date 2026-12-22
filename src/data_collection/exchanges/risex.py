from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Sequence
from datetime import datetime, timezone
from decimal import Decimal
from typing import ClassVar

from picows import WSFrame, WSListener, WSMsgType, WSTransport, ws_connect

from core.enums import Exchange, MarketType, QuoteCurrency, Timeframe
from core.models import FundingRate, Listing, LiquiditySnapshot, OHLCV, TopOfBook
from data_collection.base import BaseExchangeScraper, Capability
from data_collection.http import HttpClient
from data_collection.ratelimit import RateLimiter
from data_collection.ws import json_frame

log = logging.getLogger("overseer.rise")

_NS = 1_000_000_000

_INTERVALS_NS: dict[Timeframe, int] = {
    Timeframe.M1: 60 * _NS, Timeframe.M5: 300 * _NS, Timeframe.M15: 900 * _NS,
    Timeframe.M30: 1800 * _NS, Timeframe.H1: 3600 * _NS, Timeframe.H4: 4 * 3600 * _NS,
    Timeframe.H12: 12 * 3600 * _NS, Timeframe.D1: 86400 * _NS,
}


def _to_ns(dt: datetime) -> int:
    return int(dt.timestamp() * _NS)


def _from_ns(ns: int | str) -> datetime:
    return datetime.fromtimestamp(int(ns) / _NS, tz=timezone.utc)


_SUBSCRIBE_ESTIMATES = json_frame(
    {"method": "subscribe", "params": {"channel": "expected_funding_rate", "market_ids": []}}
)


class _EstimateListener(WSListener):
    """Resolves `done` with market_id -> estimate from the first update."""

    def __init__(self, done: asyncio.Future) -> None:
        self.done = done

    def on_ws_connected(self, transport: WSTransport) -> None:
        transport.send(WSMsgType.TEXT, _SUBSCRIBE_ESTIMATES)

    def on_ws_frame(self, transport: WSTransport, frame: WSFrame) -> None:
        if frame.msg_type != WSMsgType.TEXT or self.done.done():
            return
        message = json.loads(frame.get_payload_as_bytes())
        if message.get("channel") == "expected_funding_rate" and message.get("type") == "update":
            self.done.set_result({str(row["market_id"]): row for row in message.get("data") or []})

    def on_ws_disconnected(self, transport: WSTransport) -> None:
        if not self.done.done():
            self.done.set_result({})


class RiseScraper(BaseExchangeScraper):
    exchange: ClassVar[Exchange] = Exchange.RISE
    base_url: ClassVar[str] = "https://api.rise.trade"
    market_type: ClassVar[MarketType] = MarketType.PERP       # perp-only venue
    quote_currency: ClassVar[QuoteCurrency] = QuoteCurrency.USDC
    capabilities: ClassVar[frozenset[Capability]] = frozenset(
        {
            Capability.OHLCV,
            Capability.FUNDING,
            Capability.LIQUIDITY,
            Capability.VENUE_VOLUME,
            Capability.BBO,
            Capability.MARKETS,
        }
    )

    _MARKET_MAP_TTL: ClassVar[float] = 1800.0
    # The REST current_funding_rate repeats the last settlement and
    # predicted_funding_rate reads 0; the trading page's "Next Funding" estimate
    # comes from this public channel, which updates every few seconds.
    ESTIMATES_URL: ClassVar[str] = "wss://api.rise.trade/ws/"
    ESTIMATE_TIMEOUT: ClassVar[float] = 15.0

    def __init__(self, http: HttpClient | None = None) -> None:
        super().__init__(http)
        self._markets: dict[str, dict] | None = None      
        self._markets_at: float = 0.0

    def _build_http(self) -> HttpClient:
        return HttpClient(
            limiter=RateLimiter.per_minute(300, burst=20),   
            default_headers={"User-Agent": "overseer/0.1"},
        )



    def to_symbol(self, native: str) -> str:
        return native

    def to_native(self, symbol: str) -> str:
        return symbol

    

    async def _market_map(self, refresh: bool = False) -> dict[str, dict]:
        import time
        expired = (time.monotonic() - self._markets_at) > self._MARKET_MAP_TTL
        if self._markets is None or refresh or expired:
            params = {"force_refresh": "true"} if refresh else None
            payload = await self.http.get_json(f"{self.base_url}/v1/markets", params=params)
            markets = (payload.get("data") or {}).get("markets", [])
            mapping: dict[str, dict] = {}
            for m in markets or []:
                name = (m.get("config") or {}).get("name")
                if name:
                    mapping[name] = m
            self._markets = mapping
            self._markets_at = time.monotonic()
        return self._markets

    async def _market_id(self, symbol: str) -> int:
        markets = await self._market_map()
        if symbol not in markets:
            markets = await self._market_map(refresh=True)
        if symbol not in markets:
            raise KeyError(f"rise has no market {symbol!r}")
        return int(markets[symbol]["market_id"])

    async def market_names(self) -> dict[str, str]:
        """market_id -> name for every market RISEx knows, retired ones included:
        its trade stream names a market by id alone."""
        markets = await self._market_map(refresh=True)
        return {str(m["market_id"]): name for name, m in markets.items()}

    def _is_live(self, m: dict) -> bool:
        return bool(m.get("active", True)) and bool((m.get("config") or {}).get("unlocked", True))

    async def fetch_markets(self) -> Sequence[Listing]:
        # Retired markets read active=false and/or config.unlocked=false (a
        # deprecated one is also renamed "X/USDC [deprecated-<ts>]").
        markets = await self._market_map(refresh=True)
        return [
            Listing(symbol=name, base=name.split("/", 1)[0].upper())
            for name, m in markets.items()
            if self._is_live(m)
            and not m.get("reduce_only")
            and name.endswith("/USDC")
        ]

    async def fetch_bbo(self, symbol: str) -> TopOfBook:
        market_id = await self._market_id(symbol)
        payload = await self.http.get_json(
            f"{self.base_url}/v1/orderbook", params={"market_id": str(market_id)}
        )
        book = payload.get("data") or {}
        bids, asks = book.get("bids", []), book.get("asks", [])
        if not bids or not asks:
            raise RuntimeError(f"rise returned an empty book for {symbol}")
        bid = max(bids, key=lambda row: self._dec(row["price"]))
        ask = min(asks, key=lambda row: self._dec(row["price"]))
        return TopOfBook(
            exchange=self.exchange,
            symbol=symbol,
            quote_currency=self.quote_currency,
            ts=datetime.now(timezone.utc),
            bid_price=self._dec(bid["price"]),
            bid_size=self._dec(bid["quantity"]),
            ask_price=self._dec(ask["price"]),
            ask_size=self._dec(ask["quantity"]),
        )

    

    async def fetch_ohlcv(
        self, symbol: str, interval: Timeframe, since: datetime, *, limit: int = 1000
    ) -> Sequence[OHLCV]:
        market_id = await self._market_id(symbol)
        payload = await self.http.get_json(
            f"{self.base_url}/v1/markets/id/{market_id}/trading-view-data",
            params={
                "interval": str(_INTERVALS_NS[interval]),
                "from": str(_to_ns(since)),
                "to": str(_to_ns(datetime.now(timezone.utc))),
            },
        )
      
        candles = (payload.get("data") or {}).get("data", [])
        out = [
            OHLCV(
                exchange=self.exchange,
                market_type=self.market_type,
                symbol=symbol,
                interval=interval,
                ts=_from_ns(c["time"]),
                open=self._dec(c.get("open", 0) or 0),
                high=self._dec(c.get("high", 0) or 0),
                low=self._dec(c.get("low", 0) or 0),
                close=self._dec(c.get("close", 0) or 0),
                volume=self._dec(c.get("volume", 0) or 0),
            )
            for c in candles or []
        ]
        out.sort(key=lambda b: b.ts)
        return out

  

    async def fetch_funding(
        self, symbol: str, since: datetime, *, limit: int = 1000, max_pages: int = 10
    ) -> Sequence[FundingRate]:
        market_id = await self._market_id(symbol)
        out: list[FundingRate] = []
        page = 1
        while page <= max_pages:
            payload = await self.http.get_json(
                f"{self.base_url}/v1/markets/id/{market_id}/funding-rate-history",
                params={
                    "start_time": str(_to_ns(since)),
                    "end_time": str(_to_ns(datetime.now(timezone.utc))),
                    "limit": str(limit),
                    "page": str(page),
                },
            )
            data = payload.get("data") or {}
            for r in data.get("records", []) or []:
                start_ns, end_ns = int(r["start_time"]), int(r["end_time"])
                hours = max(1, round((end_ns - start_ns) / (3600 * _NS)))
                out.append(
                    FundingRate(
                        exchange=self.exchange,
                        symbol=symbol,
                        ts=_from_ns(end_ns),           
                        rate=self._dec(r["funding_rate"]),
                        interval_hours=hours,
                    )
                )
            if not data.get("has_next_page"):
                break
            page += 1
        out.sort(key=lambda x: x.ts)
        return out

   

    async def _expected_funding(self) -> dict[str, dict]:
        """market_id -> the estimate for the next settlement, from the first
        update on the expected_funding_rate channel; empty if none arrives, so a
        settled rate is never passed off as the current one."""
        done = asyncio.get_running_loop().create_future()
        transport: WSTransport | None = None
        try:
            transport, _ = await asyncio.wait_for(
                ws_connect(lambda: _EstimateListener(done), self.ESTIMATES_URL),
                self.ESTIMATE_TIMEOUT,
            )
            return await asyncio.wait_for(done, self.ESTIMATE_TIMEOUT)
        except Exception as exc:
            log.warning("rise: no expected funding estimate (%r)", exc)
            return {}
        finally:
            if transport is not None:
                transport.disconnect()

    async def fetch_liquidity(
        self, symbols: Sequence[str]
    ) -> Sequence[LiquiditySnapshot]:
        markets = await self._market_map(refresh=True)
        estimates = await self._expected_funding()
        now = datetime.now(timezone.utc)
        wanted = list(symbols) if symbols else [
            name for name, m in markets.items() if self._is_live(m)
        ]
        out: list[LiquiditySnapshot] = []
        for symbol in wanted:
            m = markets.get(symbol)
            if m is None:
                continue
            interval_ns = int(m.get("funding_interval", 0) or 0)
            interval_hours = max(1, interval_ns // (3600 * _NS)) if interval_ns else 1
            estimate = estimates.get(str(m.get("market_id")))
            current_rate = estimate.get("estimated_rate") if estimate else None
            next_funding = (estimate or m).get("next_funding_time")
            out.append(
                LiquiditySnapshot(
                    exchange=self.exchange,
                    symbol=symbol,
                    ts=now,
                    open_interest=self._dec(m.get("open_interest", 0) or 0),
                    volume_24h=self._dec(m.get("quote_volume_24h", 0) or 0),
                    mark_price=self._dec(m.get("mark_price", 0) or 0),
                    index_price=self._dec(m["index_price"]),
                    current_funding_rate=(
                        self._dec(current_rate) if current_rate not in (None, "") else None
                    ),
                    funding_interval_hours=interval_hours,
                    next_funding_at=(
                        _from_ns(next_funding) if next_funding else None
                    ),
                )
            )
        return out

    async def fetch_venue_volume(self) -> dict:
        markets = await self._market_map(refresh=True)
        total = sum(
            Decimal(str(m.get("quote_volume_24h", 0) or 0)) for m in markets.values()
        )
        return {"spot": None, "perp": total}