/* Server Settings → Containers. Plugs into the hub: Object.assign(Hub, window.HubContainers(util)). */
window.HubContainers = function (util) {
    'use strict';
    const { api, esc, toast, T, $ } = util;
    const post = (url, body) => api(url, { method: 'POST', body: JSON.stringify(body || {}) });

    const SECTIONS = [
        ['database', () => T('hub.containers.databases', 'Databases'), () => T('hub.containers.databasesDesc', 'PostgreSQL, pgvector and Redis for lab data, caches and job queues.')],
        ['refdb', () => T('hub.containers.refdbs', 'Reference databases'), () => T('hub.containers.refdbsDesc', 'Large search databases for structure prediction, such as the ColabFold / MMseqs2 MSA databases.')],
        ['notebook', () => T('hub.containers.notebooks', 'Notebook runtimes'), () => T('hub.containers.notebooksDesc', 'Kernel and JupyterLab runtimes for notebooks.')],
        ['model', () => T('hub.containers.models', 'Model servers'), () => T('hub.containers.modelsDesc', 'Self-hosted model containers. Images are built in Model Library.')],
        ['other', () => T('hub.containers.other', 'Other Docker containers'), () => T('hub.containers.otherDesc', 'Containers on this Docker host that Phonos did not create, such as older installs or compose stacks. You can start, stop, read logs and remove them.')],
    ];
    const st = { data: null, timer: null, logRef: null, logTimer: null, jobTimer: null, wired: false, cfg: null, pendingTemplate: null };

    function tplById(id) { return ((st.data && st.data.templates) || []).find((t) => t.id === id); }

    /* Template-specific settings: rendered from the server's schema, read back the same way. */
    function settingsFields(schema, values, prefix) {
        return (schema || []).map((s) => {
            const id = prefix + '-set-' + s.key;
            const v = values && s.key in values ? values[s.key] : s.default;
            const help = s.help ? `<small class="hub-muted ct-help">${esc(s.help)}</small>` : '';
            if (s.type === 'bool') {
                return `<label class="hub-switch"><input type="checkbox" id="${esc(id)}" ${v ? 'checked' : ''}><span><strong>${esc(s.label)}</strong>${help}</span></label>`;
            }
            if (s.type === 'multi') {
                const sel = Array.isArray(v) ? v : [];
                return `<fieldset class="aa-field hub-field ct-multi" id="${esc(id)}"><legend class="form-label">${esc(s.label)}</legend>
                    ${s.options.map((o) => `<label class="aa-check"><input type="checkbox" value="${esc(o.value)}" ${sel.includes(o.value) ? 'checked' : ''}> ${esc(o.label)}</label>`).join('')}${help}</fieldset>`;
            }
            if (s.type === 'choice') {
                return `<div class="aa-field hub-field"><label class="form-label" for="${esc(id)}">${esc(s.label)}</label>
                    <select class="form-select" id="${esc(id)}">${s.options.map((o) => `<option value="${esc(o.value)}" ${String(v) === o.value ? 'selected' : ''}>${esc(o.label)}</option>`).join('')}</select>${help}</div>`;
            }
            return `<div class="aa-field hub-field"><label class="form-label" for="${esc(id)}">${esc(s.label)}${s.required ? ' *' : ''}</label>
                <input type="text" class="form-input hub-mono" id="${esc(id)}" value="${esc(v || '')}" maxlength="400" placeholder="/srv/phonos/..." ${s.required ? 'required' : ''}>${help}</div>`;
        }).join('');
    }

    function readSettings(schema, prefix) {
        const out = {};
        (schema || []).forEach((s) => {
            const el = $(prefix + '-set-' + s.key);
            if (!el) return;
            if (s.type === 'bool') out[s.key] = el.checked;
            else if (s.type === 'multi') out[s.key] = Array.from(el.querySelectorAll('input:checked')).map((i) => i.value);
            else out[s.key] = el.value.trim();
        });
        return out;
    }

    function fmtBytes(n) {
        if (n == null) return '—';
        const u = ['B', 'KB', 'MB', 'GB', 'TB'];
        let i = 0; let v = Number(n);
        while (v >= 1024 && i < u.length - 1) { v /= 1024; i++; }
        return (v >= 10 || i === 0 ? v.toFixed(0) : v.toFixed(1)) + ' ' + u[i];
    }

    function stateBadge(c) {
        if (c.state === 'running') {
            if (c.health === 'unhealthy') return `<span class="hub-badge error">${esc(T('hub.containers.unhealthy', 'Unhealthy'))}</span>`;
            if (c.health === 'starting') return `<span class="hub-badge warn">${esc(T('hub.containers.starting', 'Starting'))}</span>`;
            return `<span class="hub-badge ok">${esc(c.health === 'healthy' ? T('hub.containers.healthy', 'Healthy') : T('hub.containers.running', 'Running'))}</span>`;
        }
        if (c.state === 'restarting') return `<span class="hub-badge warn">${esc(T('hub.containers.restarting', 'Restarting'))}</span>`;
        if (c.state === 'exited' || c.state === 'dead') return `<span class="hub-badge error">${esc(T('hub.containers.stopped', 'Stopped'))}</span>`;
        return `<span class="hub-badge none">${esc(c.state || '—')}</span>`;
    }

    function usage(c) {
        if (c.state !== 'running') return ['—', '—'];
        const cpu = c.cpu_percent == null ? '—' : c.cpu_percent.toFixed(1) + ' %';
        const mem = c.mem_bytes == null ? '—'
            : fmtBytes(c.mem_bytes) + (c.mem_limit ? ' / ' + fmtBytes(c.mem_limit) : '');
        const pct = Math.min(100, Math.max(0, Number(c.mem_percent || 0)));
        return [esc(cpu), `${esc(mem)}${c.mem_percent != null ? `<div class="hub-bar ct-bar"><i style="width:${pct}%"></i></div>` : ''}`];
    }

    function ports(c) {
        if (!(c.ports || []).length) return '<span class="ml-muted">—</span>';
        return c.ports.map((p) => `<code class="ct-port" title="${esc(p.ip || '')} → ${esc(p.container)}/${esc(p.proto)}">${esc(p.host)}</code>`).join(' ')
            + ` <small class="ml-muted">${esc(c.expose_lan ? T('hub.models.onLan', 'exposed to LAN') : T('hub.models.hostOnly', 'local only'))}</small>`;
    }

    function actions(c) {
        const id = esc(c.id);
        const b = [];
        if (c.managed_by === 'notebook_local') {
            b.push(`<button class="btn btn-secondary btn-sm" data-ct-act="stop" data-ct-id="${id}">${esc(T('hub.containers.stop', 'Stop'))}</button>`);
            if (c.notebook_id) {
                b.push(`<a class="btn btn-secondary btn-sm" href="/notebook?id=${encodeURIComponent(c.notebook_id)}" target="_blank" rel="noopener" title="${esc(T('hub.containers.openNotebook', 'Open notebook session'))}">${esc(T('hub.containers.notebook', 'Notebook'))} #${esc(c.notebook_id)}</a>`);
            }
            b.push(`<span class="hub-badge env" title="${esc(T('hub.containers.localNotebookHelp', 'Active zero-Docker local Python notebook runtime'))}">${esc(T('hub.containers.localNotebook', 'Local Python'))}</span>`);
            return `<div class="ct-actions">${b.join('')}</div>`;
        }
        if (c.state === 'running') {
            b.push(`<button class="btn btn-secondary btn-sm" data-ct-act="stop" data-ct-id="${id}">${esc(T('hub.containers.stop', 'Stop'))}</button>`);
            b.push(`<button class="btn btn-secondary btn-sm" data-ct-act="restart" data-ct-id="${id}">${esc(T('hub.containers.restart', 'Restart'))}</button>`);
        } else {
            b.push(`<button class="btn btn-primary btn-sm" data-ct-act="start" data-ct-id="${id}">${esc(T('hub.containers.start', 'Start'))}</button>`);
        }
        b.push(`<button class="btn btn-secondary btn-sm" data-ct-logs="${id}" data-ct-name="${esc(c.name)}">${esc(T('hub.models.logs', 'Logs'))}</button>`);
        if (c.autostart !== null && c.autostart !== undefined && !c.core) {
            b.push(`<button class="btn btn-secondary btn-sm${c.autostart ? ' active' : ''}" data-ct-autostart="${c.autostart ? '0' : '1'}" data-ct-id="${id}" aria-pressed="${c.autostart ? 'true' : 'false'}" title="${esc(T('hub.containers.autostartHelp', 'Off: it only runs when you start it. On: Phonos starts it whenever Phonos starts. Docker never starts it by itself.'))}">${esc(c.autostart ? T('hub.containers.autostartOn', 'Autostart: on') : T('hub.containers.autostartOff', 'Autostart: off'))}</button>`);
        }
        if (c.kind === 'model' && c.state === 'running' && c.template !== 'ollama') {
            b.push(`<button class="btn btn-secondary btn-sm" data-ct-register="${id}" title="${esc(T('hub.containers.registerHelp', 'Register as a runnable Custom Model'))}">${esc(T('hub.containers.register', 'Use in Phonos'))}</button>`);
        }
        if (c.core) {
            b.push(`<span class="hub-badge env" title="${esc(T('hub.containers.coreHelp', 'Phonos uses this Redis for job queues and live updates. It is started automatically with Phonos.'))}">${esc(T('hub.containers.core', 'Used by Phonos'))}</span>`);
        } else if (c.managed_by === 'containers') {
            b.push(`<button class="btn btn-secondary btn-sm" data-ct-settings="${id}" data-ct-name="${esc(c.name)}">${esc(T('hub.containers.settings', 'Settings'))}</button>`);
        } else if (c.managed_by === 'model_library') {
            b.push(`<button class="btn btn-secondary btn-sm" data-ct-goto="models" title="${esc(T('hub.containers.fromLibrary', 'Deployed by Model Library'))}">${esc(T('hub.tabs.models', 'Model Library'))}</button>`);
        } else if (c.managed_by === 'notebook_sandbox') {
            b.push(`<span class="hub-badge env" title="${esc(T('hub.containers.notebookSandboxHelp', 'Isolated Python sandbox container for Pandora & notebook code'))}">${esc(T('hub.containers.notebookSandbox', 'Python sandbox'))}</span>`);
        } else if (c.managed_by === 'notebook_kernel') {
            if (c.notebook_id) {
                b.push(`<a class="btn btn-secondary btn-sm" href="/notebook?id=${encodeURIComponent(c.notebook_id)}" target="_blank" rel="noopener" title="${esc(T('hub.containers.openNotebook', 'Open notebook session'))}">${esc(T('hub.containers.notebook', 'Notebook'))} #${esc(c.notebook_id)}</a>`);
            } else {
                b.push(`<span class="hub-badge env" title="${esc(T('hub.containers.notebookKernelHelp', 'Active notebook runtime container'))}">${esc(T('hub.containers.notebookKernel', 'Notebook kernel'))}</span>`);
            }
        } else if (c.compose_project) {
            b.push(`<span class="hub-badge none" title="${esc(T('hub.containers.composeHelp', 'Part of a Docker Compose project'))}">${esc(c.compose_project)}</span>`);
        }
        b.push(`<button class="btn btn-danger btn-sm" data-ct-remove="${id}" data-ct-name="${esc(c.name)}" data-ct-by="${esc(c.core ? 'core' : c.managed_by)}" title="${esc(T('hub.containers.remove', 'Remove'))}" aria-label="${esc(T('hub.containers.remove', 'Remove'))}">✕</button>`);
        return `<div class="ct-actions">${b.join('')}</div>`;
    }

    function templateName(id) {
        const t = (st.data.templates || []).find((x) => x.id === id);
        return t ? t.name : (id || '');
    }

    function renderSection(kind, title, desc) {
        const d = st.data;
        const rows = (d.containers || {})[kind] || [];
        const jobs = (d.jobs || []).filter((j) => (d.templates.find((t) => t.id === j.template) || {}).kind === kind);
        const avail = d.docker && d.docker.available;
        const body = rows.length || jobs.length
            ? `<table class="table hub-table ct-table">
                <thead><tr><th>${esc(T('hub.containers.name', 'Name'))}</th><th>${esc(T('hub.containers.status', 'Status'))}</th><th>CPU</th><th>${esc(T('hub.containers.mem', 'Memory'))}</th><th>${esc(T('hub.containers.ports', 'Ports'))}</th><th></th></tr></thead>
                <tbody>${jobs.map((j) => `<tr><td><b class="hub-mono">${esc(j.container_name)}</b><br><small class="ml-muted">${esc(templateName(j.template))}</small></td>
                    <td colspan="4"><span class="hub-badge env">${esc(T('hub.containers.creating', 'Creating'))}</span> <small>${esc(j.step)}</small></td><td></td></tr>`).join('')}
                ${rows.map((c) => { const [cpu, mem] = usage(c); const meta = [c.notebook_id ? `Notebook #${c.notebook_id}` : '', c.notebook_runtime || '', templateName(c.template), c.image].filter(Boolean).join(' · '); return `<tr>
                    <td><b class="hub-mono">${esc(c.name)}</b><br><small class="ml-muted">${esc(meta)}</small></td>
                    <td>${stateBadge(c)}<br><small class="ml-muted">${esc(c.status)}</small></td>
                    <td class="hub-mono">${cpu}</td><td class="hub-mono ct-mem">${mem}</td>
                    <td>${ports(c)}</td><td>${actions(c)}</td></tr>`; }).join('')}</tbody></table>`
            : `<div class="hub-empty">${esc(avail ? T('hub.containers.none', 'No containers yet.') : T('hub.containers.noneNoDocker', 'Nothing to show while Docker is unavailable.'))}</div>`;
        const tpls = (d.templates || []).filter((t) => t.kind === kind && !t.library);
        if (kind === 'other' && !rows.length) return '';
        return `<div class="card ct-section" data-ct-kind="${esc(kind)}">
            <div class="card-header ct-section-head">
                <div><h2 class="card-title">${esc(title)} <span class="hub-badge none">${rows.length}</span></h2><p class="hub-muted">${esc(desc)}</p></div>
                ${kind === 'other' ? '' : `<button class="btn btn-primary btn-sm" data-ct-new="${esc(kind)}" ${avail && tpls.length ? '' : 'disabled'}>${esc(T('hub.containers.new', 'New from template'))}</button>`}
            </div>
            <div class="card-body hub-table-wrap">${body}</div>
            <div class="ct-templates">${tpls.map((t) => `<span class="ct-tpl" title="${esc(t.description)}"><b>${esc(t.name)}</b> <code>${esc(t.image)}</code></span>`).join('')}</div>
        </div>`;
    }

    function render() {
        const d = st.data;
        const dk = d.docker || {};
        const pill = $('ct-docker');
        pill.className = 'hub-overall ' + (dk.available ? 'ok' : 'error');
        pill.textContent = dk.available ? 'DOCKER ' + (dk.version || '') : T('hub.containers.noDocker', 'DOCKER UNAVAILABLE');
        const dot = $('nav-dot-containers');
        if (dot) dot.className = 'hub-dot ' + (dk.available ? 'ok' : 'warn');
        const un = $('ct-unavailable');
        un.hidden = !!dk.available && !d.error;
        un.innerHTML = dk.available ? esc(d.error || '')
            : `<b>${esc(T('hub.containers.unavailable', 'Docker is not available on this server.'))}</b> ${esc(dk.detail || '')}
               <br><small>${esc(T('hub.containers.unavailableHelp', 'Install Docker Engine, start the daemon and add the user that runs Phonos to the "docker" group, then click Refresh. The templates below show what you can run once Docker is available.'))}</small>`;
        $('ct-sections').innerHTML = SECTIONS.map(([k, t, ds]) => renderSection(k, t(), ds())).join('');
    }

    /* ---------- models that wait for their first job (on-demand / dynamic FyreFly Cloud) ---------- */
    const od = { data: null };

    async function loadOndemand() {
        try { od.data = await api('/api/admin/model-ondemand'); } catch (e) { od.data = null; }
        renderOndemand();
    }

    function odWhen(ts) {
        if (!ts) return '—';
        const d = new Date(Number(ts) * 1000);
        return isNaN(d.getTime()) ? '—' : d.toLocaleString();
    }

    function renderOndemand() {
        const box = $('ct-ondemand');
        if (!box) return;
        const w = (od.data && od.data.waiting) || { models: [], counts: {} };
        const rows = w.models || [];
        const c = w.counts || {};
        const STATE = {
            asleep: ['env', T('hub.containers.odAsleep', 'Waiting for first job')],
            not_built: ['warn', T('hub.containers.odNotBuilt', 'Waiting — not built yet')],
            starting: ['warn', T('hub.containers.odStarting', 'Starting now…')],
            awake: ['ok', T('hub.containers.odAwake', 'Running (auto-stops)')],
            cloud: ['env', T('hub.containers.odCloud', 'GPU/VM boots on a job')],
        };
        const chips = `<span class="hub-badge none">${esc(T('hub.containers.odWaitingChip', '{n} waiting', { n: c.waiting || 0 }))}</span>
            <span class="hub-badge warn">${esc(T('hub.containers.odStartingChip', '{n} starting', { n: c.starting || 0 }))}</span>
            <span class="hub-badge ok">${esc(T('hub.containers.odAwakeChip', '{n} running', { n: c.awake || 0 }))}</span>`;
        const head = `<div class="card-header ct-section-head"><div>
                <h2 class="card-title">${esc(T('hub.containers.odTitle', 'Waiting for the first job'))} ${chips}</h2>
                <p class="hub-muted">${esc(T('hub.containers.odDesc', 'Models that are listed as available but not running yet: a container starts, or a cloud GPU/VM boots, when a job is submitted. Remove the waiting if a job should no longer start it.'))}</p>
            </div></div>`;
        if (!rows.length) {
            box.innerHTML = `<div class="card ct-section" data-ct-kind="ondemand">${head}
                <div class="card-body hub-empty">${esc(T('hub.containers.odNone', 'No model is waiting for a job right now.'))}</div></div>`;
            return;
        }
        box.innerHTML = `<div class="card ct-section" data-ct-kind="ondemand">${head}
            <div class="card-body hub-table-wrap"><table class="table hub-table ct-table">
                <thead><tr>
                    <th>${esc(T('hub.od.model', 'Model'))}</th>
                    <th>${esc(T('hub.containers.odWhere', 'Starts on'))}</th>
                    <th>${esc(T('hub.od.state', 'State'))}</th>
                    <th>${esc(T('hub.containers.odIdle', 'Idle stop / next stop'))}</th>
                    <th>${esc(T('hub.containers.odLast', 'Last job'))}</th>
                    <th></th>
                </tr></thead><tbody>
                ${rows.map((r) => {
                    const [cls, label] = STATE[r.state] || ['none', r.state || '—'];
                    const idle = r.state === 'cloud' ? T('hub.containers.odRelayIdle', 'relay idle time')
                        : r.state === 'awake'
                            ? (r.next_stop_min != null ? T('hub.containers.odNextStop', 'in {n} min', { n: r.next_stop_min }) : T('hub.containers.odAfterLast', 'after the last job'))
                            : (r.idle_minutes ? T('hub.containers.odAfterIdle', 'after {n} min idle', { n: r.idle_minutes }) : '—');
                    const acts = [];
                    if (r.state === 'awake') acts.push(`<button class="btn btn-secondary btn-sm" data-od-sleep="${esc(r.id)}">${esc(T('hub.containers.odSleepNow', 'Stop now'))}</button>`);
                    if (r.state === 'asleep' || (r.state === 'not_built' && r.deploy_if_missing))
                        acts.push(`<button class="btn btn-secondary btn-sm" data-od-wake="${esc(r.id)}">${esc(T('hub.od.start', 'Start now'))}</button>`);
                    acts.push(`<button class="btn btn-danger btn-sm" data-od-cancel="${esc(r.id)}">${esc(T('hub.containers.odCancel', 'Remove waiting'))}</button>`);
                    const note = r.state === 'not_built' && !r.deploy_if_missing
                        ? `<div class="ml-muted" style="font-size:11px">${esc(T('hub.containers.odNoBuild', 'Not built on the target; jobs will fail until it is deployed or "build if missing" is on.'))}</div>` : '';
                    return `<tr>
                        <td><b>${esc(r.name)}</b><br><small class="ml-muted">${esc(r.id)}${r.running_jobs ? ' · ' + esc(T('hub.od.jobs', '{n} job(s)', { n: r.running_jobs })) : ''}</small></td>
                        <td>${esc(r.target_name)}<br><small class="ml-muted">${esc(r.how === 'gpu' ? T('hub.containers.odGpu', 'cloud GPU on demand') : T('hub.containers.odContainer', 'container starts on a job'))}</small></td>
                        <td><span class="hub-badge ${cls}">${esc(label)}</span>${note}</td>
                        <td>${esc(idle)}</td>
                        <td>${esc(odWhen(r.last_used))}</td>
                        <td class="ct-actions">${acts.join('')}</td>
                    </tr>`;
                }).join('')}
                </tbody></table></div></div>`;
    }

    async function odAct(mid, verb, btn) {
        if (btn) btn.disabled = true;
        try {
            await post('/api/admin/model-ondemand/' + encodeURIComponent(mid) + '/' + verb);
            toast(verb === 'start' ? T('hub.od.starting', 'Starting… (building can take a while)') : T('hub.od.stopped2', 'Stopped.'));
        } catch (e) { toast(e.message, true); }
        if (btn) btn.disabled = false;
        await loadOndemand();
    }

    async function odCancel(mid, btn) {
        const row = (((od.data || {}).waiting || {}).models || []).find((r) => r.id === mid) || {};
        let msg = T('hub.containers.odCancelConfirm', 'Remove the waiting for {name}? A submitted job will no longer start it on {where}. The deployment and its weights stay, so you can still start it by hand.', { name: row.name || mid, where: row.target_name || '' });
        if (row.state === 'starting') msg += ' ' + T('hub.containers.odCancelBuild', 'A deploy that is running now is cancelled.');
        if (row.state === 'awake') msg += ' ' + T('hub.containers.odCancelRunning', 'It is running now and keeps running until you stop it.');
        const ok = typeof hubConfirm === 'function' ? await hubConfirm(msg, { danger: true, ok: T('hub.containers.odCancel', 'Remove waiting') }) : window.confirm(msg);
        if (!ok) return;
        if (btn) btn.disabled = true;
        try {
            await post('/api/admin/model-ondemand/' + encodeURIComponent(mid) + '/cancel');
            toast(T('hub.containers.odCancelled', 'Waiting removed. A submitted job no longer starts this model.'));
        } catch (e) { toast(e.message, true); }
        if (btn) btn.disabled = false;
        await loadOndemand();
    }

    async function refresh(quiet) {
        const remote = refreshRemote();  // remote workers answer more slowly: load them alongside
        const waiting = loadOndemand();
        try {
            st.data = await api('/api/admin/containers?stats=1');
            render();
        } catch (e) {
            if (!quiet) $('ct-sections').innerHTML = `<div class="hub-empty">${esc(e.message)}</div>`;
        }
        await Promise.allSettled([remote, waiting]);
    }

    /* ---------- containers on paired Local Remote Workers ---------- */
    function linkBadge(w) {
        if (w.link !== 'tunnel') return `<span class="hub-badge none">${esc(T('hub.containers.linkLan', 'LAN'))}</span>`;
        const mode = w.tunnel_mode === 'named' ? T('hub.containers.linkNamed', 'Named tunnel') : T('hub.containers.linkQuick', 'Quick tunnel');
        const cls = w.link_state === 'up' ? 'env' : (w.link_state === 'blocked' ? 'error' : 'warn');
        return `<span class="hub-badge ${cls}" title="${esc(T('hub.containers.linkTunnelHelp', 'Cloudflare Tunnel, end-to-end encrypted'))}">${esc(mode)}</span>`;
    }

    function remoteRow(w, c) {
        const tid = esc(w.id); const name = esc(c.name);
        const running = c.state === 'running';
        const btn = (verb, label, cls) => `<button class="btn ${cls || 'btn-secondary'} btn-sm" data-ct-ract="${verb}" data-ct-tid="${tid}" data-ct-cname="${name}">${esc(label)}</button>`;
        const acts = [
            running ? btn('stop', T('hub.containers.stop', 'Stop')) + btn('restart', T('hub.containers.restart', 'Restart'))
                : btn('start', T('hub.containers.start', 'Start'), 'btn-primary'),
            btn('logs', T('hub.models.logs', 'Logs')),
            `<button class="btn btn-danger btn-sm" data-ct-ract="remove" data-ct-tid="${tid}" data-ct-cname="${name}" aria-label="${esc(T('hub.containers.remove', 'Remove'))}">✕</button>`,
        ].join('');
        const status = running ? `<span class="hub-badge ok">${esc(T('hub.containers.running', 'Running'))}</span>`
            : `<span class="hub-badge error">${esc(c.state || T('hub.containers.stopped', 'Stopped'))}</span>`;
        const port = c.host_port ? (c.deployed && c.forward_port
            ? `${esc(T('hub.containers.viaLink', 'via encrypted link'))} <small class="hub-mono">127.0.0.1:${esc(c.forward_port)}</small>`
            : `<small class="hub-mono">${esc(c.host_port)}</small>`) : '';
        return `<tr><td><b>${name}</b>${c.model_id ? `<br><small class="ml-muted">${esc(c.model_id)}</small>` : ''}</td>
            <td>${status} <small class="ml-muted">${esc(c.status || '')}</small></td><td>${port}</td>
            <td class="ct-actions">${acts}</td></tr>`;
    }

    function renderRemote() {
        const box = $('ct-remote');
        if (!box) return;
        const workers = st.remote || [];
        if (!workers.length) { box.innerHTML = ''; return; }
        box.innerHTML = `<div class="card ct-section" data-ct-kind="remote">
            <div class="card-header"><h2 class="card-title">${esc(T('hub.containers.remote', 'Remote workers'))}</h2></div>
            <div class="card-body"><p class="hub-muted">${esc(T('hub.containers.remoteDesc', 'Model containers on paired Local Remote Workers. Phonos reaches them only through the encrypted link; deploy new ones in Model Library.'))}</p>
            ${workers.map((w) => `<div class="ct-remote-worker">
                <div class="ct-remote-head"><span class="hub-dot ${w.online ? 'ok' : 'error'}"></span> <b>${esc(w.name)}</b> ${linkBadge(w)}
                    <small class="hub-mono">${esc(w.address || '')}</small>
                    ${w.error ? `<small class="ml-bad">${esc(w.error)}</small>` : ''}</div>
                ${(w.containers || []).length ? `<table class="table ct-table"><thead><tr><th>${esc(T('hub.containers.name', 'Name'))}</th><th>${esc(T('hub.containers.status', 'Status'))}</th><th>${esc(T('hub.containers.ports', 'Ports'))}</th><th></th></tr></thead>
                    <tbody>${w.containers.map((c) => remoteRow(w, c)).join('')}</tbody></table>`
                    : (w.error ? '' : `<div class="hub-empty">${esc(T('hub.containers.noneRemote', 'No model containers on this machine yet.'))}</div>`)}
            </div>`).join('')}</div></div>`;
    }

    async function refreshRemote() {
        try {
            st.remote = (await api('/api/admin/remote-workers/containers', { cache: 'no-store' })).workers || [];
        } catch (e) { st.remote = st.remote || []; }
        renderRemote();
    }

    async function remoteAct(tid, name, verb, btn) {
        if (verb === 'remove') {
            const ok = await (window.hubConfirm ? window.hubConfirm(T('hub.containers.confirmRemoteRemove', 'Remove {name} from the remote worker? Its downloaded weights are deleted too.', { name }), { danger: true, ok: T('hub.containers.remove', 'Remove') }) : Promise.resolve(window.confirm(name)));
            if (!ok) return;
        }
        if (btn) btn.disabled = true;
        try {
            const r = await post('/api/admin/remote-workers/' + encodeURIComponent(tid) + '/containers/' + encodeURIComponent(name) + '/' + verb);
            if (verb === 'logs') {
                st.logRef = null;
                clearInterval(st.logTimer);
                $('ct-log-title').textContent = name;
                $('ct-log-health').innerHTML = '';
                $('ct-log').textContent = r.logs || T('hub.containers.noLogs', '(no output yet)');
                $('d-ctlog').hidden = false;
            } else {
                toast(r.detail || T('hub.containers.done', 'Done.'));
            }
        } catch (e) { toast(e.message, true); }
        if (btn) btn.disabled = false;
        if (verb !== 'logs') refreshRemote();
    }

    function schedule() {
        clearInterval(st.timer);
        st.timer = setInterval(() => {
            const panel = document.querySelector('[data-panel="containers"]');
            if (!panel || panel.hidden) { clearInterval(st.timer); return; }
            if (!document.hidden) refresh(true);
        }, 10000);
    }

    async function act(id, verb, btn) {
        if (btn) btn.disabled = true;
        try {
            await post('/api/admin/containers/' + encodeURIComponent(id) + '/' + verb);
            toast({ start: T('hub.containers.started', 'Started.'), stop: T('hub.containers.stoppedMsg', 'Stopped.'), restart: T('hub.containers.restarted', 'Restarted.') }[verb]);
        } catch (e) { toast(e.message, true); }
        refresh(true);
    }

    async function setAutostart(id, on, btn) {
        if (btn) btn.disabled = true;
        try {
            await api('/api/admin/containers/' + encodeURIComponent(id) + '/autostart', { method: 'PUT', body: JSON.stringify({ autostart: on }) });
            toast(on ? T('hub.containers.autostartSet', 'Phonos starts it when Phonos starts.') : T('hub.containers.autostartCleared', 'It only runs when you start it.'));
        } catch (e) { toast(e.message, true); }
        refresh(true);
    }

    /* ---------- create ---------- */
    function fillTemplate() {
        const t = st.data.templates.find((x) => x.id === $('mc-template').value);
        if (!t) return;
        $('mc-info').innerHTML = `${esc(t.description)}<br><code>${esc(t.image)}</code> · ${t.ports.map((p) => esc(p.label + ' ' + p.container)).join(', ')}`
            + (t.pull ? '' : `<br><small>${esc(t.build_hint)}</small>`);
        if (t.license_note) $('mc-info').innerHTML += `<div class="hub-note">${esc(t.license_note)}</div>`;
        $('mc-license').innerHTML = licenseBlock(t);
        $('mc-settings').innerHTML = settingsFields(t.settings, null, 'mc');
        $('mc-port').value = t.default_port;
        $('mc-mem').innerHTML = t.memory_mb.map((m) => `<option value="${m}" ${m === t.default_memory_mb ? 'selected' : ''}>${m >= 1024 ? m / 1024 + ' GB' : m + ' MB'}</option>`).join('');
        $('mc-cpus').innerHTML = t.cpus.map((c) => `<option value="${c}" ${c === 1 ? 'selected' : ''}>${c} CPU</option>`).join('');
        $('mc-gpu-row').hidden = !t.gpu;
        $('mc-gpu').checked = t.gpu === 'required';
        $('mc-gpu').disabled = t.gpu === 'required';
        if (!$('mc-name').dataset.touched) $('mc-name').value = t.id.replace(/^model-/, '').slice(0, 24);
    }

    /** Terms block for templates whose license must be accepted (same pattern as the Model Library deploy dialog). */
    function licenseBlock(t) {
        if (!t.requires_acceptance) return '';
        return `<fieldset class="ml-options"><legend>${esc(T('hub.models.licenseTerms', 'License terms'))}</legend>
            <p class="ml-muted">${esc(t.license || '')}${t.license_note ? ' — ' + esc(t.license_note) : ''}</p>
            ${t.terms_url ? `<p><a href="${esc(t.terms_url)}" target="_blank" rel="noopener noreferrer">${esc(T('hub.models.readTerms', 'Read the terms ↗'))}</a></p>` : ''}
            <label class="hub-switch"><input type="checkbox" id="mc-accept"><span><strong>${esc(T('hub.models.acceptLabel', 'I have read these terms and my use complies with them.'))}</strong></span></label></fieldset>`;
    }

    function openCreate(kind, templateId) {
        const tpls = st.data.templates.filter((t) => t.kind === kind && !t.library);
        $('mc-template').innerHTML = tpls.map((t) => `<option value="${esc(t.id)}" ${t.id === templateId ? 'selected' : ''}>${esc(t.name)}</option>`).join('');
        $('f-ct-create').reset();
        if (templateId) $('mc-template').value = templateId;
        delete $('mc-name').dataset.touched;
        $('mc-err').classList.remove('show');
        $('mc-progress').hidden = true;
        $('mc-submit').disabled = false;
        fillTemplate();
        $('m-ct-create').hidden = false;
        $('mc-name').focus();
    }

    async function submitCreate(e) {
        e.preventDefault();
        const err = $('mc-err');
        err.classList.remove('show');
        const body = {
            template: $('mc-template').value,
            name: $('mc-name').value.trim().toLowerCase(),
            host_port: Number($('mc-port').value),
            memory_mb: Number($('mc-mem').value),
            cpus: Number($('mc-cpus').value),
            gpu: !$('mc-gpu-row').hidden && $('mc-gpu').checked,
            expose_lan: $('mc-lan').checked,
            autostart: !!($('mc-autostart') && $('mc-autostart').checked),
            settings: readSettings((tplById($('mc-template').value) || {}).settings, 'mc'),
        };
        const tpl = tplById(body.template) || {};
        const accept = !!($('mc-accept') && $('mc-accept').checked);
        if (tpl.requires_acceptance && !accept) {
            err.textContent = T('hub.models.acceptFirst', 'Accept the license terms to continue.'); err.classList.add('show');
            return;
        }
        if (accept) body.accept_license = true;
        $('mc-submit').disabled = true;
        const start = async () => {
            const r = await post('/api/admin/containers', body);
            watchJob(r.job_id, $('mc-progress'), $('mc-submit'), (j) => { $('m-ct-create').hidden = true; showConnection(j.result); });
        };
        try {
            await start();
        } catch (ex) {
            const lic = ex.data && ex.data.license;
            if (lic && !body.accept_license) {
                // HTTP 409: the server wants the terms accepted first. Show them and retry with the flag.
                const msg = [lic.name, lic.license, lic.license_note, lic.terms_url].filter(Boolean).join('\n\n')
                    + '\n\n' + T('hub.models.acceptLabel', 'I have read these terms and my use complies with them.');
                if (await hubConfirm(msg, { ok: T('hub.containers.acceptCreate', 'Accept & create') })) {
                    body.accept_license = true;
                    if ($('mc-accept')) $('mc-accept').checked = true;
                    try { await start(); return; } catch (ex2) { ex = ex2; }
                } else { $('mc-submit').disabled = false; return; }
            }
            err.textContent = ex.message; err.classList.add('show');
            $('mc-submit').disabled = false;
        }
    }

    function watchJob(jobId, out, submitBtn, onDone) {
        out.hidden = false; out.className = 'hub-test-out';
        clearInterval(st.jobTimer);
        const tick = async () => {
            try {
                const j = (await api('/api/admin/containers/jobs/' + encodeURIComponent(jobId))).job;
                out.textContent = j.step;
                if (j.status === 'running') return;
                clearInterval(st.jobTimer);
                if (j.status === 'failed') {
                    out.className = 'hub-test-out error'; out.textContent = j.error;
                    submitBtn.disabled = false;
                } else {
                    onDone(j);
                }
                refresh(true);
            } catch (ex) { clearInterval(st.jobTimer); out.className = 'hub-test-out error'; out.textContent = ex.message; submitBtn.disabled = false; }
        };
        st.jobTimer = setInterval(tick, 1500);
        tick();
        refresh(true);
    }

    function showConnection(res) {
        const conn = (res && res.connection) || {};
        const secretsList = Object.entries(conn.secrets || {});
        if (!conn.url && !secretsList.length) { toast(T('hub.containers.createdMsg', 'Container created and started.')); return; }
        $('ms-name').textContent = res.name;
        $('ms-body').innerHTML = (conn.url ? `<div class="hub-url"><code>${esc(conn.url)}</code><button type="button" class="btn btn-secondary btn-sm" data-copy="${esc(conn.url)}">${esc(T('hub.copy', 'Copy'))}</button></div>` : '')
            + secretsList.map(([k, v]) => `<div class="hub-url"><small class="ct-secret-k">${esc(k)}</small><code>${esc(v)}</code><button type="button" class="btn btn-secondary btn-sm" data-copy="${esc(v)}">${esc(T('hub.copy', 'Copy'))}</button></div>`).join('');
        $('m-ct-secret').hidden = false;
    }

    /* ---------- per-container settings ---------- */
    function fmtGB(n) { return n == null ? '—' : fmtBytes(n); }

    async function loadData(id) {
        const box = $('mst-data');
        try {
            const d = (await api('/api/admin/containers/' + encodeURIComponent(id) + '/data')).data;
            if (!d.available) { box.innerHTML = `<div class="hub-note">${esc(d.detail)}</div>`; box.hidden = false; return; }
            const label = { ready: ['ok', T('hub.containers.dbReady', 'Ready')], downloading: ['env', T('hub.containers.dbDownloading', 'Downloading')],
                failed: ['error', T('hub.containers.dbFailed', 'Failed')], missing: ['none', T('hub.containers.dbMissing', 'Not downloaded')] };
            box.innerHTML = `<div class="ct-data-head"><strong>${esc(T('hub.containers.dbStatus', 'Database status'))}</strong>
                    <span class="hub-muted">${esc(T('hub.containers.disk', 'Disk'))}: ${esc(fmtGB(d.disk_used_bytes))} ${esc(T('hub.containers.used', 'used'))} · ${esc(fmtGB(d.disk_free_bytes))} ${esc(T('hub.containers.free', 'free'))}</span></div>
                <table class="table hub-table ct-table"><tbody>${(d.databases || []).filter((x) => x.selected || x.state === 'ready').map((x) => {
                    const [cls, txt] = label[x.state] || label.missing;
                    return `<tr><td>${esc(x.label)}</td><td><span class="hub-badge ${cls}">${esc(txt)}</span></td><td class="hub-mono">~${esc(x.approx_gb)} GB</td></tr>`; }).join('')}</tbody></table>
                ${d.running ? `<div class="hub-test-out">${esc(d.step)}</div>` : ''}
                ${d.error ? `<div class="hub-test-out error">${esc(d.error)}</div>` : ''}
                <div class="hub-actions">${d.ready ? `<span class="hub-badge ok">${esc(T('hub.containers.allReady', 'All selected databases ready'))}</span>`
                    : `<button type="button" class="btn btn-primary btn-sm" data-ct-init="${esc(id)}" ${d.running ? 'disabled' : ''}>${esc(d.running ? T('hub.containers.initialising', 'Initialising…') : T('hub.containers.initialise', 'Initialise / download'))}</button>
                       <small class="hub-muted">${esc(T('hub.containers.initHelp', 'Downloads the selected databases into the data folder. Large: check the free disk space first.'))}</small>`}</div>`;
            box.hidden = false;
        } catch (e) { box.innerHTML = `<div class="hub-note">${esc(e.message)}</div>`; box.hidden = false; }
    }

    async function openSettings(id, name) {
        $('mst-err').classList.remove('show');
        $('mst-progress').hidden = true;
        $('mst-submit').disabled = false;
        $('mst-name').textContent = name;
        $('mst-id').value = id;
        $('mst-data').hidden = true;
        try {
            const cfg = (await api('/api/admin/containers/' + encodeURIComponent(id) + '/settings')).config;
            const t = tplById(cfg.template);
            st.cfg = cfg;
            $('mst-port').value = cfg.host_port;
            $('mst-mem').innerHTML = t.memory_mb.map((m) => `<option value="${m}" ${m === cfg.memory_mb ? 'selected' : ''}>${m >= 1024 ? m / 1024 + ' GB' : m + ' MB'}</option>`).join('');
            $('mst-cpus').innerHTML = t.cpus.map((c) => `<option value="${c}" ${c === cfg.cpus ? 'selected' : ''}>${c} CPU</option>`).join('');
            $('mst-settings').innerHTML = settingsFields(t.settings, cfg.settings, 'mst');
            $('mst-gpu-row').hidden = !t.gpu;
            $('mst-gpu').checked = cfg.gpu;
            $('mst-gpu').disabled = t.gpu === 'required';
            $('mst-lan').checked = cfg.expose_lan;
            $('m-ct-settings').hidden = false;
            if (t.data_api) loadData(id);
        } catch (e) { toast(e.message, true); }
    }

    async function submitSettings(e) {
        e.preventDefault();
        const id = $('mst-id').value;
        const t = tplById(st.cfg.template);
        const body = {
            host_port: Number($('mst-port').value), memory_mb: Number($('mst-mem').value), cpus: Number($('mst-cpus').value),
            gpu: !$('mst-gpu-row').hidden && $('mst-gpu').checked, expose_lan: $('mst-lan').checked,
            settings: readSettings(t.settings, 'mst'),
        };
        $('mst-err').classList.remove('show');
        $('mst-submit').disabled = true;
        try {
            const r = await api('/api/admin/containers/' + encodeURIComponent(id) + '/settings', { method: 'PUT', body: JSON.stringify(body) });
            if (r.mode === 'recreate') {
                watchJob(r.job_id, $('mst-progress'), $('mst-submit'), () => { $('m-ct-settings').hidden = true; toast(T('hub.containers.reconfigured', 'Container recreated with the new settings.')); });
                return;
            }
            $('m-ct-settings').hidden = true;
            toast(r.mode === 'live' ? T('hub.containers.resized', 'Limits changed.') : T('hub.containers.noChange', 'Nothing changed.'));
            refresh(true);
        } catch (ex) { $('mst-err').textContent = ex.message; $('mst-err').classList.add('show'); $('mst-submit').disabled = false; }
    }

    async function initData(id, btn) {
        if (!(await hubConfirm(T('hub.containers.initConfirm', 'Start downloading the selected databases? This can take many hours and hundreds of GB.')))) return;
        btn.disabled = true;
        try { await post('/api/admin/containers/' + encodeURIComponent(id) + '/data/init'); toast(T('hub.containers.initStarted', 'Download started.')); } catch (e) { toast(e.message, true); }
        loadData(id);
    }

    async function registerModel(id, btn) {
        btn.disabled = true;
        try {
            const r = await post('/api/admin/containers/' + encodeURIComponent(id) + '/register');
            toast(T('hub.containers.registered', '{model} is now available under Custom Models.', { model: r.model }));
        } catch (e) { toast(e.message, true); }
        btn.disabled = false;
    }

    /* ---------- remove ---------- */
    const REMOVE_NOTES = {
        containers: () => T('hub.containers.removeHelp', 'The container is stopped and deleted. Its data volume is kept unless you tick the box below, so creating a container with the same name and template picks the data up again.'),
        model_library: () => T('hub.containers.removeModelHelp', 'The model server is stopped and deleted, and Model Library forgets the deployment. Jobs for this model go back to its default endpoint. The weights cache volume is kept, so deploying it again is quick.'),
        core: () => T('hub.containers.removeCoreHelp', 'Phonos uses this Redis for job queues and live updates. Until Phonos is restarted, running and queued jobs lose their live updates. On the next start Phonos creates it again with the same password; its data volume is kept.'),
        other: () => T('hub.containers.removeOtherHelp', 'Phonos did not create this container. It is stopped and deleted with its anonymous volumes. Named volumes are always kept, since another program may still use them.'),
    };
    function openRemove(id, name, by) {
        by = REMOVE_NOTES[by] ? by : 'containers';
        $('mr-id').value = id; $('mr-name').textContent = name; $('mr-by').value = by;
        $('mr-note').textContent = REMOVE_NOTES[by]();
        $('mr-data').checked = false; $('mr-core').checked = false;
        $('mr-data-row').hidden = by !== 'containers';
        $('mr-core-row').hidden = by !== 'core';
        $('mr-err').classList.remove('show');
        $('m-ct-remove').hidden = false;
    }

    async function submitRemove(e) {
        e.preventDefault();
        const id = $('mr-id').value;
        try {
            const by = $('mr-by').value;
            if (by === 'core' && !$('mr-core').checked) {
                $('mr-err').textContent = T('hub.containers.confirmCoreNeeded', 'Tick the box to confirm.'); $('mr-err').classList.add('show');
                return;
            }
            const r = await api('/api/admin/containers/' + encodeURIComponent(id), { method: 'DELETE',
                body: JSON.stringify({ delete_data: by === 'containers' && $('mr-data').checked, confirm_core: by === 'core' && $('mr-core').checked }) });
            $('m-ct-remove').hidden = true;
            toast(r.removed_volumes.length ? T('hub.containers.removedData', 'Container and data removed.')
                : (r.kept_volumes.length ? T('hub.containers.removed', 'Container removed. Its data volume was kept.') : T('hub.containers.removedPlain', 'Container removed.')));
            refresh(true);
        } catch (ex) { $('mr-err').textContent = ex.message; $('mr-err').classList.add('show'); }
    }

    /* ---------- logs & health ---------- */
    async function loadLog() {
        if (!st.logRef) return;
        const pre = $('ct-log');
        const tailEl = $('ct-log-tail');
        if (!pre || !tailEl) { closeLog(); return; }
        try {
            const [lg, info] = await Promise.all([
                api('/api/admin/containers/' + encodeURIComponent(st.logRef) + '/logs?tail=' + encodeURIComponent(tailEl.value)),
                api('/api/admin/containers/' + encodeURIComponent(st.logRef)),
            ]);
            const atBottom = pre.scrollTop + pre.clientHeight >= pre.scrollHeight - 20;
            pre.textContent = lg.logs || T('hub.containers.noLogs', '(no output yet)');
            if (atBottom) pre.scrollTop = pre.scrollHeight;
            const c = info.container; const h = c.health;
            $('ct-log-health').innerHTML = `<dl class="hub-kv ct-health">
                <dt>${esc(T('hub.containers.status', 'Status'))}</dt><dd>${esc(c.state)}${c.exit_code ? ' (exit ' + esc(c.exit_code) + ')' : ''}${c.restart_count ? ' · ' + esc(c.restart_count) + ' restarts' : ''}</dd>
                <dt>Health</dt><dd>${h ? esc(h.status + (h.failing_streak ? ' · ' + h.failing_streak + ' failing' : '')) : esc(T('hub.containers.noCheck', 'no health check'))}</dd>
                ${c.memory_limit ? `<dt>${esc(T('hub.containers.limits', 'Limits'))}</dt><dd>${esc(fmtBytes(c.memory_limit))}${c.cpus ? ' · ' + esc(c.cpus) + ' CPU' : ''}</dd>` : ''}
                ${c.error ? `<dt>Error</dt><dd class="ml-bad">${esc(c.error)}</dd>` : ''}
                ${h && h.log && h.log.length && h.status !== 'healthy' ? `<dt>Check</dt><dd class="hub-mono">${esc(h.log[h.log.length - 1].output)}</dd>` : ''}
            </dl>`;
        } catch (ex) { pre.textContent = ex.message; }
    }

    function openLog(id, name) {
        st.logRef = id;
        $('ct-log-title').textContent = name;
        $('ct-log').textContent = T('common.loading', 'Loading...');
        $('ct-log-health').innerHTML = '';
        $('d-ctlog').hidden = false;
        loadLog();
        clearInterval(st.logTimer);
        st.logTimer = setInterval(() => { if (!document.hidden) loadLog(); }, 5000);
    }

    function closeLog() { clearInterval(st.logTimer); st.logRef = null; const d = $('d-ctlog'); if (d) d.hidden = true; }

    function wire() {
        // Once per panel element: the main app inserts a fresh copy each time the view opens.
        const panel = document.querySelector('[data-panel="containers"]');
        if (!panel || panel.dataset.wired) return;
        panel.dataset.wired = '1';
        panel.addEventListener('click', (e) => {
            const t = e.target.closest('button');
            if (!t) return;
            const d = t.dataset;
            if (d.odWake) odAct(d.odWake, 'start', t);
            else if (d.odSleep) odAct(d.odSleep, 'stop', t);
            else if (d.odCancel) odCancel(d.odCancel, t);
            else if (d.ctRact) remoteAct(d.ctTid, d.ctCname, d.ctRact, t);
            else if (d.ctAct) act(d.ctId, d.ctAct, t);
            else if (d.ctAutostart) setAutostart(d.ctId, d.ctAutostart === '1', t);
            else if (d.ctLogs) openLog(d.ctLogs, d.ctName);
            else if (d.ctRemove) openRemove(d.ctRemove, d.ctName, d.ctBy);
            else if (d.ctNew) openCreate(d.ctNew);
            else if (d.ctSettings) openSettings(d.ctSettings, d.ctName);
            else if (d.ctRegister) registerModel(d.ctRegister, t);
            else if (d.ctGoto) window.Hub.showTab(d.ctGoto);
        });
        $('mc-template').addEventListener('change', fillTemplate);
        $('mc-name').addEventListener('input', () => { $('mc-name').dataset.touched = '1'; });
        $('f-ct-create').addEventListener('submit', submitCreate);
        $('f-ct-remove').addEventListener('submit', submitRemove);
        $('f-ct-settings').addEventListener('submit', submitSettings);
        $('m-ct-settings').addEventListener('click', (e) => {
            const b = e.target.closest('[data-ct-init]');
            if (b) initData(b.dataset.ctInit, b);
        });
        $('ct-log-tail').addEventListener('change', loadLog);
        if (!st.keyWired) {
            st.keyWired = true;
            document.addEventListener('keydown', (e) => { if (e.key === 'Escape') closeLog(); });
        }
    }

    return {
        async loadContainers() {
            wire();
            await refresh(false);
            schedule();
            if (st.pendingTemplate) {
                const t = tplById(st.pendingTemplate);
                st.pendingTemplate = null;
                if (t && st.data.docker.available) openCreate(t.kind, t.id);
                else if (t) toast(T('hub.containers.unavailable', 'Docker is not available on this server.'), true);
            }
        },
        /* Used by Model Library cards for models that are set up here (e.g. AlphaFold 3). */
        openContainerCreate(templateId) {
            st.pendingTemplate = templateId;
            window.Hub.showTab('containers');
        },
        refreshContainerLog: loadLog,
        closeContainerLog: closeLog,
    };
};
