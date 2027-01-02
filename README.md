# overseer

Market-data collection + dashboard for crypto venues (Binance, Bybit,
Hyperliquid, Lighter, Extended, BULK, RISEx, Bullet, Phoenix, Backpack) and
QFEX, which lists traditional assets only. Two independent processes sharing one
TimescaleDB:

* **scheduler** — async ingest: OHLCV bars, settled funding, OI/volume and
  top-of-book snapshots per `symbols.toml`; public trade streams (1-minute flow,
  tracked wallets' fills and large trades from every Hyperliquid and Lighter
  market); five-minute execution samples and order-book depth for every asset; and,
  from every market of every venue, what cannot be fetched again later (see
  Time-limited data).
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

On the server, pull an update as the user that owns `/opt/overseer`:
`sudo runuser -u overseer -- git pull`. When it adds a migration, apply that before
restarting the scheduler and reloading the web app:
`psql "$DATABASE_URL" -f migrations/0NN_name.sql`. When it changes `uv.lock`, install
what is new first: `sudo runuser -u overseer -- uv sync --frozen --no-cache`.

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

`[asset_metadata.*]` gives an asset its class and label, and says what our dividend
calendar lacks: `fund = true`, and in `ex_dates` the dates (see Dividends). Display names are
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
hour. Add candles there with care; Entropy's markets have none for that reason. The
website gets at most 250 more, for Positions and the live tools together, and
`web/limits.py` holds its share of every other exchange's limit. Past its share it
waits, so a long funding history loads a page every ten seconds or so.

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

## Price charts

**Charts** (`/charts`) go back to 13 July 2026, our first candles. Windows of up to 30 days
are merged from the 1-minute rows as they are read. Longer ones come from `ohlcv_1h`,
hourly candles the database keeps ready and brings up to date every hour, old ones too
when a minute in them changes (migration 030). Merged from minutes, one market's five
months took the server half a second, so four charts of ten exchanges took about ten,
close to the twelve the page waits; ready made, they take a twentieth of that.

Volume / open interest goes back as far, from each exchange's totals at every reading,
which the database keeps ready too (`venue_turnover`, migration 031): reading 30 days
of every market's took 15 seconds. Two other charts share the window menu and go less
far, which they mark "at most": bid–ask spreads 30 days and volatility 7.

Until 30 November 2026 some candles of Extended, BULK and QFEX were stored under
another of their markets. They were put right on 30 December; `ohlcv_replaced` keeps
every row that changed, as it was.

## Assets

The front page lists every asset the cost history covers, and where it is cheapest and
dearest.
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

## Funding page

`/funding` covers the assets in `symbols.toml` and every other perp that trades $1M a
day on two exchanges: about 250 assets on 30 December 2026. An asset joins or leaves
by itself as its volume changes (`web/market_board.py`). **Traded** hides the
exchanges where an asset trades less than that, or $10M or $100M, since a rate nobody
trades at can be anything.

Exchanges give one asset different names (Brent is BZ, XBR and BRENTOIL) and different
assets one name (QNT is a coin on Binance and a stock on Extended). So markets are
matched by name and price, within 10% (`core/market_match.py`). What a name does not
give away is listed under `[other_names]` in `symbols.toml`: if the page splits an asset
in two, add its other name there. A second thing of the same name shows as
"QNT (extended)".

For the assets in `symbols.toml` History shows what was paid. On other markets it shows
the live rate every hour, from `market_snapshots`, which began on 29 December 2026.

A stock's row says when its rates only reflect a dividend (see Dividends), and
"dividend?" where that is a guess.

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
through funding, charged to whoever is short. Binance and RISEx charge it in one go at
01:00 UTC on the ex-date (00:00 in summer, and 23:00 the evening before for Korean
stocks), except on leveraged funds such as TQQQ and KORU. Elsewhere it seeps out over
the hours or days before. Until then they price the stock far apart, which looks like a
gap and is only the dividend about to change hands. On 14 December 2026 EWY was 5%
dearer on Binance than on Hyperliquid; hours later Binance charged everyone short there
11.6%.

So from five days before an ex-date to the end of it, the dividend is taken off what a
price gap or a funding payment leaves, on **Price gaps** and in every alert. One whose
size we do not know takes off everything. Asset pages show the next. What
`core/dividends.py` goes by:

* **US companies**: Backpack's calendar, up to 90 days ahead
  (`/api/v1/stocks/corporateActions`), read hourly into `dividends` by
  `dividends:hourly`. `dividend_calendar` lists the stocks it covers.
* **EWY, KORU and SAMSUNG**: `ex_dates` in `symbols.toml`, typed from what their issuers
  publish; each says where. **They run out**: KORU's for 2027 were not published on
  29 December 2026, and the others end that year. A new fund or foreign stock needs
  its own.
