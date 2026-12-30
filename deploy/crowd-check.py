"""Pretend visitors, to see on the server itself whether pages stay quick and prices keep
being recorded. From the checkout on the server, 50 people for a minute, or as many as
you say:

    sudo runuser -u overseer -- .venv/bin/python deploy/crowd-check.py
    sudo runuser -u overseer -- .venv/bin/python deploy/crowd-check.py 25

They open the front page, charts and the pages of assets, as people do, and never
the live tools, so no exchange is asked for anything. It stops by itself when requests
fail or prices stop arriving. Its visits are not counted.
"""
from __future__ import annotations

import asyncio
import json
import random
import sys
import time
import urllib.parse
from pathlib import Path

from core.symbols import read_symbols
from data_collection.exchanges.registry import REGISTRY

PEOPLE = int(sys.argv[1]) if len(sys.argv) > 1 else 50
SECONDS = 60
GIVE_UP = 12                    # seconds a page waits for an answer
PRICES_LATE = 180               # seconds without a new candle
registry = read_symbols(Path(__file__).resolve().parents[1] / "symbols.toml").registry
ASSETS = registry.assets()
POPULAR = [asset for asset in ("BTC", "ETH", "SOL", "HYPE", "NVDA", "ZEC", "MU", "SP500", "XAU") if asset in ASSETS]
CHARTS = ["/api/funding", "/api/volume-oi-ratio?hours=48", "/api/venue-volume", "/api/freshness"]
opened: dict[str, list[float]] = {"front page": [], "charts": [], "another chart": [], "funding page": [], "other pages": []}
asked, failed, oldest = 0, [], 0.0
stopped = ""


async def ask(path: str, fresh: bool = False) -> bytes:
    """One request, straight to Gunicorn. An empty answer is a failed one."""
    global asked
    asked += 1
    try:
        async with asyncio.timeout(GIVE_UP):
            reader, writer = await asyncio.open_connection("127.0.0.1", 8000)
            writer.write((f"GET {path} HTTP/1.1\r\nHost: dashboard.overseer.so\r\nUser-Agent: overseer-crowd-check bot\r\n"
                          f"{'Cache-Control: no-cache' if fresh else 'Accept: */*'}\r\nConnection: close\r\n\r\n").encode())
            head, _, body = (await reader.read()).partition(b"\r\n\r\n")
            writer.close()
            if head.split(b" ", 2)[1] == b"200":
                return body
            failed.append(f"{path.split('?')[0]} answered {head.split(b' ', 2)[1].decode()}")
    except (OSError, TimeoutError, IndexError) as error:
        failed.append(f"{path.split('?')[0]} {'took over 12 seconds' if isinstance(error, TimeoutError) else 'could not connect'}")
    return b""


def chart(asset: str, hours: int) -> list[str]:
    return ["/api/candles?" + urllib.parse.urlencode({
        "exchange": REGISTRY[venue].exchange.value, "market_type": "perp", "symbol": symbol, "interval": "1m",
        "hours": hours, "limit": 5000}) for venue, symbol in registry.listings(asset).items() if not venue.endswith("_spot")]


async def look(kind: str, first: str | None, then: list[str]) -> None:
    began = time.monotonic()
    if first:
        await ask(first)
    await asyncio.gather(*(ask(path) for path in then))
    opened[kind].append(time.monotonic() - began)


def liked() -> str:
    return random.choice(POPULAR if random.random() < 0.7 else ASSETS)


async def person(end: float) -> None:
    await asyncio.sleep(random.uniform(0, 10))
    page = "/" if random.random() < 0.6 else ""
    while time.monotonic() < end and not stopped:
        page = page or random.choice(["/charts", "/charts", "/funding", "/funding", "/price-gaps", *[f"/perps/{liked().lower()}"] * 3])
        if page == "/charts":
            await look("charts", page, CHARTS + chart("BTC", 48))
            await asyncio.sleep(random.uniform(4, 12))
            if not stopped and random.random() < 0.45:
                await look("another chart", None, chart(liked(), random.choice([48, 48, 48, 24, 168, 720, 2160])))
        elif page == "/funding":
            await look("funding page", page, ["/api/funding-markets", "/api/freshness"])
        else:
            await look("front page" if page == "/" else "other pages", page, ["/api/freshness"])
        page = "/" if random.random() < 0.2 else ""
        await asyncio.sleep(min(8 + random.expovariate(1 / 40), max(0, end - time.monotonic())))


async def watch(end: float) -> None:
    """Stop everyone once a tenth of the requests fail, or prices are late."""
    global oldest, stopped
    while time.monotonic() < end and not stopped:
        await asyncio.sleep(5)
        if body := await ask("/api/freshness", fresh=True):
            oldest = max(oldest, json.loads(body)["age_seconds"] or 0)
        if oldest > PRICES_LATE:
            stopped = "no new prices for three minutes"
        elif len(failed) > max(20, asked / 10):
            stopped = "too many requests failed"


async def main() -> None:
    end = time.monotonic() + SECONDS
    print(f"{PEOPLE} pretend visitors for {SECONDS} seconds...", flush=True)
    await asyncio.gather(watch(end), *(person(end) for _ in range(PEOPLE)))
    print(f"STOPPED EARLY: {stopped}" if stopped else "Finished.")
    print(f"{asked} requests, {len(failed) or 'none'} failed" + "".join(f"\n   {n} x {what}" for what, n in sorted(
        {what: failed.count(what) for what in failed}.items(), key=lambda pair: -pair[1])[:8]))
    for kind, times in opened.items():
        if times := sorted(times):
            print(f"{kind:<14}ready in {times[len(times) // 2]:.1f}s for most, {times[int(len(times) * 0.95)]:.1f}s for the slowest 1 in 20")
    print(f"newest price at most {oldest:.0f}s old")


asyncio.run(main())
