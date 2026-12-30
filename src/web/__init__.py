"""Web app factory.

    flask --app web:create_app run --debug            # dev
    gunicorn "web:create_app()" -w 2 -b 0.0.0.0:8000  # prod (behind a reverse proxy)

This process reads market data and serves anonymous, transient account reads for
the browser-local Positions tool. Wallet configuration and tokens never enter
the database. Persistent market-data collection stays in the scheduler process.

User accounts are CLI-only (no self-registration):

    flask --app web:create_app create-user you@example.com --internal
"""

from __future__ import annotations

import atexit
import functools
import hashlib
import os
import secrets
import shutil
import tempfile

import click
from flask import Flask, jsonify, render_template, request, send_from_directory
from werkzeug.exceptions import HTTPException
from werkzeug.middleware.proxy_fix import ProxyFix

from core.config import settings
from core.formats import FILTERS
from core.geoip import CountryLookup
from core.symbols import read_symbols
from data_collection.execution_reader import ExecutionReader
from storage.queries import ReadStorage
from web import auth as auth_module
from web.cache import Memo, ResponseCache
from web.limits import website_shares
from web.market_board import BOARD_TTL_SECONDS, SLOW_TTL_SECONDS
from web.position_reader import PositionReader
from web.referrals import load_referrals, referral_links
from web.views import api, assets, crawlers, execution, margin, pages, positions, price_gaps
from web.views.api.wallets import FILL_ROLLUP_TTL_SECONDS
from web.visits import count_visits


def _shared_directory() -> str:
    """Where the web workers share cached responses and each exchange's allowance, as
    deploy/gunicorn.conf.py sets it. A process on its own (dev, tests) gets a private
    one, removed on exit."""
    directory = os.getenv("OVERSEER_CACHE_DIR")
    if not directory:
        directory = tempfile.mkdtemp(prefix="overseer-cache-")
        atexit.register(shutil.rmtree, directory, ignore_errors=True)
    return directory


def _env_bool(name: str) -> bool:
    value = os.getenv(name, "false").strip().lower()
    if value in {"1", "true", "yes", "on"}:
        return True
    if value in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"{name} must be a boolean")


def _proxy_hops() -> int:
    try:
        hops = int(os.getenv("OVERSEER_PROXY_HOPS", "0"))
    except ValueError as exc:
        raise ValueError("OVERSEER_PROXY_HOPS must be an integer") from exc
    if hops < 0:
        raise ValueError("OVERSEER_PROXY_HOPS must not be negative")
    return hops


@functools.lru_cache(maxsize=512)
def _file_digest(path: str, mtime_ns: int) -> str:
    with open(path, "rb") as file:
        return hashlib.blake2b(file.read(), digest_size=5).hexdigest()


def _static_version(static_folder: str, filename: str) -> str | None:
    """A hash of the file's content, so a changed file gets a new URL and the
    year-long cache on versioned static URLs (deploy/nginx) never serves a
    stale copy. Keyed by modification time too, so a development server sees
    edits at once."""
    path = os.path.join(static_folder, filename)
    try:
        return _file_digest(path, os.stat(path).st_mtime_ns)
    except OSError:
        return None


