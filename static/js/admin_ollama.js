/* Model Library → Ollama: the engine, installed models, downloads, "Try it" and "Use in Copilot".
 * Plugs into the hub: Object.assign(Hub, window.HubOllama(util)).
 *
 * Everything goes through /api/admin/ollama*; the browser never talks to Ollama itself. Model names,
 * licences and error texts come from outside and are escaped before they reach the page.
 */
window.HubOllama = function (util) {
    'use strict';
    const { api, esc, toast, T, $, csrf } = util;
    const ROOT = '/api/admin/ollama';
    const call = (path, method, body) => api(ROOT + path, { method, body: JSON.stringify(body || {}) });
    const st = { data: null, error: '', timer: null, open: false, busy: new Set(), q: '', fitOnly: true,
        chat: { model: '', messages: [], abort: null } };

    const gb = (n) => {
        const v = Number(n || 0) / 1e9;
        return v >= 10 ? v.toFixed(0) + ' GB' : (v >= 1 ? v.toFixed(1) + ' GB' : Math.max(1, Math.round(v * 1000)) + ' MB');
    };
    const mem = (mb) => `${Math.round(mb / 102.4) / 10} GB`;
    const tokens = (n) => `${Math.round(Number(n) / 1024)}K`;
    const running = (job) => !!job && job.status === 'running';
    const pulling = () => st.data.pulls.some((p) => p.state === 'running');

    /** Replace a section only when it changed, and never under the user's hands. */
    function put(id, html, force) {
        const el = $(id);
        if (!el || el._html === html) return;
        const a = document.activeElement;
        if (!force && a && el.contains(a) && /^(INPUT|SELECT|TEXTAREA)$/.test(a.tagName)) return;
        const opened = Array.from(el.querySelectorAll('details[open][id]')).map((d) => d.id);
        el.innerHTML = html;
        el._html = html;
        opened.forEach((d) => { if ($(d)) $(d).open = true; });
    }

    async function act(key, btn, fn) {
        if (st.busy.has(key)) return false;
        st.busy.add(key);
        if (btn) btn.disabled = true;
        let ok = true;
        try { await fn(); } catch (e) { ok = false; toast(e.message, true); }
        st.busy.delete(key);
        if (btn && btn.isConnected) btn.disabled = false;
        await refresh(ok);  // after an error keep what the user typed
        return ok;
    }

    /* ---------------- sections ---------------- */
    const FIT = {
        good: ['ok', () => T('hub.ollama.fitGood', 'Fits')],
        slow: ['warn', () => T('hub.ollama.fitSlow', 'Slow here')],
        tight: ['warn', () => T('hub.ollama.fitTight', 'Raise memory limit')],
        no: ['error', () => T('hub.ollama.fitNo', 'Too large')],
    };
    function fitBadge(f) {
        const [cls, label] = FIT[(f || {}).level] || FIT.slow;
        return `<span class="hub-badge ${cls}" title="${esc((f || {}).reason)}">${esc(label())}</span>`;
    }

    const pill = (text) => (text ? `<span class="lib-pill">${esc(text)}</span>` : '');
    const button = (what, label, cls, extra) => `<button type="button" class="btn ${cls || 'btn-secondary'} btn-sm" data-ol="${what}" ${extra || ''}>${esc(label)}</button>`;

    function progress(p) {
        const pct = p.percent == null ? null : Math.max(0, Math.min(100, Number(p.percent)));
        const size = p.total_bytes ? `${gb(p.downloaded_bytes)} / ${gb(p.total_bytes)}` : '';
        const aria = pct == null ? '' : ` aria-valuemin="0" aria-valuemax="100" aria-valuenow="${Math.round(pct)}"`;
        return `<div class="lib-progress">
            <div class="lib-progress-row"><span>${esc(p.phase)}</span><span>${esc(size)}${pct == null ? '' : ` · ${Math.round(pct)}%`}</span></div>
            <div class="hub-bar${pct == null ? ' is-busy' : ''}" role="progressbar" aria-label="${esc(p.label)}"${aria}><i${pct == null ? '' : ` style="width:${pct}%"`}></i></div>
        </div>`;
    }

    function settingsForm(values, installed) {
        const d = st.data;
        const s = values.settings || {};
        const memory = d.memory_presets.map((mb) => `<option value="${mb}" ${mb === values.memory_mb ? 'selected' : ''}>${mem(mb)}</option>`).join('');
        const fields = d.settings_schema.map((f) => {
            const id = 'ol-set-' + f.key;
            const help = f.help ? `<small class="hub-muted">${esc(T('hub.ollama.help.' + f.key, f.help))}</small>` : '';
            const label = `<label class="form-label" for="${esc(id)}">${esc(T('hub.ollama.field.' + f.key, f.label))}</label>`;
            if (f.type === 'choice') {
                const options = f.options.map((o) => `<option value="${esc(o.value)}" ${String(s[f.key]) === o.value ? 'selected' : ''}>${esc(T('hub.ollama.option.' + f.key + '_' + o.value, o.label))}</option>`).join('');
                return `<div class="aa-field hub-field">${label}<select class="form-select" id="${esc(id)}">${options}</select>${help}</div>`;
            }
            return `<div class="aa-field hub-field">${label}<input type="text" class="form-input hub-mono" id="${esc(id)}" value="${esc(s[f.key] || '')}" maxlength="400" placeholder="/srv/ollama" spellcheck="false">${help}</div>`;
        }).join('');
        const gpus = d.engine.gpus || [];
        const gpu = gpus.length
            ? `<label class="hub-switch"><input type="checkbox" id="ol-gpu" ${values.gpu ? 'checked' : ''}><span><strong>${esc(T('hub.ollama.useGpu', 'Use the NVIDIA GPU'))}</strong><small>${esc(gpus.map((g) => g.name).join(', '))}</small></span></label>` : '';
        return `<div class="lib-settings">
                <div class="aa-field hub-field"><label class="form-label" for="ol-memory">${esc(T('hub.ollama.memory', 'Memory limit'))}</label>
                    <select class="form-select" id="ol-memory">${memory}</select>
                    <small class="hub-muted">${esc(T('hub.ollama.memoryHelp', 'Shared with running biotech models. Larger models need more.'))}</small></div>
                ${fields}${gpu}
            </div>
            <div class="hub-actions">${installed ? button('save', T('common.save', 'Save'), 'btn-primary') : button('install', T('hub.ollama.install', 'Install Ollama'), 'btn-primary')}</div>`;
    }

    function readForm() {
        const settings = {};
        st.data.settings_schema.forEach((f) => { const el = $('ol-set-' + f.key); if (el) settings[f.key] = el.value.trim(); });
        const out = { memory_mb: Number($('ol-memory').value), settings };
        if ($('ol-gpu')) out.gpu = $('ol-gpu').checked;
        return out;
    }

    function engineBadge(e) {
        if (running(e.job)) return `<span class="hub-badge env">${esc(T('hub.ollama.working', 'Setting up'))}</span>`;
        if (e.ready) return `<span class="hub-badge ok">${esc(T('hub.ollama.ready', 'Ready'))}</span>`;
        if (e.running) return `<span class="hub-badge warn">${esc(T('hub.ollama.starting', 'Starting'))}</span>`;
        return `<span class="hub-badge none">${esc(e.installed ? T('hub.ollama.stopped', 'Stopped') : T('hub.ollama.notInstalled', 'Not installed'))}</span>`;
    }

    function engineHtml() {
        const e = st.data.engine;
        const job = e.job;
        const disk = st.data.disk || {};
        const fact = (label, value, after) => `<span>${esc(label)} <b>${esc(value)}</b>${after ? ` (${esc(after)})` : ''}</span>`;
        const free = disk.free_bytes == null ? '' : fact(T('hub.library.free', 'Free disk space'), gb(disk.free_bytes), disk.limited_by);
        const head = (text) => `<div class="lib-head"><div><h2>${esc(T('hub.ollama.title', 'Ollama engine'))}</h2><p>${esc(text)}</p></div>${engineBadge(e)}</div>`;
        const wrap = (body) => `<div class="card"><div class="card-body lib-stack">${body}</div></div>`;
        const intro = T('hub.ollama.intro', 'Run open language models on this server. Phonos installs and manages the engine; no separate Ollama is needed.');
        let jobHtml = '';
        if (running(job)) {
            jobHtml = `<div class="lib-progress"><div class="lib-progress-row"><span>${esc(job.step)}</span></div><div class="hub-bar is-busy"><i></i></div></div>`;
        } else if (job) {
            jobHtml = `<p class="lib-note error">${esc(T('hub.ollama.jobFailed', 'The last change failed:'))} ${esc(job.error)}</p>`;
        }

        if (!e.docker.available) {
            return wrap(head(intro) + `<p class="lib-note warn">${esc(T('hub.library.noDocker', 'Docker is not available on this server.'))} ${esc(e.docker.detail)}</p>`);
        }
        if (!e.installed) {
            const what = (e.gpus || []).length
                ? T('hub.ollama.installGpu', 'Phonos downloads the official Ollama release (1.7 GB) with its NVIDIA libraries. You choose models afterwards.')
                : T('hub.ollama.installCpu', 'This server has no NVIDIA GPU. Phonos downloads the official Ollama release (1.7 GB) but keeps only the parts it can use here, about 80 MB. You choose models afterwards.');
            return wrap(head(intro) + jobHtml
                + (running(job) ? '' : `<p class="lib-note">${esc(what)}</p>${settingsForm(e.defaults, false)}`)
                + `<div class="lib-facts">${free}</div>`);
        }
        const c = e.config;
        const b = [];
        if (!running(job)) {
            if (e.running) b.push(button('stop', T('hub.models.stop', 'Stop')), button('restart', T('hub.models.restart', 'Restart')));
            else b.push(button('start', T('hub.models.start', 'Start'), 'btn-primary'));
            if (e.update_available) b.push(button('update', T('hub.ollama.update', 'Update to {v}', { v: e.version }), 'btn-primary'));
            b.push(button('autostart', e.autostart ? T('hub.ollama.autostartOn', 'Starts with Phonos') : T('hub.ollama.autostartOff', 'Start with Phonos'),
                'btn-secondary' + (e.autostart ? ' active' : ''), `aria-pressed="${!!e.autostart}"`));
            b.push(button('remove', T('hub.models.remove', 'Remove'), 'btn-danger'));
        }
        return wrap(head(T('hub.ollama.installedText', 'Open language models run on this server. Prompts stay here; only model downloads use the internet.'))
            + `<div class="lib-facts">${fact(T('hub.ollama.version', 'Version'), e.engine_version || e.version)}
                ${fact(T('hub.ollama.memory', 'Memory limit'), mem(c.memory_mb))}
                ${fact(T('hub.ollama.field.context_length', 'Context length'), tokens(c.settings.context_length))}
                ${fact(T('hub.ollama.device', 'Runs on'), c.gpu ? 'GPU' : 'CPU')}${free}</div>`
            + (e.error ? `<p class="lib-note warn">${esc(e.error)}</p>` : '') + jobHtml
            + `<div class="hub-actions">${b.join('')}</div>
            <details class="hub-help" id="ol-settings"><summary>${esc(T('hub.ollama.settings', 'Settings'))}</summary>${settingsForm(c, true)}
                <p class="hub-muted">${esc(T('hub.ollama.settingsHelp', 'Changing the context length, folder or GPU restarts the engine. Downloaded models stay, unless you choose another folder.'))}</p></details>`);
    }

    function pullsHtml() {
        const list = st.data.pulls;
        if (!list.length) return '';
        const ended = {
            done: T('hub.ollama.pullDone', 'Installed'),
            cancelled: T('hub.ollama.pullCancelled', 'Cancelled. Starting it again continues where it stopped.'),
        };
        return `<h2 class="lib-section-title">${esc(T('hub.ollama.downloads', 'Downloads'))}</h2><div class="lib-grid">` + list.map((p) => {
            const on = p.state === 'running';
            const body = on ? progress(p) : (p.state === 'failed' ? `<p class="lib-note error">${esc(p.error)}</p>` : `<p>${esc(ended[p.state])}</p>`);
            return `<article class="lib-card"><div class="lib-card-top"><h3>${esc(p.label)}</h3><code>${esc(p.name)}</code></div>${body}
                <div class="hub-actions">${button('cancel', on ? T('common.cancel', 'Cancel') : T('hub.library.hide', 'Hide'), '', `data-name="${esc(p.name)}"`)}</div></article>`;
        }).join('') + '</div>';
    }

    function installedHtml() {
        const d = st.data;
        if (!d.engine.ready) return '';
        const head = `<h2 class="lib-section-title">${esc(T('hub.ollama.installedModels', 'Installed models'))} <small>${d.models.length}</small></h2>`;
        if (d.models_error) return head + `<p class="lib-note error">${esc(d.models_error)}</p>`;
        if (!d.models.length) return head + `<p class="lib-note">${esc(T('hub.ollama.noModels', 'No model yet. Download one below; a small one is enough to try it.'))}</p>`;
        return head + '<div class="lib-grid">' + d.models.map((m) => {
            const inCopilot = d.copilot.uses_engine && d.copilot.model === m.name;
            const caps = m.capabilities;
            const canChat = !caps.length || caps.includes('completion');
            const noTools = caps.length && !caps.includes('tools');
            const name = `data-name="${esc(m.name)}"`;
            const locked = d.copilot.env_locked ? ` disabled title="${esc(T('hub.ollama.envLocked', 'The Copilot endpoint is set in the server environment.'))}"` : '';
            return `<article class="lib-card is-ready"><div class="lib-card-top"><h3>${esc(m.label)}</h3>${fitBadge(m.fit)}</div>
                <code>${esc(m.name)}</code>
                <div class="lib-meta">${pill(gb(m.size_bytes))}${pill(m.params)}${pill(m.quantization)}${caps.filter((c) => c !== 'completion').map(pill).join('')}
                    ${m.loaded ? `<span class="hub-badge ok">${esc(T('hub.ollama.loaded', 'In memory'))}</span>` : ''}
                    ${inCopilot ? `<span class="hub-badge env">${esc(T('hub.ollama.inCopilot', 'Used by Copilot'))}</span>` : ''}</div>
                ${noTools && canChat ? `<p>${esc(T('hub.ollama.noTools', 'Cannot call tools: Copilot can talk with it, but not work with your data.'))}</p>` : ''}
                <div class="hub-actions">
                    ${canChat ? button('try', T('hub.ollama.try', 'Try it'), '', name) : ''}
                    ${canChat && !inCopilot ? button('copilot', T('hub.ollama.useInCopilot', 'Use in Copilot'), '', name + locked) : ''}
                    ${button('delete', T('hub.models.remove', 'Remove'), 'btn-danger', name)}
                </div></article>`;
        }).join('') + '</div>';
    }

    function catalogHtml() {
        const d = st.data;
        const ready = d.engine.ready;
        const q = st.q.toLowerCase();
        const open = d.catalog.filter((m) => !m.installed);
        const rows = open.filter((m) => (!st.fitOnly || m.fit.level !== 'no') && (!q || `${m.name} ${m.label} ${m.about}`.toLowerCase().includes(q)));
        const hidden = st.fitOnly ? open.filter((m) => m.fit.level === 'no').length : 0;
        const cards = rows.map((m) => {
            const accept = m.requires_acceptance && !m.license_accepted;
            const licence = m.terms_url ? `<a href="${esc(m.terms_url)}" target="_blank" rel="noopener noreferrer">${esc(m.license)} ↗</a>` : esc(m.license);
            return `<article class="lib-card"><div class="lib-card-top"><h3>${esc(m.label)}</h3>${fitBadge(m.fit)}</div>
                <p>${esc(m.about)}</p>
                <div class="lib-meta">${pill(gb(m.size_bytes))}${pill(m.params)}${m.tools ? pill(T('hub.ollama.tools', 'tools')) : ''}<span class="lib-pill">${licence}</span></div>
                <p><small>${esc(m.fit.reason)}</small></p>
                ${accept ? `<label class="lib-accept"><input type="checkbox" data-ol-accept><span>${esc(T('hub.ollama.accept', 'I have read and accept the licence terms of this model.'))}</span></label>` : ''}
                <div class="hub-actions">${button('pull', T('hub.library.download', 'Download'), 'btn-primary', `data-name="${esc(m.name)}" ${!ready || pulling() || accept ? 'disabled' : ''}`)}
                    <a class="btn btn-secondary btn-sm" href="${esc(m.page)}" target="_blank" rel="noopener noreferrer">${esc(T('hub.ollama.page', 'Model page ↗'))}</a></div></article>`;
        }).join('');
        const more = hidden ? `<p class="hub-muted">${esc(T('hub.ollama.hiddenHint', '{n} models are hidden because they need more memory than this server has.', { n: hidden }))}</p>` : '';
        return (ready ? '' : `<p class="lib-note">${esc(T('hub.ollama.needEngine', 'Install and start the engine to download a model.'))}</p>`)
            + `<div class="lib-grid">${cards || `<p class="hub-empty">${esc(T('hub.ollama.nothing', 'No model matches.'))}</p>`}</div>${more}`;
    }

    function skeleton() {
        const search = esc(T('hub.models.search', 'Search models'));
        const message = esc(T('hub.ollama.message', 'Message'));
        return `<div class="lib-stack">
            <div id="ol-engine"></div><div class="lib-stack" id="ol-pulls"></div><div class="lib-stack" id="ol-installed"></div>
            <div class="card" id="ol-chat" hidden><div class="card-body ol-chat">
                <div class="lib-head"><div><h2>${esc(T('hub.ollama.try', 'Try it'))}: <span id="ol-chat-model"></span></h2>
                    <p>${esc(T('hub.ollama.tryHelp', 'A quick test; this chat is not saved. The first answer takes longer while the model loads.'))}</p></div>
                    ${button('chat-close', T('common.close', 'Close'))}</div>
                <div class="ol-chat-log" id="ol-chat-log" aria-live="polite"></div>
                <form class="ol-chat-row" id="ol-chat-form"><textarea class="form-input" id="ol-chat-text" rows="1" maxlength="8000" aria-label="${message}" placeholder="${message}"></textarea>
                    <button type="submit" class="btn btn-primary" id="ol-chat-send">${esc(T('hub.ollama.send', 'Send'))}</button></form></div></div>
            <div class="lib-head"><div><h2>${esc(T('hub.ollama.catalog', 'Download a model'))}</h2><p>${esc(T('hub.ollama.catalogHelp', 'Larger models answer better and need more memory. For Copilot, choose one with tools.'))}</p></div>
                <label class="aa-check"><input type="checkbox" id="ol-fit" ${st.fitOnly ? 'checked' : ''}> <span>${esc(T('hub.ollama.fitOnly', 'Only what this server can run'))}</span></label>
                <input type="search" class="form-input ml-search" id="ol-search" placeholder="${search}" aria-label="${search}"></div>
            <div class="lib-stack" id="ol-catalog"></div>
            <details class="hub-help" id="ol-other"><summary>${esc(T('hub.ollama.other', 'Download another model by name'))}</summary>
                <form class="lib-form" id="ol-pull-form"><input type="text" class="form-input hub-mono" id="ol-pull-name" placeholder="qwen3:8b · hf.co/user/model-GGUF:Q4_K_M" aria-label="${esc(T('hub.ollama.modelName', 'Model name'))}" spellcheck="false" maxlength="240" required>
                    <button type="submit" class="btn btn-primary btn-sm">${esc(T('hub.library.download', 'Download'))}</button></form>
                <p class="hub-muted">${esc(T('hub.ollama.otherHelp', 'Any model from ollama.com or a GGUF repository on Hugging Face. Check its licence on the model page first.'))}</p></details>
        </div>`;
    }

    function render(force) {
        const root = $('ol-root');
        if (!root) return false;
        if (!st.data) {
            root.innerHTML = st.error
                ? `<div class="ml-error-card"><strong>${esc(T('hub.library.loadFail', 'Could not load this page'))}</strong><p>${esc(st.error)}</p>${button('reload', T('common.retry', 'Retry'))}</div>`
                : `<div class="ml-loading" role="status"><span class="ml-bars" aria-hidden="true"><i></i><i></i><i></i><i></i><i></i></span><span class="ml-loading-label">${esc(T('common.loading', 'Loading...'))}</span></div>`;
            return false;
        }
        if (!$('ol-engine')) { root.innerHTML = skeleton(); wireSkeleton(); }
        put('ol-engine', engineHtml(), force);
        put('ol-pulls', pullsHtml(), force);
        put('ol-installed', installedHtml(), force);
        put('ol-catalog', catalogHtml(), force);
        if (st.chat.model && !st.data.models.some((m) => m.name === st.chat.model)) closeChat();
        const count = $('lib-count-ollama');
        if (count) { count.hidden = !st.data.models.length; count.textContent = String(st.data.models.length); }
        const e = st.data.engine;
        return running(e.job) || pulling() || (e.running && !e.ready);
    }

    async function refresh(force) {
        clearTimeout(st.timer);
        try {
            st.data = await api(ROOT, { cache: 'no-store' });
            st.error = '';
        } catch (e) {
            st.error = e.message;
        }
        if (!st.open) return;
        const busy = render(force === true);
        clearTimeout(st.timer);
        st.timer = setTimeout(tick, busy ? 1500 : 15000);
    }

    function tick() {
        const pane = $('lib-pane-ollama');
        if (!st.open || !pane || !pane.offsetParent) return;  // another page or subtab is shown
        if (document.hidden) st.timer = setTimeout(tick, 5000); else refresh();
    }

    /* ---------------- try it ---------------- */
    function bubble(role, text) {
        const el = document.createElement('div');
        el.className = 'ol-msg ' + role;
        el.textContent = text;
        $('ol-chat-log').appendChild(el);
        return el;
    }

    function closeChat() {
        if (st.chat.abort) st.chat.abort.abort();
        st.chat = { model: '', messages: [], abort: null };
        if ($('ol-chat')) $('ol-chat').hidden = true;
    }

    function openChat(name) {
        closeChat();
        st.chat.model = name;
        $('ol-chat-model').textContent = name;
        $('ol-chat-log').textContent = '';
        $('ol-chat-send').textContent = T('hub.ollama.send', 'Send');
        $('ol-chat').hidden = false;
        $('ol-chat').scrollIntoView({ block: 'center' });
        $('ol-chat-text').focus();
    }

    /** Read the answer line by line; `onEvent` gets each JSON object. */
    async function stream(chat, signal, onEvent) {
        const res = await fetch(ROOT + '/chat', {
            method: 'POST', credentials: 'same-origin', signal,
            headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': csrf() },
            body: JSON.stringify({ name: chat.model, messages: chat.messages }),
        });
        if (!res.ok || !res.body) {
            const d = await res.json().catch(() => ({}));
            throw new Error(d.message || 'HTTP ' + res.status);
        }
        const reader = res.body.getReader();
        const decoder = new TextDecoder();
        let rest = '';
        for (;;) {
            const { done, value } = await reader.read();
            if (done) return;
            rest += decoder.decode(value, { stream: true });
            const lines = rest.split('\n');
            rest = lines.pop();
            lines.filter(Boolean).forEach((line) => onEvent(JSON.parse(line)));
        }
    }

    async function send(e) {
        e.preventDefault();
        const chat = st.chat;
        if (chat.abort) { chat.abort.abort(); return; }  // the button says "Stop" while an answer runs
        const text = $('ol-chat-text').value.trim();
        if (!text) return;
        $('ol-chat-text').value = '';
        chat.messages.push({ role: 'user', content: text });
        bubble('user', text);
        const out = bubble('assistant', '…');
        const abort = new AbortController();
        chat.abort = abort;
        $('ol-chat-send').textContent = T('hub.ollama.stopAnswer', 'Stop');
        let answer = '';
        let thinking = '';
        const draw = (stats) => {
            out.textContent = '';
            const add = (tag, cls, value) => { const el = document.createElement(tag); el.className = cls; el.textContent = value; out.appendChild(el); };
            if (thinking) add('span', 'ol-think', thinking.slice(-1500));
            out.appendChild(document.createTextNode(answer));
            if (stats) add('div', 'ol-stats', stats);
            out.parentNode.scrollTop = out.parentNode.scrollHeight;
        };
        let problem = '';
        try {
            await stream(chat, abort.signal, (ev) => {
                if (ev.error) problem = ev.error;
                if (ev.thinking) thinking += ev.thinking;
                if (ev.text) answer += ev.text;
                draw(ev.done && ev.tokens_per_s ? T('hub.ollama.speed', '{n} tokens, {s} per second', { n: ev.tokens, s: ev.tokens_per_s }) : '');
            });
            if (!problem && !answer) problem = T('hub.ollama.empty', 'The model sent an empty answer.');
        } catch (err) {
            if (!abort.signal.aborted) problem = err.message;
        }
        // The next question is sent with the whole chat, so it must not contain a question without an answer.
        if (answer && !problem) chat.messages.push({ role: 'assistant', content: answer }); else chat.messages.pop();
        if (problem) { out.className = 'ol-msg error'; out.textContent = problem; } else if (!answer) out.remove();
        chat.abort = null;
        if (st.chat === chat && $('ol-chat-send')) $('ol-chat-send').textContent = T('hub.ollama.send', 'Send');
    }

    /* ---------------- events ---------------- */
    function pull(name, accept, btn) {
        return act('pull', btn, async () => {
            await call('/models', 'POST', { name, accept_license: !!accept });
            toast(T('hub.ollama.pullStarted', 'Download started.'));
        });
    }

    async function onClick(e) {
        const btn = e.target.closest('[data-ol]');
        if (!btn) return;
        const name = btn.dataset.name;
        const what = btn.dataset.ol;
        const remove = { danger: true, ok: T('hub.models.remove', 'Remove') };
        switch (what) {
        case 'reload': st.error = ''; render(); refresh(); break;
        case 'install': act('engine', btn, () => call('/engine', 'POST', readForm())); break;
        case 'save':
            act('engine', btn, async () => {
                const r = await call('/engine', 'PUT', readForm());
                toast(r.mode === 'none' ? T('hub.ollama.noChange', 'Nothing changed.') : T('hub.ollama.saved', 'Settings saved.'));
            });
            break;
        case 'start': case 'stop': case 'restart': case 'update': act('engine', btn, () => call('/engine/' + what, 'POST')); break;
        case 'autostart': act('engine', btn, () => call('/engine/autostart', 'POST', { autostart: !st.data.engine.autostart })); break;
        case 'remove': {
            const size = gb(st.data.models.reduce((n, m) => n + m.size_bytes, 0));
            const text = st.data.engine.config.settings.models_dir
                ? T('hub.ollama.confirmRemoveFolder', 'Remove the Ollama engine? The models in your own folder are kept.')
                : T('hub.ollama.confirmRemove', 'Remove the Ollama engine and delete all downloaded models ({size})? This cannot be undone. To keep the models, stop the engine instead.', { size });
            if (await window.hubConfirm(text, remove)) act('engine', btn, () => call('/engine', 'DELETE', { delete_models: true }));
            break;
        }
        case 'pull': {
            const box = btn.closest('.lib-card').querySelector('[data-ol-accept]');
            pull(name, box && box.checked, btn);
            break;
        }
        case 'cancel': act('cancel:' + name, btn, () => call('/models/cancel', 'POST', { name })); break;
        case 'delete':
            if (await window.hubConfirm(T('hub.ollama.confirmDelete', 'Delete {name} from this server? You can download it again later.', { name }), remove)) {
                act('model:' + name, btn, () => call('/models', 'DELETE', { name }));
            }
            break;
        case 'try': openChat(name); break;
        case 'chat-close': closeChat(); break;
        case 'copilot':
            if (await window.hubConfirm(T('hub.ollama.confirmCopilot', 'Make {name} the default Copilot model for everyone on this server? Phonos first checks that it answers, which can take a minute.', { name }), { ok: T('hub.ollama.useInCopilot', 'Use in Copilot') })) {
                btn.textContent = T('hub.ollama.checking', 'Checking…');
                act('copilot', btn, async () => {
                    await call('/copilot', 'POST', { name });
                    toast(T('hub.ollama.copilotDone', 'Copilot now uses {name}.', { name }));
                }).then((ok) => { if (!ok && btn.isConnected) btn.textContent = T('hub.ollama.useInCopilot', 'Use in Copilot'); });
            }
            break;
        default: break;
        }
    }

    function wireSkeleton() {
        $('ol-search').addEventListener('input', (e) => { st.q = e.target.value.trim(); put('ol-catalog', catalogHtml(), true); });
        $('ol-fit').addEventListener('change', (e) => { st.fitOnly = e.target.checked; put('ol-catalog', catalogHtml(), true); });
        $('ol-chat-form').addEventListener('submit', send);
        $('ol-chat-text').addEventListener('keydown', (e) => {
            if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) { e.preventDefault(); if (!st.chat.abort) $('ol-chat-form').requestSubmit(); }
        });
        $('ol-pull-form').addEventListener('submit', async (e) => {
            e.preventDefault();
            if (await pull($('ol-pull-name').value.trim(), false, e.target.querySelector('button'))) $('ol-pull-name').value = '';
        });
        $('ol-catalog').addEventListener('change', (e) => {
            if (!e.target.matches('[data-ol-accept]')) return;
            e.target.closest('.lib-card').querySelector('[data-ol="pull"]').disabled = !e.target.checked || !st.data.engine.ready || pulling();
        });
    }

    window.PhonosLibraryAreas = window.PhonosLibraryAreas || {};
    window.PhonosLibraryAreas.ollama = {
        open() {
            const root = $('ol-root');
            if (!root) return;
            st.open = true;
            if (!root.dataset.wired) { root.dataset.wired = '1'; root.addEventListener('click', onClick); }
            render();
            refresh();
        },
        close() { st.open = false; clearTimeout(st.timer); closeChat(); },
        async summary() {
            st.data = await api(ROOT, { cache: 'no-store' });
            const e = st.data.engine;
            let value = '—';
            if (e.docker.available) {
                if (!e.installed) value = T('hub.ollama.notInstalled', 'Not installed');
                else if (e.ready) value = String(st.data.models.length);
                else value = e.running ? T('hub.ollama.starting', 'Starting') : T('hub.ollama.stopped', 'Stopped');
            }
            let sub = T('hub.ollama.summaryOff', 'Open language models on this server');
            if (!e.docker.available) sub = T('hub.library.noDocker', 'Docker is not available on this server.');
            else if (e.ready) sub = T('hub.ollama.summary', 'language models installed');
            return { label: T('hub.library.tab.ollama', 'Ollama'), value, sub, state: e.ready ? 'ok' : '' };
        },
    };
    return {};
};
