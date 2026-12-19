/* Phonos Pandora — chat, tool catalog, context rail and settings.
 *
 * One script drives two surfaces:
 *   - the right-hand panel inside the Phonos SPA (data-agent-mode="panel")
 *   - the dedicated /agent page (data-agent-mode="page")
 *
 * All model text is rendered with textContent. Tool results are JSON shown in
 * <pre>; tool cards are built from escaped argument summaries. Nothing from the
 * model or a tool is ever inserted as HTML.
 */
(function () {
    'use strict';

    const body = document.body;
    const MODE = (body && body.dataset && body.dataset.agentMode) || 'panel';
    const ROOT = document.getElementById('phonos-agent-root');
    const CSRF = (document.querySelector('meta[name="csrf-token"]') || {}).content
        || (window.PHONOS_CONFIG && window.PHONOS_CONFIG.csrfToken) || '';
    const STORE_CHAT = 'phonos-agent-last-chat';
    const STORE_TAB = 'phonos-agent-tab';
    const DOCK_W = 300; // px of the right-hand sidebar with the plan and tools (keep in step with --pa-dock-w in agent.css)

    const state = {
        config: null,
        chats: [],
        chat: null,
        messages: [],
        tools: [],
        toolSummary: null,
        tab: localStorage.getItem(STORE_TAB) || 'chat',
        busy: false,
        autoScroll: true,
        streamSeq: 0,
        activeStreamChatId: null,
        detachedChatId: null,
        runningChatIds: {},
        chatsPollTimer: null,
        planSig: '',
        planFresh: false,   // a new plan arrived while the plan section was switched off
        dockToolOpen: {},   // tool call id -> expanded in the sidebar's tool list
        queue: [],
        abort: null,
        runTimer: null,
        streamText: '',
        streamEl: null,
        context: null,
        localJobCards: [],
        jobWatch: {}, // job_id -> live status of a job a model-run tool call started (see watchJob)
        live: false,
        autoSpeak: false,
        recognition: null,
        speaking: false,
        chatListEls: [],
        stageEls: {},
        // cowork (mxgpt parity)
        prefs: {},
        pendingPrefs: {},
        subCards: {},
        approvalCards: {},
        uiWaiting: {},      // page actions waiting for an approval: tool call id -> event
        setup: null,        // GET /setup: is a model connected, and who can connect one
        agentGraphOpen: false,
        graphCtrl: null,
        graphStats: { totalNodes: 0, totalEdges: 0, running: 0 },
        wsPath: localStorage.getItem('phonos-agent-ws-path') || '',
        wsFile: null,
        wsDirty: false,
        projects: [],
        projectId: (function () {
            const fromUrl = Number(new URLSearchParams(window.location.search).get('project'));
            if (fromUrl) return fromUrl;
            const stored = localStorage.getItem('phonos-agent-project');
            return stored === 'personal' ? null : (Number(stored) || null);
        })(),
    };

    // ---------------------------------------------------------------------
    // interface level: Simple (default) → Standard → Expert, plus single switches.
    // The server keeps the choice per user (/api/agent/ui); localStorage paints it first.
    // ---------------------------------------------------------------------
    const UI_STORE = 'phonos-agent-ui';
    const UI_LEVELS = ['simple', 'standard', 'expert'];
    const UI_DEFAULTS = {
        tool_detail: { simple: 'summary', standard: 'chips', expert: 'table' },
        thinking: { simple: false, standard: true, expert: true },
        turn_stats: { simple: false, standard: true, expert: true },
        routines: { simple: false, standard: true, expert: true },
        context_bar: { simple: false, standard: true, expert: true },
        composer_inline: { simple: false, standard: false, expert: true },
        auto_open_artifacts: { simple: true, standard: true, expert: true },
        model_label: { simple: false, standard: true, expert: true },
        baller_switch: { simple: false, standard: true, expert: true },   // Baller stays on; simple only hides the switch
        hindsight: { simple: false, standard: true, expert: true },
    };
    const UI_LABELS = {
        simple: ['Simple', 'Just the chat. Everything else stays out of the way.'],
        standard: ['Standard', 'Adds the workspace, workflows, context and the model\'s thinking.'],
        expert: ['Expert', 'Every tab, full tool tables, token usage and inline controls.'],
    };
    state.ui = (function () {
        try {
            const stored = JSON.parse(localStorage.getItem(UI_STORE) || 'null');
            if (stored && UI_LEVELS.indexOf(stored.level) >= 0) return { level: stored.level, overrides: stored.overrides || {}, frame_width: stored.frame_width, sidebar: stored.sidebar, rail: stored.rail };
        } catch (err) { /* ignore */ }
        return { level: 'simple', overrides: {} };
    })();

    function ui(key) {
        const overrides = (state.ui && state.ui.overrides) || {};
        if (Object.prototype.hasOwnProperty.call(overrides, key)) return overrides[key];
        const spec = UI_DEFAULTS[key];
        return spec ? spec[(state.ui && state.ui.level) || 'simple'] : undefined;
    }

    function levelRank(level) { return Math.max(0, UI_LEVELS.indexOf(level)); }

    // The sidebar panel, the project tab and the notebook show only the chat.
    function isCompact() { return MODE !== 'page' || (body && body.dataset && body.dataset.embedded === '1'); }

    function persistUi() {
        try { localStorage.setItem(UI_STORE, JSON.stringify(state.ui)); } catch (err) { /* ignore */ }
    }

    async function loadUi() {
        try {
            const data = await api('GET', '/ui');
            if (data && data.prefs) {
                // A server without the sidebar setting (not restarted yet) must not wipe the choice made here.
                if (!data.prefs.rail && state.ui && state.ui.rail) data.prefs.rail = state.ui.rail;
                state.ui = data.prefs;
                state.uiCatalog = data;
                persistUi();
            }
        } catch (err) { /* keep the local copy */ }
    }

    async function saveUi(patch) {
        const next = Object.assign({}, state.ui, patch || {});
        if (patch && patch.level && !patch.overrides) next.overrides = {};
        if (patch && patch.defaults) next.defaults = Object.assign({}, state.ui.defaults || {}, patch.defaults);
        if (patch && patch.overrides) next.overrides = Object.assign({}, state.ui.overrides || {}, patch.overrides);
        Object.keys(next.overrides || {}).forEach(function (k) { if (next.overrides[k] == null) delete next.overrides[k]; });
        state.ui = next;
        persistUi();
        applyUi();
        try {
            const data = await api('PUT', '/ui', patch);
            if (data && data.prefs) {
                if (!data.prefs.rail && state.ui.rail) data.prefs.rail = state.ui.rail;
                state.ui = data.prefs;
                persistUi();
            }
        } catch (err) { /* the local choice still applies on this computer */ }
    }

    // Re-render whatever depends on the level.
    function applyUi() {
        const root = document.getElementById('phonos-agent-root');
        if (root) root.dataset.level = (state.ui && state.ui.level) || 'simple';
        if (state.stageEls.layoutComposer) state.stageEls.layoutComposer();
        if (state.stageEls.renderTopTabs) state.stageEls.renderTopTabs();
        renderMessages();
        if (state.tab === 'settings' && state.stageEls.panels && state.stageEls.panels.settings) renderSettingsPanel(state.stageEls.panels.settings);
    }

    // A small floating menu anchored to its parent (which must be position: relative).
    function makePopover(className) {
        const panel = h('div', { class: 'pa-popover ' + (className || ''), hidden: true, role: 'dialog' });
        let onOutside = null;
        const api = {
            el: panel,
            open: function () {
                if (state.openPopover && state.openPopover !== api) state.openPopover.close();
                state.openPopover = api;
                panel.hidden = false;
                if (api.anchor) api.anchor.setAttribute('aria-expanded', 'true');
                if (api.onOpen) api.onOpen();
                setTimeout(function () {
                    onOutside = function (event) {
                        if (!panel.contains(event.target) && !(api.anchor && api.anchor.contains(event.target))) api.close();
                    };
                    document.addEventListener('mousedown', onOutside);
                }, 0);
            },
            close: function () {
                panel.hidden = true;
                if (state.openPopover === api) state.openPopover = null;
                if (api.anchor) api.anchor.setAttribute('aria-expanded', 'false');
                if (onOutside) document.removeEventListener('mousedown', onOutside);
                onOutside = null;
            },
            toggle: function () { if (panel.hidden) api.open(); else api.close(); },
        };
        panel.addEventListener('keydown', function (event) {
            if (event.key === 'Escape') { event.stopPropagation(); api.close(); if (api.anchor) api.anchor.focus(); }
        });
        return api;
    }

    // Segmented Simple / Standard / Expert control (used in Settings and the composer menu).
    function levelSwitch(small) {
        const wrap = h('div', { class: 'pa-level-switch' + (small ? ' is-small' : ''), role: 'radiogroup', 'aria-label': 'Interface level' });
        UI_LEVELS.forEach(function (level) {
            const active = state.ui.level === level;
            const btn = h('button', { type: 'button', role: 'radio', 'aria-checked': active ? 'true' : 'false',
                class: 'pa-level-btn' + (active ? ' is-active' : ''), title: UI_LABELS[level][1],
                onclick: function () { if (state.ui.level !== level) saveUi({ level: level }); } }, [h('span', { text: UI_LABELS[level][0] })]);
            wrap.appendChild(btn);
        });
        return wrap;
    }

    // ---------------------------------------------------------------------
    // tiny DOM helpers (no innerHTML for anything that came from a model)
    // ---------------------------------------------------------------------
    function h(tag, attrs, children) {
        const node = document.createElement(tag);
        if (attrs) {
            Object.keys(attrs).forEach(function (key) {
                const value = attrs[key];
                if (value == null || value === false) return;
                if (key === 'class') node.className = value;
                else if (key === 'text') node.textContent = value;
                else if (key === 'html') node.innerHTML = value; // static markup only
                else if (key === 'dataset') Object.keys(value).forEach(function (k) { node.dataset[k] = value[k]; });
                else if (key.indexOf('on') === 0 && typeof value === 'function') node.addEventListener(key.slice(2), value);
                else if (key === 'style' && typeof value === 'object') Object.assign(node.style, value);
                else node.setAttribute(key, value);
            });
        }
        (children || []).forEach(function (child) {
            if (child == null) return;
            node.appendChild(typeof child === 'string' ? document.createTextNode(child) : child);
        });
        return node;
    }

    function clear(node) {
        while (node && node.firstChild) node.removeChild(node.firstChild);
        return node;
    }

    function icon(name, size) {
        const paths = {
            spark: ['M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z'],
            chat: ['M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z'],
            tools: ['M14.7 6.3a1 1 0 0 0 0 1.4l1.6 1.6a1 1 0 0 0 1.4 0l3.77-3.77a6 6 0 0 1-7.94 7.94l-6.91 6.91a2.12 2.12 0 0 1-3-3l6.91-6.91a6 6 0 0 1 7.94-7.94l-3.76 3.76z'],
            close: ['M18 6L6 18', 'M6 6l12 12'],
            plus: ['M12 5v14', 'M5 12h14'],
            send: ['M22 2L11 13', 'M22 2l-7 20-4-9-9-4 20-7z'],
            stop: ['M6 6h12v12H6z'],
            clip: ['M21.44 11.05l-9.19 9.19a6 6 0 0 1-8.49-8.49l9.19-9.19a4 4 0 0 1 5.66 5.66l-9.2 9.19a2 2 0 0 1-2.83-2.83l8.49-8.48'],
            bolt:['M13 2L3 14h7l-1 8 10-12h-7l1-8z'],
            refresh: ['M23 4v6h-6', 'M1 20v-6h6', 'M3.51 9a9 9 0 0 1 14.85-3.36L23 10', 'M1 14l4.64 4.36A9 9 0 0 0 20.49 15'],
            external: ['M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6', 'M15 3h6v6', 'M10 14L21 3'],
            trash: ['M3 6h18', 'M8 6V4h8v2', 'M19 6l-1 14H6L5 6', 'M10 11v6', 'M14 11v6'],
            mic: ['M12 1a3 3 0 0 0-3 3v8a3 3 0 0 0 6 0V4a3 3 0 0 0-3-3z', 'M19 10v2a7 7 0 0 1-14 0v-2', 'M12 19v4'],
            speaker: ['M11 5L6 9H2v6h4l5 4V5z', 'M19.07 4.93a10 10 0 0 1 0 14.14', 'M15.54 8.46a5 5 0 0 1 0 7.07'],
            chevron: ['M6 9l6 6 6-6'],
            check: ['M20 6L9 17l-5-5'],
            file: ['M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z', 'M14 2v6h6', 'M8 13h8', 'M8 17h5'],
            warn: ['M12 9v4', 'M12 17h.01', 'M10.29 3.86L1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0z'],
            folder: ['M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z'],
            terminal: ['M4 17l6-6-6-6', 'M12 19h8'],
            memory: ['M9.5 2A2.5 2.5 0 0 1 12 4.5v15a2.5 2.5 0 0 1-4.96.44 2.5 2.5 0 0 1-2.96-3.08 3 3 0 0 1-.34-5.58 2.5 2.5 0 0 1 1.32-4.24 2.5 2.5 0 0 1 4.44-2.04z', 'M14.5 2A2.5 2.5 0 0 0 12 4.5v15a2.5 2.5 0 0 0 4.96.44 2.5 2.5 0 0 0 2.96-3.08 3 3 0 0 0 .34-5.58 2.5 2.5 0 0 0-1.32-4.24 2.5 2.5 0 0 0-4.44-2.04z'],
            undo: ['M3 7v6h6', 'M21 17a9 9 0 0 0-9-9 9 9 0 0 0-6 2.3L3 13'],
            users: ['M17 21v-2a4 4 0 0 0-4-4H5a4 4 0 0 0-4 4v2', 'M9 11a4 4 0 1 0 0-8 4 4 0 0 0 0 8z', 'M23 21v-2a4 4 0 0 0-3-3.87', 'M16 3.13a4 4 0 0 1 0 7.75'],
            list: ['M8 6h13', 'M8 12h13', 'M8 18h13', 'M3 6h.01', 'M3 12h.01', 'M3 18h.01'],
            upload: ['M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4', 'M17 8l-5-5-5 5', 'M12 3v12'],
            download: ['M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4', 'M7 10l5 5 5-5', 'M12 15V3'],
            shield: ['M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z'],
            pin: ['M12 17v5', 'M9 10.76V6h6v4.76l2 3.24H7z', 'M8 2h8'],
            save: ['M19 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h11l5 5v11a2 2 0 0 1-2 2z', 'M17 21v-8H7v8', 'M7 3v5h8'],
            graph: ['M6 6m-3 0a3 3 0 1 0 6 0a3 3 0 1 0 -6 0', 'M18 6m-3 0a3 3 0 1 0 6 0a3 3 0 1 0 -6 0', 'M12 18m-3 0a3 3 0 1 0 6 0a3 3 0 1 0 -6 0', 'M8.5 7.5L15.5 7.5', 'M7.5 8.6L10.8 15.4', 'M16.5 8.6L13.2 15.4'],
            gear: ['M12 15a3 3 0 1 0 0-6 3 3 0 0 0 0 6z', 'M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 1 1-4 0v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06A1.65 1.65 0 0 0 4.68 15a1.65 1.65 0 0 0-1.51-1H3a2 2 0 1 1 0-4h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06A1.65 1.65 0 0 0 9 4.68a1.65 1.65 0 0 0 1-1.51V3a2 2 0 1 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06A1.65 1.65 0 0 0 19.4 9a1.65 1.65 0 0 0 1.51 1H21a2 2 0 1 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z'],
            sidebar: ['M3 3h18v18H3z', 'M9 3v18'],
            expand: ['M15 3h6v6', 'M9 21H3v-6', 'M21 3l-7 7', 'M3 21l7-7'],
            dock: ['M4 14h6v6', 'M20 10h-6V4', 'M14 10l7-7', 'M3 21l7-7'],
            back: ['M19 12H5', 'M12 19l-7-7 7-7'],
            book: ['M4 19.5A2.5 2.5 0 0 1 6.5 17H20', 'M6.5 2H20v20H6.5A2.5 2.5 0 0 1 4 19.5v-15A2.5 2.5 0 0 1 6.5 2z'],
            quote: ['M3 21c3 0 7-1 7-8V5c0-1.25-.76-2-2-2H4c-1.25 0-2 .75-2 2v6c0 1.25.75 2 2 2h3c0 4-3 5-4 5', 'M15 21c3 0 7-1 7-8V5c0-1.25-.76-2-2-2h-4c-1.25 0-2 .75-2 2v6c0 1.25.75 2 2 2h3c0 4-3 5-4 5'],
            search: ['M11 19a8 8 0 1 0 0-16 8 8 0 0 0 0 16z', 'M21 21l-4.35-4.35'],
            cube: ['M21 16V8a2 2 0 0 0-1-1.73l-7-4a2 2 0 0 0-2 0l-7 4A2 2 0 0 0 3 8v8a2 2 0 0 0 1 1.73l7 4a2 2 0 0 0 2 0l7-4A2 2 0 0 0 21 16z', 'M3.27 6.96L12 12.01l8.73-5.05', 'M12 22.08V12'],
            // Scientific databases (settings list), one per service in helpers/service_keys.py.
            db: ['M4 6c0-1.7 3.6-3 8-3s8 1.3 8 3-3.6 3-8 3-8-1.3-8-3z', 'M4 6v12c0 1.7 3.6 3 8 3s8-1.300 8-3V6', 'M4 12c0 1.700 3.600 3 8 3s8-1.300 8-3'],
            db_ncbi: ['M7 2c0 7 10 7 10 13v7', 'M17 2c0 7-10 7-10 13v7', 'M8 5h8', 'M8 19h8', 'M10 12h4'],
            db_openalex: ['M12 5m-2.500 0a2.500 2.500 0 1 0 5 0a2.500 2.500 0 1 0 -5 0', 'M5 18m-2.500 0a2.500 2.500 0 1 0 5 0a2.500 2.500 0 1 0 -5 0', 'M19 18m-2.500 0a2.500 2.500 0 1 0 5 0a2.500 2.500 0 1 0 -5 0', 'M10.900 7.300L6.200 15.800', 'M13.100 7.300L17.800 15.800', 'M7.500 18h9'],
            db_semantic_scholar: ['M22 9L12 4 2 9l10 5 10-5z', 'M6 11.500V16c0 1.500 2.700 3 6 3s6-1.500 6-3v-4.500', 'M22 9v6'],
            db_core: ['M12 2a5 5 0 0 0-5 5v4', 'M17 7a5 5 0 0 0-1.500-3.500', 'M5 11h14v10H5z', 'M12 15v2'],
            db_contact: ['M3 5h18v14H3z', 'M3 7l9 6 9-6'],
            db_openfda: ['M10.500 20.500a5 5 0 0 1-7-7l7-7a5 5 0 0 1 7 7z', 'M7 10l7 7', 'M20 3v4', 'M18 5h4'],
            db_biogrid: ['M12 12m-3 0a3 3 0 1 0 6 0a3 3 0 1 0 -6 0', 'M5 5m-2 0a2 2 0 1 0 4 0a2 2 0 1 0 -4 0', 'M19 5m-2 0a2 2 0 1 0 4 0a2 2 0 1 0 -4 0', 'M5 19m-2 0a2 2 0 1 0 4 0a2 2 0 1 0 -4 0', 'M19 19m-2 0a2 2 0 1 0 4 0a2 2 0 1 0 -4 0', 'M6.500 6.500l3.300 3.300', 'M17.500 6.500l-3.300 3.300', 'M6.500 17.500l3.300-3.300', 'M17.500 17.500l-3.300-3.300'],
            db_omim: ['M9 3H4v5h5z', 'M17.500 5.500m-2.500 0a2.500 2.500 0 1 0 5 0a2.500 2.500 0 1 0 -5 0', 'M9 5.500h6', 'M12 5.500V12', 'M6.500 16v-4h11v4', 'M9 16H4v5h5z', 'M17.500 18.500m-2.500 0a2.500 2.500 0 1 0 5 0a2.500 2.500 0 1 0 -5 0'],
        };
        const list = paths[name] || paths.spark;
        const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
        svg.setAttribute('viewBox', '0 0 24 24');
        svg.setAttribute('fill', 'none');
        svg.setAttribute('stroke', 'currentColor');
        svg.setAttribute('stroke-width', '2');
        svg.setAttribute('stroke-linecap', 'round');
        svg.setAttribute('stroke-linejoin', 'round');
        svg.setAttribute('aria-hidden', 'true');
        svg.setAttribute('width', size || 18);
        svg.setAttribute('height', size || 18);
        list.forEach(function (d) {
            const path = document.createElementNS('http://www.w3.org/2000/svg', 'path');
            path.setAttribute('d', d);
            svg.appendChild(path);
        });
        return svg;
    }

    function button(label, className, onClick, iconName) {
        const node = h('button', { type: 'button', class: className || 'pa-btn' }, []);
        if (iconName) node.appendChild(icon(iconName, 16));
        if (label) node.appendChild(h('span', { text: label }));
        if (onClick) node.addEventListener('click', onClick);
        return node;
    }

    function parseServerDate(value) {
        if (!value) return null;
        let text = String(value);
        if (/^\d{4}-\d\d-\d\d[ T]\d\d:\d\d/.test(text) && !/[zZ]$|[+-]\d\d:?\d\d$/.test(text)) {
            text = text.replace(' ', 'T') + 'Z';
        }
        const date = new Date(text);
        return Number.isNaN(date.getTime()) ? null : date;
    }

    function relativeTime(value) {
        if (!value) return '';
        const date = parseServerDate(value);
        if (!date) return String(value).slice(0, 16);
        const diff = (Date.now() - date.getTime()) / 1000;
        if (diff < 60) return 'just now';
        if (diff < 3600) return Math.floor(diff / 60) + 'm ago';
        if (diff < 86400) return Math.floor(diff / 3600) + 'h ago';
        if (diff < 604800) return Math.floor(diff / 86400) + 'd ago';
        return date.toLocaleDateString();
    }

    function showError(message) {
        const host = state.stageEls.error;
        if (!host) {
            console.error(message);
            return;
        }
        clear(host);
        host.appendChild(h('div', { class: 'pa-error' }, [
            icon('warn', 16),
            h('span', { text: message }),
            button('', 'pa-icon-btn', function () { clear(host); }, 'close'),
        ]));
    }

    // ---------------------------------------------------------------------
    // API
    // ---------------------------------------------------------------------
    async function api(method, path, payload) {
        const options = {
            method: method,
            credentials: 'same-origin',
            headers: { 'Accept': 'application/json' },
        };
        if (payload !== undefined) {
            options.headers['Content-Type'] = 'application/json';
            options.body = JSON.stringify(payload);
        }
        if (method !== 'GET' && method !== 'HEAD') options.headers['X-CSRF-Token'] = CSRF;
        const response = await fetch('/api/agent' + path, options);
        let data = null;
        try { data = await response.json(); } catch (err) { data = null; }
        if (!response.ok) {
            const message = (data && (data.message || data.error)) || ('Request failed (' + response.status + ')');
            throw new Error(message);
        }
        if (method === 'PUT' && path === '/settings' && data && data.tiers && state.config) state.config.tiers = data.tiers;
        return data || {};
    }

    function currentContext() {
        try {
            if (window.PhonosAgentContext) return window.PhonosAgentContext.collect();
        } catch (err) { /* context is optional */ }
        return { route: MODE === 'page' ? 'agent' : (window.Views ? window.Views.current : 'dashboard') };
    }

    function handleAction(action) {
        if (!action || !action.type) return;
        if (action.type === 'confirm_job') {
            showJobConfirmation(action);
            return;
        }
        if (action.type === 'job_started') {
            // run_model already submitted the job: it is listed under that tool call in the chat's tool
            // list with its live status (a click opens the run card there); nothing to confirm or open.
            if (action.job_id) watchJob(String(action.job_id));
            return;
        }
        if (MODE === 'page') {
            // On the full page an action would leave the conversation: offer it instead of forcing it.
            const extras = streamExtras() || state.stageEls.messages;
            if (extras) {
                const labels = { open_project: 'Open the project in Phonos', open_job: 'Open job ' + (action.job_id || ''),
                    open_file: 'Open ' + (action.filename || 'the file') + ' in Phonos', open_view: 'Open ' + (action.view || 'the view') + ' in Phonos',
                    prepare_job: 'Open the job wizard in Phonos' };
                const go = function () {
                    try { sessionStorage.setItem('phonos-agent-action', JSON.stringify(action)); } catch (err) { /* ignore */ }
                    window.location.href = '/dashboard';
                };
                extras.appendChild(h('div', { class: 'pa-action-offer' }, [
                    h('span', { text: action.summary || 'Pandora suggests opening this in Phonos.' }),
                    button(labels[action.type] || 'Open in Phonos', 'pa-btn pa-btn-sm', go, 'external'),
                ]));
                scrollMessages();
            }
            return;
        }
        try {
            if (action.type === 'open_project' && window.App && App.selectProject) {
                App.selectProject(action.project_id);
            } else if (action.type === 'open_job' && window.App && App.showJobDetails) {
                App.showJobDetails(action.job_id);
            } else if (action.type === 'open_file' && window.App && App.previewFile) {
                App.previewFile(action.file_id, action.filename || '');
            } else if (action.type === 'open_view' && window.Views && Views.load) {
                Views.load(action.view);
            } else if (action.type === 'prepare_job' && window.App && App.selectProject) {
                sessionStorage.setItem('selectedProject', action.project_id);
                window._rerunPrefill = {
                    sequences: [{ name: action.name || 'Pandora input', sequence: action.sequence }],
                    targetModel: action.model_id,
                    sourceJobId: null,
                };
                App.selectProject(action.project_id);
            }
        } catch (err) {
            showError('The action could not be performed: ' + err.message);
        }
    }

    function jobStatusTone(status) {
        const value = String(status || '').toLowerCase();
        if (['completed', 'done', 'success', 'finished'].indexOf(value) >= 0) return 'ok';
        if (['failed', 'error', 'cancelled', 'canceled'].indexOf(value) >= 0) return 'error';
        if (['running', 'processing', 'submitted', 'queued', 'pending'].indexOf(value) >= 0) return 'running';
        return 'idle';
    }

    async function submitJobDraft(action) {
        const payload = { draft: action.draft };
        if (state.chat && state.chat.id) payload.chat_id = state.chat.id;
        if (action.auto_token) payload.auto_token = action.auto_token;
        const data = await api('POST', '/jobs', payload);
        return data.job || {};
    }

    function renderJobOutput(host, job, artifacts, options) {
        clear(host);
        host.appendChild(h('div', { class: 'pa-job-output-head' }, [
            h('span', { class: 'pa-job-status is-' + jobStatusTone(job.status) }, [
                h('span', { class: 'pa-tool-dot' }),
                h('span', { text: String(job.status || 'submitted') }),
            ]),
            h('strong', { text: job.name || job.job_id || 'Run' }),
        ]));
        const rows = [
            ['Model', job.model || ''],
            ['Project', job.project_id != null ? '#' + job.project_id : ''],
            ['Job', job.job_id || ''],
        ];
        const grid = h('div', { class: 'pa-job-output-rows' });
        rows.forEach(function (pair) {
            if (pair[1] === '' || pair[1] == null) return;
            grid.appendChild(h('div', { class: 'pa-context-row' }, [
                h('span', { class: 'pa-context-key', text: pair[0] }),
                h('span', { class: 'pa-context-value', text: String(pair[1]) }),
            ]));
        });
        host.appendChild(grid);
        if (job.message) host.appendChild(h('div', { class: 'pa-job-message', text: String(job.message) }));
        if (job.input_file || job.input_file_id != null) {
            const inputFile = job.input_file || {};
            const input = h('div', { class: 'pa-job-files' }, [
                h('span', { class: 'pa-tool-detail-label', text: 'Used file' }),
                h('div', { class: 'pa-job-artifact' }, [
                    icon('file', 12),
                    h('span', { text: inputFile.name || ('file #' + job.input_file_id) }),
                    h('span', { class: 'pa-muted', text: inputFile.size ? Math.round(inputFile.size / 1024) + ' KB' : '' }),
                ]),
            ]);
            host.appendChild(input);
        }
        if (artifacts && artifacts.length) {
            const list = h('div', { class: 'pa-job-artifacts' });
            list.appendChild(h('span', { class: 'pa-tool-detail-label', text: 'Output files' }));
            artifacts.forEach(function (item) {
                list.appendChild(h('div', { class: 'pa-job-artifact' }, [
                    icon('file', 12),
                    h('span', { text: item.name }),
                    h('span', { class: 'pa-muted', text: item.size ? Math.round(item.size / 1024) + ' KB' : '' }),
                ]));
            });
            host.appendChild(list);
        } else if (jobStatusTone(job.status) === 'running') {
            host.appendChild(h('div', { class: 'pa-muted', text: 'Output files will appear when the job finishes.' }));
        }
        const actions = h('div', { class: 'pa-job-output-actions' }, [
            button('Open job', 'pa-btn pa-btn-sm', function () { handleAction({ type: 'open_job', job_id: job.job_id }); }),
            button('Refresh', 'pa-btn pa-btn-sm', function () { if (options && options.refresh) options.refresh(); }, 'refresh'),
        ]);
        if (options && options.close) actions.appendChild(button('Close', 'pa-btn pa-btn-sm', options.close));
        host.appendChild(actions);
    }

    function showJobOutput(jobId, existingHost) {
        let host = existingHost;
        if (!host) {
            host = h('div', { class: 'pa-job-output' });
            state.localJobCards.push(host);
            const list = state.stageEls.messages;
            if (list) { list.appendChild(host); scrollMessages(); }
        }
        let attempts = 0;
        let timer = null;
        const refresh = async function () {
            attempts += 1;
            if (host && host.isConnected === false) return;
            try {
                const data = await api('GET', '/jobs/' + encodeURIComponent(jobId));
                renderJobOutput(host, data.job || {}, data.artifacts || [], {
                    refresh: refresh,
                    close: existingHost ? null : function () { if (host.parentNode) host.parentNode.removeChild(host); },
                });
                scrollMessages();
                const tone = jobStatusTone((data.job || {}).status);
                if (tone === 'running' || tone === 'idle') {
                    if (attempts < 45) timer = setTimeout(refresh, 4000);
                }
            } catch (err) {
                clear(host);
                host.appendChild(h('div', { class: 'pa-error', text: 'Could not read the job: ' + err.message }));
            }
        };
        if (timer) clearTimeout(timer);
        refresh();
        return host;
    }

    // ---------------------------------------------------------------------
    // model runs as tool calls
    // ---------------------------------------------------------------------
    // run_model / run_models start real jobs. Each job is listed under its tool call in the chat's
    // tool list with its live status; a click opens the run card (status, output files, Open job)
    // in place. One poller per job (watchJob) feeds every row and summary that shows it.
    function isModelRunTool(name) {
        return name === 'run_model' || name === 'run_models';
    }

    function modelRunJobs(name, result) {
        if (!isModelRunTool(name) || !result || result.ok === false) return [];
        const data = parsePreview(result) || {};
        const jobs = [];
        if (data.job && data.job.job_id) jobs.push(data.job);
        (Array.isArray(data.jobs) ? data.jobs : []).forEach(function (job) {
            if (job && job.job_id) jobs.push(job);
        });
        if (!jobs.length) {
            // A cut-off preview is not JSON: the job id still comes with the client action.
            const action = data.client_action || result.client_action;
            if (action && action.job_id) jobs.push({ job_id: action.job_id, project_id: action.project_id, status: 'submitted' });
        }
        (Array.isArray(data.failed) ? data.failed : []).forEach(function (item) {
            if (item) jobs.push({ job_id: '', name: 'Run ' + (item.run || '?') + ' not submitted', status: 'failed', message: item.error || '' });
        });
        return jobs;
    }

    function jobTone(job) {
        const tone = jobStatusTone(job && job.status);
        return tone === 'idle' ? 'running' : tone;
    }

    function liveJob(job) {
        const entry = job && job.job_id ? state.jobWatch[String(job.job_id)] : null;
        return entry && entry.job ? Object.assign({}, job, entry.job) : job;
    }

    function watchJob(jobId, force) {
        if (!jobId) return;
        const key = String(jobId);
        const entry = state.jobWatch[key] || (state.jobWatch[key] = {
            job: null, artifacts: [], attempts: 0, timer: null, loading: false, done: false, open: false, error: '' });
        if (force) {
            if (entry.timer) clearTimeout(entry.timer);
            entry.timer = null;
            entry.done = false;
            entry.attempts = 0;
        }
        if (entry.timer || entry.loading || entry.done) return;
        const poll = async function () {
            entry.timer = null;
            entry.loading = true;
            entry.attempts += 1;
            try {
                const data = await api('GET', '/jobs/' + encodeURIComponent(key));
                entry.job = data.job || entry.job;
                entry.artifacts = data.artifacts || [];
                entry.error = '';
            } catch (err) {
                entry.error = err.message;
            }
            entry.loading = false;
            paintJob(key);
            const tone = jobStatusTone(entry.job && entry.job.status);
            const pending = entry.job ? (tone === 'running' || tone === 'idle') : entry.attempts < 3;
            if (pending && entry.attempts < 240) {
                entry.timer = setTimeout(poll, entry.attempts < 15 ? 4000 : 15000);
            } else {
                entry.done = true;
            }
        };
        poll();
    }

    function jobRowSummary(job, entry) {
        if (entry && entry.error && !entry.job) return 'Could not read the job: ' + entry.error;
        if (job.message) return String(job.message);
        const tone = jobTone(job);
        const files = entry && entry.artifacts ? entry.artifacts.length : 0;
        if (tone === 'ok') return 'Finished' + (files ? ' · ' + files + ' output file' + (files === 1 ? '' : 's') : '');
        if (tone === 'error') return 'Failed';
        return job.job_id ? 'Job ' + job.job_id : '';
    }

    function paintJobRow(row) {
        const key = row.dataset.paJob;
        const entry = state.jobWatch[key] || {};
        const job = liveJob(row._paJob || { job_id: key });
        const tone = jobTone(job);
        ['is-running', 'is-ok', 'is-error'].forEach(function (name) { row.classList.remove(name); });
        row.classList.add('is-' + tone);
        const status = row.querySelector('.pa-tool-status');
        if (status) {
            status.className = 'pa-tool-status is-' + tone;
            clear(status);
            status.appendChild(h('span', { class: 'pa-tool-dot' }));
            status.appendChild(h('span', { text: String(job.status || 'submitted') }));
        }
        const name = row.querySelector('.pa-tool-table-name');
        if (name && entry.job && entry.job.name) name.textContent = entry.job.name;
        const summary = row.querySelector('.pa-tool-cell-summary');
        if (summary) summary.textContent = jobRowSummary(job, entry);
        const detail = row.nextElementSibling;
        const host = detail && !detail.hidden ? detail.querySelector('.pa-job-output') : null;
        if (host && entry.job) {
            renderJobOutput(host, entry.job, entry.artifacts || [], { refresh: function () { watchJob(key, true); } });
        }
    }

    function paintJobSummary(node) {
        const ids = (node.dataset.paJobs || '').split(',').filter(Boolean);
        let running = 0;
        let failed = 0;
        ids.forEach(function (id) {
            const entry = state.jobWatch[id];
            const tone = jobTone(entry && entry.job ? entry.job : { status: 'submitted' });
            if (tone === 'running') running += 1;
            else if (tone === 'error') failed += 1;
        });
        const bits = [ids.length + ' model job' + (ids.length === 1 ? '' : 's')];
        if (running) bits.push(running + ' running');
        if (failed) bits.push(failed + ' failed');
        node.textContent = ' · ' + bits.join(', ');
        node.classList.toggle('is-running', running > 0);
        node.classList.toggle('has-error', failed > 0);
    }

    function paintJob(key) {
        document.querySelectorAll('tr.pa-tool-job-row').forEach(function (row) {
            if (row.dataset.paJob === key) paintJobRow(row);
        });
        document.querySelectorAll('.pa-tool-summary-jobs').forEach(function (node) {
            if ((node.dataset.paJobs || '').split(',').indexOf(key) >= 0) paintJobSummary(node);
        });
    }

    // One row of the tool list per job a model-run call started, right under that call.
    function appendJobRows(tbody, name, result) {
        modelRunJobs(name, result).forEach(function (job) {
            const key = job.job_id ? String(job.job_id) : '';
            const entry = key ? state.jobWatch[key] : null;
            const live = liveJob(job);
            const tone = jobTone(live);
            const title = live.name || (key ? 'Job ' + key.slice(0, 8) : 'Run');
            const raw = [live.model, key].filter(Boolean).join(' · ');
            const row = h('tr', {
                class: 'pa-tool-row pa-tool-job-row is-' + tone,
                tabindex: key ? '0' : null,
                title: key ? 'Show the run card' : null,
                dataset: key ? { paJob: key } : null,
            }, [
                h('td', { class: 'pa-tool-cell-name' }, [
                    h('span', { class: 'pa-tool-job-branch', 'aria-hidden': 'true' }),
                    h('span', { class: 'pa-tool-table-icon' }, [icon(tone === 'error' ? 'warn' : 'cube', 13)]),
                    h('span', { class: 'pa-tool-table-nameblock' }, [
                        h('span', { class: 'pa-tool-table-name', text: title }),
                        raw ? h('code', { class: 'pa-tool-table-raw', text: raw }) : null,
                    ]),
                ]),
                h('td', { class: 'pa-tool-cell-status' }, [
                    h('span', { class: 'pa-tool-status is-' + tone }, [
                        h('span', { class: 'pa-tool-dot' }),
                        h('span', { text: String(live.status || 'submitted') }),
                    ]),
                ]),
                h('td', { class: 'pa-tool-cell-summary', text: jobRowSummary(live, entry) }),
                h('td', { class: 'pa-tool-cell-toggle' }, key ? [icon('chevron', 13)] : []),
            ]);
            tbody.appendChild(row);
            if (!key) return;
            row._paJob = job;
            const host = h('div', { class: 'pa-job-output pa-job-output-inline' });
            const detail = h('tr', { class: 'pa-tool-detail-row pa-tool-job-detail', hidden: true }, [
                h('td', { colspan: '4' }, [host]),
            ]);
            tbody.appendChild(detail);
            const setOpen = function (open) {
                detail.hidden = !open;
                row.classList.toggle('is-open', open);
                const watched = state.jobWatch[key];
                if (watched) watched.open = open;
                if (!open) return;
                if (watched && watched.job) paintJobRow(row);
                else { clear(host); host.appendChild(h('div', { class: 'pa-muted', text: 'Loading the job…' })); }
            };
            row.addEventListener('click', function () { setOpen(detail.hidden); });
            row.addEventListener('keydown', function (event) {
                if (event.key === 'Enter' || event.key === ' ') {
                    event.preventDefault();
                    setOpen(detail.hidden);
                }
            });
            watchJob(key);
            if (state.jobWatch[key] && state.jobWatch[key].open) setOpen(true);
        });
    }

    function showJobConfirmation(action) {
        const draft = action.draft || {};
        const auto = !!action.auto && !!action.auto_token;
        const overlay = h('div', { class: 'pa-modal-overlay' });
        const opener = document.activeElement;
        let onKey = null;
        const close = function () {
            if (overlay.parentNode) overlay.parentNode.removeChild(overlay);
            if (onKey) document.removeEventListener('keydown', onKey);
            if (opener && typeof opener.focus === 'function' && document.contains(opener)) opener.focus();
        };
        const modelName = action.model_name || draft.model;
        const body = h('div', { class: 'pa-modal-body' });
        const projectRow = h('div', { class: 'pa-context-row' }, [
            h('span', { class: 'pa-context-key', text: 'Project' }),
        ]);
        const projectSelect = h('select', { class: 'pa-select pa-project-select', 'aria-label': 'Project' });
        const currentOption = h('option', { value: String(draft.project_id || ''), text: action.project_name || ('Project #' + draft.project_id) });
        projectSelect.appendChild(currentOption);
        projectSelect.value = String(draft.project_id || '');
        projectSelect.disabled = auto;
        projectSelect.addEventListener('change', function () {
            draft.project_id = Number(projectSelect.value);
            action.project_name = projectSelect.options[projectSelect.selectedIndex].text;
        });
        projectRow.appendChild(projectSelect);
        body.appendChild(projectRow);
        const rows = [
            ['Model', modelName],
            ['Runs on', action.runs_on && action.runs_on.label ? action.runs_on.label : ''],
            ['Name', draft.name || ''],
            ['Input', action.input_summary || (draft.sequence ? draft.sequence.length + ' residues' : 'file #' + draft.file_id)],
        ];
        rows.forEach(function (pair) {
            if (!pair[1]) return;
            body.appendChild(h('div', { class: 'pa-context-row' }, [
                h('span', { class: 'pa-context-key', text: pair[0] }),
                h('span', { class: 'pa-context-value', text: String(pair[1] == null ? '' : pair[1]) }),
            ]));
        });
        if (action.warning || (action.duplicates && action.duplicates.length)) {
            const note = h('div', { class: 'pa-notice' });
            note.appendChild(h('strong', { text: 'Possible duplicate. ' }));
            note.appendChild(h('span', { text: action.warning || 'A matching job already exists. Confirm only if you want another copy.' }));
            body.appendChild(note);
            (action.duplicates || []).slice(0, 3).forEach(function (dup) {
                body.appendChild(h('div', { class: 'pa-muted', text: (dup.job_id || '') + ' · ' + (dup.status || '') + ' · ' + (dup.created_at || '') }));
            });
        }
        if (action.files && action.files.length) {
            const files = h('div', { class: 'pa-job-files' });
            files.appendChild(h('span', { class: 'pa-tool-detail-label', text: 'Used files' }));
            action.files.forEach(function (file) {
                files.appendChild(h('div', { class: 'pa-job-artifact' }, [
                    icon('file', 12),
                    h('span', { text: file.name || ('file #' + file.id) }),
                    h('span', { class: 'pa-muted', text: file.size ? Math.round(file.size / 1024) + ' KB' : '' }),
                ]));
            });
            body.appendChild(files);
        }
        if (draft.sequence) {
            body.appendChild(h('details', { class: 'pa-tool-args' }, [
                h('summary', { text: 'Input preview' }),
                h('pre', { text: String(draft.sequence).slice(0, 2000) }),
            ]));
        }
        if (draft.custom_params && Object.keys(draft.custom_params).length) {
            body.appendChild(h('details', { class: 'pa-tool-args' }, [
                h('summary', { text: 'Parameters' }),
                h('pre', { text: JSON.stringify(draft.custom_params, null, 2).slice(0, 3000) }),
            ]));
        }
        const status = h('div', { class: 'pa-settings-status' });
        let outputHost = null;
        const run = button(auto ? 'Run automatically' : 'Run job', 'pa-btn pa-btn-primary', async function () {
            run.disabled = true;
            run.textContent = 'Submitting…';
            status.textContent = 'Queueing the job…';
            try {
                const job = await submitJobDraft(action);
                clear(body);
                body.appendChild(h('div', { class: 'pa-job-ok' }, [
                    icon('check', 20),
                    h('div', {}, [
                        h('strong', { text: 'Job submitted' }),
                        h('p', { class: 'pa-muted', text: (job.name || job.job_id) + ' · ' + (job.status || 'submitted') }),
                    ]),
                ]));
                if (job.job_id) followUpJob(job, action);
                if (auto && job.job_id) {
                    close();
                    showJobOutput(job.job_id);
                } else {
                    outputHost = h('div', { class: 'pa-job-output' });
                    body.appendChild(outputHost);
                    if (job.job_id) showJobOutput(job.job_id, outputHost);
                }
                run.remove();
                status.textContent = '';
            } catch (err) {
                status.textContent = err.message;
                run.disabled = false;
                run.textContent = auto ? 'Run automatically' : 'Run job';
            }
        }, 'bolt');
        const cancel = button('Cancel', 'pa-btn', close);
        const modal = h('div', { class: 'pa-modal', role: 'dialog', 'aria-modal': 'true', 'aria-label': 'Confirm job' }, [
            h('div', { class: 'pa-modal-head' }, [
                h('div', {}, [
                    h('h2', { text: auto ? 'Auto-run is enabled' : 'Run a bio model?' }),
                    h('p', { class: 'pa-muted', text: auto
                        ? 'This chat may submit jobs without a second click. The job starts now and output appears here.'
                        : 'Nothing has been queued yet. Check the project, model and input, then confirm.' }),
                ]),
                button('', 'pa-icon-btn', close, 'close'),
            ]),
            body,
            h('div', { class: 'pa-modal-actions' }, [cancel, run]),
            status,
        ]);
        overlay.appendChild(modal);
        overlay.addEventListener('click', function (event) { if (event.target === overlay) close(); });
        modal.setAttribute('role', 'dialog');
        modal.setAttribute('aria-modal', 'true');
        onKey = function (event) {
            if (event.key === 'Escape') { close(); return; }
            if (event.key !== 'Tab') return;
            // Keep keyboard focus inside the dialog while it is open.
            const items = Array.prototype.filter.call(modal.querySelectorAll('button, select, input, textarea, a[href]'),
                function (node) { return !node.disabled && node.offsetParent !== null; });
            if (!items.length) return;
            const first = items[0];
            const last = items[items.length - 1];
            if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last.focus(); }
            else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first.focus(); }
        };
        document.addEventListener('keydown', onKey);
        document.body.appendChild(overlay);
        setTimeout(function () { if (overlay.parentNode) run.focus(); }, 30);

        // Populate the project picker without blocking the modal.
        api('POST', '/tools/list_projects/run', { arguments: { limit: 100 }, context: currentContext() })
            .then(function (response) {
                const projects = (response.result && response.result.projects) || [];
                const selected = String(draft.project_id || '');
                clear(projectSelect);
                projects.forEach(function (project) {
                    projectSelect.appendChild(h('option', { value: String(project.id), text: project.name }));
                });
                if (selected && !projects.some(function (project) { return String(project.id) === selected; })) {
                    projectSelect.appendChild(currentOption);
                }
                projectSelect.value = selected;
            })
            .catch(function () { /* current project remains */ });

        if (auto) setTimeout(function () { if (overlay.parentNode) run.click(); }, 900);
    }

    // After the user confirmed a run, tell Pandora so it can follow the job and explain the result.
    function followUpJob(job, action) {
        const model = (action && (action.model_name || action.model_label || action.model_id)) || job.model || 'the model';
        const text = '[Phonos] I confirmed the run. Job ' + job.job_id + ' (' + model + ') has started. '
            + 'Wait for it with wait_for_job, then summarize the result and suggest the next step.';
        state.pendingFollowUp = text;
        if (!state.busy) setTimeout(flushFollowUp, 400);
    }

    function flushFollowUp() {
        const text = state.pendingFollowUp;
        if (!text || state.busy || !state.chat) return;
        state.pendingFollowUp = '';
        if (state.stageEls.input) state.stageEls.input.value = text;
        setTab('chat');
        sendMessage();
    }

    function consumePendingAction() {
        if (MODE !== 'panel') return;
        let raw = null;
        try { raw = sessionStorage.getItem('phonos-agent-action'); } catch (err) { raw = null; }
        if (!raw) return;
        try { sessionStorage.removeItem('phonos-agent-action'); } catch (err) { /* ignore */ }
        try {
            const action = JSON.parse(raw);
            setTimeout(function () { handleAction(action); }, 900);
        } catch (err) { /* ignore */ }
    }

    // ---------------------------------------------------------------------
    // chats
    // ---------------------------------------------------------------------
    async function loadConfig() {
        state.config = await api('GET', '/config');
    }

    function projectQuery(prefix) {
        const pid = (state.chat && state.chat.project_id) || state.projectId;
        return pid ? (prefix || '&') + 'project=' + pid : '';
    }

    function projectPayload(payload) {
        const pid = (state.chat && state.chat.project_id) || state.projectId;
        return pid ? Object.assign({ project_id: pid }, payload || {}) : (payload || {});
    }

    function currentProject() {
        const pid = (state.chat && state.chat.project_id) || state.projectId;
        return (state.projects || []).find(function (p) { return p.id === pid; }) || (pid ? { id: pid, name: (state.chat && state.chat.project_name) || ('Project ' + pid), writable: true } : null);
    }

    async function loadProjects() {
        try {
            const data = await api('GET', '/projects');
            state.projects = data.projects || [];
        } catch (err) { state.projects = []; }
        if (state.projectId && !state.projects.some(function (p) { return p.id === state.projectId; })) state.projectId = null;
        if (!state.projectId && state.projects.length && localStorage.getItem('phonos-agent-project') !== 'personal') {
            state.projectId = state.projects[0].id;
        }
        renderProjectPicker();
    }

    function renderProjectPicker() {
        const select = state.stageEls.projectPicker;
        if (!select) return;
        clear(select);
        (state.projects || []).forEach(function (project) {
            select.appendChild(h('option', { value: String(project.id), text: project.name + (project.writable ? '' : ' (read-only)') + (project.chats ? '  ·  ' + project.chats : '') }));
        });
        select.appendChild(h('option', { value: 'personal', text: 'Personal (no project)' }));
        select.value = state.projectId ? String(state.projectId) : 'personal';
        const link = state.stageEls.projectLink;
        if (link) {
            link.hidden = !state.projectId;
            link.href = state.projectId ? '/dashboard?project=' + state.projectId : '#';
        }
    }

    async function selectProject(value) {
        if (state.busy) detachStream();
        state.projectId = value === 'personal' ? null : Number(value);
        try { localStorage.setItem('phonos-agent-project', state.projectId ? String(state.projectId) : 'personal'); } catch (err) { /* ignore */ }
        if (MODE === 'page') {
            const params = new URLSearchParams(window.location.search);
            if (state.projectId) params.set('project', String(state.projectId)); else params.delete('project');
            params.delete('chat');
            history.replaceState(null, '', window.location.pathname + (params.toString() ? '?' + params : ''));
        }
        state.chat = null;
        state.messages = [];
        state.prefs = {};
        state.wsPath = '';
        state.wsFile = null;
        renderProjectPicker();
        renderMessages();
        await loadChats();
        if (state.chats.length) await openChat(state.chats[0].id, { focus: false });
        if (state.tab === 'workspace' && state.stageEls.panels) renderWorkspacePanel(state.stageEls.panels.workspace);
    }

    // The administrator's orchestrator default (Settings → Models): what a new chat starts on
    // when nothing was picked in the composer.
    function orchestratorDefault() {
        const settings = (state.config && state.config.settings) || {};
        return { profile: settings.orchestrator_profile || '', model: settings.orchestrator_model || '' };
    }

    // An explicit choice in this unsent draft wins. A previous chat's endpoint
    // must never silently override the current server default.
    function newChatChoice() {
        const pending = state.pendingPrefs || {};
        return Object.prototype.hasOwnProperty.call(pending, 'profile') ? pending.profile || 'default' : '';
    }

    function activeProfile() {
        if (state.chat) return (state.prefs && state.prefs.profile) || (!state.chat.model && orchestratorDefault().profile) || 'default';
        return newChatChoice() || orchestratorDefault().profile || 'default';
    }

    // The model a chat on this endpoint uses when none is picked: the orchestrator default on its own
    // endpoint, else the endpoint's default model.
    function defaultModelFor(profileId) {
        const settings = (state.config && state.config.settings) || {};
        const orch = orchestratorDefault();
        if (orch.model && (profileId === (orch.profile || 'default') || (String(orch.model).indexOf('alias:') === 0 && (profileId === 'default' || profileId === 'alias')))) {
            return orch.model;
        }
        const orchRoute = state.config && state.config.routes && state.config.routes.orchestrator;
        if (orchRoute && (profileId === 'default' || profileId === 'alias' || profileId === orchRoute.profile)) {
            if (orchRoute.alias_id && !isAdminUser()) return 'alias:' + orchRoute.alias_id;
            if (orchRoute.model) return orchRoute.model;
        }
        const profile = ((state.config && state.config.profiles) || []).find(function (p) { return p.id === profileId; });
        return (profile && profile.model) || settings.model || '';
    }

    function isMergedModelPicker() {
        const config = state.config || {};
        const settings = config.settings || {};
        const profiles = config.profiles || [];
        return !!(settings.provider_hidden && profiles.length > 1);
    }

    function syncActiveProfileModelsFromAll() {
        if (!Array.isArray(state.allProfileModels) || !state.allProfileModels.length) return;
        const pid = activeProfile();
        const found = state.allProfileModels.find(function (g) { return g.profile === pid; });
        if (found) state.models = found.models || [];
    }

    async function loadModels(refresh) {
        if (isMergedModelPicker()) {
            const profiles = (state.config && state.config.profiles) || [];
            const active = activeProfile();
            let anyOk = false;
            let firstErr = '';
            const groups = await Promise.all(profiles.map(async function (p) {
                const pid = p.id || 'default';
                const params = new URLSearchParams();
                if (refresh) params.set('refresh', '1');
                if (pid !== 'default') params.set('profile', pid);
                const query = params.toString();
                try {
                    const data = await api('GET', '/models' + (query ? '?' + query : ''));
                    anyOk = true;
                    return { profile: pid, label: p.label || pid, models: data.models || [] };
                } catch (err) {
                    if (!firstErr) firstErr = (err && err.message) || 'Models could not be loaded.';
                    return { profile: pid, label: p.label || pid, models: [] };
                }
            }));
            state.allProfileModels = groups;
            const activeGroup = groups.find(function (g) { return g.profile === active; });
            state.models = (activeGroup && activeGroup.models) || [];
            state.modelsError = anyOk ? '' : (firstErr || 'Models could not be loaded.');
            renderModelPicker();
            renderSubPicker();
            renderJudgePicker();
            renderHeliosPicker();
            return state.models;
        }
        state.allProfileModels = null;
        try {
            const params = new URLSearchParams();
            const pid = activeProfile();
            if (refresh) params.set('refresh', '1');
            if (pid && pid !== 'default' && pid !== 'alias') params.set('profile', pid);
            const query = params.toString();
            const data = await api('GET', '/models' + (query ? '?' + query : ''));
            state.models = data.models || [];
            state.modelsError = '';
        } catch (err) {
            state.models = [];
            state.modelsError = err.message || 'Models could not be loaded.';
        }
        renderModelPicker();
        renderSubPicker();
        renderJudgePicker();
        renderHeliosPicker();
        return state.models;
    }

    function scheduleChatsPoll() {
        if (state.chatsPollTimer) { clearTimeout(state.chatsPollTimer); state.chatsPollTimer = null; }
        const anyBgRunning = (state.chats || []).some(function (c) {
            return (c.running || state.runningChatIds[c.id]) && !(state.busy && state.chat && state.chat.id === c.id);
        });
        if (!anyBgRunning) return;
        state.chatsPollTimer = setTimeout(function () {
            state.chatsPollTimer = null;
            loadChats().catch(function () { /* ignore */ });
        }, 4000);
    }

    async function loadChats() {
        const data = await api('GET', '/chats' + (state.projectId ? '?project=' + state.projectId : ''));
        state.chats = data.chats || [];
        const nextRunning = {};
        state.chats.forEach(function (c) {
            if (c.running) nextRunning[c.id] = true;
        });
        if (state.busy && state.activeStreamChatId) nextRunning[state.activeStreamChatId] = true;
        state.runningChatIds = nextRunning;
        renderChatLists();
        scheduleChatsPoll();
    }

    async function openChat(chatId, options) {
        if (!chatId) return;
        if (state.busy && (!state.chat || state.chat.id !== chatId)) detachStream();
        else if (state.busy) return;
        const data = await api('GET', '/chats/' + chatId);
        if (!state.chat || state.chat.id !== chatId) { state.queue = []; renderQueue(); state.dockToolOpen = {}; }   // each chat has its own queue
        state.chat = data.chat;
        state.pendingModel = null;
        state.localJobCards = [];
        state.messages = data.messages || [];
        if ((data.chat.project_id || null) !== (state.projectId || null)) {
            state.projectId = data.chat.project_id || null;
            renderProjectPicker();
        }
        const previousProfile = activeProfile();
        state.planFresh = false;
        state.prefs = data.prefs || {};
        state.pendingPrefs = {};
        state.autoScroll = true;
        try { localStorage.setItem(STORE_CHAT, String(chatId)); } catch (err) { /* ignore */ }
        renderChatLists();
        renderMessages({ force: true });
        renderModelPicker();
        renderAutoRun();
        renderPrefControls();
        if (state.prefs && typeof state.prefs.agent_graph === 'boolean') {
            setAgentGraphOpen(state.prefs.agent_graph, { persist: false });
        } else {
            syncAgentGraphForChat();
        }
        if (previousProfile !== activeProfile()) {
            if (isMergedModelPicker() && Array.isArray(state.allProfileModels)) {
                syncActiveProfileModelsFromAll();
                renderModelPicker();
                renderSubPicker();
                renderJudgePicker();
            renderHeliosPicker();
            } else {
                loadModels();
            }
        }
        if (!options || options.focus !== false) focusComposer();
        watchBackgroundRun(chatId);
    }

    // A turn keeps running on the server when the page goes away (background runs).
    // When a chat opens while one is still working, show it and reload when it ends.
    function describeRunEvent(event) {
        if (!event) return '';
        if (event.type === 'tool_call') return 'running ' + (event.name || 'a tool');
        if (event.type === 'tool_result') return (event.name || 'tool') + (event.summary ? ': ' + event.summary : ' finished');
        if (event.type === 'approval') return 'waiting for approval: ' + (event.name || 'a tool');
        if (event.type === 'subagent_start') return 'subagent started' + (event.codename ? ': ' + event.codename : (event.title ? ': ' + event.title : ''));
        if (event.type === 'subagent_done') return 'subagent finished' + (event.codename ? ': ' + event.codename : '');
        if (event.type === 'plan') return 'updated the plan';
        if (event.type === 'artifact') return 'artifact ' + (event.title || '');
        return '';
    }

    function clearRunBanner() {
        if (state.runTimer) { clearTimeout(state.runTimer); state.runTimer = null; }
        if (state.runFold) { state.runFold.stop(); state.runFold = null; }
        state.bgRunActive = false;
        state.bgStopping = null;
        state.bgPollNow = null;
        const old = document.querySelector('.pa-run-banner');
        if (old) old.remove();
        if (!state.busy && state.stageEls && state.stageEls.stop) {
            state.stageEls.stop.hidden = true;
            state.stageEls.stop.disabled = false;
        }
    }

    function showRunBanner(run) {
        const list = state.stageEls.messages;
        if (!list) return;
        let banner = list.querySelector('.pa-run-banner');
        if (!banner) {
            banner = h('div', { class: 'pa-run-banner', role: 'status' });
            list.appendChild(banner);
        }
        const recent = (run.recent || []).slice().reverse();
        let detail = '';
        for (let i = 0; i < recent.length && !detail; i += 1) detail = describeRunEvent(recent[i]);
        if (run.status === 'running') {
            state.bgRunActive = true;
            const isStopping = !!(run.stopping || (state.chat && state.bgStopping === state.chat.id));
            banner.classList.remove('is-ended');
            if (!state.runFold) {   // one animation for the banner's lifetime; re-renders keep it running
                const canvas = h('canvas', { class: 'pa-fold pa-fold-sm', 'aria-hidden': 'true', width: 56, height: 24 });
                state.runFold = { canvas: canvas, stop: foldAnimation(canvas) };
            }
            // Update banner elements in-place so the Stop button is never recreated mid-click!
            let labelEl = banner.querySelector('.pa-run-label');
            let detailEl = banner.querySelector('.pa-run-detail');
            let stopRun = banner.querySelector('.pa-run-stop');
            if (!stopRun || !labelEl) {
                clear(banner);
                banner.appendChild(state.runFold.canvas);
                labelEl = h('span', { class: 'pa-run-label' }, ['Working in the background']);
                detailEl = h('span', { class: 'pa-run-detail' }, []);
                stopRun = button('Stop', 'pa-btn pa-btn-sm pa-run-stop', function () { stopBackgroundRun(); }, 'stop');
                stopRun.title = 'Stop this background run';
                banner.appendChild(labelEl);
                banner.appendChild(detailEl);
                banner.appendChild(stopRun);
            }
            labelEl.textContent = isStopping ? 'Stopping background run…' : 'Working in the background';
            const detailText = isStopping ? 'Waiting for the current step to exit…' : detail;
            detailEl.textContent = detailText;
            detailEl.hidden = !detailText;
            stopRun.disabled = isStopping;
            const stopTxt = stopRun.querySelector('span:last-child');
            if (stopTxt) stopTxt.textContent = isStopping ? 'Stopping…' : 'Stop';
            else stopRun.textContent = isStopping ? 'Stopping…' : 'Stop';
            if (!state.busy && state.stageEls && state.stageEls.stop) {
                state.stageEls.stop.hidden = false;
                state.stageEls.stop.disabled = isStopping;
            }
        } else {
            state.bgRunActive = false;
            if (state.runFold) { state.runFold.stop(); state.runFold = null; }
            clear(banner);
            banner.classList.add('is-ended');
            banner.appendChild(h('span', { class: 'pa-run-label' }, ['Interrupted']));
            banner.appendChild(h('span', { class: 'pa-run-detail' }, [
                'The last turn stopped before it finished (the server restarted). Ask again to continue.']));
            if (!state.busy && state.stageEls && state.stageEls.stop) {
                state.stageEls.stop.hidden = true;
                state.stageEls.stop.disabled = false;
            }
        }
        scrollMessages();
    }

    // Follow a turn that runs in the background (the page was left and opened again, the connection broke, or
    // queued messages are being worked through): a banner with Stop, the queue, and the messages as they are saved.
    async function readRun(chatId) {
        const data = await api('GET', '/chats/' + chatId + '/run');
        return { run: data.run || null, queue: data.queue || [] };
    }

    async function watchBackgroundRun(chatId) {
        const wasStopping = !!(chatId && state.bgStopping === chatId);
        clearRunBanner();
        if (state.busy || !chatId) return;
        if (wasStopping) state.bgStopping = chatId;
        let info = null;
        try { info = await readRun(chatId); } catch (err) { state.bgStopping = null; return; }
        if (!state.chat || state.chat.id !== chatId || state.busy) { state.bgStopping = null; return; }
        state.queue = info.queue;
        renderQueue();
        const run = info.run;
        const running = !!(run && run.status === 'running') || info.queue.length > 0;
        if (run && run.status === 'interrupted' && !running) { state.bgStopping = null; showRunBanner(run); return; }
        if (!running) { state.bgStopping = null; return; }
        showRunBanner(run && run.status === 'running' ? run : { status: 'running', recent: [] });
        if (state.agentGraphOpen) syncAgentGraphForChat({ merge: true });
        let seen = run ? run.events : -1;
        const poll = async function () {
            state.runTimer = null;
            if (!state.chat || state.chat.id !== chatId || state.busy) { clearRunBanner(); return; }
            let next = info;
            try { next = await readRun(chatId); } catch (err) { /* keep the last state */ }
            if (!state.chat || state.chat.id !== chatId || state.busy) { clearRunBanner(); return; }
            state.queue = next.queue;
            renderQueue();
            const live = !!(next.run && next.run.status === 'running') || next.queue.length > 0;
            if (live) {
                if (next.run && next.run.events !== seen) {   // the turn saved something: show it
                    seen = next.run.events;
                    await refreshChatQuiet(chatId);
                }
                if (state.agentGraphOpen) {
                    syncAgentGraphForChat({ merge: true });
                }
                showRunBanner(next.run && next.run.status === 'running' ? next.run : { status: 'running', recent: [] });
                const delay = state.bgStopping === chatId ? 500 : (state.agentGraphOpen ? 1500 : 2500);
                state.runTimer = setTimeout(poll, delay);
                return;
            }
            clearRunBanner();
            delete state.runningChatIds[chatId];
            loadChats().catch(function () { /* ignore */ });
            openChat(chatId, { focus: false });
        };
        state.bgPollNow = function () {
            if (state.runTimer) { clearTimeout(state.runTimer); state.runTimer = null; }
            state.runTimer = setTimeout(poll, 220);
        };
        state.runTimer = setTimeout(poll, state.agentGraphOpen ? 1500 : 2500);
    }

    async function refreshChatQuiet(chatId) {
        try {
            const data = await api('GET', '/chats/' + chatId);
            if (!state.chat || state.chat.id !== chatId || state.busy) return;
            const messages = data.messages || [];
            if (messages.length !== state.messages.length) {
                const list = state.stageEls.messages;
                const prevTop = list ? list.scrollTop : 0;
                const keepPos = !state.autoScroll;
                state.messages = messages;
                if (data.prefs) state.prefs = data.prefs;
                renderMessages({ preserveScroll: keepPos });
                if (keepPos && list) list.scrollTop = prevTop;
            }
        } catch (err) { /* the next poll tries again */ }
    }

    async function stopBackgroundRun() {
        if (!state.chat) return;
        const chatId = state.chat.id;
        state.bgStopping = chatId;
        showRunBanner({ status: 'running', stopping: true, recent: [] });
        try {
            const res = await api('POST', '/chats/' + chatId + '/cancel', {});
            if (res && Array.isArray(res.queue)) {
                state.queue = res.queue;
                renderQueue();
            }
            if (res && !res.cancelled && (!res.queue || !res.queue.length)) {
                clearRunBanner();
                openChat(chatId, { focus: false });
                return;
            }
            if (state.bgPollNow) state.bgPollNow();
        } catch (err) {
            state.bgStopping = null;
            showError(err.message);
        }
    }

    function renderQueue() {
        const host = state.stageEls.queueHost;
        if (!host) return;
        clear(host);
        const items = state.queue || [];
        host.hidden = !items.length;
        if (!items.length) return;
        host.appendChild(h('div', { class: 'pa-queue-head' }, [
            h('strong', { text: 'Queued (' + items.length + ')' }),
            h('span', { class: 'pa-muted', text: 'They run one after the other when the answer is done.' }),
            button('Clear', 'pa-link-btn', function () { clearQueue(); }),
        ]));
        items.forEach(function (item) {
            const now = button('Now', 'pa-link-btn', function () { queueNow(item.id); });
            now.title = 'Stop the running answer and send this next';
            const remove = button('', 'pa-icon-btn pa-queue-remove', function () { removeQueued(item.id); }, 'close');
            remove.setAttribute('aria-label', 'Remove this message from the queue');
            remove.title = 'Remove from the queue';
            host.appendChild(h('div', { class: 'pa-queue-item' }, [
                h('span', { class: 'pa-queue-pos', text: String(item.position) }),
                h('span', { class: 'pa-queue-text', text: item.text, title: item.text }),
                now,
                remove,
            ]));
        });
    }

    async function queueCall(method, path) {
        if (!state.chat) return;
        try {
            const data = await api(method, '/chats/' + state.chat.id + path, method === 'POST' ? {} : undefined);
            state.queue = data.queue || [];
            renderQueue();
            return data;
        } catch (err) {
            showError(err.message);
            return null;
        }
    }

    function removeQueued(id) { return queueCall('DELETE', '/queue/' + id); }
    function clearQueue() { return queueCall('DELETE', '/queue'); }
    async function queueNow(id) {
        const data = await queueCall('POST', '/queue/' + id + '/now');
        if (data && state.chat && !state.busy) watchBackgroundRun(state.chat.id);
    }

    // Typed while an answer is still being written: the server keeps it and runs it next.
    async function queueMessage(prompt, interrupt, files) {
        if (!state.chat) return;
        files = files || [];
        const input = state.stageEls.input;
        if (input) { input.value = ''; input.dispatchEvent(new Event('input')); }
        let response;
        try {
            response = await fetch('/api/agent/chats/' + state.chat.id + '/messages', {
                method: 'POST', credentials: 'same-origin',
                headers: { 'Content-Type': 'application/json', 'Accept': 'application/json', 'X-CSRF-Token': CSRF },
                body: JSON.stringify({ message: prompt, context: state.context, interrupt: !!interrupt, attachments: files }),
            });
        } catch (err) {
            if (input) input.value = prompt;
            showError('The message could not be sent: ' + err.message);
            return;
        }
        const type = response.headers.get('Content-Type') || '';
        if (type.indexOf('application/json') < 0) {
            // The answer had just ended, so the server started this message as a normal turn: follow it.
            try { response.body.cancel(); } catch (err) { /* ignore */ }
            if (state.chat && !state.busy) watchBackgroundRun(state.chat.id);
            return;
        }
        let data = null;
        try { data = await response.json(); } catch (err) { data = null; }
        if (!response.ok) {
            if (input) input.value = prompt;
            showError((data && (data.message || data.error)) || ('Request failed (' + response.status + ')'));
            return;
        }
        state.queue = (data && data.queue) || [];
        renderQueue();
    }

    async function newChat() {
        if (state.busy) detachStream();
        clearRunBanner();
        state.autoScroll = true;
        const body = {};
        if (state.projectId) body.project_id = state.projectId;
        if (!state.chat && state.pendingModel) body.model = state.pendingModel;
        // Leave the endpoint unset when following the server default.
        const profileForChat = state.chat ? '' : newChatChoice();
        const modelsFor = activeProfile();
        if (profileForChat) {
            body.provider = profileForChat;
            if (state.pendingPrefs) delete state.pendingPrefs.profile;
        }
        const data = await api('POST', '/chats', body);
        state.pendingModel = null;
        state.chat = data.chat;
        state.messages = [];
        state.localJobCards = [];
        state.prefs = data.prefs || {};
        const pending = Object.assign({}, state.pendingPrefs || {});
        state.pendingPrefs = {};
        if (Object.keys(pending).length) {
            try {
                const saved = await api('PUT', '/chats/' + data.chat.id + '/prefs', pending);
                state.prefs = saved.prefs || {};
            } catch (err) { showError(err.message); }
        }
        renderPrefControls();
        if (activeProfile() !== modelsFor || body.provider) loadModels();
        const chatSearch = document.getElementById('pa-chat-search');
        if (chatSearch) chatSearch.value = '';
        state.chats.unshift(data.chat);
        try { localStorage.setItem(STORE_CHAT, String(data.chat.id)); } catch (err) { /* ignore */ }
        renderChatLists();
        renderMessages();
        renderModelPicker();
        renderAutoRun();
        syncAgentGraphForChat();
        focusComposer();
    }

    async function renameChat(chat) {
        const title = window.prompt('Chat title', chat.title || '');
        if (!title) return;
        const data = await api('PATCH', '/chats/' + chat.id, { title: title });
        const index = state.chats.findIndex(function (item) { return item.id === chat.id; });
        if (index >= 0) state.chats[index] = data.chat;
        if (state.chat && state.chat.id === chat.id) state.chat = data.chat;
        renderChatLists();
    }

    async function deleteChat(chat) {
        if (!window.confirm('Delete "' + (chat.title || 'this chat') + '"? The audit trail stays on the server.')) return;
        await api('DELETE', '/chats/' + chat.id);
        state.chats = state.chats.filter(function (item) { return item.id !== chat.id; });
        if (state.chat && state.chat.id === chat.id) {
            state.chat = null;
            state.messages = [];
            renderMessages();
            syncAgentGraphForChat();
        }
        renderChatLists();
    }

    async function rewindChat(messageId) {
        if (!state.chat) return;
        if (!window.confirm('Hide this question and everything after it, then ask again?')) return;
        await api('POST', '/chats/' + state.chat.id + '/rewind', { message_id: messageId });
        const data = await api('GET', '/chats/' + state.chat.id);
        state.messages = data.messages || [];
        renderMessages();
        syncAgentGraphForChat();
    }

    // ---------------------------------------------------------------------
    // messages
    // ---------------------------------------------------------------------
    function messageText() {
        const input = state.stageEls.input;
        return input ? input.value.trim() : '';
    }

    // ---- files attached directly to a message ----------------------------------------------------------
    // Each file is uploaded on its own into the chat's workspace (attachments/chat-<id>/) and the message
    // carries the paths; the server sends images and PDFs to models that take them, text inline otherwise.
    state.attachments = [];
    let attachLimits = null;

    async function loadAttachLimits() {
        if (attachLimits) return attachLimits;
        try { attachLimits = await api('GET', '/attachments/limits'); } catch (err) {
            attachLimits = { max_upload_bytes: 512 * 1024 * 1024, max_upload_label: '512 MB', max_attachments: 10, folder: 'attachments' };
        }
        return attachLimits;
    }

    function fileSizeText(bytes) {
        const n = Number(bytes) || 0;
        if (n < 1024) return n + ' B';
        if (n < 1024 * 1024) return Math.round(n / 1024) + ' KB';
        if (n < 1024 * 1024 * 1024) return (n / (1024 * 1024)).toFixed(1) + ' MB';
        return (n / (1024 * 1024 * 1024)).toFixed(2) + ' GB';
    }

    function renderAttachments() {
        const host = state.stageEls.attachHost;
        if (!host) return;
        clear(host);
        host.hidden = !state.attachments.length;
        state.attachments.forEach(function (item) {
            const label = item.status === 'uploading'
                ? item.name + ' · ' + Math.round((item.progress || 0) * 100) + '%'
                : item.name + ' · ' + fileSizeText(item.size);
            const remove = button('', 'pa-icon-btn pa-attach-remove', function () { removeAttachment(item); }, 'close');
            remove.setAttribute('aria-label', 'Remove ' + item.name);
            host.appendChild(h('div', {
                class: 'pa-attach-chip is-' + item.status, role: 'listitem',
                title: item.status === 'error' ? (item.error || 'Upload failed') : (item.path || item.name),
            }, [icon('clip', 12), h('span', { class: 'pa-attach-name', text: label }), remove]));
        });
    }

    function removeAttachment(item) {
        if (item.xhr && item.status === 'uploading') { try { item.xhr.abort(); } catch (err) { /* ignore */ } }
        state.attachments = state.attachments.filter(function (other) { return other !== item; });
        renderAttachments();
    }

    function uploadAttachment(item, file) {
        return new Promise(function (resolve) {
            const form = new FormData();
            form.append('files', file, file.name);
            form.append('path', (attachLimits.folder || 'attachments') + '/chat-' + state.chat.id);
            if (state.chat.project_id) form.append('project_id', String(state.chat.project_id));
            const xhr = new XMLHttpRequest();
            item.xhr = xhr;
            xhr.open('POST', '/api/agent/workspace/upload');
            xhr.setRequestHeader('X-CSRF-Token', CSRF);
            xhr.upload.onprogress = function (event) {
                if (event.lengthComputable) { item.progress = event.loaded / event.total; renderAttachments(); }
            };
            xhr.onload = function () {
                let data = null;
                try { data = JSON.parse(xhr.responseText); } catch (err) { data = null; }
                if (xhr.status >= 200 && xhr.status < 300 && data && data.files && data.files[0]) {
                    item.status = 'ready';
                    item.path = data.files[0].path;
                    item.size = data.files[0].bytes;
                } else {
                    item.status = 'error';
                    item.error = (data && data.message) || (xhr.status === 413 ? 'The file is too large.' : 'Upload failed (' + xhr.status + ')');
                    showError(item.name + ': ' + item.error);
                }
                renderAttachments();
                resolve();
            };
            xhr.onerror = function () { item.status = 'error'; item.error = 'Upload failed'; renderAttachments(); resolve(); };
            xhr.onabort = function () { resolve(); };
            xhr.send(form);
        });
    }

    async function addAttachments(fileList) {
        const files = Array.prototype.slice.call(fileList || []);
        if (!files.length) return;
        const limits = await loadAttachLimits();
        if (!state.chat) {
            try { await newChat(); } catch (err) { showError(err.message); return; }
        }
        const room = (limits.max_attachments || 10) - state.attachments.length;
        if (files.length > room) showError('At most ' + (limits.max_attachments || 10) + ' files per message.');
        const jobs = [];
        files.slice(0, Math.max(0, room)).forEach(function (file) {
            const item = { name: file.name, size: file.size, status: 'uploading', progress: 0 };
            if (file.size > limits.max_upload_bytes) {
                item.status = 'error';
                item.error = 'Larger than ' + (limits.max_upload_label || fileSizeText(limits.max_upload_bytes));
                showError(file.name + ': ' + item.error + '.');
                state.attachments.push(item);
                return;
            }
            state.attachments.push(item);
            jobs.push(uploadAttachment(item, file));
        });
        renderAttachments();
        await Promise.all(jobs);
    }

    /** Paths of the uploaded attachments; null (with a message) while one is still uploading. */
    function takeAttachments() {
        if (state.attachments.some(function (item) { return item.status === 'uploading'; })) {
            showError('Wait until the attached files are uploaded.');
            return null;
        }
        const ready = state.attachments.filter(function (item) { return item.status === 'ready' && item.path; });
        return ready.map(function (item) { return { path: item.path, name: item.name, size: item.size }; });
    }

    function clearAttachments() {
        state.attachments = [];
        renderAttachments();
    }

    /** A stored user message: its text and the files listed in its <attachments> block. */
    function splitAttachments(content) {
        const text = String(content || '');
        const match = /\n*<attachments>\n([\s\S]*?)\n<\/attachments>\s*$/.exec(text);
        if (!match) return { text: text, files: [] };
        const files = match[1].split('\n').map(function (line) {
            const m = /^- (.+?) \(([^,()]+), ([^()]+)\)$/.exec(line.trim());
            return m ? { path: m[1], type: m[2], size: m[3] } : null;
        }).filter(Boolean);
        return { text: text.slice(0, match.index).replace(/\s+$/, ''), files: files };
    }

    function attachmentChips(files) {
        return h('div', { class: 'pa-msg-attachments', role: 'list' }, files.map(function (file) {
            const name = file.path.split('/').pop();
            return h('span', { class: 'pa-attach-chip is-ready', role: 'listitem', title: file.path + ' (' + file.type + ')' },
                [icon('clip', 12), h('span', { class: 'pa-attach-name', text: name + ' · ' + file.size })]);
        }));
    }

    function focusComposer(force) {
        const input = state.stageEls.input;
        if (!input) return;
        // On phones and tablets focusing opens the keyboard over the conversation: only on request.
        const touch = window.matchMedia && window.matchMedia('(pointer: coarse)').matches;
        if (touch && !force) return;
        setTimeout(function () {
            const active = document.activeElement;
            const busyElsewhere = active && active !== input && active !== document.body
                && /^(INPUT|TEXTAREA|SELECT)$/.test(active.tagName);
            if (!busyElsewhere && !document.querySelector('.pa-modal-overlay')) input.focus({ preventScroll: true });
        }, 30);
    }

    function toolResultFor(callId) {
        const row = state.messages.find(function (message) {
            return message.role === 'tool' && String(message.tool_call_id) === String(callId);
        });
        if (!row) return null;
        try { return JSON.parse(row.content || '{}'); } catch (err) { return { summary: row.content }; }
    }

    function prettyValue(value) {
        if (value == null || value === '') return '';
        if (typeof value === 'string') {
            const trimmed = value.trim();
            if (trimmed && (trimmed[0] === '{' || trimmed[0] === '[')) {
                try { return JSON.stringify(JSON.parse(trimmed), null, 2); } catch (err) { /* not JSON */ }
            }
            return value;
        }
        try { return JSON.stringify(value, null, 2); } catch (err) { return String(value); }
    }

    function appendInline(parent, text) {
        const pattern = /(\*\*[^*]+\*\*|`[^`]+`|\[[^\]]+\]\((https?:\/\/[^)\s]+)\))/g;
        let last = 0;
        let match;
        while ((match = pattern.exec(text)) !== null) {
            if (match.index > last) parent.appendChild(document.createTextNode(text.slice(last, match.index)));
            const token = match[0];
            if (token.startsWith('**')) {
                parent.appendChild(h('strong', { text: token.slice(2, -2) }));
            } else if (token.startsWith('`')) {
                parent.appendChild(h('code', { class: 'pa-inline-code', text: token.slice(1, -1) }));
            } else {
                const label = token.slice(1, token.indexOf(']'));
                const url = token.slice(token.indexOf('](') + 2, -1);
                parent.appendChild(h('a', { href: url, target: '_blank', rel: 'noopener noreferrer', text: label }));
            }
            last = match.index + token.length;
        }
        if (last < text.length) parent.appendChild(document.createTextNode(text.slice(last)));
    }

    function renderMarkdown(text) {
        const frag = document.createDocumentFragment();
        const lines = String(text || '').replace(/\r\n/g, '\n').split('\n');
        let index = 0;
        let paragraph = [];
        let list = null;
        const flushParagraph = function () {
            if (!paragraph.length) return;
            const p = h('p', { class: 'pa-msg-text' });
            appendInline(p, paragraph.join('\n'));
            frag.appendChild(p);
            paragraph = [];
        };
        const flushList = function () {
            if (list) { frag.appendChild(list); list = null; }
        };
        const splitRow = function (line) {
            return line.trim().replace(/^\|/, '').replace(/\|$/, '').split('|').map(function (cell) { return cell.trim(); });
        };
        const isTableRow = function (line) { return /^\s*\|.*\|\s*$/.test(line); };
        const isSeparator = function (line) {
            if (!isTableRow(line)) return false;
            const cells = splitRow(line);
            return cells.length > 0 && cells.every(function (cell) { return /^:?-{3,}:?$/.test(cell); });
        };
        while (index < lines.length) {
            const line = lines[index];
            const fence = line.match(/^```([A-Za-z0-9_+-]*)\s*$/);
            if (fence) {
                flushParagraph(); flushList();
                const codeLines = [];
                index += 1;
                while (index < lines.length && !/^```\s*$/.test(lines[index])) {
                    codeLines.push(lines[index]);
                    index += 1;
                }
                index += 1;
                const pre = h('pre', { class: 'pa-code-block' });
                pre.appendChild(h('code', { text: codeLines.join('\n') }));
                frag.appendChild(pre);
                continue;
            }
            if (isTableRow(line)) {
                const tableLines = [];
                while (index < lines.length && isTableRow(lines[index])) {
                    tableLines.push(lines[index]);
                    index += 1;
                }
                if (tableLines.length >= 2 && isSeparator(tableLines[1])) {
                    flushParagraph(); flushList();
                    const headers = splitRow(tableLines[0]);
                    const wrap = h('div', { class: 'pa-md-table-wrap' });
                    const table = h('table', { class: 'pa-md-table' });
                    const thead = h('thead');
                    const headRow = h('tr');
                    headers.forEach(function (cell) {
                        const th = h('th');
                        appendInline(th, cell);
                        headRow.appendChild(th);
                    });
                    thead.appendChild(headRow);
                    table.appendChild(thead);
                    const tbody = h('tbody');
                    tableLines.slice(2).forEach(function (rowLine) {
                        const cells = splitRow(rowLine);
                        const tr = h('tr');
                        headers.forEach(function (_, cellIndex) {
                            const td = h('td');
                            appendInline(td, cells[cellIndex] || '');
                            tr.appendChild(td);
                        });
                        tbody.appendChild(tr);
                    });
                    table.appendChild(tbody);
                    wrap.appendChild(table);
                    frag.appendChild(wrap);
                    continue;
                }
                // Not a table after all: treat the collected lines as prose.
                lines.splice(index - tableLines.length, tableLines.length);
                index -= tableLines.length;
            }
            const heading = line.match(/^(#{1,4})\s+(.+)$/);
            if (heading) {
                flushParagraph(); flushList();
                const level = heading[1].length;
                const node = h('h' + (level + 1), { class: 'pa-md-heading' });
                appendInline(node, heading[2]);
                frag.appendChild(node);
                index += 1;
                continue;
            }
            const bullet = line.match(/^\s*[-*]\s+(.+)$/);
            const numbered = line.match(/^\s*\d+[.)]\s+(.+)$/);
            if (bullet || numbered) {
                flushParagraph();
                const type = bullet ? 'ul' : 'ol';
                if (!list || list.tagName.toLowerCase() !== type) {
                    flushList();
                    list = h(type, { class: 'pa-md-list' });
                }
                const li = h('li');
                appendInline(li, (bullet || numbered)[1]);
                list.appendChild(li);
                index += 1;
                continue;
            }
            if (!line.trim()) {
                flushParagraph(); flushList();
                index += 1;
                continue;
            }
            if (/^\s*---+\s*$/.test(line)) {
                flushParagraph(); flushList();
                frag.appendChild(h('hr', { class: 'pa-md-rule' }));
                index += 1;
                continue;
            }
            paragraph.push(line.trim());
            index += 1;
        }
        flushParagraph(); flushList();
        return frag;
    }

    function toolStatus(result) {
        if (!result) return { key: 'running', label: 'running' };
        if (result.ok === false) return { key: 'error', label: 'error' };
        return { key: 'ok', label: 'done' };
    }

    function renderToolTable(calls, resultFor) {
        if (!calls || !calls.length) return null;
        const wrap = h('div', { class: 'pa-tool-table-wrap' });
        const table = h('table', { class: 'pa-tool-table' }, [
            h('thead', {}, [h('tr', {}, [
                h('th', { text: 'Tool' }),
                h('th', { text: 'Status' }),
                h('th', { class: 'pa-tool-col-summary', text: 'Result' }),
                h('th', { class: 'pa-tool-col-toggle' }),
            ])]),
        ]);
        const tbody = h('tbody');
        calls.forEach(function (call, index) {
            const fn = call.function || {};
            const name = fn.name || 'tool';
            const result = resultFor ? resultFor(call.id) : null;
            const status = toolStatus(result);
            const summary = result ? (result.summary || result.error || '') : 'Running…';
            const detail = h('tr', { class: 'pa-tool-detail-row', hidden: true });
            const detailCell = h('td', { colspan: '4' });
            const panel = h('div', { class: 'pa-tool-detail-panel' });
            const grid = h('div', { class: 'pa-tool-detail-grid' });
            const argSection = h('section', {}, [
                h('div', { class: 'pa-tool-detail-label', text: 'Arguments' }),
                h('pre', { class: 'pa-tool-pre', text: prettyValue(fn.arguments) || '{}' }),
            ]);
            const resultSection = h('section', {}, [
                h('div', { class: 'pa-tool-detail-label', text: 'Result' }),
                h('pre', { class: 'pa-tool-pre', text: result ? prettyValue(result.preview || result) : 'Waiting for the tool…' }),
            ]);
            grid.appendChild(argSection);
            grid.appendChild(resultSection);
            panel.appendChild(grid);
            if (result && result.preview) {
                panel.appendChild(h('div', { class: 'pa-tool-detail-actions' }, [
                    button('Copy result', 'pa-link-btn', function () {
                        if (navigator.clipboard) navigator.clipboard.writeText(String(result.preview)).catch(function () { /* ignore */ });
                    }),
                ]));
            }
            detailCell.appendChild(panel);
            detail.appendChild(detailCell);
            const row = h('tr', {
                class: 'pa-tool-row is-' + status.key,
                tabindex: '0',
                title: 'Show arguments and result',
                dataset: call.id != null ? { callId: String(call.id) } : null,
                onclick: function () { detail.hidden = !detail.hidden; row.classList.toggle('is-open', !detail.hidden); },
            }, [
                h('td', { class: 'pa-tool-cell-name' }, [
                    h('span', { class: 'pa-tool-table-icon' }, [icon(status.key === 'error' ? 'warn' : 'tools', 13)]),
                    h('span', { class: 'pa-tool-table-nameblock' }, [
                        h('span', { class: 'pa-tool-table-name', text: name.replace(/_/g, ' ') }),
                        h('code', { class: 'pa-tool-table-raw', text: name }),
                    ]),
                ]),
                h('td', { class: 'pa-tool-cell-status' }, [
                    h('span', { class: 'pa-tool-status is-' + status.key }, [
                        h('span', { class: 'pa-tool-dot' }),
                        h('span', { text: status.label }),
                        result && result.duration_ms != null ? h('span', { class: 'pa-tool-ms', text: result.duration_ms < 1000 ? result.duration_ms + ' ms' : (result.duration_ms / 1000).toFixed(1) + ' s' }) : null,
                    ]),
                ]),
                h('td', { class: 'pa-tool-cell-summary', text: summary || 'No result stored.' }),
                h('td', { class: 'pa-tool-cell-toggle' }, [icon('chevron', 13)]),
            ]);
            row.addEventListener('keydown', function (event) {
                if (event.key === 'Enter' || event.key === ' ') {
                    event.preventDefault();
                    detail.hidden = !detail.hidden;
                    row.classList.toggle('is-open', !detail.hidden);
                }
            });
            tbody.appendChild(row);
            tbody.appendChild(detail);
            appendJobRows(tbody, name, result);
        });
        table.appendChild(tbody);
        wrap.appendChild(table);
        return wrap;
    }

    // Tool calls of one answer, as much as the interface level asks for:
    // summary = one line, chips = one line with the tool names, table = every call.
    function renderToolBlock(calls, resultFor, openState) {
        if (!calls || !calls.length) return null;
        const table = renderToolTable(calls, resultFor);
        const mode = ui('tool_detail');
        if (mode === 'table') return table;
        let running = 0;
        let failed = 0;
        const jobIds = [];
        calls.forEach(function (call) {
            const result = resultFor ? resultFor(call.id) : null;
            if (!result) running += 1;
            else if (result.ok === false) failed += 1;
            modelRunJobs((call.function || {}).name, result).forEach(function (job) {
                if (job.job_id && jobIds.indexOf(String(job.job_id)) < 0) jobIds.push(String(job.job_id));
            });
        });
        const n = calls.length;
        const label = running
            ? 'Working · ' + n + ' tool' + (n === 1 ? '' : 's')
            : 'Used ' + n + ' tool' + (n === 1 ? '' : 's') + (failed ? ' · ' + failed + ' failed' : '');
        const details = h('details', { class: 'pa-tool-summary' + (failed ? ' has-error' : '') + (running ? ' is-running' : '') });
        if (openState && openState.open) details.open = true;
        details.addEventListener('toggle', function () { if (openState) openState.open = details.open; });
        const summary = h('summary', {}, [h('span', { class: 'pa-tool-summary-dot' }), h('span', { class: 'pa-tool-summary-text', text: label })]);
        if (jobIds.length) {
            // Model runs started in this answer: count and live state, kept current by watchJob.
            const jobsNode = h('span', { class: 'pa-tool-summary-jobs', dataset: { paJobs: jobIds.join(',') } });
            paintJobSummary(jobsNode);
            summary.appendChild(jobsNode);
        }
        if (mode === 'chips') {
            const names = [];
            calls.forEach(function (call) {
                const name = ((call.function || {}).name || 'tool').replace(/_/g, ' ');
                if (names.indexOf(name) < 0) names.push(name);
            });
            const chips = h('span', { class: 'pa-tool-summary-chips' });
            names.slice(0, 5).forEach(function (name) { chips.appendChild(h('span', { class: 'pa-tool-chip', text: name })); });
            if (names.length > 5) chips.appendChild(h('span', { class: 'pa-tool-chip is-more', text: '+' + (names.length - 5) }));
            summary.appendChild(chips);
        }
        summary.appendChild(icon('chevron', 12));
        details.appendChild(summary);
        details.appendChild(table);
        return details;
    }

    function addMessageNode(role, text, options) {
        const wrap = h('div', { class: 'pa-msg pa-msg-' + role });
        if (role === 'assistant') {
            wrap.appendChild(h('div', { class: 'pa-msg-avatar' }, [icon('spark', 16)]));
        }
        const bubble = h('div', { class: 'pa-msg-bubble' });
        if (text) {
            String(text).split(/\n{2,}/).forEach(function (paragraph) {
                bubble.appendChild(h('p', { class: 'pa-msg-text', text: paragraph }));
            });
        }
        if (options && options.node) bubble.appendChild(options.node);
        wrap.appendChild(bubble);
        return { wrap: wrap, bubble: bubble };
    }

    function renderMessages(opts) {
        renderContextBar();
        renderPlanCard();
        const list = state.stageEls.messages;
        if (!list) return;
        clear(list);
        if (!state.chat) {
            renderEmptyState(list);
            syncScrollBtn();
            return;
        }
        if (!state.messages.length) {
            renderEmptyState(list);
            syncScrollBtn();
            return;
        }
        let lastAssistantId = null;
        state.messages.forEach(function (message) { if (message.role === 'assistant') lastAssistantId = message.id; });

        // One assistant turn can span several model rounds (text → tool calls →
        // text). Group them under one avatar and one bubble so the conversation
        // reads as a single answer instead of a stack of separate messages.
        let group = [];
        const flush = function () {
            if (!group.length) return;
            const combinedText = group
                .map(function (message) { return String(message.content || '').trim(); })
                .filter(Boolean)
                .join('\n\n');
            const wrap = h('div', { class: 'pa-msg pa-msg-assistant' }, [
                h('div', { class: 'pa-msg-avatar' }, [icon('spark', 16)]),
            ]);
            const bubble = h('div', { class: 'pa-msg-bubble' });
            const allCalls = [];
            group.forEach(function (message) {
                (message.tool_calls || []).forEach(function (call) { allCalls.push(call); });
            });
            const toolTable = renderToolBlock(allCalls, toolResultFor);
            if (toolTable) bubble.appendChild(toolTable);
            renderCoworkHistory(allCalls, toolResultFor).forEach(function (node) { bubble.appendChild(node); });
            if (combinedText) bubble.appendChild(renderMarkdown(combinedText));
            const interrupted = group.some(function (message) { return message.interrupted; });
            if (interrupted) bubble.appendChild(h('div', { class: 'pa-interrupted', text: 'Stopped' }));
            const actions = h('div', { class: 'pa-msg-actions' });
            if (combinedText) {
                actions.appendChild(button('Copy', 'pa-link-btn', function () {
                    if (navigator.clipboard) navigator.clipboard.writeText(combinedText).catch(function () { /* ignore */ });
                }));
            }
            const containsLast = group.some(function (message) { return message.id === lastAssistantId; });
            if (containsLast) {
                const firstId = group[0] && group[0].id != null ? group[0].id : Infinity;
                const userMessage = state.messages.slice().reverse().find(function (item) {
                    return item.role === 'user' && item.id < firstId;
                });
                if (userMessage) {
                    actions.appendChild(button('Regenerate', 'pa-link-btn', function () {
                        rewindChat(userMessage.id);
                    }));
                }
                const modelMessage = group.slice().reverse().find(function (message) { return message.model; });
                if (modelMessage && modelMessage.model && ui('model_label')) {
                    actions.appendChild(h('span', { class: 'pa-msg-model', text: formatModelDisplay(modelMessage.model) }));
                }
            }
            if (actions.children.length) bubble.appendChild(actions);
            wrap.appendChild(bubble);
            list.appendChild(wrap);
            group = [];
        };

        state.messages.forEach(function (message) {
            if (message.role === 'user' && message.name === 'system') {
                // Written by Phonos (e.g. a campaign waking up when its jobs finished), not by the user.
                flush();
                const note = addMessageNode('system', '');
                note.bubble.appendChild(h('div', { class: 'pa-msg-system-label', text: 'System' }));
                String(message.content || '').split(/\n{2,}/).forEach(function (paragraph) {
                    note.bubble.appendChild(h('p', { class: 'pa-msg-text', text: paragraph }));
                });
                list.appendChild(note.wrap);
                return;
            }
            if (message.role === 'user') {
                flush();
                const parts = splitAttachments(message.content || '');
                const node = addMessageNode('user', parts.text, parts.files.length ? { node: attachmentChips(parts.files) } : null);
                list.appendChild(node.wrap);
                return;
            }
            if (message.role === 'assistant') {
                group.push(message);
            }
            // Tool rows are results for the cards already shown in the assistant
            // group; they are not separate conversation bubbles.
        });
        flush();
        (state.localJobCards || []).forEach(function (card) {
            if (card && card.parentNode !== list) list.appendChild(card);
        });
        if (!(opts && opts.preserveScroll)) scrollMessages(!!(opts && opts.force));
        else syncScrollBtn();
    }

    function renderEmptyState(list) {
        const compact = isCompact();
        if (!copilotReady()) {
            const admin = isAdminUser();
            list.appendChild(h('div', { class: 'pa-empty' + (compact ? ' is-compact' : '') }, [
                h('h2', { text: 'Pandora needs a model' }),
                h('p', { text: admin ? 'Connect one that runs on this server, or a cloud provider with your API key.'
                    : 'An administrator has to connect one before Pandora can answer.' }),
                admin ? button('Set up Pandora', 'pa-btn pa-btn-primary', function () { openSetup('model'); }) : null,
            ]));
            return;
        }
        const starts = [
            ['folder', 'Project overview', 'Summarize recent activity in this project and link the relevant files.'],
            ['search', 'Review jobs', 'Which recent jobs need attention? Summarize their status and any reported errors.'],
            ['file', 'Find outputs', 'List the latest output files in this project and explain what each file contains.']
        ];
        const choices = h('div', { class: 'pa-starters' }, starts.map(([symbol, title, prompt]) =>
            h('button', { type: 'button', class: 'pa-starter', title: prompt, onclick: function () {
                const input = state.stageEls.input;
                if (!input) return;
                input.value = input.value.trim() ? input.value + '\n' + prompt : prompt;
                input.dispatchEvent(new Event('input', { bubbles: true }));
                input.focus();
            } }, [icon(symbol, 17), h('span', { text: title })])));
        list.appendChild(h('div', { class: 'pa-empty pa-start' + (compact ? ' is-compact' : '') }, [
            h('div', { class: 'pa-start-mark' }, [icon('spark', 22)]),
            h('h2', { text: 'What would you like to explore?' }),
            h('p', { text: 'Choose a starting question to edit, or attach a file below.' }),
            choices
        ]));
    }

    function syncScrollBtn() {
        const btn = state.stageEls.scrollBtn;
        const list = state.stageEls.messages;
        if (!btn || !list) return;
        const gap = list.scrollHeight - list.scrollTop - list.clientHeight;
        btn.hidden = state.autoScroll || gap < 80;
    }

    function scrollMessages(force) {
        const list = state.stageEls.messages;
        if (!list) return;
        if (force) {
            state.autoScroll = true;
            list.scrollTop = list.scrollHeight;
            syncScrollBtn();
            return;
        }
        if (state.autoScroll) {
            list.scrollTop = list.scrollHeight;
        }
        syncScrollBtn();
    }

    // ---------------------------------------------------------------------------------------
    // Working indicator: a small protein chain (N→C rainbow) that folds into a helix hairpin
    // and unfolds again while the model works. Canvas 2D, no dependencies; static when the
    // user prefers reduced motion.
    // ---------------------------------------------------------------------------------------
    const FOLD_N = 30;
    const FOLD_PERIOD = 9000;
    let foldShapes = null;

    function foldTargets() {
        if (foldShapes) return foldShapes;
        const centre = function (pts) {
            const c = [0, 0, 0];
            pts.forEach(function (p) { c[0] += p[0]; c[1] += p[1]; c[2] += p[2]; });
            return pts.map(function (p) { return [p[0] - c[0] / pts.length, p[1] - c[1] / pts.length, p[2] - c[2] / pts.length]; });
        };
        const nat = [];
        const delay = [];
        for (let i = 0; i < FOLD_N; i += 1) {
            let x; let y; let z;
            if (i < 12) {            // helix 1 nucleates first, from its middle
                const a = i * 1.75; x = -3.4 + 1.3 * Math.cos(a); z = 1.3 * Math.sin(a); y = -8 + i * 1.45;
                delay.push(0.12 * Math.abs(i - 6) / 6);
            } else if (i < 16) {     // turn
                const u = (i - 11) / 5; x = -3.4 + 6.8 * u; y = 8.4 + 2 * Math.sin(u * Math.PI); z = 0.5 * Math.sin(u * 6);
                delay.push(0.22 + 0.03 * (i - 12));
            } else {                 // helix 2 zips back onto helix 1, starting at the turn
                const k = i - 16; const a = k * 1.75 + 1; x = 3.4 + 1.3 * Math.cos(a); z = 1.3 * Math.sin(a); y = 8 - k * 1.25;
                delay.push(0.32 + 0.3 * k / 13);
            }
            nat.push([x, y, z]);
        }
        let seed = 11;
        const rnd = function () { seed = (seed * 16807) % 2147483647; return seed / 2147483647; };
        const coil = [[0, 0, 0]];
        for (let i = 1; i < FOLD_N; i += 1) {
            const t = rnd() * Math.PI * 2; const p = Math.acos(2 * rnd() - 1); const q = coil[i - 1];
            coil.push([q[0] + 1.7 * Math.sin(p) * Math.cos(t), q[1] + 1.1 * Math.sin(p) * Math.sin(t) + 0.68, q[2] + 1.6 * Math.cos(p)]);
        }
        foldShapes = { nat: centre(nat), coil: centre(coil), delay: delay };
        return foldShapes;
    }

    function foldProgress(t) {      // t in [0, 1) over one loop: coil, fold, folded, unfold
        const ease = function (x) { x = Math.max(0, Math.min(1, x)); return x * x * (3 - 2 * x); };
        if (t < 0.12) return 0;
        if (t < 0.5) return ease((t - 0.12) / 0.38);
        if (t < 0.76) return 1;
        return 1 - ease((t - 0.76) / 0.24);
    }

    function drawFold(canvas, now, still) {
        const ctx = canvas.getContext('2d');
        if (!ctx) return;
        const dpr = Math.min(window.devicePixelRatio || 1, 2);
        const w = canvas.clientWidth || 84; const hgt = canvas.clientHeight || 36;
        if (canvas.width !== Math.round(w * dpr)) { canvas.width = Math.round(w * dpr); canvas.height = Math.round(hgt * dpr); }
        ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
        ctx.clearRect(0, 0, w, hgt);
        const shapes = foldTargets();
        const t = still ? 0.6 : (now % FOLD_PERIOD) / FOLD_PERIOD;
        const p = foldProgress(t);
        const yaw = still ? 0.5 : now * 0.00055;
        const amp = 0.12 + 0.75 * (1 - p);
        const cos = Math.cos(yaw); const sin = Math.sin(yaw);
        // The helices lie along the screen's x axis and the chain rolls around that axis.
        const scale = Math.min(w / 23, hgt / 13);
        const P = [];
        for (let i = 0; i < FOLD_N; i += 1) {
            const d = shapes.delay[i];
            const f = Math.max(0, Math.min(1, (p - d) / (1 - d * 0.9)));
            const a = shapes.coil[i]; const b = shapes.nat[i];
            const q = [a[0] + (b[0] - a[0]) * f, a[1] + (b[1] - a[1]) * f, a[2] + (b[2] - a[2]) * f];
            if (!still) {
                q[0] += amp * Math.sin(now * 0.0031 + i * 0.55);
                q[1] += amp * Math.sin(now * 0.0027 + i * 0.47 + 1.7);
                q[2] += amp * Math.sin(now * 0.0023 + i * 0.61 + 4.1);
            }
            P.push(q);
        }
        // Keep it a chain: bonds near 1.6, and no residue on top of its i+2 neighbour.
        for (let it = 0; it < 8; it += 1) {
            for (let i = 0; i < FOLD_N - 1; i += 1) {
                for (const [j, lo, hi] of [[i + 1, 1.45, 1.75], [i + 2, 2.3, 99]]) {
                    if (j >= FOLD_N) continue;
                    const a = P[i]; const b = P[j];
                    const dx = b[0] - a[0]; const dy = b[1] - a[1]; const dz = b[2] - a[2];
                    const len = Math.hypot(dx, dy, dz) || 0.001;
                    const target = len < lo ? lo : (len > hi ? hi : len);
                    if (target === len) continue;
                    const k = (len - target) / len * 0.5;
                    a[0] += dx * k; a[1] += dy * k; a[2] += dz * k;
                    b[0] -= dx * k; b[1] -= dy * k; b[2] -= dz * k;
                }
            }
        }
        const pts = [];
        for (let i = 0; i < FOLD_N; i += 1) {
            const x = P[i][0]; const y = P[i][1]; const z = P[i][2];
            const rx = x * cos + z * sin; const rz = -x * sin + z * cos;
            const persp = 22 / (22 + rz);
            pts.push({ x: w / 2 + y * scale * persp, y: hgt / 2 - rx * scale * persp, z: rz, s: persp });
        }
        const segs = [];
        for (let i = 0; i < FOLD_N - 1; i += 1) segs.push(i);
        segs.sort(function (i, j) { return (pts[j].z + pts[j + 1].z) - (pts[i].z + pts[i + 1].z); });
        ctx.lineCap = 'round';
        segs.forEach(function (i) {
            const a = pts[i]; const b = pts[i + 1];
            const depth = (a.s + b.s) / 2;
            ctx.strokeStyle = 'hsl(' + Math.round(240 * (1 - i / (FOLD_N - 2))) + ' 88% ' + Math.round(50 + 14 * depth) + '%)';
            ctx.globalAlpha = Math.max(0.45, Math.min(1, depth * 0.95));
            ctx.lineWidth = Math.max(1.4, 2.6 * depth * (hgt / 36));
            ctx.beginPath(); ctx.moveTo(a.x, a.y); ctx.lineTo(b.x, b.y); ctx.stroke();
        });
        ctx.globalAlpha = 1;
    }

    function foldAnimation(canvas) {
        const still = !!(window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches);
        let frame = null;
        let alive = true;
        const tick = function (now) {
            if (!alive) return;
            drawFold(canvas, now, false);
            frame = window.requestAnimationFrame(tick);
        };
        if (still || !window.requestAnimationFrame) drawFold(canvas, 0, true);
        else frame = window.requestAnimationFrame(tick);
        return function stop() {
            alive = false;
            if (frame && window.cancelAnimationFrame) window.cancelAnimationFrame(frame);
        };
    }

    function workingIndicator(label) {
        const canvas = h('canvas', { class: 'pa-fold', 'aria-hidden': 'true', width: 84, height: 36 });
        const text = h('span', { class: 'pa-working-label', text: label || 'Thinking…' });
        const time = h('span', { class: 'pa-working-time', text: '' });
        const el = h('div', { class: 'pa-working', role: 'status', 'aria-live': 'polite' }, [canvas, text, time]);
        const started = Date.now();
        const stopFold = foldAnimation(canvas);
        const clock = setInterval(function () {
            const s = Math.round((Date.now() - started) / 1000);
            time.textContent = s >= 3 ? (s >= 60 ? Math.floor(s / 60) + 'm ' + (s % 60) + 's' : s + 's') : '';
        }, 1000);
        return {
            el: el,
            set: function (value) { if (value && text.textContent !== value) text.textContent = value; },
            stop: function () { stopFold(); clearInterval(clock); if (el.parentNode) el.parentNode.removeChild(el); },
        };
    }

    // What the working indicator says for a stream event (null: keep the current label).
    function workingLabel(event) {
        switch (event.type) {
            case 'delta': return 'Writing…';
            case 'reasoning': return 'Thinking…';
            case 'tool_call': return 'Running ' + String(event.name || 'a tool').replace(/_/g, ' ') + '…';
            case 'tool_result': return 'Thinking about the result…';
            case 'retry': return 'Model endpoint busy, retrying' + (event.wait_s ? ' in ' + Math.round(event.wait_s) + 's' : '') + '…';
            case 'approval': return 'Waiting for your approval…';
            case 'subagent_start': return 'Subagents working…';
            case 'harness_feedback': return 'Checking progress…';
            case 'hindsight': return event.verdict === 'running' ? 'Reviewing the answer in hindsight…' : null;
            case 'context': return 'Compacting context…';
            case 'tools_loaded': return 'Loading tools…';
            case 'notice': return 'Continuing…';
            default: return null;
        }
    }

    async function sendMessage() {
        const prompt = messageText();
        const files = takeAttachments();
        if (files === null) return;   // still uploading
        if (!prompt && !files.length) return;
        if (state.busy) { queueMessage(prompt, false, files); clearAttachments(); return; }   // an answer is being written: queue this one
        if (!state.chat) {
            try { await newChat(); } catch (err) { showError(err.message); return; }
        }
        const input = state.stageEls.input;
        if (input) input.value = '';
        clearAttachments();
        if (state.live && state.recognition) { try { state.recognition.stop(); } catch (err) { /* ignore */ } }
        stopSpeaking();
        state.context = currentContext();
        const shownFiles = files.length ? '\n\n<attachments>\n' + files.map(function (file) {
            return '- ' + file.path + ' (file, ' + fileSizeText(file.size) + ')';
        }).join('\n') + '\n</attachments>' : '';
        const optimistic = { id: 'temp-user', role: 'user', content: (prompt || 'Please look at the attached file' + (files.length > 1 ? 's.' : '.')) + shownFiles, created_at: new Date().toISOString() };
        state.messages.push(optimistic);
        renderMessages({ force: true });

        const mySeq = ++state.streamSeq;
        state.busy = true;
        state.activeStreamChatId = state.chat.id;
        state.runningChatIds[state.chat.id] = true;
        renderChatLists();
        clearRunBanner();
        state.streamText = '';
        state.streamEl = null;
        state.streamToolCalls = [];
        state.streamToolResults = {};
        state.streamToolsOpen = { open: false };
        setBusy(true);
        const assistantWrap = h('div', { class: 'pa-msg pa-msg-assistant' }, [
            h('div', { class: 'pa-msg-avatar' }, [icon('spark', 16)]),
            h('div', { class: 'pa-msg-bubble' }, [
                h('details', { class: 'pa-thinking', hidden: true }, [
                    h('summary', { text: 'Thinking…' }),
                    h('div', { class: 'pa-thinking-text' }),
                ]),
                h('div', { class: 'pa-stream-tools' }),
                h('div', { class: 'pa-stream-extras' }),
                h('div', { class: 'pa-stream-text', text: '' }),
            ]),
        ]);
        const list = state.stageEls.messages;
        if (list) {
            const empty = list.querySelector('.pa-empty');
            if (empty) empty.remove();
            list.appendChild(assistantWrap);
        }
        state.streamEl = assistantWrap.querySelector('.pa-stream-text');
        state.streamExtras = assistantWrap.querySelector('.pa-stream-extras');
        state.streamThinking = assistantWrap.querySelector('.pa-thinking');
        state.streamThinkingText = '';
        if (state.working) state.working.stop();
        state.working = workingIndicator('Thinking…');
        assistantWrap.querySelector('.pa-msg-bubble').appendChild(state.working.el);
        state.subCards = {};
        state.approvalCards = {};
        state.uiWaiting = {};
        const streamTools = assistantWrap.querySelector('.pa-stream-tools');

        const runChatId = state.chat.id;
        if (state.agentGraphOpen) {
            const ctrl = ensureAgentGraphMounted();
            if (ctrl) ctrl.setChat(state.chat);
        }
        let interrupted = false;
        let queuedInstead = false;
        let sawTerminal = false;
        let userCancelled = false;
        let detached = false;
        state.userCancelChatId = null;
        const myAbort = new AbortController();
        state.abort = myAbort;
        try {
            const response = await fetch('/api/agent/chats/' + state.chat.id + '/messages', {
                method: 'POST',
                credentials: 'same-origin',
                headers: {
                    'Content-Type': 'application/json',
                    'Accept': 'text/event-stream',
                    'X-CSRF-Token': CSRF,
                },
                body: JSON.stringify({ message: prompt, context: state.context, attachments: files }),
                signal: myAbort.signal,
            });
            if (state.streamSeq !== mySeq) { detached = true; return; }
            if (!response.ok) {
                let detail = 'Request failed (' + response.status + ')';
                try { const data = await response.json(); detail = data.message || detail; } catch (err) { /* ignore */ }
                throw new Error(detail);
            }
            if ((response.headers.get('Content-Type') || '').indexOf('application/json') >= 0) {
                // An answer was still running (the page was left and opened again): the server queued this
                // message behind it. Take the placeholders away; the queue and the running turn are followed below.
                let data = null;
                try { data = await response.json(); } catch (err) { data = null; }
                state.queue = (data && data.queue) || [];
                queuedInstead = true;
                state.messages = state.messages.filter(function (message) { return message.id !== 'temp-user'; });
                if (assistantWrap.parentNode) assistantWrap.parentNode.removeChild(assistantWrap);
                return;
            }
            const reader = response.body.getReader();
            const decoder = new TextDecoder();
            let buffer = '';
            while (true) {
                if (state.streamSeq !== mySeq) { detached = true; break; }
                let read;
                try {
                    read = await reader.read();
                } catch (readErr) {
                    // The connection broke while the answer was streaming (the browser's own text is "Error in input
                    // stream" or "network error"). The turn keeps running on the server, so follow it instead of
                    // showing that text as an error.
                    if (state.streamSeq !== mySeq || state.detachedChatId === runChatId) { detached = true; break; }
                    if (readErr && readErr.name === 'AbortError') { userCancelled = true; throw readErr; }
                    interrupted = true;
                    break;
                }
                if (state.streamSeq !== mySeq) { detached = true; break; }
                if (read.done) break;
                buffer += decoder.decode(read.value, { stream: true });
                buffer = buffer.replace(/\r\n/g, '\n');
                let index;
                while ((index = buffer.indexOf('\n\n')) >= 0) {
                    if (state.streamSeq !== mySeq) { detached = true; break; }
                    const block = buffer.slice(0, index);
                    buffer = buffer.slice(index + 2);
                    const ev = handleSseBlock(block, streamTools);
                    if (ev && (ev.type === 'done' || ev.type === 'error')) sawTerminal = true;
                }
                if (detached) break;
            }
            if (!detached && buffer.trim() && state.streamSeq === mySeq) {
                const ev = handleSseBlock(buffer, streamTools);
                if (ev && (ev.type === 'done' || ev.type === 'error')) sawTerminal = true;
            }
            if (!detached && !sawTerminal && !userCancelled && state.userCancelChatId !== runChatId && !queuedInstead) {
                interrupted = true;
            }
        } catch (err) {
            if (state.streamSeq !== mySeq || state.detachedChatId === runChatId) detached = true;
            else if (err && err.name === 'AbortError') userCancelled = true;
            else showError((err && err.message) || 'The assistant request failed.');
        } finally {
            const stillCurrent = state.streamSeq === mySeq;
            if (stillCurrent) {
                if (state.working) { state.working.stop(); state.working = null; }
                state.busy = false;
                state.activeStreamChatId = null;
                state.abort = null;
                setBusy(false);
            }
            if (detached || state.detachedChatId === runChatId) {
                if (state.detachedChatId === runChatId) state.detachedChatId = null;
                state.runningChatIds[runChatId] = true;
                renderChatLists();
                scheduleChatsPoll();
                return;
            }
            if (!interrupted && !queuedInstead && state.bgStopping !== runChatId) {
                delete state.runningChatIds[runChatId];
            }
            if (state.live && !state.speaking) setTimeout(startRecognition, 500);
            if (state.chat && state.chat.id === runChatId) {
                try {
                    const data = await api('GET', '/chats/' + runChatId);
                    if (state.chat && state.chat.id === runChatId) {
                        const list = state.stageEls.messages;
                        const prevTop = list ? list.scrollTop : 0;
                        const keepPos = !state.autoScroll;
                        state.chat = data.chat;
                        state.messages = data.messages || [];
                        if (data.prefs) state.prefs = data.prefs;
                        state.streamExtras = null;
                        renderMessages({ preserveScroll: keepPos });
                        if (keepPos && list) list.scrollTop = prevTop;
                        if (state.agentGraphOpen) syncAgentGraphForChat({ merge: true });
                        loadChats().catch(function () { /* ignore */ });
                    }
                } catch (err) { /* keep the streamed text visible */ }
            } else {
                loadChats().catch(function () { /* ignore */ });
            }
            if (interrupted && state.chat && state.chat.id === runChatId) {
                const list = state.stageEls.messages;
                if (list) {
                    list.appendChild(h('div', { class: 'pa-harness-note', role: 'status',
                        text: 'The connection to the server was interrupted. Pandora keeps working in the background; this chat follows it.' }));
                }
            }
            // Follow what keeps running after this stream: a broken connection, a message queued behind a turn
            // that was already running, an unwinding cancellation, or messages queued while this answer was written.
            if ((interrupted || queuedInstead || state.bgStopping === runChatId || (state.queue && state.queue.length))
                && state.chat && state.chat.id === runChatId) {
                watchBackgroundRun(runChatId);
            }
            if (state.userCancelChatId === runChatId) state.userCancelChatId = null;
            if (state.pendingFollowUp) setTimeout(flushFollowUp, 300);
        }
    }

    function handleSseBlock(block, streamTools) {
        const lines = block.split(/\r?\n/);
        let data = '';
        lines.forEach(function (line) {
            if (line.indexOf('data:') === 0) data += line.slice(5).trim();
        });
        if (!data) return null;
        let event;
        try { event = JSON.parse(data); } catch (err) { return null; }
        if (state.working) state.working.set(workingLabel(event));
        if (window.PhonosUIPilot && typeof window.PhonosUIPilot.setOrbState === 'function') {
            if (event.type === 'approval') window.PhonosUIPilot.setOrbState('approval');
            else if (event.type === 'done' || event.type === 'error') window.PhonosUIPilot.setOrbState('idle');
            else if (event.type === 'reasoning' || event.type === 'start') window.PhonosUIPilot.setOrbState('thinking');
        }
        if (handleCoworkEvent(event)) return event;
        if (event.type === 'delta') {
            state.streamText += event.text || '';
            if (state.streamEl) state.streamEl.textContent = state.streamText;
            if (state.streamThinking && state.streamThinkingText) state.streamThinking.querySelector('summary').textContent = 'Thought';
            scrollMessages();
        } else if (event.type === 'reasoning') {
            // Shown live in a collapsed block; reasoning is not stored with the chat.
            state.streamThinkingText += event.text || '';
            if (state.streamThinking && ui('thinking')) {
                state.streamThinking.hidden = false;
                state.streamThinking.querySelector('.pa-thinking-text').textContent = state.streamThinkingText;
            }
        } else if (event.type === 'notice') {
            if (state.streamExtras) state.streamExtras.appendChild(h('div', { class: 'pa-notice pa-notice-sm', text: event.text || '' }));
        } else if (event.type === 'hindsight') {
            renderHindsight(event);
        } else if (event.type === 'verifier') {
            renderVerifierEvent(event);
        } else if (event.type === 'helios') {
            renderHeliosEvent(event);
        } else if (event.type === 'tool_call') {
            // see_page(capture=true): this page renders the picture and posts it; the tool is waiting for it.
            if (event.name === 'see_page' && event.arguments && event.arguments.capture && window.PhonosAgentContext
                && typeof window.PhonosAgentContext.sendCapture === 'function') {
                window.PhonosAgentContext.sendCapture(String(event.arguments.what || 'auto'));
            }
            // Level 3 UI Pilot: execute direct UI interaction in this tab and post result back.
            if (window.PhonosUIPilot && window.PhonosUIPilot.TOOLS && window.PhonosUIPilot.TOOLS.has(event.name)) {
                if (event.approval) state.uiWaiting[String(event.id)] = event;   // runs once the user approved it
                else window.PhonosUIPilot.execute(String(event.id || ''), event.name, event.arguments || {});
            }
            state.streamToolCalls.push({
                id: event.id,
                function: { name: event.name, arguments: event.arguments },
            });
            if (streamTools) {
                const table = renderToolBlock(state.streamToolCalls, function (id) { return state.streamToolResults[id]; }, state.streamToolsOpen);
                clear(streamTools);
                if (table) streamTools.appendChild(table);
            }
            renderDock();
            scrollMessages();
        } else if (event.type === 'tool_result') {
            state.streamToolResults[String(event.id)] = {
                ok: event.ok,
                summary: event.summary,
                preview: event.preview,
                error: event.ok ? '' : event.summary,
                duration_ms: event.duration_ms,
                client_action: event.client_action || null,
            };
            // A model run just started its job(s): open the tool list so they show as rows with live status.
            if (event.ok && isModelRunTool(event.name) && state.streamToolsOpen) state.streamToolsOpen.open = true;
            if (streamTools) {
                const table = renderToolBlock(state.streamToolCalls, function (id) { return state.streamToolResults[id]; }, state.streamToolsOpen);
                clear(streamTools);
                if (table) streamTools.appendChild(table);
            }
            renderDock();
            if (event.client_action) handleAction(event.client_action);
        } else if (event.type === 'assistant') {
            // Keep the text of every step; separate steps that end in tool calls.
            if ((event.tool_calls || []).length && state.streamText && !/\n$/.test(state.streamText)) state.streamText += '\n\n';
        } else if (event.type === 'error') {
            showError(event.detail || 'The assistant reported an error.');
            const settingsIssue = event.code === 'auth' || event.code === 'not_found' || /API key|model/i.test(event.detail || '');
            if (settingsIssue && state.stageEls.error && state.stageEls.error.firstChild) {
                state.stageEls.error.firstChild.insertBefore(
                    button('Open settings', 'pa-btn pa-btn-sm', function () { goToTab('settings'); }, 'tools'),
                    state.stageEls.error.firstChild.lastChild);
            }
        } else if (event.type === 'done') {
            if (event.step_limit && state.streamExtras) state.streamExtras.appendChild(h('div', { class: 'pa-notice pa-notice-sm', text: 'Step limit reached – ask Pandora to continue if more is needed.' }));
            const stats = event.stats || {};
            const extras = streamExtras();
            const totalTok = (stats.prompt_tokens || 0) + (stats.completion_tokens || 0);
            if (extras && (stats.tool_calls || totalTok > 0) && ui('turn_stats')) {
                const bits = [];
                if (stats.tool_calls) bits.push(stats.tool_calls + ' tool' + (stats.tool_calls === 1 ? '' : 's'));
                if (stats.tool_errors) bits.push(stats.tool_errors + ' failed');
                if (stats.retries) bits.push(stats.retries + ' retr' + (stats.retries === 1 ? 'y' : 'ies'));
                if (totalTok > 0) {
                    let tokTxt = formatTokens(totalTok) + ' tok (' + formatTokens(stats.prompt_tokens || 0) + ' in / ' + formatTokens(stats.completion_tokens || 0) + ' out)';
                    if (stats.cache_read_tokens && stats.prompt_tokens) {
                        const hitPct = Math.round((stats.cache_read_tokens / stats.prompt_tokens) * 100);
                        tokTxt += ' · ' + hitPct + '% cached';
                    }
                    bits.push(tokTxt);
                }
                if (stats.reasoning_tokens) bits.push(formatTokens(stats.reasoning_tokens) + ' reasoning');
                const byRole = stats.by_role || {};
                const subTok = ((byRole.subagents && byRole.subagents.prompt_tokens) || 0) + ((byRole.subagents && byRole.subagents.completion_tokens) || 0);
                const judgeTok = ((byRole.judge && byRole.judge.prompt_tokens) || 0) + ((byRole.judge && byRole.judge.completion_tokens) || 0);
                if (subTok > 0) bits.push('agents ' + formatTokens(subTok));
                if (judgeTok > 0) bits.push('judge ' + formatTokens(judgeTok));
                if (stats.feedback_rounds && stats.feedback_rounds > 1) bits.push(stats.feedback_rounds + ' judge loops');
                if (stats.context_pct != null) bits.push(Math.round(stats.context_pct) + '% ctx');
                if (stats.cost) bits.push(formatCost(stats.cost));
                if (stats.duration_s != null) bits.push(stats.duration_s + 's');
                extras.appendChild(h('div', { class: 'pa-turn-stats', text: bits.join(' · ') }));
            }
        }
        return event;
    }

    // Detach the browser SSE reader when switching chats so the current turn keeps running in the background.
    function detachStream() {
        const prevChatId = state.activeStreamChatId || (state.chat ? state.chat.id : null);
        state.streamSeq += 1;
        if (prevChatId) {
            state.detachedChatId = prevChatId;
            state.runningChatIds[prevChatId] = true;
        }
        if (state.abort) {
            try { state.abort.abort(); } catch (err) { /* ignore */ }
            state.abort = null;
        }
        if (state.working) { state.working.stop(); state.working = null; }
        state.busy = false;
        state.activeStreamChatId = null;
        state.streamExtras = null;
        state.streamEl = null;
        setBusy(false);
        renderChatLists();
        scheduleChatsPoll();
    }

    async function stopStream() {
        if (!state.busy && state.bgRunActive) {
            await stopBackgroundRun();
            return;
        }
        const chatId = state.chat ? state.chat.id : null;
        if (state.stageEls && state.stageEls.stop) state.stageEls.stop.disabled = true;
        if (state.working) state.working.set('Stopping…');
        state.userCancelChatId = chatId;
        let res = null;
        if (chatId) {
            try {
                res = await api('POST', '/chats/' + chatId + '/cancel', {});
                if (res && Array.isArray(res.queue)) {
                    state.queue = res.queue;
                    renderQueue();
                }
            } catch (err) { /* ignore */ }
        }
        const stillUnwinding = !!(res && res.cancelled) || !!(state.queue && state.queue.length);
        if (chatId && stillUnwinding) state.bgStopping = chatId;
        if (state.abort) {
            try { state.abort.abort(); } catch (err) { /* ignore */ }
        }
        if (state.working) { state.working.stop(); state.working = null; }
        state.busy = false;
        setBusy(false);
        if (state.stageEls && state.stageEls.stop) state.stageEls.stop.disabled = false;
        if (chatId && stillUnwinding && state.chat && state.chat.id === chatId) {
            watchBackgroundRun(chatId);
        }
    }

    function setBusy(busy) {
        const input = state.stageEls.input;
        const send = state.stageEls.send;
        const stop = state.stageEls.stop;
        if (input) {
            input.disabled = false;
            // While an answer is written, a message typed now is queued behind it.
            input.placeholder = busy ? 'Type to queue a message for after this answer…' : (input.dataset.idlePlaceholder || input.placeholder);
        }
        if (send) {
            send.hidden = false;
            send.title = busy ? 'Queue this message (Enter)' : 'Send (Enter)';
            send.setAttribute('aria-label', busy ? 'Queue message' : 'Send');
        }
        if (stop) stop.hidden = !busy;
    }


    // ------------------------------------------------------------------
    // Voice. Preferred: this server recognises (faster-whisper) and speaks
    // (Phonos Voice sidecar: Kokoro / Piper) - audio stays on the machine.
    // Fallback when the server has neither: the browser's own
    // SpeechRecognition / speechSynthesis.
    // ------------------------------------------------------------------
    const VOICE = {
        startDb: -42,        // mic level that starts an utterance
        bargeDb: -28,        // level (with echo cancellation) that interrupts the spoken answer
        silenceMs: 1100,     // quiet time that ends an utterance
        minSpeechMs: 350,    // shorter blips are dropped
        maxMs: 60000,
    };

    async function loadVoiceInfo() {
        if (state.voiceInfo) return state.voiceInfo;
        try {
            const info = await api('GET', '/voice?lang=' + encodeURIComponent(navigator.language || 'en'));
            state.voiceInfo = info;
        } catch (err) {
            state.voiceInfo = { stt_available: false, tts_available: false };
        }
        return state.voiceInfo;
    }

    function serverStt() { return !!(state.voiceInfo && state.voiceInfo.stt_available && window.MediaRecorder && navigator.mediaDevices); }
    function serverTts() { return !!(state.voiceInfo && state.voiceInfo.tts_available); }

    function micLevelDb(analyser, buf) {
        analyser.getFloatTimeDomainData(buf);
        let sum = 0;
        for (let i = 0; i < buf.length; i += 1) sum += buf[i] * buf[i];
        const rms = Math.sqrt(sum / buf.length);
        return rms > 0 ? 20 * Math.log10(rms) : -120;
    }

    async function startServerListening() {
        if (state.mic) return true;
        let stream;
        try {
            stream = await navigator.mediaDevices.getUserMedia({
                audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true },
            });
        } catch (err) {
            showError('Microphone access was denied. Allow it in the browser, or type instead.');
            state.live = false;
            updateVoiceButtons();
            return false;
        }
        const Ctx = window.AudioContext || window.webkitAudioContext;
        const ctx = new Ctx();
        const analyser = ctx.createAnalyser();
        analyser.fftSize = 1024;
        ctx.createMediaStreamSource(stream).connect(analyser);
        const buf = new Float32Array(analyser.fftSize);
        const mic = { stream: stream, ctx: ctx, rec: null, chunks: [], startedAt: 0, lastLoud: 0, loudSince: 0, timer: null };
        state.mic = mic;
        mic.timer = setInterval(function () { micTick(mic, analyser, buf); }, 60);
        return true;
    }

    function micTick(mic, analyser, buf) {
        if (!state.live) return;
        const now = performance.now();
        const db = micLevelDb(analyser, buf);
        if (state.speaking) {
            // Barge-in: sustained loud speech while the answer plays stops it.
            if (db > VOICE.bargeDb) {
                if (!mic.loudSince) mic.loudSince = now;
                if (now - mic.loudSince > 300) { stopSpeaking(); mic.loudSince = 0; }
            } else {
                mic.loudSince = 0;
            }
            return;
        }
        mic.loudSince = 0;
        if (state.busy || state.transcribing) return;
        if (!mic.rec) {
            if (db > VOICE.startDb) beginUtterance(mic, now);
            return;
        }
        if (db > VOICE.startDb) mic.lastLoud = now;
        if (now - mic.lastLoud > VOICE.silenceMs || now - mic.startedAt > VOICE.maxMs) endUtterance(mic, now);
    }

    function beginUtterance(mic, now) {
        let rec;
        try { rec = new MediaRecorder(mic.stream); } catch (err) { showError('This browser cannot record audio.'); stopLive(); return; }
        mic.chunks = [];
        rec.ondataavailable = function (event) { if (event.data && event.data.size) mic.chunks.push(event.data); };
        mic.rec = rec;
        mic.startedAt = now;
        mic.lastLoud = now;
        rec.start();
        if (state.stageEls.input) state.stageEls.input.placeholder = 'Hearing you…';
    }

    function endUtterance(mic, now) {
        const rec = mic.rec;
        mic.rec = null;
        if (!rec) return;
        const spoke = mic.lastLoud - mic.startedAt;
        rec.onstop = function () {
            const type = rec.mimeType || 'audio/webm';
            const blob = new Blob(mic.chunks, { type: type });
            mic.chunks = [];
            if (spoke < VOICE.minSpeechMs || !state.live) { restorePlaceholder(); return; }
            uploadUtterance(blob);
        };
        try { rec.stop(); } catch (err) { /* already stopped */ }
    }

    function restorePlaceholder() {
        const input = state.stageEls.input;
        if (!input) return;
        input.placeholder = state.live
            ? 'Listening… speak your question. Tap Live again to stop.'
            : 'How can I help with your projects, models or 3D structure?';
    }

    async function uploadUtterance(blob) {
        state.transcribing = true;
        if (state.stageEls.input) state.stageEls.input.placeholder = 'Recognising…';
        try {
            const lang = (navigator.language || 'en').slice(0, 2).toLowerCase();
            const response = await fetch('/api/agent/transcribe?language=' + (lang === 'de' ? 'de' : lang === 'en' ? 'en' : 'auto'), {
                method: 'POST',
                credentials: 'same-origin',
                headers: { 'Content-Type': (blob.type || 'audio/webm').split(';')[0], 'X-CSRF-Token': CSRF, 'Accept': 'application/json' },
                body: blob,
            });
            let data = null;
            try { data = await response.json(); } catch (err) { data = null; }
            if (response.status === 409) return;                 // busy: drop this one, keep listening
            if (!response.ok) throw new Error((data && data.message) || ('Recognition failed (' + response.status + ')'));
            const text = ((data && data.text) || '').trim();
            if (text && state.live && !state.busy) {
                if (state.stageEls.input) state.stageEls.input.value = text;
                sendMessage();
            }
        } catch (err) {
            showError(err.message || 'Recognition failed.');
        } finally {
            state.transcribing = false;
            restorePlaceholder();
        }
    }

    function stopServerListening() {
        const mic = state.mic;
        state.mic = null;
        if (!mic) return;
        clearInterval(mic.timer);
        try { if (mic.rec) { mic.rec.onstop = null; mic.rec.stop(); } } catch (err) { /* ignore */ }
        try { mic.stream.getTracks().forEach(function (track) { track.stop(); }); } catch (err) { /* ignore */ }
        try { mic.ctx.close(); } catch (err) { /* ignore */ }
    }

    // ---- browser fallback (SpeechRecognition) ---------------------------
    function speechRecognitionClass() {
        return window.SpeechRecognition || window.webkitSpeechRecognition || null;
    }

    function startBrowserRecognition() {
        const SR = speechRecognitionClass();
        if (!SR) {
            showError('This browser has no speech recognition. Chrome, Edge or Safari support it; Firefox does not.');
            state.live = false;
            updateVoiceButtons();
            return;
        }
        try {
            if (state.recognition) state.recognition.stop();
        } catch (err) { /* ignore */ }
        const recognition = new SR();
        recognition.continuous = true;
        recognition.interimResults = true;
        recognition.lang = navigator.language || 'en-US';
        recognition.onresult = function (event) {
            let finalText = '';
            let interim = '';
            for (let i = event.resultIndex; i < event.results.length; i += 1) {
                const result = event.results[i];
                if (result.isFinal) finalText += result[0].transcript;
                else interim += result[0].transcript;
            }
            if (state.stageEls.input) state.stageEls.input.value = (finalText || interim).trim();
            if (finalText.trim() && !state.busy) sendMessage();
        };
        recognition.onerror = function (event) {
            if (event.error === 'not-allowed' || event.error === 'service-not-allowed') {
                showError('Microphone access was denied. Allow it in the browser, or type instead.');
                stopLive();
            } else if (event.error === 'no-speech') {
                // Keep listening; the next phrase will arrive.
            } else if (event.error !== 'aborted') {
                showError('Speech recognition: ' + event.error);
            }
        };
        recognition.onend = function () {
            if (state.live && !state.busy) setTimeout(startRecognition, 350);
        };
        state.recognition = recognition;
        try { recognition.start(); } catch (err) { /* already running */ }
    }

    // Entry point used after a turn ends: resume listening in whichever mode is active.
    function startRecognition() {
        if (!state.live) return;
        if (serverStt()) { startServerListening(); return; }
        startBrowserRecognition();
    }

    async function toggleLive() {
        if (state.live) {
            stopLive();
            return;
        }
        await loadVoiceInfo();
        if (!serverStt() && !speechRecognitionClass()) {
            showError('No speech recognition available: this server has no [voice] extra and the browser has none. Type your question.');
            return;
        }
        state.live = true;
        updateVoiceButtons();
        if (serverStt()) {
            const ok = await startServerListening();
            if (!ok) return;
        } else {
            startBrowserRecognition();
        }
        restorePlaceholder();
    }

    function stopLive() {
        state.live = false;
        stopServerListening();
        stopSpeaking();
        if (state.recognition) {
            try { state.recognition.onend = null; state.recognition.stop(); } catch (err) { /* ignore */ }
            state.recognition = null;
        }
        updateVoiceButtons();
        restorePlaceholder();
    }

    function updateVoiceButtons() {
        if (state.stageEls.liveBtn) {
            state.stageEls.liveBtn.classList.toggle('is-live', state.live);
            state.stageEls.liveBtn.querySelector('span').textContent = state.live ? 'Listening…' : 'Live';
        }
    }

    // ---- speech output --------------------------------------------------
    function plainForSpeech(text) {
        return String(text || '')
            .replace(/```[\s\S]*?```/g, ' code block ')
            .replace(/`[^`]+`/g, ' ')
            .replace(/\[([^\]]+)\]\([^)]+\)/g, '$1')
            .replace(/[#*_>`|]/g, '')
            .replace(/\s+/g, ' ')
            .trim();
    }

    function sentenceChunks(plain) {
        const parts = plain.match(/[^.!?\n]+[.!?]+["')\]]*\s*|[^.!?\n]+$/g) || [plain];
        const chunks = [];
        let current = '';
        parts.forEach(function (part) {
            // The first chunk is one sentence: playback starts sooner, the rest is fetched while it plays.
            const limit = chunks.length ? 380 : 1;
            if ((current + part).length > limit && current) { chunks.push(current.trim()); current = part; }
            else current += part;
        });
        if (current.trim()) chunks.push(current.trim());
        return chunks.slice(0, 20);
    }

    function stopSpeaking() {
        state.speakToken = (state.speakToken || 0) + 1;     // cancels a running server queue
        if (state.audio) { try { state.audio.pause(); } catch (err) { /* ignore */ } state.audio = null; }
        if (window.speechSynthesis) window.speechSynthesis.cancel();
        state.speaking = false;
    }

    function finishSpeaking() {
        state.speaking = false;
        if (state.live && !state.busy) setTimeout(startRecognition, 300);
    }

    async function fetchSpeech(chunk) {
        const response = await fetch('/api/agent/speech', {
            method: 'POST',
            credentials: 'same-origin',
            headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': CSRF },
            body: JSON.stringify({ text: chunk, lang: navigator.language || '' }),
        });
        if (!response.ok) throw new Error('speech ' + response.status);
        return URL.createObjectURL(await response.blob());
    }

    async function speakServer(chunks) {
        const token = (state.speakToken = (state.speakToken || 0) + 1);
        state.speaking = true;
        let next = fetchSpeech(chunks[0]);
        for (let i = 0; i < chunks.length; i += 1) {
            let url;
            try { url = await next; } catch (err) { if (token === state.speakToken) { state.voiceInfo.tts_available = false; return false; } return true; }
            if (token !== state.speakToken) { URL.revokeObjectURL(url); return true; }
            next = i + 1 < chunks.length ? fetchSpeech(chunks[i + 1]) : null;
            if (next) next.catch(function () { /* handled on await */ });
            await new Promise(function (resolve) {
                const audio = new Audio(url);
                state.audio = audio;
                const done = function () { URL.revokeObjectURL(url); resolve(); };
                audio.onended = done;
                audio.onerror = done;
                audio.onpause = function () { if (token !== state.speakToken) done(); };
                audio.play().catch(done);
            });
            if (token !== state.speakToken) return true;
        }
        state.audio = null;
        finishSpeaking();
        return true;
    }

    function speakBrowser(plain) {
        if (!window.speechSynthesis) { finishSpeaking(); return; }
        window.speechSynthesis.cancel();
        const utterance = new SpeechSynthesisUtterance(plain.slice(0, 6000));
        utterance.lang = navigator.language || 'en-US';
        utterance.rate = 1.0;
        state.speaking = true;
        utterance.onend = finishSpeaking;
        utterance.onerror = function () { state.speaking = false; };
        window.speechSynthesis.speak(utterance);
    }

    async function speakText(text) {
        const plain = plainForSpeech(text);
        if (!plain) return;
        stopSpeaking();
        await loadVoiceInfo();
        if (serverTts()) {
            const ok = await speakServer(sentenceChunks(plain));
            if (ok) return;
        }
        speakBrowser(plain);
    }


    function enabledAliases() {
        const list = (state.config && state.config.settings && state.config.settings.model_aliases) || [];
        const bindings = (state.config && state.config.tiers && state.config.tiers.bindings) || [];
        const bound = new Set(bindings.map(a => a.id));
        return bindings.concat(list.filter(a => a && a.id && a.name && a.enabled !== false && !bound.has(a.id)));
    }

    function findAlias(ref, profileId) {
        const s = String(ref || '').trim();
        if (!s) return null;
        const low = s.toLowerCase();
        const slug = low.indexOf('alias:') === 0 ? low.slice(6) : low;
        const list = enabledAliases();
        const direct = list.find(function (a) {
            return a.id.toLowerCase() === slug || a.name.toLowerCase() === low;
        });
        if (direct) return direct;
        const matches = list.filter(a => a.model === s && (!profileId || profileId === 'alias' || (a.profile || 'default') === profileId));
        // A direct model shared by both tiers has no unique alias identity.
        return matches.length === 1 ? matches[0] : null;
    }

    function formatAliasText(alias) {
        if (!alias) return '';
        if (isAdminUser() && alias.model) return '★ ' + alias.name + ' (' + alias.model + ')';
        return '★ ' + alias.name;
    }

    function formatModelDisplay(modelRef, profileId, opts) {
        const raw = String(modelRef || '').trim();
        if (!raw) return '';
        const alias = findAlias(raw, profileId);
        if (alias) return formatAliasText(alias);
        if (opts && opts.aliasName) {
            if (isAdminUser() && raw.toLowerCase() !== String(opts.aliasName).toLowerCase() && raw.indexOf('alias:') !== 0) {
                return '★ ' + opts.aliasName + ' (' + raw + ')';
            }
            return '★ ' + opts.aliasName;
        }
        return (opts && opts.short) ? raw.split('/').pop() : raw;
    }

    function formatRawModelOption(modelId, profileId, extraSuffix) {
        const alias = findAlias(modelId, profileId);
        const base = (alias && isAdminUser()) ? (modelId + ' · ★ ' + alias.name) : modelId;
        return extraSuffix ? (base + extraSuffix) : base;
    }

    function formatTokens(n) {
        n = Number(n || 0);
        if (!isFinite(n)) return '0';
        if (n >= 1000000) return (n / 1000000).toFixed(2) + 'M';
        if (n >= 10000) return (n / 1000).toFixed(1) + 'k';
        if (n >= 1000) return (n / 1000).toFixed(2) + 'k';
        return Math.round(n).toLocaleString();
    }

    function formatCost(c) {
        c = Number(c || 0);
        if (!isFinite(c) || c <= 0) return '$0.00';
        if (c < 0.01) return '$' + c.toFixed(4);
        return '$' + c.toFixed(3);
    }

    function renderModelPicker() {
        const picker = state.stageEls.modelPicker;
        if (!picker) return;
        const curProfile = activeProfile();
        const current = state.pendingModel || (state.chat && state.chat.model) || defaultModelFor(curProfile);
        const aliases = enabledAliases();
        clear(picker);
        if (isMergedModelPicker()) {
            const seen = new Set();
            if (aliases.length) {
                const aliasGroup = h('optgroup', { label: 'Aliases' });
                aliases.forEach(function (a) {
                    const val = 'alias|alias:' + a.id;
                    if (seen.has(val)) return;
                    seen.add(val);
                    aliasGroup.appendChild(h('option', { value: val, text: formatAliasText(a) }));
                });
                if (aliasGroup.children.length) picker.appendChild(aliasGroup);
            }
            const groups = Array.isArray(state.allProfileModels) && state.allProfileModels.length
                ? state.allProfileModels
                : [{ profile: curProfile, label: curProfile, models: state.models || [] }];
            const idCounts = {};
            groups.forEach(function (g) {
                const localSeen = new Set();
                (g.models || []).forEach(function (model) {
                    if (!model.id || localSeen.has(model.id)) return;
                    localSeen.add(model.id);
                    idCounts[model.id] = (idCounts[model.id] || 0) + 1;
                });
            });
            groups.forEach(function (g) {
                (g.models || []).forEach(function (model) {
                    if (!model.id) return;
                    const val = g.profile + '|' + model.id;
                    if (seen.has(val)) return;
                    seen.add(val);
                    const suffix = idCounts[model.id] > 1 ? (' · ' + (g.label || g.profile)) : '';
                    picker.appendChild(h('option', { value: val, text: formatRawModelOption(model.id, g.profile, suffix) }));
                });
            });
            const isAliasCur = String(current || '').indexOf('alias:') === 0;
            const currentVal = current ? ((isAliasCur ? 'alias' : curProfile) + '|' + current) : '';
            if (currentVal && !seen.has(currentVal)) {
                picker.appendChild(h('option', { value: currentVal, text: formatModelDisplay(current, curProfile) }));
            }
            if (!picker.children.length) picker.appendChild(h('option', { value: '', text: state.modelsError ? 'No models – see Settings' : 'Default model' }));
            picker.value = currentVal;
        } else {
            const seen = new Set();
            if (aliases.length) {
                const aliasGroup = h('optgroup', { label: 'Aliases' });
                aliases.forEach(function (a) {
                    const val = 'alias:' + a.id;
                    if (seen.has(val)) return;
                    seen.add(val);
                    aliasGroup.appendChild(h('option', { value: val, text: formatAliasText(a) }));
                });
                if (aliasGroup.children.length) picker.appendChild(aliasGroup);
            }
            const effProf = curProfile === 'alias' ? 'default' : curProfile;
            (state.models || []).forEach(function (model) {
                if (!model.id || seen.has(model.id)) return;
                seen.add(model.id);
                picker.appendChild(h('option', { value: model.id, text: formatRawModelOption(model.id, effProf) }));
            });
            if (current && !seen.has(current)) {
                picker.appendChild(h('option', { value: current, text: formatModelDisplay(current, effProf) }));
            }
            if (!picker.children.length) picker.appendChild(h('option', { value: '', text: state.modelsError ? 'No models – see Settings' : 'Default model' }));
            picker.value = current;
        }
        if (state.chat && state.chat.model) {
            const route = orchestratorDefault();
            const label = formatModelDisplay(route.model || defaultModelFor(route.profile), route.profile);
            picker.prepend(h('option', { value: '@follow', text: 'Follow server default' + (label ? ' · ' + label : '') }));
        }
        const provider = state.config && state.config.settings && state.config.settings.provider_label;
        picker.title = state.modelsError
            ? 'Models could not be loaded: ' + state.modelsError
            : 'Model for this chat' + (provider ? ' · ' + provider : '');
        picker.classList.toggle('is-warn', !!state.modelsError);
        updateOptChip();
    }

    async function selectChatModel(value) {
        if (value === '@follow' && state.chat) {
            const id = state.chat.id;
            try {
                const data = await api('PATCH', '/chats/' + id, { follow_default: true });
                if (!state.chat || state.chat.id !== id) return;
                state.pendingModel = null;
                state.chat = data.chat;
                state.prefs = data.prefs;
                renderPrefControls();
                await loadModels();
            } catch (err) { showError(err.message); }
            renderModelPicker();
            return;
        }
        if (isMergedModelPicker() && String(value || '').indexOf('|') >= 0) {
            const cut = value.indexOf('|');
            const pickedProfile = value.slice(0, cut) || 'default';
            const pickedModel = value.slice(cut + 1);
            state.pendingModel = pickedModel;
            if (!state.chat) {
                state.pendingPrefs = Object.assign({}, state.pendingPrefs || {}, { profile: pickedProfile === 'default' ? '' : pickedProfile });
                syncActiveProfileModelsFromAll();
                updateOptChip();
                renderSubPicker();
                renderJudgePicker();
            renderHeliosPicker();
                return;
            }
            const prevProfile = activeProfile();
            try {
                const data = await api('PATCH', '/chats/' + state.chat.id, { model: pickedModel, provider: pickedProfile });
                state.chat = data.chat;
                if (pickedProfile !== prevProfile) {
                    const prefData = await api('PUT', '/chats/' + state.chat.id + '/prefs', { profile: pickedProfile === 'default' ? '' : pickedProfile });
                    state.prefs = prefData.prefs || {};
                    if (prefData.chat) state.chat = prefData.chat;
                    syncActiveProfileModelsFromAll();
                    renderSubPicker();
                    renderJudgePicker();
            renderHeliosPicker();
                }
                updateOptChip();
            } catch (err) {
                state.pendingModel = null;
                showError(err.message);
                renderModelPicker();
            }
            return;
        }
        const isAliasPick = String(value || '').indexOf('alias:') === 0;
        state.pendingModel = value;
        updateOptChip();
        if (!state.chat) {
            if (isAliasPick || activeProfile() === 'alias') {
                state.pendingPrefs = Object.assign({}, state.pendingPrefs || {}, { profile: isAliasPick ? 'alias' : '' });
                renderPrefControls();
                loadModels();
            }
            return;
        }
        try {
            const leavingAlias = !isAliasPick && activeProfile() === 'alias';
            const patchPayload = isAliasPick ? { model: value, provider: 'alias' } : leavingAlias ? { model: value, provider: 'default' } : { model: value };
            const data = await api('PATCH', '/chats/' + state.chat.id, patchPayload);
            state.chat = data.chat;
            if (isAliasPick || leavingAlias) {
                const prefData = await api('PUT', '/chats/' + state.chat.id + '/prefs', { profile: isAliasPick ? 'alias' : '' });
                state.prefs = prefData.prefs || {};
                renderPrefControls();
                await loadModels();
            }
            state.pendingModel = null;
        } catch (err) {
            state.pendingModel = null;
            showError(err.message);
            renderModelPicker();
        }
    }

    // ---- how freely Pandora works in this chat (see agent/autonomy.py) ----
    const LEVEL_NOTES = {
        smart: 'Smart: local jobs, sandboxed code and lookups just run. Pandora asks before anything leaves this server, changes a notebook or uses a control on your page.',
        ask: 'Ask first: every job, code run and change waits for your click.',
        auto: 'Auto-run: jobs, code and commands run without asking, cloud models included.',
        ui_pilot: 'UI Pilot: like Auto-run, and Pandora also clicks and types in the Phonos page.',
        baller: 'Baller mode is on: full autonomy, up to 8 parallel subagents and a much larger step budget. Removing containers or models and deleting graph data still ask.',
    };

    function allowedLevelsForUser() {
        if (isAdminUser()) return null;
        const settings = (state.config && state.config.settings) || {};
        const list = settings.user_levels;
        return Array.isArray(list) && list.length ? list : null;
    }

    function activePrivilegeLevel() {
        const settings = (state.config && state.config.settings) || {};
        let lvl = effectivePref('privilege_level');
        if (!(LEVEL_NOTES[lvl] && lvl !== 'baller')) {
            if (state.chat && state.chat.write_mode) lvl = 'auto';
            else {
                const mode = effectivePref('permission') || settings.permission_default;
                lvl = ['smart', 'ask', 'auto'].indexOf(mode) >= 0 ? mode : 'auto';
            }
        }
        const allowed = allowedLevelsForUser();
        if (allowed && allowed.indexOf(lvl) < 0) {
            const fallback = settings.permission_default;
            if (fallback && allowed.indexOf(fallback) >= 0) return fallback;
            const order = ['ask', 'smart', 'auto', 'ui_pilot'];
            for (let i = 0; i < order.length; i += 1) {
                if (allowed.indexOf(order[i]) >= 0) return order[i];
            }
            return allowed[0];
        }
        return lvl;
    }

    function activeSuperadmin() {
        const isAdmin = !!(state.config && state.config.user && state.config.user.is_admin);
        return isAdmin && !!effectivePref('superadmin');
    }

    function ballerOn() { return effectivePref('work_mode') === 'baller'; }

    function renderAutoRun() {
        const lvl = activePrivilegeLevel();
        const isSuper = activeSuperadmin();
        const baller = ballerOn();
        const allowed = allowedLevelsForUser();
        const els = state.stageEls;
        if (els.privSelect) {
            Array.prototype.forEach.call(els.privSelect.options, function (opt) {
                const ok = !allowed || allowed.indexOf(opt.value) >= 0;
                opt.disabled = !ok;
                opt.hidden = !ok;
            });
            els.privSelect.value = lvl;
            els.privSelect.dataset.level = lvl;
            els.privSelect.disabled = baller;
        }
        if (els.checkinSelect) {
            els.checkinSelect.value = effectivePref('work_mode') === 'interactive' ? 'interactive' : 'semi';
            els.checkinSelect.disabled = baller;
        }
        if (els.ballerBtn) {
            els.ballerBtn.setAttribute('aria-checked', baller ? 'true' : 'false');
            els.ballerBtn.classList.toggle('is-on', baller);
            els.ballerBtn.hidden = !ui('baller_switch');
        }
        if (els.superadminWrap && els.superadminCheck) {
            els.superadminWrap.hidden = !(state.config && state.config.user && state.config.user.is_admin);
            els.superadminCheck.checked = isSuper;
            els.superadminWrap.classList.toggle('is-active', isSuper);
        }
        if (els.autoNote) {
            els.autoNote.textContent = LEVEL_NOTES[baller ? 'baller' : lvl]
                + (isSuper ? ' Superadmin: Pandora can also manage containers and deploy models.' : '');
        }
        if (els.tourBar) {
            const tourMode = effectivePref('tour_mode');
            els.tourBar.hidden = tourMode !== 'onboarding';
            if (els.tourBarText) els.tourBarText.textContent = 'Guided tour: Pandora only points things out here.';
            if (els.tourBarBtn) els.tourBarBtn.textContent = 'End tour';
        }
        renderSubPicker();
        renderJudgePicker();
        renderHeliosPicker();
    }

    let _privBusy = false;
    async function setPrivilegeLevel(level) {
        if (_privBusy) return;
        const allowed = allowedLevelsForUser();
        if (allowed && allowed.indexOf(level) < 0) {
            renderAutoRun();
            return;
        }
        _privBusy = true;
        try {
            if (level === 'ui_pilot' && activePrivilegeLevel() !== 'ui_pilot'
                && !window.confirm('Use UI Pilot in this chat?\n\nCopilot runs jobs and code without asking, and also clicks and types in your Phonos page. Delete, reset and remove buttons stay blocked.')) return;
            await setPref('privilege_level', level);
        } finally {
            _privBusy = false;
            renderAutoRun();
        }
    }

    // One switch for the long, hard work. The level picked before is kept and comes back when it is off.
    const BALLER_KEY = 'phonos.copilot.baller_ok';
    async function toggleBaller() {
        if (ballerOn()) {
            await setPref('work_mode', state.checkinBefore || 'semi');
            return;
        }
        let known = false;
        try { known = localStorage.getItem(BALLER_KEY) === '1'; } catch (err) { /* ignore */ }
        if (!known && !window.confirm('Turn on Baller mode for this chat?\n\nCopilot works on its own until the goal is reached: it runs jobs (cloud models too), code and page actions without asking, with up to 8 subagents at once. That can use a lot of tokens.\n\nRemoving containers or models and deleting graph data still ask. You can stop it at any time.')) return;
        try { localStorage.setItem(BALLER_KEY, '1'); } catch (err) { /* ignore */ }
        state.checkinBefore = effectivePref('work_mode') === 'interactive' ? 'interactive' : 'semi';
        await setPref('work_mode', 'baller');
    }

    // ---- the model of the subagents: this chat's own pick, else the server default ----
    function renderSubPicker() {
        const cap = state.stageEls.tierCap;
        const plan = (state.config || {}).tiers;
        if (cap) {
            cap.hidden = !(plan && plan.enabled && plan.prometheus && plan.frontier_budget.limit);
            if (!cap.hidden) {
                clear(cap);
                const max = plan.frontier_budget.limit;
                cap.appendChild(h('option', { value: '', text: 'Prometheus · auto (' + max + ')' }));
                cap.appendChild(h('option', { value: '0', text: 'No escalations' }));
                for (let i = 1; i < max; i++) cap.appendChild(h('option', { value: String(i), text: 'Prometheus · up to ' + i }));
                const saved = effectivePref('frontier_calls');
                cap.value = saved && Number(saved) < max ? saved : '';
            }
        }
        const picker = state.stageEls.subPicker;
        if (!picker) return;
        const config = state.config || {};
        const profiles = config.profiles || [];
        const current = effectivePref('sub_profile') ? effectivePref('sub_profile') + '|' + (effectivePref('sub_model') || '') : '';
        const pinNote = state.stageEls.pinNote;
        if (pinNote) {
            pinNote.hidden = !(plan && plan.enabled && current);
            pinNote.textContent = pinNote.hidden ? '' : 'Pinned subagents use their selected model outside the Team Lead escalation limit. Choose the default to follow Helios.';
        }
        const agents = (config.tiers && config.tiers.enabled && config.tiers.helios) || (config.routes && config.routes.agents && config.routes.agents.default) || {};
        const follows = !agents.source || /chat/.test(agents.source);
        clear(picker);
        const agentDefLabel = formatModelDisplay(agents.model || '', agents.profile, { aliasName: agents.alias_name }) || 'server default';
        picker.appendChild(h('option', { value: '', text: 'Subagents: ' + (follows ? 'same as chat' : agentDefLabel + ' (default)') }));
        const seen = new Set(['']);
        const add = function (host, value, text) {
            if (seen.has(value)) return;
            seen.add(value);
            host.appendChild(h('option', { value: value, text: 'Subagents: ' + text }));
        };
        const rawHere = activeProfile();
        const here = rawHere === 'alias' ? 'default' : rawHere;
        const aliases = enabledAliases();
        if (aliases.length) {
            const aliasGroup = h('optgroup', { label: 'Aliases' });
            aliases.forEach(function (a) {
                add(aliasGroup, 'alias|alias:' + a.id, formatAliasText(a));
            });
            if (aliasGroup.children.length) picker.appendChild(aliasGroup);
        }
        const group = h('optgroup', { label: 'This endpoint' });
        (state.models || []).forEach(function (model) { if (model.id) add(group, here + '|' + model.id, formatRawModelOption(model.id, here)); });
        if (group.children.length) picker.appendChild(group);
        const others = h('optgroup', { label: (config.settings || {}).provider_hidden ? 'More models' : 'Other endpoints' });
        if (Array.isArray(state.allProfileModels) && state.allProfileModels.length) {
            state.allProfileModels.forEach(function (g) {
                if (g.profile === here) return;
                (g.models || []).forEach(function (m) {
                    if (m.id) add(others, g.profile + '|' + m.id, ((config.settings || {}).provider_hidden ? '' : (g.label || g.profile) + ' · ') + formatRawModelOption(m.id, g.profile));
                });
            });
        }
        profiles.forEach(function (p) {
            const model = p.fast_model || p.model;
            if (p.id !== here && model) add(others, p.id + '|' + model, ((config.settings || {}).provider_hidden ? '' : (p.label || p.id) + ' · ') + formatRawModelOption(model, p.id));
        });
        if (others.children.length) picker.appendChild(others);
        if (current) {
            add(picker, current, formatModelDisplay(effectivePref('sub_model') || effectivePref('sub_profile'), effectivePref('sub_profile')));
        }
        picker.value = current;
    }

    async function setSubModel(value) {
        const cut = value.indexOf('|');
        const pick = { sub_profile: cut < 0 ? '' : value.slice(0, cut), sub_model: cut < 0 ? '' : value.slice(cut + 1) };
        await setPrefs(pick);
        saveUi({ defaults: pick });   // the next new chat starts with the same subagent model
    }

    // ---- independent backpropagation judge model (separate from orchestrator and subagents) ----
    function renderJudgePicker() {
        const picker = state.stageEls.judgePicker;
        if (!picker) return;
        const config = state.config || {};
        const profiles = config.profiles || [];
        const jProf = effectivePref('judge_profile');
        const jMod = effectivePref('judge_model');
        const current = jProf === 'off' ? 'off' : (jProf ? jProf + '|' + (jMod || '') : '');
        const judgeRoute = (config.routes && config.routes.judge) || null;
        const defName = judgeRoute
            ? (formatModelDisplay(judgeRoute.model || '', judgeRoute.profile, { aliasName: judgeRoute.alias_name }) || 'server default')
            : 'off';
        clear(picker);
        picker.appendChild(h('option', { value: '', text: 'Judge: ' + defName + ' (default)' }));
        picker.appendChild(h('option', { value: 'off', text: 'Judge: Off (this chat)' }));
        const seen = new Set(['', 'off']);
        const add = function (host, value, text) {
            if (seen.has(value)) return;
            seen.add(value);
            host.appendChild(h('option', { value: value, text: 'Judge: ' + text }));
        };
        const aliases = enabledAliases();
        if (aliases.length) {
            const aliasGroup = h('optgroup', { label: 'Aliases' });
            aliases.forEach(function (a) {
                add(aliasGroup, 'alias|alias:' + a.id, formatAliasText(a));
            });
            if (aliasGroup.children.length) picker.appendChild(aliasGroup);
        }
        const rawHere = activeProfile();
        const here = rawHere === 'alias' ? 'default' : rawHere;
        const group = h('optgroup', { label: 'This endpoint' });
        (state.models || []).forEach(function (model) { if (model.id) add(group, here + '|' + model.id, formatRawModelOption(model.id, here)); });
        if (group.children.length) picker.appendChild(group);
        const others = h('optgroup', { label: (config.settings || {}).provider_hidden ? 'More models' : 'Other endpoints' });
        if (Array.isArray(state.allProfileModels) && state.allProfileModels.length) {
            state.allProfileModels.forEach(function (g) {
                if (g.profile === here) return;
                (g.models || []).forEach(function (m) {
                    if (m.id) add(others, g.profile + '|' + m.id, ((config.settings || {}).provider_hidden ? '' : (g.label || g.profile) + ' · ') + formatRawModelOption(m.id, g.profile));
                });
            });
        }
        profiles.forEach(function (p) {
            const model = p.model || p.fast_model;
            if (p.id !== here && model) add(others, p.id + '|' + model, ((config.settings || {}).provider_hidden ? '' : (p.label || p.id) + ' · ') + formatRawModelOption(model, p.id));
        });
        if (others.children.length) picker.appendChild(others);
        if (current && !seen.has(current)) {
            add(picker, current, formatModelDisplay(jMod || jProf, jProf));
        }
        picker.value = current;
    }

    async function setJudgeModel(value) {
        let pick;
        if (value === 'off') {
            pick = { judge_profile: 'off', judge_model: '' };
        } else {
            const cut = value.indexOf('|');
            pick = { judge_profile: cut < 0 ? '' : value.slice(0, cut), judge_model: cut < 0 ? '' : value.slice(cut + 1) };
        }
        await setPrefs(pick);
        saveUi({ defaults: pick });
    }

    // ---- Helios parallel session visualizer control -------------------------
    function renderHeliosPicker() {
        const picker = state.stageEls.heliosPicker;
        if (!picker) return;
        const config = state.config || {};
        const settings = config.settings || {};
        const hRoute = (config.routes && config.routes.helios) || null;
        const hLabel = hRoute
            ? (formatModelDisplay(hRoute.model || '', hRoute.profile, { aliasName: hRoute.alias_name }) || 'Helios')
            : 'auto';
        const cur = effectivePref('helios') || settings.helios_visualizer || 'auto';
        clear(picker);
        picker.appendChild(h('option', { value: 'auto', text: '✦ Helios: Auto (' + hLabel + ')' }));
        picker.appendChild(h('option', { value: 'always', text: '✦ Helios: Always visualize' }));
        picker.appendChild(h('option', { value: 'off', text: '✦ Helios: Off (this chat)' }));
        picker.value = ['auto', 'always', 'off'].indexOf(cur) >= 0 ? cur : 'auto';
    }

    async function setHeliosMode(value) {
        const mode = ['auto', 'always', 'off'].indexOf(value) >= 0 ? value : 'auto';
        await setPrefs({ helios: mode });
        renderHeliosPicker();
    }

    async function triggerHeliosNow(btn, focusText) {
        if (!state.chat || !state.chat.id) {
            showError('Open or start a chat first so Helios has a session to visualize.');
            return;
        }
        const prevText = btn ? btn.textContent : '';
        if (btn) { btn.disabled = true; btn.classList.add('is-busy'); }
        try {
            const data = await api('POST', '/chats/' + state.chat.id + '/helios', focusText ? { focus: focusText } : {});
            if (data && data.artifact && data.artifact.uid) {
                if (state.stageEls && state.stageEls.panels && state.stageEls.panels.artifacts && state.tab === 'artifacts') {
                    state.artifactFocus = data.artifact.uid;
                    renderArtifactsPanel(state.stageEls.panels.artifacts);
                } else {
                    frameOpen(data.artifact.uid, data.artifact.version);
                }
            }
        } catch (err) {
            showError(err.message || 'Helios could not visualize this session.');
        } finally {
            if (btn) { btn.disabled = false; btn.classList.remove('is-busy'); if (prevText && !btn.querySelector('span')) btn.textContent = prevText; }
        }
    }

    let _superadminBusy = false;
    async function setSuperadmin(enabled) {
        if (_superadminBusy) return;
        _superadminBusy = true;
        try {
            if (enabled && !window.confirm('Let Pandora manage this server in this chat?\n\nIt can start, stop, restart and deploy containers, and download and deploy bio-models. Removing a container or model always asks first.')) {
                renderAutoRun();
                return;
            }
            await setPref('superadmin', !!enabled);
            renderAutoRun();
        } finally {
            _superadminBusy = false;
        }
    }

    function buildComposer() {
        const input = h('textarea', {
            class: 'pa-input',
            rows: '1',
            placeholder: isCompact() ? 'Ask Pandora…' : 'Ask about your projects, papers, structures or results…',
            'aria-label': 'Message Phonos Pandora',
        });
        const grow = function () {
            input.style.height = 'auto';
            input.style.height = Math.min(input.scrollHeight, 240) + 'px';
        };
        input.addEventListener('input', grow);
        input.addEventListener('keydown', function (event) {
            if (event.key === 'Enter' && !event.shiftKey) {
                event.preventDefault();
                sendMessage();
                setTimeout(grow, 0);
            }
        });
        const send = button('', 'pa-send', function () { sendMessage(); }, 'send');
        send.setAttribute('aria-label', 'Send');
        send.title = 'Send (Enter)';
        const stop = button('', 'pa-send pa-stop', function () { stopStream(); }, 'stop');
        stop.setAttribute('aria-label', 'Stop');
        stop.title = 'Stop';
        stop.hidden = true;

        // Every per-chat control lives in one group; it sits behind the options chip
        // (Simple/Standard, every compact surface) or inline under the input (Expert, full page).
        const autoNote = h('p', { class: 'pa-opt-note', text: '' });
        state.stageEls.autoNote = autoNote;
        const modelPicker = h('select', { class: 'pa-model-picker', 'aria-label': 'Model for this chat' });
        modelPicker.addEventListener('change', function () { selectChatModel(modelPicker.value); });
        state.stageEls.modelPicker = modelPicker;
        const profilePicker = h('select', { class: 'pa-model-picker pa-profile-picker', 'aria-label': 'Endpoint for this chat', title: 'Endpoint profile for this chat' });
        profilePicker.addEventListener('change', function () { setPref('profile', profilePicker.value === 'default' ? '' : profilePicker.value); });
        const effortPicker = h('select', { class: 'pa-model-picker pa-effort-picker', 'aria-label': 'Thinking effort', title: 'Thinking effort (sent as reasoning_effort when the endpoint supports it)' });
        [['', 'Think: default'], ['high', 'Think: high'], ['medium', 'Think: medium'], ['low', 'Think: low'], ['off', 'Think: off']].forEach(function (pair) {
            effortPicker.appendChild(h('option', { value: pair[0], text: pair[1] }));
        });
        effortPicker.addEventListener('change', function () { setPref('effort', effortPicker.value); });
        const privSelect = h('select', {
            class: 'pa-model-picker pa-priv-select',
            'aria-label': 'How freely Pandora works',
            title: 'What runs by itself in this chat',
        });
        [
            ['auto', 'Auto-run jobs & models (default)'],
            ['smart', 'Smart: ask before cloud'],
            ['ask', 'Ask first'],
            ['ui_pilot', 'UI Pilot (uses the page)'],
        ].forEach(function (pair) {
            privSelect.appendChild(h('option', { value: pair[0], text: pair[1] }));
        });
        privSelect.addEventListener('change', function () { setPrivilegeLevel(privSelect.value); });
        const checkinSelect = h('select', { class: 'pa-model-picker', 'aria-label': 'When Pandora checks in', title: 'When Pandora stops to ask for direction' });
        [['semi', 'Check in: key decisions'], ['interactive', 'Check in: every step']].forEach(function (pair) {
            checkinSelect.appendChild(h('option', { value: pair[0], text: pair[1] }));
        });
        checkinSelect.addEventListener('change', function () { setPref('work_mode', checkinSelect.value); });
        const subPicker = h('select', { class: 'pa-model-picker pa-sub-picker', 'aria-label': 'Model for subagents', title: 'Model for the helpers Pandora sends out in parallel' });
        subPicker.addEventListener('change', function () { setSubModel(subPicker.value); });
        const judgePicker = h('select', { class: 'pa-model-picker pa-judge-picker', 'aria-label': 'Backpropagation judge model', title: 'Independent model for the finish-to-beginning backpropagation judge (separate from orchestrator & subagents)' });
        judgePicker.addEventListener('change', function () { setJudgeModel(judgePicker.value); });
        const heliosPicker = h('select', { class: 'pa-model-picker pa-helios-picker', 'aria-label': 'Helios parallel session visualizer', title: 'Helios runs in parallel to visualize this session as an Apple-HIG artifact unless the orchestrator handles visuals itself' });
        heliosPicker.addEventListener('change', function () { setHeliosMode(heliosPicker.value); });
        state.stageEls.checkinSelect = checkinSelect;
        const tierCap = h('select', { class: 'pa-model-picker', 'aria-label': 'Prometheus escalation limit for this chat',
            title: 'Limit explicit Team Lead escalations per turn in this chat. The chat model is independent.' });
        tierCap.addEventListener('change', () => setPref('frontier_calls', tierCap.value));
        const pinNote = h('small', { class: 'pa-pin-note', hidden: true });
        state.stageEls.pinNote = pinNote;
        state.stageEls.tierCap = tierCap;
        state.stageEls.subPicker = subPicker;
        state.stageEls.judgePicker = judgePicker;
        state.stageEls.heliosPicker = heliosPicker;

        const superadminCheck = h('input', {
            type: 'checkbox',
            class: 'pa-superadmin-check',
            'aria-label': 'Superadmin mode (admin only)',
        });
        superadminCheck.addEventListener('change', function () { setSuperadmin(superadminCheck.checked); });
        const superadminWrap = h('label', {
            class: 'pa-superadmin-wrap',
            hidden: true,
            title: 'Superadmin (admin only): container management, model deployment/removal, downloads & deep system controls',
        }, [superadminCheck, h('span', { text: 'Superadmin' })]);

        state.stageEls.profilePicker = profilePicker;
        state.stageEls.effortPicker = effortPicker;
        state.stageEls.privSelect = privSelect;
        state.stageEls.superadminCheck = superadminCheck;
        state.stageEls.superadminWrap = superadminWrap;
        const graphBtn = button('Agent Graph', 'pa-mini-btn' + (state.agentGraphOpen ? ' is-active' : ''), function () { toggleAgentGraph(); }, 'graph');
        graphBtn.title = 'Open the interactive session Agent Graph (tools, subagents, databases, inputs and outputs).';
        state.stageEls.graphBtn = graphBtn;

        const controls = h('div', { class: 'pa-composer-controls' }, [
            profilePicker, modelPicker, effortPicker, subPicker, tierCap, pinNote, judgePicker, heliosPicker, privSelect, checkinSelect, superadminWrap, graphBtn,
        ]);
        const inlineBar = h('div', { class: 'pa-composer-tools' });
        const pop = makePopover('pa-composer-pop');
        const popBody = h('div', { class: 'pa-pop-body' });
        pop.el.appendChild(h('div', { class: 'pa-pop-title', text: 'This chat' }));
        pop.el.appendChild(popBody);
        pop.el.appendChild(autoNote);
        pop.el.appendChild(h('div', { class: 'pa-pop-title', text: 'Interface' }));
        const levelHost = h('div', { class: 'pa-pop-level' });
        pop.el.appendChild(levelHost);
        pop.el.appendChild(h('div', { class: 'pa-pop-links' }, [
            button('Setup', 'pa-link-btn', function () { pop.close(); openSetup(); }, 'check'),
            button('All settings', 'pa-link-btn', function () { pop.close(); goToTab('settings'); }, 'tools'),
            isCompact() ? button('Open full Pandora', 'pa-link-btn', function () { pop.close(); openAgentPage(); }, 'external') : null,
        ]));
        pop.onOpen = function () { clear(levelHost); levelHost.appendChild(levelSwitch(true)); };

        const chip = h('button', { type: 'button', class: 'pa-opt-chip', 'aria-haspopup': 'dialog', title: 'Model, thinking and interface' }, [
            icon('spark', 13), h('span', { class: 'pa-opt-chip-text', text: 'Model' }), icon('chevron', 12),
        ]);
        chip.addEventListener('click', function () { pop.toggle(); });
        pop.anchor = chip;
        state.stageEls.optChip = chip;

        const ballerBtn = h('button', { type: 'button', class: 'pa-baller', role: 'switch', 'aria-checked': 'false',
            title: 'Baller mode: full autonomy, up to 8 parallel subagents and a large step budget, until the goal is reached',
            onclick: function () { toggleBaller(); } }, [icon('bolt', 13), h('span', { text: 'Baller' })]);
        state.stageEls.ballerBtn = ballerBtn;
        const tourBarText = h('span', { text: 'Guided tour: Pandora only points things out here.' });
        const tourBarBtn = button('End tour', 'pa-btn pa-btn-sm', function () { endTour(); });
        const tourBar = h('div', { class: 'pa-tour-bar', hidden: true }, [tourBarText, tourBarBtn]);
        state.stageEls.tourBar = tourBar;
        state.stageEls.tourBarText = tourBarText;
        state.stageEls.tourBarBtn = tourBarBtn;

        const contextChip = h('span', { class: 'pa-ctx-chip', hidden: true });
        state.stageEls.contextChip = contextChip;

        const layoutComposer = function () {
            const inline = !isCompact() && !!ui('composer_inline');
            (inline ? inlineBar : popBody).appendChild(controls);
            inlineBar.hidden = !inline;
            chip.classList.toggle('is-inline', inline);
            box.classList.toggle('is-inline', inline);
            updateOptChip();
        };
        const queueHost = h('div', { class: 'pa-queue', hidden: true, role: 'list', 'aria-label': 'Messages waiting to be sent' });
        state.stageEls.queueHost = queueHost;
        input.dataset.idlePlaceholder = input.getAttribute('placeholder') || '';
        // Attach files: the paperclip, drag and drop onto the composer, or paste.
        const attachHost = h('div', { class: 'pa-attachments', hidden: true, role: 'list', 'aria-label': 'Attached files' });
        state.stageEls.attachHost = attachHost;
        const fileInput = h('input', { type: 'file', multiple: true, hidden: true });
        fileInput.addEventListener('change', function () {
            const picked = fileInput.files;
            addAttachments(picked).finally(function () { fileInput.value = ''; });
        });
        const attachBtn = button('', 'pa-icon-btn pa-attach-btn', function () { fileInput.click(); }, 'clip');
        attachBtn.setAttribute('aria-label', 'Attach files');
        attachBtn.title = 'Attach files: images, PDFs, sequences, structures, tables… (or drop them here)';
        input.addEventListener('paste', function (event) {
            const items = event.clipboardData && event.clipboardData.files;
            if (items && items.length) { event.preventDefault(); addAttachments(items); }
        });
        const box = h('div', { class: 'pa-composer' }, [
            tourBar,
            queueHost,
            inlineBar,
            attachHost,
            h('div', { class: 'pa-composer-row' }, [input]),
            h('div', { class: 'pa-composer-bar' }, [
                h('div', { class: 'pa-composer-left' }, [attachBtn, chip, ballerBtn, contextChip, fileInput]),
                h('div', { class: 'pa-composer-actions' }, [send, stop]),
            ]),
            pop.el,
        ]);
        box.addEventListener('dragover', function (event) {
            if (event.dataTransfer && Array.prototype.indexOf.call(event.dataTransfer.types || [], 'Files') >= 0) {
                event.preventDefault();
                box.classList.add('is-dropping');
            }
        });
        box.addEventListener('dragleave', function (event) {
            if (!box.contains(event.relatedTarget)) box.classList.remove('is-dropping');
        });
        box.addEventListener('drop', function (event) {
            box.classList.remove('is-dropping');
            if (event.dataTransfer && event.dataTransfer.files && event.dataTransfer.files.length) {
                event.preventDefault();
                addAttachments(event.dataTransfer.files);
            }
        });
        renderAttachments();
        state.stageEls.input = input;
        state.stageEls.send = send;
        state.stageEls.stop = stop;
        state.stageEls.layoutComposer = layoutComposer;
        state.stageEls.composerPop = pop;
        layoutComposer();
        return box;
    }

    // The options chip names the model (and effort) in use.
    function updateOptChip() {
        const chip = state.stageEls.optChip;
        if (!chip) return;
        const curProfile = activeProfile();
        const model = state.pendingModel || (state.chat && state.chat.model) || defaultModelFor(curProfile) || '';
        const effort = effectivePref('effort');
        const short = formatModelDisplay(model, curProfile, { short: true }) || 'Model';
        const text = chip.querySelector('.pa-opt-chip-text');
        if (text) text.textContent = short + (effort ? ' · ' + effort : '');
        chip.classList.toggle('is-warn', !!state.modelsError);
        chip.title = state.modelsError ? 'Models could not be loaded: ' + state.modelsError : 'Model, thinking and interface';
    }

    // Go to a tab of the full page; compact surfaces open the full page on that tab.
    function goToTab(tab) {
        if (state.stageEls.panels && state.stageEls.panels[tab]) { setTab(tab); return; }
        openAgentPage({ tab: tab });
    }

    // ---------------------------------------------------------------------
    // cowork: per-chat preferences (endpoint profile, thinking effort, permission)
    // ---------------------------------------------------------------------
    function effectivePref(key) {
        if (state.chat) return (state.prefs || {})[key] || '';
        const pending = state.pendingPrefs || {};
        if (Object.prototype.hasOwnProperty.call(pending, key)) return pending[key] || '';
        const own = ((state.ui && state.ui.defaults) || {})[key] || '';   // what the server gives a new chat
        if (!own && key === 'work_mode') {
            const settings = (state.config && state.config.settings) || {};
            return settings.work_mode_default || 'baller';
        }
        return own;
    }

    function renderPrefControls() {
        const config = state.config || {};
        const settings = config.settings || {};
        const profilePicker = state.stageEls.profilePicker;
        if (profilePicker) {
            clear(profilePicker);
            const profiles = config.profiles || [];
            profiles.forEach(function (profile) {
                profilePicker.appendChild(h('option', { value: profile.id, text: profile.label || profile.id }));
            });
            if (activeProfile() === 'alias') {
                const model = state.pendingModel || (state.chat && state.chat.model) || defaultModelFor('alias');
                const alias = findAlias(model, 'alias');
                const endpoint = alias && profiles.find(p => p.id === (alias.profile || 'default'));
                profilePicker.appendChild(h('option', { value: 'alias', disabled: true,
                    text: (endpoint ? endpoint.label || endpoint.id : 'Automatic') + ' · ' + (alias ? alias.name : 'Alias') }));
            }
            profilePicker.value = activeProfile();
            profilePicker.hidden = profiles.length < 2 || !!settings.provider_hidden;
        }
        const effortPicker = state.stageEls.effortPicker;
        if (effortPicker) {
            effortPicker.value = effectivePref('effort') || '';
            effortPicker.options[0].textContent = 'Think: ' + (settings.reasoning_effort || 'high') + ' (default)';
        }
        renderAutoRun();
        updateOptChip();
    }

    function setPref(key, value) {
        const payload = {};
        payload[key] = value;
        return setPrefs(payload);
    }

    async function setPrefs(payload) {
        const hasProfile = Object.prototype.hasOwnProperty.call(payload, 'profile');
        const value = payload.profile;
        if (!state.chat) {
            state.pendingPrefs = Object.assign({}, state.pendingPrefs || {}, payload);
            renderPrefControls();
            if (hasProfile) {
                state.pendingModel = defaultModelFor(value || 'default') || null;
                loadModels();
            }
            return;
        }
        try {
            const data = await api('PUT', '/chats/' + state.chat.id + '/prefs', payload);
            state.prefs = data.prefs || {};
            if (data.chat) state.chat = data.chat;
            if (hasProfile) {
                // A new endpoint usually has other models: fall back to its default model.
                const wanted = defaultModelFor(value || 'default');
                if (wanted) {
                    const patched = await api('PATCH', '/chats/' + state.chat.id, { model: wanted });
                    state.chat = patched.chat;
                }
                await loadModels();
            }
        } catch (err) { showError(err.message); }
        renderPrefControls();
    }

    // ---------------------------------------------------------------------
    // cowork: live cards (approval, subagents, plan, terminal output)
    // ---------------------------------------------------------------------
    function streamExtras() {
        return state.streamExtras || null;
    }

    const APPROVAL_TITLES = {
        run_command: 'Run this command?', run_python: 'Run this Python script?', python_session: 'Run this Python code?',
        phonos_cli: 'Run the Phonos CLI?', run_model: 'Run this model job?', run_models: 'Run these model jobs?',
        notebook_edit: 'Change this notebook?', notebook_run: 'Run these notebook cells?',
        browser_click: 'Click on this website?', browser_type: 'Type into this website?',
        ui_click: 'Click this on your page?', ui_input: 'Fill in this field?', ui_fill_form: 'Fill in this form?',
        graph_delete: 'Delete from the knowledge graph?', deploy_library_model: 'Deploy this model?',
        manage_library_model: 'Change this deployed model?', superadmin_container_action: 'Change this container?',
        superadmin_container_remove: 'Remove this container?', superadmin_container_deploy: 'Deploy this container?',
        superadmin_model_lifecycle: 'Change this model deployment?',
    };

    // The backpropagation (hindsight) judge: reads finished turns backwards from finish to beginning.
    function renderHindsight(event) {
        const host = state.streamExtras;
        if (!host || event.verdict === 'running') return;
        const judgeTag = formatModelDisplay(event.model || '', null, { aliasName: event.alias_name });
        const roundTag = (event.max_rounds && event.max_rounds > 1)
            ? (' · round ' + (event.round || 1) + '/' + event.max_rounds + (event.heavy ? ' (heavy)' : ''))
            : (event.heavy ? ' · heavy task' : '');
        const scoreTag = event.score != null ? (' · ' + event.score + '/100') : '';
        if (event.verdict === 'skipped') {
            if (ui('turn_stats')) host.appendChild(h('div', { class: 'pa-notice pa-notice-sm pa-hindsight', text: 'Backprop judge skipped' + (event.detail ? ': ' + event.detail : '.') }));
            return;
        }
        if (event.verdict === 'ok') {
            if (event.audited === false) {
                if (ui('hindsight')) {
                    host.appendChild(h('div', {
                        class: 'pa-notice pa-notice-sm pa-hindsight',
                        text: 'Backprop judge' + roundTag + ': not audited (judge returned no verified checks).',
                    }));
                }
                return;
            }
            if (ui('hindsight')) {
                const confirmedN = (event.confirmed || []).length;
                const txt = 'Backprop judge' + roundTag + scoreTag + (judgeTag ? ' (' + judgeTag + ')' : '')
                    + ': verified finish → beginning' + (confirmedN ? ' (' + confirmedN + ' check' + (confirmedN === 1 ? '' : 's') + ' held up).' : '.');
                host.appendChild(h('div', { class: 'pa-notice pa-notice-sm pa-hindsight is-ok', text: txt }));
            }
            return;
        }
        const issues = event.issues || [];
        const chain = event.backprop_chain || [];
        const plan = event.remediation_plan || [];
        const rootTag = event.root_cause_step != null ? (' · root cause: Step ' + event.root_cause_step) : '';
        const summary = 'Backprop judge' + roundTag + scoreTag + rootTag + (judgeTag ? ' (' + judgeTag + ')' : '')
            + ': found ' + (issues.length || 'a') + ' issue' + (issues.length === 1 || !issues.length ? '' : 's')
            + ' — feeding back to orchestrator.';
        if (!ui('hindsight')) {
            host.appendChild(h('div', { class: 'pa-notice pa-notice-sm pa-hindsight is-revise', text: summary }));
            return;
        }
        const body = [h('summary', { text: summary })];
        if (issues.length) {
            body.push(h('ul', { class: 'pa-hindsight-list' }, issues.map(function (item) { return h('li', { text: item }); })));
        }
        if (chain.length) {
            body.push(h('p', { class: 'pa-muted', text: 'Backpropagation trace (finish → beginning):' }));
            body.push(h('ul', { class: 'pa-hindsight-list' }, chain.map(function (c) {
                const stepStr = c.step != null ? ('Step ' + c.step) : 'Step ?';
                const parts = [stepStr + ' [' + (c.stage || 'synthesis') + ']'];
                if (c.symptom) parts.push(c.symptom);
                if (c.root_cause) parts.push('Cause: ' + c.root_cause);
                if (c.action) parts.push('Fix: ' + c.action);
                return h('li', { text: parts.join(' — ') });
            })));
        }
        if (plan.length) {
            body.push(h('p', { class: 'pa-muted', text: 'Remediation plan: ' + plan.join(' → ') }));
        }
        if (event.advice) body.push(h('p', { class: 'pa-muted', text: 'Advice: ' + event.advice }));
        host.appendChild(h('details', { class: 'pa-notice pa-notice-sm pa-hindsight is-revise' }, body));
    }

    function renderVerifierEvent(event) {
        const host = streamExtras();
        if (!host) return;
        const crit = Array.isArray(event.critical_issues) ? event.critical_issues : [];
        const warns = Array.isArray(event.warnings) ? event.warnings : [];
        if (!crit.length && !ui('hindsight')) return;
        const prev = host.querySelector('.pa-verifier');
        if (prev) prev.remove();
        const cls = 'pa-notice pa-notice-sm pa-hindsight pa-verifier ' + (crit.length ? 'is-revise' : 'is-ok');
        const label = event.summary || (crit.length ? ('Scientific audit flagged ' + crit.length + ' critical issue(s).') : 'Deterministic scientific audit passed.');
        if (!crit.length && !warns.length) {
            host.appendChild(h('div', { class: cls, text: '✓ ' + label }));
            return;
        }
        const items = crit.map(function (c) { return h('li', { text: '[CRITICAL] ' + c }); })
            .concat(warns.slice(0, 4).map(function (w) { return h('li', { text: '[WARN] ' + w }); }));
        host.appendChild(h('details', { class: cls }, [
            h('summary', { text: (crit.length ? '⚠ ' : '✓ ') + label }),
            h('ul', { class: 'pa-hindsight-list' }, items),
        ]));
    }

    function renderHeliosEvent(event) {
        const host = state.streamExtras;
        if (!host) return;
        const prev = host.querySelector('.pa-helios-pill');
        if (prev) prev.remove();
        const modelTag = formatModelDisplay(event.model || '', null, { aliasName: event.alias_name });
        const status = event.status || '';
        if (status === 'running') {
            host.appendChild(h('div', { class: 'pa-helios-pill is-running' }, [
                h('span', { class: 'pa-helios-dot' }),
                h('span', { text: 'Helios visualizing session in parallel' + (modelTag ? ' · ' + modelTag : '') + '…' }),
            ]));
            return;
        }
        if (status === 'deferred') {
            const why = event.reason === 'orchestrator_handled_visuals'
                ? 'Orchestrator produced primary visual artifact'
                : 'suppressed by Orchestrator';
            host.appendChild(h('div', { class: 'pa-helios-pill is-deferred' }, [
                h('span', { text: '✦ Helios deferred · ' + why }),
            ]));
            return;
        }
        if (status === 'done' && event.uid) {
            const btn = h('button', {
                type: 'button',
                class: 'pa-helios-pill is-done',
                onclick: function () { frameOpen(event.uid, event.version || null); },
            }, [
                h('span', { class: 'pa-helios-spark', text: '✦' }),
                h('span', { text: (event.title || 'Helios · Session Canvas') + (event.version ? ' · v' + event.version : '') + (modelTag ? ' · ' + modelTag : '') }),
                h('span', { class: 'pa-helios-open', text: 'View' }),
            ]);
            host.appendChild(btn);
        }
    }

    function renderApprovalCard(event) {
        const card = h('div', { class: 'pa-approval' });
        const head = h('div', { class: 'pa-approval-head' }, [
            icon('shield', 16),
            h('strong', { text: APPROVAL_TITLES[event.name] || 'Allow ' + String(event.name || 'this action').replace(/_/g, ' ') + '?' }),
            event.reason ? h('span', { class: 'pa-muted', text: event.reason }) : null,
        ]);
        const code = h('pre', { class: 'pa-approval-code', text: event.summary || '' });
        const status = h('span', { class: 'pa-approval-status' });
        const approve = button('Approve', 'pa-btn pa-btn-primary pa-btn-sm', function () { decide('approve'); }, 'check');
        const deny = button('Deny', 'pa-btn pa-btn-sm', function () { decide('deny'); }, 'close');
        const actions = h('div', { class: 'pa-approval-actions' }, [approve, deny, status]);
        async function decide(decision) {
            approve.disabled = true;
            deny.disabled = true;
            status.textContent = decision === 'approve' ? 'Approved — running…' : 'Denied';
            try {
                await api('POST', '/approvals/' + encodeURIComponent(event.approval_id), { chat_id: state.chat && state.chat.id, decision: decision });
            } catch (err) {
                status.textContent = err.message;
            }
        }
        card.appendChild(head);
        card.appendChild(code);
        card.appendChild(actions);
        card._finish = function (decision) {
            approve.disabled = true;
            deny.disabled = true;
            card.classList.add('is-' + decision);
            status.textContent = { approve: 'Approved', deny: 'Denied', timeout: 'Timed out — not run', stopped: 'Stopped' }[decision] || decision;
        };
        return card;
    }

    function subGrid() {
        const extras = streamExtras();
        if (!extras) return null;
        let grid = extras.querySelector('.pa-sub-grid');
        if (!grid) {
            grid = h('div', { class: 'pa-sub-grid' });
            extras.appendChild(grid);
        }
        return grid;
    }

    function renderSubCard(event) {
        const tierCls = event.is_team_lead ? ' is-team-lead' : (event.parent_sub_id ? ' is-tier2' : '');
        const card = h('div', { class: 'pa-sub-card role-' + (event.role || 'general') + tierCls + ' is-running' });
        const text = h('div', { class: 'pa-sub-text' });
        const chips = h('div', { class: 'pa-sub-chips' });
        const meta = h('span', { class: 'pa-sub-meta', text: 'working…' });
        const model = h('span', {
            class: 'pa-sub-meta pa-sub-model',
            text: formatModelDisplay(event.model || '', null, { aliasName: event.alias_name }),
            title: isAdminUser() ? (event.endpoint || '') : '',
        });
        const roleLabel = event.role_label || event.role || 'Helper';
        const prefix = event.is_team_lead ? '★ ' : (event.parent_sub_id ? '↳ ' : '');
        const headKids = [
            h('span', { class: 'pa-sub-role', text: prefix + (event.codename || roleLabel) }),
        ];
        if (event.codename) {
            headKids.push(h('span', { class: 'pa-sub-meta', text: (event.is_team_lead ? 'Team Lead · ' : '') + roleLabel }));
        }
        headKids.push(model, meta);
        card.appendChild(h('div', { class: 'pa-sub-head' }, headKids));
        card.appendChild(h('div', { class: 'pa-sub-task', text: event.task || '' }));
        card.appendChild(chips);
        card.appendChild(text);
        card._text = '';
        card._els = { text: text, chips: chips, meta: meta, model: model };
        return card;
    }

    function handleCoworkEvent(event) {
        const extras = streamExtras();
        if (event.type === 'graph_update') {
            if (event.chat_id && state.chat && Number(event.chat_id) !== Number(state.chat.id)) {
                return true;
            }
            if (!state.graphCtrl && state.agentGraphOpen) {
                const ctrl = ensureAgentGraphMounted();
                if (ctrl && state.chat) ctrl.setChat(state.chat);
            }
            if (state.graphCtrl) {
                state.graphCtrl.applyDelta(event.nodes || [], event.edges || [], {
                    replaceNodes: event.replace_nodes || null,
                    removeNodes: event.remove_nodes || null,
                });
            }
            return true;
        }
        if (event.type === 'approval') {
            const card = renderApprovalCard(event);
            state.approvalCards[event.approval_id] = card;
            if (extras) extras.appendChild(card);
            scrollMessages();
            return true;
        }
        if (event.type === 'approval_result') {
            const card = state.approvalCards[event.approval_id];
            if (card && card._finish) card._finish(event.decision);
            const waiting = state.uiWaiting[String(event.id)];
            delete state.uiWaiting[String(event.id)];
            if (waiting && event.decision === 'approve' && window.PhonosUIPilot) {
                window.PhonosUIPilot.execute(String(waiting.id), waiting.name, waiting.arguments || {});
            }
            return true;
        }
        if (event.type === 'subagent_start') {
            const grid = subGrid();
            const card = renderSubCard(event);
            state.subCards[event.sub_id] = card;
            if (grid) grid.appendChild(card);
            scrollMessages();
            return true;
        }
        if (event.type === 'subagent_delta' || event.type === 'subagent_tool' || event.type === 'subagent_done' || event.type === 'subagent_notice') {
            const card = state.subCards[event.sub_id];
            if (!card) return true;
            if (event.model && card._els.model) {
                card._els.model.textContent = formatModelDisplay(event.model, null, { aliasName: event.alias_name });
                card._els.model.title = isAdminUser() ? (event.endpoint || '') : '';
            }
            if (event.type === 'subagent_notice') {
                // The agent's own endpoint failed; it continues on the chat's endpoint.
                const fbModel = formatModelDisplay(event.model || '', null, { aliasName: event.alias_name }) || 'chat model';
                card._els.chips.appendChild(h('span', { class: 'pa-sub-chip is-error', text: 'fallback → ' + fbModel, title: event.text || '' }));
            } else if (event.type === 'subagent_delta') {
                card._text += event.text || '';
                card._els.text.textContent = card._text.slice(-1800);
            } else if (event.type === 'subagent_tool') {
                card._els.chips.appendChild(h('span', { class: 'pa-sub-chip' + (event.ok ? '' : ' is-error'), text: (event.name || 'tool').replace(/_/g, ' '), title: event.summary || '' }));
            } else {
                card.classList.remove('is-running');
                card.classList.add(event.ok ? 'is-done' : 'is-error');
                card._els.meta.textContent = event.ok
                    ? ('done · ' + (event.duration_s != null ? event.duration_s + 's' : '')
                        + (event.tools_used ? ' · ' + event.tools_used + ' tools' : '')
                        + (event.children_spawned ? ' · ' + event.children_spawned + ' subagents' : '')
                        + (event.jobs_used ? ' · ' + event.jobs_used + ' jobs' : ''))
                    : (event.partial
                        ? ('partial salvaged' + (event.tools_used ? ' · ' + event.tools_used + ' tools' : '') + (event.error ? ' (' + event.error + ')' : ''))
                        : ('failed' + (event.error ? ': ' + event.error : '')));
                const report = event.verification_report;
                if (report) {
                    const missing = (report.ungrounded_ids || []).length;
                    const count = Object.keys(report.sources || {}).length;
                    const label = missing ? missing + ' unsupported reference(s)' :
                        count ? count + ' sourced reference(s)' : report.observations ? 'No references cited' : 'No tool evidence';
                    card._els.chips.appendChild(h('span', {
                        class: 'pa-sub-chip' + (missing || !report.observations ? ' is-error' : ''),
                        text: label,
                        title: (report.ungrounded_ids || []).join(', ') || 'References matched to successful tool results'
                    }));
                    if (event.corrected) card._els.meta.textContent += ' · revision requested';
                }
                if (event.answer) {
                    clear(card._els.text);
                    card._els.text.appendChild(renderMarkdown(event.answer));
                }
            }
            scrollMessages();
            return true;
        }
        if (event.type === 'plan') {
            state.prefs = Object.assign({}, state.prefs || {}, { plan: event.steps || [] });
            // Plan switched off: leave it closed, but mark its button.
            if (railPref('plan') === false && (event.steps || []).length) state.planFresh = true;
            renderPlanCard();
            return true;
        }
        if (event.type === 'artifact' || event.type === 'show_artifact') {
            if (event.type === 'artifact') {
                const card = renderArtifactCard(event);
                if (extras) extras.appendChild(card);
                state.artifactStale = true;
                if (state.tab === 'artifacts' && state.stageEls.panels && state.stageEls.panels.artifacts) {
                    state.artifactFocus = event.uid;
                    renderArtifactsPanel(state.stageEls.panels.artifacts);
                }
            }
            // Pandora decides what to show: display "panel" (or show_artifact) opens the side frame;
            // an artifact already open there is refreshed in place.
            const wantsFrame = event.type === 'show_artifact' || event.display === 'panel';
            frameRefresh(event.uid).then(function (refreshed) {
                if (!refreshed && wantsFrame && ui('auto_open_artifacts')) frameOpen(event.uid, event.version || null, { flash: true });
            });
            scrollMessages();
            return true;
        }
        if (event.type === 'journal_changed' || event.type === 'library_changed') {
            const view = event.type === 'journal_changed' ? 'journal' : 'library';
            if (knowledgeShowing(view) && state.stageEls.panels && state.stageEls.panels.knowledge) {
                renderKnowledgePanel(state.stageEls.panels.knowledge);
            }
            return true;
        }
        if (event.type === 'graph_changed') {
            state.graphStale = true;
            const kTab = state.stageEls.tabs && state.stageEls.tabs.knowledge;
            if (kTab && state.tab !== 'knowledge') kTab.classList.add('has-news');
            if (knowledgeShowing('graph') && state.stageEls.panels && state.stageEls.panels.knowledge) {
                if (state.kgRefreshTimer) clearTimeout(state.kgRefreshTimer);
                state.kgRefreshTimer = setTimeout(function () {
                    state.kgRefreshTimer = null;
                    if (knowledgeShowing('graph') && state.stageEls.panels && state.stageEls.panels.knowledge) {
                        renderKnowledgePanel(state.stageEls.panels.knowledge);
                    }
                }, 700);
            }
            return true;
        }
        if (event.type === 'retry' || event.type === 'context') {
            if (extras) {
                const text = event.type === 'retry'
                    ? 'Model endpoint busy' + (event.http_status ? ' (HTTP ' + event.http_status + ')' : '')
                        + ' — retry ' + event.attempt + (event.max_retries ? '/' + event.max_retries : '') + ' in ' + event.wait_s + 's…'
                    : (event.detail || 'Older messages were left out to fit the context.');
                extras.appendChild(h('div', { class: 'pa-harness-note', role: 'status', text: text }));
            }
            return true;
        }
        if (event.type === 'workspace_changed') {
            state.wsStale = true;
            if (state.tab === 'workspace' && state.stageEls.panels && state.stageEls.panels.workspace) {
                renderWorkspacePanel(state.stageEls.panels.workspace);
            }
            return true;
        }
        if (event.type === 'start') {
            return false;
        }
        return false;
    }

    // ---------------------------------------------------------------------
    // Right-hand sidebar on the full page: the plan and the chat's tool calls. Each section is opted
    // in or out with its button in the top bar (state.ui.rail, kept per user on the server):
    //   rail.plan  true = shown, false = off (a new plan only marks the button), missing = opens itself
    //              when Pandora makes a plan
    //   rail.tools true = shown, otherwise off
    // Other surfaces keep the inline plan card.
    // ---------------------------------------------------------------------
    function dockIsNarrow() {
        return !!(window.matchMedia && window.matchMedia('(max-width: 1100px)').matches);
    }

    function railPref(key) {
        const rail = (state.ui && state.ui.rail) || {};
        return typeof rail[key] === 'boolean' ? rail[key] : null;
    }

    function setRailPref(key, value) {
        const rail = Object.assign({}, (state.ui && state.ui.rail) || {});
        if (value == null) delete rail[key]; else rail[key] = !!value;
        state.ui.rail = rail;
        persistUi();
        const patch = {};
        patch[key] = value == null ? null : !!value;
        api('PUT', '/ui', { rail: patch }).catch(function () { /* the local choice still applies on this computer */ });
    }

    function currentPlan() { return (state.prefs && state.prefs.plan) || []; }

    function planShown() {
        const pref = railPref('plan');
        if (pref !== null) return pref;
        // Default: open while the chat has a plan (not on a narrow screen, where it would cover the chat).
        return !!state.chat && currentPlan().length > 0 && !dockIsNarrow();
    }

    function toolsShown() { return railPref('tools') === true; }

    function toggleDockSection(key) {
        const shown = key === 'plan' ? planShown() : toolsShown();
        setRailPref(key, !shown);
        if (key === 'plan') state.planFresh = false;
        renderDock();
    }

    async function clearPlan() {
        if (!state.chat) return;
        try {
            const data = await api('PUT', '/chats/' + state.chat.id + '/prefs', { clear_plan: true });
            state.prefs = data.prefs || {};
        } catch (err) { showError(err.message); return; }
        renderPlanCard();
    }

    function popIn(node) {
        node.classList.remove('is-popin');
        void node.offsetWidth; // restart the animation
        node.classList.add('is-popin');
    }

    function paintDockToggle(btn, shown, count, flag) {
        if (!btn) return;
        btn.classList.toggle('is-active', shown);
        btn.classList.toggle('has-news', !!flag);
        btn.setAttribute('aria-pressed', shown ? 'true' : 'false');
        const badge = btn.querySelector('.pa-dock-toggle-count');
        if (badge) { badge.textContent = count || ''; badge.hidden = !count; }
    }

    function renderDock() {
        const els = state.stageEls;
        if (!els.dock) return;
        if (els.planHost) { clear(els.planHost); els.planHost.hidden = true; }
        const plan = currentPlan();
        const showPlan = planShown();
        const showTools = toolsShown();
        const any = showPlan || showTools;
        const wasHidden = els.dock.hidden;
        const planWasHidden = els.dockPlan.hidden;
        els.dock.hidden = !any;
        els.dockPlan.hidden = !showPlan;
        els.dockTools.hidden = !showTools;
        els.dock.classList.toggle('is-both', showPlan && showTools);
        const shell = frameHost();
        if (shell) shell.classList.toggle('has-dock', any);
        // Narrow screens: the sidebar lies over the chat below the top bar, so its switches stay reachable.
        if (shell && els.topbar && any && dockIsNarrow()) shell.style.setProperty('--pa-topbar-h', els.topbar.offsetHeight + 'px');

        const done = plan.filter(function (item) { return item.status === 'done' || item.status === 'skipped'; }).length;
        paintDockToggle(els.planToggle, showPlan, plan.length ? done + '/' + plan.length : '', state.planFresh && !showPlan);
        const tools = dockToolTurns();
        paintDockToggle(els.toolsToggle, showTools, tools.total ? String(tools.total) : '', tools.running > 0 && !showTools);

        if (showPlan) renderDockPlan(plan, done);
        if (showTools) renderDockTools(tools);
        if (any && wasHidden) popIn(els.dock);
        else if (showPlan && planWasHidden) popIn(els.dockPlan);
        updateFrameOverlay();
    }

    function renderDockPlan(plan, done) {
        const els = state.stageEls;
        const total = plan.length;
        const body = els.planBody;
        clear(body);
        els.planCount.textContent = total ? done + '/' + total : '';
        els.planBar.style.width = total ? Math.round(done / total * 100) + '%' : '0';
        els.planBarTrack.hidden = !total;
        els.planBarTrack.setAttribute('aria-valuenow', String(done));
        els.planBarTrack.setAttribute('aria-valuemax', String(total));
        els.planFoot.hidden = !total;
        if (!total) {
            body.appendChild(h('p', { class: 'pa-dock-empty', text: 'No plan in this chat yet. For longer tasks Pandora writes one here and ticks off each step.' }));
            return;
        }
        const list = h('ol', { class: 'pa-plan-list' });
        plan.forEach(function (item) {
            list.appendChild(h('li', { class: 'is-' + (item.status || 'pending'), 'aria-current': item.status === 'in_progress' ? 'step' : null }, [
                h('span', { class: 'pa-plan-dot' }),
                h('span', { text: item.step || '' }),
            ]));
        });
        body.appendChild(list);
    }

    // Every tool call of the open chat, by turn (the user message that started it), plus the calls of
    // the answer being written right now.
    function dockToolTurns() {
        const results = {};
        state.messages.forEach(function (message) {
            if (message.role !== 'tool') return;
            try { results[String(message.tool_call_id)] = JSON.parse(message.content || '{}'); } catch (err) { results[String(message.tool_call_id)] = { summary: message.content }; }
        });
        const turns = [];
        let current = null;
        let n = 0;
        state.messages.forEach(function (message) {
            if (message.role === 'user') {
                n += 1;
                current = { n: n, prompt: splitAttachments(message.content || '').text, calls: [] };
                turns.push(current);
                return;
            }
            if (message.role !== 'assistant' || !(message.tool_calls || []).length) return;
            if (!current) { current = { n: 0, prompt: '', calls: [] }; turns.push(current); }
            message.tool_calls.forEach(function (call) {
                current.calls.push({ call: call, result: results[String(call.id)] || null, live: false });
            });
        });
        if (state.busy && (state.streamToolCalls || []).length) {
            if (!current) { current = { n: n + 1, prompt: '', calls: [] }; turns.push(current); }
            state.streamToolCalls.forEach(function (call) {
                current.calls.push({ call: call, result: (state.streamToolResults || {})[String(call.id)] || null, live: true });
            });
        }
        const out = { turns: turns.filter(function (turn) { return turn.calls.length; }), total: 0, failed: 0, running: 0 };
        out.turns.forEach(function (turn) {
            turn.calls.forEach(function (entry) {
                out.total += 1;
                if (entry.result && entry.result.ok === false) out.failed += 1;
                if (!entry.result && entry.live) out.running += 1;
            });
        });
        return out;
    }

    function renderDockTools(data) {
        const els = state.stageEls;
        const body = els.toolsBody;
        const bits = [];
        if (data.total) bits.push(data.total + ' call' + (data.total === 1 ? '' : 's'));
        if (data.running) bits.push(data.running + ' running');
        if (data.failed) bits.push(data.failed + ' failed');
        els.toolsMeta.textContent = bits.join(' · ');
        els.toolsFilter.hidden = data.total < 6;
        const needle = els.toolsFilter.hidden ? '' : els.toolsFilter.value.trim().toLowerCase();
        // Follow new calls while the list is scrolled to its end.
        const atEnd = body.scrollHeight - body.scrollTop - body.clientHeight < 40;
        clear(body);
        if (!data.total) {
            body.appendChild(h('p', { class: 'pa-dock-empty', text: state.chat ? 'No tool calls in this chat yet.' : 'The tools Pandora calls in a chat show up here, live.' }));
            return;
        }
        data.turns.forEach(function (turn) {
            const items = turn.calls.filter(function (entry) {
                if (!needle) return true;
                const fn = entry.call.function || {};
                const result = entry.result || {};
                return ((fn.name || '') + ' ' + (result.summary || '') + ' ' + (result.error || '')).toLowerCase().indexOf(needle) >= 0;
            });
            if (!items.length) return;
            const list = h('ol', { class: 'pa-dock-tools' });
            items.forEach(function (entry) { list.appendChild(dockToolItem(entry)); });
            body.appendChild(h('section', { class: 'pa-dock-turn' }, [
                h('div', { class: 'pa-dock-turn-head', title: turn.prompt || '' }, [
                    h('span', { class: 'pa-dock-turn-n', text: turn.n ? '#' + turn.n : '' }),
                    h('span', { class: 'pa-dock-turn-text', text: turn.prompt || 'Earlier messages' }),
                ]),
                list,
            ]));
        });
        if (!body.children.length) body.appendChild(h('p', { class: 'pa-dock-empty', text: 'No tool call matches the filter.' }));
        if (atEnd) body.scrollTop = body.scrollHeight;
    }

    function dockToolItem(entry) {
        const call = entry.call;
        const fn = call.function || {};
        const name = fn.name || 'tool';
        const result = entry.result;
        const key = result ? (result.ok === false ? 'error' : 'ok') : (entry.live ? 'running' : 'none');
        const id = String(call.id);
        const ms = result && result.duration_ms != null
            ? (result.duration_ms < 1000 ? result.duration_ms + ' ms' : (result.duration_ms / 1000).toFixed(1) + ' s') : '';
        const summary = result ? (result.summary || result.error || '') : (entry.live ? 'Running…' : 'No result stored.');
        const open = !!state.dockToolOpen[id];
        const detail = h('div', { class: 'pa-dock-tool-detail', hidden: !open });
        const fill = function () {
            clear(detail);
            detail.appendChild(h('div', { class: 'pa-tool-detail-label', text: 'Arguments' }));
            detail.appendChild(h('pre', { class: 'pa-tool-pre', text: prettyValue(fn.arguments) || '{}' }));
            detail.appendChild(h('div', { class: 'pa-tool-detail-label', text: 'Result' }));
            detail.appendChild(h('pre', { class: 'pa-tool-pre', text: result ? prettyValue(result.preview || result) : (entry.live ? 'Waiting for the tool…' : 'No result stored.') }));
            const actions = h('div', { class: 'pa-dock-tool-actions' }, [
                button('Show in chat', 'pa-link-btn', function () { revealToolInChat(id); }),
            ]);
            if (result && result.preview) {
                actions.appendChild(button('Copy result', 'pa-link-btn', function () {
                    if (navigator.clipboard) navigator.clipboard.writeText(String(result.preview)).catch(function () { /* ignore */ });
                }));
            }
            detail.appendChild(actions);
        };
        if (open) fill();
        const head = h('button', { type: 'button', class: 'pa-dock-tool-head', 'aria-expanded': open ? 'true' : 'false', title: name }, [
            h('span', { class: 'pa-dock-dot', 'aria-hidden': 'true' }),
            h('span', { class: 'pa-dock-tool-name', text: name.replace(/_/g, ' ') }),
            h('span', { class: 'pa-dock-tool-ms', text: ms || { ok: 'done', error: 'failed', running: 'running', none: '' }[key] }),
        ]);
        const item = h('li', { class: 'pa-dock-tool is-' + key + (open ? ' is-open' : '') }, [
            head,
            summary ? h('div', { class: 'pa-dock-tool-sum', title: summary, text: summary }) : null,
            detail,
        ]);
        head.addEventListener('click', function () {
            const next = !state.dockToolOpen[id];
            if (next) state.dockToolOpen[id] = true; else delete state.dockToolOpen[id];
            if (next) fill();
            detail.hidden = !next;
            item.classList.toggle('is-open', next);
            head.setAttribute('aria-expanded', next ? 'true' : 'false');
        });
        return item;
    }

    // Scroll the chat to a tool call's row (opening the answer's tool list) and flash it.
    function revealToolInChat(callId) {
        if (state.tab !== 'chat') setTab('chat');
        const list = state.stageEls.messages;
        if (!list) return;
        const row = Array.prototype.find.call(list.querySelectorAll('tr.pa-tool-row'), function (node) { return node.dataset.callId === callId; });
        if (!row) { showError('This tool call is not shown in the chat (it may belong to an answer that is still being written).'); return; }
        const wrapper = row.closest('details');
        if (wrapper) wrapper.open = true;
        row.scrollIntoView({ block: 'center', behavior: 'smooth' });
        popIn(row);
    }

    function renderPlanCard() {
        if (state.stageEls.dock) { renderDock(); return; }
        const host = state.stageEls.planHost;
        if (!host) return;
        clear(host);
        const plan = (state.prefs && state.prefs.plan) || [];
        if (!state.chat || !plan.length) { host.hidden = true; return; }
        host.hidden = false;
        const done = plan.filter(function (item) { return item.status === 'done' || item.status === 'skipped'; }).length;
        const list = h('ol', { class: 'pa-plan-list' });
        plan.forEach(function (item) {
            list.appendChild(h('li', { class: 'is-' + (item.status || 'pending') }, [
                h('span', { class: 'pa-plan-dot' }),
                h('span', { text: item.step || '' }),
            ]));
        });
        const details = h('details', { class: 'pa-plan', open: done < plan.length ? true : null });
        details.appendChild(h('summary', {}, [icon('list', 14), h('strong', { text: 'Plan' }), h('span', { class: 'pa-muted', text: done + '/' + plan.length + ' done' }),
            button('Clear', 'pa-link-btn', function (event) {
                event.preventDefault();
                clearPlan();
            })]));
        details.appendChild(list);
        host.appendChild(details);
    }

    function parsePreview(result) {
        if (!result) return null;
        if (result.preview && typeof result.preview === 'string') {
            try { return JSON.parse(result.preview); } catch (err) { /* truncated preview */ }
        }
        return result;
    }

    function renderCommandCard(call, result) {
        const fn = call.function || {};
        let args = fn.arguments;
        if (typeof args === 'string') { try { args = JSON.parse(args); } catch (err) { args = {}; } }
        args = args || {};
        const data = parsePreview(result) || {};
        const command = data.command || args.command || (fn.name === 'phonos_cli' ? 'phonos ' + (args.args || '') : (fn.name === 'run_python' ? 'python3 (script)' : ''));
        const card = h('div', { class: 'pa-term-card' + (result && result.ok === false ? ' is-error' : '') });
        const head = h('div', { class: 'pa-term-head' }, [icon('terminal', 14), h('code', { text: command })]);
        if (data.exit_code != null || data.timed_out) {
            head.appendChild(h('span', { class: 'pa-term-exit', text: data.timed_out ? 'timeout' : 'exit ' + data.exit_code }));
        }
        card.appendChild(head);
        if (data.output) card.appendChild(h('pre', { class: 'pa-term-out', text: String(data.output).slice(-8000) }));
        else if (result && result.error) card.appendChild(h('div', { class: 'pa-term-note', text: result.error }));
        const files = (data.files_changed || []).concat((data.files_deleted || []).map(function (f) { return f + ' (deleted)'; }));
        if (files.length) {
            const row = h('div', { class: 'pa-term-files' }, [h('span', { class: 'pa-muted', text: 'Workspace: ' })]);
            files.slice(0, 12).forEach(function (f) {
                row.appendChild(button(f, 'pa-chip-btn', function () { openWorkspaceFile(f.replace(/ \(deleted\)$/, '')); }));
            });
            card.appendChild(row);
        }
        return card;
    }

    function renderSubagentSummary(result) {
        const data = parsePreview(result) || {};
        const rows = data.results || [];
        if (!rows.length) return null;
        const grid = h('div', { class: 'pa-sub-grid is-history' });
        rows.forEach(function (row) {
            const card = h('details', { class: 'pa-sub-card role-' + (row.role || 'general') + (row.ok ? ' is-done' : ' is-error') });
            const roleText = row.role || 'helper';
            const metaText = (row.codename ? roleText + ' · ' : '')
                + (row.ok ? 'done' : 'failed')
                + (row.duration_s != null ? ' · ' + row.duration_s + 's' : '')
                + ((row.tools_used || []).length ? ' · ' + row.tools_used.length + ' tools' : '');
            card.appendChild(h('summary', { class: 'pa-sub-head' }, [
                h('span', { class: 'pa-sub-role', text: row.codename || roleText }),
                h('span', { class: 'pa-sub-meta', text: metaText }),
            ]));
            card.appendChild(h('div', { class: 'pa-sub-task', text: row.task || '' }));
            const body = h('div', { class: 'pa-sub-text' });
            if (row.answer) body.appendChild(renderMarkdown(row.answer));
            else if (row.error) body.textContent = row.error;
            card.appendChild(body);
            grid.appendChild(card);
        });
        return grid;
    }

    function renderCoworkHistory(calls, resultFor) {
        const nodes = [];
        (calls || []).forEach(function (call) {
            const name = (call.function || {}).name;
            const result = resultFor ? resultFor(call.id) : null;
            if (name === 'run_command' || name === 'run_python' || name === 'phonos_cli') {
                nodes.push(renderCommandCard(call, result));
            } else if ((name === 'delegate_task' || name === 'delegate_parallel') && result) {
                const node = renderSubagentSummary(result);
                if (node) nodes.push(node);
            } else if ((name === 'create_artifact' || name === 'update_artifact') && result && result.ok !== false) {
                const data = parsePreview(result);
                const art = data && data.artifact;
                if (art && art.uid) {
                    nodes.push(renderArtifactCard({ uid: art.uid, version: art.version, kind: art.kind, title: art.title,
                        kind_label: art.kind, action: name === 'update_artifact' ? 'updated' : 'created' }));
                }
            }
        });
        return nodes;
    }

    function contextBarText(context) {
        const viewer = context && context.viewer;
        if (viewer && viewer.attached) {
            const bits = ['3D'];
            if (viewer.name) bits.push(viewer.name);
            const chains = viewer.chains || [];
            if (chains.length) bits.push(chains.map(function (chain) { return chain.chain + '(' + chain.length + ')'; }).join(', '));
            if (viewer.ligand) bits.push('ligand ' + viewer.ligand);
            if (viewer.selection && viewer.selection.length) bits.push(viewer.selection.length + ' selected');
            return bits.join(' · ');
        }
        if (context && context.entity) {
            return context.entity.type + (context.entity.id != null ? ' #' + context.entity.id : '') +
                (context.entity.label ? ' · ' + context.entity.label : '');
        }
        if (context && context.title) return context.route + ' · ' + context.title;
        return 'No page context';
    }

    function renderContextBar() {
        const bar = state.stageEls.contextBar;
        if (!bar) return;
        const context = state.context || currentContext();
        clear(bar);
        bar.hidden = isCompact() || !ui('context_bar');
        if (bar.hidden) return;
        const project = currentProject();
        if (project) {
            bar.appendChild(h('span', { class: 'pa-project-chip' + (project.writable === false ? ' is-ro' : ''), title: 'All tools, files and outputs of this chat are scoped to this project' }, [icon('folder', 12), h('span', { text: project.name })]));
            const transcript = state.prefs && state.prefs.transcript;
            if (transcript && transcript.file_id) {
                bar.appendChild(h('span', { class: 'pa-badge', title: 'Saved in the project as chat/' + transcript.name, text: 'saved · chat/' + transcript.name }));
            }
        }
        const viewer = context && context.viewer;
        bar.appendChild(h('span', { class: 'pa-context-dot' + (viewer && viewer.attached ? ' is-live' : '') }));
        bar.appendChild(h('span', { class: 'pa-context-bar-text', text: contextBarText(context) }));
        if (viewer && viewer.attached) {
            bar.appendChild(h('span', { class: 'pa-badge', text: 'full data attached' }));
        }
        bar.appendChild(button('Context', 'pa-link-btn', function () { goToTab('context'); }));
    }

    const SESSION_GRAPH_UID = '__session_graph__';

    function sessionGraphArtifactItem() {
        const stats = state.graphStats || { totalNodes: 0, totalEdges: 0, running: 0 };
        const detail = stats.totalNodes
            ? (stats.totalNodes + ' nodes · ' + (stats.totalEdges || 0) + ' edges')
            : 'Live interactive session graph';
        return {
            uid: SESSION_GRAPH_UID,
            kind: 'agent_graph',
            kind_label: 'Interactive Graph',
            title: 'Agent Graph',
            subtitle: detail,
            version: 1,
            live: true,
            created_at: state.chat ? (state.chat.updated_at || state.chat.created_at || '') : '',
        };
    }

    function isAgentGraphActiveInFrame() {
        return !!(
            state.frame &&
            !state.frame.hidden &&
            state.frame.active === SESSION_GRAPH_UID &&
            state.frame.items.some(function (x) { return x.uid === SESSION_GRAPH_UID; })
        );
    }

    function renderAgentGraphToggle() {
        const on = isAgentGraphActiveInFrame();
        const btn = state.stageEls.graphBtn;
        if (btn) {
            btn.classList.toggle('is-active', on);
            btn.setAttribute('aria-pressed', on ? 'true' : 'false');
            const label = btn.querySelector('span');
            if (label) label.textContent = on ? 'Agent Graph open' : 'Agent Graph';
        }
        const topToggle = state.stageEls.graphToggle;
        if (topToggle) {
            const stats = state.graphStats || { totalNodes: 0, running: 0 };
            paintDockToggle(
                topToggle,
                on,
                stats.totalNodes ? String(stats.totalNodes) : '',
                stats.running > 0 && !on
            );
            topToggle.title = on ? 'Close Agent Graph artifact (Ctrl+Shift+G)' : 'Open Agent Graph as artifact (Ctrl+Shift+G)';
        }
    }

    function toggleAgentGraph() {
        const pop = state.stageEls.composerPop;
        const currentlyActive = isAgentGraphActiveInFrame();
        if (pop && !currentlyActive && pop.close) pop.close();
        setAgentGraphOpen(!currentlyActive, { persist: true, flash: true });
    }

    function ensureAgentGraphStage() {
        if (!state.graphStageEl) {
            state.graphStageEl = h('div', {
                class: 'pa-art-graph-stage',
                'aria-label': 'Interactive Agent Graph',
            });
        }
        return state.graphStageEl;
    }

    function ensureAgentGraphMounted() {
        if (state.graphCtrl) return state.graphCtrl;
        const stage = ensureAgentGraphStage();
        if (!stage || !window.PhonosAgentGraph) return null;
        state.graphCtrl = window.PhonosAgentGraph.mount(stage, {
            api: api,
            onClose: function () {
                setAgentGraphOpen(false, { persist: true });
            },
            onToggleFullscreen: function (isFull) {
                if (state.graphStageEl) {
                    state.graphStageEl.classList.toggle('is-fullscreen', !!isFull);
                }
                if (state.graphCtrl) {
                    setTimeout(function () { state.graphCtrl.resize(); }, 50);
                }
            },
            onStatsChange: function (stats) {
                state.graphStats = stats || { totalNodes: 0, totalEdges: 0, running: 0 };
                renderAgentGraphToggle();
            },
            onError: function (msg) {
                showError(msg);
            },
            onAskAboutNode: function (node) {
                if (!node) return;
                const d = node.data || {};
                let prompt = 'Explain and follow up on ';
                if (node.kind === 'subagent') {
                    prompt = 'Based on the ' + (d.role_label || d.role || '') + ' subagent ("' + (d.task || node.label) + '"), ';
                } else if (node.kind === 'database') {
                    prompt = 'Using the ' + node.label + ' database results' + (d.last_query ? ' for "' + d.last_query + '"' : '') + ', ';
                } else if (node.kind === 'tool') {
                    prompt = 'Regarding the ' + (d.tool_name || node.label) + ' tool output (' + (d.summary || node.subtitle || '') + '), ';
                } else if (node.kind === 'artifact') {
                    prompt = 'Regarding artifact "' + (d.path || d.name || node.label) + '", ';
                } else {
                    prompt = 'Regarding "' + node.label + '", ';
                }
                if (state.graphStageEl && state.graphStageEl.classList.contains('is-fullscreen')) {
                    state.graphStageEl.classList.remove('is-fullscreen');
                    if (state.graphCtrl) {
                        state.graphCtrl.fullscreen = false;
                        if (state.graphCtrl.expandBtn) {
                            state.graphCtrl.expandBtn.textContent = 'Expand';
                            state.graphCtrl.expandBtn.classList.remove('is-active');
                        }
                        setTimeout(function () { state.graphCtrl.resize(); }, 60);
                    }
                }
                if (state.stageEls.input) {
                    state.stageEls.input.value = prompt;
                    setTab('chat');
                    focusComposer();
                }
            },
            onRerunTool: async function (toolName, args) {
                const payload = { arguments: args || {}, context: currentContext() };
                if (state.projectId) payload.project_id = state.projectId;
                const response = await api('POST', '/tools/' + encodeURIComponent(toolName) + '/run', payload);
                return response.result || response;
            },
            onApprovalDecision: async function (approvalId, decision) {
                if (!state.chat) return;
                try {
                    await api('POST', '/approvals/' + encodeURIComponent(approvalId), {
                        chat_id: state.chat.id,
                        decision: decision,
                    });
                } catch (err) {
                    showError(err.message);
                }
            },
            onOpenWorkspaceFile: function (path) {
                if (typeof openWorkspaceFile === 'function') openWorkspaceFile(path);
            },
            onOpenArtifact: function (uid) {
                if (uid && typeof frameOpen === 'function') frameOpen(String(uid), null, { flash: true });
            },
            onOpenJob: function (jobId) {
                if (jobId) window.open('/job/' + encodeURIComponent(String(jobId)), '_blank', 'noopener');
            },
        });
        return state.graphCtrl;
    }

    async function syncAgentGraphForChat(options) {
        const mountedInView = !!(state.graphStageEl && document.body.contains(state.graphStageEl));
        if (!state.agentGraphOpen && !mountedInView) return;
        const ctrl = ensureAgentGraphMounted();
        if (!ctrl) return;
        const targetChatId = state.chat ? state.chat.id : null;
        const sameChat = targetChatId != null && ctrl.chatId === targetChatId;
        ctrl.setChat(state.chat);
        if (!state.chat) {
            ctrl.clearGraph();
            return;
        }
        if (state.graphLoading === targetChatId) return;   // the same graph is already on its way
        state.graphLoading = targetChatId;
        try {
            const known = sameChat && ctrl.version && ctrl.nodes.length ? '&since=' + encodeURIComponent(ctrl.version) : '';
            const data = await api('GET', '/chats/' + targetChatId + '/session-graph?lite=1' + known);
            if (!state.chat || state.chat.id !== targetChatId || data.unchanged) return;
            ctrl.version = data.version || '';
            if (data.graph) {
                if (options && options.merge && sameChat && typeof ctrl.mergeGraph === 'function') {
                    ctrl.mergeGraph(data.graph);
                } else {
                    ctrl.setGraph(data.graph);
                }
            }
        } catch (err) {
            if (!(options && options.merge)) showError(err.message);
        } finally {
            if (state.graphLoading === targetChatId) state.graphLoading = null;
        }
    }

    function persistAgentGraphPref(next) {
        if (state.chat) {
            api('PUT', '/chats/' + state.chat.id + '/prefs', { agent_graph: next })
                .then(function (data) { if (data && data.prefs) state.prefs = data.prefs; })
                .catch(function () { /* non-blocking */ });
        } else {
            state.pendingPrefs = Object.assign({}, state.pendingPrefs || {}, { agent_graph: next });
        }
    }

    function setAgentGraphOpen(open, options) {
        const next = !!open;
        state.agentGraphOpen = next;
        if (next) {
            if (!state.frame || !state.frame.els) {
                state.artifactFocus = SESSION_GRAPH_UID;
                goToTab('artifacts');
                renderAgentGraphToggle();
                if (options && options.persist) persistAgentGraphPref(true);
                return;
            }
            const item = sessionGraphArtifactItem();
            const items = state.frame.items;
            const idx = items.findIndex(function (x) { return x.uid === SESSION_GRAPH_UID; });
            if (idx >= 0) items[idx] = item;
            else {
                items.push(item);
                if (items.length > FRAME_MAX_ITEMS) items.shift();
            }
            state.frame.active = SESSION_GRAPH_UID;
            state.frame.hidden = false;
            setTab('chat');
            renderFrame(options && options.flash);
            const ctrl = ensureAgentGraphMounted();
            if (ctrl) {
                setTimeout(function () { ctrl.resize(); }, 40);
                syncAgentGraphForChat({ merge: true });
            }
        } else {
            if (state.graphStageEl) state.graphStageEl.classList.remove('is-fullscreen');
            if (state.frame && state.frame.items) {
                const had = state.frame.items.some(function (x) { return x.uid === SESSION_GRAPH_UID; });
                if (had) {
                    state.frame.items = state.frame.items.filter(function (x) { return x.uid !== SESSION_GRAPH_UID; });
                    if (state.frame.active === SESSION_GRAPH_UID) {
                        const last = state.frame.items[state.frame.items.length - 1];
                        state.frame.active = last ? last.uid : null;
                    }
                    renderFrame();
                }
            }
        }
        renderAgentGraphToggle();
        if (options && options.persist) persistAgentGraphPref(next);
    }

    function buildChatPanel() {
        const host = h('div', { class: 'pa-chat' });
        const workspace = h('div', { class: 'pa-chat-workspace' });
        const chatColumn = h('div', { class: 'pa-chat-column' });
        const messagesEl = h('div', { class: 'pa-messages', role: 'log', 'aria-live': 'polite' });
        state.stageEls.messages = messagesEl;
        messagesEl.addEventListener('scroll', function () {
            const gap = messagesEl.scrollHeight - messagesEl.scrollTop - messagesEl.clientHeight;
            state.autoScroll = gap < 64;
            syncScrollBtn();
        }, { passive: true });
        messagesEl.addEventListener('wheel', function (ev) {
            if (ev.deltaY < 0) {
                state.autoScroll = false;
                syncScrollBtn();
            }
        }, { passive: true });
        messagesEl.addEventListener('touchmove', function () {
            const gap = messagesEl.scrollHeight - messagesEl.scrollTop - messagesEl.clientHeight;
            if (gap > 20) {
                state.autoScroll = false;
                syncScrollBtn();
            }
        }, { passive: true });
        const scrollBtn = h('button', {
            type: 'button',
            class: 'pa-scroll-bottom',
            hidden: true,
            text: '↓ Jump to latest',
            onclick: function () {
                state.autoScroll = true;
                messagesEl.scrollTo({ top: messagesEl.scrollHeight, behavior: 'smooth' });
                syncScrollBtn();
            },
        });
        state.stageEls.scrollBtn = scrollBtn;
        state.stageEls.error = h('div', { class: 'pa-error-host' });
        chatColumn.appendChild(state.stageEls.error);
        state.stageEls.contextBar = h('div', { class: 'pa-context-bar' });
        chatColumn.appendChild(state.stageEls.contextBar);
        state.stageEls.planHost = h('div', { class: 'pa-plan-host', hidden: true });
        chatColumn.appendChild(state.stageEls.planHost);
        chatColumn.appendChild(messagesEl);
        chatColumn.appendChild(scrollBtn);
        chatColumn.appendChild(buildComposer());
        workspace.appendChild(chatColumn);
        host.appendChild(workspace);
        return host;
    }

    // ---------------------------------------------------------------------
    // tool catalog
    // ---------------------------------------------------------------------
    async function loadTools() {
        const data = await api('GET', '/tools');
        state.tools = data.tools || [];
        state.toolSummary = data.summary || null;
    }

    function toolInputField(name, spec) {
        const type = spec.type || 'string';
        const field = h('label', { class: 'pa-field' });
        field.appendChild(h('span', { class: 'pa-field-label', text: name + (spec.description ? ' — ' + spec.description : '') }));
        let input;
        if (type === 'boolean') {
            input = h('input', { type: 'checkbox' });
        } else if (type === 'integer' || type === 'number') {
            input = h('input', { type: 'number', step: type === 'integer' ? '1' : 'any' });
        } else if (type === 'array' || type === 'object') {
            input = h('textarea', { rows: '3', placeholder: 'JSON' });
        } else {
            input = h('input', { type: 'text' });
        }
        input.dataset.param = name;
        input.dataset.paramType = type;
        if (spec.default != null) input.value = typeof spec.default === 'string' ? spec.default : JSON.stringify(spec.default);
        field.appendChild(input);
        return field;
    }

    function renderToolTest(tool, host) {
        clear(host);
        const props = (tool.parameters && tool.parameters.properties) || {};
        const required = (tool.parameters && tool.parameters.required) || [];
        const form = h('form', { class: 'pa-tool-form' });
        Object.keys(props).forEach(function (name) {
            form.appendChild(toolInputField(name, props[name] || {}));
        });
        if (!Object.keys(props).length) form.appendChild(h('p', { class: 'pa-muted', text: 'No parameters.' }));
        const result = h('pre', { class: 'pa-tool-result', hidden: true });
        const run = button('Run tool', 'pa-btn pa-btn-primary', async function (event) {
            event.preventDefault();
            const args = {};
            form.querySelectorAll('[data-param]').forEach(function (input) {
                const name = input.dataset.param;
                const type = input.dataset.paramType;
                if (type === 'boolean') { args[name] = input.checked; return; }
                if (!input.value.trim()) return;
                if (type === 'integer') args[name] = parseInt(input.value, 10);
                else if (type === 'number') args[name] = parseFloat(input.value);
                else if (type === 'array' || type === 'object') {
                    try { args[name] = JSON.parse(input.value); } catch (err) { throw new Error(name + ' is not valid JSON.'); }
                } else args[name] = input.value;
            });
            run.disabled = true;
            result.hidden = false;
            result.textContent = 'Running…';
            try {
                const response = await api('POST', '/tools/' + encodeURIComponent(tool.name) + '/run', {
                    arguments: args,
                    context: currentContext(),
                });
                result.textContent = JSON.stringify(response.result, null, 2);
            } catch (err) {
                result.textContent = 'Error: ' + err.message;
            } finally {
                run.disabled = false;
            }
        }, 'bolt');
        const actions = h('div', { class: 'pa-tool-form-actions' }, [
            run,
            h('button', { type: 'button', class: 'pa-btn', text: 'Example', onclick: function () {
                Object.keys(props).forEach(function (name) {
                    const input = form.querySelector('[data-param="' + name.replace(/"/g, '\\"') + '"]');
                    if (!input || input.value) return;
                    const spec = props[name] || {};
                    if (spec.enum && spec.enum.length) input.value = spec.enum[0];
                    else if (spec.type === 'boolean') input.checked = false;
                    else if (spec.type === 'integer' || spec.type === 'number') input.value = '1';
                    else if (spec.type === 'array') input.value = '[]';
                    else if (spec.type === 'object') input.value = '{}';
                    else if (/(project|job|file)_id$/.test(name)) {
                        const ctx = currentContext();
                        const entity = ctx && ctx.entity;
                        if (entity && entity.type && name.indexOf(entity.type) === 0) input.value = entity.id;
                    }
                });
            } }),
        ]);
        form.appendChild(actions);
        form.appendChild(result);
        host.appendChild(form);
    }


    function renderRunsPanel(host) {
        clear(host);
        host.appendChild(h('div', { class: 'pa-panel-head' }, [
            h('div', {}, [h('h2', { text: 'Runs' }),
                h('p', { class: 'pa-muted', text: 'Jobs Pandora proposed or that you submitted from this workspace. Output is read live from the job.' })]),
            button('', 'pa-icon-btn', function () { renderRunsPanel(host); }, 'refresh'),
        ]));
        const list = h('div', { class: 'pa-runs-list' });
        host.appendChild(list);
        list.appendChild(h('p', { class: 'pa-muted', text: 'Loading runs…' }));
        api('POST', '/tools/list_jobs/run', { arguments: { limit: 30 }, context: currentContext() })
            .then(function (response) {
                const jobs = (response.result && response.result.jobs) || [];
                clear(list);
                if (!jobs.length) {
                    list.appendChild(h('p', { class: 'pa-muted', text: 'No jobs yet. Ask Pandora to propose a model run.' }));
                    return;
                }
                jobs.forEach(function (job) {
                    const output = h('div', { class: 'pa-job-output', hidden: true });
                    const row = h('article', { class: 'pa-run-row' }, [
                        h('div', { class: 'pa-run-head' }, [
                            h('span', { class: 'pa-job-status is-' + jobStatusTone(job.status) }, [
                                h('span', { class: 'pa-tool-dot' }),
                                h('span', { text: String(job.status || '') }),
                            ]),
                            h('strong', { text: job.name || job.job_id }),
                        ]),
                        h('p', { class: 'pa-run-meta', text: [job.model, job.project_name, job.created_at].filter(Boolean).join(' · ') }),
                        h('div', { class: 'pa-run-actions' }, [
                            button('Show output', 'pa-btn pa-btn-sm', function () {
                                output.hidden = !output.hidden;
                                if (!output.hidden) showJobOutput(job.job_id, output);
                            }, 'file'),
                            button('Open job', 'pa-btn pa-btn-sm', function () {
                                handleAction({ type: 'open_job', job_id: job.job_id });
                            }, 'external'),
                        ]),
                        output,
                    ]);
                    list.appendChild(row);
                });
            })
            .catch(function (err) {
                clear(list);
                list.appendChild(h('p', { class: 'pa-error', text: err.message }));
            });
    }

    function renderModelsPanel(host) {
        clear(host);
        const head = h('div', { class: 'pa-panel-head' }, [
            h('div', {}, [h('h2', { text: 'Computational models' }),
                h('p', { class: 'pa-muted', text: 'Active models on this instance. The assistant validates inputs and proposes runs; you confirm them.' })]),
            button('', 'pa-icon-btn', function () { renderModelsPanel(host); }, 'refresh'),
        ]);
        host.appendChild(head);
        const filter = h('label', { class: 'pa-check' }, [
            h('input', { type: 'checkbox' }),
            h('span', { text: 'Show retired models' }),
        ]);
        host.appendChild(filter);
        const list = h('div', { class: 'pa-model-list' });
        host.appendChild(list);
        let models = [];
        let customModels = [];
        const renderCard = function (model, isCustom) {
            const ready = model.active;
            const detail = h('div', { class: 'pa-model-detail', hidden: true });
            const locLabel = model.runs_on && model.runs_on.label ? model.runs_on.label : '';
            const card = h('article', { class: 'pa-model-card' + (ready ? '' : ' is-retired') }, [
                h('div', { class: 'pa-model-head' }, [
                    h('strong', { text: model.short_name || model.name }),
                    h('span', { class: 'pa-badge ' + (ready ? '' : 'is-off'), text: ready ? (isCustom ? 'custom' : 'active') : (isCustom ? 'inactive' : 'retired') }),
                    locLabel ? h('span', { class: 'pa-badge', text: locLabel }) : null,
                ]),
                h('p', { class: 'pa-model-task', text: (isCustom ? (model.endpoint_mode || 'custom') : (model.task || '').replace(/_/g, ' ')) + (model.output_extension ? ' → ' + model.output_extension : '') }),
                h('p', { class: 'pa-tool-desc', text: model.description || '' }),
                h('div', { class: 'pa-model-kinds' }, (model.accepts_labels || []).map(function (label) {
                    return h('span', { class: 'pa-kind', text: label });
                })),
                h('div', { class: 'pa-model-actions' }, [
                    button('Ask Pandora', 'pa-btn pa-btn-sm', function () {
                        state.stageEls.input.value = isCustom
                            ? 'Inspect custom model ' + model.id + ' (' + (model.short_name || model.name) +
                                ') with get_custom_model, ask me for its required inputs, and propose a run.'
                            : 'I want to use ' + (model.short_name || model.name) +
                                '. Ask me for the project and the ' + ((model.accepts_labels || ['input'])[0] || 'input') +
                                ', read model_guide, validate it with check_model_run, and then start it with run_model.';
                        setTab('chat');
                        focusComposer();
                    }, 'spark'),
                    button('Schema', 'pa-btn pa-btn-sm', async function () {
                        detail.hidden = !detail.hidden;
                        if (!detail.hidden) {
                            detail.textContent = 'Loading…';
                            try {
                                const response = await api('POST', '/tools/model_input_schema/run', {
                                    arguments: { model_id: model.id }, context: currentContext(),
                                });
                                detail.textContent = JSON.stringify(response.result, null, 2);
                            } catch (err) { detail.textContent = err.message; }
                        }
                    }),
                    button(isCustom ? 'Custom Models' : 'Wizard', 'pa-btn pa-btn-sm', function () {
                        handleAction({ type: 'open_view', view: isCustom ? 'user-models' : 'submit-job' });
                    }),
                ]),
                detail,
            ]);
            if (!ready && model.replacement) {
                card.appendChild(h('p', { class: 'pa-muted', text: 'Replacement: ' + model.replacement }));
            }
            return card;
        };
        const isHostedModel = function (m) {
            if (!m) return false;
            if (m.is_library_managed || m.library_id || m.source === 'hosted') return true;
            const loc = m.runs_on;
            if (loc && (loc.label === 'FyreFly Cloud GPU' || loc.label === 'FyreFly Cloud CPU' || loc.kind === 'cloud' || loc.kind === 'local-container' || loc.kind === 'lan' || loc.kind === 'local-worker' || loc.kind === 'self-hosted')) {
                return true;
            }
            return /\(FyreFly Cloud (?:GPU|CPU)\)|\(self-hosted\)/i.test(String(m.name || m.short_name || ''));
        };
        const render = function () {
            clear(list);
            const showInactive = filter.querySelector('input').checked;
            const visibleCustomAll = customModels.filter(function (m) { return showInactive || m.active; });
            const hostedModels = visibleCustomAll.filter(isHostedModel);
            const trueCustom = visibleCustomAll.filter(function (m) { return !isHostedModel(m); });
            const visibleBuiltin = models.filter(function (m) { return showInactive || m.active; });
            const normalModels = visibleBuiltin.concat(hostedModels);
            if (!normalModels.length && !trueCustom.length) {
                list.appendChild(h('p', { class: 'pa-muted', text: 'No model matches.' }));
                return;
            }
            if (normalModels.length) {
                list.appendChild(h('h3', { class: 'pa-section-label', text: 'Models · ' + normalModels.length }));
                normalModels.forEach(function (m) { list.appendChild(renderCard(m, false)); });
            }
            if (trueCustom.length) {
                list.appendChild(h('h3', { class: 'pa-section-label', text: 'Custom Models · ' + trueCustom.length }));
                trueCustom.forEach(function (m) { list.appendChild(renderCard(m, true)); });
            }
        };
        filter.querySelector('input').addEventListener('change', render);
        list.appendChild(h('p', { class: 'pa-muted', text: 'Loading models…' }));
        api('GET', '/model-catalog').then(function (data) {
            models = data.models || [];
            customModels = data.custom_models || [];
            render();
        }).catch(function (err) { clear(list); list.appendChild(h('p', { class: 'pa-error', text: err.message })); });
    }

    function renderToolsPanel(host) {
        clear(host);
        if (!state.tools.length) {
            host.appendChild(h('p', { class: 'pa-muted', text: 'Loading tools…' }));
            loadTools().then(function () { renderToolsPanel(host); }).catch(function (err) { showError(err.message); });
            return;
        }
        const summary = state.toolSummary || {};
        const head = h('div', { class: 'pa-panel-head' }, [
            h('div', {}, [
                h('h2', { text: 'Tool catalog' }),
                h('p', { class: 'pa-muted', text: (summary.count || state.tools.length) + ' tools · ' + (summary.actions || 0) + ' actions · read-only' }),
            ]),
            button('', 'pa-icon-btn', function () {
                loadTools().then(function () { renderToolsPanel(host); });
            }, 'refresh'),
        ]);
        host.appendChild(head);
        const filters = h('div', { class: 'pa-filters' });
        const search = h('input', { type: 'search', placeholder: 'Filter tools…', class: 'pa-filter-input', 'aria-label': 'Filter tools' });
        const chips = h('div', { class: 'pa-chips' });
        let filter = 'all';
        const render = function () {
            const list = host.querySelector('.pa-tool-groups');
            if (!list) return;
            clear(list);
            const needle = search.value.toLowerCase().trim();
            const groups = {};
            state.tools.forEach(function (tool) {
                if (filter === 'actions' && !tool.action) return;
                if (filter === 'read' && (tool.action || tool.network)) return;
                if (filter === 'web' && !tool.network) return;
                if (filter === 'models' && tool.category !== 'Models') return;
                if (filter === 'bio' && tool.category !== 'Bio') return;
                if (filter === 'crispr' && tool.category !== 'CRISPR') return;
                if (filter === 'run' && tool.category !== 'Run') return;
                if (filter === '3d' && tool.category !== '3D') return;
                if (tool.network && tool.available === false) return;
                if (needle && (tool.name + ' ' + tool.description + ' ' + tool.category).toLowerCase().indexOf(needle) < 0) return;
                (groups[tool.category] = groups[tool.category] || []).push(tool);
            });
            Object.keys(groups).sort().forEach(function (category) {
                const group = h('section', { class: 'pa-tool-group' }, [
                    h('h3', { text: category + ' · ' + groups[category].length }),
                ]);
                groups[category].forEach(function (tool) {
                    const bodyHost = h('div', { class: 'pa-tool-body', hidden: true });
                    const card = h('article', { class: 'pa-tool' }, [
                        h('div', { class: 'pa-tool-title-row' }, [
                            h('span', { class: 'pa-tool-name', text: tool.name }),
                            tool.action ? h('span', { class: 'pa-badge', text: 'action' }) : null,
                            tool.network ? h('span', { class: 'pa-badge is-web', text: 'web' }) : null,
                            h('button', { type: 'button', class: 'pa-icon-btn', 'aria-label': 'Test ' + tool.name,
                                onclick: function () {
                                    bodyHost.hidden = !bodyHost.hidden;
                                    if (!bodyHost.hidden) renderToolTest(tool, bodyHost);
                                } }, [icon('chevron', 16)]),
                        ]),
                        h('p', { class: 'pa-tool-desc', text: tool.description }),
                        bodyHost,
                    ]);
                    group.appendChild(card);
                });
                list.appendChild(group);
            });
            if (!list.children.length) list.appendChild(h('p', { class: 'pa-muted', text: 'No tool matches this filter.' }));
        };
        [['all', 'All'], ['models', 'Models'], ['bio', 'Bio'], ['crispr', 'CRISPR'], ['3d', '3D'], ['run', 'Run'],
         ['read', 'Read'], ['actions', 'Actions'], ['web', 'Web']].forEach(function (item) {
            const chip = button(item[1], 'pa-chip' + (filter === item[0] ? ' is-active' : ''), function () {
                filter = item[0];
                chips.querySelectorAll('.pa-chip').forEach(function (node) { node.classList.remove('is-active'); });
                chip.classList.add('is-active');
                render();
            });
            chips.appendChild(chip);
        });
        search.addEventListener('input', render);
        filters.appendChild(search);
        filters.appendChild(chips);
        host.appendChild(filters);
        host.appendChild(h('div', { class: 'pa-tool-groups' }));
        render();
    }

    // ---------------------------------------------------------------------
    // context
    // ---------------------------------------------------------------------
    function contextLines(context) {
        const out = [];
        if (!context) return out;
        if (context.route) out.push(['View', context.route]);
        if (context.title) out.push(['Title', context.title]);
        if (context.entity) out.push(['Open', context.entity.type + (context.entity.id != null ? ' #' + context.entity.id : '') + (context.entity.label ? ' — ' + context.entity.label : '')]);
        if (context.selection && context.selection.length) {
            out.push(['Selected', context.selection.map(function (item) {
                return item.type + ' #' + item.id + (item.label ? ' — ' + item.label : '');
            }).join(', ')]);
        }
        if (context.settings) {
            Object.keys(context.settings).forEach(function (key) { out.push([key, String(context.settings[key])]); });
        }
        (context.facts || []).forEach(function (fact, index) { out.push(['Fact ' + (index + 1), fact]); });
        return out;
    }


    function renderViewerCard(host, context) {
        const viewer = context && context.viewer;
        const attached = !!(viewer && viewer.attached);
        host.appendChild(h('h3', { class: 'pa-section-title', text: 'Live 3D / sequence' }));
        const card = h('div', { class: 'pa-context-card pa-viewer-card' });
        if (!attached) {
            card.appendChild(h('p', { class: 'pa-muted', text: 'Open a structure in the 3D visualizer or a project. Pandora will attach the full structure and sequence automatically.' }));
        } else {
            const rows = [
                ['Structure', viewer.name || 'Live structure'],
                ['Format', (viewer.format || 'pdb').toUpperCase()],
                ['Size', (viewer.structure_chars || 0).toLocaleString() + ' chars'],
                ['Chains', (viewer.chains || []).map(function (chain) { return chain.chain + ' (' + chain.length + ')'; }).join(', ') || '—'],
                ['Selection', (viewer.selection || []).map(function (item) { return item.chain + item.resi + (item.resname ? ' ' + item.resname : ''); }).join(', ') || 'none'],
                ['Ligand', viewer.ligand || 'none'],
            ];
            if (viewer.job_id) rows.push(['Job', viewer.job_id]);
            rows.forEach(function (pair) {
                card.appendChild(h('div', { class: 'pa-context-row' }, [
                    h('span', { class: 'pa-context-key', text: pair[0] }),
                    h('span', { class: 'pa-context-value', text: String(pair[1]) }),
                ]));
            });
        }
        const attach = h('input', { type: 'checkbox', checked: window.PhonosAgentContext ? window.PhonosAgentContext.viewerAttached() : true });
        attach.addEventListener('change', function () {
            if (window.PhonosAgentContext) window.PhonosAgentContext.setViewerAttach(attach.checked);
            if (!attach.checked) {
                api('DELETE', '/viewer-context').catch(function () { /* ignore */ });
            } else if (window.PhonosAgentContext) {
                window.PhonosAgentContext.publishViewer();
            }
            state.context = currentContext();
            renderContextPanel(host);
        });
        card.appendChild(h('label', { class: 'pa-check' }, [attach, h('span', { text: 'Send full structure + sequence to Pandora' })]));
        host.appendChild(card);
        const actions = h('div', { class: 'pa-viewer-actions' }, [
            button('Refresh snapshot', 'pa-btn', function () {
                if (window.PhonosAgentContext) window.PhonosAgentContext.publishViewer();
                state.context = currentContext();
                renderContextPanel(host);
            }, 'refresh'),
            button('Ask about this structure', 'pa-btn', function () {
                if (state.stageEls.input) {
                    state.stageEls.input.value = 'Look at the structure currently open in the 3D viewer. Summarize its chains, ligands and any selected residues, and suggest what to check next.';
                    setTab('chat');
                    focusComposer();
                }
            }, 'spark'),
        ]);
        host.appendChild(actions);
    }

    function renderContextPanel(host) {
        clear(host);
        const ctx = state.context || currentContext();
        host.appendChild(h('div', { class: 'pa-panel-head' }, [
            h('div', {}, [h('h2', { text: 'Current context' }),
                h('p', { class: 'pa-muted', text: 'Sent with every message; the server sanitises it again.' })]),
            button('', 'pa-icon-btn', function () {
                state.context = currentContext();
                renderContextPanel(host);
            }, 'refresh'),
        ]));
        const card = h('div', { class: 'pa-context-card' });
        contextLines(ctx).forEach(function (pair) {
            card.appendChild(h('div', { class: 'pa-context-row' }, [
                h('span', { class: 'pa-context-key', text: pair[0] }),
                h('span', { class: 'pa-context-value', text: pair[1] }),
            ]));
        });
        if (!card.children.length) card.appendChild(h('p', { class: 'pa-muted', text: 'No page context reported yet.' }));
        host.appendChild(card);
        renderViewerCard(host, ctx);
        const suggestions = (ctx && ctx.suggestions) || [];
        if (suggestions.length) {
            host.appendChild(h('h3', { class: 'pa-section-title', text: 'Start here' }));
            const list = h('div', { class: 'pa-suggestions pa-suggestions-stack' });
            suggestions.forEach(function (item) {
                const node = button('', 'pa-suggestion', function () {
                    if (state.stageEls.input) {
                        state.stageEls.input.value = item.text;
                        setTab('chat');
                        focusComposer();
                    }
                });
                node.appendChild(h('strong', { text: item.title || 'Ask' }));
                node.appendChild(h('span', { text: item.text }));
                list.appendChild(node);
            });
            host.appendChild(list);
        }
        const raw = h('details', { class: 'pa-raw-context' }, [
            h('summary', { text: 'JSON sent to the server' }),
            h('pre', { text: JSON.stringify(ctx, null, 2) }),
        ]);
        host.appendChild(raw);
    }

    // ---------------------------------------------------------------------
    // stats (improved token telemetry: roles, cache hits, reasoning, per-chat)
    // ---------------------------------------------------------------------
    async function renderStatsPanel(host) {
        clear(host);
        const head = h('div', { class: 'pa-panel-head' }, [
            h('div', {}, [h('h2', { text: 'Token statistics' }),
                h('p', { class: 'pa-muted', text: 'Provider-reported tokens across orchestrator, subagents and backprop judge; nothing is estimated.' })]),
        ]);
        const scopeSel = h('select', { class: 'pa-select', 'aria-label': 'Scope' }, [
            h('option', { value: 'all', text: 'All chats' }),
        ]);
        if (state.chat && state.chat.id) {
            scopeSel.appendChild(h('option', { value: String(state.chat.id), text: 'Current chat: ' + (state.chat.title || '#' + state.chat.id) }));
        }
        const days = h('select', { class: 'pa-select', 'aria-label': 'Period' }, [
            h('option', { value: '7', text: '7 days' }),
            h('option', { value: '30', text: '30 days', selected: true }),
            h('option', { value: '90', text: '90 days' }),
            h('option', { value: '365', text: '1 year' }),
            h('option', { value: '0', text: 'All time' }),
        ]);
        head.appendChild(h('div', { class: 'pa-settings-actions' }, [scopeSel, days]));
        host.appendChild(head);
        const content = h('div', { class: 'pa-stats' });
        host.appendChild(content);
        const load = async function () {
            clear(content);
            content.appendChild(h('p', { class: 'pa-muted', text: 'Loading…' }));
            try {
                const qs = 'days=' + encodeURIComponent(days.value)
                    + (scopeSel.value !== 'all' ? '&chat_id=' + encodeURIComponent(scopeSel.value) : '');
                const data = await api('GET', '/stats?' + qs);
                clear(content);
                const totals = data.totals || {};
                const cards = h('div', { class: 'pa-stat-grid' });
                const hitLabel = totals.cache_hit_rate ? (' (' + totals.cache_hit_rate + '% hit)') : '';
                const avgLabel = totals.avg_tokens_per_round ? (' · ' + formatTokens(totals.avg_tokens_per_round) + '/round') : '';
                [
                    ['Total tokens', formatTokens(totals.total_tokens || 0), (totals.total_tokens || 0).toLocaleString() + ' total'],
                    ['Input / Output', formatTokens(totals.input_tokens || 0) + ' / ' + formatTokens(totals.output_tokens || 0),
                        (totals.input_tokens || 0).toLocaleString() + ' in · ' + (totals.output_tokens || 0).toLocaleString() + ' out'],
                    ['Cache read', formatTokens(totals.cache_read || 0) + hitLabel,
                        (totals.cache_read || 0).toLocaleString() + ' cached input tokens'],
                    ['Reasoning', formatTokens(totals.reasoning_tokens || 0),
                        (totals.reasoning_tokens || 0).toLocaleString() + ' thinking tokens'],
                    ['Rounds', String(totals.rounds || 0) + avgLabel, 'LLM calls across all roles'],
                    ['Reported cost', formatCost(totals.cost || 0), 'Provider-reported USD'],
                ].forEach(function (triple) {
                    cards.appendChild(h('div', { class: 'pa-stat-card', title: triple[2] }, [
                        h('span', { class: 'pa-stat-label', text: triple[0] }),
                        h('strong', { text: triple[1] }),
                    ]));
                });
                content.appendChild(cards);

                // Breakdown by role: Orchestrator vs Subagents vs Backprop Judge
                const byRole = data.by_role || {};
                const roleDefs = [
                    ['orchestrator', 'Main orchestrator'],
                    ['subagents', 'Subagents'],
                    ['judge', 'Backprop judge'],
                    ['helios', 'Helios visualizer'],
                ];
                const activeRoles = roleDefs.filter(function (p) { return (byRole[p[0]] && byRole[p[0]].total_tokens > 0); });
                if (activeRoles.length) {
                    content.appendChild(h('h3', { class: 'pa-section-title', text: 'By role' }));
                    const rTable = h('table', { class: 'pa-table' }, [
                        h('thead', {}, [h('tr', {}, [
                            h('th', { text: 'Role' }), h('th', { text: 'Rounds' }), h('th', { text: 'Input' }),
                            h('th', { text: 'Output' }), h('th', { text: 'Cached' }), h('th', { text: 'Reasoning' }),
                            h('th', { text: 'Total' }), h('th', { text: 'Cost' }),
                        ])]),
                    ]);
                    const rBody = h('tbody');
                    activeRoles.forEach(function (pair) {
                        const r = byRole[pair[0]] || {};
                        rBody.appendChild(h('tr', {}, [
                            h('td', { text: pair[1] }),
                            h('td', { text: String(r.rounds || 0) }),
                            h('td', { text: formatTokens(r.input_tokens || 0) }),
                            h('td', { text: formatTokens(r.output_tokens || 0) }),
                            h('td', { text: formatTokens(r.cache_read || 0) }),
                            h('td', { text: formatTokens(r.reasoning_tokens || 0) }),
                            h('td', { text: formatTokens(r.total_tokens || 0) }),
                            h('td', { text: formatCost(r.cost || 0) }),
                        ]));
                    });
                    rTable.appendChild(rBody);
                    content.appendChild(rTable);
                }

                // Breakdown by model
                const models = data.by_model || [];
                if (models.length) {
                    content.appendChild(h('h3', { class: 'pa-section-title', text: 'By model' }));
                    const table = h('table', { class: 'pa-table' }, [
                        h('thead', {}, [h('tr', {}, [
                            h('th', { text: 'Model' }), h('th', { text: 'Rounds' }), h('th', { text: 'Input' }),
                            h('th', { text: 'Output' }), h('th', { text: 'Cached' }), h('th', { text: 'Reasoning' }),
                            h('th', { text: 'Total' }), h('th', { text: 'Cost' }),
                        ])]),
                    ]);
                    const tbody = h('tbody');
                    models.forEach(function (row) {
                        tbody.appendChild(h('tr', {}, [
                            h('td', { text: formatModelDisplay(row.model) || 'unknown' }),
                            h('td', { text: String(row.rounds || 0) }),
                            h('td', { text: formatTokens(row.input_tokens || 0) }),
                            h('td', { text: formatTokens(row.output_tokens || 0) }),
                            h('td', { text: formatTokens(row.cache_read || 0) }),
                            h('td', { text: formatTokens(row.reasoning_tokens || 0) }),
                            h('td', { text: formatTokens(row.total_tokens || 0) }),
                            h('td', { text: formatCost(row.cost || 0) }),
                        ]));
                    });
                    table.appendChild(tbody);
                    content.appendChild(table);
                }

                // Daily chart
                const daysRows = data.by_day || [];
                if (daysRows.length) {
                    const max = Math.max.apply(null, daysRows.map(function (row) { return row.tokens || 0; }).concat([1]));
                    const chart = h('div', { class: 'pa-chart' });
                    daysRows.forEach(function (row) {
                        const title = row.day + ': ' + (row.tokens || 0).toLocaleString() + ' tokens'
                            + (row.cache_read ? ' (' + formatTokens(row.cache_read) + ' cached)' : '')
                            + (row.rounds ? ' · ' + row.rounds + ' rounds' : '')
                            + (row.cost ? ' · ' + formatCost(row.cost) : '');
                        const bar = h('div', { class: 'pa-chart-bar', title: title });
                        bar.style.height = Math.max(2, Math.round((row.tokens / max) * 100)) + '%';
                        chart.appendChild(bar);
                    });
                    content.appendChild(h('h3', { class: 'pa-section-title', text: 'Tokens per day' }));
                    content.appendChild(chart);
                }

                // Top chats
                const topChats = data.top_chats || [];
                if (scopeSel.value === 'all' && topChats.length) {
                    content.appendChild(h('h3', { class: 'pa-section-title', text: 'Top chats' }));
                    const cTable = h('table', { class: 'pa-table' }, [
                        h('thead', {}, [h('tr', {}, [
                            h('th', { text: 'Chat' }), h('th', { text: 'Rounds' }),
                            h('th', { text: 'Cached' }), h('th', { text: 'Tokens' }), h('th', { text: 'Cost' }),
                        ])]),
                    ]);
                    const cBody = h('tbody');
                    topChats.forEach(function (row) {
                        const openBtn = button(row.title || ('Chat #' + row.chat_id), 'pa-link-btn', function () {
                            setTab('chat');
                            openChat(row.chat_id);
                        });
                        cBody.appendChild(h('tr', {}, [
                            h('td', {}, [openBtn]),
                            h('td', { text: String(row.rounds || 0) }),
                            h('td', { text: formatTokens(row.cache_read || 0) }),
                            h('td', { text: formatTokens(row.tokens || 0) }),
                            h('td', { text: formatCost(row.cost || 0) }),
                        ]));
                    });
                    cTable.appendChild(cBody);
                    content.appendChild(cTable);
                }
            } catch (err) {
                clear(content);
                content.appendChild(h('p', { class: 'pa-error', text: err.message }));
            }
        };
        days.addEventListener('change', load);
        scopeSel.addEventListener('change', load);
        load();
    }

    // ---------------------------------------------------------------------
    // settings
    // ---------------------------------------------------------------------
    function field(label, input, hint) {
        const wrap = h('label', { class: 'pa-field' }, [h('span', { class: 'pa-field-label', text: label })]);
        wrap.appendChild(input);
        if (hint) wrap.appendChild(h('span', { class: 'pa-field-hint', text: hint }));
        return wrap;
    }

    function keySourceText(settings) {
        const src = settings.api_key_source;
        const hint = settings.api_key_hint ? ' (' + settings.api_key_hint + ')' : '';
        if (src === 'keyless') return 'Local endpoint: no key needed.';
        if (src === 'database') return 'Using the key stored on this endpoint' + hint + '.';
        if (src === 'vault') return 'Using the ' + (settings.key_provider_label || 'provider') + ' key from API keys' + hint + '.';
        if (src === 'environment') return 'Using a key from the server environment' + hint + '.';
        return settings.key_provider
            ? 'No key yet: add your ' + (settings.key_provider_label || settings.key_provider) + ' key under API keys below.'
            : 'No key yet: paste one under “Endpoint key” (or use a local, keyless server).';
    }

    function modelLabel(model) {
        const bits = [model.id];
        if (model.name && model.name !== model.id) bits.push('· ' + model.name);
        if (model.context) bits.push('· ' + Math.round(model.context / 1000) + 'k ctx');
        if (model.tools === false) bits.push('· no tools');
        return bits.join(' ');
    }

    function section(title, subtitle) {
        const node = h('section', { class: 'pa-settings-section' });
        node.appendChild(h('h3', { text: title }));
        if (subtitle) node.appendChild(h('p', { class: 'pa-muted', text: subtitle }));
        return node;
    }

    function renderHeliosSettingsSection(isAdmin) {
        const config = state.config || {};
        const settings = config.settings || {};
        const hRoute = (config.routes && config.routes.helios) || null;
        const hRouteLabel = hRoute
            ? (formatModelDisplay(hRoute.model || '', hRoute.profile, { aliasName: hRoute.alias_name }) || hRoute.label || 'Active')
            : 'Off';
        const node = section('Helios · Parallel Session Visualizer',
            'Runs in parallel alongside the orchestrator to turn session results, bio-model scores, and evidence pillars into a live, versioned Apple-HIG Session Canvas artifact.');
        node.classList.add('pa-hig-card', 'pa-helios-card');

        const routeRow = h('div', { class: 'pa-hig-status-banner' }, [
            h('span', { class: 'pa-helios-badge', text: '✦ Helios' }),
            h('span', { class: 'pa-hig-status-text', text: 'Active route: ' + hRouteLabel + (hRoute && hRoute.source ? ' (' + hRoute.source + ')' : '') }),
            h('span', { class: 'pa-hig-pill', text: (settings.helios_visualizer || 'auto').toUpperCase() }),
        ]);
        node.appendChild(routeRow);

        if (!isAdmin) {
            node.appendChild(h('p', {
                class: 'pa-muted',
                text: 'In Auto mode, Helios visualizes each session automatically unless Pandora already created a dedicated visual artifact (or you switch Helios off per chat in the composer). Click “✦ Visualize with Helios” in the Artifacts tab anytime to refresh.',
            }));
            return node;
        }

        const modeSel = h('select', { class: 'pa-select' });
        [
            ['auto', 'Auto – visualize in parallel unless the Orchestrator creates a visual artifact (recommended)'],
            ['always', 'Always – refresh the Helios Session Canvas on every substantive turn'],
            ['off', 'Off – only run when the user clicks “✦ Visualize with Helios”'],
        ].forEach(function (pair) { modeSel.appendChild(h('option', { value: pair[0], text: pair[1] })); });
        modeSel.value = settings.helios_visualizer || 'auto';

        const profSel = h('select', { class: 'pa-select' });
        profSel.appendChild(h('option', { value: '', text: 'Auto (auto-detect ★ Helios alias, else fast agent)' }));
        profSel.appendChild(h('option', { value: 'alias', text: '★ Custom model alias' }));
        (config.profiles || []).forEach(function (p) {
            profSel.appendChild(h('option', { value: p.id, text: (p.label || p.id) + (p.main ? ' (main)' : '') }));
        });
        profSel.value = settings.helios_profile || '';

        const modelInput = h('input', {
            type: 'text',
            value: settings.helios_model || '',
            spellcheck: 'false',
            placeholder: 'Empty: auto-detect ★ Helios alias · or alias:helios / model id',
        });
        const aliasChips = h('div', { class: 'pa-placeholder-chips' });
        enabledAliases().forEach(function (a) {
            const chip = h('button', {
                type: 'button',
                class: 'pa-ph-chip' + (modelInput.value === 'alias:' + a.id ? ' is-active' : ''),
                text: '★ ' + a.name,
                onclick: function () {
                    profSel.value = 'alias';
                    modelInput.value = 'alias:' + a.id;
                    aliasChips.querySelectorAll('.pa-ph-chip').forEach(function (c) { c.classList.toggle('is-active', c === chip); });
                },
            });
            aliasChips.appendChild(chip);
        });

        const status = h('div', { class: 'pa-settings-status', role: 'status' });
        const save = button('Save Helios settings', 'pa-btn pa-btn-primary', async function () {
            status.textContent = 'Saving…';
            try {
                const data = await api('PUT', '/settings', {
                    helios_visualizer: modeSel.value,
                    helios_profile: profSel.value,
                    helios_model: modelInput.value.trim(),
                });
                state.config.settings = data.settings;
                if (data.routes) state.config.routes = data.routes;
                renderHeliosPicker();
                status.textContent = 'Saved. Helios will use this route on the next turn.';
            } catch (err) { status.textContent = err.message; }
        }, 'check');

        const form = h('div', { class: 'pa-settings-form' }, [
            field('Visualization mode', modeSel, 'Respects Orchestrator yield: in Auto mode, if the Orchestrator builds its own HTML/SVG/Mermaid/3D artifact or calls helios_control, Helios defers cleanly.'),
            h('div', { class: 'pa-field-row' }, [
                field('Helios endpoint profile', profSel),
                field('Helios model or alias', modelInput),
            ]),
            aliasChips.children.length ? h('div', { class: 'pa-field' }, [
                h('span', { class: 'pa-field-label', text: 'Quick-pick alias' }),
                aliasChips,
            ]) : null,
            h('div', { class: 'pa-settings-actions' }, [save]),
            status,
        ]);
        node.appendChild(form);
        return node;
    }

    function renderSettingsPanel(host) {
        clear(host);
        const config = state.config;
        if (!config) {
            host.appendChild(h('p', { class: 'pa-muted', text: 'Loading settings…' }));
            loadConfig().then(function () { renderSettingsPanel(host); }).catch(function (err) { showError(err.message); });
            return;
        }
        const settings = config.settings || {};
        const isAdmin = !!(config.user && config.user.is_admin);
        const shell = h('div', { class: 'pa-settings-shell pa-hig-settings' });
        shell.appendChild(h('div', { class: 'pa-panel-head pa-hig-panel-head' }, [
            h('div', {}, [
                h('h2', { text: 'Pandora Settings' }),
                h('p', {
                    class: 'pa-muted',
                    text: isAdmin
                        ? 'Configure models, agent routing, the Pandora harness, Helios visualization, and runtimes.'
                        : 'Personalize your Pandora workspace and Helios session visualizer.',
                }),
            ]),
            isAdmin ? button('Guided setup', 'pa-btn', function () { openSetup('model'); }, 'check') : null,
        ]));

        // Non-admin users only see their own workspace preferences (never admin-only provider/key/harness forms).
        if (!isAdmin) {
            shell.appendChild(renderInterfaceSection());
            shell.appendChild(renderHeliosSettingsSection(false));
            const orch = (config.routes && config.routes.orchestrator) || null;
            const modelName = orch
                ? (formatModelDisplay(orch.model || '', orch.profile, { aliasName: orch.alias_name }) || 'Managed by administrator')
                : 'Managed by administrator';
            const infoCard = section('Workspace Status', 'Model endpoints, API keys, and the agent harness are managed by your Phonos administrator.');
            infoCard.classList.add('pa-hig-card');
            infoCard.appendChild(h('div', { class: 'pa-hig-kv-list' }, [
                h('div', { class: 'pa-hig-kv-row' }, [h('span', { text: 'Default model' }), h('strong', { text: modelName })]),
                h('div', { class: 'pa-hig-kv-row' }, [h('span', { text: 'Helios visualizer' }), h('strong', { text: (settings.helios_visualizer || 'auto').toUpperCase() })]),
                h('div', { class: 'pa-hig-kv-row' }, [h('span', { text: 'Interface level' }), h('strong', { text: (UI_LABELS[state.ui.level] && UI_LABELS[state.ui.level][0]) || state.ui.level })]),
            ]));
            shell.appendChild(infoCard);
            host.appendChild(shell);
            return;
        }

        if (settings.env_locked) {
            shell.appendChild(h('div', { class: 'pa-notice', text: 'PHONOS_AGENT_BASE_URL / PHONOS_AGENT_API_KEY is set in the server environment; those values win over this form.' }));
        }

        // Apple System Settings segmented category navigation for administrators
        const cats = [
            { id: 'harness', label: 'Harness & Loop' },
            { id: 'helios', label: '✦ Helios & Artifacts' },
            { id: 'models', label: 'Models & Routing' },
            { id: 'general', label: 'General & UI' },
            { id: 'keys', label: 'Keys & Connections' },
        ];
        const activeCat = cats.some(function (c) { return c.id === state.settingsCat; }) ? state.settingsCat : 'harness';
        state.settingsCat = activeCat;
        const segBar = h('div', { class: 'pa-hig-segbar', role: 'tablist', 'aria-label': 'Settings categories' });
        const bodyHost = h('div', { class: 'pa-hig-settings-body' });

        const drawCat = function (catId) {
            state.settingsCat = catId;
            segBar.querySelectorAll('.pa-hig-seg-btn').forEach(function (b) {
                const on = b.dataset.cat === catId;
                b.classList.toggle('is-active', on);
                b.setAttribute('aria-selected', on ? 'true' : 'false');
            });
            clear(bodyHost);
            if (catId === 'harness') {
                bodyHost.appendChild(renderHarnessSection());
                bodyHost.appendChild(renderCoworkSettings());
            } else if (catId === 'helios') {
                bodyHost.appendChild(renderHeliosSettingsSection(true));
            } else if (catId === 'models') {
                bodyHost.appendChild(renderRouteCheckSection());
                bodyHost.appendChild(renderProviderSection(host));
                bodyHost.appendChild(renderProfilesSection());
                bodyHost.appendChild(renderTiersSection());
                bodyHost.appendChild(renderModelAliasesSection());
                bodyHost.appendChild(renderUserModelsSection());
            } else if (catId === 'general') {
                bodyHost.appendChild(renderInterfaceSection());
                bodyHost.appendChild(renderEnableCard());
            } else if (catId === 'keys') {
                bodyHost.appendChild(renderKeysSection(host));
                bodyHost.appendChild(renderDatabaseKeysSection());
                bodyHost.appendChild(renderConnectionsSection());
            }
        };

        cats.forEach(function (cat) {
            const btn = h('button', {
                type: 'button',
                role: 'tab',
                class: 'pa-hig-seg-btn' + (cat.id === activeCat ? ' is-active' : ''),
                text: cat.label,
                onclick: function () { drawCat(cat.id); },
            });
            btn.dataset.cat = cat.id;
            segBar.appendChild(btn);
        });
        shell.appendChild(segBar);
        shell.appendChild(bodyHost);
        drawCat(activeCat);
        host.appendChild(shell);
    }

    // -- interface ----------------------------------------------------------
    function renderInterfaceSection() {
        const node = section('Interface', 'How much Pandora shows. Simple keeps only the chat; you can always switch, and each part can be turned on or off on its own.');
        const cards = h('div', { class: 'pa-level-cards', role: 'radiogroup', 'aria-label': 'Interface level' });
        UI_LEVELS.forEach(function (level) {
            const active = state.ui.level === level;
            cards.appendChild(h('button', { type: 'button', role: 'radio', 'aria-checked': active ? 'true' : 'false',
                class: 'pa-level-card' + (active ? ' is-active' : ''),
                onclick: function () { if (state.ui.level !== level) saveUi({ level: level }); } }, [
                h('strong', { text: UI_LABELS[level][0] }),
                h('span', { text: UI_LABELS[level][1] }),
            ]));
        });
        node.appendChild(cards);
        const details = h('details', { class: 'pa-ui-switches' });
        const overrides = state.ui.overrides || {};
        const changed = Object.keys(overrides).length;
        details.appendChild(h('summary', { text: 'Customize' + (changed ? ' (' + changed + ' changed)' : '') }));
        if (changed) details.open = true;
        const labels = (state.uiCatalog && state.uiCatalog.options) || {};
        Object.keys(UI_DEFAULTS).forEach(function (key) {
            const label = (labels[key] && labels[key].label) || key.replace(/_/g, ' ');
            const value = ui(key);
            let control;
            if (key === 'tool_detail') {
                control = h('select', { class: 'pa-select pa-select-sm', 'aria-label': label });
                [['summary', 'One line'], ['chips', 'One line with tool names'], ['table', 'Full table']].forEach(function (pair) {
                    control.appendChild(h('option', { value: pair[0], text: pair[1] }));
                });
                control.value = value;
                control.addEventListener('change', function () { const o = {}; o[key] = control.value; saveUi({ overrides: o }); });
            } else {
                control = h('input', { type: 'checkbox', 'aria-label': label });
                control.checked = !!value;
                control.addEventListener('change', function () { const o = {}; o[key] = control.checked; saveUi({ overrides: o }); });
            }
            const isOverride = Object.prototype.hasOwnProperty.call(overrides, key);
            details.appendChild(h('label', { class: 'pa-ui-switch' + (isOverride ? ' is-changed' : '') }, [
                h('span', { text: label }), control,
            ]));
        });
        if (changed) {
            details.appendChild(button('Back to the ' + UI_LABELS[state.ui.level][0] + ' defaults', 'pa-link-btn', function () {
                saveUi({ level: state.ui.level });
            }, 'undo'));
        }
        node.appendChild(details);
        return node;
    }

    // -- provider & model --------------------------------------------------
    function renderProviderSection(host) {
        const config = state.config || {};
        const settings = config.settings || {};
        const isAdmin = !!(config.user && config.user.is_admin);
        const node = section('Provider & model', 'The main endpoint every chat uses unless it picks another endpoint profile.');
        const form = h('form', { class: 'pa-settings-form' });
        form.addEventListener('submit', function (event) { event.preventDefault(); });
        let providerLabel = settings.provider_label || '';

        const presets = h('select', { class: 'pa-select', disabled: !isAdmin });
        presets.appendChild(h('option', { value: '', text: 'Custom endpoint' }));
        (config.presets || []).forEach(function (preset) {
            presets.appendChild(h('option', { value: preset.id, text: preset.label }));
        });
        const match = (config.presets || []).find(function (preset) { return preset.base_url && preset.base_url === settings.base_url; });
        presets.value = match ? match.id : '';
        const baseUrl = h('input', { type: 'url', value: settings.base_url || '', disabled: !isAdmin, placeholder: 'https://…/v1' });
        const modelsUrl = h('input', { type: 'url', value: settings.models_url || '', disabled: !isAdmin, placeholder: 'default: <base URL>/models' });
        const keyStatus = h('p', { class: 'pa-key-status' + (settings.api_key_set ? '' : ' is-warn'), text: keySourceText(settings) });
        const endpointKey = h('input', { type: 'password', autocomplete: 'off', disabled: !isAdmin,
            placeholder: settings.main_key_stored ? 'A key is stored on this endpoint – leave empty to keep it' : 'Optional – overrides the provider key from API keys' });

        // model chooser: search box + list + custom id
        let chosen = state.pendingModelSetting || settings.model || '';
        let showAll = false;
        const modelSearch = h('input', { type: 'search', class: 'pa-model-search', placeholder: 'Search models…', disabled: !isAdmin });
        const modelSelect = h('select', { class: 'pa-select pa-model-select', size: '7', disabled: !isAdmin, 'aria-label': 'Model' });
        const modelCustom = h('input', { type: 'text', placeholder: 'or type a model id', value: chosen, disabled: !isAdmin });
        const modelMeta = h('div', { class: 'pa-muted pa-model-meta' });
        const allToggle = h('input', { type: 'checkbox', disabled: !isAdmin });
        const fillModels = function () {
            clear(modelSelect);
            const term = modelSearch.value.trim().toLowerCase();
            const list = (state.settingsModels || []).filter(function (m) {
                return !term || m.id.toLowerCase().indexOf(term) >= 0 || String(m.name || '').toLowerCase().indexOf(term) >= 0;
            });
            modelSelect.hidden = !list.length;
            list.slice(0, 500).forEach(function (m) { modelSelect.appendChild(h('option', { value: m.id, text: modelLabel(m) })); });
            if (chosen && list.some(function (m) { return m.id === chosen; })) modelSelect.value = chosen;
            const info = state.settingsModelsInfo || {};
            if (state.settingsModelsError) modelMeta.textContent = state.settingsModelsError;
            else if (!(state.settingsModels || []).length) modelMeta.textContent = 'No models loaded yet. Save the endpoint and its key, then press “Load models”.';
            else modelMeta.textContent = (state.settingsModels || []).length + ' models' + (info.hidden ? ' (' + info.hidden + ' non-chat hidden)' : '') + (term ? ' · ' + list.length + ' match' : '') + (chosen ? ' · selected: ' + chosen : '');
        };
        const loadSettingsModels = async function (refresh) {
            modelMeta.textContent = 'Loading models…';
            state.settingsModelsError = '';
            try {
                const params = new URLSearchParams();
                if (refresh) params.set('refresh', '1');
                if (showAll) params.set('all', '1');
                const data = await api('GET', '/models' + (params.toString() ? '?' + params : ''));
                state.settingsModels = data.models || [];
                state.settingsModelsInfo = data;
            } catch (err) {
                state.settingsModels = [];
                state.settingsModelsError = err.message;
            }
            fillModels();
        };
        modelSearch.addEventListener('input', fillModels);
        modelSelect.addEventListener('change', function () { chosen = modelSelect.value; modelCustom.value = chosen; fillModels(); });
        modelCustom.addEventListener('input', function () { chosen = modelCustom.value.trim(); });
        allToggle.addEventListener('change', function () { showAll = allToggle.checked; loadSettingsModels(true); });

        presets.addEventListener('change', function () {
            const preset = (config.presets || []).find(function (item) { return item.id === presets.value; });
            if (!preset) return;
            baseUrl.value = preset.base_url || '';
            modelsUrl.value = preset.models_url || '';
            lastBase = baseUrl.value.replace(/\/+$/, '');
            providerLabel = preset.label || providerLabel;
            chosen = preset.model || '';
            modelCustom.value = chosen;
            state.settingsModels = [];
            state.settingsModelsError = '';
            const keyRow = (config.keys || []).find(function (k) { return k.id === preset.id; });
            keyStatus.className = 'pa-key-status' + (preset.keyless || (keyRow && keyRow.set) ? '' : ' is-warn');
            keyStatus.textContent = preset.keyless ? 'Local endpoint: no key needed. Save, then load models.'
                : (keyRow && keyRow.set ? 'A ' + preset.label + ' key is available (' + keyRow.source + '). Save, then load models.'
                    : 'Add your ' + preset.label + ' key under API keys below, then save.');
            modelMeta.textContent = 'Press Save to switch to ' + preset.label + ', then Load models.';
            clear(modelSelect);
            modelSelect.hidden = true;
        });

        // Editing the URL by hand: follow it with the provider label and a derived models URL.
        let lastBase = baseUrl.value.trim().replace(/\/+$/, '');
        baseUrl.addEventListener('input', function () {
            const base = baseUrl.value.trim().replace(/\/+$/, '');
            const preset = (config.presets || []).find(function (item) { return item.base_url === base; });
            presets.value = preset ? preset.id : '';
            if (preset) providerLabel = preset.label;
            else {
                try { providerLabel = 'Custom (' + new URL(base).host + ')'; } catch (err) { providerLabel = 'Custom endpoint'; }
            }
            const derived = !modelsUrl.value.trim() || modelsUrl.value.trim().replace(/\/+$/, '') === lastBase + '/models'
                || (config.presets || []).some(function (item) { return item.models_url === modelsUrl.value.trim(); });
            if (derived) modelsUrl.value = preset ? preset.models_url : '';
            lastBase = base;
        });
        form.appendChild(field('Provider', presets));
        form.appendChild(field('Base URL', baseUrl, 'Any OpenAI-compatible /v1 endpoint (local Ollama, LM Studio, vLLM, or a cloud API). api.anthropic.com uses the native Messages API automatically.'));
        const advanced = h('details', { class: 'pa-advanced' }, [h('summary', { text: 'Advanced: models URL and endpoint key' })]);
        advanced.appendChild(field('Models URL', modelsUrl));
        advanced.appendChild(field('Endpoint key', endpointKey, 'Only needed for custom endpoints or to override the provider key.'));
        form.appendChild(advanced);
        form.appendChild(keyStatus);
        const modelField = h('div', { class: 'pa-field' }, [
            h('span', { class: 'pa-field-label', text: 'Model' }),
            h('div', { class: 'pa-model-tools' }, [modelSearch,
                button('Load models', 'pa-btn pa-btn-sm', function () { loadSettingsModels(true); }, 'refresh'),
                h('label', { class: 'pa-check pa-check-sm' }, [allToggle, h('span', { text: 'Show non-chat' })])]),
            modelSelect, modelCustom, modelMeta,
        ]);
        form.appendChild(modelField);

        const status = h('div', { class: 'pa-settings-status', role: 'status' });
        const save = button('Save', 'pa-btn pa-btn-primary', async function () {
            const payload = { provider_label: providerLabel, base_url: baseUrl.value.trim(), models_url: modelsUrl.value.trim(), model: (modelCustom.value || chosen).trim() };
            if (endpointKey.value.trim()) payload.api_key = endpointKey.value.trim();
            status.textContent = 'Saving…';
            try {
                const data = await api('PUT', '/settings', payload);
                state.config.settings = data.settings;
                endpointKey.value = '';
                state.pendingModelSetting = '';
                state.profileModelCache = {};
                const moved = data.settings && data.settings.main_switch;
                await loadConfig();
                await loadModels(true);
                renderModelPicker();
                renderSettingsPanel(host);
                if (moved && moved.moved && moved.moved.length) {
                    window.alert('The main endpoint changed provider. These settings named models of the previous provider, so they now use the endpoint profile “'
                        + moved.profile + '”' + (moved.created ? ' (created from the previous main endpoint)' : '') + ':\n\n• '
                        + moved.moved.join('\n• ') + '\n\nPick new models in Models & Routing if you want them on the new provider.');
                }
            } catch (err) { status.textContent = err.message; }
        }, 'check');
        const test = button('Test connection', 'pa-btn', async function () {
            status.textContent = 'Testing…';
            try {
                const data = await api('POST', '/provider/test', {});
                let text = 'Connected · ' + (data.kind === 'anthropic' ? 'Anthropic Messages API' : 'OpenAI-compatible') + ' · ' + data.models + ' models · key: ' + data.key_source;
                if (data.model_listed === false) text += ' · warning: the selected model “' + data.model + '” is not in the list';
                status.textContent = text;
            } catch (err) { status.textContent = err.message; }
        }, 'check');
        const clearKey = settings.main_key_stored ? button('Remove endpoint key', 'pa-btn pa-btn-danger', async function () {
            if (!window.confirm('Remove the key stored on the main endpoint? A provider key from API keys (if any) is used instead.')) return;
            try { await api('PUT', '/settings', { clear_api_key: true }); await loadConfig(); renderSettingsPanel(host); } catch (err) { status.textContent = err.message; }
        }, 'trash') : null;
        save.disabled = !isAdmin;
        test.disabled = !isAdmin;
        form.appendChild(h('div', { class: 'pa-settings-actions' }, [save, test, clearKey]));
        form.appendChild(status);
        node.appendChild(form);
        if (isAdmin) {
            if (state.settingsModels && state.settingsModels.length) fillModels();
            else if (settings.api_key_set) loadSettingsModels(false);
            else fillModels();
        } else {
            const prov = settings.provider_label || settings.base_url || '';
            const curMod = formatModelDisplay(defaultModelFor('default') || settings.model || '', 'default') || 'no model';
            node.appendChild(h('p', { class: 'pa-muted', text: 'Current: ' + (prov ? prov + ' · ' : '') + curMod }));
        }
        return node;
    }

    // -- API keys ------------------------------------------------------------
    function renderKeysSection(host) {
        const config = state.config || {};
        const node = section('API keys', 'One key per cloud provider. Every endpoint on that provider (main endpoint, profiles, subagents) uses it unless the endpoint has its own key. Server environment variables are used when no key is stored here.');
        const list = h('div', { class: 'pa-key-list' });
        (config.keys || []).forEach(function (row) {
            const input = h('input', { type: 'password', autocomplete: 'off', placeholder: row.stored ? 'Stored (' + row.stored_hint + ') – paste to replace' : 'Paste ' + row.label + ' API key' });
            const status = h('span', { class: 'pa-muted pa-key-msg', role: 'status' });
            const badge = h('span', { class: 'pa-badge' + (row.set ? ' is-ok' : ' is-warn'),
                text: row.stored ? 'stored ' + row.stored_hint : (row.env ? 'env ' + row.env_var : 'not set') });
            const active = (config.settings || {}).key_provider === row.id;
            const save = button('Save', 'pa-btn pa-btn-sm pa-key-save', async function () {
                if (!input.value.trim()) { status.textContent = 'Paste a key first.'; return; }
                status.textContent = 'Saving…';
                try {
                    const data = await api('PUT', '/keys/' + encodeURIComponent(row.id), { api_key: input.value.trim() });
                    state.config.keys = data.keys;
                    state.config.settings = data.settings;
                    input.value = '';
                    if (active) { state.settingsModels = []; loadModels(true); }
                    renderSettingsPanel(host);
                } catch (err) { status.textContent = err.message; }
            }, 'check');
            const test = button('Test', 'pa-btn pa-btn-sm', async function () {
                status.textContent = 'Testing…';
                try {
                    const data = await api('POST', '/keys/' + encodeURIComponent(row.id) + '/test', input.value.trim() ? { api_key: input.value.trim() } : {});
                    status.textContent = 'OK · ' + data.models + ' models' + (data.sample && data.sample.length ? ' (e.g. ' + data.sample.slice(0, 3).join(', ') + ')' : '');
                } catch (err) { status.textContent = err.message; }
            });
            const remove = row.stored ? button('', 'pa-icon-btn is-danger', async function () {
                if (!window.confirm('Remove the stored ' + row.label + ' key?')) return;
                try {
                    const data = await api('DELETE', '/keys/' + encodeURIComponent(row.id));
                    state.config.keys = data.keys;
                    state.config.settings = data.settings;
                    renderSettingsPanel(host);
                } catch (err) { status.textContent = err.message; }
            }, 'trash') : null;
            if (remove) remove.setAttribute('aria-label', 'Remove ' + row.label + ' key');
            input.addEventListener('keydown', function (event) { if (event.key === 'Enter') { event.preventDefault(); save.click(); } });
            // A key no endpoint uses cannot be picked anywhere: offer to connect it as an endpoint.
            const usedBy = row.endpoints || [];
            const connect = (row.set && !usedBy.length) ? button('Add as endpoint', 'pa-btn pa-btn-sm pa-btn-primary', async function () {
                status.textContent = 'Connecting…';
                try {
                    const data = await api('POST', '/keys/' + encodeURIComponent(row.id) + '/endpoint', {});
                    state.config.keys = data.keys;
                    state.config.profiles = data.profiles;
                    state.profileModelCache = {};
                    renderSettingsPanel(host);
                } catch (err) { status.textContent = err.message; }
            }, 'plus') : null;
            if (connect) connect.title = 'Create an endpoint profile for ' + row.label + ' that uses this key, so its models can be picked for chats, agents, tiers and fallbacks';
            const usedText = usedBy.length ? 'Endpoint: ' + usedBy.map(function (pid) {
                const p = profileById(pid);
                return pid === 'default' ? 'main' : ((p && p.label) || pid);
            }).join(', ') : (row.set ? 'Key stored, no endpoint uses it yet' : '');
            list.appendChild(h('div', { class: 'pa-key-row' + (active ? ' is-active' : '') }, [
                h('div', { class: 'pa-key-name' }, [
                    h('strong', { text: row.label }),
                    h('div', { class: 'pa-key-badges' }, [active ? h('span', { class: 'pa-badge', text: 'Main endpoint' }) : null, badge]),
                    usedText ? h('span', { class: 'pa-muted pa-key-used', text: usedText }) : null,
                ]),
                h('div', { class: 'pa-key-input' }, [input, save, test, remove, connect]),
                status,
            ]));
        });
        node.appendChild(list);
        return node;
    }

    // -- scientific databases ------------------------------------------------
    function renderDatabaseKeysSection() {
        const node = section('Scientific databases', 'Pandora searches these without setup. A key raises what each one allows, and a few answer only with one. Keys are free unless the provider says otherwise and serve every user on this server.');
        const list = h('div', { class: 'pa-key-list pa-dbkey-list' }, [h('p', { class: 'pa-muted pa-dbkey-loading', text: 'Loading…' })]);
        node.appendChild(list);
        api('GET', '/db-keys').then(function (data) { fillDatabaseKeys(list, data.services); })
            .catch(function (err) { clear(list); list.appendChild(h('p', { class: 'pa-muted pa-dbkey-loading', text: err.message })); });
        return node;
    }

    const DB_KEY_COLORS = { ncbi: '#0ea5e9', openalex: '#f97316', semantic_scholar: '#3b82f6', core: '#f59e0b',
        contact: '#94a3b8', openfda: '#10b981', biogrid: '#a855f7', omim: '#ec4899' };

    function databaseIcon(id) {
        const color = DB_KEY_COLORS[id] || '#64748b';
        return h('span', { class: 'pa-dbkey-icon', 'aria-hidden': 'true', style: { color: color, background: color + '22' } },
            [icon(DB_KEY_COLORS[id] ? 'db_' + id : 'db', 18)]);
    }

    function fillDatabaseKeys(list, services) {
        clear(list);
        (services || []).forEach(function (row) {
            const email = row.kind === 'email';
            const noun = email ? 'address' : 'key';
            const input = h('input', { type: email ? 'email' : 'password', autocomplete: 'off', 'aria-label': row.label + (email ? '' : ' key'),
                placeholder: row.stored ? 'Stored (' + row.stored_hint + ') – ' + (email ? 'type' : 'paste') + ' to replace' : (email ? 'name@institute.org' : 'Paste key') });
            const status = h('span', { class: 'pa-muted pa-key-msg', role: 'status' });
            const badge = h('span', { class: 'pa-badge' + (row.set ? ' is-ok' : (row.required ? ' is-warn' : '')),
                text: row.stored ? 'stored ' + row.stored_hint : (row.env ? 'env ' + row.env_var : (row.required ? 'needs a key' : 'works without')) });
            const save = button('Save', 'pa-btn pa-btn-sm pa-key-save', async function () {
                if (!input.value.trim()) { status.textContent = email ? 'Enter an address first.' : 'Paste a key first.'; return; }
                status.textContent = 'Saving…';
                try {
                    fillDatabaseKeys(list, (await api('PUT', '/db-keys/' + encodeURIComponent(row.id), { key: input.value.trim() })).services);
                } catch (err) { status.textContent = err.message; }
            }, 'check');
            const test = button('Test', 'pa-btn pa-btn-sm', async function () {
                status.textContent = 'Testing…';
                try {
                    const data = await api('POST', '/db-keys/' + encodeURIComponent(row.id) + '/test', input.value.trim() ? { key: input.value.trim() } : {});
                    status.textContent = 'Accepted. Gives you ' + data.gives + '.';
                } catch (err) { status.textContent = err.message; }
            });
            const remove = row.stored ? button('', 'pa-icon-btn is-danger', async function () {
                if (!window.confirm('Remove the stored ' + noun + ' for ' + row.label + '?')) return;
                try {
                    fillDatabaseKeys(list, (await api('DELETE', '/db-keys/' + encodeURIComponent(row.id))).services);
                } catch (err) { status.textContent = err.message; }
            }, 'trash') : null;
            if (remove) remove.setAttribute('aria-label', 'Remove ' + noun + ' for ' + row.label);
            input.addEventListener('keydown', function (event) { if (event.key === 'Enter') { event.preventDefault(); save.click(); } });
            list.appendChild(h('div', { class: 'pa-key-row', dataset: { service: row.id } }, [
                h('div', { class: 'pa-key-name pa-dbkey-name' }, [databaseIcon(row.id),
                    h('div', { class: 'pa-dbkey-title' }, [h('strong', { text: row.label }), h('div', { class: 'pa-key-badges' }, [badge])])]),
                h('div', { class: 'pa-key-input' }, [input, save, test, remove]),
                h('p', { class: 'pa-muted pa-dbkey-about' }, [
                    row.about + ' Without: ' + row.without + '. With: ' + row.with_key + '. ',
                    h('a', { href: row.signup, target: '_blank', rel: 'noopener noreferrer', text: email ? 'About this' : 'Get a key' }),
                ]),
                status,
            ]));
        });
    }

    // -- harness & tool calling (Apple HIG grouped inspector & editor) -------
    function renderHarnessSection() {
        const config = state.config || {};
        const settings = config.settings || {};
        const isAdmin = !!(config.user && config.user.is_admin);
        const node = section('Harness & Tool Calling', 'Control the Pandora reasoning loop, tool-calling protocol, execution runtimes, and system instruction.');
        node.classList.add('pa-hig-card', 'pa-harness-hig');

        const appleSwitchRow = function (checkbox, titleText, subText) {
            checkbox.classList.add('pa-apple-switch');
            return h('label', { class: 'pa-hig-switch-row' }, [
                h('span', { class: 'pa-hig-switch-copy' }, [
                    h('strong', { text: titleText }),
                    subText ? h('span', { class: 'pa-muted', text: subText }) : null,
                ]),
                checkbox,
            ]);
        };

        // Live Apple HIG KPI metrics strip
        const kpiStrip = h('div', { class: 'pa-hig-kpi-strip' }, [
            h('div', { class: 'pa-hig-kpi' }, [
                h('span', { class: 'pa-hig-kpi-label', text: 'Tool Protocol' }),
                h('strong', { class: 'pa-hig-kpi-val', text: (settings.tool_mode || 'auto').toUpperCase() }),
            ]),
            h('div', { class: 'pa-hig-kpi' }, [
                h('span', { class: 'pa-hig-kpi-label', text: 'Max Steps' }),
                h('strong', { class: 'pa-hig-kpi-val', text: String(settings.max_steps || 10) }),
            ]),
            h('div', { class: 'pa-hig-kpi' }, [
                h('span', { class: 'pa-hig-kpi-label', text: 'Output Limit' }),
                h('strong', { class: 'pa-hig-kpi-val', text: Number(settings.max_tokens || 8192).toLocaleString() }),
            ]),
            h('div', { class: 'pa-hig-kpi' }, [
                h('span', { class: 'pa-hig-kpi-label', text: 'Tool Loading' }),
                h('strong', { class: 'pa-hig-kpi-val', text: (settings.tool_loading || 'deferred') === 'deferred' ? 'Deferred Packs' : 'All Loaded' }),
            ]),
            h('div', { class: 'pa-hig-kpi' }, [
                h('span', { class: 'pa-hig-kpi-label', text: 'Helios Canvas' }),
                h('strong', { class: 'pa-hig-kpi-val is-accent', text: '✦ ' + (settings.helios_visualizer || 'auto').toUpperCase() }),
            ]),
        ]);
        node.appendChild(kpiStrip);

        const toolMode = h('select', { class: 'pa-select', disabled: !isAdmin });
        [['auto', 'Auto – native tool calls, text protocol if the model has none'], ['native', 'Native function calling only'], ['text', 'Text protocol (for models without tool support)']]
            .forEach(function (pair) { toolMode.appendChild(h('option', { value: pair[0], text: pair[1] })); });
        toolMode.value = settings.tool_mode || 'auto';
        const maxSteps = h('input', { type: 'number', min: '1', max: '200', value: settings.max_steps || '10', disabled: !isAdmin });
        const maxTokens = h('input', { type: 'number', min: '256', max: '128000', step: '256', value: settings.max_tokens || '8192', disabled: !isAdmin });
        const temperature = h('input', { type: 'number', min: '0', max: '2', step: '0.1', value: settings.temperature || '0.2', disabled: !isAdmin });
        const timeout = h('input', { type: 'number', min: '15', max: '3600', value: settings.timeout_s || '180', disabled: !isAdmin });
        const history = h('input', { type: 'number', min: '4', max: '120', value: settings.history_messages || '40', disabled: !isAdmin });
        const web = h('input', { type: 'checkbox', checked: !!settings.web_enabled, disabled: !isAdmin });
        const historyTurns = h('input', { type: 'number', min: '1', max: '50', value: settings.history_turns || '8', disabled: !isAdmin });
        const autoContinue = h('input', { type: 'checkbox', checked: settings.auto_continue !== false, disabled: !isAdmin });
        const execBackend = h('select', { class: 'pa-select', disabled: !isAdmin });
        [['sandbox', 'Sandbox – scientific Python container, no network, no Phonos token'], ['shell', 'Phonos Shell – your shell container (phonos CLI available)']]
            .forEach(function (pair) { execBackend.appendChild(h('option', { value: pair[0], text: pair[1] })); });
        execBackend.value = settings.exec_backend || 'sandbox';
        const sandboxNet = h('input', { type: 'checkbox', checked: !!settings.sandbox_network, disabled: !isAdmin });
        const sandboxUsers = h('input', { type: 'checkbox', checked: settings.sandbox_users !== false, disabled: !isAdmin });
        const sandboxUsersNet = h('input', { type: 'checkbox', checked: !!settings.sandbox_users_network, disabled: !isAdmin });
        const sandboxDeploy = h('select', { class: 'pa-select', disabled: !isAdmin });
        [['session', 'When a chat session starts – deploy the container (download or build the image if needed)'],
         ['on_demand', 'On demand – start with the first code run; the image only after Prepare sandbox']]
            .forEach(function (pair) { sandboxDeploy.appendChild(h('option', { value: pair[0], text: pair[1] })); });
        sandboxDeploy.value = settings.sandbox_deploy || 'session';
        const sandboxIdle = h('input', { type: 'number', min: '1', max: '1440', value: settings.sandbox_idle_minutes || 30, disabled: !isAdmin });
        const sandboxIdleImage = h('select', { class: 'pa-select', disabled: !isAdmin });
        [['keep', 'Keep the image (next start in about a second)'], ['remove', 'Delete the image too (downloaded again next session)']]
            .forEach(function (pair) { sandboxIdleImage.appendChild(h('option', { value: pair[0], text: pair[1] })); });
        sandboxIdleImage.value = settings.sandbox_idle_image || 'keep';
        const sandboxImage = h('input', { type: 'text', value: settings.sandbox_image || '', spellcheck: 'false', disabled: !isAdmin,
            placeholder: 'Empty: build deploy/sandbox here · or a registry image, e.g. ghcr.io/acme/phonos-sandbox:1.2' });
        function sandboxButton(action, label, iconName) {
            const btn = button(label, 'pa-btn pa-btn-sm', async function () {
                btn.disabled = true;
                try {
                    const data = await api('POST', '/runtime/sandbox/' + action + (state.chat && state.chat.project_id ? '?project=' + state.chat.project_id : ''), {});
                    runtimeNote.textContent = action === 'remove' ? (data.state === 'removed' ? 'Sandbox container removed.' : 'No sandbox container was running.')
                        : data.state === 'running' ? 'Sandbox container deployed.' : 'The image is being downloaded or built; the container starts after that.';
                    setTimeout(loadRuntime, 3000);
                } catch (err) { runtimeNote.textContent = err.message; }
                btn.disabled = !isAdmin;
            }, iconName);
            btn.disabled = !isAdmin;
            return btn;
        }
        const deploySandbox = sandboxButton('deploy', 'Deploy sandbox', 'bolt');
        const removeSandbox = sandboxButton('remove', 'Remove sandbox', 'trash');
        const browserOn = h('input', { type: 'checkbox', checked: !!settings.browser_enabled, disabled: !isAdmin });
        const runtimeNote = h('p', { class: 'pa-muted pa-runtime-note', text: 'Checking code sandbox and browser runtimes…' });
        function describeRuntime(data) {
            const sb = data.sandbox || {}, br = data.browser || {};
            const life = sb.lifecycle || {};
            const auto = life.deploy !== 'on_demand';
            const container = sb.warming ? ' Container: deploying…' : sb.state && sb.state !== 'missing' ? ' Container: ' + sb.state + '.' : ' Container: not running.';
            const sbText = (sb.image_present ? 'Code sandbox: ready.' + container : sb.building ? 'Code sandbox: downloading/building the image…'
                : sb.error ? 'Code sandbox: ' + sb.error
                : auto ? 'Code sandbox: deploys when the next chat session starts.'
                : 'Code sandbox: not set up (press Prepare to build).')
                + (life.idle_minutes ? ' Idle timeout ' + life.idle_minutes + ' min' + (life.idle_image === 'remove' ? ' (image removed).' : '.') : '');
            const brText = br.external ? 'Browser: external service.' : br.image_present ? 'Browser: ready.' : br.building ? 'Browser: building…' : br.error ? 'Browser: ' + br.error : 'Browser: not set up.';
            runtimeNote.textContent = sbText + ' · ' + brText;
        }
        function loadRuntime() { api('GET', '/runtime/status').then(describeRuntime).catch(function (err) { runtimeNote.textContent = err.message; }); }
        loadRuntime();
        function prepareButton(kind, label) {
            const btn = button(label, 'pa-btn pa-btn-sm', async function () {
                btn.disabled = true;
                try { await api('POST', '/runtime/' + kind + '/prepare', {}); runtimeNote.textContent = 'Building… this takes a few minutes; you can leave this page.'; setTimeout(loadRuntime, 4000); }
                catch (err) { runtimeNote.textContent = err.message; }
                btn.disabled = !isAdmin;
            }, 'download');
            btn.disabled = !isAdmin;
            return btn;
        }
        const prepareSandbox = prepareButton('sandbox', 'Prepare sandbox (~1.5 GB)');
        const prepareBrowser = prepareButton('browser', 'Prepare browser (~2 GB)');
        const toolLoading = h('select', { class: 'pa-select', disabled: !isAdmin });
        [['deferred', 'Deferred – core tools plus packs loaded on demand (tool_search)'], ['all', 'All tools in every request']]
            .forEach(function (pair) { toolLoading.appendChild(h('option', { value: pair[0], text: pair[1] })); });
        toolLoading.value = settings.tool_loading || 'deferred';
        const visionMode = h('select', { class: 'pa-select', disabled: !isAdmin });
        [['auto', 'Auto – show plots, screenshots and page captures to models that take images'], ['off', 'Off – text only']]
            .forEach(function (pair) { visionMode.appendChild(h('option', { value: pair[0], text: pair[1] })); });
        visionMode.value = settings.vision || 'auto';
        const voiceQuality = h('select', { class: 'pa-select', disabled: !isAdmin });
        [['auto', 'Auto – natural voice (Kokoro) where this server keeps up, else a fast Piper voice'],
         ['quality', 'Natural – always Kokoro / Thorsten high (answers start later on slow CPUs)'],
         ['speed', 'Fast – always the light Piper voices']]
            .forEach(function (pair) { voiceQuality.appendChild(h('option', { value: pair[0], text: pair[1] })); });
        voiceQuality.value = settings.voice_quality || 'auto';
        const curLimits = settings.harness_limits || {};
        let harnessCap = Number(curLimits.harness_prompt_chars) || 200000;
        let operatorCap = Number(curLimits.operator_prompt_chars) || 32000;
        const harness = h('textarea', { rows: '15', class: 'pa-harness-text', maxlength: String(harnessCap), disabled: !isAdmin, spellcheck: 'false' });
        const operator = h('textarea', { rows: '3', maxlength: String(operatorCap), disabled: !isAdmin, placeholder: 'Optional extra instruction for your team (house style, preferred tools, project conventions …).' });
        operator.value = settings.system_prompt || '';
        const harnessCount = h('span', { class: 'pa-hig-pill' });
        const operatorCount = h('span', { class: 'pa-muted' });
        const updateHarnessCount = function () {
            const n = harness.value.length;
            harnessCount.textContent = n.toLocaleString() + ' / ' + harnessCap.toLocaleString() + ' chars · ~' + Math.round(n / 4).toLocaleString() + ' tok';
        };
        const updateOperatorCount = function () {
            operatorCount.textContent = operator.value.length.toLocaleString() + ' / ' + operatorCap.toLocaleString() + ' characters';
        };
        harness.addEventListener('input', updateHarnessCount);
        operator.addEventListener('input', updateOperatorCount);
        updateHarnessCount();
        updateOperatorCount();
        const harnessNote = h('p', { class: 'pa-muted', text: 'Loading the harness instruction…' });
        const placeholderChips = h('div', { class: 'pa-placeholder-chips' });
        const preview = h('pre', { class: 'pa-prompt-preview', hidden: true });
        let defaultHarness = '';
        // Limits & time budgets (agent/limits.py): one number input per limit, grouped by its key prefix.
        const limitInputs = {};
        const limitsBody = h('div', { class: 'pa-hig-group-body' }, [h('p', { class: 'pa-muted', text: 'Loading limits…' })]);
        const limitGroups = [
            ['sub_', 'Subagents'], ['lead_', 'Team Leads'], ['turn_', 'Orchestrator turn'], ['wrap_', 'Time awareness'],
            ['harness_', 'Prompt sizes'], ['operator_', 'Prompt sizes'], ['message_', 'Prompt sizes'],
            ['lessons_', 'Harness² lessons'], ['edit_', 'Harness² proposer'],
        ];
        function renderLimits(spec, values) {
            clear(limitsBody);
            limitsBody.appendChild(h('p', { class: 'pa-muted', text: 'Time budgets are wall clock. Every agent is told its budget, gets clock notes at 50 % and 75 %, and switches to a final tool-free answer step when the wrap-up reserve is reached, so it answers instead of timing out. Empty = default.' }));
            const byGroup = {};
            const order = [];
            (spec || []).forEach(function (item) {
                const grp = (limitGroups.find(function (g) { return item.key.indexOf(g[0]) === 0; }) || [null, 'Other'])[1];
                if (!byGroup[grp]) { byGroup[grp] = []; order.push(grp); }
                const input = h('input', { type: 'number', min: String(item.min), max: String(item.max), step: '1',
                    value: String(values && values[item.key] != null ? values[item.key] : item.default),
                    placeholder: String(item.default), disabled: !isAdmin, 'data-default': String(item.default) });
                limitInputs[item.key] = input;
                byGroup[grp].push(field(item.label, input, item.help + ' Default ' + Number(item.default).toLocaleString() + ' (' + Number(item.min).toLocaleString() + '–' + Number(item.max).toLocaleString() + ').'));
            });
            order.forEach(function (grp) {
                limitsBody.appendChild(h('div', { class: 'pa-field-label', text: grp }));
                const items = byGroup[grp];
                for (let i = 0; i < items.length; i += 2) {
                    limitsBody.appendChild(h('div', { class: 'pa-field-row' }, items.slice(i, i + 2)));
                }
            });
            const resetLimits = button('Reset limits to defaults', 'pa-btn pa-btn-sm', function () {
                Object.keys(limitInputs).forEach(function (k) { limitInputs[k].value = limitInputs[k].getAttribute('data-default'); });
                status.textContent = 'Defaults restored in the editor — press Save Harness to apply.';
            }, 'undo');
            resetLimits.disabled = !isAdmin;
            limitsBody.appendChild(h('div', { class: 'pa-settings-actions' }, [resetLimits]));
        }
        function limitsPayload() {
            const out = {};
            Object.keys(limitInputs).forEach(function (k) {
                const v = String(limitInputs[k].value || '').trim();
                if (v !== '') out[k] = Number(v);
            });
            return out;
        }
        function applyCaps(values) {
            if (!values) return;
            harnessCap = Number(values.harness_prompt_chars) || harnessCap;
            operatorCap = Number(values.operator_prompt_chars) || operatorCap;
            harness.setAttribute('maxlength', String(harnessCap));
            operator.setAttribute('maxlength', String(operatorCap));
        }
        if (isAdmin) {
            api('GET', '/harness').then(function (data) {
                renderLimits(data.limits_spec, data.limits);
                applyCaps(data.limits);
                defaultHarness = data.default || '';
                harness.value = data.custom || data.default || '';
                updateHarnessCount();
                harnessNote.textContent = (data.custom ? 'Customised harness instruction. ' : 'Shipped default harness instruction. ')
                    + 'The rules block (data integrity, safety, permissions) is always appended after it.';
                clear(placeholderChips);
                Object.keys(data.placeholders || {}).forEach(function (k) {
                    const token = '{' + k + '}';
                    const chip = h('button', {
                        type: 'button',
                        class: 'pa-ph-chip',
                        text: token,
                        title: String((data.placeholders && data.placeholders[k]) || 'Insert ' + token),
                        onclick: function () {
                            const start = harness.selectionStart || harness.value.length;
                            const end = harness.selectionEnd || start;
                            harness.value = harness.value.slice(0, start) + token + harness.value.slice(end);
                            harness.focus();
                            harness.selectionStart = harness.selectionEnd = start + token.length;
                            updateHarnessCount();
                        },
                    });
                    placeholderChips.appendChild(chip);
                });
            }).catch(function (err) { harnessNote.textContent = err.message; });
        }
        const status = h('div', { class: 'pa-settings-status', role: 'status' });
        const save = button('Save Harness', 'pa-btn pa-btn-primary', async function () {
            status.textContent = 'Saving…';
            const text = harness.value.trim();
            try {
                const data = await api('PUT', '/settings', {
                    tool_mode: toolMode.value, max_steps: maxSteps.value, max_tokens: maxTokens.value,
                    temperature: temperature.value, timeout_s: timeout.value, history_messages: history.value,
                    web_enabled: web.checked, system_prompt: operator.value,
                    history_turns: historyTurns.value, auto_continue: autoContinue.checked,
                    exec_backend: execBackend.value, sandbox_network: sandboxNet.checked,
                    sandbox_users: sandboxUsers.checked, sandbox_users_network: sandboxUsersNet.checked,
                    sandbox_deploy: sandboxDeploy.value, sandbox_idle_minutes: sandboxIdle.value,
                    sandbox_idle_image: sandboxIdleImage.value, sandbox_image: sandboxImage.value.trim(),
                    browser_enabled: browserOn.checked, tool_loading: toolLoading.value, vision: visionMode.value,
                    voice_quality: voiceQuality.value,
                    ...(Object.keys(limitInputs).length ? { harness_limits: limitsPayload() } : {}),
                    harness_prompt: text === defaultHarness.trim() ? '' : text,
                });
                state.config.settings = data.settings;
                if (data.settings) {
                    applyCaps(data.settings.harness_limits);
                    harness.value = data.settings.harness_prompt || defaultHarness;
                    operator.value = data.settings.system_prompt || '';
                    updateHarnessCount();
                    updateOperatorCount();
                }
                status.textContent = 'Saved. New turns pick it up immediately.';
                if (!preview.hidden) previewBtn.click();
            } catch (err) { status.textContent = err.message; }
        }, 'check');
        const reset = button('Reset to Default', 'pa-btn', function () {
            if (!defaultHarness) return;
            harness.value = defaultHarness;
            updateHarnessCount();
            status.textContent = 'Default restored in the editor — press Save Harness to apply.';
        }, 'undo');
        const previewBtn = button('Preview Prompt', 'pa-btn', async function () {
            preview.hidden = !preview.hidden && preview.textContent.length > 0 ? true : false;
            if (preview.hidden) return;
            preview.textContent = 'Building assembled system prompt…';
            try {
                const data = await api('GET', '/harness' + (state.chat ? '?chat=' + state.chat.id : ''));
                preview.textContent = data.preview + '\n\n— ' + data.preview_chars.toLocaleString() + ' characters · ' + data.tools + ' tools offered —';
            } catch (err) { preview.textContent = err.message; }
        }, 'file');
        [save, reset, previewBtn].forEach(function (b) { b.disabled = !isAdmin; });

        // Grouped Apple HIG sub-cards
        const loopGroup = h('div', { class: 'pa-hig-group' }, [
            h('div', { class: 'pa-hig-group-head', text: 'Agent Loop & Tool Calling' }),
            h('div', { class: 'pa-hig-group-body' }, [
                h('div', { class: 'pa-field-row' }, [
                    field('Tool calling protocol', toolMode, 'Auto uses native function calling and seamlessly falls back to text protocol when needed.'),
                    field('Tool loading strategy', toolLoading, 'Deferred loads core tools plus domain packs on demand via tool_search.'),
                ]),
                h('div', { class: 'pa-field-row' }, [field('Max tool steps / turn', maxSteps), field('Max output tokens', maxTokens)]),
                h('div', { class: 'pa-field-row' }, [field('Temperature', temperature), field('Request timeout (s)', timeout)]),
                h('div', { class: 'pa-field-row' }, [field('History messages', history), field('History turns', historyTurns)]),
                h('div', { class: 'pa-field-row' }, [field('Vision inputs', visionMode), field('Voice synthesis', voiceQuality)]),
                h('div', { class: 'pa-hig-switch-list' }, [
                    appleSwitchRow(autoContinue, 'Auto-continue truncated answers', 'Automatically resume if an answer hits the output-token limit.'),
                    appleSwitchRow(web, 'Public web search & fetch tools', 'Allow web_search, fetch_url, and online literature/database queries.'),
                    appleSwitchRow(browserOn, 'Integrated headless browser sidecar', 'Enable interactive web browsing (requires Docker or PHONOS_BROWSER_URL).'),
                ]),
            ]),
        ]);

        const promptGroup = h('div', { class: 'pa-hig-group' }, [
            h('div', { class: 'pa-hig-group-head-row' }, [
                h('span', { class: 'pa-hig-group-head', text: 'Harness System Prompt' }),
                harnessCount,
            ]),
            h('div', { class: 'pa-hig-group-body' }, [
                harnessNote,
                h('div', { class: 'pa-field' }, [
                    h('span', { class: 'pa-field-label', text: 'Click a placeholder to insert at cursor' }),
                    placeholderChips,
                ]),
                harness,
                (function () {
                    const opField = field('Operator instruction (optional)', operator, 'Appended after the safety & data integrity rules; cannot override them.');
                    opField.appendChild(operatorCount);
                    return opField;
                })(),
                h('div', { class: 'pa-settings-actions' }, [save, reset, previewBtn]),
                status,
                preview,
            ]),
        ]);

        const runtimeGroup = h('details', { class: 'pa-hig-group pa-hig-disclosure' }, [
            h('summary', { class: 'pa-hig-group-head', text: 'Execution Sandbox & Container Runtimes' }),
            h('div', { class: 'pa-hig-group-body' }, [
                h('div', { class: 'pa-field-row' }, [
                    field('Code execution backend', execBackend, 'Where run_command, run_python and python_session execute.'),
                    field('Sandbox lifecycle', sandboxDeploy),
                ]),
                h('div', { class: 'pa-field-row' }, [
                    field('Idle removal (minutes)', sandboxIdle),
                    field('On idle removal', sandboxIdleImage),
                ]),
                field('Custom sandbox image', sandboxImage, 'Leave empty to build deploy/sandbox locally, or specify a registry image.'),
                h('div', { class: 'pa-hig-switch-list' }, [
                    appleSwitchRow(sandboxNet, 'Sandbox bridge network access', 'Off is safer; when on, code inside the sandbox can reach the host network.'),
                    appleSwitchRow(sandboxUsers, 'Code sandbox for all users', 'Pandora may run code and simulations for every signed-in user in their own isolated sandbox (no Phonos token, read-only system, CPU and memory limits). The Phonos Shell and the phonos CLI stay admin-only.'),
                    appleSwitchRow(sandboxUsersNet, "Internet in users' sandboxes", 'Off is safer: user code cannot download or call out. On lets it pip install and fetch data. Admins follow the bridge network switch above.'),
                ]),
                h('div', { class: 'pa-settings-actions' }, [prepareSandbox, deploySandbox, removeSandbox, prepareBrowser]),
                runtimeNote,
            ]),
        ]);

        const limitsGroup = h('details', { class: 'pa-hig-group pa-hig-disclosure' }, [
            h('summary', { class: 'pa-hig-group-head', text: 'Limits & Time Budgets (subagents, Team Leads, prompt sizes, Harness²)' }),
            limitsBody,
        ]);
        node.appendChild(h('div', { class: 'pa-hig-stack' }, [loopGroup, limitsGroup, promptGroup, runtimeGroup]));
        return node;
    }

    function renderEnableCard() {
        const config = state.config || {};
        const settings = config.settings || {};
        const isAdmin = config.user && config.user.is_admin;
        const card = h('div', { class: 'pa-enable-card' + (settings.enabled ? ' is-on' : '') });
        const status = h('span', { class: 'pa-muted' });
        const toggle = h('input', { type: 'checkbox', checked: !!settings.enabled, disabled: !isAdmin || settings.enabled_source === 'environment' });
        toggle.addEventListener('change', async function () {
            status.textContent = 'Saving…';
            try {
                const data = await api('POST', '/enabled', { enabled: toggle.checked });
                state.config.settings.enabled = data.enabled;
                card.classList.toggle('is-on', !!data.enabled);
                status.textContent = data.enabled ? 'Pandora is on for every signed-in user.' : 'Pandora is off: only administrators can open it.';
                renderDisabledBanner();
            } catch (err) { status.textContent = err.message; toggle.checked = !toggle.checked; }
        });
        const copy = h('div', { class: 'pa-enable-copy' }, [
            h('strong', { text: 'Enable Pandora for all users' }),
            h('p', { class: 'pa-muted', text: settings.enabled_source === 'environment'
                ? 'Set by ENABLE_COPILOT in the server environment.'
                : 'Off by default. While off, only administrators see the Pandora tab (to set it up).' }),
            status,
        ]);
        card.appendChild(h('label', { class: 'pa-enable-toggle' }, [copy, toggle]));
        return card;
    }

    // -- multi-provider model selection: shared picker, fallback chains, route check, tiers ----
    // One picker for every place a model is chosen: endpoint (with key state) + model id kept
    // together, model list of that endpoint as suggestions, and a live check that the endpoint
    // actually lists the model. Chains are ordered lists of pickers (usually other providers).
    let routePickerSeq = 0;

    function profileModels(pid, refresh) {
        const cache = state.profileModelCache || (state.profileModelCache = {});
        pid = pid || 'default';
        const hit = cache[pid];
        if (hit && !refresh && (hit.pending || Date.now() - hit.at < 300000)) return hit.pending || Promise.resolve(hit);
        const entry = { at: Date.now(), ids: [], error: '', pending: null };
        cache[pid] = entry;
        const qs = 'all=1' + (pid !== 'default' ? '&profile=' + encodeURIComponent(pid) : '') + (refresh ? '&refresh=1' : '');
        entry.pending = api('GET', '/models?' + qs).then(function (data) {
            entry.ids = (data.models || []).map(function (m) { return m.id; }).filter(Boolean);
            return entry;
        }).catch(function (err) {
            entry.error = (err && err.message) || 'The model list could not be loaded.';
            return entry;
        }).then(function (result) { entry.pending = null; entry.at = Date.now(); return result; });
        return entry.pending;
    }

    function profileById(pid) {
        return ((state.config && state.config.profiles) || []).find(function (p) { return p.id === (pid || 'default'); }) || null;
    }

    function aliasById(ref) {
        const id = String(ref || '').replace(/^alias:/i, '').trim().toLowerCase();
        return enabledAliases().find(function (a) { return a.id === id || String(a.name || '').toLowerCase() === id; }) || null;
    }

    function modelListed(ids, model) {
        return ids.indexOf(model) >= 0 || ids.indexOf('models/' + model) >= 0;
    }

    // opts: profile, model, blank (text of an empty endpoint option, or null for none), label,
    // placeholder, allowAlias (default true), withMain (default true), blankProfile (profile an
    // empty endpoint means, for the check; default 'default'), disabled.
    function routePicker(opts) {
        opts = opts || {};
        const config = state.config || {};
        const isAdmin = !!(config.user && config.user.is_admin);
        const disabled = !isAdmin || !!opts.disabled;
        const label = opts.label || 'Model';
        const select = h('select', { class: 'pa-select pa-route-endpoint', disabled: disabled, 'aria-label': label + ' – endpoint' });
        if (opts.blank != null) select.appendChild(h('option', { value: '', text: opts.blank }));
        if (opts.allowAlias !== false && enabledAliases().length) select.appendChild(h('option', { value: 'alias', text: '★ Alias' }));
        (config.profiles || []).forEach(function (p) {
            if (p.id === 'default' && opts.withMain === false) return;
            select.appendChild(h('option', { value: p.id, text: (p.label || p.id) + (p.api_key_set ? '' : ' – no key') }));
        });
        let start = String(opts.profile || '');
        const startModel = String(opts.model || '');
        if (startModel.toLowerCase().indexOf('alias:') === 0 && opts.allowAlias !== false) start = 'alias';
        if (!start && opts.blank == null) start = 'default';
        if (start && !Array.prototype.some.call(select.options, function (o) { return o.value === start; })) {
            select.appendChild(h('option', { value: start, text: start + ' (missing)' }));
        }
        select.value = start;
        const listId = 'pa-route-dl-' + (++routePickerSeq);
        const list = h('datalist', { id: listId });
        const input = h('input', {
            type: 'text', class: 'pa-route-model', value: startModel, list: listId, autocomplete: 'off', spellcheck: 'false',
            placeholder: opts.placeholder || 'model id', disabled: disabled, 'aria-label': label + ' – model',
        });
        const chip = h('span', { class: 'pa-route-chip', role: 'status', 'aria-live': 'polite' });
        function setChip(kind, text) {
            chip.className = 'pa-route-chip' + (kind ? ' is-' + kind : '');
            chip.textContent = text || '';
            chip.hidden = !text;
        }
        let token = 0;
        async function check() {
            const mine = ++token;
            const pid = select.value || opts.blankProfile || 'default';
            const model = input.value.trim();
            clear(list);
            enabledAliases().forEach(function (a) {
                if (opts.allowAlias === false) return;
                list.appendChild(h('option', { value: 'alias:' + a.id, label: '★ ' + a.name + (a.model ? ' → ' + a.model : '') }));
            });
            if (pid === 'alias' || model.toLowerCase().indexOf('alias:') === 0) {
                if (!model) { setChip('bad', 'No alias picked: type or choose alias:<id> (otherwise this cannot be saved).'); return; }
                const a = aliasById(model);
                const n = a && a.fallbacks ? a.fallbacks.length : 0;
                setChip(a ? 'ok' : 'bad', a ? ('★ ' + a.name + ' → ' + a.model + (n ? ' · +' + n + ' fallback' + (n > 1 ? 's' : '') : ''))
                    : 'No enabled alias “' + model + '”.');
                return;
            }
            const prof = profileById(pid);
            const name = prof ? (prof.label || prof.id) : pid;
            if (!prof && pid !== 'default') { setChip('bad', 'The endpoint “' + pid + '” no longer exists.'); return; }
            if (prof && !prof.api_key_set) { setChip('bad', 'No API key for ' + name + ' – add it under Keys & Connections.'); }
            else setChip('', model ? 'Checking…' : '');
            const entry = await profileModels(pid);
            if (mine !== token) return;
            entry.ids.slice(0, 1000).forEach(function (id) { list.appendChild(h('option', { value: id })); });
            if (prof && !prof.api_key_set) return;
            if (entry.error) { setChip('warn', 'Model list unavailable: ' + entry.error); return; }
            if (!model) { setChip('', opts.emptyHint || (entry.ids.length + ' models on ' + name)); return; }
            if (modelListed(entry.ids, model)) setChip('ok', 'Listed on ' + name);
            else setChip('warn', 'Not listed on ' + name + ' (' + entry.ids.length + ' models) – check the id or the endpoint');
        }
        let timer = null;
        input.addEventListener('input', function () {
            const v = input.value.trim();
            if (v.toLowerCase().indexOf('alias:') === 0 && select.value !== 'alias' && opts.allowAlias !== false) select.value = 'alias';
            clearTimeout(timer);
            timer = setTimeout(check, 350);
        });
        input.addEventListener('change', check);
        select.addEventListener('change', function () {
            const isAlias = select.value === 'alias';
            const hasAlias = input.value.trim().toLowerCase().indexOf('alias:') === 0;
            if (isAlias !== hasAlias) input.value = '';
            if (isAlias && !input.value.trim()) {
                // "★ Alias" alone means nothing: pick one right away (Helios first), the user can change it.
                const first = aliasById('helios') || enabledAliases()[0];
                if (first) input.value = 'alias:' + first.id;
            }
            check();
        });
        const el = h('div', { class: 'pa-route-picker' }, [h('div', { class: 'pa-route-row' }, [select, input]), list, chip]);
        setChip('', '');
        if (startModel || start) check();
        return {
            el: el, select: select, input: input, list: list, chip: chip, check: check,
            value: function () {
                const p = select.value;
                return { profile: p, model: input.value.trim() };
            },
        };
    }

    // An ordered, editable list of {profile, model} fallbacks.
    function chainEditor(entries, opts) {
        opts = opts || {};
        const isAdmin = isAdminUser();
        const rowsHost = h('ol', { class: 'pa-chain-list' });
        let pickers = [];
        function make(entry) {
            return routePicker({
                profile: (entry && entry.profile) || 'default', model: (entry && entry.model) || '',
                blank: null, allowAlias: opts.allowAlias !== false, label: opts.label || 'Fallback',
                placeholder: 'model id' + (opts.allowAlias !== false ? ' or alias:<id>' : ''),
            });
        }
        (entries || []).forEach(function (e) { pickers.push(make(e)); });
        function move(i, d) {
            const j = i + d;
            if (j < 0 || j >= pickers.length) return;
            const t = pickers[i]; pickers[i] = pickers[j]; pickers[j] = t;
            draw();
        }
        function draw() {
            clear(rowsHost);
            if (!pickers.length) {
                rowsHost.appendChild(h('li', { class: 'pa-chain-empty pa-muted', text: opts.emptyText || 'No fallback: a failure ends here.' }));
            }
            pickers.forEach(function (p, i) {
                const up = h('button', { type: 'button', class: 'pa-icon-btn pa-chain-move', text: '↑', title: 'Try earlier', 'aria-label': 'Move fallback ' + (i + 1) + ' up', disabled: !isAdmin || i === 0, onclick: function () { move(i, -1); } });
                const down = h('button', { type: 'button', class: 'pa-icon-btn pa-chain-move', text: '↓', title: 'Try later', 'aria-label': 'Move fallback ' + (i + 1) + ' down', disabled: !isAdmin || i === pickers.length - 1, onclick: function () { move(i, 1); } });
                const del = button('', 'pa-icon-btn is-danger', function () { pickers.splice(i, 1); draw(); }, 'trash');
                del.setAttribute('aria-label', 'Remove fallback ' + (i + 1));
                del.disabled = !isAdmin;
                rowsHost.appendChild(h('li', { class: 'pa-chain-item' }, [
                    h('span', { class: 'pa-chain-n', text: String(i + 1) }), p.el, h('div', { class: 'pa-chain-actions' }, [up, down, del]),
                ]));
            });
        }
        draw();
        const add = button(opts.addText || 'Add fallback', 'pa-btn pa-btn-sm', function () {
            if (pickers.length >= (opts.max || 6)) return;
            pickers.push(make(null));
            draw();
            const last = pickers[pickers.length - 1];
            if (last) last.input.focus();
        }, 'plus');
        add.disabled = !isAdmin;
        return {
            el: h('div', { class: 'pa-chain' }, [rowsHost, add]),
            value: function () {
                return pickers.map(function (p) { return p.value(); })
                    .filter(function (e) { return e.model; })
                    .map(function (e) { return { profile: e.profile || 'default', model: e.model }; });
            },
        };
    }

    const ROUTE_STATUS = {
        ok: ['is-ok', 'OK'], degraded: ['is-warn', 'Fallback in use'], broken: ['is-bad', 'Broken'], unset: ['is-off', 'Not set'],
        unlisted: ['is-warn', 'Model not listed'], no_key: ['is-bad', 'No key'], unreachable: ['is-bad', 'Unreachable'],
        no_endpoint: ['is-bad', 'Endpoint removed'],
    };

    function routeStatusBadge(status) {
        const def = ROUTE_STATUS[status] || ['is-off', status || '–'];
        return h('span', { class: 'pa-badge pa-route-badge ' + def[0], text: def[1] });
    }

    // Admin: every configured model with its endpoint, key and "listed" state (no chat call, no cost).
    function renderRouteCheckSection() {
        const node = section('Route check', 'Every model Pandora is set to use, checked against the model list of its endpoint. A route marked “Fallback in use” is broken but rescued by its chain.');
        node.classList.add('pa-route-check');
        const host = h('div', { class: 'pa-route-check-body' });
        const status = h('span', { class: 'pa-muted', role: 'status' });
        async function run(refresh) {
            status.textContent = 'Checking…';
            if (refresh) state.profileModelCache = {};
            try {
                const data = await api('GET', '/routes/check' + (refresh ? '?refresh=1' : ''));
                clear(host);
                const items = data.items || [];
                const problems = data.problems || 0;
                status.textContent = problems ? (problems + ' route' + (problems > 1 ? 's need' : ' needs') + ' attention.') : 'All routes OK.';
                const table = h('table', { class: 'pa-table pa-route-table' }, [h('thead', {}, [h('tr', {}, [
                    h('th', { text: 'Role' }), h('th', { text: 'Model' }), h('th', { text: 'State' }), h('th', { text: 'Fallback chain' }),
                ])])]);
                const body = h('tbody');
                items.forEach(function (item) {
                    const p = item.primary;
                    const chainCell = h('td', { class: 'pa-route-chain-cell' });
                    (item.chain || []).forEach(function (c, i) {
                        chainCell.appendChild(h('div', { class: 'pa-route-chain-entry', title: c.detail || '' }, [
                            h('span', { class: 'pa-muted', text: (i + 1) + '. ' }),
                            h('span', { text: c.endpoint + ' · ' + c.model + ' ' }), routeStatusBadge(c.status),
                        ]));
                    });
                    if (!(item.chain || []).length) chainCell.appendChild(h('span', { class: 'pa-muted', text: '–' }));
                    body.appendChild(h('tr', { class: 'is-' + item.status }, [
                        h('td', { text: item.role }),
                        h('td', { title: (p && p.detail) || '' }, p ? [
                            h('div', { text: (p.alias_name ? '★ ' + p.alias_name + ' · ' : '') + p.endpoint + ' · ' + p.model }),
                            p.status !== 'ok' ? h('div', { class: 'pa-muted pa-route-detail', text: p.detail || '' }) : null,
                        ] : [h('span', { class: 'pa-muted', text: '–' })]),
                        h('td', {}, [routeStatusBadge(item.status), p && p.status !== 'ok' && item.status !== 'broken' ? routeStatusBadge(p.status) : null]),
                        chainCell,
                    ]));
                });
                table.appendChild(body);
                host.appendChild(table);
                const eps = Object.keys(data.endpoints || {}).map(function (k) { return data.endpoints[k]; });
                if (eps.length) {
                    host.appendChild(h('div', { class: 'pa-route-endpoints' }, eps.map(function (ep) {
                        return h('span', { class: 'pa-badge ' + (ep.ok ? 'is-ok' : 'is-warn'), title: ep.error || '',
                            text: ep.label + (ep.ok ? ' · ' + ep.models + ' models' : ' · ' + (ep.error ? 'error' : 'no list')) });
                    })));
                }
            } catch (err) { status.textContent = err.message; }
        }
        node.appendChild(h('div', { class: 'pa-settings-actions' }, [button('Check again', 'pa-btn pa-btn-sm', function () { run(true); }, 'refresh'), status]));
        node.appendChild(host);
        run(false);
        return node;
    }

    // Tier assignments are independent of the shared alias catalogue.
    function renderTiersSection() {
        const config = state.config || {};
        const settings = config.settings || {};
        const admin = isAdminUser();
        const node = section('Model tiers · Helios & Prometheus',
            'Helios handles workers by default. Team Leads can request Prometheus. When tier routing is on, ★ Helios and ★ Prometheus follow these choices in chats, the judge and the visualizer. Direct model picks stay pinned.');
        node.classList.add('pa-tiers');
        const policy = h('input', { type: 'checkbox', checked: settings.tier_policy !== 'off', disabled: !admin });
        const calls = h('input', { type: 'number', required: true, min: 0, max: 20, step: 1, value: settings.tier_frontier_calls ?? 2, disabled: !admin });
        const status = h('div', { role: 'status', class: 'pa-muted' });
        const live = h('div', { class: 'pa-tier-live', 'aria-live': 'polite' });
        const aliases = (settings.model_aliases || []).filter(a => a.enabled !== false);
        function editor(key, title, hint) {
            const raw = settings['tier_' + key] || '';
            const alias = aliases.find(a => 'alias:' + a.id === raw.toLowerCase() || a.id === raw.toLowerCase() || a.name.toLowerCase() === raw.toLowerCase());
            const cut = raw.indexOf('|');
            const mode = !raw ? '' : raw === '@off' ? raw : alias ? 'alias:' + alias.id : /^alias:/i.test(raw) ? raw : 'manual';
            const select = h('select', { class: 'pa-select', disabled: !admin, 'aria-label': title + ' source' });
            function option(value, text) { select.appendChild(h('option', { value, text })); }
            option('', 'Auto · follow the ' + title + ' alias');
            option('manual', 'Choose endpoint and model');
            option('@off', 'Disabled');
            aliases.forEach(a => option('alias:' + a.id, '★ ' + a.name + ' · ' + a.model));
            if (/^alias:/i.test(mode) && !alias) option(mode, 'Unavailable · ' + mode);
            select.value = mode;
            const seed = alias || aliases.find(a => a.id === key) || {};
            const direct = mode === 'manual';
            const primary = routePicker({ profile: direct && cut > 0 ? raw.slice(0, cut) : direct ? 'default' : seed.profile || 'default',
                model: direct ? raw.slice(cut + 1) : seed.model || '', allowAlias: false, label: title });
            const chain = chainEditor(direct ? settings['tier_' + key + '_fallbacks'] : seed.fallbacks,
                { allowAlias: false, label: title + ' fallback' });
            const manual = h('div', { class: 'pa-tier-manual' }, [field('Primary', primary.el), field('Fallback order', chain.el)]);
            function toggle() { manual.hidden = select.value !== 'manual'; }
            select.addEventListener('change', toggle);
            toggle();
            const route = h('ol', { class: 'pa-tier-path' });
            const block = h('div', { class: 'pa-tier-block pa-tier-' + key }, [
                h('div', { class: 'pa-tier-head' }, [h('strong', { text: title }), h('span', { class: 'pa-muted', text: hint })]),
                select, manual, route,
            ]);
            function read(payload) {
                const v = primary.value();
                if (select.value === 'manual' && !v.model) throw new Error('Choose a model for ' + title + '.');
                payload['tier_' + key] = select.value === 'manual' ? (v.profile || 'default') + '|' + v.model : select.value;
                payload['tier_' + key + '_fallbacks'] = select.value === 'manual' ? chain.value() : [];
            }
            function draw(plan) {
                clear(route);
                const r = plan.enabled && plan[key];
                if (!r) {
                    route.appendChild(h('li', { text: plan.enabled ? 'Escalations stay on Helios' : 'Tier policy inactive' }));
                    return;
                }
                [r].concat(r.fallbacks || []).forEach((item, i) => route.appendChild(h('li', {}, [
                    h('small', { text: i ? 'Fallback ' + i : 'Primary' }), h('span', { text: item.label || item.model })
                ])));
            }
            return { block, read, draw };
        }
        const editors = [editor('helios', 'Helios', 'Default workers and Team Leads'), editor('prometheus', 'Prometheus', 'Requested escalations')];
        function draft() {
            if (!calls.checkValidity()) throw new Error('Choose a whole number from 0 to 20.');
            const payload = { tier_policy: policy.checked ? 'on' : 'off', tier_frontier_calls: Number(calls.value) };
            editors.forEach(e => e.read(payload));
            return payload;
        }
        let generation = 0, timer;
        function draw(t, caption) {
            editors.forEach(e => e.draw(t));
            clear(live);
            live.appendChild(h('strong', { text: caption + ' · ' + (t.enabled ? (t.prometheus ? t.frontier_budget.limit : 0) + ' escalations available per turn' : 'standard routing') }));
            (t.warnings || []).forEach(w => live.appendChild(h('p', { class: 'pa-notice pa-tier-warn', text: w })));
        }
        const save = button('Save tiers', 'pa-btn pa-btn-primary', async function () {
            clearTimeout(timer);
            const id = ++generation;
            save.disabled = true;
            try {
                const payload = draft();
                status.textContent = 'Saving…';
                const data = await api('PUT', '/settings', payload);
                Object.assign(config, { settings: data.settings, routes: data.routes, tiers: data.tiers });
                renderModelPicker(); renderSubPicker(); renderJudgePicker(); renderHeliosPicker();
                if (generation === id) {
                    delete node.dataset.dirty;
                    draw(data.tiers, 'Saved');
                    status.textContent = 'Applies to new turns.';
                }
            } catch (err) { status.textContent = err.message; }
            finally { save.disabled = !admin; }
        }, 'check');
        save.disabled = !admin;
        function preview() {
            if (!admin) return;
            node.dataset.dirty = '1';
            const id = ++generation;
            clearTimeout(timer);
            status.textContent = 'Checking draft…';
            clear(live);
            editors.forEach(e => clear(e.block.querySelector('.pa-tier-path')));
            timer = setTimeout(async function () {
                try {
                    const data = await api('POST', '/tiers/preview', draft());
                    if (id !== generation) return;
                    draw(data.tiers, 'Unsaved preview');
                    status.textContent = 'Preview only · no inference requests';
                } catch (err) { if (id === generation) status.textContent = err.message; }
            }, 250);
        }
        node.appendChild(h('div', { class: 'pa-settings-form' }, [
            h('label', { class: 'pa-check' }, [policy, 'Use tier routing']),
            h('div', { class: 'pa-tier-grid' }, editors.map(e => e.block)),
            field('Prometheus escalations per turn', calls, 'Shared by Team Leads and subgoals. Each escalation can make multiple requests. Independently selected models and pinned roles are outside this limit.'),
            live, h('div', { class: 'pa-settings-actions' }, [save, status])
        ]));
        node.addEventListener('input', preview);
        node.addEventListener('change', preview);
        node.addEventListener('click', e => { if (e.target.closest('.pa-chain button')) preview(); });
        if (config.tiers) draw(config.tiers, 'Saved');
        else api('GET', '/tiers').then(data => { if (!generation) draw(data.tiers, 'Saved'); }).catch(err => { status.textContent = err.message; });
        return node;
    }

    function renderProfilesSection() {
        const config = state.config || {};
        const isAdmin = config.user && config.user.is_admin;
        const section = h('section', { class: 'pa-settings-section' });
        section.appendChild(h('h3', { text: 'Endpoint profiles' }));
        section.appendChild(h('p', { class: 'pa-muted', text: 'Add more OpenAI-compatible endpoints (local Ollama / LM Studio / vLLM on this machine or the LAN, OpenRouter, Groq, Gemini, OpenAI, Anthropic …). Each chat picks one in the composer; the orchestrator default and the agents can each use their own (Agent behaviour → Models).' }));
        const list = h('div', { class: 'pa-profile-list' });
        (config.profiles || []).forEach(function (profile) {
            const row = h('div', { class: 'pa-profile-row' }, [
                h('div', {}, [
                    h('strong', { text: profile.label || profile.id }),
                    h('div', { class: 'pa-muted', text: (profile.base_url || '') + ' · ' + (profile.model || 'no default model') + (profile.fast_model ? ' · fast: ' + profile.fast_model : '') }),
                ]),
                h('span', { class: 'pa-badge' + (profile.api_key_set ? '' : ' is-warn'), text: profile.api_key_set ? (profile.api_key_source === 'keyless' ? 'keyless' : 'key: ' + profile.api_key_source) : 'no key' }),
            ]);
            const status = h('span', { class: 'pa-muted' });
            const actions = h('div', { class: 'pa-profile-actions' }, [
                button('Test', 'pa-btn pa-btn-sm', async function () {
                    status.textContent = 'Testing…';
                    try { const data = await api('POST', '/profiles/' + encodeURIComponent(profile.id) + '/test', {}); status.textContent = 'OK · ' + data.models + ' models'; }
                    catch (err) { status.textContent = err.message; }
                }, 'check'),
                !profile.main ? button('Edit', 'pa-btn pa-btn-sm', function () { openProfileForm(profile); }) : null,
                !profile.main ? button('Delete', 'pa-btn pa-btn-sm pa-btn-danger', async function () {
                    if (!window.confirm('Delete the endpoint profile "' + (profile.label || profile.id) + '"?')) return;
                    try { const data = await api('DELETE', '/profiles/' + encodeURIComponent(profile.id)); state.config.profiles = data.profiles; refreshSettings(); }
                    catch (err) { status.textContent = err.message; }
                }, 'trash') : null,
                status,
            ]);
            if (isAdmin) row.appendChild(actions);
            list.appendChild(row);
        });
        section.appendChild(list);
        const formHost = h('div', { class: 'pa-profile-form-host' });
        section.appendChild(formHost);
        if (isAdmin) section.appendChild(button('Add endpoint', 'pa-btn', function () { openProfileForm(null); }, 'plus'));

        function openProfileForm(profile) {
            clear(formHost);
            const presets = h('select', { class: 'pa-select' });
            presets.appendChild(h('option', { value: '', text: 'Start from a preset…' }));
            (config.presets || []).forEach(function (preset) { presets.appendChild(h('option', { value: preset.id, text: preset.label })); });
            const id = h('input', { type: 'text', placeholder: 'id, e.g. local-ollama', value: profile ? profile.id : '', disabled: !!profile });
            const label = h('input', { type: 'text', placeholder: 'Label', value: profile ? profile.label : '' });
            const baseUrl = h('input', { type: 'url', placeholder: 'http://127.0.0.1:11434/v1', value: profile ? profile.base_url : '' });
            const modelsUrl = h('input', { type: 'url', placeholder: 'optional, default <base>/models', value: profile ? profile.models_url : '' });
            const model = h('input', { type: 'text', placeholder: 'default model id', value: profile ? profile.model : '' });
            const fastModel = h('input', { type: 'text', placeholder: 'fast model for subagents (optional)', value: profile ? profile.fast_model : '' });
            const key = h('input', { type: 'password', autocomplete: 'off', placeholder: profile && profile.api_key_source === 'database' ? 'Key is set — leave empty to keep' : 'Optional: empty uses the provider key from API keys (or none for local)' });
            const status = h('span', { class: 'pa-muted' });
            presets.addEventListener('change', function () {
                const preset = (config.presets || []).find(function (p) { return p.id === presets.value; });
                if (!preset) return;
                if (!profile) id.value = preset.id;
                label.value = preset.label;
                baseUrl.value = preset.base_url;
                modelsUrl.value = preset.models_url;
                model.value = preset.model;
            });
            const form = h('div', { class: 'pa-settings-form pa-profile-form' }, [
                field('Preset', presets),
                h('div', { class: 'pa-field-row' }, [field('Id', id), field('Label', label)]),
                field('Base URL', baseUrl, 'Any OpenAI-compatible /v1 endpoint.'),
                field('Models URL', modelsUrl),
                h('div', { class: 'pa-field-row' }, [field('Model', model), field('Fast model', fastModel)]),
                field('API key', key, 'Sealed on the server and never shown again.'),
                h('div', { class: 'pa-settings-actions' }, [
                    button('Save endpoint', 'pa-btn pa-btn-primary', async function () {
                        status.textContent = 'Saving…';
                        const payload = { id: id.value, label: label.value, base_url: baseUrl.value, models_url: modelsUrl.value, model: model.value, fast_model: fastModel.value };
                        if (key.value.trim()) payload.api_key = key.value.trim();
                        try {
                            const data = await api('POST', '/profiles', payload);
                            state.config.profiles = data.profiles;
                            refreshSettings();
                        } catch (err) { status.textContent = err.message; }
                    }, 'check'),
                    button('Cancel', 'pa-btn', function () { clear(formHost); }),
                    status,
                ]),
            ]);
            formHost.appendChild(form);
        }
        return section;
    }

    // Admin: custom model aliases (e.g. Smart, Fast, Judge, or any custom name -> endpoint + model).
    function renderModelAliasesSection() {
        const config = state.config || {};
        const settings = config.settings || {};
        const profiles = config.profiles || [];
        const section = h('section', { class: 'pa-settings-section pa-model-aliases' });
        section.appendChild(h('h3', { text: 'Custom model aliases' }));
        section.appendChild(h('p', { class: 'pa-muted', text: 'Define any custom alias (e.g. Smart, Fast, Judge, DeepScience) mapping to an endpoint and model. '
            + 'Aliases appear in the Orchestrator, Subagent and Backprop Judge pickers; updating an alias updates every chat using it.' }));

        let aliases = (settings.model_aliases || []).map(function (a) { return Object.assign({}, a); });
        const listHost = h('div', { class: 'pa-alias-list' });
        const status = h('span', { class: 'pa-muted' });

        function renderList() {
            clear(listHost);
            if (!aliases.length) {
                listHost.appendChild(h('p', { class: 'pa-muted', text: 'No custom aliases yet. Add one below (for example "Smart" or "Judge").' }));
                return;
            }
            const tbl = h('table', { class: 'pa-table' }, [
                h('thead', {}, [h('tr', {}, [
                    h('th', { text: 'Alias' }), h('th', { text: 'Ref' }), h('th', { text: 'Target' }),
                    h('th', { text: 'Description' }), h('th', { text: '' }),
                ])]),
            ]);
            const tb = h('tbody');
            aliases.forEach(function (a, idx) {
                const profObj = profiles.find(function (p) { return p.id === (a.profile || 'default'); });
                const nFb = (a.fallbacks || []).length;
                const targetTxt = (profObj ? (profObj.label || profObj.id) : (a.profile || 'default')) + ' · ' + (a.model || '')
                    + (nFb ? ' → +' + nFb + ' fallback' + (nFb > 1 ? 's' : '') : '');
                const delBtn = button('Remove', 'pa-btn pa-btn-sm', function () {
                    aliases.splice(idx, 1);
                    renderList();
                    status.textContent = 'Unsaved — press Save aliases.';
                });
                const editBtn = button('Edit', 'pa-btn pa-btn-sm', function () {
                    nameInput.value = a.name;
                    profSel.value = a.profile || 'default';
                    loadedProf = null;
                    modelIn.value = a.model || '';
                    descIn.value = a.description || '';
                    resetChain(a.fallbacks || []);
                    nameInput.focus();
                    status.textContent = 'Editing ★ ' + a.name + ' — change it, then Add / update alias and Save aliases.';
                });
                tb.appendChild(h('tr', {}, [
                    h('td', { text: '★ ' + a.name }),
                    h('td', {}, [h('code', { class: 'pa-inline-code', text: 'alias:' + a.id })]),
                    h('td', { text: targetTxt }),
                    h('td', { text: a.description || '—' }),
                    h('td', { class: 'pa-alias-actions' }, [editBtn, delBtn]),
                ]));
            });
            tbl.appendChild(tb);
            listHost.appendChild(tbl);
        }
        renderList();
        section.appendChild(listHost);

        const nameInput = h('input', { type: 'text', placeholder: 'e.g. Smart, Fast, Judge, BioPro…', autocomplete: 'off' });
        const profSel = h('select', { class: 'pa-select' });
        profiles.forEach(function (p) {
            profSel.appendChild(h('option', { value: p.id || 'default', text: p.label || p.id || 'Main endpoint' }));
        });
        if (!profSel.children.length) profSel.appendChild(h('option', { value: 'default', text: 'Main endpoint' }));
        const dlId = 'pa-alias-models-dl';
        const dl = h('datalist', { id: dlId });
        const modelIn = h('input', { type: 'text', placeholder: 'Target provider model id', list: dlId, autocomplete: 'off' });
        let loadedProf = null;
        modelIn.addEventListener('focus', async function () {
            const pid = profSel.value || 'default';
            if (loadedProf === pid) return;
            loadedProf = pid;
            try {
                const data = await api('GET', '/models' + (pid !== 'default' ? '?profile=' + encodeURIComponent(pid) : ''));
                clear(dl);
                (data.models || []).forEach(function (m) { if (m.id) dl.appendChild(h('option', { value: m.id })); });
            } catch (err) { loadedProf = null; }
        });
        profSel.addEventListener('change', function () { loadedProf = null; });
        const descIn = h('input', { type: 'text', placeholder: 'Optional note (e.g. Best for long-horizon science)' });
        // Multi-provider: an alias may list further targets (other providers) tried in order.
        let aliasChain = null;
        const chainHost = h('div', { class: 'pa-field pa-alias-chain' });
        function resetChain(list) {
            aliasChain = chainEditor(list || [], { allowAlias: false, label: 'Alias fallback',
                emptyText: 'No fallbacks: when the target fails, the global fallback chain applies.' });
            clear(chainHost);
            chainHost.appendChild(h('span', { class: 'pa-field-label', text: 'Fallbacks (other providers, tried in order)' }));
            chainHost.appendChild(aliasChain.el);
        }
        resetChain([]);

        const starters = h('div', { class: 'pa-settings-actions' }, [
            h('span', { class: 'pa-muted', text: 'Quick fill:' }),
            ['Smart', 'Fast', 'Judge', 'DeepScience'].map(function (presetName) {
                return button('+ ' + presetName, 'pa-btn pa-btn-sm', function () {
                    nameInput.value = presetName;
                    nameInput.focus();
                });
            }),
        ].flat());

        const addBtn = button('Add / update alias', 'pa-btn', function () {
            const nm = nameInput.value.trim();
            const md = modelIn.value.trim();
            const pr = profSel.value || 'default';
            const ds = descIn.value.trim();
            if (!nm || !md) { status.textContent = 'Enter both an alias name and a target model.'; return; }
            const slug = nm.toLowerCase().replace(/[^a-z0-9._-]+/g, '-').replace(/^[-._]+|[-._]+$/g, '').slice(0, 48);
            if (!slug) { status.textContent = 'Alias name must contain letters or numbers.'; return; }
            const entry = { id: slug, name: nm, profile: pr, model: md, description: ds, enabled: true, fallbacks: aliasChain.value() };
            const existing = aliases.findIndex(function (x) { return x.id === slug; });
            if (existing >= 0) aliases[existing] = entry; else aliases.push(entry);
            nameInput.value = ''; modelIn.value = ''; descIn.value = '';
            resetChain([]);
            renderList();
            status.textContent = 'Added — press Save aliases.';
        });

        const saveBtn = button('Save aliases', 'pa-btn pa-btn-primary', async function () {
            status.textContent = 'Saving…';
            try {
                const data = await api('PUT', '/settings', { model_aliases: aliases });
                state.config.settings = data.settings;
                if (data.routes) state.config.routes = data.routes;
                aliases = (data.settings.model_aliases || []).map(function (a) { return Object.assign({}, a); });
                renderList();
                renderModelPicker();
                renderSubPicker();
                renderJudgePicker();
                renderHeliosPicker();
                const tiers = section.parentElement && section.parentElement.querySelector('.pa-tiers');
                if (tiers && !tiers.dataset.dirty) tiers.replaceWith(renderTiersSection());
                status.textContent = 'Saved.';
            } catch (err) { status.textContent = err.message; }
        }, 'check');

        section.appendChild(h('div', { class: 'pa-settings-form' }, [
            starters,
            h('div', { class: 'pa-field-row' }, [field('Alias name', nameInput), field('Target endpoint', profSel)]),
            h('div', { class: 'pa-field-row' }, [field('Target model', modelIn), dl, field('Description', descIn)]),
            chainHost,
            h('div', { class: 'pa-settings-actions' }, [addBtn, saveBtn, status]),
        ]));
        return section;
    }

    // Admin: which language models non-admin users may pick (setting user_models; empty = all).
    function renderUserModelsSection() {
        const config = state.config || {};
        const settings = config.settings || {};
        const chosen = {};
        (settings.user_models || []).forEach(function (e) { chosen[(e.profile || 'default') + '\u0000' + e.model] = e; });
        const section = h('section', { class: 'pa-settings-section pa-user-models' });
        section.appendChild(h('h3', { text: 'Models for users' }));
        section.appendChild(h('p', { class: 'pa-muted', text: 'Pick the language models other users can choose in the composer. '
            + 'Nothing picked means every model is available. The default model for new chats is always available; administrators are never limited.' }));
        const count = h('span', { class: 'pa-muted' });
        function updateCount() {
            const n = Object.keys(chosen).length;
            count.textContent = n ? (n + ' model' + (n === 1 ? '' : 's') + ' selected — users see only these') : 'No limit — users see every model';
        }
        updateCount();
        const filter = h('input', { type: 'search', class: 'pa-input-line', placeholder: 'Filter models…', 'aria-label': 'Filter models' });
        section.appendChild(filter);
        const groups = [];
        const noteUpdaters = [];
        (config.profiles || []).forEach(function (p) {
            const pid = p.id || 'default';
            const list = h('div', { class: 'pa-user-models-list' });
            const note = h('span', { class: 'pa-muted' });
            const box = h('details', { class: 'pa-agent-roles' }, [h('summary', { text: (p.label || pid) + ' ' }), note, list]);
            box.querySelector('summary').appendChild(note);
            let loaded = false;
            function picked() { return Object.keys(chosen).filter(function (k) { return k.indexOf(pid + '\u0000') === 0; }).length; }
            function updateNote() { const n = picked(); note.textContent = n ? '(' + n + ' selected)' : ''; }
            noteUpdaters.push(updateNote);
            function row(id, name) {
                const key = pid + '\u0000' + id;
                const cb = h('input', { type: 'checkbox', checked: !!chosen[key] });
                cb.addEventListener('change', function () {
                    if (cb.checked) chosen[key] = { profile: pid, model: id }; else delete chosen[key];
                    updateNote(); updateCount();
                });
                const label = h('label', { class: 'pa-check pa-check-sm', 'data-model': (id + ' ' + (name || '')).toLowerCase() },
                    [cb, h('span', { text: name && name !== id ? name + ' — ' + id : id })]);
                return label;
            }
            async function load() {
                if (loaded) return;
                loaded = true;
                clear(list);
                list.appendChild(h('span', { class: 'pa-muted', text: 'Loading models…' }));
                let models = [];
                let fetchFailed = false;
                try {
                    const data = await api('GET', '/models' + (pid !== 'default' ? '?profile=' + encodeURIComponent(pid) : ''));
                    models = data.models || [];
                    clear(list);
                } catch (err) {
                    fetchFailed = true;
                    clear(list);
                    list.appendChild(h('span', { class: 'pa-muted', text: 'Could not list models: ' + err.message }));
                }
                const seen = {};
                models.forEach(function (m) { if (m.id && !seen[m.id]) { seen[m.id] = 1; list.appendChild(row(m.id, m.name)); } });
                // Keep picks the endpoint no longer lists, so saving never drops them silently.
                Object.keys(chosen).forEach(function (k) {
                    const e = chosen[k];
                    if (e.profile === pid && !seen[e.model]) list.appendChild(row(e.model, e.model + ' (not listed)'));
                });
                if (!fetchFailed && !list.children.length) {
                    list.appendChild(h('span', { class: 'pa-muted', text: 'No models' }));
                }
                applyFilter();
            }
            box.addEventListener('toggle', function () { if (box.open) load(); });
            if (picked()) box.open = true;
            updateNote();
            groups.push(list);
            section.appendChild(box);
        });
        function applyFilter() {
            const q = filter.value.trim().toLowerCase();
            groups.forEach(function (list) {
                Array.prototype.forEach.call(list.querySelectorAll('label[data-model]'), function (el) {
                    el.hidden = !!q && el.getAttribute('data-model').indexOf(q) < 0;
                });
            });
        }
        filter.addEventListener('input', applyFilter);
        const status = h('span', { class: 'pa-muted' });
        section.appendChild(h('div', { class: 'pa-settings-actions' }, [
            button('Save', 'pa-btn pa-btn-primary', async function () {
                status.textContent = 'Saving…';
                try {
                    const list = Object.keys(chosen).map(function (k) { return chosen[k]; });
                    const data = await api('PUT', '/settings', { user_models: list });
                    state.config.settings = data.settings;
                    status.textContent = 'Saved.';
                } catch (err) { status.textContent = err.message; }
            }, 'check'),
            button('Allow all', 'pa-btn', function () {
                Object.keys(chosen).forEach(function (k) { delete chosen[k]; });
                Array.prototype.forEach.call(section.querySelectorAll('.pa-user-models-list input[type=checkbox]'), function (cb) { cb.checked = false; });
                noteUpdaters.forEach(function (fn) { fn(); });
                updateCount();
                status.textContent = 'Cleared — press Save.';
            }),
            count,
            status,
        ]));
        return section;
    }

    function renderCoworkSettings() {
        const config = state.config || {};
        const settings = config.settings || {};
        const isAdmin = config.user && config.user.is_admin;
        const shell = config.shell || {};
        const section = h('section', { class: 'pa-settings-section' });
        section.appendChild(h('h3', { text: 'Agent behaviour' }));
        // Models: the orchestrator and every agent role are each an endpoint profile + model, possibly on different providers.
        const orchModel = routePicker({ profile: settings.orchestrator_profile, model: settings.orchestrator_model, blank: 'Main endpoint',
            withMain: false, label: 'Orchestrator', placeholder: 'empty = the endpoint\'s default model' });
        const orchProfile = orchModel.select;
        const subModel = routePicker({ profile: settings.subagent_profile, model: settings.subagent_model, blank: 'Same endpoint as the chat',
            label: 'Agent', placeholder: 'empty = the endpoint\'s fast model, else the chat model' });
        const subProfile = subModel.select;
        // Multi-provider fallback chain: tried in order after the primary fails (global, every chat).
        const fbStart = (settings.fallback_chain && settings.fallback_chain.length) ? settings.fallback_chain
            : (settings.fallback_model ? [{ profile: settings.fallback_profile || 'default', model: settings.fallback_model }] : []);
        const fbChain = chainEditor(fbStart, { label: 'Fallback', max: 8, addText: 'Add fallback model',
            emptyText: 'No fallback chain: a failed model ends the step (helpers still retry on the chat’s model).' });
        const fbRetries = h('input', {
            type: 'number', min: '0', max: '10',
            value: settings.fallback_after_retries != null ? settings.fallback_after_retries : 3,
            disabled: !isAdmin,
        });
        const roleList = (config.routes && config.routes.roles) || [];
        const roleRows = {};
        const roleBox = h('details', { class: 'pa-agent-roles' }, [h('summary', { text: 'Different model per agent role' })]);
        roleList.forEach(function (role) {
            const entry = (settings.subagent_roles || {})[role.id] || {};
            const pick = routePicker({ profile: entry.profile, model: entry.model, blank: 'Default agent', label: role.label,
                placeholder: 'empty = default agent\'s model' });
            roleRows[role.id] = { profile: pick.select, model: pick.input };
            roleBox.appendChild(field(role.label, pick.el));
        });
        if (roleList.length && Object.keys(settings.subagent_roles || {}).length) roleBox.open = true;
        const routeNote = h('div', { class: 'pa-muted pa-route-note' });
        function renderRouteNote(routes) {
            clear(routeNote);
            if (!routes || !routes.orchestrator) return;
            const routeText = function (r) {
                if (!r) return '–';
                if (isAdminUser() && r.label) return r.label;
                return formatModelDisplay(r.model || '', r.profile, { aliasName: r.alias_name }) || r.label || '–';
            };
            routeNote.appendChild(h('div', { text: 'Effective for a new chat — Orchestrator: ' + routeText(routes.orchestrator) + ' (' + routes.orchestrator.source + ')' }));
            const agents = routes.agents || {};
            routeNote.appendChild(h('div', { text: 'Subagents: ' + (agents.default ? routeText(agents.default) + ' (' + agents.default.source + ')' : '–') }));
            const judge = routes.judge;
            routeNote.appendChild(h('div', { text: 'Backprop judge: ' + (judge ? routeText(judge) + ' (' + judge.source + ')' : 'off') }));
            const fbList = routes.orchestrator_chain || (routes.fallback ? [routes.fallback] : []);
            const fbAfter = (state.config && state.config.settings && state.config.settings.fallback_after_retries != null)
                ? state.config.settings.fallback_after_retries : 3;
            routeNote.appendChild(h('div', {
                text: 'Orchestrator fallbacks (after ' + fbAfter + ' failed ' + (Number(fbAfter) === 1 ? 'retry' : 'retries') + '): '
                    + (fbList.length ? fbList.map(routeText).join(' → ') : 'off'),
            }));
            roleList.forEach(function (role) {
                const route = agents[role.id];
                if (route && route.source.indexOf('role ') === 0) routeNote.appendChild(h('div', { text: role.label + ': ' + routeText(route) }));
            });
            routeNote.appendChild(h('div', { text: 'Each chat can override Orchestrator, Subagents, and Backprop Judge independently in the composer (including custom aliases).' }));
        }
        renderRouteNote(config.routes);
        const effort = h('select', { class: 'pa-select', disabled: !isAdmin });
        [['high', 'High (default)'], ['medium', 'Medium'], ['low', 'Low'], ['off', 'Off / provider default']].forEach(function (pair) { effort.appendChild(h('option', { value: pair[0], text: pair[1] })); });
        effort.value = settings.reasoning_effort || 'high';
        const shellOn = h('input', { type: 'checkbox', checked: settings.shell_enabled !== false, disabled: !isAdmin });
        const permission = h('select', { class: 'pa-select', disabled: !isAdmin });
        [['auto', 'Auto-run: jobs, models and commands run without asking (default)'], ['smart', 'Smart: local and sandboxed work runs, the rest asks'], ['ask', 'Ask before every action']].forEach(function (pair) { permission.appendChild(h('option', { value: pair[0], text: pair[1] })); });
        permission.value = settings.permission_default || 'auto';
        const workMode = h('select', { class: 'pa-select', disabled: !isAdmin });
        [['baller', 'Baller mode on (default)'], ['semi', 'Baller off, check in at key decisions'], ['interactive', 'Baller off, check in at every step']].forEach(function (pair) { workMode.appendChild(h('option', { value: pair[0], text: pair[1] })); });
        workMode.value = settings.work_mode_default || 'baller';
        // Operator rules: per action group (and single tools) "ask first" or "run without asking" above every chat.
        const POLICY_GROUPS = [
            ['jobs', 'Bio-model jobs and model runs'], ['code', 'Code in the sandbox or shell'],
            ['notebook', 'Notebook edits and cells'], ['cli', 'Phonos CLI with the user\'s account'],
            ['web', 'Clicking and typing on outside websites'], ['page', 'Clicking and typing in the Phonos page'],
            ['server', 'Other server changes'], ['irreversible', 'Steps that cannot be undone (deletes, removals)'],
        ];
        const currentPolicy = settings.tool_policy || {};
        const policySelects = {};
        const policyRows = POLICY_GROUPS.map(function (pair) {
            const select = h('select', { class: 'pa-select', disabled: !isAdmin, 'aria-label': pair[1] });
            const choices = pair[0] === 'irreversible'
                ? [['chat', 'Always ask (default)'], ['auto', 'Run without asking – cannot be undone']]
                : [['chat', 'Follow the chat\'s level'], ['ask', 'Always ask first'], ['auto', 'Always run without asking']];
            choices.forEach(function (c) { select.appendChild(h('option', { value: c[0], text: c[1] })); });
            select.value = currentPolicy[pair[0]] || 'chat';
            policySelects[pair[0]] = select;
            return field(pair[1], select);
        });
        const groupKeys = POLICY_GROUPS.map(function (p) { return p[0]; });
        const toolRules = h('input', {
            type: 'text', disabled: !isAdmin, spellcheck: 'false',
            placeholder: 'e.g. run_command=ask, notebook_run=auto',
            value: Object.keys(currentPolicy).filter(function (k) { return groupKeys.indexOf(k) < 0; })
                .map(function (k) { return k + '=' + currentPolicy[k]; }).join(', '),
        });
        const LEVELS = [['smart', 'Smart'], ['ask', 'Ask everything'], ['auto', 'Auto-run'], ['ui_pilot', 'UI Pilot (and Baller)']];
        const allowedLevels = settings.user_levels && settings.user_levels.length ? settings.user_levels : LEVELS.map(function (l) { return l[0]; });
        const levelChecks = {};
        const levelBox = h('div', { class: 'pa-settings-actions' }, LEVELS.map(function (pair) {
            const box = h('input', { type: 'checkbox', checked: allowedLevels.indexOf(pair[0]) >= 0, disabled: !isAdmin });
            levelChecks[pair[0]] = box;
            return h('label', { class: 'pa-check' }, [box, h('span', { text: pair[1] })]);
        }));
        const policyBox = h('details', { class: 'pa-agent-roles' }, [
            h('summary', { text: 'Operator rules: what asks first and what runs by itself' }),
            h('p', { class: 'pa-muted', text: 'These rules override the level each chat picks, for every user. "Follow the chat\'s level" keeps today\'s behaviour.' }),
        ].concat(policyRows).concat([
            field('Single tools', toolRules, 'tool_name=ask or tool_name=auto, comma separated; a tool rule beats its group.'),
            h('p', { class: 'pa-field-label', text: 'Levels non-admin users may pick' }),
            levelBox,
            h('p', { class: 'pa-muted', text: 'A chat on a level that is not allowed falls back to the default for new chats (or Ask everything). Administrators can always pick every level.' }),
        ]));
        if (Object.keys(currentPolicy).length || (settings.user_levels && settings.user_levels.length)) policyBox.open = true;
        function readPolicy() {
            const out = {};
            groupKeys.forEach(function (k) { out[k] = policySelects[k].value; });
            const bad = [];
            toolRules.value.split(',').map(function (x) { return x.trim(); }).filter(Boolean).forEach(function (item) {
                const m = /^([a-z0-9_]+)\s*=\s*(ask|auto|chat)$/i.exec(item);
                if (m) out[m[1].toLowerCase()] = m[2].toLowerCase(); else bad.push(item);
            });
            if (bad.length) throw new Error('Not a tool rule: ' + bad.join(', ') + ' (use tool_name=ask or tool_name=auto).');
            return out;
        }
        function readLevels() {
            const chosen = LEVELS.map(function (l) { return l[0]; }).filter(function (k) { return levelChecks[k].checked; });
            if (!chosen.length) throw new Error('Allow at least one level for users.');
            return chosen.length === LEVELS.length ? [] : chosen;
        }
        const showProvider = h('input', { type: 'checkbox', checked: !!settings.show_provider, disabled: !isAdmin });
        const hindsightOn = h('input', { type: 'checkbox', checked: settings.hindsight_review !== 'off', disabled: !isAdmin });
        const hindsightModel = routePicker({ profile: settings.hindsight_profile, model: settings.hindsight_model, blank: 'Reviewer agent route',
            label: 'Judge', placeholder: 'empty = Reviewer role (or a model / alias:<id>)' });
        const hindsightProfile = hindsightModel.select;
        const heavySteps = h('input', { type: 'number', min: '1', max: '40', step: '1', value: settings.hindsight_heavy_steps || 4, disabled: !isAdmin });
        const maxLoops = h('input', { type: 'number', min: '1', max: '4', step: '1', value: settings.hindsight_max_loops || 2, disabled: !isAdmin });

        // Admin Harness2 Lessons & Propose-Probe-Compose drawer
        const lessonsHost = h('div', { class: 'pa-muted', text: 'Open to load Harness² lessons…' });
        const proposeOut = h('pre', { class: 'pa-approval-code', hidden: true });
        const h2Box = h('details', { class: 'pa-agent-roles' }, [
            h('summary', { text: 'Harness² continual lessons & Propose–Probe–Compose' }),
            lessonsHost,
            proposeOut,
        ]);
        if (isAdmin) {
            let loadedH2 = false;
            async function loadH2() {
                clear(lessonsHost);
                lessonsHost.appendChild(h('span', { class: 'pa-muted', text: 'Loading lessons…' }));
                try {
                    const data = await api('GET', '/harness/lessons');
                    clear(lessonsHost);
                    const rows = data.lessons || [];
                    const actions = h('div', { class: 'pa-settings-actions' }, [
                        button('Propose prompt diff (Harness²)', 'pa-btn pa-btn-sm', async function () {
                            proposeOut.hidden = false;
                            proposeOut.textContent = 'Running Harness² Propose–Probe–Compose…';
                            try {
                                const res = await api('POST', '/harness/propose', {});
                                proposeOut.textContent = (res.notes || '') + (res.diff ? ('\n\n' + res.diff) : '');
                            } catch (err) { proposeOut.textContent = err.message; }
                        }),
                        rows.length ? button('Clear all lessons', 'pa-btn pa-btn-sm', async function () {
                            if (!window.confirm('Clear all stored Harness² lessons?')) return;
                            await api('DELETE', '/harness/lessons');
                            loadH2();
                        }) : null,
                    ]);
                    lessonsHost.appendChild(actions);
                    if (!rows.length) {
                        lessonsHost.appendChild(h('p', { class: 'pa-muted', text: 'No lessons recorded yet. Recurring findings and verified feedback-loop fixes appear here.' }));
                        return;
                    }
                    const ul = h('ul', { class: 'pa-hindsight-list' });
                    rows.forEach(function (r) {
                        const del = button('×', 'pa-btn pa-btn-sm', async function () {
                            await api('DELETE', '/harness/lessons/' + r.id);
                            loadH2();
                        });
                        const tag = '[' + (r.confidence || 'low') + ' · hits:' + (r.hits || 1) + (r.source === 'harness2_contrast' ? ' · verified contrast' : '') + (r.active ? ' · active' : '') + '] ';
                        const undo = r.history && r.history !== '[]' ? button('Undo revision', 'pa-btn pa-btn-sm', async function () {
                            try { await api('POST', '/harness/lessons/' + r.id + '/undo', { expected: r.lesson }); loadH2(); }
                            catch (err) { showError(err.message); }
                        }) : null;
                        ul.appendChild(h('li', {}, [h('span', { text: tag + r.lesson + ' (when: ' + r.cue + ') ' + (r.conflicts ? r.conflicts + ' conflicts ' : '') }), undo, del]));
                    });
                    lessonsHost.appendChild(ul);
                } catch (err) {
                    clear(lessonsHost);
                    lessonsHost.appendChild(h('span', { class: 'pa-error', text: err.message }));
                }
            }
            h2Box.addEventListener('toggle', function () { if (h2Box.open && !loadedH2) { loadedH2 = true; loadH2(); } });
        }
        const contextChars = h('input', { type: 'number', min: '8000', max: '2000000', step: '1000', value: settings.context_chars || 160000, disabled: !isAdmin });
        const backgroundOn = h('input', { type: 'checkbox', checked: settings.background_runs !== 'off', disabled: !isAdmin });
        const summaryOn = h('input', { type: 'checkbox', checked: settings.chat_summary !== 'off', disabled: !isAdmin });
        const libraryOn = h('input', { type: 'checkbox', checked: settings.library_context !== 'off', disabled: !isAdmin });
        const status = h('span', { class: 'pa-muted' });
        section.appendChild(h('div', { class: 'pa-settings-form' }, [
            field('Orchestrator (chat default)', orchModel.el),
            field('Default helper agent', subModel.el),
            h('div', { class: 'pa-field' }, [
                h('span', { class: 'pa-field-label', text: 'Fallback chain (any provider, tried in order)' }),
                fbChain.el,
                h('span', { class: 'pa-field-hint', text: 'Used by the orchestrator, helpers and Team Leads after their own alias chain. A missing model or a rejected key moves on at once; overloads, rate limits, timeouts and 5xx errors retry first.' }),
            ]),
            field('Retries before moving on', fbRetries, 'Retries the current model this many times on overload, rate limits, timeouts or 5xx errors before the next model in the chain (default: 3).'),
            roleBox,
            routeNote,
            field('Default thinking effort', effort, 'Sent as reasoning_effort; endpoints that do not support it are retried without it.'),
            h('label', { class: 'pa-check' }, [shellOn, h('span', { text: 'Enable code execution in Pandora' })]),
            h('p', { class: 'pa-muted', text: shell.available ? 'Phonos Shell: available on this server.' : ('Phonos Shell: ' + (shell.reason || 'not available')) }),
            field('Default for new chats', permission, 'Used when a user has not picked their own level.'),
            field('Baller mode for new chats', workMode, 'Users switch it off per chat; the simple interface hides the switch.'),
            policyBox,
            h('label', { class: 'pa-check' }, [showProvider, h('span', { text: 'Show endpoint and provider names to non-admin users (off: they see model names / aliases only)' })]),
            h('p', { class: 'pa-field-label', text: 'Backpropagation judge (finish → beginning) & heavy-task feedback loop' }),
            h('label', { class: 'pa-check' }, [hindsightOn, h('span', { text: 'An independent judge model audits each finished turn backwards (finish → root cause → request) and drives a feedback loop on heavy tasks' })]),
            field('Judge (separate from orchestrator & agents)', hindsightModel.el),
            h('div', { class: 'pa-field-row' }, [
                field('Heavy-task threshold (tool steps)', heavySteps, 'Turns at or above this step count (or using subagents / Baller) trigger multi-round feedback loops.'),
                field('Max feedback loops on heavy tasks', maxLoops, 'Bounded 1–4 revision rounds with convergence guard and Harness² contrast learning.'),
            ]),
            isAdmin ? h2Box : null,
            field('Context budget (characters)', contextChars, 'Older turns are left out (tool calls and results stay paired) when a chat grows beyond this. ~4 characters ≈ 1 token.'),
            h('p', { class: 'pa-field-label', text: 'Long-horizon work' }),
            h('label', { class: 'pa-check' }, [backgroundOn, h('span', { text: 'Background runs: a turn keeps working when the page is closed or reloaded (Stop still stops it)' })]),
            h('label', { class: 'pa-check' }, [summaryOn, h('span', { text: 'Chat summaries: condense turns that leave the history window into a running summary' })]),
            h('label', { class: 'pa-check' }, [libraryOn, h('span', { text: 'Library context: add matching passages from the paper library to each turn' })]),
            h('div', { class: 'pa-settings-actions' }, [
                button('Save', 'pa-btn pa-btn-primary', async function () {
                    status.textContent = 'Saving…';
                    try {
                        const roles = {};
                        Object.keys(roleRows).forEach(function (id) {
                            const row = roleRows[id];
                            if (row.profile.value || row.model.value.trim()) roles[id] = { profile: row.profile.value, model: row.model.value.trim() };
                        });
                        const data = await api('PUT', '/settings', {
                            orchestrator_profile: orchProfile.value, orchestrator_model: orchModel.input.value.trim(),
                            subagent_profile: subProfile.value, subagent_model: subModel.input.value.trim(), subagent_roles: roles,
                            fallback_chain: fbChain.value(),
                            fallback_after_retries: Number(fbRetries.value !== '' ? fbRetries.value : 3),
                            reasoning_effort: effort.value, shell_enabled: shellOn.checked, permission_default: permission.value,
                            work_mode_default: workMode.value, show_provider: showProvider.checked,
                            tool_policy: readPolicy(), user_levels: readLevels(),
                            hindsight_review: hindsightOn.checked ? 'on' : 'off',
                            hindsight_profile: hindsightProfile.value, hindsight_model: hindsightModel.input.value.trim(),
                            hindsight_heavy_steps: Number(heavySteps.value || 4),
                            hindsight_max_loops: Number(maxLoops.value || 2),
                            context_chars: contextChars.value,
                            background_runs: backgroundOn.checked ? 'on' : 'off',
                            chat_summary: summaryOn.checked ? 'auto' : 'off',
                            library_context: libraryOn.checked ? 'auto' : 'off',
                        });
                        state.config.settings = data.settings;
                        if (data.routes) { state.config.routes = data.routes; renderRouteNote(data.routes); }
                        status.textContent = 'Saved.';
                        renderPrefControls();
                        renderModelPicker();
                        renderSubPicker();
                        renderJudgePicker();
            renderHeliosPicker();
                    } catch (err) { status.textContent = err.message; }
                }, 'check'),
                status,
            ]),
        ]));
        return section;
    }

    async function refreshSettings() {
        await loadConfig();
        renderPrefControls();
        if (state.stageEls.panels && state.stageEls.panels.settings) renderSettingsPanel(state.stageEls.panels.settings);
    }

    function renderDisabledBanner() {
        const host = state.stageEls.banner;
        if (!host) return;
        clear(host);
        const config = state.config || {};
        const settings = config.settings || {};
        let dismissed = false;
        try { dismissed = sessionStorage.getItem('phonos-agent-banner-off') === '1'; } catch (err) { /* ignore */ }
        host.hidden = dismissed || !!settings.enabled || !(config.user && config.user.is_admin);
        if (host.hidden) return;
        host.appendChild(icon('warn', 16));
        host.appendChild(h('span', { text: 'Pandora is off for users; only administrators see it. Configure and test an endpoint, then switch it on.' }));
        if (state.tab !== 'settings') {
            host.appendChild(button('Set up', 'pa-btn pa-btn-sm', function () { openSetup(); }));
        }
        const dismiss = button('', 'pa-icon-btn', function () {
            try { sessionStorage.setItem('phonos-agent-banner-off', '1'); } catch (err) { /* ignore */ }
            host.hidden = true;
        }, 'close');
        dismiss.setAttribute('aria-label', 'Hide this notice');
        host.appendChild(dismiss);
    }

    // ---------------------------------------------------------------------
    // cowork: workspace (files the assistant may change) + change log
    // ---------------------------------------------------------------------
    function formatBytes(n) {
        n = Number(n || 0);
        if (n < 1024) return n + ' B';
        if (n < 1024 * 1024) return (n / 1024).toFixed(1) + ' KB';
        return (n / 1024 / 1024).toFixed(1) + ' MB';
    }

    function askAbout(text) {
        setTab('chat');
        if (state.stageEls.input) {
            state.stageEls.input.value = text;
            focusComposer();
        }
    }

    // The Project page's Graph tab hands a prompt to the Pandora embedded in the same page.
    window.addEventListener('message', function (event) {
        if (event.origin !== window.location.origin || !event.data || event.data.type !== 'phonos-agent-ask') return;
        const text = String(event.data.text || '').slice(0, 2000);
        let tries = 0;
        (function put() {
            if (state.stageEls.input) { askAbout(text); return; }
            if ((tries += 1) < 30) setTimeout(put, 200);   // the composer renders after the first load
        })();
    });

    function openWorkspaceFile(path) {
        state.wsFile = { path: path };
        const parts = String(path || '').split('/');
        parts.pop();
        state.wsPath = parts.join('/');
        setTab('workspace');
    }

    async function renderWorkspacePanel(host) {
        clear(host);
        const wrap = h('div', { class: 'pa-ws' });
        host.appendChild(wrap);
        const head = h('div', { class: 'pa-panel-head' }, [
            h('div', {}, [
                h('h2', { text: currentProject() ? 'Project files · ' + currentProject().name + ' / copilot' : 'Personal workspace' }),
                h('p', { class: 'pa-muted', text: currentProject()
                    ? 'The project\'s copilot/ folder. Files Pandora writes here become project files (visible in the project\'s Files, usable as job inputs); every change is logged and can be undone. Chats are saved to chat/*.mxt, database imports to database-imports/.'
                    : 'Your private Pandora folder (no project selected). Pick a project in the sidebar to work on its models, outputs and databases.' }),
            ]),
        ]);
        wrap.appendChild(head);
        const toolbar = h('div', { class: 'pa-ws-toolbar' });
        const crumbs = h('div', { class: 'pa-ws-crumbs' });
        const usage = h('span', { class: 'pa-muted pa-ws-usage' });
        const fileInput = h('input', { type: 'file', multiple: true, hidden: true });
        fileInput.addEventListener('change', async function () {
            if (!fileInput.files || !fileInput.files.length) return;
            const form = new FormData();
            form.append('path', state.wsPath || '');
            Array.prototype.forEach.call(fileInput.files, function (f) { form.append('files', f); });
            try {
                if (projectQuery()) form.append('project_id', String((state.chat && state.chat.project_id) || state.projectId));
                const response = await fetch('/api/agent/workspace/upload', { method: 'POST', credentials: 'same-origin', headers: { 'X-CSRF-Token': CSRF }, body: form });
                const data = await response.json().catch(function () { return {}; });
                if (!response.ok) throw new Error(data.message || 'Upload failed');
            } catch (err) { showError(err.message); }
            fileInput.value = '';
            renderWorkspacePanel(host);
        });
        toolbar.appendChild(crumbs);
        toolbar.appendChild(h('div', { class: 'pa-ws-actions' }, [
            button('New file', 'pa-btn pa-btn-sm', async function () {
                const name = window.prompt('File name (e.g. analysis/plot.py)', (state.wsPath ? state.wsPath + '/' : '') + 'untitled.md');
                if (!name) return;
                try {
                    await api('PUT', '/workspace/file', projectPayload({ path: name, content: '' }));
                    openWorkspaceFile(name);
                } catch (err) { showError(err.message); }
            }, 'plus'),
            button('New folder', 'pa-btn pa-btn-sm', async function () {
                const name = window.prompt('Folder name', state.wsPath ? state.wsPath + '/' : '');
                if (!name) return;
                try { await api('POST', '/workspace/folder', projectPayload({ path: name })); state.wsPath = name.replace(/\/+$/, ''); renderWorkspacePanel(host); }
                catch (err) { showError(err.message); }
            }, 'folder'),
            button('Upload', 'pa-btn pa-btn-sm', function () { fileInput.click(); }, 'upload'),
            (state.config && state.config.shell && state.config.shell.available && window.PhonosShell)
                ? button('Terminal', 'pa-btn pa-btn-sm', function () { window.PhonosShell.open(); }, 'terminal') : null,
            button('', 'pa-icon-btn', function () { renderWorkspacePanel(host); }, 'refresh'),
            fileInput,
        ]));
        wrap.appendChild(toolbar);
        const body = h('div', { class: 'pa-ws-body' });
        const tree = h('div', { class: 'pa-ws-tree' });
        const editor = h('div', { class: 'pa-ws-editor' });
        body.appendChild(tree);
        body.appendChild(editor);
        wrap.appendChild(body);
        wrap.appendChild(usage);
        const changesHost = h('div', { class: 'pa-ws-changes' });
        wrap.appendChild(changesHost);

        // breadcrumbs
        const parts = (state.wsPath || '').split('/').filter(Boolean);
        crumbs.appendChild(button('workspace', 'pa-crumb', function () { state.wsPath = ''; renderWorkspacePanel(host); }, 'folder'));
        parts.forEach(function (part, index) {
            crumbs.appendChild(h('span', { class: 'pa-crumb-sep', text: '/' }));
            const target = parts.slice(0, index + 1).join('/');
            crumbs.appendChild(button(part, 'pa-crumb', function () { state.wsPath = target; renderWorkspacePanel(host); }));
        });
        try { localStorage.setItem('phonos-agent-ws-path', state.wsPath || ''); } catch (err) { /* ignore */ }

        let listing;
        try {
            listing = await api('GET', '/workspace?path=' + encodeURIComponent(state.wsPath || '') + projectQuery());
        } catch (err) {
            if (state.wsPath) { state.wsPath = ''; return renderWorkspacePanel(host); }
            tree.appendChild(h('p', { class: 'pa-muted', text: err.message }));
            return;
        }
        if (listing.usage) usage.textContent = listing.usage.files + ' files · ' + formatBytes(listing.usage.bytes) + ' of ' + formatBytes(listing.usage.limit_bytes);
        if (state.wsPath) {
            tree.appendChild(button('..', 'pa-ws-item is-dir', function () {
                state.wsPath = parts.slice(0, -1).join('/');
                renderWorkspacePanel(host);
            }, 'folder'));
        }
        if (!listing.entries.length) {
            tree.appendChild(h('p', { class: 'pa-muted pa-ws-empty', text: 'Empty. Ask Pandora to draft a script or report, upload files, or import a project file (“copy this file into my workspace”).' }));
        }
        listing.entries.forEach(function (entry) {
            const item = button('', 'pa-ws-item ' + (entry.type === 'dir' ? 'is-dir' : 'is-file') + (state.wsFile && state.wsFile.path === entry.path ? ' is-active' : ''), function () {
                if (entry.type === 'dir') { state.wsPath = entry.path; renderWorkspacePanel(host); }
                else { state.wsFile = { path: entry.path }; renderWorkspacePanel(host); }
            }, entry.type === 'dir' ? 'folder' : 'file');
            item.appendChild(h('span', { class: 'pa-ws-name', text: entry.name }));
            if (entry.type !== 'dir') item.appendChild(h('span', { class: 'pa-ws-size', text: formatBytes(entry.size) }));
            tree.appendChild(item);
        });

        // editor
        if (state.wsFile && state.wsFile.path) {
            renderWorkspaceEditor(editor, state.wsFile.path, function () { renderWorkspacePanel(host); });
        } else {
            editor.appendChild(h('div', { class: 'pa-ws-placeholder' }, [
                icon('folder', 28),
                h('p', { text: 'Select a file to view or edit it.' }),
                h('p', { class: 'pa-muted', text: state.config?.execution?.available
                    ? (state.chat?.project_id || state.config.execution.exec_backend === 'sandbox'
                        ? 'Pandora can run code in the isolated sandbox. Results sync back to this workspace.'
                        : 'Pandora can run code in your Phonos Shell. Results sync back to this workspace.')
                    : 'Pandora can draft code and data here. Code execution is currently unavailable.' }),
            ]));
        }
        renderChanges(changesHost, function () { renderWorkspacePanel(host); });
    }

    async function renderWorkspaceEditor(editor, path, refresh) {
        clear(editor);
        let data;
        try {
            data = await api('GET', '/workspace/file?path=' + encodeURIComponent(path) + projectQuery());
        } catch (err) {
            state.wsFile = null;
            editor.appendChild(h('p', { class: 'pa-muted', text: err.message }));
            return;
        }
        const download = h('a', { class: 'pa-btn pa-btn-sm', href: '/api/agent/workspace/file?download=1&path=' + encodeURIComponent(path) + projectQuery() }, [icon('download', 14), h('span', { text: 'Download' })]);
        const status = h('span', { class: 'pa-muted pa-ws-status' });
        const head = h('div', { class: 'pa-ws-editor-head' }, [
            h('code', { class: 'pa-ws-path', text: data.path }),
            h('span', { class: 'pa-muted', text: formatBytes(data.size) + (data.total_lines != null ? ' · ' + data.total_lines + ' lines' : '') }),
            status,
        ]);
        editor.appendChild(head);
        if (data.binary) {
            editor.appendChild(h('p', { class: 'pa-muted', text: 'Binary file — download it to open.' }));
            editor.appendChild(h('div', { class: 'pa-ws-editor-actions' }, [download]));
            return;
        }
        const area = h('textarea', { class: 'pa-ws-textarea', spellcheck: 'false', 'aria-label': 'File content' });
        area.value = data.content || '';
        if (data.truncated) status.textContent = 'Large file: only the beginning is shown; saving is disabled.';
        area.addEventListener('input', function () { status.textContent = 'Unsaved changes'; });
        area.addEventListener('keydown', function (event) {
            if ((event.ctrlKey || event.metaKey) && event.key === 's') { event.preventDefault(); save(); }
        });
        async function save() {
            if (data.truncated) return;
            status.textContent = 'Saving…';
            try {
                await api('PUT', '/workspace/file', projectPayload({ path: data.path, content: area.value }));
                status.textContent = 'Saved · undo is in Changes';
                const changes = editor.parentNode && editor.parentNode.parentNode && editor.parentNode.parentNode.querySelector('.pa-ws-changes');
                if (changes) renderChanges(changes, refresh);
            } catch (err) { status.textContent = err.message; }
        }
        editor.appendChild(area);
        const saveBtn = button('Save', 'pa-btn pa-btn-primary pa-btn-sm', save, 'save');
        saveBtn.disabled = !!data.truncated;
        editor.appendChild(h('div', { class: 'pa-ws-editor-actions' }, [
            saveBtn,
            download,
            button('Ask Pandora', 'pa-btn pa-btn-sm', function () {
                askAbout('Look at the workspace file ' + data.path + ' and ');
            }, 'spark'),
            button('Delete', 'pa-btn pa-btn-sm pa-btn-danger', async function () {
                if (!window.confirm('Delete ' + data.path + '? You can undo this in Changes.')) return;
                try { await api('DELETE', '/workspace/file', projectPayload({ path: data.path })); state.wsFile = null; refresh(); }
                catch (err) { showError(err.message); }
            }, 'trash'),
        ]));
    }

    async function renderChanges(host, refresh) {
        clear(host);
        let data;
        try { data = await api('GET', '/changes' + projectQuery('?')); } catch (err) { return; }
        const changes = data.changes || [];
        const details = h('details', { class: 'pa-changes', open: changes.length ? true : null });
        details.appendChild(h('summary', {}, [icon('undo', 14), h('strong', { text: 'Changes' }), h('span', { class: 'pa-muted', text: changes.length ? changes.length + ' recent' : 'none yet' })]));
        const table = h('div', { class: 'pa-changes-list' });
        changes.slice(0, 60).forEach(function (change) {
            const what = !change.before_exists ? 'created' : (!change.after_exists ? 'deleted' : 'changed');
            const row = h('div', { class: 'pa-change-row' + (change.reverted_at ? ' is-reverted' : '') }, [
                h('span', { class: 'pa-change-what is-' + what, text: what }),
                button(change.path, 'pa-link-btn pa-change-path', function () { if (change.after_exists) openWorkspaceFile(change.path); }),
                h('span', { class: 'pa-muted', text: (change.tool || '').replace(/_/g, ' ') }),
                h('span', { class: 'pa-muted', text: relativeTime(change.created_at) }),
            ]);
            if (change.reverted_at) row.appendChild(h('span', { class: 'pa-muted', text: 'undone' }));
            else if (change.undoable) {
                row.appendChild(button('Undo', 'pa-btn pa-btn-sm', async function () {
                    try { await api('POST', '/changes/' + change.id + '/revert', projectPayload({})); refresh(); }
                    catch (err) { showError(err.message); }
                }, 'undo'));
            }
            table.appendChild(row);
        });
        details.appendChild(table);
        host.appendChild(details);
    }

    // ---------------------------------------------------------------------
    // cowork: memory notes
    // ---------------------------------------------------------------------
    async function renderMemoryPanel(host) {
        clear(host);
        host.appendChild(h('div', { class: 'pa-panel-head' }, [
            h('div', {}, [
                h('h2', { text: 'Memory' }),
                h('p', { class: 'pa-muted', text: 'Notes Pandora keeps across chats — protocols, preferences, project facts. Pinned notes are always in its context; it reads the others when relevant. Only you can see them.' }),
            ]),
        ]));
        const search = h('input', { type: 'search', class: 'pa-input-line', placeholder: 'Search notes…' });
        const list = h('div', { class: 'pa-notes' });
        const editorHost = h('div', { class: 'pa-note-editor' });
        host.appendChild(h('div', { class: 'pa-notes-toolbar' }, [
            search,
            button('New note', 'pa-btn pa-btn-primary pa-btn-sm', function () { editNote(null); }, 'plus'),
        ]));
        host.appendChild(h('div', { class: 'pa-notes-body' }, [list, editorHost]));

        async function load() {
            clear(list);
            let data;
            try { data = await api('GET', '/notes?q=' + encodeURIComponent(search.value || '') + projectQuery('&')); }
            catch (err) { list.appendChild(h('p', { class: 'pa-muted', text: err.message })); return; }
            const notes = data.notes || [];
            if (!notes.length) list.appendChild(h('p', { class: 'pa-muted', text: search.value ? 'No matching notes.' : 'No notes yet. Ask “remember that we use 50 mM HEPES pH 7.4 for this project”.' }));
            notes.forEach(function (note) {
                const item = button('', 'pa-note-item' + (note.pinned ? ' is-pinned' : ''), function () { editNote(note.id); });
                item.appendChild(h('strong', { text: (note.pinned ? '📌 ' : '') + note.title }));
                item.appendChild(h('span', { class: 'pa-muted', text: (note.preview || '').slice(0, 140) }));
                if ((note.tags || []).length) item.appendChild(h('span', { class: 'pa-note-tags', text: note.tags.map(function (t) { return '#' + t; }).join(' ') }));
                list.appendChild(item);
            });
        }

        async function editNote(noteId) {
            clear(editorHost);
            let note = { title: '', content: '', tags: [], pinned: false };
            if (noteId) {
                try { note = (await api('GET', '/notes/' + noteId)).note; } catch (err) { showError(err.message); return; }
            }
            const title = h('input', { type: 'text', class: 'pa-input-line', placeholder: 'Title', value: note.title || '' });
            const content = h('textarea', { class: 'pa-ws-textarea pa-note-content', placeholder: 'What should Pandora remember?' });
            content.value = note.content || '';
            const tags = h('input', { type: 'text', class: 'pa-input-line', placeholder: 'tags, comma separated', value: (note.tags || []).join(', ') });
            const pinned = h('input', { type: 'checkbox', checked: !!note.pinned });
            const everywhere = h('input', { type: 'checkbox', checked: !!note.everywhere });
            const status = h('span', { class: 'pa-muted' });
            editorHost.appendChild(field('Title', title));
            editorHost.appendChild(field('Content', content));
            editorHost.appendChild(field('Tags', tags));
            editorHost.appendChild(h('label', { class: 'pa-check' }, [pinned, h('span', { text: 'Pin: always include in Pandora\'s context' })]));
            editorHost.appendChild(h('label', { class: 'pa-check' }, [everywhere, h('span', { text: 'Use in every project (off: only here). Pandora itself can never turn this on.' })]));
            editorHost.appendChild(h('div', { class: 'pa-settings-actions' }, [
                button('Save', 'pa-btn pa-btn-primary', async function () {
                    try {
                        const payload = { title: title.value, content: content.value, tags: tags.value, pinned: pinned.checked, everywhere: everywhere.checked };
                        const data = noteId ? await api('PUT', '/notes/' + noteId, payload) : await api('POST', '/notes', projectPayload(payload));
                        noteId = data.note.id;
                        status.textContent = 'Saved.';
                        load();
                    } catch (err) { status.textContent = err.message; }
                }, 'check'),
                noteId ? button('Delete', 'pa-btn pa-btn-danger', async function () {
                    if (!window.confirm('Delete this note?')) return;
                    try { await api('DELETE', '/notes/' + noteId); clear(editorHost); load(); }
                    catch (err) { status.textContent = err.message; }
                }, 'trash') : null,
                status,
            ]));
        }
        let timer = null;
        search.addEventListener('input', function () { clearTimeout(timer); timer = setTimeout(load, 250); });
        load();
    }

    // ---------------------------------------------------------------------
    // shared navigation
    // ---------------------------------------------------------------------
    // ---------------------------------------------------------------------
    // artifacts
    // ---------------------------------------------------------------------
    const ARTIFACT_ICONS = { agent_graph: 'graph', markdown: 'file', csv: 'list', json: 'file', svg: 'spark', html: 'external', mermaid: 'spark', code: 'terminal', pdb: 'cube', cif: 'cube', fasta: 'file', smiles: 'cube', sdf: 'cube', text: 'file', image: 'spark', trajectory: 'cube', simulation: 'spark', metrics: 'list' };

    // Mol* is large: load it the first time a structure is shown.
    let molstarLoading = null;
    function ensureMolstar() {
        if (window.PhonosViewer && window.PDBeMolstarPlugin) return Promise.resolve();
        if (molstarLoading) return molstarLoading;
        const addScript = function (src) {
            return new Promise(function (resolve, reject) {
                const el = document.createElement('script');
                el.src = src;
                el.onload = resolve;
                el.onerror = function () { reject(new Error('Could not load ' + src)); };
                document.head.appendChild(el);
            });
        };
        const css = document.createElement('link');
        css.rel = 'stylesheet';
        css.href = 'https://cdn.jsdelivr.net/npm/pdbe-molstar@3.11.0/build/pdbe-molstar.css';
        document.head.appendChild(css);
        molstarLoading = addScript('https://cdn.jsdelivr.net/npm/pdbe-molstar@3.11.0/build/pdbe-molstar-plugin.js')
            .then(function () { return window.PhonosViewer ? null : addScript('/static/js/phonos_viewer.js'); });
        return molstarLoading;
    }

    function renderStructure(item) {
        const kind = item.kind;
        const wrap = h('div', { class: 'pa-art-3d' });
        const stage = h('div', { class: 'pa-art-3d-stage', 'data-phonos-viewer': '1' });
        const note = h('p', { class: 'pa-muted pa-art-3d-note', text: 'Loading the 3D viewer…' });
        wrap.appendChild(stage);
        wrap.appendChild(note);
        const format = kind === 'cif' ? 'mmcif' : (kind === 'sdf' ? 'sdf' : 'pdb');
        ensureMolstar().then(function () {
            if (!document.body.contains(stage)) return;
            const viewer = window.PhonosViewer.create(stage, { visualStyle: kind === 'sdf' ? 'ball-and-stick' : 'cartoon' });
            return Promise.resolve(viewer.loadData(String(item.content || ''), format)).then(function () { note.remove(); });
        }).catch(function (err) {
            note.textContent = 'The 3D viewer could not load (' + (err && err.message ? err.message : 'offline') + '). The file is shown as text below.';
            wrap.appendChild(h('pre', { class: 'pa-art-code', text: String(item.content || '').slice(0, 200000) }));
        });
        return wrap;
    }

    // SMILES lists are drawn by the server (RDKit) as SVG images.
    function renderMolecules(item) {
        const lines = String(item.content || '').split(/\r?\n/).map(function (l) { return l.trim(); }).filter(Boolean).slice(0, 48);
        const grid = h('div', { class: 'pa-art-mols' });
        lines.forEach(function (line) {
            const parts = line.split(/\s+/);
            const smiles = parts[0];
            const name = parts.slice(1).join(' ');
            grid.appendChild(h('figure', { class: 'pa-art-mol' }, [
                h('img', { alt: name || smiles, loading: 'lazy', src: '/api/agent/depict?smiles=' + encodeURIComponent(smiles) }),
                h('figcaption', { text: name || smiles }),
            ]));
        });
        if (!lines.length) grid.appendChild(h('p', { class: 'pa-muted', text: 'No molecules.' }));
        return grid;
    }

    // ---------------------------------------------------------------------
    // simulation artifacts: trajectory viewer, run summary, metrics
    // ---------------------------------------------------------------------
    const TRAJ_ELEMENT_COLORS = { C: '#8ecae6', N: '#4dabf7', O: '#ef476f', H: '#f1f3f5', S: '#ffd166', P: '#ff9f1c', F: '#63e6be', CL: '#63e6be', BR: '#b197fc', I: '#b197fc' };

    function parseTrajectoryPreview(content) {
        const text = String(content || '');
        const frames = [];
        let meta = [];
        const trimmed = text.trim();
        if (trimmed.charAt(0) === '{' || trimmed.charAt(0) === '[') {
            try {
                const data = JSON.parse(trimmed);
                let raw = Array.isArray(data) ? data : (data.frames || data.models || data.trajectory || data.coords || []);
                if (raw && !Array.isArray(raw)) raw = [raw];
                (raw || []).forEach(function (fr) {
                    let coords = [];
                    if (Array.isArray(fr)) {
                        if (fr.length === 3 && typeof fr[0] === 'number') coords = [fr];
                        else coords = fr.map(function (p) {
                            if (p && typeof p === 'object') return p.coords || p.xyz || p.position || [p.x, p.y, p.z];
                            return p;
                        });
                    } else if (fr && typeof fr === 'object') {
                        const src = fr.coords || fr.positions || fr.xyz || fr.atoms || [];
                        coords = src.map(function (p) {
                            if (p && typeof p === 'object' && !Array.isArray(p)) return p.coords || p.xyz || p.position || [p.x, p.y, p.z];
                            return p;
                        });
                    }
                    const clean = [];
                    coords.forEach(function (p) {
                        if (p && p.length >= 3 && isFinite(p[0]) && isFinite(p[1]) && isFinite(p[2])) clean.push([Number(p[0]), Number(p[1]), Number(p[2])]);
                    });
                    if (clean.length) frames.push(clean);
                });
                if (data && Array.isArray(data.meta)) {
                    meta = data.meta.map(function (m) {
                        if (typeof m === 'string') return m.toUpperCase();
                        return String((m && (m.element || m.name)) || 'C').toUpperCase().charAt(0);
                    });
                }
                if (frames.length) return { frames: frames, meta: meta, format: 'json' };
            } catch (err) { /* fall through to PDB/XYZ */ }
        }
        const blocks = text.match(/^MODEL\b[\s\S]*?^ENDMDL\b/gmi);
        const pdbBlocks = blocks && blocks.length ? blocks : (/^(ATOM|HETATM)/m.test(text) ? [text] : []);
        if (pdbBlocks.length) {
            pdbBlocks.forEach(function (block) {
                const coords = [];
                const els = [];
                block.split(/\r?\n/).forEach(function (line) {
                    if (line.indexOf('ATOM') !== 0 && line.indexOf('HETATM') !== 0) return;
                    const x = parseFloat(line.slice(30, 38));
                    const y = parseFloat(line.slice(38, 46));
                    const z = parseFloat(line.slice(46, 54));
                    if (!isFinite(x) || !isFinite(y) || !isFinite(z)) return;
                    coords.push([x, y, z]);
                    if (!meta.length) {
                        const nm = (line.slice(12, 16) || '').trim();
                        let el = (line.slice(76, 78) || '').trim();
                        if (!el) el = nm.replace(/[^A-Za-z]/g, '').charAt(0) || 'C';
                        els.push(el.toUpperCase());
                    }
                });
                if (coords.length) {
                    frames.push(coords);
                    if (!meta.length && els.length) meta = els;
                }
            });
            if (frames.length) return { frames: frames, meta: meta, format: 'pdb' };
        }
        const lines = text.split(/\r?\n/);
        let i = 0;
        while (i < lines.length) {
            const n = parseInt((lines[i] || '').trim(), 10);
            if (!isFinite(n) || n <= 0 || i + 2 + n > lines.length) { i += 1; continue; }
            const start = i + 2;
            const coords = [];
            const els = [];
            let ok = true;
            for (let k = 0; k < n; k += 1) {
                const parts = (lines[start + k] || '').trim().split(/\s+/);
                if (parts.length < 4) { ok = false; break; }
                const x = parseFloat(parts[parts.length - 3]);
                const y = parseFloat(parts[parts.length - 2]);
                const z = parseFloat(parts[parts.length - 1]);
                if (!isFinite(x) || !isFinite(y) || !isFinite(z)) { ok = false; break; }
                coords.push([x, y, z]);
                els.push((parts[0] || 'C').toUpperCase());
            }
            if (ok && coords.length) {
                frames.push(coords);
                if (!meta.length) meta = els;
                i = start + n;
            } else {
                i = start;
            }
        }
        return { frames: frames, meta: meta, format: frames.length ? 'xyz' : 'text' };
    }

    function trajectoryAxes(frame) {
        const ranges = [0, 0, 2];
        [0, 1, 2].forEach(function (ax) {
            let lo = Infinity, hi = -Infinity;
            frame.forEach(function (p) { lo = Math.min(lo, p[ax]); hi = Math.max(hi, p[ax]); });
            ranges[ax] = isFinite(hi - lo) ? hi - lo : 0;
        });
        const order = [0, 1, 2].sort(function (a, b) { return ranges[b] - ranges[a]; });
        return [order[0], order[1]];
    }

    function trajectorySvgMarkup(frame, meta, axes, height) {
        const w = 420, hPx = height || 260, pad = 18;
        const ax = axes[0], ay = axes[1];
        let minX = Infinity, maxX = -Infinity, minY = Infinity, maxY = -Infinity;
        frame.forEach(function (p) {
            minX = Math.min(minX, p[ax]); maxX = Math.max(maxX, p[ax]);
            minY = Math.min(minY, p[ay]); maxY = Math.max(maxY, p[ay]);
        });
        if (!isFinite(minX)) return '';
        const spanX = Math.max(maxX - minX, 1e-6);
        const spanY = Math.max(maxY - minY, 1e-6);
        const scale = Math.min((w - 2 * pad) / spanX, (hPx - 2 * pad) / spanY);
        const offX = (w - spanX * scale) / 2;
        const offY = (hPx - spanY * scale) / 2;
        const labels = ['x', 'y', 'z'];
        const parts = [
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 ' + w + ' ' + hPx + '" width="' + w + '" height="' + hPx + '" class="pa-traj-svg">',
            '<rect x="0" y="0" width="' + w + '" height="' + hPx + '" rx="10" fill="#14171c"/>',
        ];
        for (let g = 1; g < 4; g += 1) {
            const gx = pad + (w - 2 * pad) * g / 4;
            const gy = pad + (hPx - 2 * pad) * g / 4;
            parts.push('<line x1="' + gx.toFixed(1) + '" y1="' + pad + '" x2="' + gx.toFixed(1) + '" y2="' + (hPx - pad) + '" stroke="rgba(255,255,255,0.06)"/>');
            parts.push('<line x1="' + pad + '" y1="' + gy.toFixed(1) + '" x2="' + (w - pad) + '" y2="' + gy.toFixed(1) + '" stroke="rgba(255,255,255,0.06)"/>');
        }
        frame.forEach(function (p, idx) {
            const el = String((meta && meta[idx]) || 'C').toUpperCase();
            const color = TRAJ_ELEMENT_COLORS[el] || '#adb5bd';
            const cx = offX + (p[ax] - minX) * scale;
            const cy = hPx - (offY + (p[ay] - minY) * scale);
            const r = el === 'H' ? 1.6 : 2.6;
            parts.push('<circle cx="' + cx.toFixed(1) + '" cy="' + cy.toFixed(1) + '" r="' + r + '" fill="' + color + '" fill-opacity="0.9"/>');
        });
        parts.push('<text x="' + pad + '" y="' + (hPx - 5) + '" fill="#8f887d" font-size="10">' + labels[ax] + ' →</text>');
        parts.push('<text x="5" y="' + (pad + 10) + '" fill="#8f887d" font-size="10">' + labels[ay] + ' ↑</text>');
        parts.push('</svg>');
        return parts.join('');
    }

    function renderTrajectoryArtifact(content, title, isFull) {
        const parsed = parseTrajectoryPreview(content);
        if (!parsed.frames.length) {
            return h('div', { class: 'pa-traj-wrap' }, [
                h('p', { class: 'pa-muted', text: 'No coordinate frames could be previewed. Showing raw content.' }),
                h('pre', { class: 'pa-art-code', text: String(content || '').slice(0, 200000) }),
            ]);
        }
        const frames = parsed.frames;
        const nAtoms = Math.max.apply(null, frames.slice(0, 8).map(function (f) { return f.length; }));
        const axes = trajectoryAxes(frames[0]);
        let idx = 0;
        let timer = null;
        const stage = h('div', { class: 'pa-traj-stage' });
        const draw = function () {
            stage.innerHTML = trajectorySvgMarkup(frames[idx], parsed.meta, axes, isFull ? 320 : 180);
            if (frameLabel) frameLabel.textContent = 'Frame ' + (idx + 1) + ' / ' + frames.length;
        };
        const frameLabel = h('span', { class: 'pa-traj-frame-label pa-muted', text: 'Frame 1 / ' + frames.length });
        const wrap = h('div', { class: 'pa-traj-wrap' }, [
            h('div', { class: 'pa-sim-chips' }, [
                h('span', { class: 'pa-sim-chip', text: frames.length + ' frame(s)' }),
                h('span', { class: 'pa-sim-chip', text: nAtoms + ' atom(s)' }),
                h('span', { class: 'pa-sim-chip', text: (parsed.format || 'trajectory').toUpperCase() }),
                h('span', { class: 'pa-sim-chip', text: 'view: ' + ['x', 'y', 'z'][axes[0]] + '/' + ['x', 'y', 'z'][axes[1]] + ' projection' }),
            ]),
            stage,
        ]);
        if (isFull && frames.length > 1) {
            const slider = h('input', { type: 'range', min: '0', max: String(frames.length - 1), value: '0', class: 'pa-traj-slider', 'aria-label': 'Trajectory frame' });
            slider.addEventListener('input', function () { idx = parseInt(slider.value, 10) || 0; draw(); });
            const playBtn = h('button', { type: 'button', class: 'pa-btn pa-btn-sm', text: 'Play' });
            playBtn.addEventListener('click', function () {
                if (timer) { clearInterval(timer); timer = null; playBtn.textContent = 'Play'; return; }
                playBtn.textContent = 'Pause';
                timer = setInterval(function () {
                    idx = (idx + 1) % frames.length;
                    slider.value = String(idx);
                    draw();
                }, 280);
            });
            wrap.appendChild(h('div', { class: 'pa-traj-controls' }, [playBtn, slider, frameLabel]));
        } else if (frames.length > 1) {
            wrap.appendChild(h('div', { class: 'pa-traj-controls' }, [frameLabel, h('span', { class: 'pa-muted', text: '· open the artifact to step through frames' })]));
        }
        draw();
        return wrap;
    }

    function _simStatusTone(status) {
        const s = String(status || '').toLowerCase();
        if (s === 'completed') return 'is-completed';
        if (s === 'failed' || s === 'timed_out') return 'is-failed';
        if (s === 'cancelled') return 'is-cancelled';
        if (s === 'running') return 'is-running';
        return 'is-prepared';
    }

    function _metricEntries(obj, limit) {
        const out = [];
        Object.keys(obj || {}).forEach(function (k) {
            const v = obj[k];
            if (v == null || typeof v === 'object') return;
            out.push([k, v]);
        });
        return out.slice(0, limit || 18);
    }

    function _formatMetricValue(v) {
        if (typeof v === 'boolean') return v ? 'yes' : 'no';
        if (typeof v === 'number') {
            if (!isFinite(v)) return String(v);
            if (Math.abs(v) >= 1000 || (Math.abs(v) > 0 && Math.abs(v) < 0.001)) return v.toExponential(3);
            return String(Math.round(v * 1e4) / 1e4);
        }
        return String(v);
    }

    function renderSimulationArtifact(content, title, isFull) {
        let doc = null;
        try { doc = JSON.parse(String(content || '')); } catch (err) { doc = null; }
        if (!doc || typeof doc !== 'object') {
            return renderJsonArtifact(content, isFull);
        }
        const metrics = (doc.metrics && typeof doc.metrics === 'object') ? doc.metrics : {};
        const params = (doc.params && typeof doc.params === 'object') ? doc.params : {};
        const warnings = [].concat(doc.warnings || (doc.results && doc.results.warnings) || []);
        const wrap = h('div', { class: 'pa-sim-wrap' });
        wrap.appendChild(h('div', { class: 'pa-sim-head' }, [
            h('span', { class: 'pa-sim-badge ' + _simStatusTone(doc.status), text: String(doc.status || 'unknown') }),
            h('span', { class: 'pa-sim-chip', text: String(doc.engine || 'engine') }),
            doc.simulation_id ? h('span', { class: 'pa-sim-chip pa-sim-mono', text: String(doc.simulation_id) }) : null,
            doc.finished_at ? h('span', { class: 'pa-muted', text: 'finished ' + String(doc.finished_at) }) : null,
        ]));
        if (doc.title) wrap.appendChild(h('div', { class: 'pa-sim-subtitle', text: String(doc.title) }));
        const entries = _metricEntries(metrics, isFull ? 24 : 6);
        if (entries.length) {
            const grid = h('div', { class: 'pa-metrics-grid' });
            entries.forEach(function (pair) {
                grid.appendChild(h('div', { class: 'pa-metric-card' }, [
                    h('span', { class: 'pa-metric-key', text: pair[0] }),
                    h('strong', { class: 'pa-metric-val', text: _formatMetricValue(pair[1]) }),
                ]));
            });
            wrap.appendChild(h('h4', { class: 'pa-sim-section-title', text: 'Metrics' }));
            wrap.appendChild(grid);
        }
        if (isFull && Object.keys(params).length) {
            const pgrid = h('div', { class: 'pa-sim-params' });
            _metricEntries(params, 16).forEach(function (pair) {
                pgrid.appendChild(h('span', { class: 'pa-sim-param' }, [
                    h('span', { class: 'pa-muted', text: pair[0] + ': ' }),
                    h('span', { text: _formatMetricValue(pair[1]) }),
                ]));
            });
            if (pgrid.childNodes.length) {
                wrap.appendChild(h('h4', { class: 'pa-sim-section-title', text: 'Parameters' }));
                wrap.appendChild(pgrid);
            }
        }
        if (warnings.length) {
            const wlist = h('ul', { class: 'pa-sim-warnings' });
            warnings.slice(0, isFull ? 20 : 3).forEach(function (w) { wlist.appendChild(h('li', { text: String(w) })); });
            wrap.appendChild(h('h4', { class: 'pa-sim-section-title', text: 'Warnings' }));
            wrap.appendChild(wlist);
        }
        if (isFull && doc.results && doc.results.stdout_tail) {
            wrap.appendChild(h('details', { class: 'pa-sim-details' }, [
                h('summary', { text: 'Sandbox stdout tail' }),
                h('pre', { class: 'pa-art-code', text: String(doc.results.stdout_tail).slice(0, 12000) }),
            ]));
        }
        if (isFull) {
            wrap.appendChild(h('details', { class: 'pa-sim-details' }, [
                h('summary', { text: 'Raw simulation record (JSON)' }),
                h('div', { class: 'pa-sim-raw' }, [renderJsonArtifact(content, true)]),
            ]));
        }
        return wrap;
    }

    function renderMetricsArtifact(content, title, isFull) {
        let doc = null;
        try { doc = JSON.parse(String(content || '')); } catch (err) { doc = null; }
        if (!doc || typeof doc !== 'object' || Array.isArray(doc)) {
            return renderJsonArtifact(content, isFull);
        }
        const wrap = h('div', { class: 'pa-metrics-wrap' });
        const scalarKeys = [];
        Object.keys(doc).forEach(function (k) {
            const v = doc[k];
            if (v == null || typeof v === 'object') return;
            if (k === 'warnings' || k === 'top_bitstrings') return;
            scalarKeys.push([k, v]);
        });
        if (scalarKeys.length) {
            const grid = h('div', { class: 'pa-metrics-grid' });
            scalarKeys.slice(0, isFull ? 30 : 8).forEach(function (pair) {
                const isConv = pair[0] === 'converged';
                grid.appendChild(h('div', { class: 'pa-metric-card' + (isConv ? (pair[1] ? ' is-good' : ' is-bad') : '') }, [
                    h('span', { class: 'pa-metric-key', text: pair[0] }),
                    h('strong', { class: 'pa-metric-val', text: _formatMetricValue(pair[1]) }),
                ]));
            });
            wrap.appendChild(grid);
        }
        const series = Array.isArray(doc.rmsd_a) ? doc.rmsd_a : (Array.isArray(doc.probabilities) ? null : null);
        if (series && series.length > 1) {
            const vals = series.map(Number).filter(isFinite);
            if (vals.length > 1) {
                let min = Math.min.apply(null, vals), max = Math.max.apply(null, vals);
                const w = 460, hPx = 150, pad = 14;
                const span = Math.max(max - min, 1e-6);
                const pts = vals.map(function (v, i) {
                    const x = pad + (w - 2 * pad) * i / (vals.length - 1);
                    const y = hPx - pad - (hPx - 2 * pad) * (v - min) / span;
                    return x.toFixed(1) + ',' + y.toFixed(1);
                }).join(' ');
                const plot = h('div', { class: 'pa-metrics-plot' });
                plot.innerHTML = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 ' + w + ' ' + hPx + '" width="' + w + '" height="' + hPx + '" class="pa-sim-svg">' +
                    '<rect width="' + w + '" height="' + hPx + '" rx="10" fill="#14171c"/>' +
                    '<polyline fill="none" stroke="#22d3ee" stroke-width="2" points="' + pts + '"/>' +
                    '<text x="' + pad + '" y="12" fill="#8f887d" font-size="10">RMSD (Å) · min ' + min.toFixed(3) + ' · max ' + max.toFixed(3) + '</text></svg>';
                wrap.appendChild(h('h4', { class: 'pa-sim-section-title', text: 'RMSD trace' }));
                wrap.appendChild(plot);
            }
        }
        if (Array.isArray(doc.top_rmsf_residues) && doc.top_rmsf_residues.length && isFull) {
            const tbl = h('table', { class: 'pa-art-table' }, [
                h('thead', {}, [h('tr', {}, [h('th', { text: 'Residue' }), h('th', { text: 'RMSF (Å)' })])]),
            ]);
            const tb = h('tbody', {});
            doc.top_rmsf_residues.slice(0, 15).forEach(function (r) {
                tb.appendChild(h('tr', {}, [
                    h('td', { text: String(r.residue || r.resname || '') }),
                    h('td', { class: 'is-num', text: _formatMetricValue(r.rmsf_a != null ? r.rmsf_a : r.rmsf) }),
                ]));
            });
            tbl.appendChild(tb);
            wrap.appendChild(h('h4', { class: 'pa-sim-section-title', text: 'Top flexible residues' }));
            wrap.appendChild(h('div', { class: 'pa-art-table-wrap' }, [tbl]));
        }
        if (Array.isArray(doc.warnings) && doc.warnings.length) {
            const wlist = h('ul', { class: 'pa-sim-warnings' });
            doc.warnings.slice(0, isFull ? 20 : 3).forEach(function (w) { wlist.appendChild(h('li', { text: String(w) })); });
            wrap.appendChild(h('h4', { class: 'pa-sim-section-title', text: 'Warnings' }));
            wrap.appendChild(wlist);
        }
        if (isFull) {
            wrap.appendChild(h('details', { class: 'pa-sim-details' }, [
                h('summary', { text: 'Raw metrics JSON' }),
                h('div', { class: 'pa-sim-raw' }, [renderJsonArtifact(content, true)]),
            ]));
        }
        return wrap;
    }

    function utf8Base64(text) {
        try { return btoa(unescape(encodeURIComponent(String(text || '')))); } catch (err) { return ''; }
    }

    function parseCsv(text) {
        const rows = [];
        const lines = String(text || '').replace(/\r\n?/g, '\n').split('\n').filter(function (l) { return l.trim() !== ''; });
        if (!lines.length) return rows;
        const sep = (lines[0].split('\t').length > lines[0].split(',').length) ? '\t' : ',';
        lines.slice(0, 2000).forEach(function (line) {
            const out = [];
            let cur = '';
            let quoted = false;
            for (let i = 0; i < line.length; i += 1) {
                const ch = line[i];
                if (quoted) {
                    if (ch === '"' && line[i + 1] === '"') { cur += '"'; i += 1; }
                    else if (ch === '"') quoted = false;
                    else cur += ch;
                } else if (ch === '"') quoted = true;
                else if (ch === sep) { out.push(cur); cur = ''; }
                else cur += ch;
            }
            out.push(cur);
            rows.push(out);
        });
        return rows;
    }

    function isHeliosArtifact(item) {
        if (!item) return false;
        if (item.source === 'helios') return true;
        if (String(item.note || '').indexOf('[helios]') >= 0) return true;
        return /^Helios\s*[·:\-]/i.test(String(item.title || ''));
    }

    function renderCodeBlock(content, isCode) {
        const pre = h('pre', { class: 'pa-art-code' + (isCode ? ' is-code' : '') });
        const lines = String(content || '').split('\n');
        lines.slice(0, 5000).forEach(function (line, index) {
            pre.appendChild(h('span', { class: 'pa-art-line' }, [
                h('span', { class: 'pa-art-ln', text: String(index + 1) }),
                document.createTextNode(line + '\n'),
            ]));
        });
        if (lines.length > 5000) pre.appendChild(document.createTextNode('… ' + (lines.length - 5000) + ' more lines (download for the full file)'));
        return pre;
    }

    // Zero-CDN Apple-HIG SVG renderer for Mermaid flowcharts / graphs / sequence diagrams.
    function renderMermaidSvg(src) {
        const text = String(src || '').trim();
        const lines = text.split('\n').map(function (l) { return l.trim(); }).filter(function (l) { return l && !l.startsWith('%%'); });
        if (!lines.length) return null;
        const head = lines[0];
        const esc = function (s) {
            return String(s || '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
        };
        if (/^sequenceDiagram\b/i.test(head)) {
            const actors = [];
            const addActor = function (a) { const id = a.trim(); if (id && actors.indexOf(id) < 0) actors.push(id); return id; };
            const msgs = [];
            lines.slice(1).forEach(function (line) {
                const pm = line.match(/^(?:participant|actor)\s+([^\s]+)(?:\s+as\s+(.+))?$/i);
                if (pm) { addActor(pm[1]); return; }
                const mm = line.match(/^([^\s:-]+)\s*(--?>>?|--?>)\s*([^\s:]+)\s*:\s*(.+)$/);
                if (mm) {
                    addActor(mm[1]); addActor(mm[3]);
                    msgs.push({ from: mm[1], to: mm[3], dashed: mm[2].startsWith('--'), label: mm[4].trim() });
                }
            });
            if (!actors.length || !msgs.length) return null;
            const colW = 170;
            const w = Math.max(460, actors.length * colW + 40);
            const hPx = Math.max(160, 96 + msgs.length * 46);
            const parts = [
                '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 ' + w + ' ' + hPx + '" width="' + w + '" height="' + hPx + '" style="max-width:100%;height:auto;font-family:-apple-system,BlinkMacSystemFont,sans-serif">',
                '<defs><marker id="m-arr" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse"><path d="M0,1 L10,5 L0,9 z" fill="#0A84FF"/></marker></defs>',
            ];
            actors.forEach(function (a, i) {
                const cx = 20 + i * colW + colW / 2;
                parts.push('<line x1="' + cx + '" y1="54" x2="' + cx + '" y2="' + (hPx - 18) + '" stroke="rgba(255,255,255,0.14)" stroke-dasharray="4 4"/>');
                parts.push('<rect x="' + (cx - 64) + '" y="16" width="128" height="36" rx="10" fill="#242426" stroke="rgba(255,255,255,0.16)"/>');
                parts.push('<text x="' + cx + '" y="39" text-anchor="middle" fill="#F5F5F7" font-size="12.5" font-weight="600">' + esc(a.slice(0, 18)) + '</text>');
            });
            msgs.forEach(function (m, idx) {
                const y = 84 + idx * 44;
                const x1 = 20 + actors.indexOf(m.from) * colW + colW / 2;
                const x2 = 20 + actors.indexOf(m.to) * colW + colW / 2;
                const dx = x2 >= x1 ? -6 : 6;
                parts.push('<line x1="' + x1 + '" y1="' + y + '" x2="' + (x2 + dx) + '" y2="' + y + '" stroke="#0A84FF" stroke-width="1.75"' + (m.dashed ? ' stroke-dasharray="5 4"' : '') + ' marker-end="url(#m-arr)"/>');
                parts.push('<text x="' + ((x1 + x2) / 2) + '" y="' + (y - 7) + '" text-anchor="middle" fill="#AEAEB2" font-size="11.5">' + esc(m.label.slice(0, 36)) + '</text>');
            });
            parts.push('</svg>');
            return parts.join('');
        }
        if (/^(?:flowchart|graph)\s+(TD|TB|LR|RL|BT)\b/i.test(head)) {
            const dir = (head.match(/\b(TD|TB|LR|RL|BT)\b/i) || ['', 'TD'])[1].toUpperCase();
            const horiz = dir === 'LR' || dir === 'RL';
            const nodes = {};
            const order = [];
            const edges = [];
            const parseNode = function (raw) {
                const s = raw.trim().replace(/;$/, '');
                const m = s.match(/^([A-Za-z0-9_.-]+)\s*(?:\[\s*"?([^\]"]+)"?\s*\]|\(\s*"?([^)"]+)"?\s*\)|\{\s*"?([^}"]+)"?\s*\}|\(\(\s*"?([^)"]+)"?\s*\)\))?$/);
                if (!m) return null;
                const id = m[1];
                const label = (m[2] || m[3] || m[4] || m[5] || id).trim();
                const shape = m[4] ? 'diamond' : (m[3] || m[5] ? 'pill' : 'rect');
                if (!nodes[id]) { nodes[id] = { id: id, label: label, shape: shape }; order.push(id); }
                else if (label !== id) { nodes[id].label = label; nodes[id].shape = shape; }
                return id;
            };
            lines.slice(1).forEach(function (line) {
                if (/^(?:subgraph|end|classDef|class|style|linkStyle)\b/i.test(line)) return;
                const em = line.match(/^(.+?)\s*(?:-->|--\s+([^>-]+?)\s*-->|==>|-.->|--\|([^|]+)\|-->)\s*(.+)$/);
                if (em) {
                    const a = parseNode(em[1]);
                    const b = parseNode(em[4]);
                    if (a && b) edges.push({ from: a, to: b, label: (em[2] || em[3] || '').trim() });
                } else {
                    parseNode(line);
                }
            });
            if (!order.length) return null;
            // Topological layering
            const indeg = {};
            const adj = {};
            order.forEach(function (id) { indeg[id] = 0; adj[id] = []; });
            edges.forEach(function (e) { adj[e.from].push(e.to); indeg[e.to] = (indeg[e.to] || 0) + 1; });
            const rank = {};
            const q = order.filter(function (id) { return indeg[id] === 0; });
            if (!q.length) q.push(order[0]);
            q.forEach(function (id) { rank[id] = 0; });
            const visited = new Set();
            let qi = 0;
            while (qi < q.length) {
                const u = q[qi++];
                if (visited.has(u)) continue;
                visited.add(u);
                (adj[u] || []).forEach(function (v) {
                    rank[v] = Math.max(rank[v] || 0, (rank[u] || 0) + 1);
                    q.push(v);
                });
            }
            order.forEach(function (id) { if (rank[id] == null) rank[id] = 0; });
            const layers = {};
            order.forEach(function (id) { (layers[rank[id]] = layers[rank[id]] || []).push(id); });
            const maxLayer = Math.max.apply(null, Object.keys(layers).map(Number));
            const maxCol = Math.max.apply(null, Object.keys(layers).map(function (k) { return layers[k].length; }));
            const nodeW = 164, nodeH = 44, gapX = 48, gapY = 58, pad = 28;
            const pos = {};
            Object.keys(layers).forEach(function (lk) {
                const l = Number(lk);
                const arr = layers[lk];
                arr.forEach(function (id, idx) {
                    const offset = (maxCol - arr.length) / 2;
                    if (horiz) {
                        pos[id] = { x: pad + l * (nodeW + gapX), y: pad + (idx + offset) * (nodeH + gapY) };
                    } else {
                        pos[id] = { x: pad + (idx + offset) * (nodeW + gapX), y: pad + l * (nodeH + gapY) };
                    }
                });
            });
            const svgW = horiz ? pad * 2 + (maxLayer + 1) * nodeW + maxLayer * gapX : pad * 2 + maxCol * nodeW + (maxCol - 1) * gapX;
            const svgH = horiz ? pad * 2 + maxCol * nodeH + (maxCol - 1) * gapY : pad * 2 + (maxLayer + 1) * nodeH + maxLayer * gapY;
            const parts = [
                '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 ' + svgW + ' ' + svgH + '" width="' + svgW + '" height="' + svgH + '" style="max-width:100%;height:auto;font-family:-apple-system,BlinkMacSystemFont,sans-serif">',
                '<defs><marker id="f-arr" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="6" markerHeight="6" orient="auto"><path d="M0,1 L10,5 L0,9 z" fill="#64D2FF"/></marker></defs>',
            ];
            edges.forEach(function (e) {
                const a = pos[e.from], b = pos[e.to];
                if (!a || !b) return;
                const x1 = horiz ? a.x + nodeW : a.x + nodeW / 2;
                const y1 = horiz ? a.y + nodeH / 2 : a.y + nodeH;
                const x2 = horiz ? b.x - 3 : b.x + nodeW / 2;
                const y2 = horiz ? b.y + nodeH / 2 : b.y - 3;
                const mx = (x1 + x2) / 2, my = (y1 + y2) / 2;
                const d = horiz
                    ? 'M ' + x1 + ' ' + y1 + ' C ' + mx + ' ' + y1 + ', ' + mx + ' ' + y2 + ', ' + x2 + ' ' + y2
                    : 'M ' + x1 + ' ' + y1 + ' C ' + x1 + ' ' + my + ', ' + x2 + ' ' + my + ', ' + x2 + ' ' + y2;
                parts.push('<path d="' + d + '" fill="none" stroke="rgba(100,210,255,0.68)" stroke-width="1.75" marker-end="url(#f-arr)"/>');
                if (e.label) {
                    parts.push('<rect x="' + (mx - 38) + '" y="' + (my - 10) + '" width="76" height="18" rx="9" fill="#1C1C1E" stroke="rgba(255,255,255,0.12)"/>');
                    parts.push('<text x="' + mx + '" y="' + (my + 3) + '" text-anchor="middle" fill="#AEAEB2" font-size="10.5">' + esc(e.label.slice(0, 14)) + '</text>');
                }
            });
            order.forEach(function (id, idx) {
                const n = nodes[id], p = pos[id];
                const rx = n.shape === 'pill' ? 22 : (n.shape === 'diamond' ? 14 : 11);
                const stroke = idx === 0 ? '#0A84FF' : (n.shape === 'diamond' ? '#FF9F0A' : 'rgba(255,255,255,0.18)');
                const fill = idx === 0 ? 'rgba(10,132,255,0.18)' : (n.shape === 'diamond' ? 'rgba(255,159,10,0.14)' : '#242426');
                parts.push('<rect x="' + p.x + '" y="' + p.y + '" width="' + nodeW + '" height="' + nodeH + '" rx="' + rx + '" fill="' + fill + '" stroke="' + stroke + '" stroke-width="1.35"/>');
                parts.push('<text x="' + (p.x + nodeW / 2) + '" y="' + (p.y + nodeH / 2 + 4.5) + '" text-anchor="middle" fill="#F5F5F7" font-size="12" font-weight="600">' + esc(n.label.slice(0, 22)) + '</text>');
            });
            parts.push('</svg>');
            return parts.join('');
        }
        return null;
    }

    function renderMermaidArtifact(content, title, isFull) {
        const svg = renderMermaidSvg(content);
        if (!svg) return renderCodeBlock(content, true);
        const imgWrap = h('div', { class: 'pa-art-figure pa-art-mermaid-svg' }, [
            h('img', { alt: title || 'Mermaid diagram', src: 'data:image/svg+xml;base64,' + utf8Base64(svg) }),
        ]);
        if (!isFull) return imgWrap;
        const srcWrap = h('div', { hidden: true }, [renderCodeBlock(content, true)]);
        const btnDiag = h('button', { type: 'button', class: 'pa-seg-btn is-active', text: 'Diagram' });
        const btnSrc = h('button', { type: 'button', class: 'pa-seg-btn', text: 'Source' });
        btnDiag.addEventListener('click', function () {
            btnDiag.classList.add('is-active'); btnSrc.classList.remove('is-active');
            imgWrap.hidden = false; srcWrap.hidden = true;
        });
        btnSrc.addEventListener('click', function () {
            btnSrc.classList.add('is-active'); btnDiag.classList.remove('is-active');
            imgWrap.hidden = true; srcWrap.hidden = false;
        });
        return h('div', { class: 'pa-art-mermaid' }, [
            h('div', { class: 'pa-art-subbar' }, [h('div', { class: 'pa-seg' }, [btnDiag, btnSrc])]),
            imgWrap,
            srcWrap,
        ]);
    }

    function renderCsvArtifact(content, isFull) {
        const rows = parseCsv(content);
        if (!rows.length) return h('p', { class: 'pa-muted', text: 'Empty table.' });
        const head = rows[0];
        const bodyRows = rows.slice(1);
        const numRe = /^-?\d+(\.\d+)?([eE]-?\d+)?$/;
        let sortCol = -1;
        let sortDir = 1;
        let query = '';

        const countBadge = h('span', { class: 'pa-art-stat-pill', text: bodyRows.length.toLocaleString() + ' rows · ' + head.length + ' cols' });
        const tbody = h('tbody');
        const theadRow = h('tr');

        const drawRows = function () {
            clear(tbody);
            const q = query.trim().toLowerCase();
            let filtered = q ? bodyRows.filter(function (row) {
                return row.some(function (cell) { return String(cell || '').toLowerCase().indexOf(q) >= 0; });
            }) : bodyRows.slice();
            if (sortCol >= 0) {
                filtered.sort(function (a, b) {
                    const va = String(a[sortCol] == null ? '' : a[sortCol]).trim();
                    const vb = String(b[sortCol] == null ? '' : b[sortCol]).trim();
                    const na = numRe.test(va) ? parseFloat(va) : NaN;
                    const nb = numRe.test(vb) ? parseFloat(vb) : NaN;
                    if (!isNaN(na) && !isNaN(nb)) return (na - nb) * sortDir;
                    return va.localeCompare(vb) * sortDir;
                });
            }
            countBadge.textContent = (q ? filtered.length.toLocaleString() + ' / ' : '') + bodyRows.length.toLocaleString() + ' rows · ' + head.length + ' cols';
            filtered.slice(0, isFull ? 2000 : 12).forEach(function (row) {
                tbody.appendChild(h('tr', {}, head.map(function (_, i) {
                    const value = row[i] == null ? '' : row[i];
                    return h('td', { class: numRe.test(String(value).trim()) ? 'is-num' : '', text: value });
                })));
            });
        };

        head.forEach(function (cell, idx) {
            const th = h('th', { class: isFull ? 'is-sortable' : '', text: cell });
            if (isFull) {
                th.addEventListener('click', function () {
                    if (sortCol === idx) sortDir = -sortDir;
                    else { sortCol = idx; sortDir = 1; }
                    theadRow.querySelectorAll('th').forEach(function (el, i) {
                        el.classList.toggle('is-sort-asc', i === sortCol && sortDir === 1);
                        el.classList.toggle('is-sort-desc', i === sortCol && sortDir === -1);
                    });
                    drawRows();
                });
            }
            theadRow.appendChild(th);
        });
        drawRows();

        const table = h('table', { class: 'pa-art-table' }, [h('thead', {}, [theadRow]), tbody]);
        const tableWrap = h('div', { class: 'pa-art-table-wrap' }, [table]);
        if (!isFull) return tableWrap;

        const search = h('input', { type: 'search', class: 'pa-art-search', placeholder: 'Filter rows…', 'aria-label': 'Filter table rows' });
        search.addEventListener('input', function () { query = search.value; drawRows(); });

        // Numeric column quick summary pills (up to 3 numeric columns)
        const statPills = [];
        for (let ci = 0; ci < head.length && statPills.length < 3; ci += 1) {
            const nums = [];
            for (let ri = 0; ri < Math.min(bodyRows.length, 500); ri += 1) {
                const v = String(bodyRows[ri][ci] == null ? '' : bodyRows[ri][ci]).trim();
                if (numRe.test(v)) nums.push(parseFloat(v));
            }
            if (nums.length >= 2 && nums.length >= bodyRows.length * 0.6) {
                const mn = Math.min.apply(null, nums);
                const mx = Math.max.apply(null, nums);
                const avg = nums.reduce(function (s, x) { return s + x; }, 0) / nums.length;
                const fmt = function (n) { return Math.abs(n) >= 100 || Number.isInteger(n) ? n.toFixed(Number.isInteger(n) ? 0 : 1) : n.toPrecision(3); };
                statPills.push(h('span', { class: 'pa-art-stat-pill', text: head[ci] + ': ' + fmt(mn) + '–' + fmt(mx) + ' (μ ' + fmt(avg) + ')' }));
            }
        }
        const wrap = h('div', { class: 'pa-art-csv-explorer' }, [
            h('div', { class: 'pa-art-subbar' }, [search, countBadge].concat(statPills)),
            tableWrap,
        ]);
        if (rows.length >= 2000) wrap.appendChild(h('p', { class: 'pa-muted', text: 'Showing the first 2,000 rows. Download for the full table.' }));
        return wrap;
    }

    function renderJsonTreeNode(key, value, depth) {
        if (value === null || typeof value !== 'object') {
            const cls = value === null ? 'is-null' : (typeof value === 'number' ? 'is-num' : (typeof value === 'boolean' ? 'is-bool' : 'is-str'));
            return h('div', { class: 'pa-jt-leaf' }, [
                key !== null ? h('span', { class: 'pa-jt-key', text: key + ': ' }) : null,
                h('span', { class: 'pa-jt-val ' + cls, text: JSON.stringify(value) }),
            ]);
        }
        const isArr = Array.isArray(value);
        const keys = isArr ? value.map(function (_, i) { return i; }) : Object.keys(value);
        const det = h('details', { class: 'pa-jt-branch', open: depth < 2 });
        det.appendChild(h('summary', {}, [
            key !== null ? h('span', { class: 'pa-jt-key', text: key + ' ' }) : null,
            h('span', { class: 'pa-jt-meta', text: isArr ? ('[' + keys.length + ']') : ('{' + keys.length + '}') }),
        ]));
        const kids = h('div', { class: 'pa-jt-kids' });
        keys.slice(0, 120).forEach(function (k) {
            kids.appendChild(renderJsonTreeNode(isArr ? '[' + k + ']' : k, value[k], depth + 1));
        });
        if (keys.length > 120) kids.appendChild(h('div', { class: 'pa-muted', text: '… ' + (keys.length - 120) + ' more items' }));
        det.appendChild(kids);
        return det;
    }

    function renderJsonArtifact(content, isFull) {
        let parsed = null;
        let pretty = content;
        try { parsed = JSON.parse(content); pretty = JSON.stringify(parsed, null, 2); } catch (err) { /* show raw */ }
        if (!isFull || parsed === null || typeof parsed !== 'object') {
            return h('pre', { class: 'pa-art-code', text: pretty });
        }
        const treeWrap = h('div', { class: 'pa-jt-wrap' }, [renderJsonTreeNode(null, parsed, 0)]);
        const rawWrap = h('pre', { class: 'pa-art-code', text: pretty, hidden: true });
        const btnTree = h('button', { type: 'button', class: 'pa-seg-btn is-active', text: 'Tree' });
        const btnRaw = h('button', { type: 'button', class: 'pa-seg-btn', text: 'Pretty JSON' });
        btnTree.addEventListener('click', function () {
            btnTree.classList.add('is-active'); btnRaw.classList.remove('is-active');
            treeWrap.hidden = false; rawWrap.hidden = true;
        });
        btnRaw.addEventListener('click', function () {
            btnRaw.classList.add('is-active'); btnTree.classList.remove('is-active');
            treeWrap.hidden = true; rawWrap.hidden = false;
        });
        return h('div', { class: 'pa-art-json' }, [
            h('div', { class: 'pa-art-subbar' }, [h('div', { class: 'pa-seg' }, [btnTree, btnRaw])]),
            treeWrap,
            rawWrap,
        ]);
    }

    function renderArtifactBody(item) {
        const kind = item.kind || 'text';
        const content = String(item.content || '');
        const isFull = !!item._full;
        if (kind === 'markdown') {
            return h('div', { class: 'pa-art-doc' }, [renderMarkdown(content)]);
        }
        if (kind === 'csv') {
            return renderCsvArtifact(content, isFull);
        }
        if (kind === 'json') {
            return renderJsonArtifact(content, isFull);
        }
        if (kind === 'mermaid') {
            return renderMermaidArtifact(content, item.title, isFull);
        }
        if (kind === 'svg') {
            return h('div', { class: 'pa-art-figure' }, [h('img', { alt: item.title || 'SVG figure', src: 'data:image/svg+xml;base64,' + utf8Base64(content) })]);
        }
        if (kind === 'image') {
            if (/^data:image\/(png|jpeg|webp);base64,[A-Za-z0-9+\/=\s]+$/.test(content)) {
                return h('div', { class: 'pa-art-figure' }, [h('img', { alt: item.title || 'Image', src: content })]);
            }
            return h('p', { class: 'pa-muted', text: 'This image cannot be displayed.' });
        }
        if ((kind === 'pdb' || kind === 'cif' || kind === 'sdf') && isFull) {
            return renderStructure(item);
        }
        if (kind === 'trajectory') {
            return renderTrajectoryArtifact(content, item.title, isFull);
        }
        if (kind === 'simulation') {
            return renderSimulationArtifact(content, item.title, isFull);
        }
        if (kind === 'metrics') {
            return renderMetricsArtifact(content, item.title, isFull);
        }
        if (kind === 'smiles' && isFull) {
            return renderMolecules(item);
        }
        if (kind === 'html') {
            const frame = h('iframe', {
                class: 'pa-art-frame' + (isFull ? '' : ' is-card-preview'),
                title: item.title || 'HTML artifact',
                sandbox: '',
                referrerpolicy: 'no-referrer',
            });
            frame.srcdoc = stripLocalUrls(content);
            return frame;
        }
        return renderCodeBlock(content, kind === 'code');
    }

    // A web page may not load or link to file:// (Firefox: "Security Error: Content at … may not load or link to
    // file:///"). A model-written HTML report often points at local paths, so those references are neutralised.
    function stripLocalUrls(html) {
        return String(html || '')
            .replace(/(\s(?:href|src|action|poster|data|formaction|xlink:href)\s*=\s*)(["'])\s*file:[^"']*\2/gi, '$1$2#$2')
            .replace(/url\(\s*(["']?)\s*file:[^)]*\)/gi, 'url()');
    }

    async function fetchArtifact(uid, version) {
        const data = await api('GET', '/artifacts/' + encodeURIComponent(uid) + (version ? '?version=' + version : ''));
        return data.artifact;
    }

    function openArtifactFullscreen(item) {
        const existing = document.querySelector('.pa-art-fullscreen');
        if (existing) existing.remove();
        const close = function () {
            modal.remove();
            document.removeEventListener('keydown', onKey);
        };
        const onKey = function (ev) { if (ev.key === 'Escape') close(); };
        document.addEventListener('keydown', onKey);
        const bodyHost = h('div', { class: 'pa-art-fullscreen-body' });
        const modal = h('div', { class: 'pa-art-fullscreen', role: 'dialog', 'aria-modal': 'true', 'aria-label': item.title || 'Artifact preview' }, [
            h('div', { class: 'pa-art-fullscreen-card' }, [
                h('div', { class: 'pa-art-fullscreen-head' }, [
                    h('div', { class: 'pa-art-title' }, [
                        icon(ARTIFACT_ICONS[item.kind] || 'file', 16),
                        isHeliosArtifact(item) ? h('span', { class: 'pa-helios-badge', text: '✦ Helios' }) : null,
                        h('strong', { text: item.title || item.uid }),
                        h('span', { class: 'pa-muted', text: (item.kind_label || item.kind) + ' · v' + (item.version || 1) }),
                    ]),
                    button('Close', 'pa-btn pa-btn-sm', close, 'close'),
                ]),
                bodyHost,
            ]),
        ]);
        modal.addEventListener('click', function (ev) { if (ev.target === modal) close(); });
        bodyHost.appendChild(renderArtifactBody(Object.assign({}, item, { _full: true })));
        document.body.appendChild(modal);
    }

    function renderUnifiedDiff(diffText, meta) {
        const pre = h('div', { class: 'pa-art-diff' });
        pre.appendChild(h('div', { class: 'pa-art-diff-head' }, [
            h('strong', { text: 'Changes v' + meta.from_version + ' → v' + meta.to_version }),
            h('span', { class: 'pa-diff-add', text: '+' + (meta.added || 0) }),
            h('span', { class: 'pa-diff-del', text: '-' + (meta.removed || 0) }),
        ]));
        if (meta.summary_only || meta.truncated) {
            pre.appendChild(h('p', { class: 'pa-muted', text: (meta.summary_only ? 'Preview unavailable for binary or large revisions' : 'Partial preview') + ' · ' + formatBytes(meta.from_size) + ' → ' + formatBytes(meta.to_size) }));
            if (meta.summary_only) return pre;
        }
        if (meta.identical) {
            pre.appendChild(h('p', { class: 'pa-muted', style: 'padding: 14px;', text: 'These two versions are identical.' }));
            return pre;
        }
        const code = h('pre', { class: 'pa-art-diff-code' });
        String(diffText || '').split('\n').forEach(function (line) {
            const cls = line.startsWith('+') && !line.startsWith('+++') ? 'is-add'
                : (line.startsWith('-') && !line.startsWith('---') ? 'is-del'
                    : (line.startsWith('@@') ? 'is-hunk' : ''));
            code.appendChild(h('span', { class: 'pa-diff-line ' + cls, text: line + '\n' }));
        });
        pre.appendChild(code);
        return pre;
    }

    function inspectRuns() {
        const id = state.chat && state.chat.id;
        const dialog = h('dialog', { class: 'pa-run-dialog', 'aria-label': 'Run history' });
        const picker = h('select', { class: 'pa-select', 'aria-label': 'Select run' });
        const body = h('div', { class: 'pa-run-body' });
        const notice = h('p', { class: 'pa-muted', role: 'status' });
        dialog.appendChild(h('div', { class: 'pa-run-row' }, [
            h('strong', { text: 'Run history' }), picker, button('Close', 'pa-btn pa-btn-sm', () => dialog.close())
        ]));
        dialog.append(notice, body);
        let timer, seq = 0;
        dialog.addEventListener('close', () => { ++seq; clearTimeout(timer); dialog.remove(); });
        document.body.appendChild(dialog);
        dialog.showModal();
        if (!id) { picker.hidden = true; notice.textContent = 'Select a saved chat to see its runs.'; return; }
        const path = '/chats/' + id + '/runs';
        async function load(selected) {
            clearTimeout(timer);
            const mine = ++seq;
            try {
                const data = await api('GET', path + (selected ? '?run=' + selected : ''));
                if (mine !== seq) return;
                const run = data.run;
                if (!run) { picker.hidden = true; notice.textContent = 'No recorded runs in this chat.'; return; }
                if (!picker.options.length) data.runs.forEach(r => picker.appendChild(h('option', {
                    value: r.id, text: '#' + r.id + ' · ' + relativeTime(r.started_at)
                })));
                picker.value = String(run.id);
                clear(body);
                notice.textContent = run.status + (run.control ? ' · ' + run.control : '') + ' · ' + run.started_at;
                const stats = h('div', { class: 'pa-run-stats' });
                Object.entries(run.stats || {}).forEach(([key, value]) => stats.appendChild(h('div', {}, [
                    h('small', { text: key.replace(/_/g, ' ') }), h('strong', { text: String(value) })
                ])));
                body.appendChild(stats);
                if (data.checkpoint) body.appendChild(h('p', { text: 'Checkpoint · ' + (data.checkpoint.reason || 'saved') }));
                if (run.status === 'running') {
                    const row = h('div', { class: 'pa-run-row' }, [h('span', { text: 'Controls apply at the next step.' })]);
                    if (run.control !== 'stop') {
                        [run.control ? 'resume' : 'pause', 'stop'].forEach(action => row.appendChild(button(
                            action[0].toUpperCase() + action.slice(1), 'pa-btn pa-btn-sm', async function () {
                                clearTimeout(timer);
                                const token = ++seq;
                                row.querySelectorAll('button').forEach(b => { b.disabled = true; });
                                try { await api('POST', path + '/' + run.id + '/control', { action }); }
                                catch (err) { if (token === seq) showError(err.message); }
                                if (token === seq) load(run.id);
                            })));
                    }
                    body.appendChild(row);
                    timer = setTimeout(() => load(run.id), 2500);
                }
                body.appendChild(h('h4', { text: data.actions.length ? 'Recent actions' : 'No recorded actions' }));
                data.actions.forEach(a => {
                    const row = h('div', { class: 'pa-run-row' }, [
                        h('small', { text: 'Step ' + a.step }), h('strong', { text: a.tool }),
                        h('span', { text: [a.state, a.error_kind, a.duration_ms == null ? '' : a.duration_ms + ' ms'].filter(Boolean).join(' · ') })
                    ]);
                    (a.refs.artifacts || []).forEach(ref => row.appendChild(button('Open v' + ref.version, 'pa-btn pa-btn-sm', () => {
                        dialog.close(); frameOpen(ref.uid, ref.version);
                    })));
                    body.appendChild(row);
                });
            } catch (err) { if (mine === seq) notice.textContent = err.message; }
        }
        picker.addEventListener('change', () => load(picker.value));
        load();
    }

    function artifactToolbar(item, host, options) {
        const versions = item.versions || [];
        const bar = h('div', { class: 'pa-art-toolbar' });
        const statusSlot = h('span', { class: 'pa-art-status-slot' });
        if (versions.length > 1) {
            const select = h('select', { class: 'pa-select pa-select-sm', 'aria-label': 'Version' });
            versions.forEach(function (v) {
                select.appendChild(h('option', { value: String(v.version), text: 'v' + v.version + (v.version === item.latest_version ? ' (latest)' : '') }));
            });
            select.value = String(item.version);
            select.addEventListener('change', async function () {
                try {
                    const version = select.value;
                    const picked = await fetchArtifact(item.uid, version);
                    if (!host.contains(bar) || select.value !== version) return;
                    if (options && options.inFrame) {
                        state.frame.items = state.frame.items.map(function (x) { return x.uid === picked.uid ? picked : x; });
                    }
                    renderArtifactViewer(host, picked, options);
                } catch (err) { showError(err.message); }
            });
            bar.appendChild(select);
            const base = h('select', { class: 'pa-select pa-select-sm', 'aria-label': 'Comparison base' });
            versions.filter(v => v.version !== item.version).forEach(v => base.appendChild(h('option', { value: v.version, text: 'From v' + v.version })));
            base.value = String(item.version > 1 ? item.version - 1 : item.latest_version);
            bar.appendChild(base);
            if (item.version < item.latest_version) {
                const restore = button('Restore', 'pa-btn pa-btn-sm', async function () {
                    if (!window.confirm('Copy v' + item.version + ' into a new revision? All existing revisions will be kept.')) return;
                    restore.disabled = true;
                    try {
                        await api('POST', '/artifacts/' + encodeURIComponent(item.uid) + '/restore', { version: item.version, expected_version: item.latest_version });
                        const latest = await fetchArtifact(item.uid);
                        state.frame.items = state.frame.items.map(x => x.uid === item.uid ? latest : x);
                        if (state.frame.active === item.uid) renderFrame(true);
                        if (host.contains(bar)) renderArtifactViewer(host, latest, options);
                        if (options && options.onRestore) options.onRestore(latest);
                    } catch (err) { showError(err.message); restore.disabled = false; }
                });
                bar.appendChild(restore);
            }
            let showingDiff = false, diffToken = 0;
            base.addEventListener('change', () => { if (showingDiff) { showingDiff = false; diffBtn.click(); } });
            const diffBtn = button('Diff', 'pa-btn pa-btn-sm', async function () {
                const bodyEl = host.querySelector('.pa-art-body');
                if (!bodyEl) return;
                const token = ++diffToken;
                showingDiff = !showingDiff;
                diffBtn.classList.toggle('is-active', showingDiff);
                clear(bodyEl);
                if (!showingDiff) {
                    bodyEl.appendChild(renderArtifactBody(Object.assign({}, item, { _full: true })));
                    return;
                }
                bodyEl.appendChild(h('p', { class: 'pa-muted', style: 'padding: 14px;', text: 'Computing diff…' }));
                try {
                    const d = await api('GET', '/artifacts/' + encodeURIComponent(item.uid) + '/diff?from=' + base.value + '&to=' + item.version);
                    if (token !== diffToken || !host.contains(bar)) return;
                    clear(bodyEl);
                    bodyEl.appendChild(renderUnifiedDiff(d.diff, d));
                } catch (err) {
                    if (token !== diffToken || !host.contains(bar)) return;
                    clear(bodyEl);
                    bodyEl.appendChild(h('p', { class: 'pa-error', text: err.message }));
                }
            });
            bar.appendChild(diffBtn);
        } else {
            bar.appendChild(h('span', { class: 'pa-art-badge', text: 'v' + (item.version || 1) }));
        }
        const copyBtn = button('Copy', 'pa-btn pa-btn-sm', function () {
            if (navigator.clipboard) {
                navigator.clipboard.writeText(String(item.content || '')).then(function () {
                    copyBtn.textContent = 'Copied ✓';
                    setTimeout(function () { copyBtn.textContent = 'Copy'; }, 1500);
                }).catch(function () { /* ignore */ });
            }
        });
        bar.appendChild(copyBtn);
        bar.appendChild(h('a', { class: 'pa-btn pa-btn-sm', href: '/api/agent/artifacts/' + encodeURIComponent(item.uid) + '?download=1&version=' + item.version, download: item.filename || '' }, [icon('download', 13), h('span', { text: 'Download' })]));
        if (item.kind === 'html' || item.kind === 'svg') {
            bar.appendChild(h('a', { class: 'pa-btn pa-btn-sm', href: '/api/agent/artifacts/' + encodeURIComponent(item.uid) + '/raw?version=' + item.version, target: '_blank', rel: 'noopener' }, [icon('external', 13), h('span', { text: 'Open' })]));
        }
        bar.appendChild(button('Expand', 'pa-btn pa-btn-sm', function () {
            openArtifactFullscreen(item);
        }, 'external'));
        bar.appendChild(button('Save', 'pa-btn pa-btn-sm', async function () {
            statusSlot.textContent = 'Saving…';
            try {
                const data = await api('POST', '/artifacts/' + encodeURIComponent(item.uid) + '/save' + (item.version ? '?version=' + item.version : ''), projectPayload({}));
                state.wsStale = true;
                statusSlot.textContent = 'Saved → ' + data.path;
            } catch (err) { statusSlot.textContent = ''; showError(err.message); }
        }, 'save'));
        bar.appendChild(button('Refine', 'pa-btn pa-btn-sm', function () {
            askAbout('Refine the artifact "' + (item.title || item.uid) + '" (uid ' + item.uid + '): ');
        }, 'spark'));
        if (!(options && options.inFrame) && state.frame && state.frame.els) {
            bar.appendChild(button('Beside chat', 'pa-btn pa-btn-sm', function () {
                frameOpen(item.uid, item.version);
                setTab('chat');
            }, 'sidebar'));
        }
        if (options && options.allowDelete) {
            bar.appendChild(button('', 'pa-icon-btn is-danger', async function () {
                if (!window.confirm('Delete the artifact "' + (item.title || '') + '" and all its versions?')) return;
                try {
                    await api('DELETE', '/artifacts/' + encodeURIComponent(item.uid));
                    if (options.onDelete) options.onDelete();
                } catch (err) { showError(err.message); }
            }, 'trash'));
        }
        bar.appendChild(statusSlot);
        return bar;
    }

    function renderArtifactViewer(host, item, options) {
        clear(host);
        host.classList.toggle('is-graph', !!(item && item.kind === 'agent_graph'));
        if (item && item.kind === 'agent_graph') {
            const stage = ensureAgentGraphStage();
            if (!(options && options.inFrame)) {
                const bar = h('div', { class: 'pa-art-toolbar' });
                bar.appendChild(h('span', { class: 'pa-art-badge is-live', text: 'Live' }));
                if (state.frame && state.frame.els) {
                    bar.appendChild(button('Beside chat', 'pa-btn pa-btn-sm', function () {
                        setAgentGraphOpen(true, { persist: true, flash: true });
                    }, 'sidebar'));
                }
                host.appendChild(h('div', { class: 'pa-art-head' }, [
                    h('div', { class: 'pa-art-title' }, [
                        icon('graph', 16),
                        h('strong', { text: item.title || 'Agent Graph' }),
                        h('span', { class: 'pa-muted', text: item.subtitle || 'Interactive session graph' }),
                    ]),
                    bar,
                ]));
                const body = h('div', { class: 'pa-art-body is-graph is-embedded-panel' }, [stage]);
                host.appendChild(body);
            } else {
                host.appendChild(stage);
            }
            const ctrl = ensureAgentGraphMounted();
            if (ctrl) {
                setTimeout(function () { ctrl.resize(); }, 40);
                syncAgentGraphForChat({ merge: true });
            }
            return;
        }
        item = Object.assign({}, item, { _full: true });
        host.appendChild(h('div', { class: 'pa-art-head' }, [
            h('div', { class: 'pa-art-title' }, [
                icon(ARTIFACT_ICONS[item.kind] || 'file', 16),
                isHeliosArtifact(item) ? h('span', { class: 'pa-helios-badge', text: '✦ Helios' }) : null,
                h('strong', { text: item.title || item.uid }),
                h('span', { class: 'pa-muted', title: item.sha256 ? 'SHA-256 ' + item.sha256 : '', text: [item.kind_label || item.kind, formatBytes(item.download_size ?? item.size ?? 0), item.note, item.sha256 && item.sha256.slice(0, 10)].filter(Boolean).join(' · ') }),
            ]),
            artifactToolbar(item, host, options),
        ]));
        host.appendChild(h('div', { class: 'pa-art-body' }, [renderArtifactBody(item)]));
    }

    function renderArtifactCard(event) {
        const heliosCard = isHeliosArtifact(event);
        const card = h('div', { class: 'pa-art-card' + (heliosCard ? ' is-helios' : ''), role: 'group', 'aria-label': 'Artifact ' + (event.title || '') });
        const open = function () { frameOpen(event.uid, event.version || null); };
        card.appendChild(h('button', { type: 'button', class: 'pa-art-card-head', onclick: open }, [
            h('span', { class: 'pa-art-card-icon' }, [icon(ARTIFACT_ICONS[event.kind] || 'file', 16)]),
            h('span', { class: 'pa-art-card-text' }, [
                h('span', { class: 'pa-art-card-title-row' }, [
                    heliosCard ? h('span', { class: 'pa-helios-badge', text: '✦ Helios' }) : null,
                    h('strong', { text: event.title || 'Artifact' }),
                ]),
                h('span', { class: 'pa-muted', text: (event.kind_label || event.kind || '') + ' · v' + (event.version || 1) + (event.action === 'updated' ? ' · updated' : '') }),
            ]),
            h('span', { class: 'pa-art-card-open', text: 'Open' }),
        ]));
        if (event.content && ['markdown', 'csv', 'svg', 'json', 'code', 'text', 'fasta', 'smiles', 'mermaid', 'html', 'image', 'trajectory', 'simulation', 'metrics'].indexOf(event.kind) >= 0) {
            const preview = h('div', { class: 'pa-art-card-preview' + (event.kind === 'html' ? ' is-html' : '') }, [renderArtifactBody(event)]);
            card.appendChild(preview);
        }
        return card;
    }

    async function renderArtifactsPanel(host) {
        clear(host);
        const heliosBtn = button('✦ Visualize with Helios', 'pa-btn pa-btn-primary pa-btn-sm pa-helios-cta', function () {
            triggerHeliosNow(heliosBtn);
        });
        heliosBtn.title = 'Run Helios in parallel to synthesize an interactive Apple-HIG Session Canvas for this chat';
        const head = h('div', { class: 'pa-panel-head' }, [
            h('div', {}, [h('h2', { text: 'Artifacts & Helios Canvas' }),
                h('p', { class: 'pa-muted', text: 'Versioned reports, tables, diagrams, structures, and live Helios session canvases.' })]),
            h('div', { class: 'pa-panel-actions' }, [
                heliosBtn,
                (function () {
                    const sel = h('select', { class: 'pa-select pa-select-sm', 'aria-label': 'Which artifacts' }, [
                        h('option', { value: 'chat', text: 'This chat' }), h('option', { value: 'all', text: 'All chats' + (currentProject() ? ' in project' : '') })]);
                    sel.value = state.artifactScope || 'chat';
                    sel.addEventListener('change', function () { state.artifactScope = sel.value; renderArtifactsPanel(host); });
                    return sel;
                })(),
                button('', 'pa-icon-btn', function () { renderArtifactsPanel(host); }, 'refresh'),
            ]),
        ]);
        host.appendChild(head);
        const layout = h('div', { class: 'pa-art-layout' });
        const listCol = h('div', { class: 'pa-art-list-col' });
        const searchInput = h('input', { type: 'search', class: 'pa-art-filter-input', placeholder: 'Filter artifacts…', 'aria-label': 'Filter artifacts' });
        const filterBar = h('div', { class: 'pa-art-filter-pills' });
        const list = h('div', { class: 'pa-art-list', role: 'list' });
        listCol.appendChild(searchInput);
        listCol.appendChild(filterBar);
        listCol.appendChild(list);
        const viewer = h('div', { class: 'pa-art-viewer' }, [h('p', { class: 'pa-muted', text: 'Select an artifact.' })]);
        layout.appendChild(listCol);
        layout.appendChild(viewer);
        host.appendChild(layout);
        let items = [];
        try {
            if ((state.artifactScope || 'chat') === 'chat') {
                if (state.chat) {
                    items = (await api('GET', '/chats/' + state.chat.id + '/artifacts')).artifacts || [];
                }
            } else {
                items = (await api('GET', '/artifacts' + projectQuery('?'))).artifacts || [];
            }
        } catch (err) { list.appendChild(h('p', { class: 'pa-error', text: err.message })); return; }
        const allItems = [sessionGraphArtifactItem()].concat(items);
        let activeFilter = 'all';
        let activeQuery = '';

        const matchKind = function (item, flt) {
            if (flt === 'all') return true;
            if (flt === 'helios') return isHeliosArtifact(item);
            if (flt === 'visual') return ['html', 'svg', 'mermaid', 'image', 'agent_graph', 'simulation', 'metrics'].indexOf(item.kind) >= 0;
            if (flt === 'tables') return ['csv', 'json'].indexOf(item.kind) >= 0;
            if (flt === 'docs') return ['markdown', 'text'].indexOf(item.kind) >= 0;
            if (flt === 'bio') return ['pdb', 'cif', 'sdf', 'smiles', 'fasta', 'trajectory'].indexOf(item.kind) >= 0;
            if (flt === 'sim') return ['simulation', 'trajectory', 'metrics'].indexOf(item.kind) >= 0;
            return item.kind === flt;
        };

        let selection = 0;
        const select = async function (uid, btn) {
            const token = ++selection;
            list.querySelectorAll('.pa-art-item').forEach(function (n) { n.classList.remove('is-active'); });
            if (btn) btn.classList.add('is-active');
            if (uid === SESSION_GRAPH_UID) {
                renderArtifactViewer(viewer, sessionGraphArtifactItem(), { allowDelete: false });
                return;
            }
            viewer.textContent = 'Loading…';
            try {
                const picked = await fetchArtifact(uid);
                if (selection !== token) return;
                renderArtifactViewer(viewer, picked, { allowDelete: true, onRestore: function (latest) {
                    const entry = allItems.find(it => it.uid === uid);
                    if (entry) Object.assign(entry, latest);
                    drawList(false);
                }, onDelete: function () { renderArtifactsPanel(host); } });
            } catch (err) { if (selection !== token) return; clear(viewer); viewer.appendChild(h('p', { class: 'pa-error', text: err.message })); }
        };

        const drawList = function (autoPick) {
            clear(list);
            const q = activeQuery.trim().toLowerCase();
            const visible = allItems.filter(function (it) {
                if (!matchKind(it, activeFilter)) return false;
                if (!q) return true;
                return [it.title, it.note, it.uid, it.filename].join(' ').toLowerCase().includes(q)
                    || String(it.kind_label || it.kind || '').toLowerCase().indexOf(q) >= 0;
            });
            let first = null;
            visible.forEach(function (item) {
                const isH = isHeliosArtifact(item);
                const btn = button('', 'pa-art-item' + (isH ? ' is-helios' : ''), function () { select(item.uid, btn); });
                btn.setAttribute('role', 'listitem');
                btn.appendChild(icon(ARTIFACT_ICONS[item.kind] || 'file', 15));
                const metaText = item.uid === SESSION_GRAPH_UID
                    ? (item.subtitle || 'Interactive session graph')
                    : ((isH ? '✦ Helios · ' : '') + (item.kind_label || item.kind) + ' · v' + item.version + ' · ' + relativeTime(item.created_at));
                btn.appendChild(h('span', { class: 'pa-art-item-text' }, [
                    h('strong', { text: item.title || item.uid }),
                    h('span', { class: 'pa-muted', text: metaText }),
                ]));
                list.appendChild(btn);
                if (!first || item.uid === state.artifactFocus) first = { uid: item.uid, btn: btn };
            });
            if (!items.length && activeFilter === 'all' && !q) {
                list.appendChild(h('p', { class: 'pa-muted', style: 'padding: 10px 8px 4px; font-size: 12px;', text: 'Click “✦ Visualize with Helios” above, or ask Pandora for a report, chart, diagram, table, or structure.' }));
            } else if (!visible.length) {
                list.appendChild(h('p', { class: 'pa-muted', style: 'padding: 10px 8px 4px; font-size: 12px;', text: 'No matching artifacts.' }));
            }
            if (autoPick && first) select(first.uid, first.btn);
        };

        [['all', 'All'], ['helios', '✦ Helios'], ['visual', 'Visual'], ['tables', 'Tables'], ['docs', 'Docs'], ['bio', 'Bio'], ['sim', 'Simulation']].forEach(function (pair) {
            const pbtn = h('button', { type: 'button', class: 'pa-filter-pill' + (pair[0] === 'all' ? ' is-active' : ''), text: pair[1] });
            pbtn.addEventListener('click', function () {
                activeFilter = pair[0];
                filterBar.querySelectorAll('.pa-filter-pill').forEach(function (b) { b.classList.toggle('is-active', b === pbtn); });
                drawList(true);
            });
            filterBar.appendChild(pbtn);
        });
        searchInput.addEventListener('input', function () { activeQuery = searchInput.value; drawList(false); });
        drawList(true);
        state.artifactFocus = null;
    }

    // ---------------------------------------------------------------------
    // knowledge graph (the view itself is shared with the Project page: js/phonos_graph.js)
    // ---------------------------------------------------------------------
    function renderGraphPanel(host) {
        state.graphStale = false;
        if (!window.PhonosGraph) {
            clear(host);
            host.appendChild(h('p', { class: 'pa-error', text: 'The graph view did not load. Reload the page.' }));
            return;
        }
        const project = currentProject();
        window.PhonosGraph.mount(host, {
            projectId: project ? project.id : null,
            projectName: project ? project.name : '',
            csrf: CSRF,
            onAsk: askAbout,
            onOpenJob: function (jobId) { handleAction({ type: 'open_job', job_id: jobId }); },
            onOpenFile: function (fileId, name) { handleAction({ type: 'open_file', file_id: fileId, filename: name }); },
            onOpenChat: function (chatId) { openChat(chatId).then(function () { setTab('chat'); setAgentGraphOpen(true); }).catch(function (err) { showError(err.message); }); },
        });
    }

    // ---------------------------------------------------------------------
    // workflows
    // ---------------------------------------------------------------------
    function progressBar(value) {
        const pct = value == null ? null : Math.max(0, Math.min(100, Number(value)));
        return h('div', { class: 'pa-progress' + (pct == null ? ' is-unknown' : ''), role: 'progressbar', 'aria-valuemin': '0', 'aria-valuemax': '100', 'aria-valuenow': pct == null ? '' : String(pct) }, [
            h('span', { class: 'pa-progress-fill', style: 'width:' + (pct == null ? 100 : pct) + '%' }),
        ]);
    }

    async function renderWorkflowsPanel(host) {
        clear(host);
        host.appendChild(h('div', { class: 'pa-panel-head' }, [
            h('div', {}, [h('h2', { text: 'Workflows' }),
                h('p', { class: 'pa-muted', text: 'Pipelines, flow runs and job queue' + (currentProject() ? ' for "' + currentProject().name + '"' : ' across your projects') + '. Refreshes while open.' })]),
            h('div', { class: 'pa-panel-actions' }, [
                button('Ask Pandora', 'pa-btn pa-btn-sm', function () { askAbout('Summarize the state of my workflows and what needs attention.'); }, 'spark'),
                button('', 'pa-icon-btn', function () { renderWorkflowsPanel(host); }, 'refresh'),
            ]),
        ]));
        const body = h('div', { class: 'pa-wf-body' }, [h('p', { class: 'pa-muted', text: 'Loading…' })]);
        host.appendChild(body);
        let data;
        try { data = await api('GET', '/workflows' + projectQuery('?')); } catch (err) {
            clear(body); body.appendChild(h('p', { class: 'pa-error', text: err.message })); return;
        }
        clear(body);
        const counts = data.jobs_by_status || {};
        const chips = h('div', { class: 'pa-wf-chips' });
        Object.keys(counts).sort().forEach(function (key) {
            chips.appendChild(h('span', { class: 'pa-job-status is-' + jobStatusTone(key) }, [h('span', { class: 'pa-tool-dot' }), h('span', { text: key + ' ' + counts[key] })]));
        });
        if (!Object.keys(counts).length) chips.appendChild(h('span', { class: 'pa-muted', text: 'No jobs yet.' }));
        body.appendChild(h('section', { class: 'pa-wf-section' }, [h('h3', { text: 'Jobs' }), chips]));

        const pipes = h('section', { class: 'pa-wf-section' }, [h('h3', { text: 'Pipelines' })]);
        (data.pipelines || []).forEach(function (p) {
            pipes.appendChild(h('article', { class: 'pa-wf-row' }, [
                h('div', { class: 'pa-run-head' }, [
                    h('span', { class: 'pa-job-status is-' + jobStatusTone(p.status) }, [h('span', { class: 'pa-tool-dot' }), h('span', { text: String(p.status || '') })]),
                    h('strong', { text: p.name || p.pipeline_id }),
                    h('span', { class: 'pa-muted', text: 'stage ' + (p.current_stage || 0) + '/' + (p.total_stages || 0) + ' · ' + (p.completed_jobs || 0) + '/' + (p.total_jobs || 0) + ' jobs' + (p.failed_jobs ? ' · ' + p.failed_jobs + ' failed' : '') }),
                ]),
                progressBar(p.progress),
                h('div', { class: 'pa-run-actions' }, [
                    h('a', { class: 'pa-btn pa-btn-sm', href: '/view_pipeline/' + encodeURIComponent(p.pipeline_id), target: '_blank', rel: 'noopener' }, [icon('external', 13), h('span', { text: 'Open' })]),
                ]),
            ]));
        });
        if (!(data.pipelines || []).length) pipes.appendChild(h('p', { class: 'pa-muted', text: 'No pipelines.' }));
        body.appendChild(pipes);

        const flows = h('section', { class: 'pa-wf-section' }, [h('h3', { text: 'Flow runs' })]);
        (data.flow_runs || []).forEach(function (f) {
            flows.appendChild(h('article', { class: 'pa-wf-row' }, [
                h('div', { class: 'pa-run-head' }, [
                    h('span', { class: 'pa-job-status is-' + jobStatusTone(f.status) }, [h('span', { class: 'pa-tool-dot' }), h('span', { text: String(f.status || '') })]),
                    h('strong', { text: f.name || f.flow_id }),
                    h('span', { class: 'pa-muted', text: 'step ' + (f.current_step || 0) + '/' + (f.total_steps || 0) + ' · ' + relativeTime(f.started_at) }),
                ]),
                progressBar(f.progress),
                f.error_message ? h('p', { class: 'pa-error', text: f.error_message }) : null,
            ]));
        });
        if (!(data.flow_runs || []).length) flows.appendChild(h('p', { class: 'pa-muted', text: 'No flow runs.' }));
        body.appendChild(flows);

        clearTimeout(state.wfTimer);
        state.wfTimer = setTimeout(function () {
            if (state.tab === 'workflows' && host.isConnected && !document.hidden) renderWorkflowsPanel(host);
        }, 15000);
    }

    // ---------------------------------------------------------------------
    // connections (settings)
    // ---------------------------------------------------------------------
    function statusPill(ok, text) {
        return h('span', { class: 'pa-conn-pill ' + (ok ? 'is-ok' : (ok === null ? 'is-off' : 'is-bad')) }, [h('span', { class: 'pa-tool-dot' }), h('span', { text: text })]);
    }

    function renderConnectionsSection() {
        const config = state.config || {};
        const isAdmin = config.user && config.user.is_admin;
        const section = h('section', { class: 'pa-settings-section' });
        section.appendChild(h('h3', { text: 'Connections' }));
        section.appendChild(h('p', { class: 'pa-muted', text: 'What Pandora can reach on this server. Keys are shown as present or missing, never their values.' }));
        const grid = h('div', { class: 'pa-conn-grid' }, [h('p', { class: 'pa-muted', text: 'Checking…' })]);
        section.appendChild(grid);
        const neoHost = h('div');
        section.appendChild(neoHost);
        api('GET', '/connections').then(function (data) {
            clear(grid);
            const card = function (title, pill, lines, action) {
                return h('article', { class: 'pa-conn-card' }, [
                    h('div', { class: 'pa-conn-head' }, [h('strong', { text: title }), pill]),
                    h('div', { class: 'pa-conn-lines' }, (lines || []).filter(Boolean).map(function (line) { return h('div', { class: 'pa-muted', text: line }); })),
                    action || null,
                ]);
            };
            const llm = data.llm || {};
            grid.appendChild(card('Pandora model', statusPill(llm.ok, llm.ok ? 'ready' : 'not set'),
                [llm.label, llm.model, 'Key: ' + (llm.keyless ? 'not needed (local)' : (llm.key_set ? 'set (' + llm.key_source + ')' : 'missing'))]));
            const docker = data.docker || {};
            grid.appendChild(card('Docker & Phonos Shell', statusPill(docker.available, docker.available ? 'available' : 'unavailable'),
                [docker.version ? 'Docker ' + docker.version : (docker.detail || ''), 'Shell tools: ' + ((data.shell || {}).enabled ? 'on' : 'off')]));
            const containers = data.containers || {};
            if (containers.models) {
                const healthy = containers.models.filter(function (c) { return c.state === 'running'; }).length;
                grid.appendChild(card('Model containers', statusPill(containers.models.length ? healthy === containers.models.length : null, healthy + '/' + containers.models.length + ' running'),
                    containers.models.slice(0, 6).map(function (c) { return c.name + ' · ' + c.state + (c.health ? ' (' + c.health + ')' : '') + (c.ports.length ? ' · :' + c.ports.join(', :') : ''); }),
                    h('a', { class: 'pa-link', href: '/admin#containers', text: 'Manage containers' })));
            }
            const neo = (data.graph || {}).neo4j || {};
            grid.appendChild(card('Knowledge graph', statusPill(true, neo.enabled ? 'built-in + Neo4j' : 'built-in'),
                [neo.enabled ? 'Neo4j ' + (neo.url || '') + ' / ' + (neo.database || 'neo4j') : 'Neo4j: not connected (optional)']));
            const providers = data.providers || [];
            if (providers.length) {
                const missing = providers.filter(function (p) { return !p.has_key; });
                grid.appendChild(card('Science providers', statusPill(!missing.length, (providers.length - missing.length) + '/' + providers.length + ' with key'),
                    providers.slice(0, 8).map(function (p) { return (p.has_key ? '✓ ' : '· ') + p.label + (p.has_key ? ' (' + (p.keyless ? 'keyless' : p.key_source) + ')' : ' — no key'); }),
                    h('a', { class: 'pa-link', href: '/custom-models', text: isAdmin ? 'Set provider keys' : 'Providers & endpoints' })));
            }
            if (isAdmin) renderNeo4jForm(neoHost, neo);
        }).catch(function (err) { clear(grid); grid.appendChild(h('p', { class: 'pa-error', text: err.message })); });
        return section;
    }

    function renderNeo4jForm(host, neo) {
        clear(host);
        const url = h('input', { type: 'url', value: neo.url || '', placeholder: 'http://neo4j:7474', disabled: neo.source === 'environment' });
        const user = h('input', { type: 'text', value: neo.user || 'neo4j', autocomplete: 'off' });
        const database = h('input', { type: 'text', value: neo.database || 'neo4j' });
        const password = h('input', { type: 'password', value: '', autocomplete: 'new-password', placeholder: neo.password_set ? 'Stored — leave empty to keep' : 'Password' });
        const mirror = h('input', { type: 'checkbox', checked: neo.mirror !== false });
        const status = h('span', { class: 'pa-muted', 'aria-live': 'polite' });
        host.appendChild(h('details', { class: 'pa-conn-details' }, [
            h('summary', { text: 'Neo4j (optional graph database)' }),
            h('div', { class: 'pa-settings-form' }, [
                h('p', { class: 'pa-muted', text: 'The built-in graph always works. With Neo4j connected, graph writes are mirrored there and Pandora can run read-only Cypher (graph_cypher). Uses the HTTP API (port 7474).' }),
                neo.source === 'environment' ? h('div', { class: 'pa-notice', text: 'Set by PHONOS_NEO4J_* environment variables; those win.' }) : null,
                h('div', { class: 'pa-field-row' }, [field('HTTP URL', url), field('Database', database)]),
                h('div', { class: 'pa-field-row' }, [field('User', user), field('Password', password)]),
                h('label', { class: 'pa-check' }, [mirror, h('span', { text: 'Mirror graph writes to Neo4j' })]),
                h('div', { class: 'pa-settings-actions' }, [
                    button('Save', 'pa-btn pa-btn-primary', async function () {
                        status.textContent = 'Saving…';
                        const payload = { url: url.value.trim(), user: user.value.trim(), database: database.value.trim(), mirror: mirror.checked };
                        if (password.value) payload.password = password.value;
                        try {
                            await api('PUT', '/connections/graph', payload);
                            password.value = '';
                            status.textContent = 'Saved.';
                        } catch (err) { status.textContent = err.message; }
                    }, 'check'),
                    button('Test', 'pa-btn', async function () {
                        status.textContent = 'Testing…';
                        try { const r = await api('POST', '/connections/graph/test', {}); status.textContent = r.ok ? 'Connected.' : r.detail; } catch (err) { status.textContent = err.message; }
                    }),
                    neo.password_set ? button('Remove password', 'pa-btn pa-btn-danger', async function () {
                        try { await api('PUT', '/connections/graph', { clear_password: true }); status.textContent = 'Password removed.'; } catch (err) { status.textContent = err.message; }
                    }) : null,
                    status,
                ]),
            ]),
        ]));
    }

    // ---------------------------------------------------------------------
    // tabs of the full page: which are inline depends on the interface level,
    // the rest sit under "More" so nothing is ever out of reach.
    // ---------------------------------------------------------------------
    const PAGE_TABS = [
        { key: 'chat', label: 'Chat', level: 'simple' },
        { key: 'knowledge', label: 'Knowledge', level: 'simple' },
        { key: 'artifacts', label: 'Artifacts', level: 'simple' },
        { key: 'workspace', label: 'Workspace', level: 'standard' },
        { key: 'workflows', label: 'Workflows', level: 'standard' },
        { key: 'runs', label: 'Runs', level: 'expert' },
        { key: 'models', label: 'Models', level: 'expert' },
        { key: 'tools', label: 'Tools', level: 'expert' },
        { key: 'context', label: 'Context', level: 'expert' },
        { key: 'stats', label: 'Usage', level: 'standard' },
    ];
    // Old tab names (bookmarks, localStorage) now live inside Knowledge.
    const TAB_ALIASES = { graph: 'graph', memory: 'memory', library: 'library', journal: 'journal' };

    // ---------------------------------------------------------------------
    // paper library (Knowledge → Library)
    // ---------------------------------------------------------------------
    const LIT_SOURCES = [
        { key: 'arxiv', label: 'arXiv' }, { key: 'europepmc', label: 'Europe PMC' },
        { key: 'preprints', label: 'bioRxiv / medRxiv' }, { key: 'openalex', label: 'OpenAlex' },
    ];

    function paperAuthors(list) {
        list = list || [];
        if (typeof list === 'string') return list;
        return list.slice(0, 3).join(', ') + (list.length > 3 ? ' et al.' : '');
    }

    async function renderLibraryPanel(host) {
        clear(host);
        const st = state.library || (state.library = { mode: 'library', sources: ['arxiv', 'europepmc', 'openalex'] });
        const modeLabel = h('span', { class: 'pa-badge is-off', text: '…' });
        host.appendChild(h('div', { class: 'pa-panel-head' }, [
            h('div', {}, [
                h('h2', { text: 'Library' }),
                h('p', { class: 'pa-muted', text: 'Papers saved for ' + (currentProject() ? '"' + currentProject().name + '"' : 'your own work') + ' with their full text when it is open access. Pandora searches them before answering and cites passages as [P12:3].' }),
            ]),
            h('div', { class: 'pa-panel-actions' }, [
                modeLabel,
                button('BibTeX', 'pa-btn pa-btn-sm', function () { window.open('/api/agent/library/bibtex' + projectQuery('?'), '_blank'); }, 'download'),
            ]),
        ]));
        const query = h('input', { type: 'search', class: 'pa-input-line', placeholder: '', 'aria-label': 'Search' });
        const modeLib = button('In library', 'pa-seg-btn', function () { st.mode = 'library'; syncMode(); run(); });
        const modeFind = button('Find papers', 'pa-seg-btn', function () { st.mode = 'find'; syncMode(); if (query.value.trim()) run(); else query.focus(); });
        const sourcesRow = h('div', { class: 'pa-lib-sources' });
        LIT_SOURCES.forEach(function (src) {
            const box = h('input', { type: 'checkbox', checked: st.sources.indexOf(src.key) >= 0 });
            box.addEventListener('change', function () {
                st.sources = LIT_SOURCES.map(function (s) { return s.key; }).filter(function (k) {
                    return k === src.key ? box.checked : st.sources.indexOf(k) >= 0;
                });
            });
            sourcesRow.appendChild(h('label', { class: 'pa-check' }, [box, h('span', { text: src.label })]));
        });
        const list = h('div', { class: 'pa-notes pa-lib-list' });
        const detail = h('div', { class: 'pa-note-editor pa-lib-detail' });
        host.appendChild(h('div', { class: 'pa-notes-toolbar pa-lib-toolbar' }, [
            h('div', { class: 'pa-seg', role: 'group', 'aria-label': 'Where to search' }, [modeLib, modeFind]),
            query,
            button('Search', 'pa-btn pa-btn-primary pa-btn-sm', function () { run(); }, 'search'),
        ]));
        host.appendChild(sourcesRow);
        const body = h('div', { class: 'pa-notes-body pa-lib-body' }, [list, detail]);
        host.appendChild(body);
        query.addEventListener('keydown', function (event) { if (event.key === 'Enter') { event.preventDefault(); run(); } });
        let timer = null;
        let ticket = 0; // only the newest request may render
        query.addEventListener('input', function () {
            if (st.mode !== 'library') return;
            clearTimeout(timer);
            timer = setTimeout(run, 280);
        });

        function syncMode() {
            modeLib.classList.toggle('is-active', st.mode === 'library');
            modeFind.classList.toggle('is-active', st.mode === 'find');
            sourcesRow.hidden = st.mode !== 'find';
            body.classList.toggle('is-wide', st.mode === 'find');
            query.placeholder = st.mode === 'find'
                ? 'Topic, method, author — or paste a DOI / arXiv id / PMID to add it'
                : 'Search the text of saved papers…';
        }

        function run() {
            if (st.mode === 'find') return find();
            return query.value.trim() ? searchPassages() : load();
        }

        async function load() {
            const mine = ++ticket;
            let data;
            try { data = await api('GET', '/library' + projectQuery('?')); } catch (err) { if (mine !== ticket) return; clear(list); list.appendChild(h('p', { class: 'pa-error', text: err.message })); return; }
            if (mine !== ticket) return;
            clear(list);
            modeLabel.textContent = data.search_mode === 'hybrid' ? 'Semantic + keyword' : 'Keyword search';
            st.web = data.web;
            if (!data.papers.length) {
                list.appendChild(h('div', { class: 'pa-lib-empty' }, [
                    h('p', { class: 'pa-muted', text: 'No papers yet.' }),
                    h('p', { class: 'pa-muted', text: data.web ? 'Use “Find papers”, or ask Pandora: “find recent preprints on Trp-cage folding and save the best three”.' : 'Web access is off for Pandora, so papers cannot be fetched. An administrator can switch it on in Settings.' }),
                ]));
                return;
            }
            data.papers.forEach(function (paper) { list.appendChild(paperItem(paper)); });
        }

        function paperItem(paper) {
            const item = button('', 'pa-note-item pa-lib-item', function () { openPaper(paper.id); });
            item.appendChild(h('strong', { text: paper.title }));
            item.appendChild(h('span', { class: 'pa-muted', text: [paperAuthors(paper.authors), paper.year, paper.venue].filter(Boolean).join(' · ') }));
            const meta = h('span', { class: 'pa-lib-meta' }, [
                h('span', { class: 'pa-lib-cite', text: paper.cite }),
                h('span', { class: 'pa-badge' + (paper.full_text ? '' : ' is-off'), text: paper.full_text ? 'Full text' : 'Abstract' }),
            ]);
            (paper.tags || []).forEach(function (t) { meta.appendChild(h('span', { class: 'pa-note-tags', text: '#' + t })); });
            item.appendChild(meta);
            return item;
        }

        async function searchPassages() {
            const q = query.value.trim();
            const mine = ++ticket;
            let data;
            try { data = await api('GET', '/library/search?q=' + encodeURIComponent(q) + projectQuery('&')); } catch (err) { if (mine !== ticket) return; clear(list); list.appendChild(h('p', { class: 'pa-error', text: err.message })); return; }
            if (mine !== ticket) return;
            clear(list);
            if (!data.passages.length) { list.appendChild(h('p', { class: 'pa-muted', text: 'No passage matches “' + q + '”.' })); return; }
            data.passages.forEach(function (hit) {
                const item = button('', 'pa-note-item pa-lib-hit', function () { openPaper(hit.paper_id, hit.seq); });
                item.appendChild(h('span', { class: 'pa-lib-meta' }, [h('span', { class: 'pa-lib-cite', text: hit.cite }), h('span', { class: 'pa-muted', text: hit.section || '' })]));
                item.appendChild(h('strong', { text: hit.title }));
                item.appendChild(h('span', { class: 'pa-lib-snippet', text: hit.text.slice(0, 320) + (hit.text.length > 320 ? '…' : '') }));
                list.appendChild(item);
            });
        }

        async function find() {
            const q = query.value.trim();
            if (!q) return;
            const mine = ++ticket;
            clear(list);
            clear(detail);
            if (/^(10\.\d{4,9}\/\S+|doi:\S+|arxiv:\S+|\d{4}\.\d{4,5}(v\d+)?|pmid:\d+|PMC\d+|W\d+)$/i.test(q)) {
                return addPapers([q], list);
            }
            list.appendChild(h('p', { class: 'pa-muted', text: 'Searching ' + st.sources.map(function (k) { return (LIT_SOURCES.find(function (s) { return s.key === k; }) || {}).label; }).join(', ') + '…' }));
            let data;
            try { data = await api('GET', '/library/find?q=' + encodeURIComponent(q) + '&sources=' + st.sources.join(',') + projectQuery('&')); }
            catch (err) { if (mine !== ticket) return; clear(list); list.appendChild(h('p', { class: 'pa-error', text: err.message })); return; }
            if (mine !== ticket) return;
            clear(list);
            Object.keys(data.errors || {}).forEach(function (k) { list.appendChild(h('p', { class: 'pa-muted', text: k + ' unavailable: ' + data.errors[k] })); });
            if (!data.results.length) list.appendChild(h('p', { class: 'pa-muted', text: 'Nothing found.' }));
            data.results.forEach(function (rec) {
                const save = rec.in_library ? h('span', { class: 'pa-badge', text: 'Saved' })
                    : button('Save', 'pa-btn pa-btn-sm', function (event) { event.stopPropagation(); addPapers([rec.id], save.parentNode, save); }, 'plus');
                const row = h('article', { class: 'pa-note-item pa-lib-result' }, [
                    h('strong', { text: rec.title }),
                    h('span', { class: 'pa-muted', text: [paperAuthors(rec.authors), rec.year, rec.venue, rec.cited_by != null ? rec.cited_by + ' citations' : ''].filter(Boolean).join(' · ') }),
                    rec.abstract ? h('span', { class: 'pa-lib-snippet', text: rec.abstract.slice(0, 280) + (rec.abstract.length > 280 ? '…' : '') }) : null,
                    h('span', { class: 'pa-lib-meta' }, [
                        h('span', { class: 'pa-lib-cite', text: rec.id }),
                        rec.open_access ? h('span', { class: 'pa-badge is-web', text: 'Open access' }) : null,
                        rec.url ? h('a', { href: rec.url, target: '_blank', rel: 'noopener', class: 'pa-link', text: 'Source ↗' }) : null,
                        save,
                    ]),
                ]);
                list.appendChild(row);
            });
        }

        async function addPapers(ids, where, trigger) {
            const note = h('span', { class: 'pa-muted', text: 'Saving with full text…' });
            if (trigger) trigger.replaceWith(note); else where.appendChild(note);
            try {
                const data = await api('POST', '/library' + projectQuery('?'), { ids: ids });
                const paper = data.added[0];
                note.replaceWith(h('span', { class: 'pa-badge', text: paper.full_text ? 'Saved · full text' : 'Saved · abstract' }));
                if (!trigger) { st.mode = 'library'; query.value = ''; syncMode(); load(); openPaper(paper.id); }
            } catch (err) { note.textContent = err.message; note.className = 'pa-error'; }
        }

        async function openPaper(paperId, seq) {
            clear(detail);
            detail.appendChild(h('p', { class: 'pa-muted', text: 'Loading…' }));
            let data;
            try { data = await api('GET', '/library/' + paperId + '?count=60' + projectQuery('&')); } catch (err) { clear(detail); detail.appendChild(h('p', { class: 'pa-error', text: err.message })); return; }
            clear(detail);
            const p = data.paper;
            const tags = h('input', { type: 'text', class: 'pa-input-line', value: (p.tags || []).join(', '), placeholder: 'tags, comma separated' });
            const notes = h('textarea', { class: 'pa-ws-textarea', placeholder: 'Your notes on this paper' });
            notes.value = p.notes || '';
            const status = h('span', { class: 'pa-muted' });
            detail.appendChild(h('div', { class: 'pa-lib-head' }, [
                h('span', { class: 'pa-lib-cite', text: p.cite }),
                h('h3', { text: p.title }),
                h('p', { class: 'pa-muted', text: [paperAuthors(p.authors), p.year, p.venue].filter(Boolean).join(' · ') }),
                h('p', { class: 'pa-lib-links' }, [
                    p.doi ? h('a', { href: 'https://doi.org/' + p.doi, target: '_blank', rel: 'noopener', class: 'pa-link', text: 'doi:' + p.doi }) : null,
                    p.url ? h('a', { href: p.url, target: '_blank', rel: 'noopener', class: 'pa-link', text: 'Source ↗' }) : null,
                    h('span', { class: 'pa-badge' + (p.full_text ? '' : ' is-off'), text: p.full_text ? p.chunks + ' passages' : 'Abstract only' }),
                ]),
            ]));
            detail.appendChild(h('div', { class: 'pa-settings-actions' }, [
                button('Ask Pandora', 'pa-btn pa-btn-primary pa-btn-sm', function () { askAbout('Summarize ' + p.cite + ' ("' + p.title + '"): question, methods, key results with numbers, limitations. Cite passages.'); }, 'spark'),
                button('Copy BibTeX', 'pa-btn pa-btn-sm', function () { try { navigator.clipboard.writeText(data.bibtex); status.textContent = 'BibTeX copied.'; } catch (err) { status.textContent = data.bibtex; } }, 'quote'),
                button('Remove', 'pa-btn pa-btn-danger pa-btn-sm', async function () {
                    if (!window.confirm('Remove this paper from the library?')) return;
                    try { await api('DELETE', '/library/' + p.id + projectQuery('?')); clear(detail); load(); } catch (err) { status.textContent = err.message; }
                }, 'trash'),
                status,
            ]));
            if (p.abstract) detail.appendChild(h('details', { class: 'pa-lib-abstract', open: !p.full_text }, [h('summary', { text: 'Abstract' }), h('p', { text: p.abstract })]));
            detail.appendChild(field('Tags', tags));
            detail.appendChild(field('Notes', notes));
            detail.appendChild(h('div', { class: 'pa-settings-actions' }, [button('Save', 'pa-btn pa-btn-sm', async function () {
                try { await api('PATCH', '/library/' + p.id + projectQuery('?'), { tags: tags.value.split(','), notes: notes.value }); status.textContent = 'Saved.'; } catch (err) { status.textContent = err.message; }
            }, 'check')]));
            if (data.passages.length && p.full_text) {
                const outline = h('div', { class: 'pa-lib-outline' });
                const passages = h('div', { class: 'pa-lib-passages' });
                (data.outline || []).forEach(function (o) {
                    outline.appendChild(button(o.section || 'Body', 'pa-chip', function () {
                        const target = passages.querySelector('[data-seq="' + o.first + '"]');
                        if (target) target.scrollIntoView({ block: 'start', behavior: 'smooth' });
                    }));
                });
                data.passages.forEach(function (ps) {
                    passages.appendChild(h('div', { class: 'pa-lib-passage' + (seq && ps.seq === seq ? ' is-hit' : ''), 'data-seq': String(ps.seq) }, [
                        h('span', { class: 'pa-lib-cite', text: ps.cite + (ps.section ? ' · ' + ps.section : '') }),
                        h('p', { text: ps.text }),
                    ]));
                });
                if (p.chunks > data.passages.length) passages.appendChild(h('p', { class: 'pa-muted', text: (p.chunks - data.passages.length) + ' more passages — Pandora reads them with library_read.' }));
                detail.appendChild(h('h4', { class: 'pa-lib-sub', text: 'Full text' }));
                detail.appendChild(outline);
                detail.appendChild(passages);
                if (seq) {
                    const hit = passages.querySelector('[data-seq="' + seq + '"]');
                    if (hit) setTimeout(function () { hit.scrollIntoView({ block: 'center' }); }, 30);
                }
            }
        }

        syncMode();
        run();
    }

    // ---------------------------------------------------------------------
    // research journal + evidence log (Knowledge → Journal)
    // ---------------------------------------------------------------------
    const JOURNAL_KINDS = [
        { key: '', label: 'All' }, { key: 'hypothesis', label: 'Hypotheses' }, { key: 'question', label: 'Questions' },
        { key: 'decision', label: 'Decisions' }, { key: 'result', label: 'Results' }, { key: 'todo', label: 'To-dos' },
        { key: 'note', label: 'Notes' },
    ];

    async function renderJournalPanel(host) {
        clear(host);
        const st = state.journal || (state.journal = { kind: '' });
        const scopeName = currentProject() ? '"' + currentProject().name + '"' : 'your own work';
        host.appendChild(h('div', { class: 'pa-panel-head' }, [
            h('div', {}, [
                h('h2', { text: 'Journal' }),
                h('p', { class: 'pa-muted', text: 'Hypotheses, questions, decisions and results for ' + scopeName + ', and the evidence behind each claim. Every chat in the project sees it, so long work picks up where it stopped.' }),
            ]),
            h('div', { class: 'pa-panel-actions' }, [
                button('Write report', 'pa-btn pa-btn-sm', function () { askAbout('Write a research report of this project so far with research_report: lead with a short summary of what is established, what is open and what to do next.'); }, 'spark'),
                button('Markdown', 'pa-btn pa-btn-sm', function () { window.open('/api/agent/report' + projectQuery('?'), '_blank'); }, 'download'),
            ]),
        ]));
        const filters = h('div', { class: 'pa-seg pa-journal-kinds', role: 'group', 'aria-label': 'Kind' });
        JOURNAL_KINDS.forEach(function (k) {
            const b = button(k.label, 'pa-seg-btn' + (st.kind === k.key ? ' is-active' : ''), function () { st.kind = k.key; renderJournalPanel(host); });
            filters.appendChild(b);
        });
        const formHost = h('div', { class: 'pa-journal-form' });
        host.appendChild(h('div', { class: 'pa-notes-toolbar pa-journal-toolbar' }, [
            filters,
            button('New entry', 'pa-btn pa-btn-primary pa-btn-sm', function () { openForm(); }, 'plus'),
        ]));
        host.appendChild(formHost);
        const list = h('div', { class: 'pa-journal-list' });
        const evidence = h('div', { class: 'pa-journal-evidence' });
        host.appendChild(h('div', { class: 'pa-journal-body' }, [
            h('section', {}, [h('h4', { class: 'pa-lib-sub', text: 'Entries' }), list]),
            h('section', {}, [h('h4', { class: 'pa-lib-sub', text: 'Evidence by claim' }), evidence]),
        ]));

        let meta = { kinds: [], statuses: [] };

        function openForm() {
            clear(formHost);
            const kind = h('select', { class: 'pa-input-line' });
            (meta.kinds.length ? meta.kinds : ['hypothesis', 'question', 'decision', 'result', 'todo', 'note']).forEach(function (k) {
                kind.appendChild(h('option', { value: k, text: k, selected: k === (st.kind || 'hypothesis') }));
            });
            const title = h('input', { type: 'text', class: 'pa-input-line', placeholder: 'One line: what is it?' });
            const body = h('textarea', { class: 'pa-ws-textarea', placeholder: 'Details, reasoning, numbers (optional)' });
            const refs = h('input', { type: 'text', class: 'pa-input-line', placeholder: 'Sources, comma separated: P12:3, PMID:…, job:…' });
            const status = h('span', { class: 'pa-muted' });
            formHost.appendChild(h('div', { class: 'pa-journal-new' }, [
                h('div', { class: 'pa-journal-new-row' }, [kind, title]), body, refs,
                h('div', { class: 'pa-settings-actions' }, [
                    button('Save', 'pa-btn pa-btn-primary pa-btn-sm', async function () {
                        try {
                            await api('POST', '/journal' + projectQuery('?'), { kind: kind.value, title: title.value, body: body.value, refs: refs.value });
                            clear(formHost); load();
                        } catch (err) { status.textContent = err.message; }
                    }, 'check'),
                    button('Cancel', 'pa-btn pa-btn-sm', function () { clear(formHost); }),
                    status,
                ]),
            ]));
            title.focus();
        }

        function entryItem(entry) {
            const statusSel = h('select', { class: 'pa-journal-status', 'aria-label': 'Status' });
            statusSel.appendChild(h('option', { value: '', text: '—' }));
            meta.statuses.forEach(function (s) { statusSel.appendChild(h('option', { value: s, text: s, selected: s === entry.status })); });
            statusSel.addEventListener('change', async function () {
                try { await api('PATCH', '/journal/' + entry.id + projectQuery('?'), { status: statusSel.value || null }); load(); } catch (err) { showError(err.message); }
            });
            const del = button('', 'pa-icon-btn', async function () {
                if (!window.confirm('Delete ' + entry.ref + '?')) return;
                try { await api('DELETE', '/journal/' + entry.id + projectQuery('?')); load(); } catch (err) { showError(err.message); }
            }, 'trash');
            del.setAttribute('aria-label', 'Delete ' + entry.ref);
            return h('article', { class: 'pa-journal-item is-' + entry.kind + (entry.status ? ' is-st-' + entry.status : '') }, [
                h('div', { class: 'pa-lib-meta' }, [
                    h('span', { class: 'pa-lib-cite', text: entry.ref }),
                    h('span', { class: 'pa-badge is-off', text: entry.kind }),
                    entry.status || ['hypothesis', 'question', 'todo'].indexOf(entry.kind) >= 0 ? statusSel : null,
                    h('span', { class: 'pa-muted pa-journal-date', text: (entry.updated || entry.created || '').slice(0, 10) }),
                    del,
                ]),
                h('strong', { text: entry.title }),
                entry.body ? h('p', { class: 'pa-lib-snippet', text: entry.body.length > 420 ? entry.body.slice(0, 420) + '…' : entry.body }) : null,
                (entry.refs || []).length ? h('span', { class: 'pa-journal-refs', text: entry.refs.join(' · ') }) : null,
            ]);
        }

        function claimItem(group) {
            const tally = h('span', { class: 'pa-journal-tally' }, [
                group.supports ? h('span', { class: 'is-sup', text: group.supports + ' for' }) : null,
                group.refutes ? h('span', { class: 'is-ref', text: group.refutes + ' against' }) : null,
                group.mixed ? h('span', { class: 'is-mix', text: group.mixed + ' mixed' }) : null,
            ]);
            const ul = h('ul', { class: 'pa-journal-ev' });
            group.items.forEach(function (item) {
                ul.appendChild(h('li', { class: 'is-' + item.stance }, [
                    h('span', { class: 'pa-lib-cite', text: item.source }),
                    item.confidence != null ? h('span', { class: 'pa-muted', text: ' · ' + Math.round(item.confidence * 100) + '%' }) : null,
                    item.quote ? h('q', { text: item.quote }) : null,
                ]));
            });
            return h('article', { class: 'pa-journal-claim' }, [h('div', { class: 'pa-journal-claim-head' }, [h('strong', { text: group.claim }), tally]), ul]);
        }

        async function load() {
            let data;
            try { data = await api('GET', '/journal' + (st.kind ? '?kind=' + st.kind + projectQuery('&') : projectQuery('?'))); }
            catch (err) { clear(list); list.appendChild(h('p', { class: 'pa-error', text: err.message })); return; }
            meta = data;
            clear(list); clear(evidence);
            if (!data.entries.length) list.appendChild(h('p', { class: 'pa-muted', text: st.kind ? 'Nothing of this kind yet.' : 'Empty so far. Pandora records hypotheses, decisions and results here as you work, or add one yourself.' }));
            data.entries.forEach(function (e) { list.appendChild(entryItem(e)); });
            if (!data.claims.length) evidence.appendChild(h('p', { class: 'pa-muted', text: 'No evidence logged yet. Ask Pandora to check a claim against the literature and log what it finds.' }));
            data.claims.forEach(function (g) { evidence.appendChild(claimItem(g)); });
        }
        load();
    }

    // Knowledge: what Pandora knows and keeps for this project. Later sections register here.
    const KNOWLEDGE_VIEWS = [
        { key: 'graph', label: 'Graph', render: function (host) { renderGraphPanel(host); } },
        { key: 'library', label: 'Library', render: function (host) { renderLibraryPanel(host); } },
        { key: 'journal', label: 'Journal', render: function (host) { renderJournalPanel(host); } },
        { key: 'memory', label: 'Memory', render: function (host) { renderMemoryPanel(host); } },
    ];
    state.knowledgeView = localStorage.getItem('phonos-agent-knowledge') || '';

    function renderKnowledgePanel(host) {
        clear(host);
        if (!KNOWLEDGE_VIEWS.some(function (v) { return v.key === state.knowledgeView; })) state.knowledgeView = KNOWLEDGE_VIEWS[0].key;
        const nav = h('nav', { class: 'pa-subtabs', role: 'tablist', 'aria-label': 'Knowledge' });
        const content = h('div', { class: 'pa-subtab-body' });
        KNOWLEDGE_VIEWS.forEach(function (view) {
            const active = view.key === state.knowledgeView;
            const btn = button(view.label, 'pa-subtab' + (active ? ' is-active' : ''), function () {
                state.knowledgeView = view.key;
                try { localStorage.setItem('phonos-agent-knowledge', view.key); } catch (err) { /* ignore */ }
                renderKnowledgePanel(host);
            });
            btn.setAttribute('role', 'tab');
            btn.setAttribute('aria-selected', active ? 'true' : 'false');
            nav.appendChild(btn);
        });
        host.appendChild(h('div', { class: 'pa-knowledge' }, [nav, content]));
        const view = KNOWLEDGE_VIEWS.find(function (v) { return v.key === state.knowledgeView; });
        if (view) view.render(content);
    }

    function knowledgeShowing(view) {
        return state.tab === 'knowledge' && state.knowledgeView === view;
    }

    function setTab(tab) {
        if (TAB_ALIASES[tab]) { state.knowledgeView = TAB_ALIASES[tab]; tab = 'knowledge'; }
        const panels = state.stageEls.panels || {};
        if (!panels[tab]) tab = 'chat';
        state.tab = tab;
        if (!isCompact()) { try { localStorage.setItem(STORE_TAB, tab); } catch (err) { /* ignore */ } }
        let inMore = false;
        Object.keys(state.stageEls.tabs || {}).forEach(function (key) {
            const btn = state.stageEls.tabs[key];
            if (!btn) return;
            btn.classList.toggle('is-active', key === tab);
            if (key === tab && btn.classList.contains('pa-menu-item')) inMore = true;
        });
        if (state.stageEls.moreBtn) state.stageEls.moreBtn.classList.toggle('is-active', inMore);
        if (state.stageEls.gear) state.stageEls.gear.classList.toggle('is-active', tab === 'settings');
        Object.keys(panels).forEach(function (key) {
            if (panels[key]) panels[key].hidden = key !== tab;
        });
        const panel = panels[tab];
        if (panel) {
            if (tab === 'tools') renderToolsPanel(panel);
            else if (tab === 'runs') renderRunsPanel(panel);
            else if (tab === 'models') renderModelsPanel(panel);
            else if (tab === 'stats') renderStatsPanel(panel);
            else if (tab === 'settings') renderSettingsPanel(panel);
            else if (tab === 'context') renderContextPanel(panel);
            else if (tab === 'workspace') renderWorkspacePanel(panel);
            else if (tab === 'knowledge') {
                const kTab = state.stageEls.tabs && state.stageEls.tabs.knowledge;
                if (kTab) kTab.classList.remove('has-news');
                renderKnowledgePanel(panel);
            }
            else if (tab === 'artifacts') renderArtifactsPanel(panel);
            else if (tab === 'workflows') renderWorkflowsPanel(panel);
            else if (tab === 'chat') focusComposer();
        }
        if (state.frame && state.frame.els && state.frame.items.length) {
            renderFrame();
        }
        renderDisabledBanner();
    }

    function tabButton(key, label) {
        const btn = button(label, 'pa-tab' + (state.tab === key ? ' is-active' : ''), function () { setTab(key); });
        btn.dataset.tab = key;
        btn.setAttribute('role', 'tab');
        if (!state.stageEls.tabs) state.stageEls.tabs = {};
        state.stageEls.tabs[key] = btn;
        return btn;
    }

    function tabPanel(key, content) {
        if (!state.stageEls.panels) state.stageEls.panels = {};
        const panel = h('div', { class: 'pa-tab-panel', 'data-tab': key, role: 'tabpanel' }, [content]);
        panel.hidden = state.tab !== key;
        state.stageEls.panels[key] = panel;
        return panel;
    }

    function renderTopTabs() {
        const nav = state.stageEls.topNav;
        if (!nav) return;
        clear(nav);
        if (state.stageEls.morePopEl && state.stageEls.morePopEl.parentNode) {
            state.stageEls.morePopEl.parentNode.removeChild(state.stageEls.morePopEl);
        }
        state.stageEls.morePopEl = null;
        state.stageEls.tabs = {};
        state.stageEls.moreBtn = null;
        const rank = levelRank(state.ui.level);
        const more = [];
        PAGE_TABS.forEach(function (tab) {
            if (levelRank(tab.level) <= rank) nav.appendChild(tabButton(tab.key, tab.label));
            else more.push(tab);
        });
        if (more.length) {
            const pop = makePopover('pa-more-pop');
            const moreBtn = h('button', { type: 'button', class: 'pa-tab pa-more-btn', 'aria-haspopup': 'menu', title: 'More views' }, [h('span', { text: 'More' }), icon('chevron', 12)]);
            moreBtn.addEventListener('click', function () { pop.toggle(); });
            pop.anchor = moreBtn;
            // Portal to document.body so no scrollable/filtered ancestor offsets fixed coordinates.
            pop.onOpen = function () {
                const rect = moreBtn.getBoundingClientRect();
                const popW = pop.el.offsetWidth || 200;
                const left = Math.max(8, Math.min(rect.left, window.innerWidth - popW - 12));
                const top = Math.max(8, Math.min(rect.bottom + 6, window.innerHeight - 60));
                pop.el.style.top = Math.round(top) + 'px';
                pop.el.style.left = Math.round(left) + 'px';
            };
            more.forEach(function (tab) {
                const item = button(tab.label, 'pa-menu-item', function () { pop.close(); setTab(tab.key); });
                item.dataset.tab = tab.key;
                state.stageEls.tabs[tab.key] = item;
                pop.el.appendChild(item);
            });
            state.stageEls.moreBtn = moreBtn;
            state.stageEls.morePopEl = pop.el;
            document.body.appendChild(pop.el);
            nav.appendChild(h('div', { class: 'pa-more' }, [moreBtn]));
        }
        setTab(state.tab);
    }

    function renderChatLists() {
        (state.chatListEls || []).forEach(function (host) {
            if (!host) return;
            clear(host);
            const query = host.id === 'pa-chat-list' ? (document.getElementById('pa-chat-search')?.value || '').trim().toLowerCase() : '';
            const chats = query ? state.chats.filter(c => (c.title || 'New chat').toLowerCase().includes(query)) : state.chats;
            if (!chats.length) {
                host.appendChild(h('p', { class: 'pa-muted pa-chat-empty', text: query ? 'No matching conversations.' : 'No conversations yet.' }));
                return;
            }
            chats.forEach(function (chat) {
                const isRunning = !!(chat.running || state.runningChatIds[chat.id] || (state.busy && state.chat && state.chat.id === chat.id));
                const metaEl = h('span', { class: 'pa-chat-meta' }, [
                    isRunning ? h('span', { class: 'pa-chat-running', text: 'Working' }) : null,
                    isRunning ? ' · ' : '',
                    (chat.message_count || 0) + ' msg · ' + relativeTime(chat.last_message_at || chat.created_at),
                ]);
                const item = h('div', {
                    class: 'pa-chat-item' + (state.chat && state.chat.id === chat.id ? ' is-active' : '') + (isRunning ? ' is-running' : ''),
                }, [
                    h('button', { type: 'button', class: 'pa-chat-open', onclick: function () { openChat(chat.id); } }, [
                        h('span', { class: 'pa-chat-title', text: chat.title || 'New chat' }),
                        metaEl,
                    ]),
                    h('div', { class: 'pa-chat-actions' }, [
                        h('button', { type: 'button', class: 'pa-icon-btn', 'aria-label': 'Rename', onclick: function (event) { event.stopPropagation(); renameChat(chat); } }, [icon('chat', 14)]),
                        h('button', { type: 'button', class: 'pa-icon-btn is-danger', 'aria-label': 'Delete', onclick: function (event) { event.stopPropagation(); deleteChat(chat); } }, [icon('trash', 14)]),
                    ]),
                ]);
                host.appendChild(item);
            });
        });
        renderChatTitle();
        if (state.stageEls.switchPop && !state.stageEls.switchPop.el.hidden) renderChatSwitcher();
    }

    // Compact header: the current chat's title is also the chat switcher.
    function renderChatTitle() {
        const btn = state.stageEls.chatSwitch;
        if (!btn) return;
        const text = btn.querySelector('.pa-chat-switch-text');
        if (text) text.textContent = state.chat ? (state.chat.title || 'New chat') : 'New chat';
    }

    function renderChatSwitcher() {
        const pop = state.stageEls.switchPop;
        if (!pop) return;
        clear(pop.el);
        if (MODE === 'panel' && (state.projects || []).length) {
            const select = h('select', { class: 'pa-select pa-select-sm pa-switch-project', 'aria-label': 'Project' });
            (state.projects || []).forEach(function (project) {
                select.appendChild(h('option', { value: String(project.id), text: project.name + (project.writable ? '' : ' (read-only)') }));
            });
            select.appendChild(h('option', { value: 'personal', text: 'Personal (no project)' }));
            select.value = state.projectId ? String(state.projectId) : 'personal';
            select.addEventListener('change', function () { selectProject(select.value).then(renderChatSwitcher); });
            pop.el.appendChild(h('div', { class: 'pa-pop-title', text: 'Project' }));
            pop.el.appendChild(select);
        }
        pop.el.appendChild(button('New chat', 'pa-menu-item is-primary', function () { pop.close(); newChat(); }, 'plus'));
        pop.el.appendChild(h('div', { class: 'pa-pop-title', text: 'Recent' }));
        const list = h('div', { class: 'pa-switch-list' });
        if (!state.chats.length) list.appendChild(h('p', { class: 'pa-muted', text: 'No conversations yet.' }));
        state.chats.slice(0, 30).forEach(function (chat) {
            const active = state.chat && state.chat.id === chat.id;
            const isRunning = !!(chat.running || state.runningChatIds[chat.id] || (state.busy && active));
            list.appendChild(h('button', { type: 'button', class: 'pa-menu-item' + (active ? ' is-active' : '') + (isRunning ? ' is-running' : ''),
                onclick: function () { pop.close(); openChat(chat.id); } }, [
                h('span', { class: 'pa-menu-item-title', text: chat.title || 'New chat' }),
                h('span', { class: 'pa-menu-item-meta' }, [
                    isRunning ? h('span', { class: 'pa-chat-running', text: 'Working' }) : relativeTime(chat.last_message_at || chat.created_at),
                ]),
            ]));
        });
        pop.el.appendChild(list);
        pop.el.appendChild(h('div', { class: 'pa-pop-links' }, [
            button('All conversations', 'pa-link-btn', function () { pop.close(); openAgentPage(); }, 'external'),
        ]));
    }

    function openAgentPage(options) {
        const opts = options && !options.target ? options : {};   // ignore click events
        const ctx = currentContext();
        const params = new URLSearchParams();
        if (ctx.route && ctx.route !== 'agent') params.set('from', ctx.route);
        if (ctx.title && ctx.route !== 'agent') params.set('title', ctx.title);
        if (ctx.entity) {
            params.set('entity', ctx.entity.type || '');
            params.set('id', String(ctx.entity.id != null ? ctx.entity.id : ''));
        }
        const pid = (state.chat && state.chat.project_id) || state.projectId || (ctx.settings && ctx.settings.project_id);
        if (pid) params.set('project', pid);
        if (state.chat) params.set('chat', String(state.chat.id));
        if (opts.tab) params.set('tab', opts.tab);
        const url = '/agent?' + params.toString();
        if (body.dataset.embedded === '1' || opts.newTab) window.open(url, '_blank', 'noopener');
        else window.location.href = url;
    }

    // ---------------------------------------------------------------------
    // artifact side frame: what Pandora shows opens on the right, beside the chat
    // ---------------------------------------------------------------------
    state.frame = { items: [], active: null, hidden: false, els: null };
    const FRAME_MAX_ITEMS = 6;

    function frameHost() { return state.stageEls.frameHost || null; }

    function setFrameWidth(px) {
        const host = frameHost();
        if (host && px) host.style.setProperty('--pa-frame-w', Math.round(px) + 'px');
    }

    function buildFrame() {
        const aside = h('aside', { class: 'pa-frame', hidden: true, 'aria-label': 'Artifact beside the chat' });
        const resizer = h('div', { class: 'pa-frame-resizer', role: 'separator', 'aria-orientation': 'vertical',
            'aria-label': 'Resize the side frame', tabindex: '0', title: 'Drag to resize' });
        const tabs = h('div', { class: 'pa-frame-tabs', role: 'tablist', 'aria-label': 'Open artifacts' });
        const back = button('Chat', 'pa-btn pa-btn-sm pa-frame-back', function () { frameHide(); }, 'back');
        const closeAll = button('', 'pa-icon-btn pa-frame-close', function () { frameCloseAll(); }, 'close');
        closeAll.setAttribute('aria-label', 'Close the side frame');
        closeAll.title = 'Close the side frame';
        const content = h('div', { class: 'pa-frame-body' });
        aside.appendChild(resizer);
        aside.appendChild(h('div', { class: 'pa-frame-head' }, [back, tabs, closeAll]));
        aside.appendChild(content);
        state.frame.els = { aside: aside, tabs: tabs, content: content };

        const maxWidth = function (rect) {
            const outer = MODE === 'panel' ? window.innerWidth * 0.96 : rect.width;
            const host = frameHost();
            const dock = MODE !== 'panel' && host && host.classList.contains('has-dock') && !dockIsNarrow() ? DOCK_W : 0;
            return Math.max(320, outer - 340 - dock);
        };
        const commit = function () {
            persistUi();
            api('PUT', '/ui', { frame_width: state.ui.frame_width }).catch(function () { /* local copy is enough */ });
        };
        resizer.addEventListener('pointerdown', function (event) {
            event.preventDefault();
            const host = frameHost();
            if (!host) return;
            const rect = host.getBoundingClientRect();
            resizer.setPointerCapture(event.pointerId);
            host.classList.add('is-resizing');
            const move = function (ev) {
                const width = Math.max(300, Math.min(maxWidth(rect), rect.right - ev.clientX));
                state.ui.frame_width = Math.round(width);
                setFrameWidth(width);
                if (state.graphCtrl && isAgentGraphActiveInFrame()) state.graphCtrl.resize();
            };
            const up = function () {
                resizer.removeEventListener('pointermove', move);
                resizer.removeEventListener('pointerup', up);
                resizer.removeEventListener('pointercancel', up);
                host.classList.remove('is-resizing');
                commit();
            };
            resizer.addEventListener('pointermove', move);
            resizer.addEventListener('pointerup', up);
            resizer.addEventListener('pointercancel', up);
        });
        resizer.addEventListener('keydown', function (event) {
            if (event.key !== 'ArrowLeft' && event.key !== 'ArrowRight') return;
            event.preventDefault();
            const host = frameHost();
            const rect = host.getBoundingClientRect();
            const current = state.ui.frame_width || aside.getBoundingClientRect().width;
            const width = Math.max(300, Math.min(maxWidth(rect), current + (event.key === 'ArrowLeft' ? 40 : -40)));
            state.ui.frame_width = Math.round(width);
            setFrameWidth(width);
            if (state.graphCtrl && isAgentGraphActiveInFrame()) state.graphCtrl.resize();
            commit();
        });
        window.addEventListener('resize', updateFrameOverlay);
        if (state.ui.frame_width) setTimeout(function () { setFrameWidth(state.ui.frame_width); }, 0);
        return aside;
    }

    // Narrow surfaces show the frame over the chat (with a way back) instead of beside it.
    function updateFrameOverlay() {
        const host = frameHost();
        if (!host) return;
        const dockWidth = host.classList.contains('has-dock') && !dockIsNarrow() ? DOCK_W : 0;
        const floating = !state.dock || state.dock === 'side';   // the widget and the floating window are narrow
        const width = (MODE === 'panel' && floating) ? window.innerWidth : host.clientWidth - dockWidth;
        host.classList.toggle('is-frame-overlay', width < 880);
    }

    let frameRequest = 0;
    async function frameOpen(uid, version, options) {
        const token = ++frameRequest;
        if (!state.frame.els) { goToTab('artifacts'); return false; }
        let item;
        try { item = await fetchArtifact(uid, version); } catch (err) { showError(err.message); return false; }
        if (token !== frameRequest) return false;
        const items = state.frame.items;
        const index = items.findIndex(function (x) { return x.uid === uid; });
        if (index >= 0) items[index] = item;
        else {
            items.push(item);
            if (items.length > FRAME_MAX_ITEMS) items.shift();
        }
        state.frame.active = uid;
        state.frame.hidden = false;
        renderFrame(options && options.flash);
        return true;
    }

    // An artifact that is open in the frame was changed by Pandora: show the new version in place.
    async function frameRefresh(uid) {
        if (!state.frame.items.some(function (x) { return x.uid === uid; })) return false;
        let item;
        try { item = await fetchArtifact(uid); } catch (err) { return false; }
        state.frame.items = state.frame.items.map(function (x) {
            if (x.uid !== uid || item.version < x.latest_version) return x;
            if (x.version < x.latest_version) return Object.assign({}, x, { latest_version: item.latest_version, versions: item.versions });
            return item;
        });
        if (state.frame.active === uid) renderFrame(true); else renderFrameTabs();
        return true;
    }

    function frameCloseItem(uid) {
        if (uid === SESSION_GRAPH_UID) {
            setAgentGraphOpen(false, { persist: true });
            return;
        }
        state.frame.items = state.frame.items.filter(function (x) { return x.uid !== uid; });
        if (state.frame.active === uid) {
            const last = state.frame.items[state.frame.items.length - 1];
            state.frame.active = last ? last.uid : null;
        }
        renderFrame();
        renderAgentGraphToggle();
    }

    function frameCloseAll() {
        const hadGraph = state.frame.items.some(function (x) { return x.uid === SESSION_GRAPH_UID; });
        state.frame.items = [];
        state.frame.active = null;
        if (hadGraph) {
            state.agentGraphOpen = false;
            if (state.graphStageEl) state.graphStageEl.classList.remove('is-fullscreen');
            persistAgentGraphPref(false);
        }
        renderFrame();
        renderAgentGraphToggle();
    }

    function frameHide() {
        state.frame.hidden = true;
        renderFrame();
        renderAgentGraphToggle();
        focusComposer();
    }

    function renderFrameTabs() {
        const els = state.frame.els;
        if (!els) return;
        clear(els.tabs);
        state.frame.items.forEach(function (item) {
            const active = item.uid === state.frame.active;
            const tab = h('div', { class: 'pa-frame-tab' + (active ? ' is-active' : ''), role: 'tab', 'aria-selected': active ? 'true' : 'false' }, [
                h('button', { type: 'button', class: 'pa-frame-tab-open', title: item.title || item.uid, onclick: function () {
                    state.frame.active = item.uid;
                    renderFrame();
                } }, [icon(ARTIFACT_ICONS[item.kind] || 'file', 13), h('span', { text: item.title || item.uid })]),
                h('button', { type: 'button', class: 'pa-frame-tab-close', 'aria-label': 'Close ' + (item.title || 'artifact'),
                    onclick: function () { frameCloseItem(item.uid); } }, [icon('close', 11)]),
            ]);
            els.tabs.appendChild(tab);
        });
    }

    function renderFrame(flash) {
        const els = state.frame.els;
        const host = frameHost();
        if (!els || !host) return;
        const suppressedByArtifactsTab = state.tab === 'artifacts' && state.frame.active === SESSION_GRAPH_UID;
        const has = state.frame.items.length > 0 && !state.frame.hidden && !suppressedByArtifactsTab;
        els.aside.hidden = !has;
        host.classList.toggle('has-frame', has);
        updateFrameOverlay();
        if (state.stageEls.frameReopen) state.stageEls.frameReopen.hidden = has || suppressedByArtifactsTab || !state.frame.items.length;
        if (!has) { els.content.classList.remove('is-graph'); clear(els.content); renderAgentGraphToggle(); return; }
        renderFrameTabs();
        const item = state.frame.items.find(function (x) { return x.uid === state.frame.active; }) || state.frame.items[0];
        renderArtifactViewer(els.content, item, { inFrame: true });
        renderAgentGraphToggle();
        if (flash) {
            els.content.classList.remove('is-flash');
            void els.content.offsetWidth;
            els.content.classList.add('is-flash');
        }
    }

    // ---------------------------------------------------------------------
    // compact surfaces: the sidebar panel, a project's Pandora tab, the notebook.
    // Only the conversation; everything else is one click away on the full page.
    // ---------------------------------------------------------------------
    function headerIconButton(name, label, onClick) {
        const btn = button('', 'pa-icon-btn', onClick, name);
        btn.setAttribute('aria-label', label);
        btn.title = label;
        return btn;
    }

    function mountCompact(kind) {
        if (!ROOT) return;
        const embed = kind === 'embed';
        const titleBtn = h('button', { type: 'button', class: 'pa-chat-switch', 'aria-haspopup': 'dialog', title: 'Switch conversation' }, [
            h('span', { class: 'pa-chat-switch-text', text: 'New chat' }), icon('chevron', 12),
        ]);
        const switchPop = makePopover('pa-switch-pop');
        switchPop.anchor = titleBtn;
        switchPop.onOpen = renderChatSwitcher;
        titleBtn.addEventListener('click', function () { switchPop.toggle(); });
        state.stageEls.chatSwitch = titleBtn;
        state.stageEls.switchPop = switchPop;
        const reopen = headerIconButton('sidebar', 'Show the side frame again', function () { state.frame.hidden = false; renderFrame(); });
        reopen.hidden = true;
        state.stageEls.frameReopen = reopen;
        // Dashboard widget chat: "pop out" floats it as a window over any page, "dock" puts it back in the widget.
        const detachBtn = headerIconButton('external', 'Pop out into a floating window', function () { setDock('blob'); });
        detachBtn.hidden = true;
        const dockBtn = headerIconButton('dock', 'Dock back into the dashboard', function () { setDock('inline'); });
        dockBtn.hidden = true;
        const closeBtn = embed ? null : headerIconButton('close', 'Close (Esc)', function () { closePanel(); });
        state.stageEls.detachBtn = detachBtn;
        state.stageEls.dockBtn = dockBtn;
        state.stageEls.closeBtn = closeBtn;
        const header = h('header', { class: 'pa-panel-header pa-compact-header' }, [
            h('div', { class: 'pa-panel-title' }, [icon('spark', 16), h('div', { class: 'pa-switch-wrap' }, [titleBtn, switchPop.el])]),
            h('div', { class: 'pa-panel-header-actions' }, [
                reopen,
                headerIconButton('plus', 'New chat', function () { if (state.dock && state.dock !== 'side') startGuideChat(''); else newChat(); }),
                detachBtn,
                dockBtn,
                headerIconButton('expand', embed ? 'Open the full Pandora in a new tab' : 'Open the full Pandora', function () { openAgentPage(); }),
                closeBtn,
            ]),
        ]);
        state.stageEls.panelHeader = header;
        state.stageEls.banner = h('div', { class: 'pa-disabled-banner is-compact', hidden: true });
        const chatPanel = tabPanel('chat', buildChatPanel());
        chatPanel.hidden = false;
        const frame = buildFrame();
        const bodyEl = h('div', { class: 'pa-compact-body' }, [h('div', { class: 'pa-compact-chat' }, [chatPanel]), frame]);
        const shell = embed
            ? h('div', { class: 'pa-compact is-embed' })
            : h('aside', { class: 'pa-panel pa-compact', id: 'pa-panel', hidden: true, 'aria-label': 'Phonos Pandora' });
        shell.appendChild(header);
        shell.appendChild(state.stageEls.banner);
        shell.appendChild(bodyEl);
        state.stageEls.frameHost = shell;
        state.tab = 'chat';

        if (embed) {
            ROOT.appendChild(shell);
        } else {
            ROOT.appendChild(shell);
            state.stageEls.panel = shell;
            const toggle = function () {
                if (state.dock === 'inline') {   // the chat lives in the dashboard widget: bring it into view
                    const host = dockHost();
                    if (host && host.scrollIntoView) host.scrollIntoView({ behavior: 'smooth', block: 'center' });
                    focusComposer();
                    return;
                }
                if (shell.hidden) openPanel(); else closePanel();
            };

            document.querySelectorAll('[data-agent-open]').forEach(function (node) {
                const panelOnly = node.getAttribute('data-agent-open') === 'panel';
                node.addEventListener('click', function (event) {
                    event.preventDefault();
                    if (panelOnly) toggle();
                    else openAgentPage({ newTab: event.ctrlKey || event.metaKey || event.shiftKey });
                });
                if (!panelOnly) {
                    node.addEventListener('auxclick', function (event) {
                        if (event.button !== 1) return;
                        event.preventDefault();
                        openAgentPage({ newTab: true });
                    });
                }
            });
            document.addEventListener('keydown', function (event) {
                if (event.ctrlKey && event.shiftKey && (event.key === 'A' || event.key === 'a')) {
                    event.preventDefault();
                    toggle();
                }
                if (event.key !== 'Escape' || shell.hidden || event.defaultPrevented) return;
                if (state.openPopover) { state.openPopover.close(); return; }
                if (state.frame.items.length && !state.frame.hidden && shell.classList.contains('is-frame-overlay')) { frameHide(); return; }
                closePanel();
            });
        }

        Promise.all([loadConfig(), loadUi(), loadProjects().then(loadChats), loadSetup()]).then(async function () {
            if (!embed) { await purgeStoredTempChat(); watchDockHost(); }
            state.context = currentContext();
            applyUi();
            renderModelPicker();
            renderAutoRun();
            renderAgentGraphToggle();
            renderPrefControls();
            renderDisabledBanner();
            loadModels();
            const params = new URLSearchParams(window.location.search);
            const fromUrl = embed ? Number(params.get('chat')) : 0;
            const stored = Number(localStorage.getItem(STORE_CHAT));
            const last = fromUrl || (state.chats.some(function (c) { return c.id === stored; }) ? stored : 0);
            if (last) openChat(last, { focus: false }).catch(function () { /* ignore */ });
            if (state.ui.frame_width) setFrameWidth(state.ui.frame_width);
            if (!embed) setTimeout(maybeShowWelcome, 650);
        }).catch(function (err) {
            showError(err.message);
        });
    }

    // ---------------------------------------------------------------------
    // first-time setup, welcome card and guided tour
    // ---------------------------------------------------------------------
    const ONBOARDING_KEY = 'phonos.copilot.onboarding_seen';
    const SETUP_LATER_KEY = 'phonos.copilot.setup_later';

    function isAdminUser() { return !!(state.config && state.config.user && state.config.user.is_admin); }

    async function loadSetup() {
        try { state.setup = (await api('GET', '/setup')).setup; } catch (err) { state.setup = null; }
    }

    // Unknown (the request failed) counts as ready, so a hiccup never blocks the chat.
    function copilotReady() { return !state.setup || !!state.setup.ready; }

    function closeWelcome() {
        const pop = document.getElementById('pa-welcome-pop');
        if (pop && pop.parentNode) pop.parentNode.removeChild(pop);
    }

    function markOnboardingSeen() {
        try { localStorage.setItem(ONBOARDING_KEY, '1'); } catch (_) { /* ignore */ }
        if (!(state.ui && state.ui.onboarding_seen)) saveUi({ onboarding_seen: true });
        closeWelcome();
    }

    function onboardingSeen() {
        try { if (localStorage.getItem(ONBOARDING_KEY) === '1') return true; } catch (_) { /* ignore */ }
        return !!(state.ui && state.ui.onboarding_seen);
    }

    function openSetup(startAt) {
        closeWelcome();
        if (!window.PhonosCopilotSetup) { goToTab('settings'); return; }
        if (!state.setupDialog) {
            state.setupDialog = window.PhonosCopilotSetup.create({
                root: ROOT, h: h, icon: icon, button: button, clear: clear, api: api,
                hooks: {
                    currentLevel: function () {
                        const mine = ((state.ui && state.ui.defaults) || {}).privilege_level;
                        return LEVEL_NOTES[mine] ? mine : 'smart';
                    },
                    allowedLevels: function () { return allowedLevelsForUser(); },
                    connected: async function (info) {
                        state.setup = info;
                        state.pendingModel = null;
                        await loadConfig();
                        await loadModels(true);
                        renderPrefControls();
                        renderDisabledBanner();
                        renderMessages();
                    },
                    saveLevel: async function (level) {
                        await saveUi({ defaults: { privilege_level: level } });
                        if (state.chat || (state.pendingPrefs || {}).privilege_level) await setPref('privilege_level', level);
                        markOnboardingSeen();
                        renderAutoRun();
                    },
                    start: function () { showChat(); },
                    ask: function (text) {
                        showChat();
                        if (state.stageEls.input) { state.stageEls.input.value = text; sendMessage(); }
                    },
                    closed: function () { renderMessages(); renderDisabledBanner(); if (state.tab === 'settings') refreshSettings(); },
                },
            });
        }
        state.setupDialog.open(startAt).catch(function (err) { showError(err.message); });
    }

    function showChat() {
        if (state.stageEls.panel && state.stageEls.panel.hidden) openPanel();
        if (MODE === 'page') setTab('chat');
        focusComposer();
    }

    async function startOnboardingTour(promptText) {
        if (!copilotReady()) { openSetup(); return; }   // the tour is led by the model
        markOnboardingSeen();
        if (state.stageEls.panel && state.stageEls.panel.hidden) openPanel();
        try {
            await newChat();
            await setPref('tour_mode', 'onboarding');
            const msg = promptText || (
                'Give me an interactive walkthrough of Phonos! Start by inspecting and annotating the key parts of '
                + 'this page, then offer to switch to Submit Job to highlight the model cards and inputs.'
            );
            if (state.stageEls.input) {
                state.stageEls.input.value = msg;
                sendMessage();
            }
        } catch (err) {
            showError(err && err.message ? err.message : 'Could not start interactive tour.');
        }
    }

    // A tour chat only points things out. Ending it gives the same chat its normal abilities.
    async function endTour() {
        if (state.chat && state.tempChatId === state.chat.id) forgetTempChat();
        await setPref('tour_mode', '');
        if (window.PhonosUIPilot) {
            window.PhonosUIPilot.clearAnnotations();
            window.PhonosUIPilot.clearHighlight();
        }
        renderAutoRun();
        focusComposer();
    }

    function maybeShowWelcome() {
        if (state.setupDialog && state.setupDialog.isOpen()) return;
        const ready = copilotReady();
        if (ready) return;
        let later = false;
        try { later = sessionStorage.getItem(SETUP_LATER_KEY) === '1'; } catch (_) { /* ignore */ }
        if (!isAdminUser() || later) return;
        if (MODE === 'page') { openSetup(); return; }
        const anchor = document.getElementById('pa-header-toggle') || document.querySelector('[data-agent-open="panel"]');
        if (!anchor || document.getElementById('pa-welcome-pop')) return;

        const dismiss = function () {
            try { sessionStorage.setItem(SETUP_LATER_KEY, '1'); } catch (_) { /* ignore */ }
            closeWelcome();
        };
        const action = function (label, primary, onClick) {
            return h('button', { type: 'button', class: 'pa-welcome-btn' + (primary ? ' is-primary' : ''), onclick: onClick }, [label]);
        };
        ROOT.appendChild(h('div', { id: 'pa-welcome-pop', class: 'pa-welcome-pop', role: 'dialog', 'aria-label': 'Phonos Pandora' }, [
            h('div', { class: 'pa-welcome-head' }, [
                h('img', { src: '/static/img/copilot-protein.svg', class: 'pa-welcome-img', alt: '' }),
                h('div', { class: 'pa-welcome-titles' }, [h('strong', { text: 'Set up Pandora' })]),
                h('button', { type: 'button', class: 'pa-welcome-close', 'aria-label': 'Dismiss', title: 'Dismiss', onclick: dismiss }, ['×']),
            ]),
            h('p', { class: 'pa-welcome-body', text: 'Connect a model on this server or a cloud provider. Pandora tests it before saving.' }),
            h('div', { class: 'pa-welcome-actions' }, [action('Set up Pandora', true, function () { openSetup('model'); })]),
            h('button', { type: 'button', class: 'pa-welcome-skip', onclick: dismiss }, ['Later']),
        ]));
    }

    // The floating panel lies over the right edge of the page. Phonos drawers that also slide in from
    // the right (job details, file preview) read --pa-panel-w from <html> and stop at the panel's left
    // edge instead of hiding behind it (see "page drawers beside the panel" in agent.css).
    function syncPanelInset() {
        const root = document.documentElement;
        const panel = state.stageEls.panel;
        if (!panel || panel.hidden || MODE === 'page' || (state.dock && state.dock !== 'side')) {
            root.classList.remove('pa-panel-open');
            root.style.removeProperty('--pa-panel-w');
            return;
        }
        root.style.setProperty('--pa-panel-w', Math.round(panel.getBoundingClientRect().width) + 'px');
        root.classList.add('pa-panel-open');
        if (!state.panelInsetObserver && window.ResizeObserver) {
            state.panelInsetObserver = new ResizeObserver(syncPanelInset);
            state.panelInsetObserver.observe(panel);
        }
    }

    function openPanel() {
        const panel = state.stageEls.panel;
        if (!panel) return;
        panel.hidden = false;
        if (state.stageEls.orb) state.stageEls.orb.classList.add('is-open');
        document.querySelectorAll('#pa-header-toggle, [data-agent-open="panel"]').forEach(function (node) {
            node.classList.add('is-open');
            node.setAttribute('aria-expanded', 'true');
        });
        state.context = currentContext();
        renderContextBar();
        updateFrameOverlay();
        syncPanelInset();
        focusComposer();
    }

    function closePanel() {
        const panel = state.stageEls.panel;
        if (!panel) return;
        if (state.dock === 'inline') return;   // the widget chat has no close: pop it out, or reload the page
        if (state.dock === 'blob') setDock('side');
        panel.hidden = true;
        if (state.stageEls.orb) state.stageEls.orb.classList.remove('is-open');
        document.querySelectorAll('#pa-header-toggle, [data-agent-open="panel"]').forEach(function (node) {
            node.classList.remove('is-open');
            node.setAttribute('aria-expanded', 'false');
        });
        syncPanelInset();
    }

    // ---------------------------------------------------------------------
    // page (/agent): chats on the left, the work in the middle, the side frame on the right
    // ---------------------------------------------------------------------
    function setSidebar(open) {
        const shell = frameHost();
        if (!shell) return;
        shell.classList.toggle('is-side-collapsed', !open);
        state.ui.sidebar = !!open;
        persistUi();
    }

    function dockCloseButton(label, onClick) {
        const close = button('', 'pa-icon-btn pa-dock-close', onClick, 'close');
        close.setAttribute('aria-label', label);
        close.title = label;
        return close;
    }

    // The right-hand sidebar: a plan section and a tools section, each shown or hidden on its own.
    function buildDock() {
        const count = h('span', { class: 'pa-dock-count' });
        const bar = h('span');
        const track = h('div', { class: 'pa-plan-progress', role: 'progressbar', 'aria-label': 'Plan progress', 'aria-valuemin': '0' }, [bar]);
        const planBody = h('div', { class: 'pa-dock-body', 'aria-live': 'polite' });
        const planFoot = h('div', { class: 'pa-dock-foot' }, [button('Clear plan', 'pa-btn pa-btn-sm', function () { clearPlan(); })]);
        const planSection = h('section', { class: 'pa-dock-section is-plan', hidden: true, 'aria-label': 'Plan of this chat' }, [
            h('div', { class: 'pa-dock-head' }, [icon('list', 15), h('strong', { text: 'Plan' }), count,
                dockCloseButton('Hide the plan', function () { toggleDockSection('plan'); })]),
            track,
            planBody,
            planFoot,
        ]);
        const toolsMeta = h('span', { class: 'pa-dock-count' });
        const toolsFilter = h('input', { type: 'search', class: 'pa-dock-filter', placeholder: 'Filter tool calls…', 'aria-label': 'Filter tool calls', hidden: true });
        toolsFilter.addEventListener('input', function () { renderDockTools(dockToolTurns()); });
        const toolsBody = h('div', { class: 'pa-dock-body' });
        const toolsSection = h('section', { class: 'pa-dock-section is-tools', hidden: true, 'aria-label': 'Tool calls of this chat' }, [
            h('div', { class: 'pa-dock-head' }, [icon('tools', 15), h('strong', { text: 'Tools' }), toolsMeta,
                dockCloseButton('Hide the tool calls', function () { toggleDockSection('tools'); })]),
            toolsFilter,
            toolsBody,
        ]);
        const aside = h('aside', { class: 'pa-dock', hidden: true, 'aria-label': 'Plan and tools' }, [planSection, toolsSection]);
        Object.assign(state.stageEls, {
            dock: aside, dockPlan: planSection, dockTools: toolsSection,
            planBody: planBody, planCount: count, planBar: bar, planBarTrack: track, planFoot: planFoot,
            toolsBody: toolsBody, toolsMeta: toolsMeta, toolsFilter: toolsFilter,
        });
        // The default plan state depends on the window width.
        let narrow = dockIsNarrow();
        window.addEventListener('resize', function () {
            if (dockIsNarrow() !== narrow) { narrow = !narrow; renderDock(); }
        });
        return aside;
    }

    // A top-bar switch for one sidebar section: icon, name and a count.
    function dockToggle(iconName, label, title, onClick) {
        return h('button', { type: 'button', class: 'pa-dock-toggle', title: title, 'aria-label': title, 'aria-pressed': 'false', onclick: onClick }, [
            icon(iconName, 15),
            h('span', { class: 'pa-dock-toggle-label', text: label }),
            h('span', { class: 'pa-dock-toggle-count', hidden: true }),
        ]);
    }

    function mountPage() {
        if (!ROOT) return;
        if (body.dataset.embedded === '1') { mountCompact('embed'); return; }
        const sidebar = h('aside', { class: 'pa-side' }, [
            h('div', { class: 'pa-side-head' }, [
                h('div', { class: 'pa-side-brand' }, [icon('spark', 20), h('strong', { text: 'Pandora' })]),
                button('New', 'pa-btn pa-btn-primary pa-btn-sm', function () { newChat(); }, 'plus'),
                headerIconButton('close', 'Close chat list', () => setSidebar(false)),
            ]),
            h('div', { class: 'pa-side-project' }, [
                h('label', { class: 'pa-side-section-title', for: 'pa-project-picker', text: 'Project' }),
                (function () {
                    const select = h('select', { id: 'pa-project-picker', class: 'pa-select pa-project-picker', 'aria-label': 'Project for Pandora' });
                    select.addEventListener('change', function () { selectProject(select.value); });
                    state.stageEls.projectPicker = select;
                    return select;
                })(),
                (function () {
                    const link = h('a', { class: 'pa-link pa-project-link', href: '#', hidden: true, text: 'Open project in Phonos' });
                    state.stageEls.projectLink = link;
                    return link;
                })(),
            ]),
            h('div', { class: 'pa-side-section-title', text: 'Chats in this project' }),
            h('input', { type: 'search', id: 'pa-chat-search', placeholder: 'Search chat titles', 'aria-label': 'Search chat titles', oninput: renderChatLists }),
            h('div', { class: 'pa-side-list', id: 'pa-chat-list' }),
            h('div', { class: 'pa-side-foot' }, [
                h('span', { class: 'pa-muted', text: 'Phonos data is read-only to Pandora; workspace edits are undoable.' }),
            ]),
        ]);
        const panels = [
            tabPanel('chat', buildChatPanel()),
            tabPanel('knowledge', h('div')),
            tabPanel('artifacts', h('div')),
            tabPanel('workspace', h('div')),
            tabPanel('workflows', h('div')),
            tabPanel('models', h('div')),
            tabPanel('runs', h('div')),
            tabPanel('tools', h('div')),
            tabPanel('context', h('div')),
            tabPanel('stats', h('div')),
            tabPanel('settings', h('div')),
        ];
        const topNav = h('nav', { class: 'pa-tabs', role: 'tablist', 'aria-label': 'Pandora views' });
        state.stageEls.topNav = topNav;
        state.stageEls.renderTopTabs = renderTopTabs;
        const sideToggle = headerIconButton('sidebar', 'Show or hide the chat list', function () {
            setSidebar(frameHost().classList.contains('is-side-collapsed'));
        });
        const reopen = headerIconButton('sidebar', 'Show the side frame again', function () { state.frame.hidden = false; renderFrame(); });
        reopen.classList.add('pa-frame-reopen');
        reopen.hidden = true;
        state.stageEls.frameReopen = reopen;
        const gear = h('button', { type: 'button', class: 'pa-tab pa-gear', title: 'Settings', 'aria-label': 'Settings',
            onclick: function () { setTab('settings'); } }, [icon('gear', 15)]);
        state.stageEls.gear = gear;
        const dock = buildDock();
        const planToggle = dockToggle('list', 'Plan', 'Show or hide the plan', function () { toggleDockSection('plan'); });
        const toolsToggle = dockToggle('tools', 'Tools', 'Show or hide the tool calls of this chat', function () { toggleDockSection('tools'); });
        const graphToggle = dockToggle('graph', 'Graph', 'Open Agent Graph as artifact (Ctrl+Shift+G)', function () { toggleAgentGraph(); });
        state.stageEls.planToggle = planToggle;
        state.stageEls.toolsToggle = toolsToggle;
        state.stageEls.graphToggle = graphToggle;
        const topbar = h('header', { class: 'pa-topbar' }, [
            sideToggle,
            h('div', { class: 'pa-topbar-title' }, [h('h1', { text: 'Pandora' })]),
            topNav,
            h('div', { class: 'pa-topbar-actions' }, [h('div', { class: 'pa-dock-toggles', role: 'group', 'aria-label': 'Sidebar' }, [planToggle, toolsToggle, graphToggle]), button('Runs', 'pa-btn pa-btn-sm', inspectRuns), reopen, gear]),
        ]);
        document.addEventListener('keydown', function (ev) {
            if ((ev.ctrlKey || ev.metaKey) && ev.shiftKey && String(ev.key || '').toLowerCase() === 'g') {
                ev.preventDefault();
                toggleAgentGraph();
            }
        });
        state.stageEls.topbar = topbar;
        state.stageEls.banner = h('div', { class: 'pa-disabled-banner', hidden: true });
        const main = h('main', { class: 'pa-main' }, [topbar, state.stageEls.banner,
            h('div', { class: 'pa-main-body' }, panels)]);
        const frame = buildFrame();
        const stage = h('div', { class: 'pa-shell' }, [sidebar, main, dock, frame]);
        sidebar.addEventListener('click', function (event) {
            if (window.matchMedia('(max-width: 1100px)').matches && event.target.closest('.pa-chat-item, .pa-side-head .pa-btn-primary')) setSidebar(false);
        });
        state.stageEls.frameHost = stage;
        if (state.ui.sidebar === false) stage.classList.add('is-side-collapsed');
        ROOT.appendChild(stage);
        state.chatListEls.push(document.getElementById('pa-chat-list'));
        const params = new URLSearchParams(window.location.search);
        if (params.get('tab')) state.tab = params.get('tab');
        if (params.get('project')) {
            const urlPid = Number(params.get('project'));
            if (urlPid > 0) state.projectId = urlPid;
        }
        renderTopTabs();

        Promise.all([loadConfig(), loadUi(), loadProjects().then(loadChats), loadTools(), loadSetup()]).then(function () {
            state.context = currentContext();
            if (stage.classList.contains('is-side-collapsed') !== (state.ui.sidebar === false)) setSidebar(state.ui.sidebar !== false);
            applyUi();
            renderModelPicker();
            renderAutoRun();
            renderAgentGraphToggle();
            renderPrefControls();
            renderDisabledBanner();
            loadModels();
            // ?chat= wins; otherwise resume the last chat only if it belongs to the selected project.
            const fromUrl = Number(params.get('chat'));
            const stored = Number(localStorage.getItem(STORE_CHAT));
            const last = fromUrl || (state.chats.some(function (c) { return c.id === stored; }) ? stored : 0);
            if (last) openChat(last, { focus: false }).catch(function () { /* ignore */ });
            if (state.ui.frame_width) setFrameWidth(state.ui.frame_width);
            setTimeout(maybeShowWelcome, 300);
        }).catch(function (err) { showError(err.message); });
    }

    // Other Phonos pages (viewer, notebook, project tab) can put an artifact in Pandora's side frame.
    window.PhonosCopilot = Object.assign(window.PhonosCopilot || {}, {
        open: function (opts) { return openAgentPage(opts); },
        showArtifact: function (uid, version) { return frameOpen(String(uid || ''), version || null, { flash: true }); },
        setLevel: function (level) { if (UI_LEVELS.indexOf(level) >= 0) return saveUi({ level: level }); return null; },
        // The dashboard is about to hide the widget the chat sits in: let the chat float instead.
        floatWidgetChat: function () { if (state.dock === 'inline') setDock('blob'); },
        startTour: function (text) { return startOnboardingTour(text); },
    });

    // ---------------------------------------------------------------------
    // dashboard widget chat: a normal Pandora chat that lives in the widget and can pop out as a window
    // ---------------------------------------------------------------------
    // The panel element is one and the same everywhere; only its home changes:
    //   side   the right-hand sidebar (default, all other pages)
    //   inline inside the dashboard widget (#dash-copilot-host)
    //   blob   a floating, draggable window over whatever page is open
    // Temporary page-guide chats (removed 2026-12-18) that an older page left behind are still cleaned up below.
    const TEMP_CHAT_KEY = 'phonos.copilot.temp_chat';
    const BLOB_POS_KEY = 'phonos.copilot.blob.pos';
    state.dock = 'side';
    state.tempChatId = null;

    function dockHost() {
        const host = document.getElementById('dash-copilot-host');
        return host && host.isConnected ? host : null;
    }

    function dockHostUsable() {
        const host = dockHost();
        return !!(host && host.closest('[data-dash-widget]') && host.closest('[data-dash-widget]').offsetParent !== null);
    }

    function rememberTempChat(id) {
        state.tempChatId = id;
        try { sessionStorage.setItem(TEMP_CHAT_KEY, String(id)); } catch (_) { /* ignore */ }
    }

    function forgetTempChat() {
        state.tempChatId = null;
        try { sessionStorage.removeItem(TEMP_CHAT_KEY); } catch (_) { /* ignore */ }
    }

    async function dropChatQuietly(id) {
        try { await api('DELETE', '/chats/' + id); } catch (_) { /* already gone */ }
        state.chats = (state.chats || []).filter(function (item) { return item.id !== id; });
        try { if (Number(localStorage.getItem(STORE_CHAT)) === id) localStorage.removeItem(STORE_CHAT); } catch (_) { /* ignore */ }
    }

    // A reload ends the temporary chat. The page-hide hook below does the delete; this catches what it missed.
    async function purgeStoredTempChat() {
        let id = 0;
        try { id = Number(sessionStorage.getItem(TEMP_CHAT_KEY)) || 0; } catch (_) { id = 0; }
        if (!id) return;
        forgetTempChat();
        await dropChatQuietly(id);
    }

    window.addEventListener('pagehide', function () {
        const id = state.tempChatId;
        if (!id) return;
        try {
            fetch('/api/agent/chats/' + id, {
                method: 'DELETE', keepalive: true, credentials: 'same-origin',
                headers: { 'Accept': 'application/json', 'X-CSRF-Token': CSRF },
            }).catch(function () { /* the next load purges it */ });
        } catch (_) { /* ignore */ }
    });

    function updateDockButtons() {
        const els = state.stageEls;
        const dock = state.dock;
        if (els.detachBtn) els.detachBtn.hidden = dock !== 'inline';
        if (els.dockBtn) els.dockBtn.hidden = !(dock === 'blob' && dockHostUsable());
        if (els.closeBtn) els.closeBtn.hidden = dock === 'inline';
        if (els.chatSwitch) els.chatSwitch.classList.toggle('is-static', dock !== 'side');
        const widget = document.querySelector('.dash-v5-copilot');
        if (widget) widget.classList.toggle('is-chat', dock === 'inline' && !!dockHost());
    }

    function placeBlob(left, top) {
        const panel = state.stageEls.panel;
        if (!panel) return;
        const w = panel.offsetWidth || 400;
        const h = panel.offsetHeight || 500;
        const x = Math.max(8, Math.min(Math.round(left), window.innerWidth - Math.min(w, window.innerWidth) - 8));
        const y = Math.max(8, Math.min(Math.round(top), window.innerHeight - Math.min(h, window.innerHeight) - 8));
        panel.style.left = x + 'px';
        panel.style.top = y + 'px';
        panel.style.right = 'auto';
        panel.style.bottom = 'auto';
        return { left: x, top: y };
    }

    function resetBlobPlace() {
        const panel = state.stageEls.panel;
        if (!panel) return;
        ['left', 'top', 'right', 'bottom'].forEach(function (side) { panel.style[side] = ''; });
    }

    function setDock(mode) {
        const panel = state.stageEls.panel;
        if (!panel || MODE === 'page') return;
        if (mode === 'inline' && !dockHostUsable()) mode = 'blob';
        state.dock = mode;
        panel.classList.toggle('is-inline', mode === 'inline');
        panel.classList.toggle('is-blob', mode === 'blob');
        if (mode === 'inline') {
            dockHost().appendChild(panel);
            resetBlobPlace();
            panel.hidden = false;
            if (state.stageEls.orb) state.stageEls.orb.classList.add('is-open');
        } else {
            if (panel.parentNode !== ROOT) ROOT.appendChild(panel);
            if (mode === 'blob') {
                panel.hidden = false;
                resetBlobPlace();
                try {
                    const saved = JSON.parse(localStorage.getItem(BLOB_POS_KEY) || 'null');
                    if (saved && typeof saved.left === 'number' && typeof saved.top === 'number') placeBlob(saved.left, saved.top);
                } catch (_) { /* default corner from CSS */ }
            } else {
                resetBlobPlace();
            }
        }
        updateDockButtons();
        syncPanelInset();
        updateFrameOverlay();
        focusComposer();
    }

    // The window is dragged by its header (not by the buttons in it).
    function enableBlobDrag() {
        const header = state.stageEls.panelHeader;
        const panel = state.stageEls.panel;
        if (!header || !panel || header.dataset.dragReady) return;
        header.dataset.dragReady = '1';
        let drag = null;
        header.addEventListener('pointerdown', function (event) {
            if (state.dock !== 'blob' || event.button !== 0 || event.target.closest('button, a, input, select, textarea')) return;
            const rect = panel.getBoundingClientRect();
            drag = { x: event.clientX, y: event.clientY, left: rect.left, top: rect.top };
            header.setPointerCapture(event.pointerId);
            panel.classList.add('is-dragging');
        });
        header.addEventListener('pointermove', function (event) {
            if (!drag) return;
            placeBlob(drag.left + event.clientX - drag.x, drag.top + event.clientY - drag.y);
        });
        const stop = function (event) {
            if (!drag) return;
            drag = null;
            panel.classList.remove('is-dragging');
            try { header.releasePointerCapture(event.pointerId); } catch (_) { /* ignore */ }
            const left = parseFloat(panel.style.left);
            const top = parseFloat(panel.style.top);
            if (!isNaN(left) && !isNaN(top)) {
                try { localStorage.setItem(BLOB_POS_KEY, JSON.stringify({ left: left, top: top })); } catch (_) { /* ignore */ }
            }
        };
        header.addEventListener('pointerup', stop);
        header.addEventListener('pointercancel', stop);
        window.addEventListener('resize', function () {
            if (state.dock === 'blob' && panel.style.left) placeBlob(parseFloat(panel.style.left) || 0, parseFloat(panel.style.top) || 0);
        });
    }

    // Leaving the dashboard destroys the widget and with it the panel's home: float the chat instead of losing it.
    function watchDockHost() {
        enableBlobDrag();
        const area = document.getElementById('content-area');
        if (!area || !window.MutationObserver || state.dockObserver) return;
        state.dockObserver = new MutationObserver(function () {
            const panel = state.stageEls.panel;
            if (panel && state.dock === 'inline' && !panel.isConnected) setDock('blob');
            else updateDockButtons();
        });
        state.dockObserver.observe(area, { childList: true });
    }

    async function startGuideChat(text) {
        const panel = state.stageEls.panel;
        if (!panel) return;
        // The widget opens a normal, saved Pandora chat (the explain-only "page guide" mode was removed 2026-12-18).
        if (text || !state.chat) {
            await newChat();
            renderChatLists();
        }
        setDock(dockHostUsable() ? 'inline' : 'blob');
        state.context = currentContext();
        setTab('chat');
        if (!text) { focusComposer(); return; }
        if (state.stageEls.input) {
            state.stageEls.input.value = text;
            sendMessage();
        }
    }

    // Landing-page widget: send the text into a new Pandora chat right away.
    window.PhonosCopilotStart = async function (promptText) {
        const text = String(promptText || '').trim();
        try {
            if (!copilotReady()) { openSetup(); return; }
            if (MODE === 'page' || !state.stageEls.panel) {
                showChat();
                if (!text) { focusComposer(); return; }
                await newChat();
                setTab('chat');
                if (state.stageEls.input) { state.stageEls.input.value = text; sendMessage(); }
                return;
            }
            await startGuideChat(text);
        } catch (err) {
            showError(err && err.message ? err.message : 'Could not start Pandora.');
        }
    };

    // Global bridge for 3D Viewer & Notebook IDE 1-click Pandora prompts
    window.PhonosCopilotAsk = function (promptText) {
        try {
            // Keep the user on the page they asked from: open the side panel, not the full page.
            const panel = state.stageEls && state.stageEls.panel;
            if (MODE !== 'page' && panel && panel.hidden) openPanel();
            setTimeout(function () {
                if (state.stageEls && state.stageEls.input) {
                    state.stageEls.input.value = String(promptText || '');
                    setTab('chat');
                    focusComposer();
                }
            }, 120);
        } catch (_) {}
    };

    // ---------------------------------------------------------------------
    // boot
    // ---------------------------------------------------------------------
    function boot() {
        if (!ROOT) return;
        if (MODE === 'page') mountPage();
        else mountCompact('panel');
        const root = document.getElementById('phonos-agent-root');
        if (root) root.dataset.level = state.ui.level || 'simple';
        consumePendingAction();
        if (window.PhonosAgentContext) {
            window.PhonosAgentContext.subscribe(function (context) {
                state.context = context;
                if (typeof window.PhonosAgentContext.publishPage === 'function') window.PhonosAgentContext.publishPage();
                renderContextBar();
                if (!state.chat && !state.messages.length) renderMessages();
                if (state.tab === 'context' && state.stageEls.panels && state.stageEls.panels.context) {
                    renderContextPanel(state.stageEls.panels.context);
                }
            });
        }
    }

    // A web page cannot open a file on the local disk; the browser answers a click on such a link with a security
    // error. Say what to do instead.
    document.addEventListener('click', function (event) {
        const link = event.target && event.target.closest ? event.target.closest('a[href]') : null;
        if (!link || !/^\s*file:/i.test(link.getAttribute('href') || '')) return;
        event.preventDefault();
        showError('A link to a file on a local disk cannot be opened from the browser. Use Download, or ask Pandora to put the file in the workspace.');
    }, true);

    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', boot);
    else boot();
})();
