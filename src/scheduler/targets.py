from __future__ import annotations

import tomllib
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path

from core.enums import MarketType, Timeframe
from core.symbols import SymbolConfigError, SymbolRegistry
from data_collection.base import Capability
from data_collection.exchanges.registry import REGISTRY, STREAM_REGISTRY


@dataclass(frozen=True)
class ScrapeTarget:
    venue: str
    symbol: str
    interval: Timeframe
    poll_seconds: int = 60
    backfill_days: int = 2

    @property
    def job_id(self) -> str:
        return f"ohlcv:{self.venue}:{self.symbol}:{self.interval}"


@dataclass(frozen=True)
class FundingTarget:
    """Settled funding history for one perp symbol, collected once an hour just
    after settlements land (8-hourly venues settle on the hour too). Resume-
    based, so an hour without a settlement returns nothing new."""
    venue: str
    symbol: str
    backfill_days: int = 14

    @property
    def job_id(self) -> str:
        return f"funding:{self.venue}:{self.symbol}"


@dataclass(frozen=True)
class LiquidityTarget:
    """Point-in-time OI/volume snapshots for a batch of perp symbols on one
    venue. Batched because HL serves all coins in one call."""
    venue: str
    symbols: tuple[str, ...]
    poll_seconds: int = 300

    @property
    def job_id(self) -> str:
        return f"liquidity:{self.venue}"


@dataclass(frozen=True)
class OrderBookTarget:
    """One scheduled best-bid/ask snapshot for a venue market."""

    venue: str
    symbol: str
    poll_seconds: int = 60

    @property
    def job_id(self) -> str:
        return f"orderbook:{self.venue}:{self.symbol}"


@dataclass(frozen=True)
class StreamTarget:
    """One websocket feed. `capture` means the stream stays connected but only
    writes inside funding-settlement windows (scheduler/capture.py); False is
    the continuous tape, which is a much larger storage commitment.

    `all_markets` subscribes every market as well (on Hyperliquid, the HIP-3
    `dexes` too): tracked `wallets` (lower-cased account references) and
    trades of at least `large_trade_usd` are kept from all of them, while the
    flow and the tape stay on the configured `symbols`."""

    venue: str
    symbols: tuple[str, ...]
    capture: bool = True
    all_markets: bool = False
    dexes: tuple[str, ...] = ()
    large_trade_usd: Decimal | None = None
    wallets: tuple[str, ...] = ()


def load_stream_targets(path: str | Path) -> list[StreamTarget]:

    p = Path(path)
    with p.open("rb") as f:
        data = tomllib.load(f)

    registry = SymbolRegistry.from_config(data)
    venues_cfg = data.get("venues", {})
    errors: list[str] = []
    out: list[StreamTarget] = []
    # HIP-3 deployers' markets ride on Hyperliquid's socket.
    dexes = tuple(getattr(REGISTRY[v], "dex", "") for v in venues_cfg if getattr(REGISTRY.get(v), "dex", ""))
    wallets: dict[str, list[str]] = {}
    for i, entry in enumerate(data.get("wallets", [])):
        venue, address, label = entry.get("venue"), entry.get("address"), entry.get("label")
        if venue not in REGISTRY:
            errors.append(f"wallets[{i}]: unknown venue {venue!r}")
        elif not REGISTRY[venue].is_account_ref(address):
            errors.append(f"wallets[{i}]: invalid account {address!r} for venue {venue}")
        elif not (isinstance(label, str) and label):
            errors.append(f"wallets[{i}]: missing label")
        else:
            wallets.setdefault(venue, []).append(address.lower())

    for venue, section in venues_cfg.items():
        mode = section.get("stream")
        if not mode:
            continue
        if venue not in STREAM_REGISTRY:
            errors.append(
                f"[venues.{venue}] has stream = {mode!r} but no websocket adapter "
                f"is registered (have: {sorted(STREAM_REGISTRY)})"
            )
            continue
        perp_syms = tuple(
            sym for sym in registry.venue_symbols(venue)
            if REGISTRY[venue].market_type_for(sym) == MarketType.PERP
        )
        if not perp_syms:
            errors.append(f"[venues.{venue}] has stream enabled but lists no perps")
            continue
        all_markets = bool(section.get("stream_all_markets"))
        large = section.get("large_trade_usd")
        try:
            large_usd = None if large is None else Decimal(str(large))
        except InvalidOperation:
            large_usd = Decimal(-1)
        if large_usd is not None and not large_usd > 0:
            errors.append(f"[venues.{venue}] large_trade_usd must be a positive number, not {large!r}")
            continue
        accounts = tuple(wallets.pop(venue, ()))
        if accounts and not (all_markets and STREAM_REGISTRY[venue].names_accounts):
            errors.append(
                f"wallets on {venue} need its stream to name accounts and stream_all_markets = true, "
                "or fills on unsubscribed markets would be missed"
            )
            continue
        out.append(StreamTarget(
            venue, perp_syms, capture=(mode != "tape"), all_markets=all_markets,
            dexes=dexes if venue == "hyperliquid" and all_markets else (),
            large_trade_usd=large_usd, wallets=accounts,
        ))
    for venue in wallets:
        errors.append(f"wallets on {venue} need [venues.{venue}] stream = true")

    if errors:
        raise ValueError(f"invalid stream config ({p}):\n  - " + "\n  - ".join(errors))
    return out


