/* Go-to-page command line. Ctrl+K (⌘K on a Mac), or / when not typing in a
 * field, opens a one-line prompt: type a page's path as the menu names it
 * (tools/trade_flow), a word of it (flow) or its initials (tf); Tab completes,
 * Enter goes, Ctrl/⌘+Enter opens a new tab, Esc closes. The commands are the
 * navigation's own links, which base.html marks with data-command, so the
 * prompt offers exactly what the menu does. Loaded on every page by base.html. */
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
      words: words(path),
      leaf: words(path.split('/').pop()),
    });
  });
  if (!commands.length) return;

  const mac = /Mac|iPhone|iPad/.test(navigator.userAgentData?.platform || navigator.platform || '');
  const shortcut = mac ? '⌘K' : 'Ctrl K';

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
                 placeholder="go to page, e.g. tools/trade_flow"
                 autocomplete="off" autocapitalize="off" spellcheck="false">
        </div>
        <div id="command-options" class="command-options" role="listbox" aria-label="Pages"></div>
        <p class="command-hint">↑↓ select · tab complete · enter go · esc close</p>
      </div>`;
    document.body.append(root);
    input = root.querySelector('input');
    list = root.querySelector('[role="listbox"]');
    input.addEventListener('input', update);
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
    const terms = words(input.value);
    matches = commands
      .map((command, index) => ({ command, index, score: rank(command, terms) }))
      .filter(match => match.score > 0)
      .sort((a, b) => b.score - a.score || a.index - b.index)
      .map(match => match.command);
    active = terms.length && matches.length ? 0 : -1;
    list.innerHTML = matches.length
      ? matches.map((command, index) => `
          <a id="command-option-${index}" class="command-option" role="option" data-index="${index}"
             href="${Fmt.escape(command.url)}" aria-selected="${index === active}">
            <span>${Fmt.escape(command.path)}</span>
            <span class="command-meta">${command.current ? 'current page' : Fmt.escape(command.url)}</span>
          </a>`).join('')
      : `<p class="command-empty" role="status">command not found: ${Fmt.escape(input.value.trim())}</p>`;
    if (active >= 0) input.setAttribute('aria-activedescendant', 'command-option-0');
    else input.removeAttribute('aria-activedescendant');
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
    if (event.key === 'ArrowDown' || event.key === 'ArrowUp' || event.key === 'Tab') {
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
        window.open(command.url, '_blank', 'noopener');
      } else if (command.current) {
        close();
      } else {
        close(false);   // closed before leaving, so Back does not return to an open prompt
        window.location.assign(command.url);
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
