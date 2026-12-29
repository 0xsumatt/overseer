"""Charts of more than a month read ready-made hours (migration 030), which have to say
what the minutes would, on the TimescaleDB that keeps them."""
from __future__ import annotations

import os
import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest
from psycopg.conninfo import make_conninfo

from core.enums import Exchange, MarketType, Timeframe
from core.models import OHLCV
from storage.queries import ReadStorage

MIGRATIONS = Path(__file__).resolve().parents[1] / "migrations"
# The hour now running, with at least two of its minutes past.
THIS_HOUR = (datetime.now(timezone.utc) - timedelta(minutes=2)).replace(minute=0, second=0, microsecond=0)


@pytest.fixture
async def candles(database, storage):
    if not await database.fetchval("SELECT count(*) FROM pg_extension WHERE extname = 'timescaledb'"):
        pytest.skip("needs TimescaleDB")
    path = f"{await database.fetchval('SELECT current_schema')}, public"
    await database.execute(f"SET search_path TO {path}")
    [table] = re.findall(r"^CREATE TABLE IF NOT EXISTS ohlcv .*?^\);", (MIGRATIONS / "001_data.sql").read_text(), re.S | re.M)
    await database.execute(f"{table} SELECT create_hypertable('ohlcv', 'ts');")
    for statement in (MIGRATIONS / "030_hourly_candles.sql").read_text().split(";"):
        if statement.strip():
            await database.execute(statement)
    store = ReadStorage(make_conninfo(os.environ["TEST_DATABASE_URL"], options=f"-csearch_path={path.replace(' ', '')}"), max_size=1)

    async def write(*minutes: tuple[datetime, float]) -> None:
        """One-minute candles from (when, price), each a point wide either side."""
        await storage.write_ohlcv([
            OHLCV(Exchange.BULK, MarketType.PERP, "BTC-USD", Timeframe.M1, ts, Decimal(price), Decimal(price + 1),
                  Decimal(price - 1), Decimal(price) + Decimal("0.5"), Decimal(2)) for ts, price in minutes])

    async def refresh() -> None:
        """As the policy does every hour: up to the last whole one."""
        await database.execute("CALL refresh_continuous_aggregate('ohlcv_1h', NULL, now() - INTERVAL '1 hour')")

    def read(hours: int = 1) -> dict[int, tuple]:
        """Hours ago -> (open, high, low, close, volume) of the bar that starts then."""
        rows = store.candles("bulk", "perp", "BTC-USD", "1m", since=THIS_HOUR - timedelta(days=60), limit=5000,
                             bucket_seconds=hours * 3600)
        return {int((THIS_HOUR - row["ts"]).total_seconds() // 3600):
                tuple(float(row[name]) for name in ("open", "high", "low", "close", "volume")) for row in rows}

    yield SimpleNamespace(write=write, refresh=refresh, read=read)
    store._pool.close()


async def test_ready_made_hours_have_the_newest_minute_and_follow_every_correction(candles) -> None:
    day, minute = THIS_HOUR - timedelta(hours=30), timedelta(minutes=1)
    await candles.write((day, 100), (day + 20 * minute, 140), (day + 59 * minute, 90), (THIS_HOUR, 200))
    hours = {30: (100, 141, 89, 90.5, 6), 0: (200, 201, 199, 200.5, 2)}
    assert candles.read() == hours                  # before the policy first runs
    await candles.refresh()
    assert candles.read() == hours

    # Two seconds later: another minute, and one of yesterday's put right.
    await candles.write((THIS_HOUR + minute, 210), (day + 20 * minute, 120))
    await candles.refresh()
    assert candles.read() == {30: (100, 121, 89, 90.5, 6), 0: (200, 211, 199, 210.5, 4)}

    # A new market's backfill, weeks old by the time it arrives.
    weeks = THIS_HOUR - timedelta(days=20)
    await candles.write((weeks, 50), (weeks + timedelta(hours=1), 60))
    await candles.refresh()
    assert {480: (50, 51, 49, 50.5, 2), 479: (60, 61, 59, 60.5, 2)}.items() <= candles.read().items()


async def test_longer_bars_are_merged_from_the_hours(candles) -> None:
    start = THIS_HOUR.replace(hour=0) - timedelta(days=3)
    await candles.write(*((start + timedelta(hours=hour), 100 + hour) for hour in range(8)))
    await candles.refresh()
    ago = int((THIS_HOUR - start).total_seconds() // 3600)
    assert candles.read(4) == {ago: (100, 104, 99, 103.5, 8), ago - 4: (104, 108, 103, 107.5, 8)}
