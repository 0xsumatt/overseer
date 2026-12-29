from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from typing import Any, ClassVar

from core.enums import Exchange, MarketType, QuoteCurrency, Timeframe
from core.models import FundingRate, LiquiditySnapshot, Listing, OHLCV, TopOfBook
from data_collection.base import BaseExchangeScraper, Capability
from data_collection.exchanges.binance import to_canonical

_INTERVALS: dict[Timeframe, str] = {
    Timeframe.M1: "1", Timeframe.M3: "3", Timeframe.M5: "5",
    Timeframe.M15: "15", Timeframe.M30: "30", Timeframe.H1: "60",
    Timeframe.H2: "120", Timeframe.H4: "240", Timeframe.H8: "480",
    Timeframe.H12: "720", Timeframe.D1: "D",
}
_MAX_LOOKBACK_MS = 60 * 86_400_000


def _window_ms(since: datetime) -> tuple[int, int]:
    end_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    start_ms = max(int(since.timestamp() * 1000), end_ms - _MAX_LOOKBACK_MS)
    if start_ms >= end_ms:
        start_ms = end_ms - 60_000           
    return start_ms, end_ms


# Bybit answers a request over its per-second API limit with HTTP 200 and
# retCode 10006 (10018 for its IP variant). That throttle clears within a
# second or two, unlike the ten-minute ban for passing 600 requests in 5 s
# (HTTP 403 "access too frequent"), so a throttled request waits and retries.
_THROTTLED = frozenset({10006, 10018})
_THROTTLE_RETRIES = 2
_THROTTLE_WAIT_SECONDS = 1.0


class BybitSpotScraper(BaseExchangeScraper):
    exchange: ClassVar[Exchange] = Exchange.BYBIT
    base_url: ClassVar[str] = "https://api.bybit.com"
    market_type: ClassVar[MarketType] = MarketType.SPOT
    category: ClassVar[str] = "spot"
    quote_currency: ClassVar[QuoteCurrency] = QuoteCurrency.USDT
    capabilities: ClassVar[frozenset[Capability]] = frozenset(
        {Capability.OHLCV, Capability.VENUE_VOLUME, Capability.BBO, Capability.MARKETS}
    )
    rate_limit: ClassVar[tuple[int, int]] = (300, 10)
    # instruments-info lists only Trading markets unless asked for one other
    # status; spot ignores the filter, linear keeps pre-launch markets apart.
    _market_status_queries: ClassVar[tuple[str | None, ...]] = (None,)
    _listed_statuses: ClassVar[frozenset[str]] = frozenset({"Trading", "PreLaunch"})

    async def _get(self, path: str, params: dict[str, str]) -> Any:
        """`result` of a public GET. While a throttled request waits to retry,
        the client's other Bybit requests wait too."""
        for attempt in range(_THROTTLE_RETRIES + 1):
            payload = await self.http.get_json(f"{self.base_url}{path}", params=params)
            code = payload.get("retCode")
            if code == 0:
                return payload["result"]
            if code not in _THROTTLED:
                raise RuntimeError(f"bybit error {code}: {payload.get('retMsg')}")
            if attempt < _THROTTLE_RETRIES:
                self.http.pause(_THROTTLE_WAIT_SECONDS * (attempt + 1))
        raise RuntimeError(f"bybit error {code}: {payload.get('retMsg')} "
                           f"(still throttled after {_THROTTLE_RETRIES} retries)")

    def to_symbol(self, native: str) -> str:
        return to_canonical(native)

    def to_native(self, symbol: str) -> str:
        return symbol.replace("/", "").upper()

    async def fetch_bbo(self, symbol: str) -> TopOfBook:
        native = self.to_native(symbol)
        rows = (await self._get(
            "/v5/market/tickers", {"category": self.category, "symbol": native}
        ))["list"]
        if not rows:
            raise RuntimeError(f"bybit returned no BBO for {native}")
        row = rows[0]
        return self._top_of_book(
            self.to_symbol(native),
            [(row["bid1Price"], row["bid1Size"])], [(row["ask1Price"], row["ask1Size"])],
        )

    async def fetch_ohlcv(
        self, symbol: str, interval: Timeframe, since: datetime
    ) -> Sequence[OHLCV]:
        native = self.to_native(symbol)
        start_ms, end_ms = _window_ms(since)
        rows = (await self._get(
            "/v5/market/kline",
            {
                "category": self.category,
                "symbol": native,
                "interval": _INTERVALS[interval],
                "start": str(start_ms),
                "end": str(end_ms),
                "limit": "1000",
            },
        ))["list"]
        canonical = self.to_symbol(native)
        # Newest first from Bybit.
        return [self._bar(canonical, interval, self._from_ms(int(r[0])), *r[1:6])
                for r in reversed(rows)]

    async def fetch_venue_volume(self) -> dict:
        items = (await self._get("/v5/market/tickers", {"category": self.category}))["list"]
        total = sum(self._dec(t["turnover24h"]) for t in items) if items else None
        return {"spot": None, "perp": None, self.market_type.value: total}

    async def _pages(self, path: str, params: dict[str, str]) -> list[dict]:
        rows: list[dict] = []
        while True:
            result = await self._get(path, params)
            rows.extend(result["list"])
            cursor = result.get("nextPageCursor")
            if not cursor:
                return rows
            params = {**params, "cursor": cursor}

    async def _instruments(self, status: str | None) -> list[dict]:
        params = {"category": self.category, "limit": "1000"}
        if status is not None:
            params["status"] = status
        return await self._pages("/v5/market/instruments-info", params)

    def _is_listed_market(self, info: dict) -> bool:
        return (
            info.get("quoteCoin") == self.quote_currency.value
            and info.get("status") in self._listed_statuses
        )

    async def fetch_markets(self) -> Sequence[Listing]:
        out: list[Listing] = []
        for status in self._market_status_queries:
            out.extend(
                Listing(symbol=self.to_symbol(i["symbol"]), base=i["baseCoin"].upper())
                for i in await self._instruments(status)
                if self._is_listed_market(i)
            )
        return out


