# overseer

Market-data collection + dashboard for crypto venues (Binance, Bybit,
Hyperliquid, Lighter, Extended, BULK, RISEx, Bullet, Phoenix, Backpack) and
QFEX, which lists traditional assets only. Two independent processes sharing one
TimescaleDB:

* **scheduler** — async ingest: OHLCV bars, settled funding, OI/volume and
  top-of-book snapshots per `symbols.toml`; public trade streams (1-minute flow
  for configured markets, tracked wallets' fills and large trades from every
  Hyperliquid and Lighter market); and five-minute execution samples and order-book
  depth for every asset.
* **web** — Flask public analytics dashboard (price, bid–ask spread and
  volume/open-interest charts; spot-perp basis; funding; flow; wallets;
  order-book depth), execution-cost and margin calculators, an anonymous
  Positions tool and a health page behind a login.

## Setup

```sh
uv sync

# fresh database (TimescaleDB required), then apply migrations IN ORDER:
for f in migrations/*.sql; do psql "$DATABASE_URL" -f "$f"; done
```

When an update adds a migration, apply it before restarting the scheduler and
reloading the web app: `psql "$DATABASE_URL" -f migrations/0NN_name.sql`.

Configuration is env-driven (see `.env.example` — nothing auto-loads a .env
file; export the vars or use `uv run --env-file .env`):

| var | purpose |
|---|---|
| `DATABASE_URL` | Timescale DSN, both processes |
| `FLASK_SECRET_KEY` | web session signing; set for any non-dev deploy |
| `DISCORD_WEBHOOK_URL` | default Discord webhook: every post without its own channel below, and venue TVL drops (optional) |
| `DISCORD_ERRORS_WEBHOOK_URL` | job failures and recoveries, the daily heartbeat, funding-unit warnings (optional) |
| `DISCORD_FUNDING_WEBHOOK_URL` | funding payments worth collecting and cross-venue price gaps (optional) |
| `DISCORD_LISTINGS_WEBHOOK_URL` | the daily listings check (optional) |
| `OVERSEER_LIGHTER_TOKEN` | a Lighter read-only token (`ro:…`, made at app.lighter.xyz/read-only-tokens), never a trading key (optional; see below) |
| `TELEGRAM_BOT_TOKEN` | the bot people set their own alerts with; only the scheduler uses it (optional; see Telegram alerts) |
| `TELEGRAM_BOT_NAME` | that bot's username, for the links to it on the site; only the web app uses it (optional) |
| `OVERSEER_SYMBOLS_FILE` | path to symbols.toml (default: ./symbols.toml, cwd-relative) |
| `OVERSEER_FUNDING_ALERT_BPS` | bps a funding payment must leave after costs for Discord to hear of it (default: 5) |
| `OVERSEER_TVL_DROP_PCT` | how far (%) a venue's TVL must fall below its trailing high to alert (default: 10) |
| `OVERSEER_TVL_DROP_HOURS` | hours of TVL history that high covers (default: 6) |

What gets scraped lives in `symbols.toml` (venues × assets), read once at
startup: restart the scheduler and reload the web app after changing it. The
scheduler refuses to start on a bad file.

`[asset_metadata.*]` gives an asset its class, group and label. Display names are
`VENUE_NAMES` in `src/core/symbols.py`, and `[hyperliquid_deployers.*]` for HIP-3
deployers (`hip3:tradexyz`). `[referrals]` maps an exchange id to our sign-up
link, shown only to visitors known to be outside the UK (deployment step 7).
`orderbook = true` stores a venue's best bid and ask every 60 seconds, or every
`orderbook_poll_seconds`. The collection times on `/about` are typed by hand in
`about.html`: change them with the schedules.

