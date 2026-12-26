"""Stored prices that look wrong: far from every other price of the same asset.

Exchanges quoting the same thing stay close even with stock markets shut. Over
80 hours of Christmas 2026 the furthest honest candle sat 7% from the middle of
the others; of the wrong ones on 23 December (another market's answer stored
under this one) the nearest that showed was 29% out. Past WRONG_BEYOND it is a
mistake, ours or the exchange's: a mixed-up answer, a changed contract size, a
split one venue has not applied, or a ticker that means something else there.
Posts go to the errors channel; the small steady gaps that can be traded are
price_gaps.py's.
"""
from __future__ import annotations

import logging
import statistics
from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from core.symbols import SymbolRegistry
from scheduler.jobs import JobOutcome, _fmt_px, _record_and_alert
from scheduler.notify import Channel, DiscordNotifier
from storage.writers import Storage

log = logging.getLogger("scheduler")

JOB_ID = "alert:wrong-prices"
WRONG_BEYOND = 0.15
MIN_PRICES = 3                      # with two, either could be the wrong one
# A minute is judged once its prices are in and the next poll has rewritten its
# candle: one still wrong by then stays on the charts.
SETTLE = timedelta(minutes=3)
# Between one venue's posts, and without a wrong price before its all-clear.
HOLD = timedelta(minutes=10)
# Late prices are still judged. Under SETTLE + HOLD, so none is found already over.
LOOKBACK = timedelta(minutes=12)
_DESCRIBED = 8                      # markets a post gives prices for; it names the rest


@dataclass(frozen=True)
class Price:
    exchange: str
    market_type: str
    symbol: str
    kind: str                       # 'candle', 'order book' or 'mark price'
    ts: datetime
    value: float                    # a candle's close, a book's middle: a wick moves neither
    low: float                      # a candle's low and high, a book's bid and ask
    high: float

    @property
    def minute(self) -> datetime:
        return self.ts.replace(second=0, microsecond=0)


@dataclass(frozen=True)
class Wrong:
    price: Price
    asset: str
    usual: float                    # the middle of the asset's prices that minute


def find_wrong(prices: Iterable[Price], asset_for: Callable[[str], str | None]) -> list[Wrong]:
    """The prices lying wholly beyond WRONG_BEYOND of the middle one for their
    asset and minute. A wick, or a wide book, that still reaches it passes."""
    together: dict[tuple[str, datetime], list[Price]] = defaultdict(list)
    for price in prices:
        asset = asset_for(price.symbol)
        if asset is not None:
            together[asset, price.minute].append(price)
    found = []
    for (asset, _minute), group in together.items():
        if len(group) < MIN_PRICES:
            continue
        usual = statistics.median(price.value for price in group)
        found += [Wrong(price, asset, usual) for price in group
                  if price.low > usual * (1 + WRONG_BEYOND) or price.high < usual / (1 + WRONG_BEYOND)]
    return found


@dataclass
class _Incident:
    """One venue's wrong prices, from the first until HOLD without another."""

    first: datetime
    last: datetime
    next_post: datetime
    count: int = 0
    assets: set[str] = field(default_factory=set)
    waiting: dict[str, Wrong] = field(default_factory=dict)     # asset -> first example, not yet posted

    def add(self, wrong: Wrong) -> None:
        self.first = min(self.first, wrong.price.minute)
        self.last = max(self.last, wrong.price.minute)
        self.count += 1
        if wrong.asset not in self.assets:
            self.assets.add(wrong.asset)
            self.waiting[wrong.asset] = wrong


class WrongPriceMonitor:
    def __init__(self, registry: SymbolRegistry) -> None:
        self._registry = registry
        self._seen: dict[tuple, datetime] = {}          # wrong prices already counted -> their time
        self._open: dict[str, _Incident] = {}           # venue label -> what is wrong there

    def observe(self, prices: Iterable[Price], now: datetime) -> list[str]:
        """Judge every settled minute among `prices`; return the posts now due."""
        settled = (now - SETTLE).replace(second=0, microsecond=0)
        for wrong in find_wrong((p for p in prices if p.minute <= settled), self._registry.asset_for):
            price = wrong.price
            key = (price.exchange, price.market_type, price.symbol, price.kind, price.ts)
            if key in self._seen:
                continue
            self._seen[key] = price.ts
            venue = self._registry.venue_identity(price.exchange, price.symbol).label
            if venue not in self._open:
                self._open[venue] = _Incident(price.minute, price.minute, next_post=now)
            self._open[venue].add(wrong)
        self._seen = {key: ts for key, ts in self._seen.items() if ts >= now - 2 * LOOKBACK}

        posts = []
        for venue, incident in sorted(self._open.items()):
            if settled - incident.last >= HOLD:
                del self._open[venue]
                posts.append(self._all_clear(venue, incident))
            elif incident.waiting and now >= incident.next_post:
                posts.append(self._alert(venue, incident))
                incident.waiting.clear()
                incident.next_post = now + HOLD
        return posts

    @staticmethod
    def _alert(venue: str, incident: _Incident) -> str:
        waiting = list(incident.waiting.values())
        more = " more" if len(waiting) < len(incident.assets) else ""
        lines = [f"🚨 **{venue}** has stored{more} prices that look wrong:"]
        for wrong in waiting[:_DESCRIBED]:
            price = wrong.price
            what = f"spot {price.kind}" if price.market_type == "spot" else price.kind
            lines.append(f"• **{wrong.asset}** {what} at {price.ts:%H:%M} UTC: {_fmt_px(price.value)}, "
                         f"others about {_fmt_px(wrong.usual)}")
        if len(waiting) > _DESCRIBED:
            lines.append(f"• and {', '.join(wrong.asset for wrong in waiting[_DESCRIBED:])}")
        return "\n".join(lines)

    @staticmethod
    def _all_clear(venue: str, incident: _Incident) -> str:
        return (f"↩️ **{venue}** prices agree with the other exchanges again. Wrong prices stored from "
                f"{incident.first:%d %b %H:%M} to {incident.last:%d %b %H:%M} UTC: {incident.count}, for "
                f"{', '.join(sorted(incident.assets))}. They stay on the charts until replaced.")


async def check_wrong_prices(
    storage: Storage, notifier: DiscordNotifier, state: dict[str, str], monitor: WrongPriceMonitor
) -> None:
    """Judge the latest stored prices. Reports as a job, so an alarm that has
    stopped working is itself noticed."""
    now = datetime.now(timezone.utc)
    posts: list[str] = []
    try:
        prices = [
            Price(row["exchange"], row["market_type"], row["symbol"], row["kind"], row["ts"],
                  float(row["value"]), float(row["low"]), float(row["high"]))
            for row in await storage.prices_since(now - LOOKBACK)
        ]
        posts = monitor.observe(prices, now)
        outcome = JobOutcome(JOB_ID, "ok", len(prices), 0, None, now)
    except Exception as exc:
        log.exception("wrong price check failed")
        outcome = JobOutcome(JOB_ID, "fail", 0, 0, repr(exc), now)
    _record_and_alert(outcome, storage, notifier, state)
    for post in posts:
        await notifier.digest(post, Channel.ERRORS)
