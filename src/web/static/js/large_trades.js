// Large trades page: trades and liquidations of every account at or above each
// venue's threshold, and the accounts behind them. colorFor / labelFor /
// fixedFormatter / priceText come from venues.js.
(() => {
document.querySelectorAll('[data-large-scroll], [data-liq-scroll], [data-accounts-scroll]')
  .forEach(box => Overseer.scrollFade(box));
const pageState = Overseer.pageState();
const filters = Overseer.filterState('large-trades');
const escapeHtml = Fmt.escape;

// 0x5b5d…c060 for an address; a Lighter account index is short enough to show whole.
const shortAccount = account => (account.length > 14 ? `${account.slice(0, 6)}…${account.slice(-4)}` : account);

// A Lighter account shows its owner's address once the scheduler has looked it
// up, as a Hyperliquid address shows, so one owner reads the same on both; the
// account index stays in the hover and the explorer link.
function party(p) {
  if (!p) return `<span class="text-faint">${Fmt.DASH}</span>`;
  const text = p.label
    ? `<span class="account-tracked">${escapeHtml(p.label)}</span>`
    : escapeHtml(shortAccount(p.address || p.account));
  const id = p.address ? `${p.address} · account ${p.account}` : p.account;
  const title = escapeHtml(p.label ? `${p.label} · ${id}` : id);
  return p.url
    ? `<a class="account-link" href="${escapeHtml(p.url)}" target="_blank" rel="noopener noreferrer" title="${title}">${text}</a>`
    : `<span title="${title}">${text}</span>`;
}

const marketCell = row => (row.asset && row.asset !== row.symbol
  ? `${escapeHtml(row.symbol)} <span class="text-faint">${escapeHtml(row.asset)}</span>`
  : escapeHtml(row.symbol));

const venueCell = row => `<span class="legend-swatch align-middle" data-shape="dot"
    style="--swatch:${colorFor(row.venue)}"></span>
  <span class="ml-2 align-middle text-body">${escapeHtml(row.venue_label || labelFor(row.venue))}</span>`;

// ---- skew: each side's share of the window's notional ----------------------
// From the API's `sides`, the whole window rather than the rows listed. Names
// are the long side's and the short side's, as the hover reads them.
function renderSkew(id, [long, short], [longName, shortName], scope) {
  const root = document.getElementById(id);
  const total = long.notional + short.notional;
  const pct = total > 0 ? Math.round(long.notional / total * 100) : null;
  const part = (side, share) => (pct === null ? Fmt.DASH
    : `${share}%<span class="skew-usd"> · ${Fmt.usdCompact(side.notional)}</span>`);
  root.dataset.empty = String(pct === null);
  root.querySelector('[data-skew-fill]').style.width = `${pct ?? 0}%`;
  root.querySelector('[data-skew-long]').innerHTML = part(long, pct);
  root.querySelector('[data-skew-short]').innerHTML = part(short, 100 - pct);
  const count = (side, name) => `${Fmt.number(side.count, 0)} ${name}, ${Fmt.usdCompact(side.notional)}`;
  root.title = pct === null ? `No ${longName} or ${shortName}, ${scope}`
    : `${count(long, longName)} · ${count(short, shortName)} · ${scope}`;
  root.setAttribute('aria-label', pct === null ? root.title
    : `${longName} ${pct}%, ${shortName} ${100 - pct}%: ${root.title}`);
}

// ---- large trades: any account, at or above the venue's threshold ----------
const largeRow = t => `
  <tr>
    <td class="whitespace-nowrap tabular-nums text-faint" title="${Fmt.dateTime(t.time)}">${Fmt.time(t.time)}</td>
    <td class="whitespace-nowrap">${venueCell(t)}</td>
    <td class="whitespace-nowrap text-body">${marketCell(t)}</td>
    <td class="${t.side === 'buy' ? 'text-long' : 'text-short'}">${escapeHtml(t.side)}</td>
    <td class="num text-body">${Fmt.usdCompact(t.notional)}</td>
    <td class="num text-dim">${fixedFormatter([t.amount])(t.amount)}</td>
    <td class="num text-dim">${priceText(t.price)}</td>
    <td class="whitespace-nowrap">${party(t.buyer)}</td>
    <td class="whitespace-nowrap">${party(t.seller)}</td>
  </tr>`;

async function loadLarge({ forceRefresh = false } = {}) {
  try {
    const data = await Overseer.requestJSON('/api/large-trades?hours=24&limit=100', { forceRefresh });
    document.getElementById('large-scope').textContent =
      `Last ${data.hours}h · newest ${data.trades.length === data.limit ? data.limit : 'first'}`;
    document.getElementById('large-body').innerHTML = data.trades.length
      ? data.trades.map(largeRow).join('')
      : `<tr><td colspan="9" class="empty-cell">No large trades in the last ${data.hours}h.
           Trades of at least each venue's threshold appear here as they happen.</td></tr>`;
    renderSkew('large-skew', [data.sides.buy, data.sides.sell], ['large buys', 'large sells'],
      `last ${data.hours}h`);
    pageState.ready('large');
  } catch (error) {
    pageState.error('Large trades', loadLarge, 'large');
  }
}
Overseer.poll(loadLarge, 60);

// ---- large liquidations: every venue that publishes them -------------------
const liquidationRow = l => `
  <tr>
    <td class="whitespace-nowrap tabular-nums text-faint" title="${Fmt.dateTime(l.time)}">${Fmt.time(l.time)}</td>
    <td class="whitespace-nowrap">${venueCell(l)}</td>
    <td class="whitespace-nowrap text-body">${marketCell(l)}</td>
    <td class="${l.side === 'long' ? 'text-long' : 'text-short'}">${escapeHtml(l.side)}</td>
    <td class="num text-body">${Fmt.usdCompact(l.notional)}</td>
    <td class="num text-dim">${fixedFormatter([l.amount])(l.amount)}</td>
    <td class="num text-dim">${priceText(l.price)}</td>
    <td class="whitespace-nowrap">${party(l.account)}</td>
  </tr>`;

let liquidationRequest = 0;
async function loadLiquidations({ forceRefresh = false } = {}) {
  const request = ++liquidationRequest;
  const minUsd = document.getElementById('liq-min').value;
  try {
    const data = await Overseer.requestJSON(
      `/api/liquidations?${new URLSearchParams({ hours: 24, min_usd: minUsd, limit: 100 })}`, { forceRefresh });
    if (request !== liquidationRequest) return;
    document.getElementById('liq-body').innerHTML = data.liquidations.length
      ? data.liquidations.map(liquidationRow).join('')
      : `<tr><td colspan="8" class="empty-cell">No liquidations of at least ${Fmt.usdCompact(data.min_usd)}
           in the last ${data.hours}h. Choose a smaller minimum size.</td></tr>`;
    renderSkew('liq-skew', [data.sides.long, data.sides.short], ['longs liquidated', 'shorts liquidated'],
      `last ${data.hours}h, from ${Fmt.usdCompact(data.min_usd)}`);
    pageState.ready('liquidations');
  } catch (error) {
    if (request === liquidationRequest) pageState.error('Large liquidations', loadLiquidations, 'liquidations');
  }
}
filters.restoreSelect(document.getElementById('liq-min'));
document.getElementById('liq-min').addEventListener('change', event => {
  filters.set('liq-min', event.target.value);
  loadLiquidations();
});
Overseer.poll(loadLiquidations, 60);

// ---- top accounts: ranked by large-trade volume, tracked or not ------------
// The server computes the ranking at most hourly; the page checks every ten
// minutes, so what it shows is never much more than an hour old.
function accountRow(a) {
  const net = a.bought - a.sold;
  return `
    <tr>
      <td class="num text-faint">${a.rank}</td>
      <td class="whitespace-nowrap">${party(a)}</td>
      <td class="whitespace-nowrap"><span class="legend-swatch align-middle" data-shape="dot"
            style="--swatch:${colorFor(a.exchange)}"></span>
        <span class="ml-2 align-middle text-body">${escapeHtml(labelFor(a.exchange))}</span></td>
      <td class="num text-body">${Fmt.usdCompact(a.notional)}</td>
      <td class="num text-dim">${Fmt.number(a.trades, 0)}</td>
      <td class="num ${net > 0 ? 'text-long' : net < 0 ? 'text-short' : 'text-dim'}">${Fmt.usdCompact(net, { sign: true })}</td>
      <td class="num text-dim">${Fmt.percent(a.taker_pct, 0)}</td>
      <td class="whitespace-nowrap text-dim">${a.markets.map(escapeHtml).join(' · ')}</td>
      <td class="whitespace-nowrap tabular-nums text-faint" title="${Fmt.dateTime(a.last_time)}">${Fmt.dateTime(a.last_time, { seconds: false })}</td>
    </tr>`;
}

let accountsRequest = 0;
// The snapshot on screen: each web worker caches its own ranking, so a later
// answer for the same window can be older, which is not worth going back to.
let accountsShown = { hours: null, asOf: 0 };
async function loadAccounts({ forceRefresh = false } = {}) {
  const request = ++accountsRequest;
  const hours = document.getElementById('accounts-hours').value;
  try {
    const data = await Overseer.requestJSON(
      `/api/large-trade-accounts?${new URLSearchParams({ hours, limit: 25 })}`, { forceRefresh });
    if (request !== accountsRequest) return;
    if (accountsShown.hours === hours && data.as_of < accountsShown.asOf) {
      pageState.ready('accounts');
      return;
    }
    accountsShown = { hours, asOf: data.as_of };
    const span = document.getElementById('accounts-hours').selectedOptions[0].textContent;
    document.getElementById('accounts-scope').textContent =
      `By large-trade volume · last ${span} · as of ${Fmt.time(data.as_of, { seconds: false })}`;
    document.getElementById('accounts-body').innerHTML = data.accounts.length
      ? data.accounts.map(accountRow).join('')
      : `<tr><td colspan="9" class="empty-cell">No large trades in the last ${escapeHtml(span)}.</td></tr>`;
    pageState.ready('accounts');
  } catch (error) {
    if (request === accountsRequest) pageState.error('Top accounts', loadAccounts, 'accounts');
  }
}
filters.restoreSelect(document.getElementById('accounts-hours'));
document.getElementById('accounts-hours').addEventListener('change', event => {
  filters.set('accounts-hours', event.target.value);
  loadAccounts();
});
Overseer.poll(loadAccounts, 600);
})();
