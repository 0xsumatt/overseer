from __future__ import annotations

import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from psycopg.conninfo import make_conninfo

from core import formats
from core.asset_summary import funding_paid, newest_capture, quotes, round_trip
from core.execution_history import history_assets
from fakes import FakeNotifier
from scheduler.jobs import run_usual_costs
from storage.queries import ReadStorage

NOW = datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc)


def _median(venue: str, spread_bps: float | None, *, size: int = 10_000, filled: int = 288,
            fee_factor: float | None = None, problem: str | None = None) -> dict:
    return {"venue": venue, "notional_usd": size, "captures": 288, "filled": filled,
            "spread_bps": spread_bps, "fee_factor": fee_factor, "problem": problem}


def test_a_round_trip_pays_the_gap_once_and_the_asset_class_fee_twice() -> None:
    stock = round_trip(_median("bybit_perp", 1.5, size=100_000), "equity")
    assert (stock.fee_bps, stock.bps, stock.usd) == (2.75, pytest.approx(7.0), pytest.approx(70.0))
    # The same exchange charges crypto twice as much.
    assert round_trip(_median("bybit_perp", 1.5), "crypto").bps == pytest.approx(12.5)


def test_a_hip3_market_pays_its_own_fee_and_has_no_cost_without_it() -> None:
    growth = round_trip(_median("hyperliquid_xyz", 1.0, fee_factor=0.1), "equity")
    assert growth.bps == pytest.approx(1.0 + 2 * 0.9)
    unknown = round_trip(_median("hyperliquid_xyz", 1.0), "equity")
    assert (unknown.usd, unknown.problem) == (None, "fee_unknown")


def test_a_size_filled_in_under_half_the_captures_says_why_instead_of_a_flattering_cost() -> None:
    thin = round_trip(_median("rise", 3.0, filled=143, problem="insufficient_depth"), "crypto")
    assert (thin.usd, thin.problem) == (None, "insufficient_depth")
    assert round_trip(_median("rise", 3.0, filled=144, problem="insufficient_depth"), "crypto").usd is not None
    assert round_trip(_median("extended", None, filled=0, problem="quoted"), "equity").problem == "quoted"


def _fill(venue: str, side: str, price: float | None) -> dict:
    return {"venue": venue, "side": side, "status": "ok" if price else "stale",
            "average_price_usd": price, "fee_factor": None}


def test_price_gaps_are_from_the_middle_exchange_and_the_best_price_counts_the_fee() -> None:
    priced = quotes([
        _fill("lighter", "buy", 100.05), _fill("lighter", "sell", 100.01),        # no fee
        _fill("binance_perp", "buy", 100.01), _fill("binance_perp", "sell", 99.99),    # 5 bps
        _fill("bybit_perp", "buy", 99.96), _fill("bybit_perp", "sell", 99.94),          # 5.5 bps
        _fill("rise", "buy", 98.0), _fill("rise", "sell", None),                   # half a book
    ], "crypto")

    assert {venue: round(quote.gap_bps, 2) for venue, quote in priced.items()} == {
        "lighter": 3.0, "binance_perp": 0.0, "bybit_perp": -5.0}
    # Bybit's price is the lowest and still cheapest after its fee; Binance's is
    # lower than Lighter's, but not once its fee is paid.
    assert sorted(priced, key=lambda venue: priced[venue].buy) == ["bybit_perp", "lighter", "binance_perp"]
    assert priced["binance_perp"].sell == pytest.approx(99.99 * (1 - 5 / 10_000))


def test_one_priced_exchange_has_no_middle_to_be_away_from() -> None:
    [only] = quotes([_fill("lighter", "buy", 10.1), _fill("lighter", "sell", 9.9)], "crypto").values()
    assert (only.mid, only.gap_bps) == (pytest.approx(10.0), None)


def _settled(hours_ago, rate: float = 0.0001, interval_hours: int = 1) -> list[dict]:
    return [{"ts": NOW - timedelta(hours=hours), "rate": rate, "interval_hours": interval_hours}
            for hours in hours_ago]


def test_funding_paid_adds_up_settlements_and_leaves_out_windows_older_than_the_history() -> None:
    paid = funding_paid(_settled(range(8 * 24)), "lighter", (1, 7, 30), NOW)
    assert paid == {1: pytest.approx(0.0024), 7: pytest.approx(0.0168), 30: None}
    # Thirteen hours of hourly payments are not a day's.
    assert funding_paid(_settled(range(13)), "lighter", (1,), NOW) == {1: None}
    # Settling every eight hours, a full day's first payment can come eight hours in.
    assert funding_paid(_settled((1, 9, 17), interval_hours=8), "binance_perp", (1,), NOW) == {
        1: pytest.approx(0.0003)}
    assert funding_paid([], "lighter", (1,), NOW) == {1: None}


