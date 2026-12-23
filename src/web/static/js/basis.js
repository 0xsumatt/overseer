/* Spot–perpetual basis page. */
(() => {
  const PCT_AXIS = chartPercentFormat(2);
  // Half opacity, so the bars sit behind the basis line.
  const FUNDING_UP = `${CHART_THEME.gain}80`;
  const FUNDING_DOWN = `${CHART_THEME.loss}80`;

  const chart = createChart(document.getElementById('chart'), {
    leftPriceScale: { visible: true },
  });
  const line = chart.addLineSeries({
    color: CHART_THEME.body, lineWidth: 2, priceFormat: PCT_AXIS, priceLineVisible: false,
  });
  const zero = chart.addLineSeries({ color: CHART_THEME.zero, lineWidth: 1, priceFormat: PCT_AXIS,
    priceLineVisible: false, lastValueVisible: false, crosshairMarkerVisible: false });
  const funding = chart.addHistogramSeries({ priceScaleId: 'left', priceFormat: PCT_AXIS });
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
          'Choose the same asset on both sides or a longer window.');
      } else {
        basisState.ready();
      }
      chart.timeScale().fitContent();
    } catch (error) {
      if (request === basisRequest) basisState.error('Basis data', load);
    }
  }
  // Go-to prompt (`basis eth`): save each leg's market for the asset as if
  // picked, keeping the leg's current exchange when it lists the asset.
  const commandArgs = Overseer.commandArgs();
  if (commandArgs) {
    const [wanted, ...extra] = commandArgs.assets;
    for (const id of wanted ? ['spot', 'perp'] : []) {
      const control = document.getElementById(id);
      const exchange = (basisFilters.get(id) || control.value).split('|')[0];
      const options = [...control.options].filter(option => option.dataset.asset.toUpperCase() === wanted);
      const option = options.find(o => o.value.split('|')[0] === exchange) || options[0];
      if (option) basisFilters.set(id, option.value);
      else commandArgs.skip(`${wanted} has no ${id} market on Basis.`);
    }
    for (const other of extra) commandArgs.skip(`Basis shows one asset; ${other} was not applied.`);
    for (const venue of commandArgs.venues) commandArgs.skip(`Basis has no venue filter; ${VENUE_LABELS[venue]} was not applied.`);
  }
  for (const id of ['spot', 'perp', 'hours']) basisFilters.bindSelect(document.getElementById(id), load);
  Overseer.poll(load, 60);
})();
