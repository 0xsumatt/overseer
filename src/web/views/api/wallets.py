"""Tracked-wallet endpoints: share, flows, fills, live feed, maker/taker mix and positions."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from flask import current_app, jsonify, request
from web import maker_taker
from web.views.api.common import (
    _store, bp, float_arg, int_arg,
)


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
    hours = float_arg("hours", 48, 1.0, 24 * 14)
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

FEED_HOURS = 24
FEED_MAX_LIMIT = 200
FEED_MAX_MIN_USD = 10_000_000


@bp.get("/wallet-feed")
def wallet_feed():
    """Tracked wallets' newest fills of at least `min_usd` in the last day,
    newest first, or one wallet's (`wallet`: its label): the live feed."""
    wallets = current_app.extensions.get("tracked_wallets", [])
    label = request.args.get("wallet") or None
    min_usd = float_arg("min_usd", 10_000, 0.0, FEED_MAX_MIN_USD)
    limit = int_arg("limit", 100, 1, FEED_MAX_LIMIT)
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
    hours = float_arg("hours", 48, 1.0, 24 * 14)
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
