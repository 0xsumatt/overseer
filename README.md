# overseer

Market-data collection + dashboard for crypto venues (Binance, Bybit,
Hyperliquid, Lighter, Extended, BULK, RISEx, Bullet, Phoenix) and QFEX, which
lists traditional assets only. Two independent processes sharing one
TimescaleDB:

* **scheduler** — async ingest: OHLCV bars, settled funding, OI/volume and
  top-of-book snapshots per `symbols.toml`; public trade streams (1-minute flow
  for configured markets, tracked wallets' fills and large trades from every
  Hyperliquid and Lighter market); and five-minute execution samples and
  order-book depth for BTC, ETH, SOL, gold (XAU) and NVIDIA (NVDA).
* **web** — Flask public analytics dashboard (price, bid–ask spread, and
  reported-volume/open-interest ratio charts; spot-perp basis; funding; flow;
  wallets; order-book depth heatmaps), execution-cost and margin calculators,
  an anonymous browser-local Positions tool and an internal health
  page. Persistent market-data collection runs without browsers or web workers;
  account positions are read only while the Positions tool is open.

## Setup

```sh
uv sync

# fresh database (TimescaleDB required), then apply migrations IN ORDER:
for f in migrations/*.sql; do psql "$DATABASE_URL" -f "$f"; done
```

Configuration is env-driven (see `.env.example` — nothing auto-loads a .env
file; export the vars or use `uv run --env-file .env`):

| var | purpose |
|---|---|
| `DATABASE_URL` | Timescale DSN, both processes |
| `DISCORD_WEBHOOK_URL` | default Discord webhook: every post without its own channel below, and venue TVL drops (optional) |
| `DISCORD_ERRORS_WEBHOOK_URL` | job failures and recoveries, the daily heartbeat, funding-unit warnings (optional; default webhook if unset) |
| `DISCORD_FUNDING_WEBHOOK_URL` | current-funding dislocations with executable BBOs, and cross-venue price gaps (optional; default webhook if unset) |
| `DISCORD_LISTINGS_WEBHOOK_URL` | the daily listings check (optional; default webhook if unset) |
| `OVERSEER_LIGHTER_TOKEN` | a Lighter read-only token (`ro:…`, made at app.lighter.xyz/read-only-tokens) sent with our own Lighter requests, so they count against its account's rate limit rather than the server's IP (optional; see Lighter below) |
| `FLASK_SECRET_KEY` | web session signing; set for any non-dev deploy |
| `OVERSEER_SYMBOLS_FILE` | path to symbols.toml (default: ./symbols.toml, cwd-relative) |
| `OVERSEER_SPREAD_ALERT_APR` | APR spread threshold that starts confirmation (default: 25) |
| `OVERSEER_SPREAD_ALERT_MIN_OI` | open interest in USD each market in a spread alert must hold (default: 1000000) |
| `OVERSEER_SPREAD_CONFIRM_MINUTES` | minutes a spread must remain wide across fresh snapshots before alerting (default: 10) |
| `OVERSEER_TVL_DROP_PCT` | how far (%) a venue's TVL must fall below its trailing high to alert (default: 10) |
| `OVERSEER_TVL_DROP_HOURS` | hours of TVL history that high covers (default: 6) |

What gets scraped lives in `symbols.toml` (venues × assets). The scheduler and
the website each read it once at startup (`read_symbols` in `core/symbols.py`)
and pass the parsed file to everything that needs it; nothing else opens it.
The scheduler validates every target kind before starting anything and
refuses to launch on a bad config. Every venue
request asks for gzip, which aiosonic decodes but never requests itself: bulk
endpoints come back 3–16× smaller (Binance's spot tickers 1.9 MB → 275 KB,
Extended's markets 1 MB → 78 KB). Hyperliquid and Lighter send uncompressed
JSON whatever is asked.

Zcash (`ZEC`) is configured for Binance spot and perpetuals, Bybit perpetuals,
Hyperliquid, Lighter, Extended, RISEx, BULK and Bullet. Bybit's public spot
catalog had no ZEC listing when checked on 2026-10-16, so no spot mapping is
configured there. Restart the scheduler and web workers after changing the
registry; historical chart series become available as collection writes data.

Added on 2026-12-18 from the weekly listings post, each symbol read from the
venue's own market list and checked against the other venues' prices: LINK,
ALGO, STX (Stacks), NMR, NIGHT and PREDICT, and the equities NFLX, NET, APP,
ACN, COHR and RBLX with the ETFs EWY and TQQQ (equity class, as they trade as
shares). Each is on every configured venue that lists it, spot included,
except Lighter: a Lighter market costs two of its client's 48 requests a
minute and its 21 markets already take about 44 (see `[venues.lighter]`).
TradeXYZ's `xyz:STX` is Seagate Technology, not Stacks, so it is not mapped.
Extended's NFLX is `NFLX-USD` (`NFLX_24_5-USD` was only pre-listed), and its
`PREDICT-USD` was pre-listed, so its data starts when trading does.

`[asset_metadata.*]` supplies funding-dashboard family, class, group, and display
labels. `[hyperliquid_deployers.*]` labels HIP-3 namespaces such as TradeXYZ
without treating them as separate physical exchanges. Every venue has one
display name, used on every page: `VENUE_NAMES` in `src/core/symbols.py`
(Binance, Bybit, Hyperliquid, Lighter, Extended, BULK, RISEx, Bullet, QFEX, Phoenix), plus
the `hip3:` prefix and configured deployer name for HIP-3 markets, e.g.
`hip3:tradexyz` and `hip3:entropy`. Pages receive the map as `VENUE_LABELS`
(`labelFor()` in `venues.js`). A fee schedule's product name, such as
"Binance USD-M (USDT)", appears only as a tooltip and in fee settings. Names
do not change venue identifiers, data lookups, or saved exchange selections.
The Funding markets table never scrolls sideways, however many venues are
configured, and offers two layouts, switched by the two icons beside the venues
and remembered like the other filters. Columns
(the default) gives each venue a column; columns size to their content, drop to
one decimal when tight, and fall back to summary rows, with a note, when even
that cannot fit. Summary gives each asset one row of the same width whatever the
number of venues: a strip puts every venue's APR on one scale from −20% to +60%
(beyond it, pinned to the end as a square), Short at and Long at name the
highest and lowest venue, then the spread; selecting the asset lists every
venue. The venue selector narrows either layout to the chosen venues. Long
deployer names break only after `hip3:`, never inside a word. Rows scroll
vertically inside the card, which always has room for at least eight rows
(`MARKETS_MIN_ROWS` in `funding.js`). Where the screen allows, the card ends
just above the fold and
shows more; on shorter screens it keeps eight rows and runs past the fold. A
fade marks the bottom edge while more rows remain.
`[referrals]` maps an exchange id to a sign-up link carrying our referral code.
In the Columns layout that venue's header links to it (`rel="sponsored"`), and
the line above the table says so; rates and cards still open the market
directly, and the data and its order never change. The links reach only
visitors whose country is known and is not the UK (`web/referrals.py`; see
deployment step 7): everyone else, including every visitor while the country
database is missing, sees plain headers. An unknown exchange id or a link that
is not https stops the web app at startup. The public About page (`/about`,
linked from the footer, the funding note and the go-to prompt) says what the
site is, where its data comes from, how often each kind is collected (typed in
`about.html`, so change it with the schedules) and that it is not advice, lists the same
links under the same rule, and states that they are not available to UK
residents, whether or not this visit gets them.
Set `orderbook = true` on a venue to retain one best-bid/ask snapshot per
configured market every 60 seconds. Override that cadence with
`orderbook_poll_seconds`. Snapshots are compressed after two days, in one-day
chunks (migration 023).

Each polling job first runs at a fixed point within its period, derived from
its job id, so a restart spreads the minute jobs across the first minute rather
than firing all of them together. Candle polls ask only for the bars since the
last stored one, and a re-read bar is rewritten only when the venue revised it.
Lighter's client stays at 48 requests a minute, under the 60 per rolling minute
per IP its standard tier allows
(<https://docs.lighter.xyz/developers/reference/rate-limits>); past that, Lighter
blocks the IP for 60 seconds. With `OVERSEER_LIGHTER_TOKEN` set, the scheduler's
polling and the execution reader send that read-only token, so Lighter counts
them against the token's account (Plus: 24,000 weight a minute, 80 of our
300-weight requests; Builder: ten times that) instead of the IP; the cap stays
48 until it is raised to the account's tier. Lighter refuses every request
carrying a bad or expired token, public reads included, so a malformed or
expired one stops startup (`lighter_headers()` in `exchanges/lighter.py`).
The positions page keeps reading public accounts without it.

Bybit's per-second throttle (retCode 10006 in a
normal response) clears within a second or two, unlike its ten-minute ban
for passing 600 requests in 5 seconds (HTTP 403), so a throttled request waits
one, then two seconds and retries before its run fails.

Settled funding is read once an hour, between 30 seconds and two and a half
minutes past (QFEX five minutes later, once its settlements are final), since
settlements land on the hour, 8-hourly venues included. The live rate, with
index price and premium where published, comes with each 5-minute liquidity
snapshot.

