/* Spot–perpetual basis page. */
(() => {
  const PCT_AXIS = chartPercentFormat(2);
  // Half opacity, so the bars sit behind the basis line.
  const FUNDING_UP = `${CHART_THEME.gain}80`;
  const FUNDING_DOWN = `${CHART_THEME.loss}80`;

  const chart = createChart(document.getElementById('chart'), {
    leftPriceScale: { visible: true },
  });
  const line = chart.addLineSeries({ ...LINE_OPTIONS, color: CHART_THEME.body, priceFormat: PCT_AXIS });
  const zero = chart.addLineSeries({ ...LINE_OPTIONS, color: CHART_THEME.zero, lineWidth: 1, priceFormat: PCT_AXIS,
    crosshairMarkerVisible: false });
  const funding = chart.addHistogramSeries({ priceScaleId: 'left', priceFormat: PCT_AXIS,
    priceLineVisible: false, lastValueVisible: false });
  const basisFilters = Overseer.filterState('basis');
  const basisState = Overseer.pageState();
  let basisRequest = 0;

  let basisRows = [];
  let fundingRows = [];
  const readout = legendReadout(chart, document.getElementById('basis-legend'));
  readout.set([
    { label: 'Basis %, right axis', color: CHART_THEME.body, shape: 'line',
      text: time => Fmt.signedPercent(rowAt(basisRows, time)?.basis_pct) },
    // Funding settles sparsely: the hovered value is the last settlement at or before the time.
    { label: 'Funding APR, perp leg, left axis', color: CHART_THEME.gain, shape: 'bar',
      text: time => Fmt.signedPercent(rowAtOrBefore(fundingRows, time)?.apr_pct) },
  ]);

  function setKpi(id, text, value = null) {
    const el = document.getElementById(id);
    el.textContent = text;
    el.classList.toggle('text-gain', value != null && value >= 0);
    el.classList.toggle('text-loss', value != null && value < 0);
  }

  function renderKpis(data, fdata, windowLabel) {
    const last = data.at(-1);
    setKpi('kpi-basis', Fmt.signedPercent(last?.basis_pct), last?.basis_pct);
    document.getElementById('kpi-basis-meta').textContent =
      last ? `Perp vs spot · ${Fmt.time(last.time, { seconds: false })}` : 'Perp vs spot';
    document.getElementById('kpi-sum-meta').textContent = `Over ${windowLabel}`;
    // Without a settlement all three read as a dash, not as zero.
    const count = fdata.length || null;
    const cum = count && fdata.reduce((sum, f) => sum + f.rate, 0) * 100;
    const avg = count && fdata.reduce((sum, f) => sum + f.apr_pct, 0) / count;
    setKpi('kpi-apr', Fmt.signedPercent(avg), avg);
    setKpi('kpi-sum', Fmt.signedPercent(cum), cum);
    setKpi('kpi-count', Fmt.number(count, 0));
  }

  async function load({ refresh = null } = {}) {
    const request = ++basisRequest;
    const [se, ss] = document.getElementById('spot').value.split('|');
    const [pe, ps] = document.getElementById('perp').value.split('|');
    const hoursSelect = document.getElementById('hours');
    const hours = hoursSelect.value;
    const windowLabel = hoursSelect.selectedOptions[0].textContent;
    // One row per minute of the window, plus an hour of slack (the server caps a week).
    const qs = new URLSearchParams({
      spot_exchange: se, spot_symbol: ss, perp_exchange: pe, perp_symbol: ps,
      interval: '1m', hours, limit: Number(hours) * 60 + 60,
    });
    const fqs = new URLSearchParams({ exchange: pe, symbol: ps, hours });
    document.getElementById('basis-pair').textContent = `${labelFor(se)} ${ss} vs ${labelFor(pe)} ${ps}`;
    basisState.loading('Loading basis and funding history');
    try {
      const [data, fdata] = await Promise.all([
        Overseer.requestJSON(`/api/basis?${qs}`, { refresh }),
        Overseer.requestJSON(`/api/funding-history?${fqs}`, { refresh }),
      ]);
      if (request !== basisRequest) return;
      basisRows = data;
      fundingRows = fdata;
      line.setData(data.map(d => ({ time: d.time, value: d.basis_pct })));
      zero.setData(data.map(d => ({ time: d.time, value: 0 })));
      funding.setData(fdata.map(f => ({
        time: f.time, value: f.apr_pct,
        color: f.apr_pct >= 0 ? FUNDING_UP : FUNDING_DOWN,
      })));
      renderKpis(data, fdata, windowLabel);
      readout.refresh();

      if (!data.length) {
        basisState.empty(`No overlapping prices for ${ss} spot and ${ps} perp in ${windowLabel}. ` +
          'Choose another exchange or a longer window.');
      } else {
        basisState.ready();
      }
      chart.timeScale().fitContent();
    } catch (error) {
      if (request === basisRequest) basisState.error('Basis data', load);
    }
  }
  // A leg's market for an asset, on the exchange the leg is on where that lists it.
  function marketFor(id, asset) {
    const control = document.getElementById(id);
    const exchange = (basisFilters.get(id) || control.value).split('|')[0];
    const options = [...control.options].filter(option => option.dataset.asset.toUpperCase() === asset.toUpperCase());
    return options.find(option => option.value.split('|')[0] === exchange) || options[0];
  }
  // Two assets have no basis: where the legs differ, brings the other to this one's.
  // The lists hold only assets that have both.
  function follow(id) {
    const other = document.getElementById(id === 'spot' ? 'perp' : 'spot');
    const { asset } = document.getElementById(id).selectedOptions[0].dataset;
    if (other.selectedOptions[0].dataset.asset === asset) return;
    other.value = marketFor(other.id, asset).value;
    basisFilters.set(other.id, other.value);
  }
  // Go-to prompt (`basis eth`): save each leg's market for the asset as if picked.
  const commandArgs = Overseer.commandArgs();
  if (commandArgs) {
    const [wanted, ...extra] = commandArgs.assets;
    const markets = wanted ? ['spot', 'perp'].map(id => [id, marketFor(id, wanted)]) : [];
    if (markets.every(([, market]) => market)) {
      for (const [id, market] of markets) basisFilters.set(id, market.value);
    } else {
      commandArgs.skip(`${wanted} has no spot market to compare its perps with.`);
    }
    for (const other of extra) commandArgs.skip(`Basis shows one asset; ${other} was not applied.`);
    for (const venue of commandArgs.venues) commandArgs.skip(`Basis has no venue filter; ${VENUE_LABELS[venue]} was not applied.`);
  }
  for (const id of ['spot', 'perp']) {
    basisFilters.bindSelect(document.getElementById(id), () => {
      follow(id);
      load();
    });
  }
  basisFilters.bindSelect(document.getElementById('hours'), load);
  follow('spot');     // a choice saved while the legs could still differ
  Overseer.poll(load, 60);
})();
