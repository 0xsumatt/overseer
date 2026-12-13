from __future__ import annotations

from datetime import datetime, timezone

import pytest

from web.maker_taker import (
    BUCKET, DAY_BUCKETS, HOUR_BUCKETS, MIN_HOUR_FILLS, MIN_HOUR_NOTIONAL, SHIFT_POINTS, Mix, floor_bucket,
    status, summarize,
)

NOW = datetime(2026, 12, 12, 12, 7, tzinfo=timezone.utc)
STEP = int(BUCKET.total_seconds())
BASELINE = Mix(1_000, 10_000_000.0, 2_500_000.0)       # 25% taker


def hour(share_pct: float) -> Mix:
    """Exactly enough in the hour to judge, at `share_pct` taker."""
    return Mix(MIN_HOUR_FILLS, MIN_HOUR_NOTIONAL, MIN_HOUR_NOTIONAL * share_pct / 100)


@pytest.mark.parametrize("share_pct,expected", [
    (25 + SHIFT_POINTS, "taking"),
    (25 + SHIFT_POINTS - 0.1, "steady"),
    (25 - SHIFT_POINTS, "making"),
    (25 - SHIFT_POINTS + 0.1, "steady"),
])
def test_a_shift_counts_from_the_threshold(share_pct, expected):
    assert status(hour(share_pct), BASELINE) == expected


@pytest.mark.parametrize("recent", [
    Mix(MIN_HOUR_FILLS - 1, MIN_HOUR_NOTIONAL, MIN_HOUR_NOTIONAL),
    Mix(MIN_HOUR_FILLS, MIN_HOUR_NOTIONAL - 1, MIN_HOUR_NOTIONAL - 1),
])
def test_too_little_in_the_hour_is_quiet_however_far_it_moved(recent):
    assert status(recent, BASELINE) == "quiet"


def test_no_day_before_is_quiet():
    assert status(hour(100), Mix()) == "quiet"


def test_the_last_hour_is_compared_with_the_day_before_it():
    last = floor_bucket(NOW)                                   # 12:00
    buckets = {last - i * STEP: Mix(10, 100_000.0, 20_000.0)    # 20% taker
               for i in range(HOUR_BUCKETS, HOUR_BUCKETS + DAY_BUCKETS)}
    buckets |= {last - i * STEP: Mix(10, 100_000.0, 50_000.0)   # 50%, the current bucket included
                for i in range(HOUR_BUCKETS)}
    buckets[last - (HOUR_BUCKETS + DAY_BUCKETS) * STEP] = Mix(10, 1e9, 1e9)   # older: ignored

    out = summarize(buckets, NOW)

    assert out["recent"] == {"share_pct": 50.0, "notional": 400_000.0, "fills": 40}
    assert out["baseline"]["share_pct"] == pytest.approx(20.0)
    assert out["baseline"]["fills"] == 10 * DAY_BUCKETS
    assert out["status"] == "taking"
    series = out["series"]
    assert len(series) == DAY_BUCKETS
    assert series[-1] == {"time": last, "share_pct": 50.0}
    # The hour ending in the 11:15 bucket: three buckets at 20%, one at 50%.
    assert series[-4]["share_pct"] == pytest.approx(27.5)


def test_an_hour_without_fills_is_a_gap_not_zero():
    last = floor_bucket(NOW)
    out = summarize({last: Mix(30, 200_000.0, 20_000.0)}, NOW)
    assert out["series"][-1]["share_pct"] == pytest.approx(10.0)
    assert out["series"][-HOUR_BUCKETS - 1]["share_pct"] is None
