from __future__ import annotations

import logging
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from enum import StrEnum
from itertools import pairwise
from typing import Any, ClassVar

from core.enums import Exchange, MarketType, QuoteCurrency, Timeframe
from core.models import (
    FundingRate,
    Listing,
    LiquiditySnapshot,
    OHLCV,
    TopOfBook,
    WalletFill,
)
from data_collection.http import HttpClient
from data_collection.ratelimit import RateLimiter

log = logging.getLogger("overseer.exchanges")

_SCHEDULES = frozenset({1, 2, 4, 8})     # hours between funding payments


class Capability(StrEnum):
    OHLCV = "ohlcv"
    FUNDING = "funding"
    LIQUIDITY = "liquidity"
    VENUE_VOLUME = "venue_volume"
    BBO = "bbo"


class UnsupportedCapability(NotImplementedError):
    def __init__(self, exchange: Exchange, method: str) -> None:
        super().__init__(f"{exchange} does not support {method} over REST")


class BaseExchangeScraper:
    exchange: ClassVar[Exchange]
    base_url: ClassVar[str]
    market_type: ClassVar[MarketType]
    # What the adapter reads over REST: everything, unless it says otherwise.
    capabilities: ClassVar[frozenset[Capability]] = frozenset(Capability)
    quote_currency: ClassVar[QuoteCurrency]
    # Requests a minute, and how many may go at once.
    rate_limit: ClassVar[tuple[int, int]]
    # How long after a settlement the venue's funding history is final; the
    # hourly funding job waits this long past the hour (QFEX: 5 minutes).
    SETTLED_AFTER: ClassVar[timedelta] = timedelta(0)
    # Figures the venue sends among a market's rules that move by themselves:
    # prices, volumes, open interest. fetch_rules leaves them out.
    MOVING: ClassVar[frozenset[str]] = frozenset()

    def __init__(self, http: HttpClient | None = None) -> None:
        self.http = http if http is not None else self._build_http()
        self._left_out: set[str] = set()     # markets _if_readable has reported

    def _build_http(self) -> HttpClient:
        """The venue's own rate-limited HttpClient."""
        per_minute, burst = self.rate_limit
        return HttpClient(
            limiter=RateLimiter.per_minute(per_minute, burst=burst),
            default_headers={"User-Agent": "overseer/0.1"},
        )

    @classmethod
    def market_type_for(cls, symbol: str) -> MarketType:
        """Market type for a canonical symbol — needed before a fetch to look up
        the right resume point, and by the config loader to filter perp-only
        feeds (funding/OI). Classmethod so callers never need an instance.
        Fixed per adapter by default; venues that mix markets through one
        endpoint (Hyperliquid) override to derive it."""
        return cls.market_type

    async def fetch_ohlcv(
        self, symbol: str, interval: Timeframe, since: datetime
    ) -> Sequence[OHLCV]:
        raise UnsupportedCapability(self.exchange, "fetch_ohlcv")

    async def fetch_funding(
        self, symbol: str, since: datetime
    ) -> Sequence[FundingRate]:
        raise UnsupportedCapability(self.exchange, "fetch_funding")

    async def fetch_liquidity(
        self, symbols: Sequence[str]
    ) -> Sequence[LiquiditySnapshot]:
        """Point-in-time liquidity for the given perp symbols. Batched: venues
        that serve all coins in one call (Hyperliquid) filter; per-symbol venues
        (Binance) loop internally."""
        raise UnsupportedCapability(self.exchange, "fetch_liquidity")

    async def fetch_liquidity_all(self) -> Sequence[LiquiditySnapshot]:
        """fetch_liquidity for every perp the venue lists. Where that would take
        a request for each, the venue has its own way."""
        return await self.fetch_liquidity([m.symbol for m in await self.fetch_markets()])

    async def fetch_rules(self) -> Mapping[str, Any]:
        """What the venue lays down for each perp it publishes, delisted ones
        too, by symbol: leverage and margin limits, fees, funding caps, sizes,
        hours, status. As sent, less whatever moves with the market; '' holds
        what applies to all of them."""
        raise UnsupportedCapability(self.exchange, "fetch_rules")

    async def fetch_bbo(self, symbol: str) -> TopOfBook:
        """Current best bid/ask, for the orderbook jobs and for alerts."""
        raise UnsupportedCapability(self.exchange, "fetch_bbo")

    async def fetch_markets(self) -> Sequence[Listing]:
        """Every market of this scraper's kind and quote that the venue lists
        now, pre-launch included. Delisted, closed, settled, expired and
        reduce-only (winding down) markets are left out; a market merely closed
        for its trading session still counts as listed."""
        raise UnsupportedCapability(self.exchange, "fetch_markets")

    def _fixed(self, market: Mapping[str, Any]) -> dict[str, Any]:
        return {name: value for name, value in market.items() if name not in self.MOVING}

    @contextmanager
    def _if_readable(self, symbol: str) -> Iterator[None]:
        """Leave a market out when a figure it needs is missing or no number,
        as before a listing's first price, rather than lose the whole venue's.
        Logged once for each spell of it."""
        try:
            yield
        except (KeyError, TypeError, ValueError, ArithmeticError) as exc:
            if symbol not in self._left_out:
                self._left_out.add(symbol)
                log.warning("%s: leaving out %s, which it sends without a figure we need (%r)",
                            self.exchange, symbol, exc)
        else:
            self._left_out.discard(symbol)

    async def fetch_venue_volume(self) -> dict:
        """Venue-WIDE 24h quote volume across ALL markets, as
        {"spot": Decimal|None, "perp": Decimal|None} — one side None where the
        venue (or this venue-id) covers only the other."""
        raise UnsupportedCapability(self.exchange, "fetch_venue_volume")

    @classmethod
    def is_account_ref(cls, ref: object) -> bool:
        """Is this a plausible account reference for a tracked wallet on this
        venue? Formats differ: Hyperliquid uses 0x addresses, Lighter uses
        integer account indices. Default: any non-empty string. The config
        loader calls this so a malformed ref fails at startup, not at runtime."""
        return isinstance(ref, str) and bool(ref.strip())

    async def fetch_wallet_fills(self, account: str, since: datetime) -> Sequence[WalletFill]:
        """A tracked account's fills since `since`, oldest first, from REST:
        the backfill after the trade stream reconnects. Bounded by the venue's
        own history limits, so a long outage can still leave a gap."""
        raise UnsupportedCapability(self.exchange, "fetch_wallet_fills")

    async def aclose(self) -> None:
        await self.http.aclose()

    async def __aenter__(self) -> "BaseExchangeScraper":
        return self

    async def __aexit__(self, *exc) -> None:
        await self.aclose()

    # -- records in the venue's name, from its raw numbers --------------------------

    def _bar(self, symbol: str, interval: Timeframe, ts: datetime,
             open_, high, low, close, volume) -> OHLCV:
        return OHLCV(
            self.exchange, self.market_type_for(symbol), symbol, interval, ts,
            self._dec(open_), self._dec(high), self._dec(low), self._dec(close), self._dec(volume),
        )

    def _funding(self, symbol: str, ts: datetime, rate, hours: int) -> FundingRate:
        return FundingRate(self.exchange, symbol, ts, self._dec(rate), hours)

    def _payments(self, symbol: str, paid: Sequence[tuple[datetime, Any]], hours: int) -> list[FundingRate]:
        """Settled funding, oldest first, where a market's schedule can change: an
        exchange pays more often while one runs hot, and less again after. So each
        payment covers the hours since the one before. The present schedule,
        `hours`, stands in where that is unknown or fits none."""
        since = [round((ts - before) / timedelta(hours=1)) for (before, _), (ts, _) in pairwise(paid)]
        covered = [gap if gap in _SCHEDULES else hours for gap in since]
        return [self._funding(symbol, ts, rate, each)
                for (ts, rate), each in zip(paid, [covered[0] if covered else hours, *covered])]

    def _top_of_book(self, symbol: str, bids: Sequence, asks: Sequence,
                     ts: datetime | None = None) -> TopOfBook:
        """The best of each side's (price, size) levels, given in any order."""
        if not bids or not asks:
            raise RuntimeError(f"{self.exchange} returned an empty book for {symbol}")
        bid = max((self._dec(price), self._dec(size)) for price, size in bids)
        ask = min((self._dec(price), self._dec(size)) for price, size in asks)
        return TopOfBook(self.exchange, self.market_type_for(symbol), symbol, self.quote_currency,
                         ts or datetime.now(timezone.utc), *bid, *ask)

    def _snapshot(self, symbol: str, ts: datetime, *, open_interest, volume, mark,
                  index: Decimal | None, rate, hours: int | None,
                  next_funding: datetime | None = None, premium=None) -> LiquiditySnapshot:
        """`rate` and `premium` may be missing (None or empty)."""
        def optional(value) -> Decimal | None:
            return self._dec(value) if value not in (None, "") else None

        return LiquiditySnapshot(
            self.exchange, symbol, ts,
            open_interest=self._dec(open_interest), volume_24h=self._dec(volume),
            mark_price=self._dec(mark), index_price=index,
            current_funding_rate=optional(rate), funding_interval_hours=hours,
            next_funding_at=next_funding, funding_premium=optional(premium),
        )

    # -- shared normalization helpers ---------------------------------------------

    @staticmethod
    def _to_ms(dt: datetime) -> int:
        """tz-aware datetime -> epoch milliseconds (what both venues expect)."""
        return int(dt.timestamp() * 1000)

    @staticmethod
    def _from_ms(ms: int | float) -> datetime:
        """epoch milliseconds -> tz-aware UTC datetime."""
        return datetime.fromtimestamp(ms / 1000, tz=timezone.utc)

    @staticmethod
    def _from_epoch(ts: int | float) -> datetime:
        """epoch seconds or milliseconds, whichever its size says -> UTC datetime."""
        return datetime.fromtimestamp(ts / 1000 if ts > 1e11 else ts, tz=timezone.utc)

    @staticmethod
    def _dec(value: str | int | float | Decimal) -> Decimal:
        """Parse a venue number to Decimal. Always go via str so float noise
        ('0.1' + '0.2' style) never enters price/size data."""
        return Decimal(str(value))

    @staticmethod
    def _bars_since(since: datetime, interval: Timeframe, cap: int) -> int:
        """Bars from `since` through the current one, plus one for clock skew,
        at most `cap`: asking for a venue's maximum on every poll downloads
        hundreds of bars to keep two."""
        elapsed = (datetime.now(timezone.utc) - since).total_seconds()
        return max(1, min(cap, int(elapsed // interval.seconds) + 2))
