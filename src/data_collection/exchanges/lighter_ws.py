from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import datetime, timezone
from decimal import Decimal
from typing import ClassVar

from core.enums import Exchange, MarketType, Side
from core.models import Trade
from data_collection.base import Capability
from data_collection.exchanges.lighter import LighterScraper
from data_collection.http import HttpClient
from data_collection.streams import BaseExchangeStream
from data_collection.ws import json_frame

_PING = json_frame({"type": "ping"})


class LighterTradesStream(BaseExchangeStream):
    """Every trade of the subscribed perps, naming both accounts.

    `trade/{market_id}` channels: `update/trade` frames carry new fills in
    `trades` and liquidations in `liquidation_trades`. The `subscribed/trade`
    snapshot (the market's last 50 trades and 50 liquidations, however old) is
    ignored: it repeats history on every reconnect."""

    exchange: ClassVar[Exchange] = Exchange.LIGHTER
    ws_url: ClassVar[str] = "wss://mainnet.zklighter.elliot.ai/stream"
    capabilities: ClassVar[frozenset[Capability]] = frozenset({Capability.TRADES})
    kind: ClassVar[str] = "trades"
    names_accounts: ClassVar[bool] = True
    # Liquidations arrive in `liquidation_trades` and typed in `trades`.
    reports_liquidations: ClassVar[bool] = True
    # 200 client messages a minute per IP, subscriptions and {"type":"ping"}
    # included: one subscribe per 0.34 s stays under it with room for pings.
    send_interval: ClassVar[float] = 0.34
    # Lighter closes a socket it has received no frame on for 2 minutes, however
    # busy the other direction; picows only pings an idle inbound side, so a
    # live tape never triggers it.
    keepalive_seconds: ClassVar[float | None] = 60.0

    def __init__(
        self,
        symbols: Sequence[str] = (),
        venue: str | None = None,
        *,
        all_markets: bool = False,
        dexes: Sequence[str] = (),
        http: HttpClient | None = None,
    ) -> None:
        super().__init__(symbols, venue, all_markets=all_markets, dexes=dexes)
        self._http = http
        self._ids: dict[str, int] = {}
        self._symbols: dict[int, str] = {}

    async def discover(self) -> None:
        scraper = LighterScraper(self._http)
        try:
            payload = await scraper.http.get_json(f"{scraper.base_url}/api/v1/orderBooks")
        finally:
            if self._http is None:
                await scraper.aclose()
        perps = sorted(
            (int(m["market_id"]), m["symbol"])
            for m in payload.get("order_books") or []
            if m.get("market_type") == "perp" and m.get("status") == "active"
        )
        self._symbols = dict(perps)
        self._ids = {symbol: market_id for market_id, symbol in perps}
        self.markets = (
            tuple(symbol for _, symbol in perps)
            if self.all_markets
            else tuple(s for s in self.symbols if s in self._ids)
        )

    def subscribe_frames(self) -> Sequence[bytes]:
        return [
            json_frame({"type": "subscribe", "channel": f"trade/{self._ids[symbol]}"})
            for symbol in self.markets
            if symbol in self._ids
        ]

    def keepalive_frames(self) -> Sequence[bytes]:
        return [_PING]

    def parse(self, payload: bytes) -> Sequence[Trade]:
        message = json.loads(payload)
        if message.get("type") != "update/trade":
            return ()
        out: dict[str, Trade] = {}
        # A live liquidation comes in both lists, typed "liquidation" in each.
        rows = [(row, False) for row in message.get("trades") or []]
        rows += [(row, True) for row in message.get("liquidation_trades") or []]
        for row, listed in rows:
            symbol = self._symbols.get(row.get("market_id"))
            if symbol is None:
                continue
            trade_id = str(row["trade_id"])
            out[trade_id] = Trade(
                exchange=self.exchange,
                market_type=MarketType.PERP,
                symbol=symbol,
                trade_id=trade_id,
                price=Decimal(row["price"]),
                amount=Decimal(row["size"]),
                # The maker is the ask, so the taker bought.
                side=Side.BUY if row["is_maker_ask"] else Side.SELL,
                ts=datetime.fromtimestamp(row["timestamp"] / 1000, tz=timezone.utc),
                buyer=str(row["bid_account_id"]),
                seller=str(row["ask_account_id"]),
                liquidation=listed or row.get("type") == "liquidation",
            )
        return list(out.values())
