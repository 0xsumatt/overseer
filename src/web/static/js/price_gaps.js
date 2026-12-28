/* Price gaps. The server writes every row, so there is one way to draw one.
 * Once a minute the page fetches itself and takes the readings newer than the
 * ones shown. A single row can be read live from the exchanges: on [check now],
 * and each minute for the first few rows with something left after costs, since
 * a gap can close long before the next stored reading. */
(() => {
  'use strict';

  const LIVE_ROWS = 3;
  const DROP_AFTER_MS = 15 * 60 * 1000;     // as the server does (LATEST)
  const body = document.getElementById('gap-rows');
  if (!body) return;
  const page = body.dataset.page;
  const count = document.getElementById('gap-count');

  const rowsIn = root => [...root.querySelectorAll('tr[data-asset]')];
  const rowOf = asset => body.querySelector(`tr[data-asset="${asset}"]`);
  const readAt = row => Number(row.dataset.at);
  const left = row => Number(row.dataset.left);

  // What markup alone cannot do: venue colours live in venues.js, and
  // [check now] is only offered where it works.
  function prepare(row) {
    row.querySelectorAll('[data-venue]').forEach(mark => {
      mark.style.color = colorFor(mark.dataset.venue);
    });
    row.querySelector('[data-check]').hidden = false;
    return row;
  }

  // Shows the newer of the two readings of each asset, best first. `whole` is
  // the full table: an asset missing from it goes once its reading is old.
  function show(fresh, { whole }) {
    const focused = document.activeElement?.closest?.('#gap-rows tr')?.dataset.asset;
    const shown = new Map(rowsIn(body).map(row => [row.dataset.asset, row]));
    const arrived = new Set();
    for (const row of fresh) {
      const asset = row.dataset.asset;
      arrived.add(asset);
      if (!shown.has(asset) || readAt(row) > readAt(shown.get(asset))) shown.set(asset, prepare(row));
    }
    const rows = [...shown.values()]
      .filter(row => !whole || arrived.has(row.dataset.asset) || Date.now() - readAt(row) < DROP_AFTER_MS)
      .sort((a, b) => left(b) - left(a));
    body.replaceChildren(...rows);
    count.textContent = `${rows.filter(row => left(row) > 0).length} with something left after costs`;
    if (focused) rowOf(focused)?.querySelector('[data-check]').focus({ preventScroll: true });
  }

  async function markup(url) {
    const response = await fetch(url, { cache: 'no-cache', signal: AbortSignal.timeout(20_000) });
    if (!response.ok) throw new Error(`${url} answered ${response.status}`);
    const holder = document.createElement('template');
    holder.innerHTML = await response.text();
    return rowsIn(holder.content);
  }

  async function check(asset) {
    const button = rowOf(asset)?.querySelector('[data-check]');
    if (!button || button.disabled) return;
    button.disabled = true;
    button.textContent = 'checking';
    try {
      show(await markup(`${page}/${asset}/now`), { whole: false });
    } catch (error) {
      button.disabled = false;
      button.textContent = 'try again';
    }
  }

  body.addEventListener('click', event => {
    const button = event.target.closest('[data-check]');
    if (button) void check(button.closest('tr').dataset.asset);
  });

  rowsIn(body).forEach(prepare);
  let loaded = true;                        // the page arrived with its table
  Overseer.poll(async () => {
    if (!loaded) show(await markup(page), { whole: true });
    loaded = false;
    for (const row of rowsIn(body).filter(row => left(row) > 0).slice(0, LIVE_ROWS)) {
      await check(row.dataset.asset);
    }
  }, 60);
})();
