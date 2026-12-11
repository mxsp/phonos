/* Model Library → Database: download public databases to this server, update and remove them.
 * Plugs into the hub: Object.assign(Hub, window.HubLocalDatabases(util)).
 *
 * One container serves all databases; the first download sets it up. Every signed-in user can then search
 * them in the Databases view (Offline). Everything goes through /api/admin/local-databases*.
 */
window.HubLocalDatabases = function (util) {
    'use strict';
    const { api, esc, toast, T, $ } = util;
    const ROOT = '/api/admin/local-databases';
    const call = (path, method, body) => api(ROOT + path, { method, body: JSON.stringify(body || {}) });
    const BUSY = ['queued', 'downloading', 'indexing'];
    const GROUPS = ['Proteins', 'Structures', 'Compounds', 'Annotation'];
    const st = { data: null, error: '', timer: null, open: false, busy: new Set(), html: '', folder: '' };

    const gb = (n) => {
        const v = Number(n || 0) / 1e9;
        return v >= 10 ? v.toFixed(0) + ' GB' : (v >= 1 ? v.toFixed(1) + ' GB' : Math.max(1, Math.round(v * 1000)) + ' MB');
    };
    const jobRunning = () => !!(st.data.job && st.data.job.status === 'running');
    const packBusy = (p) => !!p.job && BUSY.includes(p.job.state);
    const installed = () => st.data.packs.filter((p) => p.installed);

    function day(value) {
        const d = typeof value === 'number' ? new Date(value * 1000) : new Date(value);
        return isNaN(d) ? '' : d.toLocaleDateString();
    }

    const button = (what, label, cls, extra) => `<button type="button" class="btn ${cls || 'btn-secondary'} btn-sm" data-ld="${what}" ${extra || ''}>${esc(label)}</button>`;

    async function act(key, btn, fn, done) {
        if (st.busy.has(key)) return;
        st.busy.add(key);
        if (btn) btn.disabled = true;
        try { await fn(); if (done) toast(done); } catch (e) { toast(e.message, true); }
        st.busy.delete(key);
        if (btn && btn.isConnected) btn.disabled = false;
        await refresh();
    }

    /* ---------------- sections ---------------- */
    const PHASE = {
        queued: () => T('hub.databases.queued', 'Waiting for the database before it'),
        downloading: () => T('hub.databases.downloading', 'Downloading'),
        indexing: () => T('hub.databases.indexing', 'Building the search index'),
    };

    function progress(p) {
        const j = p.job;
        const pct = j.state === 'downloading' && j.percent != null ? Math.max(0, Math.min(100, Number(j.percent))) : null;
        let right = '';
        if (j.state === 'downloading') right = `${gb(j.downloaded_bytes)} / ${gb(j.total_bytes)}${pct == null ? '' : ` · ${Math.round(pct)}%`}`;
        else if (j.state === 'indexing' && j.entries) right = T('hub.databases.entries', '{n} entries', { n: Number(j.entries).toLocaleString() });
        const aria = pct == null ? '' : ` aria-valuemin="0" aria-valuemax="100" aria-valuenow="${Math.round(pct)}"`;
        return `<div class="lib-progress"><div class="lib-progress-row"><span>${esc(PHASE[j.state]())}</span><span>${esc(right)}</span></div>
            <div class="hub-bar${pct == null ? ' is-busy' : ''}" role="progressbar" aria-label="${esc(p.name)}"${aria}><i${pct == null ? '' : ` style="width:${pct}%"`}></i></div></div>`;
    }

    function badge(p) {
        if (packBusy(p)) return `<span class="hub-badge env">${esc(T('hub.databases.working', 'Installing'))}</span>`;
        if (p.installed) return `<span class="hub-badge ok">${esc(T('hub.databases.ready', 'Installed'))}</span>`;
        if (p.partial_bytes) return `<span class="hub-badge warn">${esc(T('hub.databases.partial', 'Unfinished'))}</span>`;
        return '';
    }

    function card(p) {
        const disk = st.data.disk || {};
        const fits = disk.usable_bytes == null || p.peak_bytes <= disk.usable_bytes + (p.partial_bytes || 0);
        const id = `data-id="${esc(p.id)}"`;
        const b = [];
        let body = '';
        if (packBusy(p)) {
            body = progress(p);
            b.push(button('cancel', T('common.cancel', 'Cancel'), '', id));
        } else {
            if (p.job && p.job.state === 'failed') body = `<p class="lib-note error">${esc(T('hub.databases.failed', 'The last download failed:'))} ${esc(p.job.error)}</p>`;
            if (!fits) {
                body += `<p class="lib-note warn">${esc(T('hub.databases.noSpace', 'Needs {need} of free space while installing; {free} can be used.', { need: gb(p.peak_bytes), free: gb(disk.usable_bytes) }))}</p>`;
            }
            const off = !fits || jobRunning() ? 'disabled' : '';
            if (p.installed) b.push(button('install', T('hub.databases.update', 'Update'), '', `${id} ${off}`));
            else b.push(button('install', p.partial_bytes ? T('hub.databases.continue', 'Continue download') : T('hub.library.download', 'Download'), 'btn-primary', `${id} ${off}`));
            if (p.installed || p.partial_bytes) b.push(button('remove', T('hub.models.remove', 'Remove'), 'btn-danger', id));
        }
        const pills = p.installed
            ? [T('hub.databases.entries', '{n} entries', { n: Number(p.entries || 0).toLocaleString() }), T('hub.databases.onDisk', '{size} on disk', { size: gb(p.bytes) }),
                p.release ? T('hub.databases.release', 'Data from {date}', { date: day(p.release) }) : '']
            : [T('hub.databases.download', 'Download {size}', { size: gb(p.download_bytes) }), T('hub.databases.diskUse', 'about {size} on disk', { size: gb(p.disk_bytes) })];
        return `<article class="lib-card${p.installed ? ' is-ready' : ''}"><div class="lib-card-top"><h3>${esc(p.name)}</h3>${badge(p)}</div>
            <p>${esc(T('hub.databases.about.' + p.id, p.description))}</p>
            <p><small>${esc(T('hub.databases.offline.' + p.id, p.offline))}</small></p>
            <div class="lib-meta">${pills.filter(Boolean).map((x) => `<span class="lib-pill">${esc(x)}</span>`).join('')}
                <span class="lib-pill"><a href="${esc(p.license_url)}" target="_blank" rel="noopener noreferrer">${esc(p.license)} ↗</a></span>
                <span class="lib-pill"><a href="${esc(p.source_url)}" target="_blank" rel="noopener noreferrer">${esc(T('hub.databases.source', 'Source'))} ↗</a></span></div>
            ${body}<div class="hub-actions">${b.join('')}</div></article>`;
    }

    function serviceHtml() {
        const d = st.data;
        const disk = d.disk || {};
        const have = installed();
        const fact = (label, value, after) => `<span>${esc(label)} <b>${esc(value)}</b>${after ? ` (${esc(after)})` : ''}</span>`;
        let state = `<span class="hub-badge none">${esc(T('hub.databases.none', 'Nothing installed'))}</span>`;
        if (jobRunning()) state = `<span class="hub-badge env">${esc(T('hub.ollama.working', 'Setting up'))}</span>`;
        else if (d.ready) state = `<span class="hub-badge ok">${esc(T('hub.ollama.ready', 'Ready'))}</span>`;
        else if (d.running) state = `<span class="hub-badge warn">${esc(T('hub.ollama.starting', 'Starting'))}</span>`;
        else if (d.installed) state = `<span class="hub-badge none">${esc(T('hub.ollama.stopped', 'Stopped'))}</span>`;
        let html = `<div class="lib-head"><div><h2>${esc(T('hub.databases.title', 'Databases on this server'))}</h2>
            <p>${esc(T('hub.databases.intro', 'Download databases once and search them without internet. Everyone with an account finds them under Databases → Offline.'))}</p></div>${state}</div>`;
        if (!d.docker.available) return html + `<p class="lib-note warn">${esc(T('hub.library.noDocker', 'Docker is not available on this server.'))} ${esc(d.docker.detail)}</p>`;
        if (jobRunning()) html += `<div class="lib-progress"><div class="lib-progress-row"><span>${esc(d.job.step)}</span></div><div class="hub-bar is-busy"><i></i></div></div>`;
        else if (d.job) html += `<p class="lib-note error">${esc(T('hub.ollama.jobFailed', 'The last change failed:'))} ${esc(d.job.error)}</p>`;
        if (d.error) html += `<p class="lib-note warn">${esc(d.error)}</p>`;
        if (d.installed && !d.running && !jobRunning()) html += `<p class="lib-note warn">${esc(T('hub.databases.stoppedHint', 'The database service is stopped, so nobody can search offline.'))}</p>`;
        html += `<div class="lib-facts">${d.ready ? fact(T('hub.databases.installedCount', 'Installed'), String(have.length)) + fact(T('hub.databases.used', 'Used'), gb(have.reduce((n, p) => n + (p.bytes || 0), 0) + d.kept_bytes)) : ''}
            ${d.kept_structures ? fact(T('hub.databases.kept', 'PDB structures kept offline'), String(d.kept_structures)) : ''}
            ${disk.free_bytes != null ? fact(T('hub.library.free', 'Free disk space'), gb(disk.free_bytes), disk.limited_by) : ''}
            ${d.data_dir ? fact(T('hub.databases.folder', 'Folder'), d.data_dir) : ''}</div>`;
        if (d.installed && !jobRunning()) {
            const b = [d.running ? button('stop', T('hub.models.stop', 'Stop')) : button('start', T('hub.models.start', 'Start'), 'btn-primary')];
            if (d.update_available) b.push(button('service-update', T('hub.databases.serviceUpdate', 'Update the service'), 'btn-primary'));
            b.push(button('remove-all', T('hub.databases.removeAll', 'Remove everything'), 'btn-danger'));
            html += `<div class="hub-actions">${b.join('')}</div>`;
        } else if (!d.installed && !jobRunning()) {
            html += `<details class="hub-help" id="ld-place"><summary>${esc(T('hub.databases.where', 'Choose where to store them'))}</summary>
                <div class="aa-field hub-field"><label class="form-label" for="ld-folder">${esc(T('hub.databases.folderLabel', 'Folder on this server (optional)'))}</label>
                <input type="text" class="form-input hub-mono" id="ld-folder" value="${esc(st.folder)}" maxlength="400" placeholder="/data/databases" spellcheck="false">
                <small class="hub-muted">${esc(T('hub.databases.folderHelp', 'Empty: a Docker volume. Otherwise an existing folder that user id 10001 may write to, for example on a larger disk. Can only be chosen before the first download.'))}</small></div></details>`;
        }
        return html;
    }

    function othersHtml() {
        const list = st.data.others || [];
        if (!list.length) return '';
        return `<h2 class="lib-section-title">${esc(T('hub.databases.others', 'Search databases for structure prediction'))}</h2><div class="lib-grid">` + list.map((o) => `
            <article class="lib-card"><div class="lib-card-top"><h3>${esc(o.name)}</h3>${o.state ? `<span class="hub-badge ${o.state === 'running' ? 'ok' : 'none'}">${esc(o.state)}</span>` : ''}</div>
                <p>${esc(T('hub.databases.about.' + o.template, o.description))}</p>
                <div class="lib-meta"><span class="lib-pill">${esc(T('hub.databases.huge', '200 GB to 2 TB'))}</span></div>
                <div class="hub-actions">${o.state
                    ? button('containers', T('hub.databases.openContainers', 'Open in Containers'))
                    : button('other', T('hub.models.setupContainers', 'Set up in Containers'), '', `data-id="${esc(o.template)}"`)}</div></article>`).join('') + '</div>';
    }

    function render() {
        const root = $('ld-root');
        if (!root) return false;
        let html;
        if (!st.data) {
            html = st.error
                ? `<div class="ml-error-card"><strong>${esc(T('hub.library.loadFail', 'Could not load this page'))}</strong><p>${esc(st.error)}</p>${button('reload', T('common.retry', 'Retry'))}</div>`
                : `<div class="ml-loading" role="status"><span class="ml-bars" aria-hidden="true"><i></i><i></i><i></i><i></i><i></i></span><span class="ml-loading-label">${esc(T('common.loading', 'Loading...'))}</span></div>`;
        } else {
            const groups = st.data.docker.available ? GROUPS.map((g) => {
                const rows = st.data.packs.filter((p) => p.group === g);
                return rows.length ? `<h2 class="lib-section-title">${esc(T('hub.databases.group.' + g.toLowerCase(), g))}</h2><div class="lib-grid">${rows.map(card).join('')}</div>` : '';
            }).join('') : '';
            html = `<div class="lib-stack"><div class="card"><div class="card-body lib-stack">${serviceHtml()}</div></div>${groups}${othersHtml()}</div>`;
            const count = $('lib-count-database');
            if (count) { count.hidden = !installed().length; count.textContent = String(installed().length); }
        }
        // Redraw only on change, and not while the folder field is being typed into.
        const typing = document.activeElement && document.activeElement.id === 'ld-folder';
        if (html !== st.html && !typing) {
            const placeOpen = $('ld-place') && $('ld-place').open;
            root.innerHTML = html;
            st.html = html;
            if (placeOpen && $('ld-place')) $('ld-place').open = true;
        }
        return !!st.data && (jobRunning() || st.data.packs.some(packBusy) || (st.data.running && !st.data.ready));
    }

    async function refresh() {
        clearTimeout(st.timer);
        try {
            st.data = await api(ROOT, { cache: 'no-store' });
            st.error = '';
        } catch (e) {
            st.error = e.message;
        }
        if (!st.open) return;
        const busy = render();
        clearTimeout(st.timer);
        st.timer = setTimeout(tick, busy ? 1500 : 15000);
    }

    function tick() {
        const pane = $('lib-pane-database');
        if (!st.open || !pane || !pane.offsetParent) return;  // another page or subtab is shown
        if (document.hidden) st.timer = setTimeout(tick, 5000); else refresh();
    }

    /* ---------------- events ---------------- */
    async function onClick(e) {
        const btn = e.target.closest('[data-ld]');
        if (!btn) return;
        const what = btn.dataset.ld;
        const id = btn.dataset.id;
        const p = id && st.data && st.data.packs.find((x) => x.id === id);
        const danger = { danger: true, ok: T('hub.models.remove', 'Remove') };
        switch (what) {
        case 'reload': st.error = ''; render(); refresh(); break;
        case 'install': {
            const folder = $('ld-folder') ? $('ld-folder').value.trim() : '';
            act(id, btn, () => call('/' + encodeURIComponent(id), 'POST', folder ? { data_dir: folder } : {}), T('hub.ollama.pullStarted', 'Download started.'));
            break;
        }
        case 'cancel': act(id, btn, () => call('/' + encodeURIComponent(id) + '/cancel', 'POST')); break;
        case 'remove':
            if (await window.hubConfirm(T('hub.databases.confirmRemove', 'Delete {name} from this server? Nobody can search it offline until it is downloaded again.', { name: p.name }), danger)) {
                act(id, btn, () => call('/' + encodeURIComponent(id), 'DELETE'));
            }
            break;
        case 'start': case 'stop': act('service', btn, () => call('/service/' + what, 'POST')); break;
        case 'service-update': act('service', btn, () => call('/service/update', 'POST')); break;
        case 'remove-all': {
            const text = st.data.data_dir
                ? T('hub.databases.confirmRemoveAllFolder', 'Remove the database service? The files in {folder} are kept; delete them yourself if you no longer need them.', { folder: st.data.data_dir })
                : T('hub.databases.confirmRemoveAll', 'Delete all downloaded databases and kept structures ({size})? This cannot be undone.', { size: gb(installed().reduce((n, x) => n + (x.bytes || 0), 0) + st.data.kept_bytes) });
            if (await window.hubConfirm(text, danger)) act('service', btn, () => call('', 'DELETE'));
            break;
        }
        case 'other': window.Hub.openContainerCreate(id); break;
        case 'containers': window.Hub.showTab('containers'); break;
        default: break;
        }
    }

    window.PhonosLibraryAreas = window.PhonosLibraryAreas || {};
    window.PhonosLibraryAreas.database = {
        open() {
            const root = $('ld-root');
            if (!root) return;
            st.open = true;
            st.html = '';
            if (!root.dataset.wired) {
                root.dataset.wired = '1';
                root.addEventListener('click', onClick);
                root.addEventListener('input', (e) => { if (e.target.id === 'ld-folder') st.folder = e.target.value; });
            }
            render();
            refresh();
        },
        close() { st.open = false; clearTimeout(st.timer); },
        async summary() {
            st.data = await api(ROOT, { cache: 'no-store' });
            const d = st.data;
            const disk = d.disk || {};
            const have = installed();
            const tile = {
                label: T('hub.library.tab.database', 'Database'),
                value: d.installed && !d.running ? T('hub.ollama.stopped', 'Stopped') : String(have.length),
                sub: !d.docker.available ? T('hub.library.noDocker', 'Docker is not available on this server.')
                    : T('hub.databases.summary', 'databases for offline search, {n} available', { n: d.packs.length }),
                state: d.installed && !d.running ? 'warn' : (have.length ? 'ok' : ''),
            };
            if (disk.free_bytes == null) return tile;
            const low = disk.usable_bytes < 2e9;
            return [tile, {
                label: T('hub.library.free', 'Free disk space'), value: gb(disk.free_bytes),
                sub: T('hub.library.freeSub', '{n} can be used for downloads', { n: gb(disk.usable_bytes) }) + (disk.limited_by ? ` (${disk.limited_by})` : ''),
                state: low ? 'warn' : '',
            }];
        },
    };
    return {};
};
