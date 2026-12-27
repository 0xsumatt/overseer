"""Links to one market on an exchange's own trading page: in Discord messages
and on the asset pages. funding.js keeps the same list for its table."""

from __future__ import annotations

from collections.abc import Callable

_TRADE_URLS: dict[str, Callable[[str], str]] = {
    "binance":     lambda s: f"https://www.binance.com/en/futures/{s.replace('/', '')}",
    "bybit":       lambda s: f"https://www.bybit.com/trade/usdt/{s.replace('/', '')}",
    "hyperliquid": lambda s: f"https://app.hyperliquid.xyz/trade/{s}",
    "lighter":     lambda s: f"https://app.lighter.xyz/trade/{s}",
    "extended":    lambda s: f"https://app.extended.exchange/trade/{s}",
    "rise":        lambda s: f"https://www.rise.trade/en/trade/{s.split('/')[0]}",
    "bullet":      lambda s: f"https://app.bullet.xyz/trade/{s}",
    "bulk":        lambda s: f"https://app.bulk.trade/trade/{s}",
    "qfex":        lambda s: f"https://www.qfex.com/trade/{s}",
    "phoenix":     lambda s: f"https://www.phoenix.trade/markets/{s}",
    "backpack":    lambda s: f"https://backpack.exchange/trade/{s.replace('_USDC_', '_USD_')}",
}


def trade_url(exchange: str, symbol: str) -> str | None:
    """The exchange's page for one symbol, or None for an exchange not listed
    above yet."""
    url = _TRADE_URLS.get(exchange)
    return url(symbol) if url else None
