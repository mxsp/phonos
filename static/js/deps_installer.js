/* Dependencies widget: what Phonos needs on this machine, one-click install, and relaunch.
 *
 * Shared by the first-run setup wizard and Server Settings → Dependencies:
 *     PhonosDeps.mount(document.getElementById('deps-root'), { csrf: '…', compact: false });
 *
 * Talks to /api/admin/dependencies (see phonos_app/routes/api_dependencies.py). A sudo password,
 * when needed, is sent once with the fix request and never stored in the page.
 */
(function () {
    'use strict';
    if (window.PhonosDeps) return;

    const T = (key, fallback, vars) => {
        let s = fallback;
        try {
            const v = window.i18n && window.i18n.t ? window.i18n.t(key, vars) : key;
            if (v && v !== key) s = v;
        } catch (e) { /* keep fallback */ }
        if (vars) Object.keys(vars).forEach((k) => { s = s.replace('{' + k + '}', vars[k]); });
        return s;
    };
    const esc = (s) => String(s == null ? '' : s).replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

    function csrfFrom(opts) {
        return opts.csrf || window.HUB_CSRF || ((document.querySelector('.hub-embed') || {}).dataset || {}).csrf
            || (window.PHONOS_CONFIG || {}).csrfToken || '';
    }

    async function api(opts, url, init) {
        init = init || {};
        const res = await fetch(url, Object.assign({}, init, {
            credentials: 'same-origin',
            headers: Object.assign({ 'Content-Type': 'application/json', 'X-CSRF-Token': csrfFrom(opts) }, init.headers || {}),
        }));
        let data = {};
        try { data = await res.json(); } catch (e) { /* non-JSON */ }
        if (!res.ok || data.status === 'error') throw new Error(data.message || ('HTTP ' + res.status));
        return data;
    }

    const STATE_LABEL = {
        ok: () => T('deps.state.ok', 'Ready'),
        missing: () => T('deps.state.missing', 'Missing'),
        optional: () => T('deps.state.optional', 'Not installed'),
    };

    function rowState(i) { return i.ok ? 'ok' : (i.required ? 'missing' : 'optional'); }

    function render(root, opts, plan) {
        const priv = plan.privilege || {};
        const missingRequired = plan.items.filter((i) => !i.ok && i.required);
        const fixable = plan.fixable || [];
        const items = opts.compact ? plan.items.filter((i) => !i.name.startsWith('Python package') || !i.ok) : plan.items;
        const access = priv.root ? T('deps.access.root', 'running as root')
            : priv.sudo_nopass ? T('deps.access.sudoNopass', 'passwordless sudo')
                : priv.sudo ? T('deps.access.sudo', 'sudo (password needed)')
                    : T('deps.access.none', 'no root access');
        const summary = missingRequired.length
            ? `<span class="deps-badge missing">${esc(T('deps.summary.missing', '{n} required missing', { n: missingRequired.length }))}</span>`
            : `<span class="deps-badge ok">${esc(T('deps.summary.ok', 'All required pieces in place'))}</span>`;

        root.innerHTML = `
            <div class="deps-meta">
                ${summary}
                <span class="deps-meta-item">${esc(T('deps.meta.pm', 'Package manager'))}: <b>${esc(priv.package_manager || '—')}</b></span>
                <span class="deps-meta-item">${esc(T('deps.meta.access', 'Root'))}: <b>${esc(access)}</b></span>
                ${priv.frozen ? `<span class="deps-meta-item">${esc(T('deps.meta.bundled', 'Python bundled (standalone binary)'))}</span>` : ''}
            </div>
            <div class="deps-list" role="list">
                ${items.map((i) => `
                    <div class="deps-row ${rowState(i)}" role="listitem">
                        <span class="deps-dot" aria-hidden="true"></span>
                        <div class="deps-row-main">
                            <div class="deps-row-name">${esc(i.name)}${i.required ? '' : ` <small>${esc(T('deps.optional', 'optional'))}</small>`}</div>
                            <div class="deps-row-detail">${esc(i.detail)}</div>
                            ${!i.ok && i.fix_how ? `<div class="deps-row-how">${esc(i.auto_fix ? T('deps.willDo', 'Phonos will: ') : '')}${esc(i.fix_how)}</div>` : ''}
                        </div>
                        <span class="deps-row-state">${esc(STATE_LABEL[rowState(i)]())}</span>
                    </div>`).join('')}
            </div>
            <div class="deps-actions">
                ${priv.needs_password && plan.password_allowed !== false ? `
                    <label class="deps-pw">
                        <span>${esc(T('deps.sudoPw', 'sudo password'))}</span>
                        <input type="password" class="form-input" data-deps="pw" autocomplete="current-password"
                               placeholder="${esc(T('deps.sudoPwHint', 'only used for this install, never stored'))}">
                    </label>` : ''}
                <button type="button" class="btn btn-primary" data-deps="fix" ${fixable.length ? '' : 'disabled'}>
                    ${esc(fixable.length ? T('deps.fixAll', 'Install missing & relaunch') : T('deps.nothing', 'Nothing to install'))}
                </button>
                <button type="button" class="btn btn-secondary" data-deps="relaunch">${esc(T('deps.relaunch', 'Relaunch services'))}</button>
                <button type="button" class="btn btn-ghost" data-deps="refresh">${esc(T('common.refresh', 'Refresh'))}</button>
                ${opts.compact ? '' : `
                    <label class="deps-auto"><input type="checkbox" data-deps="auto" ${plan.auto_on_launch ? 'checked' : ''}>
                        <span>${esc(T('deps.auto', 'Install and relaunch missing dependencies automatically when Phonos starts'))}</span></label>`}
            </div>
            <div class="deps-job" data-deps="job" hidden>
                <div class="deps-job-head"><span class="deps-job-step" data-deps="step"></span><span class="deps-job-time" data-deps="time"></span></div>
                <pre class="deps-log" data-deps="log" aria-live="polite"></pre>
            </div>`;

        const q = (k) => root.querySelector(`[data-deps="${k}"]`);
        q('refresh').addEventListener('click', () => load(root, opts));
        q('fix').addEventListener('click', () => fix(root, opts, 'missing'));
        q('relaunch').addEventListener('click', () => fix(root, opts, ['relaunch']));
        const auto = q('auto');
        if (auto) {
            auto.addEventListener('change', async () => {
                try {
                    await api(opts, '/api/admin/dependencies/settings', { method: 'PUT', body: JSON.stringify({ auto_on_launch: auto.checked }) });
                } catch (e) { auto.checked = !auto.checked; notify(e.message, true); }
            });
        }
        if (plan.active_job) follow(root, opts, plan.active_job);
    }

    function notify(msg, isError) {
        if (window.Toast && (isError ? window.Toast.error : window.Toast.success)) {
            (isError ? window.Toast.error : window.Toast.success).call(window.Toast, msg);
            return;
        }
        const hubToast = document.getElementById('toast');
        if (hubToast) {
            hubToast.textContent = msg;
            hubToast.classList.toggle('error', !!isError);
            hubToast.style.display = 'block';
            clearTimeout(notify._t);
            notify._t = setTimeout(() => { hubToast.style.display = 'none'; }, isError ? 6000 : 3500);
            return;
        }
        if (isError) {
            console.error(msg); // eslint-disable-line no-console
        }
    }

    async function load(root, opts) {
        if (!root.innerHTML.trim()) root.innerHTML = `<div class="deps-empty">${esc(T('common.loading', 'Loading...'))}</div>`;
        try {
            const plan = await api(opts, '/api/admin/dependencies');
            render(root, opts, plan);
            if (opts.onPlan) opts.onPlan(plan);
        } catch (e) {
            root.innerHTML = `<div class="deps-empty error">${esc(T('deps.loadFail', 'Could not check dependencies: '))}${esc(e.message)}</div>`;
        }
    }

    async function fix(root, opts, items) {
        const pw = root.querySelector('[data-deps="pw"]');
        const body = { items: items, restart: !!opts.restartAfter };
        if (pw && pw.value) body.password = pw.value;
        const actionButtons = Array.from(root.querySelectorAll('.deps-actions button'));
        const prevDisabled = actionButtons.map((b) => b.disabled);
        actionButtons.forEach((b) => { b.disabled = true; });
        try {
            const r = await api(opts, '/api/admin/dependencies/fix', { method: 'POST', body: JSON.stringify(body) });
            if (pw) pw.value = '';
            follow(root, opts, r.job_id);
        } catch (e) {
            notify(e.message, true);
            actionButtons.forEach((b, idx) => { b.disabled = prevDisabled[idx]; });
        }
    }

    function follow(root, opts, jobId) {
        const box = root.querySelector('[data-deps="job"]');
        const logEl = root.querySelector('[data-deps="log"]');
        const stepEl = root.querySelector('[data-deps="step"]');
        const timeEl = root.querySelector('[data-deps="time"]');
        if (!box) return;
        box.hidden = false;
        box.className = 'deps-job running';
        root.querySelectorAll('.deps-actions button').forEach((b) => { b.disabled = true; });
        let shown = 0;
        let errors = 0;
        const t0 = Date.now();
        const tick = async () => {
            if (!root.isConnected) return;
            let job;
            try {
                job = (await api(opts, '/api/admin/dependencies/jobs/' + encodeURIComponent(jobId))).job;
                errors = 0;
            } catch (e) {
                // The server restarts after a successful install with restart=true: wait for it to come back,
                // then show the fresh state (the job itself is gone after a restart).
                errors += 1;
                stepEl.textContent = T('deps.waitRestart', 'Waiting for Phonos to come back…');
                if (errors > 45) { load(root, opts); return; }
                if (errors > 3 && /not found/i.test(e.message)) { load(root, opts); return; }
                setTimeout(tick, 2000);
                return;
            }
            const start = job.log_start || 0;
            const lines = job.log || [];
            const fresh = lines.slice(Math.max(0, shown - start));
            if (fresh.length) {
                const atBottom = logEl.scrollTop + logEl.clientHeight >= logEl.scrollHeight - 8;
                logEl.textContent += fresh.join('\n') + '\n';
                if (atBottom) logEl.scrollTop = logEl.scrollHeight;
            }
            shown = start + lines.length;
            stepEl.textContent = job.step || '';
            timeEl.textContent = Math.round((Date.now() - t0) / 1000) + 's';
            if (job.state === 'done' || job.state === 'failed') {
                box.className = 'deps-job ' + job.state;
                notify(job.state === 'done' ? T('deps.done', 'Dependencies installed and services relaunched.')
                    : T('deps.failed', 'Install finished with problems: see the log.'), job.state !== 'done');
                if (opts.onDone) opts.onDone(job);
                setTimeout(() => load(root, opts).then(() => {
                    const again = root.querySelector('[data-deps="job"]');
                    const againLog = root.querySelector('[data-deps="log"]');
                    if (again && againLog) {
                        again.hidden = false;
                        again.className = 'deps-job ' + job.state;
                        againLog.textContent = logEl.textContent;
                        root.querySelector('[data-deps="step"]').textContent = job.step || '';
                    }
                }), job.restart ? 4000 : 300);
                return;
            }
            setTimeout(tick, 1200);
        };
        tick();
    }

    window.PhonosDeps = {
        mount(root, opts) {
            if (!root) return;
            load(root, opts || {});
        },
    };
})();
