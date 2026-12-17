from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal as D

import pytest

from core.enums import Exchange
from core.positions import CurrencyAmount, Position, PositionReadError, PositionSnapshot
from scheduler.jobs import snapshot_positions
from storage.mock import MOCK_WALLETS
from web import create_app

LABELS = list(dict.fromkeys(w["label"] for w in MOCK_WALLETS))
SHARED = next(label for label in LABELS if sum(w["label"] == label for w in MOCK_WALLETS) > 1)


def position(symbol: str, quantity: str) -> Position:
    return Position(symbol=symbol, quantity=D(quantity), quote_currency="USDC", settlement_currency="USDC",
                    collateral_currencies=("USDC",), mark_price=D("100"), entry_price=D("90"),
                    unrealized_pnl=D("10"))


class FakeReader:
    def __init__(self, snapshots: dict) -> None:
        self.snapshots = snapshots

    async def fetch_positions(self, address: str) -> PositionSnapshot:
        answer = self.snapshots[address]
        if isinstance(answer, Exception):
            raise answer
        return answer


class FakeStorage:
    def __init__(self) -> None:
        self.positions = []
        self.accounts = []

    async def write_wallet_positions(self, records) -> int:
        self.positions.extend(records)
        return len(records)

    async def write_wallet_accounts(self, records) -> int:
        self.accounts.extend(records)
        return len(records)


@pytest.mark.asyncio
async def test_snapshot_keeps_flat_accounts_and_skips_unreadable_ones() -> None:
    reader = FakeReader({
        "0xa": PositionSnapshot(positions=[position("BTC", "-2"), position("xyz:NVDA", "5")],
                                equity=[CurrencyAmount("USDC", D("1000")), CurrencyAmount("USDH", D("50"))]),
        "0xb": PositionSnapshot(),                                  # flat, unified: no equity
        "0xc": PositionReadError("Hyperliquid account read failed."),
    })
    storage = FakeStorage()

    outcome = await snapshot_positions("hyperliquid", Exchange.HYPERLIQUID, reader, ("0xa", "0xb", "0xc"), storage)

    assert [(p.wallet, p.symbol, p.size) for p in storage.positions] == [
        ("0xa", "BTC", D("-2")), ("0xa", "xyz:NVDA", D("5"))]
    assert [(a.wallet, a.equity, a.positions) for a in storage.accounts] == [
        ("0xa", D("1050"), 2), ("0xb", None, 0)]
    assert len({p.ts for p in storage.positions} | {a.ts for a in storage.accounts}) == 1
    assert outcome.job_id == "positions:hyperliquid" and outcome.status == "ok"
    assert outcome.error.startswith("partial: 0xc:")


@pytest.mark.asyncio
async def test_no_readable_account_fails_the_snapshot() -> None:
    reader = FakeReader({"1": PositionReadError("Lighter account read failed.")})
    storage = FakeStorage()

    outcome = await snapshot_positions("lighter", Exchange.LIGHTER, reader, ("1",), storage)

    assert outcome.status == "fail" and not storage.accounts


@pytest.fixture
def app(monkeypatch):
    monkeypatch.setenv("OVERSEER_MOCK", "1")
    monkeypatch.setenv("FLASK_SECRET_KEY", "positions-test")
    app = create_app()
    app.config["TESTING"] = True
    return app


def test_positions_sum_a_wallets_addresses_and_compare_with_an_hour_earlier(app) -> None:
    store = app.extensions["read_storage"]
    data = app.test_client().get("/api/wallet-positions").get_json()
    assert [w["label"] for w in data["wallets"]] == LABELS
    shared = next(w for w in data["wallets"] if w["label"] == SHARED)
    addresses = [w["address"] for w in MOCK_WALLETS if w["label"] == SHARED]

    now = datetime.now(timezone.utc)
    latest = store.wallet_accounts_between(addresses, now - timedelta(days=1), now)
    earlier = store.wallet_accounts_between(addresses, now - timedelta(minutes=75), now - timedelta(hours=1))
    sizes, before = {}, {}
    for target, snapshots in ((sizes, latest), (before, earlier)):
        for r in store.wallet_positions_at([(a["exchange"], a["wallet"], a["ts"]) for a in snapshots]):
            target[r["symbol"]] = target.get(r["symbol"], 0.0) + float(r["size"])

    rows = {r["symbol"]: r for r in shared["rows"]}
    assert set(rows) == set(sizes) | set(before)               # closed markets show at zero
    for symbol, row in rows.items():
        assert row["size"] == pytest.approx(sizes.get(symbol, 0.0))
        assert row["change_size"] == pytest.approx(sizes.get(symbol, 0.0) - before.get(symbol, 0.0))
        if row["size"]:
            assert row["notional"] == pytest.approx(row["size"] * row["mark"])
    # One address reports no equity while holding positions: the rest is
    # summed and marked partial, and there is no leverage to give.
    reported = [float(a["equity"]) for a in latest if a["equity"] is not None]
    assert shared["equity"] == pytest.approx(sum(reported)) and shared["equity_partial"]
    assert shared["leverage"] is None
    assert shared["net"] == pytest.approx(shared["long"] - shared["short"])
    notionals = [abs(r["notional"] or 0) for r in shared["rows"]]
    assert notionals == sorted(notionals, reverse=True)

    single = next(w for w in data["wallets"] if w["label"] != SHARED and w["equity"])
    assert single["leverage"] == pytest.approx(single["gross"] / single["equity"])


def test_position_history_sums_addresses_and_rejects_a_bad_window(app) -> None:
    client = app.test_client()
    history = client.get("/api/wallet-position-history?symbol=BTC&hours=6").get_json()
    assert sorted(history) == sorted(LABELS)
    store = app.extensions["read_storage"]
    addresses = [w["address"] for w in MOCK_WALLETS if w["label"] == SHARED]
    last = history[SHARED][-1]
    rows = store.wallet_position_history("BTC", addresses, datetime.fromtimestamp(last["time"], tz=timezone.utc))
    assert last["size"] == pytest.approx(sum(float(r["size"]) for r in rows
                                             if int(r["ts"].timestamp()) == last["time"]))
    assert client.get("/api/wallet-position-history?symbol=BTC&hours=week").status_code == 400
