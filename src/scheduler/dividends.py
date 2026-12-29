"""Stocks' dividends (core/dividends.py): keeping the calendar, and reading it back
with the stored funding for alerts."""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping
from datetime import datetime, timezone
from typing import Any

from core.dividends import PAYMENTS_FOR, Dividend, Dividends, is_stock, stock_symbols
from core.formats import bps, day
from core.funding_payments import Payment
from core.models import StockDividend
from core.price_gaps import Pair
from core.symbols import SymbolRegistry
from data_collection.exchanges.backpack import BackpackScraper
from scheduler.jobs import JobOutcome, _record_and_alert
from scheduler.notify import DiscordNotifier
from storage.writers import Storage

log = logging.getLogger("scheduler")


async def run_dividends(scraper: BackpackScraper, storage: Storage, notifier: DiscordNotifier,
                        state: dict[str, str]) -> None:
    """Store the calendar as it stands now."""
    job_id = "dividends:hourly"
    ran_at = datetime.now(timezone.utc)
    try:
        stocks, sizes = await scraper.fetch_dividends()
        if not stocks or not sizes:
            raise RuntimeError(f"the calendar came with {len(stocks)} stocks and {len(sizes)} dividends")
        new = await storage.write_dividends(
            stocks, [StockDividend(stock, ex_date, size, ran_at) for (stock, ex_date), size in sizes.items()], ran_at)
        outcome = JobOutcome(job_id, "ok", len(sizes), new, None, ran_at)
    except Exception as exc:
        log.exception("dividend calendar failed")
        outcome = JobOutcome(job_id, "fail", 0, 0, repr(exc), ran_at)
    _record_and_alert(outcome, storage, notifier, state)


async def read_dividends(storage: Storage, registry: SymbolRegistry, assets: Iterable[str], now: datetime,
                         coming: Iterable[Mapping[str, Any]] = ()) -> Dividends:
    """What is known of the dividends of the stocks among `assets`. `coming`:
    payments about to be made, counted with those that were."""
    stocks = [asset for asset in assets if is_stock(registry, asset)]
    if not stocks:
        return Dividends(registry, now)
    since = now - PAYMENTS_FOR
    paid = await storage.settled_funding(stock_symbols(registry, stocks), since)
    return Dividends(registry, now, await storage.dividend_calendar(stocks, since.date()), [*paid, *coming])


def taken_off(trade: Pair | Payment, dividend: Dividend | None) -> str:
    """What is no part of what a trade would leave, in words."""
    costs = f"Costs of {bps(trade.cost_bps)}"
    if dividend is None:
        return f"{costs} are taken off."
    return f"{costs} and a {bps(trade.dividend_bps)} dividend on {day(dividend.ex_date)} are taken off."
