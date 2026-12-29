from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from typing import Any, ClassVar

from core.enums import Exchange, MarketType, QuoteCurrency, Timeframe
from core.models import OHLCV, FundingRate, Listing, LiquiditySnapshot, TopOfBook
from data_collection.base import BaseExchangeScraper, Capability

_FUNDING_INTERVAL_HOURS = 1


class BulkScraper(BaseExchangeScraper):
    exchange: ClassVar[Exchange] = Exchange.BULK
    base_url: ClassVar[str] = "https://mainnet-api1.bulk.trade/api/v1"
    market_type: ClassVar[MarketType] = MarketType.PERP    
    quote_currency: ClassVar[QuoteCurrency] = QuoteCurrency.USDC
    capabilities: ClassVar[frozenset[Capability]] = frozenset(Capability) - {Capability.VENUE_VOLUME}
    rate_limit: ClassVar[tuple[int, int]] = (300, 20)

    async def fetch_ohlcv(
        self, symbol: str, interval: Timeframe, since: datetime
    ) -> Sequence[OHLCV]:
        rows = await self.http.get_json(
            f"{self.base_url}/klines",
            params={
                "symbol": symbol,
                "interval": interval.value,
                "startTime": str(self._to_ms(since)),
                "endTime": str(self._to_ms(datetime.now(timezone.utc))),
            },
        )
        by_open_time: dict[int, dict] = {}
        for candle in rows:
            open_time = int(candle["t"])
            current = by_open_time.get(open_time)
            if current is None or int(candle["n"]) > int(current["n"]):
                by_open_time[open_time] = candle

        return [
            self._bar(symbol, interval, self._from_ms(open_time),
                      c["o"], c["h"], c["l"], c["c"], c.get("v", 0))
            for open_time, c in sorted(by_open_time.items())
        ]

    async def fetch_funding(
        self, symbol: str, since: datetime
    ) -> Sequence[FundingRate]:
        tick = await self.http.get_json(f"{self.base_url}/ticker/{symbol}")
        rate = tick.get("fundingRate")
        if rate is None:
            return []
        now = datetime.now(timezone.utc).replace(microsecond=0)
        return [self._funding(symbol, now, rate, _FUNDING_INTERVAL_HOURS)]

    async def fetch_bbo(self, symbol: str) -> TopOfBook:
        book = await self.http.get_json(
            f"{self.base_url}/l2book", params={"type": "l2book", "coin": symbol, "nlevels": "1"})
        bids, asks = ([(level["px"], level["sz"]) for level in side] for side in book["levels"])
        return self._top_of_book(symbol, bids, asks)

    async def fetch_book(self, symbol: str) -> dict[str, list[tuple[Any, Any]]]:
        """The order book, up to 1,000 levels a side, as (price, size) under
        "bid" and "ask"."""
        book = await self.http.get_json(
            f"{self.base_url}/l2book", params={"type": "l2book", "coin": symbol, "nlevels": "1000"})
        bids, asks = ([(level["px"], level["sz"]) for level in side] for side in book["levels"])
        return {"bid": bids, "ask": asks}

    async def fetch_liquidity(
        self, symbols: Sequence[str]
    ) -> Sequence[LiquiditySnapshot]:
        now = datetime.now(timezone.utc)
        out: list[LiquiditySnapshot] = []
        for symbol in symbols:
            tick = await self.http.get_json(f"{self.base_url}/ticker/{symbol}")
            with self._if_readable(symbol):
                out.append(self._snapshot(
                    symbol, now,
                    open_interest=tick.get("openInterest", 0), volume=tick.get("quoteVolume", 0),
                    mark=tick.get("markPrice", 0), index=self._dec(tick["oraclePrice"]),
                    rate=tick.get("fundingRate"), hours=_FUNDING_INTERVAL_HOURS,
                ))
        return out

    async def fetch_rules(self) -> Mapping[str, Any]:
        """exchangeInfo; '' holds the fee tiers, overrides for single markets
        among them. Its margin surfaces are not here: 844 KB a market."""
        markets, fees = [await self.http.get_json(f"{self.base_url}/{path}") for path in ("exchangeInfo", "feeState")]
        return {**{m["symbol"]: m for m in markets}, "": {"fees": fees["scopes"]}}

    async def fetch_markets(self) -> Sequence[Listing]:
        """USD markets open for trading. CLOSED markets are shut for good and
        SUSPENDED ones halted; BULK trades every market around the clock."""
        rows = await self.http.get_json(f"{self.base_url}/exchangeInfo")
        return [
            Listing(symbol=m["symbol"], base=m["baseAsset"].upper())
            for m in rows
            if m.get("status") == "TRADING" and m.get("quoteAsset") == "USD"
        ]
