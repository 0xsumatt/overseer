from __future__ import annotations

import asyncio
import json
import time
from collections import defaultdict
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest

from core.enums import Exchange, MarketType, Side
from core.models import Trade
from data_collection.exchanges.hyperliquid import HyperliquidScraper
from data_collection.exchanges.hyperliquid_ws import HyperliquidTradesStream
from scheduler import streams
from scheduler.streams import route, run_stream
from core.symbols import read_symbols
from fakes import FakeHTTP, FakeNotifier
from storage import buffer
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


def test_the_tape_keeps_configured_markets_while_wallets_and_large_trades_see_every_market():
    records = [trade("BTC", price="100000"), trade("PEPE", price="0.01", amount="100"),
               trade("xyz:NVDA", price="200", amount="499.99")]
    mine, fills, large = route(records, configured={"BTC"}, tracked={WINTERMUTE}, large_trade_usd=D(100000))
    assert [r.symbol for r in mine] == ["BTC"]
    assert [f.symbol for f in fills] == ["BTC", "PEPE", "xyz:NVDA"]
    # Exactly at the threshold counts; a cent under does not.
    assert [t.symbol for t in large] == ["BTC"]
    assert route(records, configured=None, tracked=(), large_trade_usd=None)[0] == records


class Store:
    """Keeps what each write was given, by the write's name."""

    def __init__(self):
        self.written = defaultdict(list)

    def __getattr__(self, name):
        async def write(records):
            self.written[name] += records
            return len(records)
        return write


async def test_the_minute_flow_covers_every_market_and_the_tape_only_configured_ones(monkeypatch):
    def frame(tid, coin):
        return json.dumps({"channel": "trades", "data": [
            {"coin": coin, "side": "B", "px": "10", "sz": "2", "time": int(time.time() * 1000), "tid": tid,
             "users": [OTHER, WINTERMUTE]}]}).encode()

    class Socket:
        """Delivers a trade of three markets, then the scheduler stops."""

        def __init__(self, *_, on_payload, **__):
            self.on_payload = on_payload

        async def run(self, stop):
            for tid, coin in enumerate(("BTC", "PEPE", "xyz:NVDA")):
                self.on_payload(frame(tid, coin))
            stop.set()

        def send(self, frames):
            pass

    monkeypatch.setattr(streams, "WsClient", Socket)
    monkeypatch.setattr(buffer, "GRACE_SECONDS", -120)      # the running minute is written too
    store = Store()
    stream = HyperliquidTradesStream(["BTC"], all_markets=True, dexes=["xyz"], http=FakeHTTP({"meta": {"universe": []}}))
    await run_stream(stream, store, FakeNotifier(), {}, asyncio.Event())
    symbols = {write: [record.symbol for record in records] for write, records in store.written.items()}
    assert symbols == {"write_trade_flow": ["BTC", "PEPE", "xyz:NVDA"], "write_trades": ["BTC"]}


async def test_trades_sent_again_on_connecting_fill_gaps_and_are_never_counted_twice(monkeypatch):
    noon = datetime(2026, 12, 29, 12, tzinfo=timezone.utc)
    store = Store()
    flow = buffer.FlowBuffer(store, replayed_trades=4)

    def hear(clock, *trades):
        """One frame, arriving `clock` seconds past noon: (market, id, when)."""
        monkeypatch.setattr(buffer, "time", SimpleNamespace(time=lambda: noon.timestamp() + clock))
        flow.add([replace(trade(symbol), trade_id=str(tid), ts=noon + timedelta(seconds=when))
                  for symbol, tid, when in trades])

    hear(20, ("BTC", 4, 17), ("BTC", 5, 18), ("BTC", 6, 19))
    # The connection drops and opens again: they come a second time, with one missed.
    hear(55, ("BTC", 4, 17), ("BTC", 5, 18), ("BTC", 6, 19), ("BTC", 7, 40))
    # A busy market's last four began partway through 11:59, seconds ago. A quiet
    # one's go back to 11:51, a minute that may have begun before them; 11:55 is whole.
    hear(3, ("ETH", 1, -6), ("ETH", 2, -5), ("ETH", 3, 1), ("ETH", 4, 2))
    hear(55, ("PEPE", 1, -540), ("PEPE", 2, -300), ("PEPE", 3, -290), ("PEPE", 4, 45))
    # Fewer than four are all a market ever traded: whole, but for what is days old.
    hear(56, ("NEW", 1, -200_000), ("NEW", 2, -3_000), ("NEW", 3, -2_999))
    # A large order's fills come live, just after their minute ended.
    hear(60.4, *(("SOL", tid, 59.9) for tid in range(9)))
    monkeypatch.setattr(buffer, "time", SimpleNamespace(time=lambda: noon.timestamp() + 600))
    await flow.flush()
    counted = {(row.symbol, f"{row.bucket:%H:%M}"): row.trades for row in store.written["write_trade_flow"]}
    assert counted == {("BTC", "12:00"): 4, ("ETH", "12:00"): 2, ("PEPE", "11:55"): 2, ("PEPE", "12:00"): 1,
                       ("NEW", "11:10"): 2, ("SOL", "12:00"): 9}


async def test_a_minute_opens_and_closes_at_its_first_and_last_trades(monkeypatch):
    noon = datetime(2026, 12, 29, 12, tzinfo=timezone.utc)
    store = Store()
    flow = buffer.FlowBuffer(store)
    monkeypatch.setattr(buffer, "time", SimpleNamespace(time=lambda: noon.timestamp() + 10))
    # An order that fills at three prices does so in one moment, in this order; a
    # later frame brings one made before them.
    for frame in ([(5, "101"), (5, "102"), (5, "103")], [(4, "100")]):
        flow.add([replace(trade(price=price), trade_id=price, ts=noon + timedelta(seconds=when)) for when, price in frame])
        [minute] = flow._buckets.values()
        assert minute.close == D("103") and minute.open == D(frame[0][1])


async def test_hyperliquid_backfill_pages_until_a_short_page():
    def fill(i, crossed):
        return {"coin": "ETH", "px": "3000", "sz": "0.5", "side": "B" if i % 2 else "A",
                "time": 1_796_998_000_000 + i, "tid": i, "crossed": crossed}
    full = [fill(i, i % 3 == 0) for i in range(2000)]
    http = FakeHTTP([full, [fill(2000, False)]])
    fills = await HyperliquidScraper(http=http).fetch_wallet_fills(WINTERMUTE.upper().replace("0X", "0x"), NOW)
    assert len(fills) == 2001 and len(http.calls) == 2
    # The next page starts at the last fill's own millisecond.
    assert http.calls[1][1]["startTime"] == full[-1]["time"]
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
