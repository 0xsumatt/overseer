"""Market-data endpoints: candles, volatility, spreads, basis, venue volume, OI and freshness."""

from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone

from flask import current_app, jsonify, request
from core.enums import Exchange, MarketType
from web.market_board import untracked_markets
from web.views.api.common import (
    _float_or_none, _funding_symbols_for_asset, _maybe_csv, _store, bp, float_arg, int_arg,
)
from web.volatility import rolling_volatility


# Bar sizes a long window is merged into when it holds more bars than the
# caller asked for: 7 days of 1-minute bars is 10,080, so a 5,000-bar chart
# gets 5-minute bars for the whole week instead of its newest 3.5 days.
_CANDLE_BUCKETS = ((300, "5m"), (900, "15m"), (3600, "1h"), (4 * 3600, "4h"), (86400, "1d"))
_BAR_UNITS = {"m": 60, "h": 3600, "d": 86400}


def _candle_bucket(interval: str, hours: float, limit: int) -> tuple[int, str] | None:
    """The smallest bucket that fits the window in `limit` bars, or None when
    the interval's own bars already fit. Raises ValueError for an interval
    that is not a count of minutes, hours or days."""
    bar = int(interval[:-1]) * _BAR_UNITS[interval[-1]] if interval[-1:] in _BAR_UNITS else None
    if not bar:
        raise ValueError(interval)
    window = hours * 3600
    if window / bar <= limit:
        return None
    larger = [bucket for bucket in _CANDLE_BUCKETS if bucket[0] > bar]
    return next((bucket for bucket in larger if window / bucket[0] <= limit), larger[-1] if larger else None)


@bp.get("/candles")
def candles():
    q = request.args
    try:
        exchange = q["exchange"]
        market_type = q["market_type"]
        symbol = q["symbol"]
        interval = q.get("interval", "1m")
    except KeyError as missing:
        return jsonify(error=f"missing query param: {missing}"), 400
    limit = int_arg("limit", 1000, 1, 5000)
    hours = float_arg("hours", 48, 1, None)
    now = datetime.now(timezone.utc)
    since = now - timedelta(hours=hours)
    try:
        bucket = _candle_bucket(interval, hours, limit)
    except ValueError:
        return jsonify(error="interval must be a number of minutes, hours or days, e.g. 1m"), 400
    # Only the window's end, for a chart that already holds the rest. Merged
    # bars start on multiples of their length, so the first one stays whole.
    newer = int_arg("since", None, 0, int(now.timestamp()))
    if newer is not None:
        newer -= newer % bucket[0] if bucket else 0
        since = max(since, datetime.fromtimestamp(newer, timezone.utc))

    rows = _store().candles(exchange, market_type, symbol, interval, since=since, limit=limit,
                            bucket_seconds=bucket[0] if bucket else None)
    payload = [
        {
            "time": int(r["ts"].timestamp()),
            "open": float(r["open"]), "high": float(r["high"]),
            "low": float(r["low"]), "close": float(r["close"]),
            "volume": float(r["volume"]),
        }
        for r in rows
    ]
    return _maybe_csv(payload, f"candles_{exchange}_{symbol}_{bucket[1] if bucket else interval}") \
        or jsonify(payload)


@bp.get("/realised-volatility")
def realised_volatility():
    q = request.args
    try:
        exchange, market_type, symbol = q["exchange"], q["market_type"], q["symbol"]
    except KeyError as missing:
        return jsonify(error=f"missing query param: {missing}"), 400
    hours = int_arg("hours", 48, None, None)
    window_hours = int_arg("window_hours", 24, None, None)
    if not 1 <= hours <= 168 or window_hours not in (1, 6, 24):
        return jsonify(error="hours must be 1–168; window_hours must be 1, 6, or 24"), 400
    end = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    # Include both closes at the beginning of the first rolling window.
    since = end - timedelta(hours=hours + window_hours, minutes=2)
    rows = _store().candles(
        exchange, market_type, symbol, "1m", since=since,
        until=end - timedelta(minutes=1), limit=(hours + window_hours) * 60 + 2,
    )
    return jsonify(rolling_volatility(
        rows, end=int(end.timestamp()), hours=hours, window_hours=window_hours,
    ))


@bp.get("/orderbook-spreads")
def orderbook_spreads():
    q = request.args
    asset = q.get("asset", "").strip().upper()
    market = q.get("market", "perp")
    registry = current_app.extensions["symbols"]
    if asset not in registry.assets():
        return jsonify(error="unknown asset"), 400
    if market not in {MarketType.SPOT.value, MarketType.PERP.value}:
        return jsonify(error="market must be 'spot' or 'perp'"), 400
    hours = float_arg("hours", 48, 1.0, 720.0)

    known_exchanges = {exchange.value for exchange in Exchange}
    requested = {
        value.strip()
        for value in q.get("exchanges", "").split(",")
        if value.strip()
    }
    invalid = requested - known_exchanges
    if invalid:
        return jsonify(error=f"unknown exchanges: {', '.join(sorted(invalid))}"), 400
    exchanges = sorted(requested or known_exchanges)
    symbols = sorted(set(registry.listings(asset).values()))
    bucket_minutes = 1 if hours <= 48 else 5 if hours <= 168 else 15
    since = datetime.now(timezone.utc) - timedelta(hours=hours)
    rows = _store().orderbook_spreads(
        market, symbols, exchanges, since, bucket_minutes
    )

    grouped: dict[tuple[str, str], list[dict]] = {}
    for row in rows:
        key = (row["exchange"], row["symbol"])
        grouped.setdefault(key, []).append({
            "time": int(row["ts"].timestamp()),
            "spread_bps": round(float(row["spread_bps"]), 4),
        })
    return jsonify({
        "asset": asset,
        "market": market,
        "bucket_seconds": bucket_minutes * 60,
        "series": [
            {"exchange": exchange, "symbol": symbol, "points": points}
            for (exchange, symbol), points in grouped.items()
        ],
    })


