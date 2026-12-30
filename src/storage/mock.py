from __future__ import annotations

import hashlib
import math
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

from werkzeug.security import generate_password_hash

from core.execution_fees import execution_listings
from core.symbols import SymbolRegistry

Row = dict[str, Any]
UTC = timezone.utc

MOCK_EMAIL = "mock@overseer.local"
MOCK_PASSWORD = "mock"

_BASES = {"BTC": 102_500.0, "ETH": 3_260.0, "SOL": 219.0, "AAVE": 312.0, "HYPE": 44.0,
          "XRP": 3.1, "DOGE": 0.42, "LINK": 26.5, "AVAX": 55.0}

# Wide-universe rows exercise raw unconfigured listings and the curated
# traditional-asset taxonomy without requiring a database.
_WIDE_FUNDING = [
    # (exchange, symbol, interval_h, apr_pct, oi_notional)
    ("hyperliquid", "FARTCOIN", 1,  212.4,  8_400_000),
    ("lighter",     "FARTCOIN", 1,  148.9,  2_100_000),
    ("hyperliquid", "PUMP",     1, -164.2,  5_900_000),
    ("extended",    "PUMP-USD", 1,  -31.0,    740_000),
    ("lighter",     "WIF",      1,   96.3,  3_300_000),
    ("bybit",       "WIF/USDT", 8,   41.7, 12_800_000),
    ("hyperliquid", "NEWLISTING", 1, 305.8,   410_000),
    ("binance", "XAU/USDT", 4, 6.2, 82_000_000),
    ("hyperliquid", "xyz:GOLD", 1, 5.7, 41_000_000),
    ("bybit", "XAU/USDT", 4, 6.8, 38_000_000),
    ("lighter", "XAU", 1, 5.4, 21_000_000),
    ("extended", "XAU-USD", 1, 7.1, 11_000_000),
    ("rise", "XAU/USDC", 1, 6.4, 8_000_000),
    ("bullet", "GOLD-USD", 1, 5.9, 6_000_000),
    ("binance", "XAG/USDT", 4, 8.3, 31_000_000),
    ("hyperliquid", "xyz:SILVER", 1, 7.4, 13_000_000),
    ("bybit", "XAG/USDT", 4, 9.1, 15_000_000),
    ("lighter", "XAG", 1, 7.8, 9_000_000),
    ("extended", "XAG-USD", 1, 8.7, 5_000_000),
    ("rise", "XAG/USDC", 1, 8.0, 4_000_000),
    ("bullet", "SILVER-USD", 1, 7.6, 3_000_000),
    ("hyperliquid", "xyz:CL", 1, 11.8, 19_000_000),
    ("bybit", "CL/USDT", 4, 10.2, 12_000_000),
    ("lighter", "WTI", 1, 9.9, 8_000_000),
    ("extended", "WTI-USD", 1, 12.4, 7_000_000),
    ("rise", "CL/USDC", 1, 10.7, 5_000_000),
    ("bullet", "WTIOIL-USD", 1, 11.1, 4_000_000),
    ("hyperliquid", "xyz:BRENTOIL", 1, 9.8, 11_000_000),
    ("bybit", "BZ/USDT", 4, 9.2, 7_000_000),
    ("lighter", "BRENTOIL", 1, 8.9, 5_000_000),
    ("extended", "XBR-USD", 1, 10.5, 6_000_000),
    ("rise", "BZ/USDC", 1, 9.5, 3_000_000),
    ("hyperliquid", "xyz:SP500", 1, 4.3, 27_000_000),
    ("lighter", "US500", 1, 4.7, 18_000_000),
    ("extended", "SPX500m-USD", 1, 5.1, 14_000_000),
    ("bullet", "US500-USD", 1, 4.5, 9_000_000),
    ("extended", "TECH100m-USD", 1, 6.4, 16_000_000),
    ("binance", "NVDA/USDT", 4, 7.5, 25_000_000),
    ("hyperliquid", "xyz:NVDA", 1, 6.9, 21_000_000),
    ("bybit", "NVDA/USDT", 4, 8.1, 17_000_000),
    ("lighter", "NVDA", 1, 7.2, 14_000_000),
    ("extended", "NVDA_24_5-USD", 1, 7.8, 10_000_000),
    ("rise", "NVDA/USDC", 1, 7.0, 5_000_000),
    ("bullet", "NVDA-USD", 1, 98.5, 20_000),
    ("binance", "AMD/USDT", 4, 8.7, 16_000_000),
    ("hyperliquid", "xyz:AMD", 1, 8.0, 13_000_000),
    ("bybit", "AMDSTOCK/USDT", 4, 9.2, 9_000_000),
    ("lighter", "AMD", 1, 8.4, 8_000_000),
    ("extended", "AMD_24_5-USD", 1, 8.9, 6_000_000),
    ("binance", "META/USDT", 4, 5.9, 18_000_000),
    ("hyperliquid", "xyz:META", 1, 5.3, 15_000_000),
    ("bybit", "META/USDT", 4, 6.5, 11_000_000),
    ("lighter", "META", 1, 5.7, 9_000_000),
    ("extended", "META_24_5-USD", 1, 6.1, 7_000_000),
    ("binance", "GOOGL/USDT", 4, 4.8, 17_000_000),
    ("hyperliquid", "xyz:GOOGL", 1, 4.2, 14_000_000),
    ("bybit", "GOOGL/USDT", 4, 5.4, 10_000_000),
    ("lighter", "GOOGL", 1, 4.6, 8_000_000),
    ("extended", "GOOGL-USD", 1, 5.0, 7_000_000),
    ("binance", "MSFT/USDT", 4, 4.1, 19_000_000),
    ("hyperliquid", "xyz:MSFT", 1, 3.7, 16_000_000),
    ("bybit", "MSFT/USDT", 4, 4.6, 12_000_000),
    ("lighter", "MSFT", 1, 4.0, 9_000_000),
    ("extended", "MSFT_24_5-USD", 1, 4.4, 8_000_000),
    ("binance", "AAPL/USDT", 4, 3.6, 21_000_000),
    ("hyperliquid", "xyz:AAPL", 1, 3.1, 18_000_000),
    ("bybit", "AAPL/USDT", 4, 4.0, 13_000_000),
    ("lighter", "AAPL", 1, 3.4, 10_000_000),
    ("extended", "AAPL_24_5-USD", 1, 3.8, 8_000_000),
    ("binance", "MSTR/USDT", 8, 31.1, 86_000_000),
    ("hyperliquid", "xyz:MSTR", 1, 29.7, 42_000_000),
    ("bybit", "MSTR/USDT", 8, 13.0, 20_000_000),
    ("lighter", "MSTR", 1, 33.3, 2_100_000),
    ("extended", "MSTR_24_5-USD", 1, 56.9, 390_000),
    ("rise", "MSTR/USDC", 1, 0.0, 520_000),
    ("binance", "MU/USDT", 8, 0.0, 143_000_000),
    ("hyperliquid", "xyz:MU", 1, 5.5, 94_000_000),
    ("bybit", "MU/USDT", 8, 0.0, 23_000_000),
    ("lighter", "MU", 1, 17.5, 1_400_000),
    ("extended", "MU_24_5-USD", 1, 7.9, 420_000),
    ("rise", "MU/USDC", 1, 4.5, 1_000_000),
    ("bullet", "MU-USD", 1, 77.6, 60_000),
    ("binance", "CRCL/USDT", 8, 48.7, 113_000_000),
    ("hyperliquid", "xyz:CRCL", 1, 19.0, 67_000_000),
    ("bybit", "CRCL/USDT", 8, 36.5, 13_000_000),
    ("lighter", "CRCL", 1, 54.3, 4_400_000),
    ("extended", "CRCL_24_5-USD", 1, 49.1, 170_000),
    ("rise", "CRCL/USDC", 1, 0.0, 460_000),
    ("binance", "NFLX/USDT", 4, 6.3, 9_000_000),
    ("hyperliquid", "xyz:NFLX", 1, 5.8, 6_500_000),
    ("binance", "NET/USDT", 4, 7.1, 4_200_000),
    ("hyperliquid", "xyz:NET", 1, 6.6, 3_100_000),
    ("rise", "NET/USDC", 1, 5.9, 600_000),
    ("binance", "APP/USDT", 4, 9.4, 5_600_000),
    ("hyperliquid", "xyz:APP", 1, 8.8, 3_900_000),
    ("extended", "APP_24_5-USD", 1, 9.9, 200_000),
    ("binance", "ACN/USDT", 4, 4.4, 1_900_000),
    ("hyperliquid", "xyz:ACN", 1, 4.0, 1_200_000),
    ("binance", "COHR/USDT", 4, 8.2, 2_400_000),
    ("hyperliquid", "xyz:COHR", 1, 7.7, 1_600_000),
    ("bybit", "RBLX/USDT", 4, 6.9, 2_100_000),
    ("hyperliquid", "xyz:RBLX", 1, 6.2, 1_400_000),
    ("binance", "EWY/USDT", 4, 5.2, 3_300_000),
    ("hyperliquid", "xyz:EWY", 1, 4.9, 2_800_000),
    ("rise", "EWY/USDC", 1, 4.6, 700_000),
    ("binance", "TQQQ/USDT", 4, -258.9, 4_800_000),
    ("hyperliquid", "xyz:TQQQ", 1, -347.1, 3_600_000),
    ("rise", "TQQQ/USDC", 1, -326.3, 500_000),
    ("binance", "KORU/USDT", 8, 11.6, 66_700_000),
    ("hyperliquid", "xyz:KORU", 1, 10.9, 13_700_000),
    ("bybit", "KORU/USDT", 8, 10.2, 8_200_000),
    ("hyperliquid", "xyz:SMSN", 1, 5.5, 80_500_000),
    ("binance", "SAMSUNG/USDT", 4, 0.4, 62_600_000),
    ("lighter", "SAMSUNGUSD", 1, 3.5, 1_900_000),
    ("binance", "NATGAS/USDT", 4, 0.6, 18_800_000),
    ("hyperliquid", "xyz:NATGAS", 1, -6.3, 13_100_000),
    ("qfex", "NATGAS-USD", 1, -11.8, 2_000_000),
    # QFEX charges no interest component, so its rates sit near zero.
    ("qfex", "GOLD-USD", 1, 8.8, 6_100_000),
    ("qfex", "SILVER-USD", 1, 2.1, 3_500_000),
    ("qfex", "CL-USD", 1, 1.4, 2_700_000),
    ("qfex", "BRENT-USD", 1, 0.9, 13_200_000),
    ("qfex", "US500-USD", 1, -0.6, 6_100_000),
    ("qfex", "US100-USD", 1, 1.8, 8_400_000),
    ("qfex", "NVDA-USD", 1, 3.2, 1_800_000),
    ("qfex", "AMD-USD", 1, -1.1, 2_000_000),
    ("qfex", "META-USD", 1, 0.7, 1_800_000),
    ("qfex", "GOOGL-USD", 1, 1.5, 3_900_000),
    ("qfex", "MSFT-USD", 1, -0.4, 1_500_000),
    ("qfex", "AAPL-USD", 1, -2.6, 3_900_000),
    ("qfex", "MSTR-USD", 1, -0.9, 2_300_000),
    ("qfex", "MU-USD", 1, 6.1, 6_500_000),
    ("qfex", "CRCL-USD", 1, 1.7, 1_800_000),
    ("qfex", "NFLX-USD", 1, 0.8, 1_200_000),
    ("qfex", "NET-USD", 1, 1.1, 700_000),
    ("qfex", "APP-USD", 1, 1.4, 600_000),
    ("qfex", "ACN-USD", 1, -0.3, 400_000),
    ("qfex", "COHR-USD", 1, 0.6, 300_000),
    ("qfex", "RBLX-USD", 1, 0.9, 500_000),
    # Phoenix charges half the crypto interest rate on equities and commodities.
    ("phoenix", "GOLD", 1, 5.6, 70_000),
    ("phoenix", "SILVER", 1, 5.5, 120_000),
    ("phoenix", "WTIOIL", 1, 7.9, 40_000),
    ("phoenix", "NVDA", 1, 31.6, 70_000),
    ("phoenix", "AMD", 1, 9.8, 50_000),
    ("phoenix", "META", 1, 6.4, 180_000),
    ("phoenix", "GOOGL", 1, 5.5, 300_000),
    ("phoenix", "MSFT", 1, 5.5, 90_000),
    ("phoenix", "AAPL", 1, 5.5, 130_000),
    ("phoenix", "MSTR", 1, 14.2, 90_000),
    ("phoenix", "MU", 1, 22.0, 400_000),
    ("phoenix", "CRCL", 1, 18.5, 100_000),
    ("phoenix", "NFLX", 1, 5.5, 60_000),
    ("phoenix", "NET", 1, 6.0, 40_000),
    ("phoenix", "EWY", 1, 5.5, 50_000),
    # Backpack charges no interest on stocks, so inside ±0.05% they pay nothing.
    ("backpack", "NVDA.US_USDC_PERP", 1, 0.0, 195_000),
    ("backpack", "AMD.US_USDC_PERP", 1, 0.0, 86_000),
    ("backpack", "META.US_USDC_PERP", 1, 0.0, 298_000),
    ("backpack", "GOOGL.US_USDC_PERP", 1, 0.0, 409_000),
    ("backpack", "AAPL.US_USDC_PERP", 1, 0.0, 92_000),
    ("backpack", "MU.US_USDC_PERP", 1, 0.0, 147_000),
    ("backpack", "CRCL.US_USDC_PERP", 1, 0.0, 219_000),
]

