"""The dividend rule (core/dividends.py) over the stored funding, for alerts."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import Any

from core import dividends
from core.symbols import SymbolRegistry
from storage.writers import Storage


async def likely_dividends(storage: Storage, registry: SymbolRegistry, assets: Iterable[str], now: datetime,
                           coming: Iterable[Mapping[str, Any]] = ()) -> dict[str, float]:
    """Those of `assets` that look to be paying a dividend, as dividends.likely_dividends
    has them. `coming`: payments about to be made, counted with those that were."""
    symbols = dividends.stock_symbols(registry, assets)
    if not symbols:
        return {}
    paid = await storage.settled_funding(symbols, now - dividends.PAYMENTS_FOR)
    return dividends.likely_dividends(registry, [*paid, *coming], now)
