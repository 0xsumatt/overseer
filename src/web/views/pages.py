"""HTML pages: login/logout, candle dashboard, basis view, internal health."""

from __future__ import annotations

from collections import Counter
from datetime import UTC, datetime, timedelta

from flask import (Blueprint, current_app, flash, redirect, render_template,
                   request, url_for)
from flask_login import login_required, login_user, logout_user

from web.auth import role_required, verify_credentials
from web.referrals import referral_links, referral_links_allowed, visitor_country
from core.geoip import STALE_AFTER
from core.depth import HEATMAP_WINDOWS, WINDOW_BPS
from core.execution import MAX_BOOK_AGE_SECONDS, NOTIONALS
from core.execution_fees import DISCOUNT_PROGRAMS, FEE_SCHEDULES, execution_listings
from core.execution_funding import HOLDS
from core.execution_history import HISTORY_ASSETS, HISTORY_NOTIONALS, HISTORY_WINDOWS_DAYS
from data_collection.exchanges.registry import REGISTRY
from scheduler.targets import load_targets
from web import maker_taker
from web.views.api.large_trades import LIQUIDATION_DEFAULT_USD
from web.views.api.wallets import FILL_HISTORY_DAYS, fill_rollup, wallet_groups
from web.views.execution import execution_assets

bp = Blueprint("pages", __name__)


def _store():
    return current_app.extensions["read_storage"]


def _fee_settings(registry) -> dict:
    """What the fee settings table needs: schedules and token discounts, less
    the catalog's notes (pages link to each venue's own pages instead), and
    each venue's identity for its colour and display name (a HIP-3 venue's
    from its deployer)."""
    def linked(catalog: dict) -> dict:
        return {key: {field: value for field, value in entry.items() if field != "notes"}
                for key, entry in catalog.items()}
    identities = {}
    for venue in FEE_SCHEDULES:
        dex = getattr(REGISTRY[venue], "dex", "")
        identities[venue] = registry.venue_identity(REGISTRY[venue].exchange, f"{dex}:" if dex else "").key
    return {"fee_schedules": linked(FEE_SCHEDULES), "discount_programs": linked(DISCOUNT_PROGRAMS),
            "venue_identities": identities}


@bp.app_context_processor
def _venue_labels():
    return {
        "venue_labels": current_app.extensions["symbols"].venue_labels(),
    }


@bp.app_template_filter("utc_time")
def _utc_time(value: datetime | None) -> str:
    """Same format as Fmt.dateTime in format.js: `17 Oct 15:51:43 UTC`."""
    if value is None:
        return "—"
    value = value.astimezone(UTC)
    return f"{value.day} {value:%b %H:%M:%S} UTC"


@bp.app_template_filter("age")
def _age(value: timedelta | None) -> str:
    """Same buckets as Fmt.age in format.js: 12s, 3m 05s, 14m, 2h, 3d."""
    if value is None:
        return "—"
    seconds = max(0, int(value.total_seconds()))
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 300:
        return f"{seconds // 60}m {seconds % 60:02d}s"
    if seconds < 3600:
        return f"{seconds // 60}m"
    if seconds < 86_400:
        return f"{seconds // 3600}h"
    return f"{seconds // 86_400}d"


@bp.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        user = verify_credentials(
            _store(), request.form.get("email", ""), request.form.get("password", "")
        )
        if user is not None:
            login_user(user)
            return redirect(request.args.get("next") or url_for("pages.dashboard"))
        flash("Invalid email or password.")
    return render_template("login.html")


@bp.get("/logout")
@login_required
def logout():
    logout_user()
    return redirect(url_for("pages.login"))


def _collected_series() -> list[tuple[str, str, str, str]]:
    """(exchange, market type, symbol, interval) of every series the scheduler
    collects, keyed as its bars are stored. Read from symbols.toml: finding them
    in ohlcv scans a day of every market's bars."""
    ohlcv_targets = load_targets(current_app.extensions["symbols_file"])[0]
    return sorted({
        (REGISTRY[t.venue].exchange.value, REGISTRY[t.venue].market_type_for(t.symbol).value,
         t.symbol, t.interval.value)
        for t in ohlcv_targets
    })


def _chart_series_with_assets() -> list[dict]:
    """Every collected series with its canonical asset, so venue-native symbols
    ("BTC/USDT", "BTC", "BTC-USD") group under one entry and the go-to
    prompt's asset argument finds them."""
    registry = current_app.extensions["symbols"]
    return [
        {"exchange": exchange, "market_type": market_type, "symbol": symbol, "interval": interval,
         "asset": registry.asset_for(symbol) or symbol}
        for exchange, market_type, symbol, interval in _collected_series()
    ]


@bp.get("/")
def dashboard():
    return render_template("dashboard.html", series=_chart_series_with_assets())


@bp.get("/basis")
def basis():
    return render_template("basis.html", series=_chart_series_with_assets())


@bp.get("/funding")
def funding():
    # data comes client-side from /api/funding; the page is just the shell,
    # plus this visitor's referral links for the venue headers
    return render_template("funding.html", referrals=referral_links())