Lighter allows 60 requests a minute per IP and blocks the IP for up to a minute
past that. Every Lighter market costs the scheduler two a minute, so the 32
configured need about 65. With `OVERSEER_LIGHTER_TOKEN` set they count against the
token's account instead, which must be Plus (80 a minute) or Builder (800), and
the IP's 60 are left to the website. Without it the scheduler stays at 48 and
skips about one Lighter run in four. A bad or expired token stops the scheduler at
startup, because Lighter refuses every request that carries one.

Hyperliquid allows 1,200 weight a minute per IP, visitors' requests included. The
scheduler uses about 900 of it: 20 for every market's candle each minute, 2 for a
book, and settled funding, 20 a market, spread over the first ten minutes of the
hour. Add candles there with care; Entropy's markets have none for that reason.

Extended takes a full snapshot of each order book once a minute, and its REST
endpoint serves only that. Its books and best prices come from its stream instead,
the snapshot plus every change since (`ExtendedScraper.fetch_book`). The first read
of a market takes a second or two; its stream then stays open while reads keep
coming, about 33 of them in the scheduler and one per asset being viewed. Its 24/7
markets are flagged off-hours while their reference market is shut, but still trade.

Funding rates are stored as what one settlement charges, with that settlement's
interval, so APR = rate × 8760 ÷ interval hours. Rates quoted per 8 hours but
settled hourly (Lighter's current rate, all of Bullet's) are converted when
collected.

QFEX lists only traditional assets. Every request pins a dated API version: read
<https://docs.qfex.com/websocket/changelog> before raising `API_VERSION` in
`data_collection/exchanges/qfex.py`. QFEX annualises funding over the 120 hours a
week it is charged, so its own figure reads about 1.4× below our APR.

Phoenix's SPY and QQQ are ETFs at about a tenth of the index, so they are not
listed under the S&P 500 and Nasdaq 100.

Backpack's stock perpetuals track the share itself. Since 10 December 2026 their
funding has no interest part, so it is zero while the premium stays within
±0.05%. Its market orders stop 1% from the best price (3% on AAVE) and the rest
expires, so the estimator leaves out its book past that. `MSFT.US` is not listed
yet: it had not opened on 26 December.

## Run

```sh
# ingest
uv run overseer-scheduler

# web dashboard
uv run flask --app web:create_app run --debug                         # dev
uv run gunicorn --config deploy/gunicorn.conf.py "web:create_app()"  # prod smoke

# Optional dashboard login (not needed for Positions or public analytics):
uv run flask --app web:create_app create-user you@example.com
# Add --internal only if the account also needs /health and /visits.
```

## Execution estimator

**Tools → Execution estimates** (`/execution`) prices a buy, a sell or a round
trip of $10k, $100k, $1m and $10m at every venue listing the asset, from the order
books they publish at that moment. It is an estimate, not an order router, and
nothing from those books is stored.

* **Cost** is the taker fee plus slippage from the venue's own best price, so it
  leaves out the spread and price differences between venues. A round trip
  includes the spread and both fees.
* **Best** compares prices in USD after fees. A venue is shown but not ranked when
  its fee, exchange rate or funding is unknown, its book is over ten seconds old,
  or the size is more than its book or order limit allows.
* **Hold** adds funding: the current rate for up to a day, and beyond that the
  last 24 hours of settled funding, repeated. It is not a forecast.
* **≥ N bps** is a floor, where the venue sent only part of its book. **Grouped
  depth** carries on from Hyperliquid's 20 levels with its coarser books, which
  can only overstate the cost.
* **Quoted, not firm** marks Extended's request-for-quote (RFQ) markets, whose
  public book is market makers' indicative prices rather than resting orders. It is
  priced the same way but never ranked, and never sets the reference price.

Fee tiers and token discounts are typed in `src/core/execution_fees.py`, each with
its source and the date it was checked. Venues change them, so re-check now and
then. A fee that isn't published stays `None`, which never ranks, rather than 0.

People viewing the same asset share one read of the exchanges for five seconds, so
requests to them grow with the assets being watched, not the visitors
(`data_collection/execution_reader.py`).

