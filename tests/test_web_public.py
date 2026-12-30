from __future__ import annotations

import os
import re
import struct
from datetime import datetime, timedelta, timezone
from io import BytesIO
from types import SimpleNamespace

import pytest
from flask import Response, request, url_for
from PIL import Image

from web import create_app
from web.cache import ResponseCache
from web.views.api.market import _candle_bucket
from web.views.crawlers import COUNTED_PAGES


def test_analytics_are_public_but_health_remains_internal(client) -> None:
    for path in ("/", "/charts", "/basis", "/funding", "/flow", "/large-trades", "/wallets", "/about"):
        response = client.get(path)
        assert response.status_code == 200
        assert b"OVERSEER" in response.data
        assert b'href="/login"' not in response.data
        assert b'href="/health"' not in response.data
        assert b"internal" not in response.data.lower()

    health = client.get("/health")
    assert health.status_code == 302
    assert health.headers["Location"].startswith("/login?next=")


@pytest.mark.parametrize("path", ["/funding", "/about"])
@pytest.mark.parametrize(("country", "shown"), [("US", True), ("GB", False), (None, False)])
def test_referral_links_reach_only_visitors_known_to_be_outside_the_uk(client, path, country, shown) -> None:
    app = client.application
    app.extensions["referrals"] = {"lighter": "https://example.com/join/OVER"}
    app.extensions["country_lookup"] = SimpleNamespace(country=lambda ip: country)

    html = client.get(path).get_data(as_text=True)

    assert ("https://example.com/join/OVER" in html) is shown


@pytest.mark.parametrize("path", ["/", "/charts", "/funding", "/flow", "/large-trades", "/wallets", "/depth", "/execution",
                                  "/margin", "/positions"])
def test_every_methodology_leads_to_about_and_names_referrals_only_to_those_who_may_see_them(client, path) -> None:
    app = client.application
    for referrals, country, named in (({"lighter": "https://example.com/join"}, "US", True), ({}, "US", False),
                                      ({"lighter": "https://example.com/join"}, "GB", False),
                                      ({"lighter": "https://example.com/join"}, None, False)):
        app.extensions["referrals"] = referrals
        app.extensions["country_lookup"] = SimpleNamespace(country=lambda ip, country=country: country)
        methodology = client.get(path).get_data(as_text=True).split("How this works", 1)[1].split("</details>", 1)[0]
        assert 'href="/about">About page</a>' in methodology
        assert ("referral links" in methodology) is named
        assert ('href="/about#referrals"' in methodology) is named



def test_authorized_user_sees_health_navigation(client) -> None:
    login = client.post(
        "/login",
        data={"email": "mock@overseer.local", "password": "mock"},
    )
    assert login.status_code == 302

    response = client.get("/")
    assert response.status_code == 200
    assert b'href="/health"' in response.data
    assert b"internal" not in response.data.lower()


def test_health_probes_every_configured_series_and_flags_ones_never_stored(client, monkeypatch) -> None:
    probed = []

    def freshness(series):
        probed.extend(series)
        live = {"exchange": "binance", "market_type": "perp", "symbol": "BTC/USDT", "interval": "1m",
                "last_ts": datetime.now(timezone.utc), "age": timedelta(seconds=30), "stale_factor": 0.5}
        return [{**live, "exchange": "phoenix", "symbol": "BTC", "last_ts": None, "age": None,
                 "stale_factor": None}, live]

    monkeypatch.setattr(client.application.extensions["read_storage"], "freshness", freshness)
    client.post("/login", data={"email": "mock@overseer.local", "password": "mock"})
    page = client.get("/health")
    assert page.status_code == 200
    # Keyed as the scheduler stores bars, HIP-3 markets under the hyperliquid exchange.
    assert {("binance", "perp", "BTC/USDT", "1m"), ("hyperliquid", "perp", "xyz:GOLD", "1m")} <= set(probed)
    assert b"None stored" in page.data and b"1 / 2 series stale" in page.data


def test_long_candle_windows_are_merged_into_larger_bars_not_cut_short() -> None:
    # A week of 1-minute bars is 10,080: at the charts' 5,000 they become 5-minute bars.
    assert _candle_bucket("1m", 48, 5000) is None
    assert _candle_bucket("1m", 168, 5000) == (300, "5m")
    assert _candle_bucket("1m", 720, 5000) == (900, "15m")
    assert _candle_bucket("1m", 2160, 5000) == _candle_bucket("1m", 4080, 5000) == (3600, "1h")
    assert _candle_bucket("1h", 720, 5000) is None
    with pytest.raises(ValueError):
        _candle_bucket("minute", 48, 5000)


