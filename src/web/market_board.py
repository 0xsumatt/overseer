"""What the Funding page covers: the tracked assets (symbols.toml), and every other perp
that trades BUSY a day on two exchanges, matched across them (core/market_match.py)."""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from flask import current_app

from core.dividends import PAID_BPS, PAYMENTS_FOR, Dividend, Dividends, is_stock
from core.market_match import Market, match_markets
from core.positions import asset_id
from core.symbols import AssetMetadata, SymbolRegistry

BUSY = 1_000_000            # dollars
BOARD_TTL_SECONDS = 60
SLOW_TTL_SECONDS = 1800     # what each market is on, and dividends


@dataclass(frozen=True, slots=True)
class Board:
    registry: SymbolRegistry                            # that knows the untracked assets too
    markets: Mapping[str, list[Mapping[str, Any]]]      # asset -> its readings, one an exchange


def _kind(said: Iterable[str]) -> tuple[str, str, str]:
    """An asset's family, class and group, from what the exchanges say it is. Bybit tells
    funds from companies; Extended has one word for all that is not a coin."""
    said = {word.upper() for word in said}
    if "ETF" in said:
        return "traditional", "equity", "etfs"
    if "PREMARKET" in said:
        return "traditional", "equity", "pre_ipo"
    if "COMMODITY" in said:
        return "traditional", "commodity", "commodities"
    if said & {"FOREX", "FX"}:
        return "traditional", "fx", "currencies"
    if said & {"STOCK", "RWA"} or any(word.endswith("EQUITY") for word in said):
        return "traditional", "equity", "stocks"
    return "crypto", "crypto", "crypto"


def _kinds() -> dict[tuple[str, str], tuple[str | None, str | None]]:
    return {(row["exchange"], row["symbol"]): (row["kind"], row["label"])
            for row in current_app.extensions["read_storage"].market_kinds()}


def _read() -> Board:
    registry: SymbolRegistry = current_app.extensions["symbols"]
    readings = {(row["exchange"], row["symbol"]): row for row in current_app.extensions["read_storage"].every_market()}
    known = current_app.extensions["market_facts"].get("kinds", _kinds)
    matched = match_markets(registry, current_app.extensions["symbols_file"].other_names, (
        Market(exchange, symbol, row["name"] or asset_id(registry, symbol), row["mark_price"], row["volume_24h"] or 0.0)
        for (exchange, symbol), row in readings.items()))
    markets, metadata = {}, {}
    for asset, found in matched.items():
        own = registry.listings(asset)
        if not own:
            if len({market.exchange for market in found if market.volume_24h >= BUSY}) < 2:
                continue
            said = [known.get((market.exchange, market.symbol), (None, None)) for market in found]
            metadata[asset] = AssetMetadata(*_kind(kind for kind, _ in said if kind),
                                            label=next((label for _, label in said if label), asset))
        # One an exchange: the tracked one, or else the busiest.
        best = {registry.venue_identity(market.exchange, market.symbol).key: readings[market.exchange, market.symbol]
                for market in sorted(found, key=lambda market: (market.symbol in own.values(), market.volume_24h))}
        markets[asset] = list(best.values())
    return Board(registry.knowing(metadata), markets)


def board() -> Board:
    return current_app.extensions["market_board"].get("board", _read)


def untracked_markets(asset: str) -> list[tuple[str, str]]:
    """The (exchange, symbol) of an asset's markets on exchanges where symbols.toml lists
    none, and so whose settled funding is not collected."""
    registry: SymbolRegistry = current_app.extensions["symbols"]
    listed = {registry.venue_identity(venue.split("_")[0], symbol).key
              for venue, symbol in registry.listings(asset).items()}
    markets = [(row["exchange"], row["symbol"]) for row in board().markets.get(asset, ())]
    return [market for market in markets if registry.venue_identity(*market).key not in listed]


def stock_dividends(board: Board, tracked: Dividends) -> dict[str, Dividend]:
    """asset -> the dividend its funding reflects today, for the stocks that have one.
    `tracked` knows the tracked ones'. For the others there is the calendar and, where it
    may lack one, a guess: longs being paid as fast as a dividend would pay them."""
    def pays(asset: str) -> bool:
        return is_stock(board.registry, asset) and board.registry.metadata(asset).group != "pre_ipo"

    def read() -> Dividends:
        now = datetime.now(UTC)
        return Dividends(board.registry, now, current_app.extensions["read_storage"].dividend_calendar(
            [asset for asset in board.markets if pays(asset)], (now - PAYMENTS_FOR).date()))

    others = current_app.extensions["market_facts"].get("dividends", read)
    out = {}
    for asset, readings in board.markets.items():
        if not pays(asset):
            continue
        known = tracked if board.registry.listings(asset) else others
        found = known.current(asset)
        if found is None and known.unsure(asset):
            # A rate nobody trades at can be anything.
            paid = max((-row["rate"] * 24 / row["interval_hours"] * 10_000 for row in readings
                        if (row["volume_24h"] or 0) >= BUSY), default=0.0)
            found = Dividend(paid_bps=paid) if paid >= PAID_BPS else None
        if found is not None:
            out[asset] = found
    return out
