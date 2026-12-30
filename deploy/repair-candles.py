"""Puts right candles stored under the wrong market, on some days from July to November 2026.

Extended's, BULK's and QFEX's answers were now and then filed under another of their
markets: ETH's price as BTC's. Charts of a week no longer showed it; longer ones do.
From the checkout on the server, first to see what it would do, then to do it:

    docker compose exec -T scheduler python - < deploy/repair-candles.py
    docker compose exec -T scheduler python - --apply < deploy/repair-candles.py

It looks for hours where one exchange's price was far from every other's, and for
minutes where two of its markets have the very same candle, which is one's filed under
both. For those hours it asks the exchange again for all its markets, and stores each
minute that differs. Only a wrong one the exchange has no candle for is taken out.
ohlcv_replaced keeps every row that is changed or taken out, as it was. Running it
again finds nothing more to do.
"""

from __future__ import annotations

import asyncio
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from statistics import median

from core.config import settings
from core.enums import Timeframe
from core.models import OHLCV
from core.symbols import read_symbols
from data_collection.exchanges.bulk import BulkScraper
from data_collection.exchanges.extended import ExtendedScraper
from data_collection.exchanges.qfex import QfexScraper
from data_collection.exchanges.registry import REGISTRY
from data_collection.http import HttpError
from scheduler.wrong_prices import MIN_PRICES, WRONG_BEYOND
from storage.writers import Storage

OUR_FIRST = datetime(2026, 7, 13, tzinfo=timezone.utc)
HOUR = timedelta(hours=1)
# How far from the other exchanges' price a minute is wrong when its own exchange has no
# candle to check it by. The furthest honest one seen was 7% away; one that is also
# another market's needs less.
WRONG_MINUTE = 0.10
WRONG_TWIN = 0.02
COLUMNS = "exchange, market_type, symbol, interval, ts, open, high, low, close, volume"


async def bulk_minutes(reader: BulkScraper, symbol: str, start: datetime, end: datetime) -> list[OHLCV]:
    minutes = []
    while start < end:
        last = min(end, start + timedelta(hours=12))
        rows = await reader.http.get_json(f"{reader.base_url}/klines", params={
            "symbol": symbol, "interval": "1m", "startTime": str(reader._to_ms(start)), "endTime": str(reader._to_ms(last))})
        # Should it send a minute twice, the one with more trades comes last and counts.
        minutes += [reader._bar(symbol, Timeframe.M1, reader._from_ms(int(c["t"])), c["o"], c["h"], c["l"], c["c"], c.get("v", 0))
                    for c in sorted(rows, key=lambda c: int(c["n"]))]
        start = last
    return minutes


async def extended_minutes(reader: ExtendedScraper, symbol: str, start: datetime, end: datetime) -> list[OHLCV]:
    minutes = []
    while end > start:
        first = max(start, end - timedelta(minutes=1000))
        rows = await reader._get(f"/candles/{symbol}/trades", interval="PT1M", limit="1000", endTime=str(reader._to_ms(end)))
        minutes += [reader._bar(symbol, Timeframe.M1, reader._from_epoch(int(c["T"])), c["o"], c["h"], c["l"], c["c"], c.get("v", 0))
                    for c in rows]
        end = first
    return minutes


async def qfex_minutes(reader: QfexScraper, symbol: str, start: datetime, end: datetime) -> list[OHLCV]:
    minutes = []
    while start < end:
        last = min(end, start + timedelta(hours=12))
        answer = await reader._get(f"/candles/{symbol}", resolution="1MIN", fromISO=f"{start:%Y-%m-%dT%H:%M:%SZ}",
                                   toISO=f"{last:%Y-%m-%dT%H:%M:%SZ}")
        minutes += [reader._bar(symbol, Timeframe.M1, datetime.fromisoformat(c["startedAt"]), c["open"], c["high"], c["low"],
                                c["close"], c["baseTokenVolume"]) for c in answer.get("candles") or []]
        start = last
    return minutes


