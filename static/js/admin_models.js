/* Server Settings → Model Library. Plugs into the hub: Object.assign(Hub, window.HubModels(util)). */
window.HubModels = function (util) {
    'use strict';
    const { api, esc, toast, T, $ } = util;
    const post = (url, body) => api(url, { method: 'POST', body: JSON.stringify(body || {}) });

    const lib = { data: null, found: null, jobTimer: null, cat: 'all', q: '' };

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
        protenix: ['PRTX', 'indigo', 'hex'],
        proteinmpnn: ['MPNN', 'orange', 'design'],
        rfdiffusion: ['RFDIFF', 'purple', 'design'],
        diffdock: ['DOCK', 'purple', 'dock'],
        vina: ['VINA', 'indigo', 'dock'],
        gnina: ['GNINA', 'purple', 'dock'],
        'unimol-docking': ['UNIMOL', 'teal', 'dock'],
        p2rank: ['P2RANK', 'green', 'dock'],
        genmol: ['GENMOL', 'pink', 'molecule'],
        molmim: ['MOLMIM', 'pink', 'molecule'],
        chemberta: ['CHEMB', 'pink', 'molecule'],
        evo2: ['EVO2', 'orange', 'dna'],
        alphagenome: ['AGENOME', 'blue', 'dna'],
        dnabert2: ['DNAB2', 'orange', 'dna'],
        'nucleotide-transformer': ['NT-V2', 'red', 'dna'],
        esm2: ['ESM-2', 'indigo', 'align'],
        prott5: ['PROTT5', 'blue', 'align'],
        foldseek: ['FSEEK', 'teal', 'align'],
        cellgemma: ['CGEMMA', 'teal', 'dna'],
    };
    const CAT_THEME = {
        structure: ['blue', 'fold'],
        complex: ['cyan', 'hex'],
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
            const actionBtn = item.job_id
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
        if (!w || w.link !== 'tunnel') return '';
        const mode = w.tunnel_mode === 'named' ? T('hub.models.namedTunnel', 'Named tunnel') : T('hub.models.quickTunnel', 'Quick tunnel');
        const cls = w.link_state === 'up' ? 'ml-badge' : 'ml-badge ml-badge-warn';
        return ` <span class="${cls}" title="${esc(T('hub.models.tunnelHelp', 'Cloudflare Tunnel: end-to-end encrypted; job data leaves your network.'))}">${esc(mode)}</span>`;
    }

    function linkProblem(w) {
        if (!w || w.link !== 'tunnel') return '';
        if (w.link_state === 'blocked') return T('hub.models.tunnelBlocked', 'Offers a Cloudflare Tunnel, but remote workers over the internet are not allowed (switch below).');
        if (w.link_state === 'waiting') return T('hub.models.tunnelWaiting', 'Waiting for the worker to report its tunnel address…');
        if (w.link_state === 'down') return T('hub.models.tunnelDown', 'Tunnel link is not up yet.');
        return '';
    }

    function usableWorker(w) {
        return !!(w && w.online && (w.link !== 'tunnel' || w.link_state === 'up'));
    }

    function renderTargets() {
        const targets = lib.data.targets || [];
        $('ml-targets').innerHTML = targets.map((t) => {
            const w = t.kind === 'worker' ? (t.worker || {}) : null;
            const dot = w ? (usableWorker(w) ? 'ok' : (w.online ? 'warn' : 'error')) : '';
            const host = w ? (w.link === 'tunnel' ? `${w.tunnel_host || t.address} · mTLS` : `${t.address}:${(t.docker_host || '').split(':').pop()} · mTLS`)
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

    async function workerRequest(id, action) {
        try {
            const r = await post('/api/admin/remote-workers/requests/' + encodeURIComponent(id) + '/' + action);
            toast(action === 'approve'
                ? T('hub.models.workerPaired', '{name} is paired. You can now pick it as deploy target.', { name: r.target.name })
                : T('hub.models.workerRejected', 'Pairing request rejected.'));
            await refresh();
        } catch (err) { toast(err.message, true); }
    }

    function statusBlock(m) {
        const d = m.deployment;
        const parts = [];
        if (m.job_id) parts.push(`<span class="hub-badge env">${esc(T('hub.models.deploying', 'Deploying…'))}</span>`);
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
            const down = d && (d.status === 'stopped' || d.status === 'missing' || d.status === 'failed'
                || (m.health && (m.health.state === 'down' || m.health.state === 'error')));
            parts.push(down
                ? `<span class="hub-badge error" title="${esc(T('hub.models.endpointDownHelp', 'Jobs for this model are sent here and will fail until the server runs again. Start it, or switch back to the cloud.'))}">${esc(T('hub.models.endpointDown', 'Set as endpoint, but not running'))}</span> <code class="ml-url">${esc(m.active_url)}</code>`
                : `<span class="hub-badge ok">${esc(T('hub.models.inUse', 'In use'))}</span> <code class="ml-url">${esc(m.active_url)}</code>`);
        }
        if (!parts.length) parts.push(`<span class="hub-badge none">${esc(m.has_builtin === false ? T('hub.models.notConnected', 'Custom model (not connected)') : T('hub.models.cloud', 'Using cloud default'))}</span>`);
        if (d && (d.status === 'failed' || d.status === 'missing') && d.error) parts.push(`<div class="hub-test-out error">${esc(d.error)}</div>`);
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

    async function hfAction(kind) {
        const out = $('ml-hf-out');
        const show = (ok, msg) => { out.hidden = false; out.className = 'hub-test-out ' + (ok ? 'ok' : 'error'); out.textContent = msg; };
        try {
            if (kind === 'save') {
                const tok = $('ml-hf-token').value.trim();
                if (!tok) { show(false, T('hub.models.hfEnter', 'Paste your Hugging Face token first.')); return; }
                await post('/api/model-providers/huggingface', { api_key: tok });
            } else if (kind === 'clear') {
                if (!(await hubConfirm(T('hub.models.hfConfirmUnlink', 'Remove the stored Hugging Face token?'), { danger: true, ok: T('hub.models.hfUnlink', 'Unlink') }))) return;
                await post('/api/model-providers/huggingface', { clear_key: true });
            }
            const r = await api('/api/admin/hf/status?fresh=1');
            lib.data.hf = r;
            renderHf(); renderModels();
            if (kind !== 'clear') {
                $('ml-hf-out') && ((o) => { o.hidden = false; o.className = 'hub-test-out ' + (r.error || !r.token ? 'error' : 'ok'); o.textContent = r.error || (r.token ? T('hub.models.hfOk', 'Hugging Face accepted the token.') : T('hub.models.hfEnter', 'Paste your Hugging Face token first.')); })($('ml-hf-out'));
            }
        } catch (e) { show(false, e.message); }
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
        const onlyOpen = $('ml-only-open').checked;
        const q = (lib.q || '').toLowerCase();
        const modelRank = (m) => {
            if (m.active_url || (m.deployment && m.deployment.status === 'running')) return 0;
            if (m.deployment) return 1;
            if ((m.fit_local || {}).level === 'good') return 2;
            return 3;
        };
        const list = (lib.data.models || []).filter((m) => (!onlyOpen || m.open)
            && (lib.cat === 'all' || m.category === lib.cat)
            && (!q || (m.name + ' ' + m.task + ' ' + m.id).toLowerCase().includes(q)))
            .sort((a, b) => modelRank(a) - modelRank(b));
        $('ml-count').textContent = T('hub.models.shown', '{n} of {total} models', { n: list.length, total: (lib.data.models || []).length });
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
                    buttons.push(`<button class="btn btn-secondary btn-sm" data-m-action="logs" data-m-id="${esc(m.id)}">${esc(T('hub.models.logs', 'Logs'))}</button>`);
                }
                if (d.status !== 'failed' && d.status !== 'missing') {
                    const verb = d.status === 'stopped' ? 'start' : 'stop';
                    buttons.push(`<button class="btn btn-secondary btn-sm" data-m-action="${verb}" data-m-id="${esc(m.id)}">${esc(verb === 'start' ? T('hub.models.start', 'Start') : T('hub.models.stop', 'Stop'))}</button>`);
                    if (verb === 'stop') buttons.push(`<button class="btn btn-secondary btn-sm" data-m-action="restart" data-m-id="${esc(m.id)}">${esc(T('hub.models.restart', 'Restart'))}</button>`);
                }
                if (d.status !== 'missing') {
                    buttons.push(`<button class="btn btn-secondary btn-sm" data-m-autostart="${d.autostart ? '0' : '1'}" data-m-id="${esc(m.id)}" aria-pressed="${d.autostart ? 'true' : 'false'}" title="${esc(T('hub.models.autostartHelp', 'Off by default: a heavy model then only runs when you start it.'))}">${esc(d.autostart ? T('hub.containers.autostartOn', 'Autostart: on') : T('hub.containers.autostartOff', 'Autostart: off'))}</button>`);
                }
                buttons.push(`<button class="btn btn-danger btn-sm" data-m-action="remove" data-m-id="${esc(m.id)}">${esc(T('hub.models.remove', 'Remove'))}</button>`);
            }
            if (m.connectable) buttons.push(`<button class="btn btn-secondary btn-sm" data-m-connect="${esc(m.id)}">${esc(T('hub.models.connect', 'Use existing server…'))}</button>`);
            if (m.active_url) buttons.push(`<button class="btn btn-secondary btn-sm" data-m-unuse="${esc(m.id)}">${esc(m.has_builtin === false ? T('hub.models.disconnect', 'Disconnect') : T('hub.models.useCloud', 'Back to cloud'))}</button>`);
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
        if (lib.found === null) { box.innerHTML = `<p class="hub-muted">${esc(T('hub.models.scanning', 'Looking for running model servers…'))}</p>`; return; }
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
        lib.data = await api('/api/admin/models', { cache: 'no-store' });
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

    async function scan() {
        lib.found = null;
        renderFound();
        try { lib.found = (await post('/api/admin/models/scan')).found || []; } catch (e) { lib.found = []; toast(e.message, true); }
        renderFound();
    }

    async function useServer(modelId, baseUrl) {
        const m = modelById(modelId);
        if (!(await hubConfirm(T('hub.models.confirmUse', 'Send {model} job data (sequences, structures) to {url}?', { model: m ? m.name : modelId, url: baseUrl }), { ok: T('hub.models.use', 'Use') }))) return;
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
        const others = targets.filter((t) => t.id !== 'local' && t.kind !== 'worker');
        let html = local.map((t) => opt(t, t.name)).join('');
        if (workers.length) {
            html += `<optgroup label="${esc(T('hub.models.remoteWorkers', 'Local Remote Workers'))}">` + workers.map((t) => {
                const w = t.worker || {};
                const d = w.docker || {};
                const hw = [d.gpu_runtime ? 'GPU' : 'CPU', d.ram_gb ? d.ram_gb + ' GB' : ''].filter(Boolean).join(', ');
                const via = w.link === 'tunnel' ? T('hub.models.viaTunnel', 'via Cloudflare Tunnel') : t.address;
                let why = '';
                if (!w.online) why = T('hub.models.offline', 'offline');
                else if (w.link === 'tunnel' && w.link_state === 'blocked') why = T('hub.models.internetNotAllowed', 'internet workers not allowed');
                else if (w.link === 'tunnel' && w.link_state !== 'up') why = T('hub.models.tunnelNotUp', 'tunnel not up');
                return opt(t, `${t.name} — ${via}${why ? ' · ' + why : (hw ? ` (${hw})` : '')}`, !usableWorker(w));
            }).join('') + '</optgroup>';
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
        return `<fieldset class="ml-options"><legend>${esc(T('hub.models.resources', 'Resources and safety'))}</legend>
            <div class="aa-field hub-field"><label class="form-label" for="md-memory">${esc(T('hub.models.memLimit', 'Memory limit (GB)'))}</label>
            <input type="number" class="form-input" id="md-memory" min="1" max="2048" step="1" placeholder="${esc(T('hub.models.memAuto', 'Automatic (about {gb} GB on CPU)', { gb: need }))}">
            <small class="ml-muted">${esc(T('hub.models.memHelp', 'The container can never use more than this, and never swap. Phonos keeps part of the machine’s RAM free for the system and refuses a model that does not fit, instead of letting it freeze the computer.'))}</small></div>
            <label class="hub-switch"><input type="checkbox" id="md-autostart"><span><strong>${esc(T('hub.models.autostart', 'Start with Phonos (autostart)'))}</strong><small class="ml-muted">${esc(T('hub.models.autostartHelp', 'Off by default: a heavy model then only runs when you start it.'))}</small></span></label></fieldset>`;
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
        try {
            const r = await post('/api/admin/models/' + encodeURIComponent(id) + '/deploy', {
                target: $('md-target').value,
                expose_lan: $('md-lan').checked,
                port: Number($('md-port').value),
                gpu: device === 'auto' ? 'auto' : device === 'gpu',
                options: readOptions(),
                accept_license: accept,
                memory_gb: $('md-memory') && $('md-memory').value ? Number($('md-memory').value) : null,
                autostart: !!($('md-autostart') && $('md-autostart').checked),
            });
            $('m-deploy').hidden = true;
            await refresh();
            watchJob(r.job_id);
        } catch (err) {
            $('mdeploy-err').textContent = err.message;
            $('mdeploy-err').classList.add('show');
        }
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
            showLog(job.model_id + ' · ' + job.step, (job.log || []).join('\n'));
            if (job.state === 'running' || job.state === 'queued') {
                lib.jobTimer = setTimeout(() => watchJob(jobId), 2500);
            } else {
                if (job.state === 'done') { $('ml-restart').hidden = false; toast(T('hub.models.ready', 'Model is ready.')); }
                else toast(T('hub.models.failed', 'Deploy failed'), true);
                refresh();
            }
        } catch (e) { toast(e.message, true); }
    }

    async function containerAction(id, action) {
        if (action === 'remove' && !(await hubConfirm(T('hub.models.confirmRemove', 'Remove this model container and delete its downloaded weights? A redeploy downloads them again.'), { danger: true, ok: T('hub.models.remove', 'Remove') }))) return;
        try {
            const r = await post('/api/admin/models/' + encodeURIComponent(id) + '/action', { action });
            if (action === 'logs') showLog(id + ' · ' + T('hub.models.logs', 'Logs'), r.logs || '—');
            else { toast(r.detail || 'OK'); if (action === 'remove') $('ml-restart').hidden = false; await refresh(); }
        } catch (e) { toast(e.message, true); }
    }

    async function setModelAutostart(id, on) {
        try {
            await api('/api/admin/models/' + encodeURIComponent(id) + '/autostart', { method: 'PUT', body: JSON.stringify({ autostart: on }) });
            toast(on ? T('hub.containers.autostartSet', 'Phonos starts it when Phonos starts.') : T('hub.containers.autostartCleared', 'It only runs when you start it.'));
            await refresh();
        } catch (e) { toast(e.message, true); }
    }

    async function checkTarget(id) {
        const state = $('ml-tstate-' + id);
        state.textContent = T('hub.keys.testing', 'Testing…');
        try {
            const d = (await post('/api/admin/model-targets/' + encodeURIComponent(id) + '/check')).docker;
            $('ml-tdot-' + id).className = 'hub-dot ' + (d.available ? 'ok' : 'error');
            state.textContent = d.available
                ? `Docker ${d.server_version} · ${d.cpus} CPUs · ${d.ram_gb} GB RAM · ${d.gpu_runtime ? 'NVIDIA GPU runtime' : T('hub.models.cpuOnly', 'CPU only')}`
                : d.detail;
        } catch (e) { state.textContent = e.message; }
    }

    function wire() {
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
            if (d.mHf) hfAction(d.mHf);
            else if (d.mContainers) window.Hub.openContainerCreate(d.mContainers);
            else if (d.mDeploy) openDeploy(d.mDeploy);
            else if (d.mJob) watchJob(d.mJob);
            else if (d.mAction) containerAction(d.mId, d.mAction);
            else if (d.mAutostart) setModelAutostart(d.mId, d.mAutostart === '1');
            else if (d.mCheck) checkTarget(d.mCheck);
            else if (d.mWapprove) workerRequest(d.mWapprove, 'approve');
            else if (d.mWreject) workerRequest(d.mWreject, 'reject');
            else if (d.mDeltarget) {
                hubConfirm(T('hub.models.confirmDelTarget', 'Remove this machine from the list?'), { danger: true, ok: T('hub.models.remove', 'Remove') }).then((ok) => {
                    if (ok) api('/api/admin/model-targets/' + encodeURIComponent(d.mDeltarget), { method: 'DELETE' }).then(refresh).catch((err) => toast(err.message, true));
                });
            } else if (d.mConnect) {
                const m = modelById(d.mConnect);
                hubPrompt(T('hub.models.connectPrompt', 'Address of the running {model} server (without path):', { model: m.name }), 'http://192.168.1.50:' + m.default_port,
                    { ok: T('hub.models.connectOk', 'Connect') }).then((url) => {
                    if (url && url.trim()) useServer(d.mConnect, url.trim().replace(/\/+$/, ''));
                });
            } else if (d.mUse !== undefined) {
                const f = lib.found[Number(d.mUse)];
                useServer(f.model_id || $('ml-pick-' + d.mUse).value, f.base_url);
            } else if (d.mUnuse) {
                post('/api/admin/models/' + encodeURIComponent(d.mUnuse) + '/unuse').then((res) => { $('ml-restart').hidden = !(res && res.restart_required); return refresh(); }).then(renderFound).catch((err) => toast(err.message, true));
            }
        });
        $('ml-only-open').addEventListener('change', renderModels);
        $('ml-cat').addEventListener('change', () => { lib.cat = $('ml-cat').value; renderModels(); });
        $('ml-search').addEventListener('input', () => { lib.q = $('ml-search').value.trim(); renderModels(); });
        $('f-target').addEventListener('submit', async (e) => {
            e.preventDefault();
            try {
                const r = await post('/api/admin/model-targets', { name: $('mt-name').value.trim(), docker_host: $('mt-host').value.trim() });
                $('f-target').reset();
                toast(r.docker.available ? T('hub.models.targetAdded', 'Machine added. Docker is reachable.') : T('hub.models.targetUnreachable', 'Machine added, but Docker is not reachable: ') + r.docker.detail, !r.docker.available);
                await refresh();
                scan();
            } catch (err) { toast(err.message, true); }
        });
        $('f-scanhosts').addEventListener('submit', async (e) => {
            e.preventDefault();
            try {
                const r = await post('/api/admin/model-scan-hosts', { hosts: $('ml-scanhosts').value });
                $('ml-scanhosts').value = r.hosts.join(', ');
                scan();
            } catch (err) { toast(err.message, true); }
        });
        $('f-deploy').addEventListener('submit', submitDeploy);
        $('ml-allow-internet').addEventListener('change', (e) => setAllowInternet(e.target.checked));
        $('md-target').addEventListener('change', syncDeployForm);
    }

    function autoRefresh() {
        clearTimeout(lib.autoTimer);
        const activeDownloads = ((lib.data && lib.data.downloads) || []).length > 0;
        const delay = activeDownloads ? 3000 : 8000;
        lib.autoTimer = setTimeout(async () => {
            const panel = document.querySelector('[data-panel="models"]');
            if (panel && !panel.hidden && !document.hidden && !document.querySelector('#m-deploy:not([hidden])')) {
                try { await refresh(true); } catch (e) { /* keep the last view */ }
            }
            if (panel && !panel.hidden) autoRefresh();
        }, delay);
    }

    return {
        async loadModels() {
            wire();
            autoRefresh();
            try {
                await refresh();
                scan();  // auto-detect every time the tab is opened
            } catch (e) { $('ml-grid').innerHTML = `<div class="hub-empty">${esc(e.message)}</div>`; }
        },
        scanModels: scan,
        closeModelLog() { stopWatching(); $('d-modellog').hidden = true; },
    };
};
