from __future__ import annotations

from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any


class PositionReadError(ValueError):
    """A safe, user-facing account-read error; never contains credentials."""


def number(value: Any) -> Decimal:
    result = Decimal(str(value))
    if not result.is_finite():
        raise PositionReadError("Venue returned a non-finite account amount.")
    return result


# The shape an answer must have. What these raise is put into words by readable().

def mapping(value: Any) -> dict:
    if not isinstance(value, dict):
        raise TypeError("not an object")
    return value


def array(value: Any) -> list:
    if not isinstance(value, list):
        raise TypeError("not an array")
    return value


def text(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise TypeError("not a text")
    return value


def integer(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise TypeError("not a whole number")
    return value


@contextmanager
def readable(problem: str) -> Iterator[None]:
    """Report whatever reading a venue's answer raises as `problem`, unless it is
    already fit to show."""
    try:
        yield
    except PositionReadError:
        raise
    except Exception:
        raise PositionReadError(problem) from None


def owned_accounts(wallet: str, children: Iterable[tuple[str, Any]]) -> dict:
    """A wallet with its subaccounts, each (address, name), as resolve_accounts
    answers; ValueError where one is named twice or its name is no text."""
    accounts = [{"address": wallet, "name": "Main account"}]
    seen = {wallet}
    for address, name in children:
        if address in seen or not isinstance(name, str | None):
            raise ValueError
        seen.add(address)
        name = "".join(char for char in name or "" if ord(char) >= 32 and ord(char) != 127).strip()[:80]
        accounts.append({"address": address, "name": name or f"Subaccount {len(accounts)}"})
    return {"wallet": wallet, "accounts": accounts, "next_cursor": None}


@dataclass(frozen=True, slots=True)
class CurrencyAmount:
    currency: str
    amount: Decimal


@dataclass(frozen=True, slots=True)
class Position:
    symbol: str
    quantity: Decimal
    quote_currency: str
    settlement_currency: str
    collateral_currencies: tuple[str, ...]
    mark_price: Decimal | None = None
    entry_price: Decimal | None = None
    unrealized_pnl: Decimal | None = None
    scope: str = "main"
    pnl_currency: str | None = None


@dataclass(slots=True)
class PositionSnapshot:
    positions: list[Position] = field(default_factory=list)
    balances: list[CurrencyAmount] = field(default_factory=list)
    equity: list[CurrencyAmount] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class FundingEvent:
    event_id: str
    ts: datetime
    symbol: str
    amount: Decimal
    currency: str
    scope: str = "main"


@dataclass(slots=True)
class FundingPage:
    events: list[FundingEvent] = field(default_factory=list)
    cursor: dict[str, Any] | None = None
    complete: bool = True
    coverage_since: datetime | None = None
    coverage_note: str | None = None


_QUOTE_SUFFIXES = (
    "FDUSD", "USDT", "USDC", "TUSD", "BUSD", "DAI", "USD",
    "BTC", "ETH", "BNB", "EUR", "TRY", "GBP", "BRL",
)


def asset_id(registry, symbol: str) -> str:
    """Configured aliases first; preserve unknown contract units and namespaces' bases."""
    configured = registry.asset_for(symbol)
    if configured is not None:
        return configured
    market = symbol.split(":", 1)[-1]
    if "/" in market:
        base, quote = market.rsplit("/", 1)
        if base and quote:
            return base
    for quote in _QUOTE_SUFFIXES:
        suffix = f"-{quote}"
        if market.endswith(suffix) and len(market) > len(suffix):
            return market[:-len(suffix)]
    return market
