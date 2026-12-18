"""Funding endpoints: the latest funding table and funding-rate history."""

from __future__ import annotations


from flask import current_app, jsonify, request
from core.positions import asset_id
from web.views.api.common import (
    _funding_symbols_for_asset, _maybe_csv, _store, bp, int_arg,
)


@bp.get("/funding")
def funding():
    """Latest annualized funding + liquidity per (venue, perp), grouped by
    configured asset id and then by unquoted base asset. This keeps equivalent
    venue symbols such as DOGE, DOGE/USDT, and DOGE-USD on one funding row."""
    registry = current_app.extensions["symbols"]
    rows = _store().funding_table()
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
            "rate_kind": r.get("rate_kind", "settled"),
            "rate_ts": (r.get("rate_ts") or r["funding_ts"]).isoformat(),
            "funding_ts": (
                r["funding_ts"].isoformat() if r.get("funding_ts") is not None else None
            ),
            "settled_rate": (
                float(r["settled_rate"]) if r.get("settled_rate") is not None else None
            ),
            "settled_interval_hours": r.get("settled_interval_hours"),
            "settled_apr_pct": (
                float(r["settled_apr_pct"])
                if r.get("settled_apr_pct") is not None else None
            ),
            "current_funding_rate": (
                float(r["current_funding_rate"])
                if r.get("current_funding_rate") is not None else None
            ),
            "current_interval_hours": r.get("current_interval_hours"),
            "next_funding_at": (
                r["next_funding_at"].isoformat()
                if r.get("next_funding_at") is not None else None
            ),
            "funding_premium": (
                float(r["funding_premium"])
                if r.get("funding_premium") is not None else None
            ),
            "index_price": (
                float(r["index_price"]) if r.get("index_price") is not None else None
            ),
            "oi": float(r["open_interest"]) if r["open_interest"] is not None else None,
            "oi_notional": float(r["oi_notional"]) if r["oi_notional"] is not None else None,
            "oi_delta_pct": float(r["oi_delta_pct"]) if r["oi_delta_pct"] is not None else None,
            "volume_24h": float(r["volume_24h"]) if r["volume_24h"] is not None else None,
            "mark_price": float(r["mark_price"]) if r["mark_price"] is not None else None,
        })
    return jsonify(out)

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
    """Settled funding history for one aggregated base asset, grouped by its
    display venue. HIP-3 deployers stay distinct from native Hyperliquid."""
    requested_asset = request.args.get("asset", "")
    hours = int_arg("hours", 48, 1, 24 * 30)
    registry = current_app.extensions["symbols"]
    store = _store()
    native_symbols = _funding_symbols_for_asset(store, registry, requested_asset)
    rows = store.funding_series_multi(native_symbols, hours=hours)
    out: dict[str, list] = {}
    for r in rows:
        venue = registry.venue_identity(r["exchange"], r["symbol"])
        out.setdefault(venue.key, []).append({
            "time": int(r["ts"].timestamp()),
            "rate_pct": float(r["rate"]) * 100,
            "interval_hours": r["interval_hours"],
            "apr_pct": float(r["apr_pct"]),
            "exchange": r["exchange"],
            "symbol": r["symbol"],
            "venue_label": venue.label,
            "deployer": venue.deployer,
        })
    return jsonify(out)