@pytest.mark.parametrize(("hours", "bar_seconds"), [(48, 60), (168, 300), (4080, 3600)])
def test_candles_since_returns_the_end_of_the_window_in_the_same_bars(client, hours, bar_seconds) -> None:
    path = f"/api/candles?exchange=binance&market_type=perp&symbol=BTC/USDT&hours={hours}&limit=5000"
    window = client.get(path).get_json()
    # Midway through a merged bar: that bar must still come back whole.
    newest = client.get(f"{path}&since={window[-5]['time'] + bar_seconds // 2}").get_json()
    older = client.get(f"{path}&since=0").get_json()

    expected = window[-5:] if bar_seconds > 60 else window[-4:]
    # A minute may pass between the requests; compare the bars both can hold.
    assert [bar for bar in newest if bar["time"] < window[-1]["time"]] == expected[:-1]
    assert len(older) >= len(window) - 1


def test_oi_history_widens_bars_too_fine_for_the_window_instead_of_dropping_venues(client) -> None:
    month = client.get("/api/liquidity-history-multi?asset=BTC&hours=720&bucket=5").get_json()
    week = client.get("/api/liquidity-history-multi?asset=BTC&hours=168&bucket=5").get_json()
    assert len(month) == len(week) > 3
    # 5-minute bars over 30 days would be 8,640 a venue; they widen to 15 minutes.
    assert {len(points) for points in month.values()} == {30 * 24 * 4}
    assert {len(points) for points in week.values()} == {7 * 24 * 12}


def test_public_api_responses_are_cached_by_full_query(client) -> None:
    first = client.get("/api/candles?exchange=binance&market_type=perp&symbol=BTC/USDT&hours=24")
    repeated = client.get("/api/candles?exchange=binance&market_type=perp&symbol=BTC/USDT&hours=24")
    different_query = client.get(
        "/api/candles?exchange=binance&market_type=perp&symbol=BTC/USDT&hours=48"
    )

    assert first.status_code == repeated.status_code == different_query.status_code == 200
    assert first.headers["X-Overseer-Cache"] == "MISS"
    assert repeated.headers["X-Overseer-Cache"] == "HIT"
    assert different_query.headers["X-Overseer-Cache"] == "MISS"
    assert repeated.data == first.data
    assert first.headers["Cache-Control"] == "public, max-age=30, stale-while-revalidate=30"


def test_no_cache_request_replaces_a_cached_response_older_than_seconds(client, monkeypatch) -> None:
    clock = [1_000.0]
    monkeypatch.setattr("web.cache.time", lambda: clock[0])
    path = "/api/candles?exchange=binance&market_type=perp&symbol=BTC/USDT&hours=24"
    no_cache = {"Cache-Control": "no-cache"}
    first, at_once = client.get(path), client.get(path, headers=no_cache)
    clock[0] += 5
    refreshed, recached = client.get(path, headers=no_cache), client.get(path)
    assert [response.headers["X-Overseer-Cache"] for response in (first, at_once, refreshed, recached)] == [
        "MISS", "HIT", "MISS", "HIT"]
    assert recached.data == refreshed.data


@pytest.mark.parametrize("path", [
    "/api/funding-history", "/api/funding-history-multi", "/api/liquidity-history-multi",
    "/api/volume-oi-ratio", "/api/trade-flow", "/api/wallet-flows", "/api/large-trades", "/api/liquidations",
])
def test_non_numeric_hours_is_a_bad_request(client, path) -> None:
    response = client.get(f"{path}?hours=abc")

    assert response.status_code == 400
    assert "hours" in response.get_json()["error"]


def test_basis_opens_on_the_same_asset_for_both_legs(client) -> None:
    html = client.get("/basis").get_data(as_text=True)
    opening = {leg: re.findall(r'data-asset="([^"]+)" selected', html.split(f'<select id="{leg}"')[1].split("</select>")[0])
               for leg in ("spot", "perp")}
    assert opening == {"spot": ["BTC"], "perp": ["BTC"]}


