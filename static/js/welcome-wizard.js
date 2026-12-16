/* Phonos first-login welcome wizard.
 *
 * Six short steps: welcome, who you are (context for Pandora), Pandora, job submission, projects & more, done.
 * Where models run (NIM / cloud / local) is an admin setting and deliberately not part of this.
 * Shown once for a new user (GET /api/welcome/state → show). Progress is saved per
 * step, so closing the tab resumes where the user stopped. Rerun any time with
 * window.PhonosWelcome.open() or ?welcome=1.
 */
(function () {
    'use strict';
    if (window.PhonosWelcome) return;

    const cfg = window.PHONOS_CONFIG || {};
    const CSRF = cfg.csrfToken || (document.querySelector('meta[name="csrf-token"]') || {}).content || '';
    const STEPS = ['welcome', 'profile', 'pandora', 'submit', 'more', 'done'];
    const MODE_KEY = 'phonos.submit_mode';   // read by Submit Job (app.js) as the default form mode
    const ROLES = [
        ['', 'Choose…'], ['student', 'Student'], ['phd', 'PhD candidate'], ['postdoc', 'Postdoc'],
        ['pi', 'PI / group leader'], ['industry', 'Industry scientist'], ['teacher', 'Teacher'], ['other', 'Other'],
    ];

    const state = { step: 0, profile: {}, root: null, lastFocus: null, saving: null };

    // ------------------------------------------------------------------ helpers
    function h(tag, attrs, children) {
        const el = document.createElement(tag);
        Object.keys(attrs || {}).forEach(function (k) {
            const v = attrs[k];
            if (v === null || v === undefined || v === false) return;
            if (k === 'class') el.className = v;
            else if (k === 'text') el.textContent = v;
            else if (k === 'html') el.innerHTML = v;   // only for our own static SVG strings
            else if (k.slice(0, 2) === 'on') el.addEventListener(k.slice(2), v);
            else el.setAttribute(k, v === true ? '' : v);
        });
        [].concat(children || []).forEach(function (c) {
            if (c === null || c === undefined || c === false) return;
            el.appendChild(typeof c === 'string' ? document.createTextNode(c) : c);
        });
        return el;
    }

    async function api(method, path, body) {
        const opts = { method: method, credentials: 'same-origin', headers: { 'Accept': 'application/json' } };
        if (body !== undefined) {
            opts.headers['Content-Type'] = 'application/json';
            opts.body = JSON.stringify(body);
        }
        if (method !== 'GET') opts.headers['X-CSRF-Token'] = CSRF;
        const res = await fetch('/api/welcome/' + path, opts);
        const data = await res.json().catch(function () { return {}; });
        if (!res.ok || data.success === false) throw new Error(data.error || ('HTTP ' + res.status));
        return data;
    }

    // ------------------------------------------------------------------ previews (inline SVG, decorative)
    // Blue ring = what to look for. Red = how an error looks, so it is familiar when it happens.
    const C = {
        bg: 'var(--bg-body)', card: 'var(--bg-elevated)', line: 'var(--border-color-light)',
        text: 'var(--text-secondary)', dim: 'var(--text-tertiary)', hi: 'var(--accent-primary)',
        err: 'var(--accent-danger)', ok: 'var(--accent-success)', warn: 'var(--accent-orange)',
    };
    function r(x, y, w, hh, fill, extra) {
        return '<rect x="' + x + '" y="' + y + '" width="' + w + '" height="' + hh + '" rx="4" style="fill:' + fill + ';' + (extra || '') + '"/>';
    }
    function ring(x, y, w, hh) {
        return '<rect x="' + (x - 3) + '" y="' + (y - 3) + '" width="' + (w + 6) + '" height="' + (hh + 6) + '" rx="6" style="fill:none;stroke:' + C.hi + ';stroke-width:2"/>';
    }
    function t(x, y, s, fill, size, weight) {
        return '<text x="' + x + '" y="' + y + '" style="fill:' + (fill || C.text) + ';font:' + (weight || 500) + ' ' + (size || 8) + 'px var(--font-sans)">' + s + '</text>';
    }
    function dot(x, y, fill) { return '<circle cx="' + x + '" cy="' + y + '" r="3" style="fill:' + fill + '"/>'; }
    function svg(inner) {
        return '<svg class="pw-preview" viewBox="0 0 200 112" aria-hidden="true" focusable="false">' + r(0, 0, 200, 112, C.bg) + inner + '</svg>';
    }
    const PREVIEW = {
        notebook: svg(
            r(10, 10, 180, 28, C.card) + t(18, 22, 'In [1]  seqs = phonos.jobs("evo2")', C.text, 7.5) + t(18, 32, 'In [2]  df = seqs.to_frame()', C.text, 7.5)
            + r(160, 15, 24, 14, C.hi) + t(165, 25, '▶ Run', '#fff', 6.5, 650) + ring(160, 15, 24, 14)
            + r(10, 46, 180, 26, C.card) + t(18, 58, 'In [3]  df.plot(x="score")', C.text, 7.5)
            + r(10, 76, 180, 22, 'var(--accent-danger-muted, rgba(255,69,58,.15))', 'stroke:' + C.err + ';stroke-width:1')
            + t(18, 90, 'KeyError: \'score\'  — check column names', 'var(--accent-danger-light)', 7.5, 600)
        ),
        pipeline: svg(
            r(10, 40, 46, 26, C.card) + t(16, 56, 'Evo2', 'var(--text-primary)', 8, 600)
            + '<path d="M56 53 H77" style="stroke:' + C.line + ';stroke-width:1.5"/>'
            + r(77, 40, 46, 26, C.card) + t(82, 56, 'Boltz-2', 'var(--text-primary)', 8, 600) + ring(77, 40, 46, 26)
            + '<path d="M123 53 H144" style="stroke:' + C.line + ';stroke-width:1.5"/>'
            + r(144, 40, 46, 26, C.card, 'stroke:' + C.err + ';stroke-width:1.5') + t(149, 56, 'DiffDock', C.text, 8, 600)
            + t(10, 22, 'Pipeline: output of one model → next', C.dim, 7.5)
            + t(132, 82, '✕ input missing', 'var(--accent-danger-light)', 7.5, 600)
        ),
        api: svg(
            t(10, 14, 'Settings · API keys', C.dim)
            + r(10, 22, 180, 22, C.card) + t(17, 36, 'phk_live_••••••••3f9a   lab script', C.text, 7.5)
            + ring(10, 22, 180, 22)
            + r(10, 52, 180, 22, C.card) + t(17, 66, 'POST /api/v1/jobs   → 202 queued', C.text, 7.5)
            + r(10, 80, 180, 22, C.card) + t(17, 94, 'POST /api/v1/jobs   → 401 bad key', 'var(--accent-danger-light)', 7.5, 600)
        ),
        projects: svg(
            r(10, 12, 180, 40, C.card) + t(18, 28, 'Kinase inhibitors', 'var(--text-primary)', 9, 650) + t(18, 42, '12 jobs · 3 members', C.dim, 7)
            + dot(150, 32, C.hi) + dot(160, 32, C.warn) + dot(170, 32, C.ok) + ring(144, 25, 32, 14)
            + r(10, 60, 180, 40, C.card) + t(18, 76, 'Invite  name@lab.org', C.text, 8) + t(18, 90, 'Viewer · Editor · Owner', C.dim, 7)
            + r(140, 70, 44, 14, C.hi) + t(148, 80, 'Invite', '#fff', 7, 650)
        ),
        simple: svg(
            t(10, 14, 'Submit Job · what do you want to do?', C.dim)
            + r(10, 22, 87, 30, C.card) + t(17, 40, '🧬 Predict structure', 'var(--text-primary)', 8, 600) + ring(10, 22, 87, 30)
            + r(103, 22, 87, 30, C.card) + t(110, 40, '💊 Dock a ligand', C.text, 8, 600)
            + r(10, 58, 87, 30, C.card) + t(17, 76, '✏️ Design a binder', C.text, 8, 600)
            + r(103, 58, 87, 30, C.card) + t(110, 76, '🔬 Analyse DNA', C.text, 8, 600)
            + t(10, 104, 'Pick a task — we choose the model', C.dim, 7.5)
        ),
        advanced: svg(
            t(10, 14, 'Submit Job · Boltz-2', C.dim)
            + r(10, 20, 180, 16, C.card) + t(16, 31, 'recycling_steps   3', C.text, 7.5)
            + r(10, 40, 180, 16, C.card) + t(16, 51, 'sampling_steps    200', C.text, 7.5) + ring(10, 40, 180, 16)
            + r(10, 60, 180, 16, C.card, 'stroke:' + C.err + ';stroke-width:1') + t(16, 71, 'diffusion_samples  0', C.text, 7.5)
            + t(10, 88, '✕ must be between 1 and 25', 'var(--accent-danger-light)', 7.5, 600)
            + t(10, 104, 'Every model and parameter, checked as you type', C.dim, 7.5)
        ),
        copilot: svg(
            r(10, 12, 140, 22, C.card) + t(17, 26, 'Find binders for my target', C.text, 7.5)
            + r(50, 42, 140, 34, 'var(--accent-primary-muted)') + t(57, 55, 'Using your profile + references:', 'var(--text-primary)', 7.5, 600) + t(57, 67, 'suggest Boltz-2 → DiffDock', C.text, 7.5)
            + ring(50, 42, 140, 34)
            + t(10, 96, 'Pandora reads what you told it in step 2', C.dim, 7.5)
        ),
        welcome: svg(
            r(0, 0, 44, 112, C.card)
            + t(7, 14, 'Phonos', 'var(--text-primary)', 7.5, 700)
            + t(7, 30, 'Dashboard', C.dim, 6.5) + r(4, 36, 36, 12, 'var(--accent-primary-muted)') + t(7, 44, 'Submit Job', 'var(--text-primary)', 6.5, 600)
            + ring(4, 36, 36, 12)
            + t(7, 60, 'Projects', C.dim, 6.5) + t(7, 74, 'Notebook', C.dim, 6.5) + t(7, 88, 'Pandora', C.dim, 6.5)
            + t(52, 14, 'Recent jobs', C.dim, 7)
            + r(52, 20, 140, 18, C.card) + dot(60, 29, C.ok) + t(67, 32, 'Boltz-2 · kinase complex · done', C.text, 6.5)
            + r(52, 42, 140, 18, C.card) + dot(60, 51, C.warn) + t(67, 54, 'Evo2 · promoter scan · running', C.text, 6.5)
            + r(52, 64, 140, 18, C.card, 'stroke:' + C.err + ';stroke-width:1') + dot(60, 73, C.err) + t(67, 76, 'DiffDock · failed: no ligand file', 'var(--accent-danger-light)', 6.5, 600)
            + r(52, 88, 140, 18, 'var(--accent-primary-muted)') + t(60, 100, '✦ Pandora: “the ligand file is missing — upload it?”', 'var(--text-primary)', 6, 600)
        ),
        pandoraSimple: svg(
            t(10, 14, 'Pandora', C.dim)
            + r(60, 22, 130, 20, C.card) + t(67, 35, 'Which model for my kinase?', C.text, 7.5)
            + r(10, 50, 150, 30, 'var(--accent-primary-muted)') + t(17, 63, 'Use Boltz-2 — it fits your field.', 'var(--text-primary)', 7.5, 600) + t(17, 74, 'Want me to set it up?', C.text, 7.5)
            + ring(10, 50, 150, 30)
            + r(10, 88, 180, 16, C.card) + t(17, 99, 'Ask Pandora…', C.dim, 7.5)
        ),
        pandoraAdvanced: svg(
            t(10, 14, 'Pandora', C.dim)
            + r(60, 20, 130, 16, C.card) + t(67, 31, 'Which model for my kinase?', C.text, 7)
            + r(10, 42, 180, 14, C.card) + t(16, 52, '⚙ literature_search  ✓   model_info  ✓   boltz2_check  ✕', C.text, 6.5)
            + ring(10, 42, 180, 14)
            + r(10, 60, 180, 28, 'var(--accent-primary-muted)') + t(16, 71, 'Boltz-2 (pLDDT↑ for kinases, 3 refs). boltz2_check', 'var(--text-primary)', 6.5, 600) + t(16, 81, 'failed: no MSA — I can run MSA search first.', 'var(--accent-danger-light)', 6.5, 600)
            + t(10, 100, 'thinking · 4 tools · 6.2 s · 3.1k tokens', C.dim, 6.5)
        ),
    };

    // Caption under the big preview: what the user is looking at.
    const CAPTION = {
        welcome: ['Your dashboard', 'Jobs, their state and Pandora’s hints in one place.'],
        copilot: ['How Pandora uses your profile', 'Your field and references go with every question.'],
        pandoraSimple: ['Pandora · Simple', 'Short answers, it suggests the next step.'],
        pandoraAdvanced: ['Pandora · Advanced', 'Shows its tools, failures and run stats.'],
        simple: ['Job submission · Simple', 'Pick a task, Phonos picks the model.'],
        advanced: ['Job submission · Advanced', 'Every model and parameter, checked as you type.'],
        notebook: ['Notebook', 'Errors show under the cell, with a hint.'],
        pipeline: ['Pipelines', 'A broken step turns red and says why.'],
        api: ['API keys', 'A wrong key returns 401.'],
        projects: ['Projects', 'Members, roles and invites per project.'],
    };

    // ------------------------------------------------------------------ steps
    // Each step returns { content: [nodes], preview: key }. Options can swap the preview on hover/focus.
    function field(id, label, input, hint, wide) {
        return h('div', { class: 'pw-field' + (wide ? ' is-wide' : '') }, [
            h('label', { for: id, text: label }), input, hint ? h('small', { id: id + '-hint', text: hint }) : null,
        ]);
    }

    function stepWelcome() {
        const name = cfg.username && cfg.username !== 'User' ? ', ' + cfg.username : '';
        return { preview: 'welcome', content: [
            h('p', { class: 'pw-kicker', text: 'Setup · 2 minutes' }),
            h('h2', { id: 'pw-title', text: 'Welcome to Phonos' + name }),
            h('p', { class: 'pw-lead', text: 'A few quick choices, then you are in.' }),
            h('ul', { class: 'pw-points' }, [
                h('li', null, [h('strong', { text: 'Pandora' }), ' — your research assistant.']),
                h('li', null, [h('strong', { text: 'Jobs' }), ' — pick a model and submit a job.']),
                h('li', null, [h('strong', { text: 'Projects' }), ' — share work with your team.']),
            ]),
        ] };
    }

    function stepProfile() {
        const p = state.profile;
        const role = h('select', { id: 'pw-role', name: 'role' }, ROLES.map(function (o) {
            return h('option', { value: o[0], selected: (p.role || '') === o[0], text: o[1] });
        }));
        return { preview: 'copilot', content: [
            h('h2', { id: 'pw-title', text: 'Who are you?' }),
            h('p', { class: 'pw-lead', text: 'Pandora uses this as context. Optional.' }),
            h('div', { class: 'pw-grid' }, [
                field('pw-role', 'Role', role),
                field('pw-field', 'Field', h('input', { id: 'pw-field', name: 'field', maxlength: 120, value: p.field || '', placeholder: 'e.g. structural biology', autocomplete: 'off' })),
                field('pw-desc', 'Your work in one line', h('input', { id: 'pw-desc', name: 'description', maxlength: 300, value: p.description || '', placeholder: 'e.g. kinase inhibitors for AML', autocomplete: 'off' }), null, true),
                field('pw-refs', 'References', h('textarea', { id: 'pw-refs', name: 'references', maxlength: 3000, rows: 2, placeholder: 'DOIs, ORCID or lab page — one per line', 'aria-label': 'References' }, [(p.references || []).join('\n')]), null, true),
            ]),
        ] };
    }

    // A radio list whose items swap the big preview on hover/focus and keep the selected one shown.
    // `previews` maps a value to its preview key (defaults to the value itself).
    function options(name, key, items, fallback, previews) {
        const pv = function (v) { return (previews && previews[v]) || v; };
        const current = state.profile[key];   // only a real choice is shown as selected; `fallback` only picks the preview
        const group = h('div', { class: 'pw-options', role: 'radiogroup', 'aria-labelledby': 'pw-title' });
        items.forEach(function (it) {
            const on = current === it.value;
            const input = h('input', { type: 'radio', name: name, value: it.value, checked: on });
            const label = h('label', { class: 'pw-option' + (it.recommended ? ' is-recommended' : '') + (on ? ' is-on' : '') }, [
                input,
                h('span', { class: 'pw-radio', 'aria-hidden': 'true' }),
                h('span', { class: 'pw-option-text' }, [
                    h('strong', null, [
                        it.title,
                        it.badge ? h('span', { class: 'pw-badge' + (it.recommended ? ' is-recommended' : ''), text: it.badge }) : null,
                    ]),
                    h('span', { text: it.text }),
                ]),
            ]);
            input.addEventListener('change', function () {
                state.profile[key] = it.value;
                group.querySelectorAll('.pw-option').forEach(function (el) { el.classList.toggle('is-on', el === label); });
                showPreview(pv(it.value));
            });
            label.addEventListener('mouseenter', function () { showPreview(pv(it.value)); });
            label.addEventListener('mouseleave', function () { showPreview(pv(state.profile[key] || fallback)); });
            group.appendChild(label);
        });
        return group;
    }

    // An info list (no choice to make): hovering or focusing an item swaps the preview.
    function infoList(items) {
        return h('div', { class: 'pw-options' }, items.map(function (it, i) {
            const btn = h('button', { type: 'button', class: 'pw-option' + (i === 0 ? ' is-on' : ''), 'aria-pressed': i === 0 ? 'true' : 'false' }, [
                h('span', { class: 'pw-option-text' }, [
                    h('strong', null, [it.title, it.badge ? h('span', { class: 'pw-badge', text: it.badge }) : null]),
                    h('span', { text: it.text }),
                ]),
            ]);
            function pick() {
                btn.parentNode.querySelectorAll('.pw-option').forEach(function (el) {
                    el.classList.toggle('is-on', el === btn);
                    el.setAttribute('aria-pressed', el === btn ? 'true' : 'false');
                });
                showPreview(it.preview);
            }
            btn.addEventListener('click', pick);
            btn.addEventListener('mouseenter', pick);
            btn.addEventListener('focus', pick);
            return btn;
        }));
    }

    const PANDORA_PREVIEW = { simple: 'pandoraSimple', advanced: 'pandoraAdvanced' };

    // Pandora = the chat / research assistant. Its own choice, separate from job submission.
    function stepPandora() {
        if (!state.profile.pandora_mode) state.profile.pandora_mode = 'simple';
        return { preview: PANDORA_PREVIEW[state.profile.pandora_mode], content: [
            h('h2', { id: 'pw-title', text: 'Pandora' }),
            h('p', { class: 'pw-lead', text: 'Your research assistant. Ask in plain language; it finds papers, picks models and reads results.' }),
            options('pandora_mode', 'pandora_mode', [
                { value: 'simple', title: 'Simple', badge: 'Recommended', recommended: true, text: 'Short, focused answers with sensible defaults.' },
                { value: 'advanced', title: 'Advanced', text: 'Shows tools, reasoning and stats.' },
            ], 'simple', PANDORA_PREVIEW),
        ] };
    }

    // Job submission = the Submit Job form. Its own choice, separate from Pandora.
    function stepSubmit() {
        if (!state.profile.submit_mode) state.profile.submit_mode = 'advanced';
        return { preview: state.profile.submit_mode, content: [
            h('h2', { id: 'pw-title', text: 'Job submission' }),
            h('p', { class: 'pw-lead', text: 'How the Submit Job form starts. We recommend Advanced mode or Pandora for model interaction.' }),
            options('submit_mode', 'submit_mode', [
                { value: 'advanced', title: 'Advanced', badge: 'Recommended', recommended: true, text: 'Choose any model card directly and configure every parameter.' },
                { value: 'simple', title: 'Simple', text: 'Pick a task, we choose the model.' },
            ], 'advanced'),
        ] };
    }


    function stepMore() {
        return { preview: 'projects', content: [
            h('h2', { id: 'pw-title', text: 'Projects & more' }),
            h('p', { class: 'pw-lead', text: 'Hover to see each one.' }),
            infoList([
                { preview: 'projects', title: 'Projects', text: 'Jobs, files and team in one place.' },
                { preview: 'notebook', title: 'Notebook', text: 'Python next to your data.' },
                { preview: 'pipeline', title: 'Pipelines', badge: 'advanced', text: 'Chain models.' },
                { preview: 'api', title: 'API keys', badge: 'advanced', text: 'Submit from scripts.' },
            ]),
        ] };
    }

    function stepDone() {
        const hasPandora = !!(window.PhonosCopilot || document.querySelector('[data-agent-open]'));
        return { preview: hasPandora ? PANDORA_PREVIEW[state.profile.pandora_mode || 'simple'] : 'welcome', content: [
            h('h2', { id: 'pw-title', text: 'You are set' }),
            h('p', { class: 'pw-lead', text: 'Where to start?' }),
            h('div', { class: 'pw-done' }, [
                hasPandora ? h('button', { type: 'button', class: 'pw-btn is-primary', onclick: function () { finish('pandora'); }, text: 'Start with Pandora' }) : null,
                h('button', { type: 'button', class: 'pw-btn' + (hasPandora ? '' : ' is-primary'), onclick: function () { finish('dashboard'); }, text: 'Go to Dashboard' }),
                h('button', { type: 'button', class: 'pw-btn', onclick: function () { finish('submit'); }, text: 'Submit a job' }),
                h('button', { type: 'button', class: 'pw-btn', onclick: function () { finish('projects'); }, text: 'New project' }),
            ]),
            h('p', { class: 'pw-note', text: 'Rerun anytime with ?welcome=1.' }),
        ] };
    }

    const RENDER = { welcome: stepWelcome, profile: stepProfile, pandora: stepPandora, submit: stepSubmit, more: stepMore, done: stepDone };

    function showPreview(key) {
        if (!state.root || !PREVIEW[key]) return;
        const fig = state.root.querySelector('.pw-figure');
        if (fig.dataset.key === key) return;
        fig.dataset.key = key;
        fig.innerHTML = PREVIEW[key];
        const cap = CAPTION[key] || ['', ''];
        state.root.querySelector('.pw-cap-title').textContent = cap[0];
        state.root.querySelector('.pw-cap-text').textContent = cap[1];
    }

    // Pandora's display level (simple / expert), saved in its own UI prefs.
    function applyPandoraMode(mode) {
        if (mode !== 'simple' && mode !== 'advanced') return;
        const level = mode === 'simple' ? 'simple' : 'expert';
        if (window.PhonosCopilot && typeof window.PhonosCopilot.setLevel === 'function') {
            try { window.PhonosCopilot.setLevel(level); return; } catch (_) { /* fall through */ }
        }
        fetch('/api/agent/ui', {
            method: 'PUT', credentials: 'same-origin',
            headers: { 'Content-Type': 'application/json', 'Accept': 'application/json', 'X-CSRF-Token': CSRF },
            body: JSON.stringify({ level: level }),
        }).catch(function () { /* Pandora may be switched off */ });
    }

    // The Submit Job form's starting mode (read by app.js).
    function applySubmitMode(mode) {
        if (mode !== 'simple' && mode !== 'advanced') return;
        try { localStorage.setItem(MODE_KEY, mode); sessionStorage.setItem('job-wizard-mode', mode); } catch (_) { /* ignore */ }
    }

    // ------------------------------------------------------------------ flow
    function readForm() {
        const root = state.root;
        if (!root || STEPS[state.step] !== 'profile') return;
        const get = function (sel) { const el = root.querySelector(sel); return el ? el.value : ''; };
        state.profile.role = get('#pw-role');
        state.profile.field = get('#pw-field');
        state.profile.description = get('#pw-desc');
        state.profile.references = get('#pw-refs').split(/[\n,;]+/).map(function (s) { return s.trim(); }).filter(Boolean).slice(0, 10);
    }

    function save() {
        readForm();
        const body = Object.assign({}, state.profile, { step: state.step });
        state.saving = api('POST', 'profile', body).then(function (d) {
            if (d.profile) state.profile.references = d.profile.references;
            setStatus('');
        }).catch(function () { setStatus('Could not save just now; your answers are kept in this window.'); });
        return state.saving;
    }

    function setStatus(msg) {
        const el = state.root && state.root.querySelector('.pw-status');
        if (el) el.textContent = msg;
    }

    function go(delta) {
        readForm();
        if (STEPS[state.step] === 'pandora') applyPandoraMode(state.profile.pandora_mode);
        if (STEPS[state.step] === 'submit') applySubmitMode(state.profile.submit_mode);
        if (delta > 0) save();
        state.step = Math.max(0, Math.min(STEPS.length - 1, state.step + delta));
        render();
    }

    async function finish(action) {
        readForm();
        if (state.profile.pandora_mode) applyPandoraMode(state.profile.pandora_mode);
        if (state.profile.submit_mode) applySubmitMode(state.profile.submit_mode);
        try { await save(); await api('POST', 'complete', {}); } catch (_) { /* never trap the user */ }
        close();
        if (action === 'pandora') {
            if (window.PhonosCopilot && typeof window.PhonosCopilot.open === 'function') {
                window.PhonosCopilot.open();
            } else {
                window.location.assign('/agent');
            }
        } else if (action === 'dashboard') {
            const nav = document.querySelector('[data-view="dashboard"]');
            if (nav) nav.click();
        } else if (action === 'submit' || action === 'projects') {
            const nav = document.querySelector('[data-view="' + (action === 'submit' ? 'submit-job' : 'projects') + '"]');
            if (nav) nav.click();
        }
    }

    async function skip() {
        readForm();
        try {
            if (state.step > 0) await save();
            await api('POST', 'skip', {});
        } catch (_) { /* ignore */ }
        close();
    }

    function render() {
        const root = state.root;
        const step = RENDER[STEPS[state.step]]();
        const body = root.querySelector('.pw-body');
        body.innerHTML = '';
        step.content.forEach(function (el) { if (el) body.appendChild(el); });
        body.scrollTop = 0;
        root.querySelector('.pw-figure').dataset.key = '';
        showPreview(step.preview);

        const bar = root.querySelector('.pw-progress');
        bar.innerHTML = '';
        STEPS.forEach(function (_, i) {
            bar.appendChild(h('span', { class: i < state.step ? 'is-done' : (i === state.step ? 'is-now' : '') }));
        });
        root.querySelector('.pw-count').textContent = 'Step ' + (state.step + 1) + ' of ' + STEPS.length;

        const foot = root.querySelector('.pw-foot');
        foot.innerHTML = '';
        const last = state.step === STEPS.length - 1;
        foot.appendChild(h('button', { type: 'button', class: 'pw-btn is-ghost', onclick: skip, text: last ? 'Close' : 'Skip setup' }));
        foot.appendChild(h('span', { class: 'pw-spacer' }, [h('span', { class: 'pw-status', role: 'status', 'aria-live': 'polite' })]));
        if (state.step > 0) foot.appendChild(h('button', { type: 'button', class: 'pw-btn', onclick: function () { go(-1); }, text: 'Back' }));
        if (!last) {
            foot.appendChild(h('button', {
                type: 'button', class: 'pw-btn is-primary', onclick: function () { go(1); },
                text: state.step === 0 ? 'Let’s start' : 'Next',
            }));
        }
        const first = body.querySelector('input:checked, input, select, textarea') || foot.querySelector('.is-primary') || body.querySelector('button');
        if (first) first.focus({ preventScroll: true });
    }

    function onKey(e) {
        if (!state.root) return;
        if (e.key === 'Escape') { e.preventDefault(); skip(); return; }
        if (e.key !== 'Tab') return;
        const items = Array.prototype.filter.call(
            state.root.querySelectorAll('button, input, select, textarea, [tabindex]:not([tabindex="-1"])'),
            function (el) { return !el.disabled && (el.offsetParent !== null || el.type === 'radio'); });
        if (!items.length) return;
        const firstEl = items[0], lastEl = items[items.length - 1];
        if (e.shiftKey && document.activeElement === firstEl) { e.preventDefault(); lastEl.focus(); }
        else if (!e.shiftKey && document.activeElement === lastEl) { e.preventDefault(); firstEl.focus(); }
    }

    function open(opts) {
        opts = opts || {};
        if (state.root) return;
        state.lastFocus = document.activeElement;
        if (opts.profile) state.profile = Object.assign({}, opts.profile);
        state.step = Math.max(0, Math.min(STEPS.length - 1, opts.step || 0));
        // Same split as the login page: visual on the left, content and interaction on the right.
        state.root = h('div', { class: 'pw-backdrop' }, [
            h('div', { class: 'pw-dialog', role: 'dialog', 'aria-modal': 'true', 'aria-labelledby': 'pw-title' }, [
                h('section', { class: 'pw-visual', 'aria-hidden': 'true' }, [
                    h('div', { class: 'pw-stage' }, [h('div', { class: 'pw-figure' })]),
                    h('div', { class: 'pw-caption' }, [
                        h('strong', { class: 'pw-cap-title' }), h('span', { class: 'pw-cap-text' }),
                        h('span', { class: 'pw-legend' }, [
                            h('span', null, [h('i', { class: 'is-hl' }), 'where to look']),
                            h('span', null, [h('i', { class: 'is-err' }), 'how an error looks']),
                        ]),
                    ]),
                ]),
                h('section', { class: 'pw-content' }, [
                    h('div', { class: 'pw-head' }, [
                        h('span', { class: 'pw-count' }),
                        h('button', { type: 'button', class: 'pw-x', 'aria-label': 'Close setup', onclick: skip, text: '×' }),
                    ]),
                    h('div', { class: 'pw-progress', 'aria-hidden': 'true' }),
                    h('div', { class: 'pw-body' }),
                    h('div', { class: 'pw-foot' }),
                ]),
            ]),
        ]);
        document.body.appendChild(state.root);
        document.documentElement.classList.add('pw-open');
        document.addEventListener('keydown', onKey, true);
        render();
    }

    function close() {
        if (!state.root) return;
        document.removeEventListener('keydown', onKey, true);
        state.root.parentNode.removeChild(state.root);
        state.root = null;
        document.documentElement.classList.remove('pw-open');
        if (state.lastFocus && state.lastFocus.focus) { try { state.lastFocus.focus(); } catch (_) { /* ignore */ } }
    }

    async function boot() {
        // The dashboard router rewrites the address before this runs, so also check the URL the page was loaded with.
        const nav = (performance.getEntriesByType && performance.getEntriesByType('navigation')[0]) || {};
        const forced = /[?&]welcome=1\b/.test(window.location.search) || /[?&]welcome=1\b/.test(nav.name || '');
        let data = null;
        try { data = await api('GET', 'state'); } catch (_) { if (!forced) return; }
        const profile = (data && data.profile) || {};
        if (profile.submit_mode) { try { localStorage.setItem(MODE_KEY, profile.submit_mode); } catch (_) { /* ignore */ } }
        if (forced || (data && data.show)) {
            // Resume where the user stopped (never on "done").
            const step = forced ? 0 : Math.min(profile.step || 0, STEPS.length - 2);
            open({ profile: profile, step: step });
        }
    }

    window.PhonosWelcome = {
        open: function () {
            api('GET', 'state').then(function (d) { open({ profile: d.profile || {} }); })
                .catch(function () { open({}); });
        },
        close: close,
    };

    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', function () { setTimeout(boot, 400); });
    else setTimeout(boot, 400);
})();
