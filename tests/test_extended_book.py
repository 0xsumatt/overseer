"""Extended's order book, kept from its stream; a local stand-in plays Extended."""
from __future__ import annotations

import asyncio
import json
import time
from decimal import Decimal as D

import pytest
from picows import WSListener, WSMsgType, ws_create_server

from data_collection.exchanges.extended import ExtendedScraper


def snapshot(seq=1, *, age=55, bids=(("100", "1"), ("99", "2")), asks=(("101", "1"), ("102", "2"))):
    rows = ([{"p": price, "q": size} for price, size in side] for side in (bids, asks))
    return {"type": "SNAPSHOT", "seq": seq, "ts": int((time.time() - age) * 1000),
            "data": {"t": "SNAPSHOT", "m": "BTC-USD", **dict(zip("ba", rows))}}


def change(seq, *, bids=(), asks=(), market="BTC-USD"):
    """Levels by their new size; `q` is the difference, which must not be read as one."""
    rows = ([{"p": price, "q": "-0.5", "c": size} for price, size in side] for side in (bids, asks))
    return {"type": "DELTA", "seq": seq, "ts": int(time.time() * 1000),
            "data": {"t": "DELTA", "m": market, **dict(zip("ba", rows))}}


class Connection(WSListener):
    """Sends all it has on connection, as Extended does, then answers pings."""

    def __init__(self, exchange):
        self.exchange = exchange

    def on_ws_connected(self, transport):
        self.exchange.open.append(transport)
        self.exchange.send(*self.exchange.opening)
        if self.exchange.hang_up:
            transport.disconnect()

    def on_ws_disconnected(self, transport):
        self.exchange.open.remove(transport)


class Exchange:
    """What a new connection is sent, the connections made and those still open."""

    hang_up = False

    def __init__(self, *opening):
        self.opening, self.asked, self.open = opening, [], []

    def connect(self, request):
        self.asked.append((request.path.decode(), request.headers.get("User-Agent")))
        return Connection(self)

    def send(self, *messages):
        for message in messages:
            self.open[-1].send(WSMsgType.TEXT, json.dumps(message).encode())


@pytest.fixture
async def start(monkeypatch):
    """Starts a stand-in exchange and an adapter that reads from it."""
    monkeypatch.setattr(ExtendedScraper, "BOOK_TIMEOUT", 0.6)
    running = []

    async def begin(*opening):
        exchange = Exchange(*opening)
        server = await ws_create_server(exchange.connect, "127.0.0.1", 0)
        monkeypatch.setattr(ExtendedScraper, "WS_URL", f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}/v1")
        scraper = ExtendedScraper()
        running.append((server, scraper))
        return exchange, scraper

    yield begin
    for server, scraper in running:
        await scraper.aclose()
        server.close()


async def bids(scraper):
    return sorted((await scraper.fetch_book("BTC-USD"))["bid"])


async def test_a_book_is_the_old_snapshot_and_every_change_since(start):
    # The best bid goes, a better one arrives and the best ask grows.
    exchange, scraper = await start(
        snapshot(), change(2, bids=[("100", "0")], asks=[("101", "3")]), change(3, bids=[("100.5", "4")]))
    book = await scraper.fetch_book("BTC-USD")
    assert sorted(book["bid"]) == [(D("99"), D("2")), (D("100.5"), D("4"))]
    assert sorted(book["ask"]) == [(D("101"), D("3")), (D("102"), D("2"))]
    quote = await scraper.fetch_bbo("BTC-USD")
    assert (quote.bid_price, quote.bid_size, quote.ask_price, quote.ask_size) == (D("100.5"), D("4"), D("101"), D("3"))
    # Extended refuses a connection that names no client.
    assert exchange.asked == [("/v1/orderbooks/BTC-USD", "overseer/0.1")]


async def test_a_book_stays_current_between_reads_on_one_connection(start):
    exchange, scraper = await start(snapshot(bids=[("100", "1")]))
    assert await bids(scraper) == [(D("100"), D("1"))]          # a quiet market: only its snapshot
    exchange.send(change(2, bids=[("100.5", "4")]))
    assert await bids(scraper) == [(D("100"), D("1")), (D("100.5"), D("4"))]
    exchange.send(snapshot(3, age=0, bids=[("105", "1")]), change(4, bids=[("105.5", "2")]))
    assert await bids(scraper) == [(D("105"), D("1")), (D("105.5"), D("2"))]
    assert len(exchange.asked) == 1


@pytest.mark.parametrize("opening,error", [
    ((snapshot(), change(3, bids=[("100.5", "4")])), "out of sequence"),
    ((snapshot(), change(2, market="ETH-USD")), "out of sequence"),
    ((change(1, bids=[("100.5", "4")]),), "out of sequence"),
    ((snapshot(age=600),), "stalled"),
])
async def test_a_broken_stream_never_passes_for_a_current_book(start, opening, error):
    _exchange, scraper = await start(*opening)
    with pytest.raises(RuntimeError, match=error):
        await scraper.fetch_book("BTC-USD")


async def test_a_closed_or_silent_stream_is_an_error(start):
    exchange, scraper = await start(snapshot())
    exchange.hang_up = True
    with pytest.raises(ConnectionError, match="closed"):
        await scraper.fetch_book("BTC-USD")
    _exchange, scraper = await start()
    with pytest.raises(TimeoutError):
        await scraper.fetch_book("BTC-USD")


@pytest.mark.parametrize("break_it", [
    lambda exchange: exchange.open[-1].disconnect(),
    lambda exchange: exchange.send(change(7, bids=[("999", "1")])),
])
async def test_a_stream_lost_between_reads_is_opened_again(start, break_it):
    exchange, scraper = await start(snapshot(bids=[("100", "1")]))
    await bids(scraper)
    exchange.opening = (snapshot(bids=[("110", "1")]),)
    break_it(exchange)
    assert await bids(scraper) == [(D("110"), D("1"))]
    assert len(exchange.asked) == 2


async def test_a_book_nobody_reads_is_closed(start, monkeypatch):
    monkeypatch.setattr(ExtendedScraper, "KEEP_OPEN", 0.15)
    exchange, scraper = await start(snapshot())
    for _ in range(3):
        await bids(scraper)
        await asyncio.sleep(0.1)                                # each read keeps it open longer
    assert len(exchange.asked) == len(exchange.open) == 1
    await asyncio.sleep(0.2)
    assert exchange.open == []
