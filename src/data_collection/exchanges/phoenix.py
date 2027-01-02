"""Phoenix: Solana perpetual futures on crypto, equities, ETFs, commodities
and pre-IPO names, https://docs.phoenix.trade/api. Public market data needs
no auth. Live market state comes from the WebSocket, as Phoenix recommends
(https://docs.phoenix.trade/sdk/ws-api-best-practices); history and books
from REST."""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, ClassVar

from core.enums import Exchange, MarketType, QuoteCurrency, Timeframe
from core.models import OHLCV, FundingRate, Listing, LiquiditySnapshot, TopOfBook
from data_collection.base import BaseExchangeScraper, UnsupportedCapability
from data_collection.ws import json_frame, read_socket

log = logging.getLogger("overseer.phoenix")

# Candle timeframes Phoenix serves. A request may span at most 2,500 candles,
# so longer ranges are paged.
_TIMEFRAMES = frozenset({
    Timeframe.M1, Timeframe.M5, Timeframe.M15, Timeframe.M30,
    Timeframe.H1, Timeframe.H4, Timeframe.D1,
})
_MAX_CANDLES = 2500
# Market states that end or halt a market (https://docs.phoenix.trade, exchange
# channel deltas); anything else, pre-launch states included, is listed.
_UNLISTED_STATUSES = frozenset(
    {"closed", "tombstoned", "paused", "reduceonly", "reduce_only", "delisted"}
)


