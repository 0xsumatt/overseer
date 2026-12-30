"""The volume / open interest chart reads each exchange's ready-made totals (migration
031), on the TimescaleDB that keeps them."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest


async def test_a_steps_total_is_the_last_reading_of_each_part_of_an_exchange(database, ready_made) -> None:
    await ready_made.add("liquidity", "003_funding_liq.sql", "031_venue_turnover.sql")
    now = datetime.now(timezone.utc)
    step = datetime.fromtimestamp(now.timestamp() // 900 * 900 - 3600, timezone.utc)

    async def reading(ts: datetime, exchange: str, **markets: tuple[float, float, float]) -> None:
        """Every market of an exchange at once: (24h volume, open interest, price)."""
        await database.executemany(
            "INSERT INTO liquidity (exchange, symbol, ts, volume_24h, open_interest, mark_price) VALUES ($1, $2, $3, $4, $5, $6)",
            [(exchange, symbol.replace("_", ":"), ts, *figures) for symbol, figures in markets.items()])

    def ratios() -> dict[tuple[str, datetime], tuple[float, float, float]]:
        return {(row["exchange"], row["ts"]): tuple(float(row[name]) for name in ("volume_24h", "oi_notional", "ratio"))
                for row in ready_made.store.volume_oi_ratio(2, 15)}

    await reading(step + timedelta(minutes=2), "bulk", BTC=(500, 10, 100), ETH=(300, 5, 20))
    # The step's last reading, in which a market with nothing open has no part.
    await reading(step + timedelta(minutes=7), "bulk", BTC=(1500, 10, 100), ETH=(700, 5, 20), OLD=(9999, 0, 7))
    # Hyperliquid's own markets and a deployer's are read apart, and both count.
    await reading(step + timedelta(minutes=3), "hyperliquid", BTC=(100, 1, 100))
    await reading(step + timedelta(minutes=4), "hyperliquid", xyz_GOLD=(100, 4, 50))
    await reading(step + timedelta(minutes=8), "hyperliquid", BTC=(300, 2, 100))
    expected = {("bulk", step): (2200, 1100, 2), ("hyperliquid", step): (400, 400, 1)}
    assert ratios() == expected                     # before the policy first runs
    await database.execute("CALL refresh_continuous_aggregate('venue_turnover', NULL, now() - INTERVAL '10 minutes')")
    assert ratios() == expected

    await reading(now, "bulk", BTC=(3000, 10, 100))         # seconds later, not yet kept
    this_step = datetime.fromtimestamp(now.timestamp() // 900 * 900, timezone.utc)
    assert ratios() == expected | {("bulk", this_step): (3000, 1000, pytest.approx(3))}
