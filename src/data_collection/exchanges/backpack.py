"""Backpack: perpetual futures on crypto and US stocks, https://docs.backpack.exchange.
Public market data needs no auth."""

from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import Mapping, Sequence
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, ClassVar

from core.enums import Exchange, MarketType, QuoteCurrency, Timeframe
from core.models import OHLCV, FundingRate, Listing, LiquiditySnapshot, TopOfBook
from data_collection.base import BaseExchangeScraper

# A candle request may span just under 2,000 bars (HTTP 400 past it), so longer
# ranges are paged.
_MAX_CANDLES = 1500
_FUNDING_PAGE = 1000


def _utc(value: str) -> datetime:
    """Backpack writes UTC times without an offset."""
    return datetime.fromisoformat(value).replace(tzinfo=timezone.utc)


class BackpackScraper(BaseExchangeScraper):
    exchange: ClassVar[Exchange] = Exchange.BACKPACK
    base_url: ClassVar[str] = "https://api.backpack.exchange"
    market_type: ClassVar[MarketType] = MarketType.PERP
    quote_currency: ClassVar[QuoteCurrency] = QuoteCurrency.USDC
    # Of the 2,000 requests a minute an IP address gets.
    rate_limit: ClassVar[tuple[int, int]] = (300, 20)

    async def _get(self, path: str, **params: str) -> Any:
        return await self.http.get_json(f"{self.base_url}/api/v1{path}", params=params or None)

    @staticmethod
    def _funding_hours(market: dict) -> int:
        return int(market["fundingInterval"]) // 3_600_000

    async def fetch_ohlcv(
        self, symbol: str, interval: Timeframe, since: datetime
    ) -> Sequence[OHLCV]:
        now = datetime.now(timezone.utc)
        bars: dict[datetime, OHLCV] = {}
        start = since
        while start < now:
            end = min(start + timedelta(seconds=interval.seconds * _MAX_CANDLES), now)
            rows = await self._get(
                "/klines", symbol=symbol, interval=interval.value,
                startTime=str(int(start.timestamp())), endTime=str(int(end.timestamp())),
            )
            for row in rows:
                # Prices are null before a market's first trade.
                if row["close"] is None:
                    continue
                ts = _utc(row["start"])
                bars[ts] = self._bar(symbol, interval, ts, row["open"], row["high"],
                                     row["low"], row["close"], row["volume"])
            start = end
        return [bars[ts] for ts in sorted(bars)]

    async def fetch_funding(
        self, symbol: str, since: datetime
    ) -> Sequence[FundingRate]:
        """Settled funding as the fraction each interval charged, newest first
        in the venue's answer. Its first row is the interval still running,
        whose rate can yet change, so only rows already ended are kept."""
        now = datetime.now(timezone.utc)
        hours = self._funding_hours(await self._get("/market", symbol=symbol))
        limit = min(_FUNDING_PAGE, max(0, int((now - since) / timedelta(hours=hours))) + 2)
        out: list[FundingRate] = []
        offset = 0
        while True:
            rows = await self._get("/fundingRates", symbol=symbol, limit=str(limit), offset=str(offset))
            ends = [_utc(row["intervalEndTimestamp"]) for row in rows]
            out += [self._funding(symbol, end, row["fundingRate"], hours)
                    for end, row in zip(ends, rows) if since <= end <= now]
            if len(rows) < limit or ends[-1] <= since:
                return out[::-1]
            offset += limit

    async def fetch_liquidity(
        self, symbols: Sequence[str]
    ) -> Sequence[LiquiditySnapshot]:
        """Four calls, each answering for every market."""
        markets, marks, interest, tickers = (
            {row["symbol"]: row for row in rows} for rows in await asyncio.gather(
                self._get("/markets"), self._get("/markPrices"),
                self._get("/openInterest"), self._get("/tickers"),
            )
        )
        now = datetime.now(timezone.utc)
        out: list[LiquiditySnapshot] = []
        for symbol in symbols:
            market, mark, open_interest = markets.get(symbol), marks.get(symbol), interest.get(symbol)
            if market is None or mark is None or open_interest is None:
                continue
            with self._if_readable(symbol):
                out.append(self._snapshot(
                    symbol, now,
                    open_interest=open_interest["openInterest"],
                    # A market without a trade in 24 hours has no ticker.
                    volume=tickers.get(symbol, {}).get("quoteVolume") or 0,
                    mark=mark["markPrice"], index=self._dec(mark["indexPrice"]),
                    rate=mark["fundingRate"], hours=self._funding_hours(market),
                    next_funding=self._from_ms(mark["nextFundingTimestamp"]),
                ))
        return out

    async def fetch_rules(self) -> Mapping[str, Any]:
        return {m["symbol"]: m for m in await self._get("/markets") if m["marketType"] == "PERP"}

    async def fetch_bbo(self, symbol: str) -> TopOfBook:
        book = await self._get("/depth", symbol=symbol, limit="5")
        return self._top_of_book(symbol, book["bids"], book["asks"],
                                 datetime.fromtimestamp(int(book["timestamp"]) / 1e6, tz=timezone.utc))

    async def fetch_venue_volume(self) -> dict:
        """24h volume across every market; Backpack quotes them all in USDC."""
        volume = {"spot": Decimal(0), "perp": Decimal(0)}
        for row in await self._get("/tickers"):
            volume["perp" if row["symbol"].endswith("_PERP") else "spot"] += self._dec(row["quoteVolume"])
        return volume

    async def fetch_markets(self) -> Sequence[Listing]:
        """Every perpetual shown on the exchange and not closed. US stocks carry
        their country as a suffix ("NVDA.US"), which the underlying drops."""
        return [
            Listing(symbol=m["symbol"], base=m["baseSymbol"].removesuffix(".US").upper())
            for m in await self._get("/markets")
            if m["marketType"] == "PERP" and m["visible"] and m["orderBookState"] != "Closed"
        ]

    async def fetch_dividends(self) -> tuple[list[str], dict[tuple[str, date], Decimal]]:
        """The US stocks and funds in Backpack's calendar, and what each pays a share,
        in dollars, by its ex-date: from 45 days ago to 90 ahead, where two or more of
        its sources agree. It lists stock splits too, which pay nothing."""
        stocks = [security["asset"].removesuffix(".US") for security in await self._get("/securities")]
        sizes: dict[tuple[str, date], Decimal] = defaultdict(Decimal)
        for action in await self._get("/stocks/corporateActions"):
            if "cashPerShare" in action:
                stock = action["symbol"].removesuffix(".US")
                sizes[stock, date.fromisoformat(action["exDate"])] += self._dec(action["cashPerShare"])
        return stocks, dict(sizes)
