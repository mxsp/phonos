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
                buttons.push(`<button class="btn btn-danger btn-sm" data-m-action="remove" data-m-id="${esc(m.id)}">${esc(T('hub.models.remove', 'Remove'))}</button>`);
            }
            if (m.connectable) buttons.push(`<button class="btn btn-secondary btn-sm" data-m-connect="${esc(m.id)}">${esc(T('hub.models.connect', 'Use existing server…'))}</button>`);
            if (m.active_url) buttons.push(`<button class="btn btn-secondary btn-sm" data-m-unuse="${esc(m.id)}">${esc(m.has_builtin === false ? T('hub.models.disconnect', 'Disconnect') : T('hub.models.useCloud', 'Back to cloud'))}</button>`);
            return `<article class="ml-card">
                <header><h3>${esc(m.name)}</h3><span class="hub-badge ${cls}" title="${esc((m.fit_local || {}).reason || '')}">${esc(label())}</span></header>
                <p>${esc(m.task)}</p>
                <small class="ml-cat-tag">${esc(T('hub.models.cat.' + m.category, (lib.data.categories || {})[m.category] || ''))}</small>
                <dl class="hub-kv ml-facts">
                    <dt>${esc(T('hub.models.license', 'License'))}</dt><dd>${esc(m.license)}${licenseBadges(m)}</dd>
                    <dt>${esc(T('hub.models.sourcesShort', 'Sources'))}</dt><dd>${sourceLinks(m)}</dd>
                    <dt>${esc(T('hub.models.weights', 'Weights'))}</dt><dd>${esc(m.weights)}${m.hf_url ? ` <a href="${esc(m.hf_url)}" target="_blank" rel="noopener noreferrer">${esc(T('hub.models.hfPage', 'Hugging Face page ↗'))}</a>` : ''}</dd>
                    <dt>${esc(T('hub.models.needs', 'Needs'))}</dt><dd>${esc((m.gpu === 'required' ? 'GPU ' + m.min_vram_gb + '+ GB · ' : (m.gpu === 'recommended' ? 'GPU ' + T('hub.models.recommended', 'recommended') + ' · ' : 'CPU · ')) + 'RAM ' + m.min_ram_gb + ' GB · ~' + m.disk_gb + ' GB ' + T('hub.models.disk', 'disk'))}</dd>
                </dl>
                <small class="ml-muted">${esc((m.fit_local || {}).reason || '')}</small>
                ${gatedBadge(m)}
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

    async function refresh(isAuto) {
        lib.data = await api('/api/admin/models');
        renderHardware();
        if (!isAuto) {
            renderTargets();
            renderHf();
        }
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

    function openDeploy(modelId) {
        const m = modelById(modelId);
        $('md-model').value = modelId;
        $('md-title-name').textContent = m.name;
        $('md-target').innerHTML = lib.data.targets.map((t) => `<option value="${esc(t.id)}">${esc(t.name)}</option>`).join('');
        $('md-port').value = (m.deployment && m.deployment.port) || m.default_port;
        $('md-device').value = 'auto';
        $('md-lan').checked = !!(m.deployment && m.deployment.expose_lan);
        renderOptions(m);
        $('md-options').insertAdjacentHTML('beforeend', licenseBlock(m));
        $('md-info').textContent = T('hub.models.deployInfo', 'Downloads about {gb} GB (code, libraries, weights) onto the target machine. First start can take a long time.', { gb: m.disk_gb });
        $('mdeploy-err').classList.remove('show');
        syncDeployForm();
        $('m-deploy').hidden = false;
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
                if (o.type === 'text') return `<div class="aa-field hub-field"><label class="form-label" for="${id}">${esc(o.label)}</label><input type="url" class="form-input hub-mono" id="${id}" data-opt="${esc(o.key)}" value="${esc(v || '')}" placeholder="http://host.docker.internal:8120">${help}${o.key === 'msa_url' ? ` <button type="button" class="btn btn-secondary btn-sm" data-m-containers="colabfold-db">${esc(T('hub.models.setupDb', 'Set up the ColabFold database'))}</button>` : ''}</div>`;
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
            else if (d.mCheck) checkTarget(d.mCheck);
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
        $('md-target').addEventListener('change', syncDeployForm);
    }

    function autoRefresh() {
        clearTimeout(lib.autoTimer);
        lib.autoTimer = setTimeout(async () => {
            const panel = document.querySelector('[data-panel="models"]');
            if (panel && !panel.hidden && !document.hidden && !document.querySelector('#m-deploy:not([hidden])')) {
                try { await refresh(true); } catch (e) { /* keep the last view */ }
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
