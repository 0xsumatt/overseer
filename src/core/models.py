from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal

from core.enums import Exchange, MarketType, QuoteCurrency, Side, Timeframe


@dataclass(frozen=True, slots=True)
class Trade:
    exchange: Exchange
    market_type: MarketType
    symbol: str                  # canonical, e.g. "BTC/USDT"
    trade_id: str                # venue-native id → idempotency key
    price: Decimal
    amount: Decimal
    side: Side                   # taker/aggressor side
    ts: datetime                 # event time, tz-aware UTC
    # The two accounts, where the venue's public tape names them (Hyperliquid
    # addresses in lower case, Lighter account indexes as decimal strings).
    buyer: str | None = None
    seller: str | None = None
    # A forced close, where the venue's tape says so (Lighter). The liquidated
    # account is the taker: the buyer when `side` is BUY (a short closed).
    liquidation: bool = False

    # natural key for idempotent upserts
    @property
    def key(self) -> tuple[str, str, str, str]:
        return (self.exchange, self.market_type, self.symbol, self.trade_id)

    @property
    def notional(self) -> Decimal:
        """Quote notional; USD for the dollar-quoted venues that name accounts."""
        return self.price * self.amount


@dataclass(frozen=True, slots=True)
class Liquidation:
    """One forced close of a position as the venue publishes it. `side` is the
    liquidated position's, "long" or "short"; `price` the fill price, or the
    bankruptcy price where that is all the venue gives (Bybit); `account` the
    liquidated account where the venue names it."""

    exchange: Exchange
    symbol: str
    liquidation_id: str          # the venue's event key, unique per symbol
    ts: datetime
    side: str
    price: Decimal
    amount: Decimal
    account: str | None = None

    @property
    def notional(self) -> Decimal:
        return self.price * self.amount

    @property
    def key(self) -> tuple[str, str, str]:
        return (self.exchange, self.symbol, self.liquidation_id)


@dataclass(frozen=True, slots=True)
class WalletFill:
    """One fill of a tracked account: the account's own side, and whether its
    order was resting (maker). `maker` is None where the source does not say."""

    exchange: Exchange
    market_type: MarketType
    symbol: str
    trade_id: str
    wallet: str
    side: Side
    maker: bool | None
    price: Decimal
    amount: Decimal
    ts: datetime

    @property
    def key(self) -> tuple[str, str, str, str]:
        return (self.exchange, self.symbol, self.trade_id, self.wallet)


@dataclass(frozen=True, slots=True)
class LargeTrade:
    """One trade at or above its venue's large-trade threshold, with the two
    accounts where the venue names them. `side` is the aggressor's."""

    exchange: Exchange
    market_type: MarketType
    symbol: str
    trade_id: str
    side: Side
    price: Decimal
    amount: Decimal
    ts: datetime
    buyer: str | None
    seller: str | None

    @property
    def key(self) -> tuple[str, str, str]:
        return (self.exchange, self.symbol, self.trade_id)


@dataclass(frozen=True, slots=True)
class WalletPosition:
    """One open perp position of a tracked account in a snapshot. `size` is
    signed base units: positive long, negative short."""

    exchange: Exchange
    wallet: str
    symbol: str
    ts: datetime
    size: Decimal
    mark_price: Decimal | None
    entry_price: Decimal | None
    unrealized_pnl: Decimal | None


@dataclass(frozen=True, slots=True)
class WalletAccount:
    """A tracked account's snapshot summary: written even when it holds no
    positions, so a flat account reads as flat rather than missing. `equity`
    is None where the venue reports none per market (shared-balance modes)."""

    exchange: Exchange
    wallet: str
    ts: datetime
    equity: Decimal | None
    positions: int


@dataclass(frozen=True, slots=True)
class OHLCV:
    exchange: Exchange
    market_type: MarketType
    symbol: str
    interval: Timeframe
    ts: datetime                 # bar open time, tz-aware UTC
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal


@dataclass(frozen=True, slots=True)
class FundingRate:
    """A settled funding payment on a perp. Perp-domain only.

    Venues pay on different intervals (Hyperliquid hourly; Binance 8h by
    default but 4h for some symbols), so the raw rate is NOT comparable across
    venues. interval_hours travels with every record; consumers annualize:
    apr = rate * (8760 / interval_hours).
    """

    exchange: Exchange
    symbol: str                  # venue-canonical perp symbol
    ts: datetime                 # funding settlement time, UTC
    rate: Decimal                # per-interval rate (e.g. 0.0001 = 1bp)
    interval_hours: int          # 1 (HL), 8 or 4 (Binance)


@dataclass(frozen=True, slots=True)
class LiquiditySnapshot:
    """Point-in-time venue state for a perp.

    OI is in base units; volume_24h is quote notional. Current funding fields
    are the venue-published rate for the next settlement, not settled history.
    They remain nullable because not every venue exposes every input."""

    exchange: Exchange
    symbol: str
    ts: datetime                 # snapshot time (our clock)
    open_interest: Decimal | None    # base units; None only from a reading of every market
    volume_24h: Decimal          # quote notional
    mark_price: Decimal
    index_price: Decimal | None = None
    current_funding_rate: Decimal | None = None
    funding_interval_hours: int | None = None
    next_funding_at: datetime | None = None
    funding_premium: Decimal | None = None