def test_funding_api_exposes_rwa_taxonomy_and_deployer_identity(client) -> None:
    response = client.get("/api/funding")

    assert response.status_code == 200
    payload = response.get_json()
    registry = client.application.extensions["symbols"]
    assert {asset for asset, rows in payload.items()
            if rows[0]["asset_family"] == "traditional"} == {
        asset for asset in registry.assets()
        if registry.metadata(asset).family == "traditional"
    }
    xau = payload["XAU"]
    assert {row["asset_class"] for row in xau} == {"commodity"}
    assert {row["asset_group"] for row in xau} == {"metals"}
    assert all(row["exchange"] != "bulk" for row in xau)
    assert any(
        row["venue_key"] == "hyperliquid:xyz"
        and row["deployer"] == "xyz"
        for row in xau
    )

    history = client.get(
        "/api/funding-history-multi?asset=XAU&hours=24"
    ).get_json()
    assert "hyperliquid:xyz" in history
    history_point = history["hyperliquid:xyz"][0]
    assert history_point["interval_hours"] > 0
    assert history_point["apr_pct"] == pytest.approx(
        history_point["rate_pct"] * 8760 / history_point["interval_hours"],
        abs=1e-4,
    )


def test_funding_api_merges_quote_denominated_symbols(client) -> None:
    payload = client.get("/api/funding").get_json()

    assert "WIF" in payload
    assert "WIF/USDT" not in payload
    assert {
        (row["exchange"], row["symbol"])
        for row in payload["WIF"]
    } >= {
        ("lighter", "WIF"),
        ("bybit", "WIF/USDT"),
    }

    assert "PUMP" in payload
    assert "PUMP-USD" not in payload
    assert {
        (row["exchange"], row["symbol"])
        for row in payload["PUMP"]
    } >= {
        ("hyperliquid", "PUMP"),
        ("extended", "PUMP-USD"),
    }

    history = client.get(
        "/api/funding-history-multi?asset=WIF&hours=24"
    ).get_json()
    assert {"lighter", "bybit"} <= set(history)
    assert {
        point["symbol"]
        for series in history.values()
        for point in series
    } >= {"WIF", "WIF/USDT"}

    liquidity = client.get(
        "/api/liquidity-history-multi?asset=WIF&hours=24"
    ).get_json()
    assert {"lighter", "bybit"} <= set(liquidity)


def test_proxy_deployment_trusts_one_hop_and_secures_session(monkeypatch) -> None:
    monkeypatch.setenv("OVERSEER_MOCK", "1")
    monkeypatch.setenv("FLASK_SECRET_KEY", "proxy-test-secret")
    monkeypatch.setenv("OVERSEER_PROXY_HOPS", "1")
    monkeypatch.setenv("OVERSEER_SECURE_COOKIES", "true")
    app = create_app()
    app.config["TESTING"] = True

    @app.get("/_proxy-test")
    def proxy_test():
        return f"{request.scheme}|{request.remote_addr}"

    proxy_client = app.test_client()
    forwarded = proxy_client.get(
        "/_proxy-test",
        headers={
            "X-Forwarded-Proto": "https",
            "X-Forwarded-For": "203.0.113.7",
        },
    )
    assert forwarded.data == b"https|203.0.113.7"

    login = proxy_client.post(
        "/login",
        data={"email": "mock@overseer.local", "password": "mock"},
    )
    cookie = login.headers["Set-Cookie"]
    assert "Secure" in cookie
    assert "HttpOnly" in cookie
    assert "SameSite=Lax" in cookie


def test_every_public_page_has_a_link_preview_that_crawlers_can_use(monkeypatch) -> None:
    # They drop an image without a full address, and behind nginx the app knows
    # its own only from the headers nginx passes on.
    monkeypatch.setenv("OVERSEER_MOCK", "1")
    monkeypatch.setenv("FLASK_SECRET_KEY", "test-secret")
    monkeypatch.setenv("OVERSEER_PROXY_HOPS", "1")
    app = create_app()
    crawler = app.test_client()
    nginx = {"Host": "overseer.example", "X-Forwarded-Proto": "https", "X-Forwarded-For": "203.0.113.7"}

    previews = {}
    for rule in app.url_map.iter_rules():
        if rule.endpoint in COUNTED_PAGES:
            path = rule.rule.replace("<slug>", "nvda")
            page = crawler.get(path, headers=nginx)
            assert page.status_code == 200
            previews[path] = dict(re.findall(
                r'<meta property="og:([^"]+)" content="([^"]+)">', page.get_data(as_text=True)))
            assert f'<link rel="canonical" href="https://overseer.example{path}">' in page.get_data(as_text=True)

    assert len(previews) > 10
    assert len({(tags["title"], tags["description"]) for tags in previews.values()}) == len(previews)
    for path, tags in previews.items():
        assert tags["url"] == f"https://overseer.example{path}"
        assert tags["image"].startswith("https://overseer.example/")
        image = crawler.get(tags["image"].removeprefix("https://overseer.example")).data
        assert image.startswith(b"\x89PNG")
        assert struct.unpack(">II", image[16:24]) == (int(tags["image:width"]), int(tags["image:height"]))
        if own := "/static/" not in tags["image"]:
            # X writes the page's title here, so nothing to read may be under it.
            assert len(Image.open(BytesIO(image)).crop((0, 520, 560, 630)).getcolors()) == 1
        assert own == (path in ("/funding", "/perps/nvda"))


