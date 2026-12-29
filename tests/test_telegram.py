from __future__ import annotations

import asyncio
import json
import os
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import asyncpg
import pytest

from core.config import SITE_URL
from core.dividends import Dividends
from core.funding_payments import Payment
from core.symbols import read_symbols
from data_collection.http import HttpError
from fakes import FakeNotifier
from scheduler import telegram as bot_module
from scheduler.telegram import ANSWER_BURST, MAX_ALERTS, MENU, AlertBot
from scheduler.telegram_alerts import PersonalAlerts
from storage.writers import Storage
from web import create_app

ANNA, BEN, CAT = 7001, 7002, 7003


class FakeTelegram:
    """Telegram as the bot sees it, with its documented limits."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.refused: dict[int, str] = {}        # chat -> why
        self.unreachable: set[int] = set()
        self.rounds: list = []           # what each getUpdates finds, then nothing for ever

    async def call(self, method: str, **sent):
        if method == "getUpdates":
            self.calls.append((method, sent))
            if not self.rounds:
                await asyncio.Event().wait()
            found = self.rounds.pop(0)
            if isinstance(found, Exception):
                raise found
            return found
        assert len(sent.get("description", "")) <= 512 and len(sent.get("short_description", "")) <= 120
        if "text" in sent:
            assert 1 <= len(sent["text"]) <= 4096
            assert not re.search(r"[<>]", re.sub(r"</?b>|<a href=\"[^\"]+\">|</a>", "", sent["text"]))
            # Never to an exchange: a chat does not say who is in the UK.
            assert all(link.startswith(SITE_URL) for link in re.findall(r'href="([^"]+)"', sent["text"]))
        rows = sent.get("reply_markup", {}).get("inline_keyboard", [])
        assert sum(map(len, rows)) <= 100 and all(1 <= len(row) <= 8 for row in rows)
        assert all(button["text"] and 1 <= len(button["callback_data"].encode()) <= 64 for row in rows for button in row)
        if reason := self.refused.get(sent.get("chat_id")):
            raise HttpError(403, "client error", f'{{"ok":false,"error_code":403,"description":"{reason}"}}')
        if sent.get("chat_id") in self.unreachable:
            raise HttpError(None, "network error after 2 retries")
        self.calls.append((method, sent))
        return {"username": "TestBot", "message_id": 1}

    def sent_to(self, chat_id: int) -> list[dict]:
        return [sent for method, sent in self.calls if method == "sendMessage" and sent["chat_id"] == chat_id]

    def last(self) -> dict:
        return next(sent for method, sent in reversed(self.calls) if "text" in sent)


def _person(chat_id: int, kind: str = "private") -> dict:
    return {"chat": {"id": chat_id, "type": kind, "first_name": "Annabel"},
            "from": {"id": chat_id, "first_name": "Annabel", "username": "annabel_secret"}}


def _says(chat_id: int, text: str, kind: str = "private") -> dict:
    return {"update_id": 1, "message": {"message_id": 1, "text": text, **_person(chat_id, kind)}}


def _taps(chat_id: int, data: str) -> dict:
    return {"update_id": 1, "callback_query": {"id": "tap", "data": data, "from": _person(chat_id)["from"],
                                               "message": {"message_id": 5, **_person(chat_id)}}}


def _blocks(chat_id: int) -> dict:
    return {"update_id": 1, "my_chat_member": {**_person(chat_id), "new_chat_member": {"status": "kicked"}}}


@pytest.fixture
async def store(database):
    """The scheduler's storage with several connections, as many people are told
    at once. The market tables are plain ones: hypertables need TimescaleDB."""
    await database.execute(
        """
        CREATE TABLE execution_samples (
            ts timestamptz, asset text, side text, notional_usd numeric, venue text, status text,
            average_price_usd numeric, fee_factor numeric);
        CREATE TABLE liquidity (
            exchange text, symbol text, ts timestamptz, open_interest numeric, mark_price numeric,
            current_funding_rate numeric, funding_interval_hours int, next_funding_at timestamptz);
        CREATE TABLE funding_rates (
            exchange text, symbol text, ts timestamptz, rate numeric, interval_hours int);
        """)
    for migration in ("024_usual_costs", "026_usual_gaps", "027_telegram_alerts", "029_dividends"):
        await database.execute(Path(f"migrations/{migration}.sql").read_text())
    store = Storage("")
    store._pool = await asyncpg.create_pool(
        os.environ["TEST_DATABASE_URL"], min_size=1, max_size=4,
        server_settings={"search_path": await database.fetchval("SELECT current_schema")})
    yield store
    await store.close()


@pytest.fixture
def registry():
    return read_symbols("symbols.toml").registry


@pytest.fixture
def telegram() -> FakeTelegram:
    return FakeTelegram()


@pytest.fixture
def bot(telegram, store, registry) -> AlertBot:
    return AlertBot(telegram, store, registry)


async def _alerts(database) -> list[tuple]:
    return [(*row[:4], json.loads(row[4])) for row in map(tuple, await database.fetch(
        "SELECT chat_id, kind, asset, level, told FROM telegram_alerts ORDER BY chat_id, kind, asset"))]


# -- setting alerts --------------------------------------------------------------------

async def test_every_button_works_and_saves_the_alert_it_names(bot, telegram, database) -> None:
    pressed, waiting, saved = set(), ["start"], set()
    while waiting:
        says = waiting.pop()
        pressed.add(says)
        chat_id = 1000 + len(pressed)        # each its own, clear of the limits on one
        await bot.handle(_taps(chat_id, says))
        shown = telegram.last()
        assert says == "start" or shown["text"] != MENU[0], f"{says!r} was not understood"
        for alert in await _alerts(database):
            assert alert[0] == chat_id
            saved.add((says, *alert[1:4]))
        await database.execute("DELETE FROM telegram_alerts")
        waiting += {button["callback_data"] for row in shown.get("reply_markup", {}).get("inline_keyboard", [])
                    for button in row} - pressed - set(waiting)
    # Four levels of each kind for every asset, and for all of them together.
    assert len(saved) == 2 * 4 * 40
    assert ("gap nvda 10", "gap", "NVDA", 10.0) in saved and ("funding any 50", "funding", "", 50.0) in saved


@pytest.mark.parametrize(("text", "alert"), [
    ("gap nvda 15", ("gap", "NVDA", 15.0)), ("Gap BTC 12.5bps", ("gap", "BTC", 12.5)),
    ("/funding any 40", ("funding", "", 40.0)), ("/start gap_nvda_10", ("gap", "NVDA", 10.0)),
    ("gap btc 5", ("gap", "BTC", 5.0)), ("gap btc 4.9", None),          # low enough to be a nuisance
    ("gap btc lots", None), ("gap btc 1000000", None), ("gap doge 10", None), ("10", None),
])
async def test_an_alert_can_be_typed_with_any_sensible_level(bot, database, text, alert) -> None:
    await bot.handle(_says(ANNA, text))
    assert [row[1:4] for row in await _alerts(database)] == ([alert] if alert else [])


async def test_stopping_or_blocking_deletes_everything_about_one_person_and_only_them(bot, telegram, database) -> None:
    for chat_id in (ANNA, BEN, CAT):
        await bot.handle(_says(chat_id, "gap any 5"))
        await bot.handle(_says(chat_id, "funding btc 25"))
    await bot.handle(_says(ANNA, "stop btc"))               # not a wish to lose the others
    assert len(await _alerts(database)) == 6
    await bot.handle(_says(ANNA, "/stop"))
    assert {row[0] for row in await _alerts(database)} == {BEN, CAT}
    await bot.handle(_blocks(BEN))
    assert {row[0] for row in await _alerts(database)} == {CAT}
    # Telegram can refuse for reasons that say nothing about the person.
    telegram.refused[CAT] = "Forbidden: the bot is restricted"
    with pytest.raises(HttpError):
        await bot.send(CAT, "hello")
    assert {row[0] for row in await _alerts(database)} == {CAT}
    # Blocked while the scheduler was down: found out by writing to them.
    telegram.refused[CAT] = "Forbidden: bot was blocked by the user"
    await bot.send(CAT, "hello")
    assert await _alerts(database) == []


async def test_people_see_and_delete_only_their_own_alerts(bot, telegram, database) -> None:
    await bot.handle(_says(ANNA, "gap btc 5"))
    await bot.handle(_says(BEN, "gap btc 10"))
    await bot.handle(_says(BEN, "/alerts"))
    labels = [button["text"] for row in telegram.last()["reply_markup"]["inline_keyboard"] for button in row]
    assert labels == ["\u2715 BTC price gap, 10 bps", "Set another"]
    await bot.handle(_taps(BEN, "off gap btc"))
    assert await _alerts(database) == [(ANNA, "gap", "BTC", 5.0, {})]


async def test_a_chat_has_a_most_but_can_still_change_the_alerts_it_has(bot, telegram, store, registry, database) -> None:
    for asset in registry.assets()[:MAX_ALERTS]:
        assert await store.save_chat_alert(ANNA, "gap", asset, 10, MAX_ALERTS)
    await bot.handle(_says(ANNA, "gap any 10"))
    assert telegram.last()["text"].startswith(f"{MAX_ALERTS} alerts is the most")
    first = registry.assets()[0]
    await store.mark_told(ANNA, "gap", {first: {first: [time.time(), 40.0]}})
    await bot.handle(_says(ANNA, f"gap {first} 25"))
    rows = await _alerts(database)
    # The new level is told afresh, whatever the old one had reported.
    assert len(rows) == MAX_ALERTS and rows[0] == (ANNA, "gap", first, 25.0, {})


async def test_a_flood_from_one_chat_is_dropped_and_groups_are_ignored(bot, telegram) -> None:
    for _ in range(ANSWER_BURST + 30):
        await bot.handle(_says(ANNA, "/start"))
    await bot.handle(_says(BEN, "/start"))
    await bot.handle(_says(CAT, "/start", kind="group"))
    assert (len(telegram.sent_to(ANNA)), len(telegram.sent_to(BEN)), len(telegram.sent_to(CAT))) == (ANSWER_BURST, 1, 0)


async def test_a_failure_is_admitted_and_nothing_about_the_person_is_logged(bot, telegram, store, monkeypatch, caplog) -> None:
    async def broken(*_):
        raise ConnectionError("database is away")

    monkeypatch.setattr(store, "save_chat_alert", broken)
    await bot.handle(_says(ANNA, "gap nvda 15"))
    assert "Try again" in telegram.last()["text"]
    assert "database is away" in caplog.text
    assert not re.search(r"7001|annabel|nvda", caplog.text, re.IGNORECASE)


async def test_the_bot_carries_on_after_an_outage_and_after_an_update_it_cannot_answer(
        bot, telegram, database, monkeypatch) -> None:
    monkeypatch.setattr(bot_module, "RETRY_SECONDS", 0)
    telegram.unreachable.add(BEN)
    telegram.rounds = [HttpError(502, "server error"),
                       [_says(BEN, "gap btc 5") | {"update_id": 41}, _says(ANNA, "gap btc 5") | {"update_id": 42}], []]
    notifier, state = FakeNotifier(), {}
    running = asyncio.create_task(bot.run(notifier, state))
    while telegram.rounds or telegram.calls[-1][0] != "getUpdates":
        await asyncio.sleep(0.01)
    running.cancel()
    assert [row[0] for row in await _alerts(database)] == [ANNA, BEN]
    # Telegram repeats anything not asked past, so 43 says both were handled.
    assert [sent["offset"] for method, sent in telegram.calls if method == "getUpdates"] == [0, 0, 43, 43]
    assert notifier.failures == ["telegram:bot"] and state == {"telegram:bot": "ok"}


# -- telling people ----------------------------------------------------------------------

class Market:
    """An asset on three venues that usually agree, as the captures store them."""

    asset = "BTC"

    def __init__(self, database) -> None:
        self.database = database
        self.now = datetime.now(timezone.utc)
        self.later = 0

    async def start(self, stuck_bps: float | None = None) -> None:
        """Half an hour of captures: Bullet's price stuck so far above, or moving
        with the others'."""
        await self.database.executemany(
            "INSERT INTO usual_costs (asset, venue, notional_usd, updated_at, captures, filled, gap_bps) "
            "VALUES ($1, $2, 10000, now(), 288, 288, 0)", [(self.asset, venue) for venue in ("lighter", "rise", "bullet")])
        for step in range(7):
            await self._store(self.now - timedelta(minutes=5 * (7 - step)), 50_000 + step * 20, stuck_bps)

    async def _store(self, at: datetime, price: float, bullet_bps: float | None) -> None:
        bullet = price if bullet_bps is None else 50_000 * (1 + bullet_bps / 10_000)
        await self.database.executemany(
            "INSERT INTO execution_samples (ts, asset, side, notional_usd, venue, status, average_price_usd) "
            "VALUES ($1, $2, $3, 10000, $4, 'ok', $5)",
            [(at, self.asset, side, venue, mid + (1 if side == "buy" else -1))
             for venue, mid in (("lighter", price), ("rise", price), ("bullet", bullet)) for side in ("buy", "sell")])

    async def capture(self, bullet_bps: float) -> None:
        """The next one, with Bullet's price so far above the others'."""
        self.later += 1
        await self._store(self.now + timedelta(seconds=self.later), 50_000, bullet_bps)

    async def funding(self, *markets: tuple[str, str, float, float]) -> None:
        """(exchange, symbol, % a year, open interest in USD). Bybit pays every
        eight hours, the others hourly."""
        self.later += 1
        await self.database.executemany(
            "INSERT INTO liquidity (exchange, symbol, ts, open_interest, mark_price, current_funding_rate, "
            "funding_interval_hours, next_funding_at) VALUES ($1, $2, $3, $4, 1, $5, $6, $7)",
            [(exchange, symbol, self.now + timedelta(seconds=self.later), held, apr / 100 / 8760 * hours, hours,
              datetime(2026, 12, 28, 16, tzinfo=timezone.utc))
             for exchange, symbol, apr, held in markets for hours in [8 if exchange == "bybit" else 1]])


