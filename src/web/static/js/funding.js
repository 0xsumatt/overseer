/* Funding rates page: markets table/stack, market pulse and history chart. */
(() => {
'use strict';
const escapeHtml = Fmt.escape;

// ---- venue links --------------------------------------------------------------
// Cells and cards open the market directly. Referral attribution happens at
// sign-up, so a venue's column header links to its sign-up link from
// REFERRALS (symbols.toml [referrals], set by the page only for visitors who
// may see them; empty otherwise).

const TRADE_URLS = {
  binance:     s => `https://www.binance.com/en/futures/${s.replace('/','')}`,
  bybit:       s => `https://www.bybit.com/trade/usdt/${s.replace('/','')}`,
  hyperliquid: s => `https://app.hyperliquid.xyz/trade/${s}`,
  lighter:     s => `https://app.lighter.xyz/trade/${s}`,
  extended:    s => `https://app.extended.exchange/trade/${s}`,
  rise:        s => `https://www.rise.trade/en/trade/${s.split('/')[0]}`,  // base asset only, not the full pair
  bullet:      s => `https://app.bullet.xyz/trade/${s}`,
  bulk:        s => `https://app.bulk.trade/trade/${s}`,
  qfex:        s => `https://www.qfex.com/trade/${s}`,
  phoenix:     s => `https://www.phoenix.trade/markets/${s}`,
  backpack:    s => `https://backpack.exchange/trade/${s.replace('_USDC_', '_USD_')}`,
};
const tradeUrl = ({ exchange, symbol }) => TRADE_URLS[exchange]?.(symbol);
// Attributes of a link to a row's market; none for a venue without one above.
function tradeLink(row) {
  const url = tradeUrl(row);
  return url ? `href="${escapeHtml(url)}" target="_blank" rel="noopener"` : '';
}

const tip = document.getElementById('tip');

function rateFreshness(v) {
  const minutes = Math.max(0, (Date.now() - Date.parse(v.rate_ts)) / 60_000);
  const current = v.rate_kind === 'current';
  const stale = minutes > (current ? 15 : Math.max(75, v.interval_hours * 60 + 15));
  const age = minutes < 1 ? 'now'
    : minutes < 60 ? `${Math.floor(minutes)}m`
    : minutes < 1440 ? `${Math.floor(minutes / 60)}h`
    : `${Math.floor(minutes / 1440)}d`;
  const label = `${stale ? 'stale' : current ? 'live' : 'settled'} · ${age}`;
  return { label, visibleLabel: stale || !current ? label : '', stale };
}

// Compact cells drop one decimal; the hover tip keeps full precision.
function displayedRate(v, compact = false) {
  if (rateMode === 'period') {
    const value = v.rate * 100;
    const digits = (Math.abs(value) < 0.1 ? 4 : 3) - (compact ? 1 : 0);
    return { value: Fmt.signedPercent(value, digits), interval: `${v.interval_hours}h` };
  }
  const digits = compact ? (Math.abs(v.apr_pct) >= 1000 ? 0 : 1) : 2;
  return { value: Fmt.signedPercent(v.apr_pct, digits), interval: '' };
}

// Shading always follows APR, whichever rate representation is displayed,
// so intensity stays comparable across venues.
function rateTint(v, rank) {
  const heat = Math.min(Math.abs(v.apr_pct) / 40, 1).toFixed(2);
  const sign = v.apr_pct > 0 ? 'pos' : v.apr_pct < 0 ? 'neg' : 'flat';
  return `data-sign="${sign}"${rank ? ` data-rank="${rank}"` : ''} style="--heat:${heat}"`;
}

// Names the row a rate cell or strip dot stands for, for its hover card.
const tipKey = v => `${v.exchange} ${v.symbol}`;
const tipAttr = v => `data-tip="${escapeHtml(tipKey(v))}"`;

function rateLink(v, { compact = false, venue = false } = {}) {
  const cls = v.apr_pct > 0 ? 'text-gain' : v.apr_pct < 0 ? 'text-loss' : 'text-dim';
  const shown = displayedRate(v, compact);
  const freshness = rateFreshness(v);
  const metadata = [shown.interval, freshness.visibleLabel].filter(Boolean).join(' · ');
  return `<a ${tradeLink(v)}
       class="rate-link ${cls}"
       ${tipAttr(v)}>
      ${venue ? `<span class="rate-venue" title="${escapeHtml(v.venue_label)}">${escapeHtml(v.venue_label)}</span>` : ''}
      <span class="rate-value">${shown.value}</span>
      ${metadata ? `<span class="rate-meta ${freshness.stale ? 'text-warn' : 'text-dim'}">${escapeHtml(metadata)}</span>` : ''}
    </a>`;
}

function cell(v, rank, compact) {
  if (!v) return '<td class="num text-faint">—</td>';
  return `<td class="num rate-cell" ${rateTint(v, rank)}>${rateLink(v, { compact })}</td>`;
}

const STAR_PATH = 'm12 17.75l-6.172 3.245l1.179-6.873l-5-4.867l6.9-1l3.086-6.253l3.086 6.253l6.9 1l-5 4.867l1.179 6.873z';
const starIcon = filled => `<svg class="h-4 w-4" viewBox="0 0 24 24" aria-hidden="true"><path ${filled
  ? 'fill="currentColor"'
  : 'fill="none" stroke="currentColor" stroke-linecap="round" stroke-linejoin="round" stroke-width="2"'
} d="${STAR_PATH}"/></svg>`;

// Ticker only, so nothing truncates; the full name is the title and is read
// out to screen readers.
function coinName(coin, [{ asset_label: label }]) {
  const named = label !== coin;
  return `<span class="font-semibold text-body"${named ? ` title="${escapeHtml(label)}"` : ''}>${escapeHtml(coin)}</span>${named
    ? `<span class="sr-only"> ${escapeHtml(label)}</span>` : ''}`;
}

// A stock's dividend is paid through funding, by whoever is short, so its rates
// around one are no profit. Without a date it is a guess, from what longs were paid.
function dividendOf([{ dividend }]) {
  if (!dividend) return null;
  if (!dividend.ex_date) {
    return { tag: 'dividend?', note: 'Longs were paid 0.4% or more in a day, as before a dividend. Check for one: whoever is short pays it.' };
  }
  const day = Fmt.date(`${dividend.ex_date}T00:00:00Z`).replace(/ \d{4}$/, '');     // days away: no year needed
  return { tag: `dividend ${day}`, note: `The dividend of ${day} is paid through funding, by whoever is short.` };
}
function dividendTag(rows) {
  const dividend = dividendOf(rows);
  return dividend ? `<span class="coin-dividend" title="${escapeHtml(dividend.note)}">${dividend.tag}</span>` : '';
}

function watchButton(coin, [{ asset_label: label }]) {
  const watched = watchedAssets.has(coin);
  const action = `${watched ? 'Remove' : 'Add'} ${label} ${watched ? 'from' : 'to'} watchlist`;
  return `<button type="button" class="watch-btn" data-watch="${escapeHtml(coin)}" aria-pressed="${watched}"
    aria-label="${escapeHtml(action)}" title="${escapeHtml(action)}">${starIcon(watched)}</button>`;
}

// Marks the strongest and weakest venue for an asset, when they differ.
function rankingFor(rows) {
  const aprs = rows.map(row => row.apr_pct);
  const best = Math.max(...aprs);
  const worst = Math.min(...aprs);
  return row => {
    if (!row || rows.length < 2 || best === worst) return null;
    return row.apr_pct === best ? 'best' : row.apr_pct === worst ? 'worst' : null;
  };
}

function marketTableHead(venues) {
  return '<th scope="col" class="coin-col">Asset</th>' + venues.map(venue => {
    const referral = REFERRALS[venue.exchange];
    // Long names may break after "hip3:", never inside a word.
    const label = escapeHtml(venue.label).replace(':', ':<wbr>');
    return `<th scope="col" class="num venue-col">${
      referral
        ? `<a href="${escapeHtml(referral)}" target="_blank" rel="sponsored noopener"
              class="underline decoration-faint decoration-dotted hover:text-body">${label}</a>`
        : label}</th>`;
  }).join('');
}

function marketTableBody({ coins, venues }, compact) {
  return coins.map(([coin, rows]) => {
    const byVenue = Object.fromEntries(rows.map(row => [row.venue_key, row]));
    const rank = rankingFor(rows);
    return `<tr>
      <td class="coin-col"><div class="coin-cell">
        <div class="min-w-0 flex-1">${coinName(coin, rows)}${dividendTag(rows)}</div>${watchButton(coin, rows)}
      </div></td>
      ${venues.map(venue => cell(byVenue[venue.key], rank(byVenue[venue.key]), compact)).join('')}
    </tr>`;
  }).join('');
}

// ---- summary rows: one per asset, the same width for any number of venues --
// Every venue is a dot on one APR scale, so agreement and outliers show at a
// glance; the highest and lowest venue are named, and a row expands to list
// every venue. Dots sit by APR whichever rate mode is shown, as tints do.
const STRIP_MIN = -20;
const STRIP_MAX = 60;
const STRIP_TICKS = [['−20%', -20], ['0', 0], ['+20', 20], ['+40', 40], ['+60% APR', 60]];
const stripLeft = apr =>
  (Math.min(Math.max(apr, STRIP_MIN), STRIP_MAX) - STRIP_MIN) / (STRIP_MAX - STRIP_MIN) * 100;
const expandedAssets = new Set();   // open rows stay open across refreshes

function rateStrip(coin, rows, rank) {
  const aprs = rows.map(row => row.apr_pct);
  const low = Math.min(...aprs);
  const high = Math.max(...aprs);
  // The highest and lowest are drawn last, on top of any cluster.
  const dots = [...rows].sort((a, b) => Boolean(rank(a)) - Boolean(rank(b))).map(row => {
    const off = row.apr_pct > STRIP_MAX ? 'high' : row.apr_pct < STRIP_MIN ? 'low' : '';
    const rowRank = rank(row);
    return `<a class="rate-dot" tabindex="-1" ${tradeLink(row)}
      style="left:${stripLeft(row.apr_pct).toFixed(2)}%;--swatch:${colorFor(row.venue_key)}"
      ${rowRank ? `data-rank="${rowRank}"` : ''}${off ? ` data-off="${off}"` : ''} ${tipAttr(row)}></a>`;
  }).join('');
  const range = rows.length > 1
    ? `<span class="rate-strip-range" style="left:${stripLeft(low).toFixed(2)}%;width:${
      (stripLeft(high) - stripLeft(low)).toFixed(2)}%"></span>`
    : '';
  const label = rows.length > 1
    ? `${rows.length} venues from ${Fmt.signedPercent(low, 1)} to ${Fmt.signedPercent(high, 1)} APR`
    : `${rows[0].venue_label} ${Fmt.signedPercent(low, 1)} APR`;
  return `<div class="rate-strip" role="img" aria-label="${escapeHtml(`${coin}: ${label}`)}">
    <span class="rate-strip-zero" style="left:${stripLeft(0).toFixed(2)}%"></span>${range}${dots}</div>`;
}

function summaryPair(row, rank, label) {
  const name = `<span class="funding-summary-label">${label}</span>`;
  return row
    ? `<div class="funding-summary-pair rate-cell" ${rateTint(row, rank(row))}>${name}${rateLink(row, { compact: true, venue: true })}</div>`
    : `<div class="funding-summary-pair">${name}<span class="funding-summary-empty">—</span></div>`;
}

function summaryRow(coin, rows) {
  const rank = rankingFor(rows);
  const ordered = [...rows].sort((a, b) => b.apr_pct - a.apr_pct);
  const high = ordered[0];
  const low = ordered.length > 1 ? ordered[ordered.length - 1] : null;
  const open = expandedAssets.has(coin);
  const detail = `fx-${coin.replace(/[^\w-]/g, '_')}`;
  return `<article class="funding-summary-row" role="listitem">
    <div class="funding-summary-main">
      <div class="funding-summary-coin">
        <button type="button" class="funding-expand" data-expand="${escapeHtml(coin)}" aria-expanded="${open}"
                aria-controls="${detail}" title="Every venue for ${escapeHtml(coin)}">
          <svg class="funding-expand-icon" viewBox="0 0 16 16" aria-hidden="true"><path d="m6 4 4 4-4 4"
            fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/></svg>
          <span class="min-w-0 truncate">${coinName(coin, rows)}${dividendTag(rows)}</span>
        </button>${watchButton(coin, rows)}
      </div>
      ${rateStrip(coin, rows, rank)}
      ${summaryPair(high, rank, 'Short at')}
      ${summaryPair(low, rank, 'Long at')}
      <div class="funding-summary-spread"><span class="funding-summary-label">Spread</span>${
        low ? Fmt.percent(high.apr_pct - low.apr_pct, 1) : '—'}</div>
    </div>
    <div id="${detail}" class="funding-summary-detail"${open ? '' : ' hidden'}>${ordered
      .map(row => `<div class="rate-cell" ${rateTint(row, rank(row))}>${rateLink(row, { venue: true })}</div>`)
      .join('')}</div>
  </article>`;
}

function marketSummary({ coins }) {
  const ticks = STRIP_TICKS.map(([text, apr]) => `<span style="left:${stripLeft(apr)}%">${text}</span>`).join('');
  return `<div class="funding-summary-head" aria-hidden="true">
      <span>Asset</span><span class="rate-strip-scale">${ticks}</span>
      <span>Short at</span><span>Long at</span><span class="text-right">Spread</span>
    </div>` + coins.map(([coin, rows]) => summaryRow(coin, rows)).join('');
}

// Read before fundingUrl so the prompt's `args` never joins the mirrored URL
// or switches the page into URL-state mode.
const fundingArgs = Overseer.commandArgs();
const storedFundingFilters = Overseer.filterState('funding');
const fundingUrl = new URLSearchParams(window.location.search);
const fundingFilterKeys = new Set([
  'search', 'view', 'family', 'assetClass', 'asset', 'hhours', 'hbucket',
  'smoothing', 'venues', 'rate', 'compare', 'layout', 'traded',
]);
const hasFundingUrlState = [...fundingUrl.keys()].some(key => fundingFilterKeys.has(key));
// The address bar's filters win over the saved ones; a change goes to both.
const fundingFilters = Object.freeze({
  ...storedFundingFilters,
  get(name) {
    return hasFundingUrlState ? fundingUrl.get(name) : storedFundingFilters.get(name);
  },
  set(name, value) {
    storedFundingFilters.set(name, value);
    if (value == null || value === '') fundingUrl.delete(name);
    else fundingUrl.set(name, String(value));
    const query = fundingUrl.toString();
    window.history.replaceState(null, '',
      `${window.location.pathname}${query ? `?${query}` : ''}${window.location.hash}`);
  },
});
// Go-to prompt arguments (`funding btc`, `funding binance risex`), saved as
// if chosen here: the table searched for the first asset; the Markets
// venue comparison set to the named venues.
if (fundingArgs) {
  const [asset, ...extra] = fundingArgs.assets;
  if (asset) {
    fundingFilters.set('view', 'table');
    fundingFilters.set('search', asset);
  }
  for (const a of extra) fundingArgs.skip(`Funding searches one asset; ${a} was left out.`);
  if (fundingArgs.venues.length) fundingFilters.setList('compare', fundingArgs.venues);
}
document.getElementById('ffilter').value = fundingFilters.get('search') || '';
let activeView = fundingFilters.get('view') === 'history' ? 'history' : 'table';
// The asset types ticked in the Assets menu. None shows all, as every one does.
// Links from before several could be ticked can name a family instead.
const ASSET_TYPES = ['crypto', 'commodity', 'index', 'equity', 'fx'];
const savedTypes = fundingFilters.get('assetClass')?.split(',')
  ?? { crypto: ['crypto'], traditional: ASSET_TYPES.slice(1) }[fundingFilters.get('family')] ?? [];
const tickedTypes = new Set(ASSET_TYPES.filter(type => savedTypes.includes(type)));
// Which to show, in the menu's order; empty for all of them.
const shownTypes = () => (tickedTypes.size === ASSET_TYPES.length ? []
  : ASSET_TYPES.filter(type => tickedTypes.has(type)));
let watchedAssets = new Set(storedFundingFilters.getList('watchlist'));
let watchlistOnly = storedFundingFilters.get('watchlistOnly') === 'true';
let rateMode = fundingFilters.get('rate') === 'period' ? 'period' : 'apr';
// Markets venue selection (venue keys); empty shows every venue. Distinct
// from `venues`, the history legend's hidden set.
let comparedVenues = new Set(fundingFilters.getList('compare'));
let lastFundingData = null;   // reused by the history tab's asset selector
const fundingState = Overseer.pageState();
let historyRequest = 0;
let historyLoadKey = null;

function fundingAssetForAlias(data, candidate) {
  if (Object.prototype.hasOwnProperty.call(data, candidate)) return candidate;
  return Object.entries(data).find(([, rows]) =>
    rows.some(row => row.symbol === candidate))?.[0] || candidate;
}

function reconcileWatchedAssetAliases(data) {
  const normalised = new Set(
    [...watchedAssets].map(asset => fundingAssetForAlias(data, asset)));
  const changed = normalised.size !== watchedAssets.size
    || [...normalised].some(asset => !watchedAssets.has(asset));
  if (!changed) return;
  watchedAssets = normalised;
  storedFundingFilters.setList('watchlist', watchedAssets);
}

// A dropdown of options, to choose one (menuitemradio) or tick several
// (menuitemcheckbox): opens on the first selected one, moves with the arrow
// keys, Home and End, and closes on choosing one, Escape, or focus or a press
// elsewhere. isSelected answers 'mixed' for an option only partly ticked.
// Returns a function that marks the selected options.
function optionMenu(control, isSelected, choose) {
  const trigger = control.querySelector('[aria-haspopup="menu"]');
  const menu = control.querySelector('[role="menu"]');
  const options = [...menu.querySelectorAll('[role^="menuitem"]')];
  const isOpen = () => trigger.getAttribute('aria-expanded') === 'true';
  function open() {
    menu.classList.remove('hidden');
    trigger.setAttribute('aria-expanded', 'true');
    const selected = options.find(isSelected);
    requestAnimationFrame(() => selected.focus());
  }
  function close(restoreFocus = false) {
    menu.classList.add('hidden');
    trigger.setAttribute('aria-expanded', 'false');
    if (restoreFocus) trigger.focus();
  }
  trigger.addEventListener('click', () => {
    if (isOpen()) close();
    else open();
  });
  menu.addEventListener('click', event => {
    const option = event.target.closest('[role^="menuitem"]');
    if (!option) return;
    if (option.getAttribute('role') === 'menuitemradio') close(true);
    choose(option);
  });
  control.addEventListener('keydown', event => {
    const index = options.indexOf(event.target);   // -1 on the trigger
    const to = { ArrowUp: index - 1, ArrowDown: index + 1, Home: 0, End: -1 }[event.key];
    if (event.key === 'Escape' && isOpen()) close(true);
    else if (index >= 0 && to !== undefined) options.at(to % options.length).focus();
    else if (index < 0 && ['ArrowDown', 'ArrowUp'].includes(event.key)) open();
    else return;
    event.preventDefault();
  });
  control.addEventListener('focusout', () => {
    requestAnimationFrame(() => {
      if (!control.contains(document.activeElement)) close();
    });
  });
  document.addEventListener('pointerdown', event => {
    if (!control.contains(event.target)) close();
  });
  return () => options.forEach(option =>
    option.setAttribute('aria-checked', String(isSelected(option))));
}

// ---- asset types -----------------------------------------------------------
// Each option of the menu stands for the types it lists: one, the three
// traditional ones, or none for "All assets".
const typeOptions = [...document.querySelectorAll('[data-types]')];
const typesOf = option => option.dataset.types.split(' ').filter(Boolean);
const optionName = option => option.firstElementChild.textContent;
let typeCounts = {};
const countOf = types => (types.length ? types : ASSET_TYPES)
  .reduce((count, type) => count + (typeCounts[type] ?? 0), 0);

function isTicked(option) {
  const types = typesOf(option);
  if (!types.length) return !shownTypes().length;
  const ticked = types.filter(type => tickedTypes.has(type)).length;
  return ticked === types.length || (ticked > 0 && 'mixed');
}

const markAssetTypes = optionMenu(document.getElementById('asset-scope-control'), isTicked, option => {
  const types = typesOf(option);
  const wasTicked = isTicked(option) === true;
  if (!types.length) tickedTypes.clear();
  for (const type of types) wasTicked ? tickedTypes.delete(type) : tickedTypes.add(type);
  fundingFilters.set('family', null);
  fundingFilters.set('assetClass', shownTypes().join(',') || null);
  lastHistory = null;
  syncAssetTypes();
  refilter();
});

function syncAssetTypes() {
  markAssetTypes();
  const shown = shownTypes();
  const hidden = ASSET_TYPES.filter(type => !shown.includes(type));
  const optionFor = types => typeOptions.find(option => option.dataset.types === types.join(' '));
  const names = types => types.map(type => optionName(optionFor([type]))).join(', ');
  const label = optionFor(shown) ? optionName(optionFor(shown))
    : hidden.length === 1 ? `All but ${names(hidden).toLowerCase()}` : names(shown);
  document.getElementById('asset-scope-value').textContent = `${label} · ${countOf(shown)}`;
}

function fundingEntries(data) {
  const q = document.getElementById('ffilter').value.trim().toUpperCase();
  const types = shownTypes();
  return Object.entries(data).filter(([asset, [row]]) =>
    (!watchlistOnly || watchedAssets.has(asset)) && (!types.length || types.includes(row.asset_class))
      && (asset.toUpperCase().includes(q) || row.asset_label.toUpperCase().includes(q)));
}

function renderAssetFilters(data) {
  const entries = Object.entries(data);
  typeCounts = Object.fromEntries(ASSET_TYPES.map(type =>
    [type, entries.filter(([, [row]]) => row.asset_class === type).length]));
  for (const option of typeOptions) option.lastElementChild.textContent = countOf(typesOf(option));
  syncAssetTypes();
  document.getElementById('watchlist-count').textContent =
    entries.filter(([asset]) => watchedAssets.has(asset)).length;
  document.getElementById('watchlist-filter').setAttribute('aria-pressed', String(watchlistOnly));
}

// ---- markets venue selector -------------------------------------------------
// Click shows one venue; Ctrl/⌘-click adds or removes one. The selection
// narrows every asset's rows before anything else is computed, so spreads,
// ranking, sort order, highlights and counts compare only the chosen venues.
const venueCompareField = document.getElementById('venue-compare-field');
const venueCompareHost = document.getElementById('venue-compare');

function venuesIn(entries) {
  const rowOf = Object.fromEntries(entries.flatMap(([, rows]) => rows.map(row => [row.venue_key, row])));
  return sortVenues(Object.keys(rowOf))
    .map(key => ({ key, label: rowOf[key].venue_label, exchange: rowOf[key].exchange }));
}

// Selected venues still present in the data; a venue that drops out is
// ignored rather than forgotten, so it returns if it reports again.
function activeComparedVenues(venues) {
  return new Set(venues.map(venue => venue.key).filter(key => comparedVenues.has(key)));
}

// What to compare: the chosen venues, where the asset trades at least the chosen
// volume, as a rate nobody trades at can be anything. One venue lists its assets;
// otherwise an asset needs two, for a spread, unless any volume will do.
const tradedSelect = document.getElementById('ftraded');
function comparable(data, selected) {
  const least = Number(tradedSelect.value);
  const fewest = selected.size === 1 || !(least || selected.size) ? 1 : 2;
  return Object.fromEntries(Object.entries(data)
    .map(([asset, rows]) => [asset, rows.filter(row =>
      (!selected.size || selected.has(row.venue_key)) && (row.volume_24h ?? 0) >= least)])
    .filter(([, rows]) => rows.length >= fewest));
}

function renderVenueCompare(venues, selected) {
  const focused = venueCompareHost.contains(document.activeElement)
    ? document.activeElement.dataset.compare : null;
  const hint = 'Ctrl-click (⌘-click) to compare several';
  venueCompareField.classList.toggle('hidden', venues.length < 2);
  venueCompareHost.toggleAttribute('data-selecting', selected.size > 0);
  venueCompareHost.innerHTML = `<button type="button" class="chip" data-compare=""
      aria-pressed="${!selected.size}" title="Show every venue">All</button>` + venues.map(venue => `
    <button type="button" class="chip" data-compare="${escapeHtml(venue.key)}" aria-pressed="${selected.has(venue.key)}"
            style="--swatch:${colorFor(venue.key)}" title="${hint}"><span class="chip-swatch"></span>${escapeHtml(venue.label)}</button>`
  ).join('');
  if (focused !== null) {
    [...venueCompareHost.querySelectorAll('[data-compare]')]
      .find(button => button.dataset.compare === focused)?.focus({ preventScroll: true });
  }
}

function chooseVenue(key, additive) {
  const venues = venuesIn(Object.entries(lastFundingData || {}));
  const selected = activeComparedVenues(venues);
  if (!key) selected.clear();
  else if (additive) selected.has(key) ? selected.delete(key) : selected.add(key);
  else if (selected.size === 1 && selected.has(key)) selected.clear();
  else {
    selected.clear();
    selected.add(key);
  }
  comparedVenues = selected;
  fundingFilters.set('compare', selected.size ? JSON.stringify([...selected]) : null);
  refilter();
}

venueCompareHost.addEventListener('click', event => {
  const button = event.target.closest('[data-compare]');
  if (button) chooseVenue(button.dataset.compare, event.ctrlKey || event.metaKey);
});
// On macOS, Ctrl-click opens the context menu instead of clicking.
venueCompareHost.addEventListener('contextmenu', event => {
  const button = event.target.closest('[data-compare]');
  if (!button || !event.ctrlKey) return;
  event.preventDefault();
  chooseVenue(button.dataset.compare, true);
});

// ---- markets: never scrolls sideways; height fitted to the screen -----------
const marketsCard = document.getElementById('fcard');
const marketsScroll = document.getElementById('fmarkets');
const marketsTable = document.getElementById('ftable');
const marketsSummary = document.getElementById('fsummary');
const marketsEmpty = document.getElementById('fempty');
let marketsModel = null;   // { coins, venues, hasFunding, comparing } from the latest load
let marketsWidth = 0;      // scroller width the current layout was chosen for

function marketsEmptyCopy() {
  if (!marketsModel.hasFunding) return 'No funding rates yet. Settlements usually arrive within the hour.';
  if (marketsModel.comparing) {
    return 'No assets match these venues and filters. Choose other venues, a lower volume or All.';
  }
  return watchlistOnly && watchedAssets.size === 0
    ? 'Your watchlist is empty. Use the star beside an asset to add it.'
    : 'No assets match these filters. Clear the search, tick other asset types or choose a lower volume.';
}

// Columns: a column per (chosen) venue, to read rates across venues at a
// glance. Summary: one row per asset with every venue on one scale, the same
// width for any number of venues. Columns that cannot fit even when compact
// become summary rows, so the table never scrolls sideways. Measured rather
// than estimated, so it holds for any number of venues and label length.
let marketsLayout = fundingFilters.get('layout') === 'summary' ? 'summary' : 'columns';
const layoutButtons = [...document.querySelectorAll('[data-layout]')];
const layoutNote = document.getElementById('layout-note');

function syncLayoutButtons() {
  layoutButtons.forEach(button =>
    button.setAttribute('aria-pressed', String(button.dataset.layout === marketsLayout)));
}
layoutButtons.forEach(button => button.addEventListener('click', () => {
  marketsLayout = button.dataset.layout;
  fundingFilters.set('layout', marketsLayout === 'columns' ? null : marketsLayout);
  syncLayoutButtons();
  renderMarkets();
}));
syncLayoutButtons();

function renderMarkets() {
  if (!marketsModel) return;
  marketsWidth = marketsScroll.clientWidth;
  const { coins, venues } = marketsModel;
  marketsEmpty.hidden = coins.length > 0;
  layoutNote.hidden = true;
  if (!coins.length) {
    marketsTable.hidden = true;
    marketsSummary.hidden = true;
    marketsEmpty.textContent = marketsEmptyCopy();
    fitMarketsHeight();
    return;
  }
  const body = document.getElementById('fbody');
  let fits = false;
  if (marketsLayout === 'columns') {
    document.getElementById('fhead').innerHTML = marketTableHead(venues);
    marketsTable.hidden = false;
    marketsSummary.hidden = true;
    // A few rows first: where they do not fit, the rest need not be drawn to know.
    const fitsAt = density => {
      marketsTable.dataset.density = density;
      return [coins.slice(0, 8), coins].every(some => {
        body.innerHTML = marketTableBody({ coins: some, venues }, density === 'compact');
        // A hidden tab measures zero; the layout is chosen again once it is shown.
        return !marketsWidth || marketsTable.offsetWidth <= marketsScroll.clientWidth;
      });
    };
    fits = ['comfortable', 'compact'].some(fitsAt);
  }
  if (fits) {
    marketsSummary.replaceChildren();
  } else {
    layoutNote.hidden = marketsLayout !== 'columns';
    marketsTable.hidden = true;
    body.replaceChildren();
    marketsSummary.innerHTML = marketSummary(marketsModel);
    marketsSummary.hidden = false;
  }
  fitMarketsHeight();
}

const MARKETS_GAP = 16;            // px kept between the card and the fold
const MARKETS_MIN_ROWS = 8;        // rows the card always has room for

// Room for the card's header, the column head and MARKETS_MIN_ROWS rows of
// whichever layout shows, measured so touch-sized rows get the same count.
function marketsMinHeight() {
  const chrome = marketsCard.offsetHeight - marketsScroll.clientHeight;
  const tableRow = marketsTable.hidden ? null : marketsTable.querySelector('tbody tr');
  if (tableRow) return chrome + marketsTable.tHead.offsetHeight + MARKETS_MIN_ROWS * tableRow.offsetHeight;
  const head = marketsSummary.querySelector('.funding-summary-head');
  const row = marketsSummary.querySelector('.funding-summary-main');
  return chrome + (head?.offsetHeight ?? 0) + MARKETS_MIN_ROWS * (row?.offsetHeight ?? 0);
}

// The card ends just above the fold when that leaves room for at least
// MARKETS_MIN_ROWS rows, so the page need not scroll before the rows do; on
// shorter screens it keeps that minimum and runs past the fold. Never taller
// than the screen. Document-relative, so it ignores the scroll position.
function fitMarketsHeight() {
  if (!marketsCard.offsetParent) return;
  const top = marketsCard.getBoundingClientRect().top + window.scrollY;
  const remaining = window.innerHeight - top - MARKETS_GAP;
  const screen = window.innerHeight - 2 * MARKETS_GAP;
  const height = Math.max(remaining, Math.min(screen, marketsMinHeight()));
  marketsCard.style.setProperty('--markets-max', `${Math.floor(height)}px`);
  updateMarketsFade();
}

// Fades the last visible row while more rows remain below.
const updateMarketsFade = Overseer.scrollFade(marketsScroll);

let marketsFrame = 0;
let marketsRelayout = false;
function scheduleMarkets(relayout = false) {
  marketsRelayout ||= relayout;
  if (marketsFrame) return;
  marketsFrame = requestAnimationFrame(() => {
    marketsFrame = 0;
    const relayoutNow = marketsRelayout;
    marketsRelayout = false;
    if (relayoutNow) renderMarkets();
    else fitMarketsHeight();
  });
}
// Width decides the layout; anything that moves the card refits its height.
new ResizeObserver(() => scheduleMarkets(marketsScroll.clientWidth !== marketsWidth)).observe(marketsScroll);
new ResizeObserver(() => scheduleMarkets()).observe(document.body);
window.addEventListener('resize', () => scheduleMarkets());
document.fonts?.ready.then(() => scheduleMarkets(true));

// Rates are fetched only here: on open, every five minutes and on retry.
// Filters, search and the rate mode re-render the rows already loaded instead
// of asking the server again.
async function load({ refresh = null } = {}) {
  fundingState.loading('Loading current funding rates');
  try {
    const data = await Overseer.requestJSON('/api/funding-markets', { refresh });
    reconcileWatchedAssetAliases(data);
    lastFundingData = data;
    populateCoinSelector(data);
    if (activeView === 'history' && (lastHistory === null || refresh)) {
      await loadHistory({ refresh });
    }
    renderFunding(data);
    if (Object.keys(data).length) fundingState.ready();
    else fundingState.empty('No funding rates yet. Settlements usually arrive within the hour.');
  } catch {
    fundingState.error('Funding rates', load);
  }
}

// Filters change which loaded rows show, not the rates: re-render, fetching
// only when nothing has loaded yet.
function refilter() {
  if (!lastFundingData) {
    load();
    return;
  }
  populateCoinSelector(lastFundingData);
  if (activeView === 'history' && lastHistory === null) loadHistory();
  renderFunding(lastFundingData);
}

// One venue's assets have no spread, so they sort by APR size alone.
function tableHelpText(singleVenue) {
  if (rateMode !== 'apr') return "Each venue's own interval · sorted by APR";
  return singleVenue ? 'Sorted by largest APR, either sign' : 'Sorted by widest APR spread';
}

function renderFunding(data) {
  // dislocation-first: sort by max-min APR spread so memecoin/new-listing
  // outliers surface at the top of a wide-universe table
  const spread = rows => {
    const a = rows.map(r => r.apr_pct);
    return a.length > 1 ? Math.max(...a) - Math.min(...a) : Math.abs(a[0]);
  };
  const allVenues = venuesIn(Object.entries(data));
  const selected = activeComparedVenues(allVenues);
  renderVenueCompare(allVenues, selected);
  document.getElementById('table-help').textContent = tableHelpText(selected.size === 1);
  const scoped = comparable(data, selected);
  renderAssetFilters(scoped);
  const coins = fundingEntries(scoped)
    .sort(([, ra], [, rb]) => spread(rb) - spread(ra));
  document.getElementById('market-count').textContent = coins.length;
  const venues = venuesIn(coins);
  marketsModel = {
    coins, venues, hasFunding: Object.keys(data).length > 0, comparing: selected.size > 0,
  };
  renderMarkets();
  if (!coins.length) {
    document.getElementById('highlights').innerHTML = '';
    document.getElementById('market-pulse').hidden = true;
    return;
  }
  // ---- market pulse: superlatives across the filtered universe -----------
  const flat = coins.flatMap(([coin, rows]) => rows.map(r => ({coin, ...r})));
  // The first asset on two venues or more has the widest spread.
  const [widestCoin, widest] = coins.find(([, rows]) => rows.length > 1) ?? [];
  const hi = widest?.reduce((a, b) => (a.apr_pct > b.apr_pct ? a : b));
  const lo = widest?.reduce((a, b) => (a.apr_pct < b.apr_pct ? a : b));
  const richest = flat.reduce((a, b) => (b.apr_pct > a.apr_pct ? b : a));
  const mostNeg = flat.reduce((a, b) => (b.apr_pct < a.apr_pct ? b : a));
  const mostLiq = flat.filter(r => r.oi_notional)
    .reduce((a,b) => (b.oi_notional > (a?.oi_notional ?? -1) ? b : a), null);
  // href2: a second venue tab opened by JS in the same click — browsers
  // allow one window.open() per gesture alongside the anchor navigation,
  // so both legs of a spread open without tripping the popup blocker.
  const card = (label, big, cls, sub, row, href2) => `
    <a ${tradeLink(row)}
       ${href2 ? `data-href2="${escapeHtml(href2)}" title="Opens both venues"` : ''}
       class="kpi block transition-colors hover:bg-panel2/40">
      <p class="kpi-label">${label}</p>
      <p class="kpi-value ${cls}">${big}</p>
      <p class="kpi-meta">${escapeHtml(sub)}</p></a>`;
  const about = row => [row.coin, row.venue_label, dividendOf([row])?.tag].filter(Boolean).join(' · ');
  const aprCard = (label, row) => card(label, Fmt.signedPercent(row.apr_pct),
    row.apr_pct > 0 ? 'text-gain' : row.apr_pct < 0 ? 'text-loss' : 'text-body', about(row), row);
  document.getElementById('market-pulse').hidden = false;
  document.getElementById('highlights').innerHTML = [
    widest && card('Largest APR spread', Fmt.percent(hi.apr_pct - lo.apr_pct), 'text-body',
      about({ ...hi, coin: widestCoin, venue_label: `${hi.venue_label} vs ${lo.venue_label}` }), hi, tradeUrl(lo)),
    aprCard('Highest APR', richest),
    aprCard('Lowest APR', mostNeg),
    mostLiq && card('Most liquid', Fmt.usdCompact(mostLiq.oi_notional), 'text-body',
      `${mostLiq.coin} · ${mostLiq.venue_label} open interest`, mostLiq),
  ].filter(Boolean).join('');
}

const fundingUsd = value => Fmt.usd(value, value > 0 && value < 0.01 ? 4 : 2);
function positionFundingTip(left, top) {
  const edge = 16;
  tip.style.left = Math.max(edge, Math.min(left, window.innerWidth - tip.offsetWidth - edge)) + 'px';
  tip.style.top = Math.max(edge, Math.min(top, window.innerHeight - tip.offsetHeight - edge)) + 'px';
}
function showFundingTip(el) {
  const v = marketsModel.coins.flatMap(([, rows]) => rows).find(row => tipKey(row) === el.dataset.tip);
  const current = v.rate_kind === 'current';
  const rateTone = v.rate > 0 ? 'text-gain' : v.rate < 0 ? 'text-loss' : 'text-dim';
  const hourly = Math.abs(v.rate) * 1000 / v.interval_hours;
  const direction = v.rate > 0 ? 'long pays · short earns'
    : v.rate < 0 ? 'long earns · short pays'
    : 'no payment';
  const freshness = rateFreshness(v);
  const price = fixedFormatter([v.index_price, v.mark_price]);
  tip.innerHTML = `
    <div class="mb-2 flex items-baseline justify-between">
      <span class="font-semibold text-body">${escapeHtml(v.venue_label)}</span>
      <span class="text-dim">${escapeHtml(v.symbol)}</span></div>
    <div class="grid grid-cols-2 gap-x-3 gap-y-1 text-dim">
      <span class="${rateTone}">${current ? 'Current' : 'Latest settled'} / ${v.interval_hours}h</span>
      <span class="text-right tabular-nums ${rateTone}">${Fmt.signedPercent(v.rate * 100, 4)}</span>
      <span>Annualised</span>
      <span class="text-right tabular-nums ${rateTone}">${Fmt.signedPercent(v.apr_pct)}</span>
    </div>
    <div class="my-2 border-y border-line-soft py-2">
      <div class="mb-0.5 text-body">${Fmt.usd(1000, 0)} notional</div>
      <div class="mb-1.5 text-faint">${direction}</div>
      <div class="grid grid-cols-2 gap-x-3 gap-y-1 text-dim">
        <span>Per hour</span>
        <span class="text-right tabular-nums text-body">${fundingUsd(hourly)}</span>
        <span>Per year*</span>
        <span class="text-right tabular-nums text-body">${fundingUsd(hourly * 8760)}</span>
      </div>
      <div class="mt-1 text-right text-label text-faint">* if the rate stayed unchanged</div>
    </div>
    <div class="grid grid-cols-2 gap-x-3 gap-y-1 text-dim">
      <span>Index / oracle</span>
      <span class="text-right tabular-nums text-body">${price(v.index_price)}</span>
      <span>Mark</span>
      <span class="text-right tabular-nums text-body">${price(v.mark_price)}</span>
      <span>Open interest</span>
      <span class="text-right tabular-nums text-body">${Fmt.usdCompact(v.oi_notional)}</span>
      <span>OI 24h change</span>
      <span class="text-right tabular-nums ${v.oi_delta_pct == null ? 'text-dim' : v.oi_delta_pct >= 0 ? 'text-gain' : 'text-loss'}">${
        Fmt.signedPercent(v.oi_delta_pct, 1)}</span>
      <span>24h volume</span>
      <span class="text-right tabular-nums text-body">${Fmt.usdCompact(v.volume_24h)}</span>
    </div>${dividendOf([v]) ? `<p class="mt-2 text-warn">${dividendOf([v]).note}</p>` : ''}
    <div class="mt-2 border-t border-line-soft pt-1.5 text-label ${freshness.stale ? 'text-loss' : 'text-faint'}">
      ${freshness.label} · ${current
        ? 'updated ' + Fmt.dateTime(v.rate_ts) + (v.next_funding_at ? ' · next ' + Fmt.dateTime(v.next_funding_at) : '')
        : 'settled ' + Fmt.dateTime(v.funding_ts)}</div>`;
  el.setAttribute('aria-describedby', 'tip');
  tip.classList.remove('hidden');
}
function hideFundingTip(el) {
  el?.removeAttribute('aria-describedby');
  tip.classList.add('hidden');
}
document.addEventListener('mouseover', e => {
  const el = e.target.closest('[data-tip]');
  if (!el) { hideFundingTip(); return; }
  showFundingTip(el);
});
document.addEventListener('focusin', e => {
  const el = e.target.closest('[data-tip]');
  if (!el) return;
  showFundingTip(el);
  const rect = el.getBoundingClientRect();
  positionFundingTip(rect.left, rect.bottom + 8);
});
document.addEventListener('focusout', e => {
  const el = e.target.closest('[data-tip]');
  if (el) hideFundingTip(el);
});
document.addEventListener('mousemove', e => {
  if (tip.classList.contains('hidden')) return;
  positionFundingTip(e.clientX + 14, e.clientY + 14);
});

// spread card: open the second venue alongside the anchor's own navigation.
// Skip modified clicks (ctrl/cmd/shift/middle) — the user is choosing how to
// open the FIRST link; forcing a second tab on top of that is a surprise.
document.getElementById('highlights').addEventListener('click', e => {
  const el = e.target.closest('[data-href2]');
  if (!el || e.ctrlKey || e.metaKey || e.shiftKey || e.button !== 0) return;
  window.open(el.dataset.href2, '_blank', 'noopener');
});

const rateMenus = [...document.querySelectorAll('[data-rate-menu]')].map(control => optionMenu(control,
  option => option.dataset.rateOption === rateMode,
  option => setRateMode(option.dataset.rateOption)));

function setRateMode(mode, redraw = true) {
  rateMode = mode;
  fundingFilters.set('rate', rateMode === 'apr' ? null : rateMode);
  rateMenus.forEach(mark => mark());
  document.querySelectorAll('[data-rate-value]').forEach(value => {
    value.textContent = rateMode === 'period' ? 'Per period' : 'Annualised';
  });
  document.getElementById('table-help').textContent = tableHelpText(comparedVenues.size === 1);
  updateHistoryHelp();
  if (redraw) {
    if (lastFundingData) renderFunding(lastFundingData);
    if (lastHistory) renderHistoryChart();
  }
}

document.getElementById('watchlist-filter').addEventListener('click', () => {
  watchlistOnly = !watchlistOnly;
  storedFundingFilters.set('watchlistOnly', watchlistOnly ? 'true' : null);
  lastHistory = null;
  refilter();
});
marketsScroll.addEventListener('click', event => {
  const expand = event.target.closest('[data-expand]');
  if (expand) {
    const open = expand.getAttribute('aria-expanded') !== 'true';
    if (open) expandedAssets.add(expand.dataset.expand);
    else expandedAssets.delete(expand.dataset.expand);
    expand.setAttribute('aria-expanded', String(open));
    document.getElementById(expand.getAttribute('aria-controls')).hidden = !open;
    updateMarketsFade();
    return;
  }
  const button = event.target.closest('[data-watch]');
  if (!button) return;
  const asset = button.dataset.watch;
  if (watchedAssets.has(asset)) watchedAssets.delete(asset);
  else watchedAssets.add(asset);
  storedFundingFilters.setList('watchlist', watchedAssets);
  lastHistory = null;
  refilter();
});

document.getElementById('ffilter').addEventListener('input', event => {
  fundingFilters.set('search', event.target.value);
  refilter();
});
fundingFilters.bindSelect(tradedSelect, refilter, 'traded');
Overseer.poll(load, 300);

// ---- historic view: one funding-APR line per venue, per coin ----------------

function populateCoinSelector(data) {
  const sel = document.getElementById('hcoin');
  const prev = sel.value;
  const saved = fundingAssetForAlias(data, fundingFilters.get('asset'));
  const assets = fundingEntries(data).sort(([a], [b]) => a.localeCompare(b));
  sel.innerHTML = assets.map(([asset, [{ asset_label: label }]]) => {
    const text = label !== asset ? `${asset} · ${label}` : asset;
    return `<option value="${escapeHtml(asset)}">${escapeHtml(text)}</option>`;
  }).join('');
  const names = assets.map(([asset]) => asset);
  if (names.includes(prev)) sel.value = prev;
  else if (names.includes(saved)) sel.value = saved;
  fundingFilters.set('asset', sel.value || null);
}

let hChart = null;
let hReadout = null;      // legend readout: one entry per venue, then the OI total
let hHandles = [];        // funding-rate lines and open-interest bars
const hiddenVenues = new Set(fundingFilters.getList('venues'));
let smoothMode = fundingFilters.get('smoothing') === 'raw' ? 'raw' : 'ewma';
// The last [funding rates, open interest] fetched, so toggling and smoothing
// re-render without a round trip.
let lastHistory = null;

// EWMA follows the selected representation over each venue's OWN settlement
// sequence; it never smooths across venues with different settlement cadences.
const historyRate = point => rateMode === 'period' ? point.rate_pct : point.apr_pct;
function historyRateText(value, intervalHours = null) {
  const digits = rateMode === 'period' ? 4 : 1;
  const interval = rateMode === 'period' && intervalHours ? ` / ${intervalHours}h` : '';
  return `${Fmt.signedPercent(value, digits)}${interval}`;
}
function ewma(points, alpha = 0.35) {
  let s = null;
  return points.map(point => {
    const value = historyRate(point);
    s = s === null ? value : alpha * value + (1 - alpha) * s;
    return { time: point.time, value: s };
  });
}

// suggested bar width per window — the user can still override via #hbucket
// directly; this only fires when #hhours itself changes, so a manual choice
// sticks until they pick a different window.
const DEFAULT_BUCKET = { 24: 5, 48: 5, 168: 60, 720: 240 };
// The API keeps each venue to at most this many OI bars (MAX_OI_BARS in
// views/api/market.py) by widening finer bars, so widths that would exceed it over
// the chosen window are not offered: 5m bars over 30 days would be 8,640.
const MAX_OI_BARS = 2880;
function syncBucketOptions() {
  const hours = Number(document.getElementById('hhours').value);
  const select = document.getElementById('hbucket');
  for (const option of select.options) option.disabled = hours * 60 / Number(option.value) > MAX_OI_BARS;
  if (select.selectedOptions[0].disabled) {
    select.value = [...select.options].find(option => !option.disabled).value;
    fundingFilters.set('hbucket', select.value);
  }
}

async function loadHistory({ refresh = null } = {}) {
  const asset = document.getElementById('hcoin').value;
  const hours = document.getElementById('hhours').value;
  const bucket = document.getElementById('hbucket').value;
  if (!asset) return;
  const loadKey = `${asset}|${hours}|${bucket}`;
  if (historyLoadKey === loadKey) return;
  historyLoadKey = loadKey;
  const request = ++historyRequest;
  const qs = new URLSearchParams({ asset, hours, bucket });
  try {
    const history = await Promise.all([
      Overseer.requestJSON(
        `/api/funding-history-multi?${new URLSearchParams({ asset, hours })}`,
        { refresh },
      ),
      Overseer.requestJSON(`/api/liquidity-history-multi?${qs}`, { refresh }),
    ]);
    if (request !== historyRequest) return;
    lastHistory = history;
    updateHistoryHelp();
    renderHistoryChart();
    fundingState.ready('history');
  } catch (error) {
    if (request === historyRequest) {
      fundingState.error('Funding history', loadHistory, 'history');
    }
  } finally {
    if (historyLoadKey === loadKey) historyLoadKey = null;
  }
}

// Lightweight Charts has no native stacked-histogram type. The standard
// workaround: one full-opacity series per venue, each plotting the RUNNING
// CUMULATIVE total through that venue (in a fixed order), added back-to-front
// — largest cumulative (last venue) first, smallest (first venue's own raw
// value) last. Each later series draws on top and fully covers the bottom of
// the one behind it, so only the *difference* — that venue's own segment —
// stays visible. Net effect: a real stacked bar, bottom segment = first
// venue in VENUE_COLORS order, top segment = last, at solid color (no alpha
// blending needed once segments no longer overlap).
// Returns the stacked total per bar (the open-interest sum).
function renderOiStack(oiData, venueOrder) {
  const venues = venueOrder.filter(v => oiData[v]);
  const byTime = new Map();      // time -> { venue: oi_notional }
  for (const venue of venues) {
    for (const p of oiData[venue]) {
      if (!byTime.has(p.time)) byTime.set(p.time, {});
      byTime.get(p.time)[venue] = p.oi_notional;
    }
  }

  const cumSeries = venues.map(() => []);
  for (const [time, row] of [...byTime].sort(([a], [b]) => a - b)) {
    let running = 0;
    venues.forEach((venue, i) => {
      running += row[venue] ?? 0;
      cumSeries[i].push({ time, value: running });
    });
  }

  for (let i = venues.length - 1; i >= 0; i--) {
    const series = hChart.addHistogramSeries({
      color: colorFor(venues[i]), priceScaleId: 'oi',
      priceFormat: { type: 'volume' },
      lastValueVisible: false, priceLineVisible: false,
    });
    series.setData(cumSeries[i]);
    hHandles.push(series);
  }
  if (venues.length) hChart.priceScale('oi').applyOptions({ scaleMargins: { top: 0.75, bottom: 0 } });
  return cumSeries.at(-1) ?? [];
}

// Markets that symbols.toml does not list have hourly readings of their live rate
// instead of settlements (/api/funding-history-multi).
function updateHistoryHelp() {
  const venues = Object.values(lastHistory?.[0] ?? {}).map(points => points[0]);
  const read = venues.filter(point => point.kind === 'reading');
  const names = read.length < venues.length ? `${read.map(point => point.venue_label).join(', ')}: ` : '';
  document.getElementById('history-help').innerHTML = [
    rateMode === 'apr' ? 'Lines: annualised funding' : "Lines: each venue's rate per period",
    read.length && `${names}the live rate every hour, kept since 29 December 2026`,
    smoothMode === 'ewma' ? 'EWMA-smoothed per venue' : 'not smoothed',
    'Bars: open interest', 'Legend: latest raw rate, or the hovered value',
  ].filter(Boolean).map(text => `<span>${escapeHtml(text)}</span>`).join('');
}

function renderHistoryChart() {
  const legendElement = document.getElementById('hlegend');
  const focusedVenue = legendElement.contains(document.activeElement)
    ? document.activeElement.closest('[data-venue]')?.dataset.venue
    : null;
  if (!hChart) {
    hChart = createChart(document.getElementById('hchart'), {
      // Only the vertical guide stays: it anchors the legend readout, which
      // lists every venue at that moment; a horizontal guide adds noise.
      crosshair: { horzLine: { visible: false } },
      // reserve the bottom ~30% for the OI pane so funding lines don't run
      // through it — same layout idea as volume-under-price on a candle chart.
      rightPriceScale: { scaleMargins: { top: 0.05, bottom: 0.3 } },
    });
    hReadout = legendReadout(hChart, legendElement);
  }
  hHandles.forEach(h => hChart.removeSeries(h));
  hHandles = [];
  const [data, oiData] = lastHistory ?? [{}, {}];

  const entries = [];
  for (const venue of sortVenues(Object.keys(data))) {
    const pts = data[venue];
    const { venue_label: label, interval_hours: intervalHours } = pts.at(-1);
    const color = colorFor(venue);
    const visible = !hiddenVenues.has(venue);
    const last = historyRate(pts.at(-1));
    const points = smoothMode === 'ewma'
      ? ewma(pts)
      : pts.map(point => ({ time: point.time, value: historyRate(point) }));
    if (visible) {
      const line = hChart.addLineSeries({
        ...LINE_OPTIONS, color, priceScaleId: 'right',
        priceFormat: chartPercentFormat(rateMode === 'period' ? 4 : 1, true),
      });
      line.setData(points);
      hHandles.push(line);
    }
    entries.push({
      venue, visible, label, color, shape: 'line',
      title: `${visible ? 'Hide' : 'Show'} ${label}; Latest is the latest raw settlement`,
      // Venues settle at their own times, so a hover reads each one's latest
      // value by then rather than only exact-time matches.
      text: time => time === null
        ? historyRateText(last, intervalHours)
        : historyRateText(rowAtOrBefore(points, time)?.value),
    });
  }
  const oiTotal = renderOiStack(oiData, entries.filter(e => e.visible).map(e => e.venue));
  hReadout.set(oiTotal.length ? [...entries, {
    label: 'Open interest', color: CHART_THEME.text, shape: 'bar',
    text: time => Fmt.usdCompact(rowAt(oiTotal, time)?.value),
  }] : entries);
  // Venue entries double as show/hide toggles.
  entries.forEach((e, index) => {
    const item = legendElement.children[index];
    item.dataset.venue = e.venue;
    item.classList.add('funding-legend-toggle');
    item.setAttribute('role', 'button');
    item.tabIndex = 0;
    item.setAttribute('aria-pressed', String(e.visible));
  });
  legendElement.classList.toggle('hidden', !entries.length);
  const asset = document.getElementById('hcoin').value;
  const windowLabel = document.getElementById('hhours').selectedOptions[0].text;
  document.getElementById('history-subtitle').textContent = asset ? `${asset} · ${windowLabel}` : '';
  document.getElementById('hempty-title').textContent =
    `No funding history for ${asset || 'this asset'} in ${windowLabel}.`;
  document.getElementById('hempty').classList.toggle('hidden', entries.length > 0);
  if (focusedVenue) {
    [...legendElement.querySelectorAll('[data-venue]')]
      .find(button => button.dataset.venue === focusedVenue)?.focus({ preventScroll: true });
  }
  hChart.timeScale().fitContent();
}

function toggleHistoryVenue(btn) {
  const venue = btn.dataset.venue;
  hiddenVenues.has(venue) ? hiddenVenues.delete(venue) : hiddenVenues.add(venue);
  fundingFilters.setList('venues', hiddenVenues);
  renderHistoryChart();
}
const historyLegend = document.getElementById('hlegend');
historyLegend.addEventListener('click', e => {
  const btn = e.target.closest('[data-venue]');
  if (btn) toggleHistoryVenue(btn);
});
historyLegend.addEventListener('keydown', e => {
  const btn = e.target.closest('[data-venue]');
  if (!btn || (e.key !== 'Enter' && e.key !== ' ')) return;
  e.preventDefault();
  toggleHistoryVenue(btn);
});

function setSmooth(mode, redraw = true) {
  smoothMode = mode;
  fundingFilters.set('smoothing', mode);
  for (const option of ['raw', 'ewma']) {
    document.getElementById(`smooth-${option}`).setAttribute('aria-pressed', String(option === mode));
  }
  updateHistoryHelp();
  if (redraw) renderHistoryChart();
}
document.getElementById('smooth-raw').addEventListener('click', () => setSmooth('raw'));
document.getElementById('smooth-ewma').addEventListener('click', () => setSmooth('ewma'));

fundingFilters.bindSelect(document.getElementById('hcoin'), loadHistory, 'asset');
fundingFilters.bindSelect(document.getElementById('hhours'), () => {
  const bucket = document.getElementById('hbucket');
  bucket.value = DEFAULT_BUCKET[document.getElementById('hhours').value];
  fundingFilters.set('hbucket', bucket.value);
  syncBucketOptions();
  loadHistory();
});
fundingFilters.bindSelect(document.getElementById('hbucket'), loadHistory);
syncBucketOptions();

const fundingViewTabs = [document.getElementById('tab-table'), document.getElementById('tab-history')];
function setView(view) {
  activeView = view;
  fundingFilters.set('view', view);
  for (const tab of fundingViewTabs) {
    const selected = tab.dataset.view === view;
    tab.setAttribute('aria-selected', String(selected));
    tab.tabIndex = selected ? 0 : -1;
    document.getElementById(`view-${tab.dataset.view}`).classList.toggle('hidden', !selected);
  }
  if (view === 'table') {
    fundingState.ready('history');
  } else if (lastFundingData) {
    populateCoinSelector(lastFundingData);
    loadHistory();
  }
}
fundingViewTabs.forEach((tab, index) => {
  tab.addEventListener('click', () => setView(tab.dataset.view));
  tab.addEventListener('keydown', event => {
    const to = { ArrowLeft: index - 1, ArrowRight: index + 1, Home: 0, End: -1 }[event.key];
    if (to === undefined) return;
    event.preventDefault();
    const nextTab = fundingViewTabs.at(to % fundingViewTabs.length);
    nextTab.focus();
    setView(nextTab.dataset.view);
  });
});
setSmooth(smoothMode, false);
setRateMode(rateMode, false);
setView(activeView);
})();
