/* Model Library → FyreFly Cloud: the console of a Phonos that is connected to a FyreFly Cloud relay.
 * Plugs into the hub: Object.assign(Hub, window.HubFyreflyCloud(util)).
 *
 * Shows only what the stored API key may see: is the key valid, the account budget, this month's cost per day and per
 * model, the relay's models with the state of their GPU, and the latest requests. Everything comes from ONE call,
 * GET /api/admin/fyrefly-cloud/connection/console (the relay is asked server side; the key never reaches the browser).
 * The connection form, per-user limits, backends and autostart stay in the card below (admin_models.js).
 */
window.HubFyreflyCloud = function (util) {
    'use strict';
    // The hub plugs its modules in once per mounted panel; one console instance is enough (state, timers, listeners).
    if (window.PhonosLibraryAreas && window.PhonosLibraryAreas.cloud) return {};
    const { api, esc, toast, T, $ } = util;
    const ROOT = '/api/admin/fyrefly-cloud/connection';
    const st = { data: null, health: null, month: '', open: false, timer: null, error: '', loading: false, prices: {}, busy: new Set() };

    const money = (v, d = 2) => '$' + Number(v || 0).toFixed(d);
    const hours = (s) => (Number(s || 0) / 3600).toFixed(2) + ' h';
    const thisMonth = () => new Date().toISOString().slice(0, 7);
    const when = (t) => {
        const n = Number(t);
        const d = Number.isFinite(n) && n > 1e9 ? new Date(n * 1000) : new Date(t);
        return isNaN(d) ? '–' : d.toLocaleString([], { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' });
    };
    const dur = (s) => {
        const n = Math.round(Number(s || 0));
        return n >= 3600 ? (n / 3600).toFixed(1) + ' h' : (n >= 60 ? Math.round(n / 60) + ' min' : n + ' s');
    };
    const pct = (a, b) => (Number(b) > 0 ? Math.min(100, Math.round((Number(a || 0) / Number(b)) * 100)) : null);

    const STATE = {
        valid: { cls: 'ok', text: () => T('hub.fc.valid', 'Connected, key valid') },
        invalid: { cls: 'error', text: () => T('hub.fc.invalid', 'The relay refused this key') },
        unreachable: { cls: 'warn', text: () => T('hub.fc.unreachable', 'Relay not reachable') },
        disconnected: { cls: '', text: () => T('hub.fc.disconnected', 'Not connected') },
    };

    /* ---------------- pieces ---------------- */
    function headHtml(h) {
        const s = STATE[h.state] || STATE.disconnected;
        const acc = h.account || {};
        const meta = [];
        if (h.url) meta.push(`<span class="hub-mono">${esc(h.url.replace(/^https?:\/\//, ''))}</span>`);
        if (h.key_hint) meta.push(`<span class="hub-mono">${esc(h.key_hint)}</span>`);
        if (acc.name) meta.push(esc(acc.name));
        if (h.latency_ms != null) meta.push(esc(T('hub.fc.latency', '{ms} ms', { ms: h.latency_ms })));
        let note = '';
        if (h.state === 'invalid') note = T('hub.fc.invalidHelp', 'Revoked, expired or not allowed from this network. Enter a new key below.');
        else if (h.state === 'unreachable') note = T('hub.fc.unreachableHelp', 'Check that the relay is running and that this address is right (below). Jobs on FyreFly Cloud wait for it.');
        else if (h.state === 'disconnected') note = T('hub.fc.disconnectedHelp', 'Enter your FyreFly Cloud API key below. The console appears as soon as the relay accepts it.');
        return `<div class="fc-head fc-${esc(s.cls || 'off')}">
            <span class="hub-dot ${esc(s.cls)}" aria-hidden="true"></span>
            <div class="fc-head-text">
                <strong>FyreFly Cloud</strong> <span class="fc-state">${esc(s.text())}</span>
                ${meta.length ? `<div class="fc-meta">${meta.join(' · ')}</div>` : ''}
                ${h.message && h.state !== 'valid' && h.state !== 'disconnected' ? `<div class="fc-msg">${esc(h.message)}</div>` : ''}
                ${note ? `<div class="hub-muted">${esc(note)}</div>` : ''}
            </div>
            <div class="fc-head-actions">
                ${h.state === 'valid' ? `<label class="fc-month"><span class="hub-muted">${esc(T('hub.fc.month', 'Month'))}</span>
                    <input type="month" class="form-input" id="fc-month" value="${esc(st.month)}" max="${esc(thisMonth())}"></label>` : ''}
                ${h.state !== 'disconnected' ? `<button type="button" class="btn btn-secondary btn-sm" data-fc="recheck">${esc(T('hub.fc.recheck', 'Check again'))}</button>` : ''}
                ${h.state === 'valid' && h.url ? `<a class="btn btn-secondary btn-sm" href="${esc(h.url)}/fyrefly-cloud/console" target="_blank" rel="noopener" title="${esc(T('hub.fc.operatorHelp', 'The relay operator console (accounts, keys, pool). Needs a relay admin sign-in on the local network.'))}">${esc(T('hub.fc.operator', 'Relay operator console'))} ↗</a>` : ''}
            </div>
        </div>`;
    }

    function tile(label, value, sub, state, bar) {
        return `<div class="hub-tile ${esc(state || '')}"><span class="hub-tile-label">${esc(label)}</span>
            <span class="hub-tile-value">${esc(value)}</span><span class="hub-tile-sub">${esc(sub || '')}</span>
            ${bar != null ? `<div class="hub-bar"><i style="width:${bar}%"></i></div>` : ''}</div>`;
    }

    function kpiHtml(d) {
        const h = d.health, acc = h.account || {}, tot = ((d.days || {}).total) || {};
        const budget = Number(acc.monthly_budget_usd || 0), spent = Number(acc.month_spent_usd || 0);
        const p = pct(spent, budget);
        const tiles = [
            tile(T('hub.fc.budget', 'Budget this month'), budget ? `${money(spent)} / ${money(budget)}` : money(spent),
                budget ? T('hub.fc.budgetSub', '{p} % of the account budget used', { p }) : T('hub.fc.noBudget', 'no monthly budget set'),
                p != null && p >= 100 ? 'error' : (p != null && p >= 80 ? 'warn' : 'ok'), p),
            tile(T('hub.fc.cost', 'Charged for this month'), money(tot.cost_usd), T('hub.fc.costSub', '{n} requests', { n: tot.requests || 0 }), tot.cost_usd ? 'ok' : ''),
            tile(T('hub.fc.gpu', 'GPU time'), hours(tot.gpu_seconds), T('hub.fc.gpuSub', 'billed per GPU second'), ''),
            tile(T('hub.fc.pool', 'GPU pool'), h.pool ? T('hub.fc.on', 'on') : T('hub.fc.off', 'off'),
                h.pool ? T('hub.fc.poolSub', 'up to {price}/h, idle stop {idle} min', { price: money(h.max_price_per_hour), idle: h.idle_minutes || '–' })
                    : T('hub.fc.poolOff', 'the relay is not renting GPUs'), h.pool ? 'ok' : 'warn'),
        ];
        return `<div class="hub-tiles fc-tiles">${tiles.join('')}</div>`;
    }

    function chartHtml(d) {
        const groups = (((d.days || {}).groups) || []);
        const byDay = Object.fromEntries(groups.map((g) => [g.day, g]));
        const [y, m] = st.month.split('-').map(Number);
        const last = (st.month === thisMonth()) ? new Date().getDate() : new Date(y, m, 0).getDate();
        const days = [];
        for (let i = 1; i <= last; i++) { const key = `${st.month}-${String(i).padStart(2, '0')}`; days.push({ key, i, v: Number((byDay[key] || {}).cost_usd || 0) }); }
        const any = days.some((x) => x.v > 0);
        if (!any) return `<div class="card"><div class="card-header"><h2 class="card-title">${esc(T('hub.fc.perDay', 'Cost per day'))}</h2></div><div class="card-body"><p class="hub-muted">${esc(T('hub.fc.noCost', 'Nothing charged in this month yet.'))}</p>${d.errors && d.errors.days ? `<p class="ml-bad">${esc(d.errors.days)}</p>` : ''}</div></div>`;
        const max = Math.max(0.01, ...days.map((x) => x.v));
        const W = 720, H = 150, padL = 44, padB = 18, bw = (W - padL) / Math.max(days.length, 1);
        const bars = days.map((x, k) => {
            const h = Math.round((x.v / max) * (H - padB - 8));
            return `<rect class="fc-bar" x="${(padL + k * bw + 1).toFixed(1)}" y="${H - padB - h}" width="${Math.max(bw - 2, 1).toFixed(1)}" height="${h}" rx="1"><title>${esc(x.key)}: ${money(x.v, 4)}</title></rect>`;
        }).join('');
        const ticks = days.filter((x) => x.i === 1 || x.i % 5 === 0 || x.i === days.length)
            .map((x) => `<text x="${(padL + (x.i - 0.5) * bw).toFixed(1)}" y="${H - 4}" text-anchor="middle">${x.i}</text>`).join('');
        return `<div class="card"><div class="card-header"><h2 class="card-title">${esc(T('hub.fc.perDay', 'Cost per day'))}</h2></div>
            <div class="card-body">${days.length ? `<svg class="fc-chart" viewBox="0 0 ${W} ${H}" role="img" aria-label="${esc(T('hub.fc.perDay', 'Cost per day'))}">
                <line class="fc-grid" x1="${padL}" x2="${W}" y1="${H - padB}" y2="${H - padB}"/>
                <line class="fc-grid" x1="${padL}" x2="${W}" y1="${H - padB - (H - padB - 8)}" y2="${H - padB - (H - padB - 8)}"/>
                <text x="${padL - 6}" y="${H - padB}" text-anchor="end">$0</text><text x="${padL - 6}" y="14" text-anchor="end">${esc(money(max, max < 1 ? 3 : 2))}</text>
                ${bars}${ticks}</svg>` : `<p class="hub-muted">${esc(T('hub.fc.noDays', 'No days yet.'))}</p>`}
            ${d.errors && d.errors.days ? `<p class="ml-bad">${esc(d.errors.days)}</p>` : ''}</div></div>`;
    }

    function modelsHtml(d) {
        const rows = ((d.models || {}).models) || [];
        const gpuPill = (s) => {
            const map = { ready: ['ok', T('hub.fc.ready', 'GPU running')], starting: ['warn', T('hub.fc.starting', 'GPU starting')], cold: ['', T('hub.fc.cold', 'no GPU (starts on a job)')] };
            const [cls, label] = map[s] || ['', s || '–'];
            return `<span class="fc-pill ${cls}"><span class="hub-dot ${cls}"></span>${esc(label)}</span>`;
        };
        const body = rows.map((m) => {
            const pr = st.prices[m.id];
            const price = pr ? (pr.error ? `<span class="ml-bad">${esc(pr.error)}</span>`
                : `${pr.price_per_hour != null ? money(pr.price_per_hour, 2) + '/h' : '–'} <small class="hub-muted">${esc([pr.gpu, pr.region].filter(Boolean).join(' · '))}${pr.cold_start_s ? ' · ~' + esc(dur(pr.cold_start_s)) + ' ' + esc(T('hub.fc.coldStart', 'start-up')) : ''}</small>`)
                : `<button type="button" class="btn btn-secondary btn-sm" data-fc-price="${esc(m.id)}">${esc(T('hub.fc.showPrice', 'Show price'))}</button>`;
            const start = m.deployed && m.state !== 'ready' && m.state !== 'starting'
                ? `<button type="button" class="btn btn-secondary btn-sm" data-fc-start="${esc(m.id)}"${st.busy.has('start:' + m.id) ? ' disabled' : ''}>${esc(T('hub.fc.startNow', 'Start GPU now'))}</button>` : '';
            return `<tr><td>${esc(m.name || m.id)}${m.deployed ? ` <span class="fc-tag">${esc(T('hub.fc.usedHere', 'used here'))}</span>` : ''}</td>
                <td>${gpuPill(m.state)}</td><td>${m.min_vram_gb ? esc(m.min_vram_gb) + ' GB' : '–'}</td><td>${price}</td><td>${start}</td></tr>`;
        }).join('');
        return `<div class="card"><div class="card-header"><h2 class="card-title">${esc(T('hub.fc.models', 'Models and GPUs'))}</h2></div><div class="card-body">
            ${d.errors && d.errors.models ? `<p class="ml-bad">${esc(d.errors.models)}</p>` : ''}
            ${rows.length ? `<div class="fc-scroll"><table class="ml-ffc-table fc-table"><tr><th>${esc(T('hub.ffc.model', 'Model'))}</th><th>${esc(T('hub.fc.gpuState', 'GPU'))}</th><th>VRAM</th><th>${esc(T('hub.fc.price', 'Price'))}</th><th></th></tr>${body}</table></div>
                <p class="hub-muted">${esc(T('hub.fc.modelsHelp', 'A GPU is rented when a job needs one and deleted after the idle time. Models marked "used here" are the ones this server sends to FyreFly Cloud (set under Backends below).'))}</p>`
                : (d.errors && d.errors.models ? '' : `<p class="hub-muted">${esc(T('hub.ffc.bNone', 'FyreFly Cloud offers no models right now.'))}</p>`)}
        </div></div>`;
    }

    function byModelHtml(d) {
        const g = (((d.by_model || {}).groups) || []).slice().sort((a, b) => b.cost_usd - a.cost_usd);
        if (!g.length) return '';
        return `<div class="card"><div class="card-header"><h2 class="card-title">${esc(T('hub.fc.byModel', 'Cost by model'))}</h2></div><div class="card-body">
            <table class="ml-ffc-table fc-table"><tr><th>${esc(T('hub.ffc.model', 'Model'))}</th><th>${esc(T('hub.ffc.calls', 'Calls'))}</th><th>${esc(T('hub.fc.gpu', 'GPU time'))}</th><th>${esc(T('hub.ffc.cost', 'Cost'))}</th></tr>
            ${g.map((x) => `<tr><td>${esc(x.model || '–')}</td><td>${x.requests}</td><td>${hours(x.gpu_seconds)}</td><td>${money(x.cost_usd, 4)}</td></tr>`).join('')}</table></div></div>`;
    }

    function requestsHtml(d) {
        const rows = ((d.requests || {}).requests) || [];
        return `<div class="card"><div class="card-header"><h2 class="card-title">${esc(T('hub.fc.requests', 'Latest requests'))}</h2></div><div class="card-body">
            ${d.errors && d.errors.requests ? `<p class="ml-bad">${esc(d.errors.requests)}</p>` : ''}
            ${rows.length ? `<div class="fc-scroll"><table class="ml-ffc-table fc-table"><tr><th>${esc(T('hub.fc.when', 'When'))}</th><th>${esc(T('hub.ffc.model', 'Model'))}</th><th>${esc(T('hub.fc.kind', 'Kind'))}</th><th>${esc(T('hub.fc.duration', 'GPU time'))}</th><th>${esc(T('hub.ffc.cost', 'Cost'))}</th><th>${esc(T('hub.fc.status', 'Status'))}</th></tr>
                ${rows.map((r) => `<tr><td>${esc(when(r.started || r.ended))}</td><td>${esc(r.model || '–')}</td><td>${esc(r.kind || '')}</td><td>${r.gpu_seconds != null ? esc(dur(r.gpu_seconds)) : '–'}</td><td>${money(r.cost_usd, 4)}</td><td>${esc(r.status || '')}</td></tr>`).join('')}</table></div>`
                : `<p class="hub-muted">${esc(T('hub.fc.noRequests', 'No requests yet.'))}</p>`}
        </div></div>`;
    }

    /* The connection card's one-line status is written from the figures stored at connect time; a refused key or an
     * unreachable relay must not read "Connected". */
    function applyStatus() {
        const h = st.data && st.data.health;
        if (!h || (h.state !== 'invalid' && h.state !== 'unreachable')) return;
        const line = h.state === 'invalid'
            ? T('hub.fc.statusInvalid', 'The relay refused the stored key: {m}', { m: h.message })
            : T('hub.fc.statusUnreachable', 'The relay does not answer: {m}', { m: h.message });
        for (const p of ['ffc', 'kffc']) {
            if ($(p + '-status')) $(p + '-status').innerHTML = `<span class="hub-dot ${h.state === 'invalid' ? 'error' : 'warn'}"></span> ${esc(line)}`;
        }
    }

    /* ---------------- render / load ---------------- */
    function render() {
        const root = $('fc-root');
        if (!root) return;
        const d = st.data;
        if (!d) { root.innerHTML = `<div class="hub-empty">${esc(st.error || T('common.loading', 'Loading...'))}</div>`; return; }
        const keep = document.activeElement && document.activeElement.id === 'fc-month';
        root.innerHTML = headHtml(d.health) + (d.health.state === 'valid'
            ? kpiHtml(d) + chartHtml(d) + modelsHtml(d) + `<div class="hub-grid-2">${byModelHtml(d)}${requestsHtml(d)}</div>` : '');
        if (keep && $('fc-month')) $('fc-month').focus();
        syncPreset();
        applyStatus();
    }

    async function load(quiet) {
        if (!$('fc-root')) { st.open = false; clearTimeout(st.timer); return; }
        if (st.loading) return;
        st.loading = true;
        if (!st.month) st.month = thisMonth();
        try {
            st.data = await api(`${ROOT}/console?month=${encodeURIComponent(st.month)}`, { cache: 'no-store' });
            st.error = '';
        } catch (e) {
            st.error = e.message;
            if (!quiet) st.data = null;
        }
        st.loading = false;
        if (!$('fc-root')) { st.open = false; clearTimeout(st.timer); return; }
        render();
        const starting = st.data && ((st.data.models || {}).models || []).some((m) => m.state === 'starting');
        clearTimeout(st.timer);
        if (st.open) st.timer = setTimeout(() => load(true), starting ? 5000 : 20000);
    }

    /* ---------------- relay address presets (the connection form is in admin_models.js' card) ---------------- */
    function syncPreset() {
        const sel = $('ffc-preset'), url = $('ffc-url');
        if (!sel || !url) return;
        const h = (st.data && st.data.health) || st.health || {};
        const p = h.presets || {};
        if (!sel.dataset.filled && p.local) {
            sel.dataset.filled = '1';
            sel.innerHTML = `<option value="local">${esc(T('hub.fc.presetLocal', 'This network (local relay)'))} · ${esc((p.local || '').replace(/^https?:\/\//, ''))}</option>`
                + `<option value="foundation">${esc(T('hub.fc.presetFoundation', 'FyreFly Cloud'))} · ${esc((p.foundation || '').replace(/^https?:\/\//, ''))}</option>`
                + `<option value="">${esc(T('hub.fc.presetCustom', 'Other address…'))}</option>`;
        }
        const cur = (url.value || '').replace(/\/+$/, '');
        sel.value = cur === p.local ? 'local' : (cur === p.foundation ? 'foundation' : '');
    }

    function wirePreset() {
        const sel = $('ffc-preset'), url = $('ffc-url');
        if (!sel || !url || sel.dataset.wired) return;
        sel.dataset.wired = '1';
        sel.addEventListener('change', () => {
            const p = ((st.data && st.data.health) || st.health || {}).presets || {};
            if (sel.value && p[sel.value]) url.value = p[sel.value]; else { url.value = ''; url.focus(); }
        });
        url.addEventListener('input', syncPreset);
    }

    /* ---------------- events ---------------- */
    async function onClick(e) {
        const b = e.target.closest('button');
        if (!b) return;
        if (b.dataset.fc === 'recheck') { b.disabled = true; await load(); return; }
        if (b.dataset.fcPrice) {
            const id = b.dataset.fcPrice;
            b.disabled = true;
            try { st.prices[id] = await api(`${ROOT}/price/${encodeURIComponent(id)}`); } catch (err) { st.prices[id] = { error: err.message }; }
            render();
        } else if (b.dataset.fcStart) {
            const id = b.dataset.fcStart, key = 'start:' + id;
            st.busy.add(key);
            b.disabled = true;
            try {
                await api(`${ROOT}/start/${encodeURIComponent(id)}`, { method: 'POST', body: '{}' });
                toast(T('hub.fc.starting2', 'Starting a GPU for {m}. This takes a few minutes.', { m: id }));
            } catch (err) { toast(err.message, true); }
            st.busy.delete(key);
            await load(true);
        }
    }

    function wire() {
        const root = $('fc-root');
        if (!root || root.dataset.wired) return;
        root.dataset.wired = '1';
        root.addEventListener('click', onClick);
        root.addEventListener('change', (e) => {
            if (e.target.id === 'fc-month' && /^\d{4}-\d{2}$/.test(e.target.value)) { st.month = e.target.value; load(); }
        });
    }
    document.addEventListener('ffc:changed', () => { st.prices = {}; if (st.open) load(); });
    document.addEventListener('ffc:rendered', () => { syncPreset(); applyStatus(); });

    window.PhonosLibraryAreas = window.PhonosLibraryAreas || {};
    window.PhonosLibraryAreas.cloud = {
        open() {
            st.open = true;
            wire();
            wirePreset();
            render();
            load();
        },
        close() { st.open = false; clearTimeout(st.timer); },
        /* Overview tile: one short check (4 s) so an unreachable relay cannot hold up the other tiles. */
        async summary() {
            const h = await api(`${ROOT}/health?quick=1`, { cache: 'no-store' });
            st.health = h;
            const acc = h.account || {};
            const label = T('hub.library.tab.cloud', 'FyreFly Cloud');
            if (h.state === 'valid') {
                const budget = Number(acc.monthly_budget_usd || 0);
                return { label, value: budget ? `${money(acc.month_spent_usd)} / ${money(budget)}` : money(acc.month_spent_usd),
                    sub: T('hub.fc.tileValid', 'key valid · {ms} ms · GPU pool {pool}', { ms: h.latency_ms, pool: h.pool ? T('hub.fc.on', 'on') : T('hub.fc.off', 'off') }),
                    state: pct(acc.month_spent_usd, budget) >= 80 ? 'warn' : 'ok' };
            }
            if (h.state === 'invalid') return { label, value: T('hub.fc.tileInvalid', 'Key refused'), sub: h.message || '', state: 'error' };
            if (h.state === 'unreachable') return { label, value: T('hub.fc.tileUnreachable', 'Not reachable'), sub: h.url || '', state: 'warn' };
            return { label, value: T('hub.fc.tileOff', 'Not connected'), sub: T('hub.fc.tileOffSub', 'Enter an API key to rent cloud GPUs'), state: '' };
        },
    };
    return {};
};