def create_app(database_url: str | None = None) -> Flask:
    app = Flask(__name__, template_folder="templates")
    proxy_hops = _proxy_hops()
    if proxy_hops:
        app.wsgi_app = ProxyFix(
            app.wsgi_app,
            x_for=proxy_hops,
            x_proto=proxy_hops,
        )
    app.config.update(
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=_env_bool("OVERSEER_SECURE_COOKIES"),
    )

    @app.url_defaults
    def _version_static_urls(endpoint: str, values: dict) -> None:
        if endpoint == "static" and "filename" in values and app.static_folder:
            version = _static_version(app.static_folder, values["filename"])
            if version:
                values["v"] = version

    app.secret_key = os.getenv("FLASK_SECRET_KEY", "")
    if not app.secret_key:
        # Dev fallback: random per boot (sessions reset on restart). Set
        # FLASK_SECRET_KEY in .env for anything beyond local development.
        app.secret_key = secrets.token_hex(32)
        app.logger.warning("FLASK_SECRET_KEY not set — using a per-boot random key")

    mock = os.getenv("OVERSEER_MOCK", "").lower() in ("1", "true", "yes")
    # Read once: the registry for every view, the tables for what follows, and
    # the file itself for the health page's list of collected series.
    symbols = read_symbols(settings.symbols_file)
    app.extensions["symbols"] = symbols.registry
    app.extensions["symbols_file"] = symbols
    if mock:
        # UI testing with no database: storage.mock serves every read query with
        # deterministic realistic data; log in as mock@overseer.local / mock.
        from storage.mock import MOCK_WALLETS, MockStorage
        storage = MockStorage(symbols.registry)
        app.logger.warning("MOCK MODE — serving generated data, no database")
        wallets = MOCK_WALLETS
    else:
        storage = ReadStorage(database_url or settings.database_url)
        wallets = symbols.tables.get("wallets", [])
    # Tracked wallets ([[wallets]] in symbols.toml): the wallets page and the
    # large-trade labels come from here, not the database. Addresses sharing a
    # label are one wallet on every page; lower case, as the streams store them.
    app.extensions["tracked_wallets"] = [
        {"venue": w["venue"], "address": w["address"].lower(), "label": w["label"]} for w in wallets
    ]
    # Trade flow only exists where a venue streams trades (`stream` in
    # symbols.toml), so the Flow page offers only those assets.
    stream_venues = {venue for venue, section in symbols.venues.items() if section.get("stream")}
    registry = symbols.registry
    app.extensions["flow_assets"] = [
        asset for asset in registry.assets() if registry.listings(asset).keys() & stream_venues
    ]
    app.extensions["wallet_labels"] = {
        (w["venue"], w["address"]): w["label"] for w in app.extensions["tracked_wallets"]
    }
    # Liquidations are stored from each venue's liquidation_usd, so the page's
    # size filter starts at the lowest of them.
    floors = [section["liquidation_usd"] for section in symbols.venues.values()
              if "liquidation_usd" in section]
    app.extensions["liquidation_floor"] = min(floors) if floors else None
    app.extensions["read_storage"] = storage
    shared = _shared_directory()
    share = website_shares(os.path.join(shared, "limits"))
    app.extensions["position_reader"] = PositionReader(share)
    app.extensions["execution_reader"] = ExecutionReader(metadata_ttl=300, share=share)
    app.extensions["response_cache"] = ResponseCache(
        os.path.join(shared, "answers"), ttl_seconds=30, generation=os.getenv("OVERSEER_CACHE_GENERATION", ""))
    app.extensions["fill_rollup"] = Memo(ttl_seconds=FILL_ROLLUP_TTL_SECONDS)
    app.extensions["asset_pages"] = Memo(ttl_seconds=assets.ASSET_TTL_SECONDS)
    app.extensions["price_gaps"] = Memo(ttl_seconds=price_gaps.TABLE_TTL_SECONDS)
    app.extensions["live_price_gaps"] = Memo(ttl_seconds=price_gaps.LIVE_TTL_SECONDS)
    app.extensions["market_board"] = Memo(ttl_seconds=BOARD_TTL_SECONDS)
    app.extensions["market_facts"] = Memo(ttl_seconds=SLOW_TTL_SECONDS)
    app.extensions["country_lookup"] = CountryLookup(settings.geoip_db)
    app.extensions["referrals"] = load_referrals(symbols.tables)
    # For ui.about_note, which ends every page's "How this works".
    app.add_template_global(referral_links)
    app.jinja_env.filters.update(FILTERS)
    # Our Telegram bot, which the scheduler runs (scheduler/telegram.py); pages say
    # nothing of it where none is set up.
    bot = os.getenv("TELEGRAM_BOT_NAME", "").strip().lstrip("@")

    @app.template_global()
    def telegram_link(start: str) -> str | None:
        """Opens the bot on a kind of alert or an asset, in words it understands."""
        return f"https://t.me/{bot}?start={start}" if bot else None

    auth_module.init_auth(app, storage)
    app.register_blueprint(pages.bp)
    app.register_blueprint(api.bp)
    app.register_blueprint(positions.bp)
    app.register_blueprint(execution.bp)
    app.register_blueprint(margin.bp)
    app.register_blueprint(assets.bp)
    app.register_blueprint(crawlers.bp)
    app.register_blueprint(price_gaps.bp)

    # Errors keep the site's frame; API routes keep answering in JSON. Flask
    # hands an unhandled exception to the same handler, as a 500.
    titles = {
        403: ("Not allowed", "Your account can't open this page."),
        404: ("Page not found", "There's nothing at this address."),
        500: ("Something went wrong", "The page failed to load. Try again in a moment."),
    }

    @app.errorhandler(HTTPException)
    def http_error(error: HTTPException):
        if request.path.startswith("/api/"):
            message = "Internal server error" if error.code == 500 else error.description
            return jsonify(error=message), error.code
        title, message = titles.get(error.code, (error.name, error.description))
        return render_template("error.html", code=error.code, title=title, message=message), error.code

    @app.after_request
    def keep_data_out_of_search(response):
        """The pages belong in search results, not the JSON behind them."""
        if request.path.startswith("/api/"):
            response.headers["X-Robots-Tag"] = "noindex"
        return response

    count_visits(app, crawlers.COUNTED_PAGES)

    @app.get("/favicon.ico")
    def favicon():
        return send_from_directory(f"{app.static_folder}/img", "favicon-32.png", mimetype="image/png")

    @app.cli.command("create-user")
    @click.argument("email")
    @click.option("--internal", is_flag=True, help="Grant access to /health")
    @click.password_option()
    def create_user_cmd(email: str, internal: bool, password: str) -> None:
        """Create (or update) a web account. The only way accounts are made."""
        auth_module.create_user(storage, email, password, internal)
        click.echo(f"user {email} ready (internal={internal})")

    return app