(() => {
// VENUE_ORDER / colorFor / createChart come from venues.js — one definition
// for every page, rather than three hand-synced copies that drifted.

const { series: SERIES } = JSON.parse(document.getElementById('dashboard-config').textContent);

const MAX_CHARTS = 4;
const dashboardFilters = Overseer.filterState('charts');
const dashboardState = Overseer.pageState();
let market = dashboardFilters.get('market') === 'spot' ? 'spot' : 'perp';
let dashboardView = dashboardFilters.get('view') === 'charts' ? 'charts' : 'overview';
// Axis formats: one precision per axis.
const SPREAD_FORMAT = Object.freeze({
  type: 'custom', minMove: 0.01, formatter: value => Fmt.bps(value),
});
const RATIO_FORMAT = Object.freeze({
  type: 'custom', minMove: 0.01, formatter: value => `${Fmt.number(value, 2)}×`,
});
// What each metric plots, its names on the page, what an empty panel (none) and
// an empty overview (empty) say, and how far back it goes when that is not as
// far as our candles: spreads are heavy to add up, and volatility is worked out
// minute by minute.
const METRICS = {
  price: {
    value: row => row.close, format: CHART_PRICE_FORMAT,
    title: 'Price', heading: 'Cross-venue prices', resource: 'Price series', none: 'No bars in window',
    empty: 'No price bars for this market in this window. Choose another asset or a longer window.',
  },
  spread: {
    value: row => row.spread_bps, format: SPREAD_FORMAT, maxHours: 30 * 24,
    title: 'Spread', heading: 'Bid–ask spreads', resource: 'Spread series', none: 'No spread samples',
    empty: 'No spread samples for this market in this window. Choose another asset or a longer window.',
  },
  volatility: {
    value: row => row.rv_pct, format: chartPercentFormat(2), maxHours: 7 * 24,
    title: 'Realised volatility', heading: 'Realised volatility', resource: 'Realised volatility',
    none: 'No complete windows',
    empty: 'No complete volatility windows in this range. Choose a shorter rolling window or a longer window.',
  },
};
let chartMetric = ['spread', 'volatility'].includes(dashboardFilters.get('metric'))
  ? dashboardFilters.get('metric') : 'price';
// Go-to prompt arguments (`charts eth`, `charts btc eth binance`), saved as
// if chosen in the controls: one asset → Overview, several → Charts.
const commandArgs = Overseer.commandArgs();
if (commandArgs) {
  const onCharts = chartAssets();
  const assets = commandArgs.assets.filter(asset => {
    if (onCharts.includes(asset)) return true;
    commandArgs.skip(`${asset} is not on Charts.`);
    return false;
  });
  if (assets.length === 1) {
    const [asset] = assets;
    if (!availableAssets().includes(asset)) market = market === 'perp' ? 'spot' : 'perp';
    dashboardView = 'overview';
    dashboardFilters.set('market', market);
    dashboardFilters.set('view', dashboardView);
    dashboardFilters.set('token', asset);
  } else if (assets.length > 1) {
    const extra = assets.slice(MAX_CHARTS);
    if (extra.length) commandArgs.skip(`Charts show at most ${MAX_CHARTS} assets; ${extra.join(', ')} not added.`);
    dashboardView = 'charts';
    dashboardFilters.set('view', dashboardView);
    dashboardFilters.setList('assets', assets.slice(0, MAX_CHARTS));
  }
  // HIP-3 listings are charted under their Hyperliquid series.
  commandArgs.venues.filter(venue => venue.includes(':'))
    .forEach(venue => commandArgs.skip(`Charts show ${labelFor(venue)} markets under Hyperliquid.`));
  const venues = VENUE_ORDER.filter(venue => !venue.includes(':') && commandArgs.venues.includes(venue));
  if (venues.length) dashboardFilters.setList('exchanges', venues);
}
let stagedAssets = new Set();
const multiCards = new Map();
let volumeOiChart = null;
let volumeOiReadout = null;
let volumeOiRequest = 0;
let volumeOiHandles = [];
let volatilityHours = Number(dashboardFilters.get('volatility-hours'));
if (![1, 6, 24].includes(volatilityHours)) volatilityHours = 24;
const chartFilters = document.getElementById('chart-filters');

const CURSOR_HTML = '<span class="cursor" aria-hidden="true"></span>';

const hoursSelect = document.getElementById('hours');
const windowLabel = () => hoursSelect.selectedOptions[0].textContent;

// The window chosen, or the longest a chart has where that is shorter, which its
// note then says. "All" starts with our first candles for every market alike, so
// that venues added later still share the others' bar size.
function chartWindow(maxHours = Infinity) {
  const { since } = hoursSelect.selectedOptions[0].dataset;
  const hours = since ? Math.ceil((Date.now() - Date.parse(since)) / 3_600_000) : Number(hoursSelect.value);
  if (hours > maxHours) return { hours: maxHours, label: `${maxHours / 24}d`, note: ' at most', all: false };
  return { hours, label: windowLabel(), note: '', all: Boolean(since) };
}

function availableAssets() {
  return [...new Set(
    SERIES.filter(series => series.market_type === market).map(series => series.asset)
  )].sort();
}

function chartAssets() {
  return [...new Set(SERIES.map(series => series.asset))].sort();
}

function selectedAssets() {
  const available = chartAssets();
  if (dashboardFilters.get('assets') === null) return available.includes('BTC') ? ['BTC'] : available.slice(0, 1);
  return dashboardFilters.getList('assets')
    .filter(asset => available.includes(asset))
    .slice(0, MAX_CHARTS);
}

// No saved list means every venue, including ones added later.
function selectedExchanges() {
  if (dashboardFilters.get('exchanges') === null) return VENUE_ORDER;
  return dashboardFilters.getList('exchanges').filter(exchange => VENUE_ORDER.includes(exchange));
}

// A scheduled refresh extends the candles already held instead of loading the
// window again: it asks from CANDLE_OVERLAP bars back, since venues still revise
// the newest ones. Every CANDLE_RELOAD_MS the whole window loads again, so bars
// backfilled after an outage appear.
const CANDLE_OVERLAP = 5;
const CANDLE_RELOAD_MS = 15 * 60_000;

// Each fetch answers with the venues it covers: [{ exchange, points }, …].
// web/ready.py keeps what a first visitor asks for ready, by its exact address: a
// change to these arguments or their order, to loadBasis's or to the asset and window
// the page opens with belongs there too.
async function fetchCandles(series, hours, refresh, held) {
  const { exchange } = series;
  const qs = new URLSearchParams({
    exchange,
    market_type: series.market_type,
    symbol: series.symbol,
    interval: series.interval,
    hours,
    limit: 5000,
  });
  if (held?.length) qs.set('since', (held.at(-CANDLE_OVERLAP) ?? held[0]).time);
  const rows = await Overseer.requestJSON(`/api/candles?${qs}`, { refresh });
  if (!held?.length) return [{ exchange, points: rows }];
  const windowStart = Date.now() / 1000 - hours * 3600;
  const firstNew = rows[0]?.time ?? Infinity;
  const kept = held.filter(row => row.time >= windowStart && row.time < firstNew);
  return [{ exchange, points: [...kept, ...rows] }];
}

async function fetchVolatility({ exchange, market_type, symbol }, hours, refresh, windowHours) {
  const qs = new URLSearchParams({ exchange, market_type, symbol, hours, window_hours: windowHours });
  return [{ exchange, ...await Overseer.requestJSON(`/api/realised-volatility?${qs}`, { refresh }) }];
}

async function fetchSpreads(asset, hours, refresh) {
  const qs = new URLSearchParams({ asset, market, hours });
  return (await Overseer.requestJSON(`/api/orderbook-spreads?${qs}`, { refresh })).series;
}

// A volatility window with candles missing has no value; any other row has one.
const hasValue = row => row.rv_pct !== null;

class MarketChartCard {
  constructor(root, asset, stats = null) {
    const canvas = root.querySelector('[data-chart-canvas]');
    this.root = root;
    this.asset = asset;
    this.stats = stats;
    this.status = root.querySelector('[data-chart-status]');
    this.retry = root.querySelector('[data-chart-retry]');
    this.lastCloses = {};
    this.window = chartWindow(METRICS[chartMetric].maxHours);
    this.volatilityWindow = volatilityHours;
    this.legend = root.querySelector('[data-chart-legend]');
    this.title = root.querySelector('[data-chart-asset]');
    this.subtitle = root.querySelector('[data-chart-subtitle]');
    this.chart = createChart(canvas);
    this.handles = [];
    this.data = {};
    this.metric = chartMetric;
    this.loadVersion = 0;
    this.availability = root.querySelector('[data-chart-availability]');
    this.availabilityText = document.createTextNode('');
    this.availabilityDetail = Overseer.node('span', null, 'sr-only');
    this.availability.replaceChildren(this.availabilityText, this.availabilityDetail);
    this.priceFormat = formatChartNumber;
    this.readout = legendReadout(this.chart, this.legend);
    // Fills the plot when every venue with data is hidden, instead of a blank canvas.
    this.empty = Overseer.node('div', null, 'empty-overlay pointer-events-none hidden');
    this.emptyTitle = Overseer.node('p', null, 'empty-state-title');
    this.empty.append(this.emptyTitle, Overseer.node('p', 'Choose venues above, or [all].', 'empty-state-hint'));
    canvas.append(this.empty);
    // Which window this.data's candles cover, and when it last loaded whole.
    this.candles = { key: null, loadedAt: 0 };
    // What the plot last showed, to keep someone's zoom through a refresh.
    this.shown = { key: null, from: 0, to: 0 };
    this.retry?.addEventListener('click', () => this.load({ refresh: 'database' }));
  }

  setStatus(message, { retry = false, busy = false } = {}) {
    this.status.textContent = message;
    if (busy) this.status.insertAdjacentHTML('beforeend', CURSOR_HTML);
    this.retry?.classList.toggle('hidden', !retry);
  }

  rowValue(row) {
    if (!row) return Fmt.DASH;
    if (this.metric === 'spread') return Fmt.bps(row.spread_bps);
    if (this.metric === 'volatility') {
      const coverage = 100 * row.returns / (this.volatilityWindow * 60);
      return `${Fmt.percent(row.rv_pct, 2)} · ${Fmt.percent(coverage, 0)} cov.`;
    }
    return this.priceFormat(row.close);
  }

  // The row the legend shows off the plot: the latest, or for volatility the
  // last complete window (an incomplete one leaves a gap, not a point).
  latestRow(venue) {
    const rows = this.data[venue];
    return rows.findLast(hasValue) ?? rows.at(-1);
  }

  updateAvailability(visible) {
    const selected = selectedExchanges();
    const available = visible.filter(venue => this.data[venue].some(hasValue));
    const missing = selected.filter(venue => !available.includes(venue));
    const partial = visible.filter(venue => {
      const last = this.data[venue].at(-1);
      return !hasValue(last) && last.returns > 0;
    }).length;
    this.availabilityText.textContent = selected.length
      ? `${available.length}/${selected.length} selected venues available${
        partial ? ` · ${partial} latest ${partial === 1 ? 'window' : 'windows'} incomplete` : ''}`
      : 'No venues selected.';
    const missingText = missing.length ? `Unavailable: ${missing.map(labelFor).join(', ')}.` : '';
    this.availability.title = missingText;
    const latest = visible.map(venue =>
      `${labelFor(venue)}: ${this.rowValue(this.latestRow(venue))}`).join('; ');
    this.availabilityDetail.textContent =
      `${missingText ? ` ${missingText}` : ''}${latest ? ` Latest values: ${latest}.` : ''}`;
  }

  async load({ refresh = null } = {}) {
    const version = ++this.loadVersion;
    const metric = chartMetric;
    const windowHours = volatilityHours;
    const shownWindow = chartWindow(METRICS[metric].maxHours);
    const { hours } = shownWindow;
    this.setStatus(Object.keys(this.data).length ? 'Refreshing' : 'Loading', { busy: true });

    const key = `${market} ${this.asset} ${hours}`;
    const extend = refresh === 'server' && metric === 'price' && this.metric === 'price'
      && this.candles.key === key && Date.now() - this.candles.loadedAt < CANDLE_RELOAD_MS;
    const candles = extend ? this.candles : { key, loadedAt: Date.now() };
    let requests;
    if (metric === 'spread') {
      requests = [fetchSpreads(this.asset, hours, refresh)];
    } else {
      const byVenue = {};
      for (const series of SERIES) {
        if (series.market_type !== market || series.asset !== this.asset) continue;
        if (metric === 'volatility' && series.interval !== '1m') continue;
        if (!byVenue[series.exchange] || series.interval === '1m') byVenue[series.exchange] = series;
      }
      requests = Object.values(byVenue).map(series => metric === 'volatility'
        ? fetchVolatility(series, hours, refresh, windowHours)
        : fetchCandles(series, hours, refresh, extend ? this.data[series.exchange] : null));
    }
    if (!requests.length) {
      this.metric = metric;
      this.window = shownWindow;
      this.data = {};
      this.render();
      this.setStatus(`No ${market} series`);
      return;
    }
    const results = await Promise.allSettled(requests);
    if (version !== this.loadVersion) return;
    const loaded = results.flatMap(result => result.value ?? []);
    this.candles = candles;
    this.metric = metric;
    this.window = shownWindow;
    this.volatilityWindow = windowHours;
    this.data = Object.fromEntries(loaded.map(series => [series.exchange, series.points]));
    this.lastCloses = Object.fromEntries(loaded.map(series => [series.exchange, series.last_close_time]));
    this.render();

    const { resource, none, empty } = METRICS[metric];
    const failures = results.filter(result => result.status === 'rejected').length;
    if (loaded.some(series => series.points.some(hasValue))) {
      this.setStatus(
        failures
          ? `${failures} ${failures === 1 ? 'venue' : 'venues'} unavailable`
          : '',
        { retry: failures > 0 },
      );
      dashboardState.ready();
    } else if (failures === results.length) {
      this.setStatus('Load failed', { retry: true });
      if (dashboardView === 'overview') dashboardState.error(resource, options => this.load(options));
    } else {
      this.setStatus(none);
      if (dashboardView === 'overview') dashboardState.empty(empty);
    }
  }

  render() {
    const { title, value, format } = METRICS[this.metric];
    const ordered = VENUE_ORDER.filter(venue => this.data[venue]?.length);
    const allowed = new Set(selectedExchanges());
    const visible = ordered.filter(venue => allowed.has(venue));
    this.title.textContent = this.asset;
    this.subtitle.textContent = `${title} · ${this.window.label}${this.window.note}`;
    this.root.dataset.panelLabel = `${this.asset} ${title.toLowerCase()} chart`;
    const candles = this.metric === 'price' && visible.length === 1;
    // Data exists but no selected venue has any: say so on the plot. Missing
    // data and failed loads are explained by the panel status instead.
    const hiddenOnly = !visible.length && (ordered.length > 0 || !allowed.size);
    this.empty.classList.toggle('hidden', !hiddenOnly);
    this.emptyTitle.textContent = allowed.size ? 'No selected venue has data here' : 'No venues selected';

    const range = this.zoomedRange(visible);
    this.handles.forEach(handle => this.chart.removeSeries(handle));
    this.handles = [];
    const plot = (series, points) => {
      series.setData(points);
      this.handles.push(series);
    };
    if (candles) {
      plot(this.chart.addCandlestickSeries({
        upColor: CHART_THEME.gain,
        downColor: CHART_THEME.loss,
        wickUpColor: CHART_THEME.gain,
        wickDownColor: CHART_THEME.loss,
        borderVisible: false,
        priceLineVisible: false,
        priceFormat: CHART_PRICE_FORMAT,
      }), this.data[visible[0]]);
    } else {
      for (const venue of visible) {
        const rows = this.data[venue];
        const options = { ...LINE_OPTIONS, color: colorFor(venue), priceFormat: format };
        if (this.metric === 'volatility') {
          plot(this.chart.addLineSeries({ ...options, lineVisible: false, crosshairMarkerVisible: false }),
            rows.map(row => ({ time: row.time })));
        }
        // Separate segments prevent the library joining across missing windows.
        let segment = [];
        const addSegment = () => {
          if (segment.length) plot(this.chart.addLineSeries(options), segment);
          segment = [];
        };
        for (const row of rows) {
          if (hasValue(row)) segment.push({ time: row.time, value: value(row) });
          else addSegment();
        }
        addSegment();
      }
    }

    this.priceFormat = fixedFormatter(visible.map(venue => this.latestRow(venue).close));
    this.updateAvailability(visible);
    this.readout.set(visible.map(venue => {
      // Each entry keeps its own rows: the chart reports crosshair moves while
      // its lines are being swapped, when this.data is already the next asset's.
      const rows = this.data[venue], latest = this.latestRow(venue);
      return {
        label: labelFor(venue),
        color: colorFor(venue),
        shape: candles ? 'bar' : 'line',
        text: time => this.rowValue(time === null ? latest : rowAt(rows, time)),
      };
    }));
    this.legend.classList.toggle('hidden', !visible.length);
    if (this.stats) {
      this.renderStats(visible, allowed.size ? 'No data from the selected venues' : 'No venues selected');
    }
    if (range) this.chart.timeScale().setVisibleRange(range);
    else if (visible.length) this.chart.timeScale().fitContent();
  }

  // The part of the plot someone has zoomed to, or null when it shows the whole
  // window or is about to show something else. New bars join a view of the latest.
  zoomedRange(visible) {
    const series = visible.map(venue => this.data[venue]);
    const before = this.shown;
    this.shown = {
      key: [this.asset, market, this.metric, this.window.label, ...visible].join(),
      from: Math.min(...series.map(rows => rows[0].time)),
      to: Math.max(...series.map(rows => rows.at(-1).time)),
    };
    const range = this.shown.key === before.key ? this.chart.timeScale().getVisibleRange() : null;
    const slack = (before.to - before.from) / 100;
    const atEnd = range?.to >= before.to - slack;
    if (!range || (atEnd && range.from <= before.from + slack)) return null;
    return { from: range.from, to: atEnd ? this.shown.to : range.to };
  }

  // The overview's four tiles, read from the venue with the most rows. With no
  // data they are the same tiles, dashed, so the strip keeps its shape.
  renderStats(visible, why) {
    const [reference] = [...visible].sort((a, b) => this.data[b].length - this.data[a].length);
    const rows = this.data[reference] ?? [];
    const last = rows.at(-1) ?? {};
    const venue = reference && Fmt.escape(labelFor(reference));
    const label = Fmt.escape(this.window.label);
    const span = `${label} window`;
    let tiles;   // [label, value, meta, tone]
    if (this.metric === 'spread') {
      const values = rows.map(row => row.spread_bps);
      const average = values.reduce((sum, value) => sum + value, 0) / values.length;
      tiles = [
        ['Last', Fmt.bps(last.spread_bps), venue],
        [`Average ${label}`, Fmt.bps(average), venue],
        ['Widest', Fmt.bps(Math.max(...values)), span],
        ['Tightest', Fmt.bps(Math.min(...values)), span],
      ];
    } else if (this.metric === 'volatility') {
      tiles = [
        ['Last', Fmt.percent(last.rv_pct), venue],
        ['Rolling window', `${this.volatilityWindow}h`, '1m closes'],
        ['Coverage', Fmt.percent(100 * last.returns / (this.volatilityWindow * 60), 1), 'latest window'],
        ['Last close', Fmt.time(this.lastCloses[reference], { seconds: false }), venue],
      ];
    } else {
      const delta = (last.close - rows[0]?.close) / rows[0]?.close * 100;
      const high = Math.max(...rows.map(row => row.high));
      const low = Math.min(...rows.map(row => row.low));
      const price = fixedFormatter([last.close, high, low]);
      // Measured from our first bar where the window began before it.
      const late = rows[0]?.time > Date.now() / 1000 - this.window.hours * 3600 * 0.95;
      const from = this.window.all || late ? `since ${Fmt.date(rows[0]?.time)}` : null;
      tiles = [
        ['Last', price(last.close), venue],
        [from ? 'Change' : `<span class="unit">${label}</span> change`, Fmt.signedPercent(delta), from ?? 'since window open',
          delta > 0 ? 'text-gain' : delta < 0 ? 'text-loss' : 'text-body'],
        ['High', price(high), from ?? span],
        ['Low', price(low), from ?? span],
      ];
    }
    if (!reference) tiles = tiles.map(([label], index) => [label, Fmt.DASH, index ? '' : why, 'text-dim']);
    this.stats.innerHTML = tiles.map(([label, value, meta, tone = 'text-body']) => `<div class="kpi">
    <p class="kpi-label">${label}</p>
    <p class="kpi-value ${tone}">${value}</p>${meta ? `<p class="kpi-meta">${meta}</p>` : ''}</div>`).join('');
  }

  destroy() {
    this.loadVersion += 1;
    this.chart.remove();
    this.root.remove();
  }
}

const overviewCard = new MarketChartCard(
  document.querySelector('[data-panel="overview-chart"]'),
  'BTC',
  document.getElementById('overview-stats'),
);

function populateTokens() {
  const select = document.getElementById('token');
  const previous = select.value;
  const saved = dashboardFilters.get('token');
  const tokens = availableAssets();
  select.innerHTML = tokens.map(token => `<option value="${Fmt.escape(token)}">${Fmt.escape(token)}</option>`).join('');
  if (tokens.includes(previous)) select.value = previous;
  else if (tokens.includes(saved)) select.value = saved;
  else if (tokens.includes('BTC')) select.value = 'BTC';
  dashboardFilters.set('token', select.value);
  overviewCard.asset = select.value;
}

function createMultiCard(asset) {
  const root = Overseer.node('section', null, 'chart-card dashboard-market-chart flex flex-col overflow-hidden');
  root.dataset.panel = `chart-${market}-${asset}`;
  root.dataset.panelLabel = `${asset} chart`;
  root.dataset.chartCard = '';
  const assetText = Fmt.escape(asset);
  root.innerHTML = `
    <div class="panel-header">
      <h2 class="panel-title"><span data-chart-asset>${assetText}</span><span data-chart-subtitle
          class="panel-subtitle"></span></h2>
      <div class="panel-actions" role="group" aria-label="${assetText} chart controls">
        <span data-chart-status class="mr-1 max-w-28 truncate font-mono text-label text-faint"
              role="status"></span>
        <button type="button" data-chart-retry class="bracket-btn hidden">Retry</button>
        <button type="button" data-max class="bracket-btn"></button>
        <button type="button" data-collapse class="bracket-btn"></button>
        <button type="button" data-remove-asset="${assetText}" aria-label="Remove ${assetText} chart"
                title="Remove ${assetText} chart" class="bracket-btn bracket-btn-danger">×</button>
      </div>
    </div>
    <div data-panel-body class="flex min-h-0 flex-1 flex-col">
      <div data-chart-legend class="legend hidden px-3 pt-2 sm:px-4"></div>
      <div data-chart-canvas aria-hidden="true" class="relative min-h-0 flex-1"></div>
      <div class="shrink-0 border-t border-line-soft">
        <p data-chart-availability class="meta-line mx-3 py-2 sm:mx-4"></p>
      </div>
    </div>`;
  document.getElementById('chart-grid').append(root);
  return new MarketChartCard(root, asset);
}

const assetPickerTrigger = document.getElementById('asset-picker-trigger');
const assetPickerOpen = () => assetPickerTrigger.getAttribute('aria-expanded') === 'true';

function renderAssetSummary() {
  const assets = selectedAssets();
  const summary = assets.length ? assets.join(', ') : 'Choose assets';
  document.getElementById('asset-picker-label').textContent = summary;
  document.getElementById('asset-picker-count').textContent =
    `${assets.length} / ${MAX_CHARTS}`;
  assetPickerTrigger.title = assets.length ? `Selected charts: ${summary}` : 'Choose chart assets';
  assetPickerTrigger.setAttribute('aria-label',
    `${assetPickerTrigger.title}. ${assets.length} of ${MAX_CHARTS} selected.`);
  syncChartFilters();
}

// The rows are made when the picker first opens and kept, so a checkbox keeps
// its focus when a choice redraws them.
function renderAssetOptions() {
  const options = document.getElementById('asset-options');
  if (!options.childElementCount) {
    for (const asset of chartAssets()) {
      const input = Overseer.node('input', null, 'h-4 w-4 accent-phosphor disabled:cursor-not-allowed');
      input.type = 'checkbox';
      input.value = asset;
      const row = Overseer.node('label');
      row.append(input, Overseer.node('span', asset));
      options.append(row);
    }
    options.append(Overseer.node('div', 'No assets match', 'px-2 py-6 text-center font-mono text-data text-dim'));
  }
  const query = document.getElementById('asset-search').value.trim().toLowerCase();
  const atLimit = stagedAssets.size >= MAX_CHARTS;
  let matchCount = 0;
  for (const row of options.querySelectorAll('label')) {
    const [input, name] = row.children;
    const matches = input.value.toLowerCase().includes(query);
    input.checked = stagedAssets.has(input.value);
    input.disabled = atLimit && !input.checked;
    row.className = `${matches ? 'flex' : 'hidden'} min-h-11 items-center gap-3 rounded px-2 font-mono text-data
      ${input.disabled ? 'cursor-not-allowed bg-panel/30 text-faint'
                       : 'cursor-pointer hover:bg-panel2'}`;
    name.className = input.disabled ? 'text-faint' : 'text-body';
    if (matches) matchCount++;
  }
  options.lastElementChild.hidden = matchCount > 0;
}

function setAssetPicker(open, restoreFocus = false) {
  document.getElementById('asset-picker').classList.toggle('hidden', !open);
  assetPickerTrigger.setAttribute('aria-expanded', String(open));
  if (open) {
    stagedAssets = new Set(selectedAssets());
    document.getElementById('asset-search').value = '';
    renderAssetOptions();
    document.getElementById('asset-search').focus();
  } else if (restoreFocus) {
    assetPickerTrigger.focus();
  }
}

const venueChips = VENUE_ORDER.map(venue => {
  const chip = Overseer.node('button', null, 'chip');
  chip.type = 'button';
  chip.dataset.exchange = venue;
  chip.style.setProperty('--swatch', colorFor(venue));
  chip.append(Overseer.node('span', null, 'chip-swatch'), Overseer.node('span', labelFor(venue)));
  return chip;
});
document.getElementById('exchange-legend').append(...venueChips);

function renderExchangeSummary() {
  const selected = selectedExchanges();
  for (const chip of venueChips) {
    const active = selected.includes(chip.dataset.exchange);
    chip.setAttribute('aria-pressed', String(active));
    chip.title = `${labelFor(chip.dataset.exchange)}: ${active ? 'shown' : 'hidden'} on every chart`;
  }
  syncChartFilters();
}

function describeChartFilters() {
  const assets = selectedAssets();
  const assetSummary = dashboardView === 'overview'
    ? document.getElementById('token').value || 'no asset'
    : assets.length === 1 ? assets[0] : `${assets.length} assets`;
  const venues = selectedExchanges().length;
  const metric = chartMetric === 'volatility' ? `volatility (${volatilityHours}h)` : chartMetric;
  return `${market} · ${assetSummary} · ${metric} · ${windowLabel()} · ${venues} ${venues === 1 ? 'venue' : 'venues'}`;
}

function renderMarketCards() {
  overviewCard.render();
  for (const card of multiCards.values()) card.render();
}

function syncMultiCards() {
  const grid = document.getElementById('chart-grid');
  const assets = selectedAssets();
  grid.dataset.chartCount = String(assets.length);
  for (const [asset, card] of multiCards) {
    if (!assets.includes(asset)) {
      card.destroy();
      multiCards.delete(asset);
    }
  }
  for (const asset of assets) {
    if (!multiCards.has(asset)) multiCards.set(asset, createMultiCard(asset));
    grid.append(multiCards.get(asset).root);
  }
  document.getElementById('multi-chart-empty').classList.toggle('hidden', assets.length > 0);
  refreshPanels();
}

async function loadActiveCharts({ refresh = null } = {}) {
  if (dashboardView === 'overview') {
    overviewCard.asset = document.getElementById('token').value;
    await overviewCard.load({ refresh });
    return;
  }
  syncMultiCards();
  await Promise.all(
    [...multiCards.values()].map(card => card.load({ refresh })),
  );
}

// Marks the chosen button of a segmented control; ids are `${group}-${option}`.
const SEGMENTS = { view: ['overview', 'charts'], mkt: ['perp', 'spot'], metric: Object.keys(METRICS) };
function markSegment(group, chosen) {
  for (const option of SEGMENTS[group]) {
    document.getElementById(`${group}-${option}`).setAttribute('aria-pressed', String(option === chosen));
  }
}

function setDashboardView(nextView, reload = true) {
  dashboardView = nextView;
  dashboardFilters.set('view', nextView);
  const isCharts = nextView === 'charts';
  document.getElementById('overview-view').classList.toggle('hidden', isCharts);
  document.getElementById('charts-view').classList.toggle('hidden', !isCharts);
  document.getElementById('token-select-wrap').classList.toggle('hidden', isCharts);
  document.getElementById('asset-picker-wrap').classList.toggle('hidden', !isCharts);
  markSegment('view', nextView);
  setAssetPicker(false);
  if (isCharts) syncMultiCards();
  syncChartFilters();
  refreshPanels();
  if (reload) {
    loadActiveCharts();
    if (!isCharts) {
      loadOverview();
      loadBasis();
    }
  }
}

function setMetric(nextMetric, reload = true) {
  chartMetric = nextMetric;
  dashboardFilters.set('metric', nextMetric);
  markSegment('metric', nextMetric);
  document.getElementById('volatility-controls').classList.toggle('hidden', nextMetric !== 'volatility');
  document.getElementById('dashboard-title').textContent = METRICS[nextMetric].heading;
  document.querySelectorAll('[data-volatility-hours]').forEach(button => {
    button.setAttribute('aria-pressed', String(Number(button.dataset.volatilityHours) === volatilityHours));
  });
  syncChartFilters();
  if (reload) loadActiveCharts();
}

function setMarket(nextMarket, reload = true) {
  market = nextMarket;
  dashboardFilters.set('market', nextMarket);
  markSegment('mkt', nextMarket);
  setAssetPicker(false);
  for (const card of multiCards.values()) card.destroy();
  multiCards.clear();
  populateTokens();
  renderAssetSummary();
  renderExchangeSummary();
  if (dashboardView === 'charts') syncMultiCards();
  if (reload) loadActiveCharts();
}

const chartFiltersSummary = chartFilters.querySelector(':scope > summary');
chartFilters.addEventListener('toggle', () => {
  if (chartFilters.open) return;
  setAssetPicker(false);
  if (chartFilters.contains(document.activeElement)) chartFiltersSummary.focus();
});

for (const [group, choose] of [['view', setDashboardView], ['mkt', setMarket], ['metric', setMetric]]) {
  for (const option of SEGMENTS[group]) {
    document.getElementById(`${group}-${option}`).addEventListener('click', () => choose(option));
  }
}
document.getElementById('volatility-controls').addEventListener('click', event => {
  const button = event.target.closest('[data-volatility-hours]');
  if (!button) return;
  volatilityHours = Number(button.dataset.volatilityHours);
  dashboardFilters.set('volatility-hours', volatilityHours);
  setMetric('volatility');
});
assetPickerTrigger.addEventListener('click', () => {
  const open = assetPickerOpen();
  setAssetPicker(!open, open);
});
function setAllVenues(show) {
  if (show) dashboardFilters.set('exchanges', null);
  else dashboardFilters.setList('exchanges', []);
  renderExchangeSummary();
  renderMarketCards();
}
document.getElementById('venue-all').addEventListener('click', () => setAllVenues(true));
document.getElementById('venue-none').addEventListener('click', () => setAllVenues(false));
document.getElementById('exchange-legend').addEventListener('click', event => {
  const button = event.target.closest('[data-exchange]');
  if (!button) return;
  const selected = new Set(selectedExchanges());
  const venue = button.dataset.exchange;
  selected.has(venue) ? selected.delete(venue) : selected.add(venue);
  dashboardFilters.setList('exchanges', selected);
  renderExchangeSummary();
  renderMarketCards();
});
document.getElementById('asset-search').addEventListener('input', renderAssetOptions);
document.getElementById('asset-options').addEventListener('change', event => {
  event.target.checked
    ? stagedAssets.add(event.target.value)
    : stagedAssets.delete(event.target.value);
  renderAssetOptions();
});
document.getElementById('asset-clear').addEventListener('click', () => {
  stagedAssets.clear();
  renderAssetOptions();
});
document.getElementById('asset-apply').addEventListener('click', () => {
  dashboardFilters.setList('assets', [...stagedAssets].slice(0, MAX_CHARTS));
  renderAssetSummary();
  setAssetPicker(false, true);
  syncMultiCards();
  loadActiveCharts();
});
document.addEventListener('click', event => {
  const remove = event.target.closest('[data-remove-asset]');
  if (remove) {
    dashboardFilters.setList('assets', selectedAssets().filter(asset => asset !== remove.dataset.removeAsset));
    renderAssetSummary();
    syncMultiCards();
    (chartFilters.open ? assetPickerTrigger : chartFiltersSummary).focus();
    return;
  }
  if (assetPickerOpen() && !document.getElementById('asset-picker-wrap').contains(event.target)) {
    setAssetPicker(false);
  }
});
document.addEventListener('keydown', event => {
  if (event.key === 'Escape' && assetPickerOpen()) setAssetPicker(false, true);
});


// ---- panel chrome: collapse (persisted) + maximise (transient) --------------
// Collapse folds a panel to its title row and survives reloads via localStorage.
// Maximise floats the panel over the page (Esc restores). The chart keeps
// working in both: autoSize re-measures whenever its container changes.
const PANELS_KEY = 'overseer.collapsed';
const collapsedPanels = new Set(JSON.parse(localStorage.getItem(PANELS_KEY) || '[]'));
let maxedPanel = null;

// One size control per panel: [+] makes it bigger (collapsed → normal →
// enlarged) and [−] smaller (enlarged → normal → collapsed). At either end
// the button that can't go further is disabled. Escape restores an enlarged
// panel; collapsed panels are remembered.
function refreshPanels() {
  document.querySelectorAll('[data-panel]').forEach(sec => {
    const id = sec.dataset.panel;
    const label = sec.dataset.panelLabel;
    const isMax = maxedPanel === id;
    const isCol = collapsedPanels.has(id) && !isMax;
    sec.querySelector('[data-panel-body]').classList.toggle('hidden', isCol);
    sec.classList.toggle('panel-collapsed', isCol);
    sec.classList.toggle('panel-maxed', isMax);
    const grow = sec.querySelector('[data-max]');
    const shrink = sec.querySelector('[data-collapse]');
    for (const [button, sign, atLimit, action] of [
      [grow, '+', isMax, isCol ? `Reopen ${label}` : isMax ? `${label} is enlarged` : `Enlarge ${label}`],
      [shrink, '−', isCol, isMax ? `Restore ${label}` : isCol ? `${label} is collapsed` : `Collapse ${label}`],
    ]) {
      button.textContent = sign;
      button.disabled = atLimit;
      button.title = action;
      button.setAttribute('aria-label', action);
    }
    shrink.setAttribute('aria-expanded', String(!isCol));
  });
}

document.addEventListener('click', e => {
  const btn = e.target.closest('[data-collapse],[data-max]');
  if (!btn || btn.disabled) return;
  const sec = btn.closest('[data-panel]');
  const id = sec.dataset.panel;
  const grow = btn.hasAttribute('data-max');
  if (grow) {
    if (collapsedPanels.has(id)) collapsedPanels.delete(id);
    else maxedPanel = id;
  } else if (maxedPanel === id) {
    maxedPanel = null;
  } else {
    collapsedPanels.add(id);
  }
  localStorage.setItem(PANELS_KEY, JSON.stringify([...collapsedPanels]));
  refreshPanels();
  // At a limit the pressed button is now disabled; keep focus on the control.
  if (btn.disabled) sec.querySelector(grow ? '[data-collapse]' : '[data-max]').focus();
});
document.addEventListener('keydown', e => {
  if (e.key === 'Escape' && maxedPanel) { maxedPanel = null; refreshPanels(); }
});
refreshPanels();

const syncChartFilters = Overseer.filtersFold(chartFilters, describeChartFilters);
dashboardFilters.bindSelect(hoursSelect, () => {
  syncChartFilters();
  loadActiveCharts();
  loadVolumeOiRatio();
});
// Its options, and the asset saved for them, come with the market.
dashboardFilters.bindSelect(document.getElementById('token'), () => {
  syncChartFilters();
  loadActiveCharts();
});
setMarket(market, false);
setMetric(chartMetric, false);
setDashboardView(dashboardView, false);
Overseer.poll(loadActiveCharts, 60);

// ---- market overview panels (venue volume + OI + carry spreads) -------------
function bar(label, value, max, color) {
  const w = max > 0 ? Math.max(1.5, value / max * 100) : 0;
  return `<div>
    <div class="mb-1 flex items-baseline justify-between gap-3 font-mono text-data">
      <span class="truncate text-body">${Fmt.escape(label)}</span>
      <span class="tabular-nums text-dim">${Fmt.usdCompact(value)}</span></div>
    <div class="h-1.5 rounded bg-panel2">
      <div class="h-1.5 rounded ${color ? '' : 'bg-dim/60'}"
           style="width:${w}%${color ? `;background-color:${color}` : ''}"></div></div>
  </div>`;
}

const ratioText = point => (point ? `${Fmt.number(point.ratio, 2)}×` : Fmt.DASH);

function renderVolumeOiRatio(payload) {
  if (!volumeOiChart) {
    volumeOiChart = createChart(document.getElementById('volume-oi-chart'), { rightPriceScale: { minimumWidth: 68 } });
    volumeOiReadout = legendReadout(volumeOiChart, document.getElementById('volume-oi-legend'),
      { empty: 'No venues reported' });
  }
  volumeOiHandles.forEach(series => volumeOiChart.removeSeries(series));
  const pointsOf = Object.fromEntries(payload.series.map(item => [item.exchange, item.points]));
  const venues = sortVenues(Object.keys(pointsOf));
  volumeOiHandles = venues.map(venue => {
    const series = volumeOiChart.addLineSeries({ ...LINE_OPTIONS, color: colorFor(venue), priceFormat: RATIO_FORMAT });
    series.setData(pointsOf[venue].map(point => ({ time: point.time, value: point.ratio })));
    return series;
  });
  if (venues.length) volumeOiChart.timeScale().fitContent();

  volumeOiReadout.set(venues.map(venue => ({
    label: labelFor(venue),
    color: colorFor(venue),
    shape: 'line',
    text: time => ratioText(rowAt(pointsOf[venue], time)),
  })));

  document.getElementById('volume-oi-empty').classList.toggle('hidden', venues.length > 0);

  const latest = venues
    .map(venue => [venue, pointsOf[venue].at(-1).ratio])
    .sort((a, b) => b[1] - a[1]);
  document.getElementById('volume-oi-summary').textContent = latest.length
    ? `Latest volume to open interest ratios. ${latest.map(
        ([venue, ratio]) => `${labelFor(venue)} ${Fmt.number(ratio, 2)} times`
      ).join(', ')}.`
    : 'No volume to open interest ratio history is available.';
}

async function loadVolumeOiRatio({ refresh = null } = {}) {
  if (dashboardView !== 'overview') return;
  const requestId = ++volumeOiRequest;
  const status = document.getElementById('volume-oi-status');
  status.innerHTML = `Loading${CURSOR_HTML}`;
  const { hours } = chartWindow();
  try {
    const payload = await Overseer.requestJSON(
      `/api/volume-oi-ratio?${new URLSearchParams({ hours })}`,
      { refresh },
    );
    if (requestId !== volumeOiRequest) return;
    renderVolumeOiRatio(payload);
    const step = payload.bucket_minutes;
    status.textContent = `${step < 60 ? `${step}m` : `${step / 60}h`} buckets`;
    payload.series.length
      ? dashboardState.ready('volume-oi')
      : dashboardState.empty(
          'No volume/OI ratio history for this window. Choose a longer window.',
          'volume-oi',
        );
  } catch (error) {
    if (requestId !== volumeOiRequest) return;
    status.textContent = 'Unavailable';
    dashboardState.error('Volume/OI ratio', loadVolumeOiRatio, 'volume-oi');
  }
}

async function loadVenueVolume({ refresh = null } = {}) {
  try {
    const vv = await Overseer.requestJSON('/api/venue-volume', { refresh });
    const latest = vv.latest.sort((a, b) => b.total - a.total);
    const max = latest[0]?.total || 0;
    const cexTotal = latest.filter(v => ['binance','bybit'].includes(v.exchange))
                           .reduce((s, v) => s + v.total, 0);
    const all = latest.reduce((s, v) => s + v.total, 0);
    document.getElementById('cex-share').textContent =
      all ? Fmt.percent(cexTotal / all * 100, 1) : Fmt.DASH;
    document.getElementById('vol-bars').innerHTML = latest.length
      ? latest.map(v => bar(labelFor(v.exchange), v.total, max, colorFor(v.exchange))).join('')
      : `<div class="empty-state"><p class="empty-state-title">No venue volume yet</p>
           <p class="empty-state-hint">Daily totals arrive after 00:37 UTC.</p></div>`;
    dashboardState.ready('venue-volume');
  } catch (error) {
    dashboardState.error('Venue-volume summary', loadVenueVolume, 'venue-volume');
  }
}

async function loadOpenInterest({ refresh = null } = {}) {
  try {
    const fu = await Overseer.requestJSON('/api/funding', { refresh });
    const oi = Object.entries(fu).map(([coin, rows]) => [coin,
        rows.reduce((s, r) => s + (r.oi_notional || 0), 0)])
      .filter(([, v]) => v > 0).sort((a, b) => b[1] - a[1]);
    const oimax = oi[0]?.[1] || 0;
    document.getElementById('oi-bars').innerHTML = oi.length
      ? oi.map(([c, v]) => bar(c, v, oimax)).join('')
      : `<div class="empty-state"><p class="empty-state-title">No open interest yet</p>
           <p class="empty-state-hint">Perp venues have not reported open interest.</p></div>`;
    dashboardState.ready('open-interest');
  } catch (error) {
    dashboardState.error('Open-interest summary', loadOpenInterest, 'open-interest');
  }
}

async function loadOverview(options) {
  if (dashboardView !== 'overview') return;
  await Promise.all([loadVenueVolume(options), loadOpenInterest(options), loadVolumeOiRatio(options)]);
}

Overseer.poll(loadOverview, 300);

// ---- basis snapshot: same-venue spot/perp pairs, latest bar -----------------
async function loadBasis({ refresh = null } = {}) {
  if (dashboardView !== 'overview') return;
  const shown = SERIES.filter(s => s.exchange === 'binance' && s.market_type === 'spot'
    && SERIES.some(p => p.market_type === 'perp' && p.exchange === s.exchange && p.symbol === s.symbol)).slice(0, 8);
  try {
    const results = await Promise.all(shown.map(async p => {
      const qs = new URLSearchParams({ spot_exchange: p.exchange, spot_symbol: p.symbol,
        perp_exchange: p.exchange, perp_symbol: p.symbol, interval: '1m', limit: 1 });
      const d = await Overseer.requestJSON(`/api/basis?${qs}`, { refresh });
      return d.length ? { symbol: p.symbol, bps: d[d.length-1].basis_pct * 100 } : null;
    }));
    const rows = results.filter(Boolean).sort((a, b) => Math.abs(b.bps) - Math.abs(a.bps));
    document.getElementById('basis-rows').innerHTML = rows.length
      ? rows.map(r => `<tr>
          <td class="font-mono text-body">${Fmt.escape(r.symbol)}</td>
          <td class="num ${r.bps > 0 ? 'text-gain' : r.bps < 0 ? 'text-loss' : 'text-body'}">${
            Fmt.number(r.bps, 1, { sign: true })}</td></tr>`).join('')
      : '<tr><td colspan="2" class="empty-cell">No paired spot and perp bars yet.</td></tr>';
    dashboardState.ready('basis-snapshot');
  } catch (error) {
    dashboardState.error('Basis snapshot', loadBasis, 'basis-snapshot');
  }
}


Overseer.poll(loadBasis, 60);
['vol-bars', 'oi-bars', 'basis-scroll']
  .forEach(id => Overseer.scrollFade(document.getElementById(id)));
})();
