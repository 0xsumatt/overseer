from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import datetime, timezone
from typing import Any, ClassVar

from core.enums import Exchange, MarketType, QuoteCurrency, Timeframe
from core.models import FundingRate, Listing, LiquiditySnapshot, OHLCV, TopOfBook
from data_collection.base import BaseExchangeScraper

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


class ExtendedScraper(BaseExchangeScraper):
    exchange: ClassVar[Exchange] = Exchange.EXTENDED
    base_url: ClassVar[str] = "https://api.starknet.extended.exchange"
    market_type: ClassVar[MarketType] = MarketType.PERP 
    quote_currency: ClassVar[QuoteCurrency] = QuoteCurrency.USDC
    rate_limit: ClassVar[tuple[int, int]] = (600, 60)

    async def _get(self, path: str, **params: str) -> Any:
        return _unwrap(await self.http.get_json(
            f"{self.base_url}/api/v1/info{path}", params=params or None))

    @classmethod
    def market_type_for(cls, symbol: str) -> MarketType:
        return MarketType.SPOT if symbol.upper().endswith("SPOT") else MarketType.PERP

    async def fetch_bbo(self, symbol: str) -> TopOfBook:
        book = await self._get(f"/markets/{symbol}/orderbook")
        bids, asks = ([(row["price"], row["qty"]) for row in book.get(side) or []]
                      for side in ("bid", "ask"))
        return self._top_of_book(symbol, bids, asks)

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

    async def fetch_liquidity(
        self, symbols: Sequence[str]
    ) -> Sequence[LiquiditySnapshot]:
        rows = await self._get("/markets?" + "&".join(f"market={s}" for s in symbols))
        now = datetime.now(timezone.utc)
        out: list[LiquiditySnapshot] = []
        for m in rows:
            if m["name"] not in symbols or m.get("type") != "PERPETUAL":
                continue
            stats = m.get("marketStats", {})
            next_funding = stats.get("nextFundingRate")
            out.append(self._snapshot(
                m["name"], now,
                open_interest=stats.get("openInterestBase", 0), volume=stats.get("dailyVolume", 0),
                mark=stats.get("markPrice", 0), index=self._dec(stats["indexPrice"]),
                rate=stats.get("fundingRate"), hours=1,
                next_funding=self._from_epoch(int(next_funding)) if next_funding else None,
            ))
        return out

    async def fetch_venue_volume(self) -> dict:
        perp = spot = 0
        for m in await self._get("/markets"):
            v = self._dec(m.get("marketStats", {}).get("dailyVolume", 0))
            if m.get("type") == "PERPETUAL":
                perp += v
            else:
                spot += v
        return {"spot": spot or None, "perp": perp or None}

    async def fetch_markets(self) -> Sequence[Listing]:
        """Perpetuals, USD-collateralised, active or pre-listed. The base is
        the venue's asset name without its session suffix (AAPL_24_5 -> AAPL)."""
        out: list[Listing] = []
        for m in await self._get("/markets"):
            if (
                m.get("type") != "PERPETUAL"
                or m.get("status") not in _LISTED_STATUSES
                or m.get("collateralAssetName") != "USD"
            ):
                continue
            asset = m.get("assetName") or m["name"].rsplit("-", 1)[0]
            out.append(Listing(symbol=m["name"], base=_SESSION_SUFFIX.sub("", asset).upper()))
        return out
