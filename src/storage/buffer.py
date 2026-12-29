from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Sequence
from decimal import Decimal
from typing import Any

from core.models import TradeFlow

log = logging.getLogger("overseer.buffer")

LARGE_TRADE_NOTIONAL = Decimal(10_000)
# How long after its end a minute waits for late trades before it is written.
GRACE_SECONDS = 5.0
# Live trades reach us sooner than this. What a venue sends again on connecting is
# older (FlowBuffer.add); a day old, it would fill a gap long past, in a part of the
# table already compressed.
LIVE_SECONDS = 2.0
FORGOTTEN_SECONDS = 86_400.0
# A WriteBuffer writes once it holds MAX_ROWS or MAX_SECONDS after its last
# write, and holds at most HARD_CAP while writes fail or fall behind.
MAX_ROWS = 1000
MAX_SECONDS = 2.0
HARD_CAP = 50_000


class _Bucket:

    __slots__ = ("trades", "volume", "buy", "sell", "notional",
                 "large", "large_buy", "large_sell", "max_notional",
                 "first_ts", "open", "high", "low", "last_ts", "close", "counted")

    def __init__(self, trade) -> None:
        self.trades = self.large = 0
        self.volume = self.buy = self.sell = self.notional = Decimal(0)
        self.large_buy = self.large_sell = self.max_notional = Decimal(0)
        self.first_ts = self.last_ts = trade.ts
        self.open = self.high = self.low = self.close = trade.price
        self.counted: set[str] = set()

    def add(self, trade) -> None:
        if trade.trade_id in self.counted:
            return
        self.counted.add(trade.trade_id)
        self.trades += 1
        self.volume += trade.amount
        notional = trade.price * trade.amount
        self.notional += notional
        is_buy = trade.side == "buy"
        if is_buy:
            self.buy += trade.amount
        else:
            self.sell += trade.amount
        if notional > self.max_notional:
            self.max_notional = notional
        if notional >= LARGE_TRADE_NOTIONAL:
            self.large += 1
            if is_buy:
                self.large_buy += trade.amount
            else:
                self.large_sell += trade.amount
        if trade.price > self.high:
            self.high = trade.price
        if trade.price < self.low:
            self.low = trade.price
        # Trades of the same moment come in the order they were made.
        if trade.ts < self.first_ts:
            self.first_ts, self.open = trade.ts, trade.price
        if trade.ts >= self.last_ts:
            self.last_ts, self.close = trade.ts, trade.price


class FlowBuffer:

    def __init__(self, storage: Any, replayed_trades: int = 0) -> None:
        self._storage = storage
        self._replayed_trades = replayed_trades
        self._buckets: dict[tuple, _Bucket] = {}
        self.written = 0

    def add(self, records: Sequence[Any]) -> None:
        """Count one frame's trades, each once however often it is sent.

        Hyperliquid opens every market's feed, on each connection, with its last 30
        trades (`replayed_trades`), however old. They fill the minutes missed while
        we were away, all but the first: a full 30 can start partway through it, so
        unless we are already counting that minute, it is left out."""
        now = time.time()
        first = min(trade.ts for trade in records)
        replayed = 0 < self._replayed_trades <= len(records) and now - first.timestamp() > LIVE_SECONDS
        cut_short = first.replace(second=0, microsecond=0) if replayed else None
        for trade in records:
            if now - trade.ts.timestamp() > FORGOTTEN_SECONDS:
                continue
            minute = trade.ts.replace(second=0, microsecond=0)
            key = (trade.exchange, trade.market_type, trade.symbol, minute)
            bucket = self._buckets.get(key)
            if bucket is None:
                if minute == cut_short:
                    continue
                bucket = self._buckets[key] = _Bucket(trade)
            bucket.add(trade)

    async def flush(self) -> None:
        """Write every completed minute; after a failure they wait for the next flush."""
        cutoff = time.time() - 60 - GRACE_SECONDS
        sealed = [key for key in self._buckets if key[3].timestamp() <= cutoff]
        if not sealed:
            return
        records = []
        for key in sealed:
            b = self._buckets[key]
            exchange, market_type, symbol, minute = key
            records.append(TradeFlow(
                exchange=exchange, market_type=market_type, symbol=symbol,
                bucket=minute, trades=b.trades, volume=b.volume,
                buy_volume=b.buy, sell_volume=b.sell, notional=b.notional,
                large_trades=b.large, large_buy_volume=b.large_buy,
                large_sell_volume=b.large_sell,
                max_trade_notional=b.max_notional,
                open=b.open, high=b.high, low=b.low, close=b.close,
            ))
        try:
            written = await self._storage.write_trade_flow(records)
            self.written += written
        except Exception:
            # The buckets stay, with any trade that reached them during the write.
            sealed = []
            log.exception("write_trade_flow: flow flush failed, %d bucket(s) requeued", len(records))
        finally:
            # Dropped when cancelled too: the final flush must not repeat a
            # write that shutdown gave up on.
            for key in sealed:
                del self._buckets[key]

    async def run(self, stop: asyncio.Event) -> None:
        try:
            while not stop.is_set():
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(stop.wait(), timeout=5.0)
                await self.flush()
        finally:
            await self.flush()


class WriteBuffer:

    def __init__(self, storage: Any, write: str) -> None:
        self._storage = storage
        self._write_name = write
        self._pending: dict[Any, Any] = {}
        self._last_flush = time.monotonic()
        self.written = 0
        self.dropped = 0

    def add(self, records: Sequence[Any]) -> None:
        if not records:
            return
        for record in records:
            self._pending[record.key] = record
        overflow = len(self._pending) - HARD_CAP
        if overflow > 0:
            for key in list(self._pending)[:overflow]:
                del self._pending[key]
            self.dropped += overflow
            log.error(
                "%s: buffer over hard cap, dropped %d oldest records (%d total)",
                self._write_name, overflow, self.dropped,
            )

    @property
    def due(self) -> bool:
        return bool(self._pending) and (
            len(self._pending) >= MAX_ROWS
            or (time.monotonic() - self._last_flush) >= MAX_SECONDS
        )

    async def flush(self) -> None:
        """Write what is held; after a failure it is held again, behind any newer record."""
        if not self._pending:
            return
        batch = list(self._pending.values())
        self._pending.clear()
        try:
            written = await getattr(self._storage, self._write_name)(batch)
            self.written += written
        except Exception:
            for record in batch:
                self._pending.setdefault(record.key, record)
            log.exception("%s: flush failed, %d records requeued", self._write_name, len(batch))
        finally:
            self._last_flush = time.monotonic()

    async def run(self, stop: asyncio.Event) -> None:
        """Flush whenever a batch comes due, until stopped — then flush once
        more so a clean SIGTERM never discards what is already in hand."""
        try:
            while not stop.is_set():
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(stop.wait(), timeout=1.0)
                if self.due:
                    await self.flush()
        finally:
            await self.flush()
