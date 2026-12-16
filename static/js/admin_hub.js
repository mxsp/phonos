/* Phonos Server Settings hub — tabs: overview, users, access, keys, models, containers, endpoints, network, updates. */
(function () {
    'use strict';

    // Standalone page (/admin/settings) or panels mounted inside the main app (server_views.js).
    const STANDALONE = !!document.querySelector('.hub-shell');
    const csrf = () => window.HUB_CSRF || ((document.querySelector('.hub-embed') || {}).dataset || {}).csrf
        || (window.PHONOS_CONFIG || {}).csrfToken || '';
    const ME = Number(window.HUB_ME || 0);
    const NIM_CLOUD = 'https://health.api.nvidia.com/v1';
    const $ = (id) => document.getElementById(id);
    // The nav status dots exist only on the standalone page, not when a panel is mounted in the app.
    const setDot = (id, st) => { const el = $(id); if (el) el.className = 'hub-dot ' + st; };

    function T(key, fallback, params) {
        try {
            if (window.i18n && typeof window.i18n.t === 'function') {
                const v = window.i18n.t(key, params || {});
                if (v && v !== key) return v;
            }
        } catch (e) { /* ignore */ }
        if (!params) return fallback;
        return String(fallback).replace(/\{(\w+)\}/g, (m, n) => (n in params ? String(params[n]) : m));
    }

    function esc(v) {
        return String(v == null ? '' : v).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
    }

    function toast(msg, isError) {
        const t = $('toast');
        if (!t) { if (window.Toast) window.Toast[isError ? 'error' : 'success'](msg); return; }
        t.textContent = msg;
        t.classList.toggle('error', !!isError);
        t.style.display = 'block';
        clearTimeout(toast._t);
        toast._t = setTimeout(() => { t.style.display = 'none'; }, isError ? 6000 : 3500);
    }

    async function api(url, opts) {
        opts = opts || {};
        const headers = Object.assign({ 'Content-Type': 'application/json', 'X-CSRF-Token': csrf() }, opts.headers || {});
        let res;
        try {
            res = await fetch(url, Object.assign({ credentials: 'same-origin' }, opts, { headers }));
        } catch (netErr) {
            const err = new Error(T('hub.err.serverOffline', 'Cannot reach the Phonos server. It may have been shut down or restarted.'));
            err.offline = true;
            err.cause = netErr;
            throw err;
        }
        const data = await res.json().catch(() => ({}));
        if (!res.ok) {
            const isGatewayDown = (res.status === 502 || res.status === 503 || res.status === 504)
                && !data.message && !data.error && !data.detail;
            const msg = isGatewayDown
                ? T('hub.err.serverUnavailable', 'The Phonos server is temporarily unavailable (HTTP {code}). It may be shutting down or restarting.', { code: res.status })
                : (data.message || data.error || data.detail || ('HTTP ' + res.status));
            const err = new Error(msg);
            err.data = data;
            err.status = res.status;
            if (isGatewayDown) err.offline = true;
            throw err;
        }
        return data;
    }

    function fmtBytes(n) {
        if (n == null) return '—';
        const u = ['B', 'KB', 'MB', 'GB', 'TB'];
        let i = 0; let v = Number(n);
        while (v >= 1024 && i < u.length - 1) { v /= 1024; i++; }
        return (v >= 10 || i === 0 ? v.toFixed(0) : v.toFixed(1)) + ' ' + u[i];
    }

    function fmtUptime(s) {
        s = Number(s || 0);
        const d = Math.floor(s / 86400); const h = Math.floor((s % 86400) / 3600); const m = Math.floor((s % 3600) / 60);
        return d ? `${d}d ${h}h` : (h ? `${h}h ${m}m` : `${m}m`);
    }

    function fmtWhen(iso) {
        if (!iso) return T('hub.never', 'Never');
        const d = new Date(iso.endsWith('Z') || iso.includes('+') ? iso : iso + 'Z');
        if (isNaN(d)) return esc(iso.slice(0, 16).replace('T', ' '));
        const diff = (Date.now() - d.getTime()) / 1000;
        if (diff < 60) return T('hub.justNow', 'just now');
        if (diff < 3600) return T('hub.minAgo', '{n} min ago', { n: Math.floor(diff / 60) });
        if (diff < 86400) return T('hub.hAgo', '{n} h ago', { n: Math.floor(diff / 3600) });
        return d.toLocaleDateString();
    }

    function copy(text) {
        const fn = window.phonosCopyText || ((t) => navigator.clipboard.writeText(t));
        fn(text).then(() => toast(T('hub.copied', 'Copied to clipboard'))).catch((e) => toast(e.message, true));
    }

    const Hub = {
        loaded: {},
        accounts: [],
        healthTimer: null,

        /* ---------------- tabs ---------------- */
        showTab(name) {
            const valid = ['overview', 'users', 'access', 'keys', 'models', 'containers', 'endpoints', 'network', 'updates', 'dependencies'];
            if (!valid.includes(name)) name = 'overview';
            if (!STANDALONE) {  // inside the main app: switch the app view instead
                if (window.ServerViews) window.ServerViews.open(name);
                return;
            }
            document.querySelectorAll('.hub-tab').forEach((b) => b.setAttribute('aria-selected', String(b.dataset.tab === name)));
            document.querySelectorAll('.hub-panel').forEach((p) => { p.hidden = p.dataset.panel !== name; });
            if (location.hash !== '#' + name) history.replaceState(null, '', '#' + name);
            this.runLoader(name);
        },

        /** Mount a panel that server_views.js inserted into the main app. */
        mount(name) {
            wirePanel();
            document.querySelectorAll('.hub-panel').forEach((p) => { p.hidden = p.dataset.panel !== name; });
            this.runLoader(name);
        },

        runLoader(name) {
            clearInterval(this.healthTimer);
            const loaders = {
                overview: () => { this.loadHealth(); this.healthTimer = setInterval(() => this.loadHealth(true), 15000); },
                users: () => this.loadUsers(),
                access: () => { if (this.loadAccess) this.loadAccess(); },
                keys: () => { this.loadProviders(); if (this.loadFfcKeyCard) this.loadFfcKeyCard(); },
                models: () => { if (this.loadLibraryTabs) this.loadLibraryTabs(); this.loadModels(); },
                containers: () => this.loadContainers(),
                endpoints: () => this.loadEndpoints(),
                network: () => this.loadNetwork(),
                updates: () => { this.loadInstance(); this.checkUpdates(false); },
                dependencies: () => { if (window.PhonosDeps) window.PhonosDeps.mount($('deps-root'), { csrf: csrf() }); },
            };
            loaders[name]();
        },

        /* ---------------- overview ---------------- */
        async loadHealth(quiet) {
            if (!$('hl-overall')) { clearInterval(this.healthTimer); this.healthTimer = null; return; }
            try {
                const h = await api('/api/admin/system-health');
                this.renderHealth(h);
            } catch (e) {
                if (!quiet) toast(T('hub.overview.loadFail', 'Could not load health: ') + e.message, true);
            }
        },

        renderHealth(h) {
            const st = h.status || 'unknown';
            const overall = $('hl-overall');
            if (!overall) { clearInterval(this.healthTimer); this.healthTimer = null; return; }
            overall.className = 'hub-overall ' + st;
            overall.textContent = { ok: T('hub.status.ok', 'ALL SYSTEMS OK'), warn: T('hub.status.warn', 'NEEDS ATTENTION'), error: T('hub.status.error', 'PROBLEM') }[st] || '—';
            setDot('nav-dot-overview', st);
            const c = h.checks || {};
            const tile = (cls, label, value, sub, pct) => `
                <div class="hub-tile ${esc(cls)}">
                    <div class="hub-tile-label">${esc(label)}</div>
                    <div class="hub-tile-value">${value}</div>
                    <div class="hub-tile-sub">${sub}</div>
                    ${pct != null ? `<div class="hub-bar"><i style="width:${Math.min(100, Math.max(0, pct))}%"></i></div>` : ''}
                </div>`;
            const db = c.database || {};
            const mem = c.memory || {};
            const cpu = c.cpu || {};
            const dd = c.disk_data || {};
            const dj = c.disk_jobs || {};
            const tiles = [
                tile('ok', T('hub.overview.uptime', 'Uptime'), esc(fmtUptime(h.uptime_s)), esc((h.mode || '') + ' · PID ' + h.pid)),
                tile(db.status, T('hub.overview.database', 'Database'), esc((db.backend || '').toUpperCase()),
                    esc((db.latency_ms != null ? db.latency_ms + ' ms' : (db.error || '')) + (db.size ? ' · ' + fmtBytes(db.size) : '') + (db.users != null ? ' · ' + db.users + ' ' + T('hub.overview.users', 'users') : ''))),
                tile(cpu.status, 'CPU', cpu.load_pct != null ? esc(cpu.load_pct + '%') : '—',
                    esc(cpu.cores + ' ' + T('hub.overview.cores', 'cores') + (cpu.load ? ' · load ' + cpu.load.join(' / ') : '')), cpu.load_pct),
                tile(mem.status, T('hub.overview.memory', 'Memory'), mem.used_pct != null ? esc(mem.used_pct + '%') : '—',
                    esc(fmtBytes(mem.available) + ' ' + T('hub.overview.free', 'free of') + ' ' + fmtBytes(mem.total)), mem.used_pct),
                tile(dd.status, T('hub.overview.diskData', 'Disk (data)'), dd.free_pct != null ? esc(fmtBytes(dd.free)) : '—',
                    esc(T('hub.overview.freeShort', 'free') + (dd.free_pct != null ? ' · ' + dd.free_pct + '%' : '') + (dd.limited_by ? ' · ' + T('hub.overview.wslLimit', 'Windows drive') + ' ' + dd.limited_by : '')), dd.free_pct != null ? 100 - dd.free_pct : null),
                tile(dj.status, T('hub.overview.diskJobs', 'Disk (job results)'), dj.free_pct != null ? esc(fmtBytes(dj.free)) : '—',
                    esc(T('hub.overview.freeShort', 'free') + (dj.free_pct != null ? ' · ' + dj.free_pct + '%' : '') + (dj.limited_by ? ' · ' + T('hub.overview.wslLimit', 'Windows drive') + ' ' + dj.limited_by : '')), dj.free_pct != null ? 100 - dj.free_pct : null),
                tile((c.redis || {}).status, 'Redis', esc((c.redis || {}).label || '—'), esc((c.redis || {}).detail || '')),
                tile((c.docker || {}).status, 'Docker', esc(((c.docker || {}).status === 'ok') ? 'OK' : '—'), esc((c.docker || {}).detail || '')),
            ];
            $('health-tiles').innerHTML = tiles.join('');

            const n = h.network || {};
            $('health-access').innerHTML = this.addressBlock(n, true);

            const prov = h.providers || [];
            const worst = prov.some((p) => p.status === 'error') ? 'error' : (prov.some((p) => p.status === 'warn') ? 'warn' : (prov.some((p) => p.has_key) ? 'ok' : ''));
            setDot('nav-dot-keys', worst);
            $('health-keys').innerHTML = '<ul class="hub-list">' + prov.map((p) => {
                const badge = !p.has_key ? `<span class="hub-badge none">${esc(T('hub.keys.notSet', 'Not set'))}</span>`
                    : (p.last_test && p.last_test.at
                        ? `<span class="hub-badge ${p.last_test.ok ? 'ok' : 'error'}">${esc(p.last_test.ok ? T('hub.keys.working', 'Working') : T('hub.keys.failing', 'Test failed'))}</span>`
                        : `<span class="hub-badge">${esc(T('hub.keys.untested', 'Not tested'))}</span>`);
                return `<li><span class="hub-dot ${esc(p.status)}"></span><span style="flex:1">${esc(p.label)}</span>${badge}</li>`;
            }).join('') + `</ul><div class="hub-actions"><button class="btn btn-secondary btn-sm" onclick="Hub.showTab('keys')">${esc(T('hub.keys.manage', 'Manage keys'))}</button></div>`;

            const v = h.versions || {};
            $('health-versions').innerHTML = Object.keys(v).map((k) => `<dt>${esc(k)}</dt><dd>${esc(v[k] == null ? T('hub.notInstalled', 'not installed') : v[k])}</dd>`).join('')
                + `<dt>notebook</dt><dd>${esc(h.notebook_backend)}</dd>`;
        },

        addressBlock(n, compact) {
            const urls = n.lan_urls || [];
            let html = '';
            if (n.bind && !n.bind.exposed) {
                return `<p class="hub-muted">${esc(T('hub.network.isLocalOnly', 'Local only: only this machine can open Phonos. Switch to "Expose to LAN" under Network & Access.'))}</p>`;
            }
            if (!urls.length) {
                html += `<p class="hub-muted">${esc(T('hub.network.noLan', 'No LAN address detected. Is the server bound to 0.0.0.0?'))}</p>`;
            }
            html += urls.map((u) => `<div class="hub-url"><code>${esc(u)}</code><button class="btn btn-secondary btn-sm" data-copy="${esc(u)}">${esc(T('hub.copy', 'Copy'))}</button></div>`).join('');
            html += `<p class="hub-muted">${esc(T('hub.network.shareHint', 'Other computers in your network open one of these addresses in their browser.'))}</p>`;
            if (n.wsl) {
                html += `<div class="hub-note">${T('hub.network.wslNote', 'This server runs inside <b>WSL2</b>. The addresses above are internal to Windows. To reach Phonos from other computers, either enable mirrored networking (<code>[wsl2] networkingMode=mirrored</code> in <code>%UserProfile%\\.wslconfig</code>) or forward the port on Windows (admin PowerShell):<br><code>netsh interface portproxy add v4tov4 listenport={port} listenaddress=0.0.0.0 connectport={port} connectaddress=&lt;WSL-IP&gt;</code><br>and allow the port in Windows Firewall.', { port: esc(n.port) })}</div>`;
            }
            if (!compact && n.scheme === 'http') {
                html += `<div class="hub-note">${esc(T('hub.network.httpNote', 'Plain HTTP: some browser features (clipboard, notifications) are limited on other machines. Start the server with --https to enable them.'))}</div>`;
            }
            return html;
        },

        /* ---------------- users ---------------- */
        async loadUsers() {
            const searchEl = $('u-search');
            if (!searchEl || !$('u-tbody')) return;
            const q = encodeURIComponent((searchEl.value || '').trim());
            try {
                const [sum, res] = await Promise.all([api('/api/accounts/summary'), api('/api/accounts?q=' + q)]);
                this.accounts = res.accounts || [];
                if (sum.usage) this.applyUsage(sum.usage);
                const chip = (label, val) => `<span class="hub-chip">${esc(label)}<b>${esc(val)}</b></span>`;
                $('u-summary').innerHTML = chip(T('hub.users.total', 'Total'), sum.total) + chip('Admin', sum.admins)
                    + chip('Scientist', sum.scientists) + chip('Operator', sum.operators) + chip('Viewer', sum.viewers)
                    + (sum.locked ? chip(T('hub.users.locked', 'Locked'), sum.locked) : '');
                this.renderUsers();
            } catch (e) { toast(e.message, true); }
        },

        renderUsers() {
            const tb = $('u-tbody');
            if (!this.accounts.length) {
                tb.innerHTML = `<tr><td colspan="6" class="hub-empty">${esc(T('hub.users.none', 'No users found.'))}</td></tr>`;
                return;
            }
            tb.innerHTML = this.accounts.map((a) => {
                const id = Number(a.id);
                const self = id === ME;
                const status = (a.active ? `<span class="status-pill completed">${esc(T('hub.users.active', 'Active'))}</span>` : `<span class="status-pill failed">${esc(T('hub.users.disabled', 'Disabled'))}</span>`)
                    + (a.locked ? ` <span class="status-pill failed">${esc(T('hub.users.locked', 'Locked'))}</span>` : '');
                const items = [
                    `<button data-act="edit">${esc(T('hub.users.edit', 'Edit'))}</button>`,
                    `<button data-act="pw">${esc(T('hub.users.resetPw', 'Reset password'))}</button>`,
                    a.locked ? `<button data-act="unlock">${esc(T('hub.users.unlock', 'Unlock'))}</button>` : '',
                    `<button data-act="logout">${esc(T('hub.users.logoutAll', 'Sign out everywhere'))}</button>`,
                    `<button data-act="audit">${esc(T('hub.users.audit', 'Activity'))}</button>`,
                    self ? '' : '<hr>',
                    self ? '' : `<button data-act="toggle">${esc(a.active ? T('hub.users.disable', 'Disable') : T('hub.users.enable', 'Enable'))}</button>`,
                    self ? '' : `<button data-act="delete" class="danger">${esc(T('common.delete', 'Delete'))}</button>`,
                ].join('');
                return `<tr data-id="${id}">
                    <td class="hub-user"><b>${esc(a.username)}${self ? ` <small>(${esc(T('hub.users.you', 'you'))})</small>` : ''}</b><small>${esc(a.legal_name && a.legal_name !== a.username ? a.legal_name : '')}</small></td>
                    <td><span class="hub-role ${esc(a.role)}">${esc(a.role)}</span></td>
                    <td>${status}</td>
                    <td><small title="${esc(a.last_login_at || '')}">${fmtWhen(a.last_login_at)}</small></td>
                    <td class="num">${Number(a.project_count || 0)}</td>
                    <td style="text-align:right"><div class="hub-menu"><button class="btn btn-secondary btn-sm" data-menu aria-haspopup="true" aria-label="Actions">⋯</button><div class="hub-menu-list">${items}</div></div></td>
                </tr>`;
            }).join('');
        },

        onUserAction(id, act) {
            const a = this.accounts.find((x) => Number(x.id) === id);
            if (!a) return;
            if (act === 'edit') return this.openUserModal(a);
            if (act === 'pw') return this.openPwModal(a);
            if (act === 'delete') return this.openDeleteModal(a);
            if (act === 'audit') return this.openAudit(a);
            if (act === 'unlock') return this.simple('/api/accounts/' + id + '/unlock', T('hub.users.unlocked', 'Account unlocked.'));
            if (act === 'logout') return this.simple('/api/accounts/' + id + '/logout-all', T('hub.users.loggedOut', 'Signed out on all devices.'));
            if (act === 'toggle') return this.patch(id, { active: !a.active });
        },

        async simple(url, msg) {
            try { await api(url, { method: 'POST', body: '{}' }); toast(msg); this.loadUsers(); } catch (e) { toast(e.message, true); }
        },

        async patch(id, body) {
            try { await api('/api/accounts/' + id, { method: 'PATCH', body: JSON.stringify(body) }); toast(T('hub.users.updated', 'User updated.')); this.loadUsers(); } catch (e) { toast(e.message, true); }
        },

        openUserModal(a) {
            const editing = !!(a && a.id);
            $('m-user-title').textContent = editing ? T('hub.users.editTitle', 'Edit user') : T('hub.users.addTitle', 'Add user');
            $('mu-id').value = editing ? a.id : '';
            $('mu-username').value = editing ? a.username : '';
            $('mu-password').value = '';
            $('mu-password').required = !editing;
            $('mu-pw-row').hidden = editing;
            $('mu-role').value = editing ? a.role : 'scientist';
            $('mu-role').disabled = editing && Number(a.id) === ME;
            const team = editing ? (a.lab_team_role === 'owner' ? 'admin' : a.lab_team_role) : 'member';
            $('mu-team').value = ['none', 'member', 'billing', 'admin'].includes(team) ? team : 'member';
            const GBb = 1024 * 1024 * 1024;
            const defGb = this.usage ? this.usage.default_storage_quota_gb : '';
            $('mu-storage').value = editing && a.storage_quota ? +(a.storage_quota / GBb).toFixed(2) : defGb;
            $('mu-storage-used').textContent = editing ? T('hub.users.storageUsed', 'In use: ') + (Number(a.storage_used || 0) / GBb).toFixed(2) + ' GB' : '';
            $('mu-err').classList.remove('show');
            this.openModal('m-user');
            setTimeout(() => $('mu-username').focus(), 30);
        },

        async submitUser(e) {
            e.preventDefault();
            const id = $('mu-id').value;
            const body = {
                username: $('mu-username').value.trim(),
                role: $('mu-role').value,
                lab_team_role: $('mu-team').value,
            };
            const storageGb = $('mu-storage').value.trim();
            if (storageGb !== '') body.storage_quota_gb = parseFloat(storageGb);
            try {
                if (id) {
                    if (Number(id) === ME) delete body.role;
                    await api('/api/accounts/' + id, { method: 'PATCH', body: JSON.stringify(body) });
                    toast(T('hub.users.updated', 'User updated.'));
                } else {
                    body.password = $('mu-password').value;
                    await api('/api/accounts', { method: 'POST', body: JSON.stringify(body) });
                    toast(T('hub.users.created', 'User created. Share the password with them securely.'));
                }
                this.closeModal('m-user');
                this.loadUsers();
            } catch (err) {
                $('mu-err').textContent = err.message;
                $('mu-err').classList.add('show');
            }
        },

        openPwModal(a) {
            $('mp-id').value = a.id;
            $('mp-name').textContent = a.username;
            $('mp-pw1').value = ''; $('mp-pw2').value = '';
            $('mp-show').checked = false; this.togglePw(['mp-pw1', 'mp-pw2'], false);
            $('mp-err').classList.remove('show');
            this.openModal('m-pw');
            setTimeout(() => $('mp-pw1').focus(), 30);
        },

        async submitPw(e) {
            e.preventDefault();
            const p1 = $('mp-pw1').value; const p2 = $('mp-pw2').value;
            if (p1 !== p2) {
                $('mp-err').textContent = T('hub.users.pwMismatch', 'The two passwords do not match.');
                $('mp-err').classList.add('show');
                return;
            }
            try {
                await api('/api/accounts/' + $('mp-id').value + '/password', { method: 'POST', body: JSON.stringify({ password: p1 }) });
                this.closeModal('m-pw');
                toast(T('hub.users.pwSet', 'Password changed. The user was signed out everywhere.'));
            } catch (err) {
                $('mp-err').textContent = err.message;
                $('mp-err').classList.add('show');
            }
        },

        openDeleteModal(a) {
            $('md-id').value = a.id;
            $('md-name').textContent = a.username;
            const others = this.accounts.filter((x) => Number(x.id) !== Number(a.id) && x.active);
            $('md-reassign').innerHTML = `<option value="">${esc(T('hub.users.keepProjects', 'Keep (deactivate user instead)'))}</option>`
                + others.map((x) => `<option value="${Number(x.id)}" ${Number(x.id) === ME ? 'selected' : ''}>${esc(x.username)}</option>`).join('');
            $('md-err').classList.remove('show');
            this.openModal('m-del');
        },

        async submitDelete(e) {
            e.preventDefault();
            const body = {};
            if ($('md-reassign').value) body.reassign_to = Number($('md-reassign').value);
            try {
                const r = await api('/api/accounts/' + $('md-id').value, { method: 'DELETE', body: JSON.stringify(body) });
                this.closeModal('m-del');
                toast(r.detail || T('hub.users.deleted', 'User removed.'));
                this.loadUsers();
            } catch (err) {
                $('md-err').textContent = err.message;
                $('md-err').classList.add('show');
            }
        },

        async openAudit(a) {
            $('da-name').textContent = a.username;
            $('da-list').innerHTML = `<li>${esc(T('common.loading', 'Loading...'))}</li>`;
            $('d-audit').hidden = false;
            try {
                const r = await api('/api/accounts/' + a.id + '/audit');
                const rows = r.audit || [];
                $('da-list').innerHTML = rows.length ? rows.map((x) => `<li><time>${esc((x.at || '').slice(0, 16).replace('T', ' '))}</time><b>${esc(x.action)}</b><br>${esc(T('hub.users.by', 'by'))} ${esc(x.actor || '—')}${x.detail && Object.keys(x.detail).length ? '<br><code>' + esc(JSON.stringify(x.detail)) + '</code>' : ''}</li>`).join('')
                    : `<li>${esc(T('hub.users.noActivity', 'No recorded activity yet.'))}</li>`;
            } catch (e) { $('da-list').innerHTML = `<li>${esc(e.message)}</li>`; }
        },

        closeDrawer() { const d = $('d-audit'); if (d) d.hidden = true; },

        genPassword(...ids) {
            const alphabet = 'ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnpqrstuvwxyz23456789';
            const buf = new Uint32Array(16);
            (window.crypto || window.msCrypto).getRandomValues(buf);
            let pw = '';
            for (let i = 0; i < buf.length; i++) { pw += alphabet[buf[i] % alphabet.length]; if (i === 5 || i === 10) pw += '-'; }
            ids.forEach((id) => { $(id).value = pw; $(id).type = 'text'; });
            if (ids.includes('mp-pw1')) $('mp-show').checked = true;
            copy(pw);
        },

        togglePw(ids, show) { ids.forEach((id) => { $(id).type = show ? 'text' : 'password'; }); },

        openModal(id) { $(id).hidden = false; },
        closeModal(id) { const m = $(id); if (m) m.hidden = true; },

        /* ---------------- API keys ---------------- */
        async loadProviders() {
            try {
                const res = await api('/api/model-providers');
                this.providers = res.providers || [];
                this.builtins = res.builtin_models || [];
                this.renderProviders();
            } catch (e) { $('prov-grid').innerHTML = `<div class="hub-empty">${esc(e.message)}</div>`; }
        },

        renderProviders() {
            $('prov-grid').innerHTML = this.providers.map((p) => {
                const id = esc(p.id);
                const last = p.last_test || {};
                let cls = 'warn'; let badge;
                if (p.key_source === 'environment') { badge = `<span class="hub-badge env">${esc(T('hub.keys.fromEnv', 'From environment'))}</span>`; cls = last.at ? (last.ok ? 'ok' : 'error') : 'warn'; }
                else if (p.has_key) { badge = `<span class="hub-badge ok">${esc(T('hub.keys.stored', 'Stored encrypted'))}</span>`; cls = last.at ? (last.ok ? 'ok' : 'error') : 'warn'; }
                else { badge = `<span class="hub-badge none">${esc(T('hub.keys.notSet', 'Not set'))}</span>`; cls = ''; }
                const lastTxt = last.at ? `<div class="hub-test-out ${last.ok ? 'ok' : 'error'}" id="pt-${id}">${esc(last.ok ? T('hub.keys.lastOk', 'Last test OK') : T('hub.keys.lastFail', 'Last test failed'))} · ${fmtWhen(last.at)}${last.latency_ms != null ? ' · ' + esc(last.latency_ms) + ' ms' : ''}${last.detail ? '<br>' + esc(last.detail) : ''}</div>`
                    : `<div class="hub-test-out" id="pt-${id}" ${p.has_key ? '' : 'hidden'}>${esc(T('hub.keys.untestedHint', 'Not tested yet. Click Test to verify the key.'))}</div>`;
                const extra = p.extra_field ? `
                    <div class="aa-field hub-field" style="margin:0">
                        <label class="form-label" for="px-${id}">${esc(p.extra_label || p.extra_field)}</label>
                        <input type="text" class="form-input hub-mono" id="px-${id}" value="${esc((p.extra && p.extra[p.extra_field]) || '')}" placeholder="${esc(p.extra_placeholder || '')}">
                    </div>` : '';
                const showUrl = p.id !== 'nvidia-nim' && p.id !== 'alphagenome';  // Cloud API base/routing lives in the Endpoints tab
                const links = [
                    p.key_url ? `<a href="${esc(p.key_url)}" target="_blank" rel="noopener">${esc(T('hub.keys.getKey', 'Get API key'))} ↗</a>` : '',
                    p.docs_url ? `<a href="${esc(p.docs_url)}" target="_blank" rel="noopener">${esc(T('hub.keys.docs', 'Docs'))} ↗</a>` : '',
                    p.terms_url ? `<a href="${esc(p.terms_url)}" target="_blank" rel="noopener">${esc(T('hub.keys.terms', 'Terms'))} ↗</a>` : '',
                ].filter(Boolean);
                const linkRow = links.length ? `<div class="hub-muted" style="font-size:12px;display:flex;gap:10px;flex-wrap:wrap;margin-top:4px">${links.join(' · ')}</div>` : '';
                return `<div class="hub-prov ${cls}">
                    <div><h3>${esc(p.label)}</h3><p>${esc(p.description)}</p>${linkRow}</div>
                    <div class="hub-prov-state">${badge}${p.key_hint ? `<code>${esc(p.key_hint)}</code>` : ''}${p.key_source === 'environment' ? `<small>${esc(p.env_var)}</small>` : ''}</div>
                    <div class="aa-field hub-field" style="margin:0">
                        <label class="form-label" for="pk-${id}">${esc(p.has_key ? T('hub.keys.replace', 'Replace key') : (p.key_label || 'API key'))}</label>
                        <div class="hub-inline">
                            <input type="password" class="form-input hub-mono" id="pk-${id}" placeholder="${esc(p.key_placeholder || '')}" autocomplete="new-password" spellcheck="false">
                            <button type="button" class="btn btn-secondary btn-sm" data-eye="pk-${id}" aria-label="Show key">👁</button>
                        </div>
                    </div>
                    ${showUrl ? `<div class="aa-field hub-field" style="margin:0">
                        <label class="form-label" for="pu-${id}">${esc(p.url_label || 'URL')}</label>
                        <input type="url" class="form-input hub-mono" id="pu-${id}" value="${esc(p.base_url || '')}" placeholder="${esc(p.default_base_url || '')}">
                    </div>` : ''}
                    ${extra}
                    ${lastTxt}
                    <div class="hub-actions" style="margin-top:auto">
                        <button class="btn btn-primary btn-sm" data-prov-save="${id}">${esc(T('common.save', 'Save'))}</button>
                        <button class="btn btn-secondary btn-sm" data-prov-test="${id}">${esc(T('hub.keys.test', 'Test'))}</button>
                        ${(p.has_key && p.key_source !== 'environment') ? `<button class="btn btn-danger btn-sm" data-prov-clear="${id}">${esc(T('hub.keys.remove', 'Remove key'))}</button>` : ''}
                    </div>
                </div>`;
            }).join('');
        },

        async saveProvider(pid) {
            const key = $('pk-' + pid); const url = $('pu-' + pid); const extra = $('px-' + pid);
            const body = { api_key: key ? key.value.trim() : '' };
            if (url) body.base_url = url.value.trim();
            if (extra) body.instance_crn = extra.value.trim();
            try {
                await api('/api/model-providers/' + encodeURIComponent(pid), { method: 'POST', body: JSON.stringify(body) });
                toast(body.api_key ? T('hub.keys.saved', 'Saved. Testing connection…') : T('common.saved', 'Saved.'));
                await this.loadProviders();
                if (body.api_key) this.testProvider(pid);
            } catch (e) { toast(e.message, true); }
        },

        async testProvider(pid) {
            const key = $('pk-' + pid); const url = $('pu-' + pid);
            const out = $('pt-' + pid);
            if (out) { out.hidden = false; out.className = 'hub-test-out'; out.textContent = T('hub.keys.testing', 'Testing…'); }
            let r;
            try {
                r = await api('/api/model-providers/' + encodeURIComponent(pid) + '/test', {
                    method: 'POST', body: JSON.stringify({ api_key: key ? key.value.trim() : '', base_url: url ? url.value.trim() : '' }),
                });
            } catch (e) { r = Object.assign({ ok: false, error: e.message }, e.data || {}); }
            if (out) {
                out.className = 'hub-test-out ' + (r.ok ? 'ok' : 'error');
                out.textContent = (r.ok ? '✓ ' + (r.detail || T('hub.keys.connected', 'Connected')) : '✗ ' + (r.error || T('hub.keys.failed', 'Failed')))
                    + (r.latency_ms != null ? ' · ' + r.latency_ms + ' ms' : '');
            }
            if (!(key && key.value.trim())) setTimeout(() => this.loadProviders(), 1200);
        },

        async clearProvider(pid) {
            if (!(await hubConfirm(T('hub.keys.confirmRemove', 'Remove the stored key? Features that need it stop working until a new key is saved.'), { danger: true, ok: T('hub.remove', 'Remove') }))) return;
            try {
                await api('/api/model-providers/' + encodeURIComponent(pid), { method: 'POST', body: JSON.stringify({ clear_key: true }) });
                toast(T('hub.keys.removed', 'Key removed.'));
                this.loadProviders();
            } catch (e) { toast(e.message, true); }
        },

        /* ---------------- endpoints (table: admin_endpoints.js) ---------------- */
        useCloudBase() { $('nim-base').value = NIM_CLOUD; },

        async saveNimBase() {
            try {
                await api('/api/model-providers/nvidia-nim', { method: 'POST', body: JSON.stringify({ base_url: $('nim-base').value.trim() || NIM_CLOUD }) });
                toast(T('hub.endpoints.saved', 'Saved.'));
                await this.refreshEndpoints();
            } catch (e) { toast(e.message, true); }
        },

        /* ---------------- network ---------------- */
        async loadNetwork() {
            try {
                const n = await api('/api/admin/network');
                $('net-addresses').innerHTML = this.addressBlock(n, false);
                this.renderExposure(n.bind || {});
                const s = n.settings || {};
                $('n-localnet').checked = !!s.localnet_only;
                $('n-signup').checked = !!s.allow_public_signup;
                $('n-proxy').checked = !!s.trust_proxy;
                $('n-allow').value = s.localnet_allow || '';
                if (n.https) {
                    const c = n.cert || {};
                    $('net-https').innerHTML = `<p class="hub-muted">${esc(T('hub.network.httpsOn', 'HTTPS is on with a self-signed certificate. Browsers warn once; install the certificate on client machines to trust it permanently.'))}</p>
                        <dl class="hub-kv"><dt>SHA-256</dt><dd class="hub-mono" style="word-break:break-all">${esc(c.sha256 || '—')}</dd>
                        <dt>${esc(T('hub.network.validUntil', 'Valid until'))}</dt><dd>${esc((c.not_after || '').slice(0, 10))}</dd>
                        <dt>${esc(T('hub.network.names', 'Names'))}</dt><dd class="hub-mono">${esc((c.names || []).join(', '))}</dd></dl>
                        <div class="hub-actions"><a class="btn btn-secondary btn-sm" href="/api/admin/tls-cert">${esc(T('hub.network.downloadCert', 'Download certificate'))}</a></div>`;
                } else {
                    $('net-https').innerHTML = `<p class="hub-muted">${esc(T('hub.network.httpsOff', 'HTTPS is off. Start the server with HTTPS to use encrypted connections and all browser features on other machines:'))}</p>
                        <div class="hub-url"><code>phonos production --https</code><button class="btn btn-secondary btn-sm" data-copy="phonos production --https">${esc(T('hub.copy', 'Copy'))}</button></div>`;
                }
            } catch (e) { toast(e.message, true); }
        },

        renderExposure(b) {
            document.querySelectorAll('input[name="n-expose"]').forEach((r) => {
                r.checked = r.value === (b.saved_expose_lan ? '1' : '0');
                r.disabled = !!b.locked;
            });
            const now = b.exposed ? T('hub.network.exposeLan', 'Expose to LAN') : T('hub.network.localOnly', 'Local only');
            $('n-expose-state').textContent = b.locked
                ? T('hub.network.locked', 'Currently: {now}. Fixed by the {source} — remove --host/--local/--lan (or PHONOS_HOST) to change it here.', { now: now, source: b.source })
                : T('hub.network.current', 'Currently: {now}', { now: now });
            $('n-expose-restart').hidden = !b.restart_required;
        },

        async saveExposure(expose, confirmed) {
            const body = { expose_lan: expose };
            if (confirmed) body.confirm_lockout = true;
            try {
                await api('/api/accounts/lab-settings', { method: 'POST', body: JSON.stringify(body) });
                toast(T('hub.network.exposureSaved', 'Saved. Applies after a restart.'));
            } catch (e) {
                if (e.data && e.data.code === 'confirm_lockout') {
                    if (await hubConfirm(T('hub.network.lockoutWarn', 'You are connected over the network. After the restart you can only open Phonos on the server machine itself. Continue?'), { danger: true })) {
                        return this.saveExposure(expose, true);
                    }
                } else { toast(e.message, true); }
            }
            this.loadNetwork();
        },

        async saveNetwork() {
            const body = {
                localnet_only: $('n-localnet').checked,
                allow_public_signup: $('n-signup').checked,
                trust_proxy: $('n-proxy').checked,
                localnet_allow: $('n-allow').value,
            };
            try {
                await api('/api/accounts/lab-settings', { method: 'POST', body: JSON.stringify(body) });
                toast(T('hub.network.saved', 'Access rules saved and active.'));
                this.loadNetwork();
            } catch (e) { toast(e.message, true); }
        },

        /* ---------------- updates & instance ---------------- */
        async loadInstance() {
            try {
                const s = await api('/api/accounts/summary');
                $('s-instance-name').value = s.instance_name || 'Phonos Lab';
                this.applyUsage(s.usage);
            } catch (e) { /* ignore */ }
        },

        applyUsage(u) {
            if (!u) return;
            this.usage = u;
            const sl = $('s-storage-limits-enabled');
            if (sl) sl.checked = !!u.storage_limits_enabled;
            const ds = $('s-default-storage');
            if (ds && document.activeElement !== ds) ds.value = u.default_storage_quota_gb;
            this.toggleStorageLimitFields();
            const all = $('s-apply-storage-all');
            if (all) all.checked = false;
        },

        toggleStorageLimitFields() {
            const on = !!($('s-storage-limits-enabled') || {}).checked;
            const hint = $('s-storage-limits-hint');
            if (hint) {
                hint.textContent = on
                    ? T('hub.usage.storageOnHint', 'Uploads and job outputs stop when a user reaches their limit.')
                    : T('hub.usage.storageOffHint', 'Off: users can store files until the server disk is full.');
            }
            ['s-storage-fields', 's-apply-storage-all-row'].forEach((id) => { const el = $(id); if (el) el.hidden = !on; });
        },

        async saveUsage() {
            const limitsOn = !!($('s-storage-limits-enabled') || {}).checked;
            const gb = parseFloat($('s-default-storage').value);
            if (limitsOn && !(gb >= 0.1)) { toast(T('hub.usage.badStorage', 'Enter a storage limit of at least 0.1 GB.'), true); return; }
            const applyAll = limitsOn && $('s-apply-storage-all').checked;
            if (applyAll && !(await hubConfirm(T('hub.usage.confirmAll', 'Set the storage limit of every user to ') + gb + ' GB?'))) return;
            try {
                const r = await api('/api/accounts/lab-settings', { method: 'POST', body: JSON.stringify({
                    storage_limits_enabled: limitsOn,
                    ...(limitsOn ? { default_storage_gb: gb, apply_storage_to_all: applyAll } : {}),
                }) });
                this.applyUsage(r.usage);
                toast(applyAll ? T('hub.usage.savedAll', 'Saved. Every user now has the new storage limit.') : T('hub.usage.saved', 'Usage settings saved.'));
                if (applyAll && this.loadUsers) this.loadUsers();
            } catch (e) { toast(e.message, true); }
        },

        async saveInstance() {
            try {
                await api('/api/accounts/lab-settings', { method: 'POST', body: JSON.stringify({ instance_name: $('s-instance-name').value.trim() }) });
                toast(T('hub.updates.saved', 'Lab name saved.'));
            } catch (e) { toast(e.message, true); }
        },

        async checkUpdates(force) {
            try {
                const u = await api('/api/updates/status?releases=true&force=' + (force ? 'true' : 'false'));
                $('upd-repo').textContent = u.repo;
                $('upd-cur').textContent = 'v' + u.current_version;
                $('upd-kind').textContent = u.install_kind ? '(' + u.install_kind + ')' : '';

                const capEl = $('upd-auto-cap');
                if (capEl) {
                    capEl.hidden = false;
                    capEl.className = 'hub-badge ' + (u.can_auto_apply ? 'ok' : 'warn');
                    capEl.textContent = u.can_auto_apply ? 'Auto-apply ready' : 'Manual install';
                    capEl.title = u.install_reason || '';
                }

                const gitLine = $('upd-git-line');
                if (gitLine && u.git_info && (u.git_info.branch || u.git_info.commit)) {
                    gitLine.hidden = false;
                    const dirty = u.git_info.dirty ? ' (uncommitted edits)' : '';
                    $('upd-git-info').textContent = `${u.git_info.branch || 'detached'} @ ${u.git_info.commit || '?'}${u.git_info.tag ? ' [' + u.git_info.tag + ']' : ''}${dirty}`;
                } else if (gitLine) {
                    gitLine.hidden = true;
                }

                $('btn-apply-upd').hidden = !u.update_available;
                $('btn-apply-upd').disabled = Boolean(u.progress && u.progress.active);
                $('upd-status-text').textContent = u.update_available
                    ? T('hub.updates.available', 'Update available: {v}', { v: u.latest_tag || u.latest_version })
                    : (u.error || T('hub.updates.upToDate', 'Up to date'));

                const hintWrap = $('upd-hint-wrap');
                if (hintWrap) {
                    const showHint = (!u.can_auto_apply && (u.install_reason || u.command_hint));
                    hintWrap.hidden = !showHint;
                    if (showHint) {
                        $('upd-hint-reason').textContent = u.install_reason || '';
                        const cmdRow = $('upd-hint-cmd-row');
                        if (u.command_hint) {
                            cmdRow.hidden = false;
                            $('upd-hint-cmd').textContent = u.command_hint;
                            $('btn-copy-upd-hint').onclick = () => copy(u.command_hint);
                        } else {
                            cmdRow.hidden = true;
                        }
                    }
                }

                const assetMeta = $('upd-asset-meta');
                if (assetMeta) {
                    if (u.matched_asset) {
                        const mb = (Number(u.matched_asset.size || 0) / (1024 * 1024)).toFixed(1);
                        assetMeta.textContent = `· Asset ${u.matched_asset.name} (${mb} MB)`;
                    } else {
                        assetMeta.textContent = '';
                    }
                }

                const notesBox = $('upd-notes-box');
                if (notesBox) {
                    if (u.release_notes || u.release_name) {
                        notesBox.hidden = false;
                        const pub = u.published_at ? ` (${u.published_at.slice(0, 10)})` : '';
                        $('upd-release-title').textContent = (u.release_name || u.latest_tag || 'Latest Release') + pub;
                        $('upd-release-link').href = u.release_url || ('https://github.com/' + u.repo + '/releases');
                        $('upd-release-notes').textContent = u.release_notes || 'No release notes provided.';
                    } else {
                        notesBox.hidden = true;
                    }
                }

                this.renderUpdateProgress(u.progress);
                if (Array.isArray(u.releases)) this.renderReleases(u.releases);

                if (u.auto) {
                    $('upd-mode').value = u.auto.mode;
                    $('upd-hour').value = String(u.auto.hour);
                    this.syncReleaseChannelUI(Boolean(u.auto.prerelease));
                    const last = u.auto.last_run || {};
                    $('upd-lastrun').textContent = last.at
                        ? T('hub.updates.lastRun', 'Last automatic run: {at} — {detail}', { at: last.at.replace('T', ' '), detail: last.detail || '…' })
                        : '';
                }
            } catch (e) { $('upd-status-text').textContent = e.message; }
        },

        renderUpdateProgress(p) {
            const wrap = $('upd-progress-wrap');
            if (!wrap) return;
            if (!p || (!p.active && p.phase === 'idle')) {
                wrap.hidden = true;
                return;
            }
            wrap.hidden = false;
            $('upd-progress-phase').textContent = String(p.phase || 'working') + (p.verified ? ' · SHA-256 verified' : '');
            $('upd-progress-pct').textContent = Number(p.percent || 0) + '%';
            $('upd-progress-bar').style.width = Math.max(0, Math.min(100, Number(p.percent || 0))) + '%';
            $('upd-progress-msg').textContent = p.error || p.message || '';
        },

        async loadReleases(force) {
            try {
                const res = await api('/api/updates/releases?force=' + (force ? 'true' : 'false'));
                this.renderReleases(res.releases || []);
            } catch (e) {
                const el = $('upd-releases-list');
                if (el) el.textContent = e.message || 'Could not load releases.';
            }
        },

        renderReleases(list) {
            const el = $('upd-releases-list');
            if (!el) return;
            if (!list || !list.length) {
                el.innerHTML = '<span class="hub-muted">No published releases returned from GitHub.</span>';
                return;
            }
            el.innerHTML = '<ul class="hub-list">' + list.map((r) => {
                const preBadge = r.prerelease
                    ? `<span class="hub-badge warn">${esc(T('hub.updates.prereleaseBadge', 'Pre-release'))}</span>`
                    : '';
                const badge = r.is_current
                    ? '<span class="hub-badge ok">Installed</span>'
                    : (r.relation === 'newer'
                        ? '<span class="hub-badge warn">Newer</span>'
                        : '<span class="hub-badge">Earlier</span>');
                const btn = r.is_current
                    ? ''
                    : `<button type="button" class="btn btn-secondary btn-sm" data-upd-tag="${esc(r.tag_name)}" data-upd-downgrade="${r.relation === 'older' ? '1' : '0'}">${r.relation === 'older' ? 'Rollback' : 'Install'}</button>`;
                const dt = r.published_at ? r.published_at.slice(0, 10) : '';
                return `<li>
                    <span style="flex:1"><code>${esc(r.tag_name)}</code> <small>${esc(r.name !== r.tag_name ? r.name : '')} ${dt ? '· ' + esc(dt) : ''}</small></span>
                    ${preBadge} ${badge} ${btn}
                </li>`;
            }).join('') + '</ul>';
        },

        syncReleaseChannelUI(isPrerelease) {
            const pre = $('upd-prerelease');
            if (pre) pre.checked = Boolean(isPrerelease);
            const btnStable = $('btn-channel-stable');
            const btnNightly = $('btn-channel-nightly');
            if (btnStable) {
                btnStable.classList.toggle('is-active', !isPrerelease);
                btnStable.setAttribute('aria-checked', String(!isPrerelease));
                const p = btnStable.querySelector('[data-channel-pill]');
                if (p) p.hidden = Boolean(isPrerelease);
            }
            if (btnNightly) {
                btnNightly.classList.toggle('is-active', Boolean(isPrerelease));
                btnNightly.setAttribute('aria-checked', String(Boolean(isPrerelease)));
                const p = btnNightly.querySelector('[data-channel-pill]');
                if (p) p.hidden = !isPrerelease;
            }
        },

        async selectReleaseChannel(channel) {
            const isPre = channel === 'prerelease';
            this.syncReleaseChannelUI(isPre);
            try {
                await api('/api/accounts/lab-settings', {
                    method: 'POST',
                    body: JSON.stringify({ update_prerelease: isPre }),
                });
                toast(isPre
                    ? T('hub.updates.nightlySelected', 'Switched to Nightly Release channel — checking GitHub…')
                    : T('hub.updates.stableSelected', 'Switched to Stable Release channel — checking GitHub…'));
                await this.checkUpdates(true);
            } catch (e) {
                toast(e.message || 'Could not switch release channel.', true);
            }
        },

        async saveAutoUpdate() {
            try {
                await api('/api/accounts/lab-settings', { method: 'POST', body: JSON.stringify({ update_mode: $('upd-mode').value, update_hour: Number($('upd-hour').value), update_prerelease: Boolean($('upd-prerelease') && $('upd-prerelease').checked) }) });
                toast(T('hub.updates.autoSaved', 'Update schedule saved.'));
            } catch (e) { toast(e.message, true); }
        },

        async applyTag(tag, allowDowngrade) {
            const msg = allowDowngrade
                ? `Roll back Phonos to release ${tag}? The server restarts afterwards.`
                : `Download, verify SHA-256 and install release ${tag}? The server restarts afterwards.`;
            if (!(await hubConfirm(msg))) return;
            return this._runUpdateApply({ tag, allow_downgrade: Boolean(allowDowngrade), auto_restart: true });
        },

        async applyUpdate() {
            if (!(await hubConfirm(T('hub.updates.confirm', 'Download, verify and install the latest release? The server restarts afterwards.')))) return;
            return this._runUpdateApply({ auto_restart: true });
        },

        async _runUpdateApply(payload) {
            this.renderUpdateProgress({ active: true, phase: 'starting', percent: 5, message: 'Starting update...' });
            const pollTimer = setInterval(async () => {
                try {
                    const prog = await api('/api/updates/progress');
                    this.renderUpdateProgress(prog);
                } catch (_) { /* ignore while restarting */ }
            }, 900);
            try {
                const r = await api('/api/updates/apply', { method: 'POST', body: JSON.stringify(payload) });
                clearInterval(pollTimer);
                this.renderUpdateProgress({
                    active: false,
                    phase: r.phase || (r.ok ? 'done' : 'error'),
                    percent: r.ok ? 100 : 0,
                    verified: Boolean(r.verified),
                    message: r.detail || '',
                });
                toast((r.detail || T('hub.updates.done', 'Update installed.')) + (!r.ok && r.command_hint ? ' ' + r.command_hint : ''), r.ok === false);
                if (r.restarting) setTimeout(() => location.reload(), 6000);
            } catch (e) {
                clearInterval(pollTimer);
                this.renderUpdateProgress({ active: false, phase: 'error', percent: 0, error: e.message });
                toast(e.message, true);
            }
        },

        async restartServer() {
            if (!(await hubConfirm(T('hub.updates.confirmRestart', 'Restart the Phonos server now? Running notebook sessions are interrupted.'), { ok: T('hub.restartNow', 'Restart now') }))) return;
            try {
                const r = await api('/api/updates/restart', { method: 'POST', body: '{}' });
                toast(r.detail || T('hub.updates.restarting', 'Restarting…'));
                if (r.restarting) setTimeout(() => location.reload(), 6000);
            } catch (e) { toast(e.message, true); }
        },
    };

    Object.assign(Hub, window.HubModels({ api, esc, toast, T, $ }));
    // Model Library subtabs (Overview / Biotech / Ollama / Database)
    ['HubLibraryTabs', 'HubOllama', 'HubLocalDatabases', 'HubFyreflyCloud'].forEach((name) => { if (window[name]) Object.assign(Hub, window[name]({ api, esc, toast, T, $, csrf })); });
    Object.assign(Hub, window.HubContainers({ api, esc, toast, T, $ }));
    Object.assign(Hub, window.HubEndpoints({ api, esc, toast, T, $ }));
    // Absent while an updated script meets a page rendered before the server restart.
    if (window.HubAccess) Object.assign(Hub, window.HubAccess({ api, esc, toast, T, $ }));
    window.Hub = Hub;

    /* ---------------- wiring ---------------- */
    // Per-panel listeners: run again whenever server_views.js inserts a fresh copy of the markup.
    let searchT;
    function on(id, evt, fn) {
        const el = $(id);
        if (el && !el.dataset.hubWired) { el.dataset.hubWired = '1'; el.addEventListener(evt, fn); }
    }
    function wirePanel() {
        document.querySelectorAll('input[name="n-expose"]').forEach((r) => {
            if (r.dataset.hubWired) return;
            r.dataset.hubWired = '1';
            r.addEventListener('change', () => Hub.saveExposure(r.value === '1'));
        });
        on('u-search', 'input', () => { clearTimeout(searchT); searchT = setTimeout(() => Hub.loadUsers(), 250); });
        on('f-user', 'submit', (e) => Hub.submitUser(e));
        on('f-pw', 'submit', (e) => Hub.submitPw(e));
        on('f-del', 'submit', (e) => Hub.submitDelete(e));
    }

    if (STANDALONE) {
        const tabs = Array.from(document.querySelectorAll('.hub-tab'));
        tabs.forEach((b, idx) => {
            b.addEventListener('click', () => Hub.showTab(b.dataset.tab));
            b.addEventListener('keydown', (e) => {
                let next = -1;
                if (e.key === 'ArrowDown' || e.key === 'ArrowRight') next = (idx + 1) % tabs.length;
                else if (e.key === 'ArrowUp' || e.key === 'ArrowLeft') next = (idx - 1 + tabs.length) % tabs.length;
                else if (e.key === 'Home') next = 0;
                else if (e.key === 'End') next = tabs.length - 1;
                if (next !== -1) {
                    e.preventDefault();
                    tabs[next].focus();
                    Hub.showTab(tabs[next].dataset.tab);
                }
            });
        });
        window.addEventListener('hashchange', () => Hub.showTab(location.hash.slice(1)));
        wirePanel();
    }

    document.addEventListener('click', (e) => {
        const menuBtn = e.target.closest('[data-menu]');
        document.querySelectorAll('.hub-menu.open').forEach((m) => { if (!menuBtn || m !== menuBtn.parentElement) m.classList.remove('open'); });
        if (menuBtn) {
            const menu = menuBtn.parentElement;
            const willOpen = !menu.classList.contains('open');
            menu.classList.toggle('open', willOpen);
            if (willOpen) {
                const list = menu.querySelector('.hub-menu-list');
                if (list) {
                    const rect = menuBtn.getBoundingClientRect();
                    list.style.left = '';
                    list.style.right = Math.max(8, window.innerWidth - rect.right) + 'px';
                    list.style.top = (rect.bottom + 4) + 'px';
                    const lh = list.offsetHeight || 240;
                    if (rect.bottom + 4 + lh > window.innerHeight - 8 && rect.top - 4 - lh > 8) {
                        list.style.top = (rect.top - 4 - lh) + 'px';
                    }
                }
            }
            return;
        }
        const act = e.target.closest('.hub-menu-list button');
        if (act) {
            const tr = act.closest('tr');
            act.closest('.hub-menu').classList.remove('open');
            Hub.onUserAction(Number(tr.dataset.id), act.dataset.act);
            return;
        }
        const updBtn = e.target.closest('[data-upd-tag]');
        if (updBtn) {
            Hub.applyTag(updBtn.dataset.updTag, updBtn.dataset.updDowngrade === '1');
            return;
        }
        const t = e.target.closest('[data-copy],[data-eye],[data-prov-save],[data-prov-test],[data-prov-clear]');
        if (!t) {
            if (e.target.classList && e.target.classList.contains('hub-modal') && !e.target.classList.contains('hub-dialog')) e.target.hidden = true;
            return;
        }
        if (t.dataset.copy) copy(t.dataset.copy);
        else if (t.dataset.eye) { const i = $(t.dataset.eye); if (i) i.type = i.type === 'password' ? 'text' : 'password'; }
        else if (t.dataset.provSave) Hub.saveProvider(t.dataset.provSave);
        else if (t.dataset.provTest) Hub.testProvider(t.dataset.provTest);
        else if (t.dataset.provClear) Hub.clearProvider(t.dataset.provClear);
    });

    document.addEventListener('keydown', (e) => {
        if (e.key !== 'Escape') return;
        document.querySelectorAll('.hub-modal:not(.hub-dialog):not([hidden])').forEach((m) => { m.hidden = true; });
        document.querySelectorAll('.hub-menu.open').forEach((m) => { m.classList.remove('open'); });
        if ($('d-audit')) Hub.closeDrawer();
        if (document.getElementById('d-modellog')) Hub.closeModelLog();
    });

    if (STANDALONE) {
        // Legacy deep links (/admin/accounts#api-keys) & default /admin/accounts -> users tab
        const legacy = { 'api-keys': 'keys', accounts: 'users' };
        const start = location.hash.slice(1);
        const defaultTab = location.pathname.replace(/\/+$/, '').endsWith('/admin/accounts') ? 'users' : 'overview';
        Hub.showTab(legacy[start] || start || defaultTab);
    }
})();