SERVED = {"bulk": (BulkScraper, bulk_minutes), "extended": (ExtendedScraper, extended_minutes),
          "qfex": (QfexScraper, qfex_minutes)}


async def stored_twice(storage: Storage, exchange: str) -> dict[str, set[datetime]]:
    """symbol -> the minutes when its candle is also that of another market there."""
    found = defaultdict(set)
    week, now = OUR_FIRST, datetime.now(timezone.utc)
    while week < now:
        for row in await storage.pool.fetch(
                "SELECT ts, array_agg(symbol) AS symbols FROM ohlcv WHERE exchange = $1 AND market_type = 'perp' "
                "AND interval = '1m' AND ts >= $2 AND ts < $3 AND high > low "
                "GROUP BY ts, open, high, low, close HAVING count(*) > 1", exchange, week, week + timedelta(days=7)):
            for symbol in row["symbols"]:
                found[symbol].add(row["ts"])
        week += timedelta(days=7)
    return found


async def wrong_hours(storage: Storage, markets: set[tuple[str, str]]) -> dict[str, set[datetime]]:
    """exchange -> the hours its price of one asset, listed as `markets`, was far from the others'."""
    together = defaultdict(list)
    for row in await storage.pool.fetch(
            "SELECT exchange, symbol, ts, high, low FROM ohlcv_1h WHERE market_type = 'perp' AND symbol = ANY($1::text[])",
            sorted({symbol for _, symbol in markets})):
        if (row["exchange"], row["symbol"]) in markets:
            together[row["ts"]].append(row)
    found = defaultdict(set)
    for ts, rows in together.items():
        if len(rows) < MIN_PRICES:
            continue
        low, high = (float(median(row[side] for row in rows)) for side in ("low", "high"))
        for row in rows:
            if row["exchange"] in SERVED and (float(row["low"]) < low * (1 - WRONG_BEYOND)
                                              or float(row["high"]) > high * (1 + WRONG_BEYOND)):
                found[row["exchange"]].add(ts)
    return found


def spans(hours: set[datetime]) -> list[tuple[datetime, datetime]]:
    """The hours as stretches, each with an hour more at both ends."""
    out: list[tuple[datetime, datetime]] = []
    for hour in sorted(hours):
        if out and hour - HOUR <= out[-1][1]:
            out[-1] = (out[-1][0], hour + 2 * HOUR)
        else:
            out.append((hour - HOUR, hour + 2 * HOUR))
    return out


async def repair(storage: Storage, markets: set[tuple[str, str]], market: tuple[str, str], twins: set[datetime],
                 start: datetime, end: datetime, reader, apply: bool) -> Counter:
    """Put one market right from `start` to `end`. `twins`: its minutes stored twice."""
    exchange, symbol = market
    ours, others = {}, defaultdict(list)
    for row in await storage.pool.fetch(
            f"SELECT {COLUMNS} FROM ohlcv WHERE market_type = 'perp' AND interval = '1m' AND symbol = ANY($1::text[]) "
            "AND ts >= $2 AND ts < $3", sorted({symbol for _, symbol in markets}), start, end):
        if (row["exchange"], row["symbol"]) == market:
            ours[row["ts"]] = row
        elif (row["exchange"], row["symbol"]) in markets:
            others[row["ts"]].append(float(row["close"]))
    if not ours:                        # not kept yet in those days
        return Counter()
    right = {bar.ts: bar for bar in await SERVED[exchange][1](reader, symbol, start, end) if start <= bar.ts < end}

    def differs(row, bar: OHLCV) -> bool:
        return any(row[name] != getattr(bar, name) for name in ("open", "high", "low", "close"))

    def wrong(ts: datetime) -> bool:
        if len(others[ts]) < MIN_PRICES - 1:
            return False
        return abs(float(ours[ts]["close"]) / median(others[ts]) - 1) > (WRONG_TWIN if ts in twins else WRONG_MINUTE)

    corrected = [ts for ts in ours if ts in right and differs(ours[ts], right[ts])]
    taken_out = [ts for ts in ours if ts not in right and wrong(ts)]
    if apply and (corrected or taken_out):
        async with storage.pool.acquire() as connection, connection.transaction():
            await connection.execute(
                f"INSERT INTO ohlcv_replaced ({COLUMNS}) SELECT {COLUMNS} FROM ohlcv WHERE exchange = $1 "
                "AND market_type = 'perp' AND symbol = $2 AND interval = '1m' AND ts = ANY($3::timestamptz[])",
                exchange, symbol, corrected + taken_out)
            await connection.execute(
                "DELETE FROM ohlcv WHERE exchange = $1 AND market_type = 'perp' AND symbol = $2 AND interval = '1m' "
                "AND ts = ANY($3::timestamptz[])", exchange, symbol, taken_out)
        await storage.write_ohlcv([right[ts] for ts in corrected])       # over the wrong ones
    return Counter(corrected=len(corrected), taken_out=len(taken_out))


