from __future__ import annotations

import asyncio
import re
import time
from datetime import datetime, timezone
from typing import Any

from core.positions import (
    CurrencyAmount, FundingEvent, FundingPage, Position, PositionReadError,
    PositionSnapshot, array, integer, mapping, number, owned_accounts, readable, text,
)
from data_collection.http import HttpClient

_INFO = "https://api.hyperliquid.xyz/info"
_METADATA_TTL = 1800
# What it counts against our address's 1,200 a minute, 20 for any other request.
_WEIGHTS = {"clearinghouseState": 2, "spotClearinghouseState": 2}


def _address(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"0x[0-9a-fA-F]{40}", value):
        raise PositionReadError("Hyperliquid requires a public 0x account address.")
    return value.lower()


class HyperliquidPositions:
    """Native and every HIP-3 DEX, using only read-only /info requests.

    Schemas: Hyperliquid API info-endpoint/{perpetuals,spot}. Monetary fields
    on HIP-3 are in the DEX collateral token, even legacy fields named usdc.
    Contract names and sizes are preserved; no multiplier is inferred.
    """

    def __init__(self, http: HttpClient) -> None:
        self.http = http
        self._metadata_at = 0.0
        self._tokens: dict[int, str] = {}
        self._scopes: dict[str, tuple[str, set[str]]] = {}
        self._metadata_lock = asyncio.Lock()
        self._portfolio_at = 0.0
        self._portfolio_collateral: tuple[str, ...] = ()

    async def _info(self, kind: str, **params: Any) -> Any:
        try:
            return await self.http.post_json(_INFO, json={"type": kind, **params}, weight=_WEIGHTS.get(kind, 20))
        except Exception:
            raise PositionReadError("Hyperliquid account read failed.") from None

    async def _metadata(self) -> None:
        async with self._metadata_lock:
            if self._scopes and time.monotonic() - self._metadata_at < _METADATA_TTL:
                return
            spot = mapping(await self._info("spotMeta"))
            tokens: dict[int, str] = {}
            for raw in array(spot["tokens"]):
                row = mapping(raw)
                index = integer(row["index"])
                if index in tokens:
                    raise PositionReadError("Hyperliquid returned duplicate token metadata.")
                tokens[index] = text(row["name"])
            scopes: dict[str, tuple[str, set[str]]] = {}
            # Every DEX in one answer. One with no market can hold no position.
            for raw in array(await self._info("allPerpMetas")):
                meta = mapping(raw)
                symbols = [text(mapping(row)["name"]) for row in array(meta["universe"])]
                if not symbols:
                    continue
                dexes = {symbol.split(":", 1)[0] if ":" in symbol else "" for symbol in symbols}
                if len(dexes) != 1 or dexes <= scopes.keys() or len(set(symbols)) != len(symbols):
                    raise PositionReadError("Hyperliquid returned inconsistent DEX metadata.")
                scopes[dexes.pop()] = (tokens[integer(meta["collateralToken"])], set(symbols))
            if "" not in scopes:
                raise PositionReadError("Hyperliquid did not return the full DEX universe.")
            self._tokens, self._scopes = tokens, scopes
            self._metadata_at = time.monotonic()

    async def _portfolio_tokens(self) -> tuple[str, ...]:
        if time.monotonic() - self._portfolio_at >= _METADATA_TTL:
            currencies = set()
            for raw in array(await self._info("allBorrowLendReserveStates")):
                row = array(raw)
                if len(row) != 2:
                    raise PositionReadError("Hyperliquid returned malformed collateral metadata.")
                if number(mapping(row[1])["ltv"]) > 0:
                    currencies.add(self._tokens[integer(row[0])])
            self._portfolio_collateral = tuple(sorted(currencies))
            self._portfolio_at = time.monotonic()
        return self._portfolio_collateral

    async def resolve_accounts(self, wallet: str, *, cursor: str | None = None) -> dict:
        wallet = _address(wallet)
        rows = await self._info("subAccounts", user=wallet)
        try:
            children = [mapping(row) for row in array([] if rows is None else rows)]
            if any(_address(row["master"]) != wallet for row in children):
                raise ValueError
            return owned_accounts(wallet, ((_address(row["subAccountUser"]), row.get("name")) for row in children))
        except (KeyError, TypeError, ValueError):
            raise PositionReadError("Hyperliquid returned an inconsistent owned subaccount list.") from None

    async def fetch_positions(self, address: str) -> PositionSnapshot:
        address = _address(address)
        with readable("Hyperliquid returned malformed or incomplete account data."):
            await self._metadata()
            mode = await self._info("userAbstraction", user=address)
            if mode not in {"unifiedAccount", "portfolioMargin", "disabled", "default", "dexAbstraction"}:
                raise PositionReadError("Hyperliquid returned an unknown account mode.")
            portfolio = await self._portfolio_tokens() if mode == "portfolioMargin" else ()
            snapshot = PositionSnapshot()
            for dex, (currency, symbols) in self._scopes.items():
                state = mapping(await self._info("clearinghouseState", user=address, dex=dex))
                rows = array(state["assetPositions"])
                # Per-DEX equity is not meaningful in unified/portfolio mode.
                account_value = number(mapping(state["marginSummary"])["accountValue"])
                if mode in {"disabled", "default"}:
                    snapshot.equity.append(CurrencyAmount(currency, account_value))
                seen = set()
                for raw in rows:
                    row = mapping(mapping(raw)["position"])
                    symbol = text(row["coin"])
                    if symbol not in symbols or symbol in seen:
                        raise PositionReadError("Hyperliquid returned an unknown or duplicate position.")
                    seen.add(symbol)
                    quantity = number(row["szi"])
                    if not quantity:
                        continue
                    value = number(row["positionValue"])
                    if value < 0:
                        raise PositionReadError("Hyperliquid returned a negative position value.")
                    snapshot.positions.append(Position(
                        symbol=symbol, quantity=quantity, quote_currency=currency,
                        settlement_currency=currency,
                        collateral_currencies=tuple(sorted({currency, *portfolio})),
                        mark_price=value / abs(quantity),
                        entry_price=number(row["entryPx"]) if row.get("entryPx") is not None else None,
                        unrealized_pnl=number(row["unrealizedPnl"]), scope=dex or "main",
                    ))
            spot = mapping(await self._info("spotClearinghouseState", user=address))
            seen_tokens = set()
            for raw in array(spot["balances"]):
                row = mapping(raw)
                index = integer(row["token"])
                if index in seen_tokens or text(row["coin"]) != self._tokens[index]:
                    raise PositionReadError("Hyperliquid returned inconsistent spot balances.")
                seen_tokens.add(index)
                amount = number(row["total"])
                if amount:
                    snapshot.balances.append(CurrencyAmount(self._tokens[index], amount))
            snapshot.notes.append("Spot/token holdings are separate from perpetual positions; explicit subaccounts must be tracked separately.")
            if mode not in {"disabled", "default"}:
                snapshot.notes.append("Shared-balance account mode: per-DEX equity is omitted to avoid double counting.")
            return snapshot

    async def fetch_funding(
        self, address: str, since: datetime, until: datetime, *,
        cursor: dict | None = None, token: str | None = None,
    ) -> FundingPage:
        address = _address(address)
        with readable("Hyperliquid returned malformed funding data or cursor."):
            await self._metadata()
            if cursor is None:
                start, end = (int(at.timestamp() * 1000) for at in (since, until))
                origin, previous = start, set()
            else:
                cursor = mapping(cursor)
                if cursor["version"] != 1 or cursor["address"] != address:
                    raise PositionReadError("Hyperliquid funding cursor is invalid.")
                start, end = integer(cursor["start"]), integer(cursor["end"])
                origin = integer(cursor["since"])
                previous = {text(value) for value in array(cursor["boundary_ids"])}
            if not 0 <= origin <= start <= end:
                raise PositionReadError("Hyperliquid funding date range is invalid.")
            # userFunding covers every DEX; the coin namespace identifies scope.
            rows = array(await self._info("userFunding", user=address, startTime=start, endTime=end))
            if rows:
                await self.http.admit(len(rows) / 20)       # one more for every 20 rows
            events: dict[str, FundingEvent] = {}
            boundary_ids: set[str] = set()
            last = start
            for raw in rows:
                row = mapping(raw)
                ts = integer(row["time"])
                if not start <= ts <= end or ts < last:
                    raise PositionReadError("Hyperliquid funding history is not ordered within its requested range.")
                if ts > last:
                    boundary_ids.clear()
                last = ts
                delta = mapping(row["delta"])
                if delta["type"] != "funding":
                    raise PositionReadError("Hyperliquid returned a non-funding ledger record.")
                symbol = text(delta["coin"])
                dex = symbol.split(":", 1)[0] if ":" in symbol else ""
                currency, symbols = self._scopes[dex]
                if symbol not in symbols:
                    raise PositionReadError("Hyperliquid funding market metadata is unavailable.")
                event_id = f"{text(row['hash'])}:{ts}:{symbol}"
                boundary_ids.add(event_id)
                event = FundingEvent(
                    event_id=event_id, ts=datetime.fromtimestamp(ts / 1000, timezone.utc),
                    symbol=symbol, amount=number(delta["usdc"]), currency=currency,
                    scope=dex or "main",
                )
                if event_id in events and events[event_id] != event:
                    raise PositionReadError("Hyperliquid returned inconsistent funding records.")
                if ts != start or event_id not in previous:
                    events[event_id] = event
            complete = len(rows) < 500
            continuation = None
            if not complete:
                # Inclusive timestamp pagination retains the boundary for ties.
                if cursor is not None and last == start and boundary_ids <= previous:
                    raise PositionReadError("Hyperliquid funding pagination did not advance.")
                continuation = {
                    "version": 1, "address": address, "since": origin, "end": end,
                    "start": last, "boundary_ids": sorted(boundary_ids | (previous if last == start else set())),
                }
            return FundingPage(
                events=list(events.values()), cursor=continuation, complete=complete,
                coverage_since=datetime.fromtimestamp(origin / 1000, timezone.utc) if complete else None,
                coverage_note="Settled userFunding ledger across native and HIP-3 DEXs; historical availability is limited to what the venue API returns."
                if complete else "Funding history pagination is still in progress.",
            )
