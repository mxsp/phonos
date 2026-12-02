/* Server Settings → Model Library. Plugs into the hub: Object.assign(Hub, window.HubModels(util)). */
window.HubModels = function (util) {
    'use strict';
    const { api, esc, toast, T, $ } = util;
    const post = (url, body) => api(url, { method: 'POST', body: JSON.stringify(body || {}) });

    const lib = { data: null, found: null, jobTimer: null };

    const FIT = {
        good: ['ok', () => T('hub.models.fitGood', 'Runs on this server')],
        slow: ['warn', () => T('hub.models.fitSlow', 'Slow on this server')],
        no: ['none', () => T('hub.models.fitNo', 'Needs better hardware')],
    };

    function modelById(id) { return (lib.data.models || []).find((m) => m.id === id); }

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

    function renderTargets() {
        const targets = lib.data.targets || [];
        $('ml-targets').innerHTML = targets.map((t) => `<li>
            <span class="hub-dot" id="ml-tdot-${esc(t.id)}"></span>
            <span style="flex:1"><b>${esc(t.name)}</b> <small class="hub-mono">${esc(t.docker_host || T('hub.models.localDocker', 'local Docker'))}</small><br><small id="ml-tstate-${esc(t.id)}" class="ml-muted"></small></span>
            <button class="btn btn-secondary btn-sm" data-m-check="${esc(t.id)}">${esc(T('hub.models.check', 'Check'))}</button>
            ${t.id !== 'local' ? `<button class="btn btn-danger btn-sm" data-m-deltarget="${esc(t.id)}" aria-label="Remove">✕</button>` : ''}
        </li>`).join('');
        $('ml-scanhosts').value = (lib.data.scan_hosts || []).join(', ');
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
                const H = {
                    ready: ['ok', T('hub.models.hReady', 'Answering')],
                    loading: ['warn', T('hub.models.hLoading', 'Loading model…')],
                    error: ['error', T('hub.models.hError', 'Model failed to load')],
                    down: ['error', T('hub.models.hDown', 'Not answering')],
                }[h.state] || ['none', h.state];
                parts.push(`<span class="hub-badge ${H[0]}" title="${esc(h.error || '')}">${esc(H[1])}</span>`);
            }
            if (d.adopted) parts.push(`<small class="ml-muted">${esc(T('hub.models.adopted', 'Found running on this server'))}</small>`);
        }
        if (m.active_url) parts.push(`<span class="hub-badge ok">${esc(T('hub.models.inUse', 'In use'))}</span> <code class="ml-url">${esc(m.active_url)}</code>`);
        if (!parts.length) parts.push(`<span class="hub-badge none">${esc(T('hub.models.cloud', 'Using cloud default'))}</span>`);
        if (d && (d.status === 'failed' || d.status === 'missing') && d.error) parts.push(`<div class="hub-test-out error">${esc(d.error)}</div>`);
        return parts.join(' ');
    }

    function renderModels() {
        const onlyOpen = $('ml-only-open').checked;
        const list = (lib.data.models || []).filter((m) => !onlyOpen || m.open);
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
                    : `<button class="btn btn-primary btn-sm" data-m-deploy="${esc(m.id)}">${esc(d ? T('hub.models.redeploy', 'Redeploy') : T('hub.models.deploy', 'Download & deploy'))}</button>`);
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
                buttons.push(`<button class="btn btn-danger btn-sm" data-m-action="remove" data-m-id="${esc(m.id)}">${esc(T('hub.models.remove', 'Remove'))}</button>`);
            }
            buttons.push(`<button class="btn btn-secondary btn-sm" data-m-connect="${esc(m.id)}">${esc(T('hub.models.connect', 'Use existing server…'))}</button>`);
            if (m.active_url) buttons.push(`<button class="btn btn-secondary btn-sm" data-m-unuse="${esc(m.id)}">${esc(T('hub.models.useCloud', 'Back to cloud'))}</button>`);
            return `<article class="ml-card">
                <header><h3>${esc(m.name)}</h3><span class="hub-badge ${cls}" title="${esc((m.fit_local || {}).reason || '')}">${esc(label())}</span></header>
                <p>${esc(m.task)}</p>
                <dl class="hub-kv ml-facts">
                    <dt>${esc(T('hub.models.license', 'License'))}</dt><dd>${esc(m.license)}</dd>
                    <dt>${esc(T('hub.models.weights', 'Weights'))}</dt><dd>${esc(m.weights)}</dd>
                    <dt>${esc(T('hub.models.needs', 'Needs'))}</dt><dd>${esc((m.gpu === 'required' ? 'GPU ' + m.min_vram_gb + '+ GB · ' : (m.gpu === 'recommended' ? 'GPU ' + T('hub.models.recommended', 'recommended') + ' · ' : 'CPU · ')) + 'RAM ' + m.min_ram_gb + ' GB · ~' + m.disk_gb + ' GB ' + T('hub.models.disk', 'disk'))}</dd>
                </dl>
                <small class="ml-muted">${esc((m.fit_local || {}).reason || '')}</small>
                <div class="ml-status">${statusBlock(m)}</div>
                ${!m.deployable && m.status_note ? `<small class="ml-muted">${esc(m.status_note)}</small>` : ''}
                <div class="hub-actions">${buttons.join('')}</div>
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

    async function refresh() {
        lib.data = await api('/api/admin/models');
        renderHardware();
        renderTargets();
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
        if (!confirm(T('hub.models.confirmUse', 'Send {model} job data (sequences, structures) to {url}?', { model: m ? m.name : modelId, url: baseUrl }))) return;
        try {
            await post('/api/admin/models/' + encodeURIComponent(modelId) + '/use', { base_url: baseUrl });
            toast(T('hub.models.nowUsed', 'Connected. Runnable now under Custom Models; built-in pages switch after a restart.'));
            $('ml-restart').hidden = false;
            await refresh();
            renderFound();
        } catch (e) { toast(e.message, true); }
    }

    function openDeploy(modelId) {
        const m = modelById(modelId);
        $('md-model').value = modelId;
        $('md-title-name').textContent = m.name;
        $('md-target').innerHTML = lib.data.targets.map((t) => `<option value="${esc(t.id)}">${esc(t.name)}</option>`).join('');
        $('md-port').value = (m.deployment && m.deployment.port) || m.default_port;
        $('md-device').value = 'auto';
        $('md-lan').checked = !!(m.deployment && m.deployment.expose_lan);
        $('md-info').textContent = T('hub.models.deployInfo', 'Downloads about {gb} GB (code, libraries, weights) onto the target machine. First start can take a long time.', { gb: m.disk_gb });
        $('md-err').classList.remove('show');
        syncDeployForm();
        $('m-deploy').hidden = false;
    }

    function syncDeployForm() {
        const remote = $('md-target').value !== 'local';
        if (remote) $('md-lan').checked = true;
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
        try {
            const r = await post('/api/admin/models/' + encodeURIComponent(id) + '/deploy', {
                target: $('md-target').value,
                expose_lan: $('md-lan').checked,
                port: Number($('md-port').value),
                gpu: device === 'auto' ? 'auto' : device === 'gpu',
            });
            $('m-deploy').hidden = true;
            await refresh();
            watchJob(r.job_id);
        } catch (err) {
            $('md-err').textContent = err.message;
            $('md-err').classList.add('show');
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
        if (action === 'remove' && !confirm(T('hub.models.confirmRemove', 'Remove this model container? Downloaded weights stay cached in its Docker volume.'))) return;
        try {
            const r = await post('/api/admin/models/' + encodeURIComponent(id) + '/action', { action });
            if (action === 'logs') showLog(id + ' · ' + T('hub.models.logs', 'Logs'), r.logs || '—');
            else { toast(r.detail || 'OK'); if (action === 'remove') $('ml-restart').hidden = false; await refresh(); }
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
        if (lib.wired) return;
        lib.wired = true;
        const panel = document.querySelector('[data-panel="models"]');
        panel.addEventListener('click', (e) => {
            const t = e.target.closest('button');
            if (!t) return;
            const d = t.dataset;
            if (d.mContainers) window.Hub.openContainerCreate(d.mContainers);
            else if (d.mDeploy) openDeploy(d.mDeploy);
            else if (d.mJob) watchJob(d.mJob);
            else if (d.mAction) containerAction(d.mId, d.mAction);
            else if (d.mCheck) checkTarget(d.mCheck);
            else if (d.mDeltarget) {
                if (confirm(T('hub.models.confirmDelTarget', 'Remove this machine from the list?'))) {
                    api('/api/admin/model-targets/' + encodeURIComponent(d.mDeltarget), { method: 'DELETE' }).then(refresh).catch((err) => toast(err.message, true));
                }
            } else if (d.mConnect) {
                const m = modelById(d.mConnect);
                const url = prompt(T('hub.models.connectPrompt', 'Address of the running {model} server (without path):', { model: m.name }), 'http://192.168.1.50:' + m.default_port);
                if (url) useServer(d.mConnect, url.trim().replace(/\/+$/, ''));
            } else if (d.mUse !== undefined) {
                const f = lib.found[Number(d.mUse)];
                useServer(f.model_id || $('ml-pick-' + d.mUse).value, f.base_url);
            } else if (d.mUnuse) {
                post('/api/admin/models/' + encodeURIComponent(d.mUnuse) + '/unuse').then(() => { $('ml-restart').hidden = false; return refresh(); }).then(renderFound).catch((err) => toast(err.message, true));
            }
        });
        $('ml-only-open').addEventListener('change', renderModels);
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
        $('md-target').addEventListener('change', syncDeployForm);
    }

    function autoRefresh() {
        clearTimeout(lib.autoTimer);
        lib.autoTimer = setTimeout(async () => {
            const panel = document.querySelector('[data-panel="models"]');
            if (panel && !panel.hidden && !document.hidden && !document.querySelector('#m-deploy:not([hidden])')) {
                try { await refresh(); } catch (e) { /* keep the last view */ }
            }
            if (panel && !panel.hidden) autoRefresh();
        }, 8000);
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
