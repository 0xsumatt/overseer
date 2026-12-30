"""Order-flow endpoint: per-minute trade flow around funding settlements."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from flask import current_app, jsonify, request
from web.views.api.common import (
    _float_or_none, _store, bp, funding_table, int_arg,
)


@bp.get("/trade-flow")
def trade_flow():
    """Per-minute order flow for one canonical asset, per venue, plus the
    funding settlement times inside the window.

    The settlements travel with the payload because they are the reason this
    page exists: flow is only interesting here relative to when funding pays.
    They are derived, not stored — settlement times are latest funding ts plus
    whole multiples of that market's interval_hours, which is why the interval
    rides on every funding row.
    """
    asset = request.args.get("asset", "")
    hours = int_arg("hours", 6, 1, 24 * 7)
    bucket_minutes = int_arg("bucket", 1 if hours <= 6 else 5 if hours <= 48 else 60, 1, 1440)

    registry = current_app.extensions["symbols"]
    native_symbols = list(set(registry.listings(asset).values()))
    store = _store()
    rows = store.trade_flow_multi(
        native_symbols, hours=hours, bucket_minutes=bucket_minutes)

    def venue(row) -> str:
        """HIP-3 deployers' markets stay apart from Hyperliquid's own, and from
        each other's: TradeXYZ and Entropy both list NVDA."""
        return registry.venue_identity(row["exchange"], row["symbol"]).key

    f = _float_or_none
    series: dict[str, list] = {}
    for r in rows:
        series.setdefault(venue(r), []).append({
            "time": int(r["ts"].timestamp()),
            "volume": f(r["volume"]),
            "notional": f(r["notional"]),
            "trades": int(r["trades"]),
            "buy_volume": f(r["buy_volume"]),
            "sell_volume": f(r["sell_volume"]),
            "imbalance_pct": f(r["imbalance_pct"]),
            "large_trades": int(r["large_trades"] or 0),
            "large_imbalance_pct": f(r["large_imbalance_pct"]),
            "max_trade_notional": f(r["max_trade_notional"]),
        })

    now = datetime.now(timezone.utc)
    start = now - timedelta(hours=hours)
    settlements: dict[str, list[int]] = {}
    for row in funding_table():
        if row["symbol"] not in native_symbols:
            continue
        anchor = row.get("funding_ts") or row.get("next_funding_at")
        if anchor is None:
            continue
        step = timedelta(hours=row["interval_hours"])
        # walk back from the newest settlement to the window start, then
        # forward again — covers the case where funding polling lags.
        t = anchor
        while t > start:
            t -= step
        marks = settlements.setdefault(venue(row), [])
        while t <= now:
            if t >= start:
                marks.append(int(t.timestamp()))
            t += step

    return jsonify({
        "asset": asset,
        "series": series,
        "settlements": {k: sorted(set(v)) for k, v in settlements.items()},
    })
