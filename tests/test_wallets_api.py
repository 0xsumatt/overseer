from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from storage.mock import _MOCK_LIGHTER_OWNERS, MOCK_WALLETS

LABELS = list(dict.fromkeys(w["label"] for w in MOCK_WALLETS))
SHARED = next(label for label in LABELS if sum(w["label"] == label for w in MOCK_WALLETS) > 1)


def test_wallet_share_sums_addresses_sharing_a_label(app, client):
    rows = client.get("/api/wallet-share").get_json()
    assert [row["label"] for row in rows] == LABELS
    shared = next(row for row in rows if row["label"] == SHARED)
    addresses = [w["address"] for w in MOCK_WALLETS if w["label"] == SHARED]
    assert shared["addresses"] == len(addresses) == 2
    volume = {r["wallet"]: r for r in app.extensions["read_storage"].wallet_volume_24h(addresses)}
    assert shared["wallet_notional_24h"] == pytest.approx(sum(float(volume[a]["notional"]) for a in addresses))
    assert shared["fills_24h"] == sum(volume[a]["fills"] for a in addresses)
    assert shared["share_pct"] == pytest.approx(
        shared["wallet_notional_24h"] / shared["venue_notional_24h"] * 100)


async def test_venue_volume_and_wallet_share_count_perps_only_on_postgres(database, migrate, site):
    for migration in ("005", "018"):
        await migrate(migration, plain=True)
    await database.execute("""
        INSERT INTO venue_volume (exchange, ts, volume_total, volume_spot, volume_perp) VALUES
            ('binance', now() - interval '1 hour', 170, 120, 50), ('binance', now(), 180.7, 126.4, 54.3),
            ('bybit', now() - interval '1 hour', 13.5, 1.7, 11.8), ('bybit', now(), 1.8, 1.8, NULL),
            ('lighter', now() - interval '4 hours', 2.3, NULL, 2.3), ('backpack', now(), 0.01, 0.01, NULL),
            ('closed', now() - interval '8 days', 1, NULL, 1);
        INSERT INTO wallet_fills (exchange, market_type, symbol, trade_id, wallet, ts, side, price, amount) VALUES
            ('hyperliquid', 'perp', 'BTC', '1', '0xa', now() - interval '1 hour', 'buy', 50000, 2),
            ('hyperliquid', 'spot', '@107', '2', '0xa', now() - interval '1 hour', 'buy', 25, 1000),
            ('hyperliquid', 'perp', 'BTC', '3', '0xa', now() - interval '25 hours', 'buy', 50000, 1)""")
    # Binance's figures are the sweep's own, whose spot added rupiah and lira up as dollars.
    # The newest one could not read Bybit's perps, so the hour before's stand; Lighter has
    # not answered for too long to say. Backpack's perps were never read: left out, the
    # others' shares would pass for shares of them all.
    assert site.venue_volume() == {
        "binance": Decimal("54.3"), "bybit": Decimal("11.8"), "lighter": None, "backpack": None}
    [filled] = site.wallet_volume_24h(["0xa"])
    assert (filled["notional"], filled["fills"]) == (100_000, 1)


def test_wallet_flows_are_keyed_by_label_with_addresses_summed(app, client):
    flows = client.get("/api/wallet-flows?symbol=BTC&hours=24").get_json()
    assert sorted(flows) == sorted(LABELS)
    shared = flows[SHARED]
    assert shared and [p["time"] for p in shared] == sorted({p["time"] for p in shared})
    addresses = [w["address"] for w in MOCK_WALLETS if w["label"] == SHARED]
    since = datetime.now(timezone.utc) - timedelta(hours=24)
    expected: dict[int, float] = {}
    for r in app.extensions["read_storage"].wallet_flows("BTC", addresses, since):
        time = int(r["bucket"].timestamp())
        expected[time] = expected.get(time, 0.0) + float(r["net"])
    common = {p["time"]: p["net"] for p in shared}.keys() & expected.keys()
    assert len(common) >= len(shared) - 1     # the windows may straddle a bucket edge
    for point in shared:
        if point["time"] in common:
            assert point["net"] == pytest.approx(expected[point["time"]])


def test_large_trades_newest_first_with_venues_labels_and_explorers(client):
    data = client.get("/api/large-trades").get_json()
    assert data["hours"] == 24 and data["limit"] == 100
    trades = data["trades"]
    assert 0 < len(trades) <= 100
    tracked = {(w["venue"], w["address"]): w["label"] for w in MOCK_WALLETS}
    parties = [(t["exchange"], p) for t in trades for p in (t["buyer"], t["seller"])]
    assert any(p["label"] for _, p in parties) and any(p["label"] is None for _, p in parties)
    for exchange, p in parties:
        assert p["label"] == tracked.get((exchange, p["account"]))
        if exchange == "hyperliquid":
            assert p["url"] == f"https://app.hyperliquid.xyz/explorer/address/{p['account']}"
        else:
            assert p["url"] == f"https://app.lighter.xyz/explorer/accounts/{p['account']}"

    trades = client.get("/api/large-trades?limit=500").get_json()["trades"]
    xyz = next(t for t in trades if t["symbol"].startswith("xyz:"))
    assert xyz["venue"] == "hyperliquid:xyz"
    assert next(t for t in trades if t["symbol"] == "xyz:NVDA")["asset"] == "NVDA"
    assert next(t for t in trades if t["exchange"] == "lighter")["venue"] == "lighter"
    assert next(t for t in trades if t["symbol"] == "kPEPE")["asset"] is None


def test_lighter_accounts_carry_their_owner_address_once_looked_up(client):
    # A pool's zero address names no one, so it is left out like an account
    # not looked up yet; Hyperliquid accounts are addresses already.
    owners = {account: address for account, address in _MOCK_LIGHTER_OWNERS.items() if int(address, 16)}
    trades = client.get("/api/large-trades?hours=168&limit=500").get_json()["trades"]
    parties = [(t["exchange"], p) for t in trades for p in (t["buyer"], t["seller"])]
    assert any(p["address"] for exchange, p in parties if exchange == "lighter")
    for exchange, p in parties:
        assert p["address"] == (owners.get(p["account"]) if exchange == "lighter" else None)
    tracked = {(w["venue"], w["address"]): w["label"] for w in MOCK_WALLETS}
    for a in client.get("/api/large-trade-accounts?hours=168&limit=100").get_json()["accounts"]:
        assert a["address"] == (owners.get(a["account"]) if a["exchange"] == "lighter" else None)
        assert a["label"] == tracked.get((a["exchange"], a["account"]))


@pytest.mark.parametrize("query,hours,limit", [
    ("hours=0&limit=0", 1, 1),
    ("hours=100000&limit=100000", 24 * 7, 500),
    ("hours=48&limit=5", 48, 5),
])
def test_large_trades_bounds_its_parameters(client, query, hours, limit):
    data = client.get(f"/api/large-trades?{query}").get_json()
    assert (data["hours"], data["limit"]) == (hours, limit)
    assert len(data["trades"]) <= limit


def test_large_trade_sides_total_the_window_not_the_page(client):
    every = client.get("/api/large-trades?limit=500").get_json()
    page = client.get("/api/large-trades?limit=1").get_json()
    assert page["sides"] == every["sides"]
    for side in ("buy", "sell"):
        rows = [t for t in every["trades"] if t["side"] == side]
        assert every["sides"][side]["count"] == len(rows)
        assert every["sides"][side]["notional"] == pytest.approx(sum(t["notional"] for t in rows))



def test_wallet_fills_sum_addresses_sharing_a_label_most_active_first(app, client):
    data = client.get("/api/wallet-fills").get_json()
    assert data["days"] == 7
    assert [w["label"] for w in data["wallets"]] == LABELS
    shared = next(w for w in data["wallets"] if w["label"] == SHARED)
    addresses = [w["address"] for w in MOCK_WALLETS if w["label"] == SHARED]
    assert shared["addresses"] == len(addresses) == 2
    since = datetime.now(timezone.utc) - timedelta(days=7)
    expected: dict[tuple[str, str], list[float]] = {}
    for r in app.extensions["read_storage"].wallet_fills(addresses, since):
        total = expected.setdefault((r["symbol"], r["side"]), [0, 0.0])
        total[0] += r["fills"]
        total[1] += float(r["total_amount"])
    rows = shared["rows"]
    assert {(r["symbol"], r["side"]): r["fills"] for r in rows} == {k: v[0] for k, v in expected.items()}
    for r in rows:
        assert r["total_amount"] == pytest.approx(expected[(r["symbol"], r["side"])][1])
    assert [r["fills"] for r in rows] == sorted((r["fills"] for r in rows), reverse=True)


def test_wallets_page_has_one_fill_history_card_per_label(client):
    response = client.get("/wallets")
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    for label in LABELS:
        assert html.count(f'data-fill-history="{label}"') == 1
    assert "2 addresses" in html


def test_wallet_feed_is_newest_first_at_or_above_the_minimum(client):
    data = client.get("/api/wallet-feed?min_usd=50000").get_json()
    fills = data["fills"]
    assert (data["min_usd"], data["limit"], data["hours"]) == (50_000, 100, 24)
    assert 0 < len(fills) <= 100
    assert all(f["notional"] >= 50_000 for f in fills)
    times = [f["time"] for f in fills]
    assert times == sorted(times, reverse=True)
    assert len({f["id"] for f in fills}) == len(fills)


def test_wallet_feed_for_one_wallet_covers_all_its_addresses_and_nothing_else(client):
    fills = client.get(f"/api/wallet-feed?wallet={SHARED}&min_usd=0&limit=200").get_json()["fills"]
    addresses = {w["address"] for w in MOCK_WALLETS if w["label"] == SHARED}
    assert {f["label"] for f in fills} == {SHARED}
    assert {f["account"] for f in fills} == addresses


@pytest.mark.parametrize("query", ["wallet=Nobody", "min_usd=lots", "min_usd=nan", "limit=x"])
def test_wallet_feed_rejects_bad_parameters(client, query):
    assert client.get(f"/api/wallet-feed?{query}").status_code == 400


def test_wallet_maker_taker_sums_addresses_and_compares_the_last_hour(app, client):
    data = client.get("/api/wallet-maker-taker").get_json()
    assert [w["label"] for w in data["wallets"]] == LABELS
    shared = next(w for w in data["wallets"] if w["label"] == SHARED)
    assert shared["addresses"] == 2
    # The last hour is the newest four 15-minute buckets of both addresses,
    # counted from the API's own newest bucket.
    addresses = [w["address"] for w in MOCK_WALLETS if w["label"] == SHARED]
    rows = app.extensions["read_storage"].wallet_taker_mix(addresses, datetime.now(timezone.utc) - timedelta(hours=2))
    last = shared["series"][-1]["time"]
    recent = [r for r in rows if last - 3 * 900 <= r["bucket"].timestamp() <= last]
    assert shared["recent"]["fills"] == sum(r["fills"] for r in recent)
    assert shared["recent"]["notional"] == pytest.approx(sum(float(r["notional"]) for r in recent))
    for wallet in data["wallets"]:
        assert len(wallet["series"]) == 96
        assert wallet["series"][-1]["share_pct"] == pytest.approx(wallet["recent"]["share_pct"])
        assert wallet["status"] in {"taking", "making", "steady", "quiet"}
    # The mock's Wintermute takes far more over the last hour, most of it in BTC.
    shifted = next(w for w in data["wallets"] if w["label"] == "Wintermute")
    assert shifted["status"] == "taking"
    assert shifted["taking"][0]["symbol"] == "BTC"


def test_large_trade_accounts_are_cached_for_an_hour_even_against_no_cache(client, monkeypatch):
    clock = [1_000.0]
    monkeypatch.setattr("web.cache.time", lambda: clock[0])
    path = "/api/large-trade-accounts?hours=24&limit=25"
    first = client.get(path)
    refreshed = client.get(path, headers={"Cache-Control": "no-cache"})
    assert (first.headers["X-Overseer-Cache"], refreshed.headers["X-Overseer-Cache"]) == ("MISS", "HIT")
    assert refreshed.get_json()["as_of"] == first.get_json()["as_of"]
    assert first.headers["Cache-Control"] == "public, max-age=3600, stale-while-revalidate=3600"
    clock[0] += 3_599
    assert client.get(path).headers["X-Overseer-Cache"] == "HIT"
    clock[0] += 2
    assert client.get(path).headers["X-Overseer-Cache"] == "MISS"


def test_fill_history_and_asset_list_share_one_read_an_hour(app, client, monkeypatch):
    clock = [1_000.0]
    monkeypatch.setattr("web.cache.monotonic", lambda: clock[0])
    store = app.extensions["read_storage"]
    reads = []
    original = store.wallet_fills
    monkeypatch.setattr(store, "wallet_fills", lambda *args: reads.append(args) or original(*args))

    first = client.get("/api/wallet-fills").get_json()
    assert client.get("/wallets").status_code == 200
    forced = client.get("/api/wallet-fills", headers={"Cache-Control": "no-cache"}).get_json()
    assert len(reads) == 1 and forced["as_of"] == first["as_of"]

    clock[0] += 3_601
    assert client.get("/wallets").status_code == 200
    assert len(reads) == 2
