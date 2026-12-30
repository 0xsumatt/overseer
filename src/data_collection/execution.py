"""Transient public perpetual depth, separate from collector/BBO contracts.

Prices and quantities retain the public REST human units. Native price accounting
is not inferred from margin tokens. No snapshot is cached or extrapolated.
"""
from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, localcontext
import json
import time
from urllib.parse import quote

from core.enums import MarketType
from core.execution import BookLevel, DepthBook, GroupedBook
from core.execution_fees import hip3_fee_factor
from core.margin import BulkRisk, MarginSchedule, MarginTier, deductions
from core.margin_tables import BINANCE_BRACKETS, BINANCE_BRACKETS_CHECKED, BINANCE_BRACKETS_URL
from data_collection.exchanges.backpack import BackpackScraper
from data_collection.exchanges.binance import BinanceFuturesScraper
from data_collection.exchanges.bulk import BulkScraper
from data_collection.exchanges.bullet import BulletScraper
from data_collection.exchanges.bybit import BybitPerpScraper
from data_collection.exchanges.extended import ExtendedScraper, _unwrap
from data_collection.exchanges.hyperliquid import HyperliquidScraper
from data_collection.exchanges.lighter import LighterScraper
from data_collection.exchanges.phoenix import PhoenixScraper
from data_collection.exchanges.qfex import QfexScraper
from data_collection.exchanges.risex import RiseScraper
from data_collection.http import HttpClient

# Hyperliquid's grouped books that carry a walk past its 20 exact levels,
# finest first: about 2 bps wide on BTC at 4 significant figures, 20 at 3.
HL_GROUPED_SIG_FIGS = (4, 3)


class DepthUnavailable(ValueError):
    """An intentionally safe public diagnostic, never an upstream response."""


def number(value) -> Decimal:
    if isinstance(value, (bool, float)) or not isinstance(value, (str, int, Decimal)):
        raise DepthUnavailable("Invalid financial number in public depth.")
    try:
        result = Decimal(value)
    except InvalidOperation:
        raise DepthUnavailable("Invalid financial number in public depth.") from None
    if not result.is_finite() or result <= 0 or abs(result.adjusted()) > 60 or len(result.as_tuple().digits) > 80:
        raise DepthUnavailable("Invalid financial number in public depth.")
    return result


def optional_limit(value) -> Decimal | None:
    # Explicit zero means the public filter is disabled, not a zero-size order.
    if value is None or value == "":
        return None
    if isinstance(value, (str, int, Decimal)) and not isinstance(value, bool):
        try:
            if Decimal(value) == 0:
                return None
        except InvalidOperation:
            pass
    return number(value)


def margin_number(value, *, zero: bool = False) -> Decimal:
    """A finite margin parameter: positive, or non-negative where zero is
    meaningful (a first tier's floor, a deduction). Empty means zero there."""
    if zero and value in (None, ""):
        return Decimal(0)
    if isinstance(value, (bool, float)) or not isinstance(value, (str, int, Decimal)):
        raise DepthUnavailable("Invalid public margin parameter.")
    try:
        result = Decimal(value)
    except InvalidOperation:
        raise DepthUnavailable("Invalid public margin parameter.") from None
    if not result.is_finite() or result < 0 or (result == 0 and not zero):
        raise DepthUnavailable("Invalid public margin parameter.")
    return result


# Caps at or above this are a venue's "no limit" sentinel (Bullet sends 1.8e308).
UNBOUNDED_CAP = Decimal("1e30")


def correlation(value) -> Decimal:
    """A published correlation between two markets: anywhere in [-1, 1]."""
    if isinstance(value, (bool, float)) or not isinstance(value, (str, int, Decimal)):
        raise DepthUnavailable("Invalid public margin parameter.")
    try:
        result = Decimal(value)
    except InvalidOperation:
        raise DepthUnavailable("Invalid public margin parameter.") from None
    if not result.is_finite() or not -1 <= result <= 1:
        raise DepthUnavailable("Invalid public margin parameter.")
    return result


def levels(rows, price_key, quantity_key, *, bids: bool) -> tuple[BookLevel, ...]:
    if not isinstance(rows, list):
        raise DepthUnavailable("Invalid public depth structure.")
    combined = {}
    with localcontext() as context:
        context.prec = 100
        for row in rows:
            price, quantity = number(row[price_key]), number(row[quantity_key])
            combined[price] = combined.get(price, Decimal(0)) + quantity
    return tuple(BookLevel(price, combined[price]) for price in sorted(combined, reverse=bids))

def without_empty(rows, quantity_key):
    """Rows without levels listed at zero size, as QFEX lists emptied levels;
    every other row, valid or not, is left for levels() to judge."""
    if not isinstance(rows, list):
        raise DepthUnavailable("Invalid public depth structure.")

    def empty(row):
        value = row[quantity_key]
        if isinstance(value, bool) or not isinstance(value, (str, int, Decimal)):
            return False
        try:
            return Decimal(value) == 0
        except InvalidOperation:
            return False
    return [row for row in rows if not empty(row)]


def within_reach(rows, price_key, multiplier, *, bids: bool):
    """The rows a market order can take where the venue stops it at a set
    multiple of the best price; every row where it publishes no such limit."""
    if not isinstance(rows, list):
        raise DepthUnavailable("Invalid public depth structure.")
    multiplier = optional_limit(multiplier)
    if not rows or multiplier is None:
        return rows
    prices = [number(row[price_key]) for row in rows]
    limit = (max if bids else min)(prices) * multiplier
    return [row for row, price in zip(rows, prices) if (price >= limit if bids else price <= limit)]


