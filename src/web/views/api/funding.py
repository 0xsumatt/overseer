"""Funding endpoints: the latest funding table and funding-rate history."""

from __future__ import annotations

from flask import current_app, jsonify, request
from core.positions import asset_id
from web.market_board import board, stock_dividends, untracked_markets
from web.views.api.common import (
    _float_or_none, _funding_symbols_for_asset, _maybe_csv, _store, bp, funding_table, int_arg,
)
from web.views.assets import dividends


@bp.get("/funding")
def funding():
    """Latest annualized funding + liquidity per (venue, perp), grouped by
    configured asset id and then by unquoted base asset. This keeps equivalent
    venue symbols such as DOGE, DOGE/USDT, and DOGE-USD on one funding row."""
    registry = current_app.extensions["symbols"]
    f = _float_or_none
    rows = funding_table()
    out: dict[str, list] = {}
    for r in rows:
        asset = asset_id(registry, r["symbol"])
        metadata = registry.metadata(asset)
        venue = registry.venue_identity(r["exchange"], r["symbol"])
        out.setdefault(asset, []).append({
            "exchange": r["exchange"], "symbol": r["symbol"],
            "venue_key": venue.key,
            "venue_label": venue.label,
            "deployer": venue.deployer,
            "asset_family": metadata.family,
            "asset_class": metadata.asset_class,
            "asset_group": metadata.group,
            "asset_label": metadata.label,
            "rate": float(r["rate"]),
            "interval_hours": r["interval_hours"],
            "apr_pct": float(r["apr_pct"]),
            "rate_kind": r["rate_kind"],
            "rate_ts": r["rate_ts"].isoformat(),
            "funding_ts": r["funding_ts"].isoformat() if r["funding_ts"] is not None else None,
            "settled_rate": f(r["settled_rate"]),
            "settled_interval_hours": r["settled_interval_hours"],
            "settled_apr_pct": f(r["settled_apr_pct"]),
            "current_funding_rate": f(r["current_funding_rate"]),
            "current_interval_hours": r["current_interval_hours"],
            "next_funding_at": r["next_funding_at"].isoformat() if r["next_funding_at"] is not None else None,
            "funding_premium": f(r["funding_premium"]),
            "index_price": f(r["index_price"]),
            "oi": f(r["open_interest"]),
            "oi_notional": f(r["oi_notional"]),
            "oi_delta_pct": f(r["oi_delta_pct"]),
            "volume_24h": f(r["volume_24h"]),
            "mark_price": f(r["mark_price"]),
        })
    return jsonify(out)


def funding_rows() -> dict[str, list[dict]]:
    """asset -> its row on each exchange, for the Funding page: the tracked assets as
    /funding has them, with any other exchange that lists them, and every other asset that
    trades enough (web/market_board.py). Fields without a figure are left out: it is 1,500
    rows."""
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
            "apr_pct": round(float(r["rate"]) * 8760 / r["interval_hours"] * 100, 4),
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
    exchange = request.args.get("exchange", "")
    symbol = request.args.get("symbol", "")
    hours = int_arg("hours", 48, 1, 24 * 30)
    rows = _store().funding_series(exchange, symbol, hours=hours)
    payload = [
        {"time": int(r["ts"].timestamp()), "rate": float(r["rate"]),
         "interval_hours": r["interval_hours"], "apr_pct": float(r["apr_pct"])}
        for r in rows
    ]
    return _maybe_csv(payload, f"funding_{exchange}_{symbol}") or jsonify(payload)


@bp.get("/funding-history-multi")
def funding_history_multi():
    """Funding history for one aggregated base asset, grouped by its display venue.
    HIP-3 deployers stay distinct from native Hyperliquid. Payments as settled, or on
    markets that symbols.toml does not list the live rate at the end of each hour,
    marked "reading": those are kept since 29 December 2026."""
    requested_asset = request.args.get("asset", "")
    hours = int_arg("hours", 48, 1, 24 * 30)
    registry = current_app.extensions["symbols"]
    store = _store()
    native_symbols = _funding_symbols_for_asset(registry, requested_asset)
    rows = [("settled", row) for row in store.funding_series_multi(native_symbols, hours=hours)]
    if markets := untracked_markets(requested_asset):
        rows += [("reading", row) for row in store.market_history(markets, hours=hours, bucket_minutes=60)]
    out: dict[str, list] = {}
    for kind, r in rows:
        venue = registry.venue_identity(r["exchange"], r["symbol"])
        out.setdefault(venue.key, []).append({
            "time": int(r["ts"].timestamp()),
            "rate_pct": float(r["rate"]) * 100,
            "interval_hours": r["interval_hours"],
            "apr_pct": float(r["rate"]) * 8760 / r["interval_hours"] * 100,
            "kind": kind,
            "exchange": r["exchange"],
            "symbol": r["symbol"],
            "venue_label": venue.label,
            "deployer": venue.deployer,
        })
    return jsonify(out)
