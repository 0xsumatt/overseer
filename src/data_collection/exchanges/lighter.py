from __future__ import annotations

import json
import re
import time
from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import ClassVar

from core.config import settings
from core.enums import Exchange, MarketType, QuoteCurrency, Side, Timeframe
from core.models import FundingRate, Listing, LiquiditySnapshot, OHLCV, TopOfBook, WalletFill
from data_collection.base import BaseExchangeScraper, Capability
from data_collection.http import HttpClient, HttpError
from data_collection.ratelimit import RateLimiter

# A Lighter read-only token: ro:{account}:{single|all}:{expiry_unix}:{hex}.
READ_ONLY_TOKEN = re.compile(r"ro:[0-9]+:(?:single|all):([0-9]+):[0-9a-fA-F]+")


def lighter_headers() -> dict[str, str]:
    """Headers for this server's own Lighter requests: with OVERSEER_LIGHTER_TOKEN
    set, its read-only token, so Lighter counts them against that account rather
    than our IP. Lighter answers 401 to any request with a bad or expired token,
    public reads included, so either stops startup here instead."""
    headers = {"User-Agent": "overseer/0.1"}
    token = settings.lighter_token
    if token is not None:
        match = READ_ONLY_TOKEN.fullmatch(token)
        if match is None:
            raise ValueError("OVERSEER_LIGHTER_TOKEN must be a Lighter read-only token (ro:…), "
                             "not a trading API key")
        if int(match.group(1)) <= time.time():
            raise ValueError("OVERSEER_LIGHTER_TOKEN has expired: create a new read-only token")
        headers["Authorization"] = token
    return headers


_RESOLUTIONS: dict[Timeframe, str] = {
    Timeframe.M1: "1m", Timeframe.M5: "5m", Timeframe.M15: "15m",
    Timeframe.M30: "30m", Timeframe.H1: "1h", Timeframe.H4: "4h",
    Timeframe.H12: "12h", Timeframe.D1: "1d",
}


def _from_ts_flexible(ts: int | float) -> datetime:
    if ts > 1e11:                      
        ts = ts / 1000
    return datetime.fromtimestamp(ts, tz=timezone.utc)


