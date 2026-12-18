"""Public JSON API feeding the analytics pages.

Decimal -> float happens HERE (the serialization edge), never in the query
layer. Candle payloads use lightweight-charts' native shape:
{time: <unix seconds>, open, high, low, close} plus volume.
"""

from __future__ import annotations

import csv
import io
import math
from datetime import datetime, timedelta, timezone

from flask import Blueprint, Response, current_app, jsonify, request
from core.depth import HEATMAP_WINDOWS, WINDOW_BPS
from core.enums import Exchange, MarketType
from core.execution_fees import (
    DISCOUNT_PROGRAMS, FEE_SCHEDULES, account_taker_bps, execution_listings, selected_discounts, selected_tiers,
)
from core.execution_history import (
    HISTORY_ASSETS, HISTORY_INTERVAL_SECONDS, HISTORY_SIDES, HISTORY_WINDOWS_DAYS, ROUND_TRIP, summarise,
)
from core.positions import asset_id
from data_collection.exchanges.registry import REGISTRY
from web import maker_taker
from web.volatility import rolling_volatility

bp = Blueprint("api", __name__, url_prefix="/api")


# Cached longer than the default, and served from cache even to a no-cache
# request: the account ranking is the wallets page's heaviest read and only
# changes meaningfully over hours.
LONG_CACHE_SECONDS = {"api.large_trade_accounts": 3600}


def _force_refresh() -> bool:
    """A no-cache request must reach storage, then replace the cached response,
    except on the endpoints in LONG_CACHE_SECONDS."""
    return request.cache_control.no_cache and request.endpoint not in LONG_CACHE_SECONDS


@bp.before_request
def _serve_cached_response() -> Response | None:
    if request.method != "GET" or _force_refresh():
        return None
    key = f"{request.endpoint}:{request.full_path}"
    return current_app.extensions["response_cache"].get(key)


@bp.after_request
def _cache_successful_response(response: Response) -> Response:
    if request.method != "GET" or response.headers.get("X-Overseer-Cache") == "HIT":
        return response
    key = f"{request.endpoint}:{request.full_path}"
    return current_app.extensions["response_cache"].put(
        key, response, ttl_seconds=LONG_CACHE_SECONDS.get(request.endpoint))


def _store():
    return current_app.extensions["read_storage"]


def _float_or_none(value):
    return float(value) if value is not None else None




def _funding_symbols_for_asset(store, registry, requested_asset: str) -> list[str]:
    """Resolve every current venue symbol represented by one funding asset."""
    if not requested_asset:
        return []
    asset = asset_id(registry, requested_asset)
    symbols = {requested_asset, asset, *registry.listings(asset).values()}
    symbols.update(
        row["symbol"]
        for row in store.funding_table()
        if asset_id(registry, row["symbol"]) == asset
    )
    symbols.discard("")
    return sorted(symbols)


