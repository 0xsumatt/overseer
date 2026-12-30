"""Which markets are the same asset, among every perp the exchanges list.

The assets in symbols.toml are matched there by hand. For the rest, exchanges mostly
agree on a name, but not always: Brent is BZ, XBR and BRENTOIL, and QNT is a coin on
Binance and a stock on Extended. So a name only suggests a match and the price decides
it: two markets are one asset where they share a name, or go by names listed as one in
symbols.toml ([other_names]), and trade at the same price.
"""
from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from core.symbols import SymbolRegistry

# How far apart two exchanges' prices of one thing can be. Nearly all are within 1%, but
# INIT was 5% apart while one side of it paid 1,300% a year.
SAME_PRICE = 0.10
# A market can be for many of a cheap coin: 1000PEPE, SHIB1000, 1MBABYDOGE.
_MANY = re.compile(r"(?P<before>1M|10{3,6}|)(?P<name>\D.*?)(?P<after>10{3,6}|)")


@dataclass(frozen=True, slots=True)
class Market:
    """One perp as it stands. `name` is the underlying as the exchange names it."""

    exchange: str
    symbol: str
    name: str
    price: float
    volume_24h: float


@dataclass(frozen=True, slots=True)
class _Group:
    """Markets of one name at one price, for one of whatever it is."""

    price: float
    markets: list[Market]


def _read(market: Market) -> tuple[str, float]:
    """Its name and price for one: without the number it is for, and without the STOCK
    that Bybit adds where a coin has a stock's ticker."""
    name = market.name.upper()
    match = _MANY.fullmatch(name)
    if match is None:
        return name, market.price
    many = 1
    for number in (match["before"], match["after"]):
        many *= 1_000_000 if number == "1M" else int(number or 1)
    name = match["name"]
    if market.exchange == "bybit" and len(name) > 5:
        name = name.removesuffix("STOCK")
    return name, market.price / many


def _same_price(a: float, b: float) -> bool:
    return abs(a / b - 1) < SAME_PRICE


def match_markets(registry: SymbolRegistry, other_names: Mapping[str, Iterable[str]],
                  markets: Iterable[Market]) -> dict[str, list[Market]]:
    """asset -> its markets, the busiest first. `other_names`: asset -> what else it is
    called. One written "extended:QNT-USD" is that market alone, taken at its word
    whatever its price: some are in another currency."""
    markets = sorted((market for market in markets if market.price > 0), key=lambda market: -market.volume_24h)
    tracked = {(venue.split("_")[0], symbol): asset
               for asset in registry.assets() for venue, symbol in registry.listings(asset).items()}
    # What a tracked asset is called on one exchange leads to it on the others.
    leads: dict[str, set[str]] = defaultdict(set)
    for market in markets:
        if asset := tracked.get((market.exchange, market.symbol)):
            leads[_read(market)[0]].add(asset)
    called = {name: assets.pop() for name, assets in leads.items() if len(assets) == 1}
    told: dict[tuple[str, str], str] = {}
    for asset, names in other_names.items():
        for name in names:
            exchange, _, symbol = name.partition(":")
            if symbol:
                told[exchange, symbol] = asset
            else:
                called[name] = asset

    groups: dict[str, list[_Group]] = defaultdict(list)

    def join(asset: str, market: Market, price: float, *, first: bool = False) -> None:
        found = groups[asset]
        group = next((group for group in found if first or _same_price(price, group.price)), None)
        if group is None:
            group = _Group(price, [])
            found.append(group)
        group.markets.append(market)

    # Tracked assets come first, so that the others are held against their price.
    for market in markets:
        if asset := tracked.get((market.exchange, market.symbol)):
            join(asset, market, _read(market)[1], first=True)
    thousands = []
    for market in markets:
        key = (market.exchange, market.symbol)
        if key in tracked or key in told:
            continue
        name, price = _read(market)
        if name.startswith("K") and len(name) > 1:
            thousands.append((market, name, price))
        else:
            join(called.get(name, name), market, price)
    # kBONK is a thousand BONK; KAS is only KAS. The price tells which.
    for market, name, price in thousands:
        one = called.get(name[1:], name[1:])
        if any(_same_price(price / 1000, group.price) for group in groups.get(one, ())):
            join(one, market, price / 1000)
        else:
            join(called.get(name, name), market, price)
    for market in markets:
        if asset := told.get((market.exchange, market.symbol)):
            if (market.exchange, market.symbol) not in tracked:
                join(asset, market, _read(market)[1], first=True)

    # A second thing of the same name is told apart by its busiest exchange.
    return {asset if index == 0 else f"{asset} ({group.markets[0].exchange})": group.markets
            for asset, found in groups.items() for index, group in enumerate(found)}
