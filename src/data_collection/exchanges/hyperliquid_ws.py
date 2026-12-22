from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import datetime, timezone
from decimal import Decimal
from typing import ClassVar

from core.enums import Exchange, Side
from core.models import Trade
from data_collection.base import Capability
from data_collection.exchanges.hyperliquid import HyperliquidScraper
from data_collection.http import HttpClient
from data_collection.ratelimit import RateLimiter
from data_collection.streams import BaseExchangeStream
from data_collection.ws import json_frame

INFO_URL = "https://api.hyperliquid.xyz/info"
_PING = json_frame({"method": "ping"})


class HyperliquidTradesStream(BaseExchangeStream):
    exchange: ClassVar[Exchange] = Exchange.HYPERLIQUID
    ws_url: ClassVar[str] = "wss://api.hyperliquid.xyz/ws"
    capabilities: ClassVar[frozenset[Capability]] = frozenset({Capability.TRADES})
    kind: ClassVar[str] = "trades"
    names_accounts: ClassVar[bool] = True
    # Hyperliquid closes a connection it has sent nothing on for 60 seconds;
    # a quiet market must not cost the socket (subscriptions stay within its
    # 1000, and pings within its 2000 messages a minute).
    keepalive_seconds: ClassVar[float | None] = 50.0

    async def discover(self) -> None:
        """Every listed perp on the native dex and on each HIP-3 dex in
        `dexes`, when `all_markets`; configured symbols are always kept."""
        if not self.all_markets:
            return
        http = HttpClient(limiter=RateLimiter.per_minute(1200, burst=60),
                          default_headers={"User-Agent": "overseer/0.1"})
        try:
            names: list[str] = []
            for dex in ("", *self.dexes):
                request = {"type": "meta", "dex": dex} if dex else {"type": "meta"}
                meta = await http.post_json(INFO_URL, json=request, weight=20)
                names.extend(asset["name"] for asset in meta["universe"] if not asset.get("isDelisted"))
        finally:
            await http.aclose()
        self.markets = tuple(dict.fromkeys((*self.symbols, *names)))

    def subscribe_frames(self) -> Sequence[bytes]:
        return [
            json_frame({"method": "subscribe", "subscription": {"type": "trades", "coin": coin}})
            for coin in self.markets
        ]

    def keepalive_frames(self) -> Sequence[bytes]:
        return (_PING,)

    def parse(self, payload: bytes) -> Sequence[Trade]:
        message = json.loads(payload)
        if message.get("channel") != "trades":
            return ()

        data = message.get("data") or []
        if isinstance(data, dict):
            data = [data]

        out: list[Trade] = []
        for row in data:
            coin = row.get("coin")
            tid = row.get("tid")
            if coin is None or tid is None:
                continue
            users = row.get("users") or (None, None)
            out.append(
                Trade(
                    exchange=self.exchange,
                    market_type=HyperliquidScraper.market_type_for(coin),
                    symbol=coin,
                    trade_id=str(tid),
                    price=Decimal(str(row["px"])),
                    amount=Decimal(str(row["sz"])),
                    side=Side.BUY if row.get("side") == "B" else Side.SELL,
                    ts=datetime.fromtimestamp(row["time"] / 1000, tz=timezone.utc),
                    buyer=users[0].lower() if users[0] else None,
                    seller=users[1].lower() if users[1] else None,
                )
            )
        return out
