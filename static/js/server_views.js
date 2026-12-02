/* Server Settings inside the main app.
 *
 * Containers and Model Library get their own sidebar entries; the other Server Settings
 * sections (health, users, API keys, endpoints, network, updates) appear as admin sections
 * of Settings. Each view fetches one panel from /admin/fragment/<panel> (same markup as
 * /admin/settings) and mounts it with the existing hub scripts, loaded on first use.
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
        'server-keys': ['keys', 'hub.tabs.keys', 'API Keys', 'settings'],
        'server-endpoints': ['endpoints', 'hub.tabs.endpoints', 'Endpoints', 'settings'],
        'server-network': ['network', 'hub.tabs.network', 'Network & Access', 'settings'],
        'server-updates': ['updates', 'hub.tabs.updates', 'Updates & Instance', 'settings'],
    };
    const VIEW_OF_PANEL = Object.fromEntries(Object.entries(VIEWS).map(([v, d]) => [d[0], v]));
    const CSS = ['admin_hub.css', 'admin_containers.css', 'admin_endpoints.css', 'server_views.css'];
    const JS = ['hub_dialog.js', 'admin_models.js', 'admin_containers.js', 'admin_endpoints.js', 'admin_hub.js'];
    // Cache-buster: the ?v= of this script's own tag (static files are cached hard by the service worker).
    const V = (() => { try { return new URL(document.currentScript.src).searchParams.get('v') || ''; } catch (e) { return ''; } })();
    const q = V ? `?v=${V}` : '';
    let scriptsReady = null;

    const isAdmin = () => !!(window.PHONOS_CONFIG && (window.PHONOS_CONFIG.isAdmin || window.PHONOS_CONFIG.systemRole === 'admin'));

    function ensureCss() {
        CSS.forEach((f) => {
            if (document.querySelector(`link[data-sv-css="${f}"]`)) return;
            const l = document.createElement('link');
            l.rel = 'stylesheet';
            l.href = `/static/css/${f}${q}`;
            l.dataset.svCss = f;
            document.head.appendChild(l);
        });
    }

    function ensureScripts() {
        if (!scriptsReady) {
            scriptsReady = JS.reduce((p, f) => p.then(() => new Promise((resolve, reject) => {
                const s = document.createElement('script');
                s.src = `/static/js/${f}${q}`;
                s.onload = resolve;
                s.onerror = () => reject(new Error('Could not load ' + f));
                document.body.appendChild(s);
            })), Promise.resolve());
            scriptsReady.catch(() => { scriptsReady = null; });
        }
        return scriptsReady;
    }

    function settingsNav(active) {
        const item = (view, key, fallback) => `<a href="#${view}" class="sv-nav-item${active === view ? ' active' : ''}"${active === view ? ' aria-current="page"' : ''}>${esc(T(key, fallback))}</a>`;
        return `<nav class="sv-nav" aria-label="${esc(T('settings.title', 'Settings'))}">
            <div class="sv-nav-title">${esc(T('sv.personal', 'Personal'))}</div>
            ${item('settings', 'sv.account', 'Account & preferences')}
            <div class="sv-nav-title">${esc(T('hub.title', 'Server Settings'))}</div>
            ${Object.entries(VIEWS).filter(([, d]) => d[3] === 'settings').map(([v, d]) => item(v, d[1], d[2])).join('')}
            <div class="sv-nav-title">${esc(T('sv.infra', 'Infrastructure'))}</div>
            ${item('containers', 'hub.tabs.containers', 'Containers')}
            ${item('model-library', 'hub.tabs.models', 'Model Library')}
            <a href="/admin/settings" class="sv-nav-item sv-nav-ext">${esc(T('sv.fullPage', 'Open as full page ↗'))}</a>
        </nav>`;
    }

    function highlight(view) {
        const group = (VIEWS[view] || [])[3];
        // Server sections light up the admin group's "Server Settings" item; Account stays on "Settings".
        const target = group === 'settings' ? 'server-overview' : view;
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
        if (pageTitle) pageTitle.textContent = title;
        highlight(view);
        if (!isAdmin()) {
            contentArea.innerHTML = `<div class="sv-denied card"><div class="card-body"><h2>${esc(title)}</h2><p>${esc(T('sv.adminOnly', 'Only lab administrators can open this page.'))}</p></div></div>`;
            return;
        }
        ensureCss();
        const res = await fetch(`/admin/fragment/${def[0]}`, { credentials: 'same-origin', headers: { Accept: 'text/html' } });
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const html = await res.text();
        const body = def[3] === 'settings'
            ? `<div class="sv-shell">${settingsNav(view)}<div class="sv-main">${html}</div></div>`
            : `<div class="sv-solo">${html}</div>`;
        contentArea.innerHTML = body;
        const embed = contentArea.querySelector('.hub-embed');
        if (embed) {
            window.HUB_CSRF = embed.dataset.csrf;
            window.HUB_ME = Number(embed.dataset.me || 0);
        }
        await ensureScripts();
        if (window.i18n && window.i18n.updateUI) window.i18n.updateUI(contentArea);
        window.Hub.mount(def[0]);
        highlight(view);
    }

    /** Wraps the existing Settings view (rendered by app.js) with the admin section nav. */
    function decorateSettings(contentArea) {
        if (!isAdmin() || contentArea.querySelector('.sv-shell')) return;
        const wrap = document.createElement('div');
        wrap.className = 'sv-shell';
        wrap.innerHTML = settingsNav('settings') + '<div class="sv-main"></div>';
        const main = wrap.querySelector('.sv-main');
        while (contentArea.firstChild) main.appendChild(contentArea.firstChild);
        contentArea.appendChild(wrap);
        ensureCss();
        highlight('settings');
    }

    window.ServerViews = {
        VIEWS,
        isView: (v) => Object.prototype.hasOwnProperty.call(VIEWS, v),
        render,
        decorateSettings,
        /** Open a hub panel by its panel name (used by hub links such as "Set up in Containers"). */
        open(panel) {
            const view = VIEW_OF_PANEL[panel] || 'server-overview';
            if (location.hash === '#' + view && window.Views) window.Views.load(view);
            else location.hash = view;
        },
    };
})();
