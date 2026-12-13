"""How much of each tracked wallet's filled notional took liquidity, hour by
hour over the last day, and whether its last hour departs from the day before:
a market maker crossing the spread more than usual is in a hurry."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

BUCKET = timedelta(minutes=15)
HOUR_BUCKETS = 4
DAY_BUCKETS = 96
# The last hour's taker share must differ from the day before it by this many
# percentage points to count as a shift. Sampled on 2026-12-12, Wintermute's
# hourly share stayed within 16-21% (15-minute buckets 0-37%), Flow Traders'
# was about 98% and LLP's under 1%: 15 points is well outside an hour's noise.
SHIFT_POINTS = 15.0
# Too little in the hour to judge: a few fills can put the share anywhere.
MIN_HOUR_NOTIONAL = 100_000.0
MIN_HOUR_FILLS = 20


@dataclass
class Mix:
    fills: int = 0
    notional: float = 0.0       # fills whose role is known
    taker: float = 0.0          # the part that took liquidity

    def add(self, other: Mix) -> None:
        self.fills += other.fills
        self.notional += other.notional
        self.taker += other.taker

    @property
    def share_pct(self) -> float | None:
        return self.taker / self.notional * 100 if self.notional > 0 else None


def floor_bucket(ts: datetime) -> int:
    """Epoch seconds of the 15-minute bucket holding `ts`."""
    epoch = int(ts.timestamp())
    return epoch - epoch % int(BUCKET.total_seconds())


def window_start(now: datetime) -> datetime:
    """The oldest fill `summarize` reads: the day before the last hour."""
    return datetime.fromtimestamp(
        floor_bucket(now) - int(BUCKET.total_seconds()) * (DAY_BUCKETS + HOUR_BUCKETS - 1),
        tz=timezone.utc)


def recent_start(now: datetime) -> datetime:
    """Start of the last hour: the bucket holding `now` and the three before."""
    return datetime.fromtimestamp(
        floor_bucket(now) - int(BUCKET.total_seconds()) * (HOUR_BUCKETS - 1), tz=timezone.utc)


def status(recent: Mix, baseline: Mix) -> str:
    """`taking` or `making` when the last hour's taker share is at least
    SHIFT_POINTS above or below the day before it, `steady` otherwise, and
    `quiet` when the hour has too little to judge or there is no day before."""
    if (recent.notional < MIN_HOUR_NOTIONAL or recent.fills < MIN_HOUR_FILLS
            or baseline.share_pct is None):
        return "quiet"
    # Rounded, so a shift of exactly SHIFT_POINTS is not lost to float noise.
    delta = round(recent.share_pct - baseline.share_pct, 9)
    if delta >= SHIFT_POINTS:
        return "taking"
    if delta <= -SHIFT_POINTS:
        return "making"
    return "steady"


def summarize(buckets: dict[int, Mix], now: datetime) -> dict:
    """One wallet's 15-minute buckets (keyed by epoch start) as the trailing
    hour's taker share at each step of the last day, the last hour, the day
    before it, and the status."""
    step = int(BUCKET.total_seconds())
    last = floor_bucket(now)

    def total(first: int, count: int) -> Mix:
        out = Mix()
        for i in range(count):
            mix = buckets.get(first + i * step)
            if mix is not None:
                out.add(mix)
        return out

    recent = total(last - step * (HOUR_BUCKETS - 1), HOUR_BUCKETS)
    baseline = total(last - step * (DAY_BUCKETS + HOUR_BUCKETS - 1), DAY_BUCKETS)
    series = []
    for i in range(DAY_BUCKETS - 1, -1, -1):
        start = last - step * i
        series.append({"time": start,
                       "share_pct": total(start - step * (HOUR_BUCKETS - 1), HOUR_BUCKETS).share_pct})
    return {
        "status": status(recent, baseline),
        "recent": {"share_pct": recent.share_pct, "notional": recent.notional, "fills": recent.fills},
        "baseline": {"share_pct": baseline.share_pct, "notional": baseline.notional,
                     "fills": baseline.fills},
        "series": series,
    }
