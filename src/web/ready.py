"""Keeps ready the answers that the front page and the Funding page open with, so that
whoever comes after a quiet spell does not wait for the database. One thread in one of
the web workers has each worked out again shortly before it runs out
(deploy/gunicorn.conf.py starts it)."""
from __future__ import annotations

import fcntl
import os
from threading import Thread
from time import sleep
from urllib.parse import urlencode

from flask import Flask
from flask.testing import FlaskClient

from web.views.pages import _chart_series_with_assets

LOOK_SECONDS = 20
NEARLY_OUT = LOOK_SECONDS + 5       # seconds left of an answer that will not last until the next look
REST_SECONDS = 60                   # after a failure, so that an outage does not fill the log


def opening_requests(app: Flask) -> list[str]:
    """What a first visitor's browser asks for on those pages, written as it writes them
    (dashboard.js, funding.js), because an answer is kept under its whole address."""
    with app.app_context():
        series = _chart_series_with_assets()
    btc = {one["exchange"]: one["symbol"] for one in series
           if (one["asset"], one["market_type"], one["interval"]) == ("BTC", "perp", "1m")}
    spot, perp = ([one["symbol"] for one in series if (one["exchange"], one["market_type"]) == ("binance", market)]
                  for market in ("spot", "perp"))
    return [
        *("/api/candles?" + urlencode({"exchange": exchange, "market_type": "perp", "symbol": symbol,
                                       "interval": "1m", "hours": 48, "limit": 5000})
          for exchange, symbol in btc.items()),
        "/api/venue-volume", "/api/funding", "/api/volume-oi-ratio?hours=48",
        *("/api/basis?" + urlencode({"spot_exchange": "binance", "spot_symbol": symbol, "perp_exchange": "binance",
                                     "perp_symbol": symbol, "interval": "1m", "limit": 1})
          for symbol in [symbol for symbol in spot if symbol in perp][:8]),
        "/api/funding-markets",
    ]


def _renewed(visitor: FlaskClient, path: str) -> bool:
    """Whether the answer is there and will last, worked out again if it would not."""
    answer = visitor.get(path)
    if answer.age is not None and answer.cache_control.max_age - answer.age.total_seconds() < NEARLY_OUT:
        answer = visitor.get(path, headers={"Cache-Control": "no-cache"})
    return answer.status_code == 200


def _keep(app: Flask, lock_path: str) -> None:
    os.makedirs(os.path.dirname(lock_path), mode=0o700, exist_ok=True)
    with open(lock_path, "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        # Asked within the process: no port to know, and nothing in the access log.
        visitor, paths = app.test_client(), opening_requests(app)
        while True:
            sleep(LOOK_SECONDS if all(_renewed(visitor, path) for path in paths) else REST_SECONDS)


def keep_ready(app: Flask, lock_path: str) -> None:
    """Start the thread. Each worker has one and the lock lets one work: another takes
    over when that one's worker ends."""
    Thread(target=_keep, args=(app, lock_path), name="ready", daemon=True).start()
