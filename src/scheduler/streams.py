from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable, Collection, Sequence
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Protocol

from core.enums import Side
from core.models import LargeTrade, Liquidation, Trade, WalletFill
from data_collection.streams import BaseExchangeStream
from data_collection.ws import WsClient
from scheduler.jobs import JobOutcome, _record_and_alert
from scheduler.notify import DiscordNotifier
from storage.buffer import FlowBuffer, WriteBuffer
from storage.writers import Storage

log = logging.getLogger("overseer.streams")

# A reconnect is followed by a REST backfill of the tracked wallets' fills from
# where storage ends, but never from further back than this: venues serve a
# busy account's recent history only (Hyperliquid its last 10000 fills).
BACKFILL_LIMIT = timedelta(hours=1)
# Markets are re-listed this often, so new listings join the subscription.
REDISCOVER_SECONDS = 6 * 3600.0

Backfill = Callable[[str, datetime], Awaitable[Sequence[WalletFill]]]


def wallet_fills(trade: Trade, tracked: Collection[str]) -> list[WalletFill]:
    """The trade as a fill of each tracked account on it: that account's own
    side, and maker when the aggressor was the other side."""
    return [
        WalletFill(
            exchange=trade.exchange, market_type=trade.market_type, symbol=trade.symbol,
            trade_id=trade.trade_id, wallet=account, side=side, maker=trade.side != side,
            price=trade.price, amount=trade.amount, ts=trade.ts,
        )
        for account, side in ((trade.buyer, Side.BUY), (trade.seller, Side.SELL))
        if account is not None and account in tracked
    ]


def large_trade(trade: Trade) -> LargeTrade:
    return LargeTrade(
        exchange=trade.exchange, market_type=trade.market_type, symbol=trade.symbol,
        trade_id=trade.trade_id, side=trade.side, price=trade.price, amount=trade.amount,
        ts=trade.ts, buyer=trade.buyer, seller=trade.seller,
    )


def route(
    records: Sequence[Trade],
    *,
    configured: Collection[str] | None,
    tracked: Collection[str],
    large_trade_usd: Decimal | None,
) -> tuple[list[Trade], list[WalletFill], list[LargeTrade]]:
    """Split parsed trades into those for the flow and tape (the configured
    markets; every one when `configured` is None), tracked wallets' fills and
    large trades."""
    mine = list(records) if configured is None else [r for r in records if r.symbol in configured]
    fills = [fill for r in records for fill in wallet_fills(r, tracked)] if tracked else []
    large = ([large_trade(r) for r in records if r.notional >= large_trade_usd]
             if large_trade_usd is not None else [])
    return mine, fills, large


def liquidations(records: Sequence[Trade | Liquidation], min_usd: Decimal) -> list[Liquidation]:
    """Liquidations of at least `min_usd`: a liquidation stream's own records,
    and liquidation trades (Lighter) merged per liquidated account, market and
    moment, since one forced order can fill against several makers. The
    liquidated account is the taker; its forced buy closes a short."""
    out = [r for r in records if isinstance(r, Liquidation)]
    forced: dict[tuple, list[Trade]] = {}
    for r in records:
        if isinstance(r, Trade) and r.liquidation:
            account = r.buyer if r.side == Side.BUY else r.seller
            forced.setdefault((r.exchange, r.symbol, account, r.ts, r.side), []).append(r)
    for (exchange, symbol, account, ts, side), fills in forced.items():
        amount = sum(f.amount for f in fills)
        out.append(Liquidation(
            exchange=exchange, symbol=symbol,
            liquidation_id=min((f.trade_id for f in fills), key=lambda t: (len(t), t)),
            ts=ts, side="short" if side == Side.BUY else "long",
            price=sum(f.notional for f in fills) / amount, amount=amount, account=account,
        ))
    return [r for r in out if r.notional >= min_usd]


class CaptureGate(Protocol):
    """Decides which records are worth keeping — see scheduler/capture.py.

    Two levels because a frame's symbol is only known after parsing it:
    `venue_open` is the cheap pre-parse check, `is_open` filters parsed
    records. A stream with no gate keeps everything, so the same supervisor
    serves continuous-tape and windowed-capture modes unchanged.
    """

    def venue_open(self, exchange: str) -> bool: ...
    def is_open(self, exchange: str, symbol: str) -> bool: ...


def _status(
    health, dropped_delta: int, silence_seconds: float | None
) -> tuple[str, str | None]:
    if not health.connected:
        return "fail", f"disconnected (reconnects={health.reconnects})"
    if dropped_delta > 0:
        return "fail", f"buffer shed {dropped_delta} records — writes not keeping up"
    if (
        silence_seconds is not None
        and health.seconds_since_payload is not None
        and health.seconds_since_payload > silence_seconds
    ):
        return "fail", (
            f"connected but no data for {health.seconds_since_payload:.0f}s "
            f"(threshold {silence_seconds:.0f}s) — subscription may be dead"
        )
    if health.last_error:
        return "fail", health.last_error
    return "ok", None