def _maybe_csv(rows: list[dict], filename: str) -> Response | None:
    """?format=csv turns a list-of-dicts payload into a CSV download; None
    means the caller should jsonify as usual."""
    if request.args.get("format") != "csv":
        return None
    buf = io.StringIO()
    if rows:
        writer = csv.DictWriter(buf, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    safe = filename.replace("/", "-")
    return Response(
        buf.getvalue(), mimetype="text/csv",
        headers={"Content-Disposition": f"attachment; filename={safe}.csv"},
    )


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
    limit = min(int(q.get("limit", 1000)), 5000)
    hours = float(q.get("hours", 48))
    since = datetime.now(timezone.utc) - timedelta(hours=hours)
    try:
        bucket = _candle_bucket(interval, hours, limit)
    except ValueError:
        return jsonify(error="interval must be a number of minutes, hours or days, e.g. 1m"), 400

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
        hours = int(q.get("hours", 48))
        window_hours = int(q.get("window_hours", 24))
    except KeyError as missing:
        return jsonify(error=f"missing query param: {missing}"), 400
    except ValueError:
        return jsonify(error="hours and window_hours must be integers"), 400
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
    try:
        hours = max(1.0, min(float(q.get("hours", 48)), 720.0))
    except ValueError:
        return jsonify(error="hours must be numeric"), 400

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
            "spread_bps": float(row["spread_bps"]),
            "midpoint": float(row["midpoint"]),
            "bid_price": float(row["bid_price"]),
            "ask_price": float(row["ask_price"]),
            "bid_size": float(row["bid_size"]),
            "ask_size": float(row["ask_size"]),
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
    limit = min(int(q.get("limit", 2000)), 7 * 24 * 60 + 60)
    hours = float(q.get("hours", 48))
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

@bp.get("/funding-history")
def funding_history():
    exchange = request.args.get("exchange", "")
    symbol = request.args.get("symbol", "")
    hours = min(int(request.args.get("hours", 48)), 24 * 30)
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
    hours = min(int(request.args.get("hours", 48)), 24 * 30)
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


# About this many OI bars per venue at most (30 days of 15-minute bars): finer
# widths over long windows are widened to fit, as funding.js offers them,
# rather than cut off. A row limit across venues dropped whole venues.
MAX_OI_BARS = 2880


@bp.get("/liquidity-history-multi")
def liquidity_history_multi():
    """OI-notional history for one aggregated base asset, grouped by its
    display venue. HIP-3 deployers stay distinct from native Hyperliquid."""
    requested_asset = request.args.get("asset", "")
    hours = min(int(request.args.get("hours", 48)), 24 * 30)
    bucket_arg = request.args.get("bucket")
    bucket_minutes = (max(min(max(int(bucket_arg), 1), 1440), math.ceil(hours * 60 / MAX_OI_BARS))
                      if bucket_arg else None)
    registry = current_app.extensions["symbols"]
    store = _store()
    native_symbols = _funding_symbols_for_asset(store, registry, requested_asset)
    rows = store.liquidity_series_multi(
        native_symbols, hours=hours, bucket_minutes=bucket_minutes
    )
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
    hours = min(max(int(request.args.get("hours", 48)), 1), 24 * 30)
    bucket_arg = request.args.get("bucket")
    bucket_minutes = (
        min(max(int(bucket_arg), 1), 1440)
        if bucket_arg
        else (15 if hours <= 48 else 60 if hours <= 168 else 240)
    )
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
    hours = min(int(request.args.get("hours", 6)), 24 * 7)
    bucket_arg = request.args.get("bucket")
    bucket_minutes = min(max(int(bucket_arg), 1), 1440) if bucket_arg else None

    registry = current_app.extensions["symbols"]
    native_symbols = list(set(registry.listings(asset).values()))
    store = _store()
    rows = store.trade_flow_multi(
        native_symbols, hours=hours, bucket_minutes=bucket_minutes)

    f = _float_or_none
    series: dict[str, list] = {}
    for r in rows:
        series.setdefault(r["exchange"], []).append({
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
    for row in store.funding_table():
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
        marks = settlements.setdefault(row["exchange"], [])
        while t <= now:
            if t >= start:
                marks.append(int(t.timestamp()))
            t += step

    return jsonify({
        "asset": asset,
        "series": series,
        "settlements": {k: sorted(set(v)) for k, v in settlements.items()},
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


@bp.get("/wallet-share")
def wallet_share():
    """Each tracked wallet's 24h fill notional vs its venue's 24h volume
    (the venue_volume daily sweep — the WHOLE venue, not just tracked symbols)
    — feeds the share meters on the wallets page. Addresses sharing a label
    are summed into one wallet."""
    wallets = current_app.extensions.get("tracked_wallets", [])
    if not wallets:
        return jsonify([])
    store = _store()
    wal = {r["wallet"]: r for r in store.wallet_volume_24h([w["address"] for w in wallets])}
    ven = {ex: float(v) for ex, v in
           store.venue_volume_latest(sorted({w["venue"] for w in wallets})).items()}
    groups: dict[tuple[str, str], dict] = {}
    for w in wallets:
        group = groups.setdefault((w["label"], w["venue"]), {
            "label": w["label"], "venue": w["venue"], "addresses": 0,
            "fills_24h": 0, "wallet_notional_24h": 0.0,
        })
        row = wal.get(w["address"])
        group["addresses"] += 1
        if row:
            group["fills_24h"] += row["fills"]
            group["wallet_notional_24h"] += float(row["notional"])
    out = []
    for group in groups.values():
        venue_notional = ven.get(group["venue"])
        out.append({
            **group,
            "venue_notional_24h": venue_notional,
            "share_pct": group["wallet_notional_24h"] / venue_notional * 100 if venue_notional else None,
        })
    return jsonify(out)


@bp.get("/wallet-flows")
def wallet_flows():
    """Per-wallet 5m net flow for one symbol, keyed by wallet label (its
    addresses summed) — the wallets page cumulates into position-drift lines."""
    symbol = request.args.get("symbol", "")
    hours = min(float(request.args.get("hours", 48)), 24 * 14)
    wallets = current_app.extensions.get("tracked_wallets", [])
    labels = {w["address"]: w["label"] for w in wallets}
    since = datetime.now(timezone.utc) - timedelta(hours=hours)
    rows = _store().wallet_flows(symbol, list(labels), since) if wallets else []
    buckets: dict[str, dict[int, float]] = {label: {} for label in labels.values()}
    for r in rows:
        series = buckets.setdefault(labels.get(r["wallet"], r["wallet"]), {})
        time = int(r["bucket"].timestamp())
        series[time] = series.get(time, 0.0) + float(r["net"])
    return jsonify({label: [{"time": time, "net": net} for time, net in sorted(series.items())]
                    for label, series in buckets.items()})


# Fill history and the asset list's counts cover the longest flow-chart window,
# read at most once an hour: they change little within one, and the live fills
# feed covers the last minutes.
FILL_HISTORY_DAYS = 7
FILL_ROLLUP_TTL_SECONDS = 3600


def fill_rollup(wallets: list[dict]) -> tuple[datetime, list]:
    """The tracked wallets' fills per wallet, market and side over the last
    FILL_HISTORY_DAYS days, and when they were read: at most once an hour per
    process, shared by the fill history and the wallets page's asset list."""
    addresses = tuple(w["address"] for w in wallets)

    def read() -> tuple[datetime, list]:
        now = datetime.now(timezone.utc)
        since = now - timedelta(days=FILL_HISTORY_DAYS)
        return now, _store().wallet_fills(list(addresses), since) if addresses else []

    return current_app.extensions["fill_rollup"].get(addresses, read)


def wallet_groups(wallets: list[dict]) -> dict[str, dict]:
    """One entry per label, in config order: addresses sharing a label are one
    wallet."""
    groups: dict[str, dict] = {}
    for w in wallets:
        group = groups.setdefault(w["label"], {"label": w["label"], "venue": w["venue"], "addresses": []})
        group["addresses"].append(w["address"])
    return groups


@bp.get("/wallet-fills")
def wallet_fills():
    """Each tracked wallet's fills and base-unit totals per market and side
    over the last FILL_HISTORY_DAYS days, most active first, its addresses
    summed: the wallets page's fill history. Read at most hourly
    (fill_rollup); `as_of` says when."""
    wallets = current_app.extensions.get("tracked_wallets", [])
    as_of, rows = fill_rollup(wallets)
    label_of = {w["address"]: w["label"] for w in wallets}
    totals: dict[str, dict[tuple, dict]] = {label: {} for label in label_of.values()}
    for r in rows:
        total = totals[label_of[r["wallet"]]].setdefault(
            (r["exchange"], r["symbol"], r["side"]),
            {"symbol": r["symbol"], "side": r["side"], "fills": 0, "total_amount": 0})
        total["fills"] += r["fills"]
        total["total_amount"] += r["total_amount"]
    return jsonify(days=FILL_HISTORY_DAYS, as_of=int(as_of.timestamp()), wallets=[
        {"label": label, "venue": group["venue"], "addresses": len(group["addresses"]),
         "rows": [{**t, "total_amount": float(t["total_amount"])}
                  for t in sorted(totals[label].values(), key=lambda t: t["fills"], reverse=True)]}
        for label, group in wallet_groups(wallets).items()
    ])



LARGE_TRADE_MAX_HOURS = 24 * 7
LARGE_TRADE_MAX_LIMIT = 500


def _explorer_url(exchange: str, account: str) -> str | None:
    if exchange == "hyperliquid":
        return f"https://app.hyperliquid.xyz/explorer/address/{account}"
    if exchange == "lighter":
        return f"https://app.lighter.xyz/explorer/accounts/{account}"
    return None


_ZERO_ADDRESS = "0x" + "0" * 40


def _owner(address: str | None) -> str | None:
    """A Lighter account's owner address, once looked up (accounts:lighter).
    Public pools such as LLP report the zero address, which names no one."""
    return address if address and address != _ZERO_ADDRESS else None


def _side_totals(rows: list, sides: tuple[str, str]) -> dict:
    """Each side's count and notional over the whole window, from a GROUP BY
    side: the skew bars read these, not the page of rows listed."""
    totals = {side: {"count": 0, "notional": 0.0} for side in sides}
    for r in rows:
        if r["side"] in totals:
            totals[r["side"]] = {"count": int(r["count"]), "notional": float(r["notional"])}
    return totals


@bp.get("/large-trades")
def large_trades():
    """The newest trades at or above each venue's large-trade threshold, with
    both accounts: a tracked wallet's label where one is a party."""
    try:
        hours = min(max(int(request.args.get("hours", 24)), 1), LARGE_TRADE_MAX_HOURS)
        limit = min(max(int(request.args.get("limit", 100)), 1), LARGE_TRADE_MAX_LIMIT)
    except ValueError:
        return jsonify(error="hours and limit must be whole numbers"), 400
    registry = current_app.extensions["symbols"]
    labels = current_app.extensions.get("wallet_labels", {})
    since = datetime.now(timezone.utc) - timedelta(hours=hours)

    def party(exchange: str, account: str | None, address: str | None) -> dict | None:
        if account is None:
            return None
        return {"account": account, "address": _owner(address),
                "label": labels.get((exchange, account)), "url": _explorer_url(exchange, account)}

    trades = []
    for r in _store().large_trades(since, limit):
        venue = registry.venue_identity(r["exchange"], r["symbol"])
        trades.append({
            "time": int(r["ts"].timestamp()),
            "exchange": r["exchange"], "market_type": r["market_type"],
            "venue": venue.key, "venue_label": venue.label,
            "symbol": r["symbol"], "asset": registry.asset_for(r["symbol"]),
            "side": r["side"], "price": float(r["price"]), "amount": float(r["amount"]),
            "notional": float(r["notional"]),
            "buyer": party(r["exchange"], r["buyer"], r["buyer_address"]),
            "seller": party(r["exchange"], r["seller"], r["seller_address"]),
        })
    sides = _side_totals(_store().large_trade_sides(since), ("buy", "sell"))
    return jsonify(hours=hours, limit=limit, sides=sides, trades=trades)


LIQUIDATION_MAX_LIMIT = 500
# The filter's default where no venue sets liquidation_usd.
LIQUIDATION_DEFAULT_USD = 100_000


@bp.get("/liquidations")
def liquidations():
    """Liquidations of at least `min_usd` in the last `hours`, newest first,
    from the venues that publish them, with the liquidated account where the
    venue names it (Lighter). `side` is the liquidated position's."""
    try:
        hours = min(max(int(request.args.get("hours", 24)), 1), LARGE_TRADE_MAX_HOURS)
        limit = min(max(int(request.args.get("limit", 100)), 1), LIQUIDATION_MAX_LIMIT)
        min_usd = float(request.args.get(
            "min_usd", current_app.extensions.get("liquidation_floor") or LIQUIDATION_DEFAULT_USD))
    except ValueError:
        return jsonify(error="hours, limit and min_usd must be numbers"), 400
    if not math.isfinite(min_usd):
        return jsonify(error="min_usd must be a finite number"), 400
    min_usd = max(min_usd, 0.0)
    registry = current_app.extensions["symbols"]
    labels = current_app.extensions.get("wallet_labels", {})
    since = datetime.now(timezone.utc) - timedelta(hours=hours)
    out = []
    for r in _store().liquidations(since, min_usd, limit):
        venue = registry.venue_identity(r["exchange"], r["symbol"])
        account = r["account"]
        out.append({
            "time": int(r["ts"].timestamp()), "exchange": r["exchange"],
            "venue": venue.key, "venue_label": venue.label,
            "symbol": r["symbol"], "asset": registry.asset_for(r["symbol"]),
            "side": r["side"], "price": float(r["price"]), "amount": float(r["amount"]),
            "notional": float(r["notional"]),
            "account": None if account is None else {
                "account": account, "address": _owner(r["address"]),
                "label": labels.get((r["exchange"], account)), "url": _explorer_url(r["exchange"], account)},
        })
    sides = _side_totals(_store().liquidation_sides(since, min_usd), ("long", "short"))
    return jsonify(hours=hours, limit=limit, min_usd=min_usd, sides=sides, liquidations=out)


FEED_HOURS = 24
FEED_MAX_LIMIT = 200
FEED_MAX_MIN_USD = 10_000_000


@bp.get("/wallet-feed")
def wallet_feed():
    """Tracked wallets' newest fills of at least `min_usd` in the last day,
    newest first, or one wallet's (`wallet`: its label): the live feed."""
    wallets = current_app.extensions.get("tracked_wallets", [])
    label = request.args.get("wallet") or None
    try:
        min_usd = float(request.args.get("min_usd", 10_000))
        limit = min(max(int(request.args.get("limit", 100)), 1), FEED_MAX_LIMIT)
    except ValueError:
        return jsonify(error="min_usd and limit must be numbers"), 400
    if not math.isfinite(min_usd):
        return jsonify(error="min_usd must be a finite number"), 400
    min_usd = min(max(min_usd, 0.0), FEED_MAX_MIN_USD)
    if label is not None and all(w["label"] != label for w in wallets):
        return jsonify(error=f"unknown wallet {label!r}"), 400
    chosen = [w["address"] for w in wallets if label is None or w["label"] == label]
    since = datetime.now(timezone.utc) - timedelta(hours=FEED_HOURS)
    rows = _store().wallet_feed(chosen, since, min_usd, limit) if chosen else []
    registry = current_app.extensions["symbols"]
    labels = {w["address"]: w["label"] for w in wallets}
    fills = []
    for r in rows:
        venue = registry.venue_identity(r["exchange"], r["symbol"])
        fills.append({
            "id": f'{r["exchange"]}:{r["trade_id"]}:{r["wallet"]}',
            "time": r["ts"].timestamp(),
            "label": labels.get(r["wallet"], r["wallet"]), "account": r["wallet"],
            "exchange": r["exchange"], "venue": venue.key, "venue_label": venue.label,
            "symbol": r["symbol"], "asset": registry.asset_for(r["symbol"]),
            "side": r["side"], "maker": r["maker"],
            "price": float(r["price"]), "amount": float(r["amount"]), "notional": float(r["notional"]),
        })
    return jsonify(wallet=label, min_usd=min_usd, limit=limit, hours=FEED_HOURS, fills=fills)


@bp.get("/wallet-maker-taker")
def wallet_maker_taker():
    """Per tracked wallet, its addresses summed: the share of its filled
    notional that took liquidity over each trailing hour of the last day, its
    last hour against the day before, and the markets it took liquidity in
    during that hour, most first."""
    wallets = current_app.extensions.get("tracked_wallets", [])
    now = datetime.now(timezone.utc)
    addresses = [w["address"] for w in wallets]
    store = _store()
    mix_rows = store.wallet_taker_mix(addresses, maker_taker.window_start(now)) if wallets else []
    taking_rows = store.wallet_taking(addresses, maker_taker.recent_start(now)) if wallets else []
    labels = {w["address"]: w["label"] for w in wallets}
    buckets: dict[str, dict[int, maker_taker.Mix]] = {label: {} for label in labels.values()}
    for r in mix_rows:
        mix = buckets[labels[r["wallet"]]].setdefault(int(r["bucket"].timestamp()), maker_taker.Mix())
        mix.add(maker_taker.Mix(r["fills"], float(r["notional"]), float(r["taker_notional"])))
    taking: dict[str, dict[tuple, dict]] = {label: {} for label in labels.values()}
    for r in taking_rows:
        market = taking[labels[r["wallet"]]].setdefault(
            (r["exchange"], r["symbol"]), {"symbol": r["symbol"], "bought": 0.0, "sold": 0.0})
        market["bought" if r["side"] == "buy" else "sold"] += float(r["notional"])
    out = []
    for label, group in wallet_groups(wallets).items():
        markets = sorted(taking[label].values(), key=lambda m: m["bought"] + m["sold"], reverse=True)
        out.append({"label": label, "venue": group["venue"], "addresses": len(group["addresses"]),
                    **maker_taker.summarize(buckets[label], now), "taking": markets[:3]})
    return jsonify(bucket_minutes=int(maker_taker.BUCKET.total_seconds() // 60),
                   shift_points=maker_taker.SHIFT_POINTS,
                   min_hour_notional=maker_taker.MIN_HOUR_NOTIONAL,
                   min_hour_fills=maker_taker.MIN_HOUR_FILLS, wallets=out)


ACCOUNT_RANK_MAX_LIMIT = 100


@bp.get("/large-trade-accounts")
def large_trade_accounts():
    """Accounts ranked by the notional of their large trades in the last
    `hours`, on either side: who moves size, tracked or not. Computed at most
    hourly (LONG_CACHE_SECONDS); `as_of` says when."""
    try:
        hours = min(max(int(request.args.get("hours", 24)), 1), LARGE_TRADE_MAX_HOURS)
        limit = min(max(int(request.args.get("limit", 25)), 1), ACCOUNT_RANK_MAX_LIMIT)
    except ValueError:
        return jsonify(error="hours and limit must be whole numbers"), 400
    labels = current_app.extensions.get("wallet_labels", {})
    now = datetime.now(timezone.utc)
    since = now - timedelta(hours=hours)
    accounts = []
    for rank, r in enumerate(_store().large_trade_accounts(since, limit), start=1):
        notional, bought = float(r["notional"]), float(r["bought"])
        accounts.append({
            "rank": rank, "exchange": r["exchange"], "account": r["account"], "address": _owner(r["address"]),
            "label": labels.get((r["exchange"], r["account"])),
            "url": _explorer_url(r["exchange"], r["account"]),
            "trades": r["trades"], "notional": notional, "bought": bought, "sold": notional - bought,
            "taker_pct": float(r["taker_notional"]) / notional * 100 if notional else None,
            "markets": list(r["markets"]), "last_time": int(r["last_ts"].timestamp()),
        })
    return jsonify(hours=hours, limit=limit, as_of=int(now.timestamp()), accounts=accounts)


# The positions section compares the newest snapshot with the one about an
# hour before it; snapshots come every five minutes, so one falls in the slack.
POSITION_CHANGE = timedelta(hours=1)
POSITION_CHANGE_SLACK = timedelta(minutes=15)


def _position_rows(rows, label_of: dict, registry, prior: dict | None) -> dict[str, list[dict]]:
    """Positions per label, its addresses summed per venue market, with the
    change from `prior` ((wallet, exchange, symbol) -> size), which is None
    when a label has no snapshot from about an hour before."""
    markets: dict[str, dict[tuple[str, str], dict]] = {}
    for r in rows:
        size = float(r["size"])
        m = markets.setdefault(label_of[r["wallet"]], {}).setdefault((r["exchange"], r["symbol"]), {
            "exchange": r["exchange"], "symbol": r["symbol"], "size": 0.0, "mark": None,
            "cost": 0.0, "entry_known": True, "signs": set(), "unrealized_pnl": 0.0, "wallets": set()})
        m["size"] += size
        m["signs"].add(size > 0)
        m["wallets"].add(r["wallet"])
        if r["mark_price"] is not None:
            m["mark"] = float(r["mark_price"])
        if r["entry_price"] is None:
            m["entry_known"] = False
        else:
            m["cost"] += size * float(r["entry_price"])
        m["unrealized_pnl"] += float(r["unrealized_pnl"] or 0)
    out: dict[str, list[dict]] = {}
    for label, by_market in markets.items():
        for (exchange, symbol), m in by_market.items():
            venue = registry.venue_identity(exchange, symbol)
            mark = m["mark"]
            change = None
            if prior is not None:
                before = sum(size for (wallet, ex, sym), size in prior.items()
                             if ex == exchange and sym == symbol and label_of.get(wallet) == label)
                change = m["size"] - before
            out.setdefault(label, []).append({
                "exchange": exchange, "venue": venue.key, "venue_label": venue.label,
                "symbol": symbol, "asset": registry.asset_for(symbol),
                "size": m["size"], "mark": mark,
                # Addresses on opposite sides have no single entry price.
                "entry": m["cost"] / m["size"] if m["entry_known"] and len(m["signs"]) == 1 and m["size"] else None,
                "notional": m["size"] * mark if mark is not None else None,
                "unrealized_pnl": m["unrealized_pnl"],
                "change_size": change,
                "change_notional": change * mark if change is not None and mark is not None else None,
            })
    return out


@bp.get("/wallet-positions")
def wallet_positions():
    """Each tracked wallet's open positions in its newest snapshot, its
    addresses summed, with exposure totals and the change from the snapshot
    about an hour earlier; markets closed since then show at zero."""
    wallets = current_app.extensions.get("tracked_wallets", [])
    registry = current_app.extensions["symbols"]
    store = _store()
    now = datetime.now(timezone.utc)
    addresses = [w["address"] for w in wallets]
    latest = store.wallet_accounts_between(addresses, now - timedelta(days=1), now) if wallets else []
    earlier = store.wallet_accounts_between(
        addresses, now - POSITION_CHANGE - POSITION_CHANGE_SLACK, now - POSITION_CHANGE) if wallets else []
    rows_now = store.wallet_positions_at([(r["exchange"], r["wallet"], r["ts"]) for r in latest])
    rows_then = store.wallet_positions_at([(r["exchange"], r["wallet"], r["ts"]) for r in earlier])
    label_of = {w["address"]: w["label"] for w in wallets}
    had_then = {r["wallet"] for r in earlier}
    prior = {(r["wallet"], r["exchange"], r["symbol"]): float(r["size"]) for r in rows_then}
    current = _position_rows(rows_now, label_of, registry, prior)
    # Markets a wallet held an hour ago and has since closed.
    closed = _position_rows(rows_then, label_of, registry, None)
    out = []
    for label, group in wallet_groups(wallets).items():
        accounts = [r for r in latest if r["wallet"] in group["addresses"]]
        comparable = bool(accounts) and all(a["wallet"] in had_then for a in accounts)
        rows = current.get(label, [])
        if not comparable:
            for row in rows:
                row["change_size"] = row["change_notional"] = None
        else:
            held = {(row["exchange"], row["symbol"]) for row in rows}
            for row in closed.get(label, []):
                if (row["exchange"], row["symbol"]) not in held:
                    rows.append({**row, "size": 0.0, "notional": 0.0, "entry": None, "unrealized_pnl": 0.0,
                                 "change_size": -row["size"],
                                 "change_notional": -row["notional"] if row["notional"] is not None else None})
        notionals = [row["notional"] for row in rows if row["notional"] is not None]
        long = sum(n for n in notionals if n > 0)
        short = -sum(n for n in notionals if n < 0)
        # Hyperliquid's unified accounts report no equity: sum what is reported,
        # and give leverage only when every account holding positions reported.
        reported = [a["equity"] for a in accounts if a["equity"] is not None]
        equity = float(sum(reported)) if reported else None
        backed = all(a["equity"] is not None for a in accounts if a["positions"])
        out.append({
            "label": label, "venue": group["venue"], "addresses": len(group["addresses"]),
            "as_of": int(min(a["ts"] for a in accounts).timestamp()) if accounts else None,
            "equity": equity, "equity_partial": len(reported) < len(accounts),
            "long": long, "short": short, "net": long - short, "gross": long + short,
            "leverage": (long + short) / equity if equity and backed else None,
            "unrealized_pnl": sum(row["unrealized_pnl"] for row in rows),
            "positions": sum(1 for row in rows if row["size"]),
            "rows": sorted(rows, key=lambda row: abs(row["notional"] or 0), reverse=True),
        })
    return jsonify(change_hours=POSITION_CHANGE.total_seconds() / 3600, wallets=out)


@bp.get("/wallet-position-history")
def wallet_position_history():
    """Each tracked wallet's position in one market at every snapshot of the
    window, its addresses summed per five minutes: the chart's position lines."""
    symbol = request.args.get("symbol", "")
    try:
        hours = min(max(float(request.args.get("hours", 48)), 1.0), 24 * 14)
    except ValueError:
        return jsonify(error="hours must be a number"), 400
    wallets = current_app.extensions.get("tracked_wallets", [])
    labels = {w["address"]: w["label"] for w in wallets}
    since = datetime.now(timezone.utc) - timedelta(hours=hours)
    rows = _store().wallet_position_history(symbol, list(labels), since) if wallets else []
    series: dict[str, dict[int, float]] = {label: {} for label in labels.values()}
    for r in rows:
        points = series[labels[r["wallet"]]]
        time = int(r["ts"].timestamp()) // 300 * 300
        points[time] = points.get(time, 0.0) + float(r["size"])
    return jsonify({label: [{"time": time, "size": size} for time, size in sorted(points.items())]
                    for label, points in series.items()})


@bp.get("/execution-history")
def execution_history():
    """Cheapest-venue statistics from scheduled captures. Fees are applied
    here: base tiers by default, or ?fees=venue:tier,… for chosen tiers and
    ?discounts=program:level,… for token discounts."""
    q = request.args
    asset = q.get("asset", "")
    if asset not in HISTORY_ASSETS:
        return jsonify(error=f"History is collected for {', '.join(HISTORY_ASSETS)}."), 400
    side = q.get("side", "")
    if side not in HISTORY_SIDES:
        return jsonify(error=f"side must be {', '.join(HISTORY_SIDES[:-1])} or {HISTORY_SIDES[-1]}"), 400
    days = q.get("days", "7")
    if not days.isdigit() or int(days) not in HISTORY_WINDOWS_DAYS:
        windows = " or ".join(str(window) for window in HISTORY_WINDOWS_DAYS)
        return jsonify(error=f"days must be {windows}"), 400
    days = int(days)
    def pairs(name):
        return dict(pair.partition(":")[::2] for pair in q.get(name, "").split(",") if pair)
    requested, requested_discounts = pairs("fees"), pairs("discounts")
    try:
        tiers = selected_tiers(requested)
        discounts = selected_discounts(requested_discounts)
    except ValueError as error:
        return jsonify(error=str(error)), 400
    registry = current_app.extensions["symbols"]
    asset_class = registry.metadata(asset).asset_class
    rates = {venue: account_taker_bps(venue, tier, asset_class, discounts) for venue, tier in tiers.items()}
    fees = {venue: float(rate) if rate is not None else None for venue, rate in rates.items()}
    since = datetime.now(timezone.utc) - timedelta(days=days)
    rows = _store().execution_samples(asset, ["buy", "sell"] if side == ROUND_TRIP else [side], since)
    listings = execution_listings(registry, asset)
    scaled = {venue for venue, schedule in FEE_SCHEDULES.items() if schedule.get("market_fee_factor")}
    sizes = summarise(rows, side, fees, scaled=scaled)
    for size in sizes:
        for entry in size["venues"]:
            venue, symbol = entry["venue"], listings.get(entry["venue"])
            entry["label"] = FEE_SCHEDULES[venue]["label"] if venue in FEE_SCHEDULES else venue
            entry["identity"] = (registry.venue_identity(REGISTRY[venue].exchange, symbol).key
                                 if symbol and venue in REGISTRY else venue)
    captured = [row["ts"] for row in rows]
    return jsonify(
        asset=asset, side=side, days=days, interval_seconds=HISTORY_INTERVAL_SECONDS,
        first_capture=min(captured).isoformat() if captured else None,
        last_capture=max(captured).isoformat() if captured else None,
        custom_fees=any(tiers[venue]["id"] != FEE_SCHEDULES[venue]["default_tier"] for venue in requested)
        or any(discounts[program]["id"] != DISCOUNT_PROGRAMS[program]["default_level"]
               for program in requested_discounts),
        sizes=sizes,
    )


def _compact_sizes(sizes) -> list[float | int]:
    """Four significant figures, far below a heatmap's resolution, and no
    trailing empty buckets: a short array means zero beyond its end."""
    values = [0 if size == 0 else float(f"{size:.4g}") for size in sizes]
    while values and values[-1] == 0:
        values.pop()
    return values


@bp.get("/depth-heatmap")
def depth_heatmap():
    """Stored order-book depth near the mid for one coin on one venue, one
    real snapshot per column; longer windows use longer columns."""
    q = request.args
    asset = q.get("asset", "")
    if asset not in HISTORY_ASSETS:
        return jsonify(error=f"Depth is stored for {', '.join(HISTORY_ASSETS)}."), 400
    registry = current_app.extensions["symbols"]
    listings = execution_listings(registry, asset)
    venue = q.get("venue", "")
    if venue not in listings:
        return jsonify(error=f"venue must be one of {', '.join(listings)}"), 400
    steps = {hours: step for hours, step, _label in HEATMAP_WINDOWS}
    hours = q.get("hours", "24")
    if not hours.isdigit() or int(hours) not in steps:
        return jsonify(error=f"hours must be {', '.join(str(window) for window in steps)}"), 400
    hours = int(hours)
    since = datetime.now(timezone.utc) - timedelta(hours=hours)
    rows = _store().depth_snapshots(asset, venue, since, steps[hours])
    schedule = FEE_SCHEDULES[venue]
    return jsonify(
        asset=asset, venue=venue, label=schedule["label"],
        identity=registry.venue_identity(REGISTRY[venue].exchange, listings[venue]).key,
        hours=hours, step_seconds=steps[hours], window_bps=WINDOW_BPS,
        columns=[{
            "time": int(row["slot"].timestamp()), "captured_at": row["ts"].isoformat(),
            "source": row["source"], "bucket_bps": row["bucket_bps"], "mid": row["mid"],
            "quote_currency": row["quote_currency"], "usd_rate": row["usd_rate"],
            "book_age_seconds": row["book_age_seconds"],
            "bid_reach_bps": row["bid_reach_bps"], "ask_reach_bps": row["ask_reach_bps"],
            "bid_levels": row["bid_levels"], "ask_levels": row["ask_levels"],
            "bids": _compact_sizes(row["bids"]), "asks": _compact_sizes(row["asks"]),
        } for row in rows],
    )