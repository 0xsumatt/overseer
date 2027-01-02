"""Funding endpoints: the latest funding table and funding-rate history."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from flask import current_app, jsonify, request
from core.positions import asset_id
from core.symbols import VENUE_NAMES
from web.market_board import board, stock_dividends, untracked_markets
from web.views.api.common import _float_or_none, _store, bp, funding_table, int_arg
from web.views.assets import dividends


def _apr_pct(r) -> float:
    return float(r["rate"]) * 8760 / r["interval_hours"] * 100


@bp.get("/funding")
def funding():
    """The latest funding, open interest and volume of every tracked asset on each
    exchange. No page asks for it: our trading bot does (overseer_bot, site.py)."""
    registry = current_app.extensions["symbols"]
    out: dict[str, list] = {}
    for r in funding_table():
        asset = asset_id(registry, r["symbol"])
        metadata = registry.metadata(asset)
        venue = registry.venue_identity(r["exchange"], r["symbol"])
        out.setdefault(asset, []).append({
            "exchange": r["exchange"], "symbol": r["symbol"], "venue_key": venue.key, "venue_label": venue.label,
            "asset_class": metadata.asset_class, "asset_label": metadata.label,
            "interval_hours": r["interval_hours"], "rate_kind": r["rate_kind"],
            **{name: _float_or_none(r[name]) for name in (
                "rate", "apr_pct", "index_price", "mark_price", "oi_notional", "oi_delta_pct", "volume_24h")},
            **{name: r[name] and r[name].isoformat() for name in ("rate_ts", "funding_ts", "next_funding_at")},
        })
    return jsonify(out)


def funding_rows() -> dict[str, list[dict]]:
    """asset -> its row on each exchange, for the Funding page: the tracked assets, with
    any other exchange that lists them, and every other asset that trades enough
    (web/market_board.py). Fields without a figure are left out: it is 1,500 rows."""
    latest = board()
    registry = latest.registry
    reflected = stock_dividends(latest, dividends())
    out: dict[str, dict[str, dict]] = {}

    def add(asset: str, r, rate_kind: str, rate_ts, **settled) -> None:
        metadata = registry.metadata(asset)
        venue = registry.venue_identity(r["exchange"], r["symbol"])
        dividend = reflected.get(asset)
        figures = {name: float(f"{r[name]:.7g}") for name in (
            "rate", "index_price", "mark_price", "oi_notional", "oi_delta_pct", "volume_24h") if r[name] is not None}
        row = {
            "exchange": r["exchange"], "symbol": r["symbol"], "venue_key": venue.key, "venue_label": venue.label,
            "asset_class": metadata.asset_class, "asset_label": metadata.label,
            **figures, "interval_hours": r["interval_hours"],
            "apr_pct": round(_apr_pct(r), 4),
            "rate_kind": rate_kind, "rate_ts": rate_ts.isoformat(),
            # Without a date it is a guess.
            "dividend": dividend and {"ex_date": dividend.ex_date and dividend.ex_date.isoformat()},
            **{name: ts.isoformat() for name, ts in settled.items() if ts is not None},
        }
        out.setdefault(asset, {}).setdefault(venue.key, {name: value for name, value in row.items() if value is not None})

    for r in funding_table():
        add(asset_id(registry, r["symbol"]), r, r["rate_kind"], r["rate_ts"],
            funding_ts=r["funding_ts"], next_funding_at=r["next_funding_at"])
    for asset, readings in latest.markets.items():
        for r in readings:
            add(asset, r, "current", r["ts"])
    return {asset: list(rows.values()) for asset, rows in out.items()}


@bp.get("/funding-markets")
def funding_markets():
    return jsonify(funding_rows())


@bp.get("/funding-history")
def funding_history():
    since = datetime.now(timezone.utc) - timedelta(hours=int_arg("hours", 48, 1, 24 * 30))
    rows = _store().settled_funding_rates(
        [request.args.get("exchange", "")], [request.args.get("symbol", "")], since)
    return jsonify([{"time": int(r["ts"].timestamp()), "rate": float(r["rate"]), "apr_pct": _apr_pct(r)}
                    for r in rows])


@bp.get("/funding-history-multi")
def funding_history_multi():
    """Funding history for one aggregated base asset, grouped by its display venue.
    HIP-3 deployers stay distinct from native Hyperliquid. Payments as settled, or on
    markets that symbols.toml does not list the live rate at the end of each hour,
    marked "reading": those are kept since 29 December 2026. Our trading bot reads it
    too (overseer_bot, site.py), `exchange` and `symbol` included."""
    asset = request.args.get("asset", "")
    hours = int_arg("hours", 48, 1, 24 * 30)
    registry = current_app.extensions["symbols"]
    store = _store()
    rows = [("settled", row) for row in store.settled_funding_rates(
        [*VENUE_NAMES], [*registry.listings(asset).values()], datetime.now(timezone.utc) - timedelta(hours=hours))]
    if markets := untracked_markets(asset):
        rows += [("reading", row) for row in store.market_history(markets, hours=hours, bucket_minutes=60)]
    out: dict[str, list] = {}
    for kind, r in rows:
        venue = registry.venue_identity(r["exchange"], r["symbol"])
        out.setdefault(venue.key, []).append({
            "time": int(r["ts"].timestamp()),
            "rate_pct": float(r["rate"]) * 100,
            "interval_hours": r["interval_hours"],
            "apr_pct": _apr_pct(r),
            "kind": kind,
            "exchange": r["exchange"],
            "symbol": r["symbol"],
            "venue_label": venue.label,
        })
    return jsonify(out)