async def run_stream(
    stream: BaseExchangeStream,
    storage: Storage,
    notifier: DiscordNotifier,
    state: dict[str, str],
    stop: asyncio.Event,
    *,
    gate: CaptureGate | None = None,
    wallets: Collection[str] = (),
    large_trade_usd: Decimal | None = None,
    liquidation_usd: Decimal | None = None,
    backfill: Backfill | None = None,
    heartbeat_seconds: float = 30.0,
    max_rows: int = 1000,
    max_seconds: float = 2.0,
) -> None:
    """One venue's trade stream, or its liquidation stream. Configured markets
    feed the 1-minute flow and the settlement tape; every subscribed market
    (all of them, where `stream.all_markets`) feeds the tracked wallets' fills
    and large trades, and liquidations of at least `liquidation_usd`."""
    tape = WriteBuffer(storage, "write_trades", max_rows=max_rows, max_seconds=max_seconds)
    flow = FlowBuffer(storage)
    fills = WriteBuffer(storage, "write_wallet_fills", max_rows=max_rows, max_seconds=max_seconds)
    large = WriteBuffer(storage, "write_large_trades", max_rows=max_rows, max_seconds=max_seconds)
    liquidated = WriteBuffer(storage, "write_liquidations", max_rows=max_rows, max_seconds=max_seconds)
    buffers = {"tape": tape, "wallet-fills": fills, "large-trades": large, "liquidations": liquidated}

    exchange = str(stream.exchange)
    configured = frozenset(stream.symbols) if stream.all_markets else None
    tracked = frozenset(wallets)

    def on_payload(payload: bytes) -> None:
        records = stream.parse(payload)
        if not records:
            return
        if liquidation_usd is not None:
            liquidated.add(liquidations(records, liquidation_usd))
        trades = [r for r in records if isinstance(r, Trade)]
        if not trades:
            return
        mine, matched, big = route(trades, configured=configured, tracked=tracked,
                                   large_trade_usd=large_trade_usd)
        if mine:
            flow.add(mine)
            tape.add(mine if gate is None else [r for r in mine if gate.is_open(exchange, r.symbol)])
        fills.add(matched)
        large.add(big)

    background: set[asyncio.Task] = set()
    backfilling = asyncio.Lock()

    async def backfill_wallets() -> None:
        """After a (re)connect, fetch what the tracked wallets filled while
        the socket was down: from where storage ends, within BACKFILL_LIMIT.
        The live stream overlaps it; the fills' natural key drops repeats."""
        async with backfilling:
            floor = datetime.now(timezone.utc) - BACKFILL_LIMIT
            for wallet in sorted(tracked):
                try:
                    latest = await storage.latest_wallet_fill_ts(stream.exchange, wallet)
                    fills.add(await backfill(wallet, max(latest or floor, floor)))
                except Exception:
                    log.warning("%s: backfill of %s failed", stream.stream_id, wallet, exc_info=True)

    def on_connect() -> None:
        if backfill is not None and tracked:
            task = asyncio.get_running_loop().create_task(backfill_wallets())
            background.add(task)
            task.add_done_callback(background.discard)

    client = WsClient(
        stream.stream_id,
        stream.ws_url,
        on_payload=on_payload,
        subscribe_frames=stream.subscribe_frames,
        keepalive_frames=stream.keepalive_frames,
        keepalive_seconds=stream.keepalive_seconds,
        send_interval=stream.send_interval,
        on_connect=on_connect,
        headers={"User-Agent": "overseer/0.1"},
    )

    async def discover() -> None:
        """List the markets to subscribe, now and every REDISCOVER_SECONDS,
        retrying sooner after a failure; markets new to the list are
        subscribed on the live connection, the rest on its next one."""
        retry = 30.0
        while not stop.is_set():
            before = set(stream.subscribe_frames())
            try:
                await stream.discover()
            except Exception:
                log.warning("%s: market discovery failed, retrying in %.0fs",
                            stream.stream_id, retry, exc_info=True)
                wait, retry = retry, min(retry * 2, 600.0)
            else:
                added = [frame for frame in stream.subscribe_frames() if frame not in before]
                client.send(added)
                log.info("%s: %d market(s), %d new", stream.stream_id, len(stream.markets), len(added))
                wait, retry = REDISCOVER_SECONDS, 30.0
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=wait)

    async def heartbeat() -> None:
        seen_written = 0
        seen_dropped = 0
        while not stop.is_set():
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=heartbeat_seconds)
            if stop.is_set():
                return
            health = client.health(reset_frames=True)
            total_written = sum(b.written for b in buffers.values()) + flow.written
            total_dropped = sum(b.dropped for b in buffers.values())
            written_delta = total_written - seen_written
            dropped_delta = total_dropped - seen_dropped
            seen_written, seen_dropped = total_written, total_dropped

            status, error = _status(health, dropped_delta, stream.silence_seconds)
            _record_and_alert(
                JobOutcome(
                    job_id=stream.stream_id,
                    status=status,
                    fetched=health.frames,
                    new_rows=written_delta,
                    error=error,
                    ran_at=datetime.now(timezone.utc),
                ),
                storage, notifier, state,
            )

    tasks = [
        asyncio.create_task(discover(), name=f"{stream.stream_id}:discover"),
        asyncio.create_task(client.run(stop), name=f"{stream.stream_id}:socket"),
        *(asyncio.create_task(b.run(stop), name=f"{stream.stream_id}:{name}") for name, b in buffers.items()),
        asyncio.create_task(flow.run(stop), name=f"{stream.stream_id}:flow"),
        asyncio.create_task(heartbeat(), name=f"{stream.stream_id}:heartbeat"),
    ]
    try:
        await asyncio.gather(*tasks)
    finally:
        for task in (*tasks, *background):
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, *background, return_exceptions=True)
        log.info("%s: stopped (tape %d, flow %d, wallet fills %d, large trades %d, liquidations %d, dropped %d)",
                 stream.stream_id, tape.written, flow.written, fills.written, large.written,
                 liquidated.written, sum(b.dropped for b in buffers.values()))
