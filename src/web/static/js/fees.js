/* Fee settings: one table with each venue's tier and token discount, shared by
 * the execution and margin pages (format.js and venues.js load first). Rates
 * follow the asset classes in view; a capture can supply the rate one market
 * actually pays, such as trade[XYZ]'s growth-mode tenth. Choices live in page
 * memory only. */
const FeeSettings = (() => {
  'use strict';
  const supplied = value => value !== null && value !== undefined && value !== '';
  const known = value => supplied(value) && Number.isFinite(Number(value));
  const node = (tag, text, className) => {
    const element = document.createElement(tag);
    if (text !== undefined && text !== null) element.textContent = String(text);
    if (className) element.className = className;
    return element;
  };
  const plural = (count, word) => `${count} ${word}${count === 1 ? '' : 's'}`;

  // A tier's rate for one asset class: the class's own rate where the venue
  // publishes one, otherwise the tier's rate for every market.
  function tierRate(tier, assetClass) {
    const rates = tier?.class_taker_bps || {};
    return assetClass in rates ? rates[assetClass] : tier?.taker_bps;
  }
  // The venue's own page, not a copy of it: schedules change, and the page
  // is the current version. The title says when the rates here were checked.
  function docLink(url, text, title) {
    let parsed = null;
    try {
      parsed = new URL(url);
    } catch (_) { /* an unusable URL reads as unavailable */ }
    if (parsed?.protocol !== 'https:') return node('span', 'no source', 'fee-none');
    const link = node('a', text, 'bracket-btn');
    link.href = parsed.href;
    link.target = '_blank';
    link.rel = 'noopener noreferrer';
    link.title = title;
    link.setAttribute('aria-label', `${title} (opens in a new tab)`);
    return link;
  }

  /* container: where the table goes; summary: the disclosure's count;
   * reset: a button shown while anything differs from base; identities:
   * venue → identity key, for its colour and name; onChange: called after
   * any choice changes. */
  function create({container, summary, reset, schedules, programs, identities, onChange}) {
    const tiers = Object.create(null);
    const discounts = Object.create(null);
    for (const [venueId, schedule] of Object.entries(schedules)) tiers[venueId] = schedule.default_tier;
    for (const [programId, program] of Object.entries(programs)) discounts[programId] = program.default_level;
    const captured = new Map();
    const rows = new Map();
    let classes = ['crypto'];
    let visible = null;

    const nameOf = venueId => labelFor(identities[venueId] || venueId);
    const tierOf = venueId => schedules[venueId]?.tiers?.find(tier => tier.id === tiers[venueId]);
    const programOf = venueId => programs[schedules[venueId]?.discount?.program] || null;
    // A program can serve only some tiers: LIT staking, Lighter Premium.
    function serves(venueId) {
      const link = schedules[venueId]?.discount;
      return Boolean(programOf(venueId)) && (!link.tiers || link.tiers.includes(tiers[venueId]));
    }
    // The chosen level lowering this venue's rate at its tier, or null.
    function appliedLevel(venueId) {
      if (!serves(venueId)) return null;
      const programId = schedules[venueId].discount.program;
      const level = programs[programId].levels.find(item => item.id === discounts[programId]);
      return level && Number(level.discount_pct) ? level : null;
    }
    // A tier's rate for one class after the discount, rounded up as the venue rounds.
    function accountRate(venueId, assetClass) {
      const rate = tierRate(tierOf(venueId), assetClass);
      const level = appliedLevel(venueId);
      if (!level || !known(rate)) return rate;
      const value = Number(rate) * (100 - Number(level.discount_pct)) / 100;
      const unit = Number(schedules[venueId].discount.round_up_bps);
      return unit ? Math.ceil(Number((value / unit).toFixed(6))) * unit : value;
    }
    // A capture's rate holds while the choices it was made with do.
    function capturedRate(venueId) {
      const fee = captured.get(venueId);
      if (!fee || fee.tier !== tiers[venueId]) return undefined;
      if ((fee.discount?.level ?? null) !== (appliedLevel(venueId)?.id ?? null)) return undefined;
      return fee.taker_bps;
    }
    // What the venue charges for each asset class in view.
    function rates(venueId) {
      const live = capturedRate(venueId);
      if (live !== undefined) return [live];
      return [...new Set(classes.map(assetClass => accountRate(venueId, assetClass)))];
    }
    const ratesText = values => values.map(rate => (known(rate) ? Fmt.feeBps(rate) : 'unknown')).join(' / ');
    // Menus name the choice; the taker fee column shows what it costs.
    const levelOptionText = level => (Number(level.discount_pct) ? `${level.label} · −${level.discount_pct}%` : level.label);

    function renderRate(venueId) {
      const row = rows.get(venueId);
      const now = rates(venueId);
      const published = [...new Set(classes.map(assetClass => tierRate(tierOf(venueId), assetClass)))];
      row.rate.replaceChildren();
      // The tier's published rate, struck through, where a discount or the
      // market's own setting changes it.
      if (now.length === 1 && published.length === 1 && known(now[0]) && known(published[0])
          && Math.abs(Number(now[0]) - Number(published[0])) > 1e-9) {
        row.rate.append(node('s', Fmt.feeBps(published[0]).replace(/ bps$/, ''), 'fee-was'), ' ');
      }
      row.rate.append(node('span', ratesText(now), 'fee-now'));
      const level = appliedLevel(venueId);
      const reasons = [
        level ? `${programOf(venueId).label}: ${level.discount_pct}% off` : null,
        capturedRate(venueId) !== undefined && schedules[venueId].market_fee_factor ? "this market's own fee setting" : null,
      ].filter(Boolean);
      row.rate.title = reasons.length ? `Published ${ratesText(published)}, after ${reasons.join(' and ')}` : '';
    }
    function renderDiscount(venueId) {
      const {discount} = rows.get(venueId);
      if (!discount) return;
      const on = serves(venueId);
      discount.disabled = !on;
      discount.value = on ? discounts[schedules[venueId].discount.program] : '';
      discount.title = on ? `${programOf(venueId).label}: ${discount.selectedOptions[0]?.textContent || ''}` : programOf(venueId).applies;
    }
    function renderTierTitle(venueId) {
      const {tier} = rows.get(venueId);
      if (tier instanceof HTMLSelectElement) tier.title = `${tierOf(venueId)?.label || ''} · tiers by ${schedules[venueId].tier_basis}`;
    }
    const isVisible = venueId => !visible || visible.has(venueId);
    function changedTiers() {
      return Object.fromEntries(Object.entries(tiers).filter(([venueId, tier]) => tier !== schedules[venueId].default_tier));
    }
    function changedDiscounts() {
      return Object.fromEntries(Object.entries(discounts).filter(([programId, level]) => level !== programs[programId].default_level));
    }
    function renderSummary() {
      const tierCount = Object.keys(changedTiers()).filter(isVisible).length;
      const discountCount = Object.keys(changedDiscounts()).filter(programId => [...rows.keys()].some(
        venueId => isVisible(venueId) && schedules[venueId].discount?.program === programId)).length;
      if (summary) {
        summary.textContent = [
          tierCount ? `${plural(tierCount, 'modified tier')}` : 'Base tiers',
          discountCount ? plural(discountCount, 'discount') : null,
        ].filter(Boolean).join(' · ');
      }
      if (reset) reset.hidden = !Object.keys(changedTiers()).length && !Object.keys(changedDiscounts()).length;
    }
    function renderAll() {
      for (const venueId of rows.keys()) {
        renderTierTitle(venueId);
        renderDiscount(venueId);
        renderRate(venueId);
      }
      renderSummary();
    }
    function changed() {
      renderAll();
      onChange?.();
    }

    function buildRow(venueId, tbody) {
      const schedule = schedules[venueId];
      const name = nameOf(venueId);
      const tr = node('tr');
      tr.dataset.venue = venueId;
      const venueCell = node('th', null, 'sticky-col fee-cell-venue');
      venueCell.scope = 'row';
      const heading = node('div', null, 'venue-heading');
      const dot = node('span', null, 'status-dot');
      dot.style.color = colorFor(identities[venueId] || venueId);
      dot.setAttribute('aria-hidden', 'true');
      const label = node('span', name, 'venue-name');
      label.title = schedule.label;
      heading.append(dot, label);
      venueCell.append(heading);

      const tierCell = node('td', null, 'fee-cell-tier');
      let tier;
      if (schedule.tiers.length > 1) {
        const shell = node('span', null, 'select-shell');
        tier = node('select', null, 'select select-polished');
        tier.setAttribute('aria-label', `${name} fee tier`);
        for (const item of schedule.tiers) {
          const option = node('option', item.label);
          option.value = item.id;
          tier.append(option);
        }
        tier.value = tiers[venueId];
        tier.addEventListener('change', () => {
          tiers[venueId] = tier.value;
          changed();
        });
        shell.append(tier);
        tierCell.append(shell);
      } else {
        tier = node('span', schedule.tiers[0]?.label || 'Unknown', 'fee-fixed');
        tierCell.append(tier);
      }

      const discountCell = node('td', null, 'fee-cell-discount');
      const program = programOf(venueId);
      let discount = null;
      if (program) {
        const programId = schedule.discount.program;
        const shell = node('span', null, 'select-shell');
        discount = node('select', null, 'select select-polished');
        discount.setAttribute('aria-label', `${name} ${program.label}`);
        // Shown, disabled, while the chosen tier gets no discount.
        if (schedule.discount.tiers) {
          const blocked = node('option', `${schedule.discount.tiers
            .map(id => schedule.tiers.find(item => item.id === id)?.label || id).join(' or ')} only`);
          blocked.value = '';
          blocked.hidden = true;
          discount.append(blocked);
        }
        for (const level of program.levels) {
          const option = node('option', levelOptionText(level));
          option.value = level.id;
          discount.append(option);
        }
        discount.addEventListener('change', () => {
          // One choice per program: every row it serves follows.
          discounts[programId] = discount.value;
          changed();
        });
        shell.append(discount);
        discountCell.append(shell);
      } else {
        discountCell.append(node('span', '—', 'fee-none'));
        discountCell.title = 'No token discount';
        discountCell.classList.add('fee-cell-empty');
      }

      const rate = node('td', null, 'num fee-rate');
      const docs = node('td', null, 'fee-docs');
      docs.append(docLink(schedule.source_url, 'fees', `${name} fee schedule, checked ${schedule.checked_at}`));
      if (program && program.source_url !== schedule.source_url) {
        docs.append(docLink(program.source_url, 'discount', `${program.label} terms, checked ${program.checked_at}`));
      }
      tr.append(venueCell, tierCell, discountCell, rate, docs);
      tbody.append(tr);
      rows.set(venueId, {tr, tier, discount, rate});
    }

    const table = node('table', null, 'data-table fee-table font-mono');
    const caption = node('caption', "Each venue's fee tier and token discount, and the taker fee they give", 'sr-only');
    const colgroup = node('colgroup');
    for (const className of ['fee-col-venue', 'fee-col-tier', 'fee-col-discount', 'fee-col-rate', 'fee-col-docs']) {
      colgroup.append(node('col', null, className));
    }
    const head = node('tr');
    const venueHead = node('th', 'Venue', 'sticky-col');
    const rateHead = node('th', 'Taker fee', 'num');
    const docsHead = node('th', 'Official', 'fee-docs');
    for (const cell of [venueHead, node('th', 'Tier'), node('th', 'Token discount'), rateHead, docsHead]) {
      cell.scope = 'col';
      head.append(cell);
    }
    const thead = node('thead');
    thead.append(head);
    const tbody = node('tbody');
    const order = Object.keys(schedules).sort((a, b) => nameOf(a).localeCompare(nameOf(b), undefined, {sensitivity: 'base'}));
    for (const venueId of order) buildRow(venueId, tbody);
    table.append(caption, colgroup, thead, tbody);
    container.replaceChildren(table);
    reset?.addEventListener('click', () => {
      for (const [venueId, schedule] of Object.entries(schedules)) tiers[venueId] = schedule.default_tier;
      for (const [programId, program] of Object.entries(programs)) discounts[programId] = program.default_level;
      for (const [venueId, row] of rows) if (row.tier instanceof HTMLSelectElement) row.tier.value = tiers[venueId];
      changed();
    });
    renderAll();

    return Object.freeze({
      // Live choices: venue → tier id, program → level id. Copy before keeping.
      tiers, discounts,
      changedTiers, changedDiscounts,
      // The history endpoint's ?fees= and ?discounts= values, empty at base.
      query() {
        const pairs = entries => Object.entries(entries).map(([key, value]) => `${key}:${value}`).join(',');
        return {fees: pairs(changedTiers()), discounts: pairs(changedDiscounts())};
      },
      // e.g. "4.5 bps fee", for one asset in view.
      rateText(venueId) {
        const [rate] = rates(venueId);
        return known(rate) ? `${Fmt.feeBps(rate)} fee` : 'Fee unknown';
      },
      // The asset classes whose rates the table shows; captures no longer apply.
      setClasses(list) {
        const chosen = [...new Set(list.filter(Boolean))];
        classes = chosen.length ? chosen : ['crypto'];
        captured.clear();
        renderAll();
      },
      // Venues listing what's in view; null shows every venue.
      setVisible(venueIds) {
        visible = venueIds ? new Set(venueIds) : null;
        for (const [venueId, row] of rows) row.tr.hidden = !isVisible(venueId);
        renderSummary();
      },
      // The fee a capture reports for one venue's market (execution page).
      setCaptured(venueId, fee) {
        if (!rows.has(venueId)) return;
        if (fee) captured.set(venueId, fee);
        else captured.delete(venueId);
        renderRate(venueId);
      },
    });
  }

  return Object.freeze({create, tierRate});
})();
