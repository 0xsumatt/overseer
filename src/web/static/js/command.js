/* Go-to-page command line. Ctrl+K (⌘K on a Mac), or / when not typing in a
 * field, opens a one-line prompt: type a page's path as the menu names it
 * (tools/trade_flow), a word of it (flow) or its initials (tf), then any
 * arguments the page takes (flow eth binance); Tab completes the page, or a
 * venue name once arguments start, Enter goes, Ctrl/⌘+Enter opens a new tab,
 * Esc closes. The commands are the site's own links, which base.html marks
 * with data-command (and data-command-args, what each takes): the menu's, plus
 * the footer's About, so the prompt offers exactly what the page does.
 * Arguments travel as ?args=…, which the page reads through
 * Overseer.commandArgs(). Loaded on every page. */
(() => {
  'use strict';

  const words = text => text.toLowerCase().split(/[^a-z0-9]+/).filter(Boolean);
  const commands = [];
  document.querySelectorAll('[data-command]').forEach(link => {
    const path = link.dataset.command;
    if (commands.some(command => command.path === path)) return;   // desktop and phone menus repeat links
    commands.push({
      path,
      url: link.getAttribute('href'),
      current: link.getAttribute('aria-current') === 'page',
      takes: (link.dataset.commandArgs || '').split(/\s+/).filter(Boolean),
      words: words(path),
      leaf: words(path.split('/').pop()),
    });
  });
  if (!commands.length) return;

  const mac = /Mac|iPhone|iPad/.test(navigator.userAgentData?.platform || navigator.platform || '');
  const shortcut = mac ? '⌘K' : 'Ctrl K';
  const USAGE = { asset: '[asset]', assets: '[asset…]', venue: '[venue]', venues: '[venue…]' };
  const TAKES = { asset: 'one asset', assets: 'assets', venue: 'one venue', venues: 'venues' };
  // Venue names as typed: risex, tradexyz. Overseer.parseArgs reads them back.
  const venueWords = () => Object.values(VENUE_LABELS).map(label => label.replace(/^hip3:/, '').toLowerCase());

  // Higher is better, 0 no match; ties keep menu order.
  function rank(command, terms) {
    if (!terms.length) return 1;
    const query = terms.join(' ');
    const full = command.words.join(' ');
    const leaf = command.leaf.join(' ');
    if (query === full || query === leaf) return 5;
    if (full.startsWith(query) || leaf.startsWith(query)) return 4;
    const letters = terms.join('');
    if (letters === command.leaf.map(word => word[0]).join('')) return 3;   // tf → trade_flow
    let at = 0;   // each term starts a later word: "wallets", "tr fl"
    if (terms.every(term => {
      while (at < command.words.length && !command.words[at].startsWith(term)) at += 1;
      return at++ < command.words.length;
    })) return 2;
    let found = 0;   // the letters in order anywhere: "trfl"
    for (const char of command.words.join('')) if (char === letters[found]) found += 1;
    return found === letters.length ? 1 : 0;
  }

  let root = null;
  let input = null;
  let list = null;
  let matches = [];
  let active = -1;
  let lastFocus = null;
  // Once a space follows the page word: the page it names, the words after
  // it and how Overseer.parseArgs reads them.
  let page = null;
  let rest = null;
  let args = null;
  let cycle = null;   // venue completion in progress
  const isOpen = () => Boolean(root) && !root.classList.contains('hidden');

  function build() {
    root = document.createElement('div');
    root.className = 'command-backdrop hidden';
    root.innerHTML = `
      <div class="popover command" role="dialog" aria-modal="true" aria-label="Go to page">
        <div class="command-line">
          <span class="command-prompt" aria-hidden="true">&gt;</span>
          <input class="command-input" type="text" role="combobox" aria-expanded="true"
                 aria-controls="command-options" aria-autocomplete="list" aria-label="Go to page"
                 placeholder="page and arguments, e.g. flow eth binance"
                 autocomplete="off" autocapitalize="off" spellcheck="false">
        </div>
        <div id="command-options" class="command-options scroll-thin scroll-fade" role="listbox" aria-label="Pages"></div>
        <p class="command-hint">↑↓ select · tab complete · enter go · esc close</p>
      </div>`;
    document.body.append(root);
    input = root.querySelector('input');
    list = root.querySelector('[role="listbox"]');
    Overseer.scrollFade(list);
    input.addEventListener('input', () => {
      cycle = null;
      update();
    });
    input.addEventListener('keydown', onKey);
    list.addEventListener('pointermove', event => {
      const option = event.target.closest('[role="option"]');
      if (option) select(Number(option.dataset.index), false);
    });
    // Options are links: a plain click navigates, a modified one opens a tab
    // and leaves the prompt open for another.
    list.addEventListener('click', event => {
      if (event.target.closest('[role="option"]') && !event.ctrlKey && !event.metaKey && !event.shiftKey) close(false);
    });
    root.addEventListener('pointerdown', event => {
      if (event.target === root) close();
    });
  }

  function update() {
    const text = input.value.trimStart();
    const space = text.search(/\s/);
    const head = space < 0 ? text : text.slice(0, space);
    const terms = words(head);
    matches = commands
      .map((command, index) => ({ command, index, score: rank(command, terms) }))
      .filter(match => match.score > 0)
      .sort((a, b) => b.score - a.score || a.index - b.index)
      .map(match => match.command);
    rest = space < 0 ? null : text.slice(space).trim();
    args = rest ? Overseer.parseArgs(rest) : null;
    page = rest === null ? null : matches[0] || null;
    const problem = page && args ? argsProblem(page, args) : null;
    if (rest !== null) matches = page && !problem ? [page] : [];
    active = terms.length && matches.length ? 0 : -1;
    list.scrollTop = 0;
    list.innerHTML = matches.length
      ? matches.map((command, index) => `
          <a id="command-option-${index}" class="command-option" role="option" data-index="${index}"
             href="${Fmt.escape(target(command))}" aria-selected="${index === active}">
            <span>${Fmt.escape(command.path)}</span>
            <span class="command-meta">${Fmt.escape(meta(command))}</span>
          </a>`).join('')
      : `<p class="command-empty" role="status">${Fmt.escape(problem || `command not found: ${head}`)}</p>`;
    if (active >= 0) input.setAttribute('aria-activedescendant', 'command-option-0');
    else input.removeAttribute('aria-activedescendant');
  }

  // Null when the page takes these arguments, else what it does take.
  function argsProblem(command, { assets, venues }) {
    const fits = (count, one, many) => count === 0 || command.takes.includes(many)
      || (count === 1 && command.takes.includes(one));
    if (fits(assets.length, 'asset', 'assets') && fits(venues.length, 'venue', 'venues')) return null;
    return command.takes.length
      ? `${command.path} takes ${command.takes.map(kind => TAKES[kind]).join(' and ')}`
      : `${command.path} takes no arguments`;
  }

  const target = command => (rest ? `${command.url}?${new URLSearchParams({ args: rest })}` : command.url);

  // The arguments as the page will read them; before any, what it takes.
  function meta(command) {
    if (args) {
      return [args.assets.join(', '), args.venues.map(key => VENUE_LABELS[key] || key).join(', ')]
        .filter(Boolean).join(' · ');
    }
    const usage = command.takes.map(kind => USAGE[kind]).join(' ');
    return command.current ? [usage, 'current page'].filter(Boolean).join(' · ') : usage;
  }

  // Tab on an argument completes a venue name; again, the next that fits,
  // as a shell does.
  function completeVenue() {
    if (!page?.takes.some(kind => kind.startsWith('venue'))) return;
    if (!cycle || input.value !== cycle.value) {
      const stem = /\S*$/.exec(input.value)[0];
      const names = venueWords().filter(name => name.startsWith(stem.toLowerCase()));
      if (!names.length) return;
      cycle = { base: input.value.slice(0, input.value.length - stem.length), names, index: -1 };
    }
    cycle.index = (cycle.index + 1) % cycle.names.length;
    cycle.value = cycle.base + cycle.names[cycle.index];
    input.value = cycle.value;
    update();
  }

  function select(index, scroll = true) {
    if (index === active) return;
    list.children[active]?.setAttribute('aria-selected', 'false');
    active = index;
    const option = list.children[active];
    option.setAttribute('aria-selected', 'true');
    input.setAttribute('aria-activedescendant', option.id);
    if (scroll) option.scrollIntoView({ block: 'nearest' });
  }

  function onKey(event) {
    if (event.isComposing) return;
    const count = matches.length;
    if (event.key === 'Tab' && rest !== null) {
      event.preventDefault();
      completeVenue();
    } else if (event.key === 'ArrowDown' || event.key === 'ArrowUp' || event.key === 'Tab') {
      event.preventDefault();
      if (!count) return;
      const step = event.key === 'ArrowUp' || (event.key === 'Tab' && event.shiftKey) ? -1 : 1;
      const moved = active < 0 ? (step > 0 ? 0 : count - 1) : (active + step + count) % count;
      if (event.key !== 'Tab') {
        select(moved);
        return;
      }
      // Tab completes the highlighted page; each further Tab moves on, as a
      // shell's menu completion does. Setting the value fires no input event,
      // so the list stays as typed.
      const next = active >= 0 && input.value !== matches[active].path ? active : moved;
      select(next);
      input.value = matches[next].path;
    } else if (event.key === 'Enter') {
      event.preventDefault();
      if (active < 0) return;
      const command = matches[active];
      if (event.ctrlKey || event.metaKey) {
        window.open(target(command), '_blank', 'noopener');
      } else if (command.current && !rest) {
        close();
      } else {
        close(false);   // closed before leaving, so Back does not return to an open prompt
        window.location.assign(target(command));
      }
    } else if (event.key === 'Escape') {
      event.preventDefault();
      event.stopPropagation();   // page Escape handlers (menus, maximised panels) stay put
      close();
    }
  }

  function open() {
    if (!root) build();
    if (isOpen()) return;
    lastFocus = document.activeElement;
    input.value = '';
    cycle = null;
    update();
    root.classList.remove('hidden');
    input.focus();
  }

  function close(restoreFocus = true) {
    if (!isOpen()) return;
    root.classList.add('hidden');
    input.blur();   // a hidden input can keep focus, and / would then count as typing
    if (restoreFocus && lastFocus?.isConnected) lastFocus.focus();
  }

  const typing = target => target instanceof HTMLElement
    && (target.isContentEditable || ['INPUT', 'TEXTAREA', 'SELECT'].includes(target.tagName));
  document.addEventListener('keydown', event => {
    if (event.isComposing || event.altKey) return;
    if ((event.ctrlKey || event.metaKey) && !event.shiftKey && (event.key === 'k' || event.key === 'K')) {
      event.preventDefault();
      if (isOpen()) close();
      else open();
    } else if (event.key === '/' && !event.ctrlKey && !event.metaKey && !isOpen() && !typing(event.target)) {
      event.preventDefault();
      open();
    }
  });

  document.querySelectorAll('[data-command-open]').forEach(button => {
    button.querySelector('kbd').textContent = shortcut;
    button.title = `Go to page (${shortcut} or /)`;
    button.classList.remove('hidden');
    button.addEventListener('click', open);
  });
})();
