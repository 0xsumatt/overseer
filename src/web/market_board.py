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
    if "COMMODITY" in said:
        return "traditional", "commodity", "commodities"
    if said & {"FOREX", "FX"}:
        return "traditional", "fx", "currencies"
    if said & {"STOCK", "RWA", "PREMARKET"} or any(word.endswith("EQUITY") for word in said):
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
    symbols = {row["symbol"]: asset for asset in metadata for row in markets[asset]}
    return Board(registry.knowing(metadata, symbols), markets)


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
    `tracked` knows the tracked ones'. For the others there is the calendar and, as it
    misses half of funds', a guess: a fund whose longs were paid as much as by one within
    a day, and still are. The rate alone would nearly always be something else, as would
    either on the foreign companies the calendar lacks (README, Dividends)."""
    stocks = [asset for asset in board.markets if is_stock(board.registry, asset)]

    def read() -> Dividends:
        now, store = datetime.now(UTC), current_app.extensions["read_storage"]
        paying = [(row["exchange"], row["symbol"]) for asset in stocks
                  if board.registry.metadata(asset).group == "etfs" and not board.registry.listings(asset)
                  for row in board.markets[asset]
                  if (row["volume_24h"] or 0) >= BUSY and -row["rate"] / row["interval_hours"] * 24 * 10_000 >= PAID_BPS]
        # A rate is for its whole interval, and these are an hour's each.
        paid = [{**row, "rate": row["rate"] / row["interval_hours"]}
                for row in store.market_history(paying, hours=24, bucket_minutes=60)] if paying else []
        return Dividends(board.registry, now, store.dividend_calendar(stocks, (now - PAYMENTS_FOR).date()), paid)

    others = current_app.extensions["market_facts"].get("dividends", read)
    found = {asset: (tracked if board.registry.listings(asset) else others).current(asset) for asset in stocks}
    return {asset: dividend for asset, dividend in found.items() if dividend is not None}
