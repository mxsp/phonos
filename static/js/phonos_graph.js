/* Phonos knowledge graph view, shared by the Project page and Pandora.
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
        download: ['M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4', 'M7 10l5 5 5-5', 'M12 15V3'],
        save: ['M19 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h11l5 5v11a2 2 0 0 1-2 2z', 'M17 21v-8H7v8', 'M7 3v5h8'],
        plus: ['M12 5v14', 'M5 12h14'],
        minus: ['M5 12h14'],
        fit: ['M15 3h6v6', 'M9 21H3v-6', 'M21 3l-7 7', 'M3 21l7-7'],
        play: ['M6 4l14 8-14 8V4z'],
        settings: ['M12 15a3 3 0 1 0 0-6 3 3 0 0 0 0 6z', 'M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 0 1 0 2.83 2 2 0 0 1-2.83 0l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 0 1-2 2 2 2 0 0 1-2-2v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 0 1-2.83 0 2 2 0 0 1 0-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 0 1-2-2 2 2 0 0 1 2-2h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 0 1 0-2.83 2 2 0 0 1 2.83 0l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 0 1 2-2 2 2 0 0 1 2 2v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 0 1 2.83 0 2 2 0 0 1 0 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9a1.65 1.65 0 0 0 1.51 1H21a2 2 0 0 1 2 2 2 2 0 0 1-2 2h-.09a1.65 1.65 0 0 0-1.51 1z'],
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

    // Node positions survive a refresh and a re-mount of the same graph (personal or one project), so the
    // drawing does not jump around when the graph changes or the view is opened again.
    const MEMOS = {};
    function graphMemo(id) {
        const key = String(id || 'personal');
        if (!MEMOS[key]) MEMOS[key] = { pos: {}, selected: null };
        return MEMOS[key];
    }

    // A number in [0, 1) that depends only on the text: the same graph is laid out the same way every time.
    function seeded(text) {
        let hash = 2166136261;
        for (let i = 0; i < text.length; i += 1) { hash ^= text.charCodeAt(i); hash = Math.imul(hash, 16777619); }
        return ((hash >>> 0) % 100000) / 100000;
    }

    function nodeRadius(degree) { return Math.min(16, 4.5 + Math.sqrt(degree || 0) * 2); }

    // ---- Graph settings (the panel behind the gear), shared by every graph view and kept in this browser.
    const SETTINGS_KEY = 'phonos.graph.settings.v1';
    const SETTING_DEFAULTS = {
        autorun: false,            // opt-in: keep the physics running, so the layout moves live and reacts to drags
        mode3d: false,             // draw the graph in 3D (a canvas with a perspective camera) instead of flat SVG
        spin: true,                // 3D: turn the graph slowly while nothing is hovered, selected or dragged
        orphans: true, arrows: false, colorGroups: true,
        textFade: 0.5, nodeSize: 1, linkWidth: 1,
        center: 0.5, repel: 10, linkForce: 1, linkDistance: 70,
    };
    const SETTINGS = (function () {
        const out = Object.assign({}, SETTING_DEFAULTS, { open: { filters: false, display: true, forces: false } });
        try {
            const saved = JSON.parse(window.localStorage.getItem(SETTINGS_KEY) || 'null');
            if (saved && typeof saved === 'object') {
                Object.keys(SETTING_DEFAULTS).forEach(function (key) {
                    const value = saved[key];
                    if (typeof value === typeof SETTING_DEFAULTS[key] && (typeof value !== 'number' || isFinite(value))) out[key] = value;
                });
                if (saved.open && typeof saved.open === 'object') Object.assign(out.open, saved.open);
            }
        } catch (err) { /* private mode or unreadable: defaults */ }
        return out;
    })();
    function saveSettings() {
        try { window.localStorage.setItem(SETTINGS_KEY, JSON.stringify(SETTINGS)); } catch (err) { /* ignore */ }
    }

    // ---- Force simulation, as in d3-force: link springs, many-body repulsion (Barnes-Hut above 150 nodes),
    // a pull towards the centre, velocity decay, and an "alpha" that cools the layout until it stands still.
    function jiggle() { return (Math.random() - 0.5) * 1e-6; }

    function quad(x0, y0, size) { return { x0: x0, y0: y0, s: size, kids: null, body: null, extra: null, m: 0, cx: 0, cy: 0 }; }
    function quadInsert(q, n, depth) {
        if (!q.kids) {
            if (!q.body) { q.body = n; return; }
            if (depth > 22) { (q.extra = q.extra || []).push(n); return; }   // (nearly) the same spot
            const old = q.body;
            q.body = null;
            q.kids = [null, null, null, null];
            quadInsertKid(q, old, depth);
        }
        quadInsertKid(q, n, depth);
    }
    function quadInsertKid(q, n, depth) {
        const half = q.s / 2;
        const right = n.x >= q.x0 + half ? 1 : 0;
        const down = n.y >= q.y0 + half ? 1 : 0;
        const i = right + down * 2;
        if (!q.kids[i]) q.kids[i] = quad(q.x0 + right * half, q.y0 + down * half, half);
        quadInsert(q.kids[i], n, depth + 1);
    }
    function quadMass(q) {
        let m = 0; let x = 0; let y = 0;
        if (q.kids) {
            q.kids.forEach(function (kid) {
                if (!kid) return;
                quadMass(kid);
                m += kid.m; x += kid.cx * kid.m; y += kid.cy * kid.m;
            });
        } else {
            (q.extra ? [q.body].concat(q.extra) : [q.body]).forEach(function (b) { m += 1; x += b.x; y += b.y; });
        }
        q.m = m; q.cx = x / m; q.cy = y / m;
    }
    function pushApart(n, dx, dy, k, mass) {
        let l = dx * dx + dy * dy;
        if (!l) { dx = jiggle(); dy = jiggle(); l = dx * dx + dy * dy; }
        if (l < 1) l = Math.sqrt(l);
        const w = k * mass / l;
        n.vx += dx * w; n.vy += dy * w;
    }
    function quadPush(q, n, k) {
        if (q.kids) {
            const dx = q.cx - n.x; const dy = q.cy - n.y;
            if (q.s * q.s < 0.81 * (dx * dx + dy * dy)) { pushApart(n, dx, dy, k, q.m); return; }   // far: one body
            for (let i = 0; i < 4; i += 1) if (q.kids[i]) quadPush(q.kids[i], n, k);
            return;
        }
        const all = q.extra ? [q.body].concat(q.extra) : [q.body];
        for (let i = 0; i < all.length; i += 1) if (all[i] !== n) pushApart(n, all[i].x - n.x, all[i].y - n.y, k, 1);
    }
    function manyBody(bodies, k) {
        const n = bodies.length;
        if (n < 2 || !k) return;
        if (n <= 150) {
            for (let i = 0; i < n; i += 1) {
                const a = bodies[i];
                for (let j = i + 1; j < n; j += 1) {
                    const b = bodies[j];
                    let dx = b.x - a.x; let dy = b.y - a.y; let l = dx * dx + dy * dy;
                    if (!l) { dx = jiggle(); dy = jiggle(); l = dx * dx + dy * dy; }
                    if (l < 1) l = Math.sqrt(l);
                    const w = k / l;
                    a.vx += dx * w; a.vy += dy * w; b.vx -= dx * w; b.vy -= dy * w;
                }
            }
            return;
        }
        let x0 = Infinity; let y0 = Infinity; let x1 = -Infinity; let y1 = -Infinity;
        bodies.forEach(function (b) {
            if (b.x < x0) x0 = b.x; if (b.y < y0) y0 = b.y; if (b.x > x1) x1 = b.x; if (b.y > y1) y1 = b.y;
        });
        const root = quad(x0, y0, Math.max(x1 - x0, y1 - y0, 1) * 1.0001);
        bodies.forEach(function (b) { quadInsert(root, b, 0); });
        quadMass(root);
        bodies.forEach(function (b) { quadPush(root, b, k); });
    }

    // bodies: [{x, y, vx, vy, fx, fy}] (fx/fy pin a body while it is dragged); links: [{source, target}].
    // The forces are read from `settings` on every tick, so a slider takes effect at once.
    function createSimulation(bodies, links, settings) {
        const count = new Map();
        links.forEach(function (l) {
            count.set(l.source, (count.get(l.source) || 0) + 1);
            count.set(l.target, (count.get(l.target) || 0) + 1);
        });
        links.forEach(function (l) {
            const s = count.get(l.source); const t = count.get(l.target);
            l.bias = s / (s + t);
            l.strength = 1 / Math.min(s, t);
        });
        const sim = { alpha: 1, alphaTarget: 0, alphaMin: 0.002, alphaDecay: 1 - Math.pow(0.002, 1 / 300), velocityDecay: 0.42 };
        sim.tick = function () {
            sim.alpha += (sim.alphaTarget - sim.alpha) * sim.alphaDecay;
            const alpha = sim.alpha;
            const linkK = settings.linkForce;
            const dist = settings.linkDistance;
            if (linkK > 0) {
                for (let i = 0; i < links.length; i += 1) {
                    const l = links[i]; const s = l.source; const t = l.target;
                    let x = t.x + t.vx - s.x - s.vx || jiggle();
                    let y = t.y + t.vy - s.y - s.vy || jiggle();
                    let d = Math.sqrt(x * x + y * y);
                    d = (d - dist) / d * alpha * l.strength * linkK;
                    x *= d; y *= d;
                    t.vx -= x * l.bias; t.vy -= y * l.bias;
                    s.vx += x * (1 - l.bias); s.vy += y * (1 - l.bias);
                }
            }
            manyBody(bodies, -settings.repel * 6 * alpha);
            const c = settings.center * 0.1 * alpha;
            const keep = 1 - sim.velocityDecay;
            for (let i = 0; i < bodies.length; i += 1) {
                const b = bodies[i];
                if (b.fx != null) { b.x = b.fx; b.y = b.fy; b.vx = 0; b.vy = 0; continue; }
                b.vx = (b.vx - b.x * c) * keep; b.vy = (b.vy - b.y * c) * keep;
                b.x += b.vx; b.y += b.vy;
            }
        };
        // Run to rest at once (no animation).
        sim.settle = function (maxTicks) {
            for (let i = 0; i < (maxTicks || 300) && sim.alpha > sim.alphaMin; i += 1) sim.tick();
        };
        return sim;
    }

    // ---- Rows of the settings panel (the gear), shared by the flat and the 3D view.
    function gsSwitchRow(text, key, hint, onChange) {
        const input = h('input', { type: 'checkbox', class: 'pg-switch-input', role: 'switch' });
        input.checked = !!SETTINGS[key];
        input.addEventListener('change', function () { SETTINGS[key] = input.checked; saveSettings(); onChange(input.checked); });
        return h('label', { class: 'pg-gs-row', title: hint || null }, [
            h('span', { class: 'pg-gs-label', text: text }), input, h('span', { class: 'pg-switch', 'aria-hidden': 'true' })]);
    }
    function gsSliderRow(text, key, min, max, stepBy, onInput) {
        const shown = function () { return String(Math.round(SETTINGS[key] * 100) / 100); };
        const value = h('span', { class: 'pg-gs-val', text: shown() });
        const input = h('input', { type: 'range', class: 'pg-gs-range', min: String(min), max: String(max), step: String(stepBy), 'aria-label': text });
        input.value = String(SETTINGS[key]);
        input.addEventListener('input', function () { SETTINGS[key] = parseFloat(input.value); value.textContent = shown(); onInput(); });
        input.addEventListener('change', saveSettings);
        return h('label', { class: 'pg-gs-row pg-gs-slider' }, [h('span', { class: 'pg-gs-label' }, [text, value]), input]);
    }
    function gsSection(id, title, rows) {
        const S = SETTINGS;
        const content = h('div', { class: 'pg-gs-body' }, rows);
        const head = h('button', { type: 'button', class: 'pg-gs-head', 'aria-expanded': S.open[id] ? 'true' : 'false' },
            [h('span', { class: 'pg-gs-chev', 'aria-hidden': 'true' }), h('span', { text: title })]);
        content.hidden = !S.open[id];
        head.addEventListener('click', function () {
            S.open[id] = !S.open[id];
            content.hidden = !S.open[id];
            head.setAttribute('aria-expanded', S.open[id] ? 'true' : 'false');
            saveSettings();
        });
        return h('div', { class: 'pg-gs-section' }, [head, content]);
    }
    // The gear button that opens `panel`; the open state is kept in memo.panel.
    function gsGear(memo, panel) {
        const gear = button('', 'pg-icon-btn pg-graph-ctl pg-gs-gear', null, 'settings');
        gear.setAttribute('aria-label', 'Graph settings');
        gear.title = 'Graph settings';
        const setPanel = function (open) {
            memo.panel = !!open;
            panel.hidden = !open;
            gear.classList.toggle('is-active', !!open);
            gear.setAttribute('aria-expanded', open ? 'true' : 'false');
        };
        gear.addEventListener('click', function () { setPanel(panel.hidden); });
        panel.addEventListener('keydown', function (event) {
            if (event.key === 'Escape') { event.stopPropagation(); setPanel(false); gear.focus(); }
        });
        setPanel(!!memo.panel);
        return gear;
    }
    // The "2D / 3D" switch in the top-right controls: shows the view you get by clicking it.
    function modeButton(opts) {
        const to3d = !SETTINGS.mode3d;
        const btn = h('button', { type: 'button', class: 'pg-graph-ctl pg-graph-autorun pg-graph-mode',
            title: to3d ? 'Show the graph in 3D: drag to rotate, scroll to zoom' : 'Back to the flat 2D graph',
            'aria-label': to3d ? 'Switch to the 3D graph' : 'Switch to the flat 2D graph' }, [h('span', { text: to3d ? '3D' : '2D' })]);
        btn.addEventListener('click', function () {
            SETTINGS.mode3d = to3d;
            saveSettings();
            if (typeof opts.rebuild === 'function') opts.rebuild();
        });
        return btn;
    }

    function svgEl(tag, attrs) {
        const el = document.createElementNS('http://www.w3.org/2000/svg', tag);
        Object.keys(attrs || {}).forEach(function (key) { el.setAttribute(key, attrs[key]); });
        return el;
    }

    let markerSeq = 0;

    // Draws the graph into host and returns a handle: select(key, center), highlight(query), next(), fit().
    //   opts.onSelect(node | null)   a node was chosen (null: the selection was cleared)
    //   opts.memo                    { pos, selected, panel } kept between draws of the same graph
    //   opts.rebuild()               draw again (a setting changed which nodes are drawn)
    // With SETTINGS.autorun the simulation runs live (animated, a dragged node pulls its neighbours along);
    // without it the layout is computed at once and stands still.
    function renderGraphCanvas(host, data, opts) {
        if (SETTINGS.mode3d && (data.nodes || []).length) return renderGraph3D(host, data, opts);
        if (host._pgResize) { host._pgResize.disconnect(); host._pgResize = null; }
        if (host._pgStop) { host._pgStop(); host._pgStop = null; }
        clear(host);
        const S = SETTINGS;
        const memo = opts.memo || { pos: {}, selected: null };
        const allNodes = data.nodes || [];
        const allEdges = (data.edges || []).filter(function (e) { return e.src !== e.dst; });
        if (!allNodes.length) {
            host.appendChild(h('div', { class: 'pg-graph-empty' }, [
                h('p', { text: 'The graph is empty.' }),
                h('p', { class: 'pg-muted', text: 'Run Auto-Map to scan this project\'s files, structures, sequences, jobs, team members and chat — or ask Pandora to add scientific findings.' }),
                opts.onAutoMap ? button('Auto-Map project', 'pg-btn pg-btn-primary', opts.onAutoMap, 'spark') : null,
            ]));
            return null;
        }
        // Orphans (no relationship at all) can be left out, as in Obsidian; never all of the graph.
        const present = {};
        allNodes.forEach(function (node) { present[node.key] = true; });
        const linked = {};
        allEdges.forEach(function (e) { if (present[e.src] && present[e.dst]) { linked[e.src] = true; linked[e.dst] = true; } });
        const nodes = S.orphans || !Object.keys(linked).length ? allNodes : allNodes.filter(function (node) { return linked[node.key]; });
        const hiddenOrphans = allNodes.length - nodes.length;

        let width = Math.max(320, host.clientWidth || 800);   // follows the canvas (see resize below)
        const top = host.getBoundingClientRect().top;
        const room = window.innerHeight - (top > 0 ? top : 220) - 70;
        const height = Math.round(Math.max(380, Math.min(900, room > 0 ? room : width * 0.62)));
        const labels = Object.keys((data.stats && data.stats.labels) || {}).sort();
        allNodes.forEach(function (node) { if (labels.indexOf(node.label) < 0) labels.push(node.label); });
        const byKey = {};
        nodes.forEach(function (node) { byKey[node.key] = node; });
        const edges = allEdges.filter(function (e) { return byKey[e.src] && byKey[e.dst]; });
        const degree = {};
        const neighbours = {};
        edges.forEach(function (e) {
            degree[e.src] = (degree[e.src] || 0) + 1; degree[e.dst] = (degree[e.dst] || 0) + 1;
            (neighbours[e.src] = neighbours[e.src] || {})[e.dst] = true;
            (neighbours[e.dst] = neighbours[e.dst] || {})[e.src] = true;
        });
        // A graph that is only partly shown knows each node's real number of relationships.
        nodes.forEach(function (node) { if (node.degree > (degree[node.key] || 0)) degree[node.key] = node.degree; });
        // One SVG element per node and line is fine for hundreds. Larger graphs are painted on a canvas under
        // the (then empty) SVG, which keeps the gestures, the zoom and the settings.
        const big = nodes.length > 400 || edges.length > 1200;
        const radius = function (key) { return nodeRadius(degree[key]) * S.nodeSize * (big ? 0.5 : 1); };
        // Hubs of a large graph need more room around them; the sliders still work, from a stronger base.
        const forces = !big ? S : {
            get repel() { return S.repel * 4; }, get linkForce() { return S.linkForce; },
            get linkDistance() { return S.linkDistance * 0.8; }, get center() { return S.center * 0.7; },
        };

        // ---- bodies: a node drawn before starts where it was (positions live in memo.pos, which holds these
        // very objects, so they survive a refresh); a new one starts beside a placed neighbour, else on a spiral.
        const ranked = nodes.slice().sort(function (a, b) { return (degree[b.key] || 0) - (degree[a.key] || 0); });
        const body = {};
        let warm = 0;
        ranked.forEach(function (node) {
            const p = memo.pos[node.key];
            const ok = !!p && isFinite(p.x) && isFinite(p.y);
            if (ok) warm += 1;
            body[node.key] = { key: node.key, x: ok ? p.x : NaN, y: ok ? p.y : NaN, vx: 0, vy: 0, fx: null, fy: null };
            memo.pos[node.key] = body[node.key];
        });
        const seed = function (all) {
            let spiral = 0;
            ranked.forEach(function (node) {
                const b = body[node.key];
                if (!all && isFinite(b.x)) return;
                b.vx = 0; b.vy = 0;
                const angle = seeded(node.key + '#a') * Math.PI * 2;
                const near = all ? null : Object.keys(neighbours[node.key] || {})
                    .map(function (key) { return body[key]; }).filter(function (o) { return o && isFinite(o.x); })[0];
                if (near) { b.x = near.x + Math.cos(angle) * 24; b.y = near.y + Math.sin(angle) * 24; return; }
                const r = 12 * Math.sqrt(0.5 + spiral);
                const t = spiral * Math.PI * (3 - Math.sqrt(5));
                spiral += 1;
                b.x = r * Math.cos(t); b.y = r * Math.sin(t);
            });
        };
        seed(false);
        const sim = createSimulation(ranked.map(function (node) { return body[node.key]; }),
            edges.map(function (e) { return { source: body[e.src], target: body[e.dst] }; }), forces);
        sim.alpha = warm === nodes.length ? 0 : (warm / nodes.length > 0.6 ? 0.3 : 1);
        if (!S.autorun && !big) sim.settle(300);

        const svg = svgEl('svg', { viewBox: '0 0 ' + width + ' ' + height, class: 'pg-graph-svg',
            role: 'group', 'aria-label': 'Knowledge graph with ' + nodes.length + ' nodes and ' + edges.length + ' relationships' });
        svg.style.height = height + 'px';
        const seq = (markerSeq += 1);
        const marker = function (id, cls) {
            const m = svgEl('marker', { id: id, viewBox: '0 0 10 10', refX: '9', refY: '5', markerWidth: '6', markerHeight: '6', orient: 'auto-start-reverse', markerUnits: 'strokeWidth' });
            m.appendChild(svgEl('path', { d: 'M0,1 L10,5 L0,9 z', class: cls }));
            return m;
        };
        const arrow = 'pg-arrow-' + seq;
        const arrowHot = 'pg-arrow-hot-' + seq;
        const defs = svgEl('defs', {});
        defs.appendChild(marker(arrow, 'pg-graph-arrow'));
        defs.appendChild(marker(arrowHot, 'pg-graph-arrow is-hot'));
        svg.appendChild(defs);
        const view = svgEl('g', {});
        const edgeLayer = svgEl('g', { class: 'pg-graph-edges' });
        const edgeLabelLayer = svgEl('g', { class: 'pg-graph-edge-labels' });
        const nodeLayer = svgEl('g', { class: 'pg-graph-nodes' });
        view.appendChild(edgeLayer); view.appendChild(nodeLayer); view.appendChild(edgeLabelLayer);
        svg.appendChild(view);

        // Edges: parallel relationships between the same two nodes bend apart so each stays visible.
        const pairs = {};
        const edgeRecs = [];
        edges.forEach(function (e) {
            const pair = e.src < e.dst ? e.src + '\u0000' + e.dst : e.dst + '\u0000' + e.src;
            const rec = { e: e, pair: pair, el: null, label: null };
            (pairs[pair] = pairs[pair] || []).push(rec);
            edgeRecs.push(rec);
        });
        Object.keys(pairs).forEach(function (pair) {
            const list = pairs[pair];
            list.forEach(function (rec, i) {
                const off = (i - (list.length - 1) / 2) * 22;
                rec.offset = rec.e.src < rec.e.dst ? off : -off;   // same side whatever the direction
            });
        });
        const incident = {};
        const geometry = function (rec) {
            const a = body[rec.e.src]; const b = body[rec.e.dst];
            const dx = b.x - a.x; const dy = b.y - a.y;
            const d = Math.sqrt(dx * dx + dy * dy) || 0.01;
            const ux = dx / d; const uy = dy / d;
            const nx = -uy; const ny = ux;
            const cx = (a.x + b.x) / 2 + nx * rec.offset * 2; const cy = (a.y + b.y) / 2 + ny * rec.offset * 2;
            const ra = radius(rec.e.src); const rb = radius(rec.e.dst) + (S.arrows ? 1.5 : 0);
            // shorten both ends to the circles, along the direction the line leaves / enters them
            const sdx = (rec.offset ? cx : b.x) - a.x; const sdy = (rec.offset ? cy : b.y) - a.y;
            const sl = Math.sqrt(sdx * sdx + sdy * sdy) || 0.01;
            const edx = b.x - (rec.offset ? cx : a.x); const edy = b.y - (rec.offset ? cy : a.y);
            const el = Math.sqrt(edx * edx + edy * edy) || 0.01;
            const sx = (a.x + sdx / sl * ra).toFixed(2); const sy = (a.y + sdy / sl * ra).toFixed(2);
            const ex = (b.x - edx / el * rb).toFixed(2); const ey = (b.y - edy / el * rb).toFixed(2);
            const d2 = rec.offset ? 'M' + sx + ',' + sy + ' Q' + cx.toFixed(2) + ',' + cy.toFixed(2) + ' ' + ex + ',' + ey : 'M' + sx + ',' + sy + ' L' + ex + ',' + ey;
            // point at t (0 = source, 1 = target) on the line or curve, for the relationship's name
            const at = function (t) {
                if (!rec.offset) return { x: a.x + (b.x - a.x) * t, y: a.y + (b.y - a.y) * t };
                const u = 1 - t;
                return { x: u * u * a.x + 2 * u * t * cx + t * t * b.x, y: u * u * a.y + 2 * u * t * cy + t * t * b.y };
            };
            return { d: d2, at: at };
        };
        const setMarker = function (rec, hot) {
            if (big) return;
            if (S.arrows) rec.el.setAttribute('marker-end', 'url(#' + (hot ? arrowHot : arrow) + ')');
            else rec.el.removeAttribute('marker-end');
        };
        edgeRecs.forEach(function (rec) {
            if (big) {
                (incident[rec.e.src] = incident[rec.e.src] || []).push(rec);
                (incident[rec.e.dst] = incident[rec.e.dst] || []).push(rec);
                return;
            }
            const path = svgEl('path', { class: 'pg-graph-edge' });
            const title = svgEl('title', {});
            title.textContent = (byKey[rec.e.src].name || rec.e.src) + ' —' + rec.e.rel + '→ ' + (byKey[rec.e.dst].name || rec.e.dst);
            path.appendChild(title);
            rec.el = path;
            setMarker(rec, false);
            edgeLayer.appendChild(path);
            (incident[rec.e.src] = incident[rec.e.src] || []).push(rec);
            (incident[rec.e.dst] = incident[rec.e.dst] || []).push(rec);
        });

        // Nodes: a dot sized by its relationships, its name underneath. Names fade in with zoom (the "text fade
        // threshold") and always show next to what is hovered, selected or found.
        const nodeEls = {};
        const circles = {};
        const texts = {};
        if (!big) nodes.forEach(function (node) {
            const r = radius(node.key);
            const g = svgEl('g', { class: 'pg-graph-node', tabindex: '0', role: 'button',
                'aria-label': node.label + ' ' + (node.name || node.key) + ', ' + (degree[node.key] || 0) + ' relationships' });
            g.dataset.key = node.key;
            g.dataset.label = node.label;
            g.style.setProperty('--pg-type-color', graphColor(node.label, labels));
            circles[node.key] = svgEl('circle', { r: r });
            g.appendChild(circles[node.key]);
            texts[node.key] = svgEl('text', { y: r, dy: '1.15em', 'text-anchor': 'middle' });
            texts[node.key].textContent = String(node.name || node.key).slice(0, 32);
            g.appendChild(texts[node.key]);
            const title = svgEl('title', {});
            title.textContent = node.label + ': ' + (node.name || node.key) + ' (' + (degree[node.key] || 0) + ' relationships)';
            g.appendChild(title);
            nodeEls[node.key] = g;
            nodeLayer.appendChild(g);
        });
        const placeNode = function (key) {
            if (big) { paint(); return; }
            const b = body[key];
            nodeEls[key].setAttribute('transform', 'translate(' + b.x.toFixed(2) + ',' + b.y.toFixed(2) + ')');
        };
        const placeEdge = function (rec) {
            if (big) return;
            const geo = geometry(rec);
            rec.el.setAttribute('d', geo.d);
            if (rec.label) { const p = geo.at(rec.labelT); rec.label.setAttribute('x', p.x); rec.label.setAttribute('y', p.y); }
        };
        const drawAll = function () {
            if (big) { paint(); return; }
            nodes.forEach(function (node) { placeNode(node.key); });
            edgeRecs.forEach(placeEdge);
        };

        // ---- highlight state: hover, selection, legend type, search hits
        let hoverKey = null;
        let selectedKey = null;
        let typeLabel = null;
        let hits = [];
        let hitSet = {};
        let searching = false;
        let hitIndex = -1;
        const paintFocus = function () {
            const key = hoverKey || selectedKey;
            if (big) { paint(); return; }
            svg.classList.toggle('has-focus', !!key);
            const near = key ? (neighbours[key] || {}) : {};
            Object.keys(nodeEls).forEach(function (k) {
                nodeEls[k].classList.toggle('is-focus', k === key);
                nodeEls[k].classList.toggle('is-near', !!near[k]);
                nodeEls[k].classList.toggle('is-selected', k === selectedKey);
            });
            clear(edgeLabelLayer);
            // Relationship names sit out toward the neighbour, so a hub's names spread around it. A hovered hub
            // with very many relationships shows them only once it is selected.
            const hotCount = key ? (incident[key] || []).length : 0;
            const named = key && (key === selectedKey || hotCount <= 14);
            edgeRecs.forEach(function (rec) {
                const hot = !!key && (rec.e.src === key || rec.e.dst === key);
                rec.el.classList.toggle('is-hot', hot);
                setMarker(rec, hot);
                rec.label = null;
                if (hot && named) {
                    rec.labelT = rec.e.src === key ? 0.62 : 0.38;
                    const p = geometry(rec).at(rec.labelT);
                    const label = svgEl('text', { class: 'pg-graph-edge-label', x: p.x, y: p.y, dy: '-0.35em', 'text-anchor': 'middle' });
                    label.textContent = rec.e.rel.replace(/_/g, ' ').toLowerCase();
                    edgeLabelLayer.appendChild(label);
                    rec.label = label;
                }
            });
        };
        const paintType = function () {
            svg.classList.toggle('has-type', !!typeLabel);
            if (big) paint();
            Object.keys(nodeEls).forEach(function (k) { nodeEls[k].classList.toggle('is-type', !!typeLabel && byKey[k].label === typeLabel); });
            legend.querySelectorAll('.pg-graph-legend-item').forEach(function (item) {
                const on = item.dataset.label === typeLabel;
                item.classList.toggle('is-active', on);
                item.setAttribute('aria-pressed', on ? 'true' : 'false');
            });
        };

        // ---- zoom and pan (in viewBox units; the viewBox is the visible window onto the layout)
        let scale = 1; let tx = 0; let ty = 0;

        // ---- large graphs: everything is painted on one canvas, at most once per frame
        const paintCanvas = big ? h('canvas', { class: 'pg-graph-paint', 'aria-hidden': 'true' }) : null;
        let paintQueued = 0;
        const paint = function () {
            if (!big || paintQueued) return;
            paintQueued = requestAnimationFrame(function () { paintQueued = 0; if (host.isConnected) paintNow(); });
        };
        const nearest = function (c) {   // the node under a point (viewBox units)
            const x = (c.x - tx) / scale; const y = (c.y - ty) / scale;
            let best = null; let bestD = Infinity;
            for (let i = 0; i < nodes.length; i += 1) {
                const b = body[nodes[i].key]; const dx = b.x - x; const dy = b.y - y;
                const d = Math.sqrt(dx * dx + dy * dy) - radius(nodes[i].key);
                if (d < bestD) { bestD = d; best = nodes[i].key; }
            }
            return bestD * scale <= 5 ? best : null;
        };
        const paintNow = function () {
            const dpr = Math.min(2, window.devicePixelRatio || 1);
            if (paintCanvas.width !== Math.round(width * dpr) || paintCanvas.height !== Math.round(height * dpr)) {
                paintCanvas.width = Math.round(width * dpr); paintCanvas.height = Math.round(height * dpr);
                paintCanvas.style.height = height + 'px';
            }
            const ctx = paintCanvas.getContext('2d');
            const css = getComputedStyle(host);
            const pick = function (name, other) { return css.getPropertyValue(name).trim() || other; };
            const accent = pick('--pg-graph-accent', '#a882ff'); const plain = pick('--pg-graph-node', '#9a9a9a');
            const line = pick('--pg-graph-line', 'rgba(220,221,222,0.17)'); const ink = pick('--pg-graph-text', '#dadada');
            ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
            ctx.clearRect(0, 0, width, height);
            ctx.setTransform(dpr * scale, 0, 0, dpr * scale, dpr * tx, dpr * ty);
            const x0 = -tx / scale - 40; const x1 = (width - tx) / scale + 40;
            const y0 = -ty / scale - 40; const y1 = (height - ty) / scale + 40;
            const key = hoverKey || selectedKey;
            const near = key ? (neighbours[key] || {}) : {};
            const found = hits.length ? hitSet : null;
            const lit = function (node) {
                if (key) return node.key === key || !!near[node.key];
                if (searching) return !!(found && found[node.key]);
                return !typeLabel || node.label === typeLabel;
            };
            const muted = !!key || searching || !!typeLabel;
            ctx.lineWidth = S.linkWidth / Math.max(scale, 1);
            ctx.globalAlpha = muted ? 0.3 : 1;
            ctx.strokeStyle = line;
            ctx.beginPath();
            edgeRecs.forEach(function (rec) {
                const a = body[rec.e.src]; const b = body[rec.e.dst];
                if (Math.max(a.x, b.x) < x0 || Math.min(a.x, b.x) > x1 || Math.max(a.y, b.y) < y0 || Math.min(a.y, b.y) > y1) return;
                ctx.moveTo(a.x, a.y); ctx.lineTo(b.x, b.y);
            });
            ctx.stroke();
            const hot = key ? (incident[key] || []) : [];
            if (hot.length) {
                ctx.globalAlpha = 1; ctx.strokeStyle = accent; ctx.lineWidth = 1.6 * S.linkWidth / Math.max(scale, 1);
                ctx.beginPath();
                hot.forEach(function (rec) { const a = body[rec.e.src]; const b = body[rec.e.dst]; ctx.moveTo(a.x, a.y); ctx.lineTo(b.x, b.y); });
                ctx.stroke();
            }
            const groups = new Map();
            const inView = [];
            ranked.forEach(function (node) {
                const b = body[node.key];
                if (b.x < x0 || b.x > x1 || b.y < y0 || b.y > y1) return;
                inView.push(node);
                const id = (lit(node) ? '1' : '0') + (node.key === key ? accent : (S.colorGroups ? graphColor(node.label, labels) : plain));
                if (!groups.has(id)) groups.set(id, []);
                groups.get(id).push(node);
            });
            const least = 1.3 / scale;
            groups.forEach(function (list, id) {
                ctx.globalAlpha = id.charAt(0) === '1' ? 1 : 0.16;
                ctx.fillStyle = id.slice(1);
                ctx.beginPath();
                list.forEach(function (node) {
                    const b = body[node.key]; const r = Math.max(least, radius(node.key));
                    ctx.moveTo(b.x + r, b.y); ctx.arc(b.x, b.y, r, 0, Math.PI * 2);
                });
                ctx.fill();
            });
            if (selectedKey && body[selectedKey]) {
                const b = body[selectedKey];
                ctx.globalAlpha = 1; ctx.strokeStyle = accent; ctx.lineWidth = 2.4 / scale;
                ctx.beginPath(); ctx.arc(b.x, b.y, radius(selectedKey) + 3 / scale, 0, Math.PI * 2); ctx.stroke();
            }
            // Names: the hovered node and its neighbours first, then the best connected ones, where there is room.
            const taken = {};
            const size = 11.5 / scale;
            ctx.textAlign = 'center'; ctx.textBaseline = 'top'; ctx.lineJoin = 'round';
            const name = function (node, strong) {
                const b = body[node.key]; const ny = b.y + radius(node.key) + 3 / scale;
                const cx = Math.round((b.x * scale + tx) / 96); const cy = Math.round((ny * scale + ty) / 16);
                if (!strong && (taken[cx + ':' + cy] || taken[(cx - 1) + ':' + cy] || taken[(cx + 1) + ':' + cy])) return false;
                taken[cx + ':' + cy] = true;
                const text = String(node.name || node.key).slice(0, 32);
                ctx.font = (strong ? '600 ' : '') + size + 'px Inter, sans-serif';
                ctx.strokeStyle = 'rgba(20, 20, 22, 0.85)'; ctx.lineWidth = 3 / scale;
                ctx.strokeText(text, b.x, ny);
                ctx.fillStyle = strong ? '#fff' : ink;
                ctx.fillText(text, b.x, ny);
                return true;
            };
            ctx.globalAlpha = 1;
            if (key && byKey[key]) name(byKey[key], true);
            let room = Math.max(12, Math.round(width * height / 14000));
            for (let i = 0; i < inView.length && room > 0; i += 1) {
                if (inView[i].key !== key && (!muted || lit(inView[i])) && name(inView[i], false)) room -= 1;
            }
            if (key && (key === selectedKey || hot.length <= 14)) {
                ctx.font = 10 / scale + 'px ui-monospace, monospace'; ctx.fillStyle = accent;
                hot.slice(0, 40).forEach(function (rec) {
                    const p = geometry(rec).at(rec.e.src === key ? 0.62 : 0.38);
                    ctx.fillText(rec.e.rel.replace(/_/g, ' ').toLowerCase(), p.x, p.y);
                });
            }
        };
        let userView = false;   // the user zoomed, panned or dragged: stop fitting the view to the layout
        const apply = function () {
            view.setAttribute('transform', 'translate(' + tx + ',' + ty + ') scale(' + scale + ')');
            svg.style.setProperty('--pg-k', String(scale));
            // names fade in over one zoom doubling, ending at 2^textFade
            const fade = Math.max(0, Math.min(1, Math.log2(scale) - S.textFade + 1));
            svg.style.setProperty('--pg-text-o', fade.toFixed(2));
            svg.classList.toggle('no-text', fade <= 0.01);   // faded out: skip drawing the names at all
            svg.style.setProperty('--pg-link-w', String(S.linkWidth));
            svg.classList.toggle('is-grouped', !!S.colorGroups);
            if (big) paint();
        };
        const toSvg = function (clientX, clientY) {
            const ctm = svg.getScreenCTM();
            if (!ctm) return { x: 0, y: 0 };
            const pt = svg.createSVGPoint();
            pt.x = clientX; pt.y = clientY;
            const out = pt.matrixTransform(ctm.inverse());
            return { x: out.x, y: out.y };
        };
        const zoomAt = function (factor, cx, cy) {
            const next = Math.max(big ? 0.02 : 0.1, Math.min(8, scale * factor));
            const f = next / scale;
            tx = cx - (cx - tx) * f; ty = cy - (cy - ty) * f;
            scale = next;
            userView = true;
            apply();
        };
        // smooth: ease towards the fitted view (used every frame while the layout moves)
        const fit = function (smooth) {
            let minX = Infinity; let minY = Infinity; let maxX = -Infinity; let maxY = -Infinity;
            nodes.forEach(function (node) {
                const b = body[node.key]; const r = radius(node.key);
                minX = Math.min(minX, b.x - r - 30); maxX = Math.max(maxX, b.x + r + 30);   // + room for the name
                minY = Math.min(minY, b.y - r); maxY = Math.max(maxY, b.y + r + 18);
            });
            const pad = 28;
            const s = Math.max(big ? 0.02 : 0.1, Math.min(2.2, Math.min(width / (maxX - minX + pad * 2), height / (maxY - minY + pad * 2))));
            const x = width / 2 - s * (minX + maxX) / 2;
            const y = height / 2 - s * (minY + maxY) / 2;
            if (smooth) { scale += (s - scale) * 0.12; tx += (x - tx) * 0.12; ty += (y - ty) * 0.12; }
            else { scale = s; tx = x; ty = y; }
            userView = false;
            apply();
        };
        const centerOn = function (key) {
            const b = body[key];
            if (!b) return;
            if (scale < 1) scale = 1;
            tx = width / 2 - scale * b.x; ty = height / 2 - scale * b.y;
            userView = true;
            apply();
        };
        // The canvas changes width when a sidebar opens or the window is resized: widen the viewBox with it,
        // so the drawing is not shrunk into the middle.
        const resize = function () {
            if (!host.isConnected || !host.clientWidth) return;
            const next = Math.max(320, host.clientWidth);
            if (Math.abs(next - width) < 4) return;
            const shift = (next - width) / 2;
            width = next;
            svg.setAttribute('viewBox', '0 0 ' + width + ' ' + height);
            if (userView) { tx += shift; apply(); } else fit(false);
            if (big) paint();
        };
        if (window.ResizeObserver) {
            host._pgResize = new ResizeObserver(function () { resize(); });
            host._pgResize.observe(host);
        }

        // ---- the live loop. It runs while the layout is warm and stops by itself once it stands still; a drag
        // or a changed force warms it up again. Only with autorun, or once for "Animate".
        let frame = 0;
        let follow = null;                 // a node picked from the search or the list stays centred while the layout settles
        let oneShot = big && !S.autorun;   // a large layout unfolds in view instead of blocking the page
        // While it moves, a large graph draws only the names next to the focus (text is the costly part).
        if (nodes.length > 250) svg.classList.add('is-large');
        const stop = function () { if (frame) cancelAnimationFrame(frame); frame = 0; svg.classList.remove('is-moving'); };
        const step = function () {
            frame = 0;
            if (!host.isConnected) return;
            svg.classList.add('is-moving');
            const until = performance.now() + 14;
            do { sim.tick(); } while (big && !S.autorun && sim.alpha > 0.01 && performance.now() < until);
            if (big && !S.autorun && sim.alpha <= 0.01 && !sim.alphaTarget) sim.alpha = 0;   // good enough, stand still
            drawAll();
            if (follow && body[follow]) centerOn(follow);
            else if (!userView) fit(true);
            if (sim.alpha > sim.alphaMin || sim.alphaTarget > 0) frame = requestAnimationFrame(step);
            else { oneShot = false; svg.classList.remove('is-moving'); }
        };
        const kick = function (alpha) {
            if (alpha) sim.alpha = Math.max(sim.alpha, alpha);
            if (!frame && (S.autorun || oneShot) && (sim.alpha > sim.alphaMin || sim.alphaTarget > 0)) frame = requestAnimationFrame(step);
        };
        host._pgStop = stop;
        let settleQueued = 0;
        const reheat = function () {
            if (big) oneShot = true;
            if (S.autorun || oneShot) { kick(0.35); return; }
            if (settleQueued) return;
            settleQueued = requestAnimationFrame(function () {   // a slider fires often: settle once per frame
                settleQueued = 0;
                if (!host.isConnected) return;
                sim.alpha = Math.max(sim.alpha, 0.35);
                sim.settle(300);
                drawAll();
                if (!userView) fit(false);
            });
        };

        const select = function (key, center) {
            selectedKey = key && byKey[key] ? key : null;
            memo.selected = selectedKey;
            paintFocus();
            follow = center ? selectedKey : null;
            if (selectedKey && center) centerOn(selectedKey);
            opts.onSelect(selectedKey ? byKey[selectedKey] : null);
        };
        const moveNode = function (key, x, y) {   // without autorun: only the dragged node moves
            const b = body[key];
            b.x = x; b.y = y;
            placeNode(key);
            (incident[key] || []).forEach(placeEdge);
        };

        svg.addEventListener('wheel', function (event) {
            event.preventDefault();
            follow = null;
            const c = toSvg(event.clientX, event.clientY);
            zoomAt(event.deltaY < 0 ? 1.15 : 1 / 1.15, c.x, c.y);
        }, { passive: false });
        // One pointer gesture: on a node it drags the node (a click without movement selects it); on the
        // background it pans (a click without movement clears the selection).
        let gesture = null;
        svg.addEventListener('pointerdown', function (event) {
            if (event.button !== 0) return;
            follow = null;
            const nodeEl = event.target.closest ? event.target.closest('.pg-graph-node') : null;
            const c = toSvg(event.clientX, event.clientY);
            gesture = { id: event.pointerId, key: big ? nearest(c) : (nodeEl ? nodeEl.dataset.key : null), start: c, x: event.clientX, y: event.clientY, tx: tx, ty: ty, moved: false };
            if (gesture.key) {
                const b = body[gesture.key];
                gesture.grab = { x: (c.x - tx) / scale - b.x, y: (c.y - ty) / scale - b.y };
            }
            try { svg.setPointerCapture(event.pointerId); } catch (err) { /* ignore */ }
        });
        if (big) {
            svg.addEventListener('pointermove', function (event) {
                if (gesture) return;
                const key = nearest(toSvg(event.clientX, event.clientY));
                if (key !== hoverKey) { hoverKey = key; svg.style.cursor = key ? 'pointer' : ''; paint(); }
            });
            svg.addEventListener('pointerleave', function () { if (hoverKey && !gesture) { hoverKey = null; paint(); } });
        }
        svg.addEventListener('pointermove', function (event) {
            if (!gesture || event.pointerId !== gesture.id) return;
            if (!gesture.moved && Math.abs(event.clientX - gesture.x) + Math.abs(event.clientY - gesture.y) < 4) return;
            const c = toSvg(event.clientX, event.clientY);
            if (!gesture.moved) {
                gesture.moved = true;
                svg.classList.add(gesture.key ? 'is-dragging-node' : 'is-panning');
                if (gesture.key) {
                    userView = true;
                    if (S.autorun) { gesture.live = true; sim.alphaTarget = 0.3; kick(); }
                }
            }
            if (gesture.key) {
                const x = (c.x - tx) / scale - gesture.grab.x; const y = (c.y - ty) / scale - gesture.grab.y;
                if (gesture.live) { body[gesture.key].fx = x; body[gesture.key].fy = y; } else moveNode(gesture.key, x, y);
            } else {
                tx = gesture.tx + (c.x - gesture.start.x); ty = gesture.ty + (c.y - gesture.start.y);
                userView = true;
                apply();
            }
        });
        const endGesture = function (event) {
            if (!gesture || event.pointerId !== gesture.id) return;
            const done = gesture;
            gesture = null;
            svg.classList.remove('is-dragging-node', 'is-panning');
            if (done.live) {   // let go: the node rejoins the simulation, which cools down again
                body[done.key].fx = null; body[done.key].fy = null;
                sim.alphaTarget = 0;
            }
            try { svg.releasePointerCapture(event.pointerId); } catch (err) { /* ignore */ }
            if (event.type !== 'pointerup' || done.moved) return;
            if (done.key) select(done.key, false);
            else if (selectedKey) select(null, false);
        };
        svg.addEventListener('pointerup', endGesture);
        svg.addEventListener('pointercancel', endGesture);
        svg.addEventListener('dblclick', function (event) {
            if (big ? nearest(toSvg(event.clientX, event.clientY)) : (event.target.closest && event.target.closest('.pg-graph-node'))) return;
            fit(false);
        });
        nodeLayer.addEventListener('pointerover', function (event) {
            if (gesture && gesture.moved) return;
            const nodeEl = event.target.closest ? event.target.closest('.pg-graph-node') : null;
            const key = nodeEl ? nodeEl.dataset.key : null;
            if (key !== hoverKey) { hoverKey = key; paintFocus(); }
        });
        nodeLayer.addEventListener('pointerleave', function () {
            if (hoverKey && !(gesture && gesture.moved)) { hoverKey = null; paintFocus(); }
        });
        nodeLayer.addEventListener('keydown', function (event) {
            const nodeEl = event.target.closest ? event.target.closest('.pg-graph-node') : null;
            if (!nodeEl) return;
            if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); select(nodeEl.dataset.key, true); }
        });
        nodeLayer.addEventListener('focusin', function (event) {
            const nodeEl = event.target.closest ? event.target.closest('.pg-graph-node') : null;
            if (nodeEl && !(gesture && gesture.moved)) { hoverKey = nodeEl.dataset.key; paintFocus(); }
        });
        nodeLayer.addEventListener('focusout', function () { if (hoverKey) { hoverKey = null; paintFocus(); } });
        svg.addEventListener('keydown', function (event) {
            if (event.key === 'Escape' && selectedKey) { event.stopPropagation(); select(null, false); }
            else if (event.key === '+' || event.key === '=') zoomAt(1.25, width / 2, height / 2);
            else if (event.key === '-') zoomAt(1 / 1.25, width / 2, height / 2);
        });

        // ---- settings panel (gear, top right), as in Obsidian: Filters, Display, Forces
        const restyle = function () {
            if (big) { apply(); return; }
            nodes.forEach(function (node) {
                const r = radius(node.key);
                circles[node.key].setAttribute('r', r);
                texts[node.key].setAttribute('y', r);
            });
            edgeRecs.forEach(function (rec) { setMarker(rec, rec.el.classList.contains('is-hot')); placeEdge(rec); });
            apply();
        };
        const animate = function () {   // start the layout over from the spiral and watch it unfold
            seed(true);
            sim.alpha = 1; sim.alphaTarget = 0;
            oneShot = !S.autorun;
            drawAll();
            fit(false);
            kick();
        };
        const switchRow = gsSwitchRow;
        const sliderRow = gsSliderRow;
        const section = gsSection;
        const rebuild = function () { if (typeof opts.rebuild === 'function') opts.rebuild(); };
        const panel = h('div', { class: 'pg-gs', role: 'group', 'aria-label': 'Graph settings' }, [
            section('filters', 'Filters', [
                switchRow('Orphans' + (hiddenOrphans ? ' (' + hiddenOrphans + ' hidden)' : ''), 'orphans', 'Show nodes without any relationship', rebuild),
            ]),
            section('display', 'Display', [
                switchRow('Arrows', 'arrows', 'Show which way each relationship points', restyle),
                switchRow('Colour by type', 'colorGroups', 'Colour nodes by their type, as in the legend below', restyle),
                sliderRow('Text fade threshold', 'textFade', -3, 3, 0.1, apply),
                sliderRow('Node size', 'nodeSize', 0.4, 3, 0.1, restyle),
                sliderRow('Link thickness', 'linkWidth', 0.3, 4, 0.1, apply),
                button('Animate', 'pg-btn pg-btn-sm pg-gs-animate', animate, 'play'),
            ]),
            section('forces', 'Forces', [
                sliderRow('Center force', 'center', 0, 1, 0.01, reheat),
                sliderRow('Repel force', 'repel', 0, 20, 0.5, reheat),
                sliderRow('Link force', 'linkForce', 0, 1, 0.01, reheat),
                sliderRow('Link distance', 'linkDistance', 20, 300, 5, reheat),
            ]),
            h('div', { class: 'pg-gs-foot' }, [button('Restore defaults', 'pg-link-btn', function () {
                Object.keys(SETTING_DEFAULTS).forEach(function (key) { if (key !== 'autorun' && key !== 'mode3d') S[key] = SETTING_DEFAULTS[key]; });
                saveSettings();
                rebuild();
            })]),
        ]);
        const gear = gsGear(memo, panel);

        // Autorun: the opt-in for a live layout. Off (the default) the graph is laid out once and stands still.
        const autorunInput = h('input', { type: 'checkbox' });
        autorunInput.checked = !!S.autorun;
        const autorun = h('label', { class: 'pg-graph-ctl pg-graph-autorun',
            title: 'Autorun: keep the physics running. The graph settles in motion and a dragged node pulls its neighbours along. Off: a still layout.' },
        [autorunInput, h('span', { text: 'Autorun' })]);
        autorunInput.addEventListener('change', function () {
            S.autorun = autorunInput.checked;
            saveSettings();
            if (S.autorun) { kick(0.12); return; }
            stop();
            sim.alphaTarget = 0;
            oneShot = false;
            if (sim.alpha > sim.alphaMin && big) { oneShot = true; kick(); return; }
            if (sim.alpha > sim.alphaMin) { sim.settle(300); drawAll(); if (!userView) fit(false); }
        });

        const zoomButton = function (name, label, onClick) {
            const btn = button('', 'pg-icon-btn pg-graph-zoom-btn', onClick, name);
            btn.setAttribute('aria-label', label);
            btn.title = label;
            return btn;
        };
        const stage = h('div', { class: 'pg-graph-stage' + (big ? ' is-big' : '') }, [
            paintCanvas,
            svg,
            h('div', { class: 'pg-graph-controls' }, [modeButton(opts), autorun, gear]),
            panel,
            h('div', { class: 'pg-graph-zoom', role: 'group', 'aria-label': 'Zoom' }, [
                zoomButton('plus', 'Zoom in', function () { zoomAt(1.3, width / 2, height / 2); }),
                zoomButton('minus', 'Zoom out', function () { zoomAt(1 / 1.3, width / 2, height / 2); }),
                zoomButton('fit', 'Fit the graph (double-click)', function () { fit(false); }),
            ]),
        ]);
        host.appendChild(stage);

        const counts = (data.stats && data.stats.labels) || {};
        const shown = {};
        nodes.forEach(function (node) { shown[node.label] = (shown[node.label] || 0) + 1; });
        const legend = h('div', { class: 'pg-graph-legend' });
        labels.filter(function (label) { return shown[label]; }).forEach(function (label) {
            const item = h('button', { type: 'button', class: 'pg-graph-legend-item', 'aria-pressed': 'false',
                title: 'Highlight every ' + label + ' (click again to clear)' }, [
                h('span', { class: 'pg-graph-swatch', style: 'background:' + graphColor(label, labels) }),
                h('span', { text: label + ' ' + (counts[label] || shown[label]) }),
            ]);
            item.dataset.label = label;
            item.addEventListener('click', function () { typeLabel = typeLabel === label ? null : label; paintType(); });
            legend.appendChild(item);
        });
        legend.appendChild(h('span', { class: 'pg-graph-hint', text: 'Scroll to zoom · drag to pan or move a node · double-click to fit' }));
        host.appendChild(legend);

        apply();
        drawAll();
        fit(false);
        if (memo.selected && byKey[memo.selected]) select(memo.selected, false);
        kick();

        return {
            select: select,
            fit: function () { fit(false); },
            // Mark every node whose name, key or alias contains the text; returns how many match.
            highlight: function (query) {
                const q = String(query || '').trim().toLowerCase();
                hits = !q ? [] : ranked.filter(function (node) {
                    return (node.name || '').toLowerCase().indexOf(q) >= 0 || node.key.toLowerCase().indexOf(q) >= 0
                        || (node.aliases || []).some(function (alias) { return String(alias).toLowerCase().indexOf(q) >= 0; });
                }).map(function (node) { return node.key; });
                hitIndex = -1;
                hitSet = {};
                hits.forEach(function (k) { hitSet[k] = true; });
                searching = !!q;
                svg.classList.toggle('has-search', !!q);
                if (big) paint();
                Object.keys(nodeEls).forEach(function (k) { nodeEls[k].classList.toggle('is-hit', !!hitSet[k]); });
                return hits.length;
            },
            // Select and centre the next search hit; returns its position (1-based) or 0.
            next: function () {
                if (!hits.length) return 0;
                hitIndex = (hitIndex + 1) % hits.length;
                select(hits[hitIndex], true);
                return hitIndex + 1;
            },
        };
    }

    // ---- 3D view. The same graph, drawn on a canvas through a perspective camera (no library): drag to
    // rotate, scroll to zoom, shift-drag to pan, drag a node to move it, click to select. The layout is the
    // force simulation again, in three dimensions; positions are kept in memo.pos3, the camera in memo.cam3,
    // so a refresh or a switch back and forth does not lose either. Returns the handle renderGraphCanvas does.
    function createSimulation3D(bodies, links, settings) {
        const count = new Map();
        links.forEach(function (l) {
            count.set(l.source, (count.get(l.source) || 0) + 1);
            count.set(l.target, (count.get(l.target) || 0) + 1);
        });
        links.forEach(function (l) {
            const s = count.get(l.source); const t = count.get(l.target);
            l.bias = s / (s + t);
            l.strength = 1 / Math.min(s, t);
        });
        const sim = { alpha: 1, alphaTarget: 0, alphaMin: 0.002, alphaDecay: 1 - Math.pow(0.002, 1 / 300), velocityDecay: 0.42 };
        const n = bodies.length;
        const push = function (a, b, k, scale) {
            let dx = b.x - a.x; let dy = b.y - a.y; let dz = b.z - a.z;
            let l = dx * dx + dy * dy + dz * dz;
            if (!l) { dx = jiggle(); dy = jiggle(); dz = jiggle(); l = dx * dx + dy * dy + dz * dz; }
            if (l < 1) l = Math.sqrt(l);
            const w = k * scale / l;
            a.vx += dx * w; a.vy += dy * w; a.vz += dz * w;
        };
        sim.tick = function () {
            sim.alpha += (sim.alphaTarget - sim.alpha) * sim.alphaDecay;
            const alpha = sim.alpha;
            const linkK = settings.linkForce;
            const dist = settings.linkDistance;
            if (linkK > 0) {
                for (let i = 0; i < links.length; i += 1) {
                    const l = links[i]; const s = l.source; const t = l.target;
                    let x = t.x + t.vx - s.x - s.vx || jiggle();
                    let y = t.y + t.vy - s.y - s.vy || jiggle();
                    let z = t.z + t.vz - s.z - s.vz || jiggle();
                    let d = Math.sqrt(x * x + y * y + z * z);
                    d = (d - dist) / d * alpha * l.strength * linkK;
                    x *= d; y *= d; z *= d;
                    t.vx -= x * l.bias; t.vy -= y * l.bias; t.vz -= z * l.bias;
                    s.vx += x * (1 - l.bias); s.vy += y * (1 - l.bias); s.vz += z * (1 - l.bias);
                }
            }
            const k = -settings.repel * 6 * alpha;
            if (k && n > 1) {
                if (n <= 400) {
                    for (let i = 0; i < n; i += 1) for (let j = i + 1; j < n; j += 1) { push(bodies[i], bodies[j], k, 1); push(bodies[j], bodies[i], k, 1); }
                } else {   // large: each body is pushed by a random sample of the others (scaled up to stand for all)
                    const m = 48; const scale = (n - 1) / m;
                    for (let i = 0; i < n; i += 1) for (let c = 0; c < m; c += 1) {
                        const j = Math.floor(Math.random() * n);
                        if (j !== i) push(bodies[i], bodies[j], k, scale);
                    }
                }
            }
            const c = settings.center * 0.1 * alpha;
            const keep = 1 - sim.velocityDecay;
            for (let i = 0; i < n; i += 1) {
                const b = bodies[i];
                if (b.fx != null) { b.x = b.fx; b.y = b.fy; b.z = b.fz; b.vx = 0; b.vy = 0; b.vz = 0; continue; }
                b.vx = (b.vx - b.x * c) * keep; b.vy = (b.vy - b.y * c) * keep; b.vz = (b.vz - b.z * c) * keep;
                b.x += b.vx; b.y += b.vy; b.z += b.vz;
            }
        };
        sim.settle = function (maxTicks) {
            const cap = n > 400 ? Math.min(maxTicks || 300, 160) : Math.max(40, Math.min(maxTicks || 300, Math.floor(6e7 / Math.max(1, n * n))));
            for (let i = 0; i < cap && sim.alpha > sim.alphaMin; i += 1) sim.tick();
        };
        return sim;
    }

    function renderGraph3D(host, data, opts) {
        if (host._pgResize) { host._pgResize.disconnect(); host._pgResize = null; }
        if (host._pgStop) { host._pgStop(); host._pgStop = null; }
        clear(host);
        const S = SETTINGS;
        const memo = opts.memo || { pos: {}, selected: null };
        memo.pos3 = memo.pos3 || {};
        const allNodes = data.nodes || [];
        const allEdges = (data.edges || []).filter(function (e) { return e.src !== e.dst; });
        const present = {};
        allNodes.forEach(function (node) { present[node.key] = true; });
        const linked = {};
        allEdges.forEach(function (e) { if (present[e.src] && present[e.dst]) { linked[e.src] = true; linked[e.dst] = true; } });
        const nodes = S.orphans || !Object.keys(linked).length ? allNodes : allNodes.filter(function (node) { return linked[node.key]; });
        const hiddenOrphans = allNodes.length - nodes.length;
        const labels = Object.keys((data.stats && data.stats.labels) || {}).sort();
        allNodes.forEach(function (node) { if (labels.indexOf(node.label) < 0) labels.push(node.label); });
        const byKey = {};
        nodes.forEach(function (node) { byKey[node.key] = node; });
        const edges = allEdges.filter(function (e) { return byKey[e.src] && byKey[e.dst]; });
        const degree = {};
        const neighbours = {};
        const incident = {};
        edges.forEach(function (e) {
            degree[e.src] = (degree[e.src] || 0) + 1; degree[e.dst] = (degree[e.dst] || 0) + 1;
            (neighbours[e.src] = neighbours[e.src] || {})[e.dst] = true;
            (neighbours[e.dst] = neighbours[e.dst] || {})[e.src] = true;
            (incident[e.src] = incident[e.src] || []).push(e);
            (incident[e.dst] = incident[e.dst] || []).push(e);
        });
        // A graph that is only partly shown knows each node's real number of relationships.
        nodes.forEach(function (node) { if (node.degree > (degree[node.key] || 0)) degree[node.key] = node.degree; });
        const radius = function (key) { return nodeRadius(degree[key]) * S.nodeSize; };

        // ---- bodies: a node drawn before keeps its place; a new one starts beside a placed neighbour, else on a sphere.
        const ranked = nodes.slice().sort(function (a, b) { return (degree[b.key] || 0) - (degree[a.key] || 0); });
        const body = {};
        let warm = 0;
        ranked.forEach(function (node) {
            const p = memo.pos3[node.key];
            const ok = !!p && isFinite(p.x) && isFinite(p.y) && isFinite(p.z);
            if (ok) warm += 1;
            body[node.key] = { key: node.key, x: ok ? p.x : NaN, y: ok ? p.y : NaN, z: ok ? p.z : NaN, vx: 0, vy: 0, vz: 0, fx: null, fy: null, fz: null };
            memo.pos3[node.key] = body[node.key];
        });
        const seed = function (all) {
            let index = 0;
            const spread = 30 + Math.cbrt(ranked.length) * 26;
            ranked.forEach(function (node) {
                const b = body[node.key];
                if (!all && isFinite(b.x)) return;
                b.vx = 0; b.vy = 0; b.vz = 0;
                const near = all ? null : Object.keys(neighbours[node.key] || {})
                    .map(function (key) { return body[key]; }).filter(function (o) { return o && isFinite(o.x); })[0];
                // a point on a sphere (golden spiral), so the start has volume from the first frame
                const u = 1 - 2 * ((index + 0.5) / Math.max(1, ranked.length));
                const phi = index * Math.PI * (3 - Math.sqrt(5));
                const ring = Math.sqrt(Math.max(0, 1 - u * u));
                index += 1;
                if (near) {
                    const a = seeded(node.key + '#a') * Math.PI * 2; const c = seeded(node.key + '#c') * 2 - 1;
                    const r = Math.sqrt(Math.max(0, 1 - c * c));
                    b.x = near.x + Math.cos(a) * r * 24; b.y = near.y + c * 24; b.z = near.z + Math.sin(a) * r * 24;
                    return;
                }
                b.x = Math.cos(phi) * ring * spread; b.y = u * spread; b.z = Math.sin(phi) * ring * spread;
            });
        };
        seed(false);
        const sim = createSimulation3D(ranked.map(function (node) { return body[node.key]; }),
            edges.map(function (e) { return { source: body[e.src], target: body[e.dst] }; }), S);
        sim.alpha = warm === nodes.length ? 0 : (warm / nodes.length > 0.6 ? 0.3 : 1);
        if (!S.autorun) sim.settle(300);

        // ---- canvas, theme colours
        let width = Math.max(320, host.clientWidth || 800);
        const top = host.getBoundingClientRect().top;
        const room = window.innerHeight - (top > 0 ? top : 220) - 70;
        const height = Math.round(Math.max(380, Math.min(900, room > 0 ? room : width * 0.62)));
        const canvas = h('canvas', { class: 'pg-graph-3d', tabindex: '0', role: 'img',
            'aria-label': '3D knowledge graph with ' + nodes.length + ' nodes and ' + edges.length + ' relationships. Drag to rotate, scroll to zoom, arrow keys rotate, plus and minus zoom.' });
        const ctx = canvas.getContext('2d');
        const css = getComputedStyle(host);
        const themed = function (name, fallback) { return (css.getPropertyValue(name) || '').trim() || fallback; };
        const colors = {
            field: themed('--pg-graph-field', '#1e1e1e'), text: themed('--pg-graph-text', '#dcddde'),
            node: themed('--pg-graph-node', '#9a9a9a'), accent: themed('--pg-graph-accent', '#a882ff'),
            line: themed('--pg-graph-line', 'rgba(220,221,222,0.17)'),
        };
        let dpr = 1;
        const sizeCanvas = function () {
            dpr = Math.min(2, window.devicePixelRatio || 1);
            canvas.width = Math.round(width * dpr); canvas.height = Math.round(height * dpr);
            canvas.style.height = height + 'px';
        };
        sizeCanvas();

        // ---- camera: orbit around `target` at distance `dist`; `goal` is where it is easing to
        const cam = memo.cam3 || (memo.cam3 = { yaw: 0.55, pitch: 0.38, dist: 400, tx: 0, ty: 0, tz: 0, fitted: false });
        let goal = null;
        let userView = !!cam.fitted && warm === nodes.length;   // a view the user already chose is not re-fitted
        let fitDist = cam.dist;
        const extent = function () {   // bounding sphere of the layout
            let cx = 0; let cy = 0; let cz = 0;
            nodes.forEach(function (node) { const b = body[node.key]; cx += b.x; cy += b.y; cz += b.z; });
            cx /= nodes.length; cy /= nodes.length; cz /= nodes.length;
            let r = 10;
            nodes.forEach(function (node) {
                const b = body[node.key];
                r = Math.max(r, Math.sqrt((b.x - cx) * (b.x - cx) + (b.y - cy) * (b.y - cy) + (b.z - cz) * (b.z - cz)) + radius(node.key));
            });
            return { x: cx, y: cy, z: cz, r: r };
        };
        const fit = function (smooth) {
            const e = extent();
            fitDist = e.r * 3.2;
            goal = { x: e.x, y: e.y, z: e.z, dist: fitDist, minDist: e.r * 0.4, maxDist: e.r * 14 };
            if (!smooth) { cam.tx = e.x; cam.ty = e.y; cam.tz = e.z; cam.dist = fitDist; goal = null; }
            cam.minDist = goal ? goal.minDist : e.r * 0.4; cam.maxDist = goal ? goal.maxDist : e.r * 14;
            cam.fitted = true;
            userView = false;
            request();
        };

        // ---- projection
        const proj = {};
        nodes.forEach(function (node) { proj[node.key] = { x: 0, y: 0, k: 1, d: 1, r: 1 }; });
        let focalPx = 1;
        let rot = null;
        const project = function () {
            rot = { cy: Math.cos(cam.yaw), sy: Math.sin(cam.yaw), cp: Math.cos(cam.pitch), sp: Math.sin(cam.pitch) };
            focalPx = Math.min(width, height) * 1.2;
            nodes.forEach(function (node) {
                const b = body[node.key]; const p = proj[node.key];
                const x = b.x - cam.tx; const y = b.y - cam.ty; const z = b.z - cam.tz;
                const x1 = x * rot.cy + z * rot.sy; const z1 = -x * rot.sy + z * rot.cy;
                const y2 = y * rot.cp - z1 * rot.sp; const z2 = y * rot.sp + z1 * rot.cp;
                p.d = Math.max(1, cam.dist + z2);
                p.k = focalPx / p.d;
                p.x = width / 2 + x1 * p.k; p.y = height / 2 + y2 * p.k;
                p.r = Math.max(1.5, radius(node.key) * p.k * 0.85);
            });
        };

        // ---- highlight state: hover, selection, legend type, search hits (same rules as the flat view)
        let hoverKey = null; let selectedKey = null; let typeLabel = null; let hits = []; let hitIndex = -1; let searching = false;
        const emphasis = function (key) {
            const focus = hoverKey || selectedKey;
            if (focus) return key === focus || (neighbours[focus] || {})[key] ? 1 : 0.16;
            if (searching) return hits.indexOf(key) >= 0 ? 1 : 0.16;
            if (typeLabel) return byKey[key].label === typeLabel ? 1 : 0.14;
            return 1;
        };
        const hexToRgb = function (hex) {
            const m = /^#?([0-9a-f]{3}|[0-9a-f]{6})$/i.exec(hex || '');
            if (!m) return [154, 154, 154];
            let v = m[1]; if (v.length === 3) v = v.replace(/./g, '$&$&');
            return [parseInt(v.slice(0, 2), 16), parseInt(v.slice(2, 4), 16), parseInt(v.slice(4, 6), 16)];
        };
        const rgba = function (hex, a) { const c = hexToRgb(hex); return 'rgba(' + c[0] + ',' + c[1] + ',' + c[2] + ',' + Math.max(0, Math.min(1, a)).toFixed(3) + ')'; };
        const shade = function (hex, f) { const c = hexToRgb(hex); return 'rgb(' + c.map(function (v) { return Math.max(0, Math.min(255, Math.round(v * f))); }).join(',') + ')'; };

        // ---- drawing
        // A shaded ball is drawn once per colour into a small sprite and then scaled, which is far cheaper than a
        // gradient per node and per frame.
        const sprites = {};
        const sprite = function (fill) {
            if (sprites[fill]) return sprites[fill];
            const size = 64; const cv = document.createElement('canvas');
            cv.width = size; cv.height = size;
            const g = cv.getContext('2d');
            const grad = g.createRadialGradient(size * 0.36, size * 0.34, size * 0.04, size / 2, size / 2, size / 2);
            grad.addColorStop(0, shade(fill, 1.35)); grad.addColorStop(0.55, fill); grad.addColorStop(1, shade(fill, 0.55));
            g.fillStyle = grad; g.beginPath(); g.arc(size / 2, size / 2, size / 2 - 0.5, 0, Math.PI * 2); g.fill();
            sprites[fill] = cv;
            return cv;
        };
        const draw = function () {
            project();
            const e0 = fitDist / 3.2;   // the layout's radius
            const near = cam.dist - e0; const span = Math.max(1, e0 * 2);
            const depthFade = function (d) { return Math.max(0.3, Math.min(1, 1.15 - (d - near) / span * 0.75)); };
            ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
            ctx.fillStyle = colors.field;
            ctx.fillRect(0, 0, width, height);
            const focus = hoverKey || selectedKey;
            const focusEdges = focus ? (incident[focus] || []) : [];
            ctx.lineCap = 'round';
            // edges, far ones first; the ones touching the focus are drawn on top in the accent colour
            const lineW = S.linkWidth;
            const sorted = edges.map(function (e) { return { e: e, d: (proj[e.src].d + proj[e.dst].d) / 2 }; })
                .sort(function (a, b) { return b.d - a.d; });
            const strokeEdge = function (e, hot) {
                const a = proj[e.src]; const b = proj[e.dst];
                const f = depthFade((a.d + b.d) / 2) * Math.min(emphasis(e.src), emphasis(e.dst));
                const base = hot ? 0.95 : 0.42 * f / (hot ? 1 : 1);
                ctx.strokeStyle = hot ? rgba(colors.accent, 0.95 * Math.max(0.5, depthFade((a.d + b.d) / 2))) : rgba('#dcddde', (focus || searching || typeLabel) ? base * 0.9 : base * 0.55);
                ctx.lineWidth = Math.max(0.5, lineW * (hot ? 1.8 : 1) * Math.min(2.2, 0.5 + (a.k + b.k) / 2 / (focalPx / fitDist)));
                const dx = b.x - a.x; const dy = b.y - a.y; const len = Math.sqrt(dx * dx + dy * dy) || 1;
                const ux = dx / len; const uy = dy / len;
                const sx = a.x + ux * a.r; const sy = a.y + uy * a.r;
                const tipPad = b.r + (S.arrows ? 1.5 : 0);
                const ex = b.x - ux * tipPad; const ey = b.y - uy * tipPad;
                if (len <= a.r + tipPad) return;
                ctx.beginPath(); ctx.moveTo(sx, sy); ctx.lineTo(ex, ey); ctx.stroke();
                if (S.arrows) {
                    const size = Math.max(4, 6 * Math.min(1.6, (a.k + b.k) / 2 / (focalPx / fitDist)));
                    ctx.fillStyle = ctx.strokeStyle;
                    ctx.beginPath(); ctx.moveTo(ex, ey);
                    ctx.lineTo(ex - ux * size - uy * size * 0.5, ey - uy * size + ux * size * 0.5);
                    ctx.lineTo(ex - ux * size + uy * size * 0.5, ey - uy * size - ux * size * 0.5);
                    ctx.closePath(); ctx.fill();
                }
            };
            if (S.arrows || edges.length < 150) {
                sorted.forEach(function (rec) { if (focusEdges.indexOf(rec.e) < 0) strokeEdge(rec.e, false); });
            } else {   // many edges: one path per alpha level instead of one stroke per edge
                const buckets = {};
                const dim = (focus || searching || typeLabel) ? 0.9 : 0.55;
                const scaleW = lineW * Math.min(2.2, 0.5 + 1);
                sorted.forEach(function (rec) {
                    const e = rec.e;
                    if (focusEdges.indexOf(e) >= 0) return;
                    const a = proj[e.src]; const b = proj[e.dst];
                    const f = depthFade(rec.d) * Math.min(emphasis(e.src), emphasis(e.dst));
                    const level = Math.max(1, Math.round(0.42 * f * dim * 12));
                    (buckets[level] = buckets[level] || []).push(a, b);
                });
                ctx.lineWidth = Math.max(0.5, scaleW * 0.8);
                Object.keys(buckets).forEach(function (level) {
                    const list = buckets[level];
                    ctx.strokeStyle = rgba('#dcddde', level / 12);
                    ctx.beginPath();
                    for (let i = 0; i < list.length; i += 2) { ctx.moveTo(list[i].x, list[i].y); ctx.lineTo(list[i + 1].x, list[i + 1].y); }
                    ctx.stroke();
                });
            }
            focusEdges.forEach(function (e) { strokeEdge(e, true); });

            // nodes, far to near, so a near one covers a far one
            const order = nodes.slice().sort(function (a, b) { return proj[b.key].d - proj[a.key].d; });
            const zoom = fitDist / Math.max(1, cam.dist);
            const textFade = Math.max(0, Math.min(1, Math.log2(zoom) - S.textFade + 0.5));
            ctx.textAlign = 'center'; ctx.textBaseline = 'top';
            ctx.font = '11.5px ' + (themed('--font-sans', '') || 'system-ui, sans-serif');
            const labelsToDraw = [];
            order.forEach(function (node) {
                const key = node.key; const p = proj[key];
                if (p.x < -40 || p.x > width + 40 || p.y < -40 || p.y > height + 40) return;
                const em = emphasis(key);
                const f = depthFade(p.d);
                const base = S.colorGroups ? graphColor(node.label, labels) : colors.node;
                const isFocus = key === focus;
                const fill = isFocus ? colors.accent : base;
                ctx.globalAlpha = Math.max(0.1, em * (0.55 + 0.45 * f));
                if (p.r > 2.5) ctx.drawImage(sprite(fill), p.x - p.r, p.y - p.r, p.r * 2, p.r * 2);
                else { ctx.fillStyle = fill; ctx.beginPath(); ctx.arc(p.x, p.y, p.r, 0, Math.PI * 2); ctx.fill(); }
                if (key === selectedKey || (searching && hits.indexOf(key) >= 0)) {
                    ctx.strokeStyle = colors.accent; ctx.lineWidth = 2.2;
                    ctx.beginPath(); ctx.arc(p.x, p.y, p.r + 1.5, 0, Math.PI * 2); ctx.stroke();
                }
                ctx.globalAlpha = 1;
                const lit = isFocus || key === selectedKey || (focus && (neighbours[focus] || {})[key]) || (searching && hits.indexOf(key) >= 0) || (typeLabel && node.label === typeLabel);
                const o = lit ? 1 : textFade * f * em;
                if (o > 0.04) labelsToDraw.push({ node: node, p: p, o: o, strong: isFocus || key === selectedKey });
            });
            labelsToDraw.forEach(function (item) {
                const text = String(item.node.name || item.node.key).slice(0, 32);
                const y = item.p.y + item.p.r + 3;
                ctx.globalAlpha = Math.min(1, item.o);
                ctx.lineWidth = 3; ctx.lineJoin = 'round'; ctx.strokeStyle = colors.field;
                ctx.strokeText(text, item.p.x, y);
                ctx.fillStyle = item.strong ? '#fff' : colors.text;
                ctx.fillText(text, item.p.x, y);
            });
            ctx.globalAlpha = 1;
            // relationship names of the focused node (a hub with very many shows them only once selected)
            if (focus && (focus === selectedKey || focusEdges.length <= 14)) {
                ctx.font = '10px ' + (themed('--font-mono', '') || 'monospace');
                focusEdges.forEach(function (e) {
                    const a = proj[e.src]; const b = proj[e.dst];
                    const t = e.src === focus ? 0.62 : 0.38;
                    const text = e.rel.replace(/_/g, ' ').toLowerCase();
                    ctx.lineWidth = 3; ctx.strokeStyle = colors.field; ctx.fillStyle = colors.accent;
                    ctx.textBaseline = 'bottom';
                    ctx.strokeText(text, a.x + (b.x - a.x) * t, a.y + (b.y - a.y) * t - 2);
                    ctx.fillText(text, a.x + (b.x - a.x) * t, a.y + (b.y - a.y) * t - 2);
                });
            }
            // a small axis gizmo so the orientation is readable after rotating
            const gx = 34; const gy = height - 34; const gl = 18;
            [['x', [1, 0, 0], '#fb7185'], ['y', [0, 1, 0], '#34d399'], ['z', [0, 0, 1], '#60a5fa']].forEach(function (axis) {
                const v = axis[1];
                const x1 = v[0] * rot.cy + v[2] * rot.sy; const z1 = -v[0] * rot.sy + v[2] * rot.cy;
                const y2 = v[1] * rot.cp - z1 * rot.sp;
                ctx.strokeStyle = axis[2]; ctx.fillStyle = axis[2]; ctx.lineWidth = 1.6; ctx.globalAlpha = 0.85;
                ctx.beginPath(); ctx.moveTo(gx, gy); ctx.lineTo(gx + x1 * gl, gy + y2 * gl); ctx.stroke();
                ctx.font = '9px monospace'; ctx.textAlign = 'center'; ctx.textBaseline = 'middle';
                ctx.fillText(axis[0], gx + x1 * (gl + 7), gy + y2 * (gl + 7));
            });
            ctx.globalAlpha = 1;
        };

        // ---- the loop: runs only while something moves (spin, an easing camera, a live simulation, a drag)
        let frame = 0; let last = 0; let oneShot = false; let gesture = null;
        const spinning = function () { return S.spin && !gesture && !hoverKey && !selectedKey; };
        const live = function () { return (S.autorun || oneShot) && (sim.alpha > sim.alphaMin || sim.alphaTarget > 0); };
        const step = function (now) {
            frame = 0;
            if (!host.isConnected) return;
            const dt = Math.min(64, last ? now - last : 16);
            last = now;
            if (spinning()) cam.yaw += dt * 0.00022;
            if (live()) { sim.tick(); if (!userView) { const e = extent(); goal = { x: e.x, y: e.y, z: e.z, dist: e.r * 3.2 }; fitDist = e.r * 3.2; cam.minDist = e.r * 0.4; cam.maxDist = e.r * 14; } }
            else if (oneShot) oneShot = false;
            if (goal) {
                const k = 1 - Math.pow(0.001, dt / 600);
                cam.tx += (goal.x - cam.tx) * k; cam.ty += (goal.y - cam.ty) * k; cam.tz += (goal.z - cam.tz) * k; cam.dist += (goal.dist - cam.dist) * k;
                if (Math.abs(goal.dist - cam.dist) < 0.5 && Math.abs(goal.x - cam.tx) + Math.abs(goal.y - cam.ty) + Math.abs(goal.z - cam.tz) < 0.5 && !live()) goal = null;
            }
            draw();
            if (spinning() || goal || live() || (gesture && gesture.moved)) frame = requestAnimationFrame(step);
            else last = 0;
        };
        const request = function () { if (!frame && host.isConnected) frame = requestAnimationFrame(step); };
        host._pgStop = function () { if (frame) cancelAnimationFrame(frame); frame = 0; last = 0; };

        const select = function (key, center) {
            selectedKey = key && byKey[key] ? key : null;
            memo.selected = selectedKey;
            if (selectedKey && center) {
                const b = body[selectedKey];
                userView = true;
                goal = { x: b.x, y: b.y, z: b.z, dist: Math.max(cam.minDist || 10, Math.min(cam.dist, fitDist * 0.7)) };
            }
            request();
            opts.onSelect(selectedKey ? byKey[selectedKey] : null);
        };

        // ---- pointer input
        const pick = function (x, y) {
            let best = null; let bestD = Infinity;
            nodes.forEach(function (node) {
                const p = proj[node.key];
                const dx = x - p.x; const dy = y - p.y;
                if (dx * dx + dy * dy <= (p.r + 4) * (p.r + 4) && p.d < bestD) { best = node.key; bestD = p.d; }
            });
            return best;
        };
        const local = function (event) {
            const r = canvas.getBoundingClientRect();
            return { x: (event.clientX - r.left) * (width / (r.width || width)), y: (event.clientY - r.top) * (height / (r.height || height)) };
        };
        // a screen movement at depth d, as a movement in the layout
        const unrotate = function (sx, sy) {
            const y = sy * rot.cp; const z1 = -sy * rot.sp;
            return { x: sx * rot.cy - z1 * rot.sy, y: y, z: sx * rot.sy + z1 * rot.cy };
        };
        const zoomBy = function (factor) {
            cam.dist = Math.max(cam.minDist || 10, Math.min(cam.maxDist || 5000, cam.dist * factor));
            goal = null; userView = true; request();
        };
        canvas.addEventListener('wheel', function (event) {
            event.preventDefault();
            zoomBy(event.deltaY < 0 ? 1 / 1.12 : 1.12);
        }, { passive: false });
        canvas.addEventListener('pointerdown', function (event) {
            if (event.button !== 0 && event.button !== 2) return;
            const c = local(event);
            const key = event.button === 0 ? pick(c.x, c.y) : null;
            gesture = { id: event.pointerId, key: key, x: event.clientX, y: event.clientY, lx: event.clientX, ly: event.clientY,
                yaw: cam.yaw, pitch: cam.pitch, moved: false, pan: event.shiftKey || event.button === 2 };
            try { canvas.setPointerCapture(event.pointerId); } catch (err) { /* ignore */ }
            canvas.focus({ preventScroll: true });
        });
        canvas.addEventListener('contextmenu', function (event) { event.preventDefault(); });
        canvas.addEventListener('pointermove', function (event) {
            if (!gesture) {
                const c = local(event);
                const key = pick(c.x, c.y);
                if (key !== hoverKey) { hoverKey = key; canvas.style.cursor = key ? 'pointer' : ''; request(); }
                return;
            }
            if (event.pointerId !== gesture.id) return;
            if (!gesture.moved && Math.abs(event.clientX - gesture.x) + Math.abs(event.clientY - gesture.y) < 4) return;
            if (!gesture.moved) {
                gesture.moved = true;
                canvas.classList.add('is-dragging');
                userView = true; goal = null;
                if (gesture.key && S.autorun) { gesture.live = true; sim.alphaTarget = 0.3; }
            }
            const dx = event.clientX - gesture.lx; const dy = event.clientY - gesture.ly;
            gesture.lx = event.clientX; gesture.ly = event.clientY;
            if (gesture.key) {
                const p = proj[gesture.key]; const b = body[gesture.key];
                const move = unrotate(dx / p.k, dy / p.k);
                b.x += move.x; b.y += move.y; b.z += move.z;
                if (gesture.live) { b.fx = b.x; b.fy = b.y; b.fz = b.z; }
            } else if (gesture.pan) {
                const move = unrotate(-dx / (focalPx / cam.dist), -dy / (focalPx / cam.dist));
                cam.tx += move.x; cam.ty += move.y; cam.tz += move.z;
            } else {
                cam.yaw -= dx * 0.008;
                cam.pitch = Math.max(-1.5, Math.min(1.5, cam.pitch + dy * 0.008));
            }
            request();
        });
        const endGesture = function (event) {
            if (!gesture || event.pointerId !== gesture.id) return;
            const done = gesture;
            gesture = null;
            canvas.classList.remove('is-dragging');
            if (done.live) { const b = body[done.key]; b.fx = null; b.fy = null; b.fz = null; sim.alphaTarget = 0; }
            try { canvas.releasePointerCapture(event.pointerId); } catch (err) { /* ignore */ }
            if (event.type === 'pointerup' && !done.moved) {
                if (done.key) select(done.key, false);
                else if (selectedKey) select(null, false);
            }
            request();
        };
        canvas.addEventListener('pointerup', endGesture);
        canvas.addEventListener('pointercancel', endGesture);
        canvas.addEventListener('pointerleave', function () { if (!gesture && hoverKey) { hoverKey = null; canvas.style.cursor = ''; request(); } });
        canvas.addEventListener('dblclick', function (event) {
            const c = local(event);
            if (pick(c.x, c.y)) return;
            fit(true);
        });
        canvas.addEventListener('keydown', function (event) {
            const turn = 0.12;
            if (event.key === 'Escape' && selectedKey) { event.stopPropagation(); select(null, false); }
            else if (event.key === '+' || event.key === '=') zoomBy(1 / 1.25);
            else if (event.key === '-') zoomBy(1.25);
            else if (event.key === 'ArrowLeft') cam.yaw += turn;
            else if (event.key === 'ArrowRight') cam.yaw -= turn;
            else if (event.key === 'ArrowUp') cam.pitch = Math.min(1.5, cam.pitch + turn);
            else if (event.key === 'ArrowDown') cam.pitch = Math.max(-1.5, cam.pitch - turn);
            else return;
            event.preventDefault();
            userView = true; request();
        });

        // ---- overlay controls: 2D/3D, rotate, autorun, settings (gear), zoom
        const rebuild = function () { if (typeof opts.rebuild === 'function') opts.rebuild(); };
        const restyle = function () { request(); };
        const reheat = function () {
            sim.alpha = Math.max(sim.alpha, 0.35);
            if (S.autorun || oneShot) { request(); return; }
            sim.settle(300);
            if (!userView) fit(false);
            request();
        };
        const animate = function () {
            seed(true);
            sim.alpha = 1; sim.alphaTarget = 0;
            oneShot = !S.autorun;
            userView = false;
            fit(false);
            request();
        };
        const panel = h('div', { class: 'pg-gs', role: 'group', 'aria-label': 'Graph settings' }, [
            gsSection('filters', 'Filters', [
                gsSwitchRow('Orphans' + (hiddenOrphans ? ' (' + hiddenOrphans + ' hidden)' : ''), 'orphans', 'Show nodes without any relationship', rebuild),
            ]),
            gsSection('display', 'Display', [
                gsSwitchRow('Arrows', 'arrows', 'Show which way each relationship points', restyle),
                gsSwitchRow('Colour by type', 'colorGroups', 'Colour nodes by their type, as in the legend below', restyle),
                gsSliderRow('Text fade threshold', 'textFade', -3, 3, 0.1, restyle),
                gsSliderRow('Node size', 'nodeSize', 0.4, 3, 0.1, restyle),
                gsSliderRow('Link thickness', 'linkWidth', 0.3, 4, 0.1, restyle),
                button('Animate', 'pg-btn pg-btn-sm pg-gs-animate', animate, 'play'),
            ]),
            gsSection('forces', 'Forces', [
                gsSliderRow('Center force', 'center', 0, 1, 0.01, reheat),
                gsSliderRow('Repel force', 'repel', 0, 20, 0.5, reheat),
                gsSliderRow('Link force', 'linkForce', 0, 1, 0.01, reheat),
                gsSliderRow('Link distance', 'linkDistance', 20, 300, 5, reheat),
            ]),
            h('div', { class: 'pg-gs-foot' }, [button('Restore defaults', 'pg-link-btn', function () {
                Object.keys(SETTING_DEFAULTS).forEach(function (key) { if (key !== 'autorun' && key !== 'mode3d') S[key] = SETTING_DEFAULTS[key]; });
                saveSettings();
                rebuild();
            })]),
        ]);
        const gear = gsGear(memo, panel);
        const check = function (label, title, key, onChange) {
            const input = h('input', { type: 'checkbox' });
            input.checked = !!S[key];
            input.addEventListener('change', function () { S[key] = input.checked; saveSettings(); onChange(); });
            return h('label', { class: 'pg-graph-ctl pg-graph-autorun', title: title }, [input, h('span', { text: label })]);
        };
        const spinControl = check('Rotate', 'Turn the graph slowly while nothing is hovered, selected or dragged', 'spin', function () { last = 0; request(); });
        const autorunControl = check('Autorun', 'Autorun: keep the physics running. The graph settles in motion and a dragged node pulls its neighbours along. Off: a still layout.', 'autorun', function () {
            if (S.autorun) { sim.alpha = Math.max(sim.alpha, 0.12); request(); return; }
            sim.alphaTarget = 0; oneShot = false;
            if (sim.alpha > sim.alphaMin) { sim.settle(300); if (!userView) fit(false); }
            request();
        });
        const zoomButton = function (name, label, onClick) {
            const btn = button('', 'pg-icon-btn pg-graph-zoom-btn', onClick, name);
            btn.setAttribute('aria-label', label);
            btn.title = label;
            return btn;
        };
        const stage = h('div', { class: 'pg-graph-stage' }, [
            canvas,
            h('div', { class: 'pg-graph-controls' }, [modeButton(opts), spinControl, autorunControl, gear]),
            panel,
            h('div', { class: 'pg-graph-zoom', role: 'group', 'aria-label': 'Zoom' }, [
                zoomButton('plus', 'Zoom in', function () { zoomBy(1 / 1.3); }),
                zoomButton('minus', 'Zoom out', function () { zoomBy(1.3); }),
                zoomButton('fit', 'Fit the graph (double-click)', function () { fit(true); }),
            ]),
        ]);
        host.appendChild(stage);
        if (window.ResizeObserver) {
            host._pgResize = new ResizeObserver(function () {
                if (!host.isConnected || !host.clientWidth) return;
                const next = Math.max(320, host.clientWidth);
                if (Math.abs(next - width) < 4) return;
                width = next; sizeCanvas(); request();
            });
            host._pgResize.observe(host);
        }

        // ---- legend (click a type to highlight it)
        const counts = (data.stats && data.stats.labels) || {};
        const shown = {};
        nodes.forEach(function (node) { shown[node.label] = (shown[node.label] || 0) + 1; });
        const legend = h('div', { class: 'pg-graph-legend' });
        labels.filter(function (label) { return shown[label]; }).forEach(function (label) {
            const item = h('button', { type: 'button', class: 'pg-graph-legend-item', 'aria-pressed': 'false',
                title: 'Highlight every ' + label + ' (click again to clear)' }, [
                h('span', { class: 'pg-graph-swatch', style: 'background:' + graphColor(label, labels) }),
                h('span', { text: label + ' ' + (counts[label] || shown[label]) }),
            ]);
            item.dataset.label = label;
            item.addEventListener('click', function () {
                typeLabel = typeLabel === label ? null : label;
                legend.querySelectorAll('.pg-graph-legend-item').forEach(function (other) {
                    const on = other.dataset.label === typeLabel;
                    other.classList.toggle('is-active', on);
                    other.setAttribute('aria-pressed', on ? 'true' : 'false');
                });
                request();
            });
            legend.appendChild(item);
        });
        legend.appendChild(h('span', { class: 'pg-graph-hint', text: 'Drag to rotate · scroll to zoom · shift-drag to pan · drag a node to move it · double-click to fit' }));
        host.appendChild(legend);

        // first view: a fitted camera unless the user had chosen one
        if (userView) { cam.minDist = cam.minDist || 10; cam.maxDist = cam.maxDist || 5000; const e = extent(); fitDist = e.r * 3.2; }
        else fit(false);
        if (memo.selected && byKey[memo.selected]) { selectedKey = memo.selected; opts.onSelect(byKey[selectedKey]); }
        draw();
        request();

        return {
            select: select,
            fit: function () { fit(true); },
            highlight: function (query) {
                const q = String(query || '').trim().toLowerCase();
                hits = !q ? [] : ranked.filter(function (node) {
                    return (node.name || '').toLowerCase().indexOf(q) >= 0 || node.key.toLowerCase().indexOf(q) >= 0
                        || (node.aliases || []).some(function (alias) { return String(alias).toLowerCase().indexOf(q) >= 0; });
                }).map(function (node) { return node.key; });
                hitIndex = -1; searching = !!q;
                request();
                return hits.length;
            },
            next: function () {
                if (!hits.length) return 0;
                hitIndex = (hitIndex + 1) % hits.length;
                select(hits[hitIndex], true);
                return hitIndex + 1;
            },
        };
    }

    // A button that opens a menu of checkboxes. `group` holds every dropdown of one view so that
    // opening one closes the others.
    function dropdown(title, group, onOpen) {
        const badge = h('span', { class: 'pg-dd-badge', hidden: 'hidden' });
        const trigger = h('button', { type: 'button', class: 'pg-btn pg-btn-sm pg-dd-trigger', 'aria-haspopup': 'true', 'aria-expanded': 'false' },
            [h('span', { text: title }), badge, h('span', { class: 'pg-dd-caret', 'aria-hidden': 'true' })]);
        const menu = h('div', { class: 'pg-dd-menu', role: 'group', 'aria-label': title, hidden: 'hidden' });
        const self = {
            root: h('div', { class: 'pg-dd' }, [trigger, menu]),
            menu: menu,
            trigger: trigger,
            isOpen: function () { return !menu.hasAttribute('hidden'); },
            close: function () { menu.setAttribute('hidden', ''); trigger.setAttribute('aria-expanded', 'false'); },
            place: function () {   // keep the menu inside the window
                menu.classList.remove('is-right');
                if (menu.getBoundingClientRect().right > window.innerWidth - 8) menu.classList.add('is-right');
            },
            open: function () {
                group.forEach(function (d) { if (d !== self) d.close(); });
                menu.removeAttribute('hidden');
                trigger.setAttribute('aria-expanded', 'true');
                self.place();
                if (onOpen) onOpen();
            },
            badge: function (text) {
                if (text) { badge.textContent = text; badge.removeAttribute('hidden'); } else badge.setAttribute('hidden', '');
            },
        };
        trigger.addEventListener('click', function (event) { event.stopPropagation(); if (self.isOpen()) self.close(); else self.open(); });
        menu.addEventListener('click', function (event) { event.stopPropagation(); });
        group.push(self);
        return self;
    }

    function mount(host, opts) {
        opts = opts || {};
        if (host._pgCleanup) host._pgCleanup();
        const api = function (method, path, payload) { return request(opts, method, path, payload); };
        const projectQuery = function (prefix) { return opts.projectId ? (prefix || '&') + 'project=' + opts.projectId : ''; };
        const projectPayload = function (payload) { return opts.projectId ? Object.assign({ project_id: opts.projectId }, payload || {}) : (payload || {}); };
        const showError = function (message) { errorLine.textContent = message; errorLine.removeAttribute('hidden'); };
        const given = function (fn) { return typeof fn === 'function' ? fn : null; };
        clear(host);
        const project = opts.projectId ? { id: opts.projectId, name: opts.projectName || ('Project ' + opts.projectId) } : null;
        let autoMapBtn = null;
        const runAutoMap = async function () {
            if (!project) return;
            if (autoMapBtn) {
                autoMapBtn.disabled = true;
                const sp = autoMapBtn.querySelector('span');
                if (sp) sp.textContent = 'Auto-mapping…';
            }
            status.textContent = 'Auto-mapping project files, structures, jobs, members & chat…';
            errorLine.setAttribute('hidden', '');
            try {
                const data = await api('POST', '/graph/auto-map' + projectQuery('?'), projectPayload({ use_ai: true }));
                // Reset memoized coordinates so newly mapped clusters arrange cleanly
                memo.pos = {};
                await load();
                const sum = data.summary || {};
                const parts = [];
                if (sum.structures) parts.push(sum.structures + ' structure' + (sum.structures === 1 ? '' : 's'));
                if (sum.proteins) parts.push(sum.proteins + ' protein' + (sum.proteins === 1 ? '' : 's'));
                if (sum.compounds) parts.push(sum.compounds + ' compound' + (sum.compounds === 1 ? '' : 's'));
                if (sum.papers) parts.push(sum.papers + ' paper' + (sum.papers === 1 ? '' : 's'));
                if (sum.members) parts.push(sum.members + ' member' + (sum.members === 1 ? '' : 's'));
                if (data.jobs) parts.push(data.jobs + ' job' + (data.jobs === 1 ? '' : 's'));
                if (data.chats) parts.push(data.chats + ' chat' + (data.chats === 1 ? '' : 's'));
                if (data.files) parts.push(data.files + ' file' + (data.files === 1 ? '' : 's'));
                const detail = parts.length ? (' (' + parts.join(', ') + ')') : '';
                const aiTag = data.ai_enriched ? ' · AI enriched' : '';
                status.textContent = 'Auto-mapped ' + (data.nodes_created + data.nodes_updated) + ' nodes, '
                    + (data.edges_created + data.edges_updated) + ' links' + detail + aiTag + '.';
            } catch (err) {
                showError(err.message);
            } finally {
                if (autoMapBtn) {
                    autoMapBtn.disabled = false;
                    const sp = autoMapBtn.querySelector('span');
                    if (sp) sp.textContent = 'Auto-Map';
                }
            }
        };
        if (project) {
            autoMapBtn = button('Auto-Map', 'pg-btn pg-btn-sm pg-btn-primary', runAutoMap, 'spark');
            autoMapBtn.title = 'Automatically scan project files (PDB, FASTA, SMILES), jobs, members, notebooks and chat to map relationships';
        }

        host.appendChild(h('div', { class: 'pg-panel-head' }, [
            h('div', {}, [h('h2', { text: 'Knowledge graph' }),
                h('p', { class: 'pg-muted', text: project ? ('Project "' + project.name + '": proteins, compounds, targets, papers, jobs and how they relate.') : 'Your personal graph. Pick a project to see its graph.' })]),
            h('div', { class: 'pg-panel-actions' }, [
                autoMapBtn,
                project ? button('Import data', 'pg-btn pg-btn-sm', async function () {
                    try {
                        const data = await api('POST', '/graph/import' + projectQuery('?'), projectPayload({}));
                        status.textContent = 'Imported ' + data.jobs + ' jobs, ' + data.files + ' files, ' + data.models + ' models, ' + (data.chats || 0) + ' chats.';
                        load();
                    } catch (err) { showError(err.message); }
                }, 'download') : null,
                given(opts.onAsk) ? button('Ask Pandora', 'pg-btn pg-btn-sm', function () {
                    opts.onAsk('Use the project knowledge graph (graph_query) to ');
                }, 'spark') : null,
                button('', 'pg-icon-btn', function () { load(); }, 'refresh'),
            ]),
        ]));
        const status = h('span', { class: 'pg-muted pg-graph-status', 'aria-live': 'polite' });
        const search = h('input', { type: 'search', class: 'pg-input pg-graph-search', placeholder: 'Find node…', 'aria-label': 'Find node',
            title: 'Matches stay highlighted; Enter jumps to the next one' });
        const hitsLine = h('span', { class: 'pg-muted pg-graph-hits', 'aria-live': 'polite' });
        const dropdowns = [];
        const showDd = dropdown('Show', dropdowns, function () { renderShow(); });
        const storeDd = dropdown('Store', dropdowns, function () { renderStore(); });
        const tools = h('div', { class: 'pg-graph-tools' }, [search, hitsLine, showDd.root, storeDd.root, status]);
        const errorLine = h('p', { class: 'pg-error', role: 'alert', hidden: 'hidden' });
        const canvas = h('div', { class: 'pg-graph-canvas' });
        const sideHint = function () {
            clear(side);
            side.appendChild(h('p', { class: 'pg-muted', text: 'Click a node for its details and relationships. Hover a node to see its neighbours; drag it to move it.' }));
        };
        const side = h('aside', { class: 'pg-graph-side' });
        sideHint();
        const memo = graphMemo(opts.projectId);
        let graph = null;   // the drawn canvas (renderGraphCanvas handle)
        host.appendChild(tools);
        host.appendChild(errorLine);
        host.appendChild(h('div', { class: 'pg-graph-layout' }, [canvas, side]));
        const closeAll = function () { dropdowns.forEach(function (d) { d.close(); }); };
        const onDocClick = function () { if (!host.isConnected) { host._pgCleanup(); return; } closeAll(); };
        const onKey = function (event) {
            if (event.key !== 'Escape') return;
            dropdowns.forEach(function (d) { if (d.isOpen()) { d.close(); d.trigger.focus(); } });
        };
        document.addEventListener('click', onDocClick);
        document.addEventListener('keydown', onKey);
        host._pgCleanup = function () {
            document.removeEventListener('click', onDocClick);
            document.removeEventListener('keydown', onKey);
            host._pgCleanup = null;
        };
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
        let info = null;   // policy, catalog and whole-graph stats; fetched when a menu opens
        const count = function (list) { return list.length; };
        const updateBadges = function () {
            const hidden = display ? count(display.labels_off) + count(display.sources_off) + count(display.rels_off) : 0;
            showDd.badge(hidden ? hidden + ' hidden' : '');
            const off = info ? count(info.policy.ingest.labels_off) + count(info.policy.ingest.sources_off) : 0;
            storeDd.badge(off ? off + ' off' : '');
        };
        const refreshInfo = async function () {
            info = await api('GET', '/graph/policy' + projectQuery('?'));
            if (!display) display = JSON.parse(JSON.stringify(info.policy.display));
            updateBadges();
            return info;
        };
        // One titled list of checkboxes. A box is ticked while its id is NOT in offList.
        const checkSection = function (title, items, offList, onChange) {
            const head = h('div', { class: 'pg-dd-head' }, [h('strong', { text: title })]);
            const boxes = items.map(function (item) {
                const input = h('input', { type: 'checkbox' });
                input.checked = offList.indexOf(item.id) < 0;
                input.addEventListener('change', function () { flip(offList, item.id, input.checked); onChange(); });
                return { id: item.id, input: input, row: h('label', { class: 'pg-dd-row' }, [input, h('span', { text: item.text })]) };
            });
            if (boxes.length > 3) {
                const setAll = function (on) { boxes.forEach(function (b) { b.input.checked = on; flip(offList, b.id, on); }); onChange(); };
                head.appendChild(h('span', { class: 'pg-dd-bulk' }, [
                    button('All', 'pg-link-btn', function () { setAll(true); }),
                    button('None', 'pg-link-btn', function () { setAll(false); }),
                ]));
            }
            return h('div', { class: 'pg-dd-section' }, [head].concat(boxes.map(function (b) { return b.row; })));
        };
        const menuLoading = function (dd) { clear(dd.menu); dd.menu.appendChild(h('p', { class: 'pg-muted pg-dd-hint', text: 'Loading…' })); };
        const menuFailed = function (dd, err) { clear(dd.menu); dd.menu.appendChild(h('p', { class: 'pg-error pg-dd-error', text: err.message })); };

        // Show: instant and reversible; nothing is deleted.
        const renderShow = async function () {
            menuLoading(showDd);
            try { await refreshInfo(); } catch (err) { menuFailed(showDd, err); return; }
            const menu = showDd.menu;
            clear(menu);
            const counts = info.stats.labels || {};
            const relCounts = info.stats.relationships || {};
            const apply = function () { updateBadges(); load(); };
            menu.appendChild(h('p', { class: 'pg-muted pg-dd-hint', text: 'Untick to hide from this view. Nothing is deleted.' }));
            info.catalog.layers.forEach(function (layer) {
                const present = layer.labels.filter(function (label) { return counts[label]; });
                if (present.length) menu.appendChild(checkSection(layer.title, present.map(function (label) { return { id: label, text: label + ' (' + counts[label] + ')' }; }), display.labels_off, apply));
            });
            const rels = Object.keys(relCounts).sort();
            if (rels.length) menu.appendChild(checkSection('Relationships', rels.map(function (rel) { return { id: rel, text: rel + ' (' + relCounts[rel] + ')' }; }), display.rels_off, apply));
            menu.appendChild(checkSection('Added by', info.catalog.sources.map(function (src) { return { id: src.id, text: src.title }; }), display.sources_off, apply));
            menu.appendChild(h('div', { class: 'pg-dd-foot' }, [
                button('Save as default', 'pg-btn pg-btn-sm', async function () {
                    try {
                        await api('PUT', '/graph/policy' + projectQuery('?'), projectPayload({ display: display }));
                        status.textContent = 'Default view saved.';
                        showDd.close();
                    } catch (err) { showError(err.message); }
                }, 'save'),
                button('Show all', 'pg-btn pg-btn-sm', function () {
                    display = { labels_off: [], sources_off: [], rels_off: [] };
                    updateBadges(); load(); renderShow();
                }),
            ]));
            showDd.place();
        };

        // Store: what is written to this graph at all.
        const renderStore = async function () {
            menuLoading(storeDd);
            try { await refreshInfo(); } catch (err) { menuFailed(storeDd, err); return; }
            const menu = storeDd.menu;
            clear(menu);
            const ingest = { labels_off: info.policy.ingest.labels_off.slice(), sources_off: info.policy.ingest.sources_off.slice() };
            let prune = false;
            const noop = function () {};
            menu.appendChild(h('p', { class: 'pg-muted pg-dd-hint', text: 'Untick to stop storing. Turned-off types are never written by the project import, public-database lookups or Pandora.' }));
            info.catalog.layers.forEach(function (layer) {
                menu.appendChild(checkSection(layer.title, layer.labels.map(function (label) { return { id: label, text: label }; }), ingest.labels_off, noop));
            });
            menu.appendChild(checkSection('Sources', info.catalog.sources.map(function (src) { return { id: src.id, text: src.title }; }), ingest.sources_off, noop));
            const pruneBox = h('input', { type: 'checkbox' });
            pruneBox.addEventListener('change', function () { prune = pruneBox.checked; });
            menu.appendChild(h('label', { class: 'pg-dd-row pg-dd-prune' }, [pruneBox, h('span', { text: 'Also delete stored data of turned-off types' })]));
            menu.appendChild(h('div', { class: 'pg-dd-foot' }, [
                button('Save storage rules', 'pg-btn pg-btn-sm pg-btn-primary', async function () {
                    if (prune && !window.confirm('Delete the stored nodes and relationships of every turned-off type and source from this graph? This cannot be undone.')) return;
                    try {
                        const out = await api('PUT', '/graph/policy' + projectQuery('?'), projectPayload({ ingest: ingest, prune: prune }));
                        await refreshInfo();
                        await load();   // refreshes the status line, so set the message afterwards
                        status.textContent = out.pruned ? ('Saved. Removed ' + out.pruned.removed_nodes + ' nodes and ' + out.pruned.removed_edges + ' relationships.') : 'Storage rules saved.';
                        storeDd.close();
                    } catch (err) { showError(err.message); }
                }, 'check'),
            ]));
            storeDd.place();
        };

        const showNode = function (node) {
            if (!node) { sideHint(); return; }
            clear(side);
            side.appendChild(h('div', { class: 'pg-graph-node-head' }, [
                h('span', { class: 'pg-art-badge', text: node.label }),
                h('strong', { text: node.name }),
            ]));
            side.appendChild(h('code', { class: 'pg-graph-key', text: node.key }));
            if ((node.aliases || []).length) side.appendChild(h('p', { class: 'pg-muted pg-graph-aliases', text: 'Also: ' + node.aliases.join(', ') }));
            if (node.clipped) {   // long texts are sent when the node is opened
                api('GET', '/graph/node?key=' + encodeURIComponent(node.key) + projectQuery('&')).then(function (data) {
                    const full = (data.nodes || []).find(function (n) { return n.key === node.key; });
                    node.clipped = false;
                    if (full) { node.props = full.props; if (memo.selected === node.key) showNode(node); }
                }).catch(function () { /* the short texts stay */ });
            }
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
                side.appendChild(h('div', { class: 'pg-tool-detail-label', text: 'Relationships (' + (node.degree > rels.length ? rels.length + ' of ' + node.degree + ' shown' : rels.length) + ')' }));
                const ul = h('ul', { class: 'pg-graph-rels' });
                const names = {};
                (current.nodes || []).forEach(function (n) { names[n.key] = n.name || n.key; });
                rels.slice(0, 60).forEach(function (e) {
                    const other = e.src === node.key ? e.dst : e.src;
                    const prov = [];
                    if (e.confidence != null) prov.push(Math.round(e.confidence * 100) + '%');
                    if (e.evidence) prov.push(e.evidence);
                    const link = button(names[other] || other, 'pg-link-btn', function () { if (graph) graph.select(other, true); });
                    link.title = other;
                    ul.appendChild(h('li', {}, [
                        h('span', { class: 'pg-muted', text: (e.src === node.key ? '→ ' : '← ') + e.rel + ' ' }),
                        link,
                        prov.length ? h('span', { class: 'pg-graph-prov', title: 'Confidence and evidence', text: prov.join(' · ') })
                            : (e.source === 'phonos' ? null : h('span', { class: 'pg-graph-prov is-none', text: 'no evidence' })),
                    ]));
                });
                side.appendChild(ul);
            }
            side.appendChild(h('div', { class: 'pg-settings-actions' }, [
                node.degree > rels.length ? button('Show its neighbours', 'pg-btn pg-btn-sm', function () { expand(node.key); }, 'plus') : null,
                /^(chat|question):/.test(node.key) && props.chat_id && given(opts.onOpenChat) ? button('Open chat', 'pg-btn pg-btn-sm', function () { opts.onOpenChat(props.chat_id); }, 'external') : null,
                given(opts.onAsk) ? button('Ask about this', 'pg-btn pg-btn-sm', function () { opts.onAsk('Using the knowledge graph, tell me about ' + node.key + ' (' + node.name + '): '); }, 'spark') : null,
                /^job:/.test(node.key) && given(opts.onOpenJob) ? button('Open job', 'pg-btn pg-btn-sm', function () { opts.onOpenJob(node.key.slice(4), node.name); }, 'external') : null,
                /^file:/.test(node.key) && given(opts.onOpenFile) ? button('Open file', 'pg-btn pg-btn-sm', function () { opts.onOpenFile(node.key.slice(5), node.name); }, 'external') : null,
            ]));
        };

        // Bring a node and its neighbours into a view that shows only part of the graph.
        const expand = async function (key) {
            try {
                const data = await api('GET', '/graph/node?key=' + encodeURIComponent(key) + projectQuery('&'));
                const have = {};
                current.nodes.forEach(function (n) { have[n.key] = n; });
                (data.nodes || []).forEach(function (n) { if (!have[n.key]) { have[n.key] = n; current.nodes.push(n); } });
                const links = {};
                const id = function (e) { return e.src + '\u0000' + e.rel + '\u0000' + e.dst; };
                current.edges.forEach(function (e) { links[id(e)] = true; });
                (data.edges || []).forEach(function (e) { if (!links[id(e)]) current.edges.push(e); });
                const center = have[data.center || key];
                if (center) center.degree = 0;   // everything the server sends is here now
                memo.selected = data.center || key;
                draw();
                if (graph) graph.select(memo.selected, true);
            } catch (err) { showError(err.message); }
        };

        // Matches outside the drawn part of a large graph, offered next to the search field's result.
        const findEverywhere = async function (q) {
            try {
                const data = await api('GET', '/graph/search?q=' + encodeURIComponent(q) + projectQuery('&'));
                if (search.value.trim() !== q) return;
                const drawn = {};
                current.nodes.forEach(function (n) { drawn[n.key] = true; });
                const extra = (data.nodes || []).filter(function (n) { return !drawn[n.key]; });
                if (!extra.length) return;
                clear(side);
                side.appendChild(h('div', { class: 'pg-tool-detail-label', text: 'Also in the graph, not drawn yet' }));
                const ul = h('ul', { class: 'pg-graph-rels' });
                extra.forEach(function (n) {
                    ul.appendChild(h('li', {}, [h('span', { class: 'pg-muted', text: n.label + ' ' }),
                        button(n.name || n.key, 'pg-link-btn', function () { expand(n.key); })]));
                });
                side.appendChild(ul);
            } catch (err) { /* the matches in view are still marked */ }
        };

        // Search marks the matches in place (no new layout); the first match is selected and centred.
        let lastQuery = null;
        let hitCount = 0;
        const find = function (jump) {
            if (!graph) { hitsLine.textContent = ''; return; }
            const q = search.value.trim();
            // Same text again (Enter): go on to the next match instead of starting over.
            if (q !== lastQuery || !jump) { hitCount = graph.highlight(q); lastQuery = q; }
            if (!q) { hitsLine.textContent = ''; return; }
            if (!hitCount) {
                hitsLine.textContent = current.truncated ? 'No match in view' : 'No match';
                if (current.truncated) findEverywhere(q);
                return;
            }
            const at = jump ? graph.next() : 0;
            hitsLine.textContent = at ? at + ' of ' + hitCount : hitCount + (hitCount === 1 ? ' match' : ' matches');
        };

        const draw = function () {
            graph = renderGraphCanvas(canvas, current, {
                onSelect: showNode,
                memo: memo,
                rebuild: function () { draw(); },
                onAutoMap: project ? runAutoMap : null,
            });
            lastQuery = null;
            if (!graph) sideHint();
            if (search.value.trim()) find(false);
        };

        const load = async function () {
            status.textContent = 'Loading…';
            errorLine.setAttribute('hidden', '');
            try {
                current = await api('GET', graphUrl());
                if (!display) display = JSON.parse(JSON.stringify(current.display || { labels_off: [], sources_off: [], rels_off: [] }));
                const stats = current.stats || {};
                status.textContent = (current.filtered || current.truncated ? (current.nodes.length + ' of ') : '') + (stats.nodes || 0) + ' nodes · ' + (stats.edges || 0) + ' edges'
                    + (current.filtered ? ' (view filtered)' : '') + (current.truncated ? ' (best connected and newest; search finds the rest)' : '');
                updateBadges();
                draw();
            } catch (err) {
                status.textContent = '';
                clear(canvas);
                canvas.appendChild(h('p', { class: 'pg-error', text: err.message }));
            }
        };
        let timer = null;
        search.addEventListener('input', function () { clearTimeout(timer); timer = setTimeout(function () { find(true); }, 200); });
        search.addEventListener('keydown', function (event) {
            if (event.key === 'Enter') { event.preventDefault(); clearTimeout(timer); find(true); }
        });
        load();
        return { refresh: load };
    }

    window.PhonosGraph = { mount: mount };
})();
