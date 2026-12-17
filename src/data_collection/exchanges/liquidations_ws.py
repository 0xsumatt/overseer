"""Public liquidation streams: Binance USD-M, Bybit linear perps and BULK.

None names the liquidated account. Binance and Bybit checked live on
2026-12-15, BULK on 2026-12-16:

Binance  wss://fstream.binance.com/market/ws/!forceOrder@arr, every market,
         nothing to subscribe. `o.S` is the liquidation ORDER's side (SELL closes
         a long), `o.z` the filled base quantity and `o.ap` its average price.
         Binance pushes only the largest liquidation per symbol each second, so
         the feed is a lower bound, about a second late. `o.st` 2 marks COIN-M
         contracts, sized in contracts rather than base units: skipped.
Bybit    wss://stream.bybit.com/v5/public/linear, topic allLiquidation.{symbol}
         per symbol (no all-symbol topic; one connection takes every linear
         perp). `S` is the liquidated POSITION's side (Buy is a long), the
         opposite of Binance; `p` is the bankruptcy price, not a fill price.
BULK     wss://mainnet-ws1.bulk.trade, topic `liquidator`, every market, no
         snapshot or replay (docs.bulk.trade/api-reference/ws-market-data/
         liquidator). `liquidator` events carry the protocol liquidator's
         signed amounts, + buy and - sell, so a sell disposes of a liquidated
         long; `responseAmount` at `responsePrice` is what was handled, which
         can be less than requested. `adlSummary` events are auto-deleveraging
         of other accounts, not liquidations (and their shortfall amounts are
         dollars, not sizes): logged, not stored. No event arrived in a ten-
         minute probe; each one is logged until the semantics are confirmed.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import ClassVar

import orjson

from core.enums import Exchange
from core.models import Liquidation
from data_collection.base import Capability
from data_collection.exchanges.binance import to_canonical as binance_symbol
from data_collection.exchanges.bybit import BybitPerpScraper
from data_collection.exchanges.bybit import to_canonical as bybit_symbol
from data_collection.http import HttpClient
from data_collection.streams import BaseExchangeStream

log = logging.getLogger("overseer.liquidations")

_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def _utc(ms: int) -> datetime:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc)


class BinanceLiquidationStream(BaseExchangeStream):
    exchange: ClassVar[Exchange] = Exchange.BINANCE
    ws_url: ClassVar[str] = "wss://fstream.binance.com/market/ws/!forceOrder@arr"
    capabilities: ClassVar[frozenset[Capability]] = frozenset({Capability.TRADES})
    kind: ClassVar[str] = "liquidations"
    # Dozens of small liquidations a minute across every market: an hour with
    # none means the subscription is dead.
    silence_seconds: ClassVar[float | None] = 3600.0

    def subscribe_frames(self) -> Sequence[bytes]:
        return ()                    # the stream is named in the URL

    def parse(self, payload: bytes) -> Sequence[Liquidation]:
        message = orjson.loads(payload)
        if message.get("e") != "forceOrder":
            return ()
        order = message["o"]
        if order.get("st", 1) != 1:
            return ()
        return (Liquidation(
            exchange=self.exchange,
            symbol=binance_symbol(order["s"]),
            liquidation_id=str(order["T"]),
            ts=_utc(order["T"]),
            side="long" if order["S"] == "SELL" else "short",
            price=Decimal(order["ap"]),
            amount=Decimal(order["z"]),
        ),)


class BybitLiquidationStream(BaseExchangeStream):
    exchange: ClassVar[Exchange] = Exchange.BYBIT
    ws_url: ClassVar[str] = "wss://stream.bybit.com/v5/public/linear"
    capabilities: ClassVar[frozenset[Capability]] = frozenset({Capability.TRADES})
    kind: ClassVar[str] = "liquidations"
    silence_seconds: ClassVar[float | None] = 3600.0
    keepalive_seconds: ClassVar[float | None] = 15.0
    # Ten topics a subscribe request, as Bybit's examples send; ~900 perps.
    TOPICS_PER_FRAME: ClassVar[int] = 10
    send_interval: ClassVar[float] = 0.05

    def __init__(self, symbols: Sequence[str] = (), venue: str | None = None, *,
                 http: HttpClient | None = None, **kwargs) -> None:
        super().__init__(symbols, venue, **kwargs)
        self._http = http

    async def discover(self) -> None:
        """Every listed USDT linear perp, from the REST market list."""
        scraper = BybitPerpScraper(self._http)
        try:
            listings = await scraper.fetch_markets()
        finally:
            if self._http is None:
                await scraper.aclose()
        self.markets = tuple(sorted({listing.symbol for listing in listings}))

    def keepalive_frames(self) -> Sequence[bytes]:
        return [orjson.dumps({"op": "ping"})]

    def subscribe_frames(self) -> Sequence[bytes]:
        topics = [f"allLiquidation.{symbol.replace('/', '').upper()}" for symbol in self.markets]
        return [orjson.dumps({"op": "subscribe", "args": topics[i:i + self.TOPICS_PER_FRAME]})
                for i in range(0, len(topics), self.TOPICS_PER_FRAME)]

    def parse(self, payload: bytes) -> Sequence[Liquidation]:
        message = orjson.loads(payload)
        if not (message.get("topic") or "").startswith("allLiquidation."):
            return ()
        return [
            Liquidation(
                exchange=self.exchange,
                symbol=bybit_symbol(row["s"]),
                # One push can repeat an event; these fields together are its key.
                liquidation_id=f"{row['T']}:{row['S']}:{row['v']}:{row['p']}",
                ts=_utc(row["T"]),
                side="long" if row["S"] == "Buy" else "short",
                price=Decimal(row["p"]),
                amount=Decimal(row["v"]),
            )
            for row in message.get("data") or []
        ]


class BulkLiquidationStream(BaseExchangeStream):
    exchange: ClassVar[Exchange] = Exchange.BULK
    ws_url: ClassVar[str] = "wss://mainnet-ws1.bulk.trade"
    capabilities: ClassVar[frozenset[Capability]] = frozenset({Capability.TRADES})
    kind: ClassVar[str] = "liquidations"
    # Event-driven on a small venue: a day can pass without a liquidation, so
    # only the connection's health counts. BULK pings the transport itself.
    silence_seconds: ClassVar[float | None] = None

    def subscribe_frames(self) -> Sequence[bytes]:
        return [orjson.dumps({"method": "subscribe", "subscription": [{"type": "liquidator"}]})]

    def parse(self, payload: bytes) -> Sequence[Liquidation]:
        message = orjson.loads(payload)
        if message.get("topic") != "liquidator":
            return ()
        log.info("bulk %s event: %s", message.get("type"), payload[:600].decode(errors="replace"))
        if message.get("type") != "liquidator":
            return ()
        data = message["data"]
        amount = Decimal(str(data["responseAmount"]))
        if not amount:
            return ()
        ns = int(data["timestamp"])
        return (Liquidation(
            exchange=self.exchange,
            symbol=data["symbol"],
            liquidation_id=f"{ns}:{data['operation']}",
            ts=_EPOCH + timedelta(microseconds=ns // 1000),
            side="long" if amount < 0 else "short",
            price=Decimal(str(data["responsePrice"])),
            amount=abs(amount),
        ),)