@bp.get("/about")
def about():
    # The referral list follows the same rule as the funding headers; the UK
    # notice shows whether or not this visitor gets the links.
    labels = current_app.extensions["symbols"].venue_labels()
    referrals = sorted(
        ({"label": labels.get(exchange, exchange), "url": url} for exchange, url in referral_links().items()),
        key=lambda referral: referral["label"].lower(),
    )
    return render_template("about.html", referrals=referrals,
                           referrals_configured=bool(current_app.extensions["referrals"]))


@bp.get("/flow")
def flow():
    # data comes client-side from /api/trade-flow; only assets a streaming
    # venue lists can have any
    return render_template("flow.html", assets=current_app.extensions["flow_assets"])


@bp.get("/wallets")
def wallets():
    tracked = current_app.extensions.get("tracked_wallets", [])
    _, rows = fill_rollup(tracked)
    fills = Counter()
    for row in rows:
        fills[row["symbol"]] += row["fills"]
    symbols = [{"symbol": symbol, "fills": count} for symbol, count in fills.most_common()]
    # Each wallet's fill history loads from /api/wallet-fills on the page's timer.
    return render_template("wallets.html", wallets=list(wallet_groups(tracked).values()),
                           symbols=symbols, fill_days=FILL_HISTORY_DAYS,
                           mix_points=f"{maker_taker.SHIFT_POINTS:g}")


LIQUIDATION_SIZES = (10_000, 50_000, 100_000, 250_000, 500_000, 1_000_000, 5_000_000)


def _usd_label(value: float) -> str:
    """$100K, $2.5M: the short form the page's size filters use."""
    return f"${value / 1e6:g}M" if value >= 1e6 else f"${value / 1e3:g}K"


@bp.get("/large-trades")
def large_trades():
    # Data comes client-side; nothing below the stored liquidation floor
    # exists, so the size filter starts there.
    floor = current_app.extensions.get("liquidation_floor") or LIQUIDATION_DEFAULT_USD
    sizes = [floor, *(size for size in LIQUIDATION_SIZES if size > floor)]
    return render_template("large_trades.html",
                           liquidation_sizes=[(size, _usd_label(size)) for size in sizes])


@bp.get("/positions")
def positions():
    response = current_app.make_response(render_template("positions.html"))
    response.headers["Cache-Control"] = "private, no-store"
    return response


@bp.get("/execution")
def execution():
    registry = current_app.extensions["symbols"]
    assets = execution_assets(registry)
    offered = {asset["id"] for asset in assets}
    config = {
        "assets": assets,
        **_fee_settings(registry),
        "notionals": [str(value) for value in NOTIONALS],
        "max_book_age_seconds": MAX_BOOK_AGE_SECONDS,
        "holds": [list(hold) for hold in HOLDS],
        "endpoint": url_for("execution_api.quote"),
        "history": {
            "assets": [asset for asset in HISTORY_ASSETS if asset in offered],
            "windows_days": list(HISTORY_WINDOWS_DAYS),
            "notionals": [str(value) for value in HISTORY_NOTIONALS],
            "endpoint": url_for("api.execution_history"),
        },
    }
    response = current_app.make_response(render_template("execution.html", execution_config=config))
    response.headers["Cache-Control"] = "private, no-store"
    return response


@bp.get("/margin")
def margin():
    registry = current_app.extensions["symbols"]
    config = {
        "assets": execution_assets(registry),
        "holds": [list(hold) for hold in HOLDS],
        **_fee_settings(registry),
        "endpoint": url_for("margin_api.calculate"),
    }
    response = current_app.make_response(render_template("margin.html", margin_config=config))
    response.headers["Cache-Control"] = "private, no-store"
    return response



@bp.get("/depth")
def depth():
    registry = current_app.extensions["symbols"]
    offered = {asset["id"]: asset for asset in execution_assets(registry)}
    config = {
        "assets": [
            {**offered[asset], "venues": [
                {"id": venue, "label": FEE_SCHEDULES[venue]["label"],
                 "identity": registry.venue_identity(REGISTRY[venue].exchange, symbol).key}
                for venue, symbol in execution_listings(registry, asset).items()
            ]}
            for asset in HISTORY_ASSETS if asset in offered
        ],
        "history_assets": list(HISTORY_ASSETS),
        "windows": [[hours, label] for hours, _step, label in HEATMAP_WINDOWS],
        "window_bps": WINDOW_BPS,
        "endpoint": url_for("api.depth_heatmap"),
    }
    return render_template("depth.html", depth_config=config)


@bp.get("/health")
@role_required("can_view_internal")
def health():
    # Read from the configuration, so a series that stopped long ago still
    # shows (as stale) without the query reading all of history.
    freshness = [dict(row, stale=row["last_ts"] is None or row["stale_factor"] > 3)
                 for row in _store().freshness(_collected_series())]
    lookup = current_app.extensions["country_lookup"]
    built = lookup.built()
    age = datetime.now(UTC) - built if built else None
    geo = {
        "path": lookup.path, "built": built, "age": age,
        "stale": age is None or age > STALE_AFTER,
        "address": request.remote_addr, "country": visitor_country(),
        "referrals": referral_links_allowed(),
    }
    return render_template("health.html", freshness=freshness, jobs=_store().job_health(), geo=geo)