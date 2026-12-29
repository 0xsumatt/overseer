"""Tells people what they asked our Telegram bot to (scheduler/telegram.py).

An alert is only worth having while it is rare: people mute what repeats itself.
So a chat hears about an asset once a day at most, unless what it would leave
after costs has doubled since. telegram_alerts keeps what was last said, so a
restart repeats nothing.

Messages link to our own pages, never to an exchange: we cannot tell where a
person is, and referral links may not be shown in the UK (web/referrals.py).
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import defaultdict
from collections.abc import Awaitable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from html import escape
from typing import Any

from core.asset_summary import QUOTE_SIZE
from core.config import SITE_URL
from core.dividends import WARNING, Dividends
from core.formats import bps, usd_price
from core.funding_payments import Payment
from core.price_gaps import HISTORY, Gap, Pair, newest_gap, usual_gaps
from core.symbols import SymbolRegistry
from scheduler.dividends import read_dividends, taken_off
from scheduler.funding_payments import described, venue_market
from scheduler.jobs import JobOutcome, _record_and_alert
from scheduler.notify import DiscordNotifier, pack
from scheduler.telegram import MESSAGE_LIMIT, AlertBot
from storage.writers import Storage

log = logging.getLogger("overseer.telegram")

QUIET_SECONDS = 24 * 3600
NEWS_AGAIN_AT = 2                       # times what was last reported
FUNDING_FRESH = timedelta(minutes=10)


@dataclass(frozen=True, slots=True)
class News:
    """What an asset would leave after costs, and how to say it."""

    left_bps: float
    text: str


def _worth_saying(last: Sequence[float] | None, left_bps: float) -> bool:
    """Whether to bring an asset up again. `last`: when it was, in epoch seconds,
    and what it left then."""
    return last is None or time.time() - last[0] >= QUIET_SECONDS or left_bps >= NEWS_AGAIN_AT * last[1]


class PersonalAlerts:
    def __init__(self, bot: AlertBot, storage: Storage, notifier: DiscordNotifier, state: dict[str, str],
                 registry: SymbolRegistry) -> None:
        self._bot = bot
        self._storage = storage
        self._notifier = notifier
        self._state = state
        self._registry = registry
        self._failing: dict[str, dict[str, str]] = defaultdict(dict)     # job -> what fails -> its error

    # -- what the scheduler calls --------------------------------------------------------

    async def prices_read(self, asset: str) -> None:
        """Check an asset's price gap the moment its prices are stored: half of
        gaps close within ten minutes."""
        await self._run("telegram:gaps", asset, self._check_prices(asset))

    async def payments_found(self, payments: Mapping[str, Payment], at: datetime, dividends: Dividends) -> None:
        """Pass on the funding payments worth collecting at `at`, just before it."""
        await self._run("telegram:funding", "", self._pass_on(payments, at, dividends))

    async def _run(self, job_id: str, part: str, check: Awaitable[int]) -> None:
        """One check, never raising into the scheduler. The job counts as failing
        until each part of it that failed has worked again."""
        ran_at, told, failing = datetime.now(timezone.utc), 0, self._failing[job_id]
        try:
            told = await check
            failing.pop(part, None)
        except Exception as error:
            log.exception("%s failed %s", job_id, part)
            failing[part] = repr(error)
        _record_and_alert(
            JobOutcome(job_id, "fail" if failing else "ok", told, 0, next(iter(failing.values()), None), ran_at),
            self._storage, self._notifier, self._state)

    # -- what there is to say ------------------------------------------------------------

    async def _pass_on(self, payments: Mapping[str, Payment], at: datetime, dividends: Dividends) -> int:
        news = {asset: News(payment.left_bps, "\n".join([
            described(dividends, asset, at, payment, lambda venue: self._name(asset, venue), ("<b>", "</b>")),
            f'<a href="{SITE_URL}/perps/{asset.lower()}">See both exchanges</a>',
        ])) for asset, payment in payments.items()}
        return await self._tell("funding", await self._storage.telegram_alerts("funding", list(news)), news)

    async def _check_prices(self, asset: str) -> int:
        alerts = await self._storage.telegram_alerts("gap", [asset])
        if not alerts:
            return 0
        now = datetime.now(timezone.utc)
        gap = newest_gap(await self._storage.recent_fills(asset, QUOTE_SIZE, now - HISTORY),
                         usual_gaps(await self._storage.usual_costs(asset)),
                         self._registry.metadata(asset).asset_class)
        pair, least = gap.moving_pair() if gap else None, min(alert["level"] for alert in alerts)
        if pair is None or pair.left_bps < least:
            return 0
        dividends = await read_dividends(self._storage, self._registry, [asset], now)
        if dividend := dividends.current(asset):
            pair = replace(pair, dividend_bps=dividend.bps(gap.prices[pair.buy].mid))
        if pair.left_bps < least:
            return 0
        return await self._tell("gap", alerts, {
            asset: News(pair.left_bps, await self._gap_text(asset, gap, pair, now, dividends))})

    async def _gap_text(self, asset: str, gap: Gap, pair: Pair, now: datetime, dividends: Dividends) -> str:
        lines = [
            f"<b>{asset} price gap: {bps(pair.left_bps)} left after costs</b>",
            f"Buy on {self._name(asset, pair.buy)} at {usd_price(gap.prices[pair.buy].buy)}, "
            f"{bps(gap.beyond[pair.buy], 1, True)} from its usual price",
            f"Sell on {self._name(asset, pair.sell)} at {usd_price(gap.prices[pair.sell].sell)}, "
            f"{bps(gap.beyond[pair.sell], 1, True)} from its usual price",
            taken_off(pair, dividends.current(asset)),
        ]
        yearly = {(row["exchange"], row["symbol"]): float(row["rate"]) * 8760 / row["interval_hours"]
                  for row in await self._storage.latest_current_funding_rows(now - FUNDING_FRESH)}
        buy, sell = (yearly.get(venue_market(self._registry, asset, venue)) for venue in (pair.buy, pair.sell))
        if buy is not None and sell is not None:
            # The long pays one rate and the short is paid the other.
            a_day = (sell - buy) / 365 * 10_000
            lines[-1] += f" Funding {'pays' if a_day >= 0 else 'costs'} {bps(abs(a_day))} a day while it is open."
        if dividends.unsure(asset):
            lines.append(WARNING)
        return "\n".join([*lines, f'<a href="{SITE_URL}/price-gaps">Check it now</a>'])

    def _name(self, asset: str, venue: str) -> str:
        return escape(self._registry.venue_identity(*venue_market(self._registry, asset, venue)).label)

    # -- who to say it to ----------------------------------------------------------------

    async def _tell(self, kind: str, alerts: Iterable[Mapping[str, Any]], news: Mapping[str, News]) -> int:
        """Write to every chat this is news to, and return how many. One that cannot
        be reached is tried again at the next reading, and holds nobody else up."""
        chats: dict[int, list[Mapping[str, Any]]] = defaultdict(list)
        for alert in alerts:
            chats[alert["chat_id"]].append(alert)
        results = await asyncio.gather(
            *(self._tell_one(chat_id, kind, theirs, news) for chat_id, theirs in chats.items()),
            return_exceptions=True)
        for result in results:
            if isinstance(result, BaseException):
                raise result
        return sum(results)

    async def _tell_one(self, chat_id: int, kind: str, alerts: Iterable[Mapping[str, Any]],
                        news: Mapping[str, News]) -> bool:
        own = {alert["asset"] for alert in alerts}
        due: set[str] = set()
        told: dict[str, dict[str, list[float]]] = {}
        for alert in alerts:
            # An asset with an alert of its own is not also one of "every asset".
            fresh = {asset for asset, item in news.items()
                     if (asset == alert["asset"] if alert["asset"] else asset not in own)
                     and item.left_bps >= alert["level"]
                     and _worth_saying(alert["told"].get(asset), item.left_bps)}
            if fresh:
                due |= fresh
                told[alert["asset"]] = {asset: [time.time(), news[asset].left_bps] for asset in fresh}
        if not due:
            return False
        texts = [news[asset].text for asset in sorted(due, key=lambda asset: -news[asset].left_bps)]
        for text in pack(texts, MESSAGE_LIMIT):
            await self._bot.send(chat_id, text)
        await self._storage.mark_told(chat_id, kind, told)
        return True
