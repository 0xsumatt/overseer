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

from flask import Blueprint, Response, current_app, jsonify, request
from core.positions import asset_id

bp = Blueprint("api", __name__, url_prefix="/api")


# How long a response is shared where that is longer than the default 30
# seconds: none of these gains anything new sooner.
CACHE_SECONDS = {
    "api.large_trade_accounts": 3600,       # a ranking over hours or days
    "api.volume_oi_ratio": 300,             # bars of 15 minutes or more
    "api.execution_history": 300,           # days of five-minute captures
    "api.funding_history_multi": 300,       # hourly settlements
    "api.liquidity_history_multi": 120,     # five-minute snapshots
}
# Served from cache even to a no-cache request: the wallets page's heaviest read.
ALWAYS_CACHED = frozenset({"api.large_trade_accounts"})


def _force_refresh() -> bool:
    """A no-cache request must reach storage, then replace the cached response,
    except on the endpoints in ALWAYS_CACHED."""
    return request.cache_control.no_cache and request.endpoint not in ALWAYS_CACHED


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
        key, response, ttl_seconds=CACHE_SECONDS.get(request.endpoint))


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
