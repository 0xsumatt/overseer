/* Margin calculator: one live calculation per settings change. The server
 * captures books and margin rules for every venue; this page ranks and draws
 * them. One request runs at a time; a change made meanwhile is calculated
 * once it settles. */
(() => {
  'use strict';
  const $ = id => document.getElementById(id);
  const config = JSON.parse($('margin-config').textContent);
  const holdLabels = Object.fromEntries(config.holds);
  const inputs = {
    asset: $('margin-asset'), direction: $('margin-direction'), size: $('margin-size'), goal: $('margin-goal'),
    move: $('margin-move'), hold: $('margin-hold'), rate: $('margin-rate'),
    pairAsset: $('margin-pair-asset'), pairDirection: $('margin-pair-direction'), pairSize: $('margin-pair-size'),
  };
  const status = $('margin-status');
  const statusState = $('margin-status-state');
  const tbody = $('margin-rows');
  const table = $('margin-table');
  const refresh = $('margin-refresh');
  const pageState = Overseer.pageState();
  const filters = Overseer.filterState('margin');
  // Phones fold both toolbars behind one summary line.
  const syncFilters = Overseer.filtersFold($('margin-filters'), () => {
    const leg = (direction, asset, size) => {
      const value = amount(size);
      return `${direction[0].toUpperCase()}${direction.slice(1)} ${asset}${value === null ? '' : ` ${Fmt.usdCompact(value)}`}`;
    };
    const legs = [leg(inputs.direction.value, inputs.asset.value, inputs.size.value)];
    if (pairActive()) legs.push(leg(inputs.pairDirection.value, inputs.pairAsset.value, inputs.pairSize.value));
    const hours = Number(inputs.hold.value);
    return `${legs.join(' + ')} · survive ${inputs.move.value.trim()}% · ${hours ? `hold ${holdLabels[inputs.hold.value]}` : 'no hold'}`;
  });
  let controller = null;
  let queued = false;
  let generation = 0;

  const {node} = Overseer;
  const {supplied} = Fmt;
  // Capital and margin amounts in whole dollars; costs (digits = 2) in cents.
  const usd = (value, digits = 0) => Fmt.usd(value, digits);
  // Costs read as amounts paid. Money the position receives (funding, or a
  // total that funding outweighs) says "received" instead of showing as a
  // negative cost.
  function flow(value) {
    const numeric = Number(value);
    if (!supplied(value) || !Number.isFinite(numeric)) return {text: Fmt.DASH, received: false, zero: true};
    return {text: Fmt.usd(Math.abs(numeric), 2), received: numeric < 0, zero: Math.abs(numeric) < 0.005};
  }
  // The server sends fractions; Fmt.percent takes percentages.
  const percent = (fraction, digits = 2) => (supplied(fraction) ? Fmt.percent(Number(fraction) * 100, digits) : Fmt.DASH);
  // Margin rates without padding zeros: 1.2%, 0.33%, 2%.
  function rate(fraction) {
    const numeric = Number(fraction) * 100;
    return supplied(fraction) && Number.isFinite(numeric) ? `${numeric.toLocaleString('en-US', {maximumFractionDigits: 3})}%` : Fmt.DASH;
  }
  const feeText = takerBps => (supplied(takerBps) ? Fmt.feeBps(takerBps) : 'unknown, not zero');
  // A venue can charge each asset class its own rate (QFEX by class, Binance
  // and others a separate traditional-asset schedule).
  const assetClasses = Object.fromEntries(config.assets.map(item => [item.id, item.asset_class]));

  function pairActive() {
    return Boolean(inputs.pairAsset.value);
  }
  function syncControls() {
    inputs.pairDirection.disabled = !pairActive();
    inputs.pairSize.disabled = !pairActive();
    for (const option of inputs.pairAsset.options) option.disabled = option.value === inputs.asset.value;
    if (inputs.pairAsset.value === inputs.asset.value) inputs.pairAsset.value = '';
    // The fee settings show each venue's rates for the positions chosen.
    fees.setClasses([inputs.asset.value, pairActive() ? inputs.pairAsset.value : null].map(asset => assetClasses[asset]));
    syncFilters();
  }

  // Plain digits only: "100,000" and "$100k" are accepted as typed.
  function amount(text) {
    const cleaned = String(text).trim().toLowerCase().replace(/[$,\s]/g, '');
    const match = cleaned.match(/^(\d+(?:\.\d+)?)([km]?)$/);
    if (!match) return null;
    const value = Number(match[1]) * (match[2] === 'k' ? 1e3 : match[2] === 'm' ? 1e6 : 1);
    return Number.isFinite(value) ? value : null;
  }
  const inputError = (input, message) => Object.assign(new Error(message), {input});
  function requestBody() {
    const size = amount(inputs.size.value);
    const move = amount(inputs.move.value);
    const rate = inputs.rate.value.trim() ? amount(inputs.rate.value) : 0;
    if (size === null) throw inputError(inputs.size, 'Enter the size in USD, for example 100000 or 100k.');
    if (move === null || move < 0.1 || move > 100) {
      throw inputError(inputs.move, 'Enter the move to survive as a percentage from 0.1 to 100, for example 10.');
    }
    if (rate === null) throw inputError(inputs.rate, 'Enter the capital rate as a yearly percentage, for example 5.');
    const body = {
      position: {asset: inputs.asset.value, direction: inputs.direction.value, size: String(size)},
      move: String(move), hold_hours: Number(inputs.hold.value), rate: String(rate), rank: inputs.goal.value,
      fees: fees.changedTiers(), discounts: fees.changedDiscounts(),
    };
    if (pairActive()) {
      const pairSize = amount(inputs.pairSize.value);
      if (pairSize === null) throw inputError(inputs.pairSize, 'Enter the second position\'s size in USD.');
      body.pair = {asset: inputs.pairAsset.value, direction: inputs.pairDirection.value, size: String(pairSize)};
    }
    return body;
  }

  function describe(body) {
    const legs = [body.position, body.pair].filter(Boolean)
      .map(leg => `${leg.direction} ${leg.asset} ${usd(leg.size)}`).join(' + ');
    const survive = body.pair ? `survive ${body.move}% against each position` : `survive a ${body.move}% move`;
    const hold = Number(body.hold_hours) ? `hold ${holdLabels[body.hold_hours]}` : 'no hold';
    return `${legs} · ${survive} · ${hold}`;
  }
  // Status bar: a short value, plus an optional state with a tone. Phones drop
  // the lead ("Captured ") and a routine state ("7/8 ranked", the settings
  // while calculating) to keep the bar on one line; problems always show.
  function setStatus(state, value, detail = '', tone = '', lead = '') {
    status.replaceChildren(...(lead ? [node('span', lead, 'status-bar-wide')] : []), value);
    statusState.hidden = !detail;
    statusState.classList.toggle('status-bar-wide', state === 'ready' || state === 'loading');
    statusState.querySelector('[data-status-text]').textContent = detail;
    if (tone) statusState.dataset.tone = tone;
    else delete statusState.dataset.tone;
  }
  // Capital for the pair against each position held on its own: BULK's
  // portfolio margin saves (hedges) or adds (large legs at low leverage);
  // elsewhere a saving appears only when one leg's leverage cap leaves spare
  // collateral the other can use. Empty when they match.
  function offsetText(combined) {
    const offset = Number(combined.offset_usd);
    const alone = Number(combined.alone_usd);
    if (!alone || Math.abs(offset) < 0.005) return '';
    const share = Math.abs(offset) / alone;
    return `${offset > 0 ? '−' : '+'}${percent(share, share < 0.01 ? 1 : 0)} vs legs alone`;
  }
  function detailList(row, pair) {
    const list = node('dl', null, 'margin-detail-list');
    const line = (name, value) => list.append(node('dt', name), node('dd', value));
    for (const leg of row.legs) {
      // Sentence case: "Max leverage", or "Long BTC · max leverage" for a pair.
      const prefix = pair ? `${leg.direction} ${leg.asset} · ` : '';
      const labelText = text => {
        const whole = prefix + text;
        return whole[0].toUpperCase() + whole.slice(1);
      };
      line(labelText('max leverage'), `${Fmt.leverageCap(leg.max_leverage)} at this size`);
      line(labelText('maintenance now'), `${usd(leg.maintenance_usd)} · ${rate(leg.maintenance_rate)} of size`);
      line(labelText('loss at the move'), usd(leg.loss_usd));
      line(labelText('maintenance after the move'), usd(leg.moved_maintenance_usd));
      if (pair) line(labelText('capital on its own'), usd(leg.alone_usd));
      line(labelText('trading cost'), leg.estimate ? `${usd(leg.estimate.trading_cost_usd, 2)} · ${Fmt.bps(leg.estimate.trading_cost_bps)}` : Fmt.DASH);
      if (leg.funding) {
        const amount = flow(leg.estimate?.funding_usd);
        // Hundredths of a percent, so 0.05 reads 5, not 5.000000000000001.
        const spread = Math.round(Number(leg.funding.spread) * 10000) / 100;
        const kept = spread > 0 ? ` · after the venue's ${spread}% share of each payment` : '';
        line(labelText('funding'), leg.funding.unavailable ? `${leg.funding.unavailable}, not ranked`
          : amount.zero ? amount.text
            : `${amount.text} ${amount.received ? 'received' : 'paid'} · ${Fmt.bps(Math.abs(Number(leg.funding.cost_bps)))}${kept}`);
      }
    }
    const combined = row.combined;
    if (combined) {
      const parts = Number(combined.loss_usd) + Number(combined.moved_maintenance_usd);
      line('Capital needed', combined.capped
        ? `${usd(combined.capital_usd)}: the venue's minimum at its maximum leverage for this size`
        : Math.abs(Number(combined.capital_usd) - parts) < 0.02
          ? `${usd(combined.capital_usd)}: loss ${usd(combined.loss_usd)} plus maintenance after the move ${usd(combined.moved_maintenance_usd)}`
          : `${usd(combined.capital_usd)}: the most needed on the way, just before a lower bracket's maintenance applies`);
      line('Leverage', `${Fmt.leverage(combined.leverage)}: size ÷ capital needed`);
      if (pair) {
        line('Maintenance now', `${usd(combined.maintenance_usd)}${row.margin?.portfolio ? ', after portfolio offsets' : ''}`);
        const offset = offsetText(combined);
        line('Each position on its own', `${usd(combined.alone_usd)}${offset ? ` (pair ${offset})` : ''}`);
      } else {
        line('Liquidation', supplied(combined.liquidation_price)
          ? `${percent(combined.liquidation_move)} away, at ${priceText(Number(combined.liquidation_price))} ${row.legs[0].quote_currency}`
          : 'None: a fully funded long');
      }
    }
    // Each position's rate, where its asset class pays a different one.
    const legRates = new Set(row.legs.map(leg => leg.taker_bps));
    const discount = row.fee.discount ? ` · ${row.fee.discount.label}: ${row.fee.discount.level_label}` : '';
    line('Fee tier', `${row.fee.tier_label}${discount} · ${legRates.size > 1
      ? row.legs.map(leg => `${leg.asset} ${feeText(leg.taker_bps)}`).join(' · ')
      : feeText(row.legs[0]?.taker_bps)}`);
    if (row.margin) line('Margin rules', row.margin.source);
    const body = node('div', null, 'margin-detail-body');
    body.append(list);
    for (const note of row.margin?.notes || []) body.append(node('p', note, 'margin-detail-note'));
    if (row.error) body.append(node('p', row.error, 'margin-detail-note'));
    return body;
  }
  function renderRows(data, pair) {
    const key = row => Number(data.rank === 'cost' ? row.costs?.total_usd : row.combined?.capital_usd);
    const rows = [...data.venues].sort((a, b) => {
      const ranked = (b.status === 'ok') - (a.status === 'ok');
      return ranked || (a.status === 'ok' ? key(a) - key(b) : 0);
    });
    const note = (text, tone, className = 'margin-flow-note') => {
      const element = node('span', text, className);
      if (tone) element.dataset.tone = tone;
      return element;
    };
    tbody.replaceChildren(...rows.map(row => {
      const tr = node('tr');
      tr.dataset.best = String(row.best);
      const venue = node('th', null, 'sticky-col');
      venue.scope = 'row';
      // Line two: notes on the left, Details on the right; open details
      // drop below both.
      const meta = node('div', null, 'venue-meta');
      const notes = node('div', null, 'margin-venue-notes');
      // The row is the winner, so its mark sits with the venue rather than
      // widening the total column.
      if (row.best) notes.append(node('span', 'best', 'margin-best-mark'));
      if (row.margin?.portfolio) notes.append(node('span', 'portfolio margin', 'margin-portfolio-tag'));
      if (row.status !== 'ok') notes.append(node('span', statusLabel(row.status), 'margin-row-state'));
      const details = node('details');
      const summary = node('summary', 'Details', 'bracket-btn');
      summary.setAttribute('aria-label', `${labelFor(row.identity)} margin and cost details`);
      details.append(summary, detailList(row, pair));
      meta.append(notes, details);
      venue.append(venueHeading(row.identity, row.label), meta);
      const {combined, costs} = row;
      // The two answers first, then what each is made of.
      const [total, capital, trading, funding, capitalCost, leverage, maxLeverage, maintenance] = [
        null, combined && usd(combined.capital_usd),
        costs && usd(costs.trading_usd, 2), costs ? '' : null, costs && usd(costs.capital_usd, 2),
        combined && Fmt.leverage(combined.leverage), null, combined && usd(combined.maintenance_usd),
      ].map(text => node('td', text ?? Fmt.DASH, 'num'));
      const net = flow(costs?.total_usd);
      total.replaceChildren(node('span', net.text, 'margin-total-value'));
      if (net.received) total.append(note('received', 'gain'));
      if (costs) {
        total.append(node('span', Fmt.bps(Math.abs(Number(costs.total_bps))), 'margin-total-bps'));
        const paid = flow(costs.funding_usd);
        funding.append(node('span', paid.text, 'block'));
        if (!paid.zero) funding.append(paid.received ? note('received', 'gain') : note('paid'));
      }
      if (combined?.capped) capital.append(note('leverage cap', 'warning'));
      const offset = pair && combined ? offsetText(combined) : '';
      if (offset) capital.append(note(offset, Number(combined.offset_usd) > 0 ? 'gain' : 'loss', 'margin-offset'));
      // A pair's caps stack one per line, in the legend's order.
      maxLeverage.replaceChildren(...row.legs.map(leg => node('span', Fmt.leverageCap(leg.max_leverage), 'block')));
      tr.append(venue, total, capital, trading, funding, capitalCost, leverage, maxLeverage, maintenance);
      return tr;
    }));
  }
  function render(data, body) {
    renderRows(data, Boolean(body.pair));
    // Fee settings list the venues compared: those listing every position.
    fees.setVisible(data.venues.map(row => row.venue));
    $('margin-legend').replaceChildren(...[
      describe(body),
      data.rank === 'cost' ? 'ranked by total cost' : 'ranked by capital needed',
      Number(data.rate) ? `capital at ${Number(data.rate)}% a year` : 'capital rate 0%',
    ].map(text => node('span', text)));
    setStatus('ready', Fmt.time(data.completed_at),
      `${data.venues.filter(row => row.status === 'ok').length}/${data.venues.length} ranked`, 'fresh', 'Captured ');
    pageState.ready();
  }
  // Nothing is coming to fill the rows a first load opens with.
  function dropSkeleton() {
    if (tbody.querySelector('.skeleton')) tbody.replaceChildren();
  }
  // A mistake is the reader's to fix, not a failed load: say what to enter,
  // leaving the last results in place.
  function ask(message) {
    setStatus('invalid', 'Check settings', message, 'warning');
    pageState.ask(message);
    dropSkeleton();
  }
  async function calculate() {
    syncControls();
    for (const input of Object.values(inputs)) input.removeAttribute('aria-invalid');
    let body;
    try {
      body = requestBody();
    } catch (error) {
      error.input.setAttribute('aria-invalid', 'true');
      // Any calculation still running no longer matches the settings shown.
      generation++;
      ask(error.message);
      return;
    }
    for (const [name, input] of Object.entries(inputs)) filters.set(name, input.value);
    if (controller) {
      queued = true;
      return;
    }
    const current = ++generation;
    controller = new AbortController();
    table.setAttribute('aria-busy', 'true');
    refresh.setAttribute('aria-disabled', 'true');
    setStatus('loading', 'Calculating…', describe(body));
    try {
      const response = await fetch(config.endpoint, {
        method: 'POST', headers: {'Content-Type': 'application/json', Accept: 'application/json'},
        body: JSON.stringify(body), signal: controller.signal, cache: 'no-store', credentials: 'same-origin',
      });
      const data = await response.json();
      if (current !== generation || queued) return;
      if (response.status === 400) ask(data.error);       // a number out of range
      else if (response.ok) render(data, body);
      else throw new Error(typeof data.error === 'string' ? data.error : `Calculation failed (${response.status}).`);
    } catch (error) {
      if (current === generation && !queued) {
        setStatus('error', 'Calculation failed', error instanceof SyntaxError
          ? 'The calculator returned an unreadable response.' : (error.message || 'Calculation failed.'), 'error');
        pageState.error('Margin comparison', () => calculate());
        dropSkeleton();
      }
    } finally {
      controller = null;
      table.setAttribute('aria-busy', 'false');
      refresh.removeAttribute('aria-disabled');
      if (queued) {
        queued = false;
        calculate();
      }
    }
  }

  const fees = FeeSettings.create({
    container: $('margin-fee-controls'), summary: $('margin-fee-summary'), reset: $('margin-fee-reset'),
    schedules: config.fee_schedules, programs: config.discount_programs, identities: config.venue_identities,
    onChange: () => calculate(),
  });
  // Go-to prompt (`margin sol`): saves the first position's asset for the
  // restore below to pick up, as choosing it would; no pair from the prompt.
  const args = Overseer.commandArgs();
  if (args) {
    const [wanted, ...extra] = args.assets;
    if (wanted && [...inputs.asset.options].some(option => option.value === wanted)) filters.set('asset', wanted);
    else if (wanted) args.skip(`${wanted} is not on Margin calculator.`);
    for (const other of extra) args.skip(`Margin calculator takes one asset from the prompt; ${other} was not applied.`);
    for (const venue of args.venues) args.skip(`Margin calculator compares every venue; ${labelFor(venue)} was not applied.`);
  }
  for (const [name, input] of Object.entries(inputs)) {
    if (input.tagName === 'SELECT') filters.restoreSelect(input, name);
    else if (filters.get(name) !== null) input.value = filters.get(name);
  }
  for (const input of Object.values(inputs)) input.addEventListener('change', () => calculate());
  // Dimmed (aria-disabled) while a calculation runs; it keeps focus, unlike disabled.
  refresh.addEventListener('click', () => {
    if (refresh.getAttribute('aria-disabled') !== 'true') calculate();
  });
  calculate();
})();