# Two addresses share a label, so pages must show them as one wallet.
MOCK_WALLETS = [
    {"venue": "hyperliquid", "address": "0xecb63caa47c7c4e77f60f1ce858cf28dc2b82b00", "label": "Wintermute"},
    {"venue": "hyperliquid", "address": "0x6355f7cf36b24044cd5b089a845113327d0ee58e", "label": "Flow Traders"},
    {"venue": "hyperliquid", "address": "0x0c4926daf1250b8da7b9fc339f304d923b94d346", "label": "Flow Traders"},
    {"venue": "lighter", "address": "281474976710654", "label": "LLP"},
]
_MOCK_VENUE = {w["address"]: w["venue"] for w in MOCK_WALLETS}
# Markets each venue's tracked wallets trade in the mock.
_MOCK_WALLET_MARKETS = {
    "hyperliquid": ("BTC", "ETH", "SOL", "HYPE", "xyz:NVDA"),
    "lighter": ("BTC", "ETH", "XAU"),
}
# Untracked counterparties for the large-trade feed.
_MOCK_HL_ACCOUNTS = [
    "0x5b5d51203a0f9079f8aeb098a6523a13f298c060", "0x7fdafde5cfb5465924316eced2d3715494c517d1",
    "0x2ea18c23f72a4b6172c55b411823cdc5bfa39ad6", "0x8cc94dc843e1ea7a19805e0cca43001123512b6a",
]
_MOCK_LIGHTER_ACCOUNTS = ["48213", "102944", "7731", "281474976710654"]
# Owners accounts:lighter would have looked up: 102944 shares a Hyperliquid
# counterparty's address, 7731 is not looked up yet, and LLP, a pool, reports
# the zero address.
_MOCK_LIGHTER_OWNERS = {
    "48213": "0x3f5ce5fbfe3e9af3971dd833d26ba9b5c936f0be",
    "102944": "0x8cc94dc843e1ea7a19805e0cca43001123512b6a",
    "281474976710654": "0x0000000000000000000000000000000000000000",
}


def _mock_owner(exchange: str, account: str) -> str | None:
    return _MOCK_LIGHTER_OWNERS.get(account) if exchange == "lighter" else None


def _side_totals(rows: list[Row]) -> list[Row]:
    """Per side, the count and notional the SQL GROUP BY side returns."""
    totals: dict[str, Row] = {}
    for r in rows:
        side = totals.setdefault(r["side"], {"side": r["side"], "count": 0, "notional": Decimal(0)})
        side["count"] += 1
        side["notional"] += r["notional"]
    return list(totals.values())


# (exchange, symbol, base price) for mock large trades; xyz: symbols are HIP-3 TradeXYZ.
_LARGE_TRADE_MARKETS = [
    ("hyperliquid", "BTC", _BASES["BTC"]), ("hyperliquid", "ETH", _BASES["ETH"]),
    ("hyperliquid", "SOL", _BASES["SOL"]), ("hyperliquid", "HYPE", _BASES["HYPE"]),
    ("hyperliquid", "xyz:NVDA", 154.0), ("hyperliquid", "xyz:GOLD", 3_870.0),
    ("hyperliquid", "kPEPE", 0.0182),
    ("lighter", "BTC", _BASES["BTC"]), ("lighter", "ETH", _BASES["ETH"]), ("lighter", "XAU", 3_870.0),
]
# Per tracked label: fills an hour, average fill notional and the usual share
# of filled notional that takes liquidity, near what the live wallets showed
# (Wintermute mostly makes, Flow Traders' addresses take, LLP only makes).
_MOCK_PROFILE = {
    "Wintermute": (3_600, 1_900.0, 0.18),
    "Flow Traders": (60, 800.0, 0.96),
    "LLP": (3_500, 2_050.0, 0.01),
}
_MOCK_LABEL = {w["address"]: w["label"] for w in MOCK_WALLETS}
# Wintermute takes far more over the last hour, so the page shows a shift.
_MOCK_SHIFTED = ("Wintermute", 0.45)
_MOCK_FILL_PRICES = {symbol: base for _, symbol, base in _LARGE_TRADE_MARKETS}
# Tracked wallets' open positions in the mock (signed base units, near what the
# live accounts held) and account equity; None where the venue reports none
# per market (a Hyperliquid unified account). Sizes drift over a six-hour
# cycle, and the second Flow Traders address is flat from 00:00 to 03:00 UTC.
_MOCK_POSITIONS = {
    "0xecb63caa47c7c4e77f60f1ce858cf28dc2b82b00": {
        "BTC": -369.3, "ETH": -11_691.0, "SOL": -202_791.0, "HYPE": 120_000.0, "xyz:NVDA": -15_000.0},
    "0x6355f7cf36b24044cd5b089a845113327d0ee58e": {"BTC": 12.5, "ETH": -140.0},
    "0x0c4926daf1250b8da7b9fc339f304d923b94d346": {"SOL": 2_500.0},
    "281474976710654": {"ETH": -434.2, "BTC": 0.93, "XAU": -80.0},
}
_MOCK_EQUITY = {
    "0xecb63caa47c7c4e77f60f1ce858cf28dc2b82b00": 33_321_173.0,
    "0x6355f7cf36b24044cd5b089a845113327d0ee58e": None,
    "0x0c4926daf1250b8da7b9fc339f304d923b94d346": 1_250_000.0,
    "281474976710654": 88_508_263.0,
}
_MOCK_SNAPSHOT_SECONDS = 300


