from __future__ import annotations

import time
from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any, ClassVar

from core.enums import Exchange, MarketType, QuoteCurrency, Timeframe
from core.models import FundingRate, LiquiditySnapshot, Listing, OHLCV, TopOfBook
from data_collection.base import BaseExchangeScraper, Capability


_QUOTES: tuple[str, ...] = (
    "USDT", "USDC", "FDUSD", "TUSD", "BUSD", "DAI", "USD",
    "BTC", "ETH", "BNB", "EUR", "TRY", "GBP",
)

def to_canonical(native: str) -> str:
    """'BTCUSDT' -> 'BTC/USDT', on Binance and Bybit alike."""
    native = native.upper()
    for quote in _QUOTES:
        if native.endswith(quote) and len(native) > len(quote):
            return f"{native[: -len(quote)]}/{quote}"
    return native            


class BinanceSpotScraper(BaseExchangeScraper):
    exchange: ClassVar[Exchange] = Exchange.BINANCE
    base_url: ClassVar[str] = "https://api.binance.com"
    market_type: ClassVar[MarketType] = MarketType.SPOT
    quote_currency: ClassVar[QuoteCurrency] = QuoteCurrency.USDT
    capabilities: ClassVar[frozenset[Capability]] = frozenset(
        {Capability.OHLCV, Capability.VENUE_VOLUME, Capability.BBO, Capability.MARKETS}
    )
    rate_limit: ClassVar[tuple[int, int]] = (6000, 120)
    _klines_path: ClassVar[str] = "/api/v3/klines"
    _ticker24h_path: ClassVar[str] = "/api/v3/ticker/24hr"
    _ticker24h_weight: ClassVar[int] = 80       
    _book_ticker_path: ClassVar[str] = "/api/v3/ticker/bookTicker"
    _exchange_info_path: ClassVar[str] = "/api/v3/exchangeInfo"
    _exchange_info_weight: ClassVar[int] = 20
    # PRE_TRADING is a pair announced but not yet open; HALT a temporary
    # suspension. BREAK is how Binance keeps delisted pairs in exchangeInfo
    # (hundreds of long-gone USDT pairs sit there), so it does not count.
    _listed_statuses: ClassVar[frozenset[str]] = frozenset(
        {"TRADING", "PRE_TRADING", "HALT"}
    )

    def to_symbol(self, native: str) -> str:
        return to_canonical(native)

    def to_native(self, symbol: str) -> str:
        return symbol.replace("/", "").upper()

    def _is_listed_market(self, info: dict) -> bool:
        return (
            info.get("quoteAsset") == self.quote_currency.value
            and info.get("status") in self._listed_statuses
        )

    async def fetch_markets(self) -> Sequence[Listing]:
        info = await self.http.get_json(
            f"{self.base_url}{self._exchange_info_path}",
            weight=self._exchange_info_weight,
        )
        return [
            Listing(symbol=self.to_symbol(s["symbol"]), base=s["baseAsset"].upper())
            for s in info["symbols"]
            if self._is_listed_market(s)
        ]

    async def fetch_bbo(self, symbol: str) -> TopOfBook:
        native = self.to_native(symbol)
        row = await self.http.get_json(
            f"{self.base_url}{self._book_ticker_path}", params={"symbol": native}
        )
        return self._top_of_book(
            self.to_symbol(native),
            [(row["bidPrice"], row["bidQty"])], [(row["askPrice"], row["askQty"])],
        )

    @staticmethod
    def _klines_weight(limit: int) -> int:
        return 2

    async def fetch_ohlcv(
        self, symbol: str, interval: Timeframe, since: datetime
    ) -> Sequence[OHLCV]:
        native = self.to_native(symbol)
        limit = self._bars_since(since, interval, 1000)
        rows = await self.http.get_json(
            f"{self.base_url}{self._klines_path}",
            params={
                "symbol": native,
                "interval": interval.value,
                "startTime": str(self._to_ms(since)),
                "limit": str(limit),
            },
            weight=self._klines_weight(limit),
        )
        canonical = self.to_symbol(native)
        return [self._bar(canonical, interval, self._from_ms(r[0]), *r[1:6]) for r in rows]

    async def fetch_venue_volume(self) -> dict:
        rows = await self.http.get_json(
            f"{self.base_url}{self._ticker24h_path}", weight=self._ticker24h_weight
        )
        total = sum(self._dec(r["quoteVolume"]) for r in rows) if rows else None
        return {"spot": None, "perp": None, self.market_type.value: total}


