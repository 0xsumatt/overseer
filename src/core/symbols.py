from __future__ import annotations

import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import date
from pathlib import Path


class SymbolConfigError(ValueError):
    pass


# Display names, keyed by the exchange id stored with every row. These are the
# only venue names the UI shows; product names ("Binance USD-M (USDT)") stay in
# the fee schedules for tooltips. HIP-3 deployers are named from symbols.toml.
VENUE_NAMES = {
    "binance": "Binance",
    "bybit": "Bybit",
    "hyperliquid": "Hyperliquid",
    "lighter": "Lighter",
    "extended": "Extended",
    "bulk": "BULK",
    "rise": "RISEx",
    "bullet": "Bullet",
    "qfex": "QFEX",
    "phoenix": "Phoenix",
    "backpack": "Backpack",
}


@dataclass(frozen=True, slots=True)
class AssetMetadata:
    family: str
    asset_class: str
    group: str
    label: str
    ex_dates: tuple[date, ...] = ()      # dividends that no calendar we read has (core/dividends.py)


@dataclass(frozen=True, slots=True)
class VenueIdentity:
    key: str
    label: str
    deployer: str | None = None


@dataclass(frozen=True)
class SymbolRegistry:
    # asset id -> {venue id -> venue-native symbol}
    _by_asset: dict[str, dict[str, str]] = field(default_factory=dict)
    # venue-native symbol -> asset id (venue-agnostic; conflicts rejected)
    _by_symbol: dict[str, str] = field(default_factory=dict)
    _metadata: dict[str, AssetMetadata] = field(default_factory=dict)
    _hyperliquid_deployers: dict[str, str] = field(default_factory=dict)

    # -- construction ---------------------------------------------------------

    @classmethod
    def from_config(cls, data: dict) -> "SymbolRegistry":
        """Build symbol, taxonomy, and deployer identity from symbols.toml."""
        assets_cfg = data.get("assets", {})
        by_asset: dict[str, dict[str, str]] = {}
        by_symbol: dict[str, str] = {}
        metadata: dict[str, AssetMetadata] = {}
        deployer_labels: dict[str, str] = {}
        errors: list[str] = []

        for asset, listings in assets_cfg.items():
            if not isinstance(listings, dict) or not listings:
                errors.append(f"[assets.{asset}] must map venue -> symbol")
                continue
            clean: dict[str, str] = {}
            for venue, symbol in listings.items():
                if not isinstance(symbol, str) or not symbol:
                    errors.append(f"[assets.{asset}] {venue}: invalid symbol {symbol!r}")
                    continue
                prior = by_symbol.get(symbol)
                if prior is not None and prior != asset:
                    errors.append(
                        f"symbol {symbol!r} maps to both {prior!r} and {asset!r} — "
                        "one venue symbol must mean one asset"
                    )
                    continue
                clean[venue] = symbol
                by_symbol[symbol] = asset
            if clean:
                by_asset[asset] = clean

        metadata_cfg = data.get("asset_metadata", {})
        if not isinstance(metadata_cfg, dict):
            errors.append("[asset_metadata] must contain asset tables")
        else:
            allowed = {
                "family": {"crypto", "traditional"},
                "asset_class": {"crypto", "commodity", "index", "equity"},
            }
            for asset, entry in metadata_cfg.items():
                if asset not in by_asset:
                    errors.append(f"[asset_metadata.{asset}] has no matching [assets.{asset}]")
                    continue
                if not isinstance(entry, dict):
                    errors.append(f"[asset_metadata.{asset}] must be a table")
                    continue
                fields = {name: entry.get(name) for name in ("family", "asset_class", "group", "label")}
                for name, value in fields.items():
                    if value not in allowed[name] if name in allowed else not (isinstance(value, str) and value):
                        errors.append(f"[asset_metadata.{asset}] invalid {name} {value!r}")
                ex_dates = entry.get("ex_dates", [])
                if not isinstance(ex_dates, list) or any(type(day) is not date for day in ex_dates):
                    errors.append(f"[asset_metadata.{asset}] ex_dates must be a list of dates, as 2027-12-14")
                    ex_dates = []
                metadata[asset] = AssetMetadata(**fields, ex_dates=tuple(ex_dates))     # an invalid one raises below

        deployers_cfg = data.get("hyperliquid_deployers", {})
        if not isinstance(deployers_cfg, dict):
            errors.append("[hyperliquid_deployers] must contain deployer tables")
        else:
            for deployer, entry in deployers_cfg.items():
                label = entry.get("label") if isinstance(entry, dict) else None
                if not isinstance(label, str) or not label:
                    errors.append(
                        f"[hyperliquid_deployers.{deployer}] invalid label {label!r}"
                    )
                else:
                    deployer_labels[deployer] = label

        other_names = data.get("other_names", {})
        if not isinstance(other_names, dict) or any(
                not isinstance(names, list) or not all(isinstance(name, str) and name for name in names)
                for names in other_names.values()):
            errors.append('[other_names] must map assets to lists of names, as BRENT = ["BZ"]')

        if errors:
            raise SymbolConfigError(
                "invalid symbols config:\n  - " + "\n  - ".join(errors)
            )
        return cls(by_asset, by_symbol, metadata, deployer_labels)

    # -- lookups ---------------------------------------------------------------

    def assets(self) -> list[str]:
        return sorted(self._by_asset)

    def listings(self, asset: str) -> dict[str, str]:
        """venue -> native symbol for one asset."""
        return dict(self._by_asset.get(asset, {}))

    def asset_for(self, symbol: str) -> str | None:
        """Reverse: venue-native symbol -> asset id (None if unmapped)."""
        return self._by_symbol.get(symbol)

    def metadata(self, asset: str) -> AssetMetadata:
        return self._metadata.get(
            asset,
            AssetMetadata(
                family="crypto",
                asset_class="crypto",
                group="crypto",
                label=asset,
            ),
        )

    def knowing(self, metadata: Mapping[str, AssetMetadata], symbols: Mapping[str, str]) -> SymbolRegistry:
        """A copy that can also tell what these untracked assets are, and whose these symbols."""
        return replace(self, _metadata={**metadata, **self._metadata}, _by_symbol={**symbols, **self._by_symbol})

    def _hip3_label(self, deployer: str) -> str:
        return f"hip3:{self._hyperliquid_deployers.get(deployer, deployer).lower()}"

    def venue_labels(self) -> dict[str, str]:
        """Display name for every venue identity, HIP-3 deployers included."""
        return VENUE_NAMES | {
            f"hyperliquid:{deployer}": self._hip3_label(deployer)
            for deployer in self._hyperliquid_deployers
        }

    def venue_identity(self, exchange: str, symbol: str) -> VenueIdentity:
        if exchange == "hyperliquid" and ":" in symbol:
            deployer = symbol.split(":", 1)[0]
            return VenueIdentity(
                key=f"hyperliquid:{deployer}",
                label=self._hip3_label(deployer),
                deployer=deployer,
            )
        return VenueIdentity(key=exchange, label=VENUE_NAMES.get(exchange, exchange))

    def venue_symbols(self, venue: str) -> list[str]:
        """Every symbol this config lists on one venue."""
        return [
            listings[venue]
            for listings in self._by_asset.values()
            if venue in listings
        ]


@dataclass(frozen=True)
class SymbolsFile:
    """symbols.toml, read and parsed once: its tables and the registry built
    from them. The scheduler and the web app each read it at startup with
    read_symbols() and hand this to whatever needs it, so the file is opened
    and its assets validated in one place."""

    path: Path
    tables: dict
    registry: SymbolRegistry

    @property
    def venues(self) -> dict:
        return self.tables.get("venues", {})

    @property
    def other_names(self) -> dict[str, list[str]]:
        """asset -> what else the exchanges call it (core/market_match.py)."""
        return self.tables.get("other_names", {})


def read_symbols(path: str | Path) -> SymbolsFile:
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"symbols config not found: {p}")
    with p.open("rb") as f:
        tables = tomllib.load(f)
    return SymbolsFile(p, tables, SymbolRegistry.from_config(tables))