def test_an_exchange_that_keeps_a_share_of_funding_costs_a_long_more_either_way() -> None:
    def paid(rate: float) -> float | None:
        return funding_paid(_settled([23], rate), "bullet", (1,), NOW)[1]

    assert paid(0.001) == pytest.approx(0.00105)      # pays 105%
    assert paid(-0.001) == pytest.approx(-0.00095)    # is paid 95%


@pytest.mark.parametrize(("text", "expected"), [
    (formats.usd_cost(1.139), "$1.14"), (formats.usd_cost(99.999), "$100"), (formats.usd_cost(1203.7), "$1,204"),
    (formats.usd_compact(0), "$0"), (formats.usd_compact(999_950), "$1.00M"), (formats.usd_compact(184_300_000), "$184M"),
    (formats.usd_price(87_123.44), "$87,123.4"), (formats.usd_price(140.94), "$140.94"),
    (formats.usd_price(1.2345), "$1.234"), (formats.usd_price(0.0001234), "$0.0001234"),
    (formats.bps(-0.04, 1, True), "0.0 bps"), (formats.bps(-3.21, 1, True), "\u22123.2 bps"),
    (formats.percent(11.04, 1, True), "+11.0%"), (formats.usd(-2.5), "\u2212$2.50"), (formats.percent(None), "\u2014"),
])
def test_server_written_figures_follow_the_formats_the_scripts_use(text, expected) -> None:
    assert text == expected


@pytest.fixture
async def store(database):
    """The site's reads, on an empty schema with the tables they need as plain
    ones: hypertables need TimescaleDB."""
    await database.execute(
        """
        CREATE TABLE execution_samples (
            ts timestamptz, asset text, side text, notional_usd numeric, venue text, status text,
            average_price_usd numeric, book_age_seconds numeric, fee_factor numeric);
        CREATE TABLE depth_snapshots (
            ts timestamptz, asset text, venue text, source text, bucket_bps real, mid numeric, usd_rate numeric,
            bid_reach_bps real, ask_reach_bps real, bids real[], asks real[]);
        CREATE TABLE liquidations (
            exchange text, symbol text, ts timestamptz, side text, price numeric, amount numeric);
        """
    )
    for migration in ("024_usual_costs", "026_usual_gaps"):
        await database.execute(Path(f"migrations/{migration}.sql").read_text())
    schema = await database.fetchval("SELECT current_schema")
    store = ReadStorage(make_conninfo(os.environ["TEST_DATABASE_URL"], options=f"-csearch_path={schema}"), max_size=1)
    yield store
    store._pool.close()