def _mock_position_size(address: str, symbol: str, ts: int) -> float:
    if address.startswith("0x0c49") and ts % 86_400 < 3 * 3_600:
        return 0.0
    base = _MOCK_POSITIONS[address][symbol]
    phase = (_u(f"pos:{address}:{symbol}", 0) + 1) * math.pi
    return base * (1 + 0.15 * math.sin(2 * math.pi * ts / 21_600 + phase) + 0.01 * _u(f"pos:{symbol}", ts // 300))


def _mock_position_rows(address: str, ts: int) -> list[Row]:
    rows = []
    for symbol in _MOCK_POSITIONS[address]:
        size = _mock_position_size(address, symbol, ts)
        if not size:
            continue
        mark = _MOCK_FILL_PRICES[symbol] * (1 + 0.004 * math.sin(ts / 3_600))
        entry = _MOCK_FILL_PRICES[symbol] * (1 + 0.02 * _u(f"entry:{address}:{symbol}", 0))
        rows.append({
            "exchange": _MOCK_VENUE[address], "wallet": address,
            "ts": datetime.fromtimestamp(ts, tz=UTC), "symbol": symbol,
            "size": Decimal(f"{size:.6f}"), "mark_price": Decimal(f"{mark:.6g}"),
            "entry_price": Decimal(f"{entry:.6g}"),
            "unrealized_pnl": Decimal(f"{(mark - entry) * size:.2f}"),
        })
    return rows



def _mock_taker_share(address: str, ts: float, shifted_from: float) -> float:
    label = _MOCK_LABEL[address]
    if label == _MOCK_SHIFTED[0] and ts >= shifted_from:
        return _MOCK_SHIFTED[1]
    return _MOCK_PROFILE[label][2]


def _mock_fill(address: str, slot: int, shifted_from: float) -> dict | None:
    """The fill a tracked address makes in a 3-second slot, if any: kept at its
    hourly rate, sized with a long tail."""
    fills_per_hour, _, _ = _MOCK_PROFILE[_MOCK_LABEL[address]]
    if (_u(f"fill:{address}:keep", slot) + 1) / 2 >= fills_per_hour / 1_200:
        return None
    venue = _MOCK_VENUE[address]
    symbol = _pick(f"fill:{address}:market", slot, list(_MOCK_WALLET_MARKETS[venue]))
    notional = 150 * 10 ** (3.7 * ((_u(f"fill:{address}:size", slot) + 1) / 2) ** 6)
    price = Decimal(f"{_MOCK_FILL_PRICES[symbol] * (1 + 0.002 * _u(f'fill:{symbol}:px', slot)):.6g}")
    amount = Decimal(f"{notional / float(price):.6g}")
    ts = slot * 3 + 3 * (_u(f"fill:{address}:at", slot) + 1) / 2
    taker = (_u(f"fill:{address}:role", slot) + 1) / 2 < _mock_taker_share(address, ts, shifted_from)
    return {
        "ts": datetime.fromtimestamp(ts, tz=UTC), "wallet": address, "exchange": venue,
        "market_type": "perp", "symbol": symbol, "trade_id": f"{slot}{_MOCK_LABEL[address][:2]}",
        "side": "buy" if _u(f"fill:{address}:side", slot) > 0 else "sell", "maker": not taker,
        "price": price, "amount": amount, "notional": price * amount,
    }


# What only the Funding page covers: (what exchanges call it, full name, price, usual APR,
# a day's volume on each exchange that lists it). PEPE goes by two names, DRAM's longs
# are paid as before a dividend, and THIN trades too little to show.
_UNTRACKED = {
    "ADA": ("COIN", "Cardano", 0.61, 8, {"binance": 310e6, "bybit": 120e6, "hyperliquid": 14e6, "extended": 2e6}),
    "SUI": ("COIN", "Sui", 3.4, 14, {"binance": 520e6, "bybit": 210e6, "hyperliquid": 88e6, "lighter": 9e6}),
    "TAO": ("COIN", "Bittensor", 311, 22, {"binance": 96e6, "bybit": 41e6, "hyperliquid": 23e6}),
    "PEPE": ("COIN", "Pepe", 0.0000091, 31, {"binance": 180e6, "bybit": 75e6, "hyperliquid": 12e6, "backpack": 1.4e6}),
    "INIT": ("COIN", "Initia", 0.19, 240, {"binance": 61e6, "bybit": 33e6}),
    "TSLA": ("EQUITY", "Tesla", 402, 11, {"binance": 72e6, "bybit": 38e6, "hyperliquid": 140e6, "lighter": 22e6, "qfex": 6e6}),
    "COIN": ("EQUITY", "Coinbase", 281, 17, {"binance": 24e6, "bybit": 9e6, "hyperliquid": 31e6, "extended": 0.3e6}),
    "DRAM": ("ETF", "Roundhill Memory ETF", 38.5, -310, {"bybit": 12e6, "hyperliquid": 88e6, "lighter": 3e6, "qfex": 4e6}),
    "COPPER": ("COMMODITY", "Copper", 5.5, 4, {"binance": 11e6, "bybit": 4e6, "hyperliquid": 19e6}),
    "EURUSD": ("FX", "Euro", 1.06, 2, {"bybit": 7e6, "lighter": 21e6}),
    "THIN": ("COIN", "Thinly Traded", 1.2, 900, {"binance": 0.4e6, "bybit": 0.2e6}),
}
_UNTRACKED_SYMBOLS = {"PEPE": {"binance": "1000PEPE/USDT", "bybit": "1000PEPE/USDT", "hyperliquid": "kPEPE",
                               "backpack": "kPEPE_USDC_PERP"},
                      "TSLA": {"hyperliquid": "xyz:TSLA"}, "COIN": {"hyperliquid": "xyz:COIN"},
                      "DRAM": {"hyperliquid": "xyz:DRAM"}, "COPPER": {"hyperliquid": "xyz:COPPER"}}

_VENUES = [
    # venue_id        exchange       market_type  symbol pattern      funding_h
    ("binance_spot",  "binance",     "spot", "{a}/USDT", None),
    ("binance_perp",  "binance",     "perp", "{a}/USDT", 8),
    ("bybit_spot",    "bybit",       "spot", "{a}/USDT", None),
    ("bybit_perp",    "bybit",       "perp", "{a}/USDT", 8),
    ("hyperliquid",   "hyperliquid", "perp", "{a}",      1),
    ("lighter",       "lighter",     "perp", "{a}",      1),
    ("extended",      "extended",    "perp", "{a}-USD",  1),
    ("rise",          "rise",        "perp", "{a}/USDC", 1),
    ("bullet",        "bullet",      "perp", "{a}-USD",  1),
    ("phoenix",       "phoenix",     "perp", "{a}",      1),
    ("backpack",      "backpack",    "perp", "{a}_USDC_PERP", 1),
]


def _u(seed: str, i: int) -> float:
    """Deterministic uniform in [-1, 1) from (seed, index)."""
    h = hashlib.blake2b(f"{seed}:{i}".encode(), digest_size=8).digest()
    return int.from_bytes(h, "big") / 2**63 - 1.0


def _pick(seed: str, i: int, options: list):
    """Deterministic choice from options by (seed, index)."""
    return options[int((_u(seed, i) + 1) / 2 * len(options))]


def _px(seed: str, base: float, i: int) -> float:
    """Price of bar i (minutes since epoch): layered waves + hash noise —
    stable for any window, mildly trending, venue-consistent via shared base."""
    wave = (0.018 * math.sin(i / 240) + 0.007 * math.sin(i / 37 + _u(seed, 0) * 3)
            + 0.003 * math.sin(i / 9 + _u(seed, 1) * 3))
    noise = 0.0012 * _u(seed, i)
    return base * (1 + wave + noise)


# Execution-history venue profiles: half-spread bps, size impact in bps per $1m,
# share of captures with an old book timestamp, smallest size whose captured
# depth often falls short, and share of captures with no book at all. Each
# asset's samples cover the venues symbols.toml compares it on.
_EXEC_PROFILES = (
    ("binance_perp", 0.25, 0.6, 0.0, None, 0.003),
    ("bybit_perp", 0.35, 0.7, 0.18, None, 0.004),
    ("hyperliquid", 0.45, 1.8, 0.0, 1_000_000, 0.004),
    ("hyperliquid_xyz", 0.4, 2.0, 0.0, 1_000_000, 0.004),
    ("hyperliquid_io", 0.9, 4.5, 0.0, 1_000_000, 0.004),
    ("lighter", 2.6, 1.4, 0.0, None, 0.006),
    ("extended", 0.3, 1.1, 0.0, None, 0.008),
    ("rise", 0.9, 4.0, 0.0, 1_000_000, 0.01),
    ("bullet", 0.8, 5.0, 0.0, 1_000_000, 0.01),
    ("bulk", 0.9, 3.5, 0.0, 1_000_000, 0.01),
    ("phoenix", 1.2, 6.0, 0.0, 1_000_000, 0.01),
    ("qfex", 0.6, 3.0, 0.0, 1_000_000, 0.01),
    ("backpack", 0.4, 3.0, 0.0, 1_000_000, 0.01),
)
# History prices: the crypto bases, plus the traditional history assets.
_HISTORY_BASES = {**_BASES, "XAU": 3_870.0, "NVDA": 154.0}


def _mock_fee_factor(asset: str, venue: str) -> float | None:
    """HIP-3 markets pay a tenth of the rates in growth mode, gold excepted."""
    if venue not in ("hyperliquid_xyz", "hyperliquid_io"):
        return None
    return 1.0 if asset == "XAU" and venue == "hyperliquid_xyz" else 0.1


def _mock_usual_gap(asset: str, venue: str) -> float:
    """How far, in bps, a venue's price usually sits from the others'."""
    return 4 * _u(f"gap:{asset}:{venue}", 0)


# Depth-heatmap profiles from live captures: how far each venue's REST book
# reached either side of the mid for BTC, ETH, SOL, XAU and NVDA, USD resting
# in the 1-bp bucket next to the mid for BTC, the quote currency and levels per
# side. Reaches for assets a venue does not list are never read.
_DEPTH_PROFILES = {
    "binance_perp": ((16, 46, 960, 60, 80), 2_300_000, "USDT", 1000),
    "bybit_perp": ((25, 60, 960, 320, 810), 2_900_000, "USDT", 1000),
    "hyperliquid": ((2.4, 8, 19, 5, 13), 2_000_000, "USD", 20),
    "hyperliquid_xyz": ((2.4, 8, 19, 5.4, 12.7), 2_000_000, "USDC", 20),
    "hyperliquid_io": ((2.4, 8, 19, 5.4, 16), 600_000, "USDC", 20),
    "lighter": ((19, 60, 400, 530, 360), 1_000_000, "USD", 220),
    "extended": ((3400, 5800, 6600, 2000, 4300), 400_000, "USD", 900),
    "rise": ((860, 3700, 2000, 5000, 5000), 50_000, "USDC", 130),
    "bullet": ((500, 500, 500, 320, 1600), 35_000, "USD", 35),
    "bulk": ((2000, 2900, 2000, 2000, 1600), 100_000, "USD", 60),
    "phoenix": ((9900, 9900, 9900, 1700, 2700), 25_000, "USDC", 200),
    "qfex": ((25, 25, 25, 46, 23), 300_000, "USD", 20),
    "backpack": ((99, 99, 95, 95, 91), 105_000, "USDC", 110),
}
# Other assets borrow SOL's figures, or NVIDIA's if they are traditional.
_DEPTH_COINS = ("BTC", "ETH", "SOL", "XAU", "NVDA")
_DEPTH_COIN_SCALE = {"BTC": 1.0, "ETH": 0.4, "SOL": 0.12, "XAU": 0.1, "NVDA": 0.05}
# Round-number price steps where mock walls rest.
_DEPTH_WALL_STEP = {"BTC": 250.0, "ETH": 10.0, "SOL": 0.5, "XAU": 10.0, "NVDA": 1.0}
_DEPTH_QUOTE_RATES = {"USD": 1.0, "USDT": 0.9998, "USDC": 0.9999}


def _mock_depth_side(seed: str, minute: int, mid: float, reach: float, scale: float,
                     wall_step: float, below: bool) -> list[float]:
    """Base quantity per 1-bp bucket: thinning away from the mid, a wall at
    each round-number price, nothing beyond the book's reach."""
    sign = -1 if below else 1
    sizes = []
    for index in range(100):
        if index >= reach:
            sizes.append(0.0)
            continue
        low, high = sorted((mid * (1 + sign * index / 10_000), mid * (1 + sign * (index + 1) / 10_000)))
        usd = scale / (1 + index / 6) * (0.55 + 0.45 * (_u(seed, minute * 100 + index) + 1))
        if math.ceil(low / wall_step) * wall_step < high:
            usd += scale * 5
        sizes.append(round(usd / ((low + high) / 2), 6))
    return sizes


class MockStorage:
    """Drop-in for storage.queries.ReadStorage."""

    def __init__(self, registry: SymbolRegistry) -> None:
        self._pwhash = generate_password_hash(MOCK_PASSWORD)
        # History mocks cover the venues each asset is compared on, as configured.
        self._registry = registry

    # -- auth plumbing (web/auth.py goes through _fetch for users) --------------

    def _fetch(self, sql: str, params: tuple = ()) -> list[Row]:
        return [{
            "id": 1, "email": MOCK_EMAIL, "password_hash": self._pwhash,
            "can_view_internal": True,
        }]

    @property
    def _pool(self):
        raise RuntimeError("mock storage has no pool — create-user is disabled in mock mode")

    # -- series / candles ---------------------------------------------------------

    def _series(self):
        for venue, exchange, mt, pat, fh in _VENUES:
            for asset, base in _BASES.items():
                if venue == "binance_spot" and asset == "HYPE":
                    continue
                yield venue, exchange, mt, pat.format(a=asset), asset, base, fh

    def candles(self, exchange, market_type, symbol, interval, *, since, limit: int,
                until=None, bucket_seconds: int | None = None) -> list[Row]:
        now = datetime.now(UTC).replace(second=0, microsecond=0)
        until = min(until or now, now)
        end_i = int(until.timestamp() // 60)
        # Every minute from the first bar at or after `since`, as the query reads them.
        minutes = range(min(end_i - 1, math.ceil(since.timestamp() / 60)), end_i + 1)
        if bucket_seconds:
            # A few minutes of each merged bar stand for the rest: a month has 43,200.
            width = bucket_seconds // 60
            kept = {0, width // 4, width // 2, 3 * width // 4, width - 1}
            minutes = [i for i in minutes if i % width in kept or i == end_i]
        else:
            minutes = minutes[-limit:]
        base = next((b for *_x, sym, _a, b, _f in self._series() if sym == symbol), 100.0)
        seed = f"{exchange}:{market_type}:{symbol}"
        rows: list[Row] = []
        for i in minutes:
            c, o = _px(seed, base, i), _px(seed, base, i - 1)
            hi = max(o, c) * (1 + 0.0008 * abs(_u(seed, i + 7)))
            lo = min(o, c) * (1 - 0.0008 * abs(_u(seed, i + 13)))
            vol = base * 0.02 * (1.2 + _u(seed, i + 29))
            rows.append({
                "ts": datetime.fromtimestamp(i * 60, tz=UTC),
                "open": Decimal(f"{o:.6f}"), "high": Decimal(f"{hi:.6f}"),
                "low": Decimal(f"{lo:.6f}"), "close": Decimal(f"{c:.6f}"),
                "volume": Decimal(f"{abs(vol):.4f}"),
            })
        if not bucket_seconds:
            return rows
        merged: dict[int, Row] = {}
        for row in rows:
            start = int(row["ts"].timestamp()) // bucket_seconds * bucket_seconds
            bar = merged.get(start)
            if bar is None:
                merged[start] = dict(row, ts=datetime.fromtimestamp(start, tz=UTC))
            else:
                bar.update(high=max(bar["high"], row["high"]), low=min(bar["low"], row["low"]),
                           close=row["close"], volume=bar["volume"] + row["volume"])
        return list(merged.values())[-limit:]

    def orderbook_spreads(
        self, market_type, symbols, exchanges, since, bucket_minutes
    ) -> list[Row]:
        now = datetime.now(UTC).replace(second=0, microsecond=0)
        step = bucket_minutes * 60
        count = max(2, int((now - since).total_seconds() // step))
        out: list[Row] = []
        for _, exchange, mt, symbol, _asset, _base, _funding in self._series():
            if mt != market_type or symbol not in symbols or exchange not in exchanges:
                continue
            seed = f"book:{exchange}:{market_type}:{symbol}"
            base_spread = 0.45 + 2.2 * abs(_u(seed, 2))
            for k in range(count):
                ts = datetime.fromtimestamp(
                    (int(now.timestamp()) // step - (count - 1 - k)) * step,
                    tz=UTC,
                )
                i = int(ts.timestamp() // 60)
                spread_bps = max(
                    0.05,
                    base_spread * (
                        1 + 0.22 * math.sin(i / 43 + _u(seed, 3) * math.pi)
                    ) + 0.08 * _u(seed, i + 41),
                )
                out.append({
                    "exchange": exchange,
                    "symbol": symbol,
                    "ts": ts,
                    "spread_bps": Decimal(f"{spread_bps:.6f}"),
                })
        out.sort(key=lambda row: (row["ts"], row["exchange"]))
        return out

    def basis(self, spot_exchange, spot_symbol, perp_exchange, perp_symbol,
              interval, since, limit: int) -> list[Row]:
        spot = self.candles(spot_exchange, "spot", spot_symbol, interval, since=since, limit=limit)
        perp = self.candles(perp_exchange, "perp", perp_symbol, interval, since=since, limit=limit)
        out: list[Row] = []
        for s, p in zip(spot, perp):
            sc, pc = s["close"], p["close"]
            out.append({
                "ts": s["ts"], "spot_close": sc, "perp_close": pc,
                "basis": pc - sc,
                "basis_pct": (pc - sc) / sc * 100,
            })
        return out

    # -- funding table -------------------------------------------------------------

    @staticmethod
    def _last_settlement(now: datetime, interval_hours: int) -> datetime:
        """Newest settlement boundary at or before `now`.

        Real venues settle on fixed boundaries — hourly venues on the hour,
        8h venues at 00/08/16 UTC — not at an arbitrary offset from now. It
        matters beyond realism: the flow page derives settlement markers from
        this timestamp, and the mock's flow generator builds its pre/post
        pattern on the same boundaries, so a random offset would put the
        markers where nothing happens.
        """
        period = interval_hours * 3600
        return datetime.fromtimestamp(
            (int(now.timestamp()) // period) * period, tz=UTC)

    def funding_table(self) -> list[Row]:
        now = datetime.now(UTC).replace(second=0, microsecond=0)
        # (exchange, symbol, interval_h, apr_pct, liquidity snapshot)
        markets: list[tuple[str, str, int, float, Row | None]] = []
        for venue, exchange, mt, symbol, asset, base, fh in self._series():
            if mt != "perp":
                continue
            # per (venue, asset) APR in roughly ±35%, mostly positive
            apr = 8.0 + 18.0 * _u(f"apr:{venue}:{asset}", 1)
            if _u(f"neg:{venue}:{asset}", 2) > 0.55:
                apr = -abs(apr) * 0.8
            if _u(f"liq:{venue}:{asset}", 4) > 0.92:     # a couple of '—' cells
                markets.append((exchange, symbol, fh, apr, None))
                continue
            oi_base = {"BTC": 48_000, "ETH": 310_000, "SOL": 2_400_000,
                       "AAVE": 260_000, "HYPE": 4_100_000}.get(
                asset, 900_000_000 / base            # sensible default: ~$900M notional
            ) * (1 + 0.4 * _u(f"oi:{venue}:{asset}", 3))
            oi = Decimal(f"{oi_base:.2f}")
            mark = Decimal(f"{_px(f'{exchange}:perp:{symbol}', base, int(now.timestamp() // 60)):.4f}")
            markets.append((exchange, symbol, fh, apr, {
                "index_price": mark * Decimal("1.0002"), "mark_price": mark,
                "open_interest": oi, "oi_notional": oi * mark,
                "volume_24h": Decimal(f"{float(mark) * oi_base * 2.4:.0f}"),
                # ±30% swing, occasionally beyond ±20% to exercise the squeeze case
                "oi_delta_pct": Decimal(f"{30.0 * _u(f'oidelta:{venue}:{asset}', 6):.2f}"),
            }))
        for exchange, symbol, fh, apr, oi_ntl in _WIDE_FUNDING:
            markets.append((exchange, symbol, fh, apr, {
                "index_price": Decimal("1.0002"), "mark_price": Decimal("1"),
                "open_interest": Decimal("1"), "oi_notional": Decimal(str(oi_ntl)),
                "volume_24h": Decimal(str(oi_ntl * 3.1)),
                # fresh listings/memecoins: OI usually still building fast
                "oi_delta_pct": Decimal(f"{60.0 * abs(_u(f'oidelta:{exchange}:{symbol}', 6)):.2f}"),
            }))
        rows: list[Row] = []
        for exchange, symbol, fh, apr, snapshot in markets:
            rate = Decimal(f"{apr / 100 / (8760 / fh):.10f}")
            apr_pct = Decimal(f"{apr:.4f}")
            settled_at = self._last_settlement(now, fh)
            rows.append({
                "exchange": exchange, "symbol": symbol, "funding_ts": settled_at,
                "rate": rate, "interval_hours": fh, "apr_pct": apr_pct,
                "rate_kind": "current" if snapshot else "settled",
                "rate_ts": now if snapshot else settled_at,
                "settled_rate": rate, "settled_interval_hours": fh, "settled_apr_pct": apr_pct,
                "current_funding_rate": rate if snapshot else None,
                "current_interval_hours": fh if snapshot else None,
                "next_funding_at": settled_at + timedelta(hours=fh) if snapshot else None,
                "funding_premium": None, "liq_ts": now,
                **(snapshot or dict.fromkeys((
                    "index_price", "mark_price", "open_interest", "oi_notional", "volume_24h", "oi_delta_pct"))),
            })
        rows.sort(key=lambda r: (r["symbol"], r["exchange"]))
        return rows

    def _untracked(self):
        """(asset, exchange, symbol, name there, price there, usual APR, volume, kind, full name)"""
        patterns = {exchange: pattern for _, exchange, kind, pattern, _ in _VENUES if kind == "perp"} | {"qfex": "{a}-USD"}
        for asset, (kind, label, price, apr, volumes) in _UNTRACKED.items():
            for exchange, volume in volumes.items():
                symbol = _UNTRACKED_SYMBOLS.get(asset, {}).get(exchange) or patterns[exchange].format(a=asset)
                many = 1000 if "PEPE" in symbol else 1
                name = symbol.split(":")[-1].split("/")[0].split("-")[0].split("_")[0].upper()
                yield asset, exchange, symbol, name, price * many, apr, volume, kind, label

    def every_market(self) -> list[Row]:
        now = datetime.now(UTC).replace(second=0, microsecond=0)
        rows = [{"exchange": r["exchange"], "symbol": r["symbol"], "ts": now, "name": None,
                 "mark_price": float(r["mark_price"]), "index_price": float(r["index_price"]),
                 "rate": float(r["rate"]), "interval_hours": r["interval_hours"], "volume_24h": float(r["volume_24h"]),
                 "oi_notional": float(r["oi_notional"]), "oi_delta_pct": float(r["oi_delta_pct"])}
                for r in self.funding_table() if r["mark_price"] is not None and self._registry.asset_for(r["symbol"])]
        for _, exchange, symbol, name, price, apr, volume, *_ in self._untracked():
            hours = 8 if exchange in ("binance", "bybit") else 1
            apr *= 1 + 0.9 * _u(f"apr:{exchange}:{symbol}", 1)
            rows.append({"exchange": exchange, "symbol": symbol, "ts": now, "name": name,
                         "mark_price": price * (1 + 0.001 * _u(symbol, 2)), "index_price": price,
                         "rate": apr / 100 * hours / 8760, "interval_hours": hours, "volume_24h": volume,
                         "oi_notional": None if exchange == "binance" else volume * 0.4,
                         "oi_delta_pct": None if exchange == "binance" else 20 * _u(f"oidelta:{exchange}:{symbol}", 6)})
        return rows

    def market_kinds(self) -> list[Row]:
        return [{"exchange": exchange, "symbol": symbol, "kind": kind, "label": label}
                for _, exchange, symbol, _, _, _, _, kind, label in self._untracked()]

    def market_history(self, markets: list[tuple[str, str]], hours: int, bucket_minutes: int) -> list[Row]:
        now = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
        latest = {(row["exchange"], row["symbol"]): row for row in self.every_market()}
        out: list[Row] = []
        for exchange, symbol in markets:
            row = latest[exchange, symbol]
            for k in range(hours * 60 // bucket_minutes, -1, -1):
                ts = now - timedelta(minutes=k * bucket_minutes)
                sway = 1 + 0.4 * math.sin(ts.timestamp() / 20_000) + 0.2 * _u(f"{exchange}{symbol}", int(ts.timestamp()))
                out.append({"exchange": exchange, "symbol": symbol, "ts": ts, "rate": row["rate"] * sway,
                            "interval_hours": row["interval_hours"],
                            "oi_notional": None if row["oi_notional"] is None else row["oi_notional"] * (1 + 0.1 * sway)})
        return out

    # -- health ---------------------------------------------------------------------

    def freshness(self, series) -> list[Row]:
        now = datetime.now(UTC)
        out: list[Row] = []
        for exchange, mt, symbol, interval in series:
            stale = 182.4 if (exchange, symbol) == ("extended", "AAVE-USD") else \
                    abs(_u(f"fresh:{exchange}:{symbol}", 1)) * 1.4 + 0.2
            age = timedelta(seconds=int(stale * 60))
            out.append({
                "exchange": exchange, "market_type": mt, "symbol": symbol,
                "interval": interval, "last_ts": now - age, "age": age,
                "stale_factor": stale,
            })
        out.sort(key=lambda r: -r["stale_factor"])
        return out

    def count_view(self, page: str, source: str) -> None:
        """Generated data keeps no tally."""

    def page_views(self, since: date) -> list[Row]:
        """Twelve days of visits, busier after a post on X five days ago."""
        today = datetime.now(UTC).date()
        rows: list[Row] = []
        for ago in range(min(12, (today - since).days + 1)):
            for page, weight in (("/", 30), ("/funding", 22), ("/charts", 14), ("/perps/btc", 9), ("/perps/nvda", 7),
                                 ("/execution", 8), ("/large-trades", 4), ("/depth", 3), ("/about", 2)):
                for source, share in (("", 1.0), ("direct", 0.6), ("t.co", 2.5 if ago <= 5 else 0.05),
                                      ("google.com", 0.2), ("news.ycombinator.com", 0.1), ("unnamed", 0.08)):
                    views = round(weight * share * (1 + 0.5 * _u(f"visits:{page}:{source}", ago)))
                    if views:
                        rows.append({"day": today - timedelta(days=ago), "page": page, "source": source,
                                     "views": views})
        return rows

    def job_health(self) -> list[Row]:
        now = datetime.now(UTC)
        rows: list[Row] = []
        # two representative failures so the red path is visible
        failures = {
            "ohlcv:extended:AAVE-USD:1m": (
                "extended error NOT_FOUND: Market not found", timedelta(hours=3)),
            "funding:bybit_perp:SOL/USDT": (
                "bybit error 10006: Too many visits. Exceeded the API Rate Limit.", timedelta(minutes=31)),
        }

        def job(job_id, fetched, new, ago_s=40):
            error, since_success = failures.get(job_id, (None, timedelta(seconds=ago_s)))
            rows.append({
                "job_id": job_id, "last_run_at": now - timedelta(seconds=20),
                "last_success_at": now - since_success, "since_success": since_success,
                "last_status": "fail" if error else "ok", "last_error": error,
                "fetched": 0 if error else fetched, "new_rows": 0 if error else new,
            })

        for venue, _e, mt, symbol, _a, _b, _fh in self._series():
            job(f"ohlcv:{venue}:{symbol}:1m", fetched=3, new=2)
            if mt == "perp":
                job(f"funding:{venue}:{symbol}", fetched=1, new=0, ago_s=420)
        for venue in ("binance_perp", "bybit_perp", "hyperliquid", "lighter", "extended"):
            job(f"liquidity:{venue}", fetched=5, new=5, ago_s=110)
        rows.sort(key=lambda r: (r["last_status"] != "fail", r["job_id"]))
        return rows

    def venue_volume(self) -> dict:
        now = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
        vols = {"binance": (14.2e9, 21.5e9), "bybit": (4.1e9, 8.9e9),
                "hyperliquid": (0.4e9, 9.8e9), "lighter": (0.15e9, 6.4e9),
                "extended": (None, 1.9e9), "qfex": (None, 0.45e9)}
        latest = []
        for ex, (sp, pp) in vols.items():
            latest.append({"exchange": ex, "ts": now,
                           "volume_total": Decimal(str((sp or 0) + pp)),
                           "volume_spot": None if sp is None else Decimal(str(sp)),
                           "volume_perp": Decimal(str(pp))})
        series = []
        for d in range(30, -1, -1):
            ts = now - timedelta(days=d)
            wob = 4.0 * _u("cexshare", d)
            series.append({"ts": ts,
                           "cex_share_pct": Decimal(f"{55.0 + 6*math.sin(d/6) + wob:.2f}"),
                           "total": Decimal(str(60e9 * (1 + 0.2 * _u("totvol", d))))})
        return {"latest": latest, "series": series}

    def funding_series(
        self, exchange: str, symbol: str, hours: int, interval_hours: int | None = None,
    ) -> list[Row]:
        fh = interval_hours or (8 if exchange in ("binance", "bybit") else 1)
        now = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
        seed = f"fund:{exchange}:{symbol}"
        out: list[Row] = []
        for k in range(hours // fh, 0, -1):
            ts = now - timedelta(hours=k * fh)
            i = int(ts.timestamp() // 3600)
            apr = 12.0 + 14.0 * math.sin(i / 40) + 9.0 * _u(seed, i)
            if self._registry.asset_for(symbol) == "TQQQ":     # with a dividend coming, as in recent_fills
                apr -= 600.0
            rate = Decimal(f"{apr / 100 / (8760 / fh):.10f}")
            out.append({"ts": ts, "rate": rate, "interval_hours": fh,
                        "apr_pct": Decimal(f"{apr:.4f}")})
        return out

    def funding_series_multi(self, symbols: list[str], hours: int) -> list[Row]:
        out: list[Row] = []
        for current in self.funding_table():
            exchange, symbol = current["exchange"], current["symbol"]
            if symbol in symbols:
                for row in self.funding_series(exchange, symbol, hours, current["interval_hours"]):
                    out.append({"exchange": exchange, "symbol": symbol, **row})
        return out

    def dividend_calendar(self, stocks: list[str], since: date) -> list[Row]:
        """Every US company, NVDA with a dividend in three days and ACN with one in
        fifteen. No fund: TQQQ's is there to be guessed."""
        now = datetime.now(UTC)
        paying = {"NVDA": (3, "0.25"), "ACN": (15, "1.71")}
        rows: list[Row] = []
        for stock in stocks:
            metadata = self._registry.metadata(stock)
            if metadata.asset_class == "equity" and metadata.group != "etfs" and not metadata.ex_dates:
                days, per_share = paying.get(stock, (None, None))
                rows.append({"stock": stock, "checked_at": now,
                             "ex_date": None if days is None else now.date() + timedelta(days=days),
                             "per_share": None if per_share is None else Decimal(per_share)})
        return rows

    def current_funding_rates(self, exchanges: list[str], symbols: list[str]) -> list[Row]:
        """Venue-published rates as funding_table() reports them; markets it
        does not cover (BULK) get a seeded hourly rate in the same range."""
        now = datetime.now(UTC).replace(second=0, microsecond=0)
        table = {(row["exchange"], row["symbol"]): row for row in self.funding_table()}
        rows: list[Row] = []
        for exchange in exchanges:
            for symbol in symbols:
                row = table.get((exchange, symbol))
                if row is None:
                    apr = 8.0 + 18.0 * _u(f"apr:{exchange}:{symbol}", 1)
                    rows.append({"exchange": exchange, "symbol": symbol, "ts": now,
                                 "rate": Decimal(f"{apr / 100 / 8760:.10f}"), "interval_hours": 1})
                elif row["current_funding_rate"] is not None:
                    rows.append({"exchange": exchange, "symbol": symbol, "ts": row["liq_ts"],
                                 "rate": row["current_funding_rate"],
                                 "interval_hours": row["current_interval_hours"]})
        return rows

    def settled_funding_rates(self, exchanges: list[str], symbols: list[str],
                              since: datetime) -> list[Row]:
        table = {(row["exchange"], row["symbol"]): row for row in self.funding_table()}
        hours = math.ceil((datetime.now(UTC) - since).total_seconds() / 3600)
        rows: list[Row] = []
        for exchange in exchanges:
            for symbol in symbols:
                current = table.get((exchange, symbol))
                for row in self.funding_series(
                    exchange, symbol, hours=hours,
                    interval_hours=current["interval_hours"] if current else None,
                ):
                    if row["ts"] >= since:
                        rows.append({"exchange": exchange, "symbol": symbol, "ts": row["ts"],
                                     "rate": row["rate"], "interval_hours": row["interval_hours"]})
        return rows

    def liquidity_series_multi(self, symbols: list[str], hours: int, bucket_minutes: int) -> list[Row]:
        now = datetime.now(UTC).replace(second=0, microsecond=0)
        out: list[Row] = []
        for current in self.funding_table():
            exchange, symbol, base_notional = current["exchange"], current["symbol"], current["oi_notional"]
            if symbol not in symbols or base_notional is None:
                continue
            seed = f"oi:{exchange}:{symbol}"
            for k in range((hours * 60) // bucket_minutes, 0, -1):
                ts = now - timedelta(minutes=k * bucket_minutes)
                i = int(ts.timestamp() // 60)
                factor = 1 + 0.08 * math.sin(i / 500) + 0.04 * _u(seed, i)
                out.append({
                    "exchange": exchange,
                    "symbol": symbol,
                    "ts": ts,
                    "oi_notional": base_notional * Decimal(f"{factor:.6f}"),
                })
        return out

    def volume_oi_ratio(self, hours: int, bucket_minutes: int) -> list[Row]:
        now = datetime.now(UTC).replace(second=0, microsecond=0)
        baselines = {
            "binance": (18.4e9, 2.7),
            "bybit": (8.6e9, 2.1),
            "hyperliquid": (5.1e9, 1.4),
            "lighter": (1.8e9, 1.8),
            "extended": (0.7e9, 1.2),
            "rise": (0.35e9, 0.9),
            "bullet": (0.18e9, 1.1),
            "qfex": (0.38e9, 1.2),
        }
        # The query's row limit, shared out so no venue is cut off.
        points_per_venue = min(20_000 // len(baselines), (hours * 60) // bucket_minutes)
        out: list[Row] = []
        for exchange, (oi_base, ratio_base) in baselines.items():
            for k in range(points_per_venue, 0, -1):
                ts = now - timedelta(minutes=k * bucket_minutes)
                i = int(ts.timestamp() // 60)
                oi = oi_base * (1 + 0.08 * math.sin(i / 290) + 0.025 * _u(f"ratio-oi:{exchange}", i))
                ratio = ratio_base * (1 + 0.18 * math.sin(i / 180) + 0.06 * _u(f"ratio:{exchange}", i))
                oi_notional = Decimal(f"{oi:.2f}")
                volume_24h = Decimal(f"{oi * ratio:.2f}")
                out.append({
                    "exchange": exchange,
                    "ts": ts,
                    "volume_24h": volume_24h,
                    "oi_notional": oi_notional,
                    "ratio": volume_24h / oi_notional,
                })
        return out

    # Only venues with a websocket adapter produce flow, so the mock mirrors
    # that rather than inventing it for all nine — and it keeps the page to the
    # three-colour venue palette that validates cleanly on the dark surface.
    _FLOW_VENUES = [
        ("hyperliquid", "hyperliquid", "{a}",      1),
        ("bybit_perp",  "bybit",       "{a}/USDT", 8),
        ("binance_perp", "binance",    "{a}/USDT", 8),
    ]

    def trade_flow_multi(self, symbols: list[str], hours: int, bucket_minutes: int) -> list[Row]:
        """Synthetic order flow that actually shows the behaviour the page is
        for: takers flattening ahead of a funding settlement and re-entering
        after it, with size participating more heavily than usual.

        Flat noise would make the page look plausible while demonstrating
        nothing, so the generator models the dodge explicitly — direction is
        deterministic per (venue, asset) so a refresh never changes the story.
        """
        now = datetime.now(UTC).replace(second=0, microsecond=0)
        out: list[Row] = []

        for _venue, exchange, pattern, fh in self._FLOW_VENUES:
            period = fh * 60                      # settlement cadence, minutes
            for asset, base in _BASES.items():
                sym = pattern.format(a=asset)
                if sym not in symbols:
                    continue
                seed = f"flow:{exchange}:{sym}"
                # which way this market dodges: deterministic, not random
                direction = 1 if _u(seed, 7) > 0 else -1
                liquidity = 1.0 if asset in ("BTC", "ETH") else 0.35

                for k in range((hours * 60) // bucket_minutes, 0, -1):
                    ts = now - timedelta(minutes=k * bucket_minutes)
                    i = int(ts.timestamp() // 60)
                    offset = i % period
                    to_next, since_last = period - offset, offset

                    # intensity ramps into the settlement and decays out of it
                    if to_next <= 12:
                        phase, intensity = "pre", (13 - to_next) / 13
                    elif since_last <= 6:
                        phase, intensity = "post", (7 - since_last) / 7
                    else:
                        phase, intensity = "flat", 0.0

                    burst = 1 + 3.2 * intensity
                    trades = max(1, int((40 + 220 * liquidity) * burst
                                        * (1 + 0.25 * _u(seed, i))))
                    px = _px(f"{exchange}:perp:{sym}", base, i)
                    volume = Decimal(f"{trades * (900 * liquidity / px) * (1 + 0.3 * _u(seed, i + 1)):.6f}")

                    skew = 0.06 * _u(seed, i + 2)
                    if phase == "pre":
                        skew += -direction * 0.72 * intensity
                    elif phase == "post":
                        skew += direction * 0.61 * intensity
                    skew = max(-0.95, min(0.95, skew))
                    buy = volume * Decimal(str((1 + skew) / 2))
                    sell = volume - buy

                    # size shows up disproportionately around the settlement
                    large_share = 0.10 + 0.34 * intensity
                    large_n = int(trades * large_share * 0.22)
                    large_vol = volume * Decimal(str(large_share))
                    large_skew = max(-0.95, min(0.95, skew * 1.25))
                    large_buy = large_vol * Decimal(str((1 + large_skew) / 2))
                    large_sell = large_vol - large_buy

                    notional = volume * Decimal(f"{px:.4f}")
                    max_trade = Decimal(f"{(9_000 + 145_000 * intensity) * (1 + 0.4 * _u(seed, i + 3)):.2f}")
                    total_large = large_buy + large_sell
                    out.append({
                        "exchange": exchange, "symbol": sym, "ts": ts,
                        "trades": trades, "volume": volume,
                        "buy_volume": buy, "sell_volume": sell,
                        "notional": notional,
                        "large_trades": large_n,
                        "large_buy_volume": large_buy,
                        "large_sell_volume": large_sell,
                        "max_trade_notional": max_trade,
                        "imbalance_pct": Decimal(f"{skew * 100:.4f}"),
                        "large_imbalance_pct": (
                            (large_buy - large_sell) / total_large * 100
                            if total_large else None),
                    })
        return out

    def ingest_freshness(self) -> Row | None:
        now = datetime.now(UTC)
        return {"last_ts": now - timedelta(seconds=70), "age_seconds": 70.0}

    def wallet_flows(self, symbol: str, addresses: list[str], since) -> list[Row]:
        base = _HISTORY_BASES.get(symbol.split(":")[-1], 100.0)
        start = int(since.timestamp() // 300) * 300
        end = int(datetime.now(UTC).timestamp() // 300) * 300
        out: list[Row] = []
        for addr in addresses:
            if symbol not in _MOCK_WALLET_MARKETS[_MOCK_VENUE[addr]]:
                continue
            for i, t in enumerate(range(start, end, 300)):
                if _u(f"{addr}:{symbol}:gap", i) > 0.6:
                    continue                     # quiet bucket — no row, as live
                out.append({
                    "wallet": addr,
                    "bucket": datetime.fromtimestamp(t, tz=UTC),
                    "net": Decimal(f"{250_000 / base * _u(f'{addr}:{symbol}:flow', i):.4f}"),
                })
        out.sort(key=lambda r: r["bucket"])
        return out

    def wallet_volume_24h(self, addresses: list[str]) -> list[Row]:
        return [{"wallet": a,
                 "notional": Decimal(f"{60_000_000 + 130_000_000 * (_u(f'{a}:volume', 0) + 1) / 2:.0f}"),
                 "fills": 2_000 + int(9_000 * (_u(f"{a}:fills", 0) + 1) / 2)}
                for a in addresses]

    def venue_volume_latest(self, exchanges: list[str]) -> dict[str, Any]:
        return {r["exchange"]: r["volume_total"] for r in self.venue_volume()["latest"]
                if r["exchange"] in exchanges}

    def wallet_fills(self, addresses: list[str], since: datetime) -> list[Row]:
        out = []
        for address in addresses:
            venue = _MOCK_VENUE[address]
            for i, sym in enumerate(_MOCK_WALLET_MARKETS[venue]):
                for side in ("buy", "sell"):
                    out.append({
                        "wallet": address, "exchange": venue, "symbol": sym, "market_type": "perp",
                        "side": side,
                        "fills": int(400 - i * 80 + 60 * _u(f"{address}:{sym}:{side}", 0)),
                        "total_amount": Decimal(f"{(120.5 - i * 25) * (1.2 + _u(f'{address}:{sym}', 0)):.4f}"),
                    })
        out.sort(key=lambda r: r["fills"], reverse=True)
        return out

    def large_trades(self, since: datetime, limit: int) -> list[Row]:
        """One candidate trade per 3-minute slot, about two in three kept;
        roughly one in three names a tracked account."""
        step = 180
        now = datetime.now(UTC)
        tracked_hl = [w["address"] for w in MOCK_WALLETS if w["venue"] == "hyperliquid"]
        out: list[Row] = []
        for slot in range(int(now.timestamp() // step), int(since.timestamp() // step) - 1, -1):
            ts = datetime.fromtimestamp(slot * step + int(60 * (_u("lt:offset", slot) + 1)), tz=UTC)
            if ts > now or ts < since or _u("lt:keep", slot) > 0.35:
                continue
            exchange, symbol, base = _pick("lt:market", slot, _LARGE_TRADE_MARKETS)
            pool = _MOCK_LIGHTER_ACCOUNTS if exchange == "lighter" else _MOCK_HL_ACCOUNTS
            first = pool.index(_pick("lt:acct", slot, pool))
            accounts = [pool[first], pool[(first + 1 + int(_u("lt:other", slot) > 0)) % len(pool)]]
            if exchange == "hyperliquid" and _u("lt:tracked", slot) > 0.35:
                accounts[int(_u("lt:which", slot) > 0)] = _pick("lt:tracked_pick", slot, tracked_hl)
            price = Decimal(f"{base * (1 + 0.01 * _u('lt:px', slot)):.6g}")
            amount = Decimal(f"{100_000 * math.exp(3.5 * (_u('lt:size', slot) + 1) / 2) / float(price):.6g}")
            out.append({
                "ts": ts, "exchange": exchange, "market_type": "perp", "symbol": symbol,
                "side": "buy" if _u("lt:side", slot) > 0 else "sell",
                "price": price, "amount": amount, "notional": price * amount,
                "buyer": accounts[0], "seller": accounts[1],
                "buyer_address": _mock_owner(exchange, accounts[0]),
                "seller_address": _mock_owner(exchange, accounts[1]),
            })
            if len(out) >= limit:
                break
        return out

    def large_trade_sides(self, since: datetime) -> list[Row]:
        return _side_totals(self.large_trades(since, 1_000_000))

    def wallet_feed(self, addresses: list[str], since: datetime, min_notional: float,
                    limit: int) -> list[Row]:
        """Each address's fills, newest first, a 3-second slot at a time."""
        now = datetime.now(UTC)
        shifted_from = now.timestamp() - 3_600
        out: list[Row] = []
        for slot in range(int(now.timestamp() // 3), int(since.timestamp() // 3) - 1, -1):
            for address in addresses:
                fill = _mock_fill(address, slot, shifted_from)
                if fill and since <= fill["ts"] <= now and fill["notional"] >= Decimal(str(min_notional)):
                    out.append(fill)
            if len(out) >= limit:
                break
        out.sort(key=lambda r: (r["ts"], r["trade_id"]), reverse=True)
        return out[:limit]

    def wallet_taker_mix(self, addresses: list[str], since: datetime) -> list[Row]:
        """15-minute buckets at each address's rate and usual taker share;
        Wintermute's last hour takes far more."""
        now = datetime.now(UTC).timestamp()
        shifted_from = (int(now) // 900 - 3) * 900
        out: list[Row] = []
        for address in addresses:
            fills_per_hour, average, _ = _MOCK_PROFILE[_MOCK_LABEL[address]]
            for start in range(int(since.timestamp()) // 900 * 900, int(now) + 1, 900):
                i = start // 900
                fills = int(fills_per_hour / 4 * (1 + 0.3 * _u(f"mix:{address}:fills", i)))
                notional = fills * average * (1 + 0.2 * _u(f"mix:{address}:size", i))
                share = _mock_taker_share(address, start, shifted_from) + 0.04 * _u(f"mix:{address}:share", i)
                out.append({
                    "wallet": address, "bucket": datetime.fromtimestamp(start, tz=UTC), "fills": fills,
                    "notional": Decimal(f"{notional:.2f}"),
                    "taker_notional": Decimal(f"{notional * min(max(share, 0.0), 1.0):.2f}"),
                })
        out.sort(key=lambda r: r["bucket"])
        return out

    def wallet_taking(self, addresses: list[str], since: datetime) -> list[Row]:
        """Notional taken since `since`, mostly in each wallet's first market;
        the shifted wallet mostly sells."""
        now = datetime.now(UTC)
        hours = max((now - since).total_seconds() / 3_600, 0.0)
        out: list[Row] = []
        for address in addresses:
            label = _MOCK_LABEL[address]
            fills_per_hour, average, _ = _MOCK_PROFILE[label]
            taken = fills_per_hour * average * _mock_taker_share(address, now.timestamp(), 0) * hours
            markets = _MOCK_WALLET_MARKETS[_MOCK_VENUE[address]]
            weights = [0.5 ** i * (1.2 + _u(f"take:{address}:{m}", 0)) for i, m in enumerate(markets)]
            for market, weight in zip(markets, weights):
                part = taken * weight / sum(weights)
                sold = 0.8 if label == _MOCK_SHIFTED[0] else (_u(f"take:{address}:{market}:side", 0) + 1) / 2
                for side, fraction in (("buy", 1 - sold), ("sell", sold)):
                    if part * fraction >= 1:
                        out.append({"wallet": address, "exchange": _MOCK_VENUE[address], "symbol": market,
                                    "side": side, "notional": Decimal(f"{part * fraction:.2f}")})
        return out

    def large_trade_accounts(self, since: datetime, limit: int) -> list[Row]:
        """The ranking large_trade_accounts' SQL builds, from this mock's large trades."""
        markets: dict[tuple, dict] = {}
        for t in self.large_trades(since, 1_000_000):
            for account, bought in ((t["buyer"], True), (t["seller"], False)):
                m = markets.setdefault((t["exchange"], account, t["symbol"]), {
                    "trades": 0, "notional": Decimal(0), "bought": Decimal(0),
                    "taker_notional": Decimal(0), "last_ts": t["ts"]})
                m["trades"] += 1
                m["notional"] += t["notional"]
                m["bought"] += t["notional"] if bought else 0
                m["taker_notional"] += t["notional"] if (t["side"] == "buy") == bought else 0
                m["last_ts"] = max(m["last_ts"], t["ts"])
        accounts: dict[tuple, Row] = {}
        for (exchange, account, symbol), m in sorted(markets.items(), key=lambda kv: kv[1]["notional"],
                                                     reverse=True):
            a = accounts.setdefault((exchange, account), {
                "exchange": exchange, "account": account, "trades": 0, "notional": Decimal(0),
                "bought": Decimal(0), "taker_notional": Decimal(0), "last_ts": m["last_ts"], "markets": [],
                "address": _mock_owner(exchange, account)})
            for key in ("trades", "notional", "bought", "taker_notional"):
                a[key] += m[key]
            a["last_ts"] = max(a["last_ts"], m["last_ts"])
            if len(a["markets"]) < 3:
                a["markets"].append(symbol)
        return sorted(accounts.values(), key=lambda a: (-a["notional"], a["account"]))[:limit]

    def wallet_accounts_between(self, addresses: list[str], since: datetime,
                                until: datetime) -> list[Row]:
        """Each address's newest five-minute snapshot in the range."""
        ts = int(min(until, datetime.now(UTC)).timestamp()) // _MOCK_SNAPSHOT_SECONDS * _MOCK_SNAPSHOT_SECONDS
        if ts < since.timestamp():
            return []
        return [{"exchange": _MOCK_VENUE[a], "wallet": a, "ts": datetime.fromtimestamp(ts, tz=UTC),
                 "equity": None if _MOCK_EQUITY[a] is None else Decimal(str(_MOCK_EQUITY[a])),
                 "positions": len(_mock_position_rows(a, ts))}
                for a in addresses]

    def wallet_positions_at(self, snapshots: list[tuple[str, str, datetime]]) -> list[Row]:
        return [row for _, wallet, ts in snapshots
                for row in _mock_position_rows(wallet, int(ts.timestamp()))]

    def wallet_position_history(self, symbol: str, addresses: list[str], since: datetime) -> list[Row]:
        step = _MOCK_SNAPSHOT_SECONDS
        end = int(datetime.now(UTC).timestamp()) // step * step
        out: list[Row] = []
        for ts in range(-(-int(since.timestamp()) // step) * step, end + 1, step):
            for address in addresses:
                size = _mock_position_size(address, symbol, ts) if symbol in _MOCK_POSITIONS[address] else 0.0
                out.append({"wallet": address, "ts": datetime.fromtimestamp(ts, tz=UTC),
                            "size": Decimal(f"{size:.6f}")})
        return out

    # (exchange, canonical symbol, base price) for mock liquidations.
    _LIQUIDATION_MARKETS = [
        ("binance", "BTC/USDT", _BASES["BTC"]), ("binance", "ETH/USDT", _BASES["ETH"]),
        ("binance", "SOL/USDT", _BASES["SOL"]), ("binance", "PEPE/USDT", 0.0000182),
        ("bybit", "BTC/USDT", _BASES["BTC"]), ("bybit", "ETH/USDT", _BASES["ETH"]),
        ("bybit", "HYPE/USDT", _BASES["HYPE"]),
        ("lighter", "BTC", _BASES["BTC"]), ("lighter", "ETH", _BASES["ETH"]), ("lighter", "XAU", 3_870.0),
        ("bulk", "BTC-USD", _BASES["BTC"]), ("bulk", "SOL-USD", _BASES["SOL"]),
        ("qfex", "GOLD-USD", 3_650.0), ("qfex", "US500-USD", 6_100.0),
        ("rise", "BTC/USDC", _BASES["BTC"]), ("rise", "ETH/USDC", _BASES["ETH"]),
    ]
    # RISEx names the liquidated account by address, BULK by public key (the
    # taker of the forced fill on the liquidator's side).
    _NAMED_ACCOUNTS = {
        "rise": ["0x6388c72443ca5a0375bb5da03242f5f7373df02b", "0x9f1d188d5c1d2a6e0b7e64a1a2b0c3d4e5f60718"],
        "bulk": ["CRMWXpVLBnVWVAFR6KPrkXNs3stWAAo3CifczZQk9vbo", "83Rjgt4ogh3687ige7PbJyJJPxEYiqadB4tPZknsQG1S"],
    }

    def liquidations(self, since: datetime, min_notional: float, limit: int) -> list[Row]:
        """Liquidations as stored, from $5k: about three an hour, a long tail
        of sizes up to ~$5M; Lighter's, RISEx's and BULK's name the liquidated
        account."""
        step = 120
        now = datetime.now(UTC)
        out: list[Row] = []
        for slot in range(int(now.timestamp() // step), int(since.timestamp() // step) - 1, -1):
            ts = datetime.fromtimestamp(slot * step + int(20 * (_u("liq:at", slot) + 1)), tz=UTC)
            if ts > now or ts < since:
                continue
            exchange, symbol, base = _pick("liq:market", slot, self._LIQUIDATION_MARKETS)
            if _u("liq:keep", slot) < 0.8:
                continue
            notional = 5_000 * 10 ** (3.0 * ((_u("liq:size", slot) + 1) / 2) ** 3)
            if notional < min_notional:
                continue
            price = Decimal(f"{base * (1 + 0.01 * _u('liq:px', slot)):.6g}")
            account = (_pick("liq:acct", slot, _MOCK_LIGHTER_ACCOUNTS[:3]) if exchange == "lighter"
                       else _pick("liq:acct", slot, self._NAMED_ACCOUNTS[exchange])
                       if exchange in self._NAMED_ACCOUNTS else None)
            out.append({
                "ts": ts, "exchange": exchange, "symbol": symbol,
                "side": "long" if _u("liq:side", slot) > -0.2 else "short",
                "price": price, "amount": Decimal(f"{notional / float(price):.6g}"),
                "notional": price * Decimal(f"{notional / float(price):.6g}"),
                "account": account, "address": _mock_owner(exchange, account) if account else None,
            })
            if len(out) >= limit:
                break
        return out

    def liquidation_sides(self, since: datetime, min_notional: float) -> list[Row]:
        return _side_totals(self.liquidations(since, min_notional, 1_000_000))

    def liquidation_totals(self, since: datetime) -> list[Row]:
        totals: dict[tuple[str, str, str], Row] = {}
        for row in self.liquidations(since, 0, 1_000_000):
            key = (row["exchange"], row["symbol"], row["side"])
            total = totals.setdefault(key, {"exchange": key[0], "symbol": key[1], "side": key[2],
                                            "count": 0, "notional": 0.0})
            total["count"] += 1
            total["notional"] += float(row["notional"])
        return list(totals.values())

    def execution_samples(self, asset: str, sides: list[str], since: datetime) -> list[Row]:
        """Five-minute pre-fee samples, as though collection began nine days ago."""
        now = datetime.now(UTC).replace(second=0, microsecond=0)
        now -= timedelta(minutes=now.minute % 5)
        start = max(since, now - timedelta(days=9)).replace(second=0, microsecond=0)
        start += timedelta(minutes=(5 - start.minute % 5) % 5)
        base = _HISTORY_BASES.get(asset, 100.0)
        compared = execution_listings(self._registry, asset)
        profiles = [profile for profile in _EXEC_PROFILES if profile[0] in compared]
        rows: list[Row] = []
        while start <= now:
            minute = int(start.timestamp() // 60)
            mid = _px(asset, base, minute)
            for venue, spread, impact, stale, shallow_from, missing in profiles:
                draw = (_u(f"exec:{asset}:{venue}", minute) + 1) / 2
                book = "unavailable" if draw < missing else "stale" if draw < missing + stale else "ok"
                for side in sides:
                    sign = 1 if side == "buy" else -1
                    noise = _u(f"exec:{asset}:{venue}:{side}", minute) * 0.5
                    for notional in (10_000, 100_000, 1_000_000):
                        status = book
                        if (status == "ok" and shallow_from and notional >= shallow_from
                                and _u(f"exec-depth:{asset}:{venue}:{side}", minute) > 0.1):
                            status = "insufficient_depth"
                        price = None
                        if status == "ok":
                            cost_bps = max(0.05, spread + impact * notional / 1_000_000 + noise)
                            price = mid * (1 + sign * cost_bps / 10_000)
                        rows.append({"ts": start, "side": side, "notional_usd": notional, "venue": venue,
                                     "status": status, "average_price_usd": price,
                                     "fee_factor": _mock_fee_factor(asset, venue)})
            start += timedelta(minutes=5)
        return rows

    def usual_costs(self, assets: list[str]) -> list[Row]:
        """What the scheduler would make of a day of execution_samples' books,
        worked out from their profiles."""
        captures = 288
        rows: list[Row] = []
        for asset in assets:
            compared = execution_listings(self._registry, asset)
            for venue, spread, impact, _stale, shallow_from, missing in _EXEC_PROFILES:
                if venue not in compared:
                    continue
                wider = 1.3 + 0.6 * _u(f"trip:{asset}:{venue}", 0)
                for notional in (10_000, 100_000, 1_000_000):
                    shallow = shallow_from is not None and notional >= shallow_from
                    rows.append({
                        "asset": asset, "venue": venue, "notional_usd": notional, "captures": captures,
                        "filled": round(captures * (1 - missing) * (0.1 if shallow else 1)),
                        "spread_bps": 2 * wider * (spread + impact * notional / 1_000_000),
                        "gap_bps": _mock_usual_gap(asset, venue),
                        "fee_factor": _mock_fee_factor(asset, venue),
                        "problem": "insufficient_depth" if shallow else "unavailable",
                    })
        return rows

    def recent_fills(self, assets: list[str], notional_usd: int, since: datetime) -> list[Row]:
        """execution_samples' fills, each venue at its usual distance from the
        others; a few have wandered from it, TQQQ's with a dividend coming."""
        wandered = {("NVDA", "rise"): 34, ("NVDA", "hyperliquid_xyz"): -22, ("SOL", "phoenix"): -31, ("XAU", "qfex"): 12,
                    ("TQQQ", "rise"): 90}
        rows: list[Row] = []
        for asset in assets:
            for row in self.execution_samples(asset, ["buy", "sell"], since):
                if row["notional_usd"] == notional_usd:
                    away = _mock_usual_gap(asset, row["venue"]) + wandered.get((asset, row["venue"]), 0)
                    price = row["average_price_usd"]
                    rows.append({"asset": asset, **row,
                                 "average_price_usd": None if price is None else price * (1 + away / 10_000)})
        return rows

    def usual_depth(self, asset: str, bps: int, since: datetime) -> list[Row]:
        """The newest book's, standing in for the median of the window."""
        rows: list[Row] = []
        for venue in execution_listings(self._registry, asset):
            books = self.depth_snapshots(asset, venue, datetime.now(UTC), 300)
            for book in books[-1:]:
                rows.append({
                    "venue": venue, "reach_bps": min(book["bid_reach_bps"], book["ask_reach_bps"]),
                    "usd": book["mid"] * book["usd_rate"] * sum(book["bids"][:bps] + book["asks"][:bps]),
                })
        return rows

    def depth_snapshots(self, asset: str, venue: str, since: datetime, step_seconds: int) -> list[Row]:
        """One synthetic book per slot, as though collection began nine days ago."""
        profile = _DEPTH_PROFILES.get(venue)
        if profile is None:
            return []
        reaches, near_usd, quote, levels = profile
        crypto = self._registry.metadata(asset).asset_class == "crypto"
        like = asset if asset in _DEPTH_COINS else "SOL" if crypto else "NVDA"
        reach = float(reaches[_DEPTH_COINS.index(like)])
        scale = near_usd * _DEPTH_COIN_SCALE[like]
        base = _HISTORY_BASES.get(asset, 100.0)
        wall_step = _DEPTH_WALL_STEP.get(asset, base / 200)
        now = datetime.now(UTC)
        step = timedelta(seconds=step_seconds)
        origin = datetime(2000, 1, 1, tzinfo=UTC)
        slot = origin + ((max(since, now - timedelta(days=9)) - origin) // step) * step
        rows: list[Row] = []
        while slot <= now:
            minute = int(slot.timestamp() // 60)
            mid = _px(asset, base, minute)
            ask_reach = round(reach * (0.85 + 0.15 * (_u(f"depth-reach:{venue}:{asset}", minute) + 1)), 3)
            rows.append({
                "slot": slot, "ts": slot, "source": "rest", "bucket_bps": 1.0, "mid": mid,
                "quote_currency": quote, "usd_rate": _DEPTH_QUOTE_RATES[quote], "book_age_seconds": 0.4,
                "bid_reach_bps": reach, "ask_reach_bps": ask_reach, "bid_levels": levels, "ask_levels": levels,
                "bids": _mock_depth_side(f"depth:{venue}:{asset}:bid", minute, mid, reach, scale,
                                         wall_step, below=True),
                "asks": _mock_depth_side(f"depth:{venue}:{asset}:ask", minute, mid, ask_reach, scale,
                                         wall_step, below=False),
            })
            slot += step
        return rows