@pytest.fixture
def market(store, database) -> Market:
    return Market(database)


@pytest.fixture
def start(bot, store, registry):
    """The alert checks as a scheduler starts with them, so again after a restart."""
    notifier, state = FakeNotifier(), {}
    return lambda: PersonalAlerts(bot, store, notifier, state, registry)


async def test_an_asset_is_news_once_a_day_unless_it_doubles_whatever_restarts(
        market, start, telegram, store, database) -> None:
    await market.start()
    await market.funding(("lighter", "BTC", 0, 5e6), ("bullet", "BTC-USD", 10.95, 5e6))
    await store.save_chat_alert(ANNA, "gap", "BTC", 10, MAX_ALERTS)
    # Each side costs 0.4 bps of spread to open and close, and neither charges a fee.
    for bullet_bps, messages in ((8, 0), (50, 1), (0, 1), (90, 1), (110, 2)):
        await market.capture(bullet_bps)
        await start().prices_read("BTC")
        assert len(telegram.sent_to(ANNA)) == messages, bullet_bps
    assert telegram.sent_to(ANNA)[0]["text"].split("\n") == [
        "<b>BTC price gap: 49.2 bps left after costs</b>",
        "Buy on Lighter at $50,001.0, 0.0 bps from its usual price",
        "Sell on Bullet at $50,249.0, +50.0 bps from its usual price",
        "Costs of 0.8 bps are taken off. Funding pays 3.0 bps a day while it is open.",
        f'<a href="{SITE_URL}/price-gaps">Check it now</a>']

    for hours, messages in ((23, 2), (25, 3)):
        await database.execute(
            "UPDATE telegram_alerts SET told = jsonb_build_object('BTC', jsonb_build_array($1::float8, 109.2))",
            time.time() - hours * 3600)
        await market.capture(15)
        await start().prices_read("BTC")
        assert len(telegram.sent_to(ANNA)) == messages, hours


