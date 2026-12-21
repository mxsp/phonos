/* Server Settings → Model Library. Plugs into the hub: Object.assign(Hub, window.HubModels(util)). */
window.HubModels = function (util) {
    'use strict';
    const { api, esc, toast, T, $ } = util;
    const post = (url, body) => api(url, { method: 'POST', body: JSON.stringify(body || {}) });

    const lib = { data: null, found: null, jobTimer: null, cat: 'all', q: '', busyActions: new Set(), serverOffline: false };

    const BAR_CHART_HTML = '<span class="ml-bars" aria-hidden="true"><i></i><i></i><i></i><i></i><i></i></span>';
    const BAR_CHART_SM_HTML = '<span class="ml-bars ml-bars--sm" aria-hidden="true"><i></i><i></i><i></i><i></i><i></i></span>';

    function setServerOffline(err) {
        lib.serverOffline = true;
        const banner = $('ml-conn-err');
        const msgEl = $('ml-conn-err-msg');
        const detail = (err && err.message) || T('hub.err.serverOffline', 'Cannot reach the Phonos server. It may have been shut down or restarted.');
        if (msgEl) msgEl.textContent = detail + ' ' + T('hub.models.retryingAuto', 'Retrying automatically…');
        if (banner) banner.hidden = false;
    }

    function clearServerOffline() {
        const wasOffline = lib.serverOffline;
        lib.serverOffline = false;
        const banner = $('ml-conn-err');
        if (banner) banner.hidden = true;
        if (wasOffline) toast(T('hub.models.reconnected', 'Reconnected to the Phonos server.'));
    }

    function renderModelsError(err) {
        const grid = $('ml-grid');
        if (!grid) return;
        const msg = (err && err.message) || T('hub.err.serverOffline', 'Cannot reach the Phonos server. It may have been shut down or restarted.');
        grid.innerHTML = `<div class="ml-error-card" role="alert">
            <strong>${esc(T('hub.models.loadFailed', 'Could not load Model Library'))}</strong>
            <p>${esc(msg)}</p>
            <p>${esc(T('hub.models.loadFailedHint', 'If the local server was shut down or restarted, start it again and click Retry — this page also retries automatically.'))}</p>
            <button type="button" class="btn btn-primary btn-sm" data-m-retry="1">${esc(T('common.retry', 'Retry now'))}</button>
        </div>`;
    }

    function modelsLoadingHtml(label) {
        return `<div class="ml-loading" role="status" aria-live="polite">${BAR_CHART_HTML}<span class="ml-loading-label">${esc(label || T('hub.models.loading', 'Loading models…'))}</span></div>`;
    }

    function renderModelsLoading() {
        const grid = $('ml-grid');
        if (grid) grid.innerHTML = modelsLoadingHtml();
    }

    function withButtonLoading(btn, fn, busyKey) {
        if (busyKey && lib.busyActions.has(busyKey)) return Promise.resolve();
        if (btn && btn.dataset.mlBusy === '1') return Promise.resolve();
        if (busyKey) lib.busyActions.add(busyKey);
        let prevHtml = '';
        let prevDisabled = false;
        if (btn) {
            prevHtml = btn.innerHTML;
            prevDisabled = btn.disabled;
            const prevWidth = btn.offsetWidth;
            btn.dataset.mlBusy = '1';
            btn.disabled = true;
            btn.classList.add('ml-btn--loading');
            btn.setAttribute('aria-busy', 'true');
            if (prevWidth) btn.style.minWidth = prevWidth + 'px';
            btn.innerHTML = `${BAR_CHART_SM_HTML}<span class="ml-btn-label">${prevHtml}</span>`;
        }
        return Promise.resolve()
            .then(fn)
            .finally(() => {
                if (busyKey) lib.busyActions.delete(busyKey);
                if (btn && btn.isConnected) {
                    btn.disabled = prevDisabled;
                    btn.classList.remove('ml-btn--loading');
                    btn.removeAttribute('aria-busy');
                    btn.style.minWidth = '';
                    btn.innerHTML = prevHtml;
                    delete btn.dataset.mlBusy;
                }
            });
    }

    function actionBtnHtml(cls, attrs, label, busyKey) {
        const busy = !!(busyKey && lib.busyActions.has(busyKey));
        const busyCls = busy ? ' ml-btn--loading' : '';
        const busyAttrs = busy ? ' disabled aria-busy="true" data-ml-busy="1"' : '';
        const inner = busy ? `${BAR_CHART_SM_HTML}<span class="ml-btn-label">${esc(label)}</span>` : esc(label);
        return `<button class="${cls}${busyCls}" ${attrs}${busyAttrs}>${inner}</button>`;
    }

    const FIT = {
        good: ['ok', () => T('hub.models.fitGood', 'Runs on this server')],
        slow: ['warn', () => T('hub.models.fitSlow', 'Slow on this server')],
        no: ['none', () => T('hub.models.fitNo', 'Needs better hardware')],
    };

    // Visual language shared with Submit Job model cards (ModelRegistry.PALETTE & GLYPHS in app.js).
    const PALETTE = {
        blue: ['#3b82f6', '#2563eb'], green: ['#10b981', '#059669'], teal: ['#0d9488', '#0f766e'],
        cyan: ['#06b6d4', '#0891b2'], purple: ['#a855f7', '#9333ea'], orange: ['#f97316', '#ea580c'],
        pink: ['#ec4899', '#db2777'], indigo: ['#6366f1', '#4f46e5'], red: ['#ef4444', '#dc2626'],
        gray: ['#6b7280', '#4b5563'],
    };
    const GLYPHS = {
        fold: {
            icon: '<circle cx="12" cy="12" r="9"/><circle cx="12" cy="8" r="1.5" fill="white"/><circle cx="12" cy="16" r="1.5" fill="white"/>',
            pattern: '<circle cx="50" cy="50" r="20" fill="none" stroke="C" stroke-width="2" opacity="0.15"/><circle cx="50" cy="50" r="10" fill="none" stroke="C" stroke-width="1.5" opacity="0.25"/><circle cx="50" cy="50" r="4" fill="C" opacity="0.3"/>',
        },
        dock: {
            icon: '<circle cx="12" cy="12" r="9"/><path d="M8 12h8"/><path d="M12 8v8"/>',
            pattern: '<path d="M30 20 L70 20 L70 80 L30 80 Z" fill="none" stroke="C" stroke-width="2" opacity="0.15"/><circle cx="50" cy="50" r="8" fill="C" opacity="0.2"/><circle cx="30" cy="20" r="3" fill="C" opacity="0.25"/><circle cx="70" cy="80" r="3" fill="C" opacity="0.25"/>',
        },
        design: {
            icon: '<path d="M12 2L2 7l10 5 10-5-10-5z"/><path d="M2 17l10 5 10-5"/><circle cx="12" cy="12" r="2.5" fill="white"/>',
            pattern: '<polygon points="50,15 85,40 75,80 25,80 15,40" fill="none" stroke="C" stroke-width="2" opacity="0.15"/><circle cx="50" cy="50" r="8" fill="C" opacity="0.2"/>',
        },
        dna: {
            icon: '<path d="M6 3c0 3 2 5 6 5s6-2 6-5"/><path d="M6 21c0-3 2-5 6-5s6 2 6 5"/><path d="M6 12c0-2 2-3.5 6-3.5s6 1.5 6 3.5-2 3.5-6 3.5-6-1.5-6-3.5z"/>',
            pattern: '<rect x="20" y="20" width="60" height="60" fill="none" stroke="C" stroke-width="2" opacity="0.15"/><rect x="35" y="35" width="30" height="30" fill="none" stroke="C" stroke-width="2" opacity="0.2"/><rect x="45" y="45" width="10" height="10" fill="C" opacity="0.25"/>',
        },
        molecule: {
            icon: '<circle cx="8" cy="8" r="3"/><circle cx="16" cy="16" r="3"/><line x1="10" y1="10" x2="14" y2="14"/>',
            pattern: '<circle cx="35" cy="35" r="10" fill="none" stroke="C" stroke-width="2" opacity="0.2"/><circle cx="65" cy="65" r="10" fill="none" stroke="C" stroke-width="2" opacity="0.2"/><line x1="42" y1="42" x2="58" y2="58" stroke="C" stroke-width="2" opacity="0.15"/>',
        },
        hex: {
            icon: '<path d="M12 2L2 7l10 5 10-5-10-5z"/><path d="M2 17l10 5 10-5"/><path d="M2 12l10 5 10-5"/>',
            pattern: '<path d="M50 15 L85 35 L85 65 L50 85 L15 65 L15 35 Z" fill="none" stroke="C" stroke-width="2" opacity="0.15"/><circle cx="50" cy="50" r="12" fill="none" stroke="C" stroke-width="1.5" opacity="0.25"/><circle cx="50" cy="50" r="4" fill="C" opacity="0.35"/>',
        },
        align: {
            icon: '<line x1="4" y1="7" x2="20" y2="7"/><line x1="4" y1="12" x2="20" y2="12"/><line x1="4" y1="17" x2="20" y2="17"/>',
            pattern: '<line x1="15" y1="30" x2="85" y2="30" stroke="C" stroke-width="2" opacity="0.15"/><line x1="15" y1="50" x2="85" y2="50" stroke="C" stroke-width="2" opacity="0.15"/><line x1="15" y1="70" x2="85" y2="70" stroke="C" stroke-width="2" opacity="0.15"/>',
        },
        generic: {
            icon: '<circle cx="12" cy="12" r="9"/><circle cx="12" cy="12" r="3"/>',
            pattern: '',
        },
    };
    const MODEL_THEME = {
        esmfold: ['ESM', 'blue', 'fold'],
        alphafold2: ['AF2', 'green', 'fold'],
        omegafold: ['OMEGA', 'blue', 'fold'],
        boltz2: ['BOLTZ', 'cyan', 'hex'],
        openfold3: ['OF3', 'teal', 'hex'],
        alphafold3: ['AF3', 'teal', 'hex'],
        chai1: ['CHAI-1', 'cyan', 'hex'],
        bioemu2: ['BIOEMU2', 'cyan', 'fold'],
        protenix: ['PRTX', 'indigo', 'hex'],
        proteinmpnn: ['MPNN', 'orange', 'design'],
        thermompnn: ['THMPNN', 'orange', 'design'],
        rfdiffusion: ['RFDIFF', 'purple', 'design'],
        diffdock: ['DOCK', 'purple', 'dock'],
        vina: ['VINA', 'indigo', 'dock'],
        gnina: ['GNINA', 'purple', 'dock'],
        'unimol-docking': ['UNIMOL', 'teal', 'dock'],
        p2rank: ['P2RANK', 'green', 'dock'],
        genmol: ['GENMOL', 'pink', 'molecule'],
        molmim: ['MOLMIM', 'pink', 'molecule'],
        chemberta: ['CHEMB', 'pink', 'molecule'],
        'admet-ai': ['ADMET', 'pink', 'molecule'],
        reinvent4: ['RINV4', 'pink', 'molecule'],
        evo2: ['EVO2', 'orange', 'dna'],
        alphagenome: ['AGENOME', 'blue', 'dna'],
        dnabert2: ['DNAB2', 'orange', 'dna'],
        'nucleotide-transformer': ['NT-V2', 'red', 'dna'],
        segmentnt: ['SEGNT', 'red', 'dna'],
        esm2: ['ESM-2', 'indigo', 'align'],
        amplify: ['AMPLIFY', 'indigo', 'align'],
        prott5: ['PROTT5', 'blue', 'align'],
        foldseek: ['FSEEK', 'teal', 'align'],
        cellgemma: ['CGEMMA', 'teal', 'dna'],
    };
    const CAT_THEME = {
        structure: ['blue', 'fold'],
        complex: ['cyan', 'hex'],
        dynamics: ['cyan', 'fold'],
        design: ['purple', 'design'],
        docking: ['purple', 'dock'],
        molecules: ['pink', 'molecule'],
        genomics: ['orange', 'dna'],
        embeddings: ['indigo', 'align'],
        cells: ['teal', 'dna'],
    };

    function cardTheme(m) {
        const spec = MODEL_THEME[m.id];
        const fallback = CAT_THEME[m.category] || ['indigo', 'generic'];
        const abbr = spec ? spec[0] : (m.id || 'MODEL').toUpperCase().slice(0, 8);
        const colorKey = spec ? spec[1] : fallback[0];
        const glyphKey = spec ? spec[2] : fallback[1];
        const pal = PALETTE[colorKey] || PALETTE.indigo;
        const glyph = GLYPHS[glyphKey] || GLYPHS.generic;
        return {
            abbr,
            c: pal[0],
            c2: pal[1],
            g: `linear-gradient(135deg, ${pal[0]}, ${pal[1]})`,
            icon: glyph.icon,
            pattern: glyph.pattern.replace(/"C"/g, `"${pal[0]}"`),
        };
    }

    function modelById(id) { return (lib.data.models || []).find((m) => m.id === id); }

    function fmtBytes(n) {
        const v = Number(n || 0);
        if (!v || v <= 0) return '';
        if (v >= 1e9) return (v / 1e9).toFixed(2) + ' GB';
        if (v >= 1e6) return (v / 1e6).toFixed(1) + ' MB';
        return Math.round(v / 1e3) + ' KB';
    }

    function renderDownloads() {
        const box = $('ml-downloads');
        if (!box) return;
        const list = (lib.data && lib.data.downloads) || [];
        if (!list.length) {
            box.hidden = true;
            box.innerHTML = '';
            return;
        }
        box.hidden = false;
        box.innerHTML = `<div class="ml-dl-head">
                <span class="ml-dl-title">
                    <span class="ml-dl-pulse" aria-hidden="true"></span>
                    ${esc(T('hub.models.activeDownloads', 'Active model downloads & startup'))}
                </span>
                <span class="ml-muted">${list.length} ${esc(T('hub.models.inProgress', 'in progress'))}</span>
            </div>` + list.map((item) => {
            const theme = cardTheme({ id: item.model_id, category: item.category });
            const hasPct = item.percent !== null && item.percent !== undefined && Number.isFinite(Number(item.percent));
            const pct = hasPct ? Math.max(0, Math.min(100, Number(item.percent))) : null;
            const dlStr = fmtBytes(item.downloaded_bytes);
            const totStr = fmtBytes(item.total_bytes);
            const sizeText = dlStr && totStr ? `${dlStr} / ${totStr}` : (dlStr || '');
            const pctText = pct !== null ? `${Math.round(pct)}%` : '';
            const actionBtn = item.kind === 'ollama' || item.kind === 'database'
                ? `<button type="button" class="btn btn-secondary btn-sm" data-lib-goto="${esc(item.kind)}">${esc(T('hub.library.show', 'Show'))}</button>`
                : item.job_id
                ? `<button type="button" class="btn btn-secondary btn-sm" data-m-job="${esc(item.job_id)}">${esc(T('hub.models.progress', 'Show progress'))}</button>`
                : `<button type="button" class="btn btn-secondary btn-sm" data-m-action="logs" data-m-id="${esc(item.model_id)}">${esc(T('hub.models.logs', 'Logs'))}</button>`;
            return `<div class="ml-dl-item" style="--ml-c:${theme.c};--ml-c2:${theme.c2};--ml-g:${theme.g};">
                <div class="ml-dl-row">
                    <div class="ml-dl-left">
                        <div class="ml-dl-icon" aria-hidden="true">
                            <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="white" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">${theme.icon}</svg>
                        </div>
                        <div class="ml-dl-meta">
                            <strong>${esc(item.model_name || item.model_id)}</strong>
                            <span class="ml-chip ml-dl-phase">${esc(item.phase || T('hub.models.hLoading', 'Loading model…'))}</span>
                        </div>
                    </div>
                    <div class="ml-dl-right">
                        ${sizeText ? `<span class="ml-dl-size">${esc(sizeText)}</span>` : ''}
                        ${pctText ? `<span class="ml-dl-pct">${esc(pctText)}</span>` : ''}
                        ${actionBtn}
                    </div>
                </div>
                <div class="ml-dl-track" role="progressbar" aria-label="${esc(item.model_name || item.model_id)}"${pct !== null ? ` aria-valuemin="0" aria-valuemax="100" aria-valuenow="${Math.round(pct)}"` : ''}>
                    <div class="ml-dl-fill${pct === null ? ' ml-dl-fill--indeterminate' : ''}"${pct !== null ? ` style="width:${pct}%"` : ''}></div>
                </div>
                ${item.detail ? `<div class="ml-dl-detail">${esc(item.detail)}</div>` : ''}
            </div>`;
        }).join('');
    }

    function renderHardware() {
        const h = lib.data.hardware || {};
        const d = h.docker || {};
        const gpu = (h.gpus || []).length
            ? h.gpus.map((g) => esc(g.name + ' (' + g.vram_gb + ' GB)')).join(', ')
            : esc(T('hub.models.noGpu', 'No NVIDIA GPU detected: CPU only'));
        $('ml-hw').innerHTML = `<dl class="hub-kv">
            <dt>CPU</dt><dd>${esc(h.cpus || '—')} ${esc(T('hub.overview.cores', 'cores'))}</dd>
            <dt>RAM</dt><dd>${h.ram_gb ? esc(h.ram_gb + ' GB') : '—'}</dd>
            <dt>GPU</dt><dd>${gpu}</dd>
            <dt>Docker</dt><dd>${d.available
                ? esc('v' + (d.server_version || '?') + (d.gpu_runtime ? ' · NVIDIA runtime' : ''))
                : `<span class="ml-bad">${esc(d.detail || 'not available')}</span>`}</dd>
        </dl>
        ${d.available ? '' : `<p class="hub-note">${esc(T('hub.models.dockerHint', 'Without Docker on this server you can still deploy to another Docker machine on your network (add it below), or use model servers that are already running.'))}</p>`}`;
    }

    function workerSummary(w) {
        const d = (w && w.docker) || {};
        const parts = [];
        if (d.version) parts.push('Docker ' + d.version);
        if (d.cpus) parts.push(d.cpus + ' CPUs');
        if (d.ram_gb) parts.push(d.ram_gb + ' GB RAM');
        parts.push(d.gpu_runtime ? T('hub.models.gpuRuntime', 'NVIDIA GPU runtime') : T('hub.models.cpuOnly', 'CPU only'));
        if (w && w.os) parts.push(w.os);
        return parts.join(' · ');
    }

    function ago(sec) {
        if (sec === null || sec === undefined) return T('hub.models.never', 'never');
        if (sec < 90) return T('hub.models.secondsAgo', '{n} s ago', { n: sec });
        if (sec < 5400) return T('hub.models.minutesAgo', '{n} min ago', { n: Math.round(sec / 60) });
        return T('hub.models.hoursAgo', '{n} h ago', { n: Math.round(sec / 3600) });
    }

    // How a worker is linked: LAN, or a Cloudflare Tunnel (quick / named) with its state.
    function linkBadge(w) {
        if (w && w.link === 'ssh') {
            const cls = w.link_state === 'up' ? 'ml-badge' : 'ml-badge ml-badge-warn';
            return ` <span class="${cls}" title="${esc(T('hub.cloud.sshHelp', 'Cloud GPU set up by Phonos, reached through an SSH link: end-to-end encrypted; job data leaves your network.'))}">${esc(T('hub.cloud.badge', 'Cloud GPU · SSH'))}</span>`;
        }
        if (!w || w.link !== 'tunnel') return '';
        const mode = w.tunnel_mode === 'named' ? T('hub.models.namedTunnel', 'Named tunnel') : T('hub.models.quickTunnel', 'Quick tunnel');
        const cls = w.link_state === 'up' ? 'ml-badge' : 'ml-badge ml-badge-warn';
        return ` <span class="${cls}" title="${esc(T('hub.models.tunnelHelp', 'Cloudflare Tunnel: end-to-end encrypted; job data leaves your network.'))}">${esc(mode)}</span>`;
    }

    function linkProblem(w) {
        if (w && w.link === 'ssh') {
            if (w.link_state === 'blocked') return T('hub.cloud.blocked', 'Cloud GPU, but remote workers over the internet are not allowed (switch above).');
            if (w.link_state !== 'up') return T('hub.cloud.linkDown', 'SSH link is down; Phonos reconnects by itself.');
            return '';
        }
        if (!w || w.link !== 'tunnel') return '';
        if (w.link_state === 'blocked') return T('hub.models.tunnelBlocked', 'Offers a Cloudflare Tunnel, but remote workers over the internet are not allowed (switch below).');
        if (w.link_state === 'waiting') return T('hub.models.tunnelWaiting', 'Waiting for the worker to report its tunnel address…');
        if (w.link_state === 'down') return T('hub.models.tunnelDown', 'Tunnel link is not up yet.');
        return '';
    }

    function usableWorker(w) {
        return !!(w && w.online && ((w.link !== 'tunnel' && w.link !== 'ssh') || w.link_state === 'up'));
    }

    function renderTargets() {
        const targets = (lib.data.targets || []).filter((t) => t.kind !== 'fyrefly_cloud');  // shown in its own card
        $('ml-targets').innerHTML = targets.map((t) => {
            const w = t.kind === 'worker' ? (t.worker || {}) : null;
            const dot = w ? (usableWorker(w) ? 'ok' : (w.online ? 'warn' : 'error')) : '';
            const host = w ? (w.link === 'tunnel' ? `${w.tunnel_host || t.address} · mTLS`
                : (w.link === 'ssh' ? `${t.address} · mTLS` : `${t.address}:${(t.docker_host || '').split(':').pop()} · mTLS`))
                : (t.docker_host || T('hub.models.localDocker', 'local Docker'));
            const state = w ? (w.online
                ? (linkProblem(w) || workerSummary(w))
                : T('hub.models.workerOffline', 'Offline (last heartbeat {ago}). Start phonos_local_worker.py on it.', { ago: ago(w.last_seen_ago) })) : '';
            return `<li>
            <span class="hub-dot ${dot}" id="ml-tdot-${esc(t.id)}"></span>
            <span style="flex:1"><b>${esc(t.name)}</b> ${w ? `<span class="ml-badge">${esc(T('hub.models.remoteWorker', 'Remote Worker'))}</span>${linkBadge(w)} ` : ''}<small class="hub-mono">${esc(host)}</small><br><small id="ml-tstate-${esc(t.id)}" class="ml-muted">${esc(state)}</small></span>
            <button class="btn btn-secondary btn-sm" data-m-check="${esc(t.id)}">${esc(T('hub.models.check', 'Check'))}</button>
            ${t.id !== 'local' ? `<button class="btn btn-danger btn-sm" data-m-deltarget="${esc(t.id)}" aria-label="Remove">✕</button>` : ''}
        </li>`;
        }).join('');
        if (document.activeElement !== $('ml-scanhosts')) $('ml-scanhosts').value = (lib.data.scan_hosts || []).join(', ');
        $('ml-allow-internet').checked = !!lib.data.remote_allow_internet;
        const origin = window.location.origin;
        $('ml-worker-cmd').textContent = `# Linux / macOS\n`
            + `curl -fsSL ${origin}/api/remote-workers/v1/setup.sh -o phonos-worker.sh && sh phonos-worker.sh setup\n\n`
            + `# Windows (PowerShell)\n`
            + `iwr ${origin}/api/remote-workers/v1/setup.ps1 -OutFile phonos-worker.ps1; powershell -ExecutionPolicy Bypass -File .\\phonos-worker.ps1 setup`;
    }

    function renderWorkerRequests() {
        const reqs = lib.data.remote_worker_requests || [];
        const box = $('ml-wreqs');
        if (!box) return;
        box.innerHTML = reqs.length ? `<div class="ml-wreqs"><strong>${esc(T('hub.models.pairRequests', 'Pairing requests'))}</strong>
            <p class="hub-muted">${esc(T('hub.models.pairCompare', 'Approve only if the code is the same as the one the worker shows in its terminal.'))}</p>
            <ul class="hub-list">${reqs.map((r) => `<li>
                <span style="flex:1"><b>${esc(r.name)}</b>${r.link === 'tunnel' ? linkBadge({ link: 'tunnel', tunnel_mode: r.tunnel_mode, link_state: 'up' }) : ''} <small class="hub-mono">${esc(r.link === 'tunnel' ? T('hub.models.viaTunnel', 'via Cloudflare Tunnel') : r.address + ':' + r.port)}</small><br>
                <small class="ml-muted">${esc(workerSummary(r))}</small></span>
                <span class="ml-code" title="${esc(T('hub.models.pairCode', 'Pairing code'))}">${esc(String(r.code).slice(0, 3))} ${esc(String(r.code).slice(3))}</span>
                <button class="btn btn-primary btn-sm" data-m-wapprove="${esc(r.id)}">${esc(T('hub.models.approve', 'Approve'))}</button>
                <button class="btn btn-secondary btn-sm" data-m-wreject="${esc(r.id)}">${esc(T('hub.models.reject', 'Reject'))}</button>
            </li>`).join('')}</ul></div>` : '';
        if (reqs.length) $('ml-addworker').open = false;
    }

    async function setAllowInternet(on) {
        const box = $('ml-allow-internet');
        if (on && !(await hubConfirm(T('hub.models.allowInternetConfirm', 'Allow remote workers over the internet? Workers whose owner opted in can then link through a Cloudflare Tunnel; the link is end-to-end encrypted, but job data sent to their models leaves your network.'), { ok: T('hub.models.allow', 'Allow') }))) {
            box.checked = false;
            return;
        }
        try {
            await api('/api/admin/remote-workers/allow-internet', { method: 'PUT', body: JSON.stringify({ allow: !!on }) });
            toast(on ? T('hub.models.internetOn', 'Remote workers over the internet are allowed.') : T('hub.models.internetOff', 'Only local-network workers are allowed; tunnel links are closed.'));
            await refresh();
        } catch (err) { box.checked = !on; toast(err.message, true); }
    }

    async function workerRequest(id, action, btn) {
        await withButtonLoading(btn, async () => {
            try {
                const r = await post('/api/admin/remote-workers/requests/' + encodeURIComponent(id) + '/' + action);
                toast(action === 'approve'
                    ? T('hub.models.workerPaired', '{name} is paired. You can now pick it as deploy target.', { name: r.target.name })
                    : T('hub.models.workerRejected', 'Pairing request rejected.'));
                await refresh();
            } catch (err) { toast(err.message, true); }
        });
    }

    function statusBlock(m) {
        const d = m.deployment;
        const parts = [];
        if (m.job_id) parts.push(`<span class="hub-badge env">${esc(T('hub.models.deploying', 'Deploying…'))}</span>`);
        else if (d && d.target_unreachable) {
            parts.push(`<span class="hub-badge error">${esc(T('hub.models.serverUnreachable', 'Server unreachable / shut down'))}</span>`);
            if (d.port) parts.push(`<small>:${esc(d.port)}</small>`);
        }
        else if (d && d.status === 'failed') parts.push(`<span class="hub-badge error">${esc(T('hub.models.failed', 'Deploy failed'))}</span>`);
        else if (d && d.status === 'missing') parts.push(`<span class="hub-badge error">${esc(T('hub.models.missing', 'Container missing'))}</span>`);
        else if (d) {
            const stopped = d.status === 'stopped';
            const cls = stopped ? 'warn' : 'ok';
            const lbl = stopped ? T('hub.models.stopped', 'Stopped') : T('hub.models.deployed', 'Deployed');
            const detail = [d.device || '', d.expose_lan ? T('hub.models.onLan', 'exposed to LAN') : T('hub.models.hostOnly', 'local only'), d.port ? ':' + d.port : ''].filter(Boolean).join(' · ');
            parts.push(`<span class="hub-badge ${cls}">${esc(lbl)}</span> <small>${esc(detail)}</small>`);
            const h = m.health;
            if (!stopped && h) {
                const progPct = h.state === 'loading' && h.progress && h.progress.percent != null
                    ? ' · ' + Math.round(Number(h.progress.percent)) + '%'
                    : '';
                const H = {
                    ready: ['ok', T('hub.models.hReady', 'Answering')],
                    loading: ['warn', (h.progress && h.progress.phase ? h.progress.phase : T('hub.models.hLoading', 'Loading model…')) + progPct],
                    error: ['error', T('hub.models.hError', 'Model failed to load')],
                    down: ['error', T('hub.models.hDown', 'Not answering')],
                }[h.state] || ['none', h.state];
                parts.push(`<span class="hub-badge ${H[0]}" title="${esc(h.error || '')}">${esc(H[1])}</span>`);
            }
            if (d.adopted) parts.push(`<small class="ml-muted">${esc(T('hub.models.adopted', 'Found running on this server'))}</small>`);
        }
        if (m.active_url) {
            // Only "In use" when the server behind the URL is actually up; otherwise jobs would fail.
            const down = d && (d.target_unreachable || d.status === 'stopped' || d.status === 'missing' || d.status === 'failed'
                || (m.health && (m.health.state === 'down' || m.health.state === 'error')));
            parts.push(down
                ? `<span class="hub-badge error" title="${esc(T('hub.models.endpointDownHelp', 'Jobs for this model are sent here and will fail until the server runs again. Start it, or switch back to the cloud.'))}">${esc(T('hub.models.endpointDown', 'Set as endpoint, but not running'))}</span> <code class="ml-url">${esc(m.active_url)}</code>`
                : `<span class="hub-badge ok">${esc(T('hub.models.inUse', 'In use'))}</span> <code class="ml-url">${esc(m.active_url)}</code>`);
        }
        if (!parts.length) parts.push(`<span class="hub-badge none">${esc(m.has_builtin === false ? T('hub.models.notConnected', 'Custom model (not connected)') : T('hub.models.cloud', 'Using cloud default'))}</span>`);
        if (d && d.target_unreachable) {
            parts.push(`<div class="hub-test-out error">${esc(d.target_error || T('hub.models.serverUnreachableDetail', 'The server running this model is shut down or unreachable. Start it again, or remove this entry.'))}</div>`);
        } else if (d && (d.status === 'failed' || d.status === 'missing') && d.error) {
            parts.push(`<div class="hub-test-out error">${esc(d.error)}</div>`);
        } else if (d && d.status !== 'stopped' && m.health && (m.health.state === 'down' || m.health.state === 'error') && m.health.error) {
            parts.push(`<div class="hub-test-out error">${esc(m.health.error)}</div>`);
        }
        return parts.join(' ');
    }

    const HFSTATE = {
        granted: ['ok', () => T('hub.models.hfGranted', 'Access granted')],
        pending: ['warn', () => T('hub.models.hfPending', 'Access requested, waiting for approval')],
        denied: ['error', () => T('hub.models.hfDenied', 'Accept the model terms on Hugging Face')],
        'no-token': ['warn', () => T('hub.models.hfNoToken', 'Needs a Hugging Face token')],
        error: ['error', () => T('hub.models.hfError', 'Could not check access')],
    };

    function needsHf(m) {
        const g = m.hf_gated && ((lib.data.hf || {}).models || {})[m.id];
        return !!g && g.state !== 'granted';
    }

    function gatedBadge(m) {
        const g = m.hf_gated && ((lib.data.hf || {}).models || {})[m.id];
        if (!g) return '';
        const [cls, label] = HFSTATE[g.state] || HFSTATE.error;
        const badge = `<span class="hub-badge ${cls}" title="${esc(g.detail || '')}">${esc(T('hub.models.gated', 'Gated'))}: ${esc(label())}</span>`;
        if (g.state === 'granted') {
            return `<div class="ml-gated">${badge} <a href="${esc(g.url)}" target="_blank" rel="noopener noreferrer" class="ml-muted">${esc(g.repo)} ↗</a></div>`;
        }
        const tokenUrl = (lib.data.hf || {}).token_url || 'https://huggingface.co/settings/tokens';
        const link = (u, t) => `<a href="${esc(u)}" target="_blank" rel="noopener noreferrer">${esc(t)}</a>`;
        const hasToken = g.state !== 'no-token';
        return `<div class="ml-gated">${badge}
            <ol class="ml-hfsteps">
                <li>${link(g.url, T('hub.models.hfStep1', 'Open {repo} on Hugging Face and accept its terms ↗', { repo: g.repo }))}</li>
                <li>${hasToken ? esc(T('hub.models.hfStep2done', 'Token linked.')) : link(tokenUrl, T('hub.models.hfStep2', 'Create a read token ↗')) + ' ' + esc(T('hub.models.hfStep2b', 'and paste it under “Hugging Face account” above.'))}</li>
                <li><button type="button" class="btn btn-secondary btn-sm" data-m-hf="check">${esc(T('hub.models.hfStep3', 'Check access'))}</button> ${esc(T('hub.models.hfStep3b', 'then download & deploy: Phonos pulls the weights and runs the container.'))}</li>
            </ol></div>`;
    }

    function renderHf() {
        const hf = lib.data.hf || {};
        const gated = Object.keys(hf.models || {}).length;
        const state = hf.token
            ? (hf.error ? `<span class="hub-badge error">${esc(hf.error)}</span>`
                : `<span class="hub-badge ok">${esc(T('hub.models.hfLinked', 'Linked'))}${hf.user ? ': ' + esc(hf.user) : ''}</span>`)
            : `<span class="hub-badge none">${esc(T('hub.models.hfNotLinked', 'Not linked'))}</span>`;
        $('ml-hf').innerHTML = `<div class="ml-hfrow">${state}
            <small class="ml-muted">${esc(T('hub.models.hfHelp', 'Some model weights are gated: you need a Hugging Face account, a read token, and to accept each model’s terms on its page. Phonos stores the token encrypted and only sends it to huggingface.co and to the model container you deploy.'))}</small></div>
            <div class="hub-inline ml-hfform">
                <input type="password" class="form-input hub-mono" id="ml-hf-token" placeholder="hf_…" autocomplete="off" aria-label="${esc(T('hub.models.hfToken', 'Hugging Face access token'))}">
                <button class="btn btn-primary btn-sm" data-m-hf="save">${esc(T('hub.models.hfSave', 'Link account'))}</button>
                ${hf.token ? `<button class="btn btn-secondary btn-sm" data-m-hf="check">${esc(T('hub.models.hfRecheck', 'Re-check access'))}</button>
                <button class="btn btn-danger btn-sm" data-m-hf="clear">${esc(T('hub.models.hfUnlink', 'Unlink'))}</button>` : ''}
                <a class="btn btn-secondary btn-sm" href="${esc(hf.token_url || 'https://huggingface.co/settings/tokens')}" target="_blank" rel="noopener noreferrer">${esc(T('hub.models.hfCreate', 'Create a token ↗'))}</a>
            </div>
            <div class="hub-test-out" id="ml-hf-out" hidden></div>
            ${gated ? `<small class="ml-muted">${esc(T('hub.models.hfGatedCount', '{n} model(s) in the library need this.', { n: gated }))}</small>` : ''}`;
    }

    async function hfAction(kind, btn) {
        const out = $('ml-hf-out');
        const show = (ok, msg) => { out.hidden = false; out.className = 'hub-test-out ' + (ok ? 'ok' : 'error'); out.textContent = msg; };
        if (kind === 'save') {
            const tok = $('ml-hf-token').value.trim();
            if (!tok) { show(false, T('hub.models.hfEnter', 'Paste your Hugging Face token first.')); return; }
        } else if (kind === 'clear') {
            if (!(await hubConfirm(T('hub.models.hfConfirmUnlink', 'Remove the stored Hugging Face token?'), { danger: true, ok: T('hub.models.hfUnlink', 'Unlink') }))) return;
        }
        await withButtonLoading(btn, async () => {
            try {
                if (kind === 'save') {
                    await post('/api/model-providers/huggingface', { api_key: $('ml-hf-token').value.trim() });
                } else if (kind === 'clear') {
                    await post('/api/model-providers/huggingface', { clear_key: true });
                }
                const r = await api('/api/admin/hf/status?fresh=1');
                lib.data.hf = r;
                renderHf(); renderModels();
                if (kind !== 'clear') {
                    $('ml-hf-out') && ((o) => { o.hidden = false; o.className = 'hub-test-out ' + (r.error || !r.token ? 'error' : 'ok'); o.textContent = r.error || (r.token ? T('hub.models.hfOk', 'Hugging Face accepted the token.') : T('hub.models.hfEnter', 'Paste your Hugging Face token first.')); })($('ml-hf-out'));
                }
            } catch (e) { show(false, e.message); }
        });
    }

    function renderCats() {
        const cats = lib.data.categories || {};
        const counts = {};
        (lib.data.models || []).forEach((m) => { counts[m.category] = (counts[m.category] || 0) + 1; });
        const sel = $('ml-cat');
        sel.innerHTML = `<option value="all">${esc(T('hub.models.allFamilies', 'All model families'))}</option>`
            + Object.keys(cats).filter((k) => counts[k]).map((k) => `<option value="${esc(k)}">${esc(T('hub.models.cat.' + k, cats[k]))} (${counts[k]})</option>`).join('');
        sel.value = lib.cat;
    }

    function renderModels() {
        const allModels = (lib.data && lib.data.models) || [];
        if (!allModels.length) {
            $('ml-count').textContent = '';
            renderModelsLoading();
            return;
        }
        const onlyOpen = $('ml-only-open').checked;
        const q = (lib.q || '').toLowerCase();
        const modelRank = (m) => {
            if (m.active_url || (m.deployment && m.deployment.status === 'running')) return 0;
            if (m.deployment) return 1;
            if ((m.fit_local || {}).level === 'good') return 2;
            return 3;
        };
        const list = allModels.filter((m) => (!onlyOpen || m.open)
            && (lib.cat === 'all' || m.category === lib.cat)
            && (!q || (m.name + ' ' + m.task + ' ' + m.id).toLowerCase().includes(q)))
            .sort((a, b) => modelRank(a) - modelRank(b));
        $('ml-count').textContent = T('hub.models.shown', '{n} of {total} models', { n: list.length, total: allModels.length });
        $('ml-grid').innerHTML = list.map((m) => {
            const [cls, label] = FIT[(m.fit_local || {}).level] || FIT.no;
            const d = m.deployment;
            const buttons = [];
            if (m.containers) {
                buttons.push(`<button class="btn btn-primary btn-sm" data-m-containers="model-${esc(m.id)}">${esc(T('hub.models.setupContainers', 'Set up in Containers'))}</button>`);
            }
            if (m.deployable && m.recipe_present) {
                buttons.push(m.job_id
                    ? `<button class="btn btn-primary btn-sm" data-m-job="${esc(m.job_id)}">${esc(T('hub.models.progress', 'Show progress'))}</button>`
                    : `<button class="btn btn-primary btn-sm" data-m-deploy="${esc(m.id)}"${needsHf(m) ? ` disabled title="${esc(T('hub.models.hfBlocked', 'Accept the terms on Hugging Face and link a token first.'))}"` : ''}>${esc(d ? T('hub.models.redeploy', 'Redeploy') : T('hub.models.deploy', 'Download & deploy'))}</button>`);
            }
            if (d && !m.job_id) {
                if (d.status !== 'missing') {
                    buttons.push(actionBtnHtml('btn btn-secondary btn-sm', `data-m-action="logs" data-m-id="${esc(m.id)}"`, T('hub.models.logs', 'Logs'), 'model:' + m.id + ':logs'));
                }
                if (d.status !== 'failed' && d.status !== 'missing') {
                    const verb = d.status === 'stopped' ? 'start' : 'stop';
                    buttons.push(actionBtnHtml('btn btn-secondary btn-sm', `data-m-action="${verb}" data-m-id="${esc(m.id)}"`, verb === 'start' ? T('hub.models.start', 'Start') : T('hub.models.stop', 'Stop'), 'model:' + m.id + ':' + verb));
                    if (verb === 'stop') buttons.push(actionBtnHtml('btn btn-secondary btn-sm', `data-m-action="restart" data-m-id="${esc(m.id)}"`, T('hub.models.restart', 'Restart'), 'model:' + m.id + ':restart'));
                }
                buttons.push(actionBtnHtml('btn btn-danger btn-sm', `data-m-action="remove" data-m-id="${esc(m.id)}"`, T('hub.models.remove', 'Remove'), 'model:' + m.id + ':remove'));
            }
            // The Start setting (manually / with Phonos / on a submitted job) is chosen in the Download & deploy
            // dialog (owner 2026-12-13: no separate Start button on the card).
            if (m.connectable) buttons.push(actionBtnHtml('btn btn-secondary btn-sm', `data-m-connect="${esc(m.id)}"`, T('hub.models.connect', 'Use existing server…'), 'model:' + m.id + ':use'));
            if (m.active_url) buttons.push(actionBtnHtml('btn btn-secondary btn-sm', `data-m-unuse="${esc(m.id)}"`, m.has_builtin === false ? T('hub.models.disconnect', 'Disconnect') : T('hub.models.useCloud', 'Back to cloud'), 'model:' + m.id + ':unuse'));
            const theme = cardTheme(m);
            const isLive = !!(m.active_url || (d && d.status === 'running'));
            const catLabel = T('hub.models.cat.' + m.category, (lib.data.categories || {})[m.category] || '');
            const gpuLabel = m.gpu === 'required'
                ? 'GPU ' + m.min_vram_gb + '+ GB'
                : (m.gpu === 'recommended' ? 'GPU ' + T('hub.models.recommended', 'recommended') : 'CPU');
            const ramLabel = 'RAM ' + m.min_ram_gb + ' GB';
            const diskLabel = m.disk_gb ? '~' + m.disk_gb + ' GB ' + T('hub.models.disk', 'disk') : '';
            const needsFull = [gpuLabel, ramLabel, diskLabel].filter(Boolean).join(' · ');
            const fitReason = (m.fit_local || {}).reason || '';
            return `<article class="ml-card${isLive ? ' ml-card--live' : ''}${m.deployable === false && !m.containers && !m.connectable ? ' ml-card--catalog' : ''}" data-model-id="${esc(m.id)}" style="--ml-c:${theme.c};--ml-c2:${theme.c2};--ml-g:${theme.g};">
                <svg class="ml-card-pattern" viewBox="0 0 100 100" preserveAspectRatio="xMaxYMin meet" aria-hidden="true">${theme.pattern}</svg>
                <div class="ml-card-tint" aria-hidden="true"></div>
                <div class="ml-card-body">
                    <div class="ml-card-top">
                        <span class="ml-chip">${esc(theme.abbr)}</span>
                        <span class="hub-badge ${cls}" title="${esc(fitReason)}">${esc(label())}</span>
                    </div>
                    <header class="ml-card-hero">
                        <div class="ml-card-icon" aria-hidden="true">
                            <svg width="26" height="26" viewBox="0 0 24 24" fill="none" stroke="white" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">${theme.icon}</svg>
                        </div>
                        <div class="ml-card-heading">
                            <h3>${esc(m.name)}</h3>
                            ${catLabel ? `<div class="ml-card-family">${esc(catLabel)}</div>` : ''}
                        </div>
                    </header>
                    <p class="ml-card-desc">${esc(m.task)}</p>
                    <div class="ml-pills">
                        <span class="ml-pill">
                            <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><rect x="4" y="4" width="16" height="16" rx="2"/><rect x="9" y="9" width="6" height="6"/><path d="M9 1v3M15 1v3M9 20v3M15 20v3M20 9h3M20 14h3M1 9h3M1 14h3"/></svg>
                            ${esc(gpuLabel)}
                        </span>
                        <span class="ml-pill">${esc(ramLabel)}</span>
                        ${diskLabel ? `<span class="ml-pill">${esc(diskLabel)}</span>` : ''}
                    </div>
                    <div class="ml-status">${statusBlock(m)}</div>
                    <div class="ml-specs">
                        <dl class="hub-kv ml-facts">
                            <dt>${esc(T('hub.models.license', 'License'))}</dt><dd>${esc(m.license)}${licenseBadges(m)}</dd>
                            <dt>${esc(T('hub.models.sourcesShort', 'Sources'))}</dt><dd>${sourceLinks(m) || '—'}</dd>
                            <dt>${esc(T('hub.models.weights', 'Weights'))}</dt><dd>${esc(m.weights)}${m.hf_url ? ` <a href="${esc(m.hf_url)}" target="_blank" rel="noopener noreferrer">${esc(T('hub.models.hfPage', 'Hugging Face page ↗'))}</a>` : ''}</dd>
                            <dt>${esc(T('hub.models.needs', 'Needs'))}</dt><dd>${esc(needsFull)}</dd>
                        </dl>
                        ${fitReason ? `<div class="ml-fit-reason">${esc(fitReason)}</div>` : ''}
                    </div>
                    ${gatedBadge(m)}
                    ${!m.deployable && m.status_note ? `<small class="ml-muted ml-note">${esc(m.status_note)}</small>` : ''}
                    <div class="hub-actions ml-card-actions">${buttons.join('')}</div>
                </div>
            </article>`;
        }).join('') || `<div class="hub-empty">—</div>`;
    }

    function renderFound() {
        const box = $('ml-found');
        if (lib.found === null) { box.innerHTML = `<div class="ml-loading ml-loading--inline" role="status" aria-live="polite">${BAR_CHART_SM_HTML}<span class="ml-loading-label">${esc(T('hub.models.scanning', 'Looking for running model servers…'))}</span></div>`; return; }
        if (!lib.found.length) { box.innerHTML = `<p class="hub-muted">${esc(T('hub.models.noneFound', 'No running model servers found on the known machines.'))}</p>`; return; }
        const options = (lib.data.models || []).map((m) => `<option value="${esc(m.id)}">${esc(m.name)}</option>`).join('');
        box.innerHTML = '<ul class="hub-list">' + lib.found.map((f, i) => {
            const m = f.model_id ? modelById(f.model_id) : null;
            const active = m && m.active_url && m.active_url.startsWith(f.base_url + '/');
            const dotCls = f.state === 'error' ? 'error' : (f.running === false || f.state === 'loading' ? 'warn' : 'ok');
            const stateTag = f.state === 'loading'
                ? ' <span class="hub-badge warn">Warming up…</span>'
                : (f.state === 'error' ? ' <span class="hub-badge error">Load error</span>' : '');
            const errNote = f.error ? `<br><small class="ml-bad">${esc(f.error)}</small>` : '';
            return `<li class="ml-foundrow">
                <span class="hub-dot ${dotCls}"></span>
                <span style="flex:1"><b>${esc(m ? m.name : T('hub.models.unknown', 'Unidentified server'))}</b>${stateTag} <code>${esc(f.base_url)}</code><br><small class="ml-muted">${esc(f.source)}</small>${errNote}</span>
                ${m ? '' : `<select class="form-select ml-pick" id="ml-pick-${i}">${options}</select>`}
                ${active ? `<span class="hub-badge ok">${esc(T('hub.models.inUse', 'In use'))}</span>`
                    : `<button class="btn btn-primary btn-sm" data-m-use="${i}">${esc(T('hub.models.use', 'Use'))}</button>`}
            </li>`;
        }).join('') + '</ul>';
    }

    async function refresh(isAuto) {
        // no-store: GET API answers carry "max-age=30", and this view must show a change (approval, opt-in, deploy) at once
        const first = !lib.data;
        lib.data = await api('/api/admin/models', { cache: 'no-store' });
        clearServerOffline();
        if (first && window.Hub.refreshLibraryTiles) window.Hub.refreshLibraryTiles();  // the Biotech tile has its numbers now
        renderDownloads();
        renderHardware();
        renderWorkerRequests();
        // Auto refresh re-draws the machine list only when it changed (a worker came online, paired, moved),
        // so a "Check" result someone is reading stays put.
        const sig = JSON.stringify([lib.data.remote_allow_internet, (lib.data.targets || []).map((t) => [t.id, t.name, t.docker_host,
            t.worker && t.worker.online, t.worker && t.worker.link_state])]);
        if (!isAuto || sig !== lib.targetsSig) renderTargets();
        lib.targetsSig = sig;
        if (!isAuto) renderHf();
        renderCats();
        renderModels();
    }

    async function scan(btn) {
        const targetBtn = btn && btn.nodeType === 1 ? btn : $('ml-scan-btn');
        await withButtonLoading(targetBtn, async () => {
            lib.found = null;
            renderFound();
            try { lib.found = (await post('/api/admin/models/scan')).found || []; } catch (e) { lib.found = []; toast(e.message, true); }
            renderFound();
        });
    }

    async function useServer(modelId, baseUrl, btn) {
        const m = modelById(modelId);
        if (!(await hubConfirm(T('hub.models.confirmUse', 'Send {model} job data (sequences, structures) to {url}?', { model: m ? m.name : modelId, url: baseUrl }), { ok: T('hub.models.use', 'Use') }))) return;
        await withButtonLoading(btn, async () => {
            try {
                const res = await post('/api/admin/models/' + encodeURIComponent(modelId) + '/use', { base_url: baseUrl });
                const restart = !!(res && res.restart_required);
                toast(restart
                    ? T('hub.models.nowUsed', 'Connected. Runnable now under Custom Models; built-in pages switch after a restart.')
                    : T('hub.models.nowUsedCustom', 'Connected. Ready to run under Custom Models.'));
                $('ml-restart').hidden = !restart;
                await refresh();
                renderFound();
            } catch (e) { toast(e.message, true); }
        }, 'model:' + modelId + ':use');
    }

    function licenseBadges(m) {
        const out = [];
        if (m.commercial_use === 'no') out.push(`<span class="hub-badge warn" title="${esc(T('hub.models.ncTip', 'Non-commercial terms: research use only.'))}">${esc(T('hub.models.nc', 'Non-commercial'))}</span>`);
        else if (m.commercial_use === 'unknown' || m.license_verify) out.push(`<span class="hub-badge" title="${esc(T('hub.models.verifyTip', 'Upstream terms are unclear. Read the model card before relying on this model.'))}">${esc(T('hub.models.verify', 'Verify terms'))}</span>`);
        if (m.license_copyleft) out.push(`<span class="hub-badge" title="${esc(T('hub.models.copyleftTip', 'Copyleft component (GPL family). Phonos only talks to it over HTTP.'))}">${esc(T('hub.models.copyleft', 'Copyleft'))}</span>`);
        if (m.requires_acceptance) out.push(`<span class="hub-badge" title="${esc(T('hub.models.acceptTip', 'An admin must accept the license terms before deploying.'))}">${esc(m.license_accepted && m.license_accepted.current ? T('hub.models.accepted', 'Terms accepted') : T('hub.models.needsAccept', 'Terms required'))}</span>`);
        const link = m.terms_url ? ` <a href="${esc(m.terms_url)}" target="_blank" rel="noopener noreferrer">${esc(T('hub.models.terms', 'Terms ↗'))}</a>` : '';
        return (out.length ? ' ' + out.join(' ') : '') + link;
    }

    const LINK_LABELS = [
        ['code', 'Code', 'hub.models.lnkCode'], ['code_license', 'Code license', 'hub.models.lnkCodeLic'],
        ['weights', 'Weights / model card', 'hub.models.lnkWeights'], ['weights_license', 'Weights license', 'hub.models.lnkWeightsLic'],
        ['terms', 'Terms of use', 'hub.models.lnkTerms'], ['paper', 'Paper', 'hub.models.lnkPaper'],
    ];

    function sourceLinks(m) {
        const l = m.links || {};
        return LINK_LABELS.filter(([k]) => l[k])
            .map(([k, label, key]) => `<a href="${esc(l[k])}" target="_blank" rel="noopener noreferrer">${esc(T(key, label))} ↗</a>`).join(' · ');
    }

    function licenseBlock(m) {
        const links = sourceLinks(m);
        const info = (links || m.notes || m.citation) ? `<fieldset class="ml-options"><legend>${esc(T('hub.models.sources', 'Original sources & terms'))}</legend>
            <p>${links}</p>
            ${m.citation ? `<p class="ml-muted">${esc(T('hub.models.cite', 'Please cite'))}: ${esc(m.citation)}</p>` : ''}
            ${m.notes ? `<p class="ml-muted">${esc(m.notes)}</p>` : ''}
            <p class="ml-muted">${esc(T('hub.models.relation', 'Phonos downloads this model from its upstream source at your request. You are responsible for complying with its license; Phonos’ own license covers only Phonos.'))}</p></fieldset>` : '';
        if (!m.requires_acceptance) return info;
        const done = m.license_accepted && m.license_accepted.current;
        return info + `<fieldset class="ml-options"><legend>${esc(T('hub.models.licenseTerms', 'License terms'))}</legend>
            <p class="ml-muted">${esc(m.license)}</p>
            <label class="hub-switch"><input type="checkbox" id="md-accept" ${done ? 'checked' : ''}><span><strong>${esc(T('hub.models.acceptLabel', 'I have read these terms and my use complies with them.'))}</strong>${done ? `<small class="ml-muted">${esc(T('hub.models.acceptedBy', 'Accepted by {who} on {when}.', { who: m.license_accepted.by, when: m.license_accepted.at }))}</small>` : ''}</span></label></fieldset>`;
    }

    // Deploy target picker: this server, paired Local Remote Workers (offline ones shown but not selectable),
    // then Docker machines added by address.
    function targetOptions(targets) {
        const opt = (t, label, disabled) => `<option value="${esc(t.id)}"${disabled ? ' disabled' : ''}>${esc(label)}</option>`;
        const local = targets.filter((t) => t.id === 'local');
        const workers = targets.filter((t) => t.kind === 'worker');
        const others = targets.filter((t) => t.id !== 'local' && t.kind !== 'worker' && t.kind !== 'fyrefly_cloud');
        let html = local.map((t) => opt(t, t.name)).join('');
        if (workers.length) {
            html += `<optgroup label="${esc(T('hub.models.remoteWorkers', 'Local Remote Workers'))}">` + workers.map((t) => {
                const w = t.worker || {};
                const d = w.docker || {};
                const hw = [d.gpu_runtime ? 'GPU' : 'CPU', d.ram_gb ? d.ram_gb + ' GB' : ''].filter(Boolean).join(', ');
                const via = w.link === 'tunnel' ? T('hub.models.viaTunnel', 'via Cloudflare Tunnel')
                    : (w.link === 'ssh' ? T('hub.cloud.via', 'cloud GPU via SSH') : t.address);
                let why = '';
                if (!w.online) why = T('hub.models.offline', 'offline');
                else if (w.link === 'ssh' && w.link_state === 'blocked') why = T('hub.models.internetNotAllowed', 'internet workers not allowed');
                else if (w.link === 'ssh' && w.link_state !== 'up') why = T('hub.cloud.linkNotUp', 'SSH link not up');
                else if (w.link === 'tunnel' && w.link_state === 'blocked') why = T('hub.models.internetNotAllowed', 'internet workers not allowed');
                else if (w.link === 'tunnel' && w.link_state !== 'up') why = T('hub.models.tunnelNotUp', 'tunnel not up');
                return opt(t, `${t.name} — ${via}${why ? ' · ' + why : (hw ? ` (${hw})` : '')}`, !usableWorker(w));
            }).join('') + '</optgroup>';
        }
        const cloudT = targets.filter((t) => t.kind === 'fyrefly_cloud');
        if (cloudT.length) {
            html += `<optgroup label="${esc(T('hub.ffc.title', 'FyreFly Cloud GPU'))}">` + cloudT.map((t) => opt(t,
                `${t.name} — ${T('hub.ffc.onDemand', 'on demand, spot, ≤ {p} $/h', { p: ((t.cloud || {}).max_price_per_hour || 3) })}`)).join('') + '</optgroup>';
        }
        if (others.length) {
            html += `<optgroup label="${esc(T('hub.models.dockerMachines', 'Docker machines'))}">`
                + others.map((t) => opt(t, `${t.name} — ${t.docker_host}`)).join('') + '</optgroup>';
        }
        return html;
    }

    function openDeploy(modelId) {
        const m = modelById(modelId);
        $('md-model').value = modelId;
        $('md-title-name').textContent = m.name;
        $('md-target').innerHTML = targetOptions(lib.data.targets || []);
        $('md-port').value = (m.deployment && m.deployment.port) || m.default_port;
        $('md-device').value = 'auto';
        $('md-lan').checked = !!(m.deployment && m.deployment.expose_lan);
        renderOptions(m);
        $('md-options').insertAdjacentHTML('beforeend', licenseBlock(m) + resourceBlock(m));
        $('md-info').textContent = T('hub.models.deployInfo', 'Downloads about {gb} GB (code, libraries, weights) onto the target machine. First start can take a long time.', { gb: m.disk_gb });
        $('mdeploy-err').classList.remove('show');
        syncDeployForm();
        $('m-deploy').hidden = false;
    }

    function resourceBlock(m) {
        const need = m.cpu_ram_gb || m.min_ram_gb || 4;
        const recGpu = m.recommended_gpu_ram_gb || 0;
        const cloudGpu = m.cloud_gpu_ram_gb || 0;
        const placeholder = recGpu
            ? T('hub.models.memAutoRec', 'Automatic (Recommended: {gb} GB for large complexes)', { gb: recGpu })
            : T('hub.models.memAuto', 'Automatic (about {gb} GB on CPU)', { gb: need });
        const recHint = recGpu
            ? `<small class="ml-muted" id="md-memory-rec" style="display:block;margin-top:4px">${esc(T('hub.models.memRecommendation', 'Recommendation: {gb} GB RAM for large complexes (1,000–2,000 residues) on GPU. Leave blank for automatic safe limit (cloud GPUs auto-allocate {cloud} GB) or set a custom value.', { gb: recGpu, cloud: cloudGpu || recGpu }))} <button type="button" class="btn btn-secondary btn-sm" style="margin-left:6px;padding:1px 8px;font-size:11px" onclick="document.getElementById('md-memory').value=${Number(recGpu)}">${esc(T('hub.models.useRec', 'Use {gb} GB', { gb: recGpu }))}</button></small>`
            : '';
        return `<fieldset class="ml-options"><legend>${esc(T('hub.models.resources', 'Resources and safety'))}</legend>
            <div class="aa-field hub-field"><label class="form-label" for="md-memory">${esc(T('hub.models.memLimit', 'Memory limit (GB)'))}</label>
            <input type="number" class="form-input" id="md-memory" min="1" max="2048" step="1" placeholder="${esc(placeholder)}">
            ${recHint}
            <small class="ml-muted">${esc(T('hub.models.memHelp', 'The container can never use more than this, and never swap. Phonos keeps part of the machine’s RAM free for the system and refuses a model that does not fit, instead of letting it freeze the computer.'))}</small></div>
            </fieldset>${deployStartBlock(m)}`;
    }

    // The Start setting is chosen in the deploy dialog too (owner 2026-12-13), with the same three choices as
    // the card's "Start: …" button. "When a job is submitted" starts the model on the target it is deployed to.
    function deployStartBlock(m) {
        const d = m.deployment;
        const c = odCfg(m.id) || {};
        const mode = odCfg(m.id) ? 'job' : (d && d.autostart ? 'phonos' : 'manual');
        const def = (od.data || {}).default_idle_minutes || 15;
        const radio = (v, label) => `<label><input type="radio" name="md-start" value="${v}"${mode === v ? ' checked' : ''}> ${esc(label)}</label>`;
        return `<fieldset class="ml-options ml-deploy-start"><legend>${esc(T('hub.models.startTitle', 'When does this model start?'))}</legend>
            ${radio('manual', T('hub.models.smManual', 'Manually (Start button)'))}
            ${radio('phonos', T('hub.models.smPhonos', 'With Phonos (autostart)'))}
            ${radio('job', T('hub.models.smJob', 'When a job is submitted — always listed for users, stopped again after idle'))}
            <div class="ml-start-job">
                <label>${esc(T('hub.od.idle', 'Stop after idle (min)'))} <input class="form-input" type="number" min="1" max="1440" id="md-sm-idle" value="${esc(c.idle_minutes || '')}" placeholder="${esc(def)}"></label>
                <label>${esc(T('hub.od.timeout', 'Start timeout (min)'))} <input class="form-input" type="number" min="1" max="180" id="md-sm-timeout" value="${esc(c.start_timeout_min || '')}" placeholder="20"></label>
                <label class="ml-start-check"><input type="checkbox" id="md-sm-build"${c.deploy_if_missing ? ' checked' : ''}> ${esc(T('hub.od.buildHelp', 'Build it there first if it is not deployed (can take a while)'))}</label>
            </div>
            <small class="ml-muted">${esc(T('hub.models.startDeployHelp', 'Manually is the default: a heavy model then only runs when you start it.'))}</small></fieldset>`;
    }

    // After a deploy was accepted: store the chosen Start setting (autostart went with the deploy request).
    async function saveDeployStart(id, mode, target) {
        if (mode === 'job') {
            await api('/api/admin/model-ondemand', { method: 'PUT', body: JSON.stringify({ models: { [id]: {
                target,
                idle_minutes: Number(($('md-sm-idle') || {}).value || 0),
                start_timeout_min: Number(($('md-sm-timeout') || {}).value || 0),
                deploy_if_missing: !!($('md-sm-build') && $('md-sm-build').checked) } } }) });
        } else if (odCfg(id)) {
            await api('/api/admin/model-ondemand', { method: 'PUT', body: JSON.stringify({ models: { [id]: null } }) });
        }
        await loadOndemand();
    }

    function renderOptions(m) {
        const saved = (m.deployment && m.deployment.options) || {};
        const opts = m.options || [];
        $('md-options').innerHTML = opts.length ? `<fieldset class="ml-options"><legend>${esc(T('hub.models.options', 'Model settings'))}</legend>`
            + opts.map((o) => {
                const v = saved[o.key] !== undefined ? saved[o.key] : o.default;
                const id = 'mo-' + o.key;
                const help = (o.help ? `<small class="${o.leaves ? 'ml-bad' : 'ml-muted'}">${esc(o.help)}</small>` : '');
                if (o.type === 'bool') return `<label class="hub-switch"><input type="checkbox" id="${id}" data-opt="${esc(o.key)}" ${v ? 'checked' : ''}><span><strong>${esc(o.label)}</strong>${help}</span></label>`;
                if (o.type === 'choice') return `<div class="aa-field hub-field"><label class="form-label" for="${id}">${esc(o.label)}</label><select class="form-select" id="${id}" data-opt="${esc(o.key)}">${o.choices.map((c) => `<option ${String(c) === String(v) ? 'selected' : ''}>${esc(c)}</option>`).join('')}</select>${help}</div>`;
                if (o.type === 'text') return `<div class="aa-field hub-field"><label class="form-label" for="${id}">${esc(o.label)}</label><input type="${o.format === 'hf_repo' ? 'text' : 'url'}" class="form-input hub-mono" id="${id}" data-opt="${esc(o.key)}" value="${esc(v || '')}" placeholder="${esc(o.placeholder || 'http://host.docker.internal:8120')}">${help}${o.key === 'msa_url' ? ` <button type="button" class="btn btn-secondary btn-sm" data-m-containers="colabfold-db">${esc(T('hub.models.setupDb', 'Set up the ColabFold database'))}</button>` : ''}</div>`;
                return `<div class="aa-field hub-field"><label class="form-label" for="${id}">${esc(o.label)}</label><input type="number" class="form-input" id="${id}" data-opt="${esc(o.key)}" value="${esc(v)}" min="${esc(o.min)}" max="${esc(o.max)}">${help}</div>`;
            }).join('') + '</fieldset>' : '';
    }

    function readOptions() {
        const out = {};
        document.querySelectorAll('#md-options [data-opt]').forEach((el) => { out[el.dataset.opt] = el.type === 'checkbox' ? el.checked : el.value; });
        return out;
    }

    function syncDeployForm() {
        const remote = $('md-target').value !== 'local';
        const tgt = (lib.data.targets || []).find((t) => t.id === $('md-target').value) || {};
        // Docker machines need the LAN port; a Local Remote Worker keeps the model on its localhost and Phonos
        // reaches it through the encrypted link, so "Expose to LAN" does not apply there.
        if (tgt.kind === 'worker') $('md-lan').checked = false;
        else if (remote) $('md-lan').checked = true;
        $('md-lan').disabled = remote;
        const m = modelById($('md-model').value);
        const warn = !remote && m && (m.fit_local || {}).level !== 'good';
        $('md-fit').hidden = !warn;
        $('md-fit').textContent = warn ? (m.fit_local || {}).reason : '';
    }

    async function submitDeploy(e) {
        e.preventDefault();
        const id = $('md-model').value;
        const device = $('md-device').value;
        const accept = !!($('md-accept') && $('md-accept').checked);
        const mm = modelById(id);
        if (mm && mm.requires_acceptance && !accept) {
            $('mdeploy-err').textContent = T('hub.models.acceptFirst', 'Accept the license terms to continue.');
            $('mdeploy-err').classList.add('show');
            return;
        }
        const startMode = (document.querySelector('#f-deploy input[name="md-start"]:checked') || {}).value || 'manual';
        const target = $('md-target').value;
        if (startMode === 'job' && od.data && !(od.data.targets || []).some((t) => t.id === target)) {
            $('mdeploy-err').textContent = T('hub.models.startJobTarget', 'This machine cannot start the model on a submitted job. Choose another start setting or machine.');
            $('mdeploy-err').classList.add('show');
            return;
        }
        const submitBtn = e.target && e.target.querySelector('button[type="submit"]');
        await withButtonLoading(submitBtn, async () => {
            try {
                const r = await post('/api/admin/models/' + encodeURIComponent(id) + '/deploy', {
                    target,
                    expose_lan: $('md-lan').checked,
                    port: Number($('md-port').value),
                    gpu: device === 'auto' ? 'auto' : device === 'gpu',
                    options: readOptions(),
                    accept_license: accept,
                    memory_gb: $('md-memory') && $('md-memory').value ? Number($('md-memory').value) : null,
                    autostart: startMode === 'phonos',
                    start: startMode,
                });
                try { await saveDeployStart(id, startMode, target); } catch (err) {
                    toast(T('hub.models.startNotSaved', 'Deploy started, but the start setting was not saved: {msg}', { msg: err.message }), true);
                }
                $('m-deploy').hidden = true;
                await refresh();
                watchJob(r.job_id);
            } catch (err) {
                $('mdeploy-err').textContent = err.message;
                $('mdeploy-err').classList.add('show');
            }
        });
    }

    function showLog(title, text) {
        $('ml-log-title').textContent = title;
        const pre = $('ml-log');
        const atEnd = pre.scrollTop + pre.clientHeight >= pre.scrollHeight - 20;
        pre.textContent = text;
        $('d-modellog').hidden = false;
        if (atEnd) pre.scrollTop = pre.scrollHeight;
    }

    function stopWatching() { clearTimeout(lib.jobTimer); lib.jobTimer = null; }

    async function watchJob(jobId) {
        stopWatching();
        try {
            const { job } = await api('/api/admin/models/jobs/' + encodeURIComponent(jobId));
            clearServerOffline();
            showLog(job.model_id + ' · ' + job.step, (job.log || []).join('\n'));
            if (job.state === 'running' || job.state === 'queued') {
                lib.jobTimer = setTimeout(() => watchJob(jobId), 2500);
            } else {
                if (job.state === 'done') { $('ml-restart').hidden = false; toast(T('hub.models.ready', 'Model is ready.')); }
                else toast(T('hub.models.failed', 'Deploy failed'), true);
                refresh();
            }
        } catch (e) {
            if (e && e.offline) {
                setServerOffline(e);
                const pre = $('ml-log');
                const prev = pre ? pre.textContent : '';
                const note = T('hub.models.watchReconnecting', 'Connection to Phonos server lost (it may be restarting or shut down). Retrying…');
                showLog(T('hub.models.reconnecting', 'Reconnecting…'), prev ? (prev.includes(note) ? prev : prev + '\n\n' + note) : note);
                lib.jobTimer = setTimeout(() => watchJob(jobId), 4000);
                return;
            }
            toast(e.message, true);
            if (e && e.status === 404) refresh().catch(() => {});
        }
    }

    async function containerAction(id, action, btn) {
        if (action === 'remove' && !(await hubConfirm(T('hub.models.confirmRemove', 'Remove this model container and delete its downloaded weights? A redeploy downloads them again.'), { danger: true, ok: T('hub.models.remove', 'Remove') }))) return;
        const liveBtn = () => (btn && btn.isConnected ? btn : document.querySelector(`#ml-grid button[data-m-action="${CSS.escape(action)}"][data-m-id="${CSS.escape(id)}"]`));
        let forceRemovePrompt = null;
        await withButtonLoading(liveBtn(), async () => {
            try {
                const r = await post('/api/admin/models/' + encodeURIComponent(id) + '/action', { action });
                if (action === 'logs') showLog(id + ' · ' + T('hub.models.logs', 'Logs'), r.logs || '—');
                else { toast(r.detail || 'OK'); if (action === 'remove') $('ml-restart').hidden = false; await refresh(); }
            } catch (e) {
                if (e && e.offline) setServerOffline(e);
                if (action === 'remove' && e && e.data && e.data.can_force_remove) {
                    forceRemovePrompt = e.message;
                } else {
                    toast(e.message, true);
                }
            }
        }, 'model:' + id + ':' + action);
        if (forceRemovePrompt) {
            const forceOk = await hubConfirm(
                forceRemovePrompt + '\n\n' + T('hub.models.forceRemoveAsk', 'The server running this model appears to be shut down or unreachable. Remove this model from Phonos anyway? (If the container still exists when that server comes back online, remove it manually.)'),
                { danger: true, ok: T('hub.models.forceRemoveOk', 'Remove from Phonos anyway') }
            );
            if (!forceOk) return;
            await withButtonLoading(liveBtn(), async () => {
                try {
                    const r = await post('/api/admin/models/' + encodeURIComponent(id) + '/action', { action: 'remove', force: true });
                    toast(r.detail || T('hub.models.removed', 'Removed.'));
                    $('ml-restart').hidden = false;
                    await refresh();
                } catch (err) {
                    if (err && err.offline) setServerOffline(err);
                    toast(err.message, true);
                }
            }, 'model:' + id + ':remove');
        }
    }

    /* ---------- Start setting per model: manually / with Phonos / when a job is submitted ---------- */
    function odCfg(id) {
        const row = ((od.data || {}).models || []).find((x) => x.id === id);
        return row ? row.on_demand : null;
    }

    async function unuseServer(id, btn) {
        await withButtonLoading(btn, async () => {
            try {
                const res = await post('/api/admin/models/' + encodeURIComponent(id) + '/unuse');
                $('ml-restart').hidden = !(res && res.restart_required);
                await refresh();
                renderFound();
            } catch (err) { toast(err.message, true); }
        }, 'model:' + id + ':unuse');
    }

    async function checkTarget(id, btn) {
        await withButtonLoading(btn, async () => {
            const state = $('ml-tstate-' + id);
            state.textContent = T('hub.keys.testing', 'Testing…');
            try {
                const d = (await post('/api/admin/model-targets/' + encodeURIComponent(id) + '/check')).docker;
                $('ml-tdot-' + id).className = 'hub-dot ' + (d.available ? 'ok' : 'error');
                state.textContent = d.available
                    ? `Docker ${d.server_version} · ${d.cpus} CPUs · ${d.ram_gb} GB RAM · ${d.gpu_runtime ? 'NVIDIA GPU runtime' : T('hub.models.cpuOnly', 'CPU only')}`
                    : d.detail;
            } catch (e) { state.textContent = e.message; }
        });
    }

    /* ---------------- Cloud GPUs: VMs Phonos sets up over SSH and pairs as Remote Workers ---------------- */
    const cloud = { data: null, logCid: null, logNext: 0, logTimer: null };
    const CLOUD_DOT = { ready: 'ok', error: 'error' };

    async function loadCloud() {
        const list = $('ml-cloud-list');
        if (!list) return;
        try {
            cloud.data = await api('/api/admin/cloud-gpus');
            renderCloud();
        } catch (e) {
            list.innerHTML = `<li class="ml-cloud-empty">${esc(e.message)}</li>`;
        }
    }

    function cloudSummary(c) {
        const sc = c.scan || {};
        const gpus = (sc.gpus || []).map((g) => `${g.name}${g.vram_gb ? ' ' + g.vram_gb + ' GB' : ''}`);
        const parts = [];
        if (gpus.length) parts.push(gpus.join(', '));
        else if ((sc.nvidia_pci || []).length) parts.push(T('hub.cloud.gpuNoDriver', 'NVIDIA GPU (driver not installed yet)'));
        if (sc.os) parts.push(sc.os);
        return parts.join(' · ');
    }

    function cloudStateText(c) {
        if (c.state === 'ready') {
            const w = c.worker || {};
            if (!c.allow_internet) return T('hub.cloud.blocked', 'Cloud GPU, but remote workers over the internet are not allowed (switch above).');
            if (!['up', 'elsewhere'].includes((c.link || {}).state)) return T('hub.cloud.linkDown', 'SSH link is down; Phonos reconnects by itself.') + ((c.link || {}).error ? ' (' + c.link.error + ')' : '');
            if (!w.online) return T('hub.cloud.noHeartbeat', 'Worker not reporting (last heartbeat {ago}).', { ago: ago(w.last_seen_ago) });
            return T('hub.cloud.readyText', 'Ready: pick it under "Run on" when you deploy a model.');
        }
        if (c.state === 'error') return c.error || c.state_label;
        return c.busy ? `${c.state_label}…` : c.state_label;
    }

    function renderCloud() {
        const list = $('ml-cloud-list');
        if (!list || !cloud.data) return;
        const items = cloud.data.items || [];
        if (!items.length) {
            list.innerHTML = `<li class="ml-cloud-empty">${esc(T('hub.cloud.none', 'No cloud GPU yet.'))}</li>`;
            return;
        }
        list.innerHTML = items.map((c) => {
            const linkUp = ['up', 'elsewhere'].includes((c.link || {}).state);
            const dot = c.state === 'ready' ? (linkUp && (c.worker || {}).online ? 'ok' : 'warn') : (CLOUD_DOT[c.state] || 'warn');
            const sum = cloudSummary(c);
            return `<li class="ml-cloud-item">
                <span class="hub-dot ${dot}"></span>
                <span style="flex:1;min-width:0"><b>${esc(c.name)}</b> <small class="hub-mono">${esc(c.user)}@${esc(c.host)}${Number(c.port) !== 22 ? ':' + esc(c.port) : ''}</small>
                ${sum ? `<br><small class="ml-muted">${esc(sum)}</small>` : ''}
                <br><small class="${c.state === 'error' ? 'ml-bad' : 'ml-muted'}">${esc(cloudStateText(c))}</small></span>
                <span class="ml-cloud-actions">
                    <button type="button" class="btn btn-secondary btn-sm" data-c-log="${esc(c.id)}">${esc(c.busy ? T('hub.cloud.progress', 'Progress') : T('hub.cloud.log', 'Log'))}</button>
                    ${c.busy ? '' : `<button type="button" class="btn btn-secondary btn-sm" data-c-setup="${esc(c.id)}">${esc(c.state === 'ready' ? T('hub.cloud.recheck', 'Check & update') : T('hub.cloud.retry', 'Run the setup again'))}</button>`}
                    ${c.busy ? '' : `<button type="button" class="btn btn-secondary btn-sm" data-c-edit="${esc(c.id)}">${esc(T('hub.cloud.edit', 'New address'))}</button>`}
                    ${c.state === 'ready' && !linkUp && c.allow_internet ? `<button type="button" class="btn btn-secondary btn-sm" data-c-reconnect="${esc(c.id)}">${esc(T('hub.cloud.reconnect', 'Reconnect'))}</button>` : ''}
                    ${c.busy ? '' : `<button type="button" class="btn btn-danger btn-sm" data-c-remove="${esc(c.id)}" aria-label="${esc(T('hub.models.remove', 'Remove'))} ${esc(c.name)}">✕</button>`}
                </span>
            </li>`;
        }).join('');
    }

    function syncCloudInternet() {
        const on = !!(cloud.data && cloud.data.allow_internet);
        $('mc-internet').hidden = on;
        $('mcg-submit').disabled = !on;
    }

    function openCloudAdd() {
        const id = (cloud.data && cloud.data.identity) || {};
        if (id.ssh_available === false) { toast(T('hub.cloud.noSsh', 'The OpenSSH client (ssh) is not installed on the Phonos server.'), true); return; }
        $('mc-pubkey').textContent = id.public_key || '';
        $('mc-user-show').textContent = id.username || 'phonos';
        $('mc-cloudinit').textContent = id.cloud_init || '';
        $('mcg-err').textContent = '';
        $('f-cloud').reset();
        $('mc-user').value = id.username || 'phonos';
        syncCloudInternet();
        window.Hub.openModal('m-cloud');
        setTimeout(() => $('mc-host').focus(), 30);
    }

    async function submitCloud(e) {
        e.preventDefault();
        $('mcg-err').textContent = '';
        const btn = $('mcg-submit');
        btn.disabled = true;
        try {
            const r = await post('/api/admin/cloud-gpus', {
                host: $('mc-host').value.trim(), name: $('mcg-name').value.trim(),
                user: $('mc-user').value.trim() || 'phonos', port: Number($('mcg-port').value) || 22,
            });
            window.Hub.closeModal('m-cloud');
            if (!r.started && r.message) toast(r.message, true);
            await loadCloud();
            openCloudLog(r.item.id);
        } catch (err) {
            $('mcg-err').textContent = err.message;
        } finally {
            btn.disabled = false;
            syncCloudInternet();
        }
    }

    async function copyFrom(id, btn) {
        const text = ($(id).textContent || '').trim();
        try {
            await navigator.clipboard.writeText(text);
        } catch (e) {
            const r = document.createRange();
            r.selectNodeContents($(id));
            const sel = window.getSelection();
            sel.removeAllRanges();
            sel.addRange(r);
            document.execCommand('copy');
        }
        const old = btn.textContent;
        btn.textContent = T('hub.cloud.copied', 'Copied');
        setTimeout(() => { btn.textContent = old; }, 1400);
    }

    function stopCloudLog() { clearTimeout(cloud.logTimer); cloud.logTimer = null; }

    function openCloudLog(cid) {
        stopCloudLog();
        cloud.logCid = cid;
        cloud.logNext = 0;
        $('mcl-log').innerHTML = '';
        $('mcl-err').hidden = true;
        $('mcl-trust').hidden = true;
        $('mcl-retry').hidden = true;
        window.Hub.openModal('m-cloudlog');
        pollCloudLog();
    }

    async function pollCloudLog() {
        const cid = cloud.logCid;
        if (!cid || $('m-cloudlog').hidden) { stopCloudLog(); return; }
        let r;
        try {
            r = await api('/api/admin/cloud-gpus/' + encodeURIComponent(cid) + '/log?since=' + cloud.logNext);
        } catch (e) {
            $('mcl-err').hidden = false;
            $('mcl-err').textContent = e.message;
            stopCloudLog();
            return;
        }
        if (cid !== cloud.logCid) return;
        const box = $('mcl-log');
        const atEnd = box.scrollTop + box.clientHeight >= box.scrollHeight - 24;
        for (const ln of r.lines || []) {
            const div = document.createElement('div');
            div.className = 'lv-' + (ln.level || 'info');
            const t = new Date((ln.t || 0) * 1000);
            div.textContent = `${t.toLocaleTimeString()}  ${ln.line}`;
            box.appendChild(div);
        }
        cloud.logNext = r.next || cloud.logNext;
        if (atEnd) box.scrollTop = box.scrollHeight;
        const c = r.item || {};
        $('mcl-name').textContent = c.name || '';
        $('mcl-state').textContent = c.state_label || '';
        $('mcl-step').textContent = c.busy && c.step && c.step !== c.state_label ? c.step : '';
        $('mcl-dot').className = 'hub-dot ' + (c.state === 'ready' ? 'ok' : (c.state === 'error' ? 'error' : 'warn'));
        $('mcl-fp').textContent = c.fingerprint ? T('hub.cloud.fingerprint', 'Host key: {fp}', { fp: c.fingerprint }) : '';
        const failed = c.state === 'error';
        $('mcl-err').hidden = !failed;
        if (failed) $('mcl-err').textContent = c.error || '';
        $('mcl-retry').hidden = c.busy || c.state === 'new';
        $('mcl-trust').hidden = !(failed && /host key changed/i.test(c.error || ''));
        if (c.busy || c.state === 'new') {
            cloud.logTimer = setTimeout(pollCloudLog, 1500);
        } else {
            stopCloudLog();
            loadCloud();
            if (c.state === 'ready') refresh(true).catch(() => {});
        }
    }

    async function cloudSetup(cid, trust, btn) {
        await withButtonLoading(btn, async () => {
            try {
                await post('/api/admin/cloud-gpus/' + encodeURIComponent(cid) + '/setup', { trust_new_host_key: !!trust });
                await loadCloud();
                openCloudLog(cid);
            } catch (e) { toast(e.message, true); }
        });
    }

    function cloudById(cid) { return ((cloud.data && cloud.data.items) || []).find((c) => c.id === cid) || {}; }

    async function cloudEdit(cid) {
        const c = cloudById(cid);
        const host = await hubPrompt(T('hub.cloud.editPrompt', 'New public IP address or host name of {name} (a spot VM may come back on a new address):', { name: c.name || '' }),
            c.host || '', { ok: T('common.save', 'Save') });
        if (!host || host.trim() === c.host) return;
        try {
            await api('/api/admin/cloud-gpus/' + encodeURIComponent(cid), { method: 'PATCH', body: JSON.stringify({ host: host.trim() }) });
            toast(T('hub.cloud.edited', 'Address changed. Phonos reconnects to it now.'));
            await loadCloud();
        } catch (e) { toast(e.message, true); }
    }

    async function cloudRemove(cid, btn) {
        const c = cloudById(cid);
        const ok = await hubConfirm(T('hub.cloud.removeConfirm', 'Remove {name}? Phonos uninstalls the worker on the VM, removes it as deploy target and closes the SSH link. The VM itself keeps running at your provider: stop or delete it there.', { name: c.name || '' }),
            { danger: true, ok: T('hub.models.remove', 'Remove') });
        if (!ok) return;
        await withButtonLoading(btn, async () => {
            try {
                const r = await api('/api/admin/cloud-gpus/' + encodeURIComponent(cid), { method: 'DELETE' });
                toast(T('hub.cloud.removed', 'Cloud GPU removed.') + (r.note ? ' (' + r.note + ')' : ''));
                await loadCloud();
                await refresh(true);
            } catch (e) { toast(e.message, true); }
        });
    }

    async function cloudReconnect(cid, btn) {
        await withButtonLoading(btn, async () => {
            try {
                await post('/api/admin/cloud-gpus/' + encodeURIComponent(cid) + '/reconnect');
                toast(T('hub.cloud.reconnecting', 'Reconnecting the SSH link…'));
                setTimeout(loadCloud, 5000);
            } catch (e) { toast(e.message, true); }
        });
    }

    function wireCloud() {
        const add = $('ml-cloud-add');
        if (add && !add.dataset.wired) {
            add.dataset.wired = '1';
            add.addEventListener('click', openCloudAdd);
        }
        const form = $('f-cloud');
        if (form && !form.dataset.wired) {
            form.dataset.wired = '1';
            form.addEventListener('submit', submitCloud);
            $('m-cloud').addEventListener('click', (e) => {
                const b = e.target.closest('button[data-copy]');
                if (b) copyFrom(b.dataset.copy, b);
            });
            $('mc-allow').addEventListener('click', async () => {
                await setAllowInternet(true);
                await loadCloud();
                syncCloudInternet();
            });
        }
        const logDlg = $('m-cloudlog');
        if (logDlg && !logDlg.dataset.wired) {
            logDlg.dataset.wired = '1';
            $('mcl-retry').addEventListener('click', () => cloudSetup(cloud.logCid, false));
            $('mcl-trust').addEventListener('click', async () => {
                const ok = await hubConfirm(T('hub.cloud.trustConfirm', 'Only trust the new host key if you recreated or reinstalled this VM. Otherwise someone may be intercepting the connection.'),
                    { danger: true, ok: T('hub.cloud.trust', 'Trust and retry') });
                if (ok) cloudSetup(cloud.logCid, true);
            });
        }
    }

    /* ---------------- FyreFly Cloud GPU: use it (API key) and, on the relay, keys / GPUs / limits ---------------- */
    const ffc = { conn: null, relay: null, usage: null };
    const money = (v) => '$' + Number(v || 0).toFixed(2);

    async function loadFfc() {
        if (!$('ffc-status')) return;
        try {
            ffc.conn = await api('/api/admin/fyrefly-cloud/connection');
            renderFfcConn();
            loadFfcUsage();
            loadFfcBackends();
            loadFfcAutostart();
        } catch (e) { $('ffc-status').textContent = e.message; }
        try {
            ffc.relay = await api('/api/admin/fyrefly-cloud');
            const r = ffc.relay || {};
            // Every admin on the local network can read this endpoint; only a server that is set up as a relay
            // (Nebius credentials, or accounts/keys it already serves) gets the card.
            const isRelay = !r.nebius_problem || (r.keys || []).length > 0 || (r.settings || {}).enabled;
            $('ffc-relay').hidden = !isRelay;
            if (isRelay) renderFfcRelay();
        } catch (e) {
            $('ffc-relay').hidden = true;  // not on the local network, or not the relay: nothing to show
        }
    }

    // The connection form exists twice: Model Library card (prefix "ffc") and Settings → API Keys (prefix "kffc").
    function renderFfcConn() {
        const c = ffc.conn || {};
        const a = c.account || {};
        for (const p of ['ffc', 'kffc']) {
            if (!$(p + '-status')) continue;
            const dflt = (c.presets || {}).default || '';
            $(p + '-url').placeholder = dflt;
            if (document.activeElement !== $(p + '-url')) $(p + '-url').value = c.url || dflt;
            $(p + '-disconnect').hidden = !c.connected;
            $(p + '-key').placeholder = c.connected ? (c.key_hint || 'ffc_…') + ' ' + T('hub.ffc.replace', '(enter a new key to replace it)') : 'ffc_…';
            $(p + '-status').innerHTML = c.connected
                ? `<span class="hub-dot ok"></span> ${esc(T('hub.ffc.connected', 'Connected as "{name}". Budget {spent} of {budget} used.', { name: a.name || '?', spent: money(a.spent_usd), budget: money(a.budget_usd) }))}`
                : `<span class="hub-dot"></span> ${esc(T('hub.ffc.notConnected', 'Not connected.'))}`;
        }
        document.dispatchEvent(new CustomEvent('ffc:rendered'));
    }

    async function ffcConnect(e) {
        e.preventDefault();
        const p = e.target.id === 'f-kffc' ? 'kffc' : 'ffc';
        const key = $(p + '-key').value.trim();
        if (!key) { toast(T('hub.ffc.needKey', 'Enter your FyreFly Cloud API key.'), true); return; }
        const btn = e.target.querySelector('button[type="submit"]');
        await withButtonLoading(btn, async () => {
            try {
                ffc.conn = await api('/api/admin/fyrefly-cloud/connection', { method: 'PUT', body: JSON.stringify({ url: $(p + '-url').value.trim(), key }) });
                $(p + '-key').value = '';
                renderFfcConn();
                loadFfcUsage();
                loadFfcBackends();
                loadFfcAutostart();
                document.dispatchEvent(new CustomEvent('ffc:changed'));
                toast(T('hub.ffc.ok', 'FyreFly Cloud connected. Pick "FyreFly Cloud GPU" under "Run on" when you deploy a model.'));
                if (lib.data) await refresh(true);
            } catch (err) { toast(err.message, true); }
        });
    }

    async function ffcDisconnect(e) {
        if (!(await hubConfirm(T('hub.ffc.disconnectConfirm', 'Disconnect FyreFly Cloud? Models deployed there go back to their default endpoint.'), { danger: true, ok: T('hub.ffc.disconnect', 'Disconnect') }))) return;
        const btn = e && e.currentTarget && e.currentTarget.nodeType === 1 ? e.currentTarget : null;
        await withButtonLoading(btn, async () => {
            try {
                await api('/api/admin/fyrefly-cloud/connection', { method: 'DELETE' });
                ffc.conn = await api('/api/admin/fyrefly-cloud/connection');
                renderFfcConn();
                loadFfcUsage();
                loadFfcBackends();
                loadFfcAutostart();
                document.dispatchEvent(new CustomEvent('ffc:changed'));
                if (lib.data) await refresh(true);
            } catch (err) { toast(err.message, true); }
        });
    }

    async function loadFfcKeyCard() {
        const f = $('f-kffc');
        if (!f) return;
        if (!f.dataset.wired) {
            f.dataset.wired = '1';
            f.addEventListener('submit', ffcConnect);
            $('kffc-disconnect').addEventListener('click', ffcDisconnect);
        }
        try {
            ffc.conn = await api('/api/admin/fyrefly-cloud/connection');
            renderFfcConn();
        } catch (e) { $('kffc-status').textContent = e.message; }
    }

    /* Relay side (this server rents the GPUs): a summary here; keys, accounts and costs live in the console. */
    function renderFfcRelay() {
        const r = ffc.relay || {};
        const st = r.settings || {};
        const vms = r.vms || [];
        const alerts = (r.alerts || []).length;
        const activeKeys = (r.keys || []).filter((k) => k.status === 'active' || k.status === 'rotating').length;
        $('ffc-relay-body').innerHTML = `
            <h4 style="margin:14px 0 4px">${esc(T('hub.ffc.relayTitle', 'This server is a FyreFly Cloud relay'))}</h4>
            ${r.nebius_problem ? `<p class="ml-bad">${esc(r.nebius_problem)}</p>` : ''}
            <p class="hub-muted">${esc(T('hub.ffc.relaySummary', 'Pool {state} · {gpus} GPUs running · {keys} active keys · this month {month} · today {today}', {
                state: st.enabled ? T('hub.ffc.on', 'on') : T('hub.ffc.off', 'off'), gpus: vms.length, keys: activeKeys,
                month: money(r.month_cost_usd), today: money(r.spend_today_usd) }))}${alerts ? ` · <strong>${esc(T('hub.ffc.alerts', '{n} open alerts', { n: alerts }))}</strong>` : ''}</p>
            <a class="btn btn-primary btn-sm" href="/fyrefly-cloud/console">${esc(T('hub.ffc.openConsole', 'Open the FyreFly Cloud console'))}</a>
            <span class="hub-muted">${esc(T('hub.ffc.consoleHelp', 'Costs, GPUs, accounts, API keys, alerts and pool settings (local network only).'))}</span>`;
    }

    /* Client side: what this server's users spent on FyreFly Cloud, and per-user monthly limits. */
    async function loadFfcUsage() {
        if (!$('ffc-usage')) return;
        $('ffc-usage').hidden = !(ffc.conn && ffc.conn.connected);
        if ($('ffc-usage').hidden) { ffc.usage = null; return; }
        try {
            ffc.usage = await api('/api/admin/fyrefly-cloud/connection/usage');
            renderFfcUsage();
        } catch (e) { $('ffc-usage-body').textContent = e.message; }
    }

    function renderFfcUsage() {
        const u = ffc.usage || {};
        const lim = u.limits || {};
        const relayTotal = u.relay && u.relay.total ? u.relay.total.cost_usd : null;
        const bar = (p) => (p == null ? '' : `<div class="ml-ffc-meter${p >= 100 ? ' over' : p >= (lim.warn_pct || 80) ? ' warn' : ''}"><span style="width:${Math.min(100, p)}%"></span></div>`);
        const table = (rows, label, withLimit) => rows.length ? `<table class="ml-ffc-table"><tr><th>${esc(label)}</th><th>${esc(T('hub.ffc.calls', 'Calls'))}</th><th>${esc(T('hub.ffc.cost', 'Cost'))}</th>${withLimit ? `<th>${esc(T('hub.ffc.limit', 'Monthly limit'))}</th><th>${esc(T('hub.ffc.gpuHours', 'GPU hours (contingent)'))}</th>` : ''}</tr>
            ${rows.map((r) => `<tr><td>${esc(r.name)}</td><td>${r.calls}</td><td>${money(r.cost_usd)}</td>${withLimit ? `<td>${r.limit_usd ? `${money(r.limit_usd)} (${r.used_pct} %)${bar(r.used_pct)}` : '<span class="hub-muted">–</span>'}</td><td>${Number(r.gpu_hours || 0).toFixed(2)} h${r.gpu_hours_limit ? ` / ${r.gpu_hours_limit} h${bar(r.gpu_hours_pct)}` : ''}</td>` : ''}</tr>`).join('')}</table>`
            : `<p class="hub-muted">${esc(T('hub.ffc.noUsage', 'No cloud calls this month yet.'))}</p>`;
        const usdOverrides = lim.users || {};
        const hrOverrides = lim.users_gpu_hours || {};
        const overrideIds = [...new Set([...Object.keys(usdOverrides), ...Object.keys(hrOverrides)])];
        const userName = Object.fromEntries((u.users || []).map((x) => [String(x.id), x.name]));
        const fmtOverride = (id) => {
            const parts = [];
            if (Object.prototype.hasOwnProperty.call(usdOverrides, id)) parts.push(money(usdOverrides[id]));
            if (Object.prototype.hasOwnProperty.call(hrOverrides, id)) parts.push(`${Number(hrOverrides[id])} h`);
            return `${esc(userName[id] || 'user ' + id)} ${esc(parts.join(' / '))} <button type="button" class="btn btn-secondary btn-sm" data-ffc-unlimit="${esc(id)}">×</button>`;
        };
        $('ffc-usage-body').innerHTML = `
            <p class="hub-muted">${esc(T('hub.ffc.usageMonth', '{month}: {total} over {calls} calls on this server.', { month: u.month || '', total: money(u.total_usd), calls: u.calls || 0 }))}
                ${relayTotal != null ? esc(T('hub.ffc.relayTotal', 'FyreFly charged your key {v} so far this month, including GPU start-up and idle time shared after each GPU is deleted.', { v: money(relayTotal) })) : ''}</p>
            <h4 style="margin:10px 0 4px">${esc(T('hub.ffc.byUser', 'By user'))}</h4>${table(u.by_user || [], T('hub.ffc.user', 'User'), true)}
            <h4 style="margin:10px 0 4px">${esc(T('hub.ffc.byProject', 'By project'))}</h4>${table(u.by_project || [], T('hub.ffc.project', 'Project'), false)}
            <h4 style="margin:10px 0 4px">${esc(T('hub.ffc.byModel', 'By model'))}</h4>${table(u.by_model || [], T('hub.ffc.model', 'Model'), false)}
            <h4 style="margin:14px 0 4px">${esc(T('hub.ffc.limits', 'Limits per user and month'))}</h4>
            <p class="hub-muted">${esc(T('hub.ffc.limitsHelp', 'A user over their limit gets an error instead of a cloud GPU call until the 1st of next month. 0 = no limit.'))}</p>
            <form id="f-ffc-limits" class="ml-form">
                <label>${esc(T('hub.ffc.defaultLimit', 'Default per user ($)'))} <input class="form-input" id="ffc-deflimit" type="number" min="0" step="1" value="${esc(lim.default_user_monthly_usd || 0)}" style="max-width:110px"></label>
                <label>${esc(T('hub.ffc.defaultHours', 'Default GPU hours per user'))} <input class="form-input" id="ffc-defhours" type="number" min="0" step="0.5" value="${esc(lim.default_user_monthly_gpu_hours || 0)}" style="max-width:100px"></label>
                <select class="form-input" id="ffc-limuser" aria-label="${esc(T('hub.ffc.user', 'User'))}"><option value="">${esc(T('hub.ffc.pickUser', 'Own limit for…'))}</option>${(u.users || []).map((x) => `<option value="${esc(x.id)}">${esc(x.name)}</option>`).join('')}</select>
                <input class="form-input" id="ffc-limval" type="number" min="0" step="1" placeholder="$" aria-label="${esc(T('hub.ffc.limit', 'Monthly limit'))}" style="max-width:100px">
                <input class="form-input" id="ffc-limhours" type="number" min="0" step="0.5" placeholder="GPU h" aria-label="${esc(T('hub.ffc.hoursLimit', 'GPU hours per month'))}" style="max-width:100px">
                <button type="submit" class="btn btn-primary btn-sm">${esc(T('common.save', 'Save'))}</button>
            </form>
            ${overrideIds.length ? `<p class="hub-muted">${esc(T('hub.ffc.overrides', 'Own limits:'))} ${overrideIds.map(fmtOverride).join(' · ')}</p>` : ''}`;
    }

    /* On-demand model containers: which model, where it starts, idle stop, start timeout, build if missing. */
    const od = { data: null };
    async function loadOndemand() {
        try {
            od.data = await api('/api/admin/model-ondemand');
            if ($('od-body')) renderOndemand();
            if (lib.data && $('ml-grid')) renderModels();  // the cards show each model's Start setting
        } catch (e) { if ($('od-body')) $('od-body').textContent = e.message; }
    }

    function renderOndemand() {
        const d = od.data || {}, targets = d.targets || [];
        const stTxt = (s) => ({ running: T('hub.od.running', 'running'), stopped: T('hub.od.stopped', 'stopped (starts on a job)'), deploying: T('hub.od.deploying', 'building…'), missing: T('hub.od.missing', 'not built on its target'), cloud: T('hub.od.cloud', 'FyreFly GPU on a job') }[s] || s || '–');
        const rows = d.models || [];
        $('od-body').innerHTML = `
            <label>${esc(T('hub.od.defaultIdle', 'Default idle stop (min)'))} <input class="form-input" id="od-def-idle" type="number" min="1" max="1440" value="${esc(d.default_idle_minutes || 15)}" style="max-width:90px"></label>
            <table class="ml-ffc-table"><tr><th>${esc(T('hub.od.model', 'Model'))}</th><th>${esc(T('hub.od.on', 'On demand'))}</th><th>${esc(T('hub.od.where', 'Starts on'))}</th><th>${esc(T('hub.od.idle', 'Stop after idle (min)'))}</th><th>${esc(T('hub.od.timeout', 'Start timeout (min)'))}</th><th>${esc(T('hub.od.build', 'Build if missing'))}</th><th>${esc(T('hub.od.state', 'Container'))}</th><th></th></tr>
            ${rows.map((m) => { const c = m.on_demand || {}; const on = !!m.on_demand; return `<tr data-od="${esc(m.id)}">
                <td>${esc(m.name)}${m.disk_gb ? ` <small class="ml-muted">${esc(m.disk_gb)} GB</small>` : ''}</td>
                <td><input type="checkbox" data-od-on${on ? ' checked' : ''} aria-label="${esc(T('hub.od.on', 'On demand'))} ${esc(m.name)}"></td>
                <td><select class="form-input" data-od-target style="max-width:170px">${targets.map((t) => `<option value="${esc(t.id)}"${(c.target || m.deployed_on || 'local') === t.id ? ' selected' : ''}>${esc(t.name)}</option>`).join('')}</select></td>
                <td><input class="form-input" type="number" min="1" max="1440" data-od-idle value="${esc(c.idle_minutes || '')}" placeholder="${esc(d.default_idle_minutes || 15)}" style="max-width:75px"></td>
                <td><input class="form-input" type="number" min="1" max="180" data-od-timeout value="${esc(c.start_timeout_min || '')}" placeholder="20" style="max-width:75px"></td>
                <td><input type="checkbox" data-od-build${c.deploy_if_missing ? ' checked' : ''} aria-label="${esc(T('hub.od.build', 'Build if missing'))}"></td>
                <td>${esc(on ? stTxt(m.state) : (m.state || '–'))}${m.running_jobs ? ` <small class="ml-muted">${esc(T('hub.od.jobs', '{n} job(s)', { n: m.running_jobs }))}</small>` : ''}</td>
                <td>${on && m.state !== 'cloud' ? (m.state === 'running' ? `<button type="button" class="btn btn-secondary btn-sm" data-od-stop="${esc(m.id)}">${esc(T('hub.od.stop', 'Stop'))}</button>` : `<button type="button" class="btn btn-secondary btn-sm" data-od-start="${esc(m.id)}">${esc(T('hub.od.start', 'Start now'))}</button>`) : ''}</td></tr>`; }).join('')}
            </table>
            <button type="button" class="btn btn-primary btn-sm" id="od-save" style="margin-top:8px">${esc(T('common.save', 'Save'))}</button>`;
    }

    async function ondemandClick(e) {
        const b = e.target.closest('button');
        if (!b) return;
        try {
            if (b.dataset.odStart || b.dataset.odStop) {
                const mid = b.dataset.odStart || b.dataset.odStop;
                await post(`/api/admin/model-ondemand/${encodeURIComponent(mid)}/${b.dataset.odStart ? 'start' : 'stop'}`);
                toast(b.dataset.odStart ? T('hub.od.starting', 'Starting… (building can take a while)') : T('hub.od.stopped2', 'Stopped.'));
                setTimeout(loadOndemand, 1500);
                return;
            }
            if (b.id !== 'od-save') return;
            const models = {};
            document.querySelectorAll('#od-body tr[data-od]').forEach((tr) => {
                const on = tr.querySelector('[data-od-on]').checked;
                const idle = tr.querySelector('[data-od-idle]').value, to = tr.querySelector('[data-od-timeout]').value;
                const was = ((od.data.models || []).find((m) => m.id === tr.dataset.od) || {}).on_demand;
                if (!on) { if (was) models[tr.dataset.od] = null; return; }
                models[tr.dataset.od] = { target: tr.querySelector('[data-od-target]').value, idle_minutes: idle ? Number(idle) : 0,
                    start_timeout_min: to ? Number(to) : 0, deploy_if_missing: tr.querySelector('[data-od-build]').checked };
            });
            od.data = await api('/api/admin/model-ondemand', { method: 'PUT', body: JSON.stringify({ default_idle_minutes: Number($('od-def-idle').value || 15), models }) });
            toast(T('hub.od.saved', 'On-demand settings saved. These models are now listed for users and start when a job is submitted.'));
            renderOndemand();
        } catch (err) { toast(err.message, true); }
    }

    /* Backends per model: local → FyreFly GPU → NVIDIA, FyreFly mode (off / dynamic / deployed + keep time). */
    async function loadFfcBackends() {
        if (!$('ffc-backends')) return;
        $('ffc-backends').hidden = !(ffc.conn && ffc.conn.connected);
        if ($('ffc-backends').hidden) { ffc.backends = null; return; }
        try {
            ffc.backends = await api('/api/admin/fyrefly-cloud/connection/backends');
            renderFfcBackends();
        } catch (e) { $('ffc-backends-body').textContent = e.message; }
    }

    function renderFfcBackends() {
        const b = ffc.backends || {}, L = b.labels || {};
        const short = { local: T('hub.ffc.bLocal', 'Local'), fyrefly: T('hub.ffc.bFyrefly', 'FyreFly GPU'), nvidia: 'NVIDIA' };
        const gpu = (s) => ({ ready: T('hub.ffc.stReady', 'GPU ready'), starting: T('hub.ffc.stStarting', 'GPU starting'), cold: T('hub.ffc.stCold', 'no GPU') }[s] || '');
        const rows = (b.models || []);
        $('ffc-backends-body').innerHTML = `
            <p class="hub-muted">${esc(T('hub.ffc.bHelp', 'Order when several backends can run a model: local, then FyreFly GPU, then NVIDIA. Pin one per model if you prefer. FyreFly modes: Dynamic = shown to users all the time, a GPU boots only when a job is submitted and is deleted after 3 idle minutes. Deployed = the GPU boots now and stays for the keep time after the last job. Both are charged per GPU hour.'))}</p>
            ${b.problem ? `<p class="ml-bad">${esc(b.problem)}</p>` : ''}
            <label>${esc(T('hub.ffc.bProvider', 'Default provider for all models'))} <select class="form-input" id="ffc-b-provider" style="max-width:300px">
                ${[['auto', T('hub.ffc.pAuto', 'Auto: local, then FyreFly GPU, then NVIDIA')], ['local', T('hub.ffc.pLocal', 'Local first, then NVIDIA, then FyreFly GPU')], ['fyrefly', T('hub.ffc.pFyrefly', 'FyreFly GPU first, then local, then NVIDIA')], ['nvidia', T('hub.ffc.pNvidia', 'NVIDIA NIM first (as before)')]].map(([v, l]) => `<option value="${v}"${(b.default_provider || 'auto') === v ? ' selected' : ''}>${esc(l)}</option>`).join('')}</select>
                <small class="ml-muted">${esc(T('hub.ffc.pExcluded', 'Not for AlphaGenome (Google API). A per-model pin below wins.'))}</small></label>
            <label>${esc(T('hub.ffc.bDefaultKeep', 'Default keep time for deployed models (min)'))} <input class="form-input" id="ffc-b-keep" type="number" min="1" max="1440" value="${esc(b.default_keep_minutes || 3)}" style="max-width:100px"></label>
            ${rows.length ? `<table class="ml-ffc-table"><tr><th>${esc(T('hub.ffc.model', 'Model'))}</th><th>${esc(T('hub.ffc.bAvail', 'Can run on'))}</th><th>${esc(T('hub.ffc.bUsing', 'Running on'))}</th><th>${esc(T('hub.ffc.bPin', 'Run on'))}</th><th>${esc(T('hub.ffc.bMode', 'FyreFly'))}</th><th>${esc(T('hub.ffc.bKeep', 'Keep (min)'))}</th></tr>
                ${rows.map((m) => `<tr><td>${esc(m.name)}${m.offered ? '' : ` <small class="ml-muted">${esc(T('hub.ffc.bNotOffered', 'not offered by FyreFly'))}</small>`}</td>
                    <td>${(m.available || []).map((x) => esc(short[x] || x)).join(' · ') || '–'}</td>
                    <td>${m.using ? esc(short[m.using] || m.using) : '–'}${m.using === 'fyrefly' && m.gpu_state ? ` <small class="ml-muted">${esc(gpu(m.gpu_state))}</small>` : ''}</td>
                    <td><select class="form-input" data-b-pin="${esc(m.id)}" style="max-width:150px">${['auto', 'local', 'fyrefly', 'nvidia'].map((o) => `<option value="${o}"${m.choice === o ? ' selected' : ''}>${esc(o === 'auto' ? T('hub.ffc.bAuto', 'Auto (order)') : short[o])}</option>`).join('')}</select></td>
                    <td><select class="form-input" data-b-mode="${esc(m.id)}" style="max-width:130px"${m.offered ? '' : ' disabled'}>${['off', 'dynamic', 'deployed'].map((o) => `<option value="${o}"${(m.fyrefly || {}).mode === o ? ' selected' : ''}>${esc({ off: T('hub.ffc.bOff', 'Off'), dynamic: T('hub.ffc.bDynamic', 'Dynamic'), deployed: T('hub.ffc.bDeployed', 'Deployed') }[o])}</option>`).join('')}</select></td>
                    <td><input class="form-input" type="number" min="1" max="1440" data-b-keep="${esc(m.id)}" value="${(m.fyrefly || {}).keep_minutes || ''}" placeholder="${esc(b.default_keep_minutes || 3)}" style="max-width:80px"></td></tr>`).join('')}</table>`
                : `<p class="hub-muted">${esc(T('hub.ffc.bNone', 'FyreFly Cloud offers no models right now.'))}</p>`}
            <button type="button" class="btn btn-primary btn-sm" id="ffc-b-save" style="margin-top:8px">${esc(T('common.save', 'Save'))}</button>`;
    }

    async function ffcBackendsClick(e) {
        const t = e.target.closest('button');
        if (!t || t.id !== 'ffc-b-save') return;
        const fyrefly = {}, choice = {};
        document.querySelectorAll('[data-b-mode]').forEach((s) => {
            const keep = document.querySelector(`[data-b-keep="${CSS.escape(s.dataset.bMode)}"]`);
            fyrefly[s.dataset.bMode] = { mode: s.value, keep_minutes: keep && keep.value ? Number(keep.value) : 0 };
        });
        document.querySelectorAll('[data-b-pin]').forEach((s) => { choice[s.dataset.bPin] = s.value; });
        try {
            ffc.backends = await api('/api/admin/fyrefly-cloud/connection/backends', { method: 'PUT', body: JSON.stringify({
                default_keep_minutes: Number($('ffc-b-keep').value || 3), default_provider: $('ffc-b-provider').value, fyrefly, choice }) });
            toast(T('hub.ffc.bSaved', 'Saved. Deployed models start their GPU now; dynamic ones on the next submitted job.'));
            renderFfcBackends();
            if (lib.data) refresh(true);
        } catch (err) { toast(err.message, true); }
    }

    /* Autostart rights: default, per model (with "Start now"), per user. */
    async function loadFfcAutostart() {
        if (!$('ffc-autostart')) return;
        $('ffc-autostart').hidden = !(ffc.conn && ffc.conn.connected);
        if ($('ffc-autostart').hidden) { ffc.auto = null; return; }
        try {
            ffc.auto = await api('/api/admin/fyrefly-cloud/connection/autostart');
            renderFfcAutostart();
        } catch (e) { $('ffc-autostart-body').textContent = e.message; }
    }

    function renderFfcAutostart() {
        const a = ffc.auto || {}, r = a.rules || {};
        const names = Object.fromEntries((a.users || []).map((u) => [String(u.id), u.name]));
        const stateTxt = (s) => ({ ready: T('hub.ffc.stReady', 'GPU ready'), starting: T('hub.ffc.stStarting', 'GPU starting'), cold: T('hub.ffc.stCold', 'no GPU') }[s] || s || '–');
        const sel = (attr, id, val) => `<select class="form-input" ${attr}="${esc(id)}" style="max-width:190px">
            <option value=""${val === undefined ? ' selected' : ''}>${esc(T('hub.ffc.asDefault', 'Default'))}</option>
            <option value="1"${val === true ? ' selected' : ''}>${esc(T('hub.ffc.asAllow', 'May start a GPU'))}</option>
            <option value="0"${val === false ? ' selected' : ''}>${esc(T('hub.ffc.asDeny', 'Only use a running GPU'))}</option></select>`;
        const rModels = r.models || {};
        $('ffc-autostart-body').innerHTML = `
            <p class="hub-muted">${esc(T('hub.ffc.asHelp', 'A cloud GPU costs money from its first minute. Users who may start one get it the moment they submit a job (or open the model, except models set to start only on a submitted job). The others use a GPU that is already running (warm hours, another user, or "Start now" here); otherwise their job stops with a clear message.'))}</p>
            <label class="hub-switch"><input type="checkbox" id="ffc-as-default"${r.default ? ' checked' : ''}><span><strong>${esc(T('hub.ffc.asDefaultLabel', 'Users may start a cloud GPU by default'))}</strong></span></label>
            <label class="hub-switch"><input type="checkbox" id="ffc-as-submit"${r.on_submit ? ' checked' : ''}><span><strong>${esc(T('hub.ffc.asSubmit', 'Start the GPU as soon as a job is submitted'))}</strong>
                <small class="ml-muted">${esc(T('hub.ffc.asSubmitHelp', 'Off: the GPU starts when the job actually reaches the model.'))}</small></span></label>
            <h4 style="margin:10px 0 4px">${esc(T('hub.ffc.asModels', 'Per model'))}</h4>
            ${(a.models || []).length ? `<table class="ml-ffc-table"><tr><th>${esc(T('hub.ffc.model', 'Model'))}</th><th>${esc(T('hub.ffc.state', 'State'))}</th><th>${esc(T('hub.ffc.asRule', 'Autostart'))}</th><th></th></tr>
                ${a.models.map((m) => `<tr><td>${esc(m)}</td><td>${esc(stateTxt((a.model_state || {})[m]))}</td>
                <td><select class="form-input" data-as-model="${esc(m)}" style="max-width:190px"><option value=""${rModels[m] === undefined ? ' selected' : ''}>${esc(T('hub.ffc.asPerUser', 'Per user rules'))}</option>
                    <option value="0"${rModels[m] === false ? ' selected' : ''}>${esc(T('hub.ffc.asNobody', 'Nobody starts it (admin only)'))}</option></select></td>
                <td><button type="button" class="btn btn-secondary btn-sm" data-as-start="${esc(m)}">${esc(T('hub.ffc.startNow', 'Start now'))}</button></td></tr>`).join('')}</table>`
                : `<p class="hub-muted">${esc(T('hub.ffc.asNoModels', 'No model is deployed to FyreFly Cloud yet.'))}</p>`}
            <h4 style="margin:10px 0 4px">${esc(T('hub.ffc.asUsers', 'Per user'))}</h4>
            <div class="ml-form"><select class="form-input" id="ffc-as-user" style="max-width:200px"><option value="">${esc(T('hub.ffc.pickUser2', 'Pick a user…'))}</option>${(a.users || []).map((u) => `<option value="${esc(u.id)}">${esc(u.name)}</option>`).join('')}</select>
                ${sel('id', 'ffc-as-uval', true)}<button type="button" class="btn btn-secondary btn-sm" id="ffc-as-uadd">${esc(T('hub.ffc.asSet', 'Set'))}</button></div>
            ${Object.keys(r.users || {}).length ? `<table class="ml-ffc-table">${Object.entries(r.users).map(([id, v]) => `<tr><td>${esc(names[id] || 'user ' + id)}</td><td>${sel('data-as-user', id, v)}</td></tr>`).join('')}</table>` : ''}
            <button type="button" class="btn btn-primary btn-sm" id="ffc-as-save" style="margin-top:8px">${esc(T('common.save', 'Save'))}</button>`;
        const uval = $('ffc-as-uval');
        if (uval) uval.removeAttribute('data-as-user');
    }

    async function ffcAutostartClick(e) {
        const b = e.target.closest('button');
        if (!b) return;
        const r = (ffc.auto || {}).rules || {};
        try {
            if (b.dataset.asStart) {
                const res = await post('/api/admin/fyrefly-cloud/connection/start/' + encodeURIComponent(b.dataset.asStart));
                toast(T('hub.ffc.started', 'Starting the GPU ({s}). It stays while it is used, then the idle timer deletes it.', { s: res.stage || res.state || '' }));
                return loadFfcAutostart();
            }
            if (b.id === 'ffc-as-uadd') {
                const id = $('ffc-as-user').value;
                if (!id) return;
                const val = $('ffc-as-uval').value;
                const nextUsers = { ...(r.users || {}) };
                if (val === '') {
                    delete nextUsers[id];
                } else {
                    nextUsers[id] = val === '1';
                }
                r.users = nextUsers;
                if (ffc.auto && !ffc.auto.rules) ffc.auto.rules = r;
                return renderFfcAutostart();
            }
            if (b.id !== 'ffc-as-save') return;
            const models = {};
            document.querySelectorAll('[data-as-model]').forEach((s) => { if (s.value === '0') models[s.dataset.asModel] = false; });
            const users = {};
            document.querySelectorAll('[data-as-user]').forEach((s) => { if (s.value !== '') users[s.dataset.asUser] = s.value === '1'; });
            ffc.auto.rules = (await api('/api/admin/fyrefly-cloud/connection/autostart', { method: 'PUT', body: JSON.stringify({
                default: $('ffc-as-default').checked, on_submit: $('ffc-as-submit').checked, models, users }) })).rules;
            toast(T('hub.ffc.asSaved', 'Autostart rules saved.'));
            renderFfcAutostart();
        } catch (err) { toast(err.message, true); }
    }

    async function ffcSaveLimits(e) {
        if (e.target.id !== 'f-ffc-limits') return;
        e.preventDefault();
        const lim = (ffc.usage || {}).limits || {};
        const users = { ...(lim.users || {}) };
        const hours = { ...(lim.users_gpu_hours || {}) };
        if ($('ffc-limuser').value && $('ffc-limval').value !== '') users[$('ffc-limuser').value] = Number($('ffc-limval').value);
        if ($('ffc-limuser').value && $('ffc-limhours').value !== '') hours[$('ffc-limuser').value] = Number($('ffc-limhours').value);
        try {
            await api('/api/admin/fyrefly-cloud/connection/limits', { method: 'PUT', body: JSON.stringify({
                default_user_monthly_usd: Number($('ffc-deflimit').value || 0), users,
                default_user_monthly_gpu_hours: Number($('ffc-defhours').value || 0), users_gpu_hours: hours }) });
            toast(T('hub.ffc.limitsSaved', 'Limits saved.'));
            await loadFfcUsage();
        } catch (err) { toast(err.message, true); }
    }

    async function ffcUsageClick(e) {
        const b = e.target.closest('button[data-ffc-unlimit]');
        if (!b) return;
        const lim = (ffc.usage || {}).limits || {};
        const users = { ...(lim.users || {}) };
        const users_gpu_hours = { ...(lim.users_gpu_hours || {}) };
        delete users[b.dataset.ffcUnlimit];
        delete users_gpu_hours[b.dataset.ffcUnlimit];
        try {
            await api('/api/admin/fyrefly-cloud/connection/limits', { method: 'PUT', body: JSON.stringify({ users, users_gpu_hours }) });
            await loadFfcUsage();
        } catch (err) { toast(err.message, true); }
    }

    function wireFfc() {
        const f = $('f-ffc');
        if (!f || f.dataset.wired) return;
        f.dataset.wired = '1';
        f.addEventListener('submit', ffcConnect);
        $('ffc-disconnect').addEventListener('click', ffcDisconnect);
        $('ffc-usage-body').addEventListener('submit', ffcSaveLimits);
        $('ffc-usage-body').addEventListener('click', ffcUsageClick);
        $('ffc-autostart-body').addEventListener('click', ffcAutostartClick);
        $('ffc-backends-body').addEventListener('click', ffcBackendsClick);
        if ($('od-body')) $('od-body').addEventListener('click', ondemandClick);
    }

    function wire() {
        wireCloud();
        wireFfc();
        // Once per panel element: the main app inserts a fresh copy each time the view opens.
        const panel = document.querySelector('[data-panel="models"]');
        if (!panel || panel.dataset.wired) return;
        panel.dataset.wired = '1';
        const dlg = $('m-deploy');
        if (dlg && !dlg.dataset.wired) {
            dlg.dataset.wired = '1';
            dlg.addEventListener('click', (e) => {
                const t = e.target.closest('button[data-m-containers]');
                if (!t) return;
                window.Hub.closeModal('m-deploy');
                window.Hub.openContainerCreate(t.dataset.mContainers);
            });
        }
        panel.addEventListener('click', (e) => {
            const t = e.target.closest('button');
            if (!t) return;
            const d = t.dataset;
            if (d.mHf) hfAction(d.mHf, t);
            else if (d.mRetry) retryLoad(t);
            else if (d.mContainers) window.Hub.openContainerCreate(d.mContainers);
            else if (d.mDeploy) openDeploy(d.mDeploy);
            else if (d.mJob) watchJob(d.mJob);
            else if (d.mAction) containerAction(d.mId, d.mAction, t);
            else if (d.mCheck) checkTarget(d.mCheck, t);
            else if (d.cLog) openCloudLog(d.cLog);
            else if (d.cSetup) cloudSetup(d.cSetup, false, t);
            else if (d.cEdit) cloudEdit(d.cEdit);
            else if (d.cRemove) cloudRemove(d.cRemove, t);
            else if (d.cReconnect) cloudReconnect(d.cReconnect, t);
            else if (d.mWapprove) workerRequest(d.mWapprove, 'approve', t);
            else if (d.mWreject) workerRequest(d.mWreject, 'reject', t);
            else if (d.mDeltarget) {
                hubConfirm(T('hub.models.confirmDelTarget', 'Remove this machine from the list?'), { danger: true, ok: T('hub.models.remove', 'Remove') }).then((ok) => {
                    if (ok) withButtonLoading(t, () => api('/api/admin/model-targets/' + encodeURIComponent(d.mDeltarget), { method: 'DELETE' }).then(refresh).catch((err) => toast(err.message, true)));
                });
            } else if (d.mConnect) {
                const m = modelById(d.mConnect);
                hubPrompt(T('hub.models.connectPrompt', 'Address of the running {model} server (without path):', { model: m.name }), 'http://192.168.1.50:' + m.default_port,
                    { ok: T('hub.models.connectOk', 'Connect') }).then((url) => {
                    if (url && url.trim()) useServer(d.mConnect, url.trim().replace(/\/+$/, ''), t);
                });
            } else if (d.mUse !== undefined) {
                const f = lib.found[Number(d.mUse)];
                useServer(f.model_id || $('ml-pick-' + d.mUse).value, f.base_url, t);
            } else if (d.mUnuse) {
                unuseServer(d.mUnuse, t);
            }
        });
        $('ml-only-open').addEventListener('change', renderModels);
        $('ml-cat').addEventListener('change', () => { lib.cat = $('ml-cat').value; renderModels(); });
        $('ml-search').addEventListener('input', () => { lib.q = $('ml-search').value.trim(); renderModels(); });
        $('f-target').addEventListener('submit', async (e) => {
            e.preventDefault();
            const btn = e.target.querySelector('button[type="submit"]');
            await withButtonLoading(btn, async () => {
                try {
                    const r = await post('/api/admin/model-targets', { name: $('mt-name').value.trim(), docker_host: $('mt-host').value.trim() });
                    $('f-target').reset();
                    toast(r.docker.available ? T('hub.models.targetAdded', 'Machine added. Docker is reachable.') : T('hub.models.targetUnreachable', 'Machine added, but Docker is not reachable: ') + r.docker.detail, !r.docker.available);
                    await refresh();
                    scan();
                } catch (err) { toast(err.message, true); }
            });
        });
        $('f-scanhosts').addEventListener('submit', async (e) => {
            e.preventDefault();
            const btn = e.target.querySelector('button[type="submit"]');
            await withButtonLoading(btn, async () => {
                try {
                    const r = await post('/api/admin/model-scan-hosts', { hosts: $('ml-scanhosts').value });
                    $('ml-scanhosts').value = r.hosts.join(', ');
                    scan();
                } catch (err) { toast(err.message, true); }
            });
        });
        $('f-deploy').addEventListener('submit', submitDeploy);
        $('ml-allow-internet').addEventListener('change', (e) => setAllowInternet(e.target.checked));
        $('md-target').addEventListener('change', syncDeployForm);
        const connRetry = $('ml-conn-retry');
        if (connRetry) connRetry.addEventListener('click', () => retryLoad(connRetry));
    }

    async function retryLoad(btn) {
        await withButtonLoading(btn, async () => {
            if (!lib.data || !(lib.data.models || []).length) renderModelsLoading();
            try {
                await refresh();
                scan();
            } catch (e) {
                setServerOffline(e);
                if (!lib.data || !(lib.data.models || []).length) renderModelsError(e);
            }
        });
    }

    function autoRefresh() {
        clearTimeout(lib.autoTimer);
        const activeDownloads = ((lib.data && lib.data.downloads) || []).length > 0;
        const delay = activeDownloads ? 3000 : (lib.serverOffline ? 5000 : 8000);
        lib.autoTimer = setTimeout(async () => {
            const panel = document.querySelector('[data-panel="models"]');
            if (panel && !panel.hidden && !document.hidden && !document.querySelector('#m-deploy:not([hidden]), .hub-dialog:not([hidden])')) {
                try {
                    await refresh(true);
                } catch (e) {
                    if (e && e.offline) {
                        setServerOffline(e);
                        if (!lib.data || !(lib.data.models || []).length) renderModelsError(e);
                    }
                }
                if (!lib.serverOffline && !document.querySelector('#m-cloud:not([hidden])')) loadCloud();
            }
            if (panel && !panel.hidden) autoRefresh();
        }, delay);
    }

    window.PhonosLibraryAreas = window.PhonosLibraryAreas || {};
    window.PhonosLibraryAreas.biotech = {
        summary() {
            const models = (lib.data && lib.data.models) || [];
            const running = models.filter((m) => (m.deployment && m.deployment.status === 'running') || m.active_url).length;
            const problem = models.filter((m) => (m.health || {}).state === 'error').length;
            return {
                label: T('hub.library.tab.biotech', 'Biotech'),
                value: models.length ? String(running) : '…',
                sub: models.length
                    ? T('hub.library.biotechSub', 'models in use, {n} in the catalog', { n: models.length })
                        + (problem ? ' · ' + T('hub.library.withError', '{n} with an error', { n: problem }) : '')
                    : T('common.loading', 'Loading...'),
                state: problem ? 'error' : (running ? 'ok' : ''),
            };
        },
    };

    return {
        async loadModels() {
            wire();
            const grid = $('ml-grid');
            if (grid && !grid.querySelector('.ml-card')) renderModelsLoading();
            autoRefresh();
            loadCloud();
            loadFfc();
            loadOndemand();
            try {
                await refresh();
                scan();  // auto-detect every time the tab is opened
            } catch (e) {
                setServerOffline(e);
                renderModelsError(e);
            }
        },
        scanModels: scan,
        loadFfcKeyCard,
        closeModelLog() { stopWatching(); $('d-modellog').hidden = true; },
    };
};