class LighterScraper(BaseExchangeScraper):
    exchange: ClassVar[Exchange] = Exchange.LIGHTER
    base_url: ClassVar[str] = "https://mainnet.zklighter.elliot.ai"
    market_type: ClassVar[MarketType] = MarketType.PERP        
    quote_currency: ClassVar[QuoteCurrency] = QuoteCurrency.USDC
    capabilities: ClassVar[frozenset[Capability]] = frozenset(
        {
            Capability.OHLCV,
            Capability.FUNDING,
            Capability.LIQUIDITY,
            Capability.VENUE_VOLUME,
            Capability.BBO,
            Capability.MARKETS,
        }
    )

    def __init__(self, http: HttpClient | None = None) -> None:
        super().__init__(http)
        self._markets: dict[str, tuple[int, MarketType, dict]] | None = None

    def _build_http(self) -> HttpClient:
        # Lighter allows 60 unweighted requests per rolling minute per IP, and
        # trips a 60 s firewall cooldown past it; opening the trade stream counts
        # as one. The rest is left for the execution reader and the web.
        return HttpClient(limiter=RateLimiter.per_minute(48, burst=4), default_headers=lighter_headers())


    def to_symbol(self, native: str) -> str:
        return native

    def to_native(self, symbol: str) -> str:
        return symbol

    @classmethod
    def market_type_for(cls, symbol: str) -> MarketType:
        return MarketType.SPOT if "/" in symbol else MarketType.PERP

    @classmethod
    def is_account_ref(cls, ref: object) -> bool:
        return isinstance(ref, str) and ref.isdigit()


    async def _market_map(self, refresh: bool = False) -> dict[str, tuple[int, MarketType, dict]]:
        if self._markets is None or refresh:
            payload = await self.http.get_json(f"{self.base_url}/api/v1/orderBookDetails")
            mapping: dict[str, tuple[int, MarketType, dict]] = {}
            for m in payload.get("order_book_details", []) or []:
                mapping[m["symbol"]] = (int(m["market_id"]), MarketType.PERP, m)
            for m in payload.get("spot_order_book_details", []) or []:
                mapping[m["symbol"]] = (int(m["market_id"]), MarketType.SPOT, m)
            self._markets = mapping
        return self._markets

    async def _market_id(self, symbol: str) -> int:
        markets = await self._market_map()
        if symbol not in markets:
            markets = await self._market_map(refresh=True)    
        if symbol not in markets:
            raise KeyError(f"lighter has no market {symbol!r}")
        return markets[symbol][0]

    async def fetch_markets(self) -> Sequence[Listing]:
        # One orderBookDetails call (the rate limit is 60 a minute). Read the
        # raw rows: _market_map keys by symbol, and a retired market can share
        # its symbol with a live one. Retired markets read status "inactive";
        # winding-down ones keep "active" with market_config.force_reduce_only.
        payload = await self.http.get_json(f"{self.base_url}/api/v1/orderBookDetails")
        symbols: dict[str, None] = {}
        for m in payload.get("order_book_details", []) or []:
            if (
                m.get("market_type", "perp") == "perp"
                and m.get("status") == "active"
                and not (m.get("market_config") or {}).get("force_reduce_only")
            ):
                symbols[self.to_symbol(m["symbol"])] = None
        return [Listing(symbol=symbol, base=symbol.upper()) for symbol in symbols]

    async def fetch_bbo(self, symbol: str) -> TopOfBook:
        market_id = await self._market_id(symbol)
        payload = await self.http.get_json(
            f"{self.base_url}/api/v1/orderBookOrders",
            params={"market_id": str(market_id), "limit": "1"},
        )
        bids, asks = payload.get("bids", []), payload.get("asks", [])
        if not bids or not asks:
            raise RuntimeError(f"lighter returned an empty book for {symbol}")
        bid, ask = bids[0], asks[0]
        return TopOfBook(
            exchange=self.exchange,
            symbol=symbol,
            quote_currency=self.quote_currency,
            ts=datetime.now(timezone.utc),
            bid_price=self._dec(bid["price"]),
            bid_size=self._dec(bid["remaining_base_amount"]),
            ask_price=self._dec(ask["price"]),
            ask_size=self._dec(ask["remaining_base_amount"]),
        )


    async def fetch_ohlcv(
        self, symbol: str, interval: Timeframe, since: datetime, *, limit: int = 500
    ) -> Sequence[OHLCV]:
        market_id = await self._market_id(symbol)
        payload = await self.http.get_json(
            f"{self.base_url}/api/v1/candles",
            params={
                "market_id": str(market_id),
                "resolution": _RESOLUTIONS[interval],
                "start_timestamp": str(self._to_ms(since)),
                "end_timestamp": str(self._to_ms(datetime.now(timezone.utc))),
                "count_back": str(limit),
            },
        )
        mt = self.market_type_for(symbol)
        out: list[OHLCV] = []
        for c in payload.get("c", []) or []:
            out.append(
                OHLCV(
                    exchange=self.exchange,
                    market_type=mt,
                    symbol=symbol,
                    interval=interval,
                    ts=_from_ts_flexible(c["t"]),
                    open=self._dec(c.get("o", 0)),
                    high=self._dec(c.get("h", 0)),
                    low=self._dec(c.get("l", 0)),
                    close=self._dec(c.get("c", 0)),
                    volume=self._dec(c.get("v", 0)),         
                )
            )
        out.sort(key=lambda b: b.ts)
        return out


    async def fetch_funding(
        self, symbol: str, since: datetime, *, limit: int = 750
    ) -> Sequence[FundingRate]:
        market_id = await self._market_id(symbol)
        payload = await self.http.get_json(
            f"{self.base_url}/api/v1/fundings",
            params={
                "market_id": str(market_id),
                "resolution": "1h",
                "start_timestamp": str(self._to_ms(since)),
                "end_timestamp": str(self._to_ms(datetime.now(timezone.utc))),
                "count_back": str(limit),
            },
        )
        out: list[FundingRate] = []
        for f in payload.get("fundings", []) or []:
            rate = self._dec(f["rate"]) / 100
            if f.get("direction") == "short":
                rate = -rate               
            out.append(
                FundingRate(
                    exchange=self.exchange,
                    symbol=symbol,
                    ts=_from_ts_flexible(int(f["timestamp"])),
                    rate=rate,
                    interval_hours=1,
                )
            )
        out.sort(key=lambda r: r.ts)
        return out


    async def fetch_liquidity(
        self, symbols: Sequence[str]
    ) -> Sequence[LiquiditySnapshot]:
        markets = await self._market_map(refresh=True)
        funding_payload = await self.http.get_json(
            f"{self.base_url}/api/v1/funding-rates"
        )
        current_rates = {
            r["symbol"]: r.get("rate")
            for r in funding_payload.get("funding_rates", []) or []
            if r.get("exchange") == "lighter"
        }
        now = datetime.now(timezone.utc)
        next_funding = now.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
        out: list[LiquiditySnapshot] = []
        for symbol in symbols:
            entry = markets.get(symbol)
            if entry is None:
                continue
            _, _, stats = entry
            mark = stats.get("mark_price") or stats.get("last_trade_price", 0)
            current_rate = current_rates.get(symbol)
            out.append(
                LiquiditySnapshot(
                    exchange=self.exchange,
                    symbol=symbol,
                    ts=now,
                    open_interest=self._dec(stats.get("open_interest", 0)),
                    volume_24h=self._dec(stats.get("daily_quote_token_volume", 0)),
                    mark_price=self._dec(mark),
                    index_price=self._dec(stats["index_price"]),
                    current_funding_rate=(
                        self._dec(current_rate) / 8
                        if current_rate is not None
                        else None
                    ),
                    funding_interval_hours=1,
                    next_funding_at=next_funding,
                )
            )
        return out


    # Pages of 100 per backfill: the limiter's 48 a minute is shared with every
    # other Lighter job, and a busy account (LLP) fills 1000 times in minutes.
    FILL_PAGES: ClassVar[int] = 10

    async def fetch_wallet_fills(self, account: str, since: datetime) -> list[WalletFill]:
        """The account's fills since `since`, oldest first, newest-first pages
        of 100 followed by cursor until one reaches `since`. At most FILL_PAGES
        pages (1000 fills), so a busy account's longer outage keeps only its
        latest 1000 fills."""
        account_id = int(account)
        since_ms = self._to_ms(since)
        params = {
            "account_index": account,
            "sort_by": "timestamp",
            "sort_dir": "desc",
            "limit": "100",
        }
        fills: dict[str, WalletFill] = {}
        for _ in range(self.FILL_PAGES):
            payload = await self.http.get_json(f"{self.base_url}/api/v1/trades", params=params)
            trades = payload.get("trades") or []
            for t in trades:
                if t["timestamp"] < since_ms:
                    continue
                fill = self._wallet_fill(t, account, account_id)
                if fill is not None:
                    fills[fill.trade_id] = fill
            cursor = payload.get("next_cursor")
            if not trades or not cursor or trades[-1]["timestamp"] < since_ms:
                break
            params = {**params, "cursor": cursor}
        return sorted(fills.values(), key=lambda f: (f.ts, int(f.trade_id)))

    def _wallet_fill(self, t: dict, account: str, account_id: int) -> WalletFill | None:
        kind = t.get("market_kind")
        if kind not in ("perps", "spot") or not t.get("market_symbol"):
            return None
        if int(t["bid_account_id"]) == account_id:
            side, maker = Side.BUY, not t["is_maker_ask"]
        elif int(t["ask_account_id"]) == account_id:
            side, maker = Side.SELL, bool(t["is_maker_ask"])
        else:
            return None
        return WalletFill(
            exchange=self.exchange,
            market_type=MarketType.SPOT if kind == "spot" else MarketType.PERP,
            symbol=self.to_symbol(t["market_symbol"]),
            trade_id=str(t["trade_id"]),
            wallet=account,
            side=side,
            maker=maker,
            price=self._dec(t["price"]),
            amount=self._dec(t["size"]),
            ts=_from_ts_flexible(t["timestamp"]),
        )

    # Lighter's answer for an account index it does not know.
    _NOT_FOUND: ClassVar[int] = 29404

    async def fetch_account_address(self, account: str) -> str | None:
        """The Ethereum (L1) address that owns account `account`, lower case,
        or None when Lighter has no such account. Public pools such as LLP have
        no owner and report the zero address, which is returned as is."""
        try:
            payload = await self.http.get_json(
                f"{self.base_url}/api/v1/account", params={"by": "index", "value": account})
        except HttpError as exc:
            try:
                code = json.loads(exc.body).get("code") if exc.status == 400 else None
            except (ValueError, AttributeError):
                code = None
            if code == self._NOT_FOUND:
                return None
            raise
        accounts = payload.get("accounts") or []
        return str(accounts[0]["l1_address"]).lower() if accounts else None

    async def fetch_venue_volume(self) -> dict:
        markets = await self._market_map(refresh=True)
        perp = spot = Decimal(0)
        for _, mt, stats in markets.values():
            v = self._dec(stats.get("daily_quote_token_volume", 0))
            if mt is MarketType.PERP:
                perp += v
            else:
                spot += v
        return {"spot": spot or None, "perp": perp or None}