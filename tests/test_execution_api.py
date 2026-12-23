from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import time

from aiosonic.exceptions import BaseTimeout
import pytest

from core import execution_fees
from core.execution import BookLevel, DepthBook
from data_collection.http import HttpError
from data_collection.execution_reader import ExecutionReader

D = Decimal


def schedule(base, vip):
    return {"label": "Test venue", "default_tier": "base", "source_url": "https://example.invalid/fees",
            "checked_at": "2026-10-12", "notes": [], "tiers": [
                {"id": "base", "label": "Base", "taker_bps": base},
                {"id": "vip_1", "label": "VIP 1", "taker_bps": vip},
            ]}


class SnapshotReader:
    ask = D("100")
    add_unknown = False

    def capture(self, listings):
        now = datetime.now(timezone.utc)
        def depth(venue, bid, ask, currency="USD"):
            return DepthBook(venue, listings[venue], currency, now,
                             (BookLevel(D(bid), D("2000000")),),
                             (BookLevel(D(ask), D("2000000")),))
        books = [depth("binance_perp", "99", self.ask),
                 depth("bybit_perp", "99.002", self.ask + D("0.01"))]
        if self.add_unknown:
            books.append(depth("rise", "99", "100", "USDC"))
        return {"books": books, "errors": {}, "completed_at": now, "fx": {"rates": {"USD": "1", "USDC": "0.9"},
                "ts": now.isoformat(), "source": "Controlled FX", "source_url": "https://example.invalid/fx", "error": None}}


@pytest.fixture
def setup(app, monkeypatch):
    monkeypatch.setattr(execution_fees, "FEE_SCHEDULES", {
        "binance_perp": schedule("5", "1"), "bybit_perp": schedule("5.5", "3"),
    })
    reader = app.extensions["execution_reader"] = SnapshotReader()
    return app.test_client(), reader


def rows(payload):
    return {row["venue"]: row for row in payload["venues"]}


@pytest.mark.parametrize("side", ["buy", "sell"])
def test_native_vip_selection_changes_actual_fee_adjusted_winner(setup, side):
    client, _ = setup
    base = client.post("/api/execution", json={"asset": "BTC", "side": side}).get_json()
    vip = client.post("/api/execution", json={"asset": "BTC", "side": side, "fees": {"bybit_perp": "vip_1"}}).get_json()
    assert rows(base)["binance_perp"]["estimates"][0]["best"]
    assert not rows(base)["bybit_perp"]["estimates"][0]["best"]
    assert rows(vip)["bybit_perp"]["estimates"][0]["best"]
    assert not rows(vip)["binance_perp"]["estimates"][0]["best"]
    gross = D("100.01") if side == "buy" else D("99.002")
    factor = D("1.0003") if side == "buy" else D("0.9997")
    cell = rows(vip)["bybit_perp"]["estimates"][0]
    assert abs(D(cell["effective_price_usd"]) - gross * factor) < D("1e-30")


def test_manual_refresh_returns_new_book_price_without_response_cache(setup):
    client, reader = setup
    first = client.post("/api/execution", json={"asset": "BTC", "side": "buy"})
    reader.ask = D("102")
    refreshed = client.post("/api/execution", json={"asset": "BTC", "side": "buy"})
    before = rows(first.get_json())["binance_perp"]["estimates"][0]
    after = rows(refreshed.get_json())["binance_perp"]["estimates"][0]
    assert D(before["effective_price_usd"]) == D("100.05")
    assert D(after["effective_price_usd"]) == D("102.051")
    assert "no-store" in refreshed.headers["Cache-Control"]
    assert "X-Overseer-Cache" not in refreshed.headers


def test_unverified_public_fee_remains_gross_only_not_free_or_best(setup, monkeypatch):
    client, reader = setup
    reader.add_unknown = True
    monkeypatch.setitem(execution_fees.FEE_SCHEDULES, "rise", schedule(None, None))
    payload = client.post("/api/execution", json={"asset": "BTC", "side": "buy"}).get_json()
    cell = rows(payload)["rise"]["estimates"][0]
    assert cell["status"] == "fee_unknown" and cell["complete"]
    assert D(cell["average_price_usd"]) == 90
    assert cell["effective_price_usd"] is None and cell["fee_usd"] is None and not cell["best"]


