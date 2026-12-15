// Tracked wallets page. colorFor / labelFor / chartOptions / legendReadout /
// fixedFormatter / rowAt come from venues.js.
(() => {
document.querySelectorAll('[data-fills-scroll], [data-large-scroll], [data-feed-scroll], [data-accounts-scroll]')
  .forEach(box => Overseer.scrollFade(box));
const walletState = Overseer.pageState();
const walletFilters = Overseer.filterState('wallets');

// ---- large trades: any account, at or above the venue's threshold ----------
const escapeHtml = text => String(text).replace(/[&<>"']/g, c => `&#${c.charCodeAt(0)};`);
// 0x5b5d…c060 for an address; a Lighter account index is short enough to show whole.
const shortAccount = account => (account.length > 14 ? `${account.slice(0, 6)}…${account.slice(-4)}` : account);

// A Lighter account shows its owner's address once the scheduler has looked it
// up, as a Hyperliquid address shows, so one owner reads the same on both; the
// account index stays in the hover and the explorer link.
function party(p) {
  if (!p) return `<span class="text-faint">${Fmt.DASH}</span>`;
  const text = p.label
    ? `<span class="wallet-tracked">${escapeHtml(p.label)}</span>`
    : escapeHtml(shortAccount(p.address || p.account));
  const id = p.address ? `${p.address} · account ${p.account}` : p.account;
  const title = escapeHtml(p.label ? `${p.label} · ${id}` : id);
  return p.url
    ? `<a class="wallet-account" href="${escapeHtml(p.url)}" target="_blank" rel="noopener noreferrer" title="${title}">${text}</a>`
    : `<span title="${title}">${text}</span>`;
}

function largeRow(t) {
  const market = t.asset && t.asset !== t.symbol
    ? `${escapeHtml(t.symbol)} <span class="text-faint">${escapeHtml(t.asset)}</span>`
    : escapeHtml(t.symbol);
  return `
    <tr>
      <td class="whitespace-nowrap tabular-nums text-faint" title="${Fmt.dateTime(t.time)}">${Fmt.time(t.time)}</td>
      <td class="whitespace-nowrap"><span class="legend-swatch align-middle" data-shape="dot"
            style="--swatch:${colorFor(t.venue)}"></span>
        <span class="ml-2 align-middle text-body">${escapeHtml(t.venue_label || labelFor(t.venue))}</span></td>
      <td class="whitespace-nowrap text-body">${market}</td>
      <td class="${t.side === 'buy' ? 'text-long' : 'text-short'}">${t.side}</td>
      <td class="num text-body">${Fmt.usdCompact(t.notional)}</td>
      <td class="num text-dim">${fixedFormatter([t.amount])(t.amount)}</td>
      <td class="num text-dim">${fixedFormatter([t.price])(t.price)}</td>
      <td class="whitespace-nowrap">${party(t.buyer)}</td>
      <td class="whitespace-nowrap">${party(t.seller)}</td>
    </tr>`;
}

async function loadLarge({ forceRefresh = false } = {}) {
  try {
    const data = await Overseer.requestJSON('/api/large-trades?hours=24&limit=100', { forceRefresh });
    document.getElementById('large-scope').textContent =
      `Last ${data.hours}h · newest ${data.trades.length === data.limit ? data.limit : 'first'}`;
    document.getElementById('large-body').innerHTML = data.trades.length
      ? data.trades.map(largeRow).join('')
      : `<tr><td colspan="9" class="empty-cell">No large trades in the last ${data.hours}h.
           Trades of at least each venue's threshold appear here as they happen.</td></tr>`;
    walletState.ready('large');
  } catch (error) {
    walletState.error('Large trades', loadLarge, 'large');
  }
}
Overseer.poll(loadLarge, 60);

// ---- fill history: each wallet's fills per market and side ----------------
// Computed at most hourly on the server, like the ranking below; the live
// fills feed covers the last minutes.
const fillRow = r => `
  <tr>
    <td class="text-body">${escapeHtml(r.symbol)}</td>
    <td class="${r.side === 'buy' ? 'text-long' : 'text-short'}">${r.side}</td>
    <td class="num text-dim">${Fmt.number(r.fills, 0)}</td>
    <td class="num text-dim">${Fmt.number(r.total_amount, 4)}</td>
  </tr>`;

let fillsAsOf = 0;   // the snapshot on screen; another worker's can be older
async function loadFills({ forceRefresh = false } = {}) {
  try {
    const data = await Overseer.requestJSON('/api/wallet-fills', { forceRefresh });
    if (data.as_of >= fillsAsOf) {
      fillsAsOf = data.as_of;
      document.getElementById('fills-scope').textContent =
        `Last ${data.days} days · all assets · base units · as of ${Fmt.time(data.as_of, { seconds: false })}`;
      const rows = new Map(data.wallets.map(w => [w.label, w.rows]));
      document.querySelectorAll('[data-fill-history]').forEach(body => {
        const fills = rows.get(body.dataset.fillHistory) || [];
        body.innerHTML = fills.length
          ? fills.map(fillRow).join('')
          : `<tr><td colspan="4" class="empty-cell">No fills for this wallet in the last ${data.days} days.</td></tr>`;
      });
    }
    walletState.ready('fills');
  } catch (error) {
    walletState.error('Fill history', loadFills, 'fills');
  }
}
Overseer.poll(loadFills, 600);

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
      walletState.ready('accounts');
      return;
    }
    accountsShown = { hours, asOf: data.as_of };
    const span = document.getElementById('accounts-hours').selectedOptions[0].textContent;
    document.getElementById('accounts-scope').textContent =
      `By large-trade volume · last ${span} · as of ${Fmt.time(data.as_of, { seconds: false })}`;
    document.getElementById('accounts-body').innerHTML = data.accounts.length
      ? data.accounts.map(accountRow).join('')
      : `<tr><td colspan="9" class="empty-cell">No large trades in the last ${span}.</td></tr>`;
    walletState.ready('accounts');
  } catch (error) {
    if (request === accountsRequest) walletState.error('Top accounts', loadAccounts, 'accounts');
  }
}
walletFilters.restoreSelect(document.getElementById('accounts-hours'));
document.getElementById('accounts-hours').addEventListener('change', event => {
  walletFilters.set('accounts-hours', event.target.value);
  loadAccounts();
});
Overseer.poll(loadAccounts, 600);

// ---- live fills: tracked wallets' newest fills of at least a chosen size ----
const feedBody = document.getElementById('feed-body');
if (feedBody) {
  const roleText = maker => (maker === true ? 'maker' : maker === false ? 'taker' : Fmt.DASH);
  const reduceMotion = window.matchMedia('(prefers-reduced-motion: reduce)');
  // Ids on screen after the last refresh, so arrivals since can be marked;
  // null until the first render and after a filter change.
  let feedSeen = null;
  let feedRequest = 0;

  const feedRow = (f, fresh) => {
    const market = f.asset && f.asset !== f.symbol
      ? `${escapeHtml(f.symbol)} <span class="text-faint">${escapeHtml(f.asset)}</span>`
      : escapeHtml(f.symbol);
    return `
    <tr class="feed-row${fresh ? ' feed-new' : ''}">
      <td class="whitespace-nowrap tabular-nums text-faint" title="${Fmt.dateTime(f.time)}">${Fmt.time(f.time)}</td>
      <td class="whitespace-nowrap text-body" title="${escapeHtml(f.account)}">${escapeHtml(f.label)}</td>
      <td class="whitespace-nowrap"><span class="legend-swatch align-middle" data-shape="dot"
            style="--swatch:${colorFor(f.venue)}"></span>
        <span class="ml-2 align-middle text-body">${escapeHtml(f.venue_label || labelFor(f.venue))}</span></td>
      <td class="whitespace-nowrap text-body">${market}</td>
      <td class="${f.side === 'buy' ? 'text-long' : 'text-short'}">${f.side}</td>
      <td class="${f.maker === false ? 'text-phosphor' : 'text-dim'}">${roleText(f.maker)}</td>
      <td class="num text-body">${Fmt.usdCompact(f.notional)}</td>
      <td class="num text-dim">${fixedFormatter([f.amount])(f.amount)}</td>
      <td class="num text-dim">${fixedFormatter([f.price])(f.price)}</td>
    </tr>`;
  };

  const loadFeed = async ({ forceRefresh = false } = {}) => {
    const request = ++feedRequest;
    const wallet = document.getElementById('feed-wallet').value;
    const query = new URLSearchParams({ min_usd: document.getElementById('feed-min').value, limit: 100 });
    if (wallet) query.set('wallet', wallet);
    try {
      const data = await Overseer.requestJSON(`/api/wallet-feed?${query}`, { forceRefresh });
      if (request !== feedRequest) return;
      const hint = data.min_usd > 0 ? ' Choose a smaller minimum size.' : '';
      feedBody.innerHTML = data.fills.length
        ? data.fills.map(f => feedRow(f, feedSeen !== null && !feedSeen.has(f.id))).join('')
        : `<tr><td colspan="9" class="empty-cell">No fills of at least ${Fmt.usdCompact(data.min_usd)}${
            data.wallet ? ` by ${escapeHtml(data.wallet)}` : ''} in the last ${data.hours}h.${hint}</td></tr>`;
      feedSeen = new Set(data.fills.map(f => f.id));
      // The tint paints first, then fades as the class goes; with reduced
      // motion it stays until the next refresh instead.
      if (!reduceMotion.matches) {
        requestAnimationFrame(() => requestAnimationFrame(() =>
          feedBody.querySelectorAll('.feed-new').forEach(row => row.classList.remove('feed-new'))));
      }
      walletState.ready('feed');
    } catch (error) {
      if (request === feedRequest) walletState.error('Live fills', loadFeed, 'feed');
    }
  };

  for (const id of ['feed-wallet', 'feed-min']) {
    const select = document.getElementById(id);
    walletFilters.restoreSelect(select);
    select.addEventListener('change', event => {
      walletFilters.set(id, event.target.value);
      feedSeen = null;
      loadFeed();
    });
  }
  Overseer.poll(loadFeed, 15);
}

if (!document.getElementById('wchart')) return;
const config = JSON.parse(document.getElementById('wallets-config').textContent);

// Wallet colour follows the wallet's VENUE, from the validated palette in
// venues.js — not its position in an array, so adding or removing a wallet
// never repaints the others, and the chart and the share meters (one keyed by
// label, one in config order) cannot disagree. Addresses sharing a label are
// one wallet, so config.wallets has one entry per label.
const WALLET_VENUE = Object.fromEntries(config.wallets.map(w => [w.label, w.venue]));

// Two wallets on one venue would share a hue, so they are separated by line
// style instead — colour still says "which venue", dash says "which wallet".
// Assigned in config order, so the chart and the meters always agree.
// (LightweightCharts.LineStyle: 0 solid, 2 dashed, 1 dotted, 3 large-dashed.)
const DASHES = [0, 2, 1, 3];
const WALLET_STYLE = {};
config.wallets.forEach(w => {
  const n = Object.values(WALLET_STYLE).filter(s => s.venue === w.venue).length;
  WALLET_STYLE[w.label] = { venue: w.venue, color: colorFor(w.venue), lineStyle: DASHES[n % DASHES.length] };
});
const walletStyle = label => WALLET_STYLE[label];

const chart = LightweightCharts.createChart(document.getElementById('wchart'), chartOptions({
  leftPriceScale: { visible: true },
}));
const readout = legendReadout(chart, document.getElementById('wlegend'));
// Net flow is signed base units: one fixed precision for the whole axis.
const FLOW_FORMAT = { type: 'custom', minMove: 0.01, formatter: v => Fmt.number(v, 2, { sign: true }) };
let handles = [];
let walletRequest = 0;

async function loadWallets({ forceRefresh = false } = {}) {
  const request = ++walletRequest;
  const symbol = document.getElementById('wsym').value;
  const hours = document.getElementById('whours').value;
  // price context comes from hyperliquid, whose bare-coin symbols match the
  // wallet venues' convention (HL + lighter both call it just "BTC")
  const pxQs = new URLSearchParams({ exchange: 'hyperliquid', market_type: 'perp',
                                     symbol, interval: '1m', hours, limit: 5000 });
  walletState.loading('Loading wallet flows');
  try {
    const [flows, candles] = await Promise.all([
      Overseer.requestJSON(
        `/api/wallet-flows?${new URLSearchParams({ symbol, hours })}`,
        { forceRefresh },
      ),
      Overseer.requestJSON(`/api/candles?${pxQs}`, { forceRefresh }),
    ]);
    if (request !== walletRequest) return;
    document.getElementById('wchart-scope').textContent =
      `${symbol} · ${document.getElementById('whours').selectedOptions[0].textContent}`;
    handles.forEach(h => chart.removeSeries(h));
    handles = [];

    const entries = [];
    if (candles.length) {
      // Dim and dashed: context for the flow lines, never mistaken for one.
      const px = chart.addLineSeries({
        color: CHART_THEME.text, lineWidth: 1, lineStyle: 2, priceScaleId: 'right',
        priceFormat: CHART_PRICE_FORMAT, lastValueVisible: false, priceLineVisible: false,
      });
      const rows = candles.map(c => ({ time: c.time, value: c.close }));
      px.setData(rows);
      handles.push(px);
      entries.push({ label: `${symbol} price`, color: CHART_THEME.text, shape: 'dash', unit: 'price', rows });
    }
    Object.entries(flows).forEach(([label, pts]) => {
      if (!pts.length) return;
      let cum = 0;
      const style = walletStyle(label);
      const line = chart.addLineSeries({
        color: style.color, lineStyle: style.lineStyle, lineWidth: 2, priceScaleId: 'left',
        priceFormat: FLOW_FORMAT, lastValueVisible: false, priceLineVisible: false,
      });
      const rows = pts.map(p => ({ time: p.time, value: (cum += p.net) }));
      line.setData(rows);
      handles.push(line);
      // The swatch mirrors the line it stands for, so the legend still
      // identifies a series when two wallets share a venue hue.
      entries.push({ label: `${label.toUpperCase()} net flow ${labelFor(WALLET_VENUE[label])}`,
                     color: style.color, shape: style.lineStyle !== 0 ? 'dash' : 'line', unit: 'flow', rows });
    });
    // One precision per unit group: the flows share a formatter, price has its own.
    const formatters = Object.fromEntries(['flow', 'price'].map(unit => [unit,
      fixedFormatter(entries.filter(e => e.unit === unit).map(e => e.rows[e.rows.length - 1].value),
                     { sign: unit === 'flow' })]));
    readout.set(entries.map(e => ({
      label: e.label, color: e.color, shape: e.shape,
      text: (time) => {
        const row = time === null ? e.rows[e.rows.length - 1] : rowAt(e.rows, time);
        return formatters[e.unit](row ? row.value : null);
      },
    })));
    chart.timeScale().fitContent();
    const hasFlow = Object.values(flows).some(points => points.length);
    if (candles.length || hasFlow) walletState.ready();
    else walletState.empty(`No wallet flows or prices for ${symbol} in this window. ` +
      'Choose another asset or a longer window.');
  } catch (error) {
    if (request === walletRequest) walletState.error('Wallet flow', loadWallets);
  }
}

// ---- share meters: wallet 24h notional vs venue 24h volume ------------------
// Radial meter, not a 2-slice pie: one filled arc on a muted same-hue track,
// the share % as the figure. Entity hues match the flow lines above.
function meter(w) {
  const style = walletStyle(w.label);
  const color = style ? style.color : colorFor(w.venue);
  const swatch = style && style.lineStyle !== 0 ? 'dash' : 'line';
  const r = 34, c = 2 * Math.PI * r;
  const pct = w.share_pct;
  const dash = pct == null ? 0 : Math.min(pct, 100) / 100 * c;
  const shown = pct == null ? Fmt.DASH : Fmt.percent(pct, 1);
  return `
  <div class="kpi flex flex-col items-start gap-3 md:flex-row md:items-center">
    <div class="relative h-24 w-24 shrink-0" role="img" style="color:${color}"
         aria-label="${escapeHtml(w.label)} is ${pct == null ? 'unknown' : shown} of ${labelFor(w.venue)} 24h volume">
      <svg viewBox="0 0 84 84" class="h-full w-full" aria-hidden="true">
        <circle cx="42" cy="42" r="${r}" fill="none" stroke="currentColor" stroke-opacity="0.15" stroke-width="8"/>
        <circle cx="42" cy="42" r="${r}" fill="none" stroke="currentColor" stroke-width="8"
                stroke-linecap="round" stroke-dasharray="${dash} ${c}"
                transform="rotate(-90 42 42)"/>
      </svg>
      <span class="absolute inset-0 flex items-center justify-center font-mono text-data font-semibold
                   tabular-nums text-body">${shown}</span>
    </div>
    <div class="min-w-0">
      <div class="flex flex-wrap items-center gap-2">
        <span class="legend-swatch" data-shape="${swatch}" style="--swatch:${color}"></span>
        <span class="min-w-0 break-words font-mono text-data font-medium text-body">${escapeHtml(w.label.toUpperCase())}</span>
        <span class="font-mono text-label text-dim">${labelFor(w.venue)}</span>
      </div>
      <p class="mt-1 font-mono text-data text-dim">
        ${Fmt.usdCompact(w.wallet_notional_24h)} filled of ${Fmt.usdCompact(w.venue_notional_24h)} venue 24h volume</p>
      <p class="meta-line mt-1"><span>${Fmt.number(w.fills_24h ?? 0, 0)} fills</span>${
        w.addresses > 1 ? `<span>${w.addresses} addresses</span>` : ''}</p>
    </div>
  </div>`;
}

async function loadShare({ forceRefresh = false } = {}) {
  try {
    const rows = await Overseer.requestJSON('/api/wallet-share', { forceRefresh });
    // Colour and line style per label, as on the chart lines, so a wallet
    // looks the same everywhere on this page.
    const host = document.getElementById('wshare');
    host.className = rows.length ? 'kpi-grid kpi-grid-2' : '';
    host.innerHTML = rows.length
      ? rows.map(meter).join('')
      : `<div class="summary-card empty-state">
           <p class="empty-state-title">No wallet fills in the last 24h.</p>
           <p class="empty-state-hint">Share appears once a tracked wallet trades.</p></div>`;
    walletState.ready('share');
  } catch (error) {
    walletState.error('Wallet share', loadShare, 'share');
  }
}

// ---- maker / taker: how much of each wallet's flow crossed the spread ------
const MIX_STATUS = {
  taking: { text: 'Taking more', tone: 'warning' },
  making: { text: 'Making more', tone: 'success' },
  steady: { text: 'Steady', tone: null },
  quiet: { text: 'Quiet', tone: null },
};
const SHARE_FORMAT = { type: 'custom', minMove: 1, formatter: v => Fmt.percent(v, 0) };
// Thin margins: the axis is a fixed 0-100%, and wider ones would label 120%.
const mixChart = LightweightCharts.createChart(document.getElementById('mix-chart'), chartOptions({
  rightPriceScale: { scaleMargins: { top: 0.05, bottom: 0.05 } },
}));
const mixReadout = legendReadout(mixChart, document.getElementById('mix-legend'));
let mixHandles = [];

function takenText(market) {
  const sides = [];
  if (market.sold) sides.push(`sold ${Fmt.usdCompact(market.sold)}`);
  if (market.bought) sides.push(`bought ${Fmt.usdCompact(market.bought)}`);
  return sides.join(' · ');
}

function mixCard(w, rule) {
  const style = walletStyle(w.label);
  const status = MIX_STATUS[w.status];
  const recent = w.recent.share_pct;
  const before = w.baseline.share_pct;
  const quiet = w.status === 'quiet'
    ? ` title="Under ${Fmt.usdCompact(rule.min_hour_notional)} or ${rule.min_hour_fills} fills in the last hour"` : '';
  const taken = w.taking.length
    ? w.taking.map(m => `<li class="flex justify-between gap-3"><span class="text-body">${escapeHtml(m.symbol)}</span>
        <span class="text-dim">${takenText(m)}</span></li>`).join('')
    : '<li class="text-faint">Took no liquidity in the last hour.</li>';
  return `
  <div class="kpi flex flex-col gap-2">
    <div class="flex flex-wrap items-center gap-2">
      <span class="legend-swatch" data-shape="${style.lineStyle !== 0 ? 'dash' : 'line'}" style="--swatch:${style.color}"></span>
      <span class="font-mono text-data font-medium text-body">${escapeHtml(w.label.toUpperCase())}</span>
      <span class="font-mono text-label text-dim">${labelFor(w.venue)}</span>
      <span class="badge ml-auto"${status.tone ? ` data-tone="${status.tone}"` : ''}${quiet}>${status.text}</span>
    </div>
    <p class="kpi-value">${Fmt.percent(recent, 0)}<span class="ml-2 text-data text-dim">taker, last hour</span></p>
    <p class="meta-line"><span>${Fmt.percent(before, 0)} the day before</span>${
      recent != null && before != null ? `<span>${Fmt.number(recent - before, 0, { sign: true })} pts</span>` : ''}</p>
    <p class="meta-line"><span>${Fmt.usdCompact(w.recent.notional)} filled</span><span>${Fmt.number(w.recent.fills, 0)} fills</span></p>
    <ul class="space-y-0.5 font-mono text-label">${taken}</ul>
  </div>`;
}

async function loadMix({ forceRefresh = false } = {}) {
  try {
    const data = await Overseer.requestJSON('/api/wallet-maker-taker', { forceRefresh });
    document.getElementById('mix-cards').innerHTML = data.wallets.map(w => mixCard(w, data)).join('');
    mixHandles.forEach(h => mixChart.removeSeries(h));
    mixHandles = [];
    const entries = [];
    data.wallets.forEach(w => {
      const style = walletStyle(w.label);
      // A trailing hour without fills is a gap, not a zero.
      const points = w.series.map(p => (p.share_pct == null ? { time: p.time } : { time: p.time, value: p.share_pct }));
      const rows = points.filter(p => p.value !== undefined);
      if (!rows.length) return;
      const line = mixChart.addLineSeries({
        color: style.color, lineStyle: style.lineStyle, lineWidth: 2, priceFormat: SHARE_FORMAT,
        lastValueVisible: false, priceLineVisible: false,
        autoscaleInfoProvider: () => ({ priceRange: { minValue: 0, maxValue: 100 } }),
      });
      line.setData(points);
      mixHandles.push(line);
      entries.push({ label: `${w.label.toUpperCase()} ${labelFor(w.venue)}`, color: style.color,
                     shape: style.lineStyle !== 0 ? 'dash' : 'line', rows });
    });
    mixReadout.set(entries.map(e => ({
      label: e.label, color: e.color, shape: e.shape,
      text: (time) => {
        const row = time === null ? e.rows[e.rows.length - 1] : rowAt(e.rows, time);
        return row ? Fmt.percent(row.value, 0) : Fmt.DASH;
      },
    })));
    mixChart.timeScale().fitContent();
    walletState.ready('mix');
  } catch (error) {
    walletState.error('Maker / taker', loadMix, 'mix');
  }
}

for (const id of ['wsym', 'whours']) {
  walletFilters.restoreSelect(document.getElementById(id));
}
document.getElementById('wsym').addEventListener('change', event => {
  walletFilters.set('wsym', event.target.value);
  loadWallets();
});
document.getElementById('whours').addEventListener('change', event => {
  walletFilters.set('whours', event.target.value);
  loadWallets();
});
Overseer.poll(loadWallets, 120);
Overseer.poll(loadShare, 120);
Overseer.poll(loadMix, 120);
})();