* **A guess**, for funds, for SAMSUNG and for any stock whose calendar has not been
  read for three days. Once an exchange has paid its longs 40 bps or more within a day
  for no reason we know, it counts as a likely dividend for three days. That can be
  hours late, so without one these still carry a warning.

Checked on 29 December 2026. Binance pays each dividend as funding of its own, so its
history is an answer sheet. Over 44 days the calendar had 40 of 43 US companies' on
the exact day and to within 0.4 bps, among them all 17 of 40 bps or more; it lacked
EQT, GE Vernova and Rocket Lab. It had none of three foreign companies' (TSM, SKHY,
CCJ) and 9 of 17 funds'.

On 45 days of prices from Binance, Bybit and Hyperliquid, dividends made gaps of 10 bps
or more after costs on EWY, KORU and SAMSUNG for 200 hours. The guess alone, used until
then, let 18 of them through and the dates none. It also marked AMD, CRCL, MSTR and NET
for 518 hours between them, when none had a dividend. Prices began to part five days
ahead on SAMSUNG and four on EWY, and met within the hour once it was paid. But a gap is
measured against the past 24 hours, so for half a day after they seem to part the other
way, by up to 646 bps on EWY: hence the whole ex-date.

On the Funding page's other stocks the guess is for funds alone, and only while an
exchange still pays that fast. Over 60 days of trade.xyz's and Entropy's funding to 30
December 2026, 40 bps or more within a day was a dividend 6 times in 8 on those funds,
and at most once in 17 on foreign companies the calendar lacks (GigaDevice, MiniMax,
Unitree, Zhipu). Judged by the rate at one moment it was wrong nine times in ten.

Others looked at: Bybit's `/v5/market/corporate-action` had only stock splits, and
QFEX's `/calendar` has earnings. RISEx's `/v1/dividend-history` lists each dividend as
it is applied, too late to warn of it but good for checking.

## Funding payments

Funding goes to whoever holds a position at one moment, on the hour, so a few minutes
can earn a whole payment. But opening and closing on two exchanges costs far more than
most payments bring: 25% a year is 0.3 bps an hour, against about 19 bps of costs. So
an alert never goes by the rate, only by what one payment leaves after costs
(`core/funding_payments.py`). In the week to 28 December 2026 ten did, on two stocks
with a dividend coming, which is now taken off (see Dividends).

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
| 1-minute flow (volume, taker split, large-trade count, OHLC) | `trades_1m` | every subscribed market |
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

Hyperliquid opens each market's feed with its last 30 trades, on every connection.
Each trade is counted once by its id, so they fill in minutes missed while
disconnected instead of being counted twice. The minutes a connection drops and opens
in can still be short of a few trades, on every venue.

## Time-limited data

Most of what is stored here could be fetched again tomorrow. This could not: the
exchanges do not serve its history, or only a few days of it, so it is worth more
the longer it runs. It covers every perpetual a venue lists (Binance's and Bybit's in
USDT), about 3,100, not only the assets in `symbols.toml`
(`scheduler/recorders.py`, migration 028). So far only the Funding page reads any of
it: the first row below, and from the rules whether a market is on a coin or a stock.

