/* Add Ons in the dashboard.
 *
 * - Sidebar: the "Add Ons" section lists the add-ons installed in the user's projects, above the
 *   dashed "+ Add Ons" entry (data-view="addons", markup in templates/dashboard.html).
 * - #addons: the gallery (Official / My Add Ons / Installed), install dialog, add-on editor, zip upload.
 * - #addon: runs one installed add-on in a sandboxed iframe and bridges the SDK
 *   (packages/addon-sdk/phonos-addon.js) to the add-on API (/api/addons/v1) with a short-lived token.
 *
 * app.js hands the two views to window.AddonsView.render() from Views.load().
 */
(function () {
    'use strict';

    const API_V1 = '/api/addons/v1';
    const HOST_VERSION = 1;
    const SANDBOX = 'allow-scripts allow-forms allow-modals allow-popups allow-downloads';

    const esc = (v) => String(v == null ? '' : v).replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
    const csrf = () => (window.PHONOS_CONFIG && window.PHONOS_CONFIG.csrfToken) || '';
    const toast = (msg, kind) => {
        if (window.Toast && typeof window.Toast.show === 'function') window.Toast.show(msg, kind || 'info');
        else console.log('[addons]', msg);
    };

    async function http(method, url, body, isForm) {
        const opts = { method, credentials: 'same-origin', cache: 'no-store', headers: { Accept: 'application/json' } };
        if (method !== 'GET') opts.headers['X-CSRF-Token'] = csrf();
        if (body !== undefined) {
            if (isForm) opts.body = body;
            else { opts.headers['Content-Type'] = 'application/json'; opts.body = JSON.stringify(body); }
        }
        const res = await fetch(url, opts);
        let data = null;
        try { data = await res.json(); } catch (e) { /* not JSON */ }
        if (!res.ok) {
            const err = new Error((data && (data.message || data.error)) || `HTTP ${res.status}`);
            err.status = res.status;
            err.data = data;
            throw err;
        }
        return data;
    }

    const PUZZLE = '<path d="M19.439 7.85c-.049.322.059.648.289.878l1.568 1.568c.47.47.706 1.087.706 1.704s-.235 1.233-.706 1.704l-1.611 1.611a.98.98 0 0 1-.837.276c-.47-.07-.802-.48-.968-.925a2.501 2.501 0 1 0-3.214 3.214c.446.166.855.497.925.968a.979.979 0 0 1-.276.837l-1.61 1.61a2.404 2.404 0 0 1-1.705.707 2.402 2.402 0 0 1-1.704-.706l-1.568-1.568a1.026 1.026 0 0 0-.877-.29c-.493.074-.84.504-1.02.968a2.5 2.5 0 1 1-3.237-3.237c.464-.18.894-.527.967-1.02a1.026 1.026 0 0 0-.289-.877l-1.568-1.568A2.402 2.402 0 0 1 1.998 12c0-.617.236-1.234.706-1.704L4.23 8.77c.24-.24.581-.353.917-.303.515.077.877.528 1.073 1.01a2.5 2.5 0 1 0 3.259-3.259c-.482-.196-.933-.558-1.01-1.073-.05-.336.062-.676.303-.917l1.525-1.525A2.402 2.402 0 0 1 12 1.998c.617 0 1.234.236 1.704.706l1.568 1.568c.23.23.556.338.877.29.493-.074.84-.504 1.02-.968a2.5 2.5 0 1 1 3.237 3.237c-.464.18-.894.527-.967 1.02Z"/>';

    function iconHtml(addon, size) {
        const s = size || 18;
        if (addon && addon.icon_url) {
            return `<img class="addon-icon-img" src="${esc(addon.icon_url)}" width="${s}" height="${s}" alt="" loading="lazy">`;
        }
        const color = (addon && addon.manifest && addon.manifest.color) || '#6366f1';
        return `<svg class="addon-icon-svg" width="${s}" height="${s}" viewBox="0 0 24 24" fill="none" stroke="${esc(color)}" stroke-width="2" aria-hidden="true">${PUZZLE}</svg>`;
    }

    // ------------------------------------------------------------------ state
    const state = { data: null, tab: 'official', loading: null };

    function load(force) {
        if (state.data && !force) return Promise.resolve(state.data);
        if (state.loading && !force) return state.loading;
        state.loading = http('GET', '/api/addons').then((d) => {
            state.data = d;
            state.loading = null;
            renderSidebar();
            return d;
        }, (e) => { state.loading = null; throw e; });
        return state.loading;
    }

    const projectName = (pid) => {
        const p = (state.data && state.data.projects || []).find((x) => x.id === pid);
        return p ? p.name : `Project ${pid}`;
    };
    const projectOf = (pid) => (state.data && state.data.projects || []).find((x) => x.id === pid);
    const installsOf = (key) => (state.data && state.data.installations || []).filter((i) => i.key === key);

    // ---------------------------------------------------------------- sidebar
    function renderSidebar() {
        const box = document.getElementById('addons-nav-installed');
        if (!box || !state.data) return;
        const installs = state.data.installations || [];
        const multi = new Set();
        const seen = {};
        installs.forEach((i) => { if (seen[i.key]) multi.add(i.key); seen[i.key] = true; });
        box.innerHTML = installs.map((i) => {
            const m = i.addon.manifest;
            const sub = multi.has(i.key) ? `<small class="addons-nav-project">${esc(projectName(i.project_id))}</small>` : '';
            return `<button type="button" class="nav-item addons-nav-item" data-addon-installation="${i.id}"
                        title="${esc(m.name)} · ${esc(projectName(i.project_id))}" style="--nav-accent-color:${esc(m.color)};">
                        <span class="nav-item-icon addons-nav-icon">${iconHtml(i.addon, 18)}</span>
                        <span class="addons-nav-label">${esc(m.name)}${sub}</span>
                    </button>`;
        }).join('');
        box.querySelectorAll('[data-addon-installation]').forEach((btn) => {
            btn.addEventListener('click', () => openInstallation(Number(btn.dataset.addonInstallation)));
        });
        highlightSidebar();
    }

    function highlightSidebar() {
        const current = window.Views && window.Views.current;
        document.querySelectorAll('[data-addon-installation]').forEach((b) => {
            const on = current === 'addon' && Number(b.dataset.addonInstallation) === runner.installationId;
            b.classList.toggle('active', on);
            if (on) b.setAttribute('aria-current', 'page'); else b.removeAttribute('aria-current');
        });
        const add = document.querySelector('.nav-item[data-view="addons"]');
        if (add && current === 'addon') { add.classList.remove('active'); add.removeAttribute('aria-current'); }
    }

    function openInstallation(id) {
        // Remember it first: the navigation sets the URL to #addon, and the hashchange that follows
        // reloads the view without options.
        try { sessionStorage.setItem('phonos.addons.last', String(id)); } catch (e) { /* ignore */ }
        if (window.Views && typeof window.Views.load === 'function') window.Views.load('addon', { installation: id });
    }

    // ---------------------------------------------------------------- gallery
    function permChips(names, granted) {
        const writes = new Set((state.data && state.data.write_permissions) || []);
        return (names || []).map((p) => {
            const off = granted && granted.indexOf(p) === -1;
            return `<span class="addon-perm${writes.has(p) ? ' is-write' : ''}${off ? ' is-off' : ''}" title="${esc((state.data.permissions || {})[p] || '')}">${esc(p)}</span>`;
        }).join('') || '<span class="addon-perm is-none">no permissions</span>';
    }

    function addonCard(addon) {
        const m = addon.manifest;
        const installs = installsOf(addon.key);
        const where = installs.length
            ? `<div class="addon-card-installed">Installed in ${installs.map((i) => `<button type="button" class="addon-chip" data-open="${i.id}">${esc(projectName(i.project_id))}</button>`).join('')}</div>`
            : '';
        const own = addon.source === 'custom';
        return `<article class="addon-card" style="--addon-color:${esc(m.color)};">
            <div class="addon-card-head">
                <div class="addon-card-icon">${iconHtml(addon, 28)}</div>
                <div class="addon-card-title">
                    <h3>${esc(m.name)}</h3>
                    <div class="addon-card-meta">v${esc(m.version)}${m.author ? ' · ' + esc(m.author) : ''}${own ? ' · <span class="addon-badge">custom</span>' : ' · <span class="addon-badge is-official">official</span>'}</div>
                </div>
            </div>
            <p class="addon-card-desc">${esc(m.description || 'No description.')}</p>
            <div class="addon-perms">${permChips(m.permissions)}</div>
            ${where}
            <div class="addon-card-actions">
                <button type="button" class="btn btn-primary btn-sm" data-install="${esc(addon.key)}">Install…</button>
                ${own ? `<button type="button" class="btn btn-secondary btn-sm" data-edit="${esc(addon.ref)}">Edit</button>
                         <a class="btn btn-secondary btn-sm" href="/api/addons/custom/${esc(addon.ref)}/export">Export</a>
                         <button type="button" class="btn btn-ghost btn-sm addon-danger" data-delete="${esc(addon.ref)}">Delete</button>` : ''}
            </div>
        </article>`;
    }

    function installCard(inst) {
        const m = inst.addon.manifest;
        const p = projectOf(inst.project_id);
        return `<article class="addon-card" style="--addon-color:${esc(m.color)};">
            <div class="addon-card-head">
                <div class="addon-card-icon">${iconHtml(inst.addon, 28)}</div>
                <div class="addon-card-title">
                    <h3>${esc(m.name)}</h3>
                    <div class="addon-card-meta">in <strong>${esc(projectName(inst.project_id))}</strong> · v${esc(m.version)}</div>
                </div>
            </div>
            <div class="addon-perms">${permChips(m.permissions, inst.permissions)}</div>
            <div class="addon-card-actions">
                <button type="button" class="btn btn-primary btn-sm" data-open="${inst.id}">Open</button>
                ${p && p.can_manage ? `<button type="button" class="btn btn-secondary btn-sm" data-install="${esc(inst.key)}" data-project="${inst.project_id}">Permissions…</button>
                <button type="button" class="btn btn-ghost btn-sm addon-danger" data-uninstall="${inst.id}" data-project="${inst.project_id}">Remove</button>` : ''}
            </div>
        </article>`;
    }

    function emptyState(title, text, action) {
        return `<div class="addons-empty"><div class="addons-empty-icon">${iconHtml(null, 36)}</div><h3>${esc(title)}</h3><p>${esc(text)}</p>${action || ''}</div>`;
    }

    async function renderGallery(area) {
        area.innerHTML = '<div class="addons-page"><div class="addons-loading">Loading add-ons…</div></div>';
        const d = await load(true);
        const counts = { official: d.official.length, custom: d.custom.length, installed: d.installations.length };
        let body;
        if (state.tab === 'official') {
            body = d.official.length ? `<div class="addons-grid">${d.official.map(addonCard).join('')}</div>`
                : emptyState('No official add-ons', 'This server has no add-ons in its addons/ folder.');
        } else if (state.tab === 'custom') {
            body = d.custom.length ? `<div class="addons-grid">${d.custom.map(addonCard).join('')}</div>`
                : emptyState('No add-ons of your own yet', 'Create one in the editor, or build it with the add-on SDK and upload the .zip.',
                    '<button type="button" class="btn btn-primary" data-create>Create Add-on</button>');
        } else {
            body = d.installations.length ? `<div class="addons-grid">${d.installations.map(installCard).join('')}</div>`
                : emptyState('Nothing installed', 'Install an add-on into one of your projects to use it there.');
        }
        area.innerHTML = `<div class="addons-page">
            <div class="addons-header">
                <div>
                    <h1 class="addons-title">Add Ons</h1>
                    <p class="addons-subtitle">Extend your projects. Add-ons are installed into a project, run sandboxed, and only reach the data their permissions allow.</p>
                </div>
                <div class="addons-header-actions">
                    <button type="button" class="btn btn-secondary" data-upload>Upload .zip</button>
                    <button type="button" class="btn btn-primary" data-create>+ Create Add-on</button>
                    <input type="file" accept=".zip,application/zip" id="addons-upload-input" hidden>
                </div>
            </div>
            <nav class="addons-tabs" role="tablist">
                ${[['official', 'Official'], ['custom', 'My Add Ons'], ['installed', 'Installed']].map(([k, label]) =>
                    `<button type="button" role="tab" class="addons-tab${state.tab === k ? ' active' : ''}" aria-selected="${state.tab === k}" data-tab="${k}">${label}<span class="addons-tab-count">${counts[k]}</span></button>`).join('')}
            </nav>
            ${body}
            <p class="addons-footnote">Build your own: see <code>packages/addon-sdk/README.md</code> for the SDK, manifest and permissions.</p>
        </div>`;
        wireGallery(area);
    }

    function wireGallery(area) {
        area.querySelectorAll('[data-tab]').forEach((b) => b.addEventListener('click', () => { state.tab = b.dataset.tab; renderGallery(area); }));
        area.querySelectorAll('[data-open]').forEach((b) => b.addEventListener('click', () => openInstallation(Number(b.dataset.open))));
        area.querySelectorAll('[data-install]').forEach((b) => b.addEventListener('click', () => {
            const addon = findAddon(b.dataset.install);
            if (addon) installDialog(addon, b.dataset.project ? Number(b.dataset.project) : null, () => renderGallery(area));
        }));
        area.querySelectorAll('[data-edit]').forEach((b) => b.addEventListener('click', () => editorDialog(b.dataset.edit, () => renderGallery(area))));
        area.querySelectorAll('[data-create]').forEach((b) => b.addEventListener('click', () => editorDialog(null, () => { state.tab = 'custom'; renderGallery(area); })));
        area.querySelectorAll('[data-delete]').forEach((b) => b.addEventListener('click', async () => {
            const addon = findAddon('custom:' + b.dataset.delete);
            if (!confirm(`Delete "${addon ? addon.manifest.name : 'this add-on'}"? It is removed from every project it is installed in, with its stored data.`)) return;
            try { await http('DELETE', `/api/addons/custom/${encodeURIComponent(b.dataset.delete)}`); toast('Add-on deleted', 'success'); renderGallery(area); }
            catch (e) { toast(e.message, 'error'); }
        }));
        area.querySelectorAll('[data-uninstall]').forEach((b) => b.addEventListener('click', async () => {
            if (!confirm('Remove this add-on from the project? Its stored data for the project is deleted.')) return;
            try { await http('DELETE', `/api/projects/${b.dataset.project}/addons/${b.dataset.uninstall}`); toast('Add-on removed', 'success'); renderGallery(area); }
            catch (e) { toast(e.message, 'error'); }
        }));
        const input = area.querySelector('#addons-upload-input');
        area.querySelectorAll('[data-upload]').forEach((b) => b.addEventListener('click', () => input && input.click()));
        if (input) input.addEventListener('change', async () => {
            const file = input.files && input.files[0];
            if (!file) return;
            const fd = new FormData();
            fd.append('file', file);
            try {
                const r = await http('POST', '/api/addons/custom/upload', fd, true);
                toast(`Uploaded ${r.addon.manifest.name}`, 'success');
                state.tab = 'custom';
                renderGallery(area);
            } catch (e) {
                toast(e.message, 'error');
            } finally { input.value = ''; }
        });
    }

    function findAddon(key) {
        const d = state.data;
        if (!d) return null;
        return d.official.concat(d.custom).find((a) => a.key === key)
            || (d.installations.find((i) => i.key === key) || {}).addon || null;
    }

    // ---------------------------------------------------------------- dialogs
    function modal(html, cls) {
        const wrap = document.createElement('div');
        wrap.className = 'addons-modal-backdrop';
        wrap.innerHTML = `<div class="addons-modal ${cls || ''}" role="dialog" aria-modal="true">${html}</div>`;
        document.body.appendChild(wrap);
        const close = () => { wrap.remove(); document.removeEventListener('keydown', onKey); };
        const onKey = (e) => { if (e.key === 'Escape') close(); };
        document.addEventListener('keydown', onKey);
        wrap.addEventListener('mousedown', (e) => { if (e.target === wrap) close(); });
        wrap.querySelectorAll('[data-close]').forEach((b) => b.addEventListener('click', close));
        return { el: wrap.firstElementChild, close };
    }

    function installDialog(addon, presetProject, done) {
        const m = addon.manifest;
        const projects = (state.data.projects || []).filter((p) => p.can_manage);
        const descs = state.data.permissions || {};
        const writes = new Set(state.data.write_permissions || []);
        const existing = (pid) => installsOf(addon.key).find((i) => i.project_id === pid);
        const permRows = (pid) => m.permissions.map((p) => {
            const inst = existing(pid);
            const checked = inst ? inst.permissions.indexOf(p) !== -1 : true;
            return `<label class="addon-perm-row"><input type="checkbox" name="perm" value="${esc(p)}"${checked ? ' checked' : ''}>
                <span><strong>${esc(p)}</strong>${writes.has(p) ? ' <span class="addon-perm is-write">changes data</span>' : ''}<br><small>${esc(descs[p] || '')}</small></span></label>`;
        }).join('') || '<p class="addons-muted">This add-on asks for no permissions.</p>';

        const projectSelect = projects.length
            ? `<select id="addon-install-project" class="form-input">${projects.map((p) => `<option value="${p.id}"${p.id === presetProject ? ' selected' : ''}>${esc(p.name)}${existing(p.id) ? ' (installed)' : ''}</option>`).join('')}</select>`
            : '';
        const { el, close } = modal(`
            <div class="addons-modal-head">${iconHtml(addon, 28)}<div><h2>Install ${esc(m.name)}</h2><small>${esc(addon.source === 'custom' ? 'Your custom add-on' : 'Official add-on')} · v${esc(m.version)}</small></div>
                <button type="button" class="addons-modal-x" data-close aria-label="Close">×</button></div>
            <div class="addons-modal-body">
                ${projects.length ? `<label class="addons-label" for="addon-install-project">Project</label>${projectSelect}
                <p class="addons-muted">Every member of the project can open it. Members who can't edit the project never get the permissions that change data.</p>
                <div class="addons-label">Permissions it asks for</div>
                <div id="addon-install-perms">${permRows(Number(projectSelect ? (presetProject || projects[0].id) : 0))}</div>`
                : '<p>You need to be a Project Manager of a project to install add-ons into it.</p>'}
            </div>
            <div class="addons-modal-foot">
                <button type="button" class="btn btn-secondary" data-close>Cancel</button>
                ${projects.length ? '<button type="button" class="btn btn-primary" id="addon-install-go">Install</button>' : ''}
            </div>`);
        const sel = el.querySelector('#addon-install-project');
        if (sel) sel.addEventListener('change', () => { el.querySelector('#addon-install-perms').innerHTML = permRows(Number(sel.value)); });
        const go = el.querySelector('#addon-install-go');
        if (go) go.addEventListener('click', async () => {
            const pid = Number(sel.value);
            const permissions = Array.from(el.querySelectorAll('input[name="perm"]:checked')).map((i) => i.value);
            go.disabled = true;
            try {
                const r = await http('POST', `/api/projects/${pid}/addons`, { source: addon.source, ref: addon.ref, permissions });
                close();
                toast(`${m.name} installed in ${projectName(pid)}`, 'success');
                await load(true);
                if (done) done(r.installation);
                openInstallation(r.installation.id);
            } catch (e) {
                go.disabled = false;
                toast(e.message, 'error');
            }
        });
    }

    async function editorDialog(slug, done) {
        let manifest, files;
        try {
            if (slug) {
                const r = await http('GET', `/api/addons/custom/${encodeURIComponent(slug)}`);
                manifest = r.addon.manifest;
                files = r.files;
            } else {
                const r = await http('GET', '/api/addons/template');
                manifest = r.manifest;
                files = r.files;
            }
        } catch (e) { toast(e.message, 'error'); return; }
        const names = Object.keys(files).sort((a, b) => (a === manifest.entry ? -1 : b === manifest.entry ? 1 : a.localeCompare(b)));
        let current = names[0] || manifest.entry;
        if (!files[current]) files[current] = '';
        const descs = state.data.permissions || {};

        const { el, close } = modal(`
            <div class="addons-modal-head">${iconHtml({ manifest }, 28)}<div><h2>${slug ? 'Edit add-on' : 'Create add-on'}</h2>
                <small>Uses the Phonos add-on SDK · <code>&lt;script src="/addons/sdk/phonos-addon.js"&gt;</code></small></div>
                <button type="button" class="addons-modal-x" data-close aria-label="Close">×</button></div>
            <div class="addons-modal-body addons-editor">
                <div class="addons-editor-meta">
                    <label class="addons-label">Id<input class="form-input" name="id" value="${esc(manifest.id)}" placeholder="my-addon" pattern="[a-z0-9][a-z0-9-]{1,47}"></label>
                    <label class="addons-label">Name<input class="form-input" name="name" value="${esc(manifest.name)}" maxlength="60"></label>
                    <label class="addons-label">Version<input class="form-input" name="version" value="${esc(manifest.version)}"></label>
                    <label class="addons-label">Colour<input class="form-input" type="color" name="color" value="${esc(manifest.color || '#6366f1')}"></label>
                    <label class="addons-label addons-span">Description<input class="form-input" name="description" value="${esc(manifest.description || '')}" maxlength="300"></label>
                    <label class="addons-label addons-span">Author<input class="form-input" name="author" value="${esc(manifest.author || '')}" maxlength="80"></label>
                    <div class="addons-label addons-span">Permissions
                        <div class="addons-editor-perms">${Object.keys(descs).map((p) => `<label title="${esc(descs[p])}"><input type="checkbox" name="perm" value="${esc(p)}"${manifest.permissions.indexOf(p) !== -1 ? ' checked' : ''}> ${esc(p)}</label>`).join('')}</div>
                    </div>
                </div>
                <div class="addons-editor-files">
                    <div class="addons-editor-filebar" id="addons-filebar"></div>
                    <textarea id="addons-code" class="addons-code" spellcheck="false"></textarea>
                    <div class="addons-errors" id="addons-errors" hidden></div>
                </div>
            </div>
            <div class="addons-modal-foot">
                <span class="addons-muted">Entry page: <code>${esc(manifest.entry)}</code></span>
                <span style="flex:1"></span>
                <button type="button" class="btn btn-secondary" data-close>Cancel</button>
                <button type="button" class="btn btn-primary" id="addons-save">${slug ? 'Save' : 'Create'}</button>
            </div>`, 'is-wide');

        const code = el.querySelector('#addons-code');
        const bar = el.querySelector('#addons-filebar');
        const drawBar = () => {
            bar.innerHTML = Object.keys(files).sort().map((f) => `<button type="button" class="addons-file${f === current ? ' active' : ''}" data-file="${esc(f)}">${esc(f)}${f !== manifest.entry ? ` <span class="addons-file-x" data-remove="${esc(f)}" title="Remove file">×</span>` : ''}</button>`).join('')
                + '<button type="button" class="addons-file addons-file-add" data-add>+ file</button>';
            bar.querySelectorAll('[data-file]').forEach((b) => b.addEventListener('click', (e) => {
                if (e.target.closest('[data-remove]')) return;
                files[current] = code.value; current = b.dataset.file; code.value = files[current]; drawBar();
            }));
            bar.querySelectorAll('[data-remove]').forEach((x) => x.addEventListener('click', () => {
                if (!confirm(`Remove ${x.dataset.remove}?`)) return;
                delete files[x.dataset.remove];
                if (current === x.dataset.remove) { current = manifest.entry; code.value = files[current] || ''; }
                drawBar();
            }));
            bar.querySelector('[data-add]').addEventListener('click', () => {
                const name = (prompt('File name (e.g. app.js, style.css, data.json):') || '').trim();
                if (!name) return;
                files[current] = code.value;
                if (!(name in files)) files[name] = '';
                current = name; code.value = files[name]; drawBar();
            });
        };
        code.value = files[current] || '';
        code.addEventListener('keydown', (e) => {
            if (e.key === 'Tab') { e.preventDefault(); const s = code.selectionStart; code.setRangeText('  ', s, code.selectionEnd, 'end'); }
        });
        drawBar();

        el.querySelector('#addons-save').addEventListener('click', async () => {
            files[current] = code.value;
            const val = (n) => el.querySelector(`[name="${n}"]`).value.trim();
            const next = {
                id: val('id'), name: val('name'), version: val('version'), description: val('description'),
                author: val('author'), color: val('color'), entry: manifest.entry, sdk: 1,
                permissions: Array.from(el.querySelectorAll('input[name="perm"]:checked')).map((i) => i.value),
            };
            // Keep the icon while its file is still there (binary icons stay on the server untouched).
            if (manifest.icon && (manifest.icon in files || !/\.svg$/i.test(manifest.icon))) next.icon = manifest.icon;
            const errBox = el.querySelector('#addons-errors');
            errBox.hidden = true;
            try {
                const r = slug
                    ? await http('PUT', `/api/addons/custom/${encodeURIComponent(slug)}`, { manifest: next, files })
                    : await http('POST', '/api/addons/custom', { manifest: next, files });
                close();
                toast(`${r.addon.manifest.name} saved`, 'success');
                await load(true);
                if (done) done(r.addon);
            } catch (e) {
                const errs = (e.data && e.data.errors) || [e.message];
                errBox.innerHTML = '<strong>Fix these first:</strong><ul>' + errs.map((x) => `<li>${esc(x)}</li>`).join('') + '</ul>';
                errBox.hidden = false;
            }
        });
    }

    // ----------------------------------------------------------------- runner
    const runner = {
        installationId: null,
        installation: null,
        frame: null,
        context: null,
    };
    // Tokens per installation, so a request still in flight while the user switches add-ons can
    // never hand one add-on another add-on's token.
    const tokens = {};

    async function mint(installationId, force) {
        const cached = tokens[installationId];
        if (!force && cached && Date.now() < cached.exp - 60000) return cached.token;
        const r = await http('POST', '/api/addons/session', { installation_id: installationId });
        tokens[installationId] = { token: r.token, exp: Date.now() + r.expires_in * 1000 };
        return r.token;
    }

    function themePayload() {
        const root = document.documentElement;
        const cs = getComputedStyle(root);
        const pick = (...names) => { for (const n of names) { const v = cs.getPropertyValue(n).trim(); if (v) return v; } return ''; };
        const mode = root.getAttribute('data-theme') === 'light' ? 'light' : 'dark';
        const vars = {
            bg: pick('--color-bg-primary', '--color-bg-base', '--bg-body'),
            card: pick('--color-bg-secondary', '--bg-card'),
            elevated: pick('--color-bg-elevated', '--color-bg-tertiary', '--bg-elevated'),
            text: pick('--color-text-primary', '--text-primary'),
            'text-secondary': pick('--color-text-secondary', '--text-secondary'),
            muted: pick('--color-text-muted', '--text-muted', '--text-tertiary'),
            border: pick('--color-border', '--border-color'),
            accent: pick('--color-accent', '--accent-primary', '--primary'),
            radius: pick('--r-ui'),
        };
        Object.keys(vars).forEach((k) => { if (!vars[k]) delete vars[k]; });
        return { mode, vars };
    }

    function post(msg) {
        if (runner.frame && runner.frame.contentWindow) {
            // The add-on page has an opaque (sandboxed) origin: '*' is the only usable target, and the
            // recipient is fixed to this frame's window.
            runner.frame.contentWindow.postMessage(Object.assign({ __phonosHost: HOST_VERSION }, msg), '*');
        }
    }

    const PATH_RE = /^\/[A-Za-z0-9._~%\-/]*$/;
    function safePath(path) {
        if (typeof path !== 'string' || path.length > 512 || !PATH_RE.test(path) || path.indexOf('//') !== -1) return null;
        let segments;
        try { segments = path.split('/').map((s) => decodeURIComponent(s)); } catch (e) { return null; }
        if (segments.some((s) => s === '..' || s === '.' || s.indexOf('/') !== -1 || s.indexOf('\\') !== -1)) return null;
        return path;
    }

    async function apiCall(m, installationId) {
        const method = String(m.method || 'GET').toUpperCase();
        if (['GET', 'POST', 'PUT', 'DELETE'].indexOf(method) === -1) throw Object.assign(new Error('Unsupported method'), { code: 'bad_request', status: 400 });
        const path = safePath(m.path);
        if (!path) throw Object.assign(new Error('Invalid API path'), { code: 'bad_request', status: 400 });
        let url = API_V1 + path;
        if (m.query && typeof m.query === 'object') {
            const qs = new URLSearchParams();
            Object.keys(m.query).forEach((k) => {
                const v = m.query[k];
                if (v === null || v === undefined) return;
                if (['string', 'number', 'boolean'].indexOf(typeof v) === -1) return;
                qs.append(k, String(v));
            });
            const s = qs.toString();
            if (s) url += '?' + s;
        }
        const build = (token) => {
            const opts = { method, credentials: 'omit', cache: 'no-store', headers: { Authorization: 'Bearer ' + token, Accept: 'application/json' } };
            if (m.file && m.file.blob instanceof Blob) {
                const fd = new FormData();
                fd.append('file', m.file.blob, String(m.file.name || 'upload.bin').slice(0, 200));
                const fields = m.file.fields || {};
                Object.keys(fields).forEach((k) => { if (typeof fields[k] === 'string') fd.append(k, fields[k]); });
                opts.body = fd;
            } else if (m.body !== null && m.body !== undefined && method !== 'GET') {
                opts.headers['Content-Type'] = 'application/json';
                opts.body = JSON.stringify(m.body);
            }
            return opts;
        };
        let res = await fetch(url, build(await mint(installationId, false)));
        if (res.status === 401) res = await fetch(url, build(await mint(installationId, true)));
        const type = m.responseType || 'json';
        if (!res.ok) {
            let data = null;
            try { data = await res.json(); } catch (e) { /* not JSON */ }
            throw Object.assign(new Error((data && (data.message || data.error)) || `HTTP ${res.status}`),
                { status: res.status, code: (data && data.error) || 'http_error', data });
        }
        if (type === 'blob') return res.blob();
        if (type === 'text') return res.text();
        return res.json();
    }

    async function onMessage(event) {
        if (!runner.frame || !runner.installationId || event.source !== runner.frame.contentWindow) return;
        const m = event.data;
        if (!m || m.__phonosAddon !== HOST_VERSION || !m.id) return;
        // Bind the request to the frame and installation that sent it; answer that frame only.
        const source = event.source;
        const installationId = runner.installationId;
        const reply = (ok, data, err) => {
            if (!runner.frame || runner.frame.contentWindow !== source) return;  // the user moved on
            source.postMessage({ __phonosHost: HOST_VERSION, id: m.id, ok, data, status: err ? err.status || 0 : 200,
                error: err ? { message: err.message, code: err.code || 'error' } : undefined }, '*');
        };
        try {
            switch (m.op) {
                case 'hello': {
                    const ctx = await apiCall({ method: 'GET', path: '/context' }, installationId);
                    runner.context = ctx;
                    reply(true, { context: ctx, theme: themePayload() });
                    break;
                }
                case 'api':
                    reply(true, await apiCall(m, installationId));
                    break;
                case 'toast': {
                    const kind = ['info', 'success', 'warning', 'error'].indexOf(m.kind) !== -1 ? m.kind : 'info';
                    const name = runner.installation ? runner.installation.addon.manifest.name : 'Add-on';
                    toast(`${name}: ${String(m.message || '').slice(0, 300)}`, kind);
                    reply(true, null);
                    break;
                }
                case 'resize': {
                    const h = m.height === 'auto' ? '' : Math.max(200, Math.min(10000, Number(m.height) || 0));
                    runner.frame.style.height = h ? h + 'px' : '';
                    runner.frame.style.flex = h ? 'none' : '';
                    const wrap = runner.frame.closest('.addons-runner');
                    if (wrap) wrap.style.height = h ? 'auto' : '';
                    reply(true, null);
                    break;
                }
                case 'open': {
                    const t = m.target;
                    if (t && typeof t === 'object' && typeof t.job === 'string' && window.App && typeof window.App.showJobDetails === 'function') {
                        window.App.showJobDetails(t.job);
                    } else if (['jobs', 'files', 'projects'].indexOf(t) !== -1 && window.Views) {
                        window.Views.load(t);
                    } else {
                        throw Object.assign(new Error('Unknown target'), { code: 'bad_request', status: 400 });
                    }
                    reply(true, null);
                    break;
                }
                default:
                    throw Object.assign(new Error('Unknown operation'), { code: 'bad_request', status: 400 });
            }
        } catch (err) {
            reply(false, err.data || null, err);
        }
    }
    window.addEventListener('message', onMessage);

    // Keep the add-on's theme in step with the dashboard's.
    new MutationObserver(() => post({ event: 'theme', data: themePayload() }))
        .observe(document.documentElement, { attributes: true, attributeFilter: ['data-theme', 'class'] });

    function installationFromHash() {
        const m = /^#addon\/(\d+)/.exec(window.location.hash || '');
        if (m) return Number(m[1]);
        try { return Number(sessionStorage.getItem('phonos.addons.last') || 0) || null; } catch (e) { return null; }
    }

    async function renderRunner(area, options) {
        const id = Number((options && (options.installation || (options.context && options.context.installation))) || installationFromHash());
        area.innerHTML = '<div class="addons-page"><div class="addons-loading">Opening add-on…</div></div>';
        const d = await load(true);
        const inst = d.installations.find((i) => i.id === id);
        if (!inst) {
            runner.installationId = null;
            area.innerHTML = `<div class="addons-page">${emptyState('Add-on not available', 'It may have been removed from the project, or you are no longer a member.',
                '<button type="button" class="btn btn-primary" data-go-gallery>Browse Add Ons</button>')}</div>`;
            area.querySelector('[data-go-gallery]').addEventListener('click', () => window.Views.load('addons'));
            return;
        }
        // A fresh frame gets a fresh token.
        delete tokens[inst.id];
        runner.installationId = inst.id;
        runner.installation = inst;
        try { sessionStorage.setItem('phonos.addons.last', String(inst.id)); } catch (e) { /* ignore */ }
        try { history.replaceState(history.state, '', '#addon/' + inst.id); } catch (e) { /* ignore */ }

        const m = inst.addon.manifest;
        const siblings = d.installations.filter((i) => i.key === inst.key);
        const p = projectOf(inst.project_id);
        const pageTitle = document.getElementById('page-title');
        if (pageTitle) pageTitle.textContent = m.name;

        area.innerHTML = `<div class="addons-runner" style="--addon-color:${esc(m.color)};">
            <div class="addons-runner-bar">
                <div class="addons-runner-icon">${iconHtml(inst.addon, 22)}</div>
                <div class="addons-runner-title"><strong>${esc(m.name)}</strong><small>v${esc(m.version)}${m.author ? ' · ' + esc(m.author) : ''}</small></div>
                <label class="addons-runner-project">Project
                    <select id="addons-runner-project" class="form-input">${siblings.map((s) => `<option value="${s.id}"${s.id === inst.id ? ' selected' : ''}>${esc(projectName(s.project_id))}</option>`).join('')}</select>
                </label>
                <div class="addon-perms addons-runner-perms">${permChips(m.permissions, inst.permissions)}</div>
                <span style="flex:1"></span>
                <button type="button" class="btn btn-ghost btn-sm" id="addons-runner-reload" title="Reload add-on">Reload</button>
                ${p && p.can_manage ? '<button type="button" class="btn btn-ghost btn-sm" id="addons-runner-perms" title="Change permissions">Permissions…</button>' : ''}
            </div>
            <iframe class="addons-frame" id="addons-frame" title="${esc(m.name)}" sandbox="${SANDBOX}" referrerpolicy="no-referrer"
                    allow="clipboard-write" src="${esc(inst.addon.entry_url)}"></iframe>
        </div>`;
        runner.frame = area.querySelector('#addons-frame');
        area.querySelector('#addons-runner-project').addEventListener('change', (e) => openInstallation(Number(e.target.value)));
        area.querySelector('#addons-runner-reload').addEventListener('click', () => { runner.frame.src = inst.addon.entry_url; });
        const permsBtn = area.querySelector('#addons-runner-perms');
        if (permsBtn) permsBtn.addEventListener('click', () => installDialog(inst.addon, inst.project_id));
        highlightSidebar();
    }

    // ------------------------------------------------------------------ entry
    window.AddonsView = {
        isView: (v) => v === 'addons' || v === 'addon',
        async render(area, view, options) {
            if (view !== 'addon') {
                runner.frame = null;
                runner.installationId = null;
            }
            if (view === 'addon') await renderRunner(area, options || {});
            else await renderGallery(area);
            highlightSidebar();
        },
        refresh: () => load(true),
    };

    function boot() {
        if (!document.getElementById('addons-nav-installed')) return;
        // Leaving the runner through another sidebar entry: drop the add-on's highlight.
        document.addEventListener('click', (e) => {
            if (e.target.closest && e.target.closest('.nav-item[data-view]')) {
                runner.installationId = null;
                runner.frame = null;
                setTimeout(highlightSidebar, 0);
            }
        }, true);
        load(false).catch((e) => console.warn('[addons] could not load the add-on list:', e.message));
    }
    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', boot);
    else boot();
})();
