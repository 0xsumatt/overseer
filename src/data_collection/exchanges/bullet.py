from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, ClassVar

from core.enums import Exchange, QuoteCurrency
from core.models import FundingRate, LiquiditySnapshot, TopOfBook
from data_collection.base import BaseExchangeScraper, Capability
from data_collection.exchanges.binance import BinanceFuturesScraper


class BulletScraper(BinanceFuturesScraper):
    exchange: ClassVar[Exchange] = Exchange.BULLET
    base_url: ClassVar[str] = "https://tradingapi.bullet.xyz"
    quote_currency: ClassVar[QuoteCurrency] = QuoteCurrency.USDC
    capabilities: ClassVar[frozenset[Capability]] = frozenset(Capability) - {Capability.OHLCV}
    rate_limit: ClassVar[tuple[int, int]] = (300, 20)

    DEFAULT_FUNDING_HOURS: ClassVar[int] = 1
    # Bullet quotes every funding rate (settled history, lastFundingRate and,
    # since 2026-10-27, estimatedFundingRate) on an 8-hour basis comparable with
    # Binance, but each hourly settlement charges one-eighth of it. Rows store
    # what one settlement charges, as for every venue:
    # https://docs.bullet.xyz/exchange/trading/funding
    QUOTED_BASIS_HOURS: ClassVar[int] = 8

    _ticker24h_weight: ClassVar[int] = 1

    # Bullet has no klines: Binance's would ask for them. And its fetch_liquidity
    # answers for every market, open interest included, where Binance's does not.
    fetch_ohlcv = BaseExchangeScraper.fetch_ohlcv
    fetch_liquidity_all = BaseExchangeScraper.fetch_liquidity_all

    def to_symbol(self, native: str) -> str:
        return native

    def to_native(self, symbol: str) -> str:
        return symbol

    def _is_listed_market(self, info: dict) -> bool:
        # Bullet's exchangeInfo mirrors Binance's but names its own contract
        # types (CryptoPerp, RwaPerpUsEquity, RwaPerpCommodities, ...) and
        # quotes every market in "USD".
        return (
            "Perp" in info.get("contractType", "")
            and info.get("quoteAsset") == "USD"
            and info.get("status") in self._listed_statuses
        )

    @staticmethod
    def _to_ms(dt: datetime) -> int:
        """Microseconds, which Bullet's funding history takes."""
        return int(dt.timestamp() * 1_000_000)

    @staticmethod
    def _from_ms(us: int | float) -> datetime:
        return datetime.fromtimestamp(us / 1_000_000, tz=timezone.utc)

    async def _funding_interval(self, native: str) -> int:
        if self._funding_intervals is None:
            try:
                info = await self.http.get_json(f"{self.base_url}/fapi/v1/fundingInfo")
                self._funding_intervals = {
                    x["symbol"]: int(x.get("fundingIntervalHours", self.DEFAULT_FUNDING_HOURS))
                    for x in info
                }
            except Exception:
                self._funding_intervals = {}  
        return self._funding_intervals.get(native, self.DEFAULT_FUNDING_HOURS)

    def _settlement_rate(self, quoted: Decimal, hours: int) -> Decimal:
        return quoted * hours / self.QUOTED_BASIS_HOURS

    async def fetch_funding(
        self, symbol: str, since: datetime
    ) -> Sequence[FundingRate]:
        # Each settlement charges an hour's worth, whatever came before it.
        hours = await self._funding_interval(symbol)
        return [
            replace(row, rate=self._settlement_rate(row.rate, hours), interval_hours=hours)
            for row in await super().fetch_funding(symbol, since)
        ]

    async def fetch_bbo(self, symbol: str) -> TopOfBook:
        payload = await self.http.get_json(
            f"{self.base_url}/fapi/v1/depth", params={"symbol": symbol, "limit": "5"}
        )
        return self._top_of_book(symbol, payload.get("bids", []), payload.get("asks", []))

    async def fetch_liquidity(
        self, symbols: Sequence[str]
    ) -> Sequence[LiquiditySnapshot]:
        now = datetime.now(timezone.utc)
        oi_by, tick_by, mark_by = [
            {r["symbol"]: r for r in await self.http.get_json(f"{self.base_url}/fapi/v1/{path}") or []}
            for path in ("openInterest", "ticker/24hr", "premiumIndex")
        ]
        out: list[LiquiditySnapshot] = []
        for symbol in symbols:
            oi, tick, mark = oi_by.get(symbol), tick_by.get(symbol), mark_by.get(symbol)
            if oi is None and tick is None and mark is None:
                continue
            current_rate = mark.get("estimatedFundingRate") if mark else None
            if current_rate is None and mark:
                current_rate = mark.get("lastFundingRate")
            next_funding = mark.get("nextFundingTime") if mark else None
            hours = await self._funding_interval(symbol)
            with self._if_readable(symbol):
                out.append(self._snapshot(
                    symbol, now,
                    open_interest=oi["openInterest"] if oi else 0,
                    volume=tick["quoteVolume"] if tick else 0,
                    mark=mark["markPrice"] if mark else 0,
                    index=self._dec(mark["indexPrice"]) if mark else None,
                    rate=(self._settlement_rate(self._dec(current_rate), hours)
                          if current_rate is not None else None),
                    hours=hours,
                    # Milliseconds here, unlike the funding history.
                    next_funding=self._from_epoch(int(next_funding)) if next_funding else None,
                ))
        return out

    async def fetch_rules(self) -> Mapping[str, Any]:
        """exchangeInfo, fees by tier included, with each market's leverage
        brackets and funding terms."""
        info, brackets, funding = [
            await self.http.get_json(f"{self.base_url}/fapi/v1/{path}")
            for path in ("exchangeInfo", "leverageBracket", "fundingInfo")
        ]
        tiers, terms = [{row["symbol"]: row for row in rows} for rows in (brackets, funding)]
        return {
            m["symbol"]: {**m, "brackets": tiers.get(m["symbol"]), "funding": terms.get(m["symbol"])}
            for m in info["symbols"]
        }