Funding rates are stored as what one settlement charges, with that settlement's
interval, so APR = rate × 8760 ÷ interval hours. Venues that quote an 8-hour
rate but settle hourly are converted when collected: Lighter's current rate,
and every Bullet rate, since Bullet charges an eighth of its quoted rate each
hour (<https://docs.bullet.xyz/exchange/trading/funding>). A database that
collected Bullet before that conversion needs
`migrations/014_bullet_funding_basis.sql` once, applied with the scheduler
stopped, before it restarts; applying it again changes nothing.

A current rate is the venue's estimate for its next settlement. RISEx's REST
`current_funding_rate` repeats the last settlement, which its trading page shows
only until live data arrives, so RISEx's comes from the `expected_funding_rate`
channel of its public WebSocket (`wss://api.rise.trade/ws/`), read once per
liquidity poll. Without an update within 15 seconds no current rate is stored,
and RISEx shows its settled rate, labelled as such.

QFEX (`qfex`, <https://docs.qfex.com/api-reference/rest/market-data>) lists
only equities, indices, commodities and FX, so it is mapped only to the
traditional assets in `symbols.toml`; its other markets need an `[assets.*]` entry each.
Funding settles hourly with no interest component and is exactly zero outside
each market's trading hours (<https://docs.qfex.com/qfex/funding>). Rates are
fractions per hour, stored as published. The current rate is the predicted
`next_funding_rate` from `/md/contracts`, the live rate QFEX's trading page shows
for the settlement at the end of the hour; its own annualised figure counts only
funding hours (120 a week), so it reads about 1.4× below our APR, which assumes
the rate holds all 8,760 hours as for every venue. Open interest is valued at the
index, as QFEX values it, because the REST API publishes no mark price. Despite
its name, the funding history's `windowStart` is when each rate was paid, and a
settlement is stored once five minutes old because the history forward-fills
gaps and stored settlements are never rewritten. Every request pins
`api_version=2026-10-30`: read
<https://docs.qfex.com/websocket/changelog> before raising it in
`data_collection/exchanges/qfex.py`. QFEX's REST API has no top-of-book
endpoint, so each poll downloads the whole order book, requested gzipped (about
5× smaller). The fifteen markets measured about 90 MB a day at the default 60
seconds, nearly two-thirds of it CRCL's deep book (40 KB a poll gzipped), and
only the best bid and ask are stored; `orderbook_poll_seconds` cuts the traffic.
Venue volume is the last complete
UTC day from its DefiLlama metrics endpoint.

Execution, Margin, the cheapest-venue history and the depth heatmap read QFEX's
`/md/orderbook` and `/refdata` (status, USD quote, USDC margin, largest order,
maximum leverage). That REST book shows at most 20 resting price levels a side
(observed; the depth is undocumented) among emptied levels listed at zero size,
which are skipped.

Phoenix (`phoenix`, <https://docs.phoenix.trade/api>) lists crypto, equities,
ETFs, commodities and pre-IPO names, and is mapped to the nineteen assets above
that it lists (gold, silver and WTI as `GOLD`, `SILVER` and `WTIOIL`). Its SPY
and QQQ are ETFs priced at about a tenth of the index, so they are not the S&P
500 and Nasdaq 100 rows. Phoenix quotes an 8-hour rate and pays an eighth of it
each hour (<https://docs.phoenix.trade/phoenix/margin-and-risk/funding-rate>);
its history and live stream give that hourly payment as a percentage, stored as
the fraction charged, so crypto rests at 10.95% APR and equities and
commodities, charged half the interest, at 5.475%. Open interest, mark, oracle
price, 24-hour volume and the current rate come from one read of the WebSocket
`market` channel per liquidity poll, as Phoenix recommends for live state; the
live rate just before a settlement matched the payment it recorded (NVDA
0.003483% against 0.003476%), and markets silent for 15 seconds are skipped
that poll. Candles (paged, 2,500 a
request), settled funding and books come from REST.

On Execution, Margin, the cheapest-venue history and the depth heatmap, Phoenix's
book is its whole REST book with market makers' spline liquidity folded in
(`include_splines=true`), priced in USDC, with receipt time only (it carries a
Solana slot). In a traditional market's closed period Phoenix fills only within
1 ÷ its maximum leverage of the last external price, and the book shows only
the levels inside that band. Its fee is the published 3.5 bps taker on every
market but FX. Margin follows its leverage tiers, which cap position size in
coins rather than value, with maintenance half of initial margin; gold, silver
and WTI are isolated-margin only.

The Funding page fetches rates when it opens and every five minutes. Its asset
filters, search, watchlist and rate mode re-render those rates without asking
the server again, and the history controls use the 30-second response cache
like the other public analytics. The table lists markets that reported within
the last day; the 24h open-interest change compares with the newest snapshot
from the hour before the 24-hour mark, and is unknown without one. Both bounds
keep its query to the newest data rather than every snapshot ever stored. For
the same reason the Wallets page's asset list and fill history count the last
seven days of fills, its longest chart window, and the dashboard and Basis
pickers list every series `symbols.toml` collects without reading the database
(finding them there took about 0.9 s a page load), so a market that has no bars
yet is offered too. The funding history shows every
venue for the whole window, up to 30 days. Open-interest bars finer than a
window allows are not offered (5-minute bars over 30 days would be 8,640 a
venue); the API widens any finer request to keep each venue to about 2,880 bars.

Above the market pulse, the Venues chips narrow the Markets view: a click shows
one venue, Ctrl-click (⌘-click on a Mac) adds or removes another, and All
resets. With a selection, spreads, ranking, sort order, highlights and counts
compare only the chosen venues, and with two or more an asset must be listed on
at least two of them; the selection is kept in the URL like the other filters.

## Run

```sh
# ingest (the soak workload)
uv run overseer-scheduler

# web dashboard
uv run flask --app web:create_app run --debug                         # dev
uv run gunicorn --config deploy/gunicorn.conf.py "web:create_app()"  # prod smoke

# Optional dashboard login (not needed for Positions or public analytics):
uv run flask --app web:create_app create-user you@example.com
# Add --internal only if the account also needs /health access.
```

## Browser-local Positions tool

Open **Tools → Positions** without signing in. Enter a wallet address and shared
label, then choose exchange checkboxes. Hyperliquid and RISEx are selected by
default; EVM wallets can also select Lighter. Bulk requires a Solana public key.
Submitting discovers exchange-reported owned accounts automatically, follows
pagination, and adds each account separately without asking for subaccount IDs.
The main account keeps the shared label; subaccounts use exchange names or
generated labels with short identities. Existing venue/address pairs are skipped
without changing their identifiers, labels or tokens. Re-add a saved wallet to
discover newly created or previously unwatched subaccounts.

Discovery completes and commits independently for each selected exchange:
a failed or cancelled lookup adds none of that exchange's pending accounts,
without undoing completed exchanges. The tab supports 32 accounts. A discovery
that cannot fit is rejected explicitly rather than silently truncated or
partially added. Coverage notes identify exchanges that need attention.

Watchlist and add/edit controls sit above funding controls and portfolio totals.
Only the account strip is sticky: **Add** and **Manage** remain available while
scrolling. At the top, flat entries retain labels, exchange names, compact
identities and reading quality, with subtle separators instead of boxed tiles.
Once pinned, the strip collapses to one slim line of exchange logos and shortened
identities, account count and a compact needs-attention count. It re-expands at
the top, while Add/Manage is open, or when an account tile receives keyboard focus.
The expanded layout places the scrollable account row underneath the controls on
narrow screens. Reserved layout space prevents collapse/expansion from shifting
portfolio content; an eight-pixel scroll deadband prevents threshold flicker.
Reduced-motion preferences disable the brief logo fade; height is never animated.
Wallets and long indices show the first/last three characters; `0x` prefixes
are retained and indices of six digits or fewer stay intact. Full identities
are available on hover, keyboard inspection and in account details.
Abbreviations are not unique:
selection uses the account's local identifier, never its shortened address.
Selecting a tile opens that account's details without filtering portfolio totals.
**Manage** opens the framed account list with separate positions/funding states.
Expand an account for full identity, timestamps, coverage, balances and
editing/token/removal controls. Matching labels never merge distinct accounts.
Privacy details and **Clear tab watchlist** sit inside Manage. **Add** opens the
entry form; it opens automatically when empty and closes after a successful add
or edit. Restored non-empty tabs start with both management and entry closed.
Pending, partial, delayed, stale and failed readings remain explicit in expanded
entries and full hover/focus descriptions. Compact entries mark each affected
account with an outlined `!` badge spaced away from its identity, and separate
the attention count in its own outlined badge. Warnings do not rely on color
alone.

Exchange marks are vendored from the official
[Hyperliquid brand kit](https://hyperliquid.gitbook.io/hyperliquid-docs/brand-kit),
[RISEx website](https://www.rise.trade/en),
[Lighter brand kit](https://lighter.xyz/brand-kit) and
[Bulk wordmark](https://www.bulk.trade/assets/bulkx-logo-light.svg).
Icons are served locally, without browser requests to external logo hosts.

Each independently opened tab has its own watchlist. Addresses and labels live
in `sessionStorage`, survive refreshes, and normally disappear when the tab
session ends. Browser session restoration or tab duplication can retain a copy.
**Manage → Clear tab watchlist** removes the tab's list. No positions watchlist, account
snapshot, funding history or read-only token is written to the database.

Read-only tokens, snapshots and funding pagination live only in page memory:
refreshing discards them and starts fresh reads for the retained watchlist.
Re-enter an optional Lighter token after refresh. Browser position API requests
omit login cookies and do not include a login/email identifier.
The server still processes addresses and optional tokens transiently to query
exchanges. Only public market metadata and current FX are cached server-side,
not account results. The page and API use `no-store`, preventing personal
results from entering the public analytics cache. Browser storage is
not protection against malicious same-origin JavaScript or a shared browser
profile; operators must not log request bodies or retain them in tracing.

Account discovery uses the anonymous `POST /api/positions/accounts` endpoint
without read-only tokens, signatures or exchange writes:

- **Hyperliquid:** the master wallet's
  [`subAccounts` info query](https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/info-endpoint)
  supplies owned account addresses and names. The master is included; vaults
  and agent wallets are not added as owned subaccounts.
- **Lighter:** unsigned
  [accountsByL1Address](https://apidocs.lighter.xyz/reference/accountsbyl1address)
  reads discover all returned indices, including inactive accounts, across
  every page. A known numeric index also works directly, but includes only that
  account, not the wallet's siblings.
- **Bulk:** the master public key's
  [full account response](https://docs.bulk.trade/api-reference/getAccount)
  supplies separate owned subaccounts. Attached isolated positions already
  belong to their parent account's readings and are included once, not added
  as duplicate accounts.
- **RISEx:** the [public API](https://developer.rise.trade/llms.txt) exposes no
  wallet-to-subaccount listing. Only the entered account address is included;
  the form displays that discovery limitation rather than claiming full wallet
  coverage.

Discovery runs on submission, not keystrokes or regular financial refreshes.
Changing the form, cancelling, removing accounts, clearing the watchlist or
leaving the page invalidates pending results so they cannot restore removed
accounts. Address/venue edits still change one saved account, not its siblings.
An optional Lighter single-account token is applied only to its matching
discovered index; other discovered accounts remain public reads with explicit
private-funding coverage warnings. An all-account token applies to newly added
Lighter accounts. Neither token scope changes existing accounts on re-add.

While open, the browser targets positions every 60 seconds and settled funding
every 5 minutes, continuing bounded history pages between full refreshes.
Reads share a 60-request/minute budget per web worker and bounded concurrency.
Slow venues or many accounts can delay these targets. Refresh requests actual
venue reads, not saved database snapshots; there is no off-tab collector or
durable catch-up. Failed reads retain the last good data only in page memory.
Pending, delayed, stale, partial history and errors remain explicit; incomplete
portfolio totals are unavailable rather than treated as zero. Repeated pages
are rejected rather than double-counted. An offline screen stays marked
retained as it ages; funding-period changes hide the old period's amounts.

The status bar under the navigation (**Readings**) shows the oldest successful
positions and funding read independently, among watched accounts with a read
timestamp, with **[refresh]** to request fresh readings now and the refresh
cadence beside them. Unread accounts and errors
remain explicit rather than disappearing behind a newer account's age. Ages
advance with the page clock; failed attempts and summary recalculations do not
reset them. Retained data and incomplete funding scans are labelled, and scans
without a completed read timestamp do not invent an age. Read freshness does
not imply complete funding coverage. Changing the funding period resets its
read age; an empty or cleared watchlist shows **No accounts**. The compact
sticky strip remains unchanged.

Collapsed coin rows surface direction, net USD delta, native settled funding,
native unrealised P&L and reading quality. Blue indicates long/positive delta;
purple indicates short/negative delta, not loss. Narrow screens use two scan
bands: position above financial results.

Expanded coin tables align venue/account, side, base size, entry/mark prices,
native P&L, settled funding and freshness. Secondary totals and USD valuation
are in the `Asset totals & valuation` disclosure. Scope, collateral and coverage
details remain in disclosures rather than repeated paragraphs. Shortened
amounts use `~`; tiny nonzero amounts use scientific notation. Tap an amount or
focus it and press Enter to see its exact supplied value. Display shortening
does not alter stored or aggregated amounts.
On narrow screens, the table scrolls within the coin row rather than widening
the whole page.

Summary and coin-row settled funding and unrealised P&L values are green for
positive and red for negative. Each native currency bucket keeps its own sign
colour. Portfolio unmatched exposure, zero and unavailable values remain
neutral; incomplete coverage and retained readings remain explicitly labelled.

Exposure nets longs and shorts **within each asset**, never across different
coins. Gross unmatched USD exposure sums absolute per-asset deltas using a
common current reference price. Token balances and collateral holdings remain
separate from perpetual hedge exposure. Quote, settlement, eligible collateral
and P&L currencies are shown independently.

Funding periods are 24h, 7d and 30d: positive means received,
negative means paid. Only settled regular funding is counted; RISEx unsettled
accruals and dividends are excluded. Native currency buckets are preserved.
RISEx funding is attributed to account + market, not a guessed historical
cross/isolated margin mode. USD figures use fresh Coinbase **current** FX,
not payment-time FX; rates older than five minutes or missing rates make the
estimate unavailable, never imply a stablecoin peg.
Bulk reports native USD funding against USDC settlement/collateral; its
undocumented margin currency is shown as `UNSPECIFIED`, not guessed.

Hyperliquid, Bulk and RISEx use unsigned public account reads. Private Lighter
funding needs an official `ro:…` token created at
<https://app.lighter.xyz/read-only-tokens/>. Trading keys, signers and private
keys are rejected. Tokens can be replaced or cleared on the account card and
are never returned by the API. No server encryption key is needed because
there is no token persistence. There is no signing, trading or exchange mutation.

### Existing database cutover

Stop the old scheduler and web workers before applying
`migrations/011_browser_positions.sql`. **This irreversible migration removes
all saved position accounts, labels, encrypted tokens, snapshots and account
funding events**, plus the obsolete position FX table. Login accounts and
unrelated market data remain intact. Old backups, WAL archives and logs are
not erased by dropping tables; review their retention/access separately.

Then run `uv sync --frozen`, rebuild CSS with `npm run css`, rebuild/restart
the scheduler and web service, and install the updated Gunicorn/Nginx configs.
The web uses threaded workers for bounded venue reads; only the aggregation
endpoint accepts larger bodies for browser-held funding history. Positions
API request/response buffering and proxy caching are disabled so large bodies
do not spool to Nginx temporary files. Remove the
obsolete `OVERSEER_POSITION_TOKEN_KEY` deployment secret. Fresh databases apply
migrations in order, including the purge. Mock mode still generates only market
analytics: Positions makes real exchange reads and never invents holdings.

Regression checks, including the PostgreSQL purge boundary:

```sh
TEST_DATABASE_URL=postgresql://postgres:postgres@localhost/overseer_test \
  uv run --extra dev pytest -q
```

Use an isolated test database; each database case creates and removes its own
schema. Without `TEST_DATABASE_URL`, the database cases are skipped.

GitHub Actions (`.github/workflows/ci.yml`) runs the same on every push and pull
request against the TimescaleDB image `docker-compose.yml` uses, so the
database cases run too, along with `ruff`, a parse check of every page script
and a check that the committed `app.css` matches a fresh `npm run css`. A second
job builds the scheduler's image and loads the scheduler in it, so a broken
image fails there and not on the server.

`.github/workflows/audit.yml` looks up every locked Python and npm package in the
public vulnerability databases each Monday, or on demand from the Actions tab,
and GitHub emails you when it finds one. Locally that is `uv audit` and
`npm audit`. Raise the package (`uv lock --upgrade-package NAME`, or
`npm update NAME`) and redeploy; while no fix is released, adding
`--ignore-until-fixed ID` to the workflow's `uv audit` keeps the rest of the
check useful. It covers packages only: Ubuntu, Nginx, Docker and the database
image need their own updates. GitHub pauses the schedule after 60 days without a
commit.

## Execution estimator

Open **Tools → Execution estimates** (`/execution`) without signing in. Choose an
asset (crypto, commodities, indices and equities, grouped in the picker), a
trade (**Buy**, **Sell**, or a round trip: **Buy, then sell** or **Sell, then
buy**) and an optional **Hold**; the table compares configured perpetual venues
at **$10k, $100k, $1m and $10m**. Spot markets are not mixed into this
comparison. This is a read-only estimator, not an order router.

Traditional assets compare whichever venues list them, QFEX included, at each
venue's own sessions: Extended reports its equity markets unavailable out of
hours, Phoenix fills only within its closed-period price band, and QFEX trades
through the weekend under tighter bands and position limits. Every venue
quotes these markets in the same units (gold per ounce, shares one for one),
checked against each other on 2026-11-17 within 0.15%.

The four **Best venue by trade size** cards lead with the best captured venue
and its fee-adjusted **USD price per one coin**, not the total trade cost.
Winner cards and table prices show **total trading cost in bps (fee + slippage)**
beneath the price. A visible one-way fee-plus-book-slippage legend sits above
the five-column table. Effective prices are explicitly labelled USD per coin,
after taker fees; before-fee and native FX-unknown exceptions remain marked.
Hover or keyboard-focus a price in the table or a winner card for its venue's
**OB best ask/bid**, book slippage and gross fill, taker fee rate and
fee-adjusted USD price. Per-coin fees and the repeated cost total stay in the
expanded breakdown, not the hover. Native quote and USD
values stay distinct when FX conversion applies. Hover values are rounded (the
popup says so); accessible text and the expanded breakdown retain exact
captured values, written out in full with grouped digits and no exponent
notation.
The tooltip stays open when the pointer moves onto it; **Escape** dismisses it.
The popup prefers below the price and flips above when space is limited.
Click, tap or press Enter/Space on a price for native gross → USD gross →
fee-adjusted USD values, followed by the grouped fee + slippage = total equation
and exact component values. Touch uses this disclosure without a hover overlay.
A winner card's breakdown opens as a panel below the cards, so the cards keep
their height; one is open at a time, and Escape, **close** or a click outside
dismisses it.
Long cost assumptions sit in a nested disclosure below the numeric breakdown.
Expand **Details** for native accounting, provider diagnostics, timestamps,
depth and order limits; reference FX and methodology sit under **How this works**.
On mobile, a swipe hint identifies the horizontally scrolling size columns;
venue names stay pinned.
Rows run best first at one size: cheapest to buy, highest to sell or cheapest
round trip, by the same fee-adjusted value that picks **Best**. Venues that can't
be ranked at that size (shallow book, above a venue limit, unknown fee,
unavailable) follow in name order. The size whose header shows ↓ sets the
order, `$10K` by default; select another size's header to reorder, and the
choice is remembered in the browser. Rows re-sort with every capture.
Collapsed venue rows keep the name, fee, the hold's funding (when one is
chosen), quote age and short availability status visible, with **Details**
alongside that metadata. Full diagnostics and
book notes expand below without fixed-height clipping. Prices use one precision
per comparison, about five significant figures at the coin's price and never
fewer than two decimals; the underline affordance appears only on hover, focus
or an open breakdown. The first capture shows placeholders, not repeated
loading text. On phones, winner-card prices stay on one line.

Each refresh captures public REST depth once per venue, then walks asks for buys
or bids for sells. A median fresh USD midpoint sets the same unrounded base
quantity at every venue for each size. The sizes are reference notionals, not
exact all-in cash budgets. Effective average prices add one-way buy taker fees
or subtract sell taker fees; **Best** selects the lowest buy or highest
sell price among eligible complete snapshots.

Total trading cost bps are the **selected taker fee bps + visible-book slippage
bps**: a 6 bps fee plus 4 bps slippage displays **10 bps total**. Buy slippage
uses `(average native fill / venue's best ask - 1) × 10,000`; sell slippage uses
`(1 - average native fill / venue's best bid) × 10,000`. This is an additive
bps summary, not the fee-adjusted price's percentage difference from a common
benchmark. It excludes spread and cross-venue price premiums/discounts.
Fee-adjusted USD prices and **Best** rankings remain separate and unchanged.
Zero is valid; tiny nonzero values that round to zero show as `<0.01 bps`,
with exact costs in the expanded price breakdown.

The API's `all_in_cost_bps` carries this fee-plus-slippage total as an exact
Decimal string, or null when fees, the reference quantity or a full eligible
quote are unavailable. Unknown fees show **Total cost unknown**; shallow,
capped and unavailable sizes show no numeric cost. Bps do not require FX:
complete native quotes can show total cost while their USD price is unknown
and they remain unranked. Expired table readings retain a dimmed captured cost,
while winner-card costs clear. Without a hold this is a one-way execution
estimate: funding, settlement, gas, latency and account-specific extras are
excluded.

Eligible full, fresh, uncapped estimates also expose exact Decimal strings
`top_of_book_price` (native best ask for buys, best bid for sells),
`top_of_book_price_usd`, `fee_per_coin` (native average fill × selected taker
fee rate) and `fee_per_coin_usd`. These fee fields are **per coin**;
`fee_usd` remains the **whole-order** fee. Unknown fees leave both per-coin fee
fields null; unknown FX leaves the native values intact and the USD fields
null. Ineligible or unavailable estimates return null for all four fields.

Base taker fees are selected initially. **Fees & VIP tiers** is one table, the
same on the execution and margin pages (`src/web/static/js/fees.js`): a row per
venue listing what is in view, with its tier menu, its token discount menu
where it has one, and the taker fee they give for the chosen asset, the
published rate struck through where a discount or the market's own setting
changes it (hover for why). Tier names carry their threshold, e.g. `VIP 1
($5M+, 5 BNB)`; hover a menu for what the threshold counts (each schedule's
`tier_basis`). Each row links to the venue's own fee page, `[fees]`, and,
where it lives elsewhere, its token discount's terms, `[discount]`; hover a
link for the date its rates were checked here. The page shows no copied notes:
venues change fees, so their current page is the one to read. The catalog's
`notes` stay in `src/core/execution_fees.py` for whoever next checks a source.
`[reset]` returns every row to base. Phones stack each row: name, fee and
links, then the menus.
Selections remain in page memory only. RISEx's tiers come from its published
fee page (rolling 14-day volume, 3.00 down to 1.50 bps taker), since its
account fee lookup needs a JWT. Extended's six tiers follow 30-day volume
across all its markets (3.5 down to 2.1 bps taker on crypto). A venue whose fee
is unknown shows its estimates **before fees** and is never ranked as free.

**Token discounts** take a share off whichever tier is chosen. Each program
(`DISCOUNT_PROGRAMS` in `src/core/execution_fees.py`) is one choice, linked to
venues by their schedule's `discount`: HYPE staking shows on both Hyperliquid's
and trade[XYZ]'s rows and changing either changes both. The comparison, the
cheapest-venue history and the margin page all use it. Defaults are no
discount; a discount a tier cannot get (LIT staking off Lighter Premium) shows
disabled.

| Program | Venues | Discount |
| --- | --- | --- |
| HYPE staking | Hyperliquid, trade[XYZ] | 5% (Wood, over 10 HYPE) to 40% (Diamond, over 500,000) |
| LIT staking | Lighter, Premium accounts only | 2.5% (1,000 LIT) to 30% (500,000) |
| XTEN League | Extended | 5% (Pawn, 500 XTEN) to 30% (King, 5,000,000) |
| BNB fee payment | Binance, TradFi included | 10% |
| MNT fee payment | Bybit, not API orders | 10% |

Discounted rates round up to 0.01 bps where the venue rounds: Extended says so,
and trade[XYZ]'s staking table shows Hyperliquid rounding the validator rate
before the deployer doubles it (Silver 7.66 bps at Tier 0, not 7.65). Growth
mode applies after staking. Referral discounts, Extended's pay-in-XTEN discount
(not live) and Hyperliquid's aligned-quote discount are not assumed.

trade[XYZ] (`hip3:tradexyz`, <https://docs.trade.xyz/perp-mechanics/fees>)
charges every HIP-3 market twice Hyperliquid's validator-operated rates on the
same seven 14-day volume tiers (9.0 bps taker at Tier 0, down to 4.8), but a
market in growth mode pays a tenth (0.9 bps); growth mode never covers crypto,
crypto vehicles such as MSTR, or gold. Each capture reads the market's growth
mode and deployer fee scale from Hyperliquid's market metadata and prices it at
the tier's rate times that factor (`fee_factor` on the book, 0.1 in growth
mode). The factor is stored with each cheapest-venue history sample, since
growth mode can change; samples from before it was stored, and any market
whose metadata lacks it, are treated as fee unknown and never ranked.

A venue that charges an asset class its own rate is priced at that rate, and
the fee table shows the chosen asset's: Binance's and Bybit's TradFi schedules
(4.0 and 2.75 bps at base), Extended's RWA table (1.5 bps at Tier 1), BULK's flat TradFi
1.5 bps and QFEX's commodity, index and single-stock columns (5, 5 and 10 bps at
Tier 5). QFEX accounts that had deposited by 24 August 2026 pay its lowest tier
for life on listed products such as NVDA and US100: choose Tier 1 for those.
Phoenix charges 3.5 bps on every market but FX, with no tiers. Bullet charges no
trading fees on any market (checked 2026-11-17) but keeps 5% of every funding
payment from each side, which holds include (below).

**Buy, then sell** and **Sell, then buy** price a round trip: the same base
quantity bought and sold against one capture. Cells and winner cards then show
the whole trade's cost in USD, with that cost in bps of the trade size beneath.
It is the fee-adjusted buy minus the fee-adjusted sell, so the spread, slippage
on both sides and both taker fees count while a venue's price level cancels
out; **Best** is the lowest total. It assumes you close into a book like
today's. A round trip is as shallow as its shorter side, and a venue without a
known fee shows only its spread and slippage, labelled **before fees** and
never ranked. Hovering shows each leg's fee-adjusted fill, the spread and
slippage, both fees and any funding. The API returns `total_cost_usd` and
`total_cost_bps`, their parts (`spread_slippage_usd`, `fees_usd`,
`funding_usd`) and each leg's one-way estimate under `buy` and `sell`.

**Hold** (8h, 24h, 7d or 30d) adds the funding the position pays
or receives on its opening leg: a buy holds a long and a sell a short, and
positive funding means longs pay shorts. Holds of up to a day use each venue's
current (next-settlement) rate pro rata, which must be no older than 15
minutes. Longer holds repeat the previous 24 hours of settled funding instead,
so one live rate is not stretched over a week or a month; that day is averaged
per hour and needs settlements covering at least 12 of its 24 hours. Averaging
also keeps BULK, whose collector stores the predicted hourly rate rather than a
settlement (four times an hour until collection became hourly), from counting
more than once. Bullet keeps 5% of every hourly funding
payment from each side, so its holds charge a payer 105% and credit a receiver
95% of the published rate, settlement by settlement; the venue row's funding
tooltip says so. One-way prices then include funding
(paying it raises a buy's price and lowers a sell's; receiving it does the
opposite), the cost line adds it to fee and slippage, and each venue row shows
the hold's funding in bps. A venue without usable funding shows **Funding
unknown** and its prices before funding, and is not ranked; a failed read of
the funding tables does the same for every venue rather than treating funding
as zero. Neither rule predicts future rates. The request reads the `liquidity`
(current) or `funding_rates` (settled) table only when a hold is chosen.

Initial load, asset, trade, hold and fee changes and **[refresh]** (in the
status bar, beside the capture time) request new books through the uncached
`POST /api/execution` endpoint. The visible page also refreshes automatically
every **60 seconds**, with a countdown; **[refresh]** dims while a capture
runs. Manual and settings changes reset that deadline. A page never has two requests in flight:
the server keeps capturing after a fetch is abandoned, so a change made while a
capture runs is captured once that request settles, and several quick changes
become one capture. Hidden pages pause, and returning after a missed deadline
requests one capture rather than replaying every missed minute. Failed captures
can recover on the next scheduled refresh.
The live comparison has no WebSocket feed and never reads stored books; with a
hold it reads stored funding rates. Only the scheduled history below keeps
anything from the books, as per-venue results rather than books.
`OVERSEER_MOCK=1` does not fabricate these execution books; it only mocks the
stored analytics, including that history and funding rates. The reader admits
two captures per
worker and at most four venue reads concurrently, with an **8-second per-venue
timeout** and **20-second
capture deadline**. HTTP connect/read timeouts are 4/8 seconds. There are no
automatic transport retries. Healthy venues remain available when siblings
fail; public diagnostics distinguish timeouts, HTTP/rate-limit responses and
network failures without exposing upstream response bodies.

Snapshot ages distinguish venue source time from receipt time and advance
locally. After ten seconds, retained prices are marked expired and lose their best
highlight. Winner cards keep the last winner, dimmed, with a ticking **Expired**
badge until a new capture replaces it, so the comparison never goes blank between
minute refreshes. Refresh manually for a current comparison sooner.
Open tooltips and breakdowns mark retained table and winner-card values as
expired: the last capture, not a current quote. Asset, trade, hold,
fee and capture changes dismiss old tooltips, as do hidden or departing pages.
On Execution the status bar shows **Order books**: how many venue books the
last capture got, its UTC time, a Fresh / Expired state and the refresh
countdown, instead of the unrelated ingested-bar market feed. Routine expiry
shows only there and on the cards; a warning notice appears only when a
refresh fails or a capture is unusable. Insufficient visible depth,
published market-order size limits, unavailable providers and unknown FX remain
explicit: no price is extrapolated past captured depth (a floor is a bound, not
a price) and there are no ticker-price fallbacks.

When a book cannot fill a size the cell says what it can, and the API returns
the same as `whole_book`, `visible_notional_usd` and `cost_floor_bps`:

* **Book holds $X**: the venue's whole displayed side is smaller than the
  order. A side is whole when the venue always returns its full book (Extended,
  Phoenix) or returned fewer rows than the request's cap (Binance, Bybit,
  Bullet and BULK 1,000; Lighter 250 orders; RISEx by its reported level
  totals; QFEX 20).
* **≥ N bps**: the snapshot may hold only part of the book, so the unseen rest
  is priced at the last visible level and the true cost is at least that.
  Floors are not ranked. QFEX's REST book and its `level2` stream both stop at
  20 levels a side (checked 2026-12-06), so it often shows one.
* Otherwise **Snapshot too shallow**, with the share captured.

Hyperliquid's full-precision public `l2Book` holds at most **20 levels per
side**, which can omit liquidity a large trade needs. Its `nSigFigs` books
group levels into price buckets, labelled by each bucket's worst price for a
taker (asks round up, bids down), and reach much further: about $1M of BTC at
full precision against tens of millions at 4 significant figures. Past the
exact levels the walk continues on the 4-, then 3-significant-figure book,
using only buckets wholly beyond the last exact price at their labelled price,
so the estimate can only overstate the cost; `grouping_bps` bounds by how much
(about 2 bps a bucket on BTC at 4 figures). Such estimates are marked
**grouped depth**, have `depth_basis` `grouped`, and are ranked. See the
[official L2 snapshot contract](https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/info-endpoint#l2-book-snapshot).

USD valuation uses timestamped Coinbase reference FX, cached for at most thirty
seconds; stablecoins are never silently pegged to USD. This is not an executed
currency conversion. Venue notes explain price accounting versus settlement,
source-time limitations and quantity assumptions, including Bullet's explicitly
marked Binance-FAPI-compatible base-size inference. Current Bullet REST depth
allows 1000 levels, unlike the older SDK's 25-level description:
<https://tradingapi.bullet.xyz/docs/rest>.

Quotes are unsynchronized, non-firm and not an order-acceptance guarantee.
Funding counts only when a hold is chosen. Lot rounding, quanto settlement
economics, referral/promotional discounts, token discounts not chosen, builder charges and
account-specific margin/fee overrides are excluded. Public market-order maximums
are honored when available.

### Cheapest venue history

Below the live comparison, **Cheapest venue history** shows which venue is
usually cheapest for BTC, ETH, SOL, gold (XAU) and NVIDIA (NVDA); gold and
NVIDIA give QFEX, which lists no crypto, a history too. The scheduler captures
every compared venue's public book for each coin every **5 minutes** on its own
clock, so a share means "of the scheduled captures", not "of the times someone
had the page open". Each capture stores, per venue, side and size (**$10k,
$100k and $1m**),
the pre-fee average USD fill, or why the venue could not be compared, in
`execution_samples` (migration 012). Eligibility is exactly the live
estimator's: ten-second freshness, captured depth, published order limits and
reference FX. $10m is omitted: most venues' displayed books or market-order
caps stop short of it (Binance's and Bybit's caps; Extended's, RISEx's,
Bullet's, BULK's and Phoenix's whole books), so a ranking would reflect which
venues can be quoted rather than which is cheapest.

Fees are applied when the history is read: base taker tiers by default, or the
tiers chosen under **Fees & VIP tiers**. A fee-schedule change therefore never
rewrites stored results; trade[XYZ]'s per-market factor is the one fee input
stored with each sample (`fee_factor`, migration 017, applied once to a database
created before it, before the scheduler restarts). The history follows the page's trade: buys, sells or
round trips, where each venue's buy and sell from the same capture are paired.
Both round-trip choices show the same history, since without funding they cost
the same; the history never includes funding. Each size card covers the last 7
or 30 days:

* **Cheapest**: share of comparisons in which the venue had the best
  fee-adjusted price, or for round trips the lowest round-trip cost; ties
  split. A comparison needs at least two venues with a complete, fresh quote
  and a known fee.
* **Gap, bps**: median extra cost versus the cheapest venue, when this venue
  was not cheapest.
* **Quoted**: share of captures with a complete, fresh quote, on both sides for
  a round trip; hover for why the rest were not comparable.

Rows use each venue's short name (the full product label is the tooltip), and
the summary line shows the latest capture in UTC, turning amber once three
scheduled captures in a row are missing. Cards sit side by side from 1280px
wide and stack below that.

Venues without a known fee are listed as **Not
ranked**. The coin list lives in `src/core/execution_history.py`; a coin needs
at least two compared venues in `symbols.toml` to be scheduled. Coins are
captured one after another, each recorded in `job_runs` as `execution:<coin>`,
under the same reader limits as the page. A capture in which no venue returned
a book is recorded as a failure and stores nothing: our network is a likelier
cause than every exchange at once. With nine or ten venues a coin that is
roughly 46 book requests every five minutes and about 79,500 rows a day,
compressed after two days (migration 023; one-day chunks).

`GET /api/execution-history?asset=BTC&side=buy&days=7` serves the statistics;
`side` is buy, sell or round_trip, `days` is 7 or 30, and
`&fees=bybit_perp:vip_1,…` selects tiers and `&discounts=hype_staking:gold,…`
token discounts. Responses are
cached for 30 seconds like the other public analytics. Apply migration 012
before restarting the scheduler: without the table every history run fails.

## Depth heatmap

Open **Tools → Depth heatmap** (`/depth`) without signing in. It shows resting
order-book size near the price over time for each coin and venue in the
cheapest-venue history.

The scheduler's five-minute execution capture already downloads every venue's
public book, so depth needs no extra exchange requests. Each usable book is
stored in `depth_snapshots` (migration 013) as resting base quantity in 1 bps
buckets out to ±100 bps from that book's own mid, with how far the book itself
reached on each side, its level counts, quote currency, USD rate and age.
Books with an empty side or crossed or unsorted levels are skipped, as are
books more than a minute old at capture. Rows record their source (`rest`) and
bucket width, so a finer feed, such as a full WebSocket book, can share the
table.

Reach is the main limit of REST snapshots. On one live capture, Binance and
Bybit BTC books reached only about ±16–28 bps despite 1,000 levels a side, and
Hyperliquid's 20 levels about ±2.4 bps, while SOL on Binance and Bybit filled
the whole ±100 bps window. On one capture QFEX's 20 levels reached about ±23–53
bps on gold and NVIDIA (2026-11-17); Phoenix sends its whole book. Beyond a
side's reach the book showed nothing, which the page draws differently from
"nothing resting".

Each stored book is a column: blue bids below the mid, purple asks above,
brighter for more size in that 1 bps band (square-root scale, full colour at
the window's 95th percentile), over a faint band for the part of the book the
snapshot showed. **Around mid**, the default, plots distance from each
snapshot's mid in bps, so a narrow book still fills the chart; **Price** plots
price levels, so orders resting at a fixed price line up across time. Hovering
names the size in one bucket, or why there is none. Windows are 6h or 24h
(every snapshot), 7d (one per 30 minutes) or 30d (one per 2 hours);
long windows take the latest real snapshot in each slot rather than averaging,
because buckets move with the mid. A missing snapshot stays a visible gap.
Asset, venue, window and view are remembered in the browser.

`GET /api/depth-heatmap?asset=BTC&venue=binance_perp&hours=24` serves the
columns; `hours` is 6, 24, 168 or 720. Sizes are base units to four
significant figures, and each side's array stops at its last non-empty bucket.
Responses are cached for 30 seconds like the other public analytics.

Storage is about 11.5 MB a day before compression for five coins on nine or ten
venues (two 100-value `real` arrays per book, 46 books every five minutes),
compressed after two days (migration 023; one-day chunks). Apply migration 013 before restarting the
scheduler: without
the table each execution capture reports a failure, although its samples are
still written.

## Margin calculator

Open **Tools → Margin calculator** (`/margin`) without signing in. Choose an
asset, **Long** or **Short**, a size in USD (`100000`, `100k` and `1m` all
work), the price move the position must **Survive** (10% by default) and a
**Hold**, and optionally a yearly return on idle capital. A **Second position**
in another coin turns it into a pair trade held on the same venue. Each
calculation captures every compared venue's public book and margin rules, so it
takes a few seconds per coin; settings and fee tiers work as on Execution
estimates and are remembered in the browser. Changing any setting recalculates;
the status bar (**Order books**) shows when the last calculation captured its
quotes and how many venues it ranked, with **[refresh]** to recalculate on fresh
books;
the winning row is tinted and marked **best** beside the venue name. Caveats the
table can't show live under **How this works**.

At the same leverage every venue asks for the same margin (size ÷ leverage), so
margin alone cannot make one venue cheaper. The calculator compares venues at
the same safety instead: each must keep the position open through your move.
Margin here is cash margin in USDC or USDT: no spot collateral, borrowing or
account discounts. Per venue the table shows:

* **Max leverage** the venue allows at that size (venues cap leverage by size).
* **Capital needed**: the loss at your move plus the venue's maintenance margin
  at the moved price, and never less than the venue's minimum, size ÷ its
  maximum leverage (marked **leverage cap** when that minimum sets it). A
  higher maintenance rate or a lower cap means more capital for the same
  safety. For a pair it also shows the difference against each position held
  on its own.
* **Leverage**: size ÷ capital needed.
* **Maintenance**: the venue's maintenance margin at entry.
* **Trading** (spread, slippage and both taker fees to open and close, from the
  live books as on Execution estimates), **Funding** over the hold (the same
  rule: current rate up to a day, previous 24 hours of settled funding beyond),
  **Capital cost** (capital needed × yearly rate × hold, nothing until you
  enter a rate) and their **Total**. Costs are amounts paid: funding the
  position receives is shown as "received", and so is a total that received
  funding outweighs, never as a negative cost.

**Compare** ranks by the lowest total (the default) or by the least capital
needed. Only venues with a complete quote, a known fee and funding, and
published margin rules covering your size are ranked, so a venue with an unknown
fee is shown but never ranked. Details show each position's loss at the move,
maintenance before and after it, and, for one position, where it would be
liquidated with the capital needed posted in isolation, before fees and
funding: at your move, or further when a leverage cap sets the capital.

Margin's cost is usually small next to trading and funding: on one capture, the
$2,100 gap between Bybit's ($10,292) and RISEx's ($12,399) capital for a $100k
BTC long surviving 10% cost about $2 a week at 5% a year. It matters most where
a leverage cap binds: Bullet allows 2x on $1m of BTC, so it needs about $510k
where other venues need $104k–$124k, about $390 a week more at 5%.

| Venue | Margin rules from | Model |
|---|---|---|
| Binance | dated copy of the public Leverage & Margin page (`src/core/margin_tables.py`); its bracket API needs a key | brackets: notional × rate − maintenance amount |
| Bybit | `GET /v5/market/risk-limit` | risk-limit tiers with deductions |
| Hyperliquid | `metaAndAssetCtxs` margin tables | half the initial rate at each tier's maximum leverage, with deductions |
| Lighter | `orderBookDetails` margin fractions | flat: maximum 1 ÷ minimum initial fraction |
| Extended | market `riskFactorConfig` | brackets: risk factor is the minimum initial rate, maintenance half of it, whole position at its bracket's rate |
| RISEx | `/v1/markets` config | flat: maintenance = 1 ÷ maintenance factor |
| Bullet | `GET /fapi/v1/leverageBracket` (public) | Binance-style brackets |
| BULK | `GET /riskSurfaces` and `/ticker` | portfolio margin (below) |
| Phoenix | `GET /v1/view/exchange/markets` leverage tiers and risk factors | tiers cap position size in coins, not value, so a position keeps its tier through the move; maintenance = half of size ÷ the tier's maximum leverage |
| QFEX | `GET /refdata` maximum leverage | flat at the maximum: maintenance = two-thirds of 1 ÷ leverage; per-symbol position limits are not modelled |

Binance's TradFi markets are not in the copied brackets (**Margin rules
unavailable**), and Hyperliquid's HIP-3 markets have neither margin rules nor a
known fee here; neither is ranked.

Bybit and Bullet tables are cached for an hour and BULK's risk surfaces (about
0.7 MB a market) for ten minutes; the other venues' rules come with the market
details Execution already reads, refreshed each minute. Re-copy Binance's
brackets when `BINANCE_BRACKETS_CHECKED` grows old: Binance changes them without
notice, and caps new futures accounts at 20x for their first 30 days.
Maintenance follows the tier of the position's value at each price, as Binance
and Hyperliquid document, so a position that grows into a higher tier is
liquidated sooner: a $1m Bullet short with $200k after a 12% rise, not the
entry tier's 13.6%. Capital needed covers the worst point of the move, which
for a long falling through one of Extended's bracket edges is just above it,
where the higher bracket still applies.

**Pairs.** Both positions share one cross-margin account, and the test moves
each against you at once (long down, short up): severe for a hedge, but the same
test on every venue. A market a venue margins only in isolation (Phoenix's gold,
silver and WTI) cannot lend its collateral, so a pair with one posts each
position's own capital. Every venue except BULK adds the two maintenance margins:
Hyperliquid's portfolio margin, Bybit's per-coin risk units, Binance's portfolio
margin and the multi-asset modes of Lighter and Extended change what counts as
collateral or offset positions in the same coin, not a long BTC against a short
ETH. There a pair needs exactly what its legs need on their own, unless one
position's leverage cap leaves spare collateral the other can use. BULK
combines each position's maintenance with its published correlation between
the coins:

```
M = sqrt(M_1² + M_2² + 2 ρ M_1 M_2),   M_i = ±λ_i × notional_i (+ long, − short)
```

where λ is read from the coin's risk surface at the live volatility regime, by
position size and account leverage (gross exposure net of correlation ÷
capital). Because λ depends on the capital, the calculator finds the least
capital that covers the maintenance its own leverage implies. On one capture
(2026-10-20), $100k long BTC with $100k short ETH surviving 10% needed $21,589
on BULK against $23,997 for the two held on their own (−10%), while Hyperliquid
needed $23,348 either way. BULK's surfaces also raise λ for large positions at
low account leverage, and a hedge lowers that leverage, so with large legs the
pair can need more than its legs alone; the column marks either difference.
This follows BULK's published calculator; its engine's correlation discount
(`corr_discount` 0.9 in `/config?which=risk`) is undocumented and not applied.

`POST /api/margin` takes `{"position": {"asset", "direction", "size"}, "pair":
{…} or null, "move": "10" (percent, 0.1–100), "hold_hours", "rate", "rank":
"cost" | "capital", "fees", "discounts"}` and returns each venue's legs, combined capital,
costs and ranking. Responses are never cached. The page needs no migration or
scheduler change.

## Trade streams, tracked wallets and large trades

The scheduler keeps one public trade socket per venue with `stream` set in
`symbols.toml`. What it keeps from each trade:

| Kept | Where | From |
| --- | --- | --- |
| 1-minute flow (volume, taker split, large-trade count, OHLC) | `trades_1m` | configured markets |
| Raw trades around funding settlements | `trades` | configured markets |
| Every fill of a tracked wallet: its own side, maker or taker | `wallet_fills` | every subscribed market |
| Trades of at least `large_trade_usd`, with both accounts | `large_trades` | every subscribed market |
| Liquidations of at least `liquidation_usd` | `liquidations` | every market of the venues below |

Everything else is read and dropped. Hyperliquid's and Lighter's public tapes
name both accounts of every trade, so with `stream_all_markets = true` those
sockets subscribe every listed perp (on Hyperliquid also the markets of the
HIP-3 venues configured, trade[XYZ]'s), refreshed every six hours so new
listings join. Binance and Bybit name no accounts and stream their configured
markets only. Binance's trade stream uses `wss://fstream.binance.com/market/ws`:
the bare `/ws` path still accepts subscriptions but has sent no market data since
Binance retired its legacy URLs on 2026-04-23 (found 2026-12-15, when
`stream:binance_perp:trades` had been receiving nothing).

**Liquidations** of at least `liquidation_usd` are stored: $10k on Binance,
Bybit and Lighter, and $5k on BULK, RISEx and QFEX, whose liquidations run far
smaller; the page's size filter starts at the lowest and raises the bar. The
sources, checked live on 2026-12-15 (BULK 2026-12-16 and 2026-12-18, QFEX and
RISEx 2026-12-18):

| Venue | Source | Caveat |
| --- | --- | --- |
| Binance | `!forceOrder@arr` on `/market/ws`, every market (`stream:binance_perp:liquidations`) | only the largest liquidation per market each second, about a second late; COIN-M rows skipped |
| Bybit | `allLiquidation.{symbol}` for every linear perp, 10 topics a subscribe (`stream:bybit_perp:liquidations`) | `p` is the bankruptcy price, not the fill |
| Lighter | liquidation trades in its trade stream, merged per forced order | names the liquidated account (the taker) |
| BULK | the global `liquidator` topic, and `trades` for every market, on `wss://mainnet-ws1.bulk.trade` (`stream:bulk:liquidations`) | the protocol liquidator's handled amount (`responseAmount`), which can be less than the position; the liquidated account from the forced fill on the liquidator's side; ADL summaries not stored |
| QFEX | trades with `execution_type` LIQUIDATION on the `trade` channel for every symbol, `wss://mds.qfex.com` (`stream:qfex:liquidations`) | one message per fill: a forced order's fills arrive back to back and are merged; `side` is the forced order's; no account; markets keep trading hours, so no silence alert |
| RISEx | trades with a non-zero `fee_liquidation` (1% of the fill) on the `trades` channel, `wss://ws.rise.trade/ws` (`stream:rise:liquidations`) | one message per fill, merged per `taker_order_id`; the taker is the liquidated account (its address); markets named by id, mapped from the REST list every six hours |
| Hyperliquid | none | its public trades carry no liquidation flag, and no public feed exists; a node's fill output would be the source |

A capture of QFEX's and RISEx's tapes on 2026-12-18 (an hour: 54,764 QFEX
trades, 5,285 RISEx) held one forced order on each: a $1,426 GOLD-USD sell on
QFEX in three fills, and a $1.40 ANT/USDC buy on RISEx whose taker traded only
that once, against a maker on 2,342 fills that hour. A forced fill is held
until the next message on its tape, seconds away on both, to merge its order.

A two-hour capture of QFEX, RISEx and BULK on 2026-12-18 (18:07-20:12 UTC) held
liquidations on all three, all small ($1 to $3,641), most of them shorts on the
Anthropic pre-IPO perp as it rose from 144.3 to 145.7. On BULK each of the three
liquidator events came with two `reason_code` 1 fills in the same millisecond at
its size, both made by the liquidator: one whose taker traded on the
liquidator's side (buying when it bought) — the liquidated account, different
each time — and one with the same backstop account taking the other side in all
three. A positive amount is the liquidator buying, disposing of a liquidated
short, as BULK's docs say. So an event waits up to five seconds (BULK's time)
for the fill on its side and takes its taker as the account; one without a
match is kept without. Replaying the capture through the stream named all three
accounts.

Side is stored as the liquidated position's (`long`/`short`): Binance reports
the forced order's side and Bybit the position's, so they are mapped opposite
ways; QFEX reports the forced order's, and RISEx's taker side is the forced
order's too. On a quiet sample Binance sent about 39 liquidations a minute and
Bybit 15 across all markets, all under $100k: the $10k floor keeps those of
$10k and more, and the page's size filter hides them when wanted.

Tracked wallets are `[[wallets]]` entries (`venue`, `address`, `label`);
addresses sharing a label show as one wallet, as Flow Traders' five do. The
scheduler refuses a wallet on a venue whose stream does not cover every market,
since fills elsewhere would be missed. The labels come from public
attributions (cryexc.josedonato.com/hl-addresses, community-sourced): check an
address on-chain before relying on it.

Each venue's limits shape its socket:

* **Hyperliquid:** at most 1000 subscriptions per IP (311 with trade[XYZ]), and
  it closes a connection it has sent nothing on for 60 seconds, so the client
  pings every 50.
* **Lighter:** 200 client messages a minute per IP, subscriptions and pings
  included, so subscriptions go out every 0.34 s (about 75 s for 217 markets);
  it closes a connection that has sent nothing for two minutes however busy
  the tape, so the client pings every 60 s. Its `subscribed/trade` snapshot is
  ignored: it replays old trades on every reconnect.

A reconnect is followed by a REST backfill of each tracked wallet's fills from
where `wallet_fills` ends, never more than an hour back (Hyperliquid serves an
account's last 10,000 fills, read in up to five pages; Lighter's trades are
read 100 at a time, up to ten pages). An outage longer than that, or a busier
account, leaves a gap. Large trades are not backfilled.

On one sample (2026-12-11) every Hyperliquid perp carried about 2,500 trades a
minute, trade[XYZ]'s markets 3,400 and Lighter's 1,200: about 3.7 MiB a minute
of frames and 2% of a core to parse. Wintermute filled about 120 times a
minute and LLP about 80, so `wallet_fills` grows by a few hundred thousand rows
a day. Trades of $100k or more ran from 2 to 17 a minute depending on the
market.

**Tools → Tracked wallets** shows each wallet, its addresses summed:

* Net flow or **Position** against price (the Show switch) and share of
  venue volume, refreshed every two minutes. The 7-day fill history
  (`GET /api/wallet-fills`) and the asset list's fill counts come from one read
  of the last 7 days, made at most once an hour per web worker; the live fills
  feed covers the last minutes.
* **Positions** (`GET /api/wallet-positions`; chart lines from
  `GET /api/wallet-position-history?symbol=BTC&hours=48`), every two minutes:
  each wallet's open perps in its newest snapshot, its addresses summed per
  market, with net and gross exposure at the mark, unrealised profit, equity
  and the change since the snapshot an hour earlier (sortable).
* **Maker / taker** (`GET /api/wallet-maker-taker`), every two minutes: the
  share of filled notional that took liquidity over each trailing hour of the
  last day, and the last hour against the day before it. A shift of 15 points
  or more marks the wallet Taking more or Making more; an hour under $100K or
  20 fills is Quiet. The comparison is with each wallet's own day because
  baselines differ: on 2026-12-12 Wintermute's hourly share sat at 16–21%,
  Flow Traders' near 98% and LLP's under 1%.
* **Live fills** (`GET /api/wallet-feed?wallet=&min_usd=10000&limit=100`),
  every 15 seconds: the newest individual fills of at least the chosen size
  from the last day, with rows new since the previous refresh highlighted.
  Wintermute alone filled about 3,700 times an hour on that sample, mostly
  under $1k, so the feed starts at $10K (about 270 fills an hour across the
  three wallets).

**Tools → Large trades** (`/large-trades`) covers every account, tracked or
not, in three sections:

* **Large trades** (`GET /api/large-trades?hours=24&limit=100`), every minute:
  the newest trades of at least `large_trade_usd`, with each account's label or
  explorer link.
* **Large liquidations** (`GET /api/liquidations?hours=24&min_usd=5000&limit=100`),
  every minute: liquidations from the venues above at or above the chosen size
  (from the stored floor, $5K, up to $5M), newest first, with Lighter's, RISEx's
  and BULK's liquidated account by label or address.
* **Top accounts** (`GET /api/large-trade-accounts?hours=24&limit=25`): every
  account ranked by the notional of its large trades on either side, with
  bought − sold, the share it traded as the aggressor and its biggest markets.
  Only large trades count, so this is not an account's whole volume. The
  ranking is cached for an hour, and a no-cache request does not bypass it;
  `as_of` in the response says when it was computed, and the page checks every
  ten minutes.

Above each of those two tables a one-line bar shows the lean of the whole
window: aggressive buys against sells, and longs against shorts liquidated (at
the chosen size), as shares of notional, with an even split marked; hover for
the counts. Both responses carry the window's totals in `sides` (`buy`/`sell`
and `long`/`short`, each a count and notional), summed in the database over
every row in the window, not just the rows listed.

The live fills skip the shared response cache (see
[UI development](#ui-development)), so each open page runs that read every 15
seconds; the rest are shared. On a week of synthetic data locally (2.5M fills,
175k large trades) the maker/taker day took about 0.3 s and the feed under
0.1 s; the 7-day fill read (about 0.4 s) runs at most once an hour per web
worker and the ranking (0.6 s over 7 days) once an hour per window, so loading
either page reads neither.

`wallet_fills` and `large_trades` come from `migrations/018_wallet_fills_large_trades.sql`:
apply it before the scheduler restarts, or every write of either fails. It also
removes the retired `fills:` jobs from `job_runs`. Fills the old 30-second
polling wrote stay in `trades` unread; the migration file has the statements to
delete them when convenient.

Lighter's public trades name accounts only by number, so the `accounts:lighter`
job looks up the Ethereum address that owns each account seen in a large trade
in the last week, ten every five minutes, inside the Lighter scraper's shared
48 requests a minute. It keeps each answer in `lighter_accounts`
(`migrations/019_lighter_accounts.sql`; an owner never changes, and an account
Lighter does not know is kept without one so it is not asked again). Large
trades and Top accounts then show a Lighter account by its owner's address,
the same form as a Hyperliquid address, so an owner trading on both reads the
same; the account number stays in the hover and the explorer link. Public
pools such as LLP report the zero address and keep their number. Apply 019
before the scheduler restarts and the web reloads.

The `positions:hyperliquid` and `positions:lighter` jobs snapshot every
tracked wallet's open perpetual positions every five minutes into
`wallet_positions` and `wallet_accounts` (`migrations/020_wallet_positions.sql`),
through the same public account reads as the Positions tool, on each venue
scraper's rate limiter. A Hyperliquid account takes one request per perp DEX
(native and ten HIP-3 DEXes as of 2026-12-15) plus two: about 30 seconds for the
six tracked addresses. An account row is written even when flat, so a flat
wallet reads as zero rather than missing; equity is NULL for Hyperliquid's
unified accounts, which report none per DEX. On the first live snapshot
Wintermute held 132 positions ($101M gross, $87.5M net short, $48.5M equity)
and LLP 210 ($10M gross). Neither venue serves position history, so the
Position chart starts with the first snapshot. Apply 020 before the scheduler
restarts and the web reloads.

`liquidations` comes from `migrations/021_liquidations.sql`; apply it before the
scheduler restarts and the web reloads, like 020. The accounts:lighter job also
looks up the owners of liquidated Lighter accounts.

## UI development

Preview without a database using the built-in generated data:

```sh
npm ci
npm run css
OVERSEER_MOCK=1 uv run flask --app web:create_app run --debug
```

Mock login for the internal health page: `mock@overseer.local` / `mock`.
Mock values and freshness/job states are generated, not observations of live
markets. Leave `OVERSEER_MOCK` unset for a database-backed deployment.

Styles compile from `src/web/static/css/assets.css`, which imports `fonts.css`
(self-hosted IBM Plex Mono and Plex Sans), `base.css` (the palette and element
defaults), `components.css` (shared components) and one partial per page under
`css/pages/`. Rebuild `app.css` with `npm run css` after template,
JavaScript-class or style changes.

The 14 colours are CSS variables in `base.css`, written as `r g b` channels;
`tailwind.config.js` maps each to its utilities and `CHART_THEME` in `venues.js`
hands them to the charts, so changing a variable recolours everything. The
footer's **colour-blind mode** does that: it sets `data-palette="blue-orange"` on
`<html>`, showing gains in blue and losses in orange, and remembers the choice in
`localStorage`. Pages with charts reload to redraw them; the others change in
place, so Positions keeps its unsaved tokens. Venue colours stay as they are.

Every page has the same frame: navigation, a one-line status bar saying how
current the page's data is (`status_bar` macro), then the `page_header`,
filters in an unboxed `.toolbar`, the `page_status` slot and the content.
On phones, pages with four or more filters fold them behind one **Filters**
summary line (`filters` macro with `Overseer.filtersFold`); from 640px wide the
fold disappears. Sections are titled with `.section-label` (a short qualifier
goes inside it as `.section-count`) and panels with `.panel-header`; top-level
blocks sit 24px apart. Surfaces are separated by fill, not outline: an ink
page, opaque panel cards with a soft edge, and panel2 for raised or selected
things; dividers inside cards all use the same soft line. KPI figures sit in
one divided strip (`.kpi-grid`, or `.kpi-grid-3` / `.kpi-grid-2` for smaller
sets), not a box each, and every data page ends with a plain `[+]` **How this
works** row holding its explanations. Every container's text starts 12px in on
phones and 16px in from 640px wide, first table column included. Unknown
addresses and server errors show the same frame with a short message (JSON
for `/api/` routes), and the browser tab shows the amber cursor icon.

Type has one order: page title (sans), panel title (14px mono), section label
(spaced capitals between rules), field, KPI and table-header labels (spaced
capitals), data, then meta lines. Badges, bracketed panel controls and
disclosure headings are plain case, so units read "10s", never "10S". Shared
components cover buttons (`.btn` with primary/secondary/ghost/danger variants
and `.btn-sm`), bracketed panel controls (`.bracket-btn`), toggle groups
(`.segmented`), venue toggles and checkbox choices (`.chip`), legends, KPI
cells (`.kpi`), tables (`.data-table` with right-aligned `.num` columns and
`data-best` winner tint), grid-list header rows (`.list-head`), venue cells
shared by Execution and Margin (`.venue-heading`, `.venue-meta`), notices,
empty states, skeletons, scroll boxes that fade when more rows remain
(`.scroll-fade` with `Overseer.scrollFade`), disclosures, tooltips and
popovers. Mono carries data, labels, controls and system messages; sans is
reserved for titles and prose. A page's **How this works** holds only what the
page can't show itself: venue limits, exclusions and measures whose names don't
explain them. Anything a label, subtitle or tooltip already says stays out, so
Basis has none. Page JavaScript lives in `static/js/`, one
file per page, with any server values passed in a JSON config script.

Every displayed number, amount, time and age goes through `static/js/format.js`
(the global `Fmt`), so one value never prints two ways: signs use a true minus,
large amounts keep three significant figures with an upper-case suffix
(`$35.7B`, `$7.01B`, `$184M`, `$410K`), basis points are always `bps`, times
are always UTC (`15:19:00 UTC`, `26 Oct 15:19:00 UTC`; the server's `utc_time`
filter matches), ages read `12s`, `1m 05s`, `14m`, `2h`, `3d`, and missing
values print `—`. Words follow one vocabulary: **Asset** for the asset picker,
**Window** for the time range, durations as `8h`, `24h`, `7d`, `30d`,
"Unknown" for a value that exists but isn't known and "Unavailable" for one
that couldn't be fetched. Buy/sell, bids/asks and long/short use the blue and
purple direction colours; green and red are kept for money results.

Amber marks the brand, focus, the current location, the page's main view
switch (`.segmented-view`, at most one per page), the single primary action and
warnings. Filter toggles are quiet: the chosen option is raised like a selected
chip. Amber is never a data series colour. Colours come only from the Tailwind
tokens; venue identity colours come from `venues.js`, whose `chartOptions()`
gives every chart the same token-driven chrome and grouped, magnitude-aware
axis numbers. Every line chart shares one hover readout (`legendReadout`): the
legend lists each series with its latest value at one shared precision, and
while the pointer (or a long press) is on the plot the values follow the
crosshair, with the hovered time at the legend's end, instead of a floating
tooltip, stacked axis badges or dotted price lines. Numbers keep one precision
per column. Controls
are 36px tall with a mouse; touch devices (`pointer: coarse`) get 44px targets
and 16px inputs at any width. Signed money values use gain/loss tones, with zero
neutral. Visible text avoids characters the bundled Plex subsets lack (Δ, Σ, ≥,
≈, →), which would otherwise render in a fallback font.

On the market pages the status bar is the market feed: it leads with the age
of the newest ingested bar and an explicit Fresh / Delayed / Stale state. The
bar's exact UTC time is in the tooltip, not beside the age, where it nearly
repeated the header's clock. It measures pipeline freshness across all markets, not every
displayed chart or funding rate. Age advances between checks; existing
thresholds remain 2 minutes for fresh and 5 minutes before stale.
Screen-refresh activity is labelled separately and never replaces the data age.
Failed checks and offline states retain the last-confirmed bar and its
advancing age; absent data or an unsuccessful first check shows no invented age
or timestamp. The timer is not a live announcement. A delayed feed tints the
status bar amber and a stale feed or failed check tints it red, rather than
adding a banner that would push the page down; screen readers hear the same
warning through a hidden live region. Positions, Execution estimates and the
Margin calculator fill the same bar with their own data age instead of the
unrelated historical feed, with **[refresh]** beside the age it resets (they
also refresh on their own when settings change or on a timer); the login page
has none. On phones the bar keeps its label, value, state and [refresh] on one
line by dropping secondary words such as "8/8 captured" (`.status-bar-wide`),
which screen readers still hear; warnings and errors always show.

How new an answer must be is one option, `refresh`, on `Overseer.requestJSON`
(`reliability.js`). A changed filter may reuse the browser's own copy. Page
loads and scheduled refreshes (`Overseer.poll`) use `'server'`: the server
answers from the response cache every visitor shares, at most 30 seconds old, so
database reads do not grow with the number of open pages. History that gains
nothing sooner is kept for two to five minutes, and the account ranking for an
hour (`CACHE_SECONDS`, `web/views/api/common.py`). `'database'` sends `no-cache`
and reads storage: **[retry]**, the feed age in the status bar and the live
fills.

Navigation keeps Charts, Basis, and Funding as primary pages. Tools opens a
disclosure containing Trade flow, Large trades, Tracked wallets, Positions,
Execution estimates, Margin calculator and Depth heatmap; each retains its direct URL and
independent controls. Tools is highlighted on these pages. The full navigation
appears from 1024px wide and stays centred whether or not you are signed in;
narrower screens use **Menu**.
The disclosure supports normal Tab navigation, arrow-key entry, Escape, and
outside/focus-leave dismissal; on mobile, Escape closes Tools before closing the
main menu. The header, status bar, page content and footer share one aligned
column.

**Ctrl+K** (⌘K on a Mac), or **/** when not typing in a field, opens a
one-line go-to prompt. No page mentions it, on purpose. Type a page's
path as the menu names it (`charts`, `tools/trade_flow`), a word of it (`flow`)
or its initials (`tf`); the list narrows as you type. Tab completes the
highlighted page (again to move on), Enter goes, Ctrl/⌘+Enter opens it in a
new tab and Escape closes. The commands are the navigation's own links, so
Health appears only for those who see it in the menu.

After the page, arguments set its filters as if chosen there, and the page
keeps them: `flow eth`, `funding binance risex bulk`, `charts btc eth sol`,
`depth eth bybit`. A venue is named by its key or label in any case (`rise`,
`risex`; Tab completes venue names); any other word is an asset. The list
shows what each page takes and how it reads what you typed, and refuses
arguments a page does not take before you leave:

| Command | Asset | Venues |
|---|---|---|
| `charts` | one: Overview of it (switching Perp/Spot if only the other has it); two to four: Charts view | the venue chips shown |
| `basis` | each leg's market for it, keeping the leg's venue when it lists the asset | — |
| `funding` | the Markets table searched for it | the venue comparison |
| `tools/trade_flow` | the asset | the venues shown, others hidden |
| `tools/tracked_wallets` | the asset traded | — |
| `tools/execution_estimates`, `tools/margin_calculator` | the asset | — |
| `tools/depth_heatmap` | the asset | one venue |

The prompt opens the page with `?args=…`; the page reads it once through
`Overseer.commandArgs()`, saves what it applies and takes it out of the
address bar, so a reload does not apply it again. Anything a page cannot use
(an asset it does not list, a HIP-3 deployer on pages that chart Hyperliquid
as one venue) is named in a notice under the page header.

Page scope is explicit: Flow thresholds filter only its detail table, which
shows at most the latest 400 matching venue-minute rows; Wallets share meters
cover 24h across all assets and its fill history the last seven days. Funding
history labels raw settlement values separately from smoothed chart lines.
Flow lists only assets that a trade-streaming venue (`stream` in `symbols.toml`)
lists, so NDX isn't offered. It opens on BTC unless a
different asset was saved; an asset or window with
no trades shows "—" totals and says what to change. Every chart fits the whole
selected window, including on phones, and axis numbers are grouped (107,000).

Charts offers Price, Spread, and Volatility metrics in both Overview and the
multi-chart view. Volatility plots rolling realised volatility by venue; its
saved 1h/6h/24h calculation window defaults to 24h. The Window selector
(24h/48h/7d) controls the history displayed, independently of the rolling window.
Price charts use 1-minute bars up to 48h. A week of them is 10,080, twice the
5,000 a chart loads, so the 7d window merges them into 5-minute bars that cover
the whole week. `/api/candles` merges any window longer than its `limit` into the
smallest bar (5m, 15m, 1h, 4h, 1d) that fits, and a CSV export's filename names
that bar. With `since` (Unix seconds) it returns only the bars from that time
on, merged bars whole. An open price chart refreshes this way each minute: it
asks from five bars back, since venues still revise the newest, and loads the
whole window again every 15 minutes so bars backfilled after an outage appear.
The spread chart's `/api/orderbook-spreads` sends each point's time and spread
only. The Basis page's 7d window loads every minute of the week.
`/api/realised-volatility` reads completed 1-minute candles plus the warm-up
history and computes `100 * sqrt(sum(log(close / previous_close)^2))`, without
annualisation. Plot points are sampled every 1/5/15 minutes for 24h/48h/7d views,
but every calculation still uses the underlying 1-minute returns.

The page's **How this works** disclosure holds the volatility formula and what
its coverage figure and gaps mean. On narrow
screens, all metric labels fit their selector while retaining 44px touch
targets.

Below 640px, chart filters, rolling-window controls and venue chips sit in the
shared **Filters** fold, collapsed initially. Its visible summary shows
the active market, asset or asset count, metric/window, window and selected
venue count. Changing selections leaves it open; saved selections still
survive reloads. Desktop keeps the original controls fully visible. Crossing
the breakpoint preserves settings and keeps focused controls reachable;
closing the mobile disclosure dismisses its pickers. The chart is visible
without first scrolling past the full filter panel.

The coloured exchange buttons below the filters toggle each venue immediately
across all Price, Spread, and Volatility charts. Unselected buttons remain visible
and clickable, including when no venues are selected. Selected buttons have a
raised fill and stronger border; unselected buttons dim their colour swatch, and
venue colours never change. **[all]** and **[none]** beside the Venues label
select or clear every venue at once, in the same global state. There are no
per-chart exchange or custom/reset controls.
The global choice persists across reloads and applies to newly added assets.
Missing venues stay selected globally, while each chart reports how many selected
venues have data. Saved per-chart overrides no longer affect rendering.

Hover the plot (long-press on touch screens) and each legend value follows the
crosshair, with the hovered time at the legend's end; off the plot the legend
shows the latest values. Price readouts use candle closes, spread readouts are
in bps, and volatility readouts include window coverage. Screen readers retain
latest values and unavailable venue names through each chart's availability note.

Only full rolling windows are plotted. Missing or invalid closes leave gaps;
separate line segments prevent interpolation across them. Hover readouts
show coverage and display partial windows as unavailable, not zero; availability
notes also flag incomplete latest windows. Valid flat-price windows show zero
volatility.

Market charts resize with the selected asset count: one chart is full-width
and tallest, two and three step down in height, and four retain the original
two-column desktop layout with 25rem cards (22rem on mobile). Smaller screens
keep charts stacked. Heights use viewport-aware bounds, and chart canvases
automatically resize when assets are added/removed or panels are resized.

Each panel has one size control: **[+]** makes it bigger (collapsed, then
normal, then enlarged over the page) and **[−]** smaller; at either end the
button that can't go further is dimmed. Escape returns an enlarged panel to
normal, and collapsed panels are remembered. A panel or page that fails to
load offers **[retry]** in the same bracketed style.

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
   randomly-generated `FLASK_SECRET_KEY` are required. The service file sets
   `OVERSEER_PROXY_HOPS=1` and `OVERSEER_SECURE_COOKIES=true`; local Flask
   development leaves both disabled.

3. Install and start the Gunicorn service:

   ```sh
   sudo install -m 0644 deploy/systemd/overseer-web.service \
     /etc/systemd/system/overseer-web.service
   sudo systemctl daemon-reload
   sudo systemctl enable --now overseer-web
   curl -I http://127.0.0.1:8000/
   ```

   Gunicorn runs two workers of four threads, each with its own database pool.
   They share one cache of API responses (`web/cache.py`), files in the
   service's private `/tmp`, so what one worker computed the other serves too;
   a reload starts it empty. The scheduler remains a separate process.

4. Install Nginx and activate the site:

   ```sh
   sudo apt-get update
   sudo apt-get install nginx
   sudo install -m 0644 deploy/nginx/overseer.conf \
     /etc/nginx/sites-available/overseer
   sudo ln -sfn /etc/nginx/sites-available/overseer \
     /etc/nginx/sites-enabled/overseer
   # Remove /etc/nginx/sites-enabled/default if it is the stock distro symlink.
   sudo nginx -t
   sudo systemctl reload nginx
   ```

   Nginx serves `/static/` directly and proxies every other request to
   Gunicorn. It speaks HTTP/2 (`http2` on the `listen` lines; Certbot's own
   lines lack it), so a page's requests share one connection instead of
   queueing six at a time. Update nginx before turning that on: its HTTP/2
   memory bugs (CVE-2026-123007, CVE-2026-123633) are fixed from Ubuntu 22.04's
   `1.18.0-6ubuntu14.23`, and `dpkg-query -W nginx` shows what is installed.
   Port 8000 stays private; only ports 80 and 443 belong in the
   public firewall. It gzips JSON, CSS, JavaScript and SVG (`/api/funding`
   shrinks from 86 KB to 11 KB) and lets browsers keep versioned static files
   (`?v=…`) for a year and unversioned ones for an hour. Every static URL a
   template builds carries a hash of its file's content (`web/__init__.py`), so a
   changed file always gets a new URL and no browser keeps a stale copy.

5. Before exposing login, replace `server_name _;` in the installed Nginx file
   with the real hostname and install TLS:

   ```sh
   sudo apt-get install certbot python3-certbot-nginx
   sudo certbot --nginx -d dashboard.example.com
   sudo certbot renew --dry-run
   ```

   Use the actual hostname in place of `dashboard.example.com`. Certbot adds
   the certificate paths and HTTP-to-HTTPS redirect. Secure session cookies
   deliberately prevent login over plain HTTP.

6. Operate and inspect the service:

   ```sh
   sudo systemctl status overseer-web nginx
   sudo systemctl reload overseer-web     # graceful Gunicorn worker replacement
   journalctl -u overseer-web -f          # each request line ends in its duration, e.g. 42ms
   sudo nginx -t                          # always run before reloading Nginx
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

   The service (`python -m core.geoip`) downloads DB-IP's free IP-to-Country
   Lite release into `/var/lib/overseer/dbip-country-lite.mmdb`, checks that it
   opens and places a known address, then swaps it in; the timer repeats this
   on the 3rd of each month, after DB-IP's release on the 1st. Web workers
   pick up a new file within a minute, without a reload. `OVERSEER_GEOIP_DB`
   moves the file. The data is CC BY 4.0, credited in the site footer.

Request flow: browser → Nginx/TLS → Gunicorn → Flask → TimescaleDB. Nginx
overwrites the forwarded client and scheme headers; Flask trusts exactly one
proxy hop.

## Deploying the scheduler under systemd

`/etc/systemd/system/overseer-scheduler.service`:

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

Notes:

* `WorkingDirectory` matters: `symbols.toml` is resolved relative to cwd.
* The scheduler shuts down cleanly on SIGTERM (systemd's default stop signal).
* History jobs resume from the newest stored row and all writes use natural-key
  conflict handling. Restarts cannot duplicate an existing market-data event.
* Logs go to stdout → journald: `journalctl -u overseer-scheduler -f`.
* `docker compose up -d --build scheduler` runs it in a container instead. The
  `Dockerfile` installs the packages `uv.lock` names, so the container runs what
  the tests ran on; `docker compose build --pull scheduler` also picks up the
  base image's latest Python and system packages.

## Monitoring a soak

* Discord: job alerts fire on ok→fail and fail→ok transitions, grouped by venue
  (or by job kind, such as `execution`, for jobs not tied to a venue). The first
  change for a venue is held for 90 seconds so the rest of its jobs join it: an
  outage posts once with failing counts by kind (`ohlcv 21, orderbook 21`) and
  its most common errors, and once more when the venue is back. A failure that
  recovers within the window is not posted; a lone job keeps its own message,
  and venues due together share a post. Held alerts are posted on shutdown.
  A current-funding spread must remain above the threshold across at least
  three fresh snapshots for the configured confirmation window. Both legs must
  have known next
  settlements within one minute of each other; only then are live BBOs fetched
  and an alert sent. Both markets must also hold at least
  `OVERSEER_SPREAD_ALERT_MIN_OI` of open interest ($1M by default), so a wide
  rate on a thin book never alerts; if one falls below it while an alert
  stands, the closing message says so. A daily digest posts at 08:00 UTC.
* Price gaps: every minute the scheduler compares each perpetual's newest
  stored best bid and ask with the median mid of every venue quoting that
  asset (three or more, within the last 150 seconds; `scheduler/price_gaps.py`).
  Venues sit at steady offsets from each other, their indexes, quote currencies
  and funding differing (a sample had Extended's BTC about 12 bps below
  Hyperliquid's, Bullet's and Phoenix's), so each venue is judged against its
  own median offset over the past day. One whose bid stays above that usual
  place, or whose ask stays below it, by 25 bps for crypto or 50 for
  traditional assets (more for a venue whose offset normally wanders: six
  times its median absolute deviation) across 10 minutes of fresh quotes posts
  once, and again once back within half that. Measuring from the bid or ask
  means the venue's own spread is crossed. A venue whose quote has not moved
  for those 10 minutes is flagged as possibly closed or stale, as stock and
  commodity markets can be at weekends. Each venue needs two hours of quotes
  first; a restart rebuilds the past day from `orderbook_snapshots`.
* TVL: every 15 minutes the scheduler stores each venue's DefiLlama TVL
  (`data_collection/defillama.py`: Hyperliquid's and Lighter's bridges,
  Extended, BULK, RISEx and Phoenix collateral, Binance's and Bybit's reserves; Bullet
  and QFEX have none) and posts a Discord alert when it falls
  `OVERSEER_TVL_DROP_PCT` (10%) below its high of the last
  `OVERSEER_TVL_DROP_HOURS` (6), which can mean an exploit or a run, then
  another once it is steady again. DefiLlama's adapters update TVL about once a
  day, so a drain can take up to a day to show; faster warning needs on-chain
  or venue sources. Exchange reserves move with token prices, so a crash
  alone can trip them. Empty or zero readings are outages, not drains, and are
  not stored; a venue whose reading fails alerts on its own, unless every venue
  fails, which alerts once as DefiLlama. A database created before this needs
  `migrations/015_venue_tvl.sql` once, before the scheduler restarts.
* Listings: at 06:20 UTC the scheduler reads every configured venue's market
  list (`scheduler/listings.py`, one or two requests a venue) and posts to
  Discord, once each: a tracked asset a venue newly lists where `symbols.toml`
  does not configure it, with the line to add; a configured market the venue
  no longer lists (delisted, closed or reduce-only), and its return. Venues
  name some assets differently, so an asset matches its id and every name its
  configured markets carry (gold is XAU on some venues, GOLD on others). The
  first check lists every such addition there is. On Mondays it also posts
  untracked assets listed somewhere new that week and now on three or more
  exchanges, a guide to what is becoming popular. It only reports: a ticker
  can name a different asset elsewhere, and each market costs request budget
  (Lighter's especially). Markets are kept in `venue_listings`; a database
  created before this needs `migrations/016_venue_listings.sql` once, before
  the scheduler restarts.
* Funding units: every five minutes each venue's resting crypto funding rate,
  the exact rate at least three of its quiet markets share (10.95% a year at
  0.01% per eight hours; Extended rests at 11.39% and Lighter at 10.51%), is
  compared with the other venues'. One a whole factor away (2× or more, either
  way) posts a Discord alert naming the venue and whether its current or
  settled rates are affected, the way Bullet's eight-hour rates stored as
  hourly would have; another posts when it agrees again. Traditional markets
  rest on lower, venue-specific rates and venues without a shared resting rate
  (RISEx) are not judged (`core/funding_units.py`).
* `job_runs` table: per-job heartbeat (`last_status`, `last_error`,
  `last_success_at`) — `SELECT * FROM job_runs WHERE last_status='fail'`.
  Outcomes are held and written together every 30 seconds (one statement, not one
  per job run), so rows trail the jobs by up to 30 seconds; a failed write keeps
  them for the next.
* Logs (`docker compose logs scheduler`): failures, and APScheduler warnings
  such as missed or skipped runs. Successful runs are not logged; `job_runs`
  and `/health` show them. Docker keeps at most five 50 MB log files.
* Freshness (catches jobs that "succeed" while a venue quietly returns
  nothing): the `/health` page on the web app, or directly in SQL —
  age of the newest bar per series should stay near the bar interval. The page
  looks up the newest bar of each series `symbols.toml` collects, one index probe
  each, so it costs the same however much history is stored, and lists a
  configured series with no bars at all as stale.
* Visitor country: the bottom of `/health` shows when the loaded country
  database was built (stale after 45 days, so a stopped timer shows) and what
  this visit resolved to; `journalctl -u overseer-geoip` has each refresh.
