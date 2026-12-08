/* Server Settings → Endpoints: where each built-in model runs, the URL in use and why.
   Plugs into the hub: Object.assign(Hub, window.HubEndpoints(util)). */
window.HubEndpoints = function (util) {
    'use strict';
    const { api, esc, toast, T, $ } = util;
    const st = { data: null, filter: 'all', open: null, wired: false };

    // location kind -> [badge class, label, short help]
    const KIND = {
        'local-worker': ['ok', () => T('hub.ep.kindWorker', 'This server · GPU workers'), () => T('hub.ep.kindWorkerHelp', 'Runs on GPU workers registered in this lab.')],
        'local-container': ['ok', () => T('hub.ep.kindLocal', 'This server'), () => T('hub.ep.kindLocalHelp', 'A container on this machine. Data stays here.')],
        lan: ['ok', () => T('hub.ep.kindLan', 'Lab network'), () => T('hub.ep.kindLanHelp', 'A server on your network. Data stays in the lab.')],
        'self-hosted': ['warn', () => T('hub.ep.kindExternal', 'External server'), () => T('hub.ep.kindExternalHelp', 'A server outside your network. Inputs leave this server.')],
        cloud: ['env', () => T('hub.ep.kindCloud', 'NVIDIA cloud'), () => T('hub.ep.kindCloudHelp', "NVIDIA's hosted API. Inputs leave this server and need the NVIDIA API key.")],
        custom: ['none', () => T('hub.ep.kindCustom', 'Custom'), () => ''],
    };
    const SOURCE = {
        env: () => T('hub.ep.srcEnv', 'Environment variable'),
        override: () => T('hub.ep.srcOverride', 'Set here'),
        base: () => T('hub.ep.srcBase', 'NIM base URL'),
        default: () => T('hub.ep.srcDefault', 'Built-in default'),
    };
    const FILTERS = [
        ['all', () => T('hub.ep.fAll', 'All')],
        ['here', () => T('hub.ep.fHere', 'On this server / lab')],
        ['leaves', () => T('hub.ep.fLeaves', 'Data leaves the lab')],
        ['changed', () => T('hub.ep.fChanged', 'Changed from default')],
    ];

    const kindOf = (r) => KIND[(r.location || {}).kind] || KIND.custom;
    const here = (r) => ['local-worker', 'local-container', 'lan'].includes((r.location || {}).kind);

    function badge(r) {
        const [cls, label, help] = kindOf(r);
        const loc = r.location || {};
        const text = (loc.kind === 'cloud' && loc.label) ? loc.label : label();
        const title = (loc.kind === 'cloud' && loc.detail) ? loc.detail : help();
        return `<span class="hub-badge ${cls} ep-kind" title="${esc(title)}">${esc(text)}</span>`;
    }

    function urlCell(r) {
        if (!r.configurable) return `<span class="ml-muted">${esc(T('hub.ep.noEndpoint', 'No single endpoint (pipeline or local tool)'))}</span>`;
        const d = r.display || {};
        const restart = r.restart_pending
            ? `<div class="ep-pending" title="${esc(r.live_url || '')}">${esc(T('hub.ep.pending', 'Applies after a restart. Running now:'))} <code>${esc(r.live_url || '')}</code></div>` : '';
        return `<code class="ep-url"><b>${esc(d.origin || '')}</b><span>${esc(d.path || '')}</span></code>${restart}`;
    }

    function sourceCell(r) {
        if (!r.configurable) return '';
        const lbl = (SOURCE[r.source] || SOURCE.default)();
        const det = r.source === 'env' ? r.source_detail : (r.source === 'override' && r.source_detail !== r.id ? r.source_detail : '');
        return `<span class="ep-src ep-src-${esc(r.source)}">${esc(lbl)}</span>${det ? `<br><small class="hub-mono ml-muted">${esc(det)}</small>` : ''}`;
    }

    function rowHtml(r) {
        const lib = r.library;
        const libNote = lib ? `<br><small class="ml-muted">${esc(T('hub.ep.libModel', 'Model Library: {name}', { name: lib.name }))}${lib.deployed ? ' · ' + esc(T('hub.ep.deployed', 'deployed')) : ''}</small>` : '';
        const workers = r.workers ? `<br><small class="ml-muted">${esc(T('hub.ep.workers', '{n} GPU worker(s)', { n: r.workers }))}</small>` : '';
        const editBtn = r.configurable
            ? `<button class="btn btn-secondary btn-sm" data-ep-edit="${esc(r.id)}" aria-expanded="${st.open === r.id}">${esc(st.open === r.id ? T('common.close', 'Close') : T('hub.ep.change', 'Change'))}</button>` : '';
        const testBtn = r.configurable ? `<button class="btn btn-secondary btn-sm" data-ep-test="${esc(r.id)}">${esc(T('hub.ep.test', 'Test'))}</button>` : '';
        const needsKeyText = r.key_provider === 'alphagenome'
            ? T('hub.ep.needsAlphaGenomeKey', 'needs AlphaGenome key')
            : T('hub.ep.needsKey', 'needs NVIDIA key');
        return `<tr data-ep-row="${esc(r.id)}" class="${r.active ? '' : 'ep-inactive'}">
            <td><b>${esc(r.name)}</b><br><small class="hub-mono ml-muted">${esc(r.id)}</small>${libNote}</td>
            <td>${badge(r)}${workers}${r.needs_key ? `<br><small class="ml-muted">${esc(needsKeyText)}</small>` : ''}</td>
            <td class="ep-urlcell">${urlCell(r)}<div class="ep-testout" id="ep-out-${esc(r.id)}"></div></td>
            <td>${sourceCell(r)}</td>
            <td class="ep-actions">${testBtn}${editBtn}</td>
        </tr>${st.open === r.id ? editorHtml(r) : ''}`;
    }

    function editorHtml(r) {
        const lib = r.library;
        const isNim = !r.provider_id || r.provider_id === 'nvidia-nim';
        const defaultLabel = r.provider_id === 'alphagenome'
            ? T('hub.ep.modeDefaultAlphaGenome', 'Google DeepMind AlphaGenome API')
            : (isNim
                ? (st.data.base_is_cloud ? T('hub.ep.modeDefaultCloud', 'NVIDIA cloud') : T('hub.ep.modeDefaultBase', 'NIM base URL: {url}', { url: st.data.base_url }))
                : (r.default || T('hub.ep.srcDefault', 'Built-in default')));
        const choices = [`<label><input type="radio" name="ep-mode" value="default" ${r.source !== 'override' ? 'checked' : ''}> ${esc(T('hub.ep.modeDefault', 'Default'))}
            <small class="ml-muted">${esc(defaultLabel)}</small></label>`];
        if (lib && lib.suggested_url) {
            choices.push(`<label><input type="radio" name="ep-mode" value="library" ${r.source === 'override' && r.url === lib.suggested_url ? 'checked' : ''}> ${esc(T('hub.ep.modeLibrary', 'Model Library container on this server'))}
                <small class="hub-mono ml-muted">${esc(lib.suggested_url)}</small></label>`);
        } else if (lib && lib.deployable) {
            choices.push(`<label class="ep-disabled"><input type="radio" disabled> ${esc(T('hub.ep.modeLibraryNone', 'Model Library container'))}
                <small class="ml-muted">${esc(T('hub.ep.modeLibraryHint', 'Not deployed yet: deploy it in Model Library first.'))}</small></label>`);
        }
        const custom = r.source === 'override' && !(lib && r.url === lib.suggested_url);
        choices.push(`<label><input type="radio" name="ep-mode" value="custom" ${custom ? 'checked' : ''}> ${esc(T('hub.ep.modeCustom', 'Other server'))}</label>`);
        const placeholder = lib ? `http://192.168.1.50:${lib.default_port}${lib.api_path}` : 'http://gpu-server:8000' + (r.display || {}).path;
        return `<tr class="ep-editor"><td colspan="5">
            <form class="ep-form" data-ep-form="${esc(r.id)}">
                ${r.source === 'env' ? `<p class="hub-note">${esc(T('hub.ep.envLocked', 'The environment variable {env} sets this URL and wins over anything saved here. Remove it from .env to manage the endpoint here.', { env: r.env }))}</p>` : ''}
                <fieldset class="ep-modes"><legend class="sr-only">${esc(T('hub.ep.where', 'Where should this model run?'))}</legend>${choices.join('')}</fieldset>
                <div class="hub-inline">
                    <input type="url" class="form-input hub-mono" name="url" placeholder="${esc(placeholder)}" value="${esc(custom ? r.url : '')}" ${custom ? '' : 'disabled'} aria-label="${esc(T('hub.ep.urlLabel', 'Endpoint URL'))}">
                    <button type="button" class="btn btn-secondary btn-sm" data-ep-testform="${esc(r.id)}">${esc(T('hub.ep.test', 'Test'))}</button>
                    <button type="submit" class="btn btn-primary btn-sm">${esc(T('common.save', 'Save'))}</button>
                </div>
                <small class="ml-muted">${esc(T('hub.ep.pathHint', 'Full URL including the path. Self-hosted NIM and Phonos containers use: {path}', { path: (r.display || {}).path || '' }))}</small>
                <div class="ep-testout" id="ep-fout-${esc(r.id)}"></div>
            </form>
        </td></tr>`;
    }

    function render() {
        const d = st.data;
        const s = d.summary || {};
        const herePct = (s['local-worker'] || 0) + (s['local-container'] || 0) + (s.lan || 0);
        $('ep-summary').innerHTML = `
            <div class="ep-stat ok"><b>${herePct}</b><span>${esc(T('hub.ep.sumHere', 'run on this server or lab network'))}</span></div>
            <div class="ep-stat env"><b>${s.cloud || 0}</b><span>${esc(T('hub.ep.sumCloud', 'use cloud APIs'))}</span></div>
            <div class="ep-stat warn"><b>${s['self-hosted'] || 0}</b><span>${esc(T('hub.ep.sumExternal', 'use another external server'))}</span></div>
            <div class="ep-stat ${d.leaving ? 'warn' : 'ok'}"><b>${d.leaving || 0}</b><span>${esc(T('hub.ep.sumLeaving', 'send inputs outside the lab'))}</span></div>`;
        $('ep-filters').innerHTML = FILTERS.map(([k, l]) => `<button class="ep-chip${st.filter === k ? ' on' : ''}" data-ep-filter="${k}" aria-pressed="${st.filter === k}">${esc(l())}</button>`).join('');
        const q = ($('ep-search').value || '').trim().toLowerCase();
        const rows = (d.rows || []).filter((r) => {
            if (q && !(r.name + ' ' + r.id).toLowerCase().includes(q)) return false;
            if (st.filter === 'here') return here(r);
            if (st.filter === 'leaves') return !!(r.location || {}).data_leaves;
            if (st.filter === 'changed') return r.configurable && r.source !== 'default';
            return true;
        });
        $('ep-tbody').innerHTML = rows.length ? rows.map(rowHtml).join('') : `<tr><td colspan="5" class="hub-empty">${esc(T('hub.ep.none', 'No models match.'))}</td></tr>`;
        $('ep-restart').hidden = !(d.rows || []).some((r) => r.restart_pending);
    }

    async function refresh() {
        st.data = await api('/api/admin/endpoints');
        render();
    }

    function out(id, res) {
        const el = $(id);
        if (!el) return;
        el.className = 'ep-testout ' + (res.ok ? 'ok' : (res.loading ? 'warn' : 'error'));
        el.textContent = res.detail || (res.ok ? 'OK' : '—');
    }

    async function test(url, outId) {
        const el = $(outId);
        if (el) { el.className = 'ep-testout'; el.textContent = T('hub.keys.testing', 'Testing…'); }
        try { out(outId, await api('/api/admin/endpoints/test', { method: 'POST', body: JSON.stringify({ url }) })); }
        catch (e) { out(outId, { ok: false, detail: e.message }); }
    }

    function formUrl(form, r) {
        const mode = (form.querySelector('input[name="ep-mode"]:checked') || {}).value;
        if (mode === 'library') return r.library.suggested_url;
        if (mode === 'custom') return form.url.value.trim();
        return '';
    }

    async function save(form) {
        const r = st.data.rows.find((x) => x.id === form.dataset.epForm);
        const url = formUrl(form, r);
        const mode = (form.querySelector('input[name="ep-mode"]:checked') || {}).value;
        if (mode === 'custom' && !url) { out('ep-fout-' + r.id, { ok: false, detail: T('hub.ep.urlNeeded', 'Enter the endpoint URL.') }); return; }
        try {
            await api('/api/model-providers/builtin-override', { method: 'POST', body: JSON.stringify({ model_id: r.id, endpoint_url: url }) });
            toast(url ? T('hub.endpoints.saved', 'Saved.') : T('hub.endpoints.reset', 'Reset to default.'));
            st.open = null;
            await refresh();
        } catch (e) { out('ep-fout-' + r.id, { ok: false, detail: e.message }); }
    }

    function wire() {
        // Once per panel element: the main app inserts a fresh copy each time the view opens.
        const panel = document.querySelector('[data-panel="endpoints"]');
        if (!panel || panel.dataset.wired) return;
        panel.dataset.wired = '1';
        panel.addEventListener('click', (e) => {
            const b = e.target.closest('button');
            if (!b || !st.data) return;
            const d = b.dataset;
            if (d.epFilter) { st.filter = d.epFilter; render(); }
            else if (d.epEdit) { st.open = st.open === d.epEdit ? null : d.epEdit; render(); }
            else if (d.epTest) { const r = st.data.rows.find((x) => x.id === d.epTest); test(r.url, 'ep-out-' + r.id); }
            else if (d.epTestform) {
                const form = b.closest('form');
                const r = st.data.rows.find((x) => x.id === d.epTestform);
                const mode = (form.querySelector('input[name="ep-mode"]:checked') || {}).value;
                const url = formUrl(form, r);
                if (mode === 'custom' && !url) {
                    out('ep-fout-' + r.id, { ok: false, detail: T('hub.ep.urlNeeded', 'Enter the endpoint URL.') });
                    return;
                }
                const isNim = !r.provider_id || r.provider_id === 'nvidia-nim';
                const defaultTarget = (isNim && !st.data.base_is_cloud && st.data.base_url && r.display && r.display.path)
                    ? st.data.base_url.replace(/\/+$/, '') + r.display.path
                    : r.default;
                test(url || defaultTarget, 'ep-fout-' + r.id);
            }
        });
        panel.addEventListener('change', (e) => {
            if (e.target.name !== 'ep-mode') return;
            const input = e.target.closest('form').url;
            input.disabled = e.target.value !== 'custom';
            if (!input.disabled) input.focus();
        });
        panel.addEventListener('submit', (e) => {
            const form = e.target.closest('[data-ep-form]');
            if (!form) return;
            e.preventDefault();
            save(form);
        });
        $('ep-search').addEventListener('input', () => st.data && render());
    }

    return {
        async loadEndpoints() {
            wire();
            try {
                const res = await api('/api/model-providers');
                const nim = (res.providers || []).find((p) => p.id === 'nvidia-nim') || {};
                $('nim-base').value = nim.base_url || 'https://health.api.nvidia.com/v1';
                await refresh();
            } catch (e) { $('ep-tbody').innerHTML = `<tr><td colspan="5" class="hub-empty">${esc(e.message)}</td></tr>`; }
        },
        refreshEndpoints: refresh,
    };
};