def source_time(value, unit: str) -> datetime | None:
    if value is None:
        return None
    stamp = number(value)
    if stamp != stamp.to_integral_value():
        raise DepthUnavailable("Invalid public snapshot timestamp.")
    divisor = {"ms": 1000, "us": 1_000_000, "ns": 1_000_000_000}[unit]
    seconds, remainder = divmod(int(stamp), divisor)
    try:
        result = datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(
            seconds=seconds, microseconds=remainder * 1_000_000 // divisor)
    except (OverflowError, ValueError):
        raise DepthUnavailable("Invalid public snapshot timestamp.") from None
    if not 2000 <= result.year <= 2100:
        raise DepthUnavailable("Unrecognized public snapshot timestamp units.")
    return result


def currency(value) -> str:
    if value not in ("USD", "USDC", "USDT"):
        raise DepthUnavailable("Unsupported or missing native price denomination.")
    return value


def identity(actual, expected) -> None:
    if actual != expected:
        raise DepthUnavailable("Public market identity does not match the requested listing.")


def one_market(rows, key, symbol):
    matches = [row for row in rows if row.get(key) == symbol]
    if len(matches) != 1:
        raise DepthUnavailable("Public market metadata is missing or ambiguous.")
    return matches[0]


def _reject_constant(_value):
    raise ValueError("Nonfinite JSON number")


class DecimalHttpClient(HttpClient):
    """Use raw decimal tokens, including Bulk's numeric REST price/size fields."""

    async def _json(self, method, url, **kwargs):
        response = await self.request(method, url, **kwargs)
        return json.loads(await response.text(), parse_float=Decimal,
                          parse_constant=_reject_constant)

    async def get_json(self, url, **kwargs):
        return await self._json("get", url, **kwargs)

    async def post_json(self, url, **kwargs):
        return await self._json("post", url, **kwargs)


class ExecutionDepth:
    """One loop-owned provider; caches only public metadata, for `metadata_ttl`
    seconds (margin tables, which rarely change, for an hour)."""

    margin_ttl = 3600
    # BULK's risk surfaces are about 0.7 MB a market and change with its regime.
    surface_ttl = 600

    def __init__(self, clients: dict[str, HttpClient], metadata_ttl: float = 60):
        self.metadata_ttl = metadata_ttl
        self.clients = clients
        self.binance = BinanceFuturesScraper(clients["binance_perp"])
        self.bybit = BybitPerpScraper(clients["bybit_perp"])
        self.lighter = LighterScraper(clients["lighter"])
        self.rise = RiseScraper(clients["rise"])
        self.extended = ExtendedScraper(clients["extended"])
        self._metadata = {}
        self._locks = {}

    async def _cached(self, key, load, ttl=None):
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            cached = self._metadata.get(key)
            if cached is not None and time.monotonic() - cached[0] < (ttl or self.metadata_ttl):
                return cached[1]
            value = await load()
            self._metadata[key] = (time.monotonic(), value)
            return value

    async def fetch(self, venue: str, symbol: str) -> DepthBook:
        if venue.startswith("hyperliquid"):
            return await self._hyperliquid(venue, symbol)
        handler = {
            "binance_perp": self._binance, "bybit_perp": self._bybit,
            "lighter": self._lighter, "extended": self._extended,
            "rise": self._rise, "bullet": self._bullet, "bulk": self._bulk,
            "phoenix": self._phoenix, "qfex": self._qfex, "backpack": self._backpack,
        }.get(venue)
        if handler is None:
            raise DepthUnavailable("Public perpetual depth is unsupported for this venue.")
        return await handler(venue, symbol)

    async def margin(self, venue: str, symbol: str) -> MarginSchedule:
        """The venue's published margin tiers for one market, normalised."""
        handler = {
            "binance_perp": self._binance_margin, "bybit_perp": self._bybit_margin,
            "hyperliquid": self._hyperliquid_margin, "lighter": self._lighter_margin,
            "extended": self._extended_margin, "rise": self._rise_margin,
            "bullet": self._bullet_margin, "bulk": self._bulk_margin,
            "phoenix": self._phoenix_margin, "qfex": self._qfex_margin,
            "backpack": self._backpack_margin,
        }.get(venue)
        if handler is None:
            raise DepthUnavailable("Public margin rules are unsupported for this venue.")
        return await handler(venue, symbol)

    # ---- shared market metadata: one cached read serves depth and margin ----

    async def _hl_meta(self, dex):
        """A DEX's markets and its collateral, out of one read for every DEX."""
        def info(kind):
            return lambda: self.clients["hyperliquid"].post_json(
                f"{HyperliquidScraper.base_url}/info", json={"type": kind}, weight=20)
        for meta in await self._cached("hl", info("allPerpMetas")):
            if meta["universe"] and HyperliquidScraper._dex_for_symbol(meta["universe"][0]["name"]) == dex:
                break
        else:
            raise DepthUnavailable("Hyperliquid lists no market of this deployer.")
        if not dex:
            return meta, "USDC"
        spot = await self._cached("hl_spot", info("spotMeta"))
        tokens = {int(row["index"]): row["name"] for row in spot["tokens"]}
        return meta, currency(tokens[int(meta["collateralToken"])])

    async def _lighter_markets(self, venue):
        return await self._cached(venue, lambda: self.lighter._market_map(refresh=True))

    async def _extended_market(self, venue, symbol):
        async def load():
            return _unwrap(await self.clients[venue].get_json(
                f"{ExtendedScraper.base_url}/api/v1/info/markets", params={"market": symbol}))
        return one_market(await self._cached((venue, symbol), load), "name", symbol)

    async def _rise_markets(self, venue):
        return await self._cached(venue, lambda: self.rise._market_map(refresh=True))

    async def _phoenix_markets(self, venue):
        return await self._cached(venue, lambda: self.clients[venue].get_json(
            f"{PhoenixScraper.base_url}/v1/view/exchange/markets"))

    async def _qfex_refdata(self, venue):
        async def load():
            payload = await self.clients[venue].get_json(f"{QfexScraper.base_url}/refdata",
                                                         params={"api_version": QfexScraper.API_VERSION})
            return payload["data"]
        return await self._cached(venue, load)

    async def _backpack_markets(self, venue):
        return await self._cached(venue, lambda: self.clients[venue].get_json(
            f"{BackpackScraper.base_url}/api/v1/markets"))

    # ---- margin tables --------------------------------------------------------

    @staticmethod
    def _schedule(venue, symbol, tiers, source, source_url=None, notes=(), **options):
        if not tiers:
            raise DepthUnavailable("Public margin tiers are empty.")
        return MarginSchedule(venue, symbol, tuple(tiers), source, source_url, tuple(notes), **options)

    async def _binance_margin(self, venue, symbol):
        native = self.binance.to_native(symbol)
        rows = BINANCE_BRACKETS.get(native)
        if rows is None:
            raise DepthUnavailable("Binance margin brackets are not on file for this market.")
        tiers = [MarginTier(Decimal(cap), Decimal(leverage), Decimal(rate), Decimal(cum))
                 for cap, leverage, rate, cum in rows]
        return self._schedule(venue, symbol, tiers, f"Binance Leverage & Margin page, copied {BINANCE_BRACKETS_CHECKED}",
                              BINANCE_BRACKETS_URL, ("Brackets need a signed API key, so they are a dated copy of Binance's public table.",
                                                     "USDT-margined: USDC collateral needs Binance's Multi-Assets mode.",
                                                     "Binance caps leverage at 20x for futures accounts in their first 30 days."))

    async def _bybit_margin(self, venue, symbol):
        native = self.bybit.to_native(symbol)
        async def load():
            return (await self.bybit._get("/v5/market/risk-limit",
                                          {"category": "linear", "symbol": native}))["list"]
        rows = sorted((row for row in await self._cached((venue, "risk-limit", native), load, self.margin_ttl)
                       if row.get("symbol") == native), key=lambda row: margin_number(row["riskLimitValue"]))
        tiers = [MarginTier(margin_number(row["riskLimitValue"]), margin_number(row["maxLeverage"]),
                            margin_number(row["maintenanceMargin"]), margin_number(row.get("mmDeduction"), zero=True))
                 for row in rows]
        return self._schedule(venue, symbol, tiers, "Bybit public risk-limit tiers",
                              "https://www.bybit.com/en/help-center/article/Risk-Limit-Perpetual-and-Expiry-Contracts",
                              ("USDT-margined: USDC collateral needs Bybit's Unified Trading Account.",))

    async def _hyperliquid_margin(self, venue, symbol):
        meta, _accounting = await self._hl_meta("")
        market = one_market(meta["universe"], "name", symbol)
        table_id = int(market["marginTableId"])
        # Documented: table ids below 50 are a single tier at that leverage.
        rows = ([{"lowerBound": "0", "maxLeverage": table_id}] if table_id < 50
                else dict(meta["marginTables"])[table_id]["marginTiers"])
        floors = [margin_number(str(row["lowerBound"]), zero=True) for row in rows]
        leverages = [margin_number(str(row["maxLeverage"])) for row in rows]
        # Maintenance is half the initial margin rate at the tier's maximum leverage.
        rates = [1 / (2 * leverage) for leverage in leverages]
        cuts = deductions(rates, floors)
        tiers = [MarginTier(floors[index + 1] if index + 1 < len(rows) else None,
                            leverages[index], rates[index], cuts[index]) for index in range(len(rows))]
        return self._schedule(venue, symbol, tiers, "Hyperliquid public margin tables",
                              "https://hyperliquid.gitbook.io/hyperliquid-docs/trading/margin-tiers")

    async def _lighter_margin(self, venue, symbol):
        markets = await self._lighter_markets(venue)
        if symbol not in markets:
            raise DepthUnavailable("Public perpetual market metadata is missing.")
        _market_id, _kind, market = markets[symbol]
        # Fractions are in units of 1/10,000 of notional.
        minimum = margin_number(str(market["min_initial_margin_fraction"]))
        default = margin_number(str(market["default_initial_margin_fraction"]))
        closeout = margin_number(str(market["closeout_margin_fraction"])) / 10000
        tier = MarginTier(None, 10000 / minimum, margin_number(str(market["maintenance_margin_fraction"])) / 10000)
        return self._schedule(venue, symbol, [tier], "Lighter public market details",
                              "https://docs.lighter.xyz/trading/liquidations-and-llp-insurance-fund",
                              (f"Accounts start at {10000 / default:.0f}x until a leverage is set.",
                               f"Partial liquidation starts at maintenance margin; full liquidation at {closeout:.2%}."))

    async def _extended_market_margin(self, market, venue, symbol):
        config = market["tradingConfig"]
        rows = sorted((row for row in config["riskFactorConfig"] if row.get("isAvailableForUsers", True) is not False),
                      key=lambda row: margin_number(row["upperBound"]))
        # A bracket's risk factor is its minimum initial margin rate; maintenance is half of it.
        tiers = [MarginTier(margin_number(row["upperBound"]), 1 / margin_number(row["riskFactor"]),
                            margin_number(row["riskFactor"]) / 2) for row in rows]
        return self._schedule(venue, symbol, tiers, "Extended public market risk factors",
                              "https://docs.extended.exchange/extended-resources/trading/crypto-markets/margin-schedule",
                              ("The whole position takes its bracket's rate, so maintenance margin steps up at bracket edges.",))

    async def _extended_margin(self, venue, symbol):
        return await self._extended_market_margin(await self._extended_market(venue, symbol), venue, symbol)

    async def _rise_margin(self, venue, symbol):
        market = (await self._rise_markets(venue)).get(symbol)
        if market is None:
            raise DepthUnavailable("Public perpetual market metadata is missing.")
        config = market["config"]
        rate = 1 / margin_number(str(config["maintenance_margin_factor"]))
        tier = MarginTier(None, margin_number(str(config["max_leverage"])), rate)
        return self._schedule(venue, symbol, [tier], "RISEx public market config",
                              "https://docs.risechain.com/docs/risex/trading/margin",
                              (f"Partial liquidation starts at maintenance margin; full liquidation at {rate * 2 / 3:.2%}.",))

    async def _bullet_margin(self, venue, symbol):
        brackets = await self._cached((venue, "brackets"), lambda: self.clients[venue].get_json(
            f"{BulletScraper.base_url}/fapi/v1/leverageBracket"), self.margin_ttl)
        entry = one_market(brackets, "symbol", symbol)
        tiers = []
        for row in sorted(entry["brackets"], key=lambda row: margin_number(str(row["notionalFloor"]), zero=True)):
            cap = margin_number(str(row["notionalCap"]))
            tiers.append(MarginTier(None if cap >= UNBOUNDED_CAP else cap, margin_number(str(row["initialLeverage"])),
                                    margin_number(str(row["maintMarginRatio"])), margin_number(str(row["cum"]), zero=True)))
        return self._schedule(venue, symbol, tiers, "Bullet public leverage brackets",
                              "https://docs.bullet.xyz/exchange/trading/unified-margin-engine")

    async def _bulk_margin(self, venue, symbol):
        http = self.clients[venue]
        payload = await self._cached((venue, "surfaces", symbol), lambda: http.get_json(
            f"{BulkScraper.base_url}/riskSurfaces", params={"market": symbol}), self.surface_ttl)
        ticker = await self._cached((venue, "ticker", symbol), lambda: http.get_json(
            f"{BulkScraper.base_url}/ticker/{quote(symbol, safe='')}"))
        if payload.get("symbol") != symbol:
            raise DepthUnavailable("Public risk surfaces do not match the requested market.")
        regime = int(ticker.get("regime", payload["liveRegime"]))
        age = int(ticker.get("regimeDt", 0))
        surface = next((row for row in payload["surfaces"] if int(row["regime"]) == regime), None)
        if surface is None:
            raise DepthUnavailable("Public risk surfaces lack the live regime.")

        def rate(cell):
            # Rates age from mmrO at the regime's start towards mmrE, as in
            # BULK's own calculator (which reads p = 0 as 0.99).
            origin, end = margin_number(str(cell["mmrO"])), margin_number(str(cell["mmrE"]))
            decay = margin_number(str(cell["p"]), zero=True) or Decimal("0.99")
            return end + (origin - end) * decay ** age

        curve = payload["leverage"]
        risk = BulkRisk(
            base=symbol.split("-", 1)[0],
            notionals=tuple(margin_number(str(value)) for value in surface["notionals"]),
            leverages=tuple(margin_number(str(value)) for value in surface["leverage"]),
            buy=tuple(tuple(rate(cell) for cell in row) for row in surface["buy"]),
            sell=tuple(tuple(rate(cell) for cell in row) for row in surface["sell"]),
            leverage_min=margin_number(str(curve["min"])), leverage_max=margin_number(str(curve["max"])),
            notional_0=margin_number(str(curve["notional_0"]), zero=True),
            notional_half=margin_number(str(curve["notional_half"])),
            correlations={str(pair): correlation(rho) for pair, rho in payload.get("corrs", [])},
            regime=regime,
        )
        return MarginSchedule(venue, symbol, (), "BULK public risk surfaces",
                              "https://docs.bulk.trade/bulk-exchange/Margin",
                              ("Portfolio margin at BULK's current volatility regime; positions offset by its published correlations.",
                               "BULK publishes no initial-margin formula: its leverage curve sets the minimum capital.",
                               "Computed like BULK's published calculator; its engine's correlation discount is undocumented and not applied."),
                              bulk=risk)

    async def _phoenix_margin(self, venue, symbol):
        market = one_market(await self._phoenix_markets(venue), "symbol", symbol)
        # Tiers cap the position in base lots, 10^baseLotsDecimals to a coin.
        lots = Decimal(10) ** int(market["baseLotsDecimals"])
        # Maintenance is this share of initial margin, size / the tier's maximum leverage.
        share = margin_number(str(market["riskFactors"]["maintenanceBps"])) / 10000
        tiers = []
        for row in sorted(market["leverageTiers"], key=lambda row: margin_number(str(row["maxSizeBaseLots"]))):
            leverage = margin_number(str(row["maxLeverage"]))
            tiers.append(MarginTier(margin_number(str(row["maxSizeBaseLots"])) / lots, leverage, share / leverage))
        isolated = market.get("isolatedOnly") is True
        notes = [f"Tiers cap position size in coins, not value; maintenance is {share:.0%} of initial margin (size ÷ the tier's maximum leverage)."]
        if isolated:
            notes.append("Isolated margin only: this market's collateral backs no other position.")
        return self._schedule(venue, symbol, tiers, "Phoenix public market parameters",
                              "https://docs.phoenix.trade/phoenix/margin-and-risk/margin-math", notes,
                              quantity_caps=True, isolated=isolated)

    async def _qfex_margin(self, venue, symbol):
        market = one_market(await self._qfex_refdata(venue), "symbol", symbol)
        leverage = margin_number(str(market["default_max_leverage"]))
        # Initial margin is 1 / the chosen leverage and maintenance two-thirds
        # of it, so the maximum leverage asks the least of both.
        tier = MarginTier(None, leverage, 2 / (3 * leverage))
        return self._schedule(venue, symbol, [tier], "QFEX public reference data",
                              "https://docs.qfex.com/qfex/definitions",
                              ("Maintenance margin is two-thirds of initial margin at the leverage you choose; the maximum leverage is assumed.",
                               "Per-symbol position limits, cut to 50% overnight and 10% at weekends while the reference market is closed, are not modelled."),
                              isolated=market.get("isolated_only") is True)

    async def _backpack_margin(self, venue, symbol):
        market = one_market(await self._backpack_markets(venue), "symbol", symbol)
        if any(market[name]["type"] != "sqrt" for name in ("imfFunction", "mmfFunction")):
            raise DepthUnavailable("Unrecognized public margin function.")
        initial, maintenance = (
            (margin_number(market[name]["base"]), margin_number(market[name]["factor"]))
            for name in ("imfFunction", "mmfFunction"))

        def fraction(function, notional):
            base, factor = function
            return max(base, factor * notional.sqrt())

        # Both fractions are flat to a size, then grow with the square root of
        # the position's value. Tiers 2% apart, each priced at its upper end,
        # follow that curve and overstate it by at most 1%, up to the size
        # whose initial margin is the whole position.
        cap = min((base / factor) ** 2 for base, factor in (initial, maintenance))
        largest = 1 / initial[1] ** 2
        tiers = []
        while True:
            tiers.append(MarginTier(cap, 1 / fraction(initial, cap), fraction(maintenance, cap)))
            if cap >= largest:
                break
            cap = min(cap * Decimal("1.02"), largest)
        return self._schedule(venue, symbol, tiers, "Backpack public market parameters",
                              "https://guide.backpack.exchange/trading/futures-specs",
                              ("Margin rises with the square root of position value; followed here in 2% steps, which overstate it by at most 1%.",
                               "Open-interest limits, which can stop a large position being opened, are not modelled."))

    @staticmethod
    def _book(venue, symbol, quote_currency, payload, bid_key, ask_key,
              price_key, quantity_key, *, venue_at=None, notes=(),
              max_quantity=None, max_quote_notional=None,
              cap=None, full_book=False, whole=None, grouped=()):
        """A side is the venue's whole displayed book when the response always
        is (`full_book`) or has fewer rows than the request's `cap`; `whole`
        overrides both where the venue reports its own totals. Otherwise a
        side may be a slice, and a size it cannot fill gets a cost floor."""
        received = datetime.now(timezone.utc)
        bids = levels(payload[bid_key], price_key, quantity_key, bids=True)
        asks = levels(payload[ask_key], price_key, quantity_key, bids=False)
        if not bids or not asks:
            raise DepthUnavailable("Public depth has an empty side.")
        if bids[0].price > asks[0].price:
            raise DepthUnavailable("Public depth is crossed.")
        if whole is None:
            whole = tuple(full_book or (cap is not None and len(payload[key]) < cap)
                          for key in (bid_key, ask_key))
        return DepthBook(venue=venue, symbol=symbol, quote_currency=currency(quote_currency),
                         captured_at=received, bids=bids, asks=asks, venue_at=venue_at,
                         max_quantity=max_quantity, max_quote_notional=max_quote_notional,
                         notes=tuple(notes), whole_bids=whole[0], whole_asks=whole[1],
                         grouped=tuple(grouped))

    async def _binance(self, venue, symbol):
        native = self.binance.to_native(symbol)
        base_url = f"{self.binance.base_url}/fapi/v1"
        market = one_market(await self._exchange_info(venue, base_url), "symbol", native)
        # TradFi perpetuals (gold, equities) carry Binance's own contract type.
        if market.get("status") != "TRADING" or market.get("contractType") not in ("PERPETUAL", "TRADIFI_PERPETUAL"):
            raise DepthUnavailable("Market is not an active perpetual.")
        quote_currency = currency(market["quoteAsset"])
        identity(native, market["baseAsset"] + quote_currency)
        payload = await self.clients[venue].get_json(
            f"{base_url}/depth", params={"symbol": native, "limit": "1000"}, weight=20)
        if "symbol" in payload:
            identity(payload["symbol"], native)
        return self._book(venue, symbol, quote_currency, payload, "bids", "asks", 0, 1,
                          venue_at=source_time(payload.get("T", payload.get("E")), "ms"),
                          max_quantity=self._filter_limits(market), cap=1000,
                          notes=("Up to 1000 visible price levels per side; request weight 20. RPI orders excluded.",))

    async def _bybit(self, venue, symbol):
        native = self.bybit.to_native(symbol)
        async def load():
            return (await self.bybit._get("/v5/market/instruments-info",
                                          {"category": "linear", "symbol": native}))["list"]
        market = one_market(await self._cached((venue, native), load), "symbol", native)
        if market.get("status") != "Trading" or market.get("contractType") != "LinearPerpetual":
            raise DepthUnavailable("Market is not an active linear perpetual.")
        quote_currency = currency(market["quoteCoin"])
        identity(native, market["baseCoin"] + quote_currency)
        payload = await self.bybit._get("/v5/market/orderbook",
                                        {"category": "linear", "symbol": native, "limit": "1000"})
        identity(payload["s"], native)
        return self._book(venue, symbol, quote_currency, payload, "b", "a", 0, 1,
                          venue_at=source_time(payload.get("cts", payload.get("ts")), "ms"),
                          max_quantity=optional_limit(market.get("lotSizeFilter", {}).get("maxMktOrderQty")),
                          cap=1000, notes=("Up to 1000 visible price levels per side; RPI orders excluded.",))

    async def _hyperliquid(self, venue, symbol):
        dex = HyperliquidScraper._dex_for_symbol(symbol)
        if (venue == "hyperliquid" and dex) or (venue != "hyperliquid" and dex != venue.removeprefix("hyperliquid_")):
            raise DepthUnavailable("Hyperliquid deployer identity does not match the requested listing.")
        http = self.clients["hyperliquid"]
        meta, accounting = await self._hl_meta(dex)
        market = one_market(meta["universe"], "name", symbol)
        if market.get("isDelisted", False):
            raise DepthUnavailable("Market is delisted.")
        notes = ["Full-precision snapshot of at most 20 price levels per side. Beyond them the walk "
                 "continues on Hyperliquid's price-grouped books (4, then 3 significant figures), each "
                 "group taken at its worst price, so such an estimate can only overstate the cost."]
        max_notional = None
        fee_factor = None
        if dex:
            notes.append(f"HIP-3 {dex} prices and order notionals use {accounting} accounting; collateral metadata is resolved separately from native oracle conventions.")
            scale = market.get("deployerFeeScale")
            if scale is not None:
                growth = market.get("growthMode") == "enabled"
                fee_factor = hip3_fee_factor(number(scale), growth)
                notes.append(f"Fee: deployer fee scale {scale}, growth mode {'on' if growth else 'off'}, "
                             f"so {fee_factor:g} times the deployer's standard taker rate.")
        else:
            oracle = "USDC" if symbol in ("HYPE", "PURR") else "USDT"
            notes.append(f"Native {oracle}-oracle contract, USDC price/PnL and order-notional accounting. Quanto settlement applies no USDC/USDT conversion; USD FX is reference valuation only.")
            leverage = number(market["maxLeverage"])
            max_notional = Decimal("30000000" if leverage >= 25 else "5000000" if leverage >= 20 else "2000000" if leverage >= 10 else "500000")
            notes.append("Native MARKET-order value cap follows contract specifications and the market's maximum leverage, not the chosen account leverage.")
        async def l2_book(sig_figs=None):
            request = {"type": "l2Book", "coin": symbol}
            if sig_figs is not None:
                request["nSigFigs"] = sig_figs
            payload = await http.post_json(f"{HyperliquidScraper.base_url}/info", json=request, weight=2)
            identity(payload["coin"], symbol)
            if len(payload["levels"]) != 2:
                raise DepthUnavailable("Invalid public depth structure.")
            return payload
        exact = asyncio.ensure_future(l2_book())
        coarse = await asyncio.gather(*(l2_book(n) for n in HL_GROUPED_SIG_FIGS), return_exceptions=True)
        payload = await exact
        sides = payload["levels"]
        book = self._book(venue, symbol, accounting, {"bids": sides[0], "asks": sides[1]},
                          "bids", "asks", "px", "sz", venue_at=source_time(payload.get("time"), "ms"),
                          max_quote_notional=max_notional, cap=20, notes=notes)
        grouped = []
        for sig_figs, result in zip(HL_GROUPED_SIG_FIGS, coarse):
            if isinstance(result, BaseException):
                continue
            try:
                bids = levels(result["levels"][0], "px", "sz", bids=True)
                asks = levels(result["levels"][1], "px", "sz", bids=False)
            except DepthUnavailable:
                continue
            # Groups are labelled by their worst price for a taker; anything else
            # would make the walk optimistic, so it is not used.
            if bids and asks and bids[0].price <= book.bids[0].price and asks[0].price >= book.asks[0].price:
                grouped.append(GroupedBook(sig_figs, bids, asks))
        return replace(book, grouped=tuple(grouped), fee_factor=fee_factor)

    async def _lighter(self, venue, symbol):
        markets = await self._lighter_markets(venue)
        if symbol not in markets:
            raise DepthUnavailable("Public perpetual market metadata is missing.")
        market_id, kind, market = markets[symbol]
        if (kind != MarketType.PERP or market.get("status") not in (None, "active", "ACTIVE")
                or market.get("is_frozen", False)
                or market.get("market_config", {}).get("force_reduce_only", False)):
            raise DepthUnavailable("Market is not an active perpetual.")
        identity(market["symbol"], symbol)
        payload = await self.clients[venue].get_json(f"{self.lighter.base_url}/api/v1/orderBookOrders",
                                             params={"market_id": str(market_id), "limit": "250"})
        if payload.get("code") != 200:
            raise DepthUnavailable("Public depth provider rejected the request.")
        if "market_id" in payload:
            identity(str(payload["market_id"]), str(market_id))
        for side in ("bids", "asks"):
            for row in payload[side]:
                if "market_id" in row:
                    identity(str(row["market_id"]), str(market_id))
        return self._book(venue, symbol, "USDC", payload, "bids", "asks", "price", "remaining_base_amount", cap=250,
                          notes=("Up to 250 individual orders per side, combined at equal prices; remaining human base amounts, not initial amounts or integer transaction units.",
                                 "USDC perpetual price accounting; quote_asset_id is not a spot-token denomination. No source snapshot time; receipt time only.",
                                 "Reported order totals are not treated as proof of full-book coverage."))

    async def _extended(self, venue, symbol):
        market = await self._extended_market(venue, symbol)
        rfq = market.get("isRfq")
        if not isinstance(rfq, bool):
            raise DepthUnavailable("Market does not say whether it trades by order book or by quote.")
        # Extended's documentation says a market flagged off-hours is closed,
        # but its 24/7 markets are flagged too and trade on: over 27 minutes of
        # Saturday 26 December 2026, 28 trades went through on them while
        # flagged, and none on the 61 flagged markets with limited hours.
        closed = market.get("isOffHours", False) and market.get("tradingHours") != "CONTINUOUS"
        if market.get("active") is not True or market.get("status") != "ACTIVE" or closed:
            raise DepthUnavailable("Market is suspended, inactive or outside trading hours.")
        if market.get("type") != "PERPETUAL":
            raise DepthUnavailable("Market is not a perpetual.")
        accounting = currency(market["collateralAssetName"])
        identity(symbol, market["assetName"] + "-" + accounting)
        payload = await self.extended.fetch_book(symbol)
        notes = [f"Market metadata denotes prices/order values in {accounting}; this is not a collateral-token FX peg.",
                 "The whole displayed book, read from Extended's live stream: its once-a-minute snapshot and every change since. Current on receipt; there is no single book time."]
        if rfq:
            notes.insert(0, "Request for quote (RFQ): these are market makers' indicative prices, not resting orders. "
                            "A market order is offered to them for about a second, walking from the best quote towards "
                            "the worst price you accept, and is cancelled if none takes it.")
        book = self._book(venue, symbol, accounting, payload, "bid", "ask", 0, 1, full_book=True,
                          max_quote_notional=optional_limit(market.get("tradingConfig", {}).get("maxMarketOrderValue")),
                          notes=notes)
        return replace(book, quoted=rfq)

    async def _rise(self, venue, symbol):
        markets = await self._rise_markets(venue)
        market = markets.get(symbol)
        if market is None:
            raise DepthUnavailable("Public perpetual market metadata is missing.")
        identity(market["config"]["name"], symbol)
        if not self.rise._is_live(market) or market.get("post_only", False) or market.get("reduce_only", False):
            raise DepthUnavailable("Market is inactive or restricted to non-market orders.")
        accounting = currency(market["quote_asset_symbol"])
        if "/" in symbol:
            identity(symbol.rsplit("/", 1)[1], accounting)
        base = market["base_asset_symbol"]
        if base not in (symbol, symbol.split("/", 1)[0]):
            raise DepthUnavailable("Contradictory market base denomination.")
        market_id = str(market["market_id"])
        payload = await self.clients[venue].get_json(f"{self.rise.base_url}/v1/orderbook",
                                                    params={"market_id": market_id, "limit": "250"})
        book = payload["data"]
        identity(str(book["market_id"]), market_id)
        totals, whole = [], []
        for side in ("bids", "asks"):
            total = book.get(f"total_{side}")
            if total is not None:
                parsed = int(total)
                if isinstance(total, bool) or str(parsed) != str(total) or parsed < len(book[side]):
                    raise DepthUnavailable("Contradictory full-book level count.")
                totals.append(f"{side}: {len(book[side])} captured of {parsed} reported price levels")
            whole.append(len(book[side]) == parsed if total is not None else len(book[side]) < 250)
        return self._book(venue, symbol, accounting, book, "bids", "asks", "price", "quantity", whole=tuple(whole),
                          notes=("Up to 250 price levels per side; human quantities are not divided by 10^18. No source snapshot time; receipt time only.", *totals))

    async def _exchange_info(self, venue, base_url):
        info = await self._cached(venue, lambda: self.clients[venue].get_json(f"{base_url}/exchangeInfo"))
        return info if isinstance(info, list) else info["symbols"]

    @staticmethod
    def _filter_limits(market):
        maximum = None
        for row in market.get("filters", []):
            if row.get("filterType") == "MARKET_LOT_SIZE":
                maximum = optional_limit(row.get("maxQty"))
        return maximum

    async def _bullet(self, venue, symbol):
        base_url = f"{BulletScraper.base_url}/fapi/v1"
        market = one_market(await self._exchange_info(venue, base_url), "symbol", symbol)
        if market.get("status") != "TRADING":
            raise DepthUnavailable("Market is suspended or inactive.")
        accounting = currency(market["quoteAsset"])
        # Bullet's symbol suffix may be USD while quoteAsset is USDT; the
        # authoritative quote field must not be replaced with marginAsset.
        identity(symbol.split("-", 1)[0], market["baseAsset"])
        payload = await self.clients[venue].get_json(f"{base_url}/depth", params={"symbol": symbol, "limit": "1000"})
        if "symbol" in payload:
            identity(payload["symbol"], symbol)
        raw_times = ", ".join(f"{key}={number(payload[key])}" for key in ("E", "T") if key in payload)
        return self._book(venue, symbol, accounting, payload, "bids", "asks", 0, 1,
                          max_quantity=self._filter_limits(market), cap=1000,
                          notes=(f"Current exchangeInfo quotes {accounting}, distinct from settlement/margin {market.get('marginAsset', 'unspecified')}.",
                                 f"Current live REST documentation allows up to 1000 levels per side; provider-polled snapshot. Raw {raw_times or 'E/T absent'}; source time units unverified, so receipt time only.",
                                 "[INFERENCE] Human base size follows the published Binance FAPI-compatible contract and fractional BTC sizes in the official SDK; the depth schema does not separately name quantity units."))

    async def _bulk(self, venue, symbol):
        market = one_market(await self._exchange_info(venue, BulkScraper.base_url), "symbol", symbol)
        if market.get("status") != "TRADING":
            raise DepthUnavailable("Market is suspended or inactive.")
        accounting = currency(market["quoteAsset"])
        # '-USD' is the market name, not a substitute for current quoteAsset.
        identity(symbol.split("-", 1)[0], market["baseAsset"])
        payload = await self.clients[venue].get_json(f"{BulkScraper.base_url}/l2book",
                              params={"type": "l2book", "coin": symbol, "nlevels": "1000"})
        identity(payload["symbol"], symbol)
        if payload.get("updateType") != "snapshot" or len(payload["levels"]) != 2:
            raise DepthUnavailable("Provider did not return a complete snapshot envelope.")
        stamp = payload.get("timestamp")
        # Live ns epochs contradict the docs' ms description. Recognize only
        # these evidenced two units, validate epoch range, preserve ns in notes.
        unit = "ns" if stamp is not None and number(stamp) >= Decimal("1000000000000000000") else "ms"
        return self._book(venue, symbol, accounting,
                          {"bids": payload["levels"][0], "asks": payload["levels"][1]},
                          "bids", "asks", "px", "sz", venue_at=source_time(stamp, unit),
                          max_quantity=self._filter_limits(market), cap=1000,
                          notes=(f"Current exchangeInfo price denomination is {accounting}, distinct from USDC settlement; no stablecoin peg.",
                                 "Requested 1000 price levels per side, not a documented server maximum. Human REST sizes are not multiplied/divided by 10^4.",
                                 (f"Source timestamp {stamp} interpreted as {unit}; observed ns epochs differ from the documentation's ms description."
                                  if stamp is not None else "No source snapshot timestamp; receipt time only.")))

    async def _phoenix(self, venue, symbol):
        market = one_market(await self._phoenix_markets(venue), "symbol", symbol)
        if market.get("marketStatus") != "active":
            raise DepthUnavailable("Market is not active for market orders.")
        # include_splines folds market makers' spline liquidity into the levels,
        # as Phoenix's engine matches against both.
        payload = await self.clients[venue].get_json(
            f"{PhoenixScraper.base_url}/v1/view/orderbook/{quote(symbol, safe='')}",
            params={"include_splines": "true"})
        identity(payload.get("symbol"), symbol)
        notes = ["Full visible book, resting orders and spline liquidity combined; USDC prices, PnL and fees. "
                 "The book carries a Solana slot, not a time: receipt time only."]
        session = market.get("commodityMetadata") or {}
        if session.get("isCommodity"):
            notes.append("Outside its reference market's hours Phoenix prices this market internally and fills only "
                         "within 1 ÷ its maximum leverage of the last external price.")
            if session.get("isAfterHours"):
                notes.append("Closed period now: the book shows only the levels inside that price band.")
        return self._book(venue, symbol, "USDC", payload, "bids", "asks", 0, 1, full_book=True, notes=notes)

    async def _qfex(self, venue, symbol):
        market = one_market(await self._qfex_refdata(venue), "symbol", symbol)
        if market.get("status") != "ACTIVE" or "MARKET" not in market.get("order_types", ()):
            raise DepthUnavailable("Market is not active for market orders.")
        accounting = currency(market["quote_asset"])
        identity(symbol, f"{market['base_asset']}-{accounting}")
        payload = await self.clients[venue].get_json(
            f"{QfexScraper.base_url}/md/orderbook/{quote(symbol, safe='')}",
            params={"api_version": QfexScraper.API_VERSION})
        identity(payload.get("ticker_id"), symbol)
        book = {side: without_empty(payload[side], 1) for side in ("bids", "asks")}
        # Twenty rows, emptied ones included, is the cap; fewer is the whole book.
        whole = tuple(len(payload[side] or ()) < 20 for side in ("bids", "asks"))
        return self._book(venue, symbol, accounting, book, "bids", "asks", 0, 1,
                          venue_at=source_time(payload.get("timestamp"), "ms"),
                          max_quantity=optional_limit(market.get("max_quantity")), whole=whole,
                          notes=("REST snapshots show at most 20 resting price levels per side (observed; the depth is undocumented), "
                                 "plus emptied levels listed at zero size, which are skipped.",
                                 f"{accounting} prices, {market.get('margin_asset', 'unspecified')} margin and settlement.",
                                 "Orders priced beyond QFEX's dynamic price band are rejected; the band is not applied to this walk."))

    async def _backpack(self, venue, symbol):
        market = one_market(await self._backpack_markets(venue), "symbol", symbol)
        if market.get("marketType") != "PERP" or market.get("orderBookState") != "Open":
            raise DepthUnavailable("Market is not open for market orders.")
        payload = await self.clients[venue].get_json(
            f"{BackpackScraper.base_url}/api/v1/depth", params={"symbol": symbol, "limit": "1000"})
        filters = market["filters"]
        # A market order stops at a set distance from the best price and the
        # rest of it expires, so levels past that cannot be traded against.
        limits = {"bids": filters["price"].get("minImpactMultiplier"),
                  "asks": filters["price"].get("maxImpactMultiplier")}
        book = {side: within_reach(payload[side], 0, limit, bids=side == "bids") for side, limit in limits.items()}
        whole = tuple(len(book[side]) < len(payload[side]) or len(payload[side]) < 1000 for side in limits)
        return self._book(venue, symbol, market["quoteSymbol"], book, "bids", "asks", 0, 1,
                          venue_at=source_time(payload.get("timestamp"), "us"),
                          max_quantity=optional_limit(filters["quantity"].get("maxQuantity")), whole=whole,
                          notes=("Up to 1000 visible price levels per side.",
                                 f"A market order fills only down to {limits['bids']} or up to {limits['asks']} times the best price and the rest expires; levels past that are left out.",
                                 "Limits around the mark price are not applied to this walk."))