def test_response_cache_is_size_bounded_and_never_replays_cookies(tmp_path) -> None:
    bounded = ResponseCache(str(tmp_path / "bounded"), max_bytes=4)
    oversized = bounded.put("large", Response(b"12345"))
    assert oversized.headers["X-Overseer-Cache"] == "BYPASS"
    assert bounded.get("large") is None

    cache = ResponseCache(str(tmp_path / "cache"))
    original = Response(b"public")
    original.set_cookie("session", "private")
    cache.put("public", original)
    cached = cache.get("public")
    assert cached is not None
    assert "Set-Cookie" not in cached.headers


def test_full_response_cache_drops_what_expires_soonest(tmp_path) -> None:
    cache = ResponseCache(str(tmp_path), max_entries=2)
    for key, ttl in (("short", 30), ("long", 300), ("longer", 600)):
        cache.put(key, Response(b"public"), ttl_seconds=ttl)
    assert [cache.get(key) is not None for key in ("short", "long", "longer")] == [False, True, True]
    assert len(list(tmp_path.iterdir())) == 2


def test_workers_share_cached_responses_until_the_next_deploy(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("OVERSEER_MOCK", "1")
    monkeypatch.setenv("FLASK_SECRET_KEY", "test-secret")
    monkeypatch.setenv("OVERSEER_CACHE_DIR", str(tmp_path))
    monkeypatch.setenv("OVERSEER_CACHE_GENERATION", "1")
    path = "/api/venue-volume"
    stored = create_app().test_client().get(path)
    shared = create_app().test_client().get(path)
    assert (stored.headers["X-Overseer-Cache"], shared.headers["X-Overseer-Cache"]) == ("MISS", "HIT")
    assert (shared.data, shared.content_type) == (stored.data, stored.content_type)

    monkeypatch.setenv("OVERSEER_CACHE_GENERATION", "2")
    assert create_app().test_client().get(path).headers["X-Overseer-Cache"] == "MISS"


def test_static_urls_change_when_their_file_does(tmp_path, monkeypatch) -> None:
    # Static URLs are cached for a year, so a changed file must get a new URL:
    # a reused tag kept browsers on stale funding page code once.
    monkeypatch.setenv("OVERSEER_MOCK", "1")
    monkeypatch.setenv("FLASK_SECRET_KEY", "test-secret")
    app = create_app()
    app.static_folder = str(tmp_path)
    asset = tmp_path / "app.css"
    asset.write_text("a{}")
    with app.test_request_context():
        first = url_for("static", filename="app.css")
        assert url_for("static", filename="app.css") == first
        asset.write_text("a{color:red}")
        stat = asset.stat()
        os.utime(asset, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))
        changed = url_for("static", filename="app.css")
    assert "?v=" in first
    assert changed != first


def test_every_page_asset_url_carries_a_version(client) -> None:
    html = client.get("/funding").get_data(as_text=True)
    assets = re.findall(r'(?:src|href)="(/static/[^"]+)"', html)
    assert assets
    assert all("?v=" in url for url in assets), assets


def test_trade_flow_keeps_builder_exchanges_apart(app, client, monkeypatch) -> None:
    now = datetime.now(timezone.utc).replace(second=0, microsecond=0)

    def flow(exchange: str, symbol: str) -> dict:
        return {"exchange": exchange, "symbol": symbol, "ts": now, "trades": 1, "volume": 1, "buy_volume": 1,
                "sell_volume": 0, "notional": 1, "large_trades": 0, "imbalance_pct": 100, "large_imbalance_pct": None,
                "max_trade_notional": 1}

    # TradeXYZ and Entropy are both stored as Hyperliquid's. One line drawn from
    # the two would name each minute twice, which the chart refuses.
    monkeypatch.setattr(app.extensions["read_storage"], "trade_flow_multi", lambda symbols, **_: [
        flow("binance", "NVDA/USDT"), flow("hyperliquid", "io:NVDA"), flow("hyperliquid", "xyz:NVDA")])
    series = client.get("/api/trade-flow?asset=NVDA").json["series"]
    assert {venue: len(rows) for venue, rows in series.items()} == {
        "binance": 1, "hyperliquid:io": 1, "hyperliquid:xyz": 1}