async def test_a_price_that_has_stopped_moving_is_not_a_gap(market, start, telegram, store) -> None:
    await market.start(stuck_bps=50)
    await store.save_chat_alert(ANNA, "gap", "", 5, MAX_ALERTS)
    await market.capture(50)
    await start().prices_read("BTC")
    assert telegram.sent_to(ANNA) == []


async def test_a_stocks_gap_carries_a_warning_and_a_likely_dividend_is_left_out(
        market, start, telegram, store, database) -> None:
    market.asset = "NVDA"
    await market.start()
    await store.save_chat_alert(ANNA, "gap", "", 5, MAX_ALERTS)
    await market.capture(200)
    await start().prices_read("NVDA")
    (alert,) = telegram.sent_to(ANNA)
    assert alert["text"].split("\n")[-2] == "Check for a dividend first: whoever is short pays it."

    # Twice as much would be news again, were Extended not paying longs so much.
    await database.executemany(
        "INSERT INTO funding_rates (exchange, symbol, ts, rate, interval_hours) VALUES ('extended', 'NVDA_24_5-USD', $1, $2, 1)",
        [(market.now - timedelta(hours=hour), -0.0009) for hour in range(5)])
    await market.capture(500)
    await start().prices_read("NVDA")
    assert len(telegram.sent_to(ANNA)) == 1

    # The calendar knows better than the funding, and what it says a dividend
    # accounts for is taken off: 1% of $50,000 here.
    ex_date = market.now.date() + timedelta(days=2)
    await database.execute("INSERT INTO dividend_calendar VALUES ('NVDA', $1)", market.now)
    await database.execute("INSERT INTO dividends VALUES ('NVDA', $1, 500, $2)", ex_date, market.now)
    for bullet_bps, messages in ((480, 1), (520, 2)):       # news again from twice the first one's 199
        await market.capture(bullet_bps)
        await start().prices_read("NVDA")
        assert len(telegram.sent_to(ANNA)) == messages, bullet_bps
    lines = telegram.sent_to(ANNA)[-1]["text"].split("\n")
    left, costs = (float(re.search(r"([\d.]+) bps", line)[1]) for line in (lines[0], lines[3]))
    assert left == pytest.approx(520 - costs - 100, abs=0.2)
    assert lines[3].endswith(f" bps and a 100.0 bps dividend on {ex_date:%-d %b} are taken off.")
    assert lines[4].endswith("Check it now</a>")


