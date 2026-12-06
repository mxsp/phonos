/* Phonos knowledge graph view, shared by the Project page and Copilot.
 *
 *   PhonosGraph.mount(hostElement, {
 *     projectId, projectName,           // omit projectId for the personal graph
 *     csrf,                              // defaults to the page's csrf meta tag / PHONOS_CONFIG
 *     apiBase,                           // defaults to '/api/agent'
 *     onAsk(text), onOpenJob(jobId, name), onOpenFile(fileId, name)   // optional: a button only
 *   })                                   // appears when its callback is given
 *
 * Returns { refresh() }.  Everything from the server is rendered with textContent or SVG
 * attributes, never as HTML.  Styles: css/phonos_graph.css.
 */
(function () {
    'use strict';

    function h(tag, attrs, children) {
        const node = document.createElement(tag);
        if (attrs) {
            Object.keys(attrs).forEach(function (key) {
                const value = attrs[key];
                if (value == null || value === false) return;
                if (key === 'class') node.className = value;
                else if (key === 'text') node.textContent = value;
                else if (key === 'style' && typeof value === 'object') Object.assign(node.style, value);
                else if (key.indexOf('on') === 0 && typeof value === 'function') node.addEventListener(key.slice(2), value);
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

    const ICONS = {
        spark: ['M13 2L3 14h7l-1 8 10-12h-7l1-8z'],
        refresh: ['M23 4v6h-6', 'M1 20v-6h6', 'M3.51 9a9 9 0 0 1 14.85-3.36L23 10', 'M1 14l4.64 4.36A9 9 0 0 0 20.49 15'],
        external: ['M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6', 'M15 3h6v6', 'M10 14L21 3'],
        check: ['M20 6L9 17l-5-5'],
        list: ['M8 6h13', 'M8 12h13', 'M8 18h13', 'M3 6h.01', 'M3 12h.01', 'M3 18h.01'],
        download: ['M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4', 'M7 10l5 5 5-5', 'M12 15V3'],
        save: ['M19 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h11l5 5v11a2 2 0 0 1-2 2z', 'M17 21v-8H7v8', 'M7 3v5h8'],
    };

    function icon(name, size) {
        const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
        const attrs = { viewBox: '0 0 24 24', fill: 'none', stroke: 'currentColor', 'stroke-width': '2',
            'stroke-linecap': 'round', 'stroke-linejoin': 'round', 'aria-hidden': 'true',
            width: String(size || 16), height: String(size || 16) };
        Object.keys(attrs).forEach(function (key) { svg.setAttribute(key, attrs[key]); });
        (ICONS[name] || ICONS.spark).forEach(function (d) {
            const path = document.createElementNS('http://www.w3.org/2000/svg', 'path');
            path.setAttribute('d', d);
            svg.appendChild(path);
        });
        return svg;
    }

    function button(label, className, onClick, iconName) {
        const node = h('button', { type: 'button', class: className || 'pg-btn' }, []);
        if (iconName) node.appendChild(icon(iconName, 16));
        if (label) node.appendChild(h('span', { text: label }));
        if (onClick) node.addEventListener('click', onClick);
        return node;
    }

    async function request(opts, method, path, payload) {
        const csrf = opts.csrf || (document.querySelector('meta[name="csrf-token"]') || {}).content
            || (window.PHONOS_CONFIG && window.PHONOS_CONFIG.csrfToken) || '';
        const options = { method: method, credentials: 'same-origin', headers: { 'Accept': 'application/json' } };
        if (payload !== undefined) {
            options.headers['Content-Type'] = 'application/json';
            options.body = JSON.stringify(payload);
        }
        if (method !== 'GET' && method !== 'HEAD') options.headers['X-CSRF-Token'] = csrf;
        const response = await fetch((opts.apiBase || '/api/agent') + path, options);
        let data = null;
        try { data = await response.json(); } catch (err) { data = null; }
        if (!response.ok) throw new Error((data && (data.message || data.error)) || ('Request failed (' + response.status + ')'));
        return data || {};
    }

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
            host.appendChild(h('div', { class: 'pg-graph-empty' }, [
                h('p', { text: 'The graph is empty.' }),
                h('p', { class: 'pg-muted', text: 'Import the project\'s jobs, models and files, or ask Copilot to record what it finds (proteins, compounds, targets, papers).' }),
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
        const svg = svgEl('svg', { viewBox: [vbX, vbY, vbW, vbH].join(' '), class: 'pg-graph-svg', role: 'img', 'aria-label': 'Knowledge graph with ' + nodes.length + ' nodes' });
        svg.style.setProperty('--pg-graph-font', (12 * unit).toFixed(2) + 'px');
        svg.style.setProperty('--pg-graph-stroke', (1.3 * unit).toFixed(2) + 'px');
        const view = svgEl('g', {});
        svg.appendChild(view);
        const degree = {};
        edges.forEach(function (e) { degree[e.src] = (degree[e.src] || 0) + 1; degree[e.dst] = (degree[e.dst] || 0) + 1; });
        const edgeEls = [];
        edges.forEach(function (e) {
            const a = pos[e.src]; const b = pos[e.dst];
            if (!a || !b) return;
            const line = svgEl('line', { x1: a.x, y1: a.y, x2: b.x, y2: b.y, class: 'pg-graph-edge' });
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
            const g = svgEl('g', { class: 'pg-graph-node', transform: 'translate(' + p.x + ',' + p.y + ')', tabindex: '0', role: 'button', 'aria-label': node.label + ' ' + node.name });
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
        svg.addEventListener('pointerup', function () { drag = null; });
        svg.addEventListener('pointerleave', function () { drag = null; });
        svg.addEventListener('pointermove', function (event) {
            if (!drag) return;
            const rect = svg.getBoundingClientRect();
            tx = drag.tx + ((event.clientX - drag.x) / rect.width) * vbW;
            ty = drag.ty + ((event.clientY - drag.y) / rect.height) * vbH;
            apply();
        });
        host.appendChild(svg);
        const legend = h('div', { class: 'pg-graph-legend' });
        labels.forEach(function (label) {
            legend.appendChild(h('span', { class: 'pg-graph-legend-item' }, [
                h('span', { class: 'pg-graph-swatch', style: 'background:' + graphColor(label, labels) }),
                h('span', { text: label + ' ' + data.stats.labels[label] }),
            ]));
        });
        host.appendChild(legend);
        host._select = function (key) { const el = nodeEls[key]; if (el) el.dispatchEvent(new Event('click')); };
    }

    function mount(host, opts) {
        opts = opts || {};
        const api = function (method, path, payload) { return request(opts, method, path, payload); };
        const projectQuery = function (prefix) { return opts.projectId ? (prefix || '&') + 'project=' + opts.projectId : ''; };
        const projectPayload = function (payload) { return opts.projectId ? Object.assign({ project_id: opts.projectId }, payload || {}) : (payload || {}); };
        const showError = function (message) { errorLine.textContent = message; errorLine.removeAttribute('hidden'); };
        const given = function (fn) { return typeof fn === 'function' ? fn : null; };
        clear(host);
        const project = opts.projectId ? { id: opts.projectId, name: opts.projectName || ('Project ' + opts.projectId) } : null;
        host.appendChild(h('div', { class: 'pg-panel-head' }, [
            h('div', {}, [h('h2', { text: 'Knowledge graph' }),
                h('p', { class: 'pg-muted', text: project ? ('Project "' + project.name + '": proteins, compounds, targets, papers, jobs and how they relate.') : 'Your personal graph. Pick a project to see its graph.' })]),
            h('div', { class: 'pg-panel-actions' }, [
                project ? button('Import project data', 'pg-btn pg-btn-sm', async function () {
                    try {
                        const data = await api('POST', '/graph/import' + projectQuery('?'), projectPayload({}));
                        status.textContent = 'Imported ' + data.jobs + ' jobs, ' + data.files + ' files, ' + data.models + ' models.';
                        load();
                    } catch (err) { showError(err.message); }
                }, 'download') : null,
                given(opts.onAsk) ? button('Ask Copilot', 'pg-btn pg-btn-sm', function () {
                    opts.onAsk('Use the project knowledge graph (graph_query) to ');
                }, 'spark') : null,
                button('', 'pg-icon-btn', function () { load(); }, 'refresh'),
            ]),
        ]));
        const status = h('span', { class: 'pg-muted pg-graph-status', 'aria-live': 'polite' });
        const search = h('input', { type: 'search', class: 'pg-input pg-graph-search', placeholder: 'Find node…', 'aria-label': 'Find node' });
        const labelSel = h('select', { class: 'pg-select pg-select-sm', 'aria-label': 'Filter by label' }, [h('option', { value: '', text: 'All labels' })]);
        const filterBtn = button('Selective', 'pg-btn pg-btn-sm', function () {
            const open = controls.hasAttribute('hidden');
            if (open) { controls.removeAttribute('hidden'); drawControls(); } else controls.setAttribute('hidden', '');
            filterBtn.setAttribute('aria-expanded', open ? 'true' : 'false');
        }, 'list');
        filterBtn.setAttribute('aria-expanded', 'false');
        const tools = h('div', { class: 'pg-graph-tools' }, [search, labelSel, filterBtn, status]);
        const controls = h('div', { class: 'pg-graph-controls', hidden: 'hidden' });
        const errorLine = h('p', { class: 'pg-error', role: 'alert', hidden: 'hidden' });
        const canvas = h('div', { class: 'pg-graph-canvas' });
        const side = h('aside', { class: 'pg-graph-side' }, [h('p', { class: 'pg-muted', text: 'Click a node for details.' })]);
        host.appendChild(tools);
        host.appendChild(controls);
        host.appendChild(errorLine);
        host.appendChild(h('div', { class: 'pg-graph-layout' }, [canvas, side]));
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
            return h('label', { class: 'pg-check pg-check-sm pg-graph-check', title: title || null }, [input, h('span', { text: text })]);
        };
        const drawControls = async function () {
            clear(controls);
            controls.appendChild(h('p', { class: 'pg-muted', text: 'Loading…' }));
            let info;
            try { info = await api('GET', '/graph/policy' + projectQuery('?')); } catch (err) {
                clear(controls); controls.appendChild(h('p', { class: 'pg-error', text: err.message })); return;
            }
            clear(controls);
            const counts = (info.stats && info.stats.labels) || {};
            const relCounts = (info.stats && info.stats.relationships) || {};
            const ingest = { labels_off: info.policy.ingest.labels_off.slice(), sources_off: info.policy.ingest.sources_off.slice() };
            if (!display) display = JSON.parse(JSON.stringify(info.policy.display));
            const reloadView = function () { load(); };

            // Show: instant, reversible, nothing is deleted.
            const show = h('section', { class: 'pg-graph-ctl' }, [
                h('h3', { text: 'Show in this view' }),
                h('p', { class: 'pg-muted', text: 'Hides node types, relationships and sources from the drawing. Nothing is deleted.' }),
            ]);
            info.catalog.layers.forEach(function (layer) {
                const present = layer.labels.filter(function (label) { return counts[label]; });
                if (!present.length) return;
                show.appendChild(h('div', { class: 'pg-graph-group' }, [h('strong', { text: layer.title })].concat(present.map(function (label) {
                    return checkbox(label + ' (' + counts[label] + ')', display.labels_off.indexOf(label) < 0, function (on) { flip(display.labels_off, label, on); reloadView(); });
                }))));
            });
            const relNames = Object.keys(relCounts).sort();
            if (relNames.length) {
                show.appendChild(h('div', { class: 'pg-graph-group' }, [h('strong', { text: 'Relationships' })].concat(relNames.map(function (rel) {
                    return checkbox(rel + ' (' + relCounts[rel] + ')', display.rels_off.indexOf(rel) < 0, function (on) { flip(display.rels_off, rel, on); reloadView(); });
                }))));
            }
            show.appendChild(h('div', { class: 'pg-graph-group' }, [h('strong', { text: 'Added by' })].concat(info.catalog.sources.map(function (src) {
                return checkbox(src.title, display.sources_off.indexOf(src.id) < 0, function (on) { flip(display.sources_off, src.id, on); reloadView(); });
            }))));
            show.appendChild(h('div', { class: 'pg-settings-actions' }, [
                button('Save as default view', 'pg-btn pg-btn-sm', async function () {
                    try {
                        await api('PUT', '/graph/policy' + projectQuery('?'), projectPayload({ display: display }));
                        status.textContent = 'Default view saved.';
                    } catch (err) { showError(err.message); }
                }, 'save'),
                button('Show everything', 'pg-btn pg-btn-sm', function () {
                    display = { labels_off: [], sources_off: [], rels_off: [] };
                    drawControls(); reloadView();
                }),
            ]));

            // Store: decides what is written to this graph at all.
            const store = h('section', { class: 'pg-graph-ctl' }, [
                h('h3', { text: 'Store in this graph' }),
                h('p', { class: 'pg-muted', text: 'Turned-off types are never written: not by the project import, public-database enrichment or Copilot.' }),
            ]);
            info.catalog.layers.forEach(function (layer) {
                store.appendChild(h('div', { class: 'pg-graph-group' }, [h('strong', { text: layer.title })].concat(layer.labels.map(function (label) {
                    return checkbox(label, ingest.labels_off.indexOf(label) < 0, function (on) { flip(ingest.labels_off, label, on); });
                }))));
            });
            store.appendChild(h('div', { class: 'pg-graph-group' }, [h('strong', { text: 'Sources' })].concat(info.catalog.sources.map(function (src) {
                return checkbox(src.title, ingest.sources_off.indexOf(src.id) < 0, function (on) { flip(ingest.sources_off, src.id, on); });
            }))));
            let prune = false;
            store.appendChild(checkbox('Also remove data of turned-off types that is already stored', false, function (on) { prune = on; }));
            store.appendChild(h('div', { class: 'pg-settings-actions' }, [
                button('Save storage rules', 'pg-btn pg-btn-sm pg-btn-primary', async function () {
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
            side.appendChild(h('div', { class: 'pg-graph-node-head' }, [
                h('span', { class: 'pg-art-badge', text: node.label }),
                h('strong', { text: node.name }),
            ]));
            side.appendChild(h('code', { class: 'pg-graph-key', text: node.key }));
            const props = node.props || {};
            const keys = Object.keys(props);
            if (keys.length) {
                const dl = h('dl', { class: 'pg-graph-props' });
                keys.slice(0, 40).forEach(function (key) {
                    dl.appendChild(h('dt', { text: key }));
                    dl.appendChild(h('dd', { text: typeof props[key] === 'object' ? JSON.stringify(props[key]) : String(props[key]) }));
                });
                side.appendChild(dl);
            }
            const rels = (current.edges || []).filter(function (e) { return e.src === node.key || e.dst === node.key; });
            if (rels.length) {
                side.appendChild(h('div', { class: 'pg-tool-detail-label', text: 'Relationships (' + rels.length + ')' }));
                const ul = h('ul', { class: 'pg-graph-rels' });
                rels.slice(0, 60).forEach(function (e) {
                    const other = e.src === node.key ? e.dst : e.src;
                    ul.appendChild(h('li', {}, [
                        h('span', { class: 'pg-muted', text: (e.src === node.key ? '→ ' : '← ') + e.rel + ' ' }),
                        button(other, 'pg-link-btn', function () { if (canvas._select) canvas._select(other); }),
                    ]));
                });
                side.appendChild(ul);
            }
            side.appendChild(h('div', { class: 'pg-settings-actions' }, [
                given(opts.onAsk) ? button('Ask about this', 'pg-btn pg-btn-sm', function () { opts.onAsk('Using the knowledge graph, tell me about ' + node.key + ' (' + node.name + '): '); }, 'spark') : null,
                /^job:/.test(node.key) && given(opts.onOpenJob) ? button('Open job', 'pg-btn pg-btn-sm', function () { opts.onOpenJob(node.key.slice(4), node.name); }, 'external') : null,
                /^file:/.test(node.key) && given(opts.onOpenFile) ? button('Open file', 'pg-btn pg-btn-sm', function () { opts.onOpenFile(node.key.slice(5), node.name); }, 'external') : null,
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
            errorLine.setAttribute('hidden', '');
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
                draw();
            } catch (err) {
                status.textContent = '';
                clear(canvas);
                canvas.appendChild(h('p', { class: 'pg-error', text: err.message }));
            }
        };
        let timer = null;
        search.addEventListener('input', function () { clearTimeout(timer); timer = setTimeout(function () { if (current) draw(); }, 250); });
        labelSel.addEventListener('change', function () { if (current) draw(); });
        load();
        return { refresh: load };
    }

    window.PhonosGraph = { mount: mount };
})();