| Kept | Where | How often | Why it cannot wait |
| --- | --- | --- | --- |
| Every market's price, index, funding as it stands, open interest and volume | `market_snapshots` | 5 minutes | Backpack, RISEx and Bullet serve no past open interest, nor does Hyperliquid's API. Funding histories list what was paid, not how the rate stood before |
| Whole order books on QFEX, BULK and RISEx | `market_books` | 15 minutes | They serve no past books (QFEX's docs say downloads are coming), and Tardis, 0xArchive and loris.tools do not list theirs |
| Leverage and margin limits, fees, funding caps, order sizes, hours, status | `market_rules` | Hourly, only what changed | Venues publish today's, not what they were |
| How each exchange answered: tries, failures, response times | `exchange_uptime` | Every minute | A status page, where there is one, tells what the venue admits to |
| 1-minute flow on every Hyperliquid and Lighter market | `trades_1m` | Live | Hyperliquid serves 5,000 candles: three and a half days |

Checked on 29 December 2026. Not worth storing, as it can be had later: open
interest on Binance (data.binance.vision), Bybit, Extended, QFEX and BULK; the order
books Phoenix and Bullet archive themselves (phoenixcdn.trade, data.bullet.xyz); and
most settled funding.

`every_market = true` under a venue in `symbols.toml` turns on its snapshots and
rules, `every_book = true` its order books. With the flow, all of it adds about 16 GB a
year to the database, measured on real data. The backup keeps a dump on the same disk,
about 12 GB a year more, and a second one while it writes the next (see Backups).

* A `market_rules` row holds until the market's next one. A row without rules means
  the venue stopped publishing the market. Some venues send prices among their rules,
  which would add a row a market every hour: `MOVING` in each reader names them, and
  `rules:hourly` fails for a venue once most of its markets change three hours
  running. Missing: Binance's leverage brackets, which need an API key, and BULK's
  margin surfaces, 844 KB a market.
* An exchange was down in a minute where most tries failed while others' did not. When
  they all fail at once it is our own connection. Being told to slow down is counted
  apart, as `refused`.

```sql
-- What each venue changed in the last day
SELECT venue, symbol, seen_at, rules FROM market_rules
WHERE seen_at > now() - interval '1 day' ORDER BY seen_at DESC, venue, symbol;
-- When exchanges were down
SELECT ts, exchange, kind, failed, tries FROM exchange_uptime
WHERE failed * 2 > tries ORDER BY ts DESC;
```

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
  plus a `description` where the summary says too little on its own. Links to an asset's
  page show a picture of where it is cheapest to trade, and links to the Funding page its
  widest differences, both drawn from the figures of the moment (`web/pictures.py`); the
  rest share `img/share.png`. Those and the icons have the colours baked in, so change
  them too if the colours change. X keeps the first picture it sees of an address for
  about a week: add something to the link, as `/funding?x=2`, for a newer one.

On screen, **Asset** and **Window** name those pickers, "Unknown" is a value that
exists but isn't known and "Unavailable" one that couldn't be fetched. Peach is
the interface itself and yellow needs attention; blue and purple mean direction;
green and red are kept for money. A page's **How this works** holds only what the
page can't show itself.

API answers are shared between visitors for 30 seconds, or longer where the data
changes more slowly (`CACHE_SECONDS`, `web/views/api/common.py`). However many ask at
once, one request works an answer out: the others get the last one meanwhile, or wait
where there is none. **[retry]**, the feed age and the live fills read the database, at
most once every five seconds.

Nobody waits for Charts or the Funding page, even after a quiet spell: a thread in one
of the web workers has what they open with worked out again just before it runs out
(`web/ready.py`). By timing each answer on 30 December 2026, that is about a second of
the server's work in every 20. It goes by exact address, so a change to what those
pages first ask for belongs there too; an answer that was ready says
`X-Overseer-Cache: HIT`.

## Checks

```sh
TEST_DATABASE_URL=postgresql://postgres:postgres@localhost/overseer_test \
  uv run --extra dev pytest -q
```

Use a separate database; without `TEST_DATABASE_URL` the database tests are
skipped. GitHub runs the same on every push, with `ruff`, a check that the page
scripts parse and `app.css` is rebuilt, and a test build of the scheduler's image.

`deploy/crowd-check.py` sends pretend visitors to the running site, on the server, and
says how quick pages are and whether prices keep arriving. On 30 December 2026, 50
people at once had Charts in 0.2 seconds, 1 in 20 of them in 2.7, and nothing failed.

Every Monday it also checks every locked package for known vulnerabilities and
emails you if it finds one (locally: `uv audit`, `npm audit`). Raise the package
(`uv lock --upgrade-package NAME`, or `npm update NAME`) and redeploy; if no fix
is out yet, add `--ignore-until-fixed ID` to `uv audit` in
`.github/workflows/audit.yml`. It covers packages only: Ubuntu, Nginx, Docker and
the database image need their own updates. Take PostgreSQL 16.16 only with TimescaleDB
2.28.5 or later: with older ones the database's own jobs, such as compression, all end
in failure. In a public repository GitHub pauses the check after 60 days without a
commit.

## Deploying the web app with Gunicorn and Nginx

The checked-in deployment assumes Debian/Ubuntu, a checkout at
`/opt/overseer`, and an `overseer` system user. Nginx is the public process;
Gunicorn listens only on `127.0.0.1:8000`.

1. Install the locked Python environment. This puts Gunicorn at the exact path
   used by systemd:

   ```sh
   cd /opt/overseer
   sudo runuser -u overseer -- uv sync --frozen --no-cache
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
`/etc/overseer-backup.env`. `systemctl status overseer-backup` shows the last run. The
latest dump stays in `/var/backups/overseer` and the next is written beside it, so the
disk needs room for the database and two dumps.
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
  market may be closed or its feed stale. A gap that is mostly a dividend is left out,
  and one is taken off funding payments (see Dividends).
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
* `docker compose exec -T timescaledb psql -U postgres -d overseer < deploy/database-size.sql`
  shows what fills the disk, largest table first, and `df -h /` what is left.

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