class BinanceFuturesScraper(BinanceSpotScraper):

    base_url: ClassVar[str] = "https://fapi.binance.com"
    market_type: ClassVar[MarketType] = MarketType.PERP
    capabilities: ClassVar[frozenset[Capability]] = frozenset(Capability)
    rate_limit: ClassVar[tuple[int, int]] = (2400, 60)
    _klines_path: ClassVar[str] = "/fapi/v1/klines"
    _ticker24h_path: ClassVar[str] = "/fapi/v1/ticker/24hr"
    _ticker24h_weight: ClassVar[int] = 40         
    _book_ticker_path: ClassVar[str] = "/fapi/v1/ticker/bookTicker"
    _exchange_info_path: ClassVar[str] = "/fapi/v1/exchangeInfo"
    _exchange_info_weight: ClassVar[int] = 1
    # Stock/commodity perps are their own contract type; dated futures
    # (CURRENT_QUARTER, NEXT_QUARTER) are not perps.
    _perp_contract_types: ClassVar[frozenset[str]] = frozenset(
        {"PERPETUAL", "TRADIFI_PERPETUAL"}
    )
    # PENDING_TRADING is pre-launch; SETTLING, CLOSE and the delivery
    # statuses are delisted or winding down.
    _listed_statuses: ClassVar[frozenset[str]] = frozenset(
        {"TRADING", "PENDING_TRADING"}
    )

    @staticmethod
    def _klines_weight(limit: int) -> int:
        # Futures klines are charged by the limit asked for, not the bars returned.
        return 1 if limit < 100 else 2 if limit < 500 else 5

    def _is_listed_market(self, info: dict) -> bool:
        return (
            info.get("contractType") in self._perp_contract_types
            and super()._is_listed_market(info)
        )

    # Read again for each round of snapshots: Binance moves a market that runs hot
    # to hourly payments within the day, and back.
    _INTERVALS_TTL: ClassVar[float] = 240.0
    _funding_intervals: dict[str, int] | None = None
    _intervals_at: float = 0.0

    async def _funding_interval(self, native: str) -> int:
        if self._funding_intervals is None or time.monotonic() - self._intervals_at > self._INTERVALS_TTL:
            info = await self.http.get_json(f"{self.base_url}/fapi/v1/fundingInfo")
            self._funding_intervals = {
                i["symbol"]: int(i["fundingIntervalHours"]) for i in info
            }
            self._intervals_at = time.monotonic()
        return self._funding_intervals.get(native, 8)

    async def fetch_funding(
        self, symbol: str, since: datetime
    ) -> Sequence[FundingRate]:
        native = self.to_native(symbol)
        rows = await self.http.get_json(
            f"{self.base_url}/fapi/v1/fundingRate",
            params={
                "symbol": native,
                "startTime": str(self._to_ms(since)),
                "limit": "1000",
            },
        )
        return self._payments(self.to_symbol(native), [(self._from_ms(r["fundingTime"]), r["fundingRate"]) for r in rows],
                              await self._funding_interval(native))

    async def _reading(self, native: str, ts: datetime, mark: dict, volume, open_interest) -> LiquiditySnapshot:
        next_funding = mark.get("nextFundingTime")
        return self._snapshot(
            self.to_symbol(native), ts,
            open_interest=open_interest, volume=volume,
            mark=mark["markPrice"], index=self._dec(mark["indexPrice"]),
            rate=mark.get("lastFundingRate"), hours=await self._funding_interval(native),
            next_funding=self._from_ms(int(next_funding)) if next_funding else None,
        )

    async def fetch_liquidity(
        self, symbols: Sequence[str]
    ) -> Sequence[LiquiditySnapshot]:
        out: list[LiquiditySnapshot] = []
        now = datetime.now(timezone.utc)
        for symbol in symbols:
            native = self.to_native(symbol)
            oi, tick, mark = [
                await self.http.get_json(f"{self.base_url}/fapi/v1/{path}", params={"symbol": native})
                for path in ("openInterest", "ticker/24hr", "premiumIndex")
            ]
            out.append(await self._reading(native, now, mark, tick["quoteVolume"], oi["openInterest"]))
        return out

    async def fetch_liquidity_all(self) -> Sequence[LiquiditySnapshot]:
        """Without open interest, which takes a request a market here. Binance
        archives that itself, for anyone: data.binance.vision, `metrics`."""
        listed = [self.to_native(market.symbol) for market in await self.fetch_markets()]
        marks, ticks = [
            {row["symbol"]: row for row in await self.http.get_json(
                f"{self.base_url}/fapi/v1/{path}", weight=weight)}
            for path, weight in (("premiumIndex", 10), ("ticker/24hr", self._ticker24h_weight))
        ]
        now = datetime.now(timezone.utc)
        out: list[LiquiditySnapshot] = []
        for native in listed:
            with self._if_readable(native):
                reading = await self._reading(native, now, marks[native], ticks[native]["quoteVolume"], 0)
                out.append(replace(reading, open_interest=None))
        return out

    async def fetch_rules(self) -> Mapping[str, Any]:
        """exchangeInfo, with each market's funding cap, floor and interval. Its
        leverage brackets need an API key, so they are not here."""
        info, funding = [
            await self.http.get_json(f"{self.base_url}{path}")
            for path in (self._exchange_info_path, "/fapi/v1/fundingInfo")
        ]
        terms = {row["symbol"]: row for row in funding}
        return {
            self.to_symbol(market["symbol"]): {**market, "funding": terms.get(market["symbol"])}
            for market in info["symbols"]
            if market["contractType"] in self._perp_contract_types
            and market["quoteAsset"] == self.quote_currency.value
        }
