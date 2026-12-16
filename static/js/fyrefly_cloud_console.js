/* FyreFly Cloud console (roadmap task 57): costs, GPUs, accounts and keys, alerts, pool settings.
   Talks to /api/admin/fyrefly-cloud/* (admin login + local network only). */
(function () {
    'use strict';
    const A = '/api/admin/fyrefly-cloud';
    const $ = (id) => document.getElementById(id);
    const esc = (v) => String(v == null ? '' : v).replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
    const usd = (v, d = 2) => '$' + Number(v || 0).toFixed(d);
    const usdSmart = (v) => usd(v, Math.abs(Number(v || 0)) < 1 && Number(v) !== 0 ? 4 : 2);
    const pct = (a, b) => (b > 0 ? Math.round((100 * a) / b) : 0);
    const when = (t) => (t ? new Date(t * 1000).toLocaleString(undefined, { dateStyle: 'short', timeStyle: 'short' }) : '–');
    const dur = (s) => { s = Math.max(0, Math.round(s || 0)); const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60); return h ? `${h} h ${m} min` : m ? `${m} min ${s % 60} s` : `${s} s`; };
    const PHASES = { booting: 'Booting', waking: 'Waking', setting_up: 'Setting up', deploying: 'Loading model', serving: 'Serving requests', idle: 'Idle' };
    const st = { tab: 'costs', month: '', overview: null, costs: null, token: null, tokenFor: '' };

    async function api(path, opts = {}) {
        const res = await fetch(path, {
            credentials: 'same-origin', ...opts,
            headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': window.FFC_CSRF || '', ...(opts.headers || {}) },
        });
        let data = {};
        try { data = await res.json(); } catch (e) { /* not JSON */ }
        if (!res.ok || data.status === 'error') throw new Error(data.message || `HTTP ${res.status}`);
        return data;
    }
    const send = (path, method, body) => api(path, { method, body: JSON.stringify(body || {}) });

    function toast(msg, err) {
        const t = $('ffc-toast');
        t.textContent = msg;
        t.className = 'ffc-toast' + (err ? ' err' : '');
        t.hidden = false;
        clearTimeout(toast.t);
        toast.t = setTimeout(() => { t.hidden = true; }, err ? 7000 : 3500);
    }

    function meter(used, cap) {
        if (!cap) return '';
        const p = pct(used, cap);
        return `<div class="ffc-meter ${p >= 100 ? 'over' : p >= 80 ? 'warn' : ''}" role="img" aria-label="${p} % used"><span style="width:${Math.min(100, p)}%"></span></div>`;
    }
    const statusClass = (s) => (s === 'active' ? 'ok' : s === 'rotating' ? 'warn' : 'bad');

    /* ------------------------------------------------------------------ dialog helpers */
    function dialog(title, fieldsHtml, okLabel, danger) {
        const dlg = $('ffc-dialog');
        const form = $('ffc-dialog-form');
        form.innerHTML = `<h3>${esc(title)}</h3><div class="ffc-form">${fieldsHtml}</div>
            <div class="ffc-actions"><button value="ok" class="ffc-btn ${danger ? 'ffc-btn-danger' : 'ffc-btn-primary'}">${esc(okLabel || 'Save')}</button>
            <button value="cancel" class="ffc-btn" formnovalidate>Cancel</button></div>`;
        return new Promise((resolve) => {
            dlg.onclose = () => {
                if (dlg.returnValue !== 'ok') return resolve(null);
                const out = {};
                form.querySelectorAll('[name]').forEach((el) => {
                    if (el.type === 'checkbox') { if (el.checked) (out[el.name] = out[el.name] || []).push(el.value); else out[el.name] = out[el.name] || []; }
                    else out[el.name] = el.value;
                });
                resolve(out);
            };
            dlg.returnValue = '';
            dlg.showModal();
            const first = form.querySelector('input,select,textarea');
            if (first) first.focus();
        });
    }
    const confirmBox = (title, text, ok) => dialog(title, `<p class="ffc-wide">${esc(text)}</p>`, ok, true).then((r) => r !== null);

    /* ------------------------------------------------------------------ data */
    async function loadOverview() {
        st.overview = await api(A);
        const n = (st.overview.alerts || []).length;
        $('ffc-alert-count').hidden = !n;
        $('ffc-alert-count').textContent = n;
        const banner = [];
        if (st.overview.nebius_problem) banner.push(esc(st.overview.nebius_problem));
        if (!(st.overview.settings || {}).enabled) banner.push('The pool is <strong>off</strong>: no GPUs are rented for keys (turn it on under Pool settings).');
        $('ffc-banner').innerHTML = banner.length ? `<div class="ffc-banner">${banner.join('<br>')}</div>` : '';
    }
    async function loadCosts() { st.costs = await api(`${A}/costs?month=${encodeURIComponent(st.month)}`); }

    async function refresh() {
        const tab = st.tab;
        try {
            await loadOverview();
            if (st.tab !== tab) return;
            if (tab === 'costs' || tab === 'gpus') await loadCosts();
            if (tab === 'gpus') await loadMachines(false);
            if (tab === 'market') await loadMarket();
            if (st.tab !== tab) return;
            render();
        } catch (e) { toast(e.message, true); }
    }

    function render() {
        const fn = { costs: renderCosts, gpus: renderGpus, market: renderMarket, keys: renderKeys, alerts: renderAlerts, settings: renderSettings, api: renderApi }[st.tab];
        if (fn) fn(document.querySelector(`[data-panel="${st.tab}"]`));
    }

    /* ------------------------------------------------------------------ costs */
    function dailyChart(days) {
        if (!days.length) return '<p class="ffc-empty">No days yet.</p>';
        const W = 760, H = 200, P = { l: 44, r: 8, t: 10, b: 24 };
        const max = Math.max(0.01, ...days.map((d) => Math.max(d.cost_usd, d.billed_usd)));
        const step = (W - P.l - P.r) / days.length;
        const bw = Math.max(2, Math.min(14, step / 2 - 1));
        const y = (v) => H - P.b - (v / max) * (H - P.t - P.b);
        let g = '';
        for (let i = 0; i <= 3; i++) {
            const v = (max * i) / 3, yy = y(v);
            g += `<line class="grid" x1="${P.l}" x2="${W - P.r}" y1="${yy}" y2="${yy}"/><text x="${P.l - 6}" y="${yy + 4}" text-anchor="end">${v >= 10 ? v.toFixed(0) : v.toFixed(2)}</text>`;
        }
        days.forEach((d, i) => {
            const x = P.l + i * step + step / 2;
            g += `<rect class="bar-cost" x="${x - bw - 0.5}" y="${y(d.cost_usd)}" width="${bw}" height="${Math.max(0, H - P.b - y(d.cost_usd))}"><title>${esc(d.day)} · Nebius ${usd(d.cost_usd, 4)}</title></rect>`;
            g += `<rect class="bar-billed" x="${x + 0.5}" y="${y(d.billed_usd)}" width="${bw}" height="${Math.max(0, H - P.b - y(d.billed_usd))}"><title>${esc(d.day)} · billed ${usd(d.billed_usd, 4)}</title></rect>`;
            if (days.length <= 16 || i % Math.ceil(days.length / 10) === 0) g += `<text x="${x}" y="${H - 6}" text-anchor="middle">${esc(d.day.slice(8))}</text>`;
        });
        return `<svg class="ffc-chart" viewBox="0 0 ${W} ${H}" role="img" aria-label="Cost per day">${g}</svg>
            <div class="ffc-legend"><span><i style="background:var(--accent-cyan)"></i>Nebius cost</span><span><i style="background:var(--accent-primary-light)"></i>Billed to keys</span></div>`;
    }

    function phaseBar(ph) {
        const segs = Object.keys(PHASES).map((k) => ({ k, v: (ph || {})[k] || 0 })).filter((s) => s.v > 0);
        const total = segs.reduce((a, b) => a + b.v, 0);
        if (!total) return '<p class="ffc-empty">No GPU time this month.</p>';
        return `<div class="ffc-stack" role="img" aria-label="GPU time by phase">${segs.map((s) => `<span class="ph-${s.k}" style="width:${(100 * s.v) / total}%" title="${esc(PHASES[s.k])}: ${dur(s.v)}"></span>`).join('')}</div>
            <div class="ffc-legend">${segs.map((s) => `<span><i class="ph-${s.k}"></i>${esc(PHASES[s.k])} ${dur(s.v)} (${pct(s.v, total)} %)</span>`).join('')}</div>`;
    }

    function sumTable(rows, nameKey, nameLabel) {
        if (!rows.length) return '<p class="ffc-empty">Nothing booked yet.</p>';
        return `<div class="ffc-table-wrap"><table class="ffc-table"><thead><tr><th>${esc(nameLabel)}</th><th class="num">Requests</th><th class="num">GPU time in use</th><th class="num">GPU time in use ($)</th><th class="num">Start-up/idle GPU time ($)</th><th class="num">Billed (GPU time)</th></tr></thead><tbody>
            ${rows.map((r) => `<tr><td>${esc(r[nameKey] || r.name || '–')}</td><td class="num">${r.requests}</td><td class="num">${dur(r.gpu_seconds)}</td><td class="num">${usdSmart(r.cost_usd)}</td><td class="num">${usdSmart(r.overhead_usd)}</td><td class="num"><strong>${usdSmart(r.billed_usd)}</strong></td></tr>`).join('')}
        </tbody></table></div>`;
    }

    function renderCosts(el) {
        const c = st.costs;
        if (!c) { el.innerHTML = '<p class="ffc-empty">Loading…</p>'; return; }
        const t = c.totals, caps = c.caps || {};
        const ohPct = pct(t.overhead_usd, t.cost_usd);
        const rec = c.reconcile || {};
        el.innerHTML = `
        <div class="ffc-kpis">
            <div class="ffc-kpi"><div class="ffc-kpi-label">Nebius cost ${esc(c.month)}</div><div class="ffc-kpi-value">${usd(t.cost_usd)}</div>
                <div class="ffc-kpi-sub">${t.gpu_hours} GPU hours · ${t.requests} requests${t.storage_cost_usd ? ` · ${usdSmart(t.storage_cost_usd)} disk` : ''}${t.wakes ? ` · ${t.wakes} warm wake${t.wakes === 1 ? '' : 's'}` : ''}</div></div>
            <div class="ffc-kpi"><div class="ffc-kpi-label">Billed to keys</div><div class="ffc-kpi-value">${usd(t.billed_usd)}</div>
                <div class="ffc-kpi-sub">Margin ${usd(t.margin_usd)}</div></div>
            <div class="ffc-kpi"><div class="ffc-kpi-label">Overhead (no request on the GPU)</div><div class="ffc-kpi-value">${ohPct} %</div>
                <div class="ffc-kpi-sub">${usd(t.overhead_allocated_usd)} shared · ${usd(t.overhead_open_usd)} on running GPUs · ${usd(t.overhead_unallocated_usd)} carried by FyreFly</div></div>
            <div class="ffc-kpi"><div class="ffc-kpi-label">${c.current ? 'Forecast for the month' : 'Month total'}</div><div class="ffc-kpi-value">${usd(t.forecast_usd)}</div>
                <div class="ffc-kpi-sub">${t.monthly_cap_usd ? `Monthly cap ${usd(t.monthly_cap_usd)}` : 'No monthly cap'}</div>${meter(t.forecast_usd, t.monthly_cap_usd)}</div>
            <div class="ffc-kpi"><div class="ffc-kpi-label">Today</div><div class="ffc-kpi-value">${usd(caps.spend_today_usd)}</div>
                <div class="ffc-kpi-sub">Daily cap ${usd(caps.daily_cap_usd)}</div>${meter(caps.spend_today_usd, caps.daily_cap_usd)}</div>
        </div>
        ${caps.problem ? `<div class="ffc-banner">${esc(caps.problem)} No new GPUs are rented until it resets or the cap is raised.</div>` : ''}
        <div class="ffc-grid ffc-grid-2">
            <div class="ffc-card"><div class="ffc-card-head"><h2>Per day</h2><span class="ffc-muted">UTC</span></div>${dailyChart(c.daily || [])}</div>
            <div class="ffc-card"><div class="ffc-card-head"><h2>Where GPU time went</h2><span class="ffc-muted">all GPUs this month</span></div>${phaseBar(c.phases_s)}
                <p class="ffc-muted" style="margin-top:10px">Booting, setting up, loading and idle are overhead. Fewer cold starts (longer idle window, fewer GPU types) lower it; a shorter idle window cuts idle time.</p></div>
        </div>
        <div class="ffc-grid ffc-grid-2" style="margin-top:14px">
            <div class="ffc-card"><h2>By account</h2>${sumTable(c.by_account || [], 'name', 'Account')}</div>
            <div class="ffc-card"><h2>By key</h2>${sumTable(c.by_key || [], 'name', 'Key')}</div>
            <div class="ffc-card"><h2>By model</h2>${sumTable(c.by_model || [], 'model', 'Model')}</div>
            <div class="ffc-card"><h2>By GPU and region</h2>${(c.by_gpu || []).length ? `<div class="ffc-table-wrap"><table class="ffc-table"><thead><tr><th>GPU · region</th><th class="num">GPUs rented</th><th class="num">Hours</th><th class="num">Cost</th></tr></thead><tbody>
                ${c.by_gpu.map((g) => `<tr><td>${esc(g.gpu_region)}</td><td class="num">${g.vms}</td><td class="num">${g.hours}</td><td class="num">${usdSmart(g.cost_usd)}</td></tr>`).join('')}</tbody></table></div>` : '<p class="ffc-empty">No GPU rented this month.</p>'}</div>
        </div>
        <div class="ffc-card" style="margin-top:14px"><div class="ffc-card-head"><h2>Rented GPUs</h2><span class="ffc-muted">${(c.sessions || []).length} this month</span></div>${sessionsTable(c.sessions || [])}</div>
        <div class="ffc-card" style="margin-top:14px"><h2>Check against the Nebius bill</h2>
            <form class="ffc-form" id="ffc-reconcile">
                <label>Nebius billed for ${esc(c.month)} (USD)<input class="ffc-input" name="billed" type="number" min="0" step="0.01" value="${rec.nebius_billed_usd != null ? esc(rec.nebius_billed_usd) : ''}"></label>
                <label class="ffc-wide">Note<input class="ffc-input" name="note" maxlength="300" value="${esc(rec.note || '')}"></label>
                <div><button class="ffc-btn ffc-btn-primary">Save</button></div>
            </form>
            ${rec.delta_usd != null ? `<p style="margin-top:10px">Our estimate ${usd(t.cost_usd)} · Nebius ${usd(rec.nebius_billed_usd)} · difference <strong>${usd(rec.delta_usd)}</strong> (${pct(Math.abs(rec.delta_usd), rec.nebius_billed_usd || 1)} %)</p>` : '<p class="ffc-muted" style="margin-top:8px">Enter the amount from the Nebius billing page once the month is closed; the difference shows how close the estimate is.</p>'}
        </div>`;
        $('ffc-reconcile').addEventListener('submit', async (e) => {
            e.preventDefault();
            const f = e.target;
            try {
                await send(`${A}/reconcile`, 'PUT', { month: st.month, nebius_billed_usd: f.billed.value === '' ? null : Number(f.billed.value), note: f.note.value });
                toast('Saved.');
                refresh();
            } catch (err) { toast(err.message, true); }
        });
    }

    function sessionsTable(rows) {
        if (!rows.length) return '<p class="ffc-empty">No GPU rented in this month.</p>';
        return `<div class="ffc-table-wrap"><table class="ffc-table"><thead><tr><th>Rented</th><th>GPU</th><th>Region</th><th class="num">$/h</th><th>Models</th><th class="num">Ran</th><th class="num">Cold start</th><th>GPU time</th><th class="num">Cost</th><th class="num">Overhead shared</th><th>Ended</th></tr></thead><tbody>
        ${rows.map((s) => {
            const keys = Object.keys(PHASES).filter((k) => (s.phases || {})[k]);
            const tot = keys.reduce((a, k) => a + (s.phases[k] || 0), 0);
            const bar = tot ? `<div class="ffc-stack" style="min-width:110px">${keys.map((k) => `<span class="ph-${k}" style="width:${(100 * s.phases[k]) / tot}%" title="${esc(PHASES[k])} ${dur(s.phases[k])}"></span>`).join('')}</div>` : '–';
            return `<tr><td>${when(s.created)}</td><td>${esc(s.gpu || '')}</td><td>${esc(s.region || '')}</td><td class="num">${Number(s.price_per_hour || 0).toFixed(2)}</td><td>${(s.models || []).map((m) => `<span class="ffc-chip">${esc(m)}</span>`).join('')}</td>
                <td class="num">${dur(s.duration_s)}</td><td class="num">${s.cold_start_s != null ? dur(s.cold_start_s) : '–'}</td><td>${bar}</td><td class="num">${usdSmart(s.cost_usd)}</td>
                <td class="num">${s.allocated != null ? usdSmart(s.allocated) : '<span class="ffc-muted">open</span>'}</td><td>${s.ended ? `${when(s.ended)}<br><span class="ffc-muted">${esc(s.end_reason || '')}</span>` : '<span class="ffc-st ok">running</span>'}</td></tr>`;
        }).join('')}</tbody></table></div>`;
    }

    /* ------------------------------------------------------------------ machines */
    async function loadMachines(fresh) {
        const [m, t] = await Promise.all([api(`${A}/machines${fresh ? '?fresh=1' : ''}`), api(`${A}/ttfr?days=30`)]);
        st.machines = m; st.ttfr = t;
    }

    function ttfrTable(t) {
        const rows = (t || {}).models || [];
        if (!rows.length) return '<p class="ffc-empty">No cold starts recorded yet. Each rented GPU adds one.</p>';
        const c = (v) => (v == null ? '–' : dur(v));
        return `<div class="ffc-table-wrap"><table class="ffc-table"><thead><tr><th>Model</th><th class="num">Cold starts</th><th class="num">Boot</th><th class="num">Set up</th><th class="num">Load model</th><th class="num">GPU ready</th><th class="num">First answer</th></tr></thead><tbody>
            ${rows.map((r) => `<tr><td>${esc(r.model)}</td><td class="num">${r.cold_starts}</td><td class="num">${c(r.booting_s)}</td><td class="num">${c(r.setting_up_s)}</td><td class="num">${c(r.deploying_s)}</td><td class="num"><strong>${c(r.ready_s)}</strong></td><td class="num">${c(r.first_response_s)}</td></tr>`).join('')}
        </tbody></table></div><p class="ffc-muted">Medians over the last ${t.days} days, measured from renting the GPU. Boot = VM start at Nebius, set up = SSH + Docker + worker, load model = image build or pull + weights.</p>`;
    }

    function renderGpus(el) {
        const o = st.overview || {}, vms = o.vms || [], s = o.settings || {};
        const m = st.machines || {}, now = Date.now() / 1000;
        const neb = m.nebius || [];
        const idleMode = s.idle_action === 'delete' ? 'delete' : 'hibernate ($0 GPU)';
        const sp = o.smart_parking || {};
        const spLine = sp.enabled ? `<p class="ffc-muted" style="margin:6px 0 0">Smart parking: <strong>${esc(sp.window_label || 'Active')}</strong> · Parked disk ${usdSmart(sp.mtd_usd)} MTD (proj. ${usd(sp.projected_month_usd)}/mo${sp.budget_usd ? ` / ${usd(sp.budget_usd)} cap` : ''}) · weekend auto-delete after ${esc(sp.weekend_park_hours)} h · low-use models after ${esc(sp.low_use_park_hours)} h</p>` : '';
        el.innerHTML = `
        <div class="ffc-card"><div class="ffc-card-head"><h2>Pool GPUs now</h2><span class="ffc-muted">Pool ${s.enabled ? 'on' : 'off'} · ${o.running_count || 0} active · ${o.parked_count || 0} parked · max ${s.max_vms} GPUs · ≤ ${usd(s.max_price_per_hour)}/h · idle ${s.idle_minutes} min → ${idleMode}</span></div>
        ${vms.length ? `<div class="ffc-table-wrap"><table class="ffc-table"><thead><tr><th>GPU</th><th>Region</th><th class="num">$/h</th><th>State</th><th>Models</th><th class="num">Up</th><th class="num">Idle / Parked</th><th class="num">Cost</th><th></th></tr></thead><tbody>
            ${vms.map((v) => {
                const isParked = v.state === 'stopped';
                const stCls = v.state === 'ready' ? 'ok' : isParked ? 'parked' : v.error ? 'bad' : 'warn';
                const activeMods = v.models || [];
                const cachedOnly = (v.cached_models || []).filter((x) => !activeMods.includes(x));
                return `<tr><td>${esc(v.gpu)}<br><span class="ffc-mono ffc-muted">${esc(v.id)}</span></td><td>${esc(v.region)}</td><td class="num">${isParked ? '<span class="ffc-muted">$0.00</span>' : Number(v.price_per_hour || 0).toFixed(2)}</td>
                <td><span class="ffc-st ${stCls}">${isParked ? 'parked ($0 GPU)' : esc(v.state)}</span>${v.wake_count ? `<br><span class="ffc-muted">${v.wake_count} warm wake${v.wake_count === 1 ? '' : 's'}</span>` : ''}${v.error ? `<br><span class="ffc-muted">${esc(v.error)}</span>` : ''}</td>
                <td>${activeMods.map((x) => `<span class="ffc-chip">${esc(x)}</span>`).join('')}${cachedOnly.length ? `${activeMods.length ? '<br>' : ''}<span class="ffc-muted">cached:</span> ${cachedOnly.map((x) => `<span class="ffc-chip">${esc(x)}</span>`).join('')}` : ''}</td><td class="num">${dur(now - (v.created || now))}</td>
                <td class="num">${isParked && v.parked_at ? 'parked ' + dur(now - v.parked_at) : v.idle_since ? dur(now - v.idle_since) + ` / ${s.idle_minutes} min` : '–'}</td><td class="num">${usdSmart(v.spent_usd)}${v.storage_cost_usd ? `<br><span class="ffc-muted">+${usdSmart(v.storage_cost_usd)} disk</span>` : ''}</td>
                <td style="white-space:nowrap">${v.state === 'ready' ? `<button type="button" class="ffc-btn ffc-btn-sm" data-vm-stop="${esc(v.id)}">Hibernate</button> ` : ''}${isParked && (v.cached_models || []).length ? `<button type="button" class="ffc-btn ffc-btn-sm ffc-btn-primary" data-vm-wake="${esc(v.id)}">Wake</button> ` : ''}<button type="button" class="ffc-btn ffc-btn-sm ffc-btn-danger" data-vm-del="${esc(v.id)}">Delete</button></td></tr>`;
            }).join('')}</tbody></table></div>`
            : '<p class="ffc-empty">No GPU rented right now. The next request for a model rents the cheapest allowed spot GPU.</p>'}
        ${spLine}
        ${(o.demand || []).length ? `<p class="ffc-muted">Waiting for a GPU: ${o.demand.map((x) => `<span class="ffc-chip">${esc(x)}</span>`).join('')}</p>` : ''}
        ${(o.warm_now || []).length ? `<p class="ffc-muted">Warm hours now: kept ready ${o.warm_now.map((x) => `<span class="ffc-chip">${esc(x)}</span>`).join('')}</p>` : ''}
        ${Object.keys(o.queue || {}).length ? `<p class="ffc-muted">Requests: ${Object.entries(o.queue).map(([mid, q]) => `<span class="ffc-chip">${esc(mid)}: ${q.running} running, ${q.waiting} waiting${q.waiting ? ' (' + esc(q.tags_waiting.join(', ')) + ')' : ''}</span>`).join('')}</p>` : ''}
        </div>
        <div class="ffc-card" style="margin-top:14px"><div class="ffc-card-head"><h2>All machines at Nebius</h2>
            <span class="ffc-muted">${m.listed_at ? 'listed ' + when(m.listed_at) : ''} <button type="button" class="ffc-btn ffc-btn-sm" id="ffc-machines-refresh">Refresh</button></span></div>
            ${m.problem ? `<p class="ffc-empty">${esc(m.problem)}</p>` : neb.length ? `<div class="ffc-table-wrap"><table class="ffc-table"><thead><tr><th>Name / id</th><th>Region</th><th>Platform</th><th>State</th><th>Public IP</th><th>Created</th><th>Kind</th><th></th></tr></thead><tbody>
            ${neb.map((v) => {
                if (v.error) return `<tr><td colspan="8">${esc(v.region)}: ${esc(v.error)}</td></tr>`;
                const stLow = String(v.state || '').toLowerCase();
                return `<tr><td>${esc(v.name)}<br><span class="ffc-mono ffc-muted">${esc(v.id)}</span></td><td>${esc(v.region)}</td><td>${esc(v.platform)}<br><span class="ffc-muted">${esc(v.preset)}</span></td>
                <td><span class="ffc-st ${stLow.includes('running') ? 'ok' : stLow.includes('stop') ? 'warn' : ''}">${esc(v.state || '–')}</span></td><td class="ffc-mono">${esc(v.public_ip || '–')}</td><td>${when(v.created)}</td>
                <td>${v.orphan ? '<span class="ffc-st bad">pool VM without record</span>' : v.tracked ? '<span class="ffc-chip">pool</span>' : v.pool ? '<span class="ffc-chip">other pool</span>' : '<span class="ffc-chip">made by hand</span>'}</td>
                <td>${v.orphan ? `<button type="button" class="ffc-btn ffc-btn-sm ffc-btn-danger" data-vm-del="${esc(v.id)}">Delete</button>` : ''}</td></tr>`;
            }).join('')}</tbody></table></div>` : '<p class="ffc-empty">No machines in the configured Nebius projects.</p>'}
        </div>
        <div class="ffc-card" style="margin-top:14px"><h2>Time to first response</h2>${ttfrTable(st.ttfr)}</div>
        <div class="ffc-card" style="margin-top:14px"><h2>History (${esc(st.month)})</h2>${sessionsTable((st.costs || {}).sessions || [])}</div>`;
    }

    async function machinesAction(e) {
        const b = e.target.closest('button');
        if (!b) return;
        try {
            if (b.id === 'ffc-machines-refresh') { await loadMachines(true); render(); return; }
            if (b.dataset.vmStop) {
                if (!(await confirmBox('Hibernate this GPU machine?', `${b.dataset.vmStop} will be stopped at Nebius ($0/h GPU) while keeping its boot disk and cached model containers for ~45 s warm wake.`, 'Hibernate'))) return;
                await send(`${A}/machines/${encodeURIComponent(b.dataset.vmStop)}/stop`, 'POST');
                toast('Hibernating to $0/h GPU.');
                await refresh();
                return;
            }
            if (b.dataset.vmWake) {
                await send(`${A}/machines/${encodeURIComponent(b.dataset.vmWake)}/wake`, 'POST');
                toast('Waking parked GPU.');
                await refresh();
                return;
            }
            if (b.dataset.vmDel) {
                if (!(await confirmBox('Delete this GPU machine?', `${b.dataset.vmDel} is deleted at Nebius within seconds, with its disk. Requests running on it fail; this cannot be undone.`, 'Delete machine'))) return;
                await send(`${A}/machines/${encodeURIComponent(b.dataset.vmDel)}`, 'DELETE');
                toast('Deleting.');
                await refresh();
            }
        } catch (err) { toast(err.message, true); }
    }

    /* ------------------------------------------------------------------ market: GPUs, regions, prices */
    async function loadMarket() { st.market = await api(`${A}/market`); }

    function renderMarket(el) {
        const m = st.market;
        if (!m) { el.innerHTML = '<p class="ffc-empty">Loading prices…</p>'; return; }
        const regions = (m.regions || []).filter((r) => (m.rows || []).some((x) => x.region === r.region) || r.configured);
        const plats = m.platforms || [];
        const cell = (r, p) => {
            const x = (m.rows || []).find((y) => y.region === r.region && y.platform === p.platform);
            if (!x) return '<td class="num ffc-muted">–</td>';
            return `<td class="num" title="${esc(x.usable ? 'Pool may rent this' : x.why_not)}" style="${x.usable ? 'color:var(--accent-primary-light);font-weight:600' : 'opacity:.55'}">$${x.price_per_hour.toFixed(2)}${x.price_source === 'list' ? '<sup>L</sup>' : ''}</td>`;
        };
        el.innerHTML = `
        ${m.nebius_problem ? `<div class="ffc-banner">${esc(m.nebius_problem)}</div>` : ''}
        <div class="ffc-card"><div class="ffc-card-head"><h2>Spot prices per GPU hour</h2><span class="ffc-muted">${m.live ? 'live from Nebius' : 'list prices (price feed unreachable)'}${m.fetched_at ? ' · ' + when(m.fetched_at) : ''} · green = the pool may rent it, grey = not (hover for why) · <sup>L</sup> = list price</span></div>
            <div class="ffc-table-wrap"><table class="ffc-table"><thead><tr><th>GPU</th><th class="num">VRAM</th>${regions.map((r) => `<th class="num">${esc(r.region)}</th>`).join('')}</tr></thead><tbody>
            ${plats.map((p) => `<tr><td>${esc(p.gpu)} <span class="ffc-muted ffc-mono">${esc(p.platform)}</span></td><td class="num">${p.vram_gb} GB</td>${regions.map((r) => cell(r, p)).join('')}</tr>`).join('')}
            </tbody></table></div></div>
        <div class="ffc-grid ffc-grid-2" style="margin-top:14px">
            <div class="ffc-card"><h2>GPU types the pool may rent</h2>
                <form id="ffc-plat-form" class="ffc-form" style="grid-template-columns:1fr">
                <table class="ffc-table ffc-table-tight"><thead><tr><th>Use</th><th>GPU</th><th>Class</th><th class="num">Max $/h</th></tr></thead><tbody>
                ${plats.map((p) => `<tr><td><input type="checkbox" name="plat" value="${esc(p.platform)}"${p.enabled ? ' checked' : ''} aria-label="Use ${esc(p.gpu)}"></td>
                    <td>${esc(p.gpu)} · ${p.vram_gb} GB <span class="ffc-muted ffc-mono">${esc(p.platform)}</span></td>
                    <td>${p.cc >= 10 ? 'B (Blackwell)' : p.cc >= 9 ? 'H (Hopper)' : 'Ada'}${p.cc < Number(m.settings.min_compute_capability || 0) ? ' <span class="ffc-muted">below min. generation</span>' : ''}</td>
                    <td class="num"><input class="ffc-input" style="width:84px;text-align:right" type="number" min="0.1" max="50" step="0.1" name="cap" data-plat="${esc(p.platform)}" value="${p.own_cap ? esc(p.max_price) : ''}" placeholder="${esc(m.settings.max_price_per_hour)}" aria-label="Max $ per hour for ${esc(p.gpu)}"></td></tr>`).join('')}
                </tbody></table>
                <p class="ffc-muted">None ticked = all. Empty cap = the general max (${usd(m.settings.max_price_per_hour)}/h). Spot prices swing a lot (see the table above): a cap stops the pool from renting during a spike. Min. generation (Pool settings) still applies: now ${esc(m.settings.min_compute_capability)}.</p>
                <div><button class="ffc-btn ffc-btn-primary">Save GPU types</button></div></form></div>
            <div class="ffc-card"><h2>Regions</h2>
                <form id="ffc-region-form" class="ffc-form" style="grid-template-columns:1fr">
                ${(m.regions || []).map((r) => `<label class="ffc-check"><input type="checkbox" name="region" value="${esc(r.region)}"${r.enabled && r.configured && !r.excluded ? ' checked' : ''}${!r.configured || r.excluded ? ' disabled' : ''}> ${esc(r.region)}
                    <span class="ffc-muted">${r.excluded ? 'excluded (' + esc((m.settings.excluded_region_prefixes || []).join(', ')) + ')' : !r.configured ? 'no Nebius project/subnet configured' : ''}</span></label>`).join('')}
                <p class="ffc-muted">None ticked = every configured region. Data-location: a customer's job data goes to the region the GPU runs in.</p>
                <div><button class="ffc-btn ffc-btn-primary">Save regions</button></div></form></div>
        </div>
        <div class="ffc-card" style="margin-top:14px"><h2>Cheapest allowed GPU per model now</h2>
            ${(m.models || []).length ? `<div class="ffc-table-wrap"><table class="ffc-table"><thead><tr><th>Model</th><th class="num">GPU memory planned</th><th class="num">Disk</th><th>GPU</th><th>Region</th><th class="num">$/h</th><th class="num">Options</th></tr></thead><tbody>
            ${m.models.map((x) => `<tr><td>${esc(x.name)} <span class="ffc-muted ffc-mono">${esc(x.model)}</span>${x.blackwell_ready ? '' : '<br><span class="ffc-muted">no Blackwell build yet: H-class only</span>'}</td>
                <td class="num">${x.vram_gb} GB${x.vram_listed ? '' : `<br><span class="ffc-muted">GPU ${esc(x.gpu_use)}, not listed</span>`}</td><td class="num">${x.disk_gb != null ? esc(x.disk_gb) + ' GB' : '–'}</td><td>${esc(x.gpu || '–')}</td><td>${esc(x.region || '–')}</td><td class="num">${x.price_per_hour != null ? usd(x.price_per_hour) : '<span class="ffc-st bad">none</span>'}</td><td class="num">${x.offers}</td></tr>`).join('')}
            </tbody></table></div>` : '<p class="ffc-empty">No model can run on the pool with these settings.</p>'}</div>`;
        const save = async (body, msg) => { try { await send(`${A}/pool`, 'PUT', body); toast(msg); await loadMarket(); await loadOverview(); render(); } catch (err) { toast(err.message, true); } };
        $('ffc-plat-form').addEventListener('submit', (e) => {
            e.preventDefault();
            const caps = {};
            e.target.querySelectorAll('[name=cap]').forEach((x) => { if (x.value !== '') caps[x.dataset.plat] = Number(x.value); });
            save({ allowed_platforms: [...e.target.querySelectorAll('[name=plat]:checked')].map((x) => x.value), max_price_by_platform: caps }, 'GPU types and caps saved.');
        });
        $('ffc-region-form').addEventListener('submit', (e) => { e.preventDefault(); save({ allowed_regions: [...e.target.querySelectorAll('[name=region]:checked')].map((x) => x.value) }, 'Regions saved.'); });
    }

    /* ------------------------------------------------------------------ accounts & keys */
    function accountOptions(sel) {
        return ((st.overview || {}).accounts || []).filter((a) => !a.archived || a.id === sel).map((a) => `<option value="${esc(a.id)}"${a.id === sel ? ' selected' : ''}>${esc(a.name)}</option>`).join('');
    }

    function renderKeys(el) {
        const o = st.overview || {}, accs = o.accounts || [], keys = o.keys || [];
        const accName = Object.fromEntries(accs.map((a) => [a.id, a.name]));
        el.innerHTML = `
        ${st.token ? `<div class="ffc-token" role="alert"><strong>New key for “${esc(st.tokenFor)}”, shown only now.</strong> Copy it into the customer's Phonos (Server Settings → Model Library → FyreFly Cloud GPU) or their script.
            <code id="ffc-token-val">${esc(st.token)}</code><button type="button" class="ffc-btn ffc-btn-sm" id="ffc-copy">Copy</button> <button type="button" class="ffc-btn ffc-btn-sm" id="ffc-token-done">Done, hide it</button></div>` : ''}
        <div class="ffc-card"><div class="ffc-card-head"><h2>Accounts</h2><button type="button" class="ffc-btn ffc-btn-primary ffc-btn-sm" data-act="acc-new">New account</button></div>
            <div class="ffc-table-wrap"><table class="ffc-table"><thead><tr><th>Account</th><th>Contact</th><th class="num">Markup</th><th class="num">This month</th><th style="min-width:120px">Monthly budget</th><th class="num">Keys</th><th></th></tr></thead><tbody>
            ${accs.map((a) => `<tr${a.archived ? ' style="opacity:.55"' : ''}><td><strong>${esc(a.name)}</strong>${a.archived ? ' <span class="ffc-chip">archived</span>' : ''}${a.notes ? `<br><span class="ffc-muted">${esc(a.notes)}</span>` : ''}</td><td>${esc(a.contact || '')}</td>
                <td class="num">${Number(a.markup_pct || 0)} %</td><td class="num">${usdSmart(a.month_spent_usd)}</td>
                <td>${a.monthly_budget_usd ? `${usd(a.monthly_budget_usd)}${meter(a.month_spent_usd, a.monthly_budget_usd)}` : '<span class="ffc-muted">none</span>'}</td><td class="num">${a.keys}</td>
                <td><button type="button" class="ffc-btn ffc-btn-sm" data-act="acc-edit" data-id="${esc(a.id)}">Edit</button></td></tr>`).join('')}
            </tbody></table></div></div>
        <div class="ffc-card" style="margin-top:14px"><div class="ffc-card-head"><h2>API keys</h2><button type="button" class="ffc-btn ffc-btn-primary ffc-btn-sm" data-act="key-new">New key</button></div>
            ${keys.length ? `<div class="ffc-table-wrap"><table class="ffc-table"><thead><tr><th>Key</th><th>Account</th><th>Status</th><th style="min-width:130px">This month</th><th style="min-width:130px">Total</th><th>Limits</th><th>Last use</th><th></th></tr></thead><tbody>
            ${keys.map((k) => `<tr><td><strong>${esc(k.name)}</strong><br><span class="ffc-mono ffc-muted">${esc(k.prefix)}</span>${k.notes ? `<br><span class="ffc-muted">${esc(k.notes)}</span>` : ''}</td>
                <td>${esc(accName[k.account_id] || k.account_id)}</td><td><span class="ffc-st ${statusClass(k.status)}">${esc(k.status)}</span>${k.grace_until && !k.revoked ? `<br><span class="ffc-muted">until ${when(k.grace_until)}</span>` : ''}</td>
                <td>${usdSmart(k.month_spent_usd)}${k.monthly_budget_usd ? ` of ${usd(k.monthly_budget_usd)}${meter(k.month_spent_usd, k.monthly_budget_usd)}` : ''}</td>
                <td>${usdSmart(k.spent_usd)}${k.budget_usd ? ` of ${usd(k.budget_usd)}${meter(k.spent_usd, k.budget_usd)}` : ''}<br><span class="ffc-muted">${k.requests} requests</span></td>
                <td>${(k.scopes || []).map((s) => `<span class="ffc-chip">${esc(s)}</span>`).join('')}<span class="ffc-chip">${k.max_concurrent} parallel</span><span class="ffc-chip">${k.rate_per_min}/min</span>${k.max_request_minutes ? `<span class="ffc-chip">≤ ${k.max_request_minutes} min/request</span>` : ''}
                    ${(k.allowed_cidrs || []).map((c) => `<span class="ffc-chip">${esc(c)}</span>`).join('')}${(k.allowed_models || []).length ? `<span class="ffc-chip" title="${esc(k.allowed_models.join(', '))}">${k.allowed_models.length} models</span>` : ''}${k.expires ? `<span class="ffc-chip">expires ${esc(new Date(k.expires * 1000).toLocaleDateString())}</span>` : ''}</td>
                <td>${when(k.last_used)}${k.last_ip ? `<br><span class="ffc-mono ffc-muted">${esc(k.last_ip)}</span>` : ''}</td>
                <td style="white-space:nowrap">${k.revoked ? '' : `<button type="button" class="ffc-btn ffc-btn-sm" data-act="key-usage" data-id="${esc(k.id)}">Usage</button>
                    <button type="button" class="ffc-btn ffc-btn-sm" data-act="key-edit" data-id="${esc(k.id)}">Edit</button>
                    ${k.replaced_by ? '' : `<button type="button" class="ffc-btn ffc-btn-sm" data-act="key-rotate" data-id="${esc(k.id)}">Rotate</button>`}
                    <button type="button" class="ffc-btn ffc-btn-sm ffc-btn-danger" data-act="key-revoke" data-id="${esc(k.id)}">Revoke</button>`}</td></tr>`).join('')}
            </tbody></table></div>` : '<p class="ffc-empty">No keys yet.</p>'}</div>
        <div class="ffc-card" style="margin-top:14px" id="ffc-key-usage" hidden></div>`;
        if (st.token) {
            $('ffc-copy').addEventListener('click', () => navigator.clipboard.writeText(st.token).then(() => toast('Copied.'), () => toast('Copy failed; select the key by hand.', true)));
            $('ffc-token-done').addEventListener('click', () => { st.token = null; render(); });
        }
    }

    function accountFields(a) {
        a = a || {};
        return `<label>Name<input class="ffc-input" name="name" required maxlength="80" value="${esc(a.name || '')}"></label>
            <label>Contact<input class="ffc-input" name="contact" maxlength="200" value="${esc(a.contact || '')}"></label>
            <label>Markup on the Nebius price (%)<input class="ffc-input" name="markup_pct" type="number" min="0" max="1000" step="0.5" value="${esc(a.markup_pct != null ? a.markup_pct : 0)}"></label>
            <label>Monthly budget, all keys (USD, 0 = none)<input class="ffc-input" name="monthly_budget_usd" type="number" min="0" step="1" value="${esc(a.monthly_budget_usd || 0)}"></label>
            <label class="ffc-wide">Notes<input class="ffc-input" name="notes" maxlength="1000" value="${esc(a.notes || '')}"></label>`;
    }

    function keyFields(k, isNew) {
        k = k || { scopes: ['read', 'run'], max_concurrent: 2, rate_per_min: 120, warn_pct: 80 };
        const models = (st.overview || {}).eligible_models || [];
        const days = k.expires ? Math.max(1, Math.ceil((k.expires - Date.now() / 1000) / 86400)) : 0;
        return `<label>Name (who or what it is for)<input class="ffc-input" name="name" required maxlength="80" value="${esc(k.name || '')}"></label>
            <label>Account<select name="account_id">${accountOptions(k.account_id || 'default')}</select></label>
            <label>Monthly budget (USD, 0 = none)<input class="ffc-input" name="monthly_budget_usd" type="number" min="0" step="1" value="${esc(k.monthly_budget_usd != null ? k.monthly_budget_usd : 20)}"></label>
            <label>Total budget (USD, 0 = none)<input class="ffc-input" name="budget_usd" type="number" min="0" step="1" value="${esc(k.budget_usd || 0)}"></label>
            <label>Warn at (% of a budget)<input class="ffc-input" name="warn_pct" type="number" min="10" max="100" value="${esc(k.warn_pct || 80)}"></label>
            <label>Parallel requests<input class="ffc-input" name="max_concurrent" type="number" min="1" max="20" value="${esc(k.max_concurrent || 2)}"></label>
            <label>Requests per minute<input class="ffc-input" name="rate_per_min" type="number" min="1" max="6000" value="${esc(k.rate_per_min || 120)}"></label>
            <label>Max execution time per request (min, 0 = pool limit)<input class="ffc-input" name="max_request_minutes" type="number" min="0" max="240" value="${esc(k.max_request_minutes || 0)}"></label>
            <label>Valid for (days, 0 = no expiry)<input class="ffc-input" name="days_valid" type="number" min="0" max="3650" value="${isNew ? 0 : days}"></label>
            <fieldset class="ffc-wide" style="border:0;padding:0;margin:0;display:flex;gap:16px"><legend class="ffc-muted" style="font-size:12px;margin-bottom:4px">Scopes</legend>
                <label class="ffc-check"><input type="checkbox" name="scopes" value="run"${(k.scopes || []).includes('run') ? ' checked' : ''}> run models</label>
                <label class="ffc-check"><input type="checkbox" name="scopes" value="read"${(k.scopes || []).includes('read') ? ' checked' : ''}> read account and usage</label></fieldset>
            <label class="ffc-wide">Allowed networks (CIDR, comma-separated; empty = any)<input class="ffc-input" name="allowed_cidrs" placeholder="192.168.178.0/24" value="${esc((k.allowed_cidrs || []).join(', '))}"></label>
            <label class="ffc-wide">Allowed models (comma-separated ids; empty = all ${models.length} the pool can run)<input class="ffc-input" name="allowed_models" list="ffc-models" value="${esc((k.allowed_models || []).join(', '))}"></label>
            <datalist id="ffc-models">${models.map((m) => `<option value="${esc(m)}">`).join('')}</datalist>
            <label class="ffc-wide">Notes<input class="ffc-input" name="notes" maxlength="1000" value="${esc(k.notes || '')}"></label>`;
    }

    function keyPayload(v) {
        return {
            name: v.name, account_id: v.account_id, monthly_budget_usd: Number(v.monthly_budget_usd || 0), budget_usd: Number(v.budget_usd || 0),
            warn_pct: Number(v.warn_pct || 80), max_concurrent: Number(v.max_concurrent || 2), rate_per_min: Number(v.rate_per_min || 120),
            days_valid: Number(v.days_valid || 0), max_request_minutes: Number(v.max_request_minutes || 0), scopes: v.scopes, allowed_cidrs: v.allowed_cidrs,
            allowed_models: (v.allowed_models || '').split(',').map((s) => s.trim()).filter(Boolean), notes: v.notes,
        };
    }

    async function showKeyUsage(id) {
        const box = $('ffc-key-usage');
        const k = ((st.overview || {}).keys || []).find((x) => x.id === id) || {};
        try {
            const u = await api(`${A}/keys/${encodeURIComponent(id)}/usage?month=${encodeURIComponent(st.month)}`);
            const row = (g, name) => `<tr><td>${esc(g[name] || '–')}</td><td class="num">${g.requests}</td><td class="num">${dur(g.gpu_seconds)}</td><td class="num">${usdSmart(g.billed_usd)}</td></tr>`;
            const tbl = (rows, name, label) => rows.length ? `<table class="ffc-table ffc-table-tight"><thead><tr><th>${label}</th><th class="num">Requests</th><th class="num">GPU time</th><th class="num">Billed</th></tr></thead><tbody>${rows.map((g) => row(g, name)).join('')}</tbody></table>` : '<p class="ffc-empty">Nothing this month.</p>';
            box.innerHTML = `<div class="ffc-card-head"><h2>Usage of “${esc(k.name || id)}” in ${esc(u.month)}</h2><button type="button" class="ffc-btn ffc-btn-sm" id="ffc-usage-close">Close</button></div>
                <div class="ffc-grid ffc-grid-2"><div>${dailyChart((u.day || []).map((d) => ({ day: d.day, cost_usd: d.cost_usd, billed_usd: d.billed_usd })))}</div>
                <div><h3>By model</h3>${tbl(u.model || [], 'model', 'Model')}<h3 style="margin-top:12px">By client tag</h3>${tbl(u.tag || [], 'tag', 'Tag')}</div></div>`;
            box.hidden = false;
            $('ffc-usage-close').addEventListener('click', () => { box.hidden = true; });
            box.scrollIntoView({ behavior: 'smooth', block: 'start' });
        } catch (e) { toast(e.message, true); }
    }

    async function keysAction(e) {
        const b = e.target.closest('button[data-act]');
        if (!b) return;
        const id = b.dataset.id;
        const o = st.overview || {};
        try {
            if (b.dataset.act === 'acc-new' || b.dataset.act === 'acc-edit') {
                const acc = b.dataset.act === 'acc-edit' ? (o.accounts || []).find((a) => a.id === id) : null;
                if (b.dataset.act === 'acc-edit' && !acc) return;
                let fields = accountFields(acc);
                if (acc && acc.id !== 'default') fields += `<label class="ffc-check ffc-wide"><input type="checkbox" name="archived" value="1"${acc.archived ? ' checked' : ''}> Archived (no new keys; existing keys keep their own status)</label>`;
                const v = await dialog(acc ? `Edit account “${acc.name}”` : 'New account', fields, acc ? 'Save' : 'Create account');
                if (!v) return;
                const body = { name: v.name, contact: v.contact, markup_pct: Number(v.markup_pct || 0), monthly_budget_usd: Number(v.monthly_budget_usd || 0), notes: v.notes };
                if (acc && acc.id !== 'default') body.archived = (v.archived || []).length > 0;
                if (acc) await send(`${A}/accounts/${encodeURIComponent(id)}`, 'PATCH', body);
                else await send(`${A}/accounts`, 'POST', body);
                toast(acc ? 'Account saved.' : 'Account created.');
            } else if (b.dataset.act === 'key-new') {
                const v = await dialog('New API key', keyFields(null, true), 'Create key');
                if (!v) return;
                const r = await send(`${A}/keys`, 'POST', keyPayload(v));
                st.token = r.key; st.tokenFor = r.record.name;
            } else if (b.dataset.act === 'key-edit') {
                const k = (o.keys || []).find((x) => x.id === id);
                if (!k) return;
                const v = await dialog(`Edit key “${k.name}”`, keyFields(k, false), 'Save');
                if (!v) return;
                const p = keyPayload(v);
                if (Number(v.days_valid) === (k.expires ? Math.max(1, Math.ceil((k.expires - Date.now() / 1000) / 86400)) : 0)) delete p.days_valid;
                await send(`${A}/keys/${encodeURIComponent(id)}`, 'PATCH', p);
                toast('Key saved.');
            } else if (b.dataset.act === 'key-rotate') {
                const k = (o.keys || []).find((x) => x.id === id);
                if (!k) return;
                const v = await dialog(`Rotate “${k.name}”`, `<p class="ffc-wide">Makes a new key with the same account, limits and networks. The old key keeps working for the grace period, so the customer can switch without downtime, then stops.</p>
                    <label>Grace period (hours)<input class="ffc-input" name="grace_hours" type="number" min="0" max="720" value="24"></label>`, 'Rotate key');
                if (!v) return;
                const r = await send(`${A}/keys/${encodeURIComponent(id)}/rotate`, 'POST', { grace_hours: Number(v.grace_hours || 0) });
                st.token = r.key; st.tokenFor = r.record.name;
            } else if (b.dataset.act === 'key-revoke') {
                const k = (o.keys || []).find((x) => x.id === id);
                if (!k) return;
                if (!(await confirmBox(`Revoke “${k.name}”?`, 'Phonos instances and scripts using this key stop working at once. This cannot be undone; you can create a new key later.', 'Revoke key'))) return;
                await api(`${A}/keys/${encodeURIComponent(id)}`, { method: 'DELETE' });
                toast('Key revoked.');
            } else if (b.dataset.act === 'key-usage') { await showKeyUsage(id); return; } else return;
            await refresh();
        } catch (err) { toast(err.message, true); }
    }

    /* ------------------------------------------------------------------ alerts */
    function renderAlerts(el) {
        const al = (st.overview || {}).alerts || [];
        el.innerHTML = `<div class="ffc-card"><div class="ffc-card-head"><h2>Open alerts</h2><span class="ffc-muted">at 50, 80 and 100 % of every budget and cap; admins also get a notification</span></div>
            ${al.length ? al.map((a) => `<div class="ffc-alert l${a.level}"><div><strong>${a.level} %</strong> · ${esc(a.message)}<br><span class="ffc-muted">${when(a.at)} · ${esc(a.kind)} ${esc(a.period)}</span></div>
                <button type="button" class="ffc-btn ffc-btn-sm" data-ack="${esc(a.id)}">Dismiss</button></div>`).join('') : '<p class="ffc-empty">No open alerts.</p>'}</div>`;
    }

    /* ------------------------------------------------------------------ settings */
    function renderSettings(el) {
        const s = (st.overview || {}).settings || {};
        const ws = s.warm_schedule || {};
        const hours = (() => { const [a, b] = [ws.start || '09:00', ws.end || '18:00'].map((t) => Number(t.slice(0, 2)) + Number(t.slice(3)) / 60); return Math.max(0, b - a) * (ws.days || []).length; })();
        const warmCost = (s.warm_models || []).length ? `≈ ${hours.toFixed(0)} GPU hours a week, about ${usd(hours * 1.8)}–${usd(hours * 2.6)} at today's H/RTX PRO spot prices` : 'none set';
        const num = (k, label, step, help) => `<label>${esc(label)}<input class="ffc-input" type="number" step="${step}" name="${k}" value="${esc(s[k])}">${help ? `<span class="ffc-muted">${esc(help)}</span>` : ''}</label>`;
        const idleAction = s.idle_action || 'stop';
        const diskType = s.disk_type || 'NETWORK_SSD_NON_REPLICATED';
        el.innerHTML = `<div class="ffc-card"><h2>Pool settings</h2>
            <form class="ffc-form" id="ffc-settings">
                <label class="ffc-check ffc-wide"><input type="checkbox" name="enabled"${s.enabled ? ' checked' : ''}> <span><strong>Rent GPUs for FyreFly Cloud keys</strong> <span class="ffc-muted">Off: no new GPUs, and running/parked pool GPUs are deleted.</span></span></label>
                ${num('max_price_per_hour', 'Max Nebius $ per GPU hour', '0.01')}
                ${num('idle_minutes', 'Shutdown/hibernate a GPU after idle (min)', '0.5', 'Default 5 min; stops GPU billing after idle')}
                <label>On idle shutdown<select name="idle_action">
                    <option value="stop"${idleAction === 'stop' ? ' selected' : ''}>Hibernate (stop VM, $0/h GPU, ~45 s wake)</option>
                    <option value="delete"${idleAction === 'delete' ? ' selected' : ''}>Delete VM &amp; disk ($0/mo storage, full cold boot)</option>
                </select><span class="ffc-muted">Parked 93 GiB disk ≈ $4.93/mo (186 GiB ≈ $9.86/mo); GPU is $0/h while stopped</span></label>
                ${num('max_parked_vms', 'Max parked (hibernated) VMs', '1', '0 disables parking; lowest-value parked VM is evicted above cap')}
                ${num('parked_ttl_hours', 'Auto-delete parked VM after (hours)', '0.5', '168 h = 7 days')}
                ${num('daily_cap_usd', 'Daily cap, all GPUs ($)', '0.01')}
                ${num('monthly_cap_usd', 'Monthly cap, all GPUs ($, 0 = none)', '0.01')}
                ${num('max_vms', 'Max active GPUs at once', '1')}
                ${num('max_request_minutes', 'Max execution time per request (min)', '1', 'A request running longer is stopped (504); keys can have a lower limit')}
                ${num('min_compute_capability', 'Min. GPU generation (8 = L40S, 9 = Hopper, 10+ = Blackwell)', '0.1', 'Lowering to 8.0 unlocks L40S (30–50% cheaper spot rates)')}
                ${num('max_vm_hours', 'Max active lifetime of one GPU (h)', '1')}
                ${num('boot_timeout_min', 'Give up if not ready after (min)', '1')}
                <label>Boot disk type<select name="disk_type">
                    <option value="NETWORK_SSD_NON_REPLICATED"${diskType === 'NETWORK_SSD_NON_REPLICATED' ? ' selected' : ''}>NETWORK_SSD_NON_REPLICATED (~$0.053/GB-mo, cheapest)</option>
                    <option value="NETWORK_SSD"${diskType === 'NETWORK_SSD' ? ' selected' : ''}>NETWORK_SSD (~$0.071/GB-mo, replicated)</option>
                    <option value="NETWORK_SSD_IO_M3"${diskType === 'NETWORK_SSD_IO_M3' ? ' selected' : ''}>NETWORK_SSD_IO_M3 (~$0.118/GB-mo, high IOPS)</option>
                </select></label>
                <label class="ffc-wide">Prebuilt model image registry (optional, skips docker build on cold boots)<input class="ffc-input" name="image_registry" placeholder="cr.eu-north1.nebius.cloud/<registry-id>" value="${esc(s.image_registry || '')}"><span class="ffc-muted">Nebius Container Registry is $0; pulls &lt;registry&gt;/phonos-model-&lt;id&gt;:&lt;tag&gt;</span></label>
                <label>Image tag<input class="ffc-input" name="image_tag" value="${esc(s.image_tag || 'cu128')}"></label>
                <label class="ffc-wide">Regional S3 weights cache URI (optional, e.g. s3://phonos-weights)<input class="ffc-input" name="weights_s3_uri" placeholder="s3://phonos-weights" value="${esc(s.weights_s3_uri || '')}"></label>
                <label class="ffc-wide">S3 endpoint URL (optional, e.g. https://storage.eu-north1.nebius.cloud)<input class="ffc-input" name="weights_s3_endpoint" placeholder="https://storage.eu-north1.nebius.cloud" value="${esc(s.weights_s3_endpoint || '')}"></label>
                <label class="ffc-wide">Excluded region prefixes (comma-separated)<input class="ffc-input" name="excluded_region_prefixes" value="${esc((s.excluded_region_prefixes || []).join(', '))}"></label>
                <div><button class="ffc-btn ffc-btn-primary">Save settings</button></div>
            </form></div>
            <div class="ffc-card" style="margin-top:14px"><div class="ffc-card-head"><h2>Smart parking &amp; continuous cost cap</h2>
                ${(() => { const sp = (st.overview || {}).smart_parking || {}; return `<span class="ffc-muted">${esc(sp.window_label || '')}${sp.budget_usd ? ` · ${usdSmart(sp.mtd_usd)} MTD · proj. ${usd(sp.projected_month_usd)} / ${usd(sp.budget_usd)}/mo` : ''}</span>`; })()}</div>
            <form class="ffc-form" id="ffc-smart-park">
                <label class="ffc-check ffc-wide"><input type="checkbox" name="smart_parking"${s.smart_parking !== false ? ' checked' : ''}> <span><strong>Smart parking optimizer</strong> <span class="ffc-muted">Auto-deletes parked VMs on weekends/off-peak and for low-use one-off models, while enforcing a hard monthly continuous disk budget.</span></span></label>
                ${num('monthly_storage_budget_usd', 'Monthly continuous disk budget ($, 0 = unlimited)', '1', 'Hard ceiling on parked disk spend (default $10/mo)')}
                ${num('weekend_park_hours', 'Weekend / off-peak grace before delete (h)', '0.5', '2 h keeps a weekend burst fast, then deletes to $0; 0 = delete immediately')}
                ${num('low_use_park_hours', 'Low-use / one-off model grace (h)', '0.5', 'Auto-deletes rare models untouched for this many hours')}
                ${num('min_weekly_runs_to_keep', 'Min runs/wakes in 7 days for full workday park', '1', 'Workhorse models above this stay parked overnight Mon–Fri')}
                <label>Parking time zone<input class="ffc-input" name="park_tz" value="${esc(s.park_tz || 'Europe/Berlin')}"></label>
                <fieldset class="ffc-wide" style="border:0;padding:0;margin:0;display:flex;gap:12px;flex-wrap:wrap"><legend class="ffc-muted" style="font-size:12px">Active workday parking days (unchecked = off-peak / weekend auto-delete)</legend>
                    ${['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'].map((d, i) => `<label class="ffc-check"><input type="checkbox" name="park_day" value="${i}"${(s.park_active_days || [0, 1, 2, 3, 4]).includes(i) ? ' checked' : ''}> ${d}</label>`).join('')}</fieldset>
                <div><button class="ffc-btn ffc-btn-primary">Save smart parking</button></div>
            </form></div>
            <div class="ffc-card" style="margin-top:14px"><h2>Smooth use for testers</h2>
            <form class="ffc-form" id="ffc-smooth">
                <label class="ffc-check ffc-wide"><input type="checkbox" name="warm_enabled"${ws.enabled ? ' checked' : ''}> <span><strong>Warm hours</strong> <span class="ffc-muted">keep the warm models on a GPU in this window (no cold start); outside it GPUs are deleted after idle</span></span></label>
                <fieldset class="ffc-wide" style="border:0;padding:0;margin:0;display:flex;gap:12px;flex-wrap:wrap"><legend class="ffc-muted" style="font-size:12px">Days</legend>
                    ${['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'].map((d, i) => `<label class="ffc-check"><input type="checkbox" name="warm_day" value="${i}"${(ws.days || []).includes(i) ? ' checked' : ''}> ${d}</label>`).join('')}</fieldset>
                <label>From<input class="ffc-input" type="time" name="warm_start" value="${esc(ws.start || '09:00')}"></label>
                <label>Until<input class="ffc-input" type="time" name="warm_end" value="${esc(ws.end || '18:00')}"></label>
                <label>Time zone<input class="ffc-input" name="warm_tz" value="${esc(ws.tz || 'Europe/Berlin')}"></label>
                <label class="ffc-wide">Warm models (comma-separated ids)<input class="ffc-input" name="warm_models" list="ffc-models2" value="${esc((s.warm_models || []).join(', '))}">
                    <span class="ffc-muted">${warmCost}</span></label>
                <label class="ffc-wide">Model groups, one per line: loaded together on one GPU when any of them is asked for<textarea class="ffc-input" name="model_groups" rows="3" placeholder="boltz2, proteinmpnn, esm2">${esc((s.model_groups || []).map((g) => g.join(', ')).join('\n'))}</textarea></label>
                ${num('max_parallel_per_model', 'Requests a model runs at once (more wait in a fair queue per user)', '1')}
                <datalist id="ffc-models2">${((st.overview || {}).eligible_models || []).map((m) => `<option value="${esc(m)}">`).join('')}</datalist>
                <div><button class="ffc-btn ffc-btn-primary">Save</button></div>
            </form></div>`;
        $('ffc-smooth').addEventListener('submit', async (e) => {
            e.preventDefault();
            const f = e.target;
            const list = (v) => v.split(',').map((x) => x.trim()).filter(Boolean);
            const body = {
                warm_schedule: { enabled: f.warm_enabled.checked, days: [...f.querySelectorAll('[name=warm_day]:checked')].map((x) => Number(x.value)), start: f.warm_start.value, end: f.warm_end.value, tz: f.warm_tz.value.trim() },
                warm_models: list(f.warm_models.value), model_groups: f.model_groups.value.split('\n').map(list).filter((g) => g.length > 1),
                max_parallel_per_model: Number(f.max_parallel_per_model.value),
            };
            try { await send(`${A}/pool`, 'PUT', body); toast('Saved.'); refresh(); } catch (err) { toast(err.message, true); }
        });
        $('ffc-settings').addEventListener('submit', async (e) => {
            e.preventDefault();
            const f = e.target;
            const body = {
                enabled: f.enabled.checked,
                idle_action: f.idle_action.value,
                disk_type: f.disk_type.value,
                image_registry: f.image_registry.value.trim(),
                image_tag: f.image_tag.value.trim(),
                weights_s3_uri: f.weights_s3_uri.value.trim(),
                weights_s3_endpoint: f.weights_s3_endpoint.value.trim(),
                excluded_region_prefixes: f.excluded_region_prefixes.value,
            };
            ['max_price_per_hour', 'idle_minutes', 'max_parked_vms', 'parked_ttl_hours', 'daily_cap_usd', 'monthly_cap_usd', 'max_vms', 'max_request_minutes', 'min_compute_capability', 'max_vm_hours', 'boot_timeout_min'].forEach((k) => { body[k] = Number(f[k].value); });
            try { await send(`${A}/pool`, 'PUT', body); toast('Settings saved.'); refresh(); } catch (err) { toast(err.message, true); }
        });
        $('ffc-smart-park').addEventListener('submit', async (e) => {
            e.preventDefault();
            const f = e.target;
            const body = {
                smart_parking: f.smart_parking.checked,
                monthly_storage_budget_usd: Number(f.monthly_storage_budget_usd.value),
                weekend_park_hours: Number(f.weekend_park_hours.value),
                low_use_park_hours: Number(f.low_use_park_hours.value),
                min_weekly_runs_to_keep: Number(f.min_weekly_runs_to_keep.value),
                park_tz: f.park_tz.value.trim() || 'Europe/Berlin',
                park_active_days: [...f.querySelectorAll('[name=park_day]:checked')].map((x) => Number(x.value)),
            };
            try { await send(`${A}/pool`, 'PUT', body); toast('Smart parking saved.'); refresh(); } catch (err) { toast(err.message, true); }
        });
    }

    function renderApi() { $('ffc-base').textContent = `${location.origin}/api/cloud/v1`; }

    /* ------------------------------------------------------------------ wiring */
    function setTab(tab) {
        st.tab = tab;
        document.querySelectorAll('.ffc-tab').forEach((t) => t.setAttribute('aria-selected', String(t.dataset.tab === tab)));
        document.querySelectorAll('.ffc-panel').forEach((p) => { p.hidden = p.dataset.panel !== tab; });
        if (location.hash !== '#' + tab) history.replaceState(null, '', '#' + tab);
        if ((tab === 'costs' && !st.costs) || (tab === 'gpus' && !st.machines) || (tab === 'market' && !st.market)) refresh(); else render();
    }

    function init() {
        const now = new Date();
        st.month = `${now.getUTCFullYear()}-${String(now.getUTCMonth() + 1).padStart(2, '0')}`;
        $('ffc-month').value = st.month;
        $('ffc-month').max = st.month;
        const setCsv = () => { $('ffc-csv').href = `${A}/costs.csv?month=${encodeURIComponent(st.month)}`; };
        setCsv();
        $('ffc-month').addEventListener('change', (e) => { if (!e.target.value) return; st.month = e.target.value; setCsv(); st.costs = null; refresh(); });
        document.querySelector('.ffc-tabs').addEventListener('click', (e) => { const t = e.target.closest('.ffc-tab'); if (t) setTab(t.dataset.tab); });
        document.querySelector('.ffc-tabs').addEventListener('keydown', (e) => {
            if (e.key !== 'ArrowRight' && e.key !== 'ArrowLeft') return;
            const tabs = [...document.querySelectorAll('.ffc-tab')];
            const i = tabs.findIndex((t) => t.dataset.tab === st.tab);
            const next = tabs[(i + (e.key === 'ArrowRight' ? 1 : tabs.length - 1)) % tabs.length];
            setTab(next.dataset.tab); next.focus();
        });
        document.querySelector('[data-panel="keys"]').addEventListener('click', keysAction);
        document.querySelector('[data-panel="gpus"]').addEventListener('click', machinesAction);
        document.querySelector('[data-panel="alerts"]').addEventListener('click', async (e) => {
            const b = e.target.closest('button[data-ack]');
            if (!b) return;
            try { await send(`${A}/alerts/${encodeURIComponent(b.dataset.ack)}/ack`, 'POST'); refresh(); } catch (err) { toast(err.message, true); }
        });
        $('ffc-stopall').addEventListener('click', async () => {
            if (!(await confirmBox('Stop everything now?', 'No new GPUs are rented and every pool GPU is deleted within seconds. Running requests fail.', 'Stop everything'))) return;
            try { await send(`${A}/pool/stop-all`, 'POST'); toast('Stopped. Pool GPUs are being deleted.'); refresh(); } catch (err) { toast(err.message, true); }
        });
        window.addEventListener('hashchange', () => {
            const h = (location.hash || '').slice(1);
            if (h !== st.tab && ['costs', 'gpus', 'market', 'keys', 'alerts', 'settings', 'api'].includes(h)) setTab(h);
        });
        const start = (location.hash || '').slice(1);
        st.tab = ['costs', 'gpus', 'market', 'keys', 'alerts', 'settings', 'api'].includes(start) ? start : 'costs';
        setTab(st.tab);
        if (!['costs', 'gpus', 'market'].includes(st.tab)) refresh();  // setTab loads those itself
        setInterval(() => { if (!document.hidden && (st.tab === 'gpus' || st.tab === 'costs') && !$('ffc-dialog').open) refresh(); }, 30000);
    }

    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init); else init();
})();
