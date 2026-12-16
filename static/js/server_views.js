/* Server Settings inside the main app.
 *
 * Containers and Model Library get their own sidebar entries; the other Server Settings
 * sections (health, users, API keys, endpoints, network, updates) live under the one "Settings"
 * sidebar entry: a single tab bar (the .settings-subnav component) with two rows - the account
 * sections of the personal Settings page, and (admins) the server sections. The personal page
 * (app.js) adds serverGroupHtml() to its own bar; the server pages build the whole bar in sectionTabs().
 * Each view fetches one panel from /admin/fragment/<panel>
 * (same markup as /admin/settings) and mounts it with the existing hub scripts, loaded on first use.
 *
 * Adding a section: one VIEWS entry (group 'settings' puts it in the tab bar), one ICONS entry,
 * a panel_<name>.html partial and a breadcrumb label in app.js.
 */
(function () {
    'use strict';

    const T = (key, fallback) => {
        try {
            const v = window.i18n && window.i18n.t ? window.i18n.t(key) : key;
            return v && v !== key ? v : fallback;
        } catch (e) { return fallback; }
    };
    const esc = (v) => String(v == null ? '' : v).replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

    // app view -> [hub panel, title key, fallback title, group]
    const VIEWS = {
        containers: ['containers', 'hub.tabs.containers', 'Containers', 'infra'],
        'model-library': ['models', 'hub.tabs.models', 'Model Library', 'infra'],
        'server-overview': ['overview', 'hub.tabs.overview', 'Overview & Health', 'settings'],
        'server-users': ['users', 'hub.tabs.users', 'Users', 'settings'],
        'server-access': ['access', 'hub.tabs.access', 'Access', 'settings'],
        'server-keys': ['keys', 'hub.tabs.keys', 'API Keys', 'settings'],
        'server-endpoints': ['endpoints', 'hub.tabs.endpoints', 'Endpoints', 'settings'],
        'server-network': ['network', 'hub.tabs.network', 'Network & Access', 'settings'],
        'server-updates': ['updates', 'hub.tabs.updates', 'Updates & Instance', 'settings'],
        'server-dependencies': ['dependencies', 'hub.tabs.dependencies', 'Dependencies', 'settings'],
    };
    // 14 px stroke icons for the section tabs (same style as the Settings page tabs).
    const ICONS = {
        overview: '<polyline points="22 12 18 12 15 21 9 3 6 12 2 12"/>',
        users: '<path d="M17 21v-2a4 4 0 0 0-4-4H5a4 4 0 0 0-4 4v2"/><circle cx="9" cy="7" r="4"/><path d="M23 21v-2a4 4 0 0 0-3-3.87"/><path d="M16 3.13a4 4 0 0 1 0 7.75"/>',
        access: '<path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/><polyline points="9 12 11 14 15 10"/>',
        keys: '<path d="M21 2l-2 2m-7.61 7.61a5.5 5.5 0 1 1-7.78 7.78 5.5 5.5 0 0 1 7.78-7.78zm0 0L15.5 7.5m0 0l3 3L22 7l-3-3m-3.5 3.5L19 4"/>',
        endpoints: '<circle cx="18" cy="5" r="3"/><circle cx="6" cy="12" r="3"/><circle cx="18" cy="19" r="3"/><line x1="8.59" y1="13.51" x2="15.42" y2="17.49"/><line x1="15.41" y1="6.51" x2="8.59" y2="10.49"/>',
        network: '<circle cx="12" cy="12" r="10"/><line x1="2" y1="12" x2="22" y2="12"/><path d="M12 2a15.3 15.3 0 0 1 4 10 15.3 15.3 0 0 1-4 10 15.3 15.3 0 0 1-4-10 15.3 15.3 0 0 1 4-10z"/>',
        updates: '<polyline points="8 17 12 21 16 17"/><line x1="12" y1="12" x2="12" y2="21"/><path d="M20.88 18.09A5 5 0 0 0 18 9h-1.26A8 8 0 1 0 3 16.29"/>',
        dependencies: '<path d="M21 16V8a2 2 0 0 0-1-1.73l-7-4a2 2 0 0 0-2 0l-7 4A2 2 0 0 0 3 8v8a2 2 0 0 0 1 1.73l7 4a2 2 0 0 0 2 0l7-4A2 2 0 0 0 21 16z"/><polyline points="3.27 6.96 12 12.01 20.73 6.96"/><line x1="12" y1="22.08" x2="12" y2="12"/>',
        external: '<path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"/><polyline points="15 3 21 3 21 9"/><line x1="10" y1="14" x2="21" y2="3"/>',
        // the personal Settings sections (same icons as the Settings page's own tabs)
        account: '<path d="M20 21v-2a4 4 0 0 0-4-4H8a4 4 0 0 0-4 4v2"/><circle cx="12" cy="7" r="4"/>',
        security: '<path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/>',
        preferences: '<line x1="4" y1="21" x2="4" y2="14"/><line x1="4" y1="10" x2="4" y2="3"/><line x1="12" y1="21" x2="12" y2="12"/><line x1="12" y1="8" x2="12" y2="3"/><line x1="20" y1="21" x2="20" y2="16"/><line x1="20" y1="12" x2="20" y2="3"/><line x1="1" y1="14" x2="7" y2="14"/><line x1="9" y1="8" x2="15" y2="8"/><line x1="17" y1="16" x2="23" y2="16"/>',
        privacy: '<rect x="3" y="11" width="18" height="11" rx="2" ry="2"/><path d="M7 11V7a5 5 0 0 1 10 0v4"/>',
        support: '<circle cx="12" cy="12" r="10"/><path d="M9.09 9a3 3 0 0 1 5.83 1c0 2-3 3-3 3"/><line x1="12" y1="17" x2="12.01" y2="17"/>',
    };
    // The sections of the personal Settings page (id, i18n key, fallback label).
    const PERSONAL = [
        ['account', 'settings.sections.account', 'Account'],
        ['security', 'settings.sections.security', 'Security'],
        ['preferences', 'settings.sections.preferences', 'Preferences'],
        ['privacy', 'settings.sections.privacy', 'Privacy & Data'],
        ['support', 'settings.sections.support', 'Support & Legal'],
    ];
    const ANCHOR_KEY = 'phonos-settings-anchor';
    const SHORT = { overview: 'Overview', users: 'Users', access: 'Access', keys: 'API Keys', endpoints: 'Endpoints', network: 'Network', updates: 'Updates', dependencies: 'Dependencies' };
    const icon = (name) => `<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true">${ICONS[name] || ''}</svg>`;
    const VIEW_OF_PANEL = Object.fromEntries(Object.entries(VIEWS).map(([v, d]) => [d[0], v]));
    const CSS = ['admin_hub.css', 'admin_containers.css', 'admin_endpoints.css', 'admin_access.css', 'admin_library.css', 'server_views.css', 'deps_installer.css'];
    const JS = ['hub_dialog.js', 'admin_models.js', 'admin_library_tabs.js', 'admin_ollama.js', 'admin_databases.js', 'admin_cloud.js', 'admin_containers.js', 'admin_endpoints.js', 'admin_access.js', 'deps_installer.js', 'admin_hub.js'];
    // Fallback cache-buster: this script's own query string (?m=<mtime> from url_for). The fragment
    // normally sends mtime-stamped URLs for every hub file (data-assets), so each file busts on its own.
    const OWN_QUERY = (() => { try { return new URL(document.currentScript.src).search; } catch (e) { return ''; } })();
    let scriptsReady = null;

    // "#model-library/ollama": the app rewrites the address to "#model-library" when it opens the view, before the
    // Model Library scripts are loaded. Note the wanted subtab now; admin_library_tabs.js uses it once.
    function noteLibraryTab() {
        const m = /^#model-library\/([a-z]+)$/.exec(window.location.hash);
        if (m) window.PhonosLibraryWanted = m[1];
    }
    noteLibraryTab();
    window.addEventListener('hashchange', noteLibraryTab, true);

    const isAdmin = () => !!(window.PHONOS_CONFIG && (window.PHONOS_CONFIG.isAdmin || window.PHONOS_CONFIG.systemRole === 'admin'));
    const assetUrl = (assets, dir, f) => (assets && assets[f]) || `/static/${dir}/${f}${OWN_QUERY}`;

    /** Adds the hub stylesheets once; resolves when they are loaded so the panel never renders unstyled. */
    function ensureCss(assets) {
        return Promise.all(CSS.map((f) => {
            if (document.querySelector(`link[data-sv-css="${f}"]`)) return null;
            return new Promise((resolve) => {
                const l = document.createElement('link');
                l.rel = 'stylesheet';
                l.href = assetUrl(assets, 'css', f);
                l.dataset.svCss = f;
                l.onload = l.onerror = resolve;
                document.head.appendChild(l);
            });
        }));
    }

    function ensureScripts(assets) {
        if (!scriptsReady) {
            scriptsReady = JS.reduce((p, f) => p.then(() => new Promise((resolve, reject) => {
                const s = document.createElement('script');
                s.src = assetUrl(assets, 'js', f);
                s.onload = resolve;
                s.onerror = () => reject(new Error('Could not load ' + f));
                document.body.appendChild(s);
            })), Promise.resolve());
            scriptsReady.catch(() => { scriptsReady = null; });
        }
        return scriptsReady;
    }

    function readAssets(html) {
        const m = /data-assets='([^']*)'/.exec(html);
        if (!m) return null;
        try {
            const t = document.createElement('textarea');
            t.innerHTML = m[1];  // undo the HTML escaping of the attribute value
            return JSON.parse(t.value);
        } catch (e) { return null; }
    }

    /** The server half of the one Settings tab bar: a labelled group of links to the server sections.
     *  Admins only; the personal Settings page (app.js) appends it to its own bar. */
    function serverGroupHtml(active) {
        if (!isAdmin()) return '';
        const tabs = Object.entries(VIEWS).filter(([, d]) => d[3] === 'settings').map(([v, d]) => {
            const on = v === active;
            // Short tab labels (the panel header carries the full title), so one more section still fits.
            return `<a href="#${v}" class="settings-subnav-link${on ? ' active' : ''}"${on ? ' aria-current="page"' : ''} title="${esc(T(d[1], d[2]))}">${icon(d[0])}<span>${esc(T('sv.tab.' + d[0], SHORT[d[0]] || d[2]))}</span></a>`;
        }).join('');
        return `<div class="settings-subnav-group" role="group" aria-label="${esc(T('hub.title', 'Server Settings'))}">
            <span class="settings-subnav-group-label">${esc(T('settings.group.server', 'Server'))}</span>${tabs}
            <a href="/admin/settings" class="settings-subnav-link sv-tabs-ext" title="${esc(T('sv.fullPage', 'Open as full page'))}">${icon('external')}<span>${esc(T('sv.fullPageShort', 'Full page'))}</span></a>
        </div>`;
    }

    /** The one tab bar of the server pages: your account sections (links back to the Settings page, which
     *  scrolls to the chosen section) followed by the server sections. */
    function sectionTabs(active) {
        const personal = PERSONAL.map(([id, key, label]) =>
            `<a href="#settings" data-settings-anchor="${id}" class="settings-subnav-link">${icon(id)}<span>${esc(T(key, label))}</span></a>`).join('');
        return `<nav class="settings-subnav sv-tabs is-combined" aria-label="${esc(T('nav.settings', 'Settings'))}">
            <div class="settings-subnav-group" role="group" aria-label="${esc(T('settings.group.account', 'Account'))}">
                <span class="settings-subnav-group-label">${esc(T('settings.group.account', 'Account'))}</span>${personal}
            </div>
            ${serverGroupHtml(active)}
        </nav>`;
    }

    // Panel HTML requested ahead of the click (Views.preload): used once, and only while fresh.
    const PRELOAD_MS = 3000;
    const ahead = new Map();

    async function fetchPanel(panel) {
        const res = await fetch(`/admin/fragment/${panel}`, { credentials: 'same-origin', headers: { Accept: 'text/html' } });
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        return res.text();
    }

    function preload(view) {
        const def = VIEWS[view];
        if (!def || !isAdmin()) return;
        const hit = ahead.get(def[0]);
        if (hit && Date.now() - hit.at < PRELOAD_MS) return;
        const html = fetchPanel(def[0]);
        html.catch(() => { /* reported by render() */ });
        ahead.set(def[0], { html, at: Date.now() });
    }

    function takePanel(panel) {
        const hit = ahead.get(panel);
        ahead.delete(panel);
        return hit && Date.now() - hit.at < PRELOAD_MS ? hit.html : fetchPanel(panel);
    }

    function highlight(view) {
        const group = (VIEWS[view] || [])[3];
        // Server sections and the personal Settings page are one entry in the sidebar: "Settings".
        const target = group === 'settings' ? 'settings' : view;
        document.querySelectorAll('.nav-item[data-view]').forEach((n) => {
            const on = n.dataset.view === target;
            n.classList.toggle('active', on);
            if (on) n.setAttribute('aria-current', 'page'); else n.removeAttribute('aria-current');
        });
    }

    async function render(contentArea, view) {
        const def = VIEWS[view];
        const title = T(def[1], def[2]);
        const pageTitle = document.getElementById('page-title');
        if (pageTitle) { pageTitle.removeAttribute('data-i18n'); pageTitle.textContent = title; }
        highlight(view);
        if (!isAdmin()) {
            const extraAction = view === 'model-library'
                ? `<a class="btn btn-primary btn-sm" href="/custom-models">${esc(T('byom.title', 'Custom Models'))}</a>`
                : '';
            contentArea.innerHTML = `<div class="sv-page" style="max-width:36rem;margin:0 auto;"><div class="sv-denied card"><div class="card-header"><h2 class="card-title">${esc(title)}</h2></div><div class="card-body"><p style="margin:0 0 16px;">${esc(T('sv.adminOnly', 'Only lab administrators can open this page.'))}</p><div style="display:flex;gap:8px;flex-wrap:wrap;"><a class="btn btn-secondary btn-sm" href="#dashboard">${esc(T('nav.dashboard', 'Dashboard'))}</a>${extraAction}</div></div></div></div>`;
            return;
        }
        const seq = window.Views && window.Views._loadSeq;
        const stale = () => !!window.Views && window.Views._loadSeq !== seq; // another page was opened meanwhile
        const html = await takePanel(def[0]);
        if (stale()) return;
        const assets = readAssets(html);
        await ensureCss(assets);
        if (stale()) return;
        contentArea.innerHTML = `<div class="sv-page sv-page--${def[0]}">${def[3] === 'settings' ? sectionTabs(view) : ''}${html}</div>`;
        // An account tab of the shared bar leads to the Settings page: remember which section to scroll to.
        contentArea.querySelectorAll('a[data-settings-anchor]').forEach((a) => a.addEventListener('click', () => {
            try { sessionStorage.setItem(ANCHOR_KEY, a.dataset.settingsAnchor); } catch (e) { /* ignore */ }
        }));
        const embed = contentArea.querySelector('.hub-embed');
        if (embed) {
            window.HUB_CSRF = embed.dataset.csrf;
            window.HUB_ME = Number(embed.dataset.me || 0);
        }
        await ensureScripts(assets);
        if (stale()) return;
        if (window.i18n && window.i18n.updateUI) window.i18n.updateUI(contentArea);
        window.Hub.mount(def[0]);
        highlight(view);
    }

    /** Called after app.js renders the personal Settings view (whose tab bar already carries the server
     *  group for admins): keeps the sidebar highlight in sync and scrolls to the section picked on a server page. */
    function decorateSettings(area) {
        highlight('settings');
        let anchor = '';
        try { anchor = sessionStorage.getItem(ANCHOR_KEY) || ''; sessionStorage.removeItem(ANCHOR_KEY); } catch (e) { /* ignore */ }
        if (!anchor || anchor === 'account') return;
        const target = (area && area.querySelector('#settings-section-' + anchor)) || document.getElementById('settings-section-' + anchor);
        if (target) setTimeout(() => target.scrollIntoView({ block: 'start' }), 0);
    }

    window.ServerViews = {
        VIEWS,
        serverGroupHtml,
        isView: (v) => Object.prototype.hasOwnProperty.call(VIEWS, v),
        /** True for the views that share the Server Settings tab bar (breadcrumbs treat them as siblings). */
        isSection: (v) => (VIEWS[v] || [])[3] === 'settings',
        render,
        preload,
        decorateSettings,
        /** Open a hub panel by its panel name (used by hub links such as "Set up in Containers"). */
        open(panel) {
            const view = VIEW_OF_PANEL[panel] || 'server-overview';
            if (location.hash === '#' + view && window.Views) window.Views.load(view);
            else location.hash = view;
        },
    };
})();
