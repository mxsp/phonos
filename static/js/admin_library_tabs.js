/* Model Library subtabs: Overview, Biotech, Ollama, Database, FyreFly Cloud.
 * Plugs into the hub: Object.assign(Hub, window.HubLibraryTabs(util)).
 *
 * The open subtab is remembered per browser and, inside the main app, part of the address
 * (#model-library/ollama), so it can be linked. Each area puts itself into window.PhonosLibraryAreas
 * (tab -> {open, close, summary}); the Overview asks every area for its summary tile(s).
 */
window.HubLibraryTabs = function (util) {
    'use strict';
    const { esc, T, $ } = util;
    const TABS = ['overview', 'biotech', 'ollama', 'cloud'];
    const KEY = 'phonos-library-tab';
    const HASH = '#model-library';
    let current = null;
    let tilesTimer = null;

    const areas = () => window.PhonosLibraryAreas || {};
    const embedded = () => !document.querySelector('.hub-shell');

    function wanted() {
        const linked = window.PhonosLibraryWanted || (location.hash.startsWith(HASH + '/') ? location.hash.slice(HASH.length + 1) : '');
        window.PhonosLibraryWanted = '';  // a link counts once; afterwards the last used subtab opens
        if (TABS.includes(linked)) return linked;
        try {
            const saved = localStorage.getItem(KEY);
            if (TABS.includes(saved)) return saved;
        } catch (e) { /* storage may be unavailable */ }
        return 'overview';
    }

    function remember(tab) {
        try { localStorage.setItem(KEY, tab); } catch (e) { /* ignore */ }
        // replaceState: switching a subtab is not a step in the browser history.
        if (embedded() && location.hash.split('/')[0] === HASH) {
            history.replaceState(history.state, '', `${location.pathname}${location.search}${HASH}/${tab}`);
        }
    }

    function show(tab, focus) {
        if (!TABS.includes(tab)) tab = 'overview';
        const bar = $('lib-tabs');
        if (!bar) return;  // a panel rendered by an older template
        const previous = current;
        current = tab;
        bar.querySelectorAll('[data-lib-tab]').forEach((b) => {
            const on = b.dataset.libTab === tab;
            b.setAttribute('aria-selected', String(on));
            b.tabIndex = on ? 0 : -1;
            if (on && focus) b.focus();
        });
        document.querySelectorAll('[data-lib-pane]').forEach((p) => { p.hidden = p.dataset.libPane !== tab; });
        remember(tab);
        if (previous && previous !== tab && areas()[previous] && areas()[previous].close) areas()[previous].close();
        if (areas()[tab] && areas()[tab].open) areas()[tab].open();
        if (tab === 'overview') loadTiles(); else clearTimeout(tilesTimer);
    }

    function tile(t) {
        return `<button type="button" class="hub-tile lib-tile ${esc(t.state || '')}" data-lib-goto="${esc(t.tab)}">
            <span class="hub-tile-label">${esc(t.label)}</span>
            <span class="hub-tile-value">${esc(t.value)}</span>
            <span class="hub-tile-sub">${esc(t.sub || '')}</span>
        </button>`;
    }

    /** One tile per area. An area that cannot answer says so; it never blocks the others. */
    async function loadTiles() {
        clearTimeout(tilesTimer);
        const box = $('lib-summary');
        if (!box || current !== 'overview') return;
        const list = TABS.filter((t) => areas()[t] && areas()[t].summary);
        const tiles = await Promise.all(list.map(async (tab) => {
            try {
                const found = await areas()[tab].summary();
                return [].concat(found).map((t) => Object.assign({ tab }, t));
            } catch (e) {
                return [{ tab, label: T('hub.library.tab.' + tab, tab), value: '—', sub: e.message, state: 'warn' }];
            }
        }));
        if (!$('lib-summary') || current !== 'overview') return;
        $('lib-summary').innerHTML = [].concat(...tiles).map(tile).join('');
        tilesTimer = setTimeout(() => {
            const panel = document.querySelector('[data-panel="models"]');
            if (panel && !panel.hidden) loadTiles();
        }, 20000);
    }

    function wire() {
        const panel = document.querySelector('[data-panel="models"]');
        if (!panel || panel.dataset.libWired) return;
        panel.dataset.libWired = '1';
        const dbTab = $('lib-tab-database');
        if (dbTab) dbTab.hidden = true;
        const dbPane = $('lib-pane-database');
        if (dbPane) dbPane.hidden = true;
        panel.addEventListener('click', (e) => {
            const tab = e.target.closest('[data-lib-tab]');
            if (tab) { show(tab.dataset.libTab); return; }
            const go = e.target.closest('[data-lib-goto]');
            if (go) { show(go.dataset.libGoto); $('lib-tabs').scrollIntoView({ block: 'nearest' }); }
        });
        $('lib-tabs').addEventListener('keydown', (e) => {
            const step = { ArrowRight: 1, ArrowLeft: -1 }[e.key];
            let next = null;
            if (step) next = TABS[(TABS.indexOf(current) + step + TABS.length) % TABS.length];
            else if (e.key === 'Home') next = TABS[0];
            else if (e.key === 'End') next = TABS[TABS.length - 1];
            if (!next) return;
            e.preventDefault();
            show(next, true);
        });
    }

    return {
        loadLibraryTabs() {
            if (!$('lib-tabs')) return;
            wire();
            current = null;
            show(wanted());
        },
        showLibraryTab(tab) { show(tab); },
        refreshLibraryTiles: loadTiles,
    };
};