@bp.get("/basis")
def basis():
    q = request.args
    try:
        spot_exchange = q["spot_exchange"]
        spot_symbol = q["spot_symbol"]
        perp_exchange = q["perp_exchange"]
        perp_symbol = q["perp_symbol"]
    except KeyError as missing:
        return jsonify(error=f"missing query param: {missing}"), 400
    interval = q.get("interval", "1m")
    # Up to a week of 1-minute rows plus an hour, so the 7d basis is whole.
    limit = int_arg("limit", 2000, 1, 7 * 24 * 60 + 60)
    hours = float_arg("hours", 48, 1, None)
    since = datetime.now(timezone.utc) - timedelta(hours=hours)

    rows = _store().basis(spot_exchange, spot_symbol, perp_exchange, perp_symbol,
                          interval, since=since, limit=limit)
    return jsonify([
        {
            "time": int(r["ts"].timestamp()),
            "spot": float(r["spot_close"]), "perp": float(r["perp_close"]),
            "basis": float(r["basis"]), "basis_pct": float(r["basis_pct"]),
        }
        for r in rows
    ])

@bp.get("/venue-volume")
def venue_volume():
    data = _store().venue_volume()
    f = _float_or_none
    return jsonify({
        "latest": [{"exchange": r["exchange"], "ts": r["ts"].isoformat(),
                    "total": f(r["volume_total"]), "spot": f(r["volume_spot"]),
                    "perp": f(r["volume_perp"])} for r in data["latest"]],
        "series": [{"ts": r["ts"].isoformat(), "cex_share_pct": f(r["cex_share_pct"]),
                    "total": f(r["total"])} for r in data["series"]],
    })

# About this many OI bars per venue at most (30 days of 15-minute bars): finer
# widths over long windows are widened to fit, as funding.js offers them,
# rather than cut off. A row limit across venues dropped whole venues.
MAX_OI_BARS = 2880


@bp.get("/liquidity-history-multi")
def liquidity_history_multi():
    """OI-notional history for one aggregated base asset, grouped by its
    display venue. HIP-3 deployers stay distinct from native Hyperliquid."""
    requested_asset = request.args.get("asset", "")
    hours = int_arg("hours", 48, 1, 24 * 30)
    bucket = int_arg("bucket", 5 if hours <= 48 else 30 if hours <= 168 else 120, 1, 1440)
    bucket_minutes = max(bucket, math.ceil(hours * 60 / MAX_OI_BARS))
    registry = current_app.extensions["symbols"]
    store = _store()
    native_symbols = _funding_symbols_for_asset(store, registry, requested_asset)
    rows = store.liquidity_series_multi(native_symbols, hours=hours, bucket_minutes=bucket_minutes)
    if markets := untracked_markets(requested_asset):
        rows += [row for row in store.market_history(markets, hours=hours, bucket_minutes=bucket_minutes)
                 if row["oi_notional"] is not None]
    out: dict[str, list] = {}
    for r in rows:
        venue = registry.venue_identity(r["exchange"], r["symbol"])
        out.setdefault(venue.key, []).append({
            "time": int(r["ts"].timestamp()),
            "oi_notional": float(r["oi_notional"]),
            "exchange": r["exchange"],
            "symbol": r["symbol"],
            "venue_label": venue.label,
            "deployer": venue.deployer,
        })
    return jsonify(out)

@bp.get("/volume-oi-ratio")
def volume_oi_ratio():
    """Tracked perpetual-market turnover: reported 24h volume / OI notional."""
    hours = int_arg("hours", 48, 1, 24 * 3660)
    default = 15 if hours <= 48 else 60 if hours <= 168 else 240 if hours <= 2160 else 1440
    bucket_minutes = int_arg("bucket", default, 1, 1440)
    rows = _store().volume_oi_ratio(hours=hours, bucket_minutes=bucket_minutes)
    grouped: dict[str, list] = {}
    for row in rows:
        grouped.setdefault(row["exchange"], []).append({
            "time": int(row["ts"].timestamp()),
            "volume_24h": float(row["volume_24h"]),
            "oi_notional": float(row["oi_notional"]),
            "ratio": float(row["ratio"]),
        })
    return jsonify({
        "hours": hours,
        "bucket_minutes": bucket_minutes,
        "series": [
            {"exchange": exchange, "points": points}
            for exchange, points in grouped.items()
        ],
    })

@bp.get("/freshness")
def freshness():
    """Pipeline liveness for the stale-data banner: age of the newest bar
    anywhere. null age = empty database (also worth a banner)."""
    row = _store().ingest_freshness()
    if row is None:
        return jsonify(age_seconds=None, last_ts=None)
    return jsonify(age_seconds=float(row["age_seconds"]),
                   last_ts=row["last_ts"].isoformat())
