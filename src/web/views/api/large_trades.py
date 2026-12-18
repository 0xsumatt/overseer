"""Large-trade endpoints: large trades, liquidations and the accounts behind them."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from flask import current_app, jsonify
from web.views.api.common import (
    _store, bp, float_arg, int_arg,
)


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
    hours = int_arg("hours", 24, 1, LARGE_TRADE_MAX_HOURS)
    limit = int_arg("limit", 100, 1, LARGE_TRADE_MAX_LIMIT)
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
    hours = int_arg("hours", 24, 1, LARGE_TRADE_MAX_HOURS)
    limit = int_arg("limit", 100, 1, LIQUIDATION_MAX_LIMIT)
    min_usd = float_arg(
        "min_usd", current_app.extensions.get("liquidation_floor") or LIQUIDATION_DEFAULT_USD, 0.0, None)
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

ACCOUNT_RANK_MAX_LIMIT = 100


@bp.get("/large-trade-accounts")
def large_trade_accounts():
    """Accounts ranked by the notional of their large trades in the last
    `hours`, on either side: who moves size, tracked or not. Computed at most
    hourly (LONG_CACHE_SECONDS); `as_of` says when."""
    hours = int_arg("hours", 24, 1, LARGE_TRADE_MAX_HOURS)
    limit = int_arg("limit", 25, 1, ACCOUNT_RANK_MAX_LIMIT)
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