async def test_costs_and_prices_are_read_from_whole_captures_on_postgres(database, storage, store) -> None:
    at = [NOW - timedelta(minutes=minutes) for minutes in (15, 10, 5)]
    rows = []
    for ts, bought, sold in zip(at, (100.03, 100.05, 100.4), (99.97, 99.95, 99.6)):
        rows += [(ts, "BTC", "buy", 10_000, "lighter", "ok", bought, None),
                 (ts, "BTC", "sell", 10_000, "lighter", "ok", sold, None)]
        rows += [(ts, "BTC", "buy", 10_000, "rise", "ok", 100.12, None),
                 (ts, "BTC", "sell", 10_000, "rise", "ok", 100.08, None)]
    # One leg missing is not a round trip, however good the other's price.
    rows += [(at[0], "BTC", "buy", 100_000, "rise", "ok", 101, None),
             (at[0], "BTC", "sell", 100_000, "rise", "insufficient_depth", None, None),
             (at[0], "BTC", "buy", 10_000, "bulk", "ok", 150, None),
             (at[0], "BTC", "sell", 10_000, "bulk", "stale", None, None),
             (at[2], "NVDA", "buy", 10_000, "hyperliquid_xyz", "ok", 200.1, 0.1),
             (at[2], "NVDA", "sell", 10_000, "hyperliquid_xyz", "ok", 199.9, 0.1),
             (NOW - timedelta(days=2), "BTC", "buy", 10_000, "lighter", "ok", 500, None),
             (NOW - timedelta(days=2), "BTC", "sell", 10_000, "lighter", "ok", 1, None)]
    await database.executemany(
        "INSERT INTO execution_samples (ts, asset, side, notional_usd, venue, status, average_price_usd, fee_factor) "
        "VALUES ($1, $2, $3, $4, $5, $6, $7, $8)", rows)

    since = NOW - timedelta(days=1)
    assert (await storage.refresh_usual_costs("BTC", since), await storage.refresh_usual_costs("NVDA", since)) == (4, 1)
    costs = {(row["asset"], row["venue"], row["notional_usd"]): row for row in store.usual_costs(["BTC", "NVDA"])}
    assert len(costs) == 5
    # 6, 10 and 80 bps: the middle one, not an average the last would drag up.
    lighter = costs["BTC", "lighter", 10_000]
    assert (lighter["captures"], lighter["filled"], lighter["spread_bps"]) == (3, 3, pytest.approx(10.0))
    broken = costs["BTC", "rise", 100_000]
    assert (broken["captures"], broken["filled"], broken["spread_bps"], broken["problem"]) == (
        1, 0, None, "insufficient_depth")
    assert costs["NVDA", "hyperliquid_xyz", 10_000]["fee_factor"] == pytest.approx(0.1)

    newest = newest_capture(store.recent_fills(["BTC"], 10_000, since))
    assert {row["ts"] for row in newest} == {at[2]}
    assert {(row["venue"], row["side"]): row["average_price_usd"] for row in newest} == {
        ("lighter", "buy"): 100.4, ("lighter", "sell"): 99.6, ("rise", "buy"): 100.12, ("rise", "sell"): 100.08}
    # Two exchanges sit half their difference, about 5 bps, either side of the
    # middle; BULK, with only a buy price, neither has a place nor moves it.
    gaps = {venue: row["gap_bps"] for (asset, venue, size), row in costs.items() if (asset, size) == ("BTC", 10_000)}
    assert gaps == {"lighter": pytest.approx(-4.9975, abs=1e-3), "rise": pytest.approx(4.9975, abs=1e-3), "bulk": None}
    # Alone on its market, an exchange has nothing to be away from.
    assert costs["NVDA", "hyperliquid_xyz", 10_000]["gap_bps"] is None


async def test_usual_costs_follow_the_last_day_and_are_never_shown_from_another_on_postgres(
        database, storage, store) -> None:
    capture = ("INSERT INTO execution_samples (ts, asset, side, notional_usd, venue, status, average_price_usd) "
               "VALUES ($1, 'BTC', 'buy', 10000, 'lighter', 'ok', $2), ($1, 'BTC', 'sell', 10000, 'lighter', 'ok', $3)")

    async def usual_spread(now: datetime) -> list[float]:
        await storage.refresh_usual_costs("BTC", now - timedelta(days=1))
        return [round(row["spread_bps"], 2) for row in store.usual_costs(["BTC"])]

    await database.execute(capture, NOW, 100.05, 99.95)
    assert await usual_spread(NOW) == [10.0]
    await database.execute(capture, NOW + timedelta(hours=20), 100.2, 99.8)
    assert await usual_spread(NOW + timedelta(hours=20)) == [25.0]      # between the two
    assert await usual_spread(NOW + timedelta(hours=30)) == [40.0]      # the first has left the day
    # With no captures for a day there is nothing to rewrite, and the last
    # figures must not go on passing for today's.
    assert await storage.refresh_usual_costs("BTC", NOW + timedelta(days=3)) == 0
    await database.execute("UPDATE usual_costs SET updated_at = now() - interval '25 hours'")
    assert store.usual_costs(["BTC"]) == []


async def test_a_failed_hourly_refresh_is_reported_and_so_is_the_next_good_one() -> None:
    class Database:
        down = True
        runs: list[tuple] = []

        async def refresh_usual_costs(self, asset: str, since: datetime) -> int:
            if self.down and asset == "ETH":
                raise ConnectionError("database restarting")
            return 30

        def record_job_run(self, *run) -> None:
            self.runs.append(run[:3])

    database, notifier, state = Database(), FakeNotifier(), {}
    await run_usual_costs(database, notifier, state, ["BTC", "ETH", "SOL"])
    database.down = False
    await run_usual_costs(database, notifier, state, ["BTC", "ETH", "SOL"])

    job = "usual_costs:hourly"
    assert database.runs == [(job, "fail", 30), (job, "ok", 90)]
    assert (notifier.failures, notifier.messages) == ([job], [f"recovered {job}"])


