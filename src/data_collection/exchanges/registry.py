from __future__ import annotations

from data_collection.base import BaseExchangeScraper
from data_collection.exchanges.binance_ws import BinanceFuturesTradesStream
from data_collection.exchanges.bybit_ws import BybitPerpTradesStream
from data_collection.exchanges.hyperliquid_ws import HyperliquidTradesStream
from data_collection.exchanges.lighter_ws import LighterTradesStream
from data_collection.exchanges.liquidations_ws import (
    BinanceLiquidationStream,
    BulkLiquidationStream,
    BybitLiquidationStream,
)
from data_collection.streams import BaseExchangeStream
from data_collection.exchanges.binance import BinanceFuturesScraper, BinanceSpotScraper
from data_collection.exchanges.bulk import BulkScraper
from data_collection.exchanges.bullet import BulletScraper
from data_collection.exchanges.bybit import BybitPerpScraper, BybitSpotScraper
from data_collection.exchanges.extended import ExtendedScraper
from data_collection.exchanges.hyperliquid import (
    HyperliquidIoScraper,
    HyperliquidScraper,
    HyperliquidXyzScraper,
)
from data_collection.exchanges.lighter import LighterScraper
from data_collection.exchanges.phoenix import PhoenixScraper
from data_collection.exchanges.qfex import QfexScraper
from data_collection.exchanges.risex import RiseScraper

REGISTRY: dict[str, type[BaseExchangeScraper]] = {
    "binance_spot": BinanceSpotScraper,
    "binance_perp": BinanceFuturesScraper,
    "bybit_spot": BybitSpotScraper,
    "bybit_perp": BybitPerpScraper,
    "hyperliquid": HyperliquidScraper,
    "hyperliquid_xyz": HyperliquidXyzScraper,
    "hyperliquid_io": HyperliquidIoScraper,
    "lighter": LighterScraper,
    "extended": ExtendedScraper,
    "bulk": BulkScraper,          
    "rise": RiseScraper,          
    "bullet": BulletScraper,      
    "qfex": QfexScraper,
    "phoenix": PhoenixScraper,
}

STREAM_REGISTRY: dict[str, type[BaseExchangeStream]] = {
    "hyperliquid": HyperliquidTradesStream,
    "bybit_perp": BybitPerpTradesStream,
    "binance_perp": BinanceFuturesTradesStream,
    "lighter": LighterTradesStream,
}

# Venues with a liquidation stream of their own (`liquidation_usd` in
# symbols.toml). Lighter's liquidations come in its trade stream instead
# (`reports_liquidations`). Hyperliquid publishes none (its nodes' fill output
# would be the source), and RISEx and QFEX document none.
LIQUIDATION_STREAM_REGISTRY: dict[str, type[BaseExchangeStream]] = {
    "binance_perp": BinanceLiquidationStream,
    "bybit_perp": BybitLiquidationStream,
    "bulk": BulkLiquidationStream,
}