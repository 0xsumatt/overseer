from __future__ import annotations

import json
from datetime import datetime, timezone
from decimal import Decimal

import pytest

from core.enums import Exchange, MarketType, Side
from core.models import Trade
from data_collection.exchanges.hyperliquid import HyperliquidScraper
from data_collection.exchanges.hyperliquid_ws import HyperliquidTradesStream
from scheduler.streams import route
from core.symbols import read_symbols
from scheduler.targets import load_stream_targets

D = Decimal
WINTERMUTE = "0xecb63caa47c7c4e77f60f1ce858cf28dc2b82b00"
OTHER = "0x1111111111111111111111111111111111111111"
NOW = datetime(2026, 12, 11, 12, tzinfo=timezone.utc)


def trade(symbol="BTC", side=Side.BUY, buyer=OTHER, seller=WINTERMUTE, price="50000", amount="1"):
    return Trade(Exchange.HYPERLIQUID, MarketType.PERP, symbol, "7", D(price), D(amount), side, NOW,
                 buyer=buyer, seller=seller)


def test_hyperliquid_trades_name_both_accounts_in_lower_case():
    frame = json.dumps({"channel": "trades", "data": [{
        "coin": "xyz:NVDA", "side": "A", "px": "180.5", "sz": "2", "time": 1796998659403, "tid": 42,
        "hash": "0x00", "users": [OTHER.upper().replace("0X", "0x"), WINTERMUTE.upper().replace("0X", "0x")],
    }]}).encode()
    [parsed] = HyperliquidTradesStream(["BTC"]).parse(frame)
    assert (parsed.symbol, parsed.side, parsed.buyer, parsed.seller) == ("xyz:NVDA", Side.SELL, OTHER, WINTERMUTE)
    assert parsed.notional == D("361.0")


def test_wallet_fills_take_the_accounts_own_side_and_maker_from_the_aggressor():
    # The buyer lifted the offer: the tracked seller's order was resting.
    _, [fill], _ = route([trade(side=Side.BUY)], configured=None, tracked={WINTERMUTE}, large_trade_usd=None)
    assert (fill.wallet, fill.side, fill.maker) == (WINTERMUTE, Side.SELL, True)
    # Hitting the bid makes the tracked seller the taker.
    _, [fill], _ = route([trade(side=Side.SELL)], configured=None, tracked={WINTERMUTE}, large_trade_usd=None)
    assert (fill.side, fill.maker) == (Side.SELL, False)
    # A trade between two tracked accounts is a fill for each.
    _, fills, _ = route([trade()], configured=None, tracked={WINTERMUTE, OTHER}, large_trade_usd=None)
    assert {(f.wallet, f.side, f.maker) for f in fills} == {(OTHER, Side.BUY, False), (WINTERMUTE, Side.SELL, True)}


def test_flow_keeps_configured_markets_while_wallets_and_large_trades_see_every_market():
    records = [trade("BTC", price="100000"), trade("PEPE", price="0.01", amount="100"),
               trade("xyz:NVDA", price="200", amount="499.99")]
    mine, fills, large = route(records, configured={"BTC"}, tracked={WINTERMUTE}, large_trade_usd=D(100000))
    assert [r.symbol for r in mine] == ["BTC"]
    assert [f.symbol for f in fills] == ["BTC", "PEPE", "xyz:NVDA"]
    # Exactly at the threshold counts; a cent under does not.
    assert [t.symbol for t in large] == ["BTC"]
    assert route(records, configured=None, tracked=(), large_trade_usd=None)[0] == records


class _Http:
    def __init__(self, pages):
        self.pages = list(pages)
        self.requests = []

    async def post_json(self, url, json=None, weight=1.0):
        self.requests.append(json)
        return self.pages.pop(0)


@pytest.mark.asyncio
async def test_hyperliquid_backfill_pages_until_a_short_page():
    def fill(i, crossed):
        return {"coin": "ETH", "px": "3000", "sz": "0.5", "side": "B" if i % 2 else "A",
                "time": 1_796_998_000_000 + i, "tid": i, "crossed": crossed}
    full = [fill(i, i % 3 == 0) for i in range(2000)]
    http = _Http([full, [fill(2000, False)]])
    fills = await HyperliquidScraper(http=http).fetch_wallet_fills(WINTERMUTE.upper().replace("0X", "0x"), NOW)
    assert len(fills) == 2001 and len(http.requests) == 2
    # The next page starts at the last fill's own millisecond.
    assert http.requests[1]["startTime"] == full[-1]["time"]
    first = fills[0]
    assert (first.wallet, first.side, first.maker) == (WINTERMUTE, Side.SELL, False)
    assert fills[1].maker is True and fills[1].side == Side.BUY


CONFIG = """
[venues.hyperliquid]
intervals = ["1m"]
stream = true
stream_all_markets = true
large_trade_usd = 100000

[venues.hyperliquid_xyz]
intervals = ["1m"]

[assets.BTC]
hyperliquid = "BTC"

[assets.NVDA]
hyperliquid_xyz = "xyz:NVDA"
"""


def test_stream_config_carries_wallets_hip3_dexes_and_threshold(tmp_path):
    config = tmp_path / "symbols.toml"
    config.write_text(CONFIG + f"""
[[wallets]]
venue = "hyperliquid"
address = "{WINTERMUTE.upper().replace('0X', '0x')}"
label = "Wintermute"
""")
    [target] = load_stream_targets(read_symbols(config))
    assert target.symbols == ("BTC",) and target.all_markets
    assert target.dexes == ("xyz",)
    assert target.large_trade_usd == D(100000)
    assert target.wallets == (WINTERMUTE,)


@pytest.mark.parametrize("extra, message", [
    ('[[wallets]]\nvenue = "hyperliquid"\naddress = "0x123"\nlabel = "x"\n', "invalid account"),
    ('[[wallets]]\nvenue = "lighter"\naddress = "281474976710654"\nlabel = "LLP"\n', "need [venues.lighter] stream"),
    ('[[wallets]]\nvenue = "nowhere"\naddress = "1"\nlabel = "x"\n', "unknown venue"),
])
def test_stream_config_rejects_wallets_it_could_not_follow(tmp_path, extra, message):
    config = tmp_path / "symbols.toml"
    config.write_text(CONFIG + extra)
    with pytest.raises(ValueError, match=message.replace("[", r"\[").replace("]", r"\]")):
        load_stream_targets(read_symbols(config))


def test_wallets_need_every_market_subscribed(tmp_path):
    config = tmp_path / "symbols.toml"
    config.write_text(CONFIG.replace("stream_all_markets = true\n", "") + f"""
[[wallets]]
venue = "hyperliquid"
address = "{WINTERMUTE}"
label = "Wintermute"
""")
    with pytest.raises(ValueError, match="stream_all_markets"):
        load_stream_targets(read_symbols(config))