class PhoenixScraper(BaseExchangeScraper):
    exchange: ClassVar[Exchange] = Exchange.PHOENIX
    base_url: ClassVar[str] = "https://perp-api.phoenix.trade"
    market_type: ClassVar[MarketType] = MarketType.PERP
    quote_currency: ClassVar[QuoteCurrency] = QuoteCurrency.USDC
    rate_limit: ClassVar[tuple[int, int]] = (300, 20)
    # `metadata` describes the underlying: its name, logo, earnings dates and the
    # next time its market opens or closes. The funding cap stays as Phoenix sets
    # it (maxFundingRatePerInterval); as a percentage it moves with the price.
    MOVING: ClassVar[frozenset[str]] = frozenset(
        {"statsSnapshot", "metadata", "maxFundingRatePerIntervalPercentage"})

    WS_URL: ClassVar[str] = "wss://perp-api.phoenix.trade/v1/ws"
    # Each subscribed market sends its stats within a few seconds.
    STATS_TIMEOUT: ClassVar[float] = 15.0

    async def _get(self, path: str, **params: str) -> Any:
        return await self.http.get_json(f"{self.base_url}{path}", params=params or None)

    async def _market_stats(self, symbols: Sequence[str]) -> dict[str, dict]:
        """symbol -> live stats (open interest, mark, oracle, 24h notional
        volume, current funding), one `market` message each. Markets silent
        past the timeout are left out rather than failing the rest."""
        stats: dict[str, dict] = {}

        def take(message: dict) -> bool:
            if message.get("channel") == "market":
                stats.setdefault(message["symbol"], message)
            return len(stats) >= len(set(symbols))

        frames = [json_frame({"type": "subscribe", "subscription": {"channel": "market", "symbol": symbol}})
                  for symbol in dict.fromkeys(symbols)]
        try:
            await read_socket(self.WS_URL, frames, take, self.STATS_TIMEOUT)
        except TimeoutError:
            missing = sorted(set(symbols) - set(stats))
            log.warning("phoenix: no market stats for %s", ", ".join(missing) or "any market")
        return stats

    async def fetch_ohlcv(
        self, symbol: str, interval: Timeframe, since: datetime
    ) -> Sequence[OHLCV]:
        if interval not in _TIMEFRAMES:
            raise UnsupportedCapability(self.exchange, f"fetch_ohlcv({interval})")
        now = datetime.now(timezone.utc)
        bars: dict[datetime, OHLCV] = {}
        start = since
        while start < now:
            end = min(start + timedelta(seconds=interval.seconds * (_MAX_CANDLES - 1)), now)
            rows = await self._get(
                f"/v1/candles/{symbol}", timeframe=interval.value,
                startTime=str(self._to_ms(start)), endTime=str(self._to_ms(end)),
            )
            for row in rows:
                ts = self._from_ms(row["time"])
                bars[ts] = self._bar(symbol, interval, ts, row["open"], row["high"],
                                     row["low"], row["close"], row.get("volume") or 0)
            start = end
        return [bars[ts] for ts in sorted(bars)]

    async def fetch_funding(
        self, symbol: str, since: datetime
    ) -> Sequence[FundingRate]:
        """Settled hourly funding. Phoenix quotes an 8-hour rate and pays an
        eighth of it each hour; the history lists each payment as a percentage,
        stamped with the hour it was paid, stored as the fraction it charged."""
        now = datetime.now(timezone.utc)
        payload = await self._get(
            f"/v1/funding/{symbol}/rates",
            startTime=str(self._to_ms(max(since, now - timedelta(days=365)))), endTime=str(self._to_ms(now)),
            limit="10000",
        )
        return [
            self._funding(symbol, datetime.fromtimestamp(int(row["timestamp"]), tz=timezone.utc),
                          self._dec(row["fundingRatePercentage"]) / 100, 1)
            for row in payload.get("rates") or []
        ]

    async def fetch_liquidity(
        self, symbols: Sequence[str]
    ) -> Sequence[LiquiditySnapshot]:
        stats = await self._market_stats(symbols)
        if not stats:
            raise RuntimeError("phoenix sent no market stats")
        now = datetime.now(timezone.utc)
        next_hour = now.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
        out: list[LiquiditySnapshot] = []
        for symbol in symbols:
            row = stats.get(symbol)
            if row is None:
                continue
            with self._if_readable(symbol):
                out.append(self._snapshot(
                    symbol, now,
                    open_interest=row["openInterest"], volume=row["dayNtlVlm"],
                    mark=row["markPx"], index=self._dec(row["oraclePx"]),
                    # A percentage for the coming hourly payment, an eighth of the
                    # 8-hour rate (live data; the documentation's example is a fraction).
                    rate=self._dec(row["funding"]) / 100, hours=1, next_funding=next_hour,
                ))
        return out

    async def fetch_rules(self) -> Mapping[str, Any]:
        return {m["symbol"]: self._fixed(m) for m in await self._get("/v1/view/exchange/markets")}

    async def fetch_bbo(self, symbol: str) -> TopOfBook:
        # The book carries a Solana slot, not a time.
        book = await self._get(f"/v1/view/orderbook/{symbol}")
        bids, asks = ([(p, q) for p, q in book.get(side) or [] if q > 0] for side in ("bids", "asks"))
        return self._top_of_book(symbol, bids, asks)

    async def fetch_venue_volume(self) -> dict:
        """24h notional volume across every active Phoenix market: of some, it would pass
        for the whole."""
        markets = await self._get("/v1/view/exchange/markets")
        active = [m["symbol"] for m in markets if m.get("marketStatus") == "active"]
        stats = await self._market_stats(active)
        if not stats or len(stats) < len(active):
            raise RuntimeError(f"phoenix sent the stats of {len(stats)} of its {len(active)} markets")
        volume = sum((self._dec(row["dayNtlVlm"]) for row in stats.values()), Decimal(0))
        return {"spot": None, "perp": volume}

    async def fetch_markets(self) -> Sequence[Listing]:
        """Every market not closed, tombstoned or paused. A Phoenix symbol is the
        underlying itself (all markets are quoted in USD, margined in USDC)."""
        markets = await self._get("/v1/view/exchange/markets")
        return [
            Listing(symbol=m["symbol"], base=m["symbol"].upper())
            for m in markets
            if str(m.get("marketStatus", "")).lower() not in _UNLISTED_STATUSES
        ]
