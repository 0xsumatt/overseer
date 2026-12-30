"""Which of the exchanges' markets are one asset (core/market_match.py)."""
from __future__ import annotations

from core.market_match import Market, match_markets
from core.symbols import SymbolRegistry

REGISTRY = SymbolRegistry.from_config({"assets": {
    "BRENT": {"hyperliquid_xyz": "xyz:BRENTOIL", "lighter": "BRENTOIL"},
    "PUMP": {"hyperliquid": "PUMP"},
}})


def matched(*markets: tuple[str, str, str, float, float], **other_names: list[str]) -> dict[str, list[str]]:
    """asset -> its markets, from (exchange, symbol, name there, price, 24h volume)."""
    found = match_markets(REGISTRY, other_names, (Market(*market) for market in markets))
    return {asset: [f"{market.exchange} {market.symbol}" for market in markets] for asset, markets in found.items()}


def test_one_name_at_two_prices_is_two_assets_the_busier_keeping_the_name() -> None:
    assert matched(
        ("extended", "QNT-USD", "QNT", 41.0, 3e6), ("qfex", "QNT-USD", "QNT", 41.2, 1e6),       # a stock
        ("binance", "QNT/USDT", "QNT", 75.0, 9e6), ("bybit", "QNT/USDT", "QNT", 71.0, 2e6),     # a coin, 5% apart
        ("bulk", "DEAD-USD", "DEAD", 0.0, 5e6),                                                 # no price, no asset
    ) == {
        "QNT": ["binance QNT/USDT", "bybit QNT/USDT"],
        "QNT (extended)": ["extended QNT-USD", "qfex QNT-USD"],
    }


def test_a_market_for_a_thousand_of_a_coin_is_that_coin_and_kas_is_only_kas() -> None:
    assert matched(
        ("binance", "1000PEPE/USDT", "1000PEPE", 0.0091, 9e6), ("hyperliquid", "kPEPE", "kPEPE", 0.00911, 8e6),
        ("extended", "PEPE-USD", "PEPE", 0.0000091, 1e6),
        ("bybit", "SHIB1000/USDT", "SHIB1000", 0.012, 5e6), ("binance", "1000SHIB/USDT", "1000SHIB", 0.012, 4e6),
        ("binance", "1MBABYDOGE/USDT", "1MBABYDOGE", 0.0011, 3e6), ("bybit", "BABYDOGE", "10000BABYDOGE", 0.000011, 2e6),
        ("binance", "KAS/USDT", "KAS", 0.05, 3e6), ("bybit", "AS/USDT", "AS", 5.0, 2e6),
        ("binance", "4/USDT", "4", 0.02, 1e6),
    ) == {
        "PEPE": ["binance 1000PEPE/USDT", "extended PEPE-USD", "hyperliquid kPEPE"],
        "SHIB": ["bybit SHIB1000/USDT", "binance 1000SHIB/USDT"],
        "BABYDOGE": ["binance 1MBABYDOGE/USDT", "bybit BABYDOGE"],
        "KAS": ["binance KAS/USDT"], "AS": ["bybit AS/USDT"], "4": ["binance 4/USDT"],
    }


def test_a_tracked_asset_takes_in_markets_by_every_name_it_goes_by() -> None:
    assert matched(
        # Its own markets are its own whatever they say, and set the price for the rest.
        ("hyperliquid", "xyz:BRENTOIL", "BRENTOIL", 61.0, 5e6), ("lighter", "BRENTOIL", "BRENTOIL", 75.0, 1e6),
        ("rise", "BRENTOIL/USDC", "BRENTOIL", 61.4, 2e6),       # named as on Hyperliquid
        ("bybit", "BZ/USDT", "BZ", 61.1, 9e6),                  # listed as one of its names
        ("backpack", "BZ_USDC_PERP", "BZ", 0.4, 7e6),           # but this is something else
        ("phoenix", "PUMP", "PUMP", 0.9, 4e6), ("hyperliquid", "PUMP", "PUMP", 0.003, 1e6),
        BRENT=["BZ"],
    ) == {
        "BRENT": ["hyperliquid xyz:BRENTOIL", "lighter BRENTOIL", "bybit BZ/USDT", "rise BRENTOIL/USDC"],
        "BRENT (backpack)": ["backpack BZ_USDC_PERP"],
        "PUMP": ["hyperliquid PUMP"], "PUMP (phoenix)": ["phoenix PUMP"],
    }


def test_a_market_listed_by_its_symbol_is_taken_at_its_word() -> None:
    assert matched(
        ("hyperliquid", "xyz:TENCENT", "TENCENT", 78.0, 5e6), ("binance", "HK0700/USDT", "HK0700", 610.0, 9e6),    # in HKD
        ("bybit", "ON/USDT", "ON", 52.0, 4e6), ("extended", "ONSEMI-USD", "ONSEMI", 52.1, 1e6),
        ("binance", "ON/USDT", "ON", 0.11, 8e6),                # the coin of that name
        ("bybit", "COINSTOCK/USDT", "COINSTOCK", 280.0, 3e6), ("binance", "COIN/USDT", "COIN", 281.0, 2e6),
        ("bybit", "STOCK/USDT", "STOCK", 0.2, 1e6),
        TENCENT=["binance:HK0700/USDT"], ONSEMI=["bybit:ON/USDT"],
    ) == {
        "TENCENT": ["hyperliquid xyz:TENCENT", "binance HK0700/USDT"],
        "ONSEMI": ["extended ONSEMI-USD", "bybit ON/USDT"], "ON": ["binance ON/USDT"],
        "COIN": ["bybit COINSTOCK/USDT", "binance COIN/USDT"], "STOCK": ["bybit STOCK/USDT"],
    }