async def main(apply: bool) -> None:
    registry = read_symbols(settings.symbols_file).registry
    storage = Storage(settings.database_url)
    await storage.connect()
    readers = {exchange: reader() for exchange, (reader, _) in SERVED.items()}
    if apply:
        await storage.pool.execute("CREATE TABLE IF NOT EXISTS ohlcv_replaced (LIKE ohlcv, replaced_at timestamptz DEFAULT now())")
    totals: dict[str, Counter] = defaultdict(Counter)
    first = last = None
    unread = 0
    print("Reading every candle of three exchanges. This takes a few minutes.\n", flush=True)
    twice = {exchange: await stored_twice(storage, exchange) for exchange in SERVED}
    hours = {exchange: {ts.replace(minute=0) for minutes in found.values() for ts in minutes} for exchange, found in twice.items()}
    listed = []
    for asset in registry.assets():
        markets = {(REGISTRY[venue].exchange.value, symbol) for venue, symbol in registry.listings(asset).items()
                   if not venue.endswith("_spot")}
        listed += [(exchange, symbol, markets) for exchange, symbol in markets if exchange in SERVED]
        for exchange, found in (await wrong_hours(storage, markets)).items():
            hours[exchange] |= found
    # The answers went astray among all of an exchange's markets, so each is looked at in
    # every one of those hours: another's price can be too near its own to stand out.
    for exchange, symbol, markets in sorted(listed, key=lambda market: market[:2]):
        for start, end in spans(hours[exchange]):
            what = f"{exchange:<10}{symbol:<16}{start:%d %b %H:%M} to {end:%d %b %H:%M}"
            try:
                done = await repair(storage, markets, (exchange, symbol), twice[exchange][symbol], start, end,
                                    readers[exchange], apply)
            except HttpError as error:
                unread += 1
                print(f"{what}   left as it is: {exchange} could not be read ({error})", flush=True)
                continue
            if done.total():
                totals[exchange] += done
                first, last = min(first or start, start), max(last or end, end)
                print(f"{what}   {done['corrected']:>4} corrected, {done['taken_out']:>4} taken out", flush=True)
    print()
    for exchange, done in totals.items():
        print(f"{exchange}: {done['corrected']} minutes {'corrected' if apply else 'to correct'}, "
              f"{done['taken_out']} {'taken out' if apply else 'to take out'}")
    if unread:
        print(f"{unread} stretches could not be read: run this again for them.")
    if not totals:
        print("Nothing to put right." if not unread else "Nothing has been changed.")
    elif apply:
        await storage.pool.execute(f"CALL refresh_continuous_aggregate('ohlcv_1h', '{first:%Y-%m-%d %H:%M}+00', '{last:%Y-%m-%d %H:%M}+00')")
        print("Done. ohlcv_replaced has the rows as they were.")
    else:
        print("Nothing has been changed. Add --apply to do it.")
    for reader in readers.values():
        await reader.aclose()
    await storage.close()


asyncio.run(main("--apply" in sys.argv))
