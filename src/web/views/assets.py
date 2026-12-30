"""Asset pages: one asset on every exchange that lists it. The server writes the
figures into the page, so search engines and readers without JavaScript see
them too; the live tools it links to load theirs in the browser."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Hashable, Iterable, Mapping
from datetime import UTC, datetime, timedelta
from statistics import median
from typing import Any

from flask import Blueprint, abort, current_app, redirect, render_template, request, url_for

from core.dividends import PAYMENTS_FOR, Dividends, stock_symbols
from core.asset_summary import (
    QUOTE_SIZE, Quote, RoundTrip, funding_paid, newest_capture, quotes, round_trip,
)
from core.execution_fees import execution_listings
from core.execution_history import HISTORY_NOTIONALS, history_assets
from core.price_gaps import usual_gaps
from core.trade_links import trade_url
from data_collection.exchanges.registry import REGISTRY
from web.pictures import cost_picture, picture_response, picture_url
from web.referrals import referral_links
from web.views.api.common import _store, funding_table
from web.views.execution import execution_assets

bp = Blueprint("assets", __name__)

# Captures come every five minutes, so nothing here changes faster.
ASSET_TTL_SECONDS = 300

SIZES = tuple(int(size) for size in HISTORY_NOTIONALS)
INDEX_SIZES = SIZES[:2]
TYPICAL = timedelta(days=1)               # what "usually" covers
LATEST = timedelta(minutes=15)            # an older capture is not "now"
DEPTH_BPS = 25
FUNDING_DAYS = (1, 7, 30)

CLASS_NAMES = {"crypto": "Crypto", "commodity": "Commodities", "index": "Indices", "equity": "Stocks"}

Market = dict[str, Any]


def asset_slugs(registry) -> dict[str, str]:
    """The end of each asset page's address -> its asset."""
    return {asset.lower(): asset for asset in history_assets(registry)}


def _memo(key: Hashable, compute: Callable[[], Any]) -> Any:
    return current_app.extensions["asset_pages"].get(key, compute)


def funding_now() -> dict[tuple[str, str], dict[str, Any]]:
    """(exchange, symbol) -> its newest funding, open interest and volume."""
    def read() -> dict[tuple[str, str], dict[str, Any]]:
        return {(row["exchange"], row["symbol"]): {
            "apr_pct": float(row["apr_pct"]), "interval_hours": row["interval_hours"],
            "open_interest": None if row["oi_notional"] is None else float(row["oi_notional"]),
            "volume_24h": None if row["volume_24h"] is None else float(row["volume_24h"]),
        } for row in funding_table()}
    return _memo("funding", read)