def test_round_trip_ranks_the_whole_trade_and_follows_fee_tiers(setup):
    client, _ = setup
    base = client.post("/api/execution", json={"asset": "BTC", "side": "buy_sell"}).get_json()
    assert (base["side"], base["hold_hours"]) == ("buy_sell", 0)
    cell = rows(base)["binance_perp"]["estimates"][0]
    # Bought at 100 plus 5 bps, sold at 99 less 5 bps.
    assert abs(D(cell["total_cost_usd"]) - D(cell["quantity"]) * (D("100.05") - D("98.9505"))) < D("1e-24")
    assert cell["best"] and not rows(base)["bybit_perp"]["estimates"][0]["best"]
    vip = client.post("/api/execution", json={
        "asset": "BTC", "side": "sell_buy", "fees": {"bybit_perp": "vip_1"}}).get_json()
    assert rows(vip)["bybit_perp"]["estimates"][0]["best"]


def test_traditional_assets_are_priced_at_each_venues_rate_for_their_class(setup, monkeypatch):
    client, _ = setup
    # Bybit's own equity schedule undercuts its crypto rate, and Binance's.
    bybit = schedule("5.5", "3")
    bybit["tiers"][0]["class_taker_bps"] = {"equity": "1"}
    monkeypatch.setitem(execution_fees.FEE_SCHEDULES, "bybit_perp", bybit)
    crypto = rows(client.post("/api/execution", json={"asset": "BTC", "side": "buy"}).get_json())
    equity = rows(client.post("/api/execution", json={"asset": "NVDA", "side": "buy"}).get_json())
    assert crypto["bybit_perp"]["fee"]["taker_bps"] == "5.5" and crypto["binance_perp"]["estimates"][0]["best"]
    assert equity["bybit_perp"]["fee"]["taker_bps"] == "1" and equity["bybit_perp"]["estimates"][0]["best"]
    assert D(equity["bybit_perp"]["estimates"][0]["effective_price_usd"]) == D("100.01") * D("1.0001")


def test_token_discount_lowers_the_rates_it_serves_and_can_change_the_winner(setup, monkeypatch):
    client, _ = setup
    monkeypatch.setattr(execution_fees, "DISCOUNT_PROGRAMS", {"token": {
        "label": "Token staking", "applies": "Test venue", "default_level": "none", "levels": [
            {"id": "none", "label": "No stake", "discount_pct": "0"},
            {"id": "half", "label": "Half off", "discount_pct": "50"},
        ]}})
    monkeypatch.setitem(execution_fees.FEE_SCHEDULES["bybit_perp"], "discount", {"program": "token", "tiers": ["base"]})
    staked = rows(client.post("/api/execution", json={
        "asset": "BTC", "side": "buy", "discounts": {"token": "half"}}).get_json())
    # 5.5 bps halved puts Bybit's 100.01 ask under Binance's 100 at 5 bps.
    assert D(staked["bybit_perp"]["fee"]["taker_bps"]) == D("2.75") and staked["bybit_perp"]["estimates"][0]["best"]
    assert staked["bybit_perp"]["fee"]["discount"]["level"] == "half"
    assert staked["binance_perp"]["fee"]["discount"] is None
    # The discount serves only the tiers the venue grants it on.
    vip = rows(client.post("/api/execution", json={
        "asset": "BTC", "side": "buy", "fees": {"bybit_perp": "vip_1"}, "discounts": {"token": "half"}}).get_json())
    assert D(vip["bybit_perp"]["fee"]["taker_bps"]) == 3 and vip["bybit_perp"]["fee"]["discount"] is None


@pytest.mark.parametrize("hold,method,basis,steps", [
    (24, "current_funding_rates", "current", 1),
    (168, "settled_funding_rates", "previous_24h", 3),
])
def test_held_trades_rank_after_funding_and_unreadable_funding_ranks_nothing(setup, monkeypatch, hold, method, basis, steps):
    client, _ = setup
    store = client.application.extensions["read_storage"]
    now = datetime.now(timezone.utc)
    # Binance longs pay 0.04% every 8 hours; Bybit's funding is flat.
    rates = {"binance": D("0.0004"), "bybit": D("0")}
    monkeypatch.setattr(store, method, lambda exchanges, symbols, *since: [
        {"exchange": exchange, "symbol": "BTC/USDT", "ts": now - timedelta(hours=8 * step),
         "rate": rate, "interval_hours": 8}
        for exchange, rate in rates.items() for step in range(steps)])
    long = client.post("/api/execution", json={"asset": "BTC", "side": "buy", "hold_hours": hold}).get_json()
    binance, bybit = rows(long)["binance_perp"], rows(long)["bybit_perp"]
    assert binance["funding"]["basis"] == basis
    assert D(binance["funding"]["cost_bps"]) == D("0.0004") / 8 * hold * 10000
    assert bybit["estimates"][0]["best"] and not binance["estimates"][0]["best"]
    short = client.post("/api/execution", json={"asset": "BTC", "side": "sell", "hold_hours": hold}).get_json()
    assert D(rows(short)["binance_perp"]["funding"]["cost_bps"]) == -D(binance["funding"]["cost_bps"])

    def unreadable(*_args):
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(store, method, unreadable)
    failed = client.post("/api/execution", json={"asset": "BTC", "side": "buy", "hold_hours": hold}).get_json()
    for row in failed["venues"]:
        assert row["status"] == "funding_unknown"
        assert row["funding"]["unavailable"] == "Funding data could not be read"
        assert all(not cell["best"] and cell["effective_price_usd"] is not None for cell in row["estimates"])


@pytest.mark.parametrize("body", [
    {"asset": "NOT_CONFIGURED", "side": "buy"},
    {"asset": "BTC", "side": "long"},
    {"asset": "BTC", "side": ["buy"]},
    {"asset": "BTC", "side": "buy", "fees": []},
    {"asset": "BTC", "side": "buy", "fees": {"binance_perp": "invented_tier"}},
    {"asset": "BTC", "side": "buy", "fees": {"unsupported": "base"}},
    {"asset": "BTC", "side": "buy", "discounts": []},
    {"asset": "BTC", "side": "buy", "discounts": {"hype_staking": "invented_level"}},
    {"asset": "BTC", "side": "buy", "discounts": {"unsupported": "none"}},
    {"asset": "BTC", "side": "buy", "account": "not an account-reading endpoint"},
    {"asset": "BTC", "side": "buy", "hold_hours": 12},
    {"asset": "BTC", "side": "buy", "hold_hours": True},
    {"asset": "BTC", "side": "buy", "hold_hours": "24"},
])
def test_unknown_coin_side_and_fee_assumptions_are_rejected(setup, body):
    client, _ = setup
    response = client.post("/api/execution", json=body)
    assert response.status_code == 400 and "no-store" in response.headers["Cache-Control"]


@pytest.fixture
def public_reader(setup):
    client, _ = setup
    readers = []

    def install(fetch, *, fx_error=None):
        class Provider:
            async def fetch(self, venue, symbol):
                return await fetch(venue, symbol)

        class ReferenceFX:
            async def get_json(self, url, **kwargs):
                if fx_error is not None:
                    raise fx_error
                return {"data": {"currency": "USD", "rates": {"USDC": "1", "USDT": "1"}}}

            async def aclose(self):
                pass

        class OfflineReader(ExecutionReader):
            async def _ensure_clients(self):
                if self._provider is None:
                    self._provider = Provider()
                    self._clients = {"fx": ReferenceFX()}

        reader = OfflineReader()
        # Keep production budget proportions but avoid multi-second suite waits.
        reader.individual_timeout *= 0.05
        readers.append(reader)
        client.application.extensions["execution_reader"] = reader
        return reader

    yield client, install
    for reader in readers:
        reader.close()


