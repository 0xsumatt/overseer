/* Shared read-path reliability primitives for every dashboard page. */
(() => {
  'use strict';

  // An element with optional text (never read as markup) and class.
  function node(tag, text, className) {
    const element = document.createElement(tag);
    if (text !== undefined && text !== null) element.textContent = String(text);
    if (className) element.className = className;
    return element;
  }

  // `refresh` says how new an answer must be. By default the browser's own copy
  // will do, as when a filter changes back. 'server' asks the server, whose
  // cache every visitor shares (30 s for most endpoints): page loads and
  // scheduled refreshes, so database reads don't grow with visitors.
  // 'database' skips that cache too: [retry], the feed age and the live fills.
  const FETCH_CACHE = { server: 'no-cache', database: 'reload' };

  // Rejects when the answer is late, a failure or not JSON. Pages say which
  // data is missing, so no caller reads why.
  async function requestJSON(url, { timeoutMs = 12_000, refresh = null } = {}) {
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), timeoutMs);
    const headers = { Accept: 'application/json' };
    if (refresh === 'database') headers['Cache-Control'] = 'no-cache';
    try {
      const response = await fetch(url, {
        cache: FETCH_CACHE[refresh] ?? 'default',
        headers,
        signal: controller.signal,
      });
      if (!response.ok) throw new Error(`${url} answered ${response.status}`);
      return await response.json();
    } finally {
      clearTimeout(timeout);
    }
  }

  // One slot per page (rendered by the page_status() macro under the header).
  // Loading and empty are neutral; only failures are tinted, and only
  // failures offer a retry: retrying cannot conjure data that does not exist.
  function pageState() {
    const root = document.getElementById('page-status');
    const message = root.querySelector('[data-status-message]');
    const retry = root.querySelector('[data-status-retry]');
    const cursor = node('span', null, 'cursor');
    cursor.setAttribute('aria-hidden', 'true');
    const successes = new Map();
    const failures = new Map();
    const empties = new Map();

    function show(kind, text, retryAction = null) {
      root.className = 'notice mb-4';
      root.dataset.tone = kind === 'error' ? 'error' : 'info';
      root.dataset.state = kind;
      root.setAttribute('role', kind === 'error' ? 'alert' : 'status');
      message.textContent = text;
      if (kind === 'loading') message.append(cursor);
      retry.classList.toggle('hidden', !retryAction);
      retry.disabled = false;
      retry.onclick = () => {
        retry.disabled = true;
        retryAction({ refresh: 'database' });
      };
    }

    // The latest failure, else the latest gap, else nothing.
    function renderState() {
      const failure = [...failures.values()].at(-1);
      const empty = [...empties.values()].at(-1);
      if (failure) show('error', failure.text, failure.retryAction);
      else if (empty) show('empty', empty);
      else root.classList.add('hidden');
    }

    return {
      loading(text) {
        if (!successes.has('page') && !failures.size) show('loading', text);
      },
      ready(key = 'page') {
        successes.set(key, new Date());
        failures.delete(key);
        empties.delete(key);
        renderState();
      },
      // `text` should say what is missing and what to change, e.g.
      // "No trades for AAPL in 6h. Choose another asset or a longer window."
      empty(text, key = 'page') {
        successes.set(key, new Date());
        this.ask(text, key);
      },
      // What the reader must change before there is anything to load.
      ask(text, key = 'page') {
        failures.delete(key);
        empties.set(key, text);
        renderState();
      },
      error(resource, retryAction, key = 'page') {
        const lastSuccess = successes.get(key);
        const prior = lastSuccess
          ? ` Showing the last update from ${Fmt.time(lastSuccess)}.`
          : '';
        failures.set(key, {
          text: `${resource} could not be loaded.${prior}`,
          retryAction,
        });
        renderState();
      },
      // The load() of one part of the page: asks, then draws the answer unless a
      // newer call has begun meanwhile. draw() returns what to say where there is
      // nothing to show, as for empty().
      loader(resource, key, ask, draw) {
        let newest = 0;
        const load = async ({ refresh = null } = {}) => {
          const call = ++newest;
          try {
            const answer = await ask(refresh);
            if (call !== newest) return;
            const gap = draw(answer);
            if (gap) this.empty(gap, key);
            else this.ready(key);
          } catch (error) {
            if (call === newest) this.error(resource, load, key);
          }
        };
        return load;
      },
    };
  }

  const pollers = new Set();

  // The status bar's countdown to the next refresh of what is on screen.
  function renderScreenCheck() {
    const indicator = document.querySelector('[data-freshness]');
    if (!indicator) return;
    const listed = [...pollers].filter(poller => poller.listed);
    const nextAt = Math.min(...listed.map(poller => poller.nextAt ?? Infinity));

    let checkLabel;
    let checkTitle;
    if (listed.some(poller => poller.checking)) {
      checkLabel = 'Screen refreshing';
      checkTitle = 'Screen refresh in progress';
    } else if (Number.isFinite(nextAt)) {
      const delay = Fmt.age(Math.ceil((nextAt - Date.now()) / 1000));
      checkLabel = `Screen refresh in ${delay}`;
      checkTitle = `Next screen refresh in ${delay}`;
    } else {
      checkLabel = 'Screen refresh on demand';
      checkTitle = 'This screen refreshes on load or when its controls change';
    }

    indicator.querySelector('[data-freshness-check]').textContent = checkLabel;
    const ageLabel = indicator.querySelector('[data-freshness-label]').textContent;
    const stateLabel = indicator.querySelector('[data-freshness-state]').textContent;
    const description = `Market feed: ${ageLabel}. ${stateLabel}. ${indicator.dataset.healthTitle}. ${checkTitle}. `
      + 'This measures the newest bar across all markets, not every displayed series.';
    indicator.title = description;
    indicator.setAttribute('aria-label', description);
  }

  // Runs `callback` now and every `seconds`, telling it how far to reach
  // (requestJSON's `refresh`). A run that falls due while the page is hidden
  // waits until it shows. The status bar counts down to the next run unless
  // `listed` is false. Returns a function that brings the next run forward.
  function poll(callback, seconds, { refresh = 'server', listed = true } = {}) {
    const poller = { listed, checking: false, nextAt: null, due: false, resume };
    let timer = null;
    pollers.add(poller);

    async function run() {
      clearTimeout(timer);
      poller.nextAt = null;
      poller.due = document.hidden;
      poller.checking = !poller.due;
      renderScreenCheck();
      if (poller.due) return;
      try {
        await callback({ refresh });
      } catch (error) {
        console.error('Scheduled screen check failed', error);
      }
      poller.checking = false;
      poller.nextAt = Date.now() + seconds * 1000;
      renderScreenCheck();
      timer = setTimeout(run, seconds * 1000);
    }

    function resume() {
      if (document.hidden || poller.checking) return;
      if (poller.due || (poller.nextAt !== null && poller.nextAt <= Date.now())) void run();
    }

    void run();
    return () => {
      poller.due = true;
      resume();
    };
  }

  document.addEventListener('visibilitychange', () => {
    for (const poller of pollers) poller.resume();
  });

  // A page's saved filters, all strings. The later methods go through `this`,
  // so funding.js can put the address bar in front of get and set.
  function filterState(page) {
    const storageKey = `overseer.filters.${page}`;
    const values = Object.create(null);
    try {
      const saved = JSON.parse(localStorage.getItem(storageKey) || 'null');
      if (saved && typeof saved === 'object' && !Array.isArray(saved)) {
        for (const [name, value] of Object.entries(saved)) {
          if (typeof value === 'string') values[name] = value;
        }
      }
    } catch (error) {
      console.warn(`Could not restore ${page} filters`, error);
    }

    return Object.freeze({
      get: name => values[name] ?? null,
      set(name, value) {
        if (value == null) delete values[name];
        else values[name] = String(value);
        try {
          localStorage.setItem(storageKey, JSON.stringify(values));
        } catch (error) {
          console.warn(`Could not save ${page} filters`, error);
        }
      },
      getList(name) {
        try {
          const list = JSON.parse(this.get(name) || '[]');
          return Array.isArray(list) ? list.filter(value => typeof value === 'string') : [];
        } catch (error) {
          return [];
        }
      },
      setList(name, list) {
        this.set(name, JSON.stringify([...list]));
      },
      restoreSelect(select, name = select.id) {
        const saved = this.get(name);
        if ([...select.options].some(option => option.value === saved)) select.value = saved;
      },
      // Restores a select, then saves each change to it and calls onChange.
      bindSelect(select, onChange, name = select.id) {
        this.restoreSelect(select, name);
        select.addEventListener('change', () => {
          this.set(name, select.value);
          onChange();
        });
      },
    });
  }

  // ---- go-to prompt arguments (command.js) ---------------------------------
  // `funding binance risex bulk` opens /funding?args=binance+risex+bulk. A word
  // naming a venue (its key or label in any case: rise, RISEx) becomes that
  // venue's identity key (VENUE_LABELS); any other word is an asset,
  // upper-cased. Each page decides what the two mean for it.
  const squash = text => text.toLowerCase().replace(/[^a-z0-9]/g, '');
  const venueNames = new Map(Object.entries(VENUE_LABELS).flatMap(([key, label]) =>
    [key, label, label.replace(/^hip3:/, '')].map(name => [squash(name), key])));

  function parseArgs(text) {
    const assets = [];
    const venues = [];
    for (const word of text.split(/\s+/)) {
      if (!squash(word)) continue;
      const venue = venueNames.get(squash(word));
      const [list, value] = venue ? [venues, venue] : [assets, word.toUpperCase()];
      if (!list.includes(value)) list.push(value);
    }
    return { assets, venues };
  }

  // This page's prompt arguments, or null. Read once and taken out of the
  // address bar: the page saves what it applies, so a reload shows the same
  // and later changes are not overridden. skip(sentence) tells the reader an
  // argument was not applied and why, in one notice under the page header.
  function commandArgs() {
    const url = new URL(window.location.href);
    const text = url.searchParams.get('args');
    if (text === null) return null;
    url.searchParams.delete('args');
    window.history.replaceState(window.history.state, '', `${url.pathname}${url.search}${url.hash}`);
    const notice = node('div', null, 'notice mb-4');
    notice.dataset.tone = 'warning';
    notice.setAttribute('role', 'status');
    return Object.freeze({
      ...parseArgs(text),
      skip(sentence) {
        if (!notice.isConnected) document.getElementById('page-status').before(notice);
        notice.textContent = notice.textContent ? `${notice.textContent} ${sentence}` : sentence;
      },
    });
  }

  // Marks a scroll box (.scroll-fade) whose content continues past its
  // bottom edge, so CSS fades the last visible line instead of cutting a row
  // in half with no sign there is more. Follows scrolling, resizing and
  // re-rendered content.
  function scrollFade(box) {
    const update = () => {
      const more = box.scrollTop + box.clientHeight < box.scrollHeight - 2;
      box.dataset.more = String(more);
    };
    box.addEventListener('scroll', update, { passive: true });
    new ResizeObserver(update).observe(box);
    new MutationObserver(update).observe(box, { childList: true, subtree: true });
    update();
    return update;
  }

  // Drives a ui.filters() fold. On phones it is a disclosure (closed at
  // first, remembering what you chose); from 640px it is always open and CSS
  // dissolves it, so the filters sit on the page. describe() returns the
  // summary line ("BTC · buy · 24h"); call the returned function whenever a
  // filter changes.
  function filtersFold(details, describe) {
    const summary = details.querySelector(':scope > summary');
    const body = details.querySelector(':scope > .filters-body');
    const selection = details.querySelector('[data-filters-selection]');
    const desktop = window.matchMedia('(min-width: 640px)');
    let openOnPhone = false;
    function sync() {
      if (desktop.matches) {
        details.open = true;
        // The summary vanishes on desktop; keep keyboard focus somewhere real.
        if (document.activeElement === summary) {
          body.querySelector('input, select, button, [tabindex]')?.focus();
        }
      } else {
        // Never hide a control someone is using when the viewport narrows.
        if (body.contains(document.activeElement)) openOnPhone = true;
        details.open = openOnPhone;
      }
    }
    details.addEventListener('toggle', () => {
      if (!desktop.matches) openOnPhone = details.open;
    });
    desktop.addEventListener('change', sync);
    const update = () => { selection.textContent = describe(); };
    sync();
    update();
    return update;
  }

  // [dot, text, status-bar border]. A healthy feed keeps the neutral edge
  // every page's status bar has; only a problem colours the frame.
  const FRESHNESS_TONE = {
    checking: ['bg-faint', 'text-dim', 'border-line-soft'],
    fresh: ['bg-gain', 'text-gain', 'border-line-soft'],
    delayed: ['bg-warn', 'text-warn', 'border-warn/40'],
    stale: ['bg-loss', 'text-loss', 'border-loss/40'],
    error: ['bg-loss', 'text-loss', 'border-loss/40'],
  };

  // Pages with a status bar of their own have no feed indicator to run.
  function startFreshness() {
    const indicator = document.querySelector('[data-freshness]');
    if (!indicator) return;
    const banner = document.getElementById('stale-banner');
    const toned = [
      indicator.querySelector('[data-freshness-dot]'),
      indicator.querySelector('[data-freshness-status]'),
      indicator,
    ];

    let sample = null;   // the last answer: the bar's time, its age and when that was
    let checkFailed = false;
    let emptyData = false;

    function render() {
      const age = sample && sample.age + (performance.now() - sample.at) / 1000;
      const bar = sample && Fmt.dateTime(sample.lastTs);
      let state = 'checking';
      let title = 'Data freshness is being checked';
      let problem = '';

      if (!navigator.onLine) {
        state = 'error';
        title = 'This device is offline';
        problem = 'Freshness unavailable — this device is offline.';
      } else if (sample && checkFailed) {
        state = 'error';
        title = `Freshness check failed; last confirmed bar: ${bar}`;
        problem = `Freshness check failed — newest confirmed bar: ${bar}.`;
      } else if (sample) {
        state = age <= 120 ? 'fresh' : age <= 300 ? 'delayed' : 'stale';
        const description = { fresh: 'Fresh data', delayed: 'Data delayed', stale: 'Stale data' }[state];
        title = `${description}; newest bar: ${bar}`;
        if (state === 'stale') problem = `Data stale — newest bar: ${bar} (${Fmt.age(age)} old).`;
      } else if (checkFailed) {
        state = 'error';
        title = 'Freshness check failed';
        problem = 'Freshness unavailable — the newest bar could not be checked.';
      } else if (emptyData) {
        state = 'delayed';
        title = 'No market-data bars have been ingested';
        problem = 'No data yet — ingest has not written a bar.';
      }

      // A problem tints the status bar itself, so the frame never grows a
      // second strip; #stale-banner is a visually hidden live region that
      // announces the same message to screen readers.
      const urgent = problem && state !== 'delayed';
      if (problem) indicator.dataset.alert = urgent ? 'error' : 'warning';
      else delete indicator.dataset.alert;
      banner.setAttribute('role', urgent ? 'alert' : 'status');
      if (banner.textContent !== problem) banner.textContent = problem;

      indicator.dataset.state = state;
      indicator.dataset.healthTitle = title;
      indicator.querySelector('[data-freshness-label]').textContent = age === null
        ? emptyData && state !== 'error' ? 'No data yet' : 'Age unknown'
        : `${Fmt.age(age)} old`;
      indicator.querySelector('[data-freshness-state]').textContent = state === 'error'
        ? navigator.onLine ? 'Check failed' : 'Offline'
        : emptyData ? 'No bars'
        : { checking: 'Checking', fresh: 'Fresh', delayed: 'Delayed', stale: 'Stale' }[state];
      toned.forEach((element, part) => {
        element.classList.remove(...Object.values(FRESHNESS_TONE).map(tone => tone[part]));
        element.classList.add(FRESHNESS_TONE[state][part]);
      });
      renderScreenCheck();
    }

    async function check({ refresh }) {
      try {
        if (!navigator.onLine) throw new Error('This device is offline');
        const result = await requestJSON('/api/freshness', { timeoutMs: 8_000, refresh });
        emptyData = result.age_seconds === null;
        sample = emptyData ? null
          : { age: result.age_seconds, at: performance.now(), lastTs: result.last_ts };
        checkFailed = false;
      } catch (error) {
        checkFailed = true;
      }
      render();
    }

    render();
    const checkSoon = poll(check, 60, { refresh: 'database', listed: false });
    setInterval(render, 1_000);
    window.addEventListener('online', checkSoon);
    window.addEventListener('offline', render);
  }

  window.Overseer = Object.freeze({
    node,
    requestJSON,
    pageState,
    poll,
    filterState,
    parseArgs,
    commandArgs,
    scrollFade,
    filtersFold,
    startFreshness,
  });
})();