def load_targets(path: str | Path) -> tuple[
    list[ScrapeTarget],
    list[FundingTarget],
    list[LiquidityTarget],
    list[OrderBookTarget],
]:

    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"symbols config not found: {p}")
    with p.open("rb") as f:
        data = tomllib.load(f)

    errors: list[str] = []

   
    try:
        registry = SymbolRegistry.from_config(data)
    except SymbolConfigError as exc:
        raise ValueError(str(exc)) from exc

    venues_cfg = data.get("venues", {})
    known = set(REGISTRY)
    for venue in venues_cfg:
        if venue not in known:
            errors.append(f"unknown venue [venues.{venue}] (known: {sorted(known)})")
    for asset in registry.assets():
        for venue in registry.listings(asset):
            if venue not in venues_cfg:
                errors.append(
                    f"[assets.{asset}] references venue {venue!r} "
                    "with no [venues.{0}] section".format(venue)
                )

    ohlcv: list[ScrapeTarget] = []
    funding: list[FundingTarget] = []
    liquidity: list[LiquidityTarget] = []
    orderbooks: list[OrderBookTarget] = []

    for venue, section in venues_cfg.items():
        if venue not in known:
            continue
        symbols = registry.venue_symbols(venue)
        if not symbols:
            errors.append(f"[venues.{venue}] has no assets listing it")
            continue
        poll = int(section.get("poll_seconds", 60))
        tfs: list[Timeframe] = []
        for iv in section.get("intervals", ["1m"]):
            try:
                tfs.append(Timeframe(iv))
            except ValueError:
                errors.append(f"[venues.{venue}] invalid interval {iv!r}")
        for sym in symbols:
            for tf in tfs:
                ohlcv.append(ScrapeTarget(venue, sym, tf, poll_seconds=poll))

        perp_syms = [
            sym for sym in symbols
            if REGISTRY[venue].market_type_for(sym) == MarketType.PERP
        ]
        if section.get("funding"):
            if Capability.FUNDING not in REGISTRY[venue].capabilities:
                errors.append(
                    f"[venues.{venue}] has funding = true but its adapter does not "
                    "implement fetch_funding — sync gap? (check the adapter file)"
                )
            else:
                for sym in perp_syms:
                    funding.append(FundingTarget(venue, sym))
        if section.get("liquidity") and perp_syms:
            if Capability.LIQUIDITY not in REGISTRY[venue].capabilities:
                errors.append(
                    f"[venues.{venue}] has liquidity = true but its adapter does not "
                    "implement fetch_liquidity — sync gap? (check the adapter file)"
                )
            else:
                liquidity.append(LiquidityTarget(venue, tuple(perp_syms)))
        if section.get("orderbook"):
            if Capability.BBO not in REGISTRY[venue].capabilities:
                errors.append(
                    f"[venues.{venue}] has orderbook = true but its adapter does not "
                    "implement fetch_bbo — sync gap? (check the adapter file)"
                )
            else:
                orderbook_poll = int(section.get("orderbook_poll_seconds", 60))
                for sym in symbols:
                    orderbooks.append(OrderBookTarget(venue, sym, orderbook_poll))

    if errors:
        raise ValueError(f"invalid symbols config ({p}):\n  - " + "\n  - ".join(errors))
    if not ohlcv:
        raise ValueError(f"symbols config {p} produced no targets")

    return ohlcv, funding, liquidity, orderbooks