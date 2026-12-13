from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from enum import StrEnum
from typing import ClassVar

from core.enums import Exchange, MarketType, QuoteCurrency, Timeframe
from core.models import (
    FundingRate,
    LeverageStats,
    Listing,
    LiquiditySnapshot,
    OHLCV,
    TopOfBook,
    WalletFill,
)
from data_collection.http import HttpClient


class Capability(StrEnum):
    OHLCV = "ohlcv"
    FUNDING = "funding"    
    LIQUIDITY = "liquidity"  
    VENUE_VOLUME = "venue_volume"  
    LEVERAGE_STATS = "leverage_stats"  
    TRADES = "trades"
    BBO = "bbo"
    MARKETS = "markets"


class UnsupportedCapability(NotImplementedError):
    def __init__(self, exchange: Exchange, method: str) -> None:
        super().__init__(f"{exchange} does not support {method} over REST")
        self.exchange = exchange
        self.method = method


class BaseExchangeScraper(ABC):
    exchange: ClassVar[Exchange]
    base_url: ClassVar[str]
    market_type: ClassVar[MarketType]         
    capabilities: ClassVar[frozenset[Capability]] = frozenset()
    quote_currency: ClassVar[QuoteCurrency]
    # How long after a settlement the venue's funding history is final; the
    # hourly funding job waits this long past the hour (QFEX: 5 minutes).
    SETTLED_AFTER: ClassVar[timedelta] = timedelta(0)

    def __init__(self, http: HttpClient | None = None) -> None:
   

        self.http = http if http is not None else self._build_http()

    @abstractmethod
    def _build_http(self) -> HttpClient:
        """Construct the venue's rate-limited HttpClient."""



    @abstractmethod
    def to_symbol(self, native: str) -> str:
        """Native venue symbol -> canonical symbol (e.g. 'BTCUSDT' -> 'BTC/USDT')."""

    @abstractmethod
    def to_native(self, symbol: str) -> str:
        """Canonical symbol -> native venue symbol for building requests."""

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

    async def fetch_bbo(self, symbol: str) -> TopOfBook:
        """Current best bid/ask. Called on demand for alerting, never polled."""
        raise UnsupportedCapability(self.exchange, "fetch_bbo")

    async def fetch_markets(self) -> Sequence[Listing]:
        """Every market of this scraper's kind and quote that the venue lists
        now, pre-launch included. Delisted, closed, settled, expired and
        reduce-only (winding down) markets are left out; a market merely closed
        for its trading session still counts as listed."""
        raise UnsupportedCapability(self.exchange, "fetch_markets")

    
    supports_wide_liquidity: ClassVar[bool] = False

    async def fetch_leverage_stats(
        self, symbol: str, interval: Timeframe, since: datetime
    ) -> Sequence[LeverageStats]:
        """Pool TVL + effective leverage bars for one leveraged token."""
        raise UnsupportedCapability(self.exchange, "fetch_leverage_stats")

    async def list_perp_symbols(self) -> list[str]:
        """Every perp symbol the venue lists, in canonical form — powers
        funding = "all" (wildcard targets expanded at scheduler startup)."""
        raise UnsupportedCapability(self.exchange, "list_perp_symbols")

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

    # -- shared normalization helpers ---------------------------------------------

    @staticmethod
    def _to_ms(dt: datetime) -> int:
        """tz-aware datetime -> epoch milliseconds (what both venues expect)."""
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp() * 1000)

    @staticmethod
    def _from_ms(ms: int | float) -> datetime:
        """epoch milliseconds -> tz-aware UTC datetime."""
        return datetime.fromtimestamp(ms / 1000, tz=timezone.utc)

    @staticmethod
    def _dec(value: str | int | float) -> Decimal:
        """Parse a venue number to Decimal. Always go via str so float noise
        ('0.1' + '0.2' style) never enters price/size data."""
        return Decimal(str(value))

    @staticmethod
    def _bars_since(since: datetime, interval: Timeframe, cap: int) -> int:
        """Bars from `since` through the current one, plus one for clock skew,
        at most `cap`: asking for a venue's maximum on every poll downloads
        hundreds of bars to keep two."""
        if since.tzinfo is None:
            since = since.replace(tzinfo=timezone.utc)
        elapsed = (datetime.now(timezone.utc) - since).total_seconds()
        return max(1, min(cap, int(elapsed // interval.seconds) + 2))