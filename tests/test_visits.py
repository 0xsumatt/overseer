from __future__ import annotations

import os
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest
from psycopg.conninfo import make_conninfo

from storage.queries import ReadStorage
from web.views.crawlers import PUBLIC_PAGES
from web.visits import DIRECT, INSIDE, UNNAMED, opened_from, summarise

CHROME = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
          "Chrome/143.0.0.0 Safari/537.36")
TYPED = {"User-Agent": CHROME, "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document", "Sec-Fetch-Site": "none"}
FROM_X = TYPED | {"Sec-Fetch-Site": "cross-site", "Referer": "https://t.co/"}


@pytest.mark.parametrize(("headers", "source"), [
    # As Chrome 143 sent them.
    (TYPED, DIRECT),
    (TYPED | {"Sec-Fetch-Site": "same-origin", "Referer": "https://dashboard.overseer.so/perps"}, INSIDE),
    (FROM_X, "t.co"),
    (FROM_X | {"Referer": "https://www.Google.com/"}, "google.com"),
    (FROM_X | {"Referer": "http://localhost:5092/a/page?q=private"}, "localhost"),
    ({key: value for key, value in FROM_X.items() if key != "Referer"}, UNNAMED),
    (FROM_X | {"Referer": "https://<script>alert(1)</script>/"}, UNNAMED),
    # Chrome prerenders an address it is nearly sure of, and opens that copy.
    (TYPED | {"Sec-Purpose": "prefetch;prerender"}, DIRECT),
    # Nobody opened a page with these.
    (TYPED | {"Cache-Control": "max-age=0"}, None),                                        # reload
    (TYPED | {"Sec-Purpose": "prefetch"}, None),
    (TYPED | {"Sec-Fetch-Mode": "cors", "Sec-Fetch-Dest": "empty"}, None),                 # a script's fetch
    (TYPED | {"Sec-Fetch-Dest": "iframe"}, None),
    ({"User-Agent": CHROME}, None),                                                        # posing as Chrome
    (TYPED | {"User-Agent": "Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)"}, None),
    ({}, None),
])
def test_only_a_person_opening_a_page_counts_and_only_the_site_they_came_from_is_kept(headers, source) -> None:
    assert opened_from(headers) == source


@pytest.fixture
def counted(client, monkeypatch) -> list[tuple[str, str]]:
    views: list[tuple[str, str]] = []
    monkeypatch.setattr(client.application.extensions["read_storage"], "count_view",
                        lambda page, source: views.append((page, source)))
    return views


def test_each_opening_of_a_public_page_adds_one_and_nothing_else_does(client, counted) -> None:
    for path, headers in (("/", TYPED), ("/perps/nvda?args=btc&utm_source=x", FROM_X),       # counted
                          ("/perps/NVDA", FROM_X), ("/nothing-here", FROM_X), ("/api/venue-volume", TYPED),
                          ("/robots.txt", TYPED), ("/login", TYPED), ("/health", TYPED), ("/visits", TYPED),
                          ("/funding", {"User-Agent": CHROME})):
        client.get(path, headers=headers).close()
    client.head("/funding", headers=TYPED).close()
    assert counted == [("/", DIRECT), ("/perps/nvda", "t.co")]

    client.post("/login", data={"email": "mock@overseer.local", "password": "mock"}).close()
    client.get("/funding", headers=TYPED).close()
    assert len(counted) == 2                    # the site's own people are not visitors


def test_a_lost_count_never_costs_anyone_the_page(client, monkeypatch, caplog) -> None:
    def unavailable(page: str, source: str) -> None:
        raise ConnectionError("database away")

    monkeypatch.setattr(client.application.extensions["read_storage"], "count_view", unavailable)
    response = client.get("/about", headers=TYPED)
    assert response.status_code == 200 and b"Privacy" in response.data
    response.close()
    assert "page view not counted" in caplog.text


def test_visitors_are_never_sent_a_cookie(client) -> None:
    # The About page promises it.
    with client.application.test_request_context():
        paths = [client.application.url_for(endpoint) for endpoint in PUBLIC_PAGES]
    for path in [*paths, "/perps/btc", "/api/venue-volume"]:
        assert "Set-Cookie" not in client.get(path, headers=FROM_X).headers, path


def test_visits_page_is_for_signed_in_accounts_and_shows_claimed_referrers_as_text(client, monkeypatch) -> None:
    assert client.get("/visits").status_code == 302
    today = datetime.now(timezone.utc).date()
    monkeypatch.setattr(client.application.extensions["read_storage"], "page_views", lambda since: [
        {"day": today, "page": "/perps/btc", "source": "spam.example", "views": 3}])
    client.post("/login", data={"email": "mock@overseer.local", "password": "mock"})
    html = client.get("/visits").get_data(as_text=True)
    assert "spam.example" in html
    assert 'href="https://spam.example' not in html and 'href="http://spam.example' not in html


def test_a_visit_is_an_arrival_and_quiet_days_count_as_none() -> None:
    today = date(2027, 1, 10)

    def row(ago: int, page: str, source: str, views: int) -> dict:
        return {"day": today - timedelta(days=ago), "page": page, "source": source, "views": views}

    summary = summarise([
        row(0, "/perps/btc", "t.co", 4), row(0, "/funding", INSIDE, 3), row(0, "/funding", DIRECT, 1),
        row(6, "/funding", DIRECT, 2), row(7, "/perps/btc", "t.co", 10),      # the last of seven days, and the day before
    ], today)

    # Three people went on to Funding from another page: opened, not visits.
    assert summary["totals"] == {"today": {"visits": 5, "opened": 8}, "week": {"visits": 7, "opened": 10},
                                 "month": {"visits": 17, "opened": 20}}
    assert summary["since"] == date(2027, 1, 3)
    assert [day["visits"] for day in summary["days"]] == [5, 0, 0, 0, 0, 0, 2, 10]
    assert summary["pages"] == [{"page": "/perps/btc", "week": 4, "month": 14, "visits": 14},
                                {"page": "/funding", "week": 6, "month": 6, "visits": 3}]
    assert summary["sources"] == [{"source": "t.co", "week": 4, "month": 14},
                                  {"source": DIRECT, "week": 3, "month": 3}]


def test_nothing_counted_yet_is_an_empty_day_not_an_error() -> None:
    summary = summarise([], date(2027, 1, 10))
    assert summary["totals"]["month"] == {"visits": 0, "opened": 0}
    assert (summary["since"], len(summary["days"]), summary["pages"]) == (date(2027, 1, 10), 1, [])


async def test_tallies_add_up_per_page_and_source_and_invented_sources_are_capped_on_postgres(database) -> None:
    await database.execute(Path("migrations/025_page_views.sql").read_text())
    schema = await database.fetchval("SELECT current_schema")
    store = ReadStorage(make_conninfo(os.environ["TEST_DATABASE_URL"], options=f"-csearch_path={schema}"), max_size=1)
    for page, source in (("/perps", "t.co"), ("/perps", "t.co"), ("/perps", INSIDE), ("/", "t.co")):
        store.count_view(page, source)
    today = datetime.now(timezone.utc).date()

    def tallies() -> dict[tuple[str, str], int]:
        return {(row["page"], row["source"]): row["views"] for row in store.page_views(today)}

    assert tallies() == {("/perps", "t.co"): 2, ("/perps", INSIDE): 1, ("/", "t.co"): 1}
    assert store.page_views(today + timedelta(days=1)) == []

    # A script can claim to come from anywhere; a day holds only so many claims.
    await database.execute("INSERT INTO page_views SELECT (now() AT TIME ZONE 'UTC')::date, '/', 'made-up-' || n, 1 "
                           "FROM generate_series(1, 5000) AS n")
    for number in range(3):
        store.count_view("/", f"another-{number}")
    assert tallies()["/", "other"] == 3
    assert not any(source.startswith("another-") for _, source in tallies())
    store._pool.close()
