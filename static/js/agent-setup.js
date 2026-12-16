/* Phonos Pandora — first-time setup dialog.
 *
 * Three short steps: connect a model (tested with a real reply before anything is saved), choose how
 * freely Pandora works (Smart is preselected, so "Continue" is enough), and start. Administrators get
 * all three; everyone else starts at the second step.
 *
 * agent.js creates it with its own helpers: PhonosCopilotSetup.create({ root, h, icon, button, clear, api, hooks }).
 */
(function () {
    'use strict';

    const LEVELS = [
        ['smart', 'Smart', 'Recommended', 'Everything is available. Local jobs, sandboxed code and lookups just run. Pandora asks before anything leaves this server, changes your notebook or uses a control on your page.'],
        ['ask', 'Ask first', '', 'Every job, code run and change waits for your click.'],
        ['auto', 'Auto-run', '', 'Jobs, code and commands run without asking, cloud models included.'],
        ['ui_pilot', 'UI Pilot', '', 'Like Auto-run, and Pandora also clicks and types in the Phonos page.'],
    ];
    const CLOUD_ORDER = ['gemini', 'anthropic', 'openai', 'openrouter'];

    function create(deps) {
        const h = deps.h;
        const icon = deps.icon;
        const button = deps.button;
        const clear = deps.clear;
        const api = deps.api;
        const hooks = deps.hooks || {};
        let overlay = null;
        let body = null;
        let nav = null;
        let returnFocus = null;
        let step = 'model';
        let info = null;        // GET /setup
        let found = null;       // model servers on this machine; null while looking
        let models = [];        // models of the endpoint connected in this dialog
        let pick = null;        // { provider, base_url, label, keyless, hasKey }
        let level = 'smart';
        let busy = false;

        function steps() { return info && info.can_configure ? ['model', 'level', 'ready'] : ['level', 'ready']; }

        function close() {
            if (!overlay) return;
            document.removeEventListener('keydown', onKey, true);
            overlay.remove();
            overlay = null;
            if (returnFocus && returnFocus.focus) returnFocus.focus();
            if (hooks.closed) hooks.closed(info);
        }

        function onKey(event) {
            if (!overlay) return;
            if (event.key === 'Escape') { event.preventDefault(); event.stopPropagation(); if (!busy) close(); return; }
            if (event.key !== 'Tab') return;
            const nodes = Array.prototype.filter.call(
                overlay.querySelectorAll('button, input, select, summary, a[href]'),
                function (n) { return !n.disabled && n.offsetParent !== null; });
            if (!nodes.length) return;
            const first = nodes[0];
            const last = nodes[nodes.length - 1];
            if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last.focus(); }
            else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first.focus(); }
        }

        async function open(startAt) {
            if (overlay) return;
            returnFocus = document.activeElement;
            const data = await api('GET', '/setup');
            info = data.setup;
            models = [];
            pick = null;
            found = null;
            level = (hooks.currentLevel && hooks.currentLevel()) || 'smart';
            step = startAt || (info.can_configure && !info.ready ? 'model' : 'level');
            if (steps().indexOf(step) < 0) step = steps()[0];
            body = h('div', { class: 'pa-setup-body' });
            nav = h('ol', { class: 'pa-setup-steps', 'aria-label': 'Setup steps' });
            const shut = button('', 'pa-icon-btn', close, 'close');
            shut.setAttribute('aria-label', 'Close the setup');
            const card = h('div', { class: 'pa-setup-card', role: 'dialog', 'aria-modal': 'true', 'aria-label': 'Set up Pandora' }, [
                h('div', { class: 'pa-setup-head' }, [nav, shut]), body,
            ]);
            overlay = h('div', { class: 'pa-setup', id: 'pa-setup' }, [card]);
            deps.root.appendChild(overlay);
            document.addEventListener('keydown', onKey, true);
            render();
            if (info.can_configure) detect();
        }

        async function detect() {
            try { found = (await api('GET', '/setup/detect')).found || []; } catch (err) { found = []; }
            const host = overlay && overlay.querySelector('.pa-setup-found');
            if (host) renderFound(host);
        }

        function go(next) { step = next; render(); }

        function render() {
            const names = { model: 'Connect a model', level: 'How it works', ready: 'Start' };
            const order = steps();
            clear(nav);
            order.forEach(function (key, index) {
                nav.appendChild(h('li', { class: key === step ? 'is-active' : (index < order.indexOf(step) ? 'is-done' : ''),
                    'aria-current': key === step ? 'step' : null }, [names[key]]));
            });
            clear(body);
            if (step === 'model') renderModel();
            else if (step === 'level') renderLevel();
            else renderReady();
            const focus = body.querySelector('[data-focus]') || body.querySelector('button, input');
            if (focus) focus.focus();
        }

        // -- 1. model ---------------------------------------------------------
        function renderModel() {
            body.appendChild(h('h2', { text: info.ready ? 'Pandora has a model' : 'Connect a model' }));
            if (info.env_locked) {
                body.appendChild(h('p', { text: 'The model endpoint is set in the server environment: ' + info.provider_label + ' · ' + (info.model || 'no model') + '. Change it there.' }));
                body.appendChild(h('div', { class: 'pa-setup-actions' }, [button('Continue', 'pa-btn pa-btn-primary', function () { go('level'); })]));
                return;
            }
            if (info.ready) { renderConnected(); }
            else body.appendChild(h('p', { text: 'Pandora needs a language model. Use one that runs on this server, or a cloud provider with your API key.' }));

            const chooser = h('div', { class: 'pa-setup-choose' });
            const foundHost = h('div', { class: 'pa-setup-found' });
            renderFound(foundHost);
            chooser.appendChild(foundHost);
            chooser.appendChild(h('div', { class: 'pa-setup-label', text: 'Cloud provider' }));
            const grid = h('div', { class: 'pa-setup-grid' });
            const cloud = (info.presets || []).filter(function (p) { return !p.keyless; });
            cloud.sort(function (a, b) { return rank(a) - rank(b); });
            cloud.forEach(function (preset) {
                const key = (info.keys || []).find(function (k) { return k.id === preset.id; }) || {};
                grid.appendChild(option(preset.label.replace(/\s*\(.*\)$/, ''), key.set ? 'Key saved' : '', {
                    provider: preset.id, label: preset.label.replace(/\s*\(.*\)$/, ''), hasKey: !!key.set,
                }));
            });
            grid.appendChild(option('Own server', 'Any OpenAI-compatible address', { provider: 'custom', label: 'your server', custom: true }));
            chooser.appendChild(grid);
            const form = h('form', { class: 'pa-setup-form' });
            chooser.appendChild(form);
            if (info.ready) {
                const more = h('details', { class: 'pa-setup-change' }, [h('summary', { text: 'Use a different provider' }), chooser]);
                more.open = !!pick;
                body.appendChild(more);
            } else body.appendChild(chooser);
            renderForm(form);
        }

        function rank(preset) { const i = CLOUD_ORDER.indexOf(preset.id); return i < 0 ? 99 : i; }

        function option(title, note, value) {
            const on = !!pick && pick.provider === value.provider && (pick.base_url || '') === (value.base_url || '');
            return h('button', { type: 'button', class: 'pa-setup-option' + (on ? ' is-active' : ''), 'aria-pressed': on ? 'true' : 'false',
                onclick: function () {
                    pick = value;
                    Array.prototype.forEach.call(body.querySelectorAll('.pa-setup-option'), function (n) { n.classList.remove('is-active'); n.setAttribute('aria-pressed', 'false'); });
                    this.classList.add('is-active');
                    this.setAttribute('aria-pressed', 'true');
                    renderForm(body.querySelector('.pa-setup-form'));
                } }, [h('strong', { text: title }), note ? h('span', { text: note }) : null]);
        }

        function renderFound(host) {
            clear(host);
            if (found === null) { host.appendChild(h('p', { class: 'pa-muted', role: 'status', text: 'Looking for models on this server…' })); return; }
            if (!found.length) return;
            host.appendChild(h('div', { class: 'pa-setup-label', text: 'Found on this machine (no key needed)' }));
            const grid = h('div', { class: 'pa-setup-grid' });
            found.forEach(function (item) {
                grid.appendChild(option(item.label, item.models.length + (item.models.length === 1 ? ' model' : ' models') + ' on ' + item.where, {
                    provider: item.provider, base_url: item.base_url, label: item.label, keyless: true, models: item.models, model: item.model,
                }));
            });
            host.appendChild(grid);
        }

        function renderForm(form) {
            if (!form) return;
            clear(form);
            form.onsubmit = function (event) { event.preventDefault(); };
            if (!pick) return;
            let address = null;
            let key = null;
            let model = null;
            if (pick.custom) {
                address = h('input', { type: 'url', placeholder: 'http://192.168.1.20:8000/v1', 'aria-label': 'Server address' });
                form.appendChild(labelled('Server address', address));
            }
            if (pick.keyless && pick.models) {
                model = h('select', { class: 'pa-select', 'aria-label': 'Model' });
                pick.models.forEach(function (id) { model.appendChild(h('option', { value: id, text: id })); });
                model.value = pick.model;
                form.appendChild(labelled('Model', model));
            } else {
                key = h('input', { type: 'password', autocomplete: 'off', 'aria-label': 'API key',
                    placeholder: pick.hasKey ? 'A key is saved. Paste another to replace it.' : (pick.custom ? 'Only if the server needs one' : 'Paste your ' + pick.label + ' API key') });
                form.appendChild(labelled('API key', key, 'Stored encrypted on this server and never shown again.'));
            }
            const status = h('p', { class: 'pa-setup-status', role: 'status' });
            const submit = h('button', { type: 'submit', class: 'pa-btn pa-btn-primary' }, ['Connect']);
            form.appendChild(h('div', { class: 'pa-setup-actions' }, [submit]));
            form.appendChild(status);
            form.onsubmit = function (event) {
                event.preventDefault();
                const payload = { provider: pick.provider };
                if (pick.base_url) payload.base_url = pick.base_url;
                if (address) payload.base_url = address.value.trim();
                if (key && key.value.trim()) payload.api_key = key.value.trim();
                if (model) payload.model = model.value;
                connect(payload, submit, status);
            };
            (address || key || model).focus();
        }

        function labelled(text, input, hint) {
            return h('label', { class: 'pa-field' }, [h('span', { class: 'pa-field-label', text: text }), input,
                hint ? h('span', { class: 'pa-field-hint', text: hint }) : null]);
        }

        async function connect(payload, submit, status) {
            if (busy) return;
            busy = true;
            submit.disabled = true;
            status.classList.remove('is-error');
            status.textContent = 'Connecting and waiting for a first reply…';
            try {
                const data = await api('POST', '/setup/connect', payload);
                info = data.setup;
                models = data.models || [];
                pick = null;
                if (hooks.connected) await hooks.connected(info);
                if (overlay) render();
            } catch (err) {
                status.classList.add('is-error');
                status.textContent = err.message;
                submit.disabled = false;
            } finally { busy = false; }
        }

        // The connected model, with the subagent model next to it.
        function renderConnected() {
            body.appendChild(h('p', { class: 'pa-setup-ok' }, [icon('check', 16),
                h('span', { text: info.provider_label + ' · ' + info.model })]));
            const status = h('p', { class: 'pa-setup-status', role: 'status' });
            const fields = h('div', { class: 'pa-setup-fields' });
            const main = h('select', { class: 'pa-select', 'aria-label': 'Pandora model' });
            const sub = h('select', { class: 'pa-select', 'aria-label': 'Subagent model' });
            const fill = function () {
                clear(main);
                clear(sub);
                sub.appendChild(h('option', { value: '', text: 'Same as Pandora' }));
                const ids = models.map(function (m) { return m.id; });
                if (ids.indexOf(info.model) < 0) ids.unshift(info.model);
                ids.forEach(function (id) {
                    main.appendChild(h('option', { value: id, text: id }));
                    sub.appendChild(h('option', { value: id, text: id }));
                });
                main.value = info.model;
                const agents = info.agents || {};
                if (agents.source === 'agent default' && agents.model !== info.model) {
                    if (ids.indexOf(agents.model) < 0) sub.appendChild(h('option', { value: agents.model, text: agents.model }));
                    sub.value = agents.model;
                }
            };
            fill();
            if (!models.length) {
                api('GET', '/models').then(function (data) { models = data.models || []; fill(); }).catch(function () { /* keep the current model */ });
            }
            main.addEventListener('change', function () { connect({ provider: info.provider || 'custom', base_url: info.base_url, model: main.value }, main, status); });
            sub.addEventListener('change', async function () {
                status.classList.remove('is-error');
                status.textContent = 'Saving…';
                try {
                    await api('PUT', '/settings', { subagent_profile: sub.value ? 'default' : '', subagent_model: sub.value });
                    info = (await api('GET', '/setup')).setup;
                    status.textContent = sub.value ? 'Subagents use ' + sub.value + '.' : 'Subagents use the same model as Pandora.';
                    if (hooks.connected) hooks.connected(info);
                } catch (err) { status.classList.add('is-error'); status.textContent = err.message; }
            });
            fields.appendChild(labelled('Pandora model', main));
            fields.appendChild(labelled('Subagent model', sub, 'Helpers that research in parallel. A faster, cheaper model works well.'));
            body.appendChild(fields);
            body.appendChild(status);
            const next = button('Continue', 'pa-btn pa-btn-primary', function () { go('level'); });
            next.dataset.focus = '1';
            body.appendChild(h('div', { class: 'pa-setup-actions' }, [next]));
        }

        // -- 2. level -----------------------------------------------------------
        function renderLevel() {
            const allowed = (hooks.allowedLevels && hooks.allowedLevels())
                || (info && !info.can_configure && Array.isArray(info.user_levels) && info.user_levels.length ? info.user_levels : null);
            const visibleLevels = allowed
                ? LEVELS.filter(function (item) { return allowed.indexOf(item[0]) >= 0; })
                : LEVELS;
            const choices = visibleLevels.length ? visibleLevels : LEVELS;
            if (!choices.some(function (item) { return item[0] === level; })) {
                level = choices.some(function (item) { return item[0] === 'smart'; }) ? 'smart' : choices[0][0];
            }
            body.appendChild(h('h2', { text: 'How freely should Pandora work?' }));
            body.appendChild(h('p', { text: 'Choose how freely Pandora works. You can change this for any chat in the options next to the message box.' }));
            const cards = h('div', { class: 'pa-setup-levels', role: 'radiogroup', 'aria-label': 'How freely Pandora works' });
            choices.forEach(function (item) {
                const input = h('input', { type: 'radio', name: 'pa-setup-level', value: item[0] });
                input.checked = level === item[0];
                if (input.checked) input.dataset.focus = '1';
                input.addEventListener('change', function () { level = item[0]; });
                cards.appendChild(h('label', { class: 'pa-setup-level' }, [input, h('span', {}, [
                    h('strong', { text: item[1] }), item[2] ? h('em', { text: item[2] }) : null, h('span', { text: item[3] }),
                ])]));
            });
            body.appendChild(cards);
            body.appendChild(h('p', { class: 'pa-setup-baller' }, [icon('bolt', 16),
                h('span', { text: 'New chats start in Baller mode: full autonomy, up to 8 parallel subagents and a much larger step budget. Switch it off next to the message box (Standard or Expert interface) when a chat should check in more often.' })]));
            let everyone = null;
            if (info.can_configure) {
                everyone = h('input', { type: 'checkbox' });
                body.appendChild(h('label', { class: 'pa-check' }, [everyone, h('span', { text: 'Also make this the default for everyone on this server' })]));
            }
            const status = h('p', { class: 'pa-setup-status', role: 'status' });
            const next = button('Continue', 'pa-btn pa-btn-primary', async function () {
                next.disabled = true;
                try {
                    await hooks.saveLevel(level);
                    // "UI Pilot" is a personal choice; the server default goes as far as Auto-run.
                    if (everyone && everyone.checked) await api('PUT', '/settings', { permission_default: level === 'ui_pilot' ? 'auto' : level });
                    go('ready');
                } catch (err) { status.classList.add('is-error'); status.textContent = err.message; next.disabled = false; }
            });
            const back = info.can_configure ? button('Back', 'pa-btn', function () { go('model'); }) : null;
            body.appendChild(h('div', { class: 'pa-setup-actions' }, [next, back]));
            body.appendChild(status);
        }

        // -- 3. ready -------------------------------------------------------------
        function renderReady() {
            if (!info.ready) {
                body.appendChild(h('h2', { text: 'Almost there' }));
                body.appendChild(h('p', { text: info.can_configure ? 'Your choice is saved. Pandora still needs a model before it can answer.'
                    : 'Your choice is saved. An administrator still needs to connect a model before Pandora can answer.' }));
                body.appendChild(h('div', { class: 'pa-setup-actions' }, [info.can_configure
                    ? button('Connect a model', 'pa-btn pa-btn-primary', function () { go('model'); }) : button('Close', 'pa-btn pa-btn-primary', close)]));
                return;
            }
            body.appendChild(h('h2', { text: 'Pandora is ready' }));
            body.appendChild(h('p', { text: 'Start with one of these, or ask your own question.' }));
            const list = h('div', { class: 'pa-setup-prompts' });
            ['What can I do in this project, and what should I do first?',
                'Find the best structure of human EGFR kinase and show it to me.',
                'Which bio-models can I run right now, and what is each good for?'].forEach(function (text) {
                list.appendChild(h('button', { type: 'button', class: 'pa-setup-option', onclick: function () { close(); hooks.ask(text); } }, [h('span', { text: text })]));
            });
            body.appendChild(list);
            const status = h('p', { class: 'pa-setup-status', role: 'status' });
            if (info.can_configure && info.enabled_source !== 'environment') {
                const on = h('input', { type: 'checkbox' });
                on.checked = !!info.enabled;
                on.addEventListener('change', async function () {
                    try {
                        info.enabled = (await api('POST', '/enabled', { enabled: on.checked })).enabled;
                        status.textContent = info.enabled ? 'Every signed-in user can use Pandora now.' : 'Only administrators see Pandora.';
                        if (hooks.connected) hooks.connected(info);
                    } catch (err) { on.checked = !on.checked; status.classList.add('is-error'); status.textContent = err.message; }
                });
                body.appendChild(h('label', { class: 'pa-check' }, [on, h('span', { text: 'Let every signed-in user use Pandora' })]));
            }
            const start = button('Start chatting', 'pa-btn pa-btn-primary', function () { close(); hooks.start(); });
            start.dataset.focus = '1';
            body.appendChild(h('div', { class: 'pa-setup-actions' }, [start]));
            body.appendChild(status);
        }

        return { open: open, close: close, isOpen: function () { return !!overlay; } };
    }

    window.PhonosCopilotSetup = { create: create, LEVELS: LEVELS };
})();