### Cheapest venue history

Every five minutes the scheduler captures the same books for every asset at least
two compared venues list, one asset at a time so the venues never see them all at
once, and stores each venue's average fill before fees at $10k, $100k and $1m. Fees
are applied when the page reads them, so changing a fee never rewrites history. A
comparison needs two venues with a complete, fresh quote and a known fee, and leaves
funding out. It adds about 505,000 rows a day, compressed after two days.

## Asset pages

`/perps` lists every asset the cost history covers and where it is cheapest.
`/perps/nvda` compares one asset on every exchange: the usual (median) cost to open
and close over the past 24 hours, how far each price sits from the middle one now
and usually, depth near the price, funding now and paid so far, open interest,
volume and liquidations. The server writes the figures into the page, so search
engines see them, and reads them at most every five minutes (`ASSET_TTL_SECONDS`,
`web/views/assets.py`). An asset added to `symbols.toml` gets its page by itself.

A day of captures is half a million rows, too slow to read while a visitor waits. So
the scheduler works the usual costs and price gaps out once an hour
(`usual_costs:hourly`) and keeps only the latest in `usual_costs`; the captures
themselves are all kept.

`/sitemap.xml` lists every public page for search engines and `/robots.txt` points
to it. A new page needs adding to `PUBLIC_PAGES` in `web/views/crawlers.py`; asset
pages add themselves. `/api/` stays open to crawlers, because the live tools are
blank without it, but its answers are marked `noindex`.

## Price gaps

**Tools → Price gaps** (`/price-gaps`) ranks the assets by what a price difference
leaves after the cost of trading it. Exchanges sit at steady distances from one
another, and a steady distance saves nothing: always cheaper to buy from is always
cheaper to sell to. So each price is compared with that exchange's own usual place
(`usual_costs.gap_bps`, worked out hourly), as the Discord alert does, and each row
is the pair of exchanges with most left after opening and closing $10K on both
(`core/price_gaps.py`).

The table comes from the five-minute captures, which read every exchange for an
asset at the same moment. The stored best bids and asks are newer but up to a minute
apart, enough to invent a gap. While the page is open the first three rows with
something left are read live each minute, and **[check now]** reads any row; a live
reading is shared for 15 seconds. The server draws every row and `price_gaps.js`
fetches that markup, so there is one way to draw one.

## Dividends

A perp falls with its stock when a dividend is paid, and the exchanges make up for it
through funding, charged to whoever is short: some in one go, some over the hours
before. Until then they price the stock far apart, which looks like a gap and is only
the dividend about to change hands. On 14 December 2026 EWY was 5% dearer on Binance
than on Hyperliquid; hours later Binance charged everyone short there 11.6%.

No exchange publishes the dates for programs to read, so `core/dividends.py` goes by
the funding. Once any exchange has paid a stock's longs 40 bps or more within a day, it
counts as a likely dividend for three days: **Price gaps** shows no profit on it, and no
alert about its price or its funding goes out. That can be hours late, so any other
stock with something left carries a warning.

Over the 30 days to 28 December 2026 this marked EWY, KORU and SAMSUNG, and by mistake
MSTR and NET for three or four days. On 17 days of last prices from Binance, Bybit and
Hyperliquid it held back 19 of 30 price gap alerts on those three, among them 11 of the
16 that would have lost money, and none of 191 on other stocks.

## Funding payments

Funding goes to whoever holds a position at one moment, on the hour, so a few minutes
can earn a whole payment. But opening and closing on two exchanges costs far more than
most payments bring: 25% a year is 0.3 bps an hour, against about 19 bps of costs. So
an alert never goes by the rate, only by what one payment leaves after costs
(`core/funding_payments.py`). In the week to 28 December 2026 ten did, on two stocks
with a dividend coming, which are now left out (see Dividends).