def public_book(venue, symbol, currency="USD"):
    return DepthBook(venue, symbol, currency, datetime.now(timezone.utc),
                     (BookLevel(D("99"), D("2000000")),),
                     (BookLevel(D("100"), D("2000000")),))


def test_hanging_provider_preserves_healthy_rows_and_finishes_cancellation(public_reader):
    client, install = public_reader
    cleaned = []
    calls = {}

    async def fetch(venue, symbol):
        calls[venue] = calls.get(venue, 0) + 1
        if venue == "bybit_perp":
            try:
                await asyncio.Event().wait()
            finally:
                await asyncio.sleep(0.01)
                cleaned.append(venue)
        return public_book(venue, symbol)

    reader = install(fetch)
    reader.individual_timeout = 0.03
    reader.share_seconds = 0
    started = time.monotonic()
    response = client.post("/api/execution", json={"asset": "BTC", "side": "buy"})
    assert time.monotonic() - started < 1
    assert response.status_code == 200
    result = rows(response.get_json())
    assert result["binance_perp"]["estimates"][0]["complete"]
    failed = result["bybit_perp"]
    assert failed["status"] == "unavailable"
    assert all(not cell["best"] and cell["effective_price_usd"] is None for cell in failed["estimates"])
    assert cleaned == ["bybit_perp"]
    assert all(count == 1 for count in calls.values())
    # A completed timeout must not keep its caller's place.
    again = client.post("/api/execution", json={"asset": "BTC", "side": "buy"})
    assert again.status_code == 200
    assert rows(again.get_json())["binance_perp"]["estimates"][0]["complete"]
    assert cleaned == ["bybit_perp", "bybit_perp"]


@pytest.mark.parametrize("status, cause", [
    (503, None),
    (429, None),
    (None, BaseTimeout),
    (None, ConnectionError),
])
def test_upstream_failures_are_safe_and_do_not_hide_healthy_rows(public_reader, status, cause):
    client, install = public_reader
    secret = "https://private.invalid/depth?token=credential"
    calls = {}

    async def fetch(venue, symbol):
        calls[venue] = calls.get(venue, 0) + 1
        if venue == "bybit_perp":
            error = HttpError(status, secret, body="private upstream payload")
            if cause is not None:
                raise error from cause(secret)
            raise error
        return public_book(venue, symbol)

    install(fetch)
    response = client.post("/api/execution", json={"asset": "BTC", "side": "buy"})
    assert response.status_code == 200
    result = rows(response.get_json())
    assert result["binance_perp"]["estimates"][0]["complete"]
    if status is not None:
        assert str(status) in result["bybit_perp"]["error"]
    assert result["bybit_perp"]["status"] == "unavailable"
    assert all(not cell["best"] and cell["effective_price_usd"] is None
               for cell in result["bybit_perp"]["estimates"])
    assert "private.invalid" not in response.get_data(as_text=True)
    assert "private upstream payload" not in response.get_data(as_text=True)
    assert all(count == 1 for count in calls.values())


@pytest.mark.parametrize("status, cause", [
    (502, None),
    (None, BaseTimeout),
])
def test_reference_fx_failures_are_safe_without_inventing_rates(public_reader, status, cause):
    client, install = public_reader
    error = HttpError(status, "private transport message", body="private upstream payload")
    if cause is not None:
        error.__cause__ = cause("private transport message")

    async def fetch(venue, symbol):
        return public_book(venue, symbol, "USDC")

    install(fetch, fx_error=error)
    response = client.post("/api/execution", json={"asset": "BTC", "side": "buy"})
    assert response.status_code == 200
    payload = response.get_json()
    if status is not None:
        assert str(status) in payload["fx"]["error"]
    assert payload["fx"]["ts"] is None
    assert payload["fx"]["rates"] == {"USD": "1"}
    assert all(not cell["best"] and cell["effective_price_usd"] is None
               for row in payload["venues"] for cell in row["estimates"])
    assert "private transport message" not in response.get_data(as_text=True)
    assert "private upstream payload" not in response.get_data(as_text=True)