def dividends() -> Dividends:
    """What is known of every stock's dividends (core/dividends.py)."""
    def read() -> Dividends:
        registry, store, now = current_app.extensions["symbols"], _store(), datetime.now(UTC)
        assets = history_assets(registry)
        return Dividends(registry, now, store.dividend_calendar(assets, (now - PAYMENTS_FOR).date()),
                         store.funding_series_multi(stock_symbols(registry, assets),
                                                    int(PAYMENTS_FOR.total_seconds() // 3600)))
    return _memo("dividends", read)


def asset_markets(registry, asset: str, costs: Iterable[Mapping[str, Any]]) -> list[Market]:
    """The asset's market on each compared exchange, with its newest funding
    and, from its ReadStorage.usual_costs rows, what it usually costs and how
    far its price usually sits from the middle exchange's."""
    asset_class = registry.metadata(asset).asset_class
    trips: dict[str, dict[int, RoundTrip]] = defaultdict(
        lambda: dict.fromkeys(SIZES, RoundTrip(None, problem="unavailable")))
    costs = list(costs)
    usual = usual_gaps(costs)
    for row in costs:
        trips[row["venue"]][row["notional_usd"]] = round_trip(row, asset_class)
    markets = []
    for venue, symbol in execution_listings(registry, asset).items():
        exchange = REGISTRY[venue].exchange.value
        identity = registry.venue_identity(exchange, symbol)
        markets.append({
            "venue": venue, "exchange": exchange, "symbol": symbol, "key": identity.key,
            "label": identity.label, "url": trade_url(exchange, symbol), "trips": trips[venue],
            "usual_gap_bps": usual.get(venue), "now": funding_now().get((exchange, symbol)),
        })
    return markets


def _by_cost(markets: list[Market], size: int) -> list[Market]:
    """The markets with a usual cost at one size, cheapest first."""
    return sorted((market for market in markets if market["trips"][size].usd is not None),
                  key=lambda market: market["trips"][size].usd)


def _total(markets: list[Market], figure: str) -> float | None:
    """A figure added up over the markets that report it, if any does."""
    values = [market["now"][figure] for market in markets if market["now"] and market["now"][figure] is not None]
    return sum(values) if values else None


def _middle_price(prices: Mapping[str, Quote]) -> float | None:
    return median(quote.mid for quote in prices.values()) if prices else None


def _liquidations(markets: list[Market], since: datetime) -> list[Market]:
    """The markets whose exchange publishes its liquidations, most liquidated
    since `since` first, with each side's count and total and the smallest one
    kept there."""
    sections = current_app.extensions["symbols_file"].venues
    sides = {(row["exchange"], row["symbol"], row["side"]): row
             for row in _memo("liquidations", lambda: _store().liquidation_totals(since))}
    published = []
    for market in markets:
        floor = sections.get(market["venue"], {}).get("liquidation_usd")
        if floor is None:
            continue
        long, short = (sides.get((market["exchange"], market["symbol"], side)) for side in ("long", "short"))
        published.append({**market, "floor": floor, "long": long, "short": short,
                          "liquidated": sum(side["notional"] for side in (long, short) if side)})
    return sorted(published, key=lambda market: -market["liquidated"])


def _asset_figures(asset: str) -> dict[str, Any]:
    """Everything one asset's page shows that is the same for every visitor."""
    registry, store, now = current_app.extensions["symbols"], _store(), datetime.now(UTC)
    day = now - TYPICAL
    markets = asset_markets(registry, asset, store.usual_costs([asset]))
    fills = newest_capture(store.recent_fills([asset], QUOTE_SIZE, now - LATEST))
    prices = quotes(fills, registry.metadata(asset).asset_class)
    depth = {row["venue"]: row for row in store.usual_depth(asset, DEPTH_BPS, day)}
    settled = defaultdict(list)
    for rate in store.settled_funding_rates(
        sorted({market["exchange"] for market in markets}), sorted({market["symbol"] for market in markets}),
        now - timedelta(days=max(FUNDING_DAYS)),
    ):
        settled[rate["exchange"], rate["symbol"]].append(rate)
    for market in markets:
        venue = market["venue"]
        market["price"] = prices.get(venue)
        market["depth"] = depth.get(venue)
        market["paid"] = funding_paid(settled[market["exchange"], market["symbol"]], venue, FUNDING_DAYS, now)

    cheapest = {size: _by_cost(markets, size) for size in SIZES}
    priced = [market for market in markets if market["price"] and market["price"].buy is not None]
    funded = [market for market in markets if market["now"]]
    return {
        # Cheapest $10K round trip first, then the exchanges without one.
        "markets": [*cheapest[QUOTE_SIZE],
                    *(market for market in markets if market["trips"][QUOTE_SIZE].usd is None)],
        "cheapest": cheapest,
        "captured_at": max((row["ts"] for row in fills), default=None),
        "price": _middle_price(prices),
        "priced_on": len(prices),
        "dividend": dividends().next(asset),
        "best_buy": min(priced, key=lambda market: market["price"].buy, default=None),
        "best_sell": max(priced, key=lambda market: market["price"].sell, default=None),
        "funding": sorted(funded, key=lambda market: -(market["now"]["open_interest"] or 0)),
        "open_interest": _total(markets, "open_interest"),
        "volume_24h": _total(markets, "volume_24h"),
        "liquidations": _liquidations(markets, day),
    }


def _index_rows() -> list[dict[str, Any]]:
    """Every asset's headline figures, busiest first within its class."""
    registry, store = current_app.extensions["symbols"], _store()
    captured = history_assets(registry)
    costs, fills = defaultdict(list), defaultdict(list)
    for row in store.usual_costs(captured):
        costs[row["asset"]].append(row)
    for row in store.recent_fills(captured, QUOTE_SIZE, datetime.now(UTC) - LATEST):
        fills[row["asset"]].append(row)

    rows = []
    for choice in execution_assets(registry):
        asset = choice["id"]
        if asset not in captured:
            continue
        markets = asset_markets(registry, asset, costs[asset])
        aprs = [market["now"]["apr_pct"] for market in markets if market["now"]]
        rows.append({
            **choice, "exchanges": {market["key"] for market in markets},
            "price": _middle_price(quotes(newest_capture(fills[asset]), choice["asset_class"])),
            "cheapest": {size: _by_cost(markets, size) for size in INDEX_SIZES},
            "funding": (min(aprs), max(aprs)) if aprs else None,
            "open_interest": _total(markets, "open_interest"), "volume_24h": _total(markets, "volume_24h"),
        })
    return sorted(rows, key=lambda row: (list(CLASS_NAMES).index(row["asset_class"]), -(row["volume_24h"] or 0)))


def _tools(asset: str) -> list[tuple[str, str]]:
    """The live tools, opened on this asset as the go-to prompt opens them."""
    tools = [("Live costs", "pages.execution"), ("Price chart", "pages.dashboard"),
             ("Funding history", "pages.funding"), ("Depth over time", "pages.depth"),
             ("Margin", "pages.margin")]
    if asset in current_app.extensions["flow_assets"]:
        tools.append(("Trade flow", "pages.flow"))
    return [(label, url_for(endpoint, args=asset)) for label, endpoint in tools]


@bp.get("/perps")
def former_index():
    """Links from before the front page was the assets."""
    return redirect(url_for("assets.index", **request.args.to_dict()), 301)


@bp.get("/")
def index():
    # The go-to prompt's `assets nvda` arrives as ?args=nvda.
    slugs = asset_slugs(current_app.extensions["symbols"])
    wanted = request.args.get("args", "").lower().split()
    if wanted and wanted[0] in slugs:
        return redirect(url_for("assets.asset", slug=wanted[0]))
    assets = _memo("index", _index_rows)
    return render_template("assets.html", assets=assets, class_names=CLASS_NAMES, sizes=INDEX_SIZES,
                           exchanges=len(set().union(*(asset["exchanges"] for asset in assets))))


@bp.get("/perps/<slug>")
def asset(slug: str):
    registry = current_app.extensions["symbols"]
    slugs = asset_slugs(registry)
    if slug.lower() not in slugs:
        abort(404)
    if slug not in slugs:                 # one address per page: /perps/NVDA is /perps/nvda
        return redirect(url_for("assets.asset", slug=slug.lower()), 301)
    asset_id = slugs[slug]
    metadata = registry.metadata(asset_id)
    figures = _memo(("asset", asset_id), lambda: _asset_figures(asset_id))
    return render_template(
        "asset.html", asset=asset_id, sizes=SIZES, funding_days=FUNDING_DAYS, depth_bps=DEPTH_BPS,
        name=asset_id if metadata.label == asset_id else f"{metadata.label} ({asset_id})",
        class_name=CLASS_NAMES[metadata.asset_class],
        related=[other for other in slugs.values()
                 if other != asset_id and registry.metadata(other).asset_class == metadata.asset_class],
        live_tools=_tools(asset_id), referrals=referral_links(),
        picture=picture_url("assets.picture", slug=slug) if len(figures["cheapest"][QUOTE_SIZE]) > 1 else None,
        **figures,
    )


@bp.get("/perps/<slug>/picture.png")
def picture(slug: str):
    """What a link to the asset's page shows: where it is cheapest to trade."""
    asset_id = asset_slugs(current_app.extensions["symbols"]).get(slug)
    if asset_id is None:
        abort(404)
    figures = _memo(("asset", asset_id), lambda: _asset_figures(asset_id))
    costs = [(market["label"], market["trips"][QUOTE_SIZE].usd) for market in figures["cheapest"][QUOTE_SIZE]]
    if not costs:
        abort(404)
    return picture_response(_memo(("picture", asset_id), lambda: cost_picture(asset_id, costs, datetime.now(UTC))))
