"""Public JSON API feeding the analytics pages: the Blueprint, its response
cache hooks, shared helpers and query-argument parsing.

Decimal -> float happens HERE (the serialization edge), never in the query
layer. Candle payloads use lightweight-charts' native shape:
{time: <unix seconds>, open, high, low, close} plus volume.
"""

from __future__ import annotations

import csv
import io
import math
import os
import time

from flask import Blueprint, Response, current_app, g, jsonify, request
from core.positions import asset_id
from web.cache import SPARE_SECONDS

bp = Blueprint("api", __name__, url_prefix="/api")


# How long a response is shared where that is longer than the default 30
# seconds: none of these gains anything new sooner.
CACHE_SECONDS = {
    "api.large_trade_accounts": 3600,       # a ranking over hours or days
    "api.volume_oi_ratio": 300,             # bars of 15 minutes or more
    "api.execution_history": 300,           # days of five-minute captures
    "api.funding_history_multi": 300,       # hourly settlements
    "api.liquidity_history_multi": 120,     # five-minute snapshots
    "api.funding": 60,                      # the same
    "api.funding_markets": 60,
}
# Served from cache even to a no-cache request: the wallets page's heaviest read.
ALWAYS_CACHED = frozenset({"api.large_trade_accounts"})
# Any other no-cache request reads storage unless the shared copy is newer than
# this, so however hard someone reloads, a query runs once in that time.
FRESH_SECONDS = 5
# How long a request waits for another to work out the same answer, when there is no
# earlier one to give: as long as a page waits for it.
WAIT_SECONDS = 12


def _cache_key() -> str:
    return f"{request.endpoint}:{request.full_path}"


@bp.before_request
def _serve_cached_response():
    """A ready-made answer, or none for the one request that is to work it out. Until it
    has, the others get the last answer, or wait where there is none."""
    cache, key = current_app.extensions["response_cache"], _cache_key()
    anew = request.cache_control.no_cache and request.endpoint not in ALWAYS_CACHED
    patience = time.monotonic() + WAIT_SECONDS
    g.claim = None
    while True:
        cached = cache.get(key)
        if cached is not None and not (anew and int(cached.headers["Age"]) >= FRESH_SECONDS):
            return cached
        if g.claim is not None:
            return None
        g.claim = cache.claim(key)
        if g.claim is not None:
            continue                    # it may have come just before the claim did
        if not anew and (spare := cache.get(key, spare=SPARE_SECONDS)) is not None:
            return spare
        if time.monotonic() > patience:
            # Working it out here too would only slow the one that is.
            return jsonify(error="This is taking longer than usual. Try again shortly."), 503
        time.sleep(0.05)


@bp.after_request
def _cache_successful_response(response: Response) -> Response:
    if response.headers.get("X-Overseer-Cache") == "HIT":
        return response
    return current_app.extensions["response_cache"].put(
        _cache_key(), response, ttl_seconds=CACHE_SECONDS.get(request.endpoint))


@bp.teardown_request
def _give_back_claim(_error: BaseException | None) -> None:
    if (claim := g.pop("claim", None)) is not None:
        os.close(claim)


def _store():
    return current_app.extensions["read_storage"]


def _float_or_none(value):
    return float(value) if value is not None else None


class BadArgument(ValueError):
    """A query argument that is not a usable number; answered with 400."""


@bp.errorhandler(BadArgument)
def _bad_argument(error: BadArgument):
    return jsonify(error=str(error)), 400


def _number_arg(name: str, default, low, high, cast, kind: str):
    """Query argument `name` parsed with `cast` and clamped to [low, high]
    (None: unbounded on that side); `default` when absent or empty, and None
    stays None. Raises BadArgument for non-numeric or non-finite input."""
    raw = request.args.get(name)
    if raw is None or raw == "":
        if default is None:
            return None
        value = cast(default)
    else:
        try:
            value = cast(raw)
        except ValueError:
            raise BadArgument(f"{name} must be {kind}") from None
        if not math.isfinite(value):
            raise BadArgument(f"{name} must be a finite number")
    if low is not None:
        value = max(value, low)
    if high is not None:
        value = min(value, high)
    return cast(value)


def int_arg(name: str, default: int | None, low: int | None, high: int | None) -> int | None:
    """A whole-number query argument; see _number_arg."""
    return _number_arg(name, default, low, high, int, "a whole number")


def float_arg(name: str, default: float | None, low: float | None, high: float | None) -> float | None:
    """A numeric query argument; see _number_arg."""
    return _number_arg(name, default, low, high, float, "a number")


def funding_table() -> list[dict]:
    """ReadStorage.funding_table(), read once a minute however many ask: it sorts a whole
    day of snapshots, and those come every five minutes."""
    return current_app.extensions["market_board"].get("funding table", _store().funding_table)


def _funding_symbols_for_asset(registry, requested_asset: str) -> list[str]:
    """Resolve every current venue symbol represented by one funding asset."""
    if not requested_asset:
        return []
    asset = asset_id(registry, requested_asset)
    symbols = {requested_asset, asset, *registry.listings(asset).values()}
    symbols.update(
        row["symbol"]
        for row in funding_table()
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
