/* Phonos Shell — arrow at the bottom of the UI opens a terminal into the user's own
 * resettable Linux container (see phonos_app/routes/api_shell.py). Admins only.
 * xterm.js is loaded from the CDN on first open, like socket.io and Chart.js. */
(function () {
  'use strict';
  if (window.PhonosShell) return;

  const XTERM_JS = 'https://cdn.jsdelivr.net/npm/@xterm/xterm@5.5.0/lib/xterm.js';
  const XTERM_CSS = 'https://cdn.jsdelivr.net/npm/@xterm/xterm@5.5.0/css/xterm.css';
  const FIT_JS = 'https://cdn.jsdelivr.net/npm/@xterm/addon-fit@0.10.0/lib/addon-fit.js';
  const SIO_JS = 'https://cdn.socket.io/4.7.2/socket.io.min.js';
  const H_KEY = 'phonos.shell.height';
  const MIN_H = 120;

  const t = (key, fallback, vars) => {
    try {
      const v = window.i18n && window.i18n.t ? window.i18n.t('shell.' + key, vars) : null;
      if (v && v !== 'shell.' + key) return v;
    } catch (_) { /* ignore */ }
    return fallback;
  };

  const loaded = {};
  function loadScript(src) {
    if (!loaded[src]) {
      loaded[src] = new Promise((resolve, reject) => {
        const s = document.createElement('script');
        s.src = src; s.async = true; s.crossOrigin = 'anonymous';
        s.onload = resolve; s.onerror = () => reject(new Error('Could not load ' + src));
        document.head.appendChild(s);
      });
    }
    return loaded[src];
  }
  function loadCss(href) {
    if (document.querySelector('link[data-pshell="' + href + '"]')) return;
    const l = document.createElement('link');
    l.rel = 'stylesheet'; l.href = href; l.dataset.pshell = href; l.crossOrigin = 'anonymous';
    document.head.appendChild(l);
  }

  function csrf() {
    return (window.PHONOS_CONFIG && window.PHONOS_CONFIG.csrfToken)
      || document.querySelector('meta[name="csrf-token"]')?.content
      || document.querySelector('input[name="csrf_token"]')?.value || '';
  }

  const root = document.documentElement;
  let toggle, drawer, termEl, stateEl, term, fit, socket, opened = false, started = false;

  function setState(state, label) {
    if (!stateEl) return;
    stateEl.dataset.state = state;
    stateEl.querySelector('.pshell-state-label').textContent = label;
  }

  function applyHeight(px) {
    const max = Math.round(window.innerHeight * 0.85);
    const h = Math.max(MIN_H, Math.min(max, Math.round(px)));
    root.style.setProperty('--pshell-h', h + 'px');
    return h;
  }

  function build() {
    toggle = document.createElement('button');
    toggle.type = 'button';
    toggle.className = 'pshell-toggle';
    toggle.setAttribute('aria-controls', 'pshell-drawer');
    toggle.setAttribute('aria-expanded', 'false');
    toggle.title = t('toggle', 'Terminal (Ctrl+`)');
    toggle.setAttribute('aria-label', t('toggleAria', 'Open the Phonos terminal'));
    toggle.innerHTML = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" '
      + 'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M6 15l6-6 6 6"/></svg>';
    toggle.addEventListener('click', () => (opened ? close() : open()));

    drawer = document.createElement('section');
    drawer.id = 'pshell-drawer';
    drawer.className = 'pshell-drawer';
    drawer.setAttribute('role', 'region');
    drawer.setAttribute('aria-label', t('title', 'Phonos Shell'));
    drawer.innerHTML =
      '<div class="pshell-grip" title="' + t('resize', 'Drag to resize') + '"></div>'
      + '<div class="pshell-bar">'
      + '  <span class="pshell-title">' + t('title', 'Phonos Shell') + '</span>'
      + '  <span class="pshell-state" data-state="idle"><span class="pshell-dot"></span>'
      + '    <span class="pshell-state-label">' + t('stateIdle', 'not started') + '</span></span>'
      + '  <span class="pshell-hint">· ' + t('hint', 'type phonos help') + '</span>'
      + '  <span class="pshell-spacer"></span>'
      + '  <button type="button" class="pshell-btn" data-act="reconnect">' + t('reconnect', 'Reconnect') + '</button>'
      + '  <button type="button" class="pshell-btn" data-act="restart">' + t('restart', 'Restart') + '</button>'
      + '  <button type="button" class="pshell-btn pshell-btn--danger" data-act="reset">' + t('reset', 'Reset') + '</button>'
      + '  <button type="button" class="pshell-btn pshell-btn--icon" data-act="close" aria-label="'
      + t('close', 'Close') + '">&#x2715;</button>'
      + '</div>'
      + '<div class="pshell-term"></div>';
    termEl = drawer.querySelector('.pshell-term');
    stateEl = drawer.querySelector('.pshell-state');
    drawer.querySelector('.pshell-bar').addEventListener('click', (e) => {
      const act = e.target.closest('[data-act]')?.dataset.act;
      if (act === 'close') close();
      else if (act === 'reconnect') reconnect();
      else if (act === 'restart') lifecycle('restart');
      else if (act === 'reset') lifecycle('reset');
    });
    wireResize(drawer.querySelector('.pshell-grip'));

    document.body.appendChild(drawer);
    document.body.appendChild(toggle);
    const saved = parseInt(localStorage.getItem(H_KEY) || '', 10);
    applyHeight(saved > 0 ? saved : window.innerHeight * 0.25);
  }

  function wireResize(grip) {
    grip.addEventListener('pointerdown', (e) => {
      e.preventDefault();
      grip.setPointerCapture(e.pointerId);
      root.classList.add('pshell-resizing');
      const move = (ev) => { applyHeight(window.innerHeight - ev.clientY); refit(); };
      const up = () => {
        root.classList.remove('pshell-resizing');
        grip.removeEventListener('pointermove', move);
        grip.removeEventListener('pointerup', up);
        const h = parseInt(getComputedStyle(root).getPropertyValue('--pshell-h'), 10);
        if (h) localStorage.setItem(H_KEY, String(h));
        refit();
      };
      grip.addEventListener('pointermove', move);
      grip.addEventListener('pointerup', up);
    });
  }

  let fitTimer = null;
  function refit() {
    if (!fit || !opened) return;
    clearTimeout(fitTimer);
    fitTimer = setTimeout(() => {
      try { fit.fit(); } catch (_) { /* hidden */ }
      if (socket && socket.connected) socket.emit('resize', { cols: term.cols, rows: term.rows });
    }, 60);
  }

  async function ensureTerminal() {
    if (term) return;
    loadCss(XTERM_CSS);
    await loadScript(XTERM_JS);
    await loadScript(FIT_JS);
    if (typeof window.io !== 'function') await loadScript(SIO_JS);
    term = new window.Terminal({
      cursorBlink: true,
      fontFamily: '"JetBrains Mono", "Fira Code", Menlo, Consolas, monospace',
      fontSize: 13,
      scrollback: 5000,
      allowProposedApi: false,
      theme: { background: '#0d1015', foreground: '#d7dce4', cursor: '#10b981', selectionBackground: '#10b98155' },
    });
    fit = new window.FitAddon.FitAddon();
    term.loadAddon(fit);
    term.open(termEl);
    term.onData((d) => { if (socket && socket.connected) socket.emit('input', d); });
    window.addEventListener('resize', () => { applyHeight(parseInt(getComputedStyle(root).getPropertyValue('--pshell-h'), 10) || 0); refit(); });
  }

  function connect() {
    if (socket) { socket.removeAllListeners(); socket.disconnect(); }
    started = false;
    setState('starting', t('stateStarting', 'starting…'));
    socket = window.io('/shell', { transports: ['websocket', 'polling'], forceNew: true });
    socket.on('connect', () => {
      try { fit.fit(); } catch (_) { /* ignore */ }
      socket.emit('start', { cols: term.cols, rows: term.rows });
    });
    socket.on('output', (d) => term.write(d));
    socket.on('ready', () => { started = true; setState('ready', t('stateReady', 'connected')); term.focus(); });
    socket.on('exit', (info) => {
      started = false;
      const why = info && info.reason;
      setState('idle', why === 'reset' ? t('stateReset', 'reset — reconnect for a fresh box')
        : t('stateExited', 'session ended'));
      term.write('\r\n\x1b[2m[' + t('ended', 'session ended — press Reconnect') + ']\x1b[0m\r\n');
    });
    socket.on('shell_error', (e) => {
      setState('error', t('stateError', 'error'));
      term.write('\r\n\x1b[31m' + ((e && e.message) || 'Shell error') + '\x1b[0m\r\n');
    });
    socket.on('connect_error', () => setState('error', t('stateNoSocket', 'cannot reach Phonos')));
    socket.on('disconnect', () => { if (started) setState('idle', t('stateDisconnected', 'disconnected')); });
  }

  function reconnect() {
    if (!term) return;
    term.reset();
    connect();
  }

  async function lifecycle(kind) {
    if (kind === 'reset' && !window.confirm(t('confirmReset',
      'Reset the shell? The container and everything in its home folder are deleted and a fresh one is created. Phonos data (projects, jobs, files) is not touched.'))) {
      return;
    }
    setState('starting', kind === 'reset' ? t('stateResetting', 'resetting…') : t('stateRestarting', 'restarting…'));
    try {
      const r = await fetch('/api/shell/' + kind, {
        method: 'POST', credentials: 'same-origin',
        headers: { 'X-CSRF-Token': csrf(), 'Content-Type': 'application/json' }, body: '{}',
      });
      const data = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(data.message || ('HTTP ' + r.status));
      if (term) { term.reset(); connect(); }
    } catch (err) {
      setState('error', t('stateError', 'error'));
      if (term) term.write('\r\n\x1b[31m' + err.message + '\x1b[0m\r\n');
    }
  }

  async function open() {
    if (!toggle) build();
    opened = true;
    root.classList.add('pshell-open');
    toggle.setAttribute('aria-expanded', 'true');
    toggle.setAttribute('aria-label', t('closeAria', 'Close the Phonos terminal'));
    try {
      await ensureTerminal();
    } catch (err) {
      setState('error', t('stateNoXterm', 'terminal library could not load (offline?)'));
      return;
    }
    if (!socket || (!socket.connected && !started)) connect();
    setTimeout(() => { refit(); term.focus(); }, 220);
  }

  function close() {
    opened = false;
    root.classList.remove('pshell-open');
    if (toggle) {
      toggle.setAttribute('aria-expanded', 'false');
      toggle.setAttribute('aria-label', t('toggleAria', 'Open the Phonos terminal'));
      toggle.focus();
    }
  }

  document.addEventListener('keydown', (e) => {
    if (e.ctrlKey && !e.altKey && !e.metaKey && (e.key === '`' || e.code === 'Backquote')) {
      e.preventDefault();
      opened ? close() : open();
    } else if (e.key === 'Escape' && opened && e.shiftKey) {
      close();
    }
  });

  function init() { if (!toggle) build(); }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
  else init();

  window.PhonosShell = { open, close, reset: () => lifecycle('reset'), restart: () => lifecycle('restart') };
})();
