from __future__ import annotations

import re
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from core.asset_summary import Quote
from core.execution import BookLevel, DepthBook
from core.price_gaps import best_pair, beyond_usual, stopped, usual_gaps
from data_collection.execution_reader import ReaderBusy
from fakes import undated_registry

NOW = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)


def _quote(gap_bps: float, cost_bps: float = 2.0) -> Quote:
    """A price `gap_bps` from the middle, costing `cost_bps` to open and close."""
    mid = 100 * (1 + gap_bps / 10_000)
    return Quote(mid=mid, gap_bps=gap_bps, buy=mid * (1 + cost_bps / 20_000), sell=mid * (1 - cost_bps / 20_000))


def test_an_exchange_that_is_always_cheaper_is_not_a_gap() -> None:
    # RISEx is 90 bps dearer than the rest, as it was all day.
    prices = {"rise": _quote(90), "lighter": _quote(0), "bybit_perp": _quote(-1)}
    beyond = beyond_usual(prices, {"rise": 90, "lighter": 0, "bybit_perp": -1})
    assert beyond == {"rise": 0, "lighter": 0, "bybit_perp": 0}
    pair = best_pair(prices, beyond)
    assert pair.left_bps == pytest.approx(-4.0)      # nothing but the cost of both


def test_one_exchange_out_of_line_or_missing_does_not_seem_to_move_the_others() -> None:
    usual = {"rise": 5, "lighter": 0, "bybit_perp": -3, "extended": 1, "bulk": 40}
    # BULK, usually far above the rest, has no price now, which shifts the
    # middle price for everyone; RISEx has jumped 30 bps.
    prices = {"rise": _quote(35 + 2), "lighter": _quote(0 + 2), "bybit_perp": _quote(-3 + 2), "extended": _quote(1 + 2)}
    assert beyond_usual(prices, usual) == {"rise": 30, "lighter": 0, "bybit_perp": 0, "extended": 0}
    # A new exchange has no usual place yet, so it is not compared.
    assert "phoenix" not in beyond_usual(prices | {"phoenix": _quote(80)}, usual)


def test_the_pair_is_the_one_with_most_left_after_costs_not_the_widest() -> None:
    prices = {"acn_far": _quote(40, 60), "rise": _quote(12, 6), "lighter": _quote(0, 1), "bybit_perp": _quote(-8, 11)}
    beyond = {"acn_far": 40, "rise": 12, "lighter": 0, "bybit_perp": -8}
    pair = best_pair(prices, beyond)
    # 48 bps apart costs 71 to trade; 12 apart costs 7 and leaves 5.
    assert (pair.buy, pair.sell) == ("lighter", "rise")
    assert (pair.unusual_bps, pair.cost_bps, pair.left_bps) == (12, pytest.approx(7.0), pytest.approx(5.0))
    assert best_pair({"lighter": _quote(0)}, {"lighter": 0}) is None


def _fills(venue: str, prices: list[float], *, minutes_apart: int = 5) -> list[dict]:
    """Captures of one venue, the last of them now."""
    return [{"ts": NOW - timedelta(minutes=minutes_apart * ago), "venue": venue, "side": side, "status": "ok",
             "average_price_usd": price + (0.01 if side == "buy" else -0.01)}
            for ago, price in zip(range(len(prices) - 1, -1, -1), prices) for side in ("buy", "sell")]


def test_a_price_is_only_called_stopped_after_long_enough_without_moving() -> None:
    rows = [
        *_fills("qfex", [150.0] * 7),                       # half an hour
        *_fills("bybit_perp", [150.0, 150.0005, 150.0, 150.0, 150.0005, 150.0, 150.0]),      # only Tether's rate
        *_fills("lighter", [150.0, 150.0, 150.0, 150.0, 150.0, 150.0, 150.1]),
        *_fills("rise", [150.0] * 4),                       # quarter of an hour
    ]
    one_side = [row | {"average_price_usd": 151.0} if row["side"] == "buy" and row["ts"] == NOW else row
                for row in _fills("bulk", [150.0] * 7)]
    assert stopped([*rows, *one_side], NOW) == {"qfex", "bybit_perp"}


def _cells(html: str) -> dict[str, list[str]]:
    """Asset -> the text of each cell of its row."""
    return {row[0]: [re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", cell)).strip()
                     for cell in re.findall(r"<t[dh].*?</t[dh]>", row[1], re.S)]
            for row in re.findall(r'<tr data-asset="(\w+)"(.*?)</tr>', html, re.S)}


@pytest.fixture
def undated(app):
    """The site without its dividends by hand, which depend on the day this runs."""
    app.extensions["symbols"]._metadata.update(undated_registry()._metadata)


def test_the_table_leads_with_what_is_left_after_costs_and_names_the_exchanges(undated, client) -> None:
    page = client.get("/price-gaps")
    rows = _cells(page.get_data(as_text=True))
    assert rows.pop("tqqq")[1].startswith("likely dividend")
    left = [float(cells[1].split(" bps")[0].replace("\u2212", "-")) for cells in rows.values()]

    assert page.status_code == 200 and len(rows) > 30
    assert left == sorted(left, reverse=True)
    assert left[0] > 0                          # the demo keeps a few exchanges out of line
    side = r"[\w:]+ \$[\d.,]+ [+\u2212]?[\d.]+ bps( .+ has stopped moving)?"
    assert all(re.fullmatch(f"buy {side} sell {side}", cells[2]) for cells in rows.values())


def test_a_dividend_is_taken_off_and_nobody_is_told_to_trade_one(undated, client, monkeypatch) -> None:
    app = client.application
    store, today = app.extensions["read_storage"], datetime.now(timezone.utc).date()

    def read(**changes) -> tuple[list[str], dict[str, list[str]], int]:
        for name, rows in changes.items():
            monkeypatch.setattr(store, name, lambda *_, rows=rows: rows)
        for memo in ("price_gaps", "asset_pages"):
            app.extensions[memo]._entries.clear()
        html = client.get("/price-gaps").get_data(as_text=True)
        return re.findall(r'<tr data-asset="(\w+)"', html), _cells(html), int(re.search(r'id="gap-count"[^>]*>(\d+)', html)[1])

    def company(per_share: str | None, days: int = 0) -> list[dict]:
        return [{"stock": "NVDA", "checked_at": datetime.now(timezone.utc), "per_share": per_share,
                 "ex_date": per_share and today + timedelta(days=days)}]

    order, rows, count = read()
    assert re.fullmatch(r"likely dividend longs were paid \d+ bps in a day", rows["tqqq"][1])
    assert rows["tqqq"][2].startswith("low ") and " high " in rows["tqqq"][2] and "buy" not in rows["tqqq"][2]
    # It comes after the real gaps, of which it is not one.
    assert order.index("tqqq") == count and all(rows[asset][1].startswith("+") for asset in order[:count])
    # What is lost anyway needs no warning, and coins pay no dividend.
    assert not any("dividend" in rows[asset][1] for asset in ["sol", *order[count + 1:]])

    # A small one with a date leaves some of a large gap: the demo's NVDA pays $0.25 on $154.
    left, unusual, costs, dividend, on = re.match(
        r"\+([\d.]+) bps ([\d.]+) less ([\d.]+) costs less ([\d.]+) dividend, (\d+ \w+)", rows["nvda"][1]).groups()
    assert float(left) == pytest.approx(float(unusual) - float(costs) - float(dividend), abs=0.2)
    assert 15 < float(dividend) < 18 and on == f"{today + timedelta(days=3):%-d %b}"
    assert rows["nvda"][2].startswith("buy ") and "before any dividend" not in rows["nvda"][1]

    # With none coming it is all left, and nothing is left of a large one's.
    order, rows, count = read(dividend_calendar=company(None))
    assert float(re.match(r"\+([\d.]+)", rows["nvda"][1])[1]) > float(left) + 15 and "dividend" not in rows["nvda"][1]
    order, rows, count = read(dividend_calendar=company("5"))
    assert re.fullmatch(rf"dividend {today:%-d %b} \$5\.00 a share, 3\d\d bps", rows["nvda"][1])
    assert order.index("nvda") >= count and rows["nvda"][2].startswith("low ")

    # The fund's gap without its funding is a gap, unless there is a date for it.
    order, rows, count = read(funding_series_multi=[])
    assert order.index("tqqq") < count and "before any dividend" in rows["tqqq"][1]
    metadata = app.extensions["symbols"]._metadata
    monkeypatch.setitem(metadata, "TQQQ", replace(metadata["TQQQ"], ex_dates=(today + timedelta(days=5),)))
    order, rows, count = read()
    assert rows["tqqq"][1] == f"dividend {today + timedelta(days=5):%-d %b} its size is not known"

    # Where nothing is left there is no profit to take back.
    _, rows, _ = read(funding_series_multi=[{
        "exchange": "bybit", "symbol": "EWY/USDT", "ts": datetime.now(timezone.utc), "rate": Decimal("-0.02")}])
    assert re.match(r"\u2212[\d.]+ bps", rows["ewy"][1]) and "dividend" not in rows["ewy"][1]


def test_an_asset_page_says_when_it_next_pays(undated, client) -> None:
    pages = {asset: client.get(f"/perps/{asset}").get_data(as_text=True) for asset in ("acn", "amd", "tqqq", "sol")}
    today = datetime.now(timezone.utc).date()
    assert f"next dividend {today + timedelta(days=15):%-d %b %Y}, $1.71 a share<" in pages["acn"]
    assert not any("next dividend" in pages[asset] for asset in ("amd", "tqqq", "sol"))
    assert "whoever is short pays the dividend" in pages["amd"] and "dividend" not in pages["sol"]


def test_an_asset_not_read_lately_is_left_out_rather_than_shown_as_current(client, monkeypatch) -> None:
    store = client.application.extensions["read_storage"]
    read = store.recent_fills

    def with_btc_stalled(assets, notional, since):
        return [row for row in read(assets, notional, since)
                if row["asset"] != "BTC" or row["ts"] < datetime.now(timezone.utc) - timedelta(minutes=20)]

    monkeypatch.setattr(store, "recent_fills", with_btc_stalled)
    rows = _cells(client.get("/price-gaps").get_data(as_text=True))
    assert "btc" not in rows and "eth" in rows


def test_no_readings_at_all_is_said_plainly(client, monkeypatch) -> None:
    monkeypatch.setattr(client.application.extensions["read_storage"], "recent_fills", lambda *args: [])
    page = client.get("/price-gaps")
    assert page.status_code == 200 and b"No prices have been read" in page.data


def _book(venue: str, bid: str, ask: str) -> DepthBook:
    deep = Decimal("1000000")
    return DepthBook(venue, "BTC", "USD", datetime.now(timezone.utc),
                     (BookLevel(Decimal(bid), deep),), (BookLevel(Decimal(ask), deep),))


def test_a_venue_has_no_usual_place_until_it_has_been_priced_often_enough() -> None:
    rows = [{"venue": venue, "notional_usd": 10_000, "captures": captures, "filled": filled, "gap_bps": 3.0}
            for venue, captures, filled in (("lighter", 288, 150), ("phoenix", 288, 140),      # under half the time
                                            ("bulk", 23, 23), ("rise", 24, 24))]               # two hours
    assert usual_gaps(rows) == {"lighter": 3.0, "rise": 3.0}


def test_a_live_check_shows_the_books_read_now_in_the_tables_own_row(client, monkeypatch) -> None:
    app = client.application
    usual = [{"asset": "BTC", "venue": venue, "notional_usd": 10_000, "captures": 288, "filled": filled,
              "spread_bps": 1.0, "gap_bps": gap, "fee_factor": None, "problem": None}
             for venue, filled, gap in (("lighter", 288, 0.0), ("bullet", 288, 0.0), ("rise", 288, 0.0),
                                        ("phoenix", 40, 0.0))]          # priced too rarely to have a usual place
    monkeypatch.setattr(app.extensions["read_storage"], "usual_costs", lambda assets: usual)
    monkeypatch.setattr(app.extensions["read_storage"], "recent_fills", lambda *args: [])
    monkeypatch.setattr(app.extensions["execution_reader"], "capture", lambda listings: {
        "books": [_book("lighter", "49999", "50001"), _book("bullet", "50249", "50251"),
                  _book("rise", "49999", "50001"), _book("phoenix", "60000", "60002")],
        "errors": {}, "fx": {"rates": {"USD": "1"}}, "completed_at": datetime.now(timezone.utc)})

    answer = client.get("/price-gaps/btc/now")
    cells = _cells(answer.get_data(as_text=True))["btc"]

    assert (answer.status_code, answer.headers["Cache-Control"], answer.headers["X-Robots-Tag"]) == (
        200, "no-store", "noindex")
    # Bullet is $250 above the others on a middle price of $50,125; neither it
    # nor Lighter charges a fee.
    assert "sell Bullet $50,249.0 +49.9 bps" in cells[2]
    assert cells[1].startswith("+49.1 bps 49.9 less 0.8 costs")  # which here is only their spreads
    assert "live" in cells[-1]


def test_a_live_check_that_cannot_read_the_exchanges_says_so_and_unknown_assets_do_not_exist(client, monkeypatch) -> None:
    def busy(listings):
        raise ReaderBusy

    monkeypatch.setattr(client.application.extensions["execution_reader"], "capture", busy)
    assert client.get("/price-gaps/btc/now").status_code == 503
    assert client.get("/price-gaps/nothing/now").status_code == 404