async def test_an_assets_own_alert_is_used_instead_of_the_one_for_every_asset(market, start, telegram, store) -> None:
    await market.start()
    for chat_id, asset, level in ((ANNA, "", 5), (ANNA, "BTC", 40), (BEN, "", 5), (CAT, "ETH", 5)):
        await store.save_chat_alert(chat_id, "gap", asset, level, MAX_ALERTS)
    for bullet_bps, told in ((20, (0, 1, 0)), (35, (0, 1, 0)), (60, (1, 2, 0))):
        await market.capture(bullet_bps)
        await start().prices_read("BTC")
        assert tuple(len(telegram.sent_to(chat_id)) for chat_id in (ANNA, BEN, CAT)) == told


async def test_one_person_out_of_reach_holds_nobody_up_and_is_tried_again(
        market, start, telegram, store, database) -> None:
    await market.start()
    for chat_id in (ANNA, BEN, CAT):
        await store.save_chat_alert(chat_id, "gap", "", 5, MAX_ALERTS)
    telegram.unreachable.add(ANNA)
    telegram.refused[BEN] = "Forbidden: user is deactivated"
    checks = start()
    await market.capture(50)
    await checks.prices_read("BTC")
    assert (len(telegram.sent_to(ANNA)), len(telegram.sent_to(CAT))) == (0, 1)
    assert [(row[0], list(row[4])) for row in await _alerts(database)] == [(ANNA, []), (CAT, ["BTC"])]
    assert checks._notifier.failures == ["telegram:gaps"]

    telegram.unreachable.clear()
    await market.capture(50)
    await checks.prices_read("BTC")
    assert (len(telegram.sent_to(ANNA)), len(telegram.sent_to(CAT))) == (1, 1)
    assert checks._notifier.messages == ["recovered telegram:gaps"]