async def test_usual_depth_counts_both_sides_near_the_price_in_dollars_on_postgres(database, store) -> None:
    snapshot = ("INSERT INTO depth_snapshots VALUES ($1, 'BTC', $2, 'rest', 1, 100, $3, $4, $5, $6, $7)")
    near = [1.0, 2.0] + [50.0] * 98
    for minutes, scale in ((5, 1.0), (10, 3.0), (15, 2.0)):
        await database.execute(snapshot, NOW - timedelta(minutes=minutes), "lighter", 1, 100, 1.5,
                               [size * scale for size in near], [size * scale for size in near])
    await database.execute(snapshot, NOW, "rise", None, 100, 100, near, near)      # no dollar rate

    [lighter] = store.usual_depth("BTC", 2, NOW - timedelta(days=1))

    # (1 + 2) a side, both sides, at $100: $600, $1,800 and $1,200. The shorter
    # side reaching 1.5 bps means more may be resting than the book showed.
    assert (lighter["venue"], lighter["usd"], lighter["reach_bps"]) == ("lighter", pytest.approx(1200), 1.5)


async def test_liquidation_totals_keep_markets_and_sides_apart_on_postgres(database, store) -> None:
    await database.executemany("INSERT INTO liquidations VALUES ($1, $2, $3, $4, $5, $6)", [
        ("lighter", "BTC", NOW, "long", 100, 2), ("lighter", "BTC", NOW, "long", 50, 2),
        ("lighter", "BTC", NOW, "short", 100, 1), ("bulk", "BTC-USD", NOW, "long", 10, 1),
        ("lighter", "BTC", NOW - timedelta(days=2), "long", 100, 999)])
    assert {(row["exchange"], row["symbol"], row["side"]): (row["count"], row["notional"])
            for row in store.liquidation_totals(NOW - timedelta(days=1))} == {
        ("lighter", "BTC", "long"): (2, 300.0), ("lighter", "BTC", "short"): (1, 100.0),
        ("bulk", "BTC-USD", "long"): (1, 10.0)}


def _text(html: str) -> str:
    """What a reader without JavaScript sees."""
    main = html[html.index("<main"):html.index("</main>")]
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", main))


def test_an_asset_page_carries_its_figures_without_javascript(client) -> None:
    page = client.get("/perps/nvda")
    html = page.get_data(as_text=True)
    text = _text(html)

    assert page.status_code == 200
    assert "<title>NVIDIA (NVDA) perps compared on 12 exchanges · Overseer</title>" in html
    for label in ("Binance", "Bybit", "Lighter", "hip3:tradexyz", "QFEX", "Backpack"):
        assert label in text
    # Every exchange has a dollar cost at $10K; thin ones say so at $1M.
    costs = html.split('id="asset-costs-title"')[1].split("</table>")[0]
    rows = [re.findall(r"<td.*?</td>", row, re.S) for row in costs.split("<tbody>")[1].split("</tr>")[:-1]]
    assert len(rows) == 12
    assert all(re.search(r"\$\d", cells[1]) for cells in rows)
    assert "too thin" in text and "skeleton" not in html


def test_costs_are_listed_cheapest_first_and_mark_the_best_at_each_size(client) -> None:
    html = client.get("/perps/btc").get_data(as_text=True)
    body = html.split('id="asset-costs-title"')[1].split("<tbody>")[1].split("</tbody>")[0]
    columns = [[], [], []]
    for row in body.split("</tr>")[:-1]:
        for column, cell in zip(columns, re.findall(r"<td.*?</td>", row, re.S)[1:4]):
            price = re.search(r"\$([\d,.]+)", cell)
            if price:
                column.append((float(price[1].replace(",", "")), 'data-best="true"' in cell))
    ten_thousand = [cost for cost, _ in columns[0]]
    assert ten_thousand == sorted(ten_thousand)
    for column in columns:
        assert [cost for cost, best in column if best] == [min(column)[0]]


def test_the_front_page_has_both_ends_of_what_an_assets_own_page_ranks(client) -> None:
    front = _text(client.get("/").get_data(as_text=True))
    for slug in ("btc", "nvda", "tqqq"):
        body = client.get(f"/perps/{slug}").get_data(as_text=True).split('id="asset-costs-title"')[1].split("</tbody>")[0]
        ranked: dict[int, list[tuple[float, str, str]]] = {1: [], 2: []}        # by the column of each size
        for row in body.split("<tbody>")[1].split("</tr>")[:-1]:
            exchange = re.search(r'class="venue-heading"><span[^>]*></span>([^<]+)<', row)[1]
            for column, cell in enumerate(re.findall(r"<td.*?</td>", row, re.S)):
                if column in ranked and (cost := re.search(r"\$([\d,.]+)", cell)):
                    ranked[column].append((float(cost[1].replace(",", "")), cost[0], exchange))
        shown = " ".join(f"{low} {best} {high} on {dearest}" for (_, low, best), (_, high, dearest) in (
            (min(costs), max(costs)) for costs in ranked.values()))
        assert shown in front


def test_a_cost_on_one_exchange_alone_is_not_compared_with_itself(client, monkeypatch) -> None:
    store = client.application.extensions["read_storage"]
    usual = store.usual_costs
    monkeypatch.setattr(store, "usual_costs", lambda assets: [row for row in usual(assets) if row["venue"] == "lighter"])
    front = _text(client.get("/").get_data(as_text=True))
    assert re.search(r"BTC \$[\d,.]+ \$[\d,.]+ Lighter \$", front) and " on Lighter" not in front


@pytest.mark.parametrize(("country", "shown"), [("US", True), ("GB", False), (None, False)])
def test_asset_pages_offer_sign_up_links_only_outside_the_uk(client, country, shown) -> None:
    app = client.application
    app.extensions["referrals"] = {"lighter": "https://example.com/join/OVER"}
    # The figures are shared between visitors; the links must not be.
    app.extensions["country_lookup"] = SimpleNamespace(country=lambda ip: "US")
    assert "https://example.com/join/OVER" in client.get("/perps/btc").get_data(as_text=True)
    app.extensions["country_lookup"] = SimpleNamespace(country=lambda ip: country)

    html = client.get("/perps/btc").get_data(as_text=True)

    links = re.findall(r'<a href="https://example.com/join/OVER"[^>]*>', html)
    assert bool(links) is shown
    assert all('rel="sponsored noopener"' in link for link in links)
    assert ("referral link" in html) is shown


def test_an_asset_nobody_has_captured_yet_still_has_a_page(client, monkeypatch) -> None:
    store = client.application.extensions["read_storage"]
    for read in ("usual_costs", "recent_fills", "usual_depth", "funding_table",
                 "settled_funding_rates", "liquidation_totals"):
        monkeypatch.setattr(store, read, lambda *args: [])
    page, index = client.get("/perps/btc"), client.get("/")
    assert (page.status_code, index.status_code) == (200, 200)
    text = _text(page.get_data(as_text=True))
    assert "no price in the past 15 minutes" in text and "unavailable" in text
    assert "None on" in text                    # exchanges that publish liquidations, none seen


def test_each_asset_has_one_address_and_the_prompt_reaches_it(client) -> None:
    capitals = client.get("/perps/NVDA")
    assert (capitals.status_code, capitals.headers["Location"]) == (301, "/perps/nvda")
    assert client.get("/?args=nvda").headers["Location"] == "/perps/nvda"
    assert client.get("/?args=nothing").status_code == 200
    # Where the list was before it became the front page.
    former = client.get("/perps?args=nvda")
    assert (former.status_code, former.headers["Location"]) == (301, "/?args=nvda")
    assert client.get("/perps/nothing").status_code == 404


def test_search_engines_are_given_every_public_page_and_kept_off_the_data(client) -> None:
    robots = client.get("/robots.txt")
    assert robots.mimetype == "text/plain"
    [sitemap_url] = re.findall(r"^Sitemap: (.+)$", robots.get_data(as_text=True), re.M)
    assert sitemap_url == "http://localhost/sitemap.xml"

    listed = re.findall(r"<loc>http://localhost([^<]+)</loc>", client.get("/sitemap.xml").get_data(as_text=True))
    registry = client.application.extensions["symbols"]
    assert {f"/perps/{asset.lower()}" for asset in history_assets(registry)} <= set(listed)
    # Every page a signed-out visitor can open is listed, and each says it is
    # the address to index, whatever a link to it carries.
    public = {rule.rule for rule in client.application.url_map.iter_rules()
              if "GET" in rule.methods and not rule.arguments and not rule.rule.startswith("/api/")
              and rule.endpoint != "pages.login" and (page := client.get(rule.rule)).status_code == 200
              and page.mimetype == "text/html"}
    assert public <= set(listed)
    titles = set()
    for path in [*public, "/perps/btc", "/perps/xau", "/perps/nvda"]:
        html = client.get(path, query_string={"utm_source": "x"}).get_data(as_text=True)
        assert f'<link rel="canonical" href="http://localhost{path}">' in html
        titles.add(re.search(r"<title>(.+?)</title>", html)[1])
    assert len(titles) == len(public) + 3

    data = client.get("/api/venue-volume")
    assert data.headers["X-Robots-Tag"] == "noindex"
    assert client.get("/api/venue-volume").headers["X-Robots-Tag"] == "noindex"      # from the cache too
    assert "X-Robots-Tag" not in client.get("/").headers
    # Pages draw themselves from /api/, so crawlers must be free to fetch it.
    assert "/api" not in robots.get_data(as_text=True)