@dataclass(frozen=True, slots=True)
class MarketSnapshot:
    """The same for any market a venue lists, as migration 028 keeps it. None is
    a figure the venue did not give."""

    exchange: Exchange
    symbol: str
    ts: datetime
    mark_price: float | None
    index_price: float | None
    funding_rate: float | None
    funding_interval_hours: int | None
    open_interest: float | None
    volume_24h: float | None

    @classmethod
    def of(cls, reading: LiquiditySnapshot) -> MarketSnapshot:
        def figure(value: Decimal | None) -> float | None:
            return None if value is None else float(value)

        return cls(
            reading.exchange, reading.symbol, reading.ts,
            # Readers give a price of zero where a venue has none.
            figure(reading.mark_price) or None, figure(reading.index_price) or None,
            figure(reading.current_funding_rate), reading.funding_interval_hours,
            figure(reading.open_interest), figure(reading.volume_24h),
        )


@dataclass(frozen=True, slots=True)
class MarketBook:
    """A whole order book, best price first on each side (core/depth.py)."""

    exchange: Exchange
    symbol: str
    ts: datetime                 # when it was read
    bid_prices: tuple[float, ...]
    bid_sizes: tuple[float, ...]     # base units
    ask_prices: tuple[float, ...]
    ask_sizes: tuple[float, ...]


@dataclass(frozen=True, slots=True)
class UptimeMinute:
    """How an exchange answered in one minute (data_collection/uptime.py)."""

    exchange: Exchange
    kind: str                    # 'api' | 'stream'
    ts: datetime                 # the minute's start
    tries: int
    failed: int
    refused: int
    median_ms: float | None
    slowest_ms: float | None


@dataclass(frozen=True, slots=True)
class StockDividend:
    """What a stock pays from one ex-date on (core/dividends.py)."""

    stock: str
    ex_date: date
    per_share: Decimal           # in dollars
    seen_at: datetime            # when the calendar last had it


@dataclass(frozen=True, slots=True)
class TopOfBook:
    """One point-in-time executable quote for a venue market."""

    exchange: Exchange
    symbol: str
    quote_currency: QuoteCurrency
    ts: datetime
    bid_price: Decimal
    bid_size: Decimal
    ask_price: Decimal
    ask_size: Decimal


@dataclass(frozen=True, slots=True)
class OrderBookSnapshot(TopOfBook):
    """A quote as stored for spread history, with its market type."""

    market_type: MarketType


@dataclass(frozen=True, slots=True)
class TradeFlow:
    """One minute of order flow for one market, aggregated in-process.

    Computed as trades arrive rather than derived from stored rows, because
    the raw tape is deliberately NOT persisted outside funding-settlement
    windows — measured at ~1.35 GB/day for five assets on two venues, and the
    row count tracks how much the market trades rather than how many symbols
    we follow, so it scales unpredictably. This is the opposite: exactly 1440
    rows per market per day whatever the market does.

    open/close are first/last BY TRADE TIME, not arrival order — a venue can
    deliver slightly out of order, and on a reconnect it can replay.
    """

    exchange: Exchange
    market_type: MarketType
    symbol: str
    bucket: datetime             # minute start, tz-aware UTC
    trades: int
    volume: Decimal              # base units
    buy_volume: Decimal          # taker-buy base units
    sell_volume: Decimal
    notional: Decimal            # sum(price * amount), quote
    # Size participation. Volume and trade count together cannot distinguish
    # one institutional clip from a thousand retail ones, and around a funding
    # settlement that is the whole question — is this real positioning or noise.
    large_trades: int            # count at or above LARGE_TRADE_NOTIONAL
    large_buy_volume: Decimal    # base units, large trades only
    large_sell_volume: Decimal
    max_trade_notional: Decimal  # biggest single trade, threshold-free
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal


@dataclass(frozen=True, slots=True)
class VenueVolume:
    """Venue-WIDE 24h quote volume (all markets, not just tracked assets).
    Collected once daily; spot/perp splits are nullable where a venue has one
    side only. Feeds the CEX-vs-DEX share widget."""

    exchange: Exchange
    ts: datetime
    volume_total: Decimal
    volume_spot: Decimal | None
    volume_perp: Decimal | None


@dataclass(frozen=True, slots=True)
class VenueTvl:
    """Venue TVL in USD from DefiLlama, polled every 15 minutes for the TVL
    drop alert: a sharp fall can mean an exploit or a run."""

    exchange: Exchange
    ts: datetime
    tvl_usd: Decimal


@dataclass(frozen=True, slots=True)
class Listing:
    """One market a venue currently lists, for the daily listings check.

    `symbol` is written exactly as symbols.toml writes it for the venue (and as
    the scraper's other fetch methods take it): "NVDA/USDT", "xyz:GOLD",
    "AAPL_24_5-USD", "AAPL". `base` is the underlying as the venue names it,
    upper case, without quote currency, HIP-3 dex prefix or session suffix:
    "NVDA", "GOLD", "AAPL"."""

    symbol: str
    base: str