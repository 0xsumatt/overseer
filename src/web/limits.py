"""What the website may ask of each exchange, all its workers and tools together. An
exchange counts everything our address sends against one limit, the price recorder's
requests too, so this is what the recorder leaves of it."""
from __future__ import annotations

import os
from collections.abc import Callable

from core.config import settings
from data_collection.ratelimit import SharedRateLimiter

# exchange -> (a minute, at once), in what it counts: requests, or their weight.
SHARES = {
    "hyperliquid": (250, 100),      # of 1,200; the recorder takes 700 to 950
    "binance_perp": (1200, 80),     # of 2,400; an address that keeps passing it is banned, for days in the end
    "bybit_perp": (300, 10),
    # Of 60, the recorder's too unless it has a token of its own (exchanges/lighter.py).
    "lighter": (40, 6) if settings.lighter_token else (12, 3),
    "extended": (300, 10),
    "rise": (120, 10),
    "bullet": (120, 10),
    "bulk": (120, 10),
    "phoenix": (120, 10),
    "qfex": (60, 10),               # of 120
    "backpack": (300, 20),          # of 2,000
    "fx": (60, 2),
}


def website_shares(directory: str) -> Callable[[str], SharedRateLimiter]:
    """exchange -> its limiter, kept in `directory` for every worker to draw on."""
    os.makedirs(directory, mode=0o700, exist_ok=True)

    def share(exchange: str) -> SharedRateLimiter:
        a_minute, at_once = SHARES[exchange]
        return SharedRateLimiter(os.path.join(directory, exchange), a_minute / 60, at_once)

    return share