class BybitPerpScraper(BybitSpotScraper):
   

    market_type: ClassVar[MarketType] = MarketType.PERP
    category: ClassVar[str] = "linear"
    _market_status_queries: ClassVar[tuple[str | None, ...]] = (None, "PreLaunch")
    capabilities: ClassVar[frozenset[Capability]] = frozenset(Capability)

    def _is_listed_market(self, info: dict) -> bool:
        # LinearFutures are dated; USDC perps fail the quote check.
        return (
            info.get("contractType") == "LinearPerpetual"
            and super()._is_listed_market(info)
        )

    _funding_intervals: dict[str, int] | None = None   

    async def _funding_interval(self, native: str) -> int:
        if self._funding_intervals is None:
            self._funding_intervals = {}
        if native not in self._funding_intervals:
            items = (await self._get(
                "/v5/market/instruments-info", {"category": "linear", "symbol": native}
            ))["list"]
            minutes = int(items[0]["fundingInterval"]) if items else 480
            self._funding_intervals[native] = max(1, minutes // 60)
        return self._funding_intervals[native]

    async def fetch_funding(
        self, symbol: str, since: datetime
    ) -> Sequence[FundingRate]:
        native = self.to_native(symbol)
        start_ms, end_ms = _window_ms(since)
        rows = (await self._get(
            "/v5/market/funding/history",
            {
                "category": "linear",
                "symbol": native,
                "startTime": str(start_ms),
                "endTime": str(end_ms),
                "limit": "200",
            },
        ))["list"]
        return self._payments(
            self.to_symbol(native),
            [(self._from_ms(int(r["fundingRateTimestamp"])), r["fundingRate"]) for r in reversed(rows)],
            await self._funding_interval(native))

    async def _reading(self, ts: datetime, t: dict) -> LiquiditySnapshot:
        next_funding = t.get("nextFundingTime")
        return self._snapshot(
            self.to_symbol(t["symbol"]), ts,
            open_interest=t["openInterest"], volume=t["turnover24h"],
            mark=t["markPrice"], index=self._dec(t["indexPrice"]), rate=t.get("fundingRate"),
            hours=int(t.get("fundingIntervalHour") or await self._funding_interval(t["symbol"])),
            next_funding=self._from_ms(int(next_funding)) if next_funding else None,
        )

    async def fetch_liquidity(
        self, symbols: Sequence[str]
    ) -> Sequence[LiquiditySnapshot]:
        now = datetime.now(timezone.utc)
        out: list[LiquiditySnapshot] = []
        for symbol in symbols:
            items = (await self._get(
                "/v5/market/tickers", {"category": "linear", "symbol": self.to_native(symbol)}
            ))["list"]
            if items:
                out.append(await self._reading(now, items[0]))
        return out

    async def fetch_liquidity_all(self) -> Sequence[LiquiditySnapshot]:
        """One request answers for every market; fetch_liquidity takes one each."""
        listed = {self.to_native(market.symbol) for market in await self.fetch_markets()}
        items = (await self._get("/v5/market/tickers", {"category": "linear"}))["list"]
        now = datetime.now(timezone.utc)
        out: list[LiquiditySnapshot] = []
        for t in items:
            if t["symbol"] in listed:
                with self._if_readable(t["symbol"]):
                    out.append(await self._reading(now, t))
        return out

    async def fetch_rules(self) -> Mapping[str, Any]:
        """instruments-info, with the risk-limit tiers that set a market's
        leverage and margin by position size, fifteen markets a page."""
        tiers: defaultdict[str, list[dict]] = defaultdict(list)
        for row in await self._pages("/v5/market/risk-limit", {"category": "linear"}):
            tiers[row["symbol"]].append(row)
        return {
            self.to_symbol(market["symbol"]): {**market, "tiers": tiers[market["symbol"]]}
            for status in self._market_status_queries
            for market in await self._instruments(status)
            if self._is_listed_market(market)
        }
