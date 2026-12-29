"""Price gaps: exchanges out of line with their own usual price, and what is
left of the difference after the cost of trading it.

The table comes from the stored captures, which read every exchange's book for
one asset at the same moment, every five minutes. One row can also be read live
from the exchanges, on demand.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

from flask import Blueprint, abort, current_app, render_template

from core.asset_summary import QUOTE_SIZE
from core.dividends import AHEAD, PAID_BPS, REMEMBERED
from core.execution_fees import execution_listings
from core.execution_history import captured_fills, history_assets
from core.price_gaps import HISTORY, STILL_FOR, newest_gap
from data_collection.execution_reader import ReaderFailure
from web.views.api.common import _store
from web.views.assets import LATEST, asset_markets, asset_slugs, dividends

bp = Blueprint("price_gaps", __name__)

TABLE_TTL_SECONDS = 60
LIVE_TTL_SECONDS = 15            # visitors checking the same asset share a reading
SCALE_BPS = 10                   # each end of the strip; 97% of prices sit within it


def _row(asset: str, fills: Iterable[Mapping[str, Any]], costs: Iterable[Mapping[str, Any]],
         live: bool = False) -> dict[str, Any] | None:
    """One asset as the table shows it, or None without two exchanges to
    compare. `fills` are its captures over HISTORY, the newest being shown."""
    registry = current_app.extensions["symbols"]
    metadata = registry.metadata(asset)
    markets = {market["venue"]: market for market in asset_markets(registry, asset, costs)}
    usual = {venue: market["usual_gap_bps"] for venue, market in markets.items()
             if market["usual_gap_bps"] is not None}
    gap = newest_gap(fills, usual, metadata.asset_class)
    if gap is None:
        return None
    pair, prices, beyond = gap.pair, gap.prices, gap.beyond
    low, high = (pick(beyond, key=lambda venue: prices[venue].mid) for pick in (min, max))
    buy, sell = markets[pair.buy], markets[pair.sell]
    funded = buy["now"] and sell["now"]
    dividend = dividends().current(asset) if pair.left_bps > 0 else None
    if dividend is not None:
        pair = replace(pair, dividend_bps=dividend.bps(prices[pair.buy].mid))
    return {
        "asset": asset, "label": metadata.label, "at": gap.at, "live": live, "pair": pair,
        # A gap that is only a dividend leaves nothing, rather than a loss.
        "left_bps": pair.left_bps if dividend is None else max(0.0, pair.left_bps),
        "dividend": dividend, "unsure": dividends().unsure(asset),
        "legs": [{"market": market, "price": price, "beyond": beyond[market["venue"]],
                  "stopped": market["venue"] in gap.stopped}
                 for market, price in ((buy, prices[pair.buy].buy), (sell, prices[pair.sell].sell))],
        # The long pays one rate and the short is paid the other.
        "funding_bps_a_day": (sell["now"]["apr_pct"] - buy["now"]["apr_pct"]) / 365 * 100 if funded else None,
        "low": markets[low], "high": markets[high],
        "apart_bps": (prices[high].mid / prices[low].mid - 1) * 10_000,
        "usually_apart_bps": usual[high] - usual[low],
        "dots": [{"key": markets[venue]["key"], "label": markets[venue]["label"], "beyond": away,
                  "picked": venue in (pair.buy, pair.sell), "off": abs(away) > SCALE_BPS,
                  "position": 50 + 50 * max(-1, min(1, away / SCALE_BPS))}
                 for venue, away in beyond.items()],
    }


def _table() -> list[dict[str, Any]]:
    """Every asset with a reading from the last few minutes, most left after
    costs first."""
    store, now = _store(), datetime.now(UTC)
    captured = history_assets(current_app.extensions["symbols"])
    fills, costs = defaultdict(list), defaultdict(list)
    for row in store.recent_fills(captured, QUOTE_SIZE, now - HISTORY):
        fills[row["asset"]].append(row)
    for row in store.usual_costs(captured):
        costs[row["asset"]].append(row)
    rows = [_row(asset, fills[asset], costs[asset]) for asset in captured]
    return sorted((row for row in rows if row and row["at"] >= now - LATEST),
                  key=lambda row: -row["left_bps"])


def _live_fills(asset: str) -> list[dict[str, Any]]:
    listings = execution_listings(current_app.extensions["symbols"], asset)
    snapshot = current_app.extensions["execution_reader"].capture(listings)
    return captured_fills(asset, listings, snapshot, QUOTE_SIZE)


@bp.get("/price-gaps")
def table():
    rows = current_app.extensions["price_gaps"].get("table", _table)
    return render_template("price_gaps.html", rows=rows, scale_bps=SCALE_BPS, size=QUOTE_SIZE,
                           still_minutes=int(STILL_FOR.total_seconds() // 60),
                           ahead_days=AHEAD.days, dividend_bps=PAID_BPS, dividend_days=REMEMBERED.days)


@bp.get("/price-gaps/<slug>/now")
def live_row(slug: str):
    """The asset's row from books read now, as markup: the table's own row, so
    there is one way to draw it."""
    asset = asset_slugs(current_app.extensions["symbols"]).get(slug)
    if asset is None:
        abort(404)

    def read() -> dict[str, Any] | None:
        store = _store()
        earlier = store.recent_fills([asset], QUOTE_SIZE, datetime.now(UTC) - HISTORY)
        return _row(asset, [*earlier, *_live_fills(asset)], store.usual_costs([asset]), live=True)

    try:
        row = current_app.extensions["live_price_gaps"].get(asset, read)
    except ReaderFailure:
        row = None
    if row is None:
        abort(503, "The exchanges could not be read just now.")
    return render_template("_price_gap_row.html", row=row), {
        "Cache-Control": "no-store", "X-Robots-Tag": "noindex"}