`scheduler/funding_payments.py` looks five minutes before each hour, when a rate has
all but settled, and first reads every rate again and the books of any asset that could
pay enough. Markets need $1M of open interest. Costs are for $10K on each side at a new
account's fees, so if yours are lower, lower `OVERSEER_FUNDING_ALERT_BPS`. Phoenix's
funding builds up between payments and QFEX does not say whether its does, so what they
would pay for a few minutes is not counted on, though what they would charge is.

Prices soon give a payment back. KORU's at 16:00 UTC on 28 December collected 118 bps,
and within four minutes Bybit's price had fallen 112 bps against Hyperliquid's. So
messages say to close within a couple of minutes, and a level needs some room.

## Telegram alerts

People set their own alerts with a Telegram bot: a price gap, or a single funding
payment, that leaves so many bps after costs, on one asset or on all of them. It is
off until it is set up:

1. In Telegram, send `/newbot` to [@BotFather](https://t.me/BotFather). It asks for a
   name and a username, and answers with a token. The token is a password: whoever
   has it can read what people send the bot and write to all of them.
2. Send it `/setjoingroups` and choose Disable, then `/setprivacypolicy` with
   `https://dashboard.overseer.so/about#privacy`. Telegram requires a policy.
3. Put the token and the username in `.env` as `TELEGRAM_BOT_TOKEN` and
   `TELEGRAM_BOT_NAME`, recreate the scheduler's container and **restart** the web app:
   a reload keeps the old environment.

The scheduler does the rest. `scheduler/telegram.py` asks Telegram for messages, so
nothing is open to the internet, and answers them. `scheduler/telegram_alerts.py`
checks an asset's price gap as soon as its prices are captured, with the page's own
sums but leaving out a price that has stopped, and passes on the funding payments
above. Alerts are kept rare so that nobody mutes them: a chat hears about an asset
once a day at most, unless what it would leave after costs has doubled.

`telegram_alerts` keeps a chat ID and that chat's alerts, and nothing else is stored
or logged about anyone. `/stop`, or blocking the bot, deletes the rows. Messages link
only to this site: referral links may not be shown in the UK, and a chat does not say
where it is. To see what people use:

```sql
SELECT kind, nullif(asset, '') AS asset, count(*) FROM telegram_alerts GROUP BY 1, 2 ORDER BY 3 DESC;
```

Use a second bot for testing. Two schedulers on one token each get only some of the
messages.

## Margin calculator

**Tools → Margin calculator** (`/margin`) compares venues at equal safety: the
capital each needs to keep a position, or a pair of them, open through the price
move you choose, and the cost of opening, holding and closing it. That capital is
the loss at the move plus the venue's maintenance margin, and at least size ÷ its
maximum leverage. BULK is the only venue that offsets correlated positions. The
formulas are in `src/core/margin.py`, each venue's rules in
`src/data_collection/execution.py`.

**Binance's tiers are copied by hand**, because its API wants a key: BTC, ETH and
SOL are in `src/core/margin_tables.py`, with the date. Copy them again every few
months; every other venue's are read live.

## Depth heatmap

**Tools → Depth heatmap** (`/depth`) draws the scheduled Execution captures: how
much was resting within 100 bps of the mid, per coin and venue. Exchanges send
only part of their book (for BTC, Binance and Bybit about ±16–28 bps, Hyperliquid
±2.4), which the chart shows differently from "nothing resting". Every captured
asset is stored, except on Extended's quote-only markets, which have no order book.

## Positions

**Tools → Positions** follows the perpetual positions and settled funding of any
Hyperliquid, Lighter, BULK or RISEx account, without signing in. It only reads:
trading keys are refused, and nothing is signed or sent.

Nothing about those accounts is stored here. The watchlist (up to 32 accounts)
lives in the browser tab; Lighter read-only tokens and the readings live only in
page memory. The server passes addresses and tokens to the exchanges and forgets
them, so never log or trace the bodies of `/api/positions` requests.

RISEx publishes no list of a wallet's subaccounts, so each is added by address.
Lighter's private funding needs a token from
<https://app.lighter.xyz/read-only-tokens/>. USD figures use today's exchange
rate and are blank when it is missing or over five minutes old. The exchange
logos in `static/img/exchanges` come from the venues' own brand kits and sites.

## Trade streams, tracked wallets and large trades

The scheduler keeps one public trade socket per venue with `stream` set in
`symbols.toml`. What it keeps from each trade:

| Kept | Where | From |
| --- | --- | --- |
| 1-minute flow (volume, taker split, large-trade count, OHLC) | `trades_1m` | configured markets |
| Raw trades around funding settlements | `trades` | configured markets |
| Every fill of a tracked wallet: its own side, maker or taker | `wallet_fills` | every subscribed market |
| Trades of at least `large_trade_usd`, with both accounts | `large_trades` | every subscribed market |
| Liquidations of at least `liquidation_usd` | `liquidations` | every market of the venues that publish them |

Wallets and large trades cover Hyperliquid and Lighter, whose trade feeds name
both accounts. Liquidations are a minimum: Binance publishes only the largest per
market each second, BULK only what its liquidator handled and Hyperliquid none.
Each feed and its quirks are described at the top of
`data_collection/exchanges/liquidations_ws.py`.

Tracked wallets are `[[wallets]]` entries (`venue`, `address`, `label`); addresses
sharing a label show as one wallet. The labels come from a community list, so check
an address on-chain before relying on one. After an outage the scheduler fetches
up to an hour of their missed fills, but not large trades. Neither venue serves
position history, so a wallet's Position chart starts when you add it.

## UI development

Preview without a database using the built-in generated data:

```sh
npm ci
npm run css
OVERSEER_MOCK=1 uv run flask --app web:create_app run --debug
```

The health page's login is `mock@overseer.local` / `mock`. Execution, Margin and
Positions still ask the real exchanges.

Run `npm run css` after changing a template, script or style: `app.css` is
committed, and GitHub's checks fail if it is out of date. The shared files open
with the rules they enforce, so look there before adding something new:

* `css/base.css`: the colours, as variables. Change one and every page and chart
  follows; the footer's colour-blind mode swaps two of them.
* `css/components.css`: buttons, tables, cards, labels, and when the accent and
  yellow are used.
* `js/format.js`: every number, amount, time and age goes through it.
  `core/formats.py` follows the same rules for figures the server writes.
* `js/venues.js`: venue colours and names, and the look of every chart.
* `js/reliability.js`: loading and error states, refreshes and saved filters.
* `js/command.js`: the go-to prompt (**Ctrl+K**, ⌘K or **/**), which no page
  mentions on purpose. Type a page and what to show on it: `flow eth`,
  `funding binance risex`, `depth eth bybit`.
* `templates/base.html`: how a page looks in search results and when shared on X,
  Discord and the like. Every public page sets its title, `heading` and `summary`,
  plus a `description` where the summary says too little on its own. The picture,
  `img/share.png`, and the icons have the colours baked in, so redraw them if
  those change.

On screen, **Asset** and **Window** name those pickers, "Unknown" is a value that
exists but isn't known and "Unavailable" one that couldn't be fetched. Peach is
the interface itself and yellow needs attention; blue and purple mean direction;
green and red are kept for money. A page's **How this works** holds only what the
page can't show itself.

API answers are shared between visitors for 30 seconds, or longer where the data
changes more slowly (`CACHE_SECONDS`, `web/views/api/common.py`). **[retry]**, the
feed age and the live fills read the database, at most once every five seconds.

## Checks

```sh
TEST_DATABASE_URL=postgresql://postgres:postgres@localhost/overseer_test \
  uv run --extra dev pytest -q
```

Use a separate database; without `TEST_DATABASE_URL` the database tests are
skipped. GitHub runs the same on every push, with `ruff`, a check that the page
scripts parse and `app.css` is rebuilt, and a test build of the scheduler's image.

Every Monday it also checks every locked package for known vulnerabilities and
emails you if it finds one (locally: `uv audit`, `npm audit`). Raise the package
(`uv lock --upgrade-package NAME`, or `npm update NAME`) and redeploy; if no fix
is out yet, add `--ignore-until-fixed ID` to `uv audit` in
`.github/workflows/audit.yml`. It covers packages only: Ubuntu, Nginx, Docker and
the database image need their own updates. In a public repository GitHub pauses it
after 60 days without a commit.

## Deploying the web app with Gunicorn and Nginx

The checked-in deployment assumes Debian/Ubuntu, a checkout at
`/opt/overseer`, and an `overseer` system user. Nginx is the public process;
Gunicorn listens only on `127.0.0.1:8000`.

1. Install the locked Python environment. This puts Gunicorn at the exact path
   used by systemd:

   ```sh
   cd /opt/overseer
   uv sync --frozen
   ```

2. Populate `/opt/overseer/.env`. `DATABASE_URL` and a stable,
   randomly-generated `FLASK_SECRET_KEY` are required.

3. Install and start the Gunicorn service:

   ```sh
   sudo install -m 0644 deploy/systemd/overseer-web.service \
     /etc/systemd/system/overseer-web.service
   sudo systemctl daemon-reload
   sudo systemctl enable --now overseer-web
   curl -I http://127.0.0.1:8000/
   ```

4. Get a certificate, which Certbot then renews on its own. `overseer.conf`
   names `dashboard.overseer.so`: change it there and in `core/config.py`
   (`SITE_URL`, where alerts link to) for another address.

   ```sh
   sudo apt-get install nginx certbot python3-certbot-nginx
   sudo certbot certonly --nginx -d dashboard.overseer.so
   sudo certbot renew --dry-run
   ```

5. Install the site, and repeat the copy, test and reload whenever the file
   changes:

   ```sh
   sudo ln -sfn /etc/nginx/sites-available/overseer /etc/nginx/sites-enabled/overseer
   sudo install -m 0644 deploy/nginx/overseer.conf /etc/nginx/sites-available/overseer
   sudo nginx -t && sudo systemctl reload nginx
   ```

   It limits each visitor to 200 requests at once and then five a second, well
   above what any page needs, and answers 429 past that. Open only ports 80 and
   443 in the firewall; port 8000 stays private. Keep nginx updated: HTTP/2,
   which this site uses, has memory bugs before `1.18.0-6ubuntu14.23` on Ubuntu
   22.04 (`dpkg-query -W nginx` shows yours).

6. Operate and inspect the service:

   ```sh
   sudo systemctl status overseer-web nginx
   sudo systemctl reload overseer-web     # graceful Gunicorn worker replacement
   journalctl -u overseer-web -f          # each request line ends in its duration, e.g. 42ms
   ```

7. Install the monthly refresh of the visitor-country database. Referral links
   are shown only to visitors whose country is known and is not the UK
   (`web/referrals.py`), so until the first run they are hidden from everyone:

   ```sh
   sudo install -m 0644 deploy/systemd/overseer-geoip.service \
     deploy/systemd/overseer-geoip.timer /etc/systemd/system/
   sudo systemctl daemon-reload
   sudo systemctl enable --now overseer-geoip.timer
   sudo systemctl start overseer-geoip.service
   ```

   The timer repeats this on the 3rd of each month, and web workers pick up the
   new file within a minute. `OVERSEER_GEOIP_DB` moves it.

Request flow: browser → Nginx/TLS → Gunicorn → Flask → TimescaleDB. Nginx
overwrites the forwarded client and scheme headers; Flask trusts exactly one
proxy hop.

## Deploying the scheduler

`docker compose up -d --build scheduler` runs it in a container beside the
database; `docker compose build --pull scheduler` also updates the base image. To
run it under systemd instead, use `/etc/systemd/system/overseer-scheduler.service`:

```ini
[Unit]
Description=overseer market-data scheduler
After=network-online.target postgresql.service
Wants=network-online.target

[Service]
User=overseer
WorkingDirectory=/opt/overseer
EnvironmentFile=/opt/overseer/.env
ExecStart=/usr/local/bin/uv run overseer-scheduler
Restart=on-failure
RestartSec=10

[Install]
WantedBy=multi-user.target
```

`WorkingDirectory` matters: `symbols.toml` is resolved relative to it. Restarting
is safe either way: jobs resume from the newest stored row.

## Backups

`deploy/backup/overseer-backup` dumps the database and stores it encrypted with
restic, keeping 7 daily, 4 weekly and 6 monthly copies. `overseer-backup.timer`
runs it daily at about 03:17 UTC, with the repository and password in
`/etc/overseer-backup.env`. `systemctl status overseer-backup` shows the last run.
Try a restore now and then.

## Monitoring

What Discord posts:

* **Jobs** failing and recovering, one post per venue. The first change waits 90
  seconds for the rest to join it, and one that recovers meanwhile is not posted.
  A daily digest comes at 08:00 UTC.
* **Funding payments**, five minutes before one that leaves `OVERSEER_FUNDING_ALERT_BPS`
  after the cost of opening and closing on both exchanges. Most days have none.
* **Price gaps**: a venue trading 25 bps or more (50 for traditional assets) from
  its own usual place among the others for 10 minutes. "Has not moved" means its
  market may be closed or its feed stale. A stock that looks to be paying a dividend
  is left out of this and of funding payments.
* **Wrong prices**: a candle, best bid and ask or mark price over 15% from the middle
  of the same asset's prices that minute, about three minutes after it is stored, and
  an all-clear after ten without one. A mistake of ours or the exchange's, or a ticker
  that means something else there. Assets with fewer than three prices are not judged.
* **TVL** `OVERSEER_TVL_DROP_PCT` below its recent high: an exploit, a run, or only
  falling token prices. DefiLlama updates about once a day, so it can come a day
  late.
* **Listings**, at 06:20 UTC: a tracked asset a venue newly lists, with the line to
  add, and a configured market it dropped. On Mondays also untracked assets now on
  three or more exchanges. A ticker can be another asset elsewhere: check first.
* **Funding units**: a venue whose usual crypto funding rate is 2× or more away
  from the others', which is a unit mistake in our data, not a market move.

Where to look:

* `/health` lists every job and series, marks the stale ones and shows the country
  database's age. It catches a job that succeeds while its venue returns nothing.
  `telegram:bot`, `telegram:gaps` and `telegram:funding` are people's own alerts.
  `alert:funding-payments` runs at 54 minutes past each hour.
* `SELECT * FROM job_runs WHERE last_status='fail'` says the same in SQL, up to 30
  seconds behind.
* `docker compose logs scheduler`, or `journalctl -u overseer-scheduler`, has
  failures and skipped runs. Successful runs are not logged.

## Visitor counts

`/visits`, for accounts made with `--internal`, shows how often each page is opened
and which sites people come from. `web/visits.py` adds one to a daily tally
(`page_views`) per page and source, and that is all it keeps: no cookie, script,
address, browser, country or time of day. So it counts visits, not people: someone
who comes twice counts twice.

It counts a request only when the browser marks it as someone opening a page (the
`Sec-Fetch` headers), which leaves out scripts, frames, link previews and reloads,
and it skips crawlers and anyone signed in. Browsers from before about 2023 do not
send those headers, so they are missed.

The app's request log leaves out visitors' addresses. Nginx's own logs still have
them. The Privacy section of `/about` promises all of this: change them together.
