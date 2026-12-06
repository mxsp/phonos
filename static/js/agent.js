/* Phonos Copilot — chat, tool catalog, context rail and settings.
 *
 * One script drives two surfaces:
 *   - the right-hand panel inside the Phonos SPA (data-agent-mode="panel")
 *   - the dedicated /agent page (data-agent-mode="page")
 *
 * All model text is rendered with textContent. Tool results are JSON shown in
 * <pre>; tool cards are built from escaped argument summaries. Nothing from the
 * model or a tool is ever inserted as HTML.
 */
(function () {
    'use strict';

    const body = document.body;
    const MODE = (body && body.dataset && body.dataset.agentMode) || 'panel';
    const ROOT = document.getElementById('phonos-agent-root');
    const CSRF = (document.querySelector('meta[name="csrf-token"]') || {}).content
        || (window.PHONOS_CONFIG && window.PHONOS_CONFIG.csrfToken) || '';
    const STORE_CHAT = 'phonos-agent-last-chat';
    const STORE_TAB = 'phonos-agent-tab';

    const state = {
        config: null,
        chats: [],
        chat: null,
        messages: [],
        tools: [],
        toolSummary: null,
        tab: localStorage.getItem(STORE_TAB) || 'chat',
        busy: false,
        abort: null,
        streamText: '',
        streamEl: null,
        context: null,
        localJobCards: [],
        live: false,
        autoSpeak: localStorage.getItem('phonos-agent-speak') === '1',
        recognition: null,
        speaking: false,
        chatListEls: [],
        stageEls: {},
        // cowork (mxgpt parity)
        prefs: {},
        pendingPrefs: {},
        subCards: {},
        approvalCards: {},
        wsPath: localStorage.getItem('phonos-agent-ws-path') || '',
        wsFile: null,
        wsDirty: false,
        projects: [],
        projectId: (function () {
            const fromUrl = Number(new URLSearchParams(window.location.search).get('project'));
            if (fromUrl) return fromUrl;
            const stored = localStorage.getItem('phonos-agent-project');
            return stored === 'personal' ? null : (Number(stored) || null);
        })(),
    };

    // ---------------------------------------------------------------------
    // tiny DOM helpers (no innerHTML for anything that came from a model)
    // ---------------------------------------------------------------------
    function h(tag, attrs, children) {
        const node = document.createElement(tag);
        if (attrs) {
            Object.keys(attrs).forEach(function (key) {
                const value = attrs[key];
                if (value == null || value === false) return;
                if (key === 'class') node.className = value;
                else if (key === 'text') node.textContent = value;
                else if (key === 'html') node.innerHTML = value; // static markup only
                else if (key === 'dataset') Object.keys(value).forEach(function (k) { node.dataset[k] = value[k]; });
                else if (key.indexOf('on') === 0 && typeof value === 'function') node.addEventListener(key.slice(2), value);
                else if (key === 'style' && typeof value === 'object') Object.assign(node.style, value);
                else node.setAttribute(key, value);
            });
        }
        (children || []).forEach(function (child) {
            if (child == null) return;
            node.appendChild(typeof child === 'string' ? document.createTextNode(child) : child);
        });
        return node;
    }

    function clear(node) {
        while (node && node.firstChild) node.removeChild(node.firstChild);
        return node;
    }

    function icon(name, size) {
        const paths = {
            spark: ['M13 2L3 14h7l-1 8 10-12h-7l1-8z'],
            chat: ['M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z'],
            tools: ['M14.7 6.3a1 1 0 0 0 0 1.4l1.6 1.6a1 1 0 0 0 1.4 0l3.77-3.77a6 6 0 0 1-7.94 7.94l-6.91 6.91a2.12 2.12 0 0 1-3-3l6.91-6.91a6 6 0 0 1 7.94-7.94l-3.76 3.76z'],
            close: ['M18 6L6 18', 'M6 6l12 12'],
            plus: ['M12 5v14', 'M5 12h14'],
            send: ['M22 2L11 13', 'M22 2l-7 20-4-9-9-4 20-7z'],
            stop: ['M6 6h12v12H6z'],
            bolt: ['M13 2L3 14h7l-1 8 10-12h-7l1-8z'],
            refresh: ['M23 4v6h-6', 'M1 20v-6h6', 'M3.51 9a9 9 0 0 1 14.85-3.36L23 10', 'M1 14l4.64 4.36A9 9 0 0 0 20.49 15'],
            external: ['M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6', 'M15 3h6v6', 'M10 14L21 3'],
            trash: ['M3 6h18', 'M8 6V4h8v2', 'M19 6l-1 14H6L5 6', 'M10 11v6', 'M14 11v6'],
            mic: ['M12 1a3 3 0 0 0-3 3v8a3 3 0 0 0 6 0V4a3 3 0 0 0-3-3z', 'M19 10v2a7 7 0 0 1-14 0v-2', 'M12 19v4'],
            speaker: ['M11 5L6 9H2v6h4l5 4V5z', 'M19.07 4.93a10 10 0 0 1 0 14.14', 'M15.54 8.46a5 5 0 0 1 0 7.07'],
            chevron: ['M6 9l6 6 6-6'],
            check: ['M20 6L9 17l-5-5'],
            file: ['M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z', 'M14 2v6h6', 'M8 13h8', 'M8 17h5'],
            warn: ['M12 9v4', 'M12 17h.01', 'M10.29 3.86L1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0z'],
            folder: ['M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z'],
            terminal: ['M4 17l6-6-6-6', 'M12 19h8'],
            memory: ['M9.5 2A2.5 2.5 0 0 1 12 4.5v15a2.5 2.5 0 0 1-4.96.44 2.5 2.5 0 0 1-2.96-3.08 3 3 0 0 1-.34-5.58 2.5 2.5 0 0 1 1.32-4.24 2.5 2.5 0 0 1 4.44-2.04z', 'M14.5 2A2.5 2.5 0 0 0 12 4.5v15a2.5 2.5 0 0 0 4.96.44 2.5 2.5 0 0 0 2.96-3.08 3 3 0 0 0 .34-5.58 2.5 2.5 0 0 0-1.32-4.24 2.5 2.5 0 0 0-4.44-2.04z'],
            undo: ['M3 7v6h6', 'M21 17a9 9 0 0 0-9-9 9 9 0 0 0-6 2.3L3 13'],
            users: ['M17 21v-2a4 4 0 0 0-4-4H5a4 4 0 0 0-4 4v2', 'M9 11a4 4 0 1 0 0-8 4 4 0 0 0 0 8z', 'M23 21v-2a4 4 0 0 0-3-3.87', 'M16 3.13a4 4 0 0 1 0 7.75'],
            list: ['M8 6h13', 'M8 12h13', 'M8 18h13', 'M3 6h.01', 'M3 12h.01', 'M3 18h.01'],
            upload: ['M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4', 'M17 8l-5-5-5 5', 'M12 3v12'],
            download: ['M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4', 'M7 10l5 5 5-5', 'M12 15V3'],
            shield: ['M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z'],
            pin: ['M12 17v5', 'M9 10.76V6h6v4.76l2 3.24H7z', 'M8 2h8'],
            save: ['M19 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h11l5 5v11a2 2 0 0 1-2 2z', 'M17 21v-8H7v8', 'M7 3v5h8'],
        };
        const list = paths[name] || paths.spark;
        const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
        svg.setAttribute('viewBox', '0 0 24 24');
        svg.setAttribute('fill', 'none');
        svg.setAttribute('stroke', 'currentColor');
        svg.setAttribute('stroke-width', '2');
        svg.setAttribute('stroke-linecap', 'round');
        svg.setAttribute('stroke-linejoin', 'round');
        svg.setAttribute('aria-hidden', 'true');
        svg.setAttribute('width', size || 18);
        svg.setAttribute('height', size || 18);
        list.forEach(function (d) {
            const path = document.createElementNS('http://www.w3.org/2000/svg', 'path');
            path.setAttribute('d', d);
            svg.appendChild(path);
        });
        return svg;
    }

    function button(label, className, onClick, iconName) {
        const node = h('button', { type: 'button', class: className || 'pa-btn' }, []);
        if (iconName) node.appendChild(icon(iconName, 16));
        if (label) node.appendChild(h('span', { text: label }));
        if (onClick) node.addEventListener('click', onClick);
        return node;
    }

    function parseServerDate(value) {
        if (!value) return null;
        let text = String(value);
        if (/^\d{4}-\d\d-\d\d[ T]\d\d:\d\d/.test(text) && !/[zZ]$|[+-]\d\d:?\d\d$/.test(text)) {
            text = text.replace(' ', 'T') + 'Z';
        }
        const date = new Date(text);
        return Number.isNaN(date.getTime()) ? null : date;
    }

    function relativeTime(value) {
        if (!value) return '';
        const date = parseServerDate(value);
        if (!date) return String(value).slice(0, 16);
        const diff = (Date.now() - date.getTime()) / 1000;
        if (diff < 60) return 'just now';
        if (diff < 3600) return Math.floor(diff / 60) + 'm ago';
        if (diff < 86400) return Math.floor(diff / 3600) + 'h ago';
        if (diff < 604800) return Math.floor(diff / 86400) + 'd ago';
        return date.toLocaleDateString();
    }

    function showError(message) {
        const host = state.stageEls.error;
        if (!host) {
            console.error(message);
            return;
        }
        clear(host);
        host.appendChild(h('div', { class: 'pa-error' }, [
            icon('warn', 16),
            h('span', { text: message }),
            button('', 'pa-icon-btn', function () { clear(host); }, 'close'),
        ]));
    }

    // ---------------------------------------------------------------------
    // API
    // ---------------------------------------------------------------------
    async function api(method, path, payload) {
        const options = {
            method: method,
            credentials: 'same-origin',
            headers: { 'Accept': 'application/json' },
        };
        if (payload !== undefined) {
            options.headers['Content-Type'] = 'application/json';
            options.body = JSON.stringify(payload);
        }
        if (method !== 'GET' && method !== 'HEAD') options.headers['X-CSRF-Token'] = CSRF;
        const response = await fetch('/api/agent' + path, options);
        let data = null;
        try { data = await response.json(); } catch (err) { data = null; }
        if (!response.ok) {
            const message = (data && (data.message || data.error)) || ('Request failed (' + response.status + ')');
            throw new Error(message);
        }
        return data || {};
    }

    function currentContext() {
        try {
            if (window.PhonosAgentContext) return window.PhonosAgentContext.collect();
        } catch (err) { /* context is optional */ }
        return { route: MODE === 'page' ? 'agent' : (window.Views ? window.Views.current : 'dashboard') };
    }

    function handleAction(action) {
        if (!action || !action.type) return;
        if (action.type === 'confirm_job') {
            showJobConfirmation(action);
            return;
        }
        if (MODE === 'page') {
            // On the full page an action would leave the conversation: offer it instead of forcing it.
            const extras = streamExtras() || state.stageEls.messages;
            if (extras) {
                const labels = { open_project: 'Open the project in Phonos', open_job: 'Open job ' + (action.job_id || ''),
                    open_file: 'Open ' + (action.filename || 'the file') + ' in Phonos', open_view: 'Open ' + (action.view || 'the view') + ' in Phonos',
                    prepare_job: 'Open the job wizard in Phonos' };
                const go = function () {
                    try { sessionStorage.setItem('phonos-agent-action', JSON.stringify(action)); } catch (err) { /* ignore */ }
                    window.location.href = '/dashboard';
                };
                extras.appendChild(h('div', { class: 'pa-action-offer' }, [
                    h('span', { text: action.summary || 'Copilot suggests opening this in Phonos.' }),
                    button(labels[action.type] || 'Open in Phonos', 'pa-btn pa-btn-sm', go, 'external'),
                ]));
                scrollMessages();
            }
            return;
        }
        try {
            if (action.type === 'open_project' && window.App && App.selectProject) {
                App.selectProject(action.project_id);
            } else if (action.type === 'open_job' && window.App && App.showJobDetails) {
                App.showJobDetails(action.job_id);
            } else if (action.type === 'open_file' && window.App && App.previewFile) {
                App.previewFile(action.file_id, action.filename || '');
            } else if (action.type === 'open_view' && window.Views && Views.load) {
                Views.load(action.view);
            } else if (action.type === 'prepare_job' && window.App && App.selectProject) {
                sessionStorage.setItem('selectedProject', action.project_id);
                window._rerunPrefill = {
                    sequences: [{ name: action.name || 'Copilot input', sequence: action.sequence }],
                    targetModel: action.model_id,
                    sourceJobId: null,
                };
                App.selectProject(action.project_id);
            }
        } catch (err) {
            showError('The action could not be performed: ' + err.message);
        }
    }

    function jobStatusTone(status) {
        const value = String(status || '').toLowerCase();
        if (['completed', 'done', 'success', 'finished'].indexOf(value) >= 0) return 'ok';
        if (['failed', 'error', 'cancelled', 'canceled'].indexOf(value) >= 0) return 'error';
        if (['running', 'processing', 'submitted', 'queued', 'pending'].indexOf(value) >= 0) return 'running';
        return 'idle';
    }

    async function submitJobDraft(action) {
        const payload = { draft: action.draft };
        if (state.chat && state.chat.id) payload.chat_id = state.chat.id;
        if (action.auto_token) payload.auto_token = action.auto_token;
        const data = await api('POST', '/jobs', payload);
        return data.job || {};
    }

    function renderJobOutput(host, job, artifacts, options) {
        clear(host);
        host.appendChild(h('div', { class: 'pa-job-output-head' }, [
            h('span', { class: 'pa-job-status is-' + jobStatusTone(job.status) }, [
                h('span', { class: 'pa-tool-dot' }),
                h('span', { text: String(job.status || 'submitted') }),
            ]),
            h('strong', { text: job.name || job.job_id || 'Run' }),
        ]));
        const rows = [
            ['Model', job.model || ''],
            ['Project', job.project_id != null ? '#' + job.project_id : ''],
            ['Job', job.job_id || ''],
        ];
        const grid = h('div', { class: 'pa-job-output-rows' });
        rows.forEach(function (pair) {
            if (pair[1] === '' || pair[1] == null) return;
            grid.appendChild(h('div', { class: 'pa-context-row' }, [
                h('span', { class: 'pa-context-key', text: pair[0] }),
                h('span', { class: 'pa-context-value', text: String(pair[1]) }),
            ]));
        });
        host.appendChild(grid);
        if (job.message) host.appendChild(h('div', { class: 'pa-job-message', text: String(job.message) }));
        if (job.input_file || job.input_file_id != null) {
            const inputFile = job.input_file || {};
            const input = h('div', { class: 'pa-job-files' }, [
                h('span', { class: 'pa-tool-detail-label', text: 'Used file' }),
                h('div', { class: 'pa-job-artifact' }, [
                    icon('file', 12),
                    h('span', { text: inputFile.name || ('file #' + job.input_file_id) }),
                    h('span', { class: 'pa-muted', text: inputFile.size ? Math.round(inputFile.size / 1024) + ' KB' : '' }),
                ]),
            ]);
            host.appendChild(input);
        }
        if (artifacts && artifacts.length) {
            const list = h('div', { class: 'pa-job-artifacts' });
            list.appendChild(h('span', { class: 'pa-tool-detail-label', text: 'Output files' }));
            artifacts.forEach(function (item) {
                list.appendChild(h('div', { class: 'pa-job-artifact' }, [
                    icon('file', 12),
                    h('span', { text: item.name }),
                    h('span', { class: 'pa-muted', text: item.size ? Math.round(item.size / 1024) + ' KB' : '' }),
                ]));
            });
            host.appendChild(list);
        } else if (jobStatusTone(job.status) === 'running') {
            host.appendChild(h('div', { class: 'pa-muted', text: 'Output files will appear when the job finishes.' }));
        }
        const actions = h('div', { class: 'pa-job-output-actions' }, [
            button('Open job', 'pa-btn pa-btn-sm', function () { handleAction({ type: 'open_job', job_id: job.job_id }); }),
            button('Refresh', 'pa-btn pa-btn-sm', function () { if (options && options.refresh) options.refresh(); }, 'refresh'),
        ]);
        if (options && options.close) actions.appendChild(button('Close', 'pa-btn pa-btn-sm', options.close));
        host.appendChild(actions);
    }

    function showJobOutput(jobId, existingHost) {
        let host = existingHost;
        if (!host) {
            host = h('div', { class: 'pa-job-output' });
            state.localJobCards.push(host);
            const list = state.stageEls.messages;
            if (list) { list.appendChild(host); scrollMessages(); }
        }
        let attempts = 0;
        let timer = null;
        const refresh = async function () {
            attempts += 1;
            if (host && host.isConnected === false) return;
            try {
                const data = await api('GET', '/jobs/' + encodeURIComponent(jobId));
                renderJobOutput(host, data.job || {}, data.artifacts || [], {
                    refresh: refresh,
                    close: existingHost ? null : function () { if (host.parentNode) host.parentNode.removeChild(host); },
                });
                scrollMessages();
                const tone = jobStatusTone((data.job || {}).status);
                if (tone === 'running' || tone === 'idle') {
                    if (attempts < 45) timer = setTimeout(refresh, 4000);
                }
            } catch (err) {
                clear(host);
                host.appendChild(h('div', { class: 'pa-error', text: 'Could not read the job: ' + err.message }));
            }
        };
        if (timer) clearTimeout(timer);
        refresh();
        return host;
    }

    function showJobConfirmation(action) {
        const draft = action.draft || {};
        const auto = !!action.auto && !!action.auto_token;
        const overlay = h('div', { class: 'pa-modal-overlay' });
        const opener = document.activeElement;
        let onKey = null;
        const close = function () {
            if (overlay.parentNode) overlay.parentNode.removeChild(overlay);
            if (onKey) document.removeEventListener('keydown', onKey);
            if (opener && typeof opener.focus === 'function' && document.contains(opener)) opener.focus();
        };
        const modelName = action.model_name || draft.model;
        const body = h('div', { class: 'pa-modal-body' });
        const projectRow = h('div', { class: 'pa-context-row' }, [
            h('span', { class: 'pa-context-key', text: 'Project' }),
        ]);
        const projectSelect = h('select', { class: 'pa-select pa-project-select', 'aria-label': 'Project' });
        const currentOption = h('option', { value: String(draft.project_id || ''), text: action.project_name || ('Project #' + draft.project_id) });
        projectSelect.appendChild(currentOption);
        projectSelect.value = String(draft.project_id || '');
        projectSelect.disabled = auto;
        projectSelect.addEventListener('change', function () {
            draft.project_id = Number(projectSelect.value);
            action.project_name = projectSelect.options[projectSelect.selectedIndex].text;
        });
        projectRow.appendChild(projectSelect);
        body.appendChild(projectRow);
        const rows = [
            ['Model', modelName],
            ['Name', draft.name || ''],
            ['Input', action.input_summary || (draft.sequence ? draft.sequence.length + ' residues' : 'file #' + draft.file_id)],
        ];
        rows.forEach(function (pair) {
            body.appendChild(h('div', { class: 'pa-context-row' }, [
                h('span', { class: 'pa-context-key', text: pair[0] }),
                h('span', { class: 'pa-context-value', text: String(pair[1] == null ? '' : pair[1]) }),
            ]));
        });
        if (action.warning || (action.duplicates && action.duplicates.length)) {
            const note = h('div', { class: 'pa-notice' });
            note.appendChild(h('strong', { text: 'Possible duplicate. ' }));
            note.appendChild(h('span', { text: action.warning || 'A matching job already exists. Confirm only if you want another copy.' }));
            body.appendChild(note);
            (action.duplicates || []).slice(0, 3).forEach(function (dup) {
                body.appendChild(h('div', { class: 'pa-muted', text: (dup.job_id || '') + ' · ' + (dup.status || '') + ' · ' + (dup.created_at || '') }));
            });
        }
        if (action.files && action.files.length) {
            const files = h('div', { class: 'pa-job-files' });
            files.appendChild(h('span', { class: 'pa-tool-detail-label', text: 'Used files' }));
            action.files.forEach(function (file) {
                files.appendChild(h('div', { class: 'pa-job-artifact' }, [
                    icon('file', 12),
                    h('span', { text: file.name || ('file #' + file.id) }),
                    h('span', { class: 'pa-muted', text: file.size ? Math.round(file.size / 1024) + ' KB' : '' }),
                ]));
            });
            body.appendChild(files);
        }
        if (draft.sequence) {
            body.appendChild(h('details', { class: 'pa-tool-args' }, [
                h('summary', { text: 'Input preview' }),
                h('pre', { text: String(draft.sequence).slice(0, 2000) }),
            ]));
        }
        const status = h('div', { class: 'pa-settings-status' });
        let outputHost = null;
        const run = button(auto ? 'Run automatically' : 'Run job', 'pa-btn pa-btn-primary', async function () {
            run.disabled = true;
            run.textContent = 'Submitting…';
            status.textContent = 'Queueing the job…';
            try {
                const job = await submitJobDraft(action);
                clear(body);
                body.appendChild(h('div', { class: 'pa-job-ok' }, [
                    icon('check', 20),
                    h('div', {}, [
                        h('strong', { text: 'Job submitted' }),
                        h('p', { class: 'pa-muted', text: (job.name || job.job_id) + ' · ' + (job.status || 'submitted') }),
                    ]),
                ]));
                if (job.job_id) followUpJob(job, action);
                if (auto && job.job_id) {
                    close();
                    showJobOutput(job.job_id);
                } else {
                    outputHost = h('div', { class: 'pa-job-output' });
                    body.appendChild(outputHost);
                    if (job.job_id) showJobOutput(job.job_id, outputHost);
                }
                run.remove();
                status.textContent = '';
            } catch (err) {
                status.textContent = err.message;
                run.disabled = false;
                run.textContent = auto ? 'Run automatically' : 'Run job';
            }
        }, 'bolt');
        const cancel = button('Cancel', 'pa-btn', close);
        const modal = h('div', { class: 'pa-modal', role: 'dialog', 'aria-modal': 'true', 'aria-label': 'Confirm job' }, [
            h('div', { class: 'pa-modal-head' }, [
                h('div', {}, [
                    h('h2', { text: auto ? 'Auto-run is enabled' : 'Run a bio model?' }),
                    h('p', { class: 'pa-muted', text: auto
                        ? 'This chat may submit jobs without a second click. The job starts now and output appears here.'
                        : 'Nothing has been queued yet. Check the project, model and input, then confirm.' }),
                ]),
                button('', 'pa-icon-btn', close, 'close'),
            ]),
            body,
            h('div', { class: 'pa-modal-actions' }, [cancel, run]),
            status,
        ]);
        overlay.appendChild(modal);
        overlay.addEventListener('click', function (event) { if (event.target === overlay) close(); });
        modal.setAttribute('role', 'dialog');
        modal.setAttribute('aria-modal', 'true');
        onKey = function (event) {
            if (event.key === 'Escape') { close(); return; }
            if (event.key !== 'Tab') return;
            // Keep keyboard focus inside the dialog while it is open.
            const items = Array.prototype.filter.call(modal.querySelectorAll('button, select, input, textarea, a[href]'),
                function (node) { return !node.disabled && node.offsetParent !== null; });
            if (!items.length) return;
            const first = items[0];
            const last = items[items.length - 1];
            if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last.focus(); }
            else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first.focus(); }
        };
        document.addEventListener('keydown', onKey);
        document.body.appendChild(overlay);
        setTimeout(function () { if (overlay.parentNode) run.focus(); }, 30);

        // Populate the project picker without blocking the modal.
        api('POST', '/tools/list_projects/run', { arguments: { limit: 100 }, context: currentContext() })
            .then(function (response) {
                const projects = (response.result && response.result.projects) || [];
                const selected = String(draft.project_id || '');
                clear(projectSelect);
                projects.forEach(function (project) {
                    projectSelect.appendChild(h('option', { value: String(project.id), text: project.name }));
                });
                if (selected && !projects.some(function (project) { return String(project.id) === selected; })) {
                    projectSelect.appendChild(currentOption);
                }
                projectSelect.value = selected;
            })
            .catch(function () { /* current project remains */ });

        if (auto) setTimeout(function () { if (overlay.parentNode) run.click(); }, 900);
    }

    // After the user confirmed a run, tell Copilot so it can follow the job and explain the result.
    function followUpJob(job, action) {
        const model = (action && (action.model_name || action.model_label || action.model_id)) || job.model || 'the model';
        const text = '[Phonos] I confirmed the run. Job ' + job.job_id + ' (' + model + ') has started. '
            + 'Wait for it with wait_for_job, then summarize the result and suggest the next step.';
        state.pendingFollowUp = text;
        if (!state.busy) setTimeout(flushFollowUp, 400);
    }

    function flushFollowUp() {
        const text = state.pendingFollowUp;
        if (!text || state.busy || !state.chat) return;
        state.pendingFollowUp = '';
        if (state.stageEls.input) state.stageEls.input.value = text;
        setTab('chat');
        sendMessage();
    }

    function consumePendingAction() {
        if (MODE !== 'panel') return;
        let raw = null;
        try { raw = sessionStorage.getItem('phonos-agent-action'); } catch (err) { raw = null; }
        if (!raw) return;
        try { sessionStorage.removeItem('phonos-agent-action'); } catch (err) { /* ignore */ }
        try {
            const action = JSON.parse(raw);
            setTimeout(function () { handleAction(action); }, 900);
        } catch (err) { /* ignore */ }
    }

    // ---------------------------------------------------------------------
    // chats
    // ---------------------------------------------------------------------
    async function loadConfig() {
        state.config = await api('GET', '/config');
    }

    function projectQuery(prefix) {
        const pid = (state.chat && state.chat.project_id) || state.projectId;
        return pid ? (prefix || '&') + 'project=' + pid : '';
    }

    function projectPayload(payload) {
        const pid = (state.chat && state.chat.project_id) || state.projectId;
        return pid ? Object.assign({ project_id: pid }, payload || {}) : (payload || {});
    }

    function currentProject() {
        const pid = (state.chat && state.chat.project_id) || state.projectId;
        return (state.projects || []).find(function (p) { return p.id === pid; }) || (pid ? { id: pid, name: (state.chat && state.chat.project_name) || ('Project ' + pid), writable: true } : null);
    }

    async function loadProjects() {
        try {
            const data = await api('GET', '/projects');
            state.projects = data.projects || [];
        } catch (err) { state.projects = []; }
        if (state.projectId && !state.projects.some(function (p) { return p.id === state.projectId; })) state.projectId = null;
        if (!state.projectId && state.projects.length && localStorage.getItem('phonos-agent-project') !== 'personal') {
            state.projectId = state.projects[0].id;
        }
        renderProjectPicker();
    }

    function renderProjectPicker() {
        const select = state.stageEls.projectPicker;
        if (!select) return;
        clear(select);
        (state.projects || []).forEach(function (project) {
            select.appendChild(h('option', { value: String(project.id), text: project.name + (project.writable ? '' : ' (read-only)') + (project.chats ? '  ·  ' + project.chats : '') }));
        });
        select.appendChild(h('option', { value: 'personal', text: 'Personal (no project)' }));
        select.value = state.projectId ? String(state.projectId) : 'personal';
        const link = state.stageEls.projectLink;
        if (link) {
            link.hidden = !state.projectId;
            link.href = state.projectId ? '/dashboard?project=' + state.projectId : '#';
        }
    }

    async function selectProject(value) {
        state.projectId = value === 'personal' ? null : Number(value);
        try { localStorage.setItem('phonos-agent-project', state.projectId ? String(state.projectId) : 'personal'); } catch (err) { /* ignore */ }
        const params = new URLSearchParams(window.location.search);
        if (state.projectId) params.set('project', String(state.projectId)); else params.delete('project');
        params.delete('chat');
        history.replaceState(null, '', window.location.pathname + (params.toString() ? '?' + params : ''));
        state.chat = null;
        state.messages = [];
        state.prefs = {};
        state.wsPath = '';
        state.wsFile = null;
        renderProjectPicker();
        renderMessages();
        await loadChats();
        if (state.chats.length) await openChat(state.chats[0].id, { focus: false });
        if (state.tab === 'workspace' && state.stageEls.panels) renderWorkspacePanel(state.stageEls.panels.workspace);
        renderRail();
    }

    function activeProfile() {
        return (state.prefs && state.prefs.profile) || (state.pendingPrefs && state.pendingPrefs.profile) || 'default';
    }

    async function loadModels(refresh) {
        try {
            const params = new URLSearchParams();
            if (refresh) params.set('refresh', '1');
            if (activeProfile() !== 'default') params.set('profile', activeProfile());
            const query = params.toString();
            const data = await api('GET', '/models' + (query ? '?' + query : ''));
            state.models = data.models || [];
            state.modelsError = '';
        } catch (err) {
            state.models = [];
            state.modelsError = err.message || 'Models could not be loaded.';
        }
        renderModelPicker();
        return state.models;
    }

    async function loadChats() {
        const data = await api('GET', '/chats' + (state.projectId ? '?project=' + state.projectId : ''));
        state.chats = data.chats || [];
        renderChatLists();
    }

    async function openChat(chatId, options) {
        if (!chatId) return;
        if (state.busy) await stopStream();
        const data = await api('GET', '/chats/' + chatId);
        state.chat = data.chat;
        state.pendingModel = null;
        state.localJobCards = [];
        state.messages = data.messages || [];
        if ((data.chat.project_id || null) !== (state.projectId || null)) {
            state.projectId = data.chat.project_id || null;
            renderProjectPicker();
        }
        const previousProfile = activeProfile();
        state.prefs = data.prefs || {};
        state.pendingPrefs = {};
        try { localStorage.setItem(STORE_CHAT, String(chatId)); } catch (err) { /* ignore */ }
        renderChatLists();
        renderMessages();
        renderModelPicker();
        renderAutoRun();
        renderPrefControls();
        if (previousProfile !== activeProfile()) loadModels();
        if (!options || options.focus !== false) focusComposer();
    }

    async function newChat() {
        if (state.busy) await stopStream();
        const body = {};
        if (state.projectId) body.project_id = state.projectId;
        if (state.pendingModel) body.model = state.pendingModel;
        // New chats keep the endpoint the user picked last (mxgpt-style sticky endpoint).
        let profileForChat = state.pendingPrefs && state.pendingPrefs.profile;
        if (!profileForChat) {
            const last = localStorage.getItem('phonos-agent-profile');
            const known = ((state.config && state.config.profiles) || []).some(function (p) { return p.id === last && p.id !== 'default'; });
            if (known) profileForChat = last;
        }
        if (profileForChat) {
            body.provider = profileForChat;
            if (state.pendingPrefs) delete state.pendingPrefs.profile;
        }
        const data = await api('POST', '/chats', body);
        state.chat = data.chat;
        state.messages = [];
        state.localJobCards = [];
        state.prefs = body.provider ? { profile: body.provider } : {};
        const pending = Object.assign({}, state.pendingPrefs || {});
        state.pendingPrefs = {};
        if (Object.keys(pending).length) {
            try {
                const saved = await api('PUT', '/chats/' + data.chat.id + '/prefs', pending);
                state.prefs = saved.prefs || {};
            } catch (err) { showError(err.message); }
        }
        renderPrefControls();
        if (body.provider) loadModels();
        state.chats.unshift(data.chat);
        try { localStorage.setItem(STORE_CHAT, String(data.chat.id)); } catch (err) { /* ignore */ }
        renderChatLists();
        renderMessages();
        renderModelPicker();
        renderAutoRun();
        focusComposer();
    }

    async function renameChat(chat) {
        const title = window.prompt('Chat title', chat.title || '');
        if (!title) return;
        const data = await api('PATCH', '/chats/' + chat.id, { title: title });
        const index = state.chats.findIndex(function (item) { return item.id === chat.id; });
        if (index >= 0) state.chats[index] = data.chat;
        if (state.chat && state.chat.id === chat.id) state.chat = data.chat;
        renderChatLists();
    }

    async function deleteChat(chat) {
        if (!window.confirm('Delete "' + (chat.title || 'this chat') + '"? The audit trail stays on the server.')) return;
        await api('DELETE', '/chats/' + chat.id);
        state.chats = state.chats.filter(function (item) { return item.id !== chat.id; });
        if (state.chat && state.chat.id === chat.id) {
            state.chat = null;
            state.messages = [];
            renderMessages();
        }
        renderChatLists();
    }

    async function rewindChat(messageId) {
        if (!state.chat) return;
        if (!window.confirm('Hide this question and everything after it, then ask again?')) return;
        await api('POST', '/chats/' + state.chat.id + '/rewind', { message_id: messageId });
        const data = await api('GET', '/chats/' + state.chat.id);
        state.messages = data.messages || [];
        renderMessages();
    }

    // ---------------------------------------------------------------------
    // messages
    // ---------------------------------------------------------------------
    function messageText() {
        const input = state.stageEls.input;
        return input ? input.value.trim() : '';
    }

    function focusComposer(force) {
        const input = state.stageEls.input;
        if (!input) return;
        // On phones and tablets focusing opens the keyboard over the conversation: only on request.
        const touch = window.matchMedia && window.matchMedia('(pointer: coarse)').matches;
        if (touch && !force) return;
        setTimeout(function () {
            const active = document.activeElement;
            const busyElsewhere = active && active !== input && active !== document.body
                && /^(INPUT|TEXTAREA|SELECT)$/.test(active.tagName);
            if (!busyElsewhere && !document.querySelector('.pa-modal-overlay')) input.focus({ preventScroll: true });
        }, 30);
    }

    function toolResultFor(callId) {
        const row = state.messages.find(function (message) {
            return message.role === 'tool' && String(message.tool_call_id) === String(callId);
        });
        if (!row) return null;
        try { return JSON.parse(row.content || '{}'); } catch (err) { return { summary: row.content }; }
    }

    function prettyValue(value) {
        if (value == null || value === '') return '';
        if (typeof value === 'string') {
            const trimmed = value.trim();
            if (trimmed && (trimmed[0] === '{' || trimmed[0] === '[')) {
                try { return JSON.stringify(JSON.parse(trimmed), null, 2); } catch (err) { /* not JSON */ }
            }
            return value;
        }
        try { return JSON.stringify(value, null, 2); } catch (err) { return String(value); }
    }

    function appendInline(parent, text) {
        const pattern = /(\*\*[^*]+\*\*|`[^`]+`|\[[^\]]+\]\((https?:\/\/[^)\s]+)\))/g;
        let last = 0;
        let match;
        while ((match = pattern.exec(text)) !== null) {
            if (match.index > last) parent.appendChild(document.createTextNode(text.slice(last, match.index)));
            const token = match[0];
            if (token.startsWith('**')) {
                parent.appendChild(h('strong', { text: token.slice(2, -2) }));
            } else if (token.startsWith('`')) {
                parent.appendChild(h('code', { class: 'pa-inline-code', text: token.slice(1, -1) }));
            } else {
                const label = token.slice(1, token.indexOf(']'));
                const url = token.slice(token.indexOf('](') + 2, -1);
                parent.appendChild(h('a', { href: url, target: '_blank', rel: 'noopener noreferrer', text: label }));
            }
            last = match.index + token.length;
        }
        if (last < text.length) parent.appendChild(document.createTextNode(text.slice(last)));
    }

    function renderMarkdown(text) {
        const frag = document.createDocumentFragment();
        const lines = String(text || '').replace(/\r\n/g, '\n').split('\n');
        let index = 0;
        let paragraph = [];
        let list = null;
        const flushParagraph = function () {
            if (!paragraph.length) return;
            const p = h('p', { class: 'pa-msg-text' });
            appendInline(p, paragraph.join('\n'));
            frag.appendChild(p);
            paragraph = [];
        };
        const flushList = function () {
            if (list) { frag.appendChild(list); list = null; }
        };
        const splitRow = function (line) {
            return line.trim().replace(/^\|/, '').replace(/\|$/, '').split('|').map(function (cell) { return cell.trim(); });
        };
        const isTableRow = function (line) { return /^\s*\|.*\|\s*$/.test(line); };
        const isSeparator = function (line) {
            if (!isTableRow(line)) return false;
            const cells = splitRow(line);
            return cells.length > 0 && cells.every(function (cell) { return /^:?-{3,}:?$/.test(cell); });
        };
        while (index < lines.length) {
            const line = lines[index];
            const fence = line.match(/^```([A-Za-z0-9_+-]*)\s*$/);
            if (fence) {
                flushParagraph(); flushList();
                const codeLines = [];
                index += 1;
                while (index < lines.length && !/^```\s*$/.test(lines[index])) {
                    codeLines.push(lines[index]);
                    index += 1;
                }
                index += 1;
                const pre = h('pre', { class: 'pa-code-block' });
                pre.appendChild(h('code', { text: codeLines.join('\n') }));
                frag.appendChild(pre);
                continue;
            }
            if (isTableRow(line)) {
                const tableLines = [];
                while (index < lines.length && isTableRow(lines[index])) {
                    tableLines.push(lines[index]);
                    index += 1;
                }
                if (tableLines.length >= 2 && isSeparator(tableLines[1])) {
                    flushParagraph(); flushList();
                    const headers = splitRow(tableLines[0]);
                    const wrap = h('div', { class: 'pa-md-table-wrap' });
                    const table = h('table', { class: 'pa-md-table' });
                    const thead = h('thead');
                    const headRow = h('tr');
                    headers.forEach(function (cell) {
                        const th = h('th');
                        appendInline(th, cell);
                        headRow.appendChild(th);
                    });
                    thead.appendChild(headRow);
                    table.appendChild(thead);
                    const tbody = h('tbody');
                    tableLines.slice(2).forEach(function (rowLine) {
                        const cells = splitRow(rowLine);
                        const tr = h('tr');
                        headers.forEach(function (_, cellIndex) {
                            const td = h('td');
                            appendInline(td, cells[cellIndex] || '');
                            tr.appendChild(td);
                        });
                        tbody.appendChild(tr);
                    });
                    table.appendChild(tbody);
                    wrap.appendChild(table);
                    frag.appendChild(wrap);
                    continue;
                }
                // Not a table after all: treat the collected lines as prose.
                lines.splice(index - tableLines.length, tableLines.length);
                index -= tableLines.length;
            }
            const heading = line.match(/^(#{1,4})\s+(.+)$/);
            if (heading) {
                flushParagraph(); flushList();
                const level = heading[1].length;
                const node = h('h' + (level + 1), { class: 'pa-md-heading' });
                appendInline(node, heading[2]);
                frag.appendChild(node);
                index += 1;
                continue;
            }
            const bullet = line.match(/^\s*[-*]\s+(.+)$/);
            const numbered = line.match(/^\s*\d+[.)]\s+(.+)$/);
            if (bullet || numbered) {
                flushParagraph();
                const type = bullet ? 'ul' : 'ol';
                if (!list || list.tagName.toLowerCase() !== type) {
                    flushList();
                    list = h(type, { class: 'pa-md-list' });
                }
                const li = h('li');
                appendInline(li, (bullet || numbered)[1]);
                list.appendChild(li);
                index += 1;
                continue;
            }
            if (!line.trim()) {
                flushParagraph(); flushList();
                index += 1;
                continue;
            }
            if (/^\s*---+\s*$/.test(line)) {
                flushParagraph(); flushList();
                frag.appendChild(h('hr', { class: 'pa-md-rule' }));
                index += 1;
                continue;
            }
            paragraph.push(line.trim());
            index += 1;
        }
        flushParagraph(); flushList();
        return frag;
    }

    function toolStatus(result) {
        if (!result) return { key: 'running', label: 'running' };
        if (result.ok === false) return { key: 'error', label: 'error' };
        return { key: 'ok', label: 'done' };
    }

    function renderToolTable(calls, resultFor) {
        if (!calls || !calls.length) return null;
        const wrap = h('div', { class: 'pa-tool-table-wrap' });
        const table = h('table', { class: 'pa-tool-table' }, [
            h('thead', {}, [h('tr', {}, [
                h('th', { text: 'Tool' }),
                h('th', { text: 'Status' }),
                h('th', { class: 'pa-tool-col-summary', text: 'Result' }),
                h('th', { class: 'pa-tool-col-toggle' }),
            ])]),
        ]);
        const tbody = h('tbody');
        calls.forEach(function (call, index) {
            const fn = call.function || {};
            const name = fn.name || 'tool';
            const result = resultFor ? resultFor(call.id) : null;
            const status = toolStatus(result);
            const summary = result ? (result.summary || result.error || '') : 'Running…';
            const detail = h('tr', { class: 'pa-tool-detail-row', hidden: true });
            const detailCell = h('td', { colspan: '4' });
            const panel = h('div', { class: 'pa-tool-detail-panel' });
            const grid = h('div', { class: 'pa-tool-detail-grid' });
            const argSection = h('section', {}, [
                h('div', { class: 'pa-tool-detail-label', text: 'Arguments' }),
                h('pre', { class: 'pa-tool-pre', text: prettyValue(fn.arguments) || '{}' }),
            ]);
            const resultSection = h('section', {}, [
                h('div', { class: 'pa-tool-detail-label', text: 'Result' }),
                h('pre', { class: 'pa-tool-pre', text: result ? prettyValue(result.preview || result) : 'Waiting for the tool…' }),
            ]);
            grid.appendChild(argSection);
            grid.appendChild(resultSection);
            panel.appendChild(grid);
            if (result && result.preview) {
                panel.appendChild(h('div', { class: 'pa-tool-detail-actions' }, [
                    button('Copy result', 'pa-link-btn', function () {
                        if (navigator.clipboard) navigator.clipboard.writeText(String(result.preview)).catch(function () { /* ignore */ });
                    }),
                ]));
            }
            detailCell.appendChild(panel);
            detail.appendChild(detailCell);
            const row = h('tr', {
                class: 'pa-tool-row is-' + status.key,
                tabindex: '0',
                title: 'Show arguments and result',
                onclick: function () { detail.hidden = !detail.hidden; row.classList.toggle('is-open', !detail.hidden); },
            }, [
                h('td', { class: 'pa-tool-cell-name' }, [
                    h('span', { class: 'pa-tool-table-icon' }, [icon(status.key === 'error' ? 'warn' : 'tools', 13)]),
                    h('span', { class: 'pa-tool-table-nameblock' }, [
                        h('span', { class: 'pa-tool-table-name', text: name.replace(/_/g, ' ') }),
                        h('code', { class: 'pa-tool-table-raw', text: name }),
                    ]),
                ]),
                h('td', { class: 'pa-tool-cell-status' }, [
                    h('span', { class: 'pa-tool-status is-' + status.key }, [
                        h('span', { class: 'pa-tool-dot' }),
                        h('span', { text: status.label }),
                        result && result.duration_ms != null ? h('span', { class: 'pa-tool-ms', text: result.duration_ms < 1000 ? result.duration_ms + ' ms' : (result.duration_ms / 1000).toFixed(1) + ' s' }) : null,
                    ]),
                ]),
                h('td', { class: 'pa-tool-cell-summary', text: summary || 'No result stored.' }),
                h('td', { class: 'pa-tool-cell-toggle' }, [icon('chevron', 13)]),
            ]);
            row.addEventListener('keydown', function (event) {
                if (event.key === 'Enter' || event.key === ' ') {
                    event.preventDefault();
                    detail.hidden = !detail.hidden;
                    row.classList.toggle('is-open', !detail.hidden);
                }
            });
            tbody.appendChild(row);
            tbody.appendChild(detail);
        });
        table.appendChild(tbody);
        wrap.appendChild(table);
        return wrap;
    }

    function addMessageNode(role, text, options) {
        const wrap = h('div', { class: 'pa-msg pa-msg-' + role });
        if (role === 'assistant') {
            wrap.appendChild(h('div', { class: 'pa-msg-avatar' }, [icon('spark', 16)]));
        }
        const bubble = h('div', { class: 'pa-msg-bubble' });
        if (text) {
            String(text).split(/\n{2,}/).forEach(function (paragraph) {
                bubble.appendChild(h('p', { class: 'pa-msg-text', text: paragraph }));
            });
        }
        if (options && options.node) bubble.appendChild(options.node);
        wrap.appendChild(bubble);
        return { wrap: wrap, bubble: bubble };
    }

    function renderMessages() {
        renderContextBar();
        renderPlanCard();
        const list = state.stageEls.messages;
        if (!list) return;
        clear(list);
        if (!state.chat) {
            renderEmptyState(list);
            return;
        }
        if (!state.messages.length) {
            renderEmptyState(list);
            return;
        }
        let lastAssistantId = null;
        state.messages.forEach(function (message) { if (message.role === 'assistant') lastAssistantId = message.id; });

        // One assistant turn can span several model rounds (text → tool calls →
        // text). Group them under one avatar and one bubble so the conversation
        // reads as a single answer instead of a stack of separate messages.
        let group = [];
        const flush = function () {
            if (!group.length) return;
            const combinedText = group
                .map(function (message) { return String(message.content || '').trim(); })
                .filter(Boolean)
                .join('\n\n');
            const wrap = h('div', { class: 'pa-msg pa-msg-assistant' }, [
                h('div', { class: 'pa-msg-avatar' }, [icon('spark', 16)]),
            ]);
            const bubble = h('div', { class: 'pa-msg-bubble' });
            const allCalls = [];
            group.forEach(function (message) {
                (message.tool_calls || []).forEach(function (call) { allCalls.push(call); });
            });
            const toolTable = renderToolTable(allCalls, toolResultFor);
            if (toolTable) bubble.appendChild(toolTable);
            renderCoworkHistory(allCalls, toolResultFor).forEach(function (node) { bubble.appendChild(node); });
            if (combinedText) bubble.appendChild(renderMarkdown(combinedText));
            const interrupted = group.some(function (message) { return message.interrupted; });
            if (interrupted) bubble.appendChild(h('div', { class: 'pa-interrupted', text: 'Stopped' }));
            const actions = h('div', { class: 'pa-msg-actions' });
            if (combinedText) {
                actions.appendChild(button('Read aloud', 'pa-link-btn', function () { speakText(combinedText); }));
                actions.appendChild(button('Copy', 'pa-link-btn', function () {
                    if (navigator.clipboard) navigator.clipboard.writeText(combinedText).catch(function () { /* ignore */ });
                }));
            }
            const containsLast = group.some(function (message) { return message.id === lastAssistantId; });
            if (containsLast) {
                const firstId = group[0] && group[0].id != null ? group[0].id : Infinity;
                const userMessage = state.messages.slice().reverse().find(function (item) {
                    return item.role === 'user' && item.id < firstId;
                });
                if (userMessage) {
                    actions.appendChild(button('Regenerate', 'pa-link-btn', function () {
                        rewindChat(userMessage.id);
                    }));
                }
                const modelMessage = group.slice().reverse().find(function (message) { return message.model; });
                if (modelMessage && modelMessage.model) {
                    actions.appendChild(h('span', { class: 'pa-msg-model', text: modelMessage.model }));
                }
            }
            if (actions.children.length) bubble.appendChild(actions);
            wrap.appendChild(bubble);
            list.appendChild(wrap);
            group = [];
        };

        state.messages.forEach(function (message) {
            if (message.role === 'user') {
                flush();
                const node = addMessageNode('user', message.content || '');
                list.appendChild(node.wrap);
                return;
            }
            if (message.role === 'assistant') {
                group.push(message);
            }
            // Tool rows are results for the cards already shown in the assistant
            // group; they are not separate conversation bubbles.
        });
        flush();
        (state.localJobCards || []).forEach(function (card) {
            if (card && card.parentNode !== list) list.appendChild(card);
        });
        scrollMessages();
    }

    function renderEmptyState(list) {
        const box = h('div', { class: 'pa-empty' }, [
            h('div', { class: 'pa-empty-icon' }, [icon('spark', 26)]),
            h('h2', { text: 'What are we working on?' }),
            h('p', { text: 'It reads your projects, jobs, files, models and pipelines through tools — and keeps every change behind your confirmation.' }),
        ]);
        const suggestions = (state.context && state.context.suggestions) || [];
        if (suggestions.length) {
            const grid = h('div', { class: 'pa-suggestions' });
            suggestions.forEach(function (item) {
                const btn = button('', 'pa-suggestion', function () {
                    if (state.stageEls.input) state.stageEls.input.value = item.text;
                    sendMessage();
                });
                btn.appendChild(h('strong', { text: item.title || 'Ask' }));
                btn.appendChild(h('span', { text: item.text }));
                grid.appendChild(btn);
            });
            box.appendChild(grid);
        }
        const rtBox = h('div', { class: 'pa-routines-inline', style: 'margin-top:16px;width:100%;max-width:760px;' });
        rtBox.appendChild(h('h3', { class: 'pa-section-title', style: 'margin-bottom:8px;text-align:left;', text: 'Discovery Routines' }));
        const rtGrid = h('div', { class: 'pa-suggestions' });
        rtBox.appendChild(rtGrid);
        box.appendChild(rtBox);
        fetch('/api/agent/routines', { credentials: 'same-origin' })
            .then(function (r) { return r.ok ? r.json() : null; })
            .then(function (payload) {
                const items = (payload && payload.routines) || [];
                items.forEach(function (rt) {
                    const btn = button('', 'pa-suggestion', function () {
                        if (state.stageEls.input) {
                            state.stageEls.input.value = rt.prompt;
                            focusComposer();
                        }
                    });
                    btn.appendChild(h('strong', { text: '[' + (rt.category || 'Bio') + '] ' + rt.title }));
                    btn.appendChild(h('span', { text: rt.prompt.slice(0, 105) + '…' }));
                    rtGrid.appendChild(btn);
                });
            })
            .catch(function () {});
        list.appendChild(box);
    }

    function scrollMessages() {
        const list = state.stageEls.messages;
        if (list) list.scrollTop = list.scrollHeight;
    }

    async function sendMessage() {
        const prompt = messageText();
        if (!prompt || state.busy) return;
        if (!state.chat) {
            try { await newChat(); } catch (err) { showError(err.message); return; }
        }
        const input = state.stageEls.input;
        if (input) input.value = '';
        if (state.live && state.recognition) { try { state.recognition.stop(); } catch (err) { /* ignore */ } }
        state.context = currentContext();
        const optimistic = { id: 'temp-user', role: 'user', content: prompt, created_at: new Date().toISOString() };
        state.messages.push(optimistic);
        renderMessages();

        state.busy = true;
        state.streamText = '';
        state.streamEl = null;
        state.streamToolCalls = [];
        state.streamToolResults = {};
        setBusy(true);
        const assistantWrap = h('div', { class: 'pa-msg pa-msg-assistant' }, [
            h('div', { class: 'pa-msg-avatar' }, [icon('spark', 16)]),
            h('div', { class: 'pa-msg-bubble' }, [
                h('details', { class: 'pa-thinking', hidden: true }, [
                    h('summary', { text: 'Thinking…' }),
                    h('div', { class: 'pa-thinking-text' }),
                ]),
                h('div', { class: 'pa-stream-tools' }),
                h('div', { class: 'pa-stream-extras' }),
                h('div', { class: 'pa-stream-text', text: '' }),
            ]),
        ]);
        const list = state.stageEls.messages;
        if (list) {
            const empty = list.querySelector('.pa-empty');
            if (empty) empty.remove();
            list.appendChild(assistantWrap);
        }
        state.streamEl = assistantWrap.querySelector('.pa-stream-text');
        state.streamExtras = assistantWrap.querySelector('.pa-stream-extras');
        state.streamThinking = assistantWrap.querySelector('.pa-thinking');
        state.streamThinkingText = '';
        if (!state.streamText) state.streamEl.appendChild(h('span', { class: 'pa-typing', text: 'Working…' }));
        state.subCards = {};
        state.approvalCards = {};
        const streamTools = assistantWrap.querySelector('.pa-stream-tools');

        state.abort = new AbortController();
        try {
            const response = await fetch('/api/agent/chats/' + state.chat.id + '/messages', {
                method: 'POST',
                credentials: 'same-origin',
                headers: {
                    'Content-Type': 'application/json',
                    'Accept': 'text/event-stream',
                    'X-CSRF-Token': CSRF,
                },
                body: JSON.stringify({ message: prompt, context: state.context }),
                signal: state.abort.signal,
            });
            if (!response.ok) {
                let detail = 'Request failed (' + response.status + ')';
                try { const data = await response.json(); detail = data.message || detail; } catch (err) { /* ignore */ }
                throw new Error(detail);
            }
            const reader = response.body.getReader();
            const decoder = new TextDecoder();
            let buffer = '';
            while (true) {
                const read = await reader.read();
                if (read.done) break;
                buffer += decoder.decode(read.value, { stream: true });
                buffer = buffer.replace(/\r\n/g, '\n');
                let index;
                while ((index = buffer.indexOf('\n\n')) >= 0) {
                    const block = buffer.slice(0, index);
                    buffer = buffer.slice(index + 2);
                    handleSseBlock(block, streamTools);
                }
            }
            if (buffer.trim()) handleSseBlock(buffer, streamTools);
        } catch (err) {
            if (err.name !== 'AbortError') showError(err.message || 'The assistant request failed.');
        } finally {
            state.busy = false;
            state.abort = null;
            setBusy(false);
            if (state.live && !state.speaking) setTimeout(startRecognition, 500);
            try {
                const data = await api('GET', '/chats/' + state.chat.id);
                state.chat = data.chat;
                state.messages = data.messages || [];
                if (data.prefs) state.prefs = data.prefs;
                state.streamExtras = null;
                renderMessages();
                loadChats().catch(function () { /* ignore */ });
            } catch (err) { /* keep the streamed text visible */ }
            if (state.pendingFollowUp) setTimeout(flushFollowUp, 300);
        }
    }

    function handleSseBlock(block, streamTools) {
        const lines = block.split(/\r?\n/);
        let data = '';
        lines.forEach(function (line) {
            if (line.indexOf('data:') === 0) data += line.slice(5).trim();
        });
        if (!data) return;
        let event;
        try { event = JSON.parse(data); } catch (err) { return; }
        if (handleCoworkEvent(event)) return;
        if (event.type === 'delta') {
            state.streamText += event.text || '';
            if (state.streamEl) state.streamEl.textContent = state.streamText;
            if (state.streamThinking && state.streamThinkingText) state.streamThinking.querySelector('summary').textContent = 'Thought';
            scrollMessages();
        } else if (event.type === 'reasoning') {
            // Shown live in a collapsed block; reasoning is not stored with the chat.
            state.streamThinkingText += event.text || '';
            if (state.streamThinking) {
                state.streamThinking.hidden = false;
                state.streamThinking.querySelector('.pa-thinking-text').textContent = state.streamThinkingText;
            }
        } else if (event.type === 'notice') {
            if (state.streamExtras) state.streamExtras.appendChild(h('div', { class: 'pa-notice pa-notice-sm', text: event.text || '' }));
        } else if (event.type === 'tool_call') {
            state.streamToolCalls.push({
                id: event.id,
                function: { name: event.name, arguments: event.arguments },
            });
            if (streamTools) {
                const table = renderToolTable(state.streamToolCalls, function (id) { return state.streamToolResults[id]; });
                clear(streamTools);
                if (table) streamTools.appendChild(table);
            }
            scrollMessages();
        } else if (event.type === 'tool_result') {
            state.streamToolResults[String(event.id)] = {
                ok: event.ok,
                summary: event.summary,
                preview: event.preview,
                error: event.ok ? '' : event.summary,
                duration_ms: event.duration_ms,
            };
            if (streamTools) {
                const table = renderToolTable(state.streamToolCalls, function (id) { return state.streamToolResults[id]; });
                clear(streamTools);
                if (table) streamTools.appendChild(table);
            }
            if (event.client_action) handleAction(event.client_action);
        } else if (event.type === 'assistant') {
            // Keep the text of every step; separate steps that end in tool calls.
            if ((event.tool_calls || []).length && state.streamText && !/\n$/.test(state.streamText)) state.streamText += '\n\n';
        } else if (event.type === 'error') {
            showError(event.detail || 'The assistant reported an error.');
            const settingsIssue = event.code === 'auth' || event.code === 'not_found' || /API key|model/i.test(event.detail || '');
            if (settingsIssue && state.stageEls.error && state.stageEls.error.firstChild) {
                state.stageEls.error.firstChild.insertBefore(
                    button('Open settings', 'pa-btn pa-btn-sm', function () { setTab('settings'); }, 'tools'),
                    state.stageEls.error.firstChild.lastChild);
            }
        } else if (event.type === 'done') {
            if (event.step_limit && state.streamExtras) state.streamExtras.appendChild(h('div', { class: 'pa-notice pa-notice-sm', text: 'Step limit reached – ask Copilot to continue if more is needed.' }));
            if (state.autoSpeak || state.live) speakText(state.streamText);
            const stats = event.stats || {};
            const extras = streamExtras();
            if (extras && stats.tool_calls) {
                const bits = [stats.tool_calls + ' tool call' + (stats.tool_calls === 1 ? '' : 's')];
                if (stats.tool_errors) bits.push(stats.tool_errors + ' failed');
                if (stats.retries) bits.push(stats.retries + ' retr' + (stats.retries === 1 ? 'y' : 'ies'));
                if (stats.prompt_tokens || stats.completion_tokens) bits.push(((stats.prompt_tokens || 0) + (stats.completion_tokens || 0)).toLocaleString() + ' tokens');
                if (stats.duration_s != null) bits.push(stats.duration_s + 's');
                extras.appendChild(h('div', { class: 'pa-turn-stats', text: bits.join(' · ') }));
            }
        }
    }

    async function stopStream() {
        if (state.abort) {
            try { state.abort.abort(); } catch (err) { /* ignore */ }
        }
        if (state.chat) {
            try { await api('POST', '/chats/' + state.chat.id + '/cancel', {}); } catch (err) { /* ignore */ }
        }
        state.busy = false;
        setBusy(false);
    }

    function setBusy(busy) {
        const input = state.stageEls.input;
        const send = state.stageEls.send;
        const stop = state.stageEls.stop;
        if (input) input.disabled = false;
        if (send) send.hidden = busy;
        if (stop) stop.hidden = !busy;
    }


    function speechRecognitionClass() {
        return window.SpeechRecognition || window.webkitSpeechRecognition || null;
    }

    function startRecognition() {
        const SR = speechRecognitionClass();
        if (!SR) {
            showError('This browser has no speech recognition. Chrome, Edge or Safari support it; Firefox does not.');
            state.live = false;
            updateVoiceButtons();
            return;
        }
        try {
            if (state.recognition) state.recognition.stop();
        } catch (err) { /* ignore */ }
        const recognition = new SR();
        recognition.continuous = true;
        recognition.interimResults = true;
        recognition.lang = navigator.language || 'en-US';
        recognition.onresult = function (event) {
            let finalText = '';
            let interim = '';
            for (let i = event.resultIndex; i < event.results.length; i += 1) {
                const result = event.results[i];
                if (result.isFinal) finalText += result[0].transcript;
                else interim += result[0].transcript;
            }
            if (state.stageEls.input) state.stageEls.input.value = (finalText || interim).trim();
            if (finalText.trim() && !state.busy) sendMessage();
        };
        recognition.onerror = function (event) {
            if (event.error === 'not-allowed' || event.error === 'service-not-allowed') {
                showError('Microphone access was denied. Allow it in the browser, or type instead.');
                stopLive();
            } else if (event.error === 'no-speech') {
                // Keep listening; the next phrase will arrive.
            } else if (event.error !== 'aborted') {
                showError('Speech recognition: ' + event.error);
            }
        };
        recognition.onend = function () {
            if (state.live && !state.busy) setTimeout(startRecognition, 350);
        };
        state.recognition = recognition;
        try { recognition.start(); } catch (err) { /* already running */ }
    }

    function toggleLive() {
        if (state.live) {
            stopLive();
            return;
        }
        if (!speechRecognitionClass()) {
            showError('This browser has no speech recognition. Try Chrome, Edge or Safari, or type your question.');
            return;
        }
        state.live = true;
        updateVoiceButtons();
        startRecognition();
        if (state.stageEls.input) state.stageEls.input.placeholder = 'Listening… speak your question. Tap Live again to stop.';
    }

    function stopLive() {
        state.live = false;
        if (state.recognition) {
            try { state.recognition.onend = null; state.recognition.stop(); } catch (err) { /* ignore */ }
            state.recognition = null;
        }
        updateVoiceButtons();
        if (state.stageEls.input) state.stageEls.input.placeholder = 'How can I help with your projects, models or 3D structure?';
    }

    function updateVoiceButtons() {
        if (state.stageEls.liveBtn) {
            state.stageEls.liveBtn.classList.toggle('is-live', state.live);
            state.stageEls.liveBtn.querySelector('span').textContent = state.live ? 'Listening…' : 'Live';
        }
    }

    function speakText(text) {
        if (!window.speechSynthesis || !text) return;
        const plain = String(text)
            .replace(/```[\s\S]*?```/g, ' code block ')
            .replace(/`[^`]+`/g, ' ')
            .replace(/[#*_>`]/g, '')
            .replace(/\s+/g, ' ')
            .trim();
        if (!plain) return;
        window.speechSynthesis.cancel();
        const utterance = new SpeechSynthesisUtterance(plain.slice(0, 6000));
        utterance.lang = navigator.language || 'en-US';
        utterance.rate = 1.0;
        state.speaking = true;
        utterance.onend = function () {
            state.speaking = false;
            if (state.live && !state.busy) setTimeout(startRecognition, 300);
        };
        utterance.onerror = function () { state.speaking = false; };
        window.speechSynthesis.speak(utterance);
    }



    function renderModelPicker() {
        const picker = state.stageEls.modelPicker;
        if (!picker) return;
        const current = state.pendingModel || (state.chat && state.chat.model) || (state.config && state.config.settings && state.config.settings.model) || '';
        clear(picker);
        const seen = new Set();
        (state.models || []).forEach(function (model) {
            if (!model.id || seen.has(model.id)) return;
            seen.add(model.id);
            picker.appendChild(h('option', { value: model.id, text: model.id }));
        });
        if (current && !seen.has(current)) picker.appendChild(h('option', { value: current, text: current }));
        if (!picker.children.length) picker.appendChild(h('option', { value: '', text: state.modelsError ? 'No models – see Settings' : 'Default model' }));
        picker.value = current;
        const provider = state.config && state.config.settings && state.config.settings.provider_label;
        picker.title = state.modelsError
            ? 'Models could not be loaded: ' + state.modelsError
            : 'Model for this chat' + (provider ? ' · ' + provider : '');
        picker.classList.toggle('is-warn', !!state.modelsError);
    }

    async function selectChatModel(value) {
        state.pendingModel = value;
        if (!state.chat) return;
        try {
            const data = await api('PATCH', '/chats/' + state.chat.id, { model: value });
            state.chat = data.chat;
        } catch (err) {
            showError(err.message);
        }
    }

    function renderAutoRun() {
        const btn = state.stageEls.autoBtn;
        if (!btn) return;
        const on = !!(state.chat && state.chat.write_mode);
        btn.classList.toggle('is-active', on);
        const label = btn.querySelector('span');
        if (label) label.textContent = on ? 'Auto-run on' : 'Auto-run';
        if (state.stageEls.autoNote) {
            state.stageEls.autoNote.textContent = on
                ? 'Auto-run: this chat submits model jobs without a second click.'
                : 'Tools read your data; changes need your click.';
        }
    }

    async function toggleAutoRun() {
        try {
            if (!state.chat) await newChat();
            const value = !state.chat.write_mode;
            const data = await api('PATCH', '/chats/' + state.chat.id, { write_mode: value });
            state.chat = data.chat;
            renderAutoRun();
        } catch (err) {
            showError(err.message);
        }
    }

    function buildComposer() {
        const input = h('textarea', {
            class: 'pa-input',
            rows: '3',
            placeholder: 'How can I help with your projects, models or 3D structure?',
            'aria-label': 'Message Phonos Copilot',
        });
        input.addEventListener('keydown', function (event) {
            if (event.key === 'Enter' && !event.shiftKey) {
                event.preventDefault();
                sendMessage();
            }
        });
        const send = button('Send', 'pa-send', function () { sendMessage(); }, 'send');
        const stop = button('Stop', 'pa-send pa-stop', function () { stopStream(); }, 'stop');
        stop.hidden = true;
        const autoNote = h('span', { text: state.chat && state.chat.write_mode ? 'Auto-run: this chat submits model jobs without a second click.' : 'Tools read your data; changes need your click.' });
        state.stageEls.autoNote = autoNote;
        const footer = h('div', { class: 'pa-composer-foot' }, [
            autoNote,
            h('span', { class: 'pa-kbd', text: 'Ctrl+Shift+A' }),
        ]);
        const voiceBar = h('div', { class: 'pa-composer-tools' });
        const modelPicker = h('select', { class: 'pa-model-picker', 'aria-label': 'Model for this chat' });
        modelPicker.addEventListener('change', function () { selectChatModel(modelPicker.value); });
        state.stageEls.modelPicker = modelPicker;
        const profilePicker = h('select', { class: 'pa-model-picker pa-profile-picker', 'aria-label': 'Endpoint for this chat', title: 'Endpoint profile for this chat' });
        profilePicker.addEventListener('change', function () { setPref('profile', profilePicker.value === 'default' ? '' : profilePicker.value); });
        const effortPicker = h('select', { class: 'pa-model-picker pa-effort-picker', 'aria-label': 'Thinking effort', title: 'Thinking effort (sent as reasoning_effort when the endpoint supports it)' });
        [['', 'Think: default'], ['low', 'Think: low'], ['medium', 'Think: medium'], ['high', 'Think: high']].forEach(function (pair) {
            effortPicker.appendChild(h('option', { value: pair[0], text: pair[1] }));
        });
        effortPicker.addEventListener('change', function () { setPref('effort', effortPicker.value); });
        const permBtn = button('Ask first', 'pa-mini-btn pa-perm-btn', function () { togglePermission(); }, 'shield');
        permBtn.title = 'Terminal commands: ask before each run (default) or run automatically in this chat (admins).';
        state.stageEls.profilePicker = profilePicker;
        state.stageEls.effortPicker = effortPicker;
        state.stageEls.permBtn = permBtn;
        voiceBar.appendChild(profilePicker);
        voiceBar.appendChild(modelPicker);
        voiceBar.appendChild(effortPicker);
        voiceBar.appendChild(permBtn);
        const liveBtn = button('Live', 'pa-mini-btn', function () { toggleLive(); }, 'mic');
        const speakBtn = button('Speak', 'pa-mini-btn' + (state.autoSpeak ? ' is-active' : ''), function () {
            state.autoSpeak = !state.autoSpeak;
            try { localStorage.setItem('phonos-agent-speak', state.autoSpeak ? '1' : '0'); } catch (err) { /* ignore */ }
            speakBtn.classList.toggle('is-active', state.autoSpeak);
            if (!state.autoSpeak && window.speechSynthesis) window.speechSynthesis.cancel();
        }, 'speaker');
        const autoBtn = button('Auto-run', 'pa-mini-btn' + (state.chat && state.chat.write_mode ? ' is-active' : ''), function () { toggleAutoRun(); }, 'bolt');
        autoBtn.title = 'Let Copilot submit bio-model jobs without a second confirmation.';
        voiceBar.appendChild(liveBtn);
        voiceBar.appendChild(speakBtn);
        voiceBar.appendChild(autoBtn);
        voiceBar.appendChild(h('span', { class: 'pa-voice-hint', text: 'Live uses the browser microphone; answers are spoken locally by the browser.' }));
        state.stageEls.liveBtn = liveBtn;
        state.stageEls.speakBtn = speakBtn;
        state.stageEls.autoBtn = autoBtn;
        const box = h('div', { class: 'pa-composer' }, [
            voiceBar,
            h('div', { class: 'pa-composer-row' }, [input, h('div', { class: 'pa-composer-actions' }, [send, stop])]),
            footer,
        ]);
        state.stageEls.input = input;
        state.stageEls.send = send;
        state.stageEls.stop = stop;
        return box;
    }

    // ---------------------------------------------------------------------
    // cowork: per-chat preferences (endpoint profile, thinking effort, permission)
    // ---------------------------------------------------------------------
    function effectivePref(key) {
        if (state.chat) return (state.prefs || {})[key] || '';
        return (state.pendingPrefs || {})[key] || '';
    }

    function renderPrefControls() {
        const config = state.config || {};
        const settings = config.settings || {};
        const profilePicker = state.stageEls.profilePicker;
        if (profilePicker) {
            clear(profilePicker);
            const profiles = config.profiles || [];
            profiles.forEach(function (profile) {
                profilePicker.appendChild(h('option', { value: profile.id, text: profile.label || profile.id }));
            });
            profilePicker.value = effectivePref('profile') || 'default';
            profilePicker.hidden = profiles.length < 2;
        }
        const effortPicker = state.stageEls.effortPicker;
        if (effortPicker) {
            effortPicker.value = effectivePref('effort') || '';
            if (!effectivePref('effort') && settings.reasoning_effort) {
                effortPicker.options[0].textContent = 'Think: ' + settings.reasoning_effort + ' (default)';
            }
        }
        const permBtn = state.stageEls.permBtn;
        if (permBtn) {
            const shell = config.shell || {};
            const mode = effectivePref('permission') || settings.permission_default || 'ask';
            permBtn.hidden = !(shell.available && settings.shell_enabled !== false);
            permBtn.classList.toggle('is-active', mode === 'auto');
            permBtn.classList.toggle('is-warn', mode === 'auto');
            const label = permBtn.querySelector('span');
            if (label) label.textContent = mode === 'auto' ? 'Auto-run commands' : 'Ask before commands';
        }
    }

    async function setPref(key, value) {
        const payload = {};
        payload[key] = value;
        if (key === 'profile') {
            try { localStorage.setItem('phonos-agent-profile', value || 'default'); } catch (err) { /* ignore */ }
        }
        if (!state.chat) {
            state.pendingPrefs = Object.assign({}, state.pendingPrefs || {}, payload);
            renderPrefControls();
            if (key === 'profile') {
                const profile = ((state.config && state.config.profiles) || []).find(function (p) { return p.id === (value || 'default'); });
                state.pendingModel = (profile && profile.model) || null;
                loadModels();
            }
            return;
        }
        try {
            const data = await api('PUT', '/chats/' + state.chat.id + '/prefs', payload);
            state.prefs = data.prefs || {};
            if (data.chat) state.chat = data.chat;
            if (key === 'profile') {
                // A new endpoint usually has other models: fall back to its default model.
                const profile = ((state.config && state.config.profiles) || []).find(function (p) { return p.id === (value || 'default'); });
                if (profile && profile.model) {
                    const patched = await api('PATCH', '/chats/' + state.chat.id, { model: profile.model });
                    state.chat = patched.chat;
                }
                await loadModels();
            }
        } catch (err) { showError(err.message); }
        renderPrefControls();
    }

    function togglePermission() {
        const settings = (state.config && state.config.settings) || {};
        const mode = effectivePref('permission') || settings.permission_default || 'ask';
        if (mode !== 'auto' && !window.confirm('Let Copilot run terminal commands in your Phonos Shell without asking each time (this chat only)?\n\nCommands run inside your own shell container with your permissions. Workspace changes stay undoable; actions through the phonos CLI may not be.')) return;
        setPref('permission', mode === 'auto' ? 'ask' : 'auto');
    }

    // ---------------------------------------------------------------------
    // cowork: live cards (approval, subagents, plan, terminal output)
    // ---------------------------------------------------------------------
    function streamExtras() {
        return state.streamExtras || null;
    }

    function renderApprovalCard(event) {
        const card = h('div', { class: 'pa-approval' });
        const head = h('div', { class: 'pa-approval-head' }, [
            icon('shield', 16),
            h('strong', { text: event.name === 'phonos_cli' ? 'Run Phonos CLI?' : (event.name === 'run_python' ? 'Run Python script?' : 'Run command?') }),
            h('span', { class: 'pa-muted', text: 'in your Phonos Shell · ~/copilot' }),
        ]);
        const code = h('pre', { class: 'pa-approval-code', text: event.summary || '' });
        const status = h('span', { class: 'pa-approval-status' });
        const approve = button('Approve', 'pa-btn pa-btn-primary pa-btn-sm', function () { decide('approve'); }, 'check');
        const deny = button('Deny', 'pa-btn pa-btn-sm', function () { decide('deny'); }, 'close');
        const actions = h('div', { class: 'pa-approval-actions' }, [approve, deny, status]);
        async function decide(decision) {
            approve.disabled = true;
            deny.disabled = true;
            status.textContent = decision === 'approve' ? 'Approved — running…' : 'Denied';
            try {
                await api('POST', '/approvals/' + encodeURIComponent(event.approval_id), { chat_id: state.chat && state.chat.id, decision: decision });
            } catch (err) {
                status.textContent = err.message;
            }
        }
        card.appendChild(head);
        card.appendChild(code);
        card.appendChild(actions);
        card._finish = function (decision) {
            approve.disabled = true;
            deny.disabled = true;
            card.classList.add('is-' + decision);
            status.textContent = { approve: 'Approved', deny: 'Denied', timeout: 'Timed out — not run', stopped: 'Stopped' }[decision] || decision;
        };
        return card;
    }

    function subGrid() {
        const extras = streamExtras();
        if (!extras) return null;
        let grid = extras.querySelector('.pa-sub-grid');
        if (!grid) {
            grid = h('div', { class: 'pa-sub-grid' });
            extras.appendChild(grid);
        }
        return grid;
    }

    function renderSubCard(event) {
        const card = h('div', { class: 'pa-sub-card role-' + (event.role || 'general') + ' is-running' });
        const text = h('div', { class: 'pa-sub-text' });
        const chips = h('div', { class: 'pa-sub-chips' });
        const meta = h('span', { class: 'pa-sub-meta', text: 'working…' });
        card.appendChild(h('div', { class: 'pa-sub-head' }, [
            h('span', { class: 'pa-sub-role', text: event.role_label || event.role || 'Helper' }),
            meta,
        ]));
        card.appendChild(h('div', { class: 'pa-sub-task', text: event.task || '' }));
        card.appendChild(chips);
        card.appendChild(text);
        card._text = '';
        card._els = { text: text, chips: chips, meta: meta };
        return card;
    }

    function handleCoworkEvent(event) {
        const extras = streamExtras();
        if (event.type === 'approval') {
            const card = renderApprovalCard(event);
            state.approvalCards[event.approval_id] = card;
            if (extras) extras.appendChild(card);
            scrollMessages();
            return true;
        }
        if (event.type === 'approval_result') {
            const card = state.approvalCards[event.approval_id];
            if (card && card._finish) card._finish(event.decision);
            return true;
        }
        if (event.type === 'subagent_start') {
            const grid = subGrid();
            const card = renderSubCard(event);
            state.subCards[event.sub_id] = card;
            if (grid) grid.appendChild(card);
            scrollMessages();
            return true;
        }
        if (event.type === 'subagent_delta' || event.type === 'subagent_tool' || event.type === 'subagent_done') {
            const card = state.subCards[event.sub_id];
            if (!card) return true;
            if (event.type === 'subagent_delta') {
                card._text += event.text || '';
                card._els.text.textContent = card._text.slice(-1800);
            } else if (event.type === 'subagent_tool') {
                card._els.chips.appendChild(h('span', { class: 'pa-sub-chip' + (event.ok ? '' : ' is-error'), text: (event.name || 'tool').replace(/_/g, ' '), title: event.summary || '' }));
            } else {
                card.classList.remove('is-running');
                card.classList.add(event.ok ? 'is-done' : 'is-error');
                card._els.meta.textContent = event.ok
                    ? ('done · ' + (event.duration_s != null ? event.duration_s + 's' : '') + (event.tools_used ? ' · ' + event.tools_used + ' tools' : ''))
                    : ('failed' + (event.error ? ': ' + event.error : ''));
                if (event.answer) {
                    clear(card._els.text);
                    card._els.text.appendChild(renderMarkdown(event.answer));
                }
            }
            scrollMessages();
            return true;
        }
        if (event.type === 'plan') {
            state.prefs = Object.assign({}, state.prefs || {}, { plan: event.steps || [] });
            renderPlanCard();
            return true;
        }
        if (event.type === 'artifact') {
            const card = renderArtifactCard(event);
            if (extras) extras.appendChild(card);
            state.artifactStale = true;
            if (state.tab === 'artifacts' && state.stageEls.panels && state.stageEls.panels.artifacts) {
                state.artifactFocus = event.uid;
                renderArtifactsPanel(state.stageEls.panels.artifacts);
            }
            scrollMessages();
            return true;
        }
        if (event.type === 'graph_changed') {
            state.graphStale = true;
            if (state.tab === 'graph' && state.stageEls.panels && state.stageEls.panels.graph) {
                renderGraphPanel(state.stageEls.panels.graph);
            }
            return true;
        }
        if (event.type === 'retry' || event.type === 'context') {
            if (extras) {
                const text = event.type === 'retry'
                    ? 'Model endpoint busy' + (event.http_status ? ' (HTTP ' + event.http_status + ')' : '') + ' — retry ' + event.attempt + ' in ' + event.wait_s + 's…'
                    : (event.detail || 'Older messages were left out to fit the context.');
                extras.appendChild(h('div', { class: 'pa-harness-note', role: 'status', text: text }));
            }
            return true;
        }
        if (event.type === 'workspace_changed') {
            state.wsStale = true;
            if (state.tab === 'workspace' && state.stageEls.panels && state.stageEls.panels.workspace) {
                renderWorkspacePanel(state.stageEls.panels.workspace);
            }
            return true;
        }
        if (event.type === 'start') {
            return false;
        }
        return false;
    }

    function renderPlanCard() {
        const host = state.stageEls.planHost;
        if (!host) return;
        clear(host);
        const plan = (state.prefs && state.prefs.plan) || [];
        if (!state.chat || !plan.length) { host.hidden = true; return; }
        host.hidden = false;
        const done = plan.filter(function (item) { return item.status === 'done' || item.status === 'skipped'; }).length;
        const list = h('ol', { class: 'pa-plan-list' });
        plan.forEach(function (item) {
            list.appendChild(h('li', { class: 'is-' + (item.status || 'pending') }, [
                h('span', { class: 'pa-plan-dot' }),
                h('span', { text: item.step || '' }),
            ]));
        });
        const details = h('details', { class: 'pa-plan', open: done < plan.length ? true : null });
        details.appendChild(h('summary', {}, [icon('list', 14), h('strong', { text: 'Plan' }), h('span', { class: 'pa-muted', text: done + '/' + plan.length + ' done' }),
            button('Clear', 'pa-link-btn', async function (event) {
                event.preventDefault();
                if (!state.chat) return;
                const data = await api('PUT', '/chats/' + state.chat.id + '/prefs', { clear_plan: true });
                state.prefs = data.prefs || {};
                renderPlanCard();
            })]));
        details.appendChild(list);
        host.appendChild(details);
    }

    function parsePreview(result) {
        if (!result) return null;
        if (result.preview && typeof result.preview === 'string') {
            try { return JSON.parse(result.preview); } catch (err) { /* truncated preview */ }
        }
        return result;
    }

    function renderCommandCard(call, result) {
        const fn = call.function || {};
        let args = fn.arguments;
        if (typeof args === 'string') { try { args = JSON.parse(args); } catch (err) { args = {}; } }
        args = args || {};
        const data = parsePreview(result) || {};
        const command = data.command || args.command || (fn.name === 'phonos_cli' ? 'phonos ' + (args.args || '') : (fn.name === 'run_python' ? 'python3 (script)' : ''));
        const card = h('div', { class: 'pa-term-card' + (result && result.ok === false ? ' is-error' : '') });
        const head = h('div', { class: 'pa-term-head' }, [icon('terminal', 14), h('code', { text: command })]);
        if (data.exit_code != null || data.timed_out) {
            head.appendChild(h('span', { class: 'pa-term-exit', text: data.timed_out ? 'timeout' : 'exit ' + data.exit_code }));
        }
        card.appendChild(head);
        if (data.output) card.appendChild(h('pre', { class: 'pa-term-out', text: String(data.output).slice(-8000) }));
        else if (result && result.error) card.appendChild(h('div', { class: 'pa-term-note', text: result.error }));
        const files = (data.files_changed || []).concat((data.files_deleted || []).map(function (f) { return f + ' (deleted)'; }));
        if (files.length) {
            const row = h('div', { class: 'pa-term-files' }, [h('span', { class: 'pa-muted', text: 'Workspace: ' })]);
            files.slice(0, 12).forEach(function (f) {
                row.appendChild(button(f, 'pa-chip-btn', function () { openWorkspaceFile(f.replace(/ \(deleted\)$/, '')); }));
            });
            card.appendChild(row);
        }
        return card;
    }

    function renderSubagentSummary(result) {
        const data = parsePreview(result) || {};
        const rows = data.results || [];
        if (!rows.length) return null;
        const grid = h('div', { class: 'pa-sub-grid is-history' });
        rows.forEach(function (row) {
            const card = h('details', { class: 'pa-sub-card role-' + (row.role || 'general') + (row.ok ? ' is-done' : ' is-error') });
            card.appendChild(h('summary', { class: 'pa-sub-head' }, [
                h('span', { class: 'pa-sub-role', text: (row.role || 'helper') }),
                h('span', { class: 'pa-sub-meta', text: (row.ok ? 'done' : 'failed') + (row.duration_s != null ? ' · ' + row.duration_s + 's' : '') + ((row.tools_used || []).length ? ' · ' + row.tools_used.length + ' tools' : '') }),
            ]));
            card.appendChild(h('div', { class: 'pa-sub-task', text: row.task || '' }));
            const body = h('div', { class: 'pa-sub-text' });
            if (row.answer) body.appendChild(renderMarkdown(row.answer));
            else if (row.error) body.textContent = row.error;
            card.appendChild(body);
            grid.appendChild(card);
        });
        return grid;
    }

    function renderCoworkHistory(calls, resultFor) {
        const nodes = [];
        (calls || []).forEach(function (call) {
            const name = (call.function || {}).name;
            const result = resultFor ? resultFor(call.id) : null;
            if (name === 'run_command' || name === 'run_python' || name === 'phonos_cli') {
                nodes.push(renderCommandCard(call, result));
            } else if ((name === 'delegate_task' || name === 'delegate_parallel') && result) {
                const node = renderSubagentSummary(result);
                if (node) nodes.push(node);
            } else if ((name === 'create_artifact' || name === 'update_artifact') && result && result.ok !== false) {
                const data = parsePreview(result);
                const art = data && data.artifact;
                if (art && art.uid) {
                    nodes.push(renderArtifactCard({ uid: art.uid, version: art.version, kind: art.kind, title: art.title,
                        kind_label: art.kind, action: name === 'update_artifact' ? 'updated' : 'created' }));
                }
            }
        });
        return nodes;
    }

    function contextBarText(context) {
        const viewer = context && context.viewer;
        if (viewer && viewer.attached) {
            const bits = ['3D'];
            if (viewer.name) bits.push(viewer.name);
            const chains = viewer.chains || [];
            if (chains.length) bits.push(chains.map(function (chain) { return chain.chain + '(' + chain.length + ')'; }).join(', '));
            if (viewer.ligand) bits.push('ligand ' + viewer.ligand);
            if (viewer.selection && viewer.selection.length) bits.push(viewer.selection.length + ' selected');
            return bits.join(' · ');
        }
        if (context && context.entity) {
            return context.entity.type + (context.entity.id != null ? ' #' + context.entity.id : '') +
                (context.entity.label ? ' · ' + context.entity.label : '');
        }
        if (context && context.title) return context.route + ' · ' + context.title;
        return 'No page context';
    }

    function renderContextBar() {
        const bar = state.stageEls.contextBar;
        if (!bar) return;
        const context = state.context || currentContext();
        clear(bar);
        const project = currentProject();
        if (project) {
            bar.appendChild(h('span', { class: 'pa-project-chip' + (project.writable === false ? ' is-ro' : ''), title: 'All tools, files and outputs of this chat are scoped to this project' }, [icon('folder', 12), h('span', { text: project.name })]));
            const transcript = state.prefs && state.prefs.transcript;
            if (transcript && transcript.file_id) {
                bar.appendChild(h('span', { class: 'pa-badge', title: 'Saved in the project as chat/' + transcript.name, text: 'saved · chat/' + transcript.name }));
            }
        }
        const viewer = context && context.viewer;
        bar.appendChild(h('span', { class: 'pa-context-dot' + (viewer && viewer.attached ? ' is-live' : '') }));
        bar.appendChild(h('span', { class: 'pa-context-bar-text', text: contextBarText(context) }));
        if (viewer && viewer.attached) {
            bar.appendChild(h('span', { class: 'pa-badge', text: 'full data attached' }));
        }
        bar.appendChild(button('Context', 'pa-link-btn', function () { setTab('context'); }));
    }

    function buildChatPanel() {
        const host = h('div', { class: 'pa-chat' });
        state.stageEls.messages = h('div', { class: 'pa-messages', role: 'log', 'aria-live': 'polite' });
        state.stageEls.error = h('div', { class: 'pa-error-host' });
        host.appendChild(state.stageEls.error);
        state.stageEls.contextBar = h('div', { class: 'pa-context-bar' });
        host.appendChild(state.stageEls.contextBar);
        state.stageEls.planHost = h('div', { class: 'pa-plan-host', hidden: true });
        host.appendChild(state.stageEls.planHost);
        host.appendChild(state.stageEls.messages);
        host.appendChild(buildComposer());
        return host;
    }

    // ---------------------------------------------------------------------
    // tool catalog
    // ---------------------------------------------------------------------
    async function loadTools() {
        const data = await api('GET', '/tools');
        state.tools = data.tools || [];
        state.toolSummary = data.summary || null;
    }

    function toolInputField(name, spec) {
        const type = spec.type || 'string';
        const field = h('label', { class: 'pa-field' });
        field.appendChild(h('span', { class: 'pa-field-label', text: name + (spec.description ? ' — ' + spec.description : '') }));
        let input;
        if (type === 'boolean') {
            input = h('input', { type: 'checkbox' });
        } else if (type === 'integer' || type === 'number') {
            input = h('input', { type: 'number', step: type === 'integer' ? '1' : 'any' });
        } else if (type === 'array' || type === 'object') {
            input = h('textarea', { rows: '3', placeholder: 'JSON' });
        } else {
            input = h('input', { type: 'text' });
        }
        input.dataset.param = name;
        input.dataset.paramType = type;
        if (spec.default != null) input.value = typeof spec.default === 'string' ? spec.default : JSON.stringify(spec.default);
        field.appendChild(input);
        return field;
    }

    function renderToolTest(tool, host) {
        clear(host);
        const props = (tool.parameters && tool.parameters.properties) || {};
        const required = (tool.parameters && tool.parameters.required) || [];
        const form = h('form', { class: 'pa-tool-form' });
        Object.keys(props).forEach(function (name) {
            form.appendChild(toolInputField(name, props[name] || {}));
        });
        if (!Object.keys(props).length) form.appendChild(h('p', { class: 'pa-muted', text: 'No parameters.' }));
        const result = h('pre', { class: 'pa-tool-result', hidden: true });
        const run = button('Run tool', 'pa-btn pa-btn-primary', async function (event) {
            event.preventDefault();
            const args = {};
            form.querySelectorAll('[data-param]').forEach(function (input) {
                const name = input.dataset.param;
                const type = input.dataset.paramType;
                if (type === 'boolean') { args[name] = input.checked; return; }
                if (!input.value.trim()) return;
                if (type === 'integer') args[name] = parseInt(input.value, 10);
                else if (type === 'number') args[name] = parseFloat(input.value);
                else if (type === 'array' || type === 'object') {
                    try { args[name] = JSON.parse(input.value); } catch (err) { throw new Error(name + ' is not valid JSON.'); }
                } else args[name] = input.value;
            });
            run.disabled = true;
            result.hidden = false;
            result.textContent = 'Running…';
            try {
                const response = await api('POST', '/tools/' + encodeURIComponent(tool.name) + '/run', {
                    arguments: args,
                    context: currentContext(),
                });
                result.textContent = JSON.stringify(response.result, null, 2);
            } catch (err) {
                result.textContent = 'Error: ' + err.message;
            } finally {
                run.disabled = false;
            }
        }, 'bolt');
        const actions = h('div', { class: 'pa-tool-form-actions' }, [
            run,
            h('button', { type: 'button', class: 'pa-btn', text: 'Example', onclick: function () {
                Object.keys(props).forEach(function (name) {
                    const input = form.querySelector('[data-param="' + name.replace(/"/g, '\\"') + '"]');
                    if (!input || input.value) return;
                    const spec = props[name] || {};
                    if (spec.enum && spec.enum.length) input.value = spec.enum[0];
                    else if (spec.type === 'boolean') input.checked = false;
                    else if (spec.type === 'integer' || spec.type === 'number') input.value = '1';
                    else if (spec.type === 'array') input.value = '[]';
                    else if (spec.type === 'object') input.value = '{}';
                    else if (/(project|job|file)_id$/.test(name)) {
                        const ctx = currentContext();
                        const entity = ctx && ctx.entity;
                        if (entity && entity.type && name.indexOf(entity.type) === 0) input.value = entity.id;
                    }
                });
            } }),
        ]);
        form.appendChild(actions);
        form.appendChild(result);
        host.appendChild(form);
    }


    function renderRunsPanel(host) {
        clear(host);
        host.appendChild(h('div', { class: 'pa-panel-head' }, [
            h('div', {}, [h('h2', { text: 'Runs' }),
                h('p', { class: 'pa-muted', text: 'Jobs Copilot proposed or that you submitted from this workspace. Output is read live from the job.' })]),
            button('', 'pa-icon-btn', function () { renderRunsPanel(host); }, 'refresh'),
        ]));
        const list = h('div', { class: 'pa-runs-list' });
        host.appendChild(list);
        list.appendChild(h('p', { class: 'pa-muted', text: 'Loading runs…' }));
        api('POST', '/tools/list_jobs/run', { arguments: { limit: 30 }, context: currentContext() })
            .then(function (response) {
                const jobs = (response.result && response.result.jobs) || [];
                clear(list);
                if (!jobs.length) {
                    list.appendChild(h('p', { class: 'pa-muted', text: 'No jobs yet. Ask Copilot to propose a model run.' }));
                    return;
                }
                jobs.forEach(function (job) {
                    const output = h('div', { class: 'pa-job-output', hidden: true });
                    const row = h('article', { class: 'pa-run-row' }, [
                        h('div', { class: 'pa-run-head' }, [
                            h('span', { class: 'pa-job-status is-' + jobStatusTone(job.status) }, [
                                h('span', { class: 'pa-tool-dot' }),
                                h('span', { text: String(job.status || '') }),
                            ]),
                            h('strong', { text: job.name || job.job_id }),
                        ]),
                        h('p', { class: 'pa-run-meta', text: [job.model, job.project_name, job.created_at].filter(Boolean).join(' · ') }),
                        h('div', { class: 'pa-run-actions' }, [
                            button('Show output', 'pa-btn pa-btn-sm', function () {
                                output.hidden = !output.hidden;
                                if (!output.hidden) showJobOutput(job.job_id, output);
                            }, 'file'),
                            button('Open job', 'pa-btn pa-btn-sm', function () {
                                handleAction({ type: 'open_job', job_id: job.job_id });
                            }, 'external'),
                        ]),
                        output,
                    ]);
                    list.appendChild(row);
                });
            })
            .catch(function (err) {
                clear(list);
                list.appendChild(h('p', { class: 'pa-error', text: err.message }));
            });
    }

    function renderModelsPanel(host) {
        clear(host);
        const head = h('div', { class: 'pa-panel-head' }, [
            h('div', {}, [h('h2', { text: 'Bio AI models' }),
                h('p', { class: 'pa-muted', text: 'Active models on this instance. Copilot validates inputs and proposes runs; you confirm them.' })]),
            button('', 'pa-icon-btn', function () { renderModelsPanel(host); }, 'refresh'),
        ]);
        host.appendChild(head);
        const filter = h('label', { class: 'pa-check' }, [
            h('input', { type: 'checkbox' }),
            h('span', { text: 'Show retired models' }),
        ]);
        host.appendChild(filter);
        const list = h('div', { class: 'pa-model-list' });
        host.appendChild(list);
        let models = [];
        const render = function () {
            clear(list);
            const visible = models.filter(function (model) {
                return filter.querySelector('input').checked || model.active;
            });
            if (!visible.length) {
                list.appendChild(h('p', { class: 'pa-muted', text: 'No model matches.' }));
                return;
            }
            visible.forEach(function (model) {
                const ready = model.active;
                const detail = h('div', { class: 'pa-model-detail', hidden: true });
                const card = h('article', { class: 'pa-model-card' + (ready ? '' : ' is-retired') }, [
                    h('div', { class: 'pa-model-head' }, [
                        h('strong', { text: model.short_name || model.name }),
                        h('span', { class: 'pa-badge ' + (ready ? '' : 'is-off'), text: ready ? 'active' : 'retired' }),
                    ]),
                    h('p', { class: 'pa-model-task', text: (model.task || '').replace(/_/g, ' ') + (model.output_extension ? ' → ' + model.output_extension : '') }),
                    h('p', { class: 'pa-tool-desc', text: model.description || '' }),
                    h('div', { class: 'pa-model-kinds' }, (model.accepts_labels || []).map(function (label) {
                        return h('span', { class: 'pa-kind', text: label });
                    })),
                    h('div', { class: 'pa-model-actions' }, [
                        button('Ask Copilot', 'pa-btn pa-btn-sm', function () {
                            state.stageEls.input.value = 'I want to use ' + (model.short_name || model.name) +
                                '. Ask me for the project and the ' + ((model.accepts_labels || ['input'])[0] || 'input') +
                                ', validate it, and then call propose_job so I can confirm the run.';
                            setTab('chat');
                            focusComposer();
                        }, 'spark'),
                        button('Schema', 'pa-btn pa-btn-sm', async function () {
                            detail.hidden = !detail.hidden;
                            if (!detail.hidden) {
                                detail.textContent = 'Loading…';
                                try {
                                    const response = await api('POST', '/tools/model_input_schema/run', {
                                        arguments: { model_id: model.id }, context: currentContext(),
                                    });
                                    detail.textContent = JSON.stringify(response.result, null, 2);
                                } catch (err) { detail.textContent = err.message; }
                            }
                        }),
                        button('Wizard', 'pa-btn pa-btn-sm', function () {
                            handleAction({ type: 'open_view', view: 'submit-job' });
                        }),
                    ]),
                    detail,
                ]);
                if (!ready && model.replacement) {
                    card.appendChild(h('p', { class: 'pa-muted', text: 'Replacement: ' + model.replacement }));
                }
                list.appendChild(card);
            });
        };
        filter.querySelector('input').addEventListener('change', render);
        list.appendChild(h('p', { class: 'pa-muted', text: 'Loading models…' }));
        api('GET', '/model-catalog').then(function (data) {
            models = data.models || [];
            render();
        }).catch(function (err) { clear(list); list.appendChild(h('p', { class: 'pa-error', text: err.message })); });
    }

    function renderToolsPanel(host) {
        clear(host);
        if (!state.tools.length) {
            host.appendChild(h('p', { class: 'pa-muted', text: 'Loading tools…' }));
            loadTools().then(function () { renderToolsPanel(host); }).catch(function (err) { showError(err.message); });
            return;
        }
        const summary = state.toolSummary || {};
        const head = h('div', { class: 'pa-panel-head' }, [
            h('div', {}, [
                h('h2', { text: 'Tool catalog' }),
                h('p', { class: 'pa-muted', text: (summary.count || state.tools.length) + ' tools · ' + (summary.actions || 0) + ' actions · read-only' }),
            ]),
            button('', 'pa-icon-btn', function () {
                loadTools().then(function () { renderToolsPanel(host); });
            }, 'refresh'),
        ]);
        host.appendChild(head);
        const filters = h('div', { class: 'pa-filters' });
        const search = h('input', { type: 'search', placeholder: 'Filter tools…', class: 'pa-filter-input', 'aria-label': 'Filter tools' });
        const chips = h('div', { class: 'pa-chips' });
        let filter = 'all';
        const render = function () {
            const list = host.querySelector('.pa-tool-groups');
            if (!list) return;
            clear(list);
            const needle = search.value.toLowerCase().trim();
            const groups = {};
            state.tools.forEach(function (tool) {
                if (filter === 'actions' && !tool.action) return;
                if (filter === 'read' && (tool.action || tool.network)) return;
                if (filter === 'web' && !tool.network) return;
                if (filter === 'models' && tool.category !== 'Models') return;
                if (filter === 'bio' && tool.category !== 'Bio') return;
                if (filter === 'run' && tool.category !== 'Run') return;
                if (filter === '3d' && tool.category !== '3D') return;
                if (tool.network && tool.available === false) return;
                if (needle && (tool.name + ' ' + tool.description + ' ' + tool.category).toLowerCase().indexOf(needle) < 0) return;
                (groups[tool.category] = groups[tool.category] || []).push(tool);
            });
            Object.keys(groups).sort().forEach(function (category) {
                const group = h('section', { class: 'pa-tool-group' }, [
                    h('h3', { text: category + ' · ' + groups[category].length }),
                ]);
                groups[category].forEach(function (tool) {
                    const bodyHost = h('div', { class: 'pa-tool-body', hidden: true });
                    const card = h('article', { class: 'pa-tool' }, [
                        h('div', { class: 'pa-tool-title-row' }, [
                            h('span', { class: 'pa-tool-name', text: tool.name }),
                            tool.action ? h('span', { class: 'pa-badge', text: 'action' }) : null,
                            tool.network ? h('span', { class: 'pa-badge is-web', text: 'web' }) : null,
                            h('button', { type: 'button', class: 'pa-icon-btn', 'aria-label': 'Test ' + tool.name,
                                onclick: function () {
                                    bodyHost.hidden = !bodyHost.hidden;
                                    if (!bodyHost.hidden) renderToolTest(tool, bodyHost);
                                } }, [icon('chevron', 16)]),
                        ]),
                        h('p', { class: 'pa-tool-desc', text: tool.description }),
                        bodyHost,
                    ]);
                    group.appendChild(card);
                });
                list.appendChild(group);
            });
            if (!list.children.length) list.appendChild(h('p', { class: 'pa-muted', text: 'No tool matches this filter.' }));
        };
        [['all', 'All'], ['models', 'Models'], ['bio', 'Bio'], ['3d', '3D'], ['run', 'Run'],
         ['read', 'Read'], ['actions', 'Actions'], ['web', 'Web']].forEach(function (item) {
            const chip = button(item[1], 'pa-chip' + (filter === item[0] ? ' is-active' : ''), function () {
                filter = item[0];
                chips.querySelectorAll('.pa-chip').forEach(function (node) { node.classList.remove('is-active'); });
                chip.classList.add('is-active');
                render();
            });
            chips.appendChild(chip);
        });
        search.addEventListener('input', render);
        filters.appendChild(search);
        filters.appendChild(chips);
        host.appendChild(filters);
        host.appendChild(h('div', { class: 'pa-tool-groups' }));
        render();
    }

    // ---------------------------------------------------------------------
    // context
    // ---------------------------------------------------------------------
    function contextLines(context) {
        const out = [];
        if (!context) return out;
        if (context.route) out.push(['View', context.route]);
        if (context.title) out.push(['Title', context.title]);
        if (context.entity) out.push(['Open', context.entity.type + (context.entity.id != null ? ' #' + context.entity.id : '') + (context.entity.label ? ' — ' + context.entity.label : '')]);
        if (context.selection && context.selection.length) {
            out.push(['Selected', context.selection.map(function (item) {
                return item.type + ' #' + item.id + (item.label ? ' — ' + item.label : '');
            }).join(', ')]);
        }
        if (context.settings) {
            Object.keys(context.settings).forEach(function (key) { out.push([key, String(context.settings[key])]); });
        }
        (context.facts || []).forEach(function (fact, index) { out.push(['Fact ' + (index + 1), fact]); });
        return out;
    }


    function renderViewerCard(host, context) {
        const viewer = context && context.viewer;
        const attached = !!(viewer && viewer.attached);
        host.appendChild(h('h3', { class: 'pa-section-title', text: 'Live 3D / sequence' }));
        const card = h('div', { class: 'pa-context-card pa-viewer-card' });
        if (!attached) {
            card.appendChild(h('p', { class: 'pa-muted', text: 'Open a structure in the 3D visualizer or a project. Copilot will attach the full structure and sequence automatically.' }));
        } else {
            const rows = [
                ['Structure', viewer.name || 'Live structure'],
                ['Format', (viewer.format || 'pdb').toUpperCase()],
                ['Size', (viewer.structure_chars || 0).toLocaleString() + ' chars'],
                ['Chains', (viewer.chains || []).map(function (chain) { return chain.chain + ' (' + chain.length + ')'; }).join(', ') || '—'],
                ['Selection', (viewer.selection || []).map(function (item) { return item.chain + item.resi + (item.resname ? ' ' + item.resname : ''); }).join(', ') || 'none'],
                ['Ligand', viewer.ligand || 'none'],
            ];
            if (viewer.job_id) rows.push(['Job', viewer.job_id]);
            rows.forEach(function (pair) {
                card.appendChild(h('div', { class: 'pa-context-row' }, [
                    h('span', { class: 'pa-context-key', text: pair[0] }),
                    h('span', { class: 'pa-context-value', text: String(pair[1]) }),
                ]));
            });
        }
        const attach = h('input', { type: 'checkbox', checked: window.PhonosAgentContext ? window.PhonosAgentContext.viewerAttached() : true });
        attach.addEventListener('change', function () {
            if (window.PhonosAgentContext) window.PhonosAgentContext.setViewerAttach(attach.checked);
            if (!attach.checked) {
                api('DELETE', '/viewer-context').catch(function () { /* ignore */ });
            } else if (window.PhonosAgentContext) {
                window.PhonosAgentContext.publishViewer();
            }
            state.context = currentContext();
            renderContextPanel(host);
        });
        card.appendChild(h('label', { class: 'pa-check' }, [attach, h('span', { text: 'Send full structure + sequence to Copilot' })]));
        host.appendChild(card);
        const actions = h('div', { class: 'pa-viewer-actions' }, [
            button('Refresh snapshot', 'pa-btn', function () {
                if (window.PhonosAgentContext) window.PhonosAgentContext.publishViewer();
                state.context = currentContext();
                renderContextPanel(host);
            }, 'refresh'),
            button('Ask about this structure', 'pa-btn', function () {
                if (state.stageEls.input) {
                    state.stageEls.input.value = 'Look at the structure currently open in the 3D viewer. Summarize its chains, ligands and any selected residues, and suggest what to check next.';
                    setTab('chat');
                    focusComposer();
                }
            }, 'spark'),
        ]);
        host.appendChild(actions);
    }

    function renderContextPanel(host) {
        clear(host);
        const ctx = state.context || currentContext();
        host.appendChild(h('div', { class: 'pa-panel-head' }, [
            h('div', {}, [h('h2', { text: 'Current context' }),
                h('p', { class: 'pa-muted', text: 'Sent with every message; the server sanitises it again.' })]),
            button('', 'pa-icon-btn', function () {
                state.context = currentContext();
                renderContextPanel(host);
            }, 'refresh'),
        ]));
        const card = h('div', { class: 'pa-context-card' });
        contextLines(ctx).forEach(function (pair) {
            card.appendChild(h('div', { class: 'pa-context-row' }, [
                h('span', { class: 'pa-context-key', text: pair[0] }),
                h('span', { class: 'pa-context-value', text: pair[1] }),
            ]));
        });
        if (!card.children.length) card.appendChild(h('p', { class: 'pa-muted', text: 'No page context reported yet.' }));
        host.appendChild(card);
        renderViewerCard(host, ctx);
        const suggestions = (ctx && ctx.suggestions) || [];
        if (suggestions.length) {
            host.appendChild(h('h3', { class: 'pa-section-title', text: 'Start here' }));
            const list = h('div', { class: 'pa-suggestions pa-suggestions-stack' });
            suggestions.forEach(function (item) {
                const node = button('', 'pa-suggestion', function () {
                    if (state.stageEls.input) {
                        state.stageEls.input.value = item.text;
                        setTab('chat');
                        focusComposer();
                    }
                });
                node.appendChild(h('strong', { text: item.title || 'Ask' }));
                node.appendChild(h('span', { text: item.text }));
                list.appendChild(node);
            });
            host.appendChild(list);
        }
        const raw = h('details', { class: 'pa-raw-context' }, [
            h('summary', { text: 'JSON sent to the server' }),
            h('pre', { text: JSON.stringify(ctx, null, 2) }),
        ]);
        host.appendChild(raw);
    }

    // ---------------------------------------------------------------------
    // stats
    // ---------------------------------------------------------------------
    async function renderStatsPanel(host) {
        clear(host);
        const head = h('div', { class: 'pa-panel-head' }, [
            h('div', {}, [h('h2', { text: 'Usage' }), h('p', { class: 'pa-muted', text: 'Provider-reported tokens and cost only; nothing is estimated.' })]),
        ]);
        const days = h('select', { class: 'pa-select', 'aria-label': 'Period' }, [
            h('option', { value: '7', text: '7 days' }),
            h('option', { value: '30', text: '30 days', selected: true }),
            h('option', { value: '90', text: '90 days' }),
            h('option', { value: '365', text: '1 year' }),
            h('option', { value: '0', text: 'All time' }),
        ]);
        head.appendChild(days);
        host.appendChild(head);
        const content = h('div', { class: 'pa-stats' });
        host.appendChild(content);
        const load = async function () {
            clear(content);
            content.appendChild(h('p', { class: 'pa-muted', text: 'Loading…' }));
            try {
                const data = await api('GET', '/stats?days=' + days.value);
                clear(content);
                const totals = data.totals || {};
                const cards = h('div', { class: 'pa-stat-grid' });
                [['Rounds', totals.rounds], ['Input tokens', totals.input_tokens], ['Output tokens', totals.output_tokens],
                 ['Total tokens', totals.total_tokens], ['Reported cost', totals.cost]].forEach(function (pair) {
                    cards.appendChild(h('div', { class: 'pa-stat-card' }, [
                        h('span', { class: 'pa-stat-label', text: pair[0] }),
                        h('strong', { text: String(pair[1] == null ? 0 : pair[1]) }),
                    ]));
                });
                content.appendChild(cards);
                const models = data.by_model || [];
                if (models.length) {
                    const table = h('table', { class: 'pa-table' }, [
                        h('thead', {}, [h('tr', {}, [h('th', { text: 'Model' }), h('th', { text: 'Rounds' }), h('th', { text: 'Tokens' }), h('th', { text: 'Cost' })])]),
                    ]);
                    const tbody = h('tbody');
                    models.forEach(function (row) {
                        tbody.appendChild(h('tr', {}, [
                            h('td', { text: row.model || 'unknown' }),
                            h('td', { text: String(row.rounds || 0) }),
                            h('td', { text: String(row.total_tokens || 0) }),
                            h('td', { text: String(row.cost || 0) }),
                        ]));
                    });
                    table.appendChild(tbody);
                    content.appendChild(table);
                }
                const daysRows = data.by_day || [];
                if (daysRows.length) {
                    const max = Math.max.apply(null, daysRows.map(function (row) { return row.tokens || 0; }).concat([1]));
                    const chart = h('div', { class: 'pa-chart' });
                    daysRows.forEach(function (row) {
                        const bar = h('div', { class: 'pa-chart-bar', title: row.day + ': ' + row.tokens + ' tokens' });
                        bar.style.height = Math.max(2, Math.round((row.tokens / max) * 100)) + '%';
                        chart.appendChild(bar);
                    });
                    content.appendChild(h('h3', { class: 'pa-section-title', text: 'Tokens per day' }));
                    content.appendChild(chart);
                }
            } catch (err) {
                clear(content);
                content.appendChild(h('p', { class: 'pa-error', text: err.message }));
            }
        };
        days.addEventListener('change', load);
        load();
    }

    // ---------------------------------------------------------------------
    // settings
    // ---------------------------------------------------------------------
    function field(label, input, hint) {
        const wrap = h('label', { class: 'pa-field' }, [h('span', { class: 'pa-field-label', text: label })]);
        wrap.appendChild(input);
        if (hint) wrap.appendChild(h('span', { class: 'pa-field-hint', text: hint }));
        return wrap;
    }

    function keySourceText(settings) {
        const src = settings.api_key_source;
        const hint = settings.api_key_hint ? ' (' + settings.api_key_hint + ')' : '';
        if (src === 'keyless') return 'Local endpoint: no key needed.';
        if (src === 'database') return 'Using the key stored on this endpoint' + hint + '.';
        if (src === 'vault') return 'Using the ' + (settings.key_provider_label || 'provider') + ' key from API keys' + hint + '.';
        if (src === 'environment') return 'Using a key from the server environment' + hint + '.';
        return settings.key_provider
            ? 'No key yet: add your ' + (settings.key_provider_label || settings.key_provider) + ' key under API keys below.'
            : 'No key yet: paste one under “Endpoint key” (or use a local, keyless server).';
    }

    function modelLabel(model) {
        const bits = [model.id];
        if (model.name && model.name !== model.id) bits.push('· ' + model.name);
        if (model.context) bits.push('· ' + Math.round(model.context / 1000) + 'k ctx');
        if (model.tools === false) bits.push('· no tools');
        return bits.join(' ');
    }

    function section(title, subtitle) {
        const node = h('section', { class: 'pa-settings-section' });
        node.appendChild(h('h3', { text: title }));
        if (subtitle) node.appendChild(h('p', { class: 'pa-muted', text: subtitle }));
        return node;
    }

    function renderSettingsPanel(host) {
        clear(host);
        const config = state.config;
        if (!config) {
            host.appendChild(h('p', { class: 'pa-muted', text: 'Loading settings…' }));
            loadConfig().then(function () { renderSettingsPanel(host); }).catch(function (err) { showError(err.message); });
            return;
        }
        const settings = config.settings || {};
        const isAdmin = !!(config.user && config.user.is_admin);
        host.appendChild(h('div', { class: 'pa-panel-head' }, [
            h('div', {}, [h('h2', { text: 'Copilot settings' }),
                h('p', { class: 'pa-muted', text: isAdmin
                    ? 'Choose a provider and model, add API keys, and tune the harness. Keys are sealed on the server and never shown again.'
                    : 'Only an administrator can change the provider, keys and harness.' })]),
        ]));
        if (settings.env_locked) {
            host.appendChild(h('div', { class: 'pa-notice', text: 'PHONOS_AGENT_BASE_URL / PHONOS_AGENT_API_KEY is set in the server environment; those values win over this form.' }));
        }
        host.appendChild(renderEnableCard());
        host.appendChild(renderProviderSection(host));
        if (isAdmin) host.appendChild(renderKeysSection(host));
        host.appendChild(renderHarnessSection());
        host.appendChild(renderProfilesSection());
        host.appendChild(renderCoworkSettings());
        host.appendChild(renderConnectionsSection());
    }

    // -- provider & model --------------------------------------------------
    function renderProviderSection(host) {
        const config = state.config || {};
        const settings = config.settings || {};
        const isAdmin = !!(config.user && config.user.is_admin);
        const node = section('Provider & model', 'The main endpoint every chat uses unless it picks another endpoint profile.');
        const form = h('form', { class: 'pa-settings-form' });
        form.addEventListener('submit', function (event) { event.preventDefault(); });
        let providerLabel = settings.provider_label || '';

        const presets = h('select', { class: 'pa-select', disabled: !isAdmin });
        presets.appendChild(h('option', { value: '', text: 'Custom endpoint' }));
        (config.presets || []).forEach(function (preset) {
            presets.appendChild(h('option', { value: preset.id, text: preset.label }));
        });
        const match = (config.presets || []).find(function (preset) { return preset.base_url && preset.base_url === settings.base_url; });
        presets.value = match ? match.id : '';
        const baseUrl = h('input', { type: 'url', value: settings.base_url || '', disabled: !isAdmin, placeholder: 'https://…/v1' });
        const modelsUrl = h('input', { type: 'url', value: settings.models_url || '', disabled: !isAdmin, placeholder: 'default: <base URL>/models' });
        const keyStatus = h('p', { class: 'pa-key-status' + (settings.api_key_set ? '' : ' is-warn'), text: keySourceText(settings) });
        const endpointKey = h('input', { type: 'password', autocomplete: 'off', disabled: !isAdmin,
            placeholder: settings.main_key_stored ? 'A key is stored on this endpoint – leave empty to keep it' : 'Optional – overrides the provider key from API keys' });

        // model chooser: search box + list + custom id
        let chosen = state.pendingModelSetting || settings.model || '';
        let showAll = false;
        const modelSearch = h('input', { type: 'search', class: 'pa-model-search', placeholder: 'Search models…', disabled: !isAdmin });
        const modelSelect = h('select', { class: 'pa-select pa-model-select', size: '7', disabled: !isAdmin, 'aria-label': 'Model' });
        const modelCustom = h('input', { type: 'text', placeholder: 'or type a model id', value: chosen, disabled: !isAdmin });
        const modelMeta = h('div', { class: 'pa-muted pa-model-meta' });
        const allToggle = h('input', { type: 'checkbox', disabled: !isAdmin });
        const fillModels = function () {
            clear(modelSelect);
            const term = modelSearch.value.trim().toLowerCase();
            const list = (state.settingsModels || []).filter(function (m) {
                return !term || m.id.toLowerCase().indexOf(term) >= 0 || String(m.name || '').toLowerCase().indexOf(term) >= 0;
            });
            list.slice(0, 500).forEach(function (m) { modelSelect.appendChild(h('option', { value: m.id, text: modelLabel(m) })); });
            if (chosen && list.some(function (m) { return m.id === chosen; })) modelSelect.value = chosen;
            const info = state.settingsModelsInfo || {};
            if (state.settingsModelsError) modelMeta.textContent = state.settingsModelsError;
            else if (!(state.settingsModels || []).length) modelMeta.textContent = 'No models loaded yet. Save the endpoint and its key, then press “Load models”.';
            else modelMeta.textContent = (state.settingsModels || []).length + ' models' + (info.hidden ? ' (' + info.hidden + ' non-chat hidden)' : '') + (term ? ' · ' + list.length + ' match' : '') + (chosen ? ' · selected: ' + chosen : '');
        };
        const loadSettingsModels = async function (refresh) {
            modelMeta.textContent = 'Loading models…';
            state.settingsModelsError = '';
            try {
                const params = new URLSearchParams();
                if (refresh) params.set('refresh', '1');
                if (showAll) params.set('all', '1');
                const data = await api('GET', '/models' + (params.toString() ? '?' + params : ''));
                state.settingsModels = data.models || [];
                state.settingsModelsInfo = data;
            } catch (err) {
                state.settingsModels = [];
                state.settingsModelsError = err.message;
            }
            fillModels();
        };
        modelSearch.addEventListener('input', fillModels);
        modelSelect.addEventListener('change', function () { chosen = modelSelect.value; modelCustom.value = chosen; fillModels(); });
        modelCustom.addEventListener('input', function () { chosen = modelCustom.value.trim(); });
        allToggle.addEventListener('change', function () { showAll = allToggle.checked; loadSettingsModels(true); });

        presets.addEventListener('change', function () {
            const preset = (config.presets || []).find(function (item) { return item.id === presets.value; });
            if (!preset) return;
            baseUrl.value = preset.base_url || '';
            modelsUrl.value = preset.models_url || '';
            lastBase = baseUrl.value.replace(/\/+$/, '');
            providerLabel = preset.label || providerLabel;
            chosen = preset.model || '';
            modelCustom.value = chosen;
            state.settingsModels = [];
            state.settingsModelsError = '';
            const keyRow = (config.keys || []).find(function (k) { return k.id === preset.id; });
            keyStatus.className = 'pa-key-status' + (preset.keyless || (keyRow && keyRow.set) ? '' : ' is-warn');
            keyStatus.textContent = preset.keyless ? 'Local endpoint: no key needed. Save, then load models.'
                : (keyRow && keyRow.set ? 'A ' + preset.label + ' key is available (' + keyRow.source + '). Save, then load models.'
                    : 'Add your ' + preset.label + ' key under API keys below, then save.');
            modelMeta.textContent = 'Press Save to switch to ' + preset.label + ', then Load models.';
            clear(modelSelect);
        });

        // Editing the URL by hand: follow it with the provider label and a derived models URL.
        let lastBase = baseUrl.value.trim().replace(/\/+$/, '');
        baseUrl.addEventListener('input', function () {
            const base = baseUrl.value.trim().replace(/\/+$/, '');
            const preset = (config.presets || []).find(function (item) { return item.base_url === base; });
            presets.value = preset ? preset.id : '';
            if (preset) providerLabel = preset.label;
            else {
                try { providerLabel = 'Custom (' + new URL(base).host + ')'; } catch (err) { providerLabel = 'Custom endpoint'; }
            }
            const derived = !modelsUrl.value.trim() || modelsUrl.value.trim().replace(/\/+$/, '') === lastBase + '/models'
                || (config.presets || []).some(function (item) { return item.models_url === modelsUrl.value.trim(); });
            if (derived) modelsUrl.value = preset ? preset.models_url : '';
            lastBase = base;
        });
        form.appendChild(field('Provider', presets));
        form.appendChild(field('Base URL', baseUrl, 'Any OpenAI-compatible /v1 endpoint (local Ollama, LM Studio, vLLM, or a cloud API). api.anthropic.com uses the native Messages API automatically.'));
        const advanced = h('details', { class: 'pa-advanced' }, [h('summary', { text: 'Advanced: models URL and endpoint key' })]);
        advanced.appendChild(field('Models URL', modelsUrl));
        advanced.appendChild(field('Endpoint key', endpointKey, 'Only needed for custom endpoints or to override the provider key.'));
        form.appendChild(advanced);
        form.appendChild(keyStatus);
        const modelField = h('div', { class: 'pa-field' }, [
            h('span', { class: 'pa-field-label', text: 'Model' }),
            h('div', { class: 'pa-model-tools' }, [modelSearch,
                button('Load models', 'pa-btn pa-btn-sm', function () { loadSettingsModels(true); }, 'refresh'),
                h('label', { class: 'pa-check pa-check-sm' }, [allToggle, h('span', { text: 'show non-chat' })])]),
            modelSelect, modelCustom, modelMeta,
        ]);
        form.appendChild(modelField);

        const status = h('div', { class: 'pa-settings-status', role: 'status' });
        const save = button('Save', 'pa-btn pa-btn-primary', async function () {
            const payload = { provider_label: providerLabel, base_url: baseUrl.value.trim(), models_url: modelsUrl.value.trim(), model: (modelCustom.value || chosen).trim() };
            if (endpointKey.value.trim()) payload.api_key = endpointKey.value.trim();
            status.textContent = 'Saving…';
            try {
                const data = await api('PUT', '/settings', payload);
                state.config.settings = data.settings;
                endpointKey.value = '';
                state.pendingModelSetting = '';
                await loadConfig();
                await loadModels(true);
                renderModelPicker();
                status.textContent = 'Saved.';
                renderSettingsPanel(host);
            } catch (err) { status.textContent = err.message; }
        }, 'check');
        const test = button('Test connection', 'pa-btn', async function () {
            status.textContent = 'Testing…';
            try {
                const data = await api('POST', '/provider/test', {});
                let text = 'Connected · ' + (data.kind === 'anthropic' ? 'Anthropic Messages API' : 'OpenAI-compatible') + ' · ' + data.models + ' models · key: ' + data.key_source;
                if (data.model_listed === false) text += ' · warning: the selected model “' + data.model + '” is not in the list';
                status.textContent = text;
            } catch (err) { status.textContent = err.message; }
        }, 'check');
        const clearKey = settings.main_key_stored ? button('Remove endpoint key', 'pa-btn pa-btn-danger', async function () {
            if (!window.confirm('Remove the key stored on the main endpoint? A provider key from API keys (if any) is used instead.')) return;
            try { await api('PUT', '/settings', { clear_api_key: true }); await loadConfig(); renderSettingsPanel(host); } catch (err) { status.textContent = err.message; }
        }, 'trash') : null;
        save.disabled = !isAdmin;
        test.disabled = !isAdmin;
        form.appendChild(h('div', { class: 'pa-settings-actions' }, [save, test, clearKey]));
        form.appendChild(status);
        node.appendChild(form);
        if (isAdmin) {
            if (state.settingsModels && state.settingsModels.length) fillModels();
            else if (settings.api_key_set) loadSettingsModels(false);
            else fillModels();
        } else {
            node.appendChild(h('p', { class: 'pa-muted', text: 'Current: ' + (settings.provider_label || settings.base_url || '') + ' · ' + (settings.model || 'no model') }));
        }
        return node;
    }

    // -- API keys ------------------------------------------------------------
    function renderKeysSection(host) {
        const config = state.config || {};
        const node = section('API keys', 'One key per cloud provider. Every endpoint on that provider (main endpoint, profiles, subagents) uses it unless the endpoint has its own key. Server environment variables are used when no key is stored here.');
        const list = h('div', { class: 'pa-key-list' });
        (config.keys || []).forEach(function (row) {
            const input = h('input', { type: 'password', autocomplete: 'off', placeholder: row.stored ? 'Stored (' + row.stored_hint + ') – paste to replace' : 'Paste ' + row.label + ' API key' });
            const status = h('span', { class: 'pa-muted pa-key-msg', role: 'status' });
            const badge = h('span', { class: 'pa-badge' + (row.set ? ' is-ok' : ' is-warn'),
                text: row.stored ? 'stored ' + row.stored_hint : (row.env ? 'env ' + row.env_var : 'not set') });
            const active = (config.settings || {}).key_provider === row.id;
            const save = button('Save', 'pa-btn pa-btn-sm pa-btn-primary', async function () {
                if (!input.value.trim()) { status.textContent = 'Paste a key first.'; return; }
                status.textContent = 'Saving…';
                try {
                    const data = await api('PUT', '/keys/' + encodeURIComponent(row.id), { api_key: input.value.trim() });
                    state.config.keys = data.keys;
                    state.config.settings = data.settings;
                    input.value = '';
                    if (active) { state.settingsModels = []; loadModels(true); }
                    renderSettingsPanel(host);
                } catch (err) { status.textContent = err.message; }
            }, 'check');
            const test = button('Test', 'pa-btn pa-btn-sm', async function () {
                status.textContent = 'Testing…';
                try {
                    const data = await api('POST', '/keys/' + encodeURIComponent(row.id) + '/test', input.value.trim() ? { api_key: input.value.trim() } : {});
                    status.textContent = 'OK · ' + data.models + ' models' + (data.sample && data.sample.length ? ' (e.g. ' + data.sample.slice(0, 3).join(', ') + ')' : '');
                } catch (err) { status.textContent = err.message; }
            });
            const remove = row.stored ? button('', 'pa-icon-btn is-danger', async function () {
                if (!window.confirm('Remove the stored ' + row.label + ' key?')) return;
                try {
                    const data = await api('DELETE', '/keys/' + encodeURIComponent(row.id));
                    state.config.keys = data.keys;
                    state.config.settings = data.settings;
                    renderSettingsPanel(host);
                } catch (err) { status.textContent = err.message; }
            }, 'trash') : null;
            if (remove) remove.setAttribute('aria-label', 'Remove ' + row.label + ' key');
            input.addEventListener('keydown', function (event) { if (event.key === 'Enter') { event.preventDefault(); save.click(); } });
            list.appendChild(h('div', { class: 'pa-key-row' + (active ? ' is-active' : '') }, [
                h('div', { class: 'pa-key-name' }, [h('strong', { text: row.label }), active ? h('span', { class: 'pa-badge', text: 'main endpoint' }) : null, badge]),
                h('div', { class: 'pa-key-input' }, [input, save, test, remove]),
                status,
            ]));
        });
        node.appendChild(list);
        return node;
    }

    // -- harness & tool calling ----------------------------------------------
    function renderHarnessSection() {
        const config = state.config || {};
        const settings = config.settings || {};
        const isAdmin = !!(config.user && config.user.is_admin);
        const node = section('Harness & tool calling', 'How the agent loop runs and the system instruction every chat starts from.');
        const toolMode = h('select', { class: 'pa-select', disabled: !isAdmin });
        [['auto', 'Auto – native tool calls, text protocol if the model has none'], ['native', 'Native function calling only'], ['text', 'Text protocol (for models without tool support)']]
            .forEach(function (pair) { toolMode.appendChild(h('option', { value: pair[0], text: pair[1] })); });
        toolMode.value = settings.tool_mode || 'auto';
        const maxSteps = h('input', { type: 'number', min: '1', max: '30', value: settings.max_steps || '10', disabled: !isAdmin });
        const maxTokens = h('input', { type: 'number', min: '256', max: '128000', step: '256', value: settings.max_tokens || '8192', disabled: !isAdmin });
        const temperature = h('input', { type: 'number', min: '0', max: '2', step: '0.1', value: settings.temperature || '0.2', disabled: !isAdmin });
        const timeout = h('input', { type: 'number', min: '15', max: '900', value: settings.timeout_s || '90', disabled: !isAdmin });
        const history = h('input', { type: 'number', min: '4', max: '100', value: settings.history_messages || '24', disabled: !isAdmin });
        const web = h('input', { type: 'checkbox', checked: !!settings.web_enabled, disabled: !isAdmin });
        const harness = h('textarea', { rows: '16', class: 'pa-harness-text', disabled: !isAdmin, spellcheck: 'false' });
        const operator = h('textarea', { rows: '4', disabled: !isAdmin, placeholder: 'Optional extra instruction for your team (house style, preferred tools, project conventions …).' });
        operator.value = settings.system_prompt || '';
        const harnessNote = h('p', { class: 'pa-muted', text: 'Loading the harness instruction…' });
        const preview = h('pre', { class: 'pa-prompt-preview', hidden: true });
        let defaultHarness = '';
        if (isAdmin) {
            api('GET', '/harness').then(function (data) {
                defaultHarness = data.default || '';
                harness.value = data.custom || data.default || '';
                harnessNote.textContent = (data.custom ? 'Customised harness instruction. ' : 'Shipped default harness instruction. ')
                    + 'Placeholders: ' + Object.keys(data.placeholders || {}).map(function (k) { return '{' + k + '}'; }).join(', ')
                    + '. The rules block (data integrity, safety, permissions) is always added after it.';
            }).catch(function (err) { harnessNote.textContent = err.message; });
        } else {
            harnessNote.textContent = 'Only administrators can view and change the harness instruction.';
            harness.hidden = true;
        }
        const status = h('div', { class: 'pa-settings-status', role: 'status' });
        const save = button('Save harness', 'pa-btn pa-btn-primary', async function () {
            status.textContent = 'Saving…';
            const text = harness.value.trim();
            try {
                const data = await api('PUT', '/settings', {
                    tool_mode: toolMode.value, max_steps: maxSteps.value, max_tokens: maxTokens.value,
                    temperature: temperature.value, timeout_s: timeout.value, history_messages: history.value,
                    web_enabled: web.checked, system_prompt: operator.value,
                    harness_prompt: text === defaultHarness.trim() ? '' : text,
                });
                state.config.settings = data.settings;
                status.textContent = 'Saved. New turns use it right away.';
                if (!preview.hidden) previewBtn.click();
            } catch (err) { status.textContent = err.message; }
        }, 'check');
        const reset = button('Reset to default', 'pa-btn', function () {
            if (!defaultHarness) return;
            harness.value = defaultHarness;
            status.textContent = 'Default restored in the editor – press Save harness to apply.';
        }, 'undo');
        const previewBtn = button('Preview system prompt', 'pa-btn', async function () {
            preview.hidden = false;
            preview.textContent = 'Building…';
            try {
                const data = await api('GET', '/harness' + (state.chat ? '?chat=' + state.chat.id : ''));
                preview.textContent = data.preview + '\n\n— ' + data.preview_chars + ' characters · ' + data.tools + ' tools offered —';
            } catch (err) { preview.textContent = err.message; }
        }, 'file');
        [save, reset, previewBtn].forEach(function (b) { b.disabled = !isAdmin; });
        node.appendChild(h('div', { class: 'pa-settings-form' }, [
            field('Tool calling', toolMode, 'Auto detects endpoints that reject native tools (many local models) and describes the tools in the prompt instead.'),
            h('div', { class: 'pa-field-row' }, [field('Max tool steps per turn', maxSteps), field('Max output tokens', maxTokens)]),
            h('div', { class: 'pa-field-row' }, [field('Temperature', temperature), field('Timeout (s)', timeout)]),
            h('div', { class: 'pa-field-row' }, [field('History messages', history), h('div')]),
            h('label', { class: 'pa-check' }, [web, h('span', { text: 'Allow public web search and page fetch tools' })]),
            h('div', { class: 'pa-field' }, [h('span', { class: 'pa-field-label', text: 'Harness instruction (system prompt)' }), harness, harnessNote]),
            field('Operator instruction', operator, 'Appended after the rules; it cannot override them.'),
            h('div', { class: 'pa-settings-actions' }, [save, reset, previewBtn]),
            status,
            preview,
        ]));
        return node;
    }

    function renderEnableCard() {
        const config = state.config || {};
        const settings = config.settings || {};
        const isAdmin = config.user && config.user.is_admin;
        const card = h('div', { class: 'pa-enable-card' + (settings.enabled ? ' is-on' : '') });
        const status = h('span', { class: 'pa-muted' });
        const toggle = h('input', { type: 'checkbox', checked: !!settings.enabled, disabled: !isAdmin || settings.enabled_source === 'environment' });
        toggle.addEventListener('change', async function () {
            status.textContent = 'Saving…';
            try {
                const data = await api('POST', '/enabled', { enabled: toggle.checked });
                state.config.settings.enabled = data.enabled;
                card.classList.toggle('is-on', !!data.enabled);
                status.textContent = data.enabled ? 'Copilot is on for every signed-in user.' : 'Copilot is off: only administrators can open it.';
                renderDisabledBanner();
            } catch (err) { status.textContent = err.message; toggle.checked = !toggle.checked; }
        });
        card.appendChild(h('label', { class: 'pa-check pa-enable-toggle' }, [toggle, h('strong', { text: 'Enable Copilot for all users' })]));
        card.appendChild(h('p', { class: 'pa-muted', text: settings.enabled_source === 'environment'
            ? 'Set by ENABLE_COPILOT in the server environment.'
            : 'Off by default. While off, only administrators see the Copilot tab (to set it up).' }));
        card.appendChild(status);
        return card;
    }

    function renderProfilesSection() {
        const config = state.config || {};
        const isAdmin = config.user && config.user.is_admin;
        const section = h('section', { class: 'pa-settings-section' });
        section.appendChild(h('h3', { text: 'Endpoint profiles' }));
        section.appendChild(h('p', { class: 'pa-muted', text: 'Add more OpenAI-compatible endpoints (local Ollama / LM Studio / vLLM on this machine or the LAN, OpenRouter, Groq, Gemini, OpenAI, Anthropic …). Each chat picks one in the composer; subagents can use a separate, faster one.' }));
        const list = h('div', { class: 'pa-profile-list' });
        (config.profiles || []).forEach(function (profile) {
            const row = h('div', { class: 'pa-profile-row' }, [
                h('div', {}, [
                    h('strong', { text: profile.label || profile.id }),
                    h('div', { class: 'pa-muted', text: (profile.base_url || '') + ' · ' + (profile.model || 'no default model') + (profile.fast_model ? ' · fast: ' + profile.fast_model : '') }),
                ]),
                h('span', { class: 'pa-badge' + (profile.api_key_set ? '' : ' is-warn'), text: profile.api_key_set ? (profile.api_key_source === 'keyless' ? 'keyless' : 'key: ' + profile.api_key_source) : 'no key' }),
            ]);
            const status = h('span', { class: 'pa-muted' });
            const actions = h('div', { class: 'pa-profile-actions' }, [
                button('Test', 'pa-btn pa-btn-sm', async function () {
                    status.textContent = 'Testing…';
                    try { const data = await api('POST', '/profiles/' + encodeURIComponent(profile.id) + '/test', {}); status.textContent = 'OK · ' + data.models + ' models'; }
                    catch (err) { status.textContent = err.message; }
                }, 'check'),
                !profile.main ? button('Edit', 'pa-btn pa-btn-sm', function () { openProfileForm(profile); }) : null,
                !profile.main ? button('Delete', 'pa-btn pa-btn-sm pa-btn-danger', async function () {
                    if (!window.confirm('Delete the endpoint profile "' + (profile.label || profile.id) + '"?')) return;
                    try { const data = await api('DELETE', '/profiles/' + encodeURIComponent(profile.id)); state.config.profiles = data.profiles; refreshSettings(); }
                    catch (err) { status.textContent = err.message; }
                }, 'trash') : null,
                status,
            ]);
            if (isAdmin) row.appendChild(actions);
            list.appendChild(row);
        });
        section.appendChild(list);
        const formHost = h('div', { class: 'pa-profile-form-host' });
        section.appendChild(formHost);
        if (isAdmin) section.appendChild(button('Add endpoint', 'pa-btn', function () { openProfileForm(null); }, 'plus'));

        function openProfileForm(profile) {
            clear(formHost);
            const presets = h('select', { class: 'pa-select' });
            presets.appendChild(h('option', { value: '', text: 'Start from a preset…' }));
            (config.presets || []).forEach(function (preset) { presets.appendChild(h('option', { value: preset.id, text: preset.label })); });
            const id = h('input', { type: 'text', placeholder: 'id, e.g. local-ollama', value: profile ? profile.id : '', disabled: !!profile });
            const label = h('input', { type: 'text', placeholder: 'Label', value: profile ? profile.label : '' });
            const baseUrl = h('input', { type: 'url', placeholder: 'http://127.0.0.1:11434/v1', value: profile ? profile.base_url : '' });
            const modelsUrl = h('input', { type: 'url', placeholder: 'optional, default <base>/models', value: profile ? profile.models_url : '' });
            const model = h('input', { type: 'text', placeholder: 'default model id', value: profile ? profile.model : '' });
            const fastModel = h('input', { type: 'text', placeholder: 'fast model for subagents (optional)', value: profile ? profile.fast_model : '' });
            const key = h('input', { type: 'password', autocomplete: 'off', placeholder: profile && profile.api_key_source === 'database' ? 'Key is set — leave empty to keep' : 'Optional: empty uses the provider key from API keys (or none for local)' });
            const status = h('span', { class: 'pa-muted' });
            presets.addEventListener('change', function () {
                const preset = (config.presets || []).find(function (p) { return p.id === presets.value; });
                if (!preset) return;
                if (!profile) id.value = preset.id;
                label.value = preset.label;
                baseUrl.value = preset.base_url;
                modelsUrl.value = preset.models_url;
                model.value = preset.model;
            });
            const form = h('div', { class: 'pa-settings-form pa-profile-form' }, [
                field('Preset', presets),
                h('div', { class: 'pa-field-row' }, [field('Id', id), field('Label', label)]),
                field('Base URL', baseUrl, 'Any OpenAI-compatible /v1 endpoint.'),
                field('Models URL', modelsUrl),
                h('div', { class: 'pa-field-row' }, [field('Model', model), field('Fast model', fastModel)]),
                field('API key', key, 'Sealed on the server and never shown again.'),
                h('div', { class: 'pa-settings-actions' }, [
                    button('Save endpoint', 'pa-btn pa-btn-primary', async function () {
                        status.textContent = 'Saving…';
                        const payload = { id: id.value, label: label.value, base_url: baseUrl.value, models_url: modelsUrl.value, model: model.value, fast_model: fastModel.value };
                        if (key.value.trim()) payload.api_key = key.value.trim();
                        try {
                            const data = await api('POST', '/profiles', payload);
                            state.config.profiles = data.profiles;
                            refreshSettings();
                        } catch (err) { status.textContent = err.message; }
                    }, 'check'),
                    button('Cancel', 'pa-btn', function () { clear(formHost); }),
                    status,
                ]),
            ]);
            formHost.appendChild(form);
        }
        return section;
    }

    function renderCoworkSettings() {
        const config = state.config || {};
        const settings = config.settings || {};
        const isAdmin = config.user && config.user.is_admin;
        const shell = config.shell || {};
        const section = h('section', { class: 'pa-settings-section' });
        section.appendChild(h('h3', { text: 'Agent behaviour' }));
        const subProfile = h('select', { class: 'pa-select', disabled: !isAdmin });
        subProfile.appendChild(h('option', { value: '', text: 'Same endpoint as the chat' }));
        (config.profiles || []).forEach(function (p) { subProfile.appendChild(h('option', { value: p.id, text: p.label || p.id })); });
        subProfile.value = settings.subagent_profile || '';
        const subModel = h('input', { type: 'text', value: settings.subagent_model || '', placeholder: 'empty = the profile\'s fast model, else the chat model', disabled: !isAdmin });
        const effort = h('select', { class: 'pa-select', disabled: !isAdmin });
        [['', 'Off / provider default'], ['low', 'Low'], ['medium', 'Medium'], ['high', 'High']].forEach(function (pair) { effort.appendChild(h('option', { value: pair[0], text: pair[1] })); });
        effort.value = settings.reasoning_effort || '';
        const shellOn = h('input', { type: 'checkbox', checked: settings.shell_enabled !== false, disabled: !isAdmin });
        const permission = h('select', { class: 'pa-select', disabled: !isAdmin });
        [['ask', 'Ask before every command (recommended)'], ['auto', 'Run commands without asking']].forEach(function (pair) { permission.appendChild(h('option', { value: pair[0], text: pair[1] })); });
        permission.value = settings.permission_default || 'ask';
        const contextChars = h('input', { type: 'number', min: '8000', max: '2000000', step: '1000', value: settings.context_chars || 160000, disabled: !isAdmin });
        const status = h('span', { class: 'pa-muted' });
        section.appendChild(h('div', { class: 'pa-settings-form' }, [
            h('div', { class: 'pa-field-row' }, [field('Subagent endpoint', subProfile), field('Subagent model', subModel)]),
            field('Default thinking effort', effort, 'Sent as reasoning_effort; endpoints that do not support it are retried without it.'),
            h('label', { class: 'pa-check' }, [shellOn, h('span', { text: 'Terminal tools: let Copilot run commands in the administrator\'s Phonos Shell container' })]),
            h('p', { class: 'pa-muted', text: shell.available ? 'Phonos Shell: available on this server.' : ('Phonos Shell: ' + (shell.reason || 'not available')) }),
            field('Default permission for commands', permission),
            field('Context budget (characters)', contextChars, 'Older turns are left out (tool calls and results stay paired) when a chat grows beyond this. ~4 characters ≈ 1 token.'),
            h('div', { class: 'pa-settings-actions' }, [
                button('Save', 'pa-btn pa-btn-primary', async function () {
                    status.textContent = 'Saving…';
                    try {
                        const data = await api('PUT', '/settings', {
                            subagent_profile: subProfile.value, subagent_model: subModel.value,
                            reasoning_effort: effort.value, shell_enabled: shellOn.checked, permission_default: permission.value,
                            context_chars: contextChars.value,
                        });
                        state.config.settings = data.settings;
                        status.textContent = 'Saved.';
                        renderPrefControls();
                    } catch (err) { status.textContent = err.message; }
                }, 'check'),
                status,
            ]),
        ]));
        return section;
    }

    async function refreshSettings() {
        await loadConfig();
        renderPrefControls();
        if (state.stageEls.panels && state.stageEls.panels.settings) renderSettingsPanel(state.stageEls.panels.settings);
    }

    function renderDisabledBanner() {
        const host = state.stageEls.banner;
        if (!host) return;
        clear(host);
        const config = state.config || {};
        const settings = config.settings || {};
        let dismissed = false;
        try { dismissed = sessionStorage.getItem('phonos-agent-banner-off') === '1'; } catch (err) { /* ignore */ }
        host.hidden = dismissed || !!settings.enabled || !(config.user && config.user.is_admin);
        if (host.hidden) return;
        host.appendChild(icon('warn', 16));
        host.appendChild(h('span', { text: 'Copilot is off for users; only administrators see it. Configure and test an endpoint, then switch it on.' }));
        host.appendChild(button('Open settings', 'pa-btn pa-btn-sm', function () { setTab('settings'); }));
        const dismiss = button('', 'pa-icon-btn', function () {
            try { sessionStorage.setItem('phonos-agent-banner-off', '1'); } catch (err) { /* ignore */ }
            host.hidden = true;
        }, 'close');
        dismiss.setAttribute('aria-label', 'Hide this notice');
        host.appendChild(dismiss);
    }

    // ---------------------------------------------------------------------
    // cowork: workspace (files the assistant may change) + change log
    // ---------------------------------------------------------------------
    function formatBytes(n) {
        n = Number(n || 0);
        if (n < 1024) return n + ' B';
        if (n < 1024 * 1024) return (n / 1024).toFixed(1) + ' KB';
        return (n / 1024 / 1024).toFixed(1) + ' MB';
    }

    function askAbout(text) {
        setTab('chat');
        if (state.stageEls.input) {
            state.stageEls.input.value = text;
            focusComposer();
        }
    }

    function openWorkspaceFile(path) {
        state.wsFile = { path: path };
        const parts = String(path || '').split('/');
        parts.pop();
        state.wsPath = parts.join('/');
        setTab('workspace');
    }

    async function renderWorkspacePanel(host) {
        clear(host);
        const wrap = h('div', { class: 'pa-ws' });
        host.appendChild(wrap);
        const head = h('div', { class: 'pa-panel-head' }, [
            h('div', {}, [
                h('h2', { text: currentProject() ? 'Project files · ' + currentProject().name + ' / copilot' : 'Personal workspace' }),
                h('p', { class: 'pa-muted', text: currentProject()
                    ? 'The project\'s copilot/ folder. Files Copilot writes here become project files (visible in the project\'s Files, usable as job inputs); every change is logged and can be undone. Chats are saved to chat/*.mxt, database imports to database-imports/.'
                    : 'Your private Copilot folder (no project selected). Pick a project in the sidebar to work on its models, outputs and databases.' }),
            ]),
        ]);
        wrap.appendChild(head);
        const toolbar = h('div', { class: 'pa-ws-toolbar' });
        const crumbs = h('div', { class: 'pa-ws-crumbs' });
        const usage = h('span', { class: 'pa-muted pa-ws-usage' });
        const fileInput = h('input', { type: 'file', multiple: true, hidden: true });
        fileInput.addEventListener('change', async function () {
            if (!fileInput.files || !fileInput.files.length) return;
            const form = new FormData();
            form.append('path', state.wsPath || '');
            Array.prototype.forEach.call(fileInput.files, function (f) { form.append('files', f); });
            try {
                if (projectQuery()) form.append('project_id', String((state.chat && state.chat.project_id) || state.projectId));
                const response = await fetch('/api/agent/workspace/upload', { method: 'POST', credentials: 'same-origin', headers: { 'X-CSRF-Token': CSRF }, body: form });
                const data = await response.json().catch(function () { return {}; });
                if (!response.ok) throw new Error(data.message || 'Upload failed');
            } catch (err) { showError(err.message); }
            fileInput.value = '';
            renderWorkspacePanel(host);
        });
        toolbar.appendChild(crumbs);
        toolbar.appendChild(h('div', { class: 'pa-ws-actions' }, [
            button('New file', 'pa-btn pa-btn-sm', async function () {
                const name = window.prompt('File name (e.g. analysis/plot.py)', (state.wsPath ? state.wsPath + '/' : '') + 'untitled.md');
                if (!name) return;
                try {
                    await api('PUT', '/workspace/file', projectPayload({ path: name, content: '' }));
                    openWorkspaceFile(name);
                } catch (err) { showError(err.message); }
            }, 'plus'),
            button('New folder', 'pa-btn pa-btn-sm', async function () {
                const name = window.prompt('Folder name', state.wsPath ? state.wsPath + '/' : '');
                if (!name) return;
                try { await api('POST', '/workspace/folder', projectPayload({ path: name })); state.wsPath = name.replace(/\/+$/, ''); renderWorkspacePanel(host); }
                catch (err) { showError(err.message); }
            }, 'folder'),
            button('Upload', 'pa-btn pa-btn-sm', function () { fileInput.click(); }, 'upload'),
            (state.config && state.config.shell && state.config.shell.available && window.PhonosShell)
                ? button('Terminal', 'pa-btn pa-btn-sm', function () { window.PhonosShell.open(); }, 'terminal') : null,
            button('', 'pa-icon-btn', function () { renderWorkspacePanel(host); }, 'refresh'),
            fileInput,
        ]));
        wrap.appendChild(toolbar);
        const body = h('div', { class: 'pa-ws-body' });
        const tree = h('div', { class: 'pa-ws-tree' });
        const editor = h('div', { class: 'pa-ws-editor' });
        body.appendChild(tree);
        body.appendChild(editor);
        wrap.appendChild(body);
        wrap.appendChild(usage);
        const changesHost = h('div', { class: 'pa-ws-changes' });
        wrap.appendChild(changesHost);

        // breadcrumbs
        const parts = (state.wsPath || '').split('/').filter(Boolean);
        crumbs.appendChild(button('workspace', 'pa-crumb', function () { state.wsPath = ''; renderWorkspacePanel(host); }, 'folder'));
        parts.forEach(function (part, index) {
            crumbs.appendChild(h('span', { class: 'pa-crumb-sep', text: '/' }));
            const target = parts.slice(0, index + 1).join('/');
            crumbs.appendChild(button(part, 'pa-crumb', function () { state.wsPath = target; renderWorkspacePanel(host); }));
        });
        try { localStorage.setItem('phonos-agent-ws-path', state.wsPath || ''); } catch (err) { /* ignore */ }

        let listing;
        try {
            listing = await api('GET', '/workspace?path=' + encodeURIComponent(state.wsPath || '') + projectQuery());
        } catch (err) {
            if (state.wsPath) { state.wsPath = ''; return renderWorkspacePanel(host); }
            tree.appendChild(h('p', { class: 'pa-muted', text: err.message }));
            return;
        }
        if (listing.usage) usage.textContent = listing.usage.files + ' files · ' + formatBytes(listing.usage.bytes) + ' of ' + formatBytes(listing.usage.limit_bytes);
        if (state.wsPath) {
            tree.appendChild(button('..', 'pa-ws-item is-dir', function () {
                state.wsPath = parts.slice(0, -1).join('/');
                renderWorkspacePanel(host);
            }, 'folder'));
        }
        if (!listing.entries.length) {
            tree.appendChild(h('p', { class: 'pa-muted pa-ws-empty', text: 'Empty. Ask Copilot to draft a script or report, upload files, or import a project file (“copy this file into my workspace”).' }));
        }
        listing.entries.forEach(function (entry) {
            const item = button('', 'pa-ws-item ' + (entry.type === 'dir' ? 'is-dir' : 'is-file') + (state.wsFile && state.wsFile.path === entry.path ? ' is-active' : ''), function () {
                if (entry.type === 'dir') { state.wsPath = entry.path; renderWorkspacePanel(host); }
                else { state.wsFile = { path: entry.path }; renderWorkspacePanel(host); }
            }, entry.type === 'dir' ? 'folder' : 'file');
            item.appendChild(h('span', { class: 'pa-ws-name', text: entry.name }));
            if (entry.type !== 'dir') item.appendChild(h('span', { class: 'pa-ws-size', text: formatBytes(entry.size) }));
            tree.appendChild(item);
        });

        // editor
        if (state.wsFile && state.wsFile.path) {
            renderWorkspaceEditor(editor, state.wsFile.path, function () { renderWorkspacePanel(host); });
        } else {
            editor.appendChild(h('div', { class: 'pa-ws-placeholder' }, [
                icon('folder', 28),
                h('p', { text: 'Select a file to view or edit it.' }),
                h('p', { class: 'pa-muted', text: state.config && state.config.shell && state.config.shell.available
                    ? 'This folder is ~/copilot in your Phonos Shell when Copilot runs a command; results sync back here.'
                    : 'Copilot drafts code and data here; download files or run them where you work.' }),
            ]));
        }
        renderChanges(changesHost, function () { renderWorkspacePanel(host); });
    }

    async function renderWorkspaceEditor(editor, path, refresh) {
        clear(editor);
        let data;
        try {
            data = await api('GET', '/workspace/file?path=' + encodeURIComponent(path) + projectQuery());
        } catch (err) {
            state.wsFile = null;
            editor.appendChild(h('p', { class: 'pa-muted', text: err.message }));
            return;
        }
        const download = h('a', { class: 'pa-btn pa-btn-sm', href: '/api/agent/workspace/file?download=1&path=' + encodeURIComponent(path) + projectQuery() }, [icon('download', 14), h('span', { text: 'Download' })]);
        const status = h('span', { class: 'pa-muted pa-ws-status' });
        const head = h('div', { class: 'pa-ws-editor-head' }, [
            h('code', { class: 'pa-ws-path', text: data.path }),
            h('span', { class: 'pa-muted', text: formatBytes(data.size) + (data.total_lines != null ? ' · ' + data.total_lines + ' lines' : '') }),
            status,
        ]);
        editor.appendChild(head);
        if (data.binary) {
            editor.appendChild(h('p', { class: 'pa-muted', text: 'Binary file — download it to open.' }));
            editor.appendChild(h('div', { class: 'pa-ws-editor-actions' }, [download]));
            return;
        }
        const area = h('textarea', { class: 'pa-ws-textarea', spellcheck: 'false', 'aria-label': 'File content' });
        area.value = data.content || '';
        if (data.truncated) status.textContent = 'Large file: only the beginning is shown; saving is disabled.';
        area.addEventListener('input', function () { status.textContent = 'Unsaved changes'; });
        area.addEventListener('keydown', function (event) {
            if ((event.ctrlKey || event.metaKey) && event.key === 's') { event.preventDefault(); save(); }
        });
        async function save() {
            if (data.truncated) return;
            status.textContent = 'Saving…';
            try {
                await api('PUT', '/workspace/file', projectPayload({ path: data.path, content: area.value }));
                status.textContent = 'Saved · undo is in Changes';
                const changes = editor.parentNode && editor.parentNode.parentNode && editor.parentNode.parentNode.querySelector('.pa-ws-changes');
                if (changes) renderChanges(changes, refresh);
            } catch (err) { status.textContent = err.message; }
        }
        editor.appendChild(area);
        const saveBtn = button('Save', 'pa-btn pa-btn-primary pa-btn-sm', save, 'save');
        saveBtn.disabled = !!data.truncated;
        editor.appendChild(h('div', { class: 'pa-ws-editor-actions' }, [
            saveBtn,
            download,
            button('Ask Copilot', 'pa-btn pa-btn-sm', function () {
                askAbout('Look at the workspace file ' + data.path + ' and ');
            }, 'spark'),
            button('Delete', 'pa-btn pa-btn-sm pa-btn-danger', async function () {
                if (!window.confirm('Delete ' + data.path + '? You can undo this in Changes.')) return;
                try { await api('DELETE', '/workspace/file', projectPayload({ path: data.path })); state.wsFile = null; refresh(); }
                catch (err) { showError(err.message); }
            }, 'trash'),
        ]));
    }

    async function renderChanges(host, refresh) {
        clear(host);
        let data;
        try { data = await api('GET', '/changes' + projectQuery('?')); } catch (err) { return; }
        const changes = data.changes || [];
        const details = h('details', { class: 'pa-changes', open: changes.length ? true : null });
        details.appendChild(h('summary', {}, [icon('undo', 14), h('strong', { text: 'Changes' }), h('span', { class: 'pa-muted', text: changes.length ? changes.length + ' recent' : 'none yet' })]));
        const table = h('div', { class: 'pa-changes-list' });
        changes.slice(0, 60).forEach(function (change) {
            const what = !change.before_exists ? 'created' : (!change.after_exists ? 'deleted' : 'changed');
            const row = h('div', { class: 'pa-change-row' + (change.reverted_at ? ' is-reverted' : '') }, [
                h('span', { class: 'pa-change-what is-' + what, text: what }),
                button(change.path, 'pa-link-btn pa-change-path', function () { if (change.after_exists) openWorkspaceFile(change.path); }),
                h('span', { class: 'pa-muted', text: (change.tool || '').replace(/_/g, ' ') }),
                h('span', { class: 'pa-muted', text: relativeTime(change.created_at) }),
            ]);
            if (change.reverted_at) row.appendChild(h('span', { class: 'pa-muted', text: 'undone' }));
            else if (change.undoable) {
                row.appendChild(button('Undo', 'pa-btn pa-btn-sm', async function () {
                    try { await api('POST', '/changes/' + change.id + '/revert', projectPayload({})); refresh(); }
                    catch (err) { showError(err.message); }
                }, 'undo'));
            }
            table.appendChild(row);
        });
        details.appendChild(table);
        host.appendChild(details);
    }

    // ---------------------------------------------------------------------
    // cowork: memory notes
    // ---------------------------------------------------------------------
    async function renderMemoryPanel(host) {
        clear(host);
        host.appendChild(h('div', { class: 'pa-panel-head' }, [
            h('div', {}, [
                h('h2', { text: 'Memory' }),
                h('p', { class: 'pa-muted', text: 'Notes Copilot keeps across chats — protocols, preferences, project facts. Pinned notes are always in its context; it reads the others when relevant. Only you can see them.' }),
            ]),
        ]));
        const search = h('input', { type: 'search', class: 'pa-input-line', placeholder: 'Search notes…' });
        const list = h('div', { class: 'pa-notes' });
        const editorHost = h('div', { class: 'pa-note-editor' });
        host.appendChild(h('div', { class: 'pa-notes-toolbar' }, [
            search,
            button('New note', 'pa-btn pa-btn-primary pa-btn-sm', function () { editNote(null); }, 'plus'),
        ]));
        host.appendChild(h('div', { class: 'pa-notes-body' }, [list, editorHost]));

        async function load() {
            clear(list);
            let data;
            try { data = await api('GET', '/notes?q=' + encodeURIComponent(search.value || '')); }
            catch (err) { list.appendChild(h('p', { class: 'pa-muted', text: err.message })); return; }
            const notes = data.notes || [];
            if (!notes.length) list.appendChild(h('p', { class: 'pa-muted', text: search.value ? 'No matching notes.' : 'No notes yet. Ask “remember that we use 50 mM HEPES pH 7.4 for this project”.' }));
            notes.forEach(function (note) {
                const item = button('', 'pa-note-item' + (note.pinned ? ' is-pinned' : ''), function () { editNote(note.id); });
                item.appendChild(h('strong', { text: (note.pinned ? '📌 ' : '') + note.title }));
                item.appendChild(h('span', { class: 'pa-muted', text: (note.preview || '').slice(0, 140) }));
                if ((note.tags || []).length) item.appendChild(h('span', { class: 'pa-note-tags', text: note.tags.map(function (t) { return '#' + t; }).join(' ') }));
                list.appendChild(item);
            });
        }

        async function editNote(noteId) {
            clear(editorHost);
            let note = { title: '', content: '', tags: [], pinned: false };
            if (noteId) {
                try { note = (await api('GET', '/notes/' + noteId)).note; } catch (err) { showError(err.message); return; }
            }
            const title = h('input', { type: 'text', class: 'pa-input-line', placeholder: 'Title', value: note.title || '' });
            const content = h('textarea', { class: 'pa-ws-textarea pa-note-content', placeholder: 'What should Copilot remember?' });
            content.value = note.content || '';
            const tags = h('input', { type: 'text', class: 'pa-input-line', placeholder: 'tags, comma separated', value: (note.tags || []).join(', ') });
            const pinned = h('input', { type: 'checkbox', checked: !!note.pinned });
            const status = h('span', { class: 'pa-muted' });
            editorHost.appendChild(field('Title', title));
            editorHost.appendChild(field('Content', content));
            editorHost.appendChild(field('Tags', tags));
            editorHost.appendChild(h('label', { class: 'pa-check' }, [pinned, h('span', { text: 'Pin: always include in Copilot\'s context' })]));
            editorHost.appendChild(h('div', { class: 'pa-settings-actions' }, [
                button('Save', 'pa-btn pa-btn-primary', async function () {
                    try {
                        const payload = { title: title.value, content: content.value, tags: tags.value, pinned: pinned.checked };
                        const data = noteId ? await api('PUT', '/notes/' + noteId, payload) : await api('POST', '/notes', payload);
                        noteId = data.note.id;
                        status.textContent = 'Saved.';
                        load();
                    } catch (err) { status.textContent = err.message; }
                }, 'check'),
                noteId ? button('Delete', 'pa-btn pa-btn-danger', async function () {
                    if (!window.confirm('Delete this note?')) return;
                    try { await api('DELETE', '/notes/' + noteId); clear(editorHost); load(); }
                    catch (err) { status.textContent = err.message; }
                }, 'trash') : null,
                status,
            ]));
        }
        let timer = null;
        search.addEventListener('input', function () { clearTimeout(timer); timer = setTimeout(load, 250); });
        load();
    }

    // ---------------------------------------------------------------------
    // shared navigation
    // ---------------------------------------------------------------------
    // ---------------------------------------------------------------------
    // artifacts
    // ---------------------------------------------------------------------
    const ARTIFACT_ICONS = { markdown: 'file', csv: 'list', json: 'file', svg: 'spark', html: 'external', mermaid: 'spark', code: 'terminal', pdb: 'spark', cif: 'spark', fasta: 'file', smiles: 'file', sdf: 'file', text: 'file' };

    function utf8Base64(text) {
        try { return btoa(unescape(encodeURIComponent(String(text || '')))); } catch (err) { return ''; }
    }

    function parseCsv(text) {
        const rows = [];
        const lines = String(text || '').replace(/\r\n?/g, '\n').split('\n').filter(function (l) { return l.trim() !== ''; });
        if (!lines.length) return rows;
        const sep = (lines[0].split('\t').length > lines[0].split(',').length) ? '\t' : ',';
        lines.slice(0, 2000).forEach(function (line) {
            const out = [];
            let cur = '';
            let quoted = false;
            for (let i = 0; i < line.length; i += 1) {
                const ch = line[i];
                if (quoted) {
                    if (ch === '"' && line[i + 1] === '"') { cur += '"'; i += 1; }
                    else if (ch === '"') quoted = false;
                    else cur += ch;
                } else if (ch === '"') quoted = true;
                else if (ch === sep) { out.push(cur); cur = ''; }
                else cur += ch;
            }
            out.push(cur);
            rows.push(out);
        });
        return rows;
    }

    function renderArtifactBody(item) {
        const kind = item.kind || 'text';
        const content = String(item.content || '');
        if (kind === 'markdown') {
            return h('div', { class: 'pa-art-doc' }, [renderMarkdown(content)]);
        }
        if (kind === 'csv') {
            const rows = parseCsv(content);
            if (!rows.length) return h('p', { class: 'pa-muted', text: 'Empty table.' });
            const head = rows[0];
            const table = h('table', { class: 'pa-art-table' }, [
                h('thead', {}, [h('tr', {}, head.map(function (cell) { return h('th', { text: cell }); }))]),
                h('tbody', {}, rows.slice(1).map(function (row) {
                    return h('tr', {}, head.map(function (_, i) {
                        const value = row[i] == null ? '' : row[i];
                        return h('td', { class: /^-?\d+(\.\d+)?([eE]-?\d+)?$/.test(value.trim()) ? 'is-num' : '', text: value });
                    }));
                })),
            ]);
            const wrap = h('div', { class: 'pa-art-table-wrap' }, [table]);
            if (rows.length >= 2000) wrap.appendChild(h('p', { class: 'pa-muted', text: 'Showing the first 2,000 rows. Download for the full table.' }));
            return wrap;
        }
        if (kind === 'json') {
            let pretty = content;
            try { pretty = JSON.stringify(JSON.parse(content), null, 2); } catch (err) { /* show as is */ }
            return h('pre', { class: 'pa-art-code', text: pretty });
        }
        if (kind === 'svg') {
            // An <img> never runs scripts inside the SVG.
            return h('div', { class: 'pa-art-figure' }, [h('img', { alt: item.title || 'SVG figure', src: 'data:image/svg+xml;base64,' + utf8Base64(content) })]);
        }
        if (kind === 'html') {
            const frame = h('iframe', { class: 'pa-art-frame', title: item.title || 'HTML artifact', sandbox: '', referrerpolicy: 'no-referrer' });
            frame.srcdoc = content;
            return frame;
        }
        const pre = h('pre', { class: 'pa-art-code' + (kind === 'code' ? ' is-code' : '') });
        const lines = content.split('\n');
        lines.slice(0, 5000).forEach(function (line, index) {
            pre.appendChild(h('span', { class: 'pa-art-line' }, [h('span', { class: 'pa-art-ln', text: String(index + 1) }), document.createTextNode(line + '\n')]));
        });
        if (lines.length > 5000) pre.appendChild(document.createTextNode('… ' + (lines.length - 5000) + ' more lines (download for the full file)'));
        return pre;
    }

    async function fetchArtifact(uid, version) {
        const data = await api('GET', '/artifacts/' + encodeURIComponent(uid) + (version ? '?version=' + version : ''));
        return data.artifact;
    }

    function artifactToolbar(item, host, options) {
        const versions = item.versions || [];
        const bar = h('div', { class: 'pa-art-toolbar' });
        if (versions.length > 1) {
            const select = h('select', { class: 'pa-select pa-select-sm', 'aria-label': 'Version' });
            versions.forEach(function (v) {
                select.appendChild(h('option', { value: String(v.version), text: 'v' + v.version + (v.version === item.latest_version ? ' (latest)' : '') }));
            });
            select.value = String(item.version);
            select.addEventListener('change', async function () {
                try { renderArtifactViewer(host, await fetchArtifact(item.uid, select.value), options); } catch (err) { showError(err.message); }
            });
            bar.appendChild(select);
        } else {
            bar.appendChild(h('span', { class: 'pa-art-badge', text: 'v' + (item.version || 1) }));
        }
        bar.appendChild(button('Copy', 'pa-btn pa-btn-sm', function () {
            if (navigator.clipboard) navigator.clipboard.writeText(String(item.content || '')).catch(function () { /* ignore */ });
        }));
        bar.appendChild(h('a', { class: 'pa-btn pa-btn-sm', href: '/api/agent/artifacts/' + encodeURIComponent(item.uid) + '?download=1&version=' + item.version, download: item.filename || '' }, [icon('download', 13), h('span', { text: 'Download' })]));
        if (item.kind === 'html' || item.kind === 'svg') {
            bar.appendChild(h('a', { class: 'pa-btn pa-btn-sm', href: '/api/agent/artifacts/' + encodeURIComponent(item.uid) + '/raw?version=' + item.version, target: '_blank', rel: 'noopener' }, [icon('external', 13), h('span', { text: 'Open' })]));
        }
        bar.appendChild(button('Save to workspace', 'pa-btn pa-btn-sm', async function () {
            try {
                const data = await api('POST', '/artifacts/' + encodeURIComponent(item.uid) + '/save' + (item.version ? '?version=' + item.version : ''), projectPayload({}));
                state.wsStale = true;
                bar.appendChild(h('span', { class: 'pa-muted', text: 'Saved as ' + data.path }));
            } catch (err) { showError(err.message); }
        }, 'save'));
        bar.appendChild(button('Refine', 'pa-btn pa-btn-sm', function () {
            askAbout('Refine the artifact "' + (item.title || item.uid) + '" (uid ' + item.uid + '): ');
        }, 'spark'));
        if (options && options.allowDelete) {
            bar.appendChild(button('', 'pa-icon-btn is-danger', async function () {
                if (!window.confirm('Delete the artifact "' + (item.title || '') + '" and all its versions?')) return;
                try {
                    await api('DELETE', '/artifacts/' + encodeURIComponent(item.uid));
                    if (options.onDelete) options.onDelete();
                } catch (err) { showError(err.message); }
            }, 'trash'));
        }
        return bar;
    }

    function renderArtifactViewer(host, item, options) {
        clear(host);
        host.appendChild(h('div', { class: 'pa-art-head' }, [
            h('div', { class: 'pa-art-title' }, [icon(ARTIFACT_ICONS[item.kind] || 'file', 16),
                h('strong', { text: item.title || item.uid }),
                h('span', { class: 'pa-muted', text: (item.kind_label || item.kind) + ' · ' + formatBytes(item.size || 0) })]),
            artifactToolbar(item, host, options),
        ]));
        host.appendChild(h('div', { class: 'pa-art-body' }, [renderArtifactBody(item)]));
    }

    function renderArtifactCard(event) {
        const card = h('div', { class: 'pa-art-card', role: 'group', 'aria-label': 'Artifact ' + (event.title || '') });
        const open = function () {
            state.artifactFocus = event.uid;
            setTab('artifacts');
        };
        card.appendChild(h('button', { type: 'button', class: 'pa-art-card-head', onclick: open }, [
            h('span', { class: 'pa-art-card-icon' }, [icon(ARTIFACT_ICONS[event.kind] || 'file', 16)]),
            h('span', { class: 'pa-art-card-text' }, [
                h('strong', { text: event.title || 'Artifact' }),
                h('span', { class: 'pa-muted', text: (event.kind_label || event.kind || '') + ' · v' + (event.version || 1) + (event.action === 'updated' ? ' · updated' : '') }),
            ]),
            h('span', { class: 'pa-art-card-open', text: 'Open' }),
        ]));
        if (event.content && ['markdown', 'csv', 'svg', 'json', 'code', 'text', 'fasta', 'smiles', 'mermaid'].indexOf(event.kind) >= 0) {
            const preview = h('div', { class: 'pa-art-card-preview' }, [renderArtifactBody(event)]);
            card.appendChild(preview);
        }
        return card;
    }

    async function renderArtifactsPanel(host) {
        clear(host);
        const head = h('div', { class: 'pa-panel-head' }, [
            h('div', {}, [h('h2', { text: 'Artifacts' }),
                h('p', { class: 'pa-muted', text: 'Reports, tables, figures, code and structures Copilot produced. Every change is a new version.' })]),
            h('div', { class: 'pa-panel-actions' }, [
                (function () {
                    const sel = h('select', { class: 'pa-select pa-select-sm', 'aria-label': 'Which artifacts' }, [
                        h('option', { value: 'chat', text: 'This chat' }), h('option', { value: 'all', text: 'All chats' + (currentProject() ? ' in project' : '') })]);
                    sel.value = state.artifactScope || 'chat';
                    sel.addEventListener('change', function () { state.artifactScope = sel.value; renderArtifactsPanel(host); });
                    return sel;
                })(),
                button('', 'pa-icon-btn', function () { renderArtifactsPanel(host); }, 'refresh'),
            ]),
        ]);
        host.appendChild(head);
        const layout = h('div', { class: 'pa-art-layout' });
        const list = h('div', { class: 'pa-art-list', role: 'list' });
        const viewer = h('div', { class: 'pa-art-viewer' }, [h('p', { class: 'pa-muted', text: 'Select an artifact.' })]);
        layout.appendChild(list);
        layout.appendChild(viewer);
        host.appendChild(layout);
        let items = [];
        try {
            if ((state.artifactScope || 'chat') === 'chat') {
                if (!state.chat) { list.appendChild(h('p', { class: 'pa-muted', text: 'Open a chat to see its artifacts.' })); return; }
                items = (await api('GET', '/chats/' + state.chat.id + '/artifacts')).artifacts || [];
            } else {
                items = (await api('GET', '/artifacts' + projectQuery('?'))).artifacts || [];
            }
        } catch (err) { list.appendChild(h('p', { class: 'pa-error', text: err.message })); return; }
        if (!items.length) {
            list.appendChild(h('p', { class: 'pa-muted', text: 'No artifacts yet. Ask Copilot for a report, a results table or a figure.' }));
            return;
        }
        const select = async function (uid, btn) {
            list.querySelectorAll('.pa-art-item').forEach(function (n) { n.classList.remove('is-active'); });
            if (btn) btn.classList.add('is-active');
            viewer.textContent = 'Loading…';
            try {
                renderArtifactViewer(viewer, await fetchArtifact(uid), { allowDelete: true, onDelete: function () { renderArtifactsPanel(host); } });
            } catch (err) { clear(viewer); viewer.appendChild(h('p', { class: 'pa-error', text: err.message })); }
        };
        let first = null;
        items.forEach(function (item) {
            const btn = button('', 'pa-art-item', function () { select(item.uid, btn); });
            btn.setAttribute('role', 'listitem');
            btn.appendChild(icon(ARTIFACT_ICONS[item.kind] || 'file', 15));
            btn.appendChild(h('span', { class: 'pa-art-item-text' }, [
                h('strong', { text: item.title || item.uid }),
                h('span', { class: 'pa-muted', text: (item.kind_label || item.kind) + ' · v' + item.version + ' · ' + relativeTime(item.created_at) }),
            ]));
            list.appendChild(btn);
            if (!first || item.uid === state.artifactFocus) first = { uid: item.uid, btn: btn };
        });
        if (first) select(first.uid, first.btn);
        state.artifactFocus = null;
    }

    // ---------------------------------------------------------------------
    // knowledge graph
    // ---------------------------------------------------------------------
    const GRAPH_COLORS = ['#22d3ee', '#34d399', '#f59e0b', '#a78bfa', '#f472b6', '#60a5fa', '#fb7185', '#a3e635', '#fbbf24', '#2dd4bf'];

    function graphColor(label, labels) {
        const index = labels.indexOf(label);
        return GRAPH_COLORS[(index < 0 ? 0 : index) % GRAPH_COLORS.length];
    }

    function layoutGraph(nodes, edges, width, height) {
        const pos = {};
        const n = nodes.length || 1;
        nodes.forEach(function (node, i) {
            const angle = (2 * Math.PI * i) / n;
            const r = Math.min(width, height) * 0.35;
            pos[node.key] = { x: width / 2 + r * Math.cos(angle) + (Math.random() - 0.5) * 10, y: height / 2 + r * Math.sin(angle) + (Math.random() - 0.5) * 10, vx: 0, vy: 0 };
        });
        const k = Math.sqrt((width * height) / n) * (n < 30 ? 0.8 : 0.55);
        const iterations = n > 400 ? 80 : 180;
        for (let it = 0; it < iterations; it += 1) {
            const temp = (1 - it / iterations) * k * 0.6;
            for (let i = 0; i < nodes.length; i += 1) {
                const a = pos[nodes[i].key];
                for (let j = i + 1; j < nodes.length; j += 1) {
                    const b = pos[nodes[j].key];
                    let dx = a.x - b.x; let dy = a.y - b.y;
                    let d2 = dx * dx + dy * dy;
                    if (d2 < 0.01) { dx = Math.random(); dy = Math.random(); d2 = 1; }
                    if (d2 > 9 * k * k) continue;
                    const f = (k * k) / d2;
                    a.vx += dx * f; a.vy += dy * f; b.vx -= dx * f; b.vy -= dy * f;
                }
            }
            edges.forEach(function (e) {
                const a = pos[e.src]; const b = pos[e.dst];
                if (!a || !b) return;
                const dx = a.x - b.x; const dy = a.y - b.y;
                const d = Math.sqrt(dx * dx + dy * dy) || 0.01;
                const f = (d * d) / k / d;
                a.vx -= dx * f; a.vy -= dy * f; b.vx += dx * f; b.vy += dy * f;
            });
            nodes.forEach(function (node) {
                const p = pos[node.key];
                p.vx += (width / 2 - p.x) * 0.03; p.vy += (height / 2 - p.y) * 0.03;
                const v = Math.sqrt(p.vx * p.vx + p.vy * p.vy) || 1;
                p.x += (p.vx / v) * Math.min(v, temp); p.y += (p.vy / v) * Math.min(v, temp);
                p.vx = 0; p.vy = 0;
            });
        }
        return pos;
    }

    function svgEl(tag, attrs) {
        const el = document.createElementNS('http://www.w3.org/2000/svg', tag);
        Object.keys(attrs || {}).forEach(function (key) { el.setAttribute(key, attrs[key]); });
        return el;
    }

    function renderGraphCanvas(host, data, onSelect) {
        clear(host);
        const nodes = data.nodes || [];
        const edges = data.edges || [];
        if (!nodes.length) {
            host.appendChild(h('div', { class: 'pa-graph-empty' }, [
                h('p', { text: 'The graph is empty.' }),
                h('p', { class: 'pa-muted', text: 'Import the project\'s jobs, models and files, or ask Copilot to record what it finds (proteins, compounds, targets, papers).' }),
            ]));
            return;
        }
        const width = Math.max(320, host.clientWidth || 800);
        const height = Math.max(320, Math.min(640, Math.round(width * 0.62)));
        const labels = Object.keys((data.stats && data.stats.labels) || {}).sort();
        const pos = layoutGraph(nodes, edges, width, height);
        // Fit the drawing to the nodes (disconnected parts drift apart) and keep labels readable.
        let minX = Infinity; let minY = Infinity; let maxX = -Infinity; let maxY = -Infinity;
        nodes.forEach(function (node) {
            const p = pos[node.key];
            minX = Math.min(minX, p.x); minY = Math.min(minY, p.y); maxX = Math.max(maxX, p.x); maxY = Math.max(maxY, p.y);
        });
        const pad = 60;
        let vbW = Math.max(maxX - minX + pad * 2, width * 0.5);
        let vbH = Math.max(maxY - minY + pad * 2, height * 0.5);
        if (vbW / vbH > width / height) vbH = vbW * height / width; else vbW = vbH * width / height;
        const vbX = (minX + maxX) / 2 - vbW / 2;
        const vbY = (minY + maxY) / 2 - vbH / 2;
        const unit = vbW / width; // SVG units per screen pixel
        const svg = svgEl('svg', { viewBox: [vbX, vbY, vbW, vbH].join(' '), class: 'pa-graph-svg', role: 'img', 'aria-label': 'Knowledge graph with ' + nodes.length + ' nodes' });
        svg.style.setProperty('--pa-graph-font', (12 * unit).toFixed(2) + 'px');
        svg.style.setProperty('--pa-graph-stroke', (1.3 * unit).toFixed(2) + 'px');
        const view = svgEl('g', {});
        svg.appendChild(view);
        const degree = {};
        edges.forEach(function (e) { degree[e.src] = (degree[e.src] || 0) + 1; degree[e.dst] = (degree[e.dst] || 0) + 1; });
        const edgeEls = [];
        edges.forEach(function (e) {
            const a = pos[e.src]; const b = pos[e.dst];
            if (!a || !b) return;
            const line = svgEl('line', { x1: a.x, y1: a.y, x2: b.x, y2: b.y, class: 'pa-graph-edge' });
            const title = svgEl('title', {}); title.textContent = e.src + ' —' + e.rel + '→ ' + e.dst;
            line.appendChild(title);
            line._edge = e;
            view.appendChild(line);
            edgeEls.push(line);
        });
        const nodeEls = {};
        nodes.forEach(function (node) {
            const p = pos[node.key];
            const r = Math.min(18, 6 + Math.sqrt(degree[node.key] || 0) * 2.2) * unit;
            const g = svgEl('g', { class: 'pa-graph-node', transform: 'translate(' + p.x + ',' + p.y + ')', tabindex: '0', role: 'button', 'aria-label': node.label + ' ' + node.name });
            g.appendChild(svgEl('circle', { r: r, fill: graphColor(node.label, labels) }));
            const text = svgEl('text', { x: r + 3 * unit, y: 4 * unit });
            text.textContent = String(node.name || node.key).slice(0, 28);
            g.appendChild(text);
            const choose = function () {
                Object.keys(nodeEls).forEach(function (key) { nodeEls[key].classList.remove('is-selected'); });
                g.classList.add('is-selected');
                edgeEls.forEach(function (line) {
                    const hit = line._edge.src === node.key || line._edge.dst === node.key;
                    line.classList.toggle('is-hot', hit);
                });
                onSelect(node);
            };
            g.addEventListener('click', function (event) { event.stopPropagation(); choose(); });
            g.addEventListener('keydown', function (event) { if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); choose(); } });
            nodeEls[node.key] = g;
            view.appendChild(g);
        });
        // pan + zoom
        let scale = 1; let tx = 0; let ty = 0; let drag = null;
        const apply = function () { view.setAttribute('transform', 'translate(' + tx + ',' + ty + ') scale(' + scale + ')'); };
        svg.addEventListener('wheel', function (event) {
            event.preventDefault();
            const factor = event.deltaY < 0 ? 1.12 : 1 / 1.12;
            const rect = svg.getBoundingClientRect();
            const mx = ((event.clientX - rect.left) / rect.width) * vbW;
            const my = ((event.clientY - rect.top) / rect.height) * vbH;
            tx = mx - (mx - tx) * factor; ty = my - (my - ty) * factor;
            scale = Math.max(0.2, Math.min(6, scale * factor));
            apply();
        }, { passive: false });
        svg.addEventListener('pointerdown', function (event) { if (event.target === svg || event.target.tagName === 'line') { drag = { x: event.clientX, y: event.clientY, tx: tx, ty: ty }; } });
        window.addEventListener('pointerup', function () { drag = null; });
        svg.addEventListener('pointermove', function (event) {
            if (!drag) return;
            const rect = svg.getBoundingClientRect();
            tx = drag.tx + ((event.clientX - drag.x) / rect.width) * vbW;
            ty = drag.ty + ((event.clientY - drag.y) / rect.height) * vbH;
            apply();
        });
        host.appendChild(svg);
        const legend = h('div', { class: 'pa-graph-legend' });
        labels.forEach(function (label) {
            legend.appendChild(h('span', { class: 'pa-graph-legend-item' }, [
                h('span', { class: 'pa-graph-swatch', style: 'background:' + graphColor(label, labels) }),
                h('span', { text: label + ' ' + data.stats.labels[label] }),
            ]));
        });
        host.appendChild(legend);
        host._select = function (key) { const el = nodeEls[key]; if (el) el.dispatchEvent(new Event('click')); };
    }

    async function renderGraphPanel(host) {
        clear(host);
        const project = currentProject();
        host.appendChild(h('div', { class: 'pa-panel-head' }, [
            h('div', {}, [h('h2', { text: 'Knowledge graph' }),
                h('p', { class: 'pa-muted', text: project ? ('Project "' + project.name + '": proteins, compounds, targets, papers, jobs and how they relate.') : 'Your personal graph. Pick a project to see its graph.' })]),
            h('div', { class: 'pa-panel-actions' }, [
                project ? button('Import project data', 'pa-btn pa-btn-sm', async function () {
                    try {
                        const data = await api('POST', '/graph/import' + projectQuery('?'), projectPayload({}));
                        status.textContent = 'Imported ' + data.jobs + ' jobs, ' + data.files + ' files, ' + data.models + ' models.';
                        load();
                    } catch (err) { showError(err.message); }
                }, 'download') : null,
                button('Ask Copilot', 'pa-btn pa-btn-sm', function () {
                    askAbout('Use the project knowledge graph (graph_query) to ');
                }, 'spark'),
                button('', 'pa-icon-btn', function () { load(); }, 'refresh'),
            ]),
        ]));
        const status = h('span', { class: 'pa-muted pa-graph-status', 'aria-live': 'polite' });
        const search = h('input', { type: 'search', class: 'pa-input pa-graph-search', placeholder: 'Find node…', 'aria-label': 'Find node' });
        const labelSel = h('select', { class: 'pa-select pa-select-sm', 'aria-label': 'Filter by label' }, [h('option', { value: '', text: 'All labels' })]);
        const filterBtn = button('Selective', 'pa-btn pa-btn-sm', function () {
            const open = controls.hasAttribute('hidden');
            if (open) { controls.removeAttribute('hidden'); drawControls(); } else controls.setAttribute('hidden', '');
            filterBtn.setAttribute('aria-expanded', open ? 'true' : 'false');
        }, 'list');
        filterBtn.setAttribute('aria-expanded', 'false');
        const tools = h('div', { class: 'pa-graph-tools' }, [search, labelSel, filterBtn, status]);
        const controls = h('div', { class: 'pa-graph-controls', hidden: 'hidden' });
        const canvas = h('div', { class: 'pa-graph-canvas' });
        const side = h('aside', { class: 'pa-graph-side' }, [h('p', { class: 'pa-muted', text: 'Click a node for details.' })]);
        host.appendChild(tools);
        host.appendChild(controls);
        host.appendChild(h('div', { class: 'pa-graph-layout' }, [canvas, side]));
        let current = null;
        // Selective display: what the view hides (null until the first load reports the saved defaults).
        let display = null;
        const graphUrl = function () {
            let url = '/graph' + projectQuery('?');
            if (display) {
                url += (url.indexOf('?') >= 0 ? '&' : '?') + 'hide_labels=' + encodeURIComponent(display.labels_off.join(','))
                    + '&hide_sources=' + encodeURIComponent(display.sources_off.join(','))
                    + '&hide_rels=' + encodeURIComponent(display.rels_off.join(','));
            }
            return url;
        };
        const flip = function (list, value, on) {
            const at = list.indexOf(value);
            if (on && at >= 0) list.splice(at, 1);
            if (!on && at < 0) list.push(value);
        };
        const checkbox = function (text, on, onChange, title) {
            const input = h('input', { type: 'checkbox' });
            input.checked = !!on;
            input.addEventListener('change', function () { onChange(input.checked); });
            return h('label', { class: 'pa-check pa-check-sm pa-graph-check', title: title || null }, [input, h('span', { text: text })]);
        };
        const drawControls = async function () {
            clear(controls);
            controls.appendChild(h('p', { class: 'pa-muted', text: 'Loading…' }));
            let info;
            try { info = await api('GET', '/graph/policy' + projectQuery('?')); } catch (err) {
                clear(controls); controls.appendChild(h('p', { class: 'pa-error', text: err.message })); return;
            }
            clear(controls);
            const counts = (info.stats && info.stats.labels) || {};
            const relCounts = (info.stats && info.stats.relationships) || {};
            const ingest = { labels_off: info.policy.ingest.labels_off.slice(), sources_off: info.policy.ingest.sources_off.slice() };
            if (!display) display = JSON.parse(JSON.stringify(info.policy.display));
            const reloadView = function () { load(); };

            // Show: instant, reversible, nothing is deleted.
            const show = h('section', { class: 'pa-graph-ctl' }, [
                h('h3', { text: 'Show in this view' }),
                h('p', { class: 'pa-muted', text: 'Hides node types, relationships and sources from the drawing. Nothing is deleted.' }),
            ]);
            info.catalog.layers.forEach(function (layer) {
                const present = layer.labels.filter(function (label) { return counts[label]; });
                if (!present.length) return;
                show.appendChild(h('div', { class: 'pa-graph-group' }, [h('strong', { text: layer.title })].concat(present.map(function (label) {
                    return checkbox(label + ' (' + counts[label] + ')', display.labels_off.indexOf(label) < 0, function (on) { flip(display.labels_off, label, on); reloadView(); });
                }))));
            });
            const relNames = Object.keys(relCounts).sort();
            if (relNames.length) {
                show.appendChild(h('div', { class: 'pa-graph-group' }, [h('strong', { text: 'Relationships' })].concat(relNames.map(function (rel) {
                    return checkbox(rel + ' (' + relCounts[rel] + ')', display.rels_off.indexOf(rel) < 0, function (on) { flip(display.rels_off, rel, on); reloadView(); });
                }))));
            }
            show.appendChild(h('div', { class: 'pa-graph-group' }, [h('strong', { text: 'Added by' })].concat(info.catalog.sources.map(function (src) {
                return checkbox(src.title, display.sources_off.indexOf(src.id) < 0, function (on) { flip(display.sources_off, src.id, on); reloadView(); });
            }))));
            show.appendChild(h('div', { class: 'pa-settings-actions' }, [
                button('Save as default view', 'pa-btn pa-btn-sm', async function () {
                    try {
                        await api('PUT', '/graph/policy' + projectQuery('?'), projectPayload({ display: display }));
                        status.textContent = 'Default view saved.';
                    } catch (err) { showError(err.message); }
                }, 'save'),
                button('Show everything', 'pa-btn pa-btn-sm', function () {
                    display = { labels_off: [], sources_off: [], rels_off: [] };
                    drawControls(); reloadView();
                }),
            ]));

            // Store: decides what is written to this graph at all.
            const store = h('section', { class: 'pa-graph-ctl' }, [
                h('h3', { text: 'Store in this graph' }),
                h('p', { class: 'pa-muted', text: 'Turned-off types are never written: not by the project import, public-database enrichment or Copilot.' }),
            ]);
            info.catalog.layers.forEach(function (layer) {
                store.appendChild(h('div', { class: 'pa-graph-group' }, [h('strong', { text: layer.title })].concat(layer.labels.map(function (label) {
                    return checkbox(label, ingest.labels_off.indexOf(label) < 0, function (on) { flip(ingest.labels_off, label, on); });
                }))));
            });
            store.appendChild(h('div', { class: 'pa-graph-group' }, [h('strong', { text: 'Sources' })].concat(info.catalog.sources.map(function (src) {
                return checkbox(src.title, ingest.sources_off.indexOf(src.id) < 0, function (on) { flip(ingest.sources_off, src.id, on); });
            }))));
            let prune = false;
            store.appendChild(checkbox('Also remove data of turned-off types that is already stored', false, function (on) { prune = on; }));
            store.appendChild(h('div', { class: 'pa-settings-actions' }, [
                button('Save storage rules', 'pa-btn pa-btn-sm pa-btn-primary', async function () {
                    if (prune && !window.confirm('Delete the stored nodes and relationships of every turned-off type and source from this graph? This cannot be undone.')) return;
                    try {
                        const out = await api('PUT', '/graph/policy' + projectQuery('?'), projectPayload({ ingest: ingest, prune: prune }));
                        await load();  // refreshes the status line, so set the message afterwards
                        status.textContent = out.pruned ? ('Saved. Removed ' + out.pruned.removed_nodes + ' nodes and ' + out.pruned.removed_edges + ' relationships.') : 'Storage rules saved.';
                    } catch (err) { showError(err.message); }
                }, 'check'),
            ]));
            controls.appendChild(show);
            controls.appendChild(store);
        };

        const showNode = async function (node) {
            clear(side);
            side.appendChild(h('div', { class: 'pa-graph-node-head' }, [
                h('span', { class: 'pa-art-badge', text: node.label }),
                h('strong', { text: node.name }),
            ]));
            side.appendChild(h('code', { class: 'pa-graph-key', text: node.key }));
            const props = node.props || {};
            const keys = Object.keys(props);
            if (keys.length) {
                const dl = h('dl', { class: 'pa-graph-props' });
                keys.slice(0, 40).forEach(function (key) {
                    dl.appendChild(h('dt', { text: key }));
                    dl.appendChild(h('dd', { text: typeof props[key] === 'object' ? JSON.stringify(props[key]) : String(props[key]) }));
                });
                side.appendChild(dl);
            }
            const rels = (current.edges || []).filter(function (e) { return e.src === node.key || e.dst === node.key; });
            if (rels.length) {
                side.appendChild(h('div', { class: 'pa-tool-detail-label', text: 'Relationships (' + rels.length + ')' }));
                const ul = h('ul', { class: 'pa-graph-rels' });
                rels.slice(0, 60).forEach(function (e) {
                    const other = e.src === node.key ? e.dst : e.src;
                    ul.appendChild(h('li', {}, [
                        h('span', { class: 'pa-muted', text: (e.src === node.key ? '→ ' : '← ') + e.rel + ' ' }),
                        button(other, 'pa-link-btn', function () { if (canvas._select) canvas._select(other); }),
                    ]));
                });
                side.appendChild(ul);
            }
            side.appendChild(h('div', { class: 'pa-settings-actions' }, [
                button('Ask about this', 'pa-btn pa-btn-sm', function () { askAbout('Using the knowledge graph, tell me about ' + node.key + ' (' + node.name + '): '); }, 'spark'),
                /^job:/.test(node.key) ? button('Open job', 'pa-btn pa-btn-sm', function () { handleAction({ type: 'open_job', job_id: node.key.slice(4) }); }, 'external') : null,
            ]));
        };

        const draw = function () {
            const q = search.value.trim().toLowerCase();
            let data = current;
            if (labelSel.value) {
                const keep = {};
                data.nodes.forEach(function (n) { if (n.label === labelSel.value) keep[n.key] = true; });
                data.edges.forEach(function (e) { if (keep[e.src] || keep[e.dst]) { keep[e.src] = true; keep[e.dst] = true; } });
                data = Object.assign({}, data, { nodes: data.nodes.filter(function (n) { return keep[n.key]; }), edges: data.edges.filter(function (e) { return keep[e.src] && keep[e.dst]; }) });
            }
            renderGraphCanvas(canvas, data, showNode);
            if (q) {
                const hit = data.nodes.find(function (n) { return (n.name || '').toLowerCase().indexOf(q) >= 0 || n.key.toLowerCase().indexOf(q) >= 0; });
                if (hit && canvas._select) canvas._select(hit.key);
            }
        };

        const load = async function () {
            status.textContent = 'Loading…';
            try {
                current = await api('GET', graphUrl());
                if (!display) display = JSON.parse(JSON.stringify(current.display || { labels_off: [], sources_off: [], rels_off: [] }));
                const stats = current.stats || {};
                status.textContent = (current.filtered ? (current.nodes.length + ' of ') : '') + (stats.nodes || 0) + ' nodes · ' + (stats.edges || 0) + ' edges'
                    + (current.filtered ? ' (view filtered)' : '') + (current.truncated ? ' (showing the most recent)' : '');
                const prev = labelSel.value;
                while (labelSel.options.length > 1) labelSel.remove(1);
                Object.keys(stats.labels || {}).sort().forEach(function (label) { labelSel.appendChild(h('option', { value: label, text: label })); });
                labelSel.value = prev;
                state.graphStale = false;
                draw();
            } catch (err) {
                status.textContent = '';
                clear(canvas);
                canvas.appendChild(h('p', { class: 'pa-error', text: err.message }));
            }
        };
        let timer = null;
        search.addEventListener('input', function () { clearTimeout(timer); timer = setTimeout(function () { if (current) draw(); }, 250); });
        labelSel.addEventListener('change', function () { if (current) draw(); });
        load();
    }

    // ---------------------------------------------------------------------
    // workflows
    // ---------------------------------------------------------------------
    function progressBar(value) {
        const pct = value == null ? null : Math.max(0, Math.min(100, Number(value)));
        return h('div', { class: 'pa-progress' + (pct == null ? ' is-unknown' : ''), role: 'progressbar', 'aria-valuemin': '0', 'aria-valuemax': '100', 'aria-valuenow': pct == null ? '' : String(pct) }, [
            h('span', { class: 'pa-progress-fill', style: 'width:' + (pct == null ? 100 : pct) + '%' }),
        ]);
    }

    async function renderWorkflowsPanel(host) {
        clear(host);
        host.appendChild(h('div', { class: 'pa-panel-head' }, [
            h('div', {}, [h('h2', { text: 'Workflows' }),
                h('p', { class: 'pa-muted', text: 'Pipelines, flow runs and job queue' + (currentProject() ? ' for "' + currentProject().name + '"' : ' across your projects') + '. Refreshes while open.' })]),
            h('div', { class: 'pa-panel-actions' }, [
                button('Ask Copilot', 'pa-btn pa-btn-sm', function () { askAbout('Summarize the state of my workflows and what needs attention.'); }, 'spark'),
                button('', 'pa-icon-btn', function () { renderWorkflowsPanel(host); }, 'refresh'),
            ]),
        ]));
        const body = h('div', { class: 'pa-wf-body' }, [h('p', { class: 'pa-muted', text: 'Loading…' })]);
        host.appendChild(body);
        let data;
        try { data = await api('GET', '/workflows' + projectQuery('?')); } catch (err) {
            clear(body); body.appendChild(h('p', { class: 'pa-error', text: err.message })); return;
        }
        clear(body);
        const counts = data.jobs_by_status || {};
        const chips = h('div', { class: 'pa-wf-chips' });
        Object.keys(counts).sort().forEach(function (key) {
            chips.appendChild(h('span', { class: 'pa-job-status is-' + jobStatusTone(key) }, [h('span', { class: 'pa-tool-dot' }), h('span', { text: key + ' ' + counts[key] })]));
        });
        if (!Object.keys(counts).length) chips.appendChild(h('span', { class: 'pa-muted', text: 'No jobs yet.' }));
        body.appendChild(h('section', { class: 'pa-wf-section' }, [h('h3', { text: 'Jobs' }), chips]));

        const pipes = h('section', { class: 'pa-wf-section' }, [h('h3', { text: 'Pipelines' })]);
        (data.pipelines || []).forEach(function (p) {
            pipes.appendChild(h('article', { class: 'pa-wf-row' }, [
                h('div', { class: 'pa-run-head' }, [
                    h('span', { class: 'pa-job-status is-' + jobStatusTone(p.status) }, [h('span', { class: 'pa-tool-dot' }), h('span', { text: String(p.status || '') })]),
                    h('strong', { text: p.name || p.pipeline_id }),
                    h('span', { class: 'pa-muted', text: 'stage ' + (p.current_stage || 0) + '/' + (p.total_stages || 0) + ' · ' + (p.completed_jobs || 0) + '/' + (p.total_jobs || 0) + ' jobs' + (p.failed_jobs ? ' · ' + p.failed_jobs + ' failed' : '') }),
                ]),
                progressBar(p.progress),
                h('div', { class: 'pa-run-actions' }, [
                    h('a', { class: 'pa-btn pa-btn-sm', href: '/view_pipeline/' + encodeURIComponent(p.pipeline_id), target: '_blank', rel: 'noopener' }, [icon('external', 13), h('span', { text: 'Open' })]),
                ]),
            ]));
        });
        if (!(data.pipelines || []).length) pipes.appendChild(h('p', { class: 'pa-muted', text: 'No pipelines.' }));
        body.appendChild(pipes);

        const flows = h('section', { class: 'pa-wf-section' }, [h('h3', { text: 'Flow runs' })]);
        (data.flow_runs || []).forEach(function (f) {
            flows.appendChild(h('article', { class: 'pa-wf-row' }, [
                h('div', { class: 'pa-run-head' }, [
                    h('span', { class: 'pa-job-status is-' + jobStatusTone(f.status) }, [h('span', { class: 'pa-tool-dot' }), h('span', { text: String(f.status || '') })]),
                    h('strong', { text: f.name || f.flow_id }),
                    h('span', { class: 'pa-muted', text: 'step ' + (f.current_step || 0) + '/' + (f.total_steps || 0) + ' · ' + relativeTime(f.started_at) }),
                ]),
                progressBar(f.progress),
                f.error_message ? h('p', { class: 'pa-error', text: f.error_message }) : null,
            ]));
        });
        if (!(data.flow_runs || []).length) flows.appendChild(h('p', { class: 'pa-muted', text: 'No flow runs.' }));
        body.appendChild(flows);

        clearTimeout(state.wfTimer);
        state.wfTimer = setTimeout(function () {
            if (state.tab === 'workflows' && host.isConnected && !document.hidden) renderWorkflowsPanel(host);
        }, 15000);
    }

    // ---------------------------------------------------------------------
    // connections (settings)
    // ---------------------------------------------------------------------
    function statusPill(ok, text) {
        return h('span', { class: 'pa-conn-pill ' + (ok ? 'is-ok' : (ok === null ? 'is-off' : 'is-bad')) }, [h('span', { class: 'pa-tool-dot' }), h('span', { text: text })]);
    }

    function renderConnectionsSection() {
        const config = state.config || {};
        const isAdmin = config.user && config.user.is_admin;
        const section = h('section', { class: 'pa-settings-section' });
        section.appendChild(h('h3', { text: 'Connections' }));
        section.appendChild(h('p', { class: 'pa-muted', text: 'What Copilot can reach on this server. Keys are shown as present or missing, never their values.' }));
        const grid = h('div', { class: 'pa-conn-grid' }, [h('p', { class: 'pa-muted', text: 'Checking…' })]);
        section.appendChild(grid);
        const neoHost = h('div');
        section.appendChild(neoHost);
        api('GET', '/connections').then(function (data) {
            clear(grid);
            const card = function (title, pill, lines, action) {
                return h('article', { class: 'pa-conn-card' }, [
                    h('div', { class: 'pa-conn-head' }, [h('strong', { text: title }), pill]),
                    h('div', { class: 'pa-conn-lines' }, (lines || []).filter(Boolean).map(function (line) { return h('div', { class: 'pa-muted', text: line }); })),
                    action || null,
                ]);
            };
            const llm = data.llm || {};
            grid.appendChild(card('Copilot model', statusPill(llm.ok, llm.ok ? 'ready' : 'not set'),
                [llm.label, llm.model, 'Key: ' + (llm.keyless ? 'not needed (local)' : (llm.key_set ? 'set (' + llm.key_source + ')' : 'missing'))]));
            const docker = data.docker || {};
            grid.appendChild(card('Docker & Phonos Shell', statusPill(docker.available, docker.available ? 'available' : 'unavailable'),
                [docker.version ? 'Docker ' + docker.version : (docker.detail || ''), 'Shell tools: ' + ((data.shell || {}).enabled ? 'on' : 'off')]));
            const containers = data.containers || {};
            if (containers.models) {
                const healthy = containers.models.filter(function (c) { return c.state === 'running'; }).length;
                grid.appendChild(card('Model containers', statusPill(containers.models.length ? healthy === containers.models.length : null, healthy + '/' + containers.models.length + ' running'),
                    containers.models.slice(0, 6).map(function (c) { return c.name + ' · ' + c.state + (c.health ? ' (' + c.health + ')' : '') + (c.ports.length ? ' · :' + c.ports.join(', :') : ''); }),
                    h('a', { class: 'pa-link', href: '/admin#containers', text: 'Manage containers' })));
            }
            const neo = (data.graph || {}).neo4j || {};
            grid.appendChild(card('Knowledge graph', statusPill(true, neo.enabled ? 'built-in + Neo4j' : 'built-in'),
                [neo.enabled ? 'Neo4j ' + (neo.url || '') + ' / ' + (neo.database || 'neo4j') : 'Neo4j: not connected (optional)']));
            const providers = data.providers || [];
            if (providers.length) {
                const missing = providers.filter(function (p) { return !p.has_key; });
                grid.appendChild(card('Science providers', statusPill(!missing.length, (providers.length - missing.length) + '/' + providers.length + ' with key'),
                    providers.slice(0, 8).map(function (p) { return (p.has_key ? '✓ ' : '· ') + p.label + (p.has_key ? ' (' + (p.keyless ? 'keyless' : p.key_source) + ')' : ' — no key'); }),
                    h('a', { class: 'pa-link', href: '/custom-models', text: isAdmin ? 'Set provider keys' : 'Providers & endpoints' })));
            }
            if (isAdmin) renderNeo4jForm(neoHost, neo);
        }).catch(function (err) { clear(grid); grid.appendChild(h('p', { class: 'pa-error', text: err.message })); });
        return section;
    }

    function renderNeo4jForm(host, neo) {
        clear(host);
        const url = h('input', { type: 'url', value: neo.url || '', placeholder: 'http://neo4j:7474', disabled: neo.source === 'environment' });
        const user = h('input', { type: 'text', value: neo.user || 'neo4j', autocomplete: 'off' });
        const database = h('input', { type: 'text', value: neo.database || 'neo4j' });
        const password = h('input', { type: 'password', value: '', autocomplete: 'new-password', placeholder: neo.password_set ? 'Stored — leave empty to keep' : 'Password' });
        const mirror = h('input', { type: 'checkbox', checked: neo.mirror !== false });
        const status = h('span', { class: 'pa-muted', 'aria-live': 'polite' });
        host.appendChild(h('details', { class: 'pa-conn-details' }, [
            h('summary', { text: 'Neo4j (optional graph database)' }),
            h('div', { class: 'pa-settings-form' }, [
                h('p', { class: 'pa-muted', text: 'The built-in graph always works. With Neo4j connected, graph writes are mirrored there and Copilot can run read-only Cypher (graph_cypher). Uses the HTTP API (port 7474).' }),
                neo.source === 'environment' ? h('div', { class: 'pa-notice', text: 'Set by PHONOS_NEO4J_* environment variables; those win.' }) : null,
                h('div', { class: 'pa-field-row' }, [field('HTTP URL', url), field('Database', database)]),
                h('div', { class: 'pa-field-row' }, [field('User', user), field('Password', password)]),
                h('label', { class: 'pa-check' }, [mirror, h('span', { text: 'Mirror graph writes to Neo4j' })]),
                h('div', { class: 'pa-settings-actions' }, [
                    button('Save', 'pa-btn pa-btn-primary', async function () {
                        status.textContent = 'Saving…';
                        const payload = { url: url.value.trim(), user: user.value.trim(), database: database.value.trim(), mirror: mirror.checked };
                        if (password.value) payload.password = password.value;
                        try {
                            await api('PUT', '/connections/graph', payload);
                            password.value = '';
                            status.textContent = 'Saved.';
                        } catch (err) { status.textContent = err.message; }
                    }, 'check'),
                    button('Test', 'pa-btn', async function () {
                        status.textContent = 'Testing…';
                        try { const r = await api('POST', '/connections/graph/test', {}); status.textContent = r.ok ? 'Connected.' : r.detail; } catch (err) { status.textContent = err.message; }
                    }),
                    neo.password_set ? button('Remove password', 'pa-btn pa-btn-danger', async function () {
                        try { await api('PUT', '/connections/graph', { clear_password: true }); status.textContent = 'Password removed.'; } catch (err) { status.textContent = err.message; }
                    }) : null,
                    status,
                ]),
            ]),
        ]));
    }

    function setTab(tab) {
        state.tab = tab;
        try { localStorage.setItem(STORE_TAB, tab); } catch (err) { /* ignore */ }
        Object.keys(state.stageEls.tabs || {}).forEach(function (key) {
            const btn = state.stageEls.tabs[key];
            if (btn) btn.classList.toggle('is-active', key === tab);
        });
        Object.keys(state.stageEls.panels || {}).forEach(function (key) {
            const panel = state.stageEls.panels[key];
            if (panel) panel.hidden = key !== tab;
        });
        const panel = state.stageEls.panels && state.stageEls.panels[tab];
        if (panel) {
            if (tab === 'tools') renderToolsPanel(panel);
            else if (tab === 'runs') renderRunsPanel(panel);
            else if (tab === 'models') renderModelsPanel(panel);
            else if (tab === 'stats') renderStatsPanel(panel);
            else if (tab === 'settings') renderSettingsPanel(panel);
            else if (tab === 'context') renderContextPanel(panel);
            else if (tab === 'workspace') renderWorkspacePanel(panel);
            else if (tab === 'memory') renderMemoryPanel(panel);
            else if (tab === 'artifacts') renderArtifactsPanel(panel);
            else if (tab === 'graph') renderGraphPanel(panel);
            else if (tab === 'workflows') renderWorkflowsPanel(panel);
        }
    }

    function tabButton(key, label) {
        const btn = button(label, 'pa-tab' + (state.tab === key ? ' is-active' : ''), function () { setTab(key); });
        btn.dataset.tab = key;
        if (!state.stageEls.tabs) state.stageEls.tabs = {};
        state.stageEls.tabs[key] = btn;
        return btn;
    }

    function tabPanel(key, content) {
        if (!state.stageEls.panels) state.stageEls.panels = {};
        const panel = h('div', { class: 'pa-tab-panel', 'data-tab': key, role: 'tabpanel' }, [content]);
        panel.hidden = state.tab !== key;
        state.stageEls.panels[key] = panel;
        return panel;
    }

    function renderChatLists() {
        (state.chatListEls || []).forEach(function (host) {
            clear(host);
            if (!state.chats.length) {
                host.appendChild(h('p', { class: 'pa-muted pa-chat-empty', text: 'No conversations yet.' }));
                return;
            }
            state.chats.forEach(function (chat) {
                const item = h('div', { class: 'pa-chat-item' + (state.chat && state.chat.id === chat.id ? ' is-active' : '') }, [
                    h('button', { type: 'button', class: 'pa-chat-open', onclick: function () { openChat(chat.id); } }, [
                        h('span', { class: 'pa-chat-title', text: chat.title || 'New chat' }),
                        h('span', { class: 'pa-chat-meta', text: (chat.message_count || 0) + ' msg · ' + relativeTime(chat.last_message_at || chat.created_at) }),
                    ]),
                    h('div', { class: 'pa-chat-actions' }, [
                        h('button', { type: 'button', class: 'pa-icon-btn', 'aria-label': 'Rename', onclick: function (event) { event.stopPropagation(); renameChat(chat); } }, [icon('chat', 14)]),
                        h('button', { type: 'button', class: 'pa-icon-btn is-danger', 'aria-label': 'Delete', onclick: function (event) { event.stopPropagation(); deleteChat(chat); } }, [icon('trash', 14)]),
                    ]),
                ]);
                host.appendChild(item);
            });
        });
    }

    function openAgentPage() {
        const ctx = currentContext();
        const params = new URLSearchParams();
        if (ctx.route) params.set('from', ctx.route);
        if (ctx.title) params.set('title', ctx.title);
        if (ctx.entity) {
            params.set('entity', ctx.entity.type || '');
            params.set('id', String(ctx.entity.id != null ? ctx.entity.id : ''));
        }
        if (ctx.settings && ctx.settings.project_id) params.set('project', ctx.settings.project_id);
        window.location.href = '/agent?' + params.toString();
    }

    // ---------------------------------------------------------------------
    // panel (inside the SPA)
    // ---------------------------------------------------------------------
    function mountPanel() {
        if (!ROOT) return;
        const launcher = h('button', { type: 'button', class: 'pa-launcher', id: 'pa-launcher',
            'aria-label': 'Open Phonos Copilot', title: 'Phonos Copilot (Ctrl+Shift+A)' }, [icon('spark', 22)]);
        const panel = h('aside', { class: 'pa-panel', id: 'pa-panel', hidden: true, 'aria-label': 'Phonos Copilot' });
        const header = h('header', { class: 'pa-panel-header' }, [
            h('div', { class: 'pa-panel-title' }, [icon('spark', 18), h('strong', { text: 'Copilot' }), h('span', { class: 'pa-beta', text: 'tools' })]),
            h('div', { class: 'pa-panel-header-actions' }, [
                button('', 'pa-icon-btn', openAgentPage, 'external'),
                button('', 'pa-icon-btn', function () { closePanel(); }, 'close'),
            ]),
        ]);
        const tabs = h('nav', { class: 'pa-tabs' }, [
            tabButton('chat', 'Chat'),
            tabButton('models', 'Models'),
            tabButton('chats', 'Chats'),
            tabButton('runs', 'Runs'),
            tabButton('tools', 'Tools'),
            tabButton('context', 'Context'),
            tabButton('stats', 'Usage'),
            tabButton('settings', 'Settings'),
        ]);
        const chatPanel = tabPanel('chat', buildChatPanel());
        const chatsHost = h('div', { class: 'pa-panel-chats' });
        state.chatListEls.push(chatsHost);
        const chatsPanel = tabPanel('chats', h('div', { class: 'pa-panel-chats-wrap' }, [
            h('div', { class: 'pa-panel-head' }, [
                h('div', {}, [h('h2', { text: 'Conversations' }),
                    h('p', { class: 'pa-muted', text: 'Each chat belongs to your account.' })]),
                button('New', 'pa-btn pa-btn-primary pa-btn-sm', newChat, 'plus'),
            ]),
            chatsHost,
        ]));
        const modelsPanel = tabPanel('models', h('div'));
        const runsPanel = tabPanel('runs', h('div'));
        const toolsPanel = tabPanel('tools', h('div'));
        const contextPanel = tabPanel('context', h('div'));
        const statsPanel = tabPanel('stats', h('div'));
        const settingsPanel = tabPanel('settings', h('div'));
        const body = h('div', { class: 'pa-panel-body' }, [chatPanel, chatsPanel, modelsPanel, runsPanel, toolsPanel, contextPanel, statsPanel, settingsPanel]);
        panel.appendChild(header);
        panel.appendChild(tabs);
        panel.appendChild(body);
        ROOT.appendChild(launcher);
        ROOT.appendChild(panel);

        const toggle = function () {
            if (panel.hidden) openPanel(); else closePanel();
        };
        launcher.addEventListener('click', toggle);
        document.querySelectorAll('[data-agent-open]').forEach(function (node) {
            node.addEventListener('click', function (event) {
                event.preventDefault();
                if (MODE === 'panel') toggle(); else window.location.href = '/agent';
            });
        });
        document.addEventListener('keydown', function (event) {
            if (event.ctrlKey && event.shiftKey && (event.key === 'A' || event.key === 'a')) {
                event.preventDefault();
                toggle();
            }
            if (event.key === 'Escape' && !panel.hidden) closePanel();
        });
        window.addEventListener('resize', function () {
            if (window.innerWidth < 720 && !panel.hidden) {
                panel.classList.add('is-mobile');
            } else {
                panel.classList.remove('is-mobile');
            }
        });
        state.stageEls.panel = panel;
        state.stageEls.launcher = launcher;

        // First load in the background so the context/tools are ready when opened.
        Promise.all([loadConfig(), loadProjects().then(loadChats), loadTools()]).then(function () {
            state.context = currentContext();
            renderMessages();
            renderModelPicker();
            renderAutoRun();
            renderPrefControls();
            renderDisabledBanner();
            loadModels();
            const last = Number(localStorage.getItem(STORE_CHAT));
            if (last) openChat(last, { focus: false }).catch(function () { /* ignore */ });
            renderContextPanel(contextPanel);
        }).catch(function (err) {
            showError(err.message);
        });
        setTab(['chat', 'models', 'runs', 'chats', 'tools', 'context', 'stats', 'settings'].indexOf(state.tab) >= 0 ? state.tab : 'chat');
    }

    function openPanel() {
        const panel = state.stageEls.panel;
        if (!panel) return;
        panel.hidden = false;
        state.stageEls.launcher.classList.add('is-open');
        state.context = currentContext();
        if (state.tab === 'context') renderContextPanel(state.stageEls.panels.context);
        focusComposer();
    }

    function closePanel() {
        const panel = state.stageEls.panel;
        if (!panel) return;
        panel.hidden = true;
        state.stageEls.launcher.classList.remove('is-open');
    }

    // ---------------------------------------------------------------------
    // page (/agent)
    // ---------------------------------------------------------------------
    function mountPage() {
        if (!ROOT) return;
        const sidebar = h('aside', { class: 'pa-side' }, [
            h('div', { class: 'pa-side-head' }, [
                h('div', { class: 'pa-side-brand' }, [icon('spark', 20), h('strong', { text: 'Copilot' })]),
                button('New', 'pa-btn pa-btn-primary pa-btn-sm', newChat, 'plus'),
            ]),
            h('div', { class: 'pa-side-project' }, [
                h('label', { class: 'pa-side-section-title', for: 'pa-project-picker', text: 'Project' }),
                (function () {
                    const select = h('select', { id: 'pa-project-picker', class: 'pa-select pa-project-picker', 'aria-label': 'Project for Copilot' });
                    select.addEventListener('change', function () { selectProject(select.value); });
                    state.stageEls.projectPicker = select;
                    return select;
                })(),
                (function () {
                    const link = h('a', { class: 'pa-link pa-project-link', href: '#', hidden: true, text: 'Open project in Phonos' });
                    state.stageEls.projectLink = link;
                    return link;
                })(),
            ]),
            h('div', { class: 'pa-side-section-title', text: 'Chats in this project' }),
            h('div', { class: 'pa-side-list', id: 'pa-chat-list' }),
            h('div', { class: 'pa-side-foot' }, [
                h('span', { class: 'pa-muted', text: 'Phonos data is read-only; workspace edits are undoable.' }),
                h('a', { href: '/dashboard', class: 'pa-link', text: 'Back to workspace' }),
            ]),
        ]);
        const chatPanel = tabPanel('chat', buildChatPanel());
        const workspacePanel = tabPanel('workspace', h('div'));
        const memoryPanel = tabPanel('memory', h('div'));
        const artifactsPanel = tabPanel('artifacts', h('div'));
        const graphPanel = tabPanel('graph', h('div'));
        const workflowsPanel = tabPanel('workflows', h('div'));
        const modelsPanel = tabPanel('models', h('div'));
        const runsPanel = tabPanel('runs', h('div'));
        const toolsPanel = tabPanel('tools', h('div'));
        const contextPanel = tabPanel('context', h('div'));
        const statsPanel = tabPanel('stats', h('div'));
        const settingsPanel = tabPanel('settings', h('div'));
        const topbar = h('header', { class: 'pa-topbar' }, [
            h('div', { class: 'pa-topbar-title' }, [h('h1', { text: 'Phonos Copilot' }),
                h('span', { class: 'pa-muted', text: 'Cowork with your projects, models and 3D context' })]),
            h('nav', { class: 'pa-tabs' }, [
                tabButton('chat', 'Chat'), tabButton('artifacts', 'Artifacts'), tabButton('workspace', 'Workspace'),
                tabButton('graph', 'Graph'), tabButton('workflows', 'Workflows'), tabButton('memory', 'Memory'),
                tabButton('models', 'Models'), tabButton('runs', 'Runs'),
                tabButton('tools', 'Tools'), tabButton('context', 'Context'),
                tabButton('stats', 'Usage'), tabButton('settings', 'Settings'),
            ]),
            h('a', { href: '/dashboard', class: 'pa-btn', text: 'Back to Phonos' }),
        ]);
        state.stageEls.banner = h('div', { class: 'pa-disabled-banner', hidden: true });
        const main = h('main', { class: 'pa-main' }, [topbar, state.stageEls.banner,
            h('div', { class: 'pa-main-body' }, [chatPanel, artifactsPanel, workspacePanel, graphPanel, workflowsPanel, memoryPanel, modelsPanel, runsPanel, toolsPanel, contextPanel, statsPanel, settingsPanel])]);
        const rail = h('aside', { class: 'pa-rail' }, [
            h('div', { class: 'pa-rail-head' }, [h('h2', { text: 'Context' }),
                button('', 'pa-icon-btn', function () {
                    state.context = currentContext();
                    renderContextPanel(contextPanel);
                    renderRail();
                }, 'refresh')]),
            h('div', { class: 'pa-rail-body', id: 'pa-rail-body' }),
        ]);
        const stage = h('div', { class: 'pa-shell' }, [sidebar, main, rail]);
        if (body.dataset.embedded === '1') {
            // Inside a project's Copilot tab: the project is fixed, Phonos is around us.
            stage.classList.add('is-embedded');
            const picker = sidebar.querySelector('.pa-side-project');
            if (picker) picker.hidden = true;
            topbar.querySelectorAll('a.pa-btn').forEach(function (a) { a.hidden = true; });
        }
        ROOT.appendChild(stage);
        state.chatListEls.push(document.getElementById('pa-chat-list'));
        setTab(state.tab);
        renderRail();

        Promise.all([loadConfig(), loadProjects().then(loadChats), loadTools()]).then(function () {
            state.context = currentContext();
            renderMessages();
            renderModelPicker();
            renderAutoRun();
            renderPrefControls();
            renderDisabledBanner();
            loadModels();
            const params = new URLSearchParams(window.location.search);
            // ?chat= wins; otherwise resume the last chat only if it belongs to the selected project.
            const fromUrl = Number(params.get('chat'));
            const stored = Number(localStorage.getItem(STORE_CHAT));
            const last = fromUrl || (state.chats.some(function (c) { return c.id === stored; }) ? stored : 0);
            if (last) openChat(last, { focus: false }).catch(function () { /* ignore */ });
            state.context = currentContext();
            renderContextPanel(contextPanel);
            renderRail();
        }).catch(function (err) { showError(err.message); });
    }

    function renderRail() {
        const host = document.getElementById('pa-rail-body');
        if (!host) return;
        clear(host);
        const ctx = state.context || currentContext();
        const card = h('div', { class: 'pa-context-card' });
        contextLines(ctx).forEach(function (pair) {
            card.appendChild(h('div', { class: 'pa-context-row' }, [
                h('span', { class: 'pa-context-key', text: pair[0] }),
                h('span', { class: 'pa-context-value', text: pair[1] }),
            ]));
        });
        if (!card.children.length) card.appendChild(h('p', { class: 'pa-muted', text: 'Open a project, job or file in the workspace, then reopen this page to carry the context over.' }));
        host.appendChild(card);
        if (state.chat) {
            host.appendChild(h('div', { class: 'pa-rail-meta' }, [
                h('span', { text: state.chat.title || 'New chat' }),
                h('span', { text: (state.chat.message_count || state.messages.length) + ' messages' }),
            ]));
        }
        const suggestions = (ctx && ctx.suggestions) || [];
        if (suggestions.length) {
            host.appendChild(h('h3', { class: 'pa-section-title', text: 'Start here' }));
            const list = h('div', { class: 'pa-suggestions pa-suggestions-stack' });
            suggestions.forEach(function (item) {
                const node = button('', 'pa-suggestion', function () {
                    if (state.stageEls.input) {
                        state.stageEls.input.value = item.text;
                        setTab('chat');
                        focusComposer();
                    }
                });
                node.appendChild(h('strong', { text: item.title || 'Ask' }));
                node.appendChild(h('span', { text: item.text }));
                list.appendChild(node);
            });
            host.appendChild(list);
        }
        host.appendChild(h('div', { class: 'pa-rail-actions' }, [
            button('What can you do here?', 'pa-btn', function () {
                if (state.stageEls.input) {
                    state.stageEls.input.value = 'What can you do here? Use the current view as context.';
                    setTab('chat');
                    focusComposer();
                }
            }, 'spark'),
            button('Summarize this page', 'pa-btn', function () {
                if (state.stageEls.input) {
                    state.stageEls.input.value = 'Summarize what is on this page and what I should pay attention to.';
                    setTab('chat');
                    focusComposer();
                }
            }, 'bolt'),
        ]));

        // Gimel-style Discovery Playbooks / Routines
        const routinesWrap = h('details', { class: 'pa-routines-section', style: 'margin-top:12px;' });
        routinesWrap.appendChild(h('summary', { class: 'pa-section-title', text: 'Discovery Routines' }));
        const routinesList = h('div', { class: 'pa-suggestions pa-suggestions-stack' });
        routinesWrap.appendChild(routinesList);
        host.appendChild(routinesWrap);
        fetch('/api/agent/routines', { credentials: 'same-origin' })
            .then(function (r) { return r.ok ? r.json() : null; })
            .then(function (payload) {
                const items = (payload && payload.routines) || [];
                items.forEach(function (rt) {
                    const node = button('', 'pa-suggestion', function () {
                        if (state.stageEls.input) {
                            state.stageEls.input.value = rt.prompt;
                            setTab('chat');
                            focusComposer();
                        }
                    });
                    node.appendChild(h('strong', { text: '[' + (rt.category || 'Bio') + '] ' + rt.title }));
                    node.appendChild(h('span', { text: rt.prompt.slice(0, 110) + '…' }));
                    routinesList.appendChild(node);
                });
            })
            .catch(function () {});
    }

    // Global bridge for 3D Viewer & Notebook IDE 1-click Copilot prompts
    window.PhonosCopilotAsk = function (promptText) {
        try {
            const openBtn = document.querySelector('[data-agent-open]');
            if (openBtn && MODE !== 'page') openBtn.click();
            setTimeout(function () {
                if (state.stageEls && state.stageEls.input) {
                    state.stageEls.input.value = String(promptText || '');
                    setTab('chat');
                    focusComposer();
                }
            }, 120);
        } catch (_) {}
    };

    // ---------------------------------------------------------------------
    // boot
    // ---------------------------------------------------------------------
    function boot() {
        if (!ROOT) return;
        if (MODE === 'page') mountPage();
        else mountPanel();
        consumePendingAction();
        if (window.PhonosAgentContext) {
            window.PhonosAgentContext.subscribe(function (context) {
                state.context = context;
                renderContextBar();
                if (!state.chat && !state.messages.length) renderMessages();
                if (state.tab === 'context' && state.stageEls.panels && state.stageEls.panels.context) {
                    renderContextPanel(state.stageEls.panels.context);
                }
            });
        }
    }

    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', boot);
    else boot();
})();
