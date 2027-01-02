from __future__ import annotations

import base64
import json
import zlib
from collections.abc import Collection, Mapping, Sequence
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, ClassVar

from core.enums import Exchange, MarketType, QuoteCurrency, Side, Timeframe
from core.models import FundingRate, Listing, LiquiditySnapshot, OHLCV, TopOfBook, WalletFill
from data_collection.base import BaseExchangeScraper, Capability
from data_collection.ws import json_frame, read_socket


class HyperliquidScraper(BaseExchangeScraper):
    exchange: ClassVar[Exchange] = Exchange.HYPERLIQUID
    base_url: ClassVar[str] = "https://api.hyperliquid.xyz"
    WS_URL: ClassVar[str] = "wss://api.hyperliquid.xyz/ws"
    market_type: ClassVar[MarketType] = MarketType.PERP
    quote_currency: ClassVar[QuoteCurrency] = QuoteCurrency.USDC
    rate_limit: ClassVar[tuple[int, int]] = (1200, 60)
    # HIP-3 dex whose perps this venue id lists; "" is the native perp dex.
    dex: ClassVar[str] = ""
    # userFillsByTime returns at most 2000 fills a call, and only an account's
    # 10000 most recent are available at all: five pages is everything there is.
    FILL_PAGES: ClassVar[int] = 5

    async def _info(self, kind: str, *, dex: str = "", weight: float = 1.0, **params: Any) -> Any:
        """A public /info request; the native dex goes unnamed."""
        if dex:
            params["dex"] = dex
        return await self.http.post_json(
            f"{self.base_url}/info", json={"type": kind, **params}, weight=weight)

    @staticmethod
    def _dex_for_symbol(symbol: str) -> str:
        return symbol.split(":", 1)[0] if ":" in symbol else ""

    @classmethod
    def market_type_for(cls, symbol: str) -> MarketType:
        return MarketType.SPOT if "/" in symbol or symbol.startswith("@") else MarketType.PERP

    async def fetch_bbo(self, symbol: str) -> TopOfBook:
        payload = await self._info("l2Book", coin=symbol)
        # Best first.
        bids, asks = ([(level["px"], level["sz"]) for level in (side or [])[:1]]
                      for side in payload.get("levels", ([], [])))
        return self._top_of_book(symbol, bids, asks)

    async def fetch_ohlcv(
        self, symbol: str, interval: Timeframe, since: datetime
    ) -> Sequence[OHLCV]:
        candles = await self._info("candleSnapshot", req={
            "coin": symbol,
            "interval": interval.value,
            "startTime": self._to_ms(since),
            "endTime": self._to_ms(datetime.now(timezone.utc)),
        })
        return [
            self._bar(c["s"], interval, self._from_ms(c["t"]), c["o"], c["h"], c["l"], c["c"], c["v"])
            for c in candles
        ]

    @classmethod
    def is_account_ref(cls, ref: object) -> bool:
        return (
            isinstance(ref, str) and ref.startswith("0x") and len(ref) == 42
            and all(c in "0123456789abcdefABCDEF" for c in ref[2:])
        )

    async def fetch_wallet_fills(self, account: str, since: datetime) -> Sequence[WalletFill]:
        """Every fill since `since` that Hyperliquid still serves, oldest first.
        Pages resume at the last fill's own millisecond, so a page boundary
        inside one millisecond repeats fills rather than skipping them."""
        out: list[WalletFill] = []
        start = self._to_ms(since)
        for _ in range(self.FILL_PAGES):
            # Hyperliquid weighs this 20, plus 1 per 20 fills returned (120 for
            # a full page); 60 is all the client's bucket admits at once.
            fills = await self._info("userFillsByTime", user=account, startTime=start, weight=60)
            out.extend(
                WalletFill(
                    exchange=self.exchange,
                    market_type=self.market_type_for(f["coin"]),
                    symbol=f["coin"],
                    trade_id=str(f["tid"]),
                    wallet=account.lower(),
                    side=Side.BUY if f["side"] == "B" else Side.SELL,
                    maker=not f["crossed"],
                    price=self._dec(f["px"]),
                    amount=self._dec(f["sz"]),
                    ts=self._from_ms(f["time"]),
                )
                for f in fills
            )
            if len(fills) < 2000:
                break
            start = fills[-1]["time"]
        return out

    async def fetch_funding(self, symbol: str, since: datetime) -> Sequence[FundingRate]:
        rows = await self._info("fundingHistory", coin=symbol, startTime=self._to_ms(since))
        return [self._funding(r["coin"], self._from_ms(r["time"]), r["fundingRate"], 1) for r in rows]

    async def _readings(self, dex: str, wanted: Collection[str] | None = None) -> list[LiquiditySnapshot]:
        """A dex's perps now: the `wanted` ones, or every one listed."""
        now = datetime.now(timezone.utc)
        next_funding = now.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
        out: list[LiquiditySnapshot] = []
        meta, contexts = await self._info("metaAndAssetCtxs", dex=dex)
        for asset, ctx in zip(meta["universe"], contexts):
            name = asset["name"]
            if asset.get("isDelisted") if wanted is None else name not in wanted:
                continue
            with self._if_readable(name):
                out.append(self._snapshot(
                    name, now,
                    open_interest=ctx["openInterest"], volume=ctx["dayNtlVlm"],
                    mark=ctx.get("markPx") or ctx.get("oraclePx"), index=self._dec(ctx["oraclePx"]),
                    rate=ctx.get("funding"), hours=1, next_funding=next_funding,
                    premium=ctx.get("premium"),
                ))
        return out

    async def fetch_liquidity(
        self, symbols: Sequence[str]
    ) -> Sequence[LiquiditySnapshot]:
        symbols_by_dex: dict[str, set[str]] = {}
        for symbol in symbols:
            symbols_by_dex.setdefault(self._dex_for_symbol(symbol), set()).add(symbol)
        return [reading for dex, wanted in symbols_by_dex.items()
                for reading in await self._readings(dex, wanted)]

    async def fetch_liquidity_all(self) -> Sequence[LiquiditySnapshot]:
        return await self._readings(self.dex)

    async def fetch_rules(self) -> Mapping[str, Any]:
        """Each market's `meta` entry. '' holds the dex's margin tables, which
        those refer to, with the native dex's fee schedule or a HIP-3 deployer's
        own terms: its open-interest caps, funding multipliers and accounts."""
        meta = await self._info("meta", dex=self.dex)
        rules = {asset["name"]: asset for asset in meta.pop("universe")}
        if self.dex:
            meta["deployer"] = next(dex for dex in await self._info("perpDexs") if dex and dex["name"] == self.dex)
        else:
            meta["fees"] = (await self._info("userFees", user=f"0x{0:040x}"))["feeSchedule"]
        return {**rules, "": meta}

    async def fetch_venue_volume(self) -> dict:
        """The perps of every dex come in one message of the `pac` feed. Over REST each dex
        is a request of weight 20, too much to spend every hour beside the candles."""
        perps: list[Decimal] = []

        def take(message: dict) -> bool:
            if message.get("channel") == "pac":
                # [dex, its markets' contexts] pairs, as base64 of a raw DEFLATE stream.
                dexes = json.loads(zlib.decompress(base64.b64decode(message["data"]), wbits=-15))
                perps.extend(self._dec(c["dayNtlVlm"]) for _, contexts in dexes for c in contexts)
            return bool(perps)

        await read_socket(
            self.WS_URL, [json_frame({"method": "subscribe", "subscription": {"type": "pac"}})], take, timeout=20)
        if not perps:
            raise RuntimeError("hyperliquid sent no perp volumes")
        _, spot = await self._info("spotMetaAndAssetCtxs", weight=20)
        return {"spot": sum(self._dec(c["dayNtlVlm"]) for c in spot) or None, "perp": sum(perps)}

    async def listed(self, dex: str, *, weight: float = 1.0) -> list[str]:
        """The names of a dex's listed perps."""
        # `meta` (weight 20) carries the universe without the per-asset
        # contexts; delisted assets stay in it flagged `isDelisted`.
        meta = await self._info("meta", dex=dex, weight=weight)
        return [asset["name"] for asset in meta["universe"] if not asset.get("isDelisted")]

    async def fetch_markets(self) -> Sequence[Listing]:
        return [Listing(symbol=name, base=name.split(":", 1)[-1].upper())
                for name in await self.listed(self.dex)]


class HyperliquidXyzScraper(HyperliquidScraper):
    """HIP-3 market adapter; deployer volume is included by the parent venue."""

    dex: ClassVar[str] = "xyz"
    capabilities: ClassVar[frozenset[Capability]] = frozenset(Capability) - {Capability.VENUE_VOLUME}


class HyperliquidIoScraper(HyperliquidXyzScraper):
    """The same for Entropy's markets."""

    dex: ClassVar[str] = "io"