async def test_funding_payments_go_to_whoever_asked_for_that_much_best_first(market, start, telegram, store, registry) -> None:
    for chat_id, asset, level in ((ANNA, "", 5), (BEN, "", 50), (BEN, "KORU", 10), (CAT, "KORU", 25)):
        await store.save_chat_alert(chat_id, "funding", asset, level, MAX_ALERTS)
    at = datetime(2026, 12, 28, 8, tzinfo=timezone.utc)
    unknown = Dividends(registry, datetime(2026, 11, 10, tzinfo=timezone.utc))       # far from any date we have
    samsung, koru = Payment("binance_perp", "bybit_perp", 101.0, 20.8), Payment("hyperliquid_xyz", "bybit_perp", 48.9, 28.1)
    await start().payments_found({"KORU": koru, "SAMSUNG": samsung, "BTC": Payment("lighter", "bullet", 5.5, 1.7)}, at, unknown)
    (everything,), (both,) = telegram.sent_to(ANNA), telegram.sent_to(BEN)
    advice = "Close within a couple of minutes: prices soon give it back."
    warning = "Check for a dividend first: whoever is short pays it."
    assert everything["text"].split("\n") == [
        "<b>SAMSUNG funding at 08:00 UTC: 80.2 bps left after costs</b>",
        "Short on Binance, long on Bybit: pays 101.0 bps",
        f"Costs of 20.8 bps are taken off. {advice}",
        warning,
        f'<a href="{SITE_URL}/perps/samsung">See both exchanges</a>',
        "",
        "<b>KORU funding at 08:00 UTC: 20.8 bps left after costs</b>",
        "Short on hip3:tradexyz, long on Bybit: pays 48.9 bps",
        f"Costs of 28.1 bps are taken off. {advice}",
        warning,
        f'<a href="{SITE_URL}/perps/koru">See both exchanges</a>']
    assert re.findall(r"<b>(\w+) funding", both["text"]) == ["SAMSUNG", "KORU"]
    assert telegram.sent_to(CAT) == []

    # The next payments are as good, which is no longer news, and hearing of
    # another asset does not make the first two news again.
    for payments, messages in (({"KORU": koru, "SAMSUNG": samsung}, 1), ({"BTC": Payment("lighter", "bullet", 9, 1)}, 2),
                               ({"KORU": koru, "SAMSUNG": samsung}, 2)):
        await start().payments_found(payments, at + timedelta(hours=1), unknown)
        assert len(telegram.sent_to(ANNA)) == messages
    assert len(telegram.sent_to(BEN)) == 1


# -- the way there from the site -----------------------------------------------------------

async def test_pages_open_the_bot_on_what_they_show_and_only_where_there_is_one(
        client, bot, telegram, monkeypatch) -> None:
    pages = {"/price-gaps": "Price gaps", "/funding": "Funding payments", "/perps/nvda": "NVDA"}
    assert not any("t.me" in client.get(page).text for page in [*pages, "/about"])
    monkeypatch.setenv("TELEGRAM_BOT_NAME", "@TestBot")
    site = create_app().test_client()
    for page, subject in pages.items():
        start = re.search(r'href="https://t\.me/TestBot\?start=([A-Za-z0-9_-]{1,64})"', site.get(page).text)[1]
        await bot.handle(_says(ANNA, f"/start {start}"))
        assert telegram.last()["text"].startswith(f"<b>{subject}</b>")
    assert "/stop" in site.get("/about").text
