"""QFEX: perpetual futures on traditional assets (equities, indices,
commodities, FX), https://docs.qfex.com/api-reference/rest/market-data."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta, timezone
from typing import Any, ClassVar

from core.enums import Exchange, MarketType, QuoteCurrency, Timeframe
from core.models import OHLCV, FundingRate, Listing, LiquiditySnapshot, TopOfBook
from data_collection.base import BaseExchangeScraper, UnsupportedCapability

_RESOLUTIONS: dict[Timeframe, str] = {
    Timeframe.M1: "1MIN", Timeframe.M5: "5MINS", Timeframe.M15: "15MINS",
    Timeframe.H1: "1HOUR", Timeframe.D1: "1DAY",
}
# The venue-volume window, as the nanosecond duration the endpoint expects.
_DAY_NS = 86_400 * 1_000_000_000


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class QfexScraper(BaseExchangeScraper):
    exchange: ClassVar[Exchange] = Exchange.QFEX
    base_url: ClassVar[str] = "https://api.qfex.com"
    market_type: ClassVar[MarketType] = MarketType.PERP
    # Prices are quoted in USD and margined in USDC, booked as USDC like Bullet's.
    quote_currency: ClassVar[QuoteCurrency] = QuoteCurrency.USDC
    rate_limit: ClassVar[tuple[int, int]] = (120, 10)
    # The band around the price that orders must fall in moves with it.
    MOVING: ClassVar[frozenset[str]] = frozenset(
        {"underlier_price", "price_change_24h", "min_price", "max_price"})

    # Every request pins a published contract, so a format change waits for a
    # deliberate upgrade: read https://docs.qfex.com/websocket/changelog first.
    API_VERSION: ClassVar[str] = "2026-10-30"
    # The funding history forward-fills gaps and stored settlements are never
    # rewritten, so a settlement counts once it is this old.
    SETTLED_AFTER: ClassVar[timedelta] = timedelta(minutes=5)

    async def _get(self, path: str, **params: str) -> Any:
        return await self.http.get_json(
            f"{self.base_url}{path}", params={**params, "api_version": self.API_VERSION}
        )

    async def fetch_ohlcv(
        self, symbol: str, interval: Timeframe, since: datetime
    ) -> Sequence[OHLCV]:
        resolution = _RESOLUTIONS.get(interval)
        if resolution is None:
            raise UnsupportedCapability(self.exchange, f"fetch_ohlcv at {interval}")
        payload = await self._get(
            f"/candles/{symbol}", resolution=resolution,
            fromISO=_iso(since), toISO=_iso(datetime.now(timezone.utc)),
        )
        bars = [
            self._bar(symbol, interval, datetime.fromisoformat(c["startedAt"]),
                      c["open"], c["high"], c["low"], c["close"], c["baseTokenVolume"])
            for c in payload.get("candles") or []
        ]
        bars.sort(key=lambda bar: bar.ts)
        return bars

    async def fetch_funding(
        self, symbol: str, since: datetime
    ) -> Sequence[FundingRate]:
        """Settled hourly funding. Rates are fractions per settlement, stored
        as published (the trading page shows the same live rate); outside a
        market's trading hours they are zero."""
        now = datetime.now(timezone.utc)
        payload = await self._get(
            f"/funding/{symbol}", intervalMinutes="60",
            fromISO=_iso(since), toISO=_iso(now),
        )
        out: list[FundingRate] = []
        for row in payload.get("data") or []:
            hours, rest = divmod(int(row["intervalMinutes"]), 60)
            if row.get("rate") is None or rest or not hours:
                continue
            # Despite its name, windowStart is when the rate was paid, for the
            # hour before: stocks' 01:00 UTC row is zero after Sunday's 20:00 ET
            # open, and Friday's last funded hour pays in the 00:00 UTC row.
            settled_at = datetime.fromisoformat(row["windowStart"])
            if settled_at > now - self.SETTLED_AFTER:
                continue
            out.append(self._funding(symbol, settled_at, row["rate"], hours))
        return out

    async def fetch_liquidity(
        self, symbols: Sequence[str]
    ) -> Sequence[LiquiditySnapshot]:
        payload = await self._get("/md/contracts")
        contracts = {c["ticker_id"]: c for c in payload.get("data") or []}
        now = datetime.now(timezone.utc)
        next_hour = now.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
        out: list[LiquiditySnapshot] = []
        for symbol in symbols:
            contract = contracts.get(symbol)
            # Markets quoted in KRW, JPY and the like would put local-currency
            # volume beside USD volume everywhere else.
            if contract is None or contract["target_currency"] != "USD":
                continue
            with self._if_readable(symbol):
                hours, rest = divmod(int(contract["funding_interval_minutes"]), 60)
                whole_hours = hours > 0 and not rest
                index = self._dec(contract["index_price"])
                out.append(self._snapshot(
                    symbol, now,
                    open_interest=contract["open_interest"], volume=contract["target_volume"],
                    # The REST API publishes no mark price, and QFEX values open
                    # interest at the index (open_interest_usd = OI × index).
                    mark=index, index=index,
                    # The predicted rate for the settlement ending the current window.
                    rate=self._dec(contract["next_funding_rate"]) if whole_hours else None,
                    hours=hours if whole_hours else None,
                    next_funding=next_hour if hours == 1 and not rest else None,
                ))
        return out

    async def fetch_rules(self) -> Mapping[str, Any]:
        """refdata, with each market's standard fees and leverage tiers and the
        hours it charges funding."""
        markets, tiers, hours = [
            {row["symbol"]: row for row in (await self._get(path))["data"]}
            for path in ("/refdata", "/leverage", "/funding-schedules")
        ]
        fees = (await self._get("/fees"))["fees"]
        return {
            symbol: {**self._fixed(market), "fees": fees.get(symbol), "leverage": tiers.get(symbol),
                     "funding": hours.get(symbol)}
            for symbol, market in markets.items()
        }

    async def fetch_book(self, symbol: str) -> dict[str, list[tuple[Any, Any]]]:
        """The order book's best 20 levels a side, which is all REST shows, as
        (price, size) under "bid" and "ask". Emptied levels come with no size."""
        book = await self._get(f"/md/orderbook/{symbol}")
        return {side: [(price, size) for price, size in book.get(f"{side}s") or []] for side in ("bid", "ask")}

    async def fetch_bbo(self, symbol: str) -> TopOfBook:
        # The book is always the full depth and lists emptied levels as zero size.
        book = await self._get(f"/md/orderbook/{symbol}")
        bids, asks = ([(p, q) for p, q in book.get(side) or [] if self._dec(q) > 0]
                      for side in ("bids", "asks"))
        return self._top_of_book(symbol, bids, asks, self._from_ms(book["timestamp"]))

    async def fetch_venue_volume(self) -> dict:
        """The last complete UTC day's volume across every QFEX market."""
        now = datetime.now(timezone.utc)
        today = now.replace(hour=0, minute=0, second=0, microsecond=0)
        payload = await self._get(
            "/defillama/metrics", interval=str(_DAY_NS),
            fromISO=_iso(today - timedelta(days=2)), toISO=_iso(now),
        )
        days = [
            row for row in payload.get("data") or []
            if datetime.fromisoformat(row["windowStart"]) + timedelta(days=1) <= now
        ]
        if not days:
            raise RuntimeError("qfex returned no complete day of volume")
        latest = max(days, key=lambda row: datetime.fromisoformat(row["windowStart"]))
        return {"spot": None, "perp": self._dec(latest["dailyVolumeUSD"])}

    async def fetch_markets(self) -> Sequence[Listing]:
        """USD-quoted markets QFEX has active. INACTIVE (suspended, in
        practice untraded for months and absent from /md/contracts) and
        DELISTED symbols are left out; QFEX has no pre-launch status."""
        payload = await self._get("/refdata")
        return [
            Listing(symbol=row["symbol"], base=row["base_asset"].upper())
            for row in payload.get("data") or []
            if row["status"] == "ACTIVE" and row["quote_asset"] == "USD"
        ]
