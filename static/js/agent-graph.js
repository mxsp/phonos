/* Phonos Pandora — Interactive Session Agent Graph (Canvas 2D + Inspector).
 *
 * Refined Obsidian / Phonos-Graph visual language:
 *   - Deep obsidian-slate field with subtle radial vignette & micro-dot grid
 *   - Crisp vector glyphs drawn per node kind (session, input, 3D context,
 *     model step, tool, running & finished subagent, database hub, artifact,
 *     approval gate, custom note) with size/shape hierarchy
 *   - Gradient hairline edges with hover/selection neighborhood illumination
 *     and animated glowing packets on active/running work
 *   - Paint-order-stroke halo labels (zero heavy boxes) & smart decluttering
 *   - Compact 1-row top bar + floating zoom stack & glassmorphic inspector
 *
 * Security: zero innerHTML with untrusted data; all dynamic DOM uses textContent.
 */
(function () {
    'use strict';

    const KIND_META = {
        session:  { label: 'Session',  color: '#22d3ee', order: 0 },
        input:    { label: 'Input',    color: '#f5f8fa', order: 1 },
        context:  { label: 'Context',  color: '#5cb8f5', order: 2 },
        model:    { label: 'Model',    color: '#b39dfa', order: 3 },
        tool:     { label: 'Tool',     color: '#5cb8f5', order: 4 },
        subagent: { label: 'Subagent', color: '#f08fc0', order: 5 },
        database: { label: 'Database', color: '#34d399', order: 6 },
        artifact: { label: 'Artifact', color: '#f2c14e', order: 7 },
        approval: { label: 'Approval', color: '#e5a04b', order: 8 },
        note:     { label: 'Note',     color: '#f08fc0', order: 9 },
    };

    const ROLE_COLORS = {
        coder: '#b39dfa',
        researcher: '#5cb8f5',
        analyst: '#34d399',
        summarizer: '#f2c14e',
        reviewer: '#f08fc0',
        crispr: '#34d399',
        general: '#a3b3c5',
    };

    const STATUS_COLORS = {
        running: '#22d3ee',
        pending: '#e5a04b',
        ok: '#34d399',
        done: '#34d399',
        error: '#f07171',
        denied: '#f07171',
        idle: '#a3b3c5',
    };

    const UI_ICONS = {
        search: ['M11 19a8 8 0 1 0 0-16 8 8 0 0 0 0 16z', 'M21 21l-4.35-4.35'],
        follow: ['M12 2a10 10 0 1 0 0 20 10 10 0 0 0 0-20z', 'M12 8v4l3 2'],
        link: ['M10 13a5 5 0 0 0 7.54.54l3-3a5 5 0 0 0-7.07-7.07l-1.72 1.71', 'M14 11a5 5 0 0 0-7.54-.54l-3 3a5 5 0 0 0 7.07 7.07l1.71-1.71'],
        note: ['M12 5v14', 'M5 12h14'],
        sync: ['M23 4v6h-6', 'M1 20v-6h6', 'M3.51 9a9 9 0 0 1 14.85-3.36L23 10', 'M1 14l4.64 4.36A9 9 0 0 0 20.49 15'],
        download: ['M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4', 'M7 10l5 5 5-5', 'M12 15V3'],
        image: ['M3 5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2v14a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V5z', 'M8.5 10a1.5 1.5 0 1 0 0-3 1.5 1.5 0 0 0 0 3z', 'M21 15l-5-5L5 21'],
        expand: ['M15 3h6v6', 'M9 21H3v-6', 'M21 3l-7 7', 'M3 21l7-7'],
        compress: ['M4 14h6v6', 'M20 10h-6V4', 'M14 10l7-7', 'M3 21l7-7'],
        close: ['M18 6L6 18', 'M6 6l12 12'],
        plus: ['M12 5v14', 'M5 12h14'],
        minus: ['M5 12h14'],
        fit: ['M4 9V4h5', 'M20 9V4h-5', 'M4 15v5h5', 'M20 15v5h-5'],
    };

    // A running node breathes: one slow, shallow pulse about every four seconds.
    const PULSE_RATE = 0.0016;
    const PACKET_RATE = 0.00028;
    const MAX_PACKETS = 12;        // moving dots on active edges at the same time
    const FOLD_AT = 350;           // from this size, older turns start folded into their question
    const FOLD_KEEP = 3;           // … except the latest ones
    const BIG = 400;               // visible nodes from which detail is drawn only when zoomed in

    const READONLY_RERUN_BLOCKLIST = new Set([
        'ws_write', 'ws_edit', 'ws_delete', 'ws_import_project_file', 'ws_import_job_output',
        'database_import', 'database_bulk_import', 'save_note', 'delete_note', 'run_command',
        'run_python', 'phonos_cli', 'propose_job', 'propose_custom_model_job', 'prepare_job',
        'delegate_task', 'delegate_parallel', 'update_plan', 'run_model', 'submit_job',
    ]);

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
                else node.setAttribute(key, String(value));
            });
        }
        (children || []).forEach(function (child) {
            if (child == null) return;
            node.appendChild(typeof child === 'string' ? document.createTextNode(child) : child);
        });
        return node;
    }

    function svgIcon(name, size) {
        const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
        const sz = String(size || 14);
        svg.setAttribute('viewBox', '0 0 24 24');
        svg.setAttribute('width', sz);
        svg.setAttribute('height', sz);
        svg.setAttribute('fill', 'none');
        svg.setAttribute('stroke', 'currentColor');
        svg.setAttribute('stroke-width', '2');
        svg.setAttribute('stroke-linecap', 'round');
        svg.setAttribute('stroke-linejoin', 'round');
        svg.setAttribute('aria-hidden', 'true');
        (UI_ICONS[name] || UI_ICONS.fit).forEach(function (d) {
            const p = document.createElementNS('http://www.w3.org/2000/svg', 'path');
            p.setAttribute('d', d);
            svg.appendChild(p);
        });
        return svg;
    }

    function clear(el) {
        while (el && el.firstChild) el.removeChild(el.firstChild);
        return el;
    }

    function prettyJson(val) {
        if (val == null || val === '') return '';
        if (typeof val === 'string') {
            const trimmed = val.trim();
            if (trimmed && (trimmed[0] === '{' || trimmed[0] === '[')) {
                try { return JSON.stringify(JSON.parse(trimmed), null, 2); } catch (e) { /* keep string */ }
            }
            return val;
        }
        try { return JSON.stringify(val, null, 2); } catch (e) { return String(val); }
    }

    function truncateText(ctx, text, maxWidth) {
        const str = String(text || '');
        if (!str) return '';
        if (ctx.measureText(str).width <= maxWidth) return str;
        let lo = 0;
        let hi = str.length;
        while (lo < hi) {
            const mid = (lo + hi + 1) >> 1;
            if (ctx.measureText(str.slice(0, mid) + '…').width <= maxWidth) lo = mid;
            else hi = mid - 1;
        }
        return str.slice(0, Math.max(1, lo)) + '…';
    }

    function nodeColor(node) {
        if (!node) return '#94a3b8';
        if (node.kind === 'subagent') {
            if (node.status === 'error') return STATUS_COLORS.error;
            const role = (node.data && node.data.role) || 'general';
            return ROLE_COLORS[role] || KIND_META.subagent.color;
        }
        return (KIND_META[node.kind] && KIND_META[node.kind].color) || '#94a3b8';
    }

    function statusColor(status) {
        return STATUS_COLORS[String(status || 'done').toLowerCase()] || '#94a3b8';
    }

    function displayLabel(node) {
        if (!node) return '';
        const d = node.data || {};
        // Keep model step labels crisp ("Step 1", "Step 2" ...) instead of repeating long model IDs 12 times
        if (node.kind === 'model' && d.step) {
            return 'Step ' + d.step + (d.tool_call_count ? '' : ' · Reply');
        }
        return node.label || node.node_key || '';
    }

    function nodeSearchBlob(node) {
        const d = node.data || {};
        return [
            node.node_key,
            node.kind,
            node.label,
            node.subtitle,
            node.status,
            d.tool_name,
            d.category,
            d.database,
            d.role,
            d.model,
            d.task,
            d.summary,
            d.last_query,
            d.path,
            d.job_id,
            d.user_note,
            Array.isArray(d.user_tags) ? d.user_tags.join(' ') : '',
            typeof d.prompt === 'string' ? d.prompt.slice(0, 600) : '',
            typeof d.answer === 'string' ? d.answer.slice(0, 600) : '',
            d.arguments ? JSON.stringify(d.arguments).slice(0, 600) : '',
        ].filter(Boolean).join(' ').toLowerCase();
    }

    function drawRoundRect(ctx, x, y, w, hVal, r) {
        const radius = Array.isArray(r) ? r : [r, r, r, r];
        const tl = Math.min(radius[0], w / 2, hVal / 2);
        const tr = Math.min(radius[1], w / 2, hVal / 2);
        const br = Math.min(radius[2], w / 2, hVal / 2);
        const bl = Math.min(radius[3], w / 2, hVal / 2);
        ctx.beginPath();
        ctx.moveTo(x + tl, y);
        ctx.lineTo(x + w - tr, y);
        ctx.arcTo(x + w, y, x + w, y + tr, tr);
        ctx.lineTo(x + w, y + hVal - br);
        ctx.arcTo(x + w, y + hVal, x + w - br, y + hVal, br);
        ctx.lineTo(x + bl, y + hVal);
        ctx.arcTo(x, y + hVal, x, y + hVal - bl, bl);
        ctx.lineTo(x, y + tl);
        ctx.arcTo(x, y, x + tl, y, tl);
        ctx.closePath();
    }

    // Phonos protein folding / wiggle animation (N→C rainbow helix hairpin, matching agent.js drawFold)
    const FOLD_N = 30;
    const FOLD_PERIOD = 9000;
    let foldShapes = null;
    const REDUCED_MOTION = !!(window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches);

    function foldTargets() {
        if (foldShapes) return foldShapes;
        const centre = function (pts) {
            const c = [0, 0, 0];
            pts.forEach(function (p) { c[0] += p[0]; c[1] += p[1]; c[2] += p[2]; });
            return pts.map(function (p) { return [p[0] - c[0] / pts.length, p[1] - c[1] / pts.length, p[2] - c[2] / pts.length]; });
        };
        const nat = [];
        const delay = [];
        for (let i = 0; i < FOLD_N; i += 1) {
            let x; let y; let z;
            if (i < 12) {
                const a = i * 1.75; x = -3.4 + 1.3 * Math.cos(a); z = 1.3 * Math.sin(a); y = -8 + i * 1.45;
                delay.push(0.12 * Math.abs(i - 6) / 6);
            } else if (i < 16) {
                const u = (i - 11) / 5; x = -3.4 + 6.8 * u; y = 8.4 + 2 * Math.sin(u * Math.PI); z = 0.5 * Math.sin(u * 6);
                delay.push(0.22 + 0.03 * (i - 12));
            } else {
                const k = i - 16; const a = k * 1.75 + 1; x = 3.4 + 1.3 * Math.cos(a); z = 1.3 * Math.sin(a); y = 8 - k * 1.25;
                delay.push(0.32 + 0.3 * k / 13);
            }
            nat.push([x, y, z]);
        }
        let seed = 11;
        const rnd = function () { seed = (seed * 16807) % 2147483647; return seed / 2147483647; };
        const coil = [[0, 0, 0]];
        for (let i = 1; i < FOLD_N; i += 1) {
            const t = rnd() * Math.PI * 2; const p = Math.acos(2 * rnd() - 1); const q = coil[i - 1];
            coil.push([q[0] + 1.7 * Math.sin(p) * Math.cos(t), q[1] + 1.1 * Math.sin(p) * Math.sin(t) + 0.68, q[2] + 1.6 * Math.cos(p)]);
        }
        foldShapes = { nat: centre(nat), coil: centre(coil), delay: delay };
        return foldShapes;
    }

    function foldProgress(t) {
        const ease = function (x) { x = Math.max(0, Math.min(1, x)); return x * x * (3 - 2 * x); };
        if (t < 0.12) return 0;
        if (t < 0.5) return ease((t - 0.12) / 0.38);
        if (t < 0.76) return 1;
        return 1 - ease((t - 0.76) / 0.24);
    }

    function drawProteinFold(ctx, cx, cy, radius, now) {
        const shapes = foldTargets();
        const still = REDUCED_MOTION;
        const t = still ? 0.6 : ((now || 0) % FOLD_PERIOD) / FOLD_PERIOD;
        const p = foldProgress(t);
        const yaw = still ? 0.5 : (now || 0) * 0.00055;
        const amp = 0.12 + 0.75 * (1 - p);
        const cos = Math.cos(yaw);
        const sin = Math.sin(yaw);
        const scale = (radius * 1.55) / 21;
        const P = [];
        for (let i = 0; i < FOLD_N; i += 1) {
            const d = shapes.delay[i];
            const f = Math.max(0, Math.min(1, (p - d) / (1 - d * 0.9)));
            const a = shapes.coil[i]; const b = shapes.nat[i];
            const q = [a[0] + (b[0] - a[0]) * f, a[1] + (b[1] - a[1]) * f, a[2] + (b[2] - a[2]) * f];
            if (!still) {
                q[0] += amp * Math.sin((now || 0) * 0.0031 + i * 0.55);
                q[1] += amp * Math.sin((now || 0) * 0.0027 + i * 0.47 + 1.7);
                q[2] += amp * Math.sin((now || 0) * 0.0023 + i * 0.61 + 4.1);
            }
            P.push(q);
        }
        for (let it = 0; it < 6; it += 1) {
            for (let i = 0; i < FOLD_N - 1; i += 1) {
                for (const [j, lo, hi] of [[i + 1, 1.45, 1.75], [i + 2, 2.3, 99]]) {
                    if (j >= FOLD_N) continue;
                    const a = P[i]; const b = P[j];
                    const dx = b[0] - a[0]; const dy = b[1] - a[1]; const dz = b[2] - a[2];
                    const len = Math.hypot(dx, dy, dz) || 0.001;
                    const target = len < lo ? lo : (len > hi ? hi : len);
                    if (target === len) continue;
                    const k = (len - target) / len * 0.5;
                    a[0] += dx * k; a[1] += dy * k; a[2] += dz * k;
                    b[0] -= dx * k; b[1] -= dy * k; b[2] -= dz * k;
                }
            }
        }
        const pts = [];
        for (let i = 0; i < FOLD_N; i += 1) {
            const x = P[i][0]; const y = P[i][1]; const z = P[i][2];
            const rx = x * cos + z * sin; const rz = -x * sin + z * cos;
            const persp = 22 / (22 + rz);
            pts.push({ x: cx + y * scale * persp, y: cy - rx * scale * persp, z: rz, s: persp });
        }
        const segs = [];
        for (let i = 0; i < FOLD_N - 1; i += 1) segs.push(i);
        segs.sort(function (i, j) { return (pts[j].z + pts[j + 1].z) - (pts[i].z + pts[i + 1].z); });

        ctx.save();
        ctx.beginPath();
        ctx.arc(cx, cy, Math.max(4, radius - 1.5), 0, Math.PI * 2);
        ctx.clip();
        ctx.lineCap = 'round';
        const baseW = Math.max(1.3, radius * 0.095);
        segs.forEach(function (i) {
            const a = pts[i]; const b = pts[i + 1];
            const depth = (a.s + b.s) / 2;
            ctx.strokeStyle = 'hsl(' + Math.round(240 * (1 - i / (FOLD_N - 2))) + ' 88% ' + Math.round(52 + 14 * depth) + '%)';
            ctx.globalAlpha = Math.max(0.5, Math.min(1, depth * 0.96));
            ctx.lineWidth = Math.max(1.1, baseW * depth);
            ctx.beginPath();
            ctx.moveTo(a.x, a.y);
            ctx.lineTo(b.x, b.y);
            ctx.stroke();
        });
        ctx.restore();
    }

    // Crisp vector glyph drawn directly on Canvas 2D (scales cleanly at any zoom)
    function drawNodeGlyph(ctx, kind, cx, cy, size, color, now) {
        if (kind === 'session') {
            drawProteinFold(ctx, cx, cy, size, now);
            return;
        }
        ctx.save();
        ctx.translate(cx, cy);
        ctx.strokeStyle = color;
        ctx.fillStyle = color;
        ctx.lineWidth = 1.6;
        ctx.lineCap = 'round';
        ctx.lineJoin = 'round';
        const s = size * 0.52;

        if (kind === 'input') {
            // Prompt chevron >_
            ctx.beginPath();
            ctx.moveTo(-s * 0.7, -s * 0.65);
            ctx.lineTo(s * 0.1, 0);
            ctx.lineTo(-s * 0.7, s * 0.65);
            ctx.moveTo(s * 0.2, s * 0.65);
            ctx.lineTo(s * 0.85, s * 0.65);
            ctx.stroke();
        } else if (kind === 'context') {
            // 3D cube outline
            ctx.beginPath();
            ctx.moveTo(0, -s);
            ctx.lineTo(s * 0.9, -s * 0.45);
            ctx.lineTo(s * 0.9, s * 0.45);
            ctx.lineTo(0, s);
            ctx.lineTo(-s * 0.9, s * 0.45);
            ctx.lineTo(-s * 0.9, -s * 0.45);
            ctx.closePath();
            ctx.moveTo(0, 0);
            ctx.lineTo(0, s);
            ctx.moveTo(0, 0);
            ctx.lineTo(s * 0.9, -s * 0.45);
            ctx.moveTo(0, 0);
            ctx.lineTo(-s * 0.9, -s * 0.45);
            ctx.stroke();
        } else if (kind === 'model') {
            // Neural diamond + core dot
            ctx.beginPath();
            ctx.moveTo(0, -s);
            ctx.lineTo(s, 0);
            ctx.lineTo(0, s);
            ctx.lineTo(-s, 0);
            ctx.closePath();
            ctx.stroke();
            ctx.beginPath();
            ctx.arc(0, 0, s * 0.28, 0, Math.PI * 2);
            ctx.fill();
        } else if (kind === 'tool') {
            // Lightning bolt / execution icon
            ctx.beginPath();
            ctx.moveTo(s * 0.15, -s);
            ctx.lineTo(-s * 0.65, s * 0.08);
            ctx.lineTo(s * 0.05, s * 0.08);
            ctx.lineTo(-s * 0.15, s);
            ctx.lineTo(s * 0.65, -s * 0.08);
            ctx.lineTo(-s * 0.05, -s * 0.08);
            ctx.closePath();
            ctx.stroke();
        } else if (kind === 'subagent') {
            // Twin connected agent nodes
            ctx.beginPath();
            ctx.arc(-s * 0.45, -s * 0.25, s * 0.34, 0, Math.PI * 2);
            ctx.arc(s * 0.5, -s * 0.15, s * 0.28, 0, Math.PI * 2);
            ctx.stroke();
            ctx.beginPath();
            ctx.arc(-s * 0.45, s * 0.65, s * 0.45, Math.PI, Math.PI * 2);
            ctx.stroke();
            ctx.beginPath();
            ctx.arc(s * 0.5, s * 0.65, s * 0.36, Math.PI, Math.PI * 2);
            ctx.stroke();
        } else if (kind === 'database') {
            // Database cylinder
            ctx.beginPath();
            ctx.ellipse(0, -s * 0.62, s * 0.85, s * 0.32, 0, 0, Math.PI * 2);
            ctx.stroke();
            ctx.beginPath();
            ctx.moveTo(-s * 0.85, -s * 0.62);
            ctx.lineTo(-s * 0.85, s * 0.62);
            ctx.ellipse(0, s * 0.62, s * 0.85, s * 0.32, 0, Math.PI, 0, true);
            ctx.lineTo(s * 0.85, -s * 0.62);
            ctx.stroke();
            ctx.beginPath();
            ctx.ellipse(0, 0, s * 0.85, s * 0.28, 0, 0, Math.PI);
            ctx.stroke();
        } else if (kind === 'artifact') {
            // Document / file glyph
            ctx.beginPath();
            ctx.moveTo(-s * 0.65, -s * 0.9);
            ctx.lineTo(s * 0.2, -s * 0.9);
            ctx.lineTo(s * 0.7, -s * 0.4);
            ctx.lineTo(s * 0.7, s * 0.9);
            ctx.lineTo(-s * 0.65, s * 0.9);
            ctx.closePath();
            ctx.stroke();
            ctx.beginPath();
            ctx.moveTo(s * 0.2, -s * 0.9);
            ctx.lineTo(s * 0.2, -s * 0.4);
            ctx.lineTo(s * 0.7, -s * 0.4);
            ctx.stroke();
        } else if (kind === 'approval') {
            // Shield
            ctx.beginPath();
            ctx.moveTo(0, -s);
            ctx.lineTo(s * 0.8, -s * 0.55);
            ctx.lineTo(s * 0.75, s * 0.25);
            ctx.quadraticCurveTo(0, s * 1.05, 0, s * 1.05);
            ctx.quadraticCurveTo(0, s * 1.05, -s * 0.75, s * 0.25);
            ctx.lineTo(-s * 0.8, -s * 0.55);
            ctx.closePath();
            ctx.stroke();
        } else {
            // Note / tag pin
            ctx.beginPath();
            ctx.moveTo(-s * 0.7, -s * 0.7);
            ctx.lineTo(s * 0.7, -s * 0.7);
            ctx.lineTo(s * 0.7, s * 0.7);
            ctx.lineTo(-s * 0.7, s * 0.7);
            ctx.closePath();
            ctx.moveTo(-s * 0.35, -s * 0.15);
            ctx.lineTo(s * 0.35, -s * 0.15);
            ctx.moveTo(-s * 0.35, s * 0.25);
            ctx.lineTo(s * 0.2, s * 0.25);
            ctx.stroke();
        }
        ctx.restore();
    }

    // -------------------------------------------------------------------------
    // Main Controller Class
    // -------------------------------------------------------------------------
    class AgentGraphController {
        constructor(container, options) {
            this.container = container;
            this.options = options || {};
            this.api = this.options.api;
            this.chatId = null;
            this.chatTitle = '';

            this.nodesMap = new Map();
            this.edgesMap = new Map();
            this.nodes = [];
            this.edges = [];

            this.layout = localStorage.getItem('phonos-agent-graph-layout') || 'force';
            const savedDist = parseInt(localStorage.getItem('phonos-agent-graph-distance') || '100', 10);
            this.distancePercent = Number.isFinite(savedDist) ? Math.max(60, Math.min(260, savedDist)) : 100;
            this.followLive = true;
            this.fullscreen = false;
            this.linkMode = false;
            this.linkSourceKey = null;
            this.searchQuery = '';
            this.statusFilter = 'all';
            this.hiddenKinds = new Set();
            this.showFinishedSubagents = true;
            this.collapsedKeys = new Set();

            this.selectedKey = null;
            this.hoveredKey = null;
            this.draggingNode = null;
            this.dragMoved = false;
            this.isPanning = false;
            this.panStart = { x: 0, y: 0 };
            this.pointerWorld = { x: 0, y: 0 };
            this.pointerScreen = { x: 0, y: 0 };

            this.cam = { x: 0, y: 0, zoom: 1, targetX: 0, targetY: 0, targetZoom: 1, lerping: false };
            // 3D view: the same graph through an orbiting perspective camera (see _draw3D). Nodes carry a z next to x and y.
            this.mode3d = localStorage.getItem('phonos-agent-graph-3d') === '1';
            this.spin3d = localStorage.getItem('phonos-agent-graph-spin') !== '0';
            this.cam3 = { yaw: 0.55, pitch: 0.34, dist: 900, fitDist: 900, minDist: 60, maxDist: 9000, tx: 0, ty: 0, tz: 0, goal: null, auto: true };
            this.simEnergy = 0;
            this.animFrame = null;
            this.lastFrameTs = 0;
            this.mounted = false;
            this.minimapDragging = false;
            this._visCache = null;

            this._buildDOM();
            this._bindEvents();
            this._startLoop();
            this.mounted = true;
        }

        // ---------------------------------------------------------------------
        // DOM Construction (Ultra-clean 1-row top bar + floating canvas controls)
        // ---------------------------------------------------------------------
        _buildDOM() {
            clear(this.container);
            this.root = h('div', { class: 'pag-root' });

            this.searchInput = h('input', {
                type: 'search',
                class: 'pag-search',
                placeholder: 'Search graph…',
                'aria-label': 'Search session graph',
            });
            this.searchInput.addEventListener('input', () => {
                this.searchQuery = this.searchInput.value.trim().toLowerCase();
                this._renderLegendAndCounts();
            });
            this.searchInput.addEventListener('keydown', (e) => {
                if (e.key === 'Enter' && this.searchQuery) {
                    const vis = this._visibleNodes();
                    const hit = vis.find((n) => nodeSearchBlob(n).indexOf(this.searchQuery) >= 0);
                    if (hit) {
                        this.selectNode(hit.node_key);
                        this.focusNode(hit.node_key, 1.15);
                    }
                }
            });

            this.layoutBtns = {};
            const layoutGroup = h('div', { class: 'pag-seg', role: 'group', 'aria-label': 'Graph layout' });
            [['force', 'Force'], ['flow', 'Flow'], ['radial', 'Radial']].forEach((pair) => {
                const btn = h('button', {
                    type: 'button',
                    class: 'pag-seg-btn' + (this.layout === pair[0] ? ' is-active' : ''),
                    text: pair[1],
                    onclick: () => this.setLayout(pair[0]),
                });
                this.layoutBtns[pair[0]] = btn;
                layoutGroup.appendChild(btn);
            });

            this.mode3dBtn = h('button', {
                type: 'button',
                class: 'pag-seg-btn' + (this.mode3d ? ' is-active' : ''),
                text: '3D',
                title: 'Show the graph in 3D: drag to rotate, scroll to zoom, shift-drag to pan',
                'aria-pressed': this.mode3d ? 'true' : 'false',
                onclick: () => this.setMode3d(!this.mode3d),
            });
            this.spinBtn = h('button', {
                type: 'button',
                class: 'pag-seg-btn' + (this.spin3d ? ' is-active' : ''),
                text: 'Spin',
                title: 'Turn the 3D graph slowly while nothing is hovered, selected or dragged',
                'aria-pressed': this.spin3d ? 'true' : 'false',
                hidden: !this.mode3d,
                onclick: () => this.setSpin3d(!this.spin3d),
            });
            const modeGroup = h('div', { class: 'pag-seg', role: 'group', 'aria-label': 'Graph view' }, [this.mode3dBtn, this.spinBtn]);

            const iconBtn = (iconName, title, onClick, extraClass) => h('button', {
                type: 'button',
                class: 'pag-icon-btn' + (extraClass ? ' ' + extraClass : ''),
                title: title,
                'aria-label': title,
                onclick: onClick,
            }, [svgIcon(iconName, 14)]);

            this.followBtn = iconBtn('follow', 'Follow live activity (auto-pan to new nodes)', () => {
                this.followLive = !this.followLive;
                this.followBtn.classList.toggle('is-active', this.followLive);
            }, 'is-active');

            this.linkBtn = iconBtn('link', 'Link two nodes with a custom edge', () => this._toggleLinkMode());
            this.addNoteBtn = iconBtn('note', 'Add custom note node', () => this._promptAddNote());
            this.rebuildBtn = iconBtn('sync', 'Sync / rebuild graph from chat history', () => this.rebuild());
            this.exportJsonBtn = iconBtn('download', 'Export session graph as JSON', () => this.exportJson());
            this.exportPngBtn = iconBtn('image', 'Save canvas snapshot as PNG', () => this.exportPng());

            this.expandBtn = iconBtn('expand', 'Expand fullscreen / restore split', () => {
                this.fullscreen = !this.fullscreen;
                clear(this.expandBtn);
                this.expandBtn.appendChild(svgIcon(this.fullscreen ? 'compress' : 'expand', 14));
                this.expandBtn.classList.toggle('is-active', this.fullscreen);
                if (this.options.onToggleFullscreen) this.options.onToggleFullscreen(this.fullscreen);
                setTimeout(() => { this.resize(); this.fitToView(true); }, 70);
            });

            this.closeBtn = iconBtn('close', 'Close Agent Graph', () => {
                if (this.options.onClose) this.options.onClose();
            });

            this.titleBadge = h('span', { class: 'pag-title-badge', text: 'Agent Graph' });
            this.livePill = h('span', { class: 'pag-live-pill', hidden: true, text: 'LIVE' });

            const topBar = h('div', { class: 'pag-topbar' }, [
                h('div', { class: 'pag-topbar-left' }, [
                    this.titleBadge,
                    this.livePill,
                    h('div', { class: 'pag-search-wrap' }, [
                        svgIcon('search', 12),
                        this.searchInput,
                    ]),
                ]),
                h('div', { class: 'pag-topbar-right' }, [
                    modeGroup,
                    layoutGroup,
                    h('div', { class: 'pag-tool-divider' }),
                    this.followBtn,
                    this.linkBtn,
                    this.addNoteBtn,
                    this.rebuildBtn,
                    this.exportJsonBtn,
                    this.exportPngBtn,
                    h('div', { class: 'pag-tool-divider' }),
                    this.expandBtn,
                    this.closeBtn,
                ]),
            ]);

            // Compact filter strip
            this.filterRow = h('div', { class: 'pag-filterbar' });
            this.kindChipsHost = h('div', { class: 'pag-kind-chips' });
            this.statusSelect = h('select', { class: 'pag-status-select', 'aria-label': 'Filter by status' }, [
                h('option', { value: 'all', text: 'All' }),
                h('option', { value: 'running', text: 'Running' }),
                h('option', { value: 'done', text: 'Done' }),
                h('option', { value: 'error', text: 'Errors' }),
            ]);
            this.statusSelect.addEventListener('change', () => {
                this.statusFilter = this.statusSelect.value;
                this._invalidateVisCache();
            });

            const finishedCheck = h('input', { type: 'checkbox' });
            finishedCheck.checked = true;
            finishedCheck.addEventListener('change', () => {
                this.showFinishedSubagents = finishedCheck.checked;
                this._invalidateVisCache();
            });
            const finishedLabel = h('label', { class: 'pag-check-pill', title: 'Keep finished subagents visible on the graph' }, [
                finishedCheck,
                h('span', { text: 'Finished subagents' }),
            ]);

            this.distSlider = h('input', {
                type: 'range',
                class: 'pag-dist-slider',
                min: '60',
                max: '260',
                step: '5',
                value: String(this.distancePercent),
                'aria-label': 'Node distance percent',
                title: 'Adjust node spacing % (double-click to reset to 100%)',
            });
            this.distValEl = h('span', {
                class: 'pag-dist-val',
                text: this.distancePercent + '%',
                title: 'Double-click to reset spacing to 100%',
            });
            this.distSlider.addEventListener('input', () => {
                this.setDistancePercent(parseInt(this.distSlider.value, 10));
            });
            const resetDist = () => this.setDistancePercent(100);
            this.distSlider.addEventListener('dblclick', resetDist);
            this.distValEl.addEventListener('dblclick', resetDist);
            const distPill = h('label', { class: 'pag-dist-pill', title: 'Node distance percentage (60%–260%)' }, [
                h('span', { text: 'Dist' }),
                this.distSlider,
                this.distValEl,
            ]);

            this.filterRow.appendChild(this.kindChipsHost);
            this.filterRow.appendChild(h('div', { class: 'pag-filter-right' }, [distPill, finishedLabel, this.statusSelect]));

            // Stage
            this.stage = h('div', { class: 'pag-stage' });
            this.canvasWrap = h('div', { class: 'pag-canvas-wrap' });
            this.canvas = h('canvas', { class: 'pag-canvas' });
            this.ctx = this.canvas.getContext('2d');

            this.emptyOverlay = h('div', { class: 'pag-empty-overlay' }, [
                h('div', { class: 'pag-empty-title', text: 'Session Agent Graph' }),
                h('p', {
                    class: 'pag-empty-desc',
                    text: 'Send a prompt in Pandora to watch inputs, model steps, tool calls, subagents (live & finished), databases, and artifacts map in real time.',
                }),
            ]);

            this.linkBanner = h('div', { class: 'pag-link-banner', hidden: true });
            this.tooltip = h('div', { class: 'pag-tooltip', hidden: true });
            this.statsPill = h('div', { class: 'pag-stats-pill', text: '0 nodes · 0 edges' });

            // Floating zoom stack (bottom-right, matching PhonosGraph)
            this.zoomInBtn = iconBtn('plus', 'Zoom in', () => this._zoomBy(1.22));
            this.fitBtn = iconBtn('fit', 'Fit graph to view', () => this.fitToView(true));
            this.zoomOutBtn = iconBtn('minus', 'Zoom out', () => this._zoomBy(0.82));
            const zoomStack = h('div', { class: 'pag-zoom-stack' }, [
                this.zoomInBtn,
                this.fitBtn,
                this.zoomOutBtn,
            ]);

            // Floating minimap (bottom-left above stats pill)
            this.minimapWrap = h('div', { class: 'pag-minimap-wrap', title: 'Click or drag to pan viewport', hidden: this.mode3d });
            this.minimapCanvas = h('canvas', { class: 'pag-minimap', width: '148', height: '94' });
            this.minimapCtx = this.minimapCanvas.getContext('2d');
            this.minimapWrap.appendChild(this.minimapCanvas);

            this.canvasWrap.appendChild(this.canvas);
            this.canvasWrap.appendChild(this.emptyOverlay);
            this.canvasWrap.appendChild(this.linkBanner);
            this.canvasWrap.appendChild(this.tooltip);
            this.canvasWrap.appendChild(this.minimapWrap);
            this.canvasWrap.appendChild(this.statsPill);
            this.canvasWrap.appendChild(zoomStack);

            this.inspector = h('aside', { class: 'pag-inspector', hidden: true });

            this.stage.appendChild(this.canvasWrap);
            this.stage.appendChild(this.inspector);

            this.root.appendChild(topBar);
            this.root.appendChild(this.filterRow);
            this.root.appendChild(this.stage);
            this.container.appendChild(this.root);

            this.resize();
            this._renderLegendAndCounts();
        }

        // ---------------------------------------------------------------------
        // Public API
        // ---------------------------------------------------------------------
        resize() {
            if (!this.canvasWrap || !this.canvas) return;
            const rect = this.canvasWrap.getBoundingClientRect();
            const w = Math.max(100, Math.floor(rect.width));
            const hVal = Math.max(100, Math.floor(rect.height));
            const dpr = window.devicePixelRatio || 1;
            this._lastChange = performance.now();
            this.width = w;
            this.height = hVal;
            this.dpr = dpr;
            this.canvas.width = Math.floor(w * dpr);
            this.canvas.height = Math.floor(hVal * dpr);
            this.canvas.style.width = w + 'px';
            this.canvas.style.height = hVal + 'px';
        }

        setChat(chat) {
            const nextId = chat ? chat.id : null;
            this.chatTitle = (chat && chat.title) || 'Session Graph';
            if (nextId !== this.chatId) {
                this.chatId = nextId;
                this.selectedKey = null;
                this.hoveredKey = null;
                this.linkMode = false;
                this.linkSourceKey = null;
                this._updateLinkBanner();
                this._renderInspector();
            }
        }

        clearGraph() {
            this.version = '';
            this.nodesMap.clear();
            this.edgesMap.clear();
            this.nodes = [];
            this.edges = [];
            this._invalidateVisCache();
            this.selectedKey = null;
            this.hoveredKey = null;
            this._renderInspector();
            this._renderLegendAndCounts();
            this._updateEmptyState();
        }

        setGraph(graphData) {
            const rawNodes = (graphData && graphData.nodes) || [];
            const rawEdges = (graphData && graphData.edges) || [];
            const prevPositions = new Map();
            this.nodesMap.forEach((n, key) => {
                prevPositions.set(key, { x: n.x, y: n.y, z: n.z, vx: n.vx, vy: n.vy, pinned: n.pinned });
            });

            this.nodesMap.clear();
            this.edgesMap.clear();
            this.collapsedKeys.clear();

            rawNodes.forEach((rn, idx) => {
                const prev = prevPositions.get(rn.node_key);
                const pinnedPos = rn.data && rn.data.pinned_pos;
                const node = Object.assign({}, rn, {
                    x: pinnedPos ? Number(pinnedPos.x) : (prev ? prev.x : (Math.cos(idx * 1.1) * 140)),
                    y: pinnedPos ? Number(pinnedPos.y) : (prev ? prev.y : (Math.sin(idx * 1.1) * 140)),
                    z: prev ? prev.z : undefined,
                    vx: 0,
                    vy: 0,
                    vz: 0,
                    pinned: !!pinnedPos || (prev ? prev.pinned : false),
                    bornAt: performance.now(),
                });
                if (rn.data && rn.data.collapsed) this.collapsedKeys.add(rn.node_key);
                this.nodesMap.set(rn.node_key, node);
            });

            rawEdges.forEach((re) => {
                this.edgesMap.set(re.edge_key, Object.assign({}, re));
            });

            this._rebuildArrays();
            this._foldOldTurns();
            this._applyLayoutPositions(false);
            this._settle();
            this._renderLegendAndCounts();
            this._updateEmptyState();
            if (this.selectedKey && this.nodesMap.has(this.selectedKey)) {
                this._renderInspector();
            } else {
                this.selectedKey = null;
                this._renderInspector();
            }
            this.resize();
            setTimeout(() => this.fitToView(false), 25);
        }

        mergeGraph(graphData) {
            if (!this.nodesMap.size) {
                this.setGraph(graphData);
                return;
            }
            const rawNodes = (graphData && graphData.nodes) || [];
            const rawEdges = (graphData && graphData.edges) || [];
            const nextNodeKeys = new Set();
            rawNodes.forEach((rn) => nextNodeKeys.add(rn.node_key));
            const nextEdgeKeys = new Set();
            rawEdges.forEach((re) => nextEdgeKeys.add(re.edge_key));

            // Capture positions of any removed live placeholder nodes so promoted model nodes inherit them seamlessly
            const removedLiveByParent = new Map();
            const removeNodes = [];
            this.nodesMap.forEach((n, key) => {
                if (!nextNodeKeys.has(key)) {
                    if (key.indexOf('model:live:') === 0 && n.parent_key) {
                        removedLiveByParent.set(n.parent_key + ':' + (n.turn_index || 0), n);
                    }
                    removeNodes.push(key);
                }
            });
            const replaceNodes = {};
            if (removedLiveByParent.size) {
                rawNodes.forEach((rn) => {
                    if (rn.kind === 'model' && !this.nodesMap.has(rn.node_key) && rn.parent_key) {
                        const match = removedLiveByParent.get(rn.parent_key + ':' + (rn.turn_index || 0));
                        if (match) {
                            replaceNodes[match.node_key] = rn.node_key;
                            removedLiveByParent.delete(rn.parent_key + ':' + (rn.turn_index || 0));
                        }
                    }
                });
            }

            let edgesRemoved = false;
            this.edgesMap.forEach((_e, key) => {
                if (!nextEdgeKeys.has(key)) {
                    this.edgesMap.delete(key);
                    edgesRemoved = true;
                }
            });

            this.applyDelta(rawNodes, rawEdges, {
                replaceNodes: replaceNodes,
                removeNodes: removeNodes.filter((k) => !replaceNodes[k]),
                edgesRemoved: edgesRemoved,
            });
        }

        applyDelta(deltaNodes, deltaEdges, opts) {
            if (!this.width || !this.height) this.resize();
            const options = opts && typeof opts === 'object' ? opts : {};
            const replaceNodes = options.replaceNodes || null;
            const removeNodes = Array.isArray(options.removeNodes) ? options.removeNodes : [];
            const inheritedPos = new Map();
            let mutated = !!options.edgesRemoved;

            if (replaceNodes) {
                Object.keys(replaceNodes).forEach((oldKey) => {
                    const newKey = replaceNodes[oldKey];
                    const oldNode = this.nodesMap.get(oldKey);
                    if (oldNode) {
                        inheritedPos.set(newKey, {
                            x: oldNode.x,
                            y: oldNode.y,
                            z: oldNode.z,
                            vx: oldNode.vx,
                            vy: oldNode.vy,
                            pinned: oldNode.pinned,
                            bornAt: oldNode.bornAt,
                        });
                        this.nodesMap.delete(oldKey);
                        mutated = true;
                    }
                    if (this.selectedKey === oldKey) this.selectedKey = newKey;
                    if (this.hoveredKey === oldKey) this.hoveredKey = newKey;
                    this.edgesMap.forEach((e, eKey) => {
                        if (e.source_key === oldKey || e.target_key === oldKey) {
                            this.edgesMap.delete(eKey);
                            mutated = true;
                        }
                    });
                });
            }

            removeNodes.forEach((rKey) => {
                if (this.nodesMap.delete(rKey)) mutated = true;
                if (this.selectedKey === rKey) this.selectedKey = null;
                if (this.hoveredKey === rKey) this.hoveredKey = null;
                this.edgesMap.forEach((e, eKey) => {
                    if (e.source_key === rKey || e.target_key === rKey) {
                        this.edgesMap.delete(eKey);
                        mutated = true;
                    }
                });
            });

            let added = 0;
            let edgesAdded = 0;
            let newestNode = null;
            (deltaNodes || []).forEach((rn) => {
                const existing = this.nodesMap.get(rn.node_key);
                const pinnedPos = rn.data && rn.data.pinned_pos;
                if (existing) {
                    const changed = existing.status !== rn.status || existing.label !== rn.label || existing.subtitle !== rn.subtitle;
                    // A poll sends short data: keep the full data that is already here while nothing changed.
                    const keep = !changed && rn.data && rn.data.partial && existing.data && !existing.data.partial ? existing.data : null;
                    Object.assign(existing, rn);
                    if (keep) existing.data = keep;
                    if (pinnedPos) {
                        existing.x = Number(pinnedPos.x);
                        existing.y = Number(pinnedPos.y);
                        existing.pinned = true;
                    }
                    if (rn.data && rn.data.collapsed != null) {
                        if (rn.data.collapsed) this.collapsedKeys.add(rn.node_key);
                        else this.collapsedKeys.delete(rn.node_key);
                    }
                    if (changed) {
                        mutated = true;
                        newestNode = existing;
                    }
                } else {
                    const inherited = inheritedPos.get(rn.node_key);
                    const parent = rn.parent_key ? this.nodesMap.get(rn.parent_key) : null;
                    const isSubTool = !!(rn.data && rn.data.from_subagent);
                    const angle = (this.nodesMap.size * 2.39996) % (Math.PI * 2);
                    const spawnR = isSubTool ? 62 : 128;
                    const startX = pinnedPos
                        ? Number(pinnedPos.x)
                        : (inherited ? inherited.x : (parent ? parent.x + Math.cos(angle) * spawnR : Math.cos(angle) * 76));
                    const startY = pinnedPos
                        ? Number(pinnedPos.y)
                        : (inherited ? inherited.y : (parent ? parent.y + Math.sin(angle) * spawnR : Math.sin(angle) * 76));
                    const node = Object.assign({}, rn, {
                        x: startX,
                        y: startY,
                        z: inherited ? inherited.z : undefined,
                        vz: 0,
                        vx: inherited ? inherited.vx : 0,
                        vy: inherited ? inherited.vy : 0,
                        pinned: !!pinnedPos || !!(inherited && inherited.pinned),
                        bornAt: inherited ? inherited.bornAt : performance.now(),
                    });
                    this.nodesMap.set(rn.node_key, node);
                    if (!inherited) added += 1;
                    mutated = true;
                    newestNode = node;
                }
            });

            (deltaEdges || []).forEach((re) => {
                if (!this.edgesMap.has(re.edge_key)) edgesAdded += 1;
                this.edgesMap.set(re.edge_key, Object.assign({}, re));
            });

            this._rebuildArrays();
            if (added > 0 || edgesAdded > 0) {
                if (this.layout === 'force') {
                    // Gentle, density-scaled re-energize so settled nodes stay calm when many nodes exist
                    const nudge = added > 0
                        ? Math.max(0.28, 0.72 - this.nodes.length * 0.0055)
                        : Math.max(0.18, 0.35 - this.nodes.length * 0.003);
                    this.simEnergy = Math.max(this.simEnergy, nudge);
                } else {
                    this._applyLayoutPositions(true);
                }
            }
            if (mutated || added > 0 || edgesAdded > 0) {
                this._renderLegendAndCounts();
                this._updateEmptyState();
                if (this.selectedKey && this.nodesMap.has(this.selectedKey)) {
                    this._renderInspector();
                } else if (this.selectedKey && !this.nodesMap.has(this.selectedKey)) {
                    this.selectedKey = null;
                    this._renderInspector();
                }
            }
            if (added > 0 && this.followLive && newestNode && !this.draggingNode && !this.isPanning) {
                const now = performance.now();
                const lastFollow = this._lastFollowTs || 0;
                if (this.nodes.length <= 6) {
                    this._lastFollowTs = now;
                    this.fitToView(true);
                } else if (now - lastFollow >= 420) {
                    // Only pan camera if the newest node sits outside the inner 70% of the visible canvas
                    const viewW = this._visibleCanvasWidth();
                    const sx = newestNode.x * this.cam.zoom + this.cam.x;
                    const sy = newestNode.y * this.cam.zoom + this.cam.y;
                    const padX = viewW * 0.16;
                    const padY = this.height * 0.16;
                    if (sx < padX || sx > viewW - padX || sy < padY || sy > this.height - padY) {
                        this._lastFollowTs = now;
                        this.focusNode(newestNode.node_key, Math.max(0.58, Math.min(this.cam.zoom, 1.0)));
                    }
                }
            }
        }

        getStats() {
            let running = 0;
            this.nodes.forEach((n) => {
                if (n.status === 'running' || n.status === 'pending') running += 1;
            });
            this._running = running;
            return { totalNodes: this.nodes.length, totalEdges: this.edges.length, running: running };
        }

        setLayout(mode) {
            this.layout = mode;
            try { localStorage.setItem('phonos-agent-graph-layout', mode); } catch (e) { /* ignore */ }
            Object.keys(this.layoutBtns).forEach((k) => {
                this.layoutBtns[k].classList.toggle('is-active', k === mode);
            });
            this._applyLayoutPositions(false);
            this._settle();
            this.fitToView(true);
        }

        setDistancePercent(pct) {
            const clamped = Math.max(60, Math.min(260, Math.round(Number(pct) || 100)));
            const prev = this.distancePercent || 100;
            this.distancePercent = clamped;
            if (this.distSlider && String(this.distSlider.value) !== String(clamped)) {
                this.distSlider.value = String(clamped);
            }
            if (this.distValEl) this.distValEl.textContent = clamped + '%';
            try { localStorage.setItem('phonos-agent-graph-distance', String(clamped)); } catch (e) { /* ignore */ }
            if (!this.nodes.length) return;
            if (this.layout === 'flow') {
                this._computeFlowLayout();
            } else if (this.layout === 'radial') {
                this._computeRadialLayout();
            } else {
                // Smoothly breathe existing node positions outward/inward around center and let force settle
                const ratio = clamped / Math.max(1, prev);
                const blend = 1 + (ratio - 1) * 0.65;
                this.nodes.forEach((n) => {
                    if (n.pinned || n === this.draggingNode || n.kind === 'session') return;
                    n.x *= blend;
                    n.y *= blend;
                });
                this.simEnergy = Math.max(this.simEnergy, 0.58);
            }
        }

        setMode3d(on) {
            this.mode3d = !!on;
            try { localStorage.setItem('phonos-agent-graph-3d', this.mode3d ? '1' : '0'); } catch (e) { /* ignore */ }
            this.mode3dBtn.classList.toggle('is-active', this.mode3d);
            this.mode3dBtn.setAttribute('aria-pressed', this.mode3d ? 'true' : 'false');
            this.spinBtn.hidden = !this.mode3d;
            if (this.minimapWrap) this.minimapWrap.hidden = this.mode3d;
            this._hideTooltip();
            if (this.mode3d) {
                this._ensureZ(true);
                this.cam3.auto = true;
                if (this.layout === 'force') this.simEnergy = Math.max(this.simEnergy, 0.7);
                this._fit3(false);
            } else {
                // Nodes pinned by hand in 3D only stood still there; in 2D they move with the layout again.
                this.nodes.forEach((n) => { if (n.pin3) { n.pin3 = false; if (!(n.data && n.data.pinned_pos)) n.pinned = false; } });
                if (this.layout === 'force') this.simEnergy = Math.max(this.simEnergy, 0.35);
                this.fitToView(false);
            }
            this._lastChange = performance.now();
        }

        setSpin3d(on) {
            this.spin3d = !!on;
            try { localStorage.setItem('phonos-agent-graph-spin', this.spin3d ? '1' : '0'); } catch (e) { /* ignore */ }
            this.spinBtn.classList.toggle('is-active', this.spin3d);
            this.spinBtn.setAttribute('aria-pressed', this.spin3d ? 'true' : 'false');
            this._lastChange = performance.now();
        }

        selectNode(nodeKey) {
            this.selectedKey = nodeKey && this.nodesMap.has(nodeKey) ? nodeKey : null;
            this._lastChange = performance.now();
            this._renderInspector();
        }

        _visibleCanvasWidth() {
            if (!this.fullscreen && this.inspector && !this.inspector.hidden) {
                const iw = this.inspector.offsetWidth || 300;
                if (this.width - iw > 160) return this.width - iw - 12;
            }
            return this.width;
        }

        focusNode(nodeKey, targetZoom) {
            const node = this.nodesMap.get(nodeKey);
            if (!node) return;
            if (this.mode3d) { this._focus3(node); return; }
            const viewW = this._visibleCanvasWidth();
            const z = targetZoom != null ? targetZoom : Math.max(this.cam.zoom, 1.0);
            this.cam.targetZoom = Math.max(0.25, Math.min(2.6, z));
            this.cam.targetX = viewW / 2 - node.x * this.cam.targetZoom;
            this.cam.targetY = this.height / 2 - node.y * this.cam.targetZoom;
            this.cam.lerping = true;
            this._lastChange = performance.now();
        }

        fitToView(animate) {
            if (this.mode3d) { this.cam3.auto = true; this._fit3(animate); return; }
            const viewW = this._visibleCanvasWidth();
            const vis = this._visibleNodes();
            if (!vis.length) {
                this.cam.x = viewW / 2;
                this.cam.y = this.height / 2;
                this.cam.zoom = 1;
                this.cam.lerping = false;
                return;
            }
            let minX = Infinity, maxX = -Infinity, minY = Infinity, maxY = -Infinity;
            vis.forEach((n) => {
                const dim = this._nodeBox(n);
                minX = Math.min(minX, n.x - dim.w / 2 - 26);
                maxX = Math.max(maxX, n.x + dim.w / 2 + 26);
                minY = Math.min(minY, n.y - dim.h / 2 - 16);
                maxY = Math.max(maxY, n.y + dim.h / 2 + 28);
            });
            const pad = 54;
            const spanW = Math.max(120, maxX - minX + pad * 2);
            const spanH = Math.max(120, maxY - minY + pad * 2);
            const zoom = Math.max(vis.length > 200 ? 0.04 : 0.28, Math.min(1.22, Math.min(viewW / spanW, this.height / spanH)));
            const cx = (minX + maxX) / 2;
            const cy = (minY + maxY) / 2;
            const tx = viewW / 2 - cx * zoom;
            const ty = this.height / 2 - cy * zoom;
            if (animate) {
                this.cam.targetX = tx;
                this.cam.targetY = ty;
                this.cam.targetZoom = zoom;
                this.cam.lerping = true;
            } else {
                this.cam.x = tx;
                this.cam.y = ty;
                this.cam.zoom = zoom;
                this.cam.lerping = false;
            }
        }

        async rebuild() {
            if (!this.chatId || !this.api) return;
            this.rebuildBtn.disabled = true;
            try {
                const data = await this.api('POST', '/chats/' + this.chatId + '/session-graph/rebuild', {});
                if (data.graph) this.setGraph(data.graph);
            } catch (err) {
                if (this.options.onError) this.options.onError(err.message);
            } finally {
                this.rebuildBtn.disabled = false;
            }
        }

        async exportJson() {
            let nodes = this.nodes;
            if (this.api && this.chatId && nodes.some((n) => n.data && n.data.partial)) {
                try { nodes = (await this.api('GET', '/chats/' + this.chatId + '/session-graph')).graph.nodes; } catch (err) { /* export what is here */ }
            }
            const payload = {
                chat_id: this.chatId,
                title: this.chatTitle,
                exported_at: new Date().toISOString(),
                nodes: nodes.map((n) => ({
                    node_key: n.node_key,
                    kind: n.kind,
                    label: n.label,
                    subtitle: n.subtitle,
                    status: n.status,
                    turn_index: n.turn_index,
                    parent_key: n.parent_key,
                    data: n.data,
                })),
                edges: this.edges.map((e) => ({
                    edge_key: e.edge_key,
                    source_key: e.source_key,
                    target_key: e.target_key,
                    relation: e.relation,
                    label: e.label,
                })),
            };
            const blob = new Blob([JSON.stringify(payload, null, 2)], { type: 'application/json' });
            const url = URL.createObjectURL(blob);
            const a = h('a', { href: url, download: 'phonos-agent-graph-' + (this.chatId || 'session') + '.json' });
            document.body.appendChild(a);
            a.click();
            a.remove();
            setTimeout(() => URL.revokeObjectURL(url), 1000);
        }

        exportPng() {
            if (!this.canvas) return;
            const url = this.canvas.toDataURL('image/png');
            const a = h('a', { href: url, download: 'phonos-agent-graph-' + (this.chatId || 'session') + '.png' });
            document.body.appendChild(a);
            a.click();
            a.remove();
        }

        destroy() {
            if (this.animFrame) cancelAnimationFrame(this.animFrame);
            this.animFrame = null;
            this.mounted = false;
        }

        // ---------------------------------------------------------------------
        // Filtering & Visibility
        // ---------------------------------------------------------------------
        _invalidateVisCache() {
            this._visCache = null;
            this._matchCache = null;
            this._lastChange = performance.now();
        }

        _rebuildArrays() {
            this.nodes = Array.from(this.nodesMap.values());
            this.edges = Array.from(this.edgesMap.values());
            this._invalidateVisCache();
            this.childrenByParent = new Map();
            this.edgesByNode = new Map();
            this.degreeByNode = new Map();
            this.nodes.forEach((n) => {
                if (n.parent_key) {
                    if (!this.childrenByParent.has(n.parent_key)) this.childrenByParent.set(n.parent_key, []);
                    this.childrenByParent.get(n.parent_key).push(n.node_key);
                }
            });
            this.edges.forEach((e) => {
                if (!this.edgesByNode.has(e.source_key)) this.edgesByNode.set(e.source_key, []);
                if (!this.edgesByNode.has(e.target_key)) this.edgesByNode.set(e.target_key, []);
                this.edgesByNode.get(e.source_key).push(e);
                this.edgesByNode.get(e.target_key).push(e);
                this.degreeByNode.set(e.source_key, (this.degreeByNode.get(e.source_key) || 0) + 1);
                this.degreeByNode.set(e.target_key, (this.degreeByNode.get(e.target_key) || 0) + 1);
            });
        }

        // The outermost folded node above each node (undefined: none); folded.size() per node is its "+N" badge.
        _foldMap() {
            const root = new Map();
            const counts = new Map();
            if (this.collapsedKeys.size) {
                this.nodes.forEach((start) => {
                    const path = [];
                    let key = start.node_key;
                    while (key && !root.has(key) && this.nodesMap.has(key)) {
                        root.set(key, null);          // also ends a loop in the parent links
                        path.push(key);
                        key = this.nodesMap.get(key).parent_key;
                    }
                    for (let i = path.length - 1; i >= 0; i -= 1) {
                        const parent = this.nodesMap.get(path[i]).parent_key;
                        root.set(path[i], (parent && root.get(parent)) || (this.collapsedKeys.has(parent) ? parent : null));
                    }
                });
                root.forEach((top) => { if (top) counts.set(top, (counts.get(top) || 0) + 1); });
            }
            this.foldCounts = counts;
            return root;
        }

        // Put what a folded node hides around it, so opening it does not throw nodes across the picture.
        _placeFolded(key) {
            const center = this.nodesMap.get(key);
            if (!center) return;
            const folded = this._foldMap();
            let i = 0;
            this.nodes.forEach((n) => {
                if (folded.get(n.node_key) !== key || (n.pinned && n.data && n.data.pinned_pos)) return;
                i += 1;
                const r = 60 + 30 * Math.sqrt(i);
                n.x = center.x + Math.cos(i * 2.39996) * r;
                n.y = center.y + Math.sin(i * 2.39996) * r;
                n.vx = 0;
                n.vy = 0;
            });
        }

        // A long chat opens readable: every older question stands for its whole turn. Opening or folding one by hand
        // is remembered with the node and always wins.
        _foldOldTurns() {
            if (this.nodes.length < FOLD_AT) return;
            const inputs = this.nodes.filter((n) => n.kind === 'input').sort((a, b) => (b.turn_index || 0) - (a.turn_index || 0));
            inputs.slice(FOLD_KEEP).forEach((n) => {
                if (!n.data || n.data.collapsed == null) this.collapsedKeys.add(n.node_key);
            });
            this._invalidateVisCache();
        }

        _visibleNodes() {
            if (this._visCache) return this._visCache;
            const folded = this._foldMap();
            this._visCache = this.nodes.filter((n) => {
                if (this.hiddenKinds.has(n.kind)) return false;
                if (!this.showFinishedSubagents && n.kind === 'subagent' && n.status !== 'running' && n.status !== 'pending') {
                    return false;
                }
                if (this.statusFilter === 'running' && n.status !== 'running' && n.status !== 'pending' && n.kind !== 'session') {
                    return false;
                }
                if (this.statusFilter === 'done' && n.status !== 'done' && n.status !== 'ok' && n.kind !== 'session') {
                    return false;
                }
                if (this.statusFilter === 'error' && n.status !== 'error' && n.status !== 'denied' && n.kind !== 'session') {
                    return false;
                }
                if (folded.get(n.node_key)) return false;
                return true;
            });
            return this._visCache;
        }

        _updateEmptyState() {
            if (!this.emptyOverlay) return;
            this.emptyOverlay.hidden = this.nodes.length > 0;
            const stats = this.getStats();
            this.statsPill.textContent = stats.totalNodes + ' nodes · ' + stats.totalEdges + ' edges' +
                (stats.running ? ' · ' + stats.running + ' active' : '');
            const hidden = this.nodes.length - this._visibleNodes().length;
            if (hidden && this.collapsedKeys.size) this.statsPill.textContent += ' · ' + hidden + ' folded (select a question to open it)';
            this.livePill.hidden = stats.running === 0;
            if (this.options.onStatsChange) this.options.onStatsChange(stats);
        }

        _renderLegendAndCounts() {
            if (!this.kindChipsHost) return;
            const counts = {};
            this.nodes.forEach((n) => {
                counts[n.kind] = (counts[n.kind] || 0) + 1;
            });
            clear(this.kindChipsHost);
            Object.keys(KIND_META).forEach((kind) => {
                const count = counts[kind] || 0;
                if (count === 0 && !this.hiddenKinds.has(kind)) return;
                const meta = KIND_META[kind];
                const hidden = this.hiddenKinds.has(kind);
                const chip = h('button', {
                    type: 'button',
                    class: 'pag-kind-chip' + (hidden ? ' is-muted' : ''),
                    title: (hidden ? 'Show ' : 'Hide ') + meta.label + ' nodes',
                    onclick: () => {
                        if (this.hiddenKinds.has(kind)) this.hiddenKinds.delete(kind);
                        else this.hiddenKinds.add(kind);
                        this._invalidateVisCache();
                        this._renderLegendAndCounts();
                    },
                }, [
                    h('span', { class: 'pag-kind-dot', style: { background: meta.color } }),
                    h('span', { text: meta.label }),
                    h('span', { class: 'pag-kind-count', text: String(count) }),
                ]);
                this.kindChipsHost.appendChild(chip);
            });
            this._updateEmptyState();
        }

        // ---------------------------------------------------------------------
        // Layout Engines: Force DB, Flow DAG, Radial
        // ---------------------------------------------------------------------
        _applyLayoutPositions(incremental) {
            if (!this.nodes.length) return;
            if (this.layout === 'flow') {
                this._computeFlowLayout();
                this.simEnergy = 0;
            } else if (this.layout === 'radial') {
                this._computeRadialLayout();
                this.simEnergy = 0;
            } else {
                if (!incremental) {
                    this._initForcePositions();
                }
                this.simEnergy = 1.0;
            }
            if (this.mode3d) this._ensureZ(!incremental);
        }

        _initForcePositions() {
            const distScale = (this.distancePercent || 100) / 100;
            const kindRank = { session: 0, context: 1, input: 1, model: 2, tool: 3, subagent: 3, database: 4, artifact: 4, approval: 3, note: 4 };
            const primary = [];
            const subToolsByParent = new Map();

            // Folded nodes take no room; they are placed around their question when it is opened.
            this._visibleNodes().forEach((n) => {
                if (n.kind === 'session') {
                    if (!(n.pinned && n.data && n.data.pinned_pos)) {
                        n.x = 0;
                        n.y = 0;
                        n.vx = 0;
                        n.vy = 0;
                    }
                    return;
                }
                if (n.data && n.data.from_subagent && n.parent_key) {
                    if (!subToolsByParent.has(n.parent_key)) subToolsByParent.set(n.parent_key, []);
                    subToolsByParent.get(n.parent_key).push(n);
                } else {
                    primary.push(n);
                }
            });

            primary.sort((a, b) => ((kindRank[a.kind] || 3) - (kindRank[b.kind] || 3)) || ((a.turn_index || 0) - (b.turn_index || 0)));
            const golden = 2.399963229728653;
            primary.forEach((n, idx) => {
                if (n.pinned && n.data && n.data.pinned_pos) return;
                // Give subagents with many tools slightly more radial elbow room around the outer core
                const subCount = (subToolsByParent.get(n.node_key) || []).length;
                const baseR = (46 * Math.sqrt(idx + 1.4) + (subCount > 4 ? 75 : 0)) * distScale;
                const angle = idx * golden;
                n.x = Math.cos(angle) * baseR;
                n.y = Math.sin(angle) * baseR;
                n.vx = 0;
                n.vy = 0;
            });

            // Place subagent tool constellations in tidy concentric halos around their parent subagent
            subToolsByParent.forEach((list, parentKey) => {
                const parent = this.nodesMap.get(parentKey);
                const px = parent ? parent.x : 220 * distScale;
                const py = parent ? parent.y : 0;
                const outAngle = Math.atan2(py, px) || 0;
                list.forEach((n, idx) => {
                    if (n.pinned && n.data && n.data.pinned_pos) return;
                    const ring = Math.floor(idx / 12);
                    const slot = idx % 12;
                    const perRing = Math.min(12, list.length - ring * 12);
                    const radius = (58 + ring * 30) * distScale;
                    const ang = outAngle + (slot / Math.max(1, perRing)) * Math.PI * 2 + ring * 0.28;
                    n.x = px + Math.cos(ang) * radius;
                    n.y = py + Math.sin(ang) * radius;
                    n.vx = 0;
                    n.vy = 0;
                });
            });
        }

        _computeNodeDepths() {
            const depths = new Map();
            const roots = this.nodes.filter((n) => n.kind === 'session');
            const queue = [];
            roots.forEach((r) => { depths.set(r.node_key, 0); queue.push(r.node_key); });

            // Shortest-path BFS over structural hierarchy edges (skip chaining back-edges so multi-step chats never explode radially)
            const outMap = new Map();
            this.edges.forEach((e) => {
                if (e.relation === 'attached_context' || e.relation === 'fed_into' || e.relation === 'next_turn') return;
                if (!outMap.has(e.source_key)) outMap.set(e.source_key, []);
                outMap.get(e.source_key).push(e.target_key);
            });
            this.nodes.forEach((n) => {
                if (n.parent_key) {
                    if (!outMap.has(n.parent_key)) outMap.set(n.parent_key, []);
                    outMap.get(n.parent_key).push(n.node_key);
                }
            });

            while (queue.length) {
                const cur = queue.shift();
                const d = depths.get(cur) || 0;
                (outMap.get(cur) || []).forEach((nxt) => {
                    if (!depths.has(nxt) && d + 1 <= 7) {
                        depths.set(nxt, d + 1);
                        queue.push(nxt);
                    }
                });
            }

            this.nodes.forEach((n) => {
                if (depths.has(n.node_key)) return;
                if (n.kind === 'context') depths.set(n.node_key, 0);
                else if (n.kind === 'input') depths.set(n.node_key, 1);
                else if (n.kind === 'model') depths.set(n.node_key, 2);
                else if (n.kind === 'tool') depths.set(n.node_key, 3);
                else if (n.kind === 'subagent') depths.set(n.node_key, 3);
                else if (n.kind === 'database' || n.kind === 'artifact') depths.set(n.node_key, 4);
                else depths.set(n.node_key, 2);
            });
            return depths;
        }

        _computeFlowLayout() {
            const distScale = (this.distancePercent || 100) / 100;
            const depths = this._computeNodeDepths();
            const cols = new Map();
            this.nodes.forEach((n) => {
                const col = depths.get(n.node_key) || 0;
                if (!cols.has(col)) cols.set(col, []);
                cols.get(col).push(n);
            });
            const colSpacing = 248 * distScale;
            const rowSpacing = 76 * distScale;
            Array.from(cols.keys()).sort((a, b) => a - b).forEach((colIdx) => {
                const list = cols.get(colIdx);
                list.sort((a, b) => (a.turn_index - b.turn_index) || (a.id - b.id));
                const totalH = (list.length - 1) * rowSpacing;
                list.forEach((n, idx) => {
                    if (n.pinned && n.data && n.data.pinned_pos) return;
                    n.x = colIdx * colSpacing;
                    n.y = idx * rowSpacing - totalH / 2;
                    n.vx = 0;
                    n.vy = 0;
                });
            });
        }

        _computeRadialLayout() {
            const distScale = (this.distancePercent || 100) / 100;
            const depths = this._computeNodeDepths();
            const rings = new Map();
            this.nodes.forEach((n) => {
                const r = depths.get(n.node_key) || 0;
                if (!rings.has(r)) rings.set(r, []);
                rings.get(r).push(n);
            });
            let prevRadius = 0;
            Array.from(rings.keys()).sort((a, b) => a - b).forEach((ringIdx) => {
                const list = rings.get(ringIdx);
                if (ringIdx === 0 && list.length === 1) {
                    const root = list[0];
                    if (!(root.pinned && root.data && root.data.pinned_pos)) {
                        root.x = 0;
                        root.y = 0;
                    }
                    prevRadius = 0;
                    return;
                }
                const baseR = ringIdx === 0
                    ? 88 * distScale
                    : Math.max(prevRadius + 82 * distScale, (104 + (ringIdx - 1) * 78) * distScale);
                const radius = Math.max(baseR, (list.length * 42 * distScale) / (Math.PI * 2));
                prevRadius = radius;
                list.forEach((n, idx) => {
                    if (n.pinned && n.data && n.data.pinned_pos) return;
                    const angle = (idx / Math.max(1, list.length)) * Math.PI * 2 - Math.PI / 2 + ringIdx * 0.42;
                    n.x = Math.cos(angle) * radius;
                    n.y = Math.sin(angle) * radius;
                    n.vx = 0;
                    n.vy = 0;
                });
            });
        }

        // Lay the graph out before it is shown, for at most a third of a second; the rest settles in view.
        _settle() {
            if (this.layout !== 'force' || this.nodes.length < 2) return;
            const until = performance.now() + 330;
            for (let i = 0; i < 110 && performance.now() < until; i += 1) this._stepForceSimulation();
        }

        // Calls visit(i, j) for every pair closer than reach. A grid keeps large graphs away from n² pairs.
        _pairs(vis, reach, visit) {
            const count = vis.length;
            if (count <= 260) {
                for (let i = 0; i < count; i += 1) for (let j = i + 1; j < count; j += 1) visit(i, j);
                return;
            }
            const cells = new Map();
            const cellOf = new Array(count);
            for (let i = 0; i < count; i += 1) {
                const cx = Math.floor(vis[i].x / reach);
                const cy = Math.floor(vis[i].y / reach);
                cellOf[i] = [cx, cy];
                const key = cx * 100003 + cy;
                const list = cells.get(key);
                if (list) list.push(i); else cells.set(key, [i]);
            }
            for (let i = 0; i < count; i += 1) {
                for (let ox = -1; ox <= 1; ox += 1) {
                    for (let oy = -1; oy <= 1; oy += 1) {
                        const list = cells.get((cellOf[i][0] + ox) * 100003 + cellOf[i][1] + oy);
                        if (!list) continue;
                        for (let k = 0; k < list.length; k += 1) if (list[k] > i) visit(i, list[k]);
                    }
                }
            }
        }

        _stepForceSimulation() {
            if (this.layout !== 'force' || this.simEnergy <= 0.004) return;
            const vis = this._visibleNodes();
            const count = vis.length;
            if (count < 2) {
                this.simEnergy = 0;
                return;
            }
            const byKey = new Map();
            vis.forEach((n) => byKey.set(n.node_key, n));
            const D3 = !!this.mode3d;
            if (D3) this._ensureZ(false);

            // Smooth velocity-Verlet cooling scaled by alpha & user distance slider so dense graphs stay crisp & tunable
            const distScale = (this.distancePercent || 100) / 100;
            const alpha = Math.min(1, this.simEnergy);
            const repulsion = (12800 / (1 + count * 0.018)) * distScale * distScale * alpha;
            // Far nodes hardly push each other; a shorter reach keeps every step of a large graph quick.
            const maxRepelDist = (count > 260 ? Math.max(190, 620 - count * 0.5) : 420 + Math.min(200, count * 1.6)) * distScale;
            const maxRepelSq = maxRepelDist * maxRepelDist;
            const springBase = 0.04 * alpha;
            const gravity = ((0.015 + Math.min(0.016, count * 0.00018)) / Math.sqrt(distScale)) * alpha;
            const damping = count > 50 ? 0.7 : 0.77;
            const minSep = (count > 60 ? 74 : 92) * distScale;

            this._pairs(vis, maxRepelDist, (i, j) => {
                    const a = vis[i];
                    const aSub = !!(a.data && a.data.from_subagent);
                    const b = vis[j];
                    const bSub = !!(b.data && b.data.from_subagent);
                    let dx = b.x - a.x;
                    let dy = b.y - a.y;
                    let dz = D3 ? b.z - a.z : 0;
                    let distSq = dx * dx + dy * dy + dz * dz;
                    if (distSq > maxRepelSq) return;
                    if (distSq < 4) {
                        const ang = ((i * 31 + j * 17) % 360) * (Math.PI / 180);
                        dx = Math.cos(ang) * 4;
                        dy = Math.sin(ang) * 4;
                        distSq = 16;
                    }
                    const sameSubParent = aSub && bSub && a.parent_key && a.parent_key === b.parent_key;
                    const pairScale = sameSubParent ? 0.34 : ((aSub || bSub) ? 0.52 : 1.0);
                    const pairMinSep = sameSubParent ? (38 * distScale) : ((aSub || bSub) ? (58 * distScale) : minSep);
                    const clampedSq = Math.max(distSq, 256);
                    const dist = Math.sqrt(distSq);
                    let force = (repulsion * pairScale) / clampedSq;
                    if (dist < pairMinSep) {
                        force += (pairMinSep - dist) * (sameSubParent ? 0.14 : 0.18) * alpha;
                    }
                    const fx = (dx / dist) * force;
                    const fy = (dy / dist) * force;
                    const fz = (dz / dist) * force;
                    const ma = a.kind === 'session' ? 0.2 : (a.kind === 'subagent' ? 0.55 : 1);
                    const mb = b.kind === 'session' ? 0.2 : (b.kind === 'subagent' ? 0.55 : 1);
                    if (!a.pinned && a !== this.draggingNode) { a.vx -= fx * ma; a.vy -= fy * ma; if (D3) a.vz -= fz * ma; }
                    if (!b.pinned && b !== this.draggingNode) { b.vx += fx * mb; b.vy += fy * mb; if (D3) b.vz += fz * mb; }
            });

            this.edges.forEach((e) => {
                const s = byKey.get(e.source_key);
                const t = byKey.get(e.target_key);
                if (!s || !t) return;
                const dx = t.x - s.x;
                const dy = t.y - s.y;
                const dz = D3 ? t.z - s.z : 0;
                const dist = Math.sqrt(dx * dx + dy * dy + dz * dz) || 1;
                const srcIsSubTool = !!(s.data && s.data.from_subagent);
                let ideal = 118;
                let weight = 1.0;
                if (e.relation === 'responded') { ideal = 98; weight = 1.1; }
                else if (e.relation === 'called_tool') { ideal = 104; weight = 1.05; }
                else if (e.relation === 'subagent_called') { ideal = 66; weight = 1.65; }
                else if (e.relation === 'queried_db') {
                    // Keep subagent tool halos from yanking the entire subagent into a shared DB hub
                    ideal = srcIsSubTool ? 175 : 138;
                    weight = srcIsSubTool ? 0.16 : 0.62;
                } else if (e.relation === 'delegated_to') { ideal = 152; weight = 1.15; }
                else if (e.relation === 'fed_into' || e.relation === 'next_turn') { ideal = 118; weight = 0.24; }
                ideal *= distScale;
                const sDeg = (this.degreeByNode && this.degreeByNode.get(s.node_key)) || 1;
                const tDeg = (this.degreeByNode && this.degreeByNode.get(t.node_key)) || 1;
                const hubScale = 1 / Math.sqrt(Math.max(1, Math.min(sDeg, tDeg)));
                const force = (dist - ideal) * springBase * weight * (0.45 + 0.55 * hubScale);
                const fx = (dx / dist) * force;
                const fy = (dy / dist) * force;
                const fz = (dz / dist) * force;
                const ms = s.kind === 'session' ? 0.2 : (e.relation === 'subagent_called' ? 0.25 : 1);
                const mt = t.kind === 'session' ? 0.2 : 1;
                if (!s.pinned && s !== this.draggingNode) { s.vx += fx * ms; s.vy += fy * ms; if (D3) s.vz += fz * ms; }
                if (!t.pinned && t !== this.draggingNode) { t.vx -= fx * mt; t.vy -= fy * mt; if (D3) t.vz -= fz * mt; }
            });

            const maxSpeed = 14 * Math.max(1, distScale * 0.85) * alpha;
            const boundR = Math.max(760, Math.min(440 + count * 6.5, 110 * Math.sqrt(count))) * distScale;
            let totalSpeed = 0;
            vis.forEach((n) => {
                if (n.pinned || n === this.draggingNode) {
                    n.vx = 0;
                    n.vy = 0;
                    n.vz = 0;
                    return;
                }
                const g = n.kind === 'session' ? gravity * 6.0 : gravity;
                n.vx = (n.vx - n.x * g) * damping;
                n.vy = (n.vy - n.y * g) * damping;
                if (D3) n.vz = (n.vz - n.z * g) * damping;
                // Soft radial containment so no outlier node can ever drift into space and break fitToView()
                const rDist = Math.sqrt(n.x * n.x + n.y * n.y + (D3 ? n.z * n.z : 0));
                if (rDist > boundR) {
                    const pull = (rDist - boundR) * 0.08 * alpha;
                    n.vx -= (n.x / rDist) * pull;
                    n.vy -= (n.y / rDist) * pull;
                    if (D3) n.vz -= (n.z / rDist) * pull;
                }
                const speed = Math.sqrt(n.vx * n.vx + n.vy * n.vy + (D3 ? n.vz * n.vz : 0));
                if (speed > maxSpeed && speed > 0) {
                    n.vx = (n.vx / speed) * maxSpeed;
                    n.vy = (n.vy / speed) * maxSpeed;
                    if (D3) n.vz = (n.vz / speed) * maxSpeed;
                    totalSpeed += maxSpeed;
                } else {
                    totalSpeed += speed;
                }
                n.x += n.vx;
                n.y += n.vy;
                if (D3) n.z += n.vz;
            });

            this.simEnergy *= count > 50 ? 0.964 : 0.976;
            if (totalSpeed < 0.05 * count && this.simEnergy < 0.14) {
                this.simEnergy = 0;
                vis.forEach((n) => { n.vx = 0; n.vy = 0; n.vz = 0; });
            }
        }

        // ---------------------------------------------------------------------
        // Coordinate Helpers & Hit Testing
        // ---------------------------------------------------------------------
        _screenToWorld(sx, sy) {
            return {
                x: (sx - this.cam.x) / this.cam.zoom,
                y: (sy - this.cam.y) / this.cam.zoom,
            };
        }

        _nodeBox(node) {
            if (this.layout === 'flow') {
                const w = node.kind === 'subagent' ? 202 : (node.kind === 'session' ? 190 : 182);
                const hVal = node.kind === 'subagent' ? 60 : 52;
                return { shape: 'card', w: w, h: hVal, r: 8 };
            }
            const deg = (this.degreeByNode && this.degreeByNode.get(node.node_key)) || 1;
            const degBonus = Math.min(5, Math.sqrt(deg) * 1.4);
            let r = 13 + degBonus;
            if (node.kind === 'session') r = 25 + degBonus * 0.5;
            else if (node.kind === 'subagent') r = 19 + degBonus * 0.6;
            else if (node.kind === 'database') r = 18 + degBonus * 0.8;
            else if (node.kind === 'input') r = 16 + degBonus * 0.4;
            else if (node.kind === 'model') r = 12 + degBonus * 0.3;
            else if (node.kind === 'tool') r = (node.data && node.data.from_subagent) ? (10.5 + degBonus * 0.25) : (14 + degBonus * 0.4);
            else if (node.kind === 'artifact') r = 14 + degBonus * 0.3;
            else if (node.kind === 'note') r = 13;
            return { shape: 'circle', r: r, w: r * 2, h: r * 2 };
        }

        _hitTest(wx, wy) {
            const vis = this._visibleNodes();
            for (let i = vis.length - 1; i >= 0; i -= 1) {
                const n = vis[i];
                const box = this._nodeBox(n);
                if (box.shape === 'card') {
                    if (wx >= n.x - box.w / 2 && wx <= n.x + box.w / 2 && wy >= n.y - box.h / 2 && wy <= n.y + box.h / 2) {
                        return n;
                    }
                } else {
                    const dx = wx - n.x;
                    const dy = wy - n.y;
                    if (dx * dx + dy * dy <= (box.r + 7) * (box.r + 7)) {
                        return n;
                    }
                }
            }
            return null;
        }

        _neighborsOf(nodeKey) {
            const set = new Set();
            if (!nodeKey) return set;
            set.add(nodeKey);
            (this.edgesByNode.get(nodeKey) || []).forEach((e) => {
                set.add(e.source_key);
                set.add(e.target_key);
            });
            return set;
        }

        // ---------------------------------------------------------------------
        // Canvas Drawing (Atmospheric Obsidian Graph Optics)
        // ---------------------------------------------------------------------
        _startLoop() {
            this._frameCount = 0;
            const tick = (ts) => {
                if (!this.mounted) return;
                // Full speed while something moves, a calm rate while work is running, nearly still otherwise.
                const t0 = performance.now();
                const spinning = this._spinning3();
                const busy = spinning || (this.mode3d && this.cam3.goal) || this.simEnergy > 0.004 || this.cam.lerping || this.draggingNode || this.isPanning
                    || t0 - (this._lastInput || 0) < 400 || t0 - (this._lastChange || 0) < 400;
                const gap = busy ? 0 : (this._running ? 40 : (this._visibleNodes().length > BIG || REDUCED_MOTION ? 500 : 80));
                if (gap && ts - (this.lastFrameTs || 0) < gap) {
                    this.animFrame = requestAnimationFrame(tick);
                    return;
                }
                const prevTs = this.lastFrameTs || ts;
                const dt = Math.min(0.05, Math.max(0.001, (ts - prevTs) / 1000));
                this.lastFrameTs = ts;

                // Pause rendering when dock is hidden/closed to save CPU
                if (!this.canvas || this.canvas.offsetParent === null) {
                    this.animFrame = requestAnimationFrame(tick);
                    return;
                }

                if (this.cam.lerping) {
                    const k = 1 - Math.exp(-11 * dt);
                    this.cam.x += (this.cam.targetX - this.cam.x) * k;
                    this.cam.y += (this.cam.targetY - this.cam.y) * k;
                    this.cam.zoom += (this.cam.targetZoom - this.cam.zoom) * k;
                    if (
                        Math.abs(this.cam.targetX - this.cam.x) < 0.4 &&
                        Math.abs(this.cam.targetY - this.cam.y) < 0.4 &&
                        Math.abs(this.cam.targetZoom - this.cam.zoom) < 0.002
                    ) {
                        this.cam.x = this.cam.targetX;
                        this.cam.y = this.cam.targetY;
                        this.cam.zoom = this.cam.targetZoom;
                        this.cam.lerping = false;
                    }
                }
                if (this.mode3d) this._step3(dt, spinning);
                this._stepForceSimulation();
                this._draw(ts);
                this._frameCount += 1;
                if (!this.mode3d && (this._frameCount % 4 === 0 || this.simEnergy > 0.01 || this.cam.lerping)) {
                    if (this._frameCount % (this.nodes.length > BIG ? 12 : 3) === 0 || (!this.simEnergy && !this.cam.lerping && this.nodes.length <= BIG)) {
                        this._drawMinimap();
                    }
                }
                this.animFrame = requestAnimationFrame(tick);
            };
            this.animFrame = requestAnimationFrame(tick);
        }

        _draw(ts) {
            if (!this.ctx || !this.width || !this.height) return;
            if (this.mode3d) { this._draw3D(ts); return; }
            const ctx = this.ctx;
            ctx.save();
            ctx.setTransform(this.dpr, 0, 0, this.dpr, 0, 0);

            // Calm Apple HIG dark canvas backdrop
            const bgGrad = ctx.createRadialGradient(
                this.width * 0.5, this.height * 0.45, 40,
                this.width * 0.5, this.height * 0.5, Math.max(this.width, this.height) * 0.85
            );
            bgGrad.addColorStop(0, '#18181A');
            bgGrad.addColorStop(1, '#121214');
            ctx.fillStyle = bgGrad;
            ctx.fillRect(0, 0, this.width, this.height);

            // Subtle dot grid
            const majorStep = Math.max(40, 56 * this.cam.zoom);
            const mOffX = ((this.cam.x % majorStep) + majorStep) % majorStep;
            const mOffY = ((this.cam.y % majorStep) + majorStep) % majorStep;
            ctx.fillStyle = 'rgba(255, 255, 255, 0.08)';
            for (let gx = mOffX; gx < this.width; gx += majorStep) {
                for (let gy = mOffY; gy < this.height; gy += majorStep) {
                    ctx.fillRect(gx - 0.75, gy - 0.75, 1.5, 1.5);
                }
            }

            const vis = this._visibleNodes();
            const visMap = new Map();
            vis.forEach((n) => visMap.set(n.node_key, n));

            const focusKey = this.hoveredKey || this.selectedKey;
            const focusSet = focusKey ? this._neighborsOf(focusKey) : null;
            let searchMatches = new Set();
            if (this.searchQuery) {
                if (!this._matchCache || this._matchCache.query !== this.searchQuery) {
                    vis.forEach((n) => {
                        if (nodeSearchBlob(n).indexOf(this.searchQuery) >= 0) searchMatches.add(n.node_key);
                    });
                    this._matchCache = { query: this.searchQuery, keys: searchMatches };
                }
                searchMatches = this._matchCache.keys;
            }
            this._packets = 0;

            // Viewport frustum in world coordinates (for fast culling when many nodes exist)
            const cullPad = 240 / Math.max(0.25, this.cam.zoom);
            const vMinX = -this.cam.x / this.cam.zoom - cullPad;
            const vMaxX = (this.width - this.cam.x) / this.cam.zoom + cullPad;
            const vMinY = -this.cam.y / this.cam.zoom - cullPad;
            const vMaxY = (this.height - this.cam.y) / this.cam.zoom + cullPad;
            const isLargeGraph = vis.length > 42;
            const denseEdges = this.edges.length > 42;
            // Zoomed out of a large graph nobody can read glyphs or arrows: draw dots and plain lines in batches.
            const far = vis.length > BIG && this.cam.zoom < 0.5 && this.layout !== 'flow';

            ctx.save();
            ctx.translate(this.cam.x, this.cam.y);
            ctx.scale(this.cam.zoom, this.cam.zoom);

            // 1. Edges (culled to viewport, dimmed first, then highlighted on top)
            const normalEdges = [];
            const hotEdges = [];
            this.edges.forEach((e) => {
                const s = visMap.get(e.source_key);
                const t = visMap.get(e.target_key);
                if (!s || !t) return;
                if (
                    Math.max(s.x, t.x) < vMinX || Math.min(s.x, t.x) > vMaxX ||
                    Math.max(s.y, t.y) < vMinY || Math.min(s.y, t.y) > vMaxY
                ) {
                    return;
                }
                const isHot = !!focusSet && (e.source_key === focusKey || e.target_key === focusKey);
                const isActive = s.status === 'running' || t.status === 'running' || t.status === 'pending';
                if (isHot || isActive) hotEdges.push({ e: e, s: s, t: t, isHot: isHot });
                else normalEdges.push({ e: e, s: s, t: t, isHot: false });
            });
            if (far) this._drawFarEdges(ctx, normalEdges, !!focusSet || !!this.searchQuery);
            else normalEdges.forEach((item) => {
                const dimmed = !!focusSet || (this.searchQuery && !searchMatches.has(item.e.source_key) && !searchMatches.has(item.e.target_key));
                this._drawEdge(ctx, item.s, item.t, item.e, { highlighted: false, dimmed: dimmed, ts: ts, fast: denseEdges });
            });
            hotEdges.forEach((item) => {
                const dimmed = this.searchQuery && !searchMatches.has(item.e.source_key) && !searchMatches.has(item.e.target_key);
                this._drawEdge(ctx, item.s, item.t, item.e, { highlighted: item.isHot, dimmed: dimmed, ts: ts, fast: false });
            });

            // Link-mode preview wire
            if (this.linkMode && this.linkSourceKey && visMap.has(this.linkSourceKey)) {
                const src = visMap.get(this.linkSourceKey);
                ctx.save();
                ctx.strokeStyle = '#f472b6';
                ctx.lineWidth = 2;
                ctx.setLineDash([5, 4]);
                ctx.beginPath();
                ctx.moveTo(src.x, src.y);
                ctx.lineTo(this.pointerWorld.x, this.pointerWorld.y);
                ctx.stroke();
                ctx.restore();
            }

            // 2. Nodes (viewport-culled; dimmed first, focus/selected on top so labels never sit behind another node)
            const sortedVis = vis
                .filter((n) => n.x >= vMinX && n.x <= vMaxX && n.y >= vMinY && n.y <= vMaxY)
                .sort((a, b) => {
                    const rank = (n) => (n.node_key === this.selectedKey ? 3 : (n.node_key === this.hoveredKey ? 2 : (focusSet && focusSet.has(n.node_key) ? 1 : 0)));
                    return rank(a) - rank(b);
                });
            if (far) this._drawFarNodes(ctx, sortedVis, focusSet, searchMatches);
            sortedVis.forEach((n) => {
                if (far && n.kind !== 'session' && n.node_key !== focusKey && n.status !== 'running' && n.status !== 'pending'
                    && !(focusSet && focusSet.size < 40 && focusSet.has(n.node_key))) return;
                const isSelected = n.node_key === this.selectedKey;
                const isHovered = n.node_key === this.hoveredKey;
                const isNear = !!focusSet && focusSet.has(n.node_key) && !isSelected && !isHovered;
                const isMatch = this.searchQuery ? searchMatches.has(n.node_key) : false;
                const dimmed = (focusSet && !focusSet.has(n.node_key)) || (this.searchQuery && !isMatch);
                this._drawNode(ctx, n, { isSelected: isSelected, isHovered: isHovered, isNear: isNear, isMatch: isMatch, dimmed: dimmed, ts: ts, isLargeGraph: isLargeGraph });
            });

            ctx.restore();
            ctx.restore();
        }

        _drawFarEdges(ctx, items, dimmed) {
            ctx.save();
            ctx.globalAlpha = dimmed ? 0.1 : 0.3;
            ctx.strokeStyle = '#8fa1b3';
            ctx.lineWidth = 0.8 / this.cam.zoom;
            ctx.beginPath();
            items.forEach((item) => { ctx.moveTo(item.s.x, item.s.y); ctx.lineTo(item.t.x, item.t.y); });
            ctx.stroke();
            ctx.restore();
        }

        _drawFarNodes(ctx, vis, focusSet, matches) {
            const groups = new Map();
            vis.forEach((n) => {
                const dim = (focusSet && !focusSet.has(n.node_key)) || (this.searchQuery && !matches.has(n.node_key));
                const key = (dim ? '0' : '1') + nodeColor(n);
                if (!groups.has(key)) groups.set(key, []);
                groups.get(key).push(n);
            });
            const least = 2.2 / this.cam.zoom;
            ctx.save();
            groups.forEach((list, key) => {
                ctx.globalAlpha = key[0] === '1' ? 0.95 : 0.16;
                ctx.fillStyle = key.slice(1);
                ctx.beginPath();
                list.forEach((n) => {
                    const r = Math.max(least, this._nodeBox(n).r * 0.75);
                    ctx.moveTo(n.x + r, n.y);
                    ctx.arc(n.x, n.y, r, 0, Math.PI * 2);
                });
                ctx.fill();
            });
            ctx.restore();
        }

        _drawEdge(ctx, s, t, edge, opts) {
            const isFlow = this.layout === 'flow';
            const isActive = s.status === 'running' || t.status === 'running' || t.status === 'pending';
            const isCustom = edge.relation === 'custom_link';
            const sBox = this._nodeBox(s);
            const tBox = this._nodeBox(t);

            let sx = s.x, sy = s.y, tx = t.x, ty = t.y;
            let cx1, cy1, cx2, cy2;

            if (isFlow) {
                sx = s.x + sBox.w / 2;
                tx = t.x - tBox.w / 2;
                const dx = Math.max(36, Math.abs(tx - sx) * 0.45);
                cx1 = sx + dx;
                cy1 = sy;
                cx2 = tx - dx;
                cy2 = ty;
            } else {
                const dx = tx - sx;
                const dy = ty - sy;
                const dist = Math.sqrt(dx * dx + dy * dy) || 1;
                sx = s.x + (dx / dist) * (sBox.r + 2);
                sy = s.y + (dy / dist) * (sBox.r + 2);
                tx = t.x - (dx / dist) * (tBox.r + 5);
                ty = t.y - (dy / dist) * (tBox.r + 5);
                const mx = (sx + tx) / 2;
                const my = (sy + ty) / 2;
                const perp = Math.min(18, dist * 0.065);
                cx1 = mx - (dy / dist) * perp;
                cy1 = my + (dx / dist) * perp;
                cx2 = cx1;
                cy2 = cy1;
            }

            ctx.save();
            const isFeedback = edge.relation === 'fed_into' || edge.relation === 'next_turn';
            ctx.globalAlpha = opts.dimmed ? 0.12 : (opts.highlighted ? 0.98 : (isActive ? 0.94 : (isFeedback ? 0.36 : 0.52)));

            if (isCustom) {
                ctx.strokeStyle = '#f08fc0';
            } else if (isActive) {
                ctx.strokeStyle = '#22d3ee';
            } else if (edge.relation === 'fed_job') {
                ctx.strokeStyle = '#34d399';
            } else if (opts.highlighted) {
                const grad = ctx.createLinearGradient(sx, sy, tx, ty);
                grad.addColorStop(0, nodeColor(s));
                grad.addColorStop(1, nodeColor(t));
                ctx.strokeStyle = grad;
            } else if (opts.fast) {
                // Skip per-edge gradient allocations on large graphs for smooth 60fps
                ctx.strokeStyle = nodeColor(t) + 'cc';
            } else {
                const grad = ctx.createLinearGradient(sx, sy, tx, ty);
                grad.addColorStop(0, nodeColor(s) + 'cc');
                grad.addColorStop(1, nodeColor(t) + 'ee');
                ctx.strokeStyle = grad;
            }

            ctx.lineWidth = opts.highlighted ? 2.2 : (isActive ? 2.0 : (isFeedback ? 1.15 : 1.35));
            if (isCustom || isFeedback || edge.relation === 'attached_context') ctx.setLineDash([5, 4]);

            ctx.beginPath();
            ctx.moveTo(sx, sy);
            ctx.bezierCurveTo(cx1, cy1, cx2, cy2, tx, ty);
            ctx.stroke();
            ctx.setLineDash([]);

            // Crisp directional arrowhead
            if (opts.highlighted || isActive || isFlow || this.cam.zoom >= 0.6) {
                const angle = Math.atan2(ty - cy2, tx - cx2);
                const headLen = opts.highlighted ? 7.5 : 5.5;
                ctx.fillStyle = isCustom ? '#f08fc0' : (isActive ? '#22d3ee' : (edge.relation === 'fed_job' ? '#34d399' : nodeColor(t)));
                ctx.beginPath();
                ctx.moveTo(tx, ty);
                ctx.lineTo(tx - headLen * Math.cos(angle - Math.PI / 6.5), ty - headLen * Math.sin(angle - Math.PI / 6.5));
                ctx.lineTo(tx - headLen * Math.cos(angle + Math.PI / 6.5), ty - headLen * Math.sin(angle + Math.PI / 6.5));
                ctx.closePath();
                ctx.fill();
            }

            // Animated square Phonos data-packet traveling along active edges
            if (isActive && !opts.dimmed && !REDUCED_MOTION && this._packets < MAX_PACKETS) {
                this._packets += 1;
                const p = ((opts.ts || 0) * PACKET_RATE) % 1;
                const inv = 1 - p;
                const px = inv * inv * inv * sx + 3 * inv * inv * p * cx1 + 3 * inv * p * p * cx2 + p * p * p * tx;
                const py = inv * inv * inv * sy + 3 * inv * inv * p * cy1 + 3 * inv * p * p * cy2 + p * p * p * ty;
                ctx.fillStyle = '#22d3ee';
                ctx.fillRect(px - 2, py - 2, 4, 4);
            }

            // Crisp IBM Plex Mono uppercase edge label on hover/selection or close zoom
            if ((opts.highlighted || (!opts.dimmed && this.cam.zoom >= 1.25 && !isFeedback)) && edge.label && !opts.dimmed) {
                const lx = 0.125 * sx + 0.375 * cx1 + 0.375 * cx2 + 0.125 * tx;
                const ly = 0.125 * sy + 0.375 * cy1 + 0.375 * cy2 + 0.125 * ty;
                ctx.font = '500 8.5px "IBM Plex Mono", ui-monospace, monospace';
                const text = truncateText(ctx, String(edge.label).toUpperCase(), 92);
                ctx.textAlign = 'center';
                ctx.textBaseline = 'middle';
                ctx.lineWidth = 3.4;
                ctx.strokeStyle = 'rgba(29, 40, 50, 0.96)';
                ctx.strokeText(text, lx, ly);
                ctx.fillStyle = opts.highlighted ? '#F5F8FA' : '#C7D0DB';
                ctx.fillText(text, lx, ly);
            }
            ctx.restore();
        }

        _drawNode(ctx, node, opts) {
            const color = nodeColor(node);
            const sColor = statusColor(node.status);
            const box = this._nodeBox(node);
            const isRunning = node.status === 'running' || node.status === 'pending';
            const pulse = isRunning ? (REDUCED_MOTION ? 0.5 : 0.5 + 0.5 * Math.sin((opts.ts || 0) * PULSE_RATE)) : 0;
            const childCount = (this.foldCounts && this.foldCounts.get(node.node_key)) || 0;
            const isCollapsed = this.collapsedKeys.has(node.node_key);
            const label = displayLabel(node);

            ctx.save();
            // Smooth 240ms ease-out scale-in when new nodes arrive live
            const ageMs = node.bornAt ? ((opts.ts || performance.now()) - node.bornAt) : 999;
            if (ageMs >= 0 && ageMs < 240) {
                const tBirth = ageMs / 240;
                const ease = 1 - Math.pow(1 - tBirth, 3);
                const sc = 0.3 + 0.7 * ease;
                ctx.translate(node.x, node.y);
                ctx.scale(sc, sc);
                ctx.translate(-node.x, -node.y);
                ctx.globalAlpha = (opts.dimmed ? 0.16 : 1) * (0.25 + 0.75 * ease);
            } else {
                ctx.globalAlpha = opts.dimmed ? 0.16 : 1;
            }

            if (box.shape === 'card') {
                const x = node.x - box.w / 2;
                const y = node.y - box.h / 2;

                // Hard Phonos offset shadow on hover / selection / active
                if (opts.isSelected || opts.isHovered || opts.isMatch || isRunning) {
                    ctx.fillStyle = 'rgba(0, 0, 0, 0.5)';
                    ctx.fillRect(x + 3, y + 3, box.w, box.h);
                }

                // Crisp square Phonos slate card (--bg-surface #30404D)
                ctx.fillStyle = opts.isSelected || opts.isHovered ? '#2C2C2E' : '#1C1C1E';
                ctx.fillRect(x, y, box.w, box.h);

                // Left 3px semantic accent bar (like .pa-sub-card / .pa-plan)
                ctx.fillStyle = color;
                ctx.fillRect(x, y, 3, box.h);

                // Hard 1px Phonos border
                ctx.strokeStyle = opts.isSelected ? '#F5F8FA' : (opts.isMatch ? '#f2c14e' : (opts.isHovered ? color : 'rgba(255, 255, 255, 0.24)'));
                ctx.lineWidth = opts.isSelected ? 1.8 : (opts.isHovered || opts.isMatch ? 1.4 : 1);
                ctx.strokeRect(x, y, box.w, box.h);

                // Icon box inside card
                ctx.fillStyle = '#222e38';
                ctx.fillRect(x + 10, y + box.h / 2 - 12, 24, 24);
                ctx.strokeStyle = color + '66';
                ctx.lineWidth = 1;
                ctx.strokeRect(x + 10, y + box.h / 2 - 12, 24, 24);
                drawNodeGlyph(ctx, node.kind, x + 22, y + box.h / 2, node.kind === 'session' ? 12 : 10.5, color, opts.ts);

                // Square status dot (matches .pa-tool-dot)
                const dotSize = isRunning ? 5 + pulse * 0.6 : 5;
                ctx.fillStyle = sColor;
                ctx.fillRect(x + box.w - 11 - dotSize / 2, y + 11 - dotSize / 2, dotSize, dotSize);

                // Main label
                ctx.fillStyle = '#F5F8FA';
                ctx.font = '600 11px Inter, sans-serif';
                ctx.textAlign = 'left';
                ctx.textBaseline = 'middle';
                ctx.fillText(truncateText(ctx, label, box.w - 56), x + 42, y + box.h / 2 - 7);

                // IBM Plex Mono subtitle
                ctx.fillStyle = '#AFBDCC';
                ctx.font = '400 9px "IBM Plex Mono", ui-monospace, monospace';
                ctx.fillText(truncateText(ctx, node.subtitle || node.status, box.w - 52), x + 42, y + box.h / 2 + 8);

                if (isCollapsed && childCount > 0) {
                    const tag = '+' + childCount;
                    ctx.fillStyle = '#22d3ee';
                    ctx.fillRect(x + box.w - 25, y + box.h - 15, 22, 13);
                    ctx.fillStyle = '#052e36';
                    ctx.font = '700 8.5px "IBM Plex Mono", ui-monospace, monospace';
                    ctx.textAlign = 'center';
                    ctx.fillText(tag, x + box.w - 14, y + box.h - 8.5);
                }
            } else {
                // Force / Radial — Phonos blueprint instrument node
                const r = box.r;

                // Animated crisp square pulse bracket when running
                if (isRunning) {
                    const pr = r + 4 + pulse * 1.6;
                    ctx.strokeStyle = 'rgba(34, 211, 238, ' + (0.32 + pulse * 0.2) + ')';
                    ctx.lineWidth = 1.4;
                    ctx.beginPath();
                    ctx.arc(node.x, node.y, pr, 0, Math.PI * 2);
                    ctx.stroke();
                }

                // Hard offset drop-disc for subtle brutalist depth on Phonos slate
                ctx.fillStyle = 'rgba(0, 0, 0, 0.38)';
                ctx.beginPath();
                ctx.arc(node.x + 2, node.y + 2, r, 0, Math.PI * 2);
                ctx.fill();

                // Node body in Phonos surface slate (#30404D) with subtle top-left highlight
                ctx.fillStyle = opts.isSelected || opts.isHovered ? '#2C2C2E' : '#1C1C1E';
                ctx.beginPath();
                ctx.arc(node.x, node.y, r, 0, Math.PI * 2);
                ctx.fill();

                // Subtle semantic wash
                ctx.fillStyle = color + (opts.isSelected || opts.isHovered ? '2b' : '18');
                ctx.beginPath();
                ctx.arc(node.x, node.y, r - 1, 0, Math.PI * 2);
                ctx.fill();

                // Crisp outer ring
                ctx.strokeStyle = opts.isSelected ? '#F5F8FA' : (opts.isMatch ? '#f2c14e' : color);
                ctx.lineWidth = opts.isSelected ? 2.4 : (opts.isHovered ? 2.1 : (node.kind === 'session' || node.kind === 'subagent' || node.kind === 'database' ? 1.9 : 1.45));
                ctx.beginPath();
                ctx.arc(node.x, node.y, r, 0, Math.PI * 2);
                ctx.stroke();

                // Phonos L-bracket corner reticle around hub nodes (session, subagent, database) & selected/hovered nodes
                if (node.kind === 'session' || node.kind === 'subagent' || node.kind === 'database' || opts.isSelected || opts.isHovered) {
                    const br = r + (node.kind === 'session' ? 6.5 : 4.5);
                    const tick = node.kind === 'session' ? 6.5 : 4.5;
                    ctx.strokeStyle = opts.isSelected ? '#F5F8FA' : (color + (opts.isHovered || node.kind === 'session' ? 'cc' : '77'));
                    ctx.lineWidth = node.kind === 'session' || opts.isSelected ? 1.4 : 1.1;
                    ctx.beginPath();
                    // Top-left
                    ctx.moveTo(node.x - br, node.y - br + tick); ctx.lineTo(node.x - br, node.y - br); ctx.lineTo(node.x - br + tick, node.y - br);
                    // Top-right
                    ctx.moveTo(node.x + br - tick, node.y - br); ctx.lineTo(node.x + br, node.y - br); ctx.lineTo(node.x + br, node.y - br + tick);
                    // Bottom-left
                    ctx.moveTo(node.x - br, node.y + br - tick); ctx.lineTo(node.x - br, node.y + br); ctx.lineTo(node.x - br + tick, node.y + br);
                    // Bottom-right
                    ctx.moveTo(node.x + br - tick, node.y + br); ctx.lineTo(node.x + br, node.y + br); ctx.lineTo(node.x + br, node.y + br - tick);
                    ctx.stroke();
                }

                // Crisp vector icon inside node (3D rainbow protein wiggle in the center session hub!)
                drawNodeGlyph(ctx, node.kind, node.x, node.y, node.kind === 'session' ? r : r * 1.12, opts.isSelected ? '#F5F8FA' : color, opts.ts);

                // Square status pip (matches Phonos square indicators)
                if (isRunning || node.status === 'error' || node.status === 'denied' || node.kind === 'subagent') {
                    const sx = node.x + r * 0.72;
                    const sy = node.y - r * 0.72;
                    ctx.fillStyle = '#1d2832';
                    ctx.fillRect(sx - 4.2, sy - 4.2, 8.4, 8.4);
                    ctx.fillStyle = sColor;
                    ctx.fillRect(sx - 2.8, sy - 2.8, 5.6, 5.6);
                }

                // User annotation square pip (top-left)
                if (node.data && node.data.user_note) {
                    const nx = node.x - r * 0.72;
                    const ny = node.y - r * 0.72;
                    ctx.fillStyle = '#1d2832';
                    ctx.fillRect(nx - 3.8, ny - 3.8, 7.6, 7.6);
                    ctx.fillStyle = '#f08fc0';
                    ctx.fillRect(nx - 2.6, ny - 2.6, 5.2, 5.2);
                }

                // Square collapsed count badge
                if (isCollapsed && childCount > 0) {
                    ctx.fillStyle = '#22d3ee';
                    ctx.fillRect(node.x + r - 5, node.y + r - 8, 20, 12);
                    ctx.fillStyle = '#052e36';
                    ctx.font = '700 8px "IBM Plex Mono", ui-monospace, monospace';
                    ctx.textAlign = 'center';
                    ctx.textBaseline = 'middle';
                    ctx.fillText('+' + childCount, node.x + r + 5, node.y + r - 2);
                }

                // Crisp Phonos typography with clean slate halo (smart decluttering for large graphs)
                const isSubTool = !!(node.data && node.data.from_subagent);
                const isPriority = node.kind === 'session' || node.kind === 'subagent' || node.kind === 'database' || ((node.kind === 'input' || node.kind === 'artifact') && !opts.isLargeGraph);
                const labelZoomCutoff = isSubTool ? (opts.isLargeGraph ? 1.18 : 0.92) : (opts.isLargeGraph ? 0.85 : 0.58);
                const showLabel = opts.isSelected || opts.isHovered || opts.isNear || opts.isMatch || isPriority || this.cam.zoom >= labelZoomCutoff;
                if (showLabel) {
                    const fontSize = (opts.isSelected || opts.isHovered) ? 11.5 : (isPriority ? 10.8 : 9.8);
                    ctx.font = ((opts.isSelected || opts.isHovered || isPriority) ? '600 ' : '500 ') + fontSize + 'px Inter, sans-serif';
                    const lbl = truncateText(ctx, label, opts.isSelected || opts.isHovered ? 184 : 128);
                    const ly = node.y + r + (node.kind === 'session' ? 16 : 13);
                    ctx.textAlign = 'center';
                    ctx.textBaseline = 'middle';
                    ctx.lineWidth = 3.8;
                    ctx.strokeStyle = 'rgba(29, 40, 50, 0.94)';
                    ctx.lineJoin = 'round';
                    ctx.strokeText(lbl, node.x, ly);
                    ctx.fillStyle = opts.isSelected || opts.isHovered ? '#F5F8FA' : (isPriority ? '#e6eef5' : '#c7d0db');
                    ctx.fillText(lbl, node.x, ly);

                    if (node.subtitle && (opts.isSelected || opts.isHovered || this.cam.zoom >= 1.3)) {
                        ctx.font = '400 8.5px "IBM Plex Mono", ui-monospace, monospace';
                        const sub = truncateText(ctx, node.subtitle, 152);
                        ctx.lineWidth = 3.2;
                        ctx.strokeText(sub, node.x, ly + 12.5);
                        ctx.fillStyle = '#AFBDCC';
                        ctx.fillText(sub, node.x, ly + 12.5);
                    }
                }
            }
            ctx.restore();
        }

        _drawMinimap() {
            const mctx = this.minimapCtx;
            if (!mctx) return;
            const mw = this.minimapCanvas.width;
            const mh = this.minimapCanvas.height;
            mctx.clearRect(0, 0, mw, mh);
            mctx.fillStyle = '#141416';
            mctx.fillRect(0, 0, mw, mh);

            const vis = this._visibleNodes();
            if (!vis.length) return;
            let minX = Infinity, maxX = -Infinity, minY = Infinity, maxY = -Infinity;
            vis.forEach((n) => {
                minX = Math.min(minX, n.x - 60);
                maxX = Math.max(maxX, n.x + 60);
                minY = Math.min(minY, n.y - 60);
                maxY = Math.max(maxY, n.y + 60);
            });
            const spanW = Math.max(200, maxX - minX);
            const spanH = Math.max(200, maxY - minY);
            const scale = Math.min((mw - 14) / spanW, (mh - 14) / spanH);
            const ox = (mw - spanW * scale) / 2 - minX * scale;
            const oy = (mh - spanH * scale) / 2 - minY * scale;
            this._minimapTransform = { scale: scale, ox: ox, oy: oy };

            const visMap = new Map();
            vis.forEach((n) => visMap.set(n.node_key, n));
            mctx.strokeStyle = 'rgba(148, 163, 184, 0.22)';
            mctx.lineWidth = 0.7;
            if (this.edges.length <= 1500) this.edges.forEach((e) => {
                const s = visMap.get(e.source_key);
                const t = visMap.get(e.target_key);
                if (!s || !t) return;
                mctx.beginPath();
                mctx.moveTo(s.x * scale + ox, s.y * scale + oy);
                mctx.lineTo(t.x * scale + ox, t.y * scale + oy);
                mctx.stroke();
            });

            vis.forEach((n) => {
                mctx.fillStyle = n.node_key === this.selectedKey ? '#ffffff' : nodeColor(n);
                mctx.beginPath();
                mctx.arc(n.x * scale + ox, n.y * scale + oy, n.kind === 'session' || n.kind === 'database' || n.kind === 'subagent' ? 2.6 : 1.8, 0, Math.PI * 2);
                mctx.fill();
            });

            const tl = this._screenToWorld(0, 0);
            const br = this._screenToWorld(this.width, this.height);
            const vx = tl.x * scale + ox;
            const vy = tl.y * scale + oy;
            const vw = (br.x - tl.x) * scale;
            const vh = (br.y - tl.y) * scale;
            mctx.strokeStyle = 'rgba(34, 211, 238, 0.75)';
            mctx.lineWidth = 1;
            mctx.strokeRect(vx, vy, vw, vh);
        }

        // ---------------------------------------------------------------------
        // Mouse, Wheel, Drag, Hover, Minimap Events
        // ---------------------------------------------------------------------
        _bindEvents() {
            const canvas = this.canvas;
            const awake = () => { this._lastInput = performance.now(); };
            ['pointerdown', 'pointermove', 'wheel', 'keydown', 'input', 'change', 'click'].forEach((name) => {
                this.root.addEventListener(name, awake, { passive: true });
            });
            canvas.addEventListener('mousedown', (e) => {
                if (e.button !== 0) return;
                const rect = canvas.getBoundingClientRect();
                const sx = e.clientX - rect.left;
                const sy = e.clientY - rect.top;
                const world = this._screenToWorld(sx, sy);
                this.pointerWorld = world;
                this.cam.lerping = false;

                const hit = this.mode3d ? this._hitTest3(sx, sy) : this._hitTest(world.x, world.y);
                if (this.linkMode) {
                    if (hit) this._handleLinkClick(hit);
                    return;
                }
                if (hit) {
                    this.draggingNode = hit;
                    this.dragMoved = false;
                    this.dragOffset = { x: world.x - hit.x, y: world.y - hit.y };
                    this.dragStart = { x: sx, y: sy };
                    canvas.style.cursor = 'grabbing';
                } else {
                    this.isPanning = true;
                    this.dragMoved = false;
                    this.panStart = { x: sx - this.cam.x, y: sy - this.cam.y };
                    this.orbit = { sx: sx, sy: sy, lx: sx, ly: sy, yaw: this.cam3.yaw, pitch: this.cam3.pitch, shift: !!e.shiftKey };
                    canvas.style.cursor = 'grabbing';
                }
            });

            window.addEventListener('mousemove', (e) => {
                if (!this.mounted) return;
                const rect = canvas.getBoundingClientRect();
                const sx = e.clientX - rect.left;
                const sy = e.clientY - rect.top;
                const inside = sx >= 0 && sy >= 0 && sx <= rect.width && sy <= rect.height;
                const world = this._screenToWorld(sx, sy);
                this.pointerWorld = world;
                this.pointerScreen = { x: sx, y: sy };

                if (this.draggingNode && this.mode3d) {
                    this._drag3(sx, sy);
                    this._hideTooltip();
                    return;
                }
                if (this.isPanning && this.mode3d) {
                    this._orbit3(sx, sy);
                    this._hideTooltip();
                    return;
                }
                if (this.draggingNode) {
                    const nx = world.x - this.dragOffset.x;
                    const ny = world.y - this.dragOffset.y;
                    if (Math.hypot(nx - this.draggingNode.x, ny - this.draggingNode.y) > 2) {
                        this.dragMoved = true;
                    }
                    this.draggingNode.x = nx;
                    this.draggingNode.y = ny;
                    this.draggingNode.pinned = true;
                    if (this.layout === 'force') this.simEnergy = Math.max(this.simEnergy, 0.35);
                    this._hideTooltip();
                    return;
                }
                if (this.isPanning) {
                    this.dragMoved = true;
                    this.cam.x = sx - this.panStart.x;
                    this.cam.y = sy - this.panStart.y;
                    this._hideTooltip();
                    return;
                }
                if (!inside) {
                    if (this.hoveredKey) {
                        this.hoveredKey = null;
                        this._hideTooltip();
                    }
                    return;
                }
                const hit = this.mode3d ? this._hitTest3(sx, sy) : this._hitTest(world.x, world.y);
                this.hoveredKey = hit ? hit.node_key : null;
                canvas.style.cursor = this.linkMode ? 'crosshair' : (hit ? 'pointer' : 'grab');
                if (hit) this._showTooltip(hit, sx, sy);
                else this._hideTooltip();
            });

            window.addEventListener('mouseup', () => {
                if (!this.mounted) return;
                if (this.draggingNode) {
                    const node = this.draggingNode;
                    this.draggingNode = null;
                    canvas.style.cursor = 'pointer';
                    if (this.dragMoved) {
                        // A node moved in 3D stays where it is for this view only: its saved 2D position is untouched.
                        if (!this.mode3d) this._persistNodePatch(node.node_key, { pinned_pos: { x: Math.round(node.x), y: Math.round(node.y) } });
                    } else {
                        this.selectNode(node.node_key);
                    }
                } else if (this.isPanning) {
                    this.isPanning = false;
                    canvas.style.cursor = 'grab';
                    if (!this.dragMoved && this.selectedKey) {
                        this.selectNode(null);
                    }
                }
                this.minimapDragging = false;
            });

            canvas.addEventListener('dblclick', (e) => {
                const rect = canvas.getBoundingClientRect();
                const world = this._screenToWorld(e.clientX - rect.left, e.clientY - rect.top);
                const hit = this.mode3d ? this._hitTest3(e.clientX - rect.left, e.clientY - rect.top) : this._hitTest(world.x, world.y);
                if (hit) {
                    this.selectNode(hit.node_key);
                    this.focusNode(hit.node_key, 1.2);
                } else {
                    this.fitToView(true);
                }
            });

            canvas.addEventListener('wheel', (e) => {
                e.preventDefault();
                const rect = canvas.getBoundingClientRect();
                const sx = e.clientX - rect.left;
                const sy = e.clientY - rect.top;
                const factor = e.deltaY < 0 ? 1.12 : 0.89;
                this._zoomAt(sx, sy, factor);
            }, { passive: false });

            const panFromMinimap = (e) => {
                const tr = this._minimapTransform;
                if (!tr) return;
                const rect = this.minimapCanvas.getBoundingClientRect();
                const mx = (e.clientX - rect.left) * (this.minimapCanvas.width / rect.width);
                const my = (e.clientY - rect.top) * (this.minimapCanvas.height / rect.height);
                const wx = (mx - tr.ox) / tr.scale;
                const wy = (my - tr.oy) / tr.scale;
                this.cam.lerping = false;
                this.cam.x = this.width / 2 - wx * this.cam.zoom;
                this.cam.y = this.height / 2 - wy * this.cam.zoom;
            };
            this.minimapCanvas.addEventListener('mousedown', (e) => {
                this.minimapDragging = true;
                panFromMinimap(e);
            });
            window.addEventListener('mousemove', (e) => {
                if (this.minimapDragging) panFromMinimap(e);
            });

            if (window.ResizeObserver) {
                this._ro = new ResizeObserver(() => this.resize());
                this._ro.observe(this.canvasWrap);
            }
            window.addEventListener('resize', () => { if (this.mounted) this.resize(); });
        }

        // ---------------------------------------------------------------------
        // 3D view. The same nodes and edges through an orbiting perspective camera: drag to rotate, scroll to zoom,
        // shift-drag to pan, drag a node to move it, click to inspect. Layouts keep working (Force relaxes in three
        // dimensions, Radial stacks its rings into a cone, Flow spreads its cards in depth). Nodes are drawn by the
        // ordinary _drawNode, scaled by their distance, so every glyph, pulse, badge and label stays the same.
        // ---------------------------------------------------------------------
        _spinning3() {
            return this.mode3d && this.spin3d && !REDUCED_MOTION && !this.draggingNode && !this.isPanning
                && !this.hoveredKey && !this.selectedKey && !this.linkMode;
        }

        // Every node gets a z (a node that arrives later starts beside its parent). reassign: spread them anew.
        _ensureZ(reassign) {
            let spread = 0;
            let depths = null;
            const unit = (text) => {
                let hash = 2166136261;
                for (let i = 0; i < text.length; i += 1) { hash ^= text.charCodeAt(i); hash = Math.imul(hash, 16777619); }
                return ((hash >>> 0) % 100000) / 100000;
            };
            this.nodes.forEach((n) => {
                if (!reassign && Number.isFinite(n.z)) {
                    if (!Number.isFinite(n.vz)) n.vz = 0;
                    return;
                }
                if (!spread) {
                    let reach = 0;
                    this.nodes.forEach((m) => { reach = Math.max(reach, Math.abs(m.x || 0), Math.abs(m.y || 0)); });
                    spread = Math.max(70, Math.min(420, reach * 0.55));
                    if (reassign && this.layout === 'radial') depths = this._computeNodeDepths();
                }
                const distScale = (this.distancePercent || 100) / 100;
                let z;
                if (n.kind === 'session') z = 0;
                else if (this.layout === 'flow') z = (unit(n.node_key + '#f') - 0.5) * 110;
                else if (depths) z = -(depths.get(n.node_key) || 0) * 46 * distScale + (unit(n.node_key) - 0.5) * 30;
                else {
                    const parent = !reassign && n.parent_key ? this.nodesMap.get(n.parent_key) : null;
                    const near = parent && Number.isFinite(parent.z);
                    z = (near ? parent.z : 0) + (unit(n.node_key + '#z') * 2 - 1) * spread * (near ? 0.35 : 1);
                }
                n.z = z;
                n.vz = 0;
            });
        }

        _project3(vis) {
            const c = this.cam3;
            const cy = Math.cos(c.yaw); const sy = Math.sin(c.yaw);
            const cp = Math.cos(c.pitch); const sp = Math.sin(c.pitch);
            this._rot3 = { cy: cy, sy: sy, cp: cp, sp: sp };
            const viewW = this._visibleCanvasWidth();
            const ox = viewW / 2;
            const oy = this.height / 2;
            const focal = Math.min(viewW, this.height) * 1.15;
            this._focal3 = focal;
            if (!this._p3) this._p3 = new Map();
            vis.forEach((n) => {
                const x = n.x - c.tx; const y = n.y - c.ty; const z = (n.z || 0) - c.tz;
                const x1 = x * cy + z * sy; const z1 = -x * sy + z * cy;
                const y2 = y * cp - z1 * sp; const z2 = y * sp + z1 * cp;
                let p = this._p3.get(n.node_key);
                if (!p) { p = {}; this._p3.set(n.node_key, p); }
                p.d = Math.max(20, c.dist + z2);
                p.k = focal / p.d;
                p.x = ox + x1 * p.k;
                p.y = oy + y2 * p.k;
                p.ke = Math.min(1.8, 700 / p.d);   // drawn size: 1 at a distance of 700 units
            });
        }

        // A screen movement at one depth as a movement of the layout (the inverse of the camera rotation).
        _unrotate3(sx, sy) {
            const r = this._rot3 || { cy: 1, sy: 0, cp: 1, sp: 0 };
            const y = sy * r.cp;
            const z1 = -sy * r.sp;
            return { x: sx * r.cy - z1 * r.sy, y: y, z: sx * r.sy + z1 * r.cy };
        }

        _r3(node) {
            const box = this._nodeBox(node);
            return box.shape === 'card' ? box.h / 2 : box.r;
        }

        _hitTest3(sx, sy) {
            const order = this._order3;
            if (!order) return null;
            for (let i = order.length - 1; i >= 0; i -= 1) {
                const n = order[i];
                const p = this._p3 && this._p3.get(n.node_key);
                if (!p) continue;
                const box = this._nodeBox(n);
                const dx = sx - p.x;
                const dy = sy - p.y;
                if (box.shape === 'card') {
                    if (Math.abs(dx) <= (box.w / 2) * p.ke && Math.abs(dy) <= (box.h / 2) * p.ke) return n;
                } else if (dx * dx + dy * dy <= (box.r * p.ke + 7) * (box.r * p.ke + 7)) {
                    return n;
                }
            }
            return null;
        }

        _fit3(animate) {
            const c = this.cam3;
            const vis = this._visibleNodes();
            if (!vis.length) {
                c.tx = 0; c.ty = 0; c.tz = 0; c.dist = c.fitDist = 700; c.goal = null;
                return;
            }
            this._ensureZ(false);
            let cx = 0; let cy = 0; let cz = 0;
            vis.forEach((n) => { cx += n.x; cy += n.y; cz += n.z || 0; });
            cx /= vis.length; cy /= vis.length; cz /= vis.length;
            let r = 60;
            vis.forEach((n) => {
                const dx = n.x - cx; const dy = n.y - cy; const dz = (n.z || 0) - cz;
                r = Math.max(r, Math.sqrt(dx * dx + dy * dy + dz * dz) + this._r3(n) + 16);
            });
            c.fitDist = r * 2.5;
            c.minDist = Math.max(40, r * 0.25);
            c.maxDist = r * 14;
            if (animate) {
                c.goal = { x: cx, y: cy, z: cz, dist: c.fitDist };
            } else {
                c.tx = cx; c.ty = cy; c.tz = cz; c.dist = c.fitDist; c.goal = null;
            }
        }

        _focus3(node) {
            const c = this.cam3;
            c.auto = false;
            c.goal = { x: node.x, y: node.y, z: node.z || 0, dist: Math.max(c.minDist, Math.min(c.dist, c.fitDist * 0.5)) };
            this._lastChange = performance.now();
        }

        _zoom3(factor) {
            const c = this.cam3;
            c.auto = false;
            c.goal = null;
            c.dist = Math.max(c.minDist, Math.min(c.maxDist, c.dist / factor));
            this._lastChange = performance.now();
        }

        _step3(dt, spinning) {
            const c = this.cam3;
            if (spinning) c.yaw += dt * 0.22;
            // While the layout is still settling, keep the whole graph in view (until the user takes the camera).
            if (c.auto && this.simEnergy > 0.02 && this._frameCount % 10 === 0) this._fit3(true);
            if (c.goal) {
                const k = 1 - Math.exp(-9 * dt);
                c.tx += (c.goal.x - c.tx) * k;
                c.ty += (c.goal.y - c.ty) * k;
                c.tz += (c.goal.z - c.tz) * k;
                c.dist += (c.goal.dist - c.dist) * k;
                if (Math.abs(c.goal.dist - c.dist) < 0.6 && Math.abs(c.goal.x - c.tx) + Math.abs(c.goal.y - c.ty) + Math.abs(c.goal.z - c.tz) < 0.6) {
                    c.goal = null;
                }
            }
        }

        _drag3(sx, sy) {
            const n = this.draggingNode;
            const p = this._p3 && this._p3.get(n.node_key);
            if (!p) return;
            if (!this.dragMoved) {
                if (Math.hypot(sx - this.dragStart.x, sy - this.dragStart.y) < 3) return;
                this.dragMoved = true;
                this.dragLast = { x: this.dragStart.x, y: this.dragStart.y };
            }
            const move = this._unrotate3((sx - this.dragLast.x) / p.k, (sy - this.dragLast.y) / p.k);
            this.dragLast = { x: sx, y: sy };
            n.x += move.x; n.y += move.y; n.z = (n.z || 0) + move.z;
            n.pinned = true;
            n.pin3 = true;
            if (this.layout === 'force') this.simEnergy = Math.max(this.simEnergy, 0.35);
        }

        _orbit3(sx, sy) {
            const o = this.orbit;
            const c = this.cam3;
            if (!this.dragMoved) {
                if (Math.hypot(sx - o.sx, sy - o.sy) < 3) return;
                this.dragMoved = true;
                o.lx = o.sx; o.ly = o.sy;
            }
            c.auto = false;
            c.goal = null;
            if (o.shift) {
                const scale = (this._focal3 || 600) / c.dist;
                const move = this._unrotate3(-(sx - o.lx) / scale, -(sy - o.ly) / scale);
                c.tx += move.x; c.ty += move.y; c.tz += move.z;
                o.lx = sx; o.ly = sy;
            } else {
                c.yaw = o.yaw - (sx - o.sx) * 0.008;
                c.pitch = Math.max(-1.5, Math.min(1.5, o.pitch + (sy - o.sy) * 0.008));
            }
        }

        _draw3D(ts) {
            const ctx = this.ctx;
            ctx.save();
            ctx.setTransform(this.dpr, 0, 0, this.dpr, 0, 0);
            const bgGrad = ctx.createRadialGradient(this.width * 0.5, this.height * 0.45, 40, this.width * 0.5, this.height * 0.5, Math.max(this.width, this.height) * 0.85);
            bgGrad.addColorStop(0, '#18181A');
            bgGrad.addColorStop(1, '#121214');
            ctx.fillStyle = bgGrad;
            ctx.fillRect(0, 0, this.width, this.height);

            const vis = this._visibleNodes();
            this._ensureZ(false);
            this._project3(vis);
            const visMap = new Map();
            vis.forEach((n) => visMap.set(n.node_key, n));
            const order = vis.slice().sort((a, b) => this._p3.get(b.node_key).d - this._p3.get(a.node_key).d);
            this._order3 = order;

            const focusKey = this.hoveredKey || this.selectedKey;
            const focusSet = focusKey ? this._neighborsOf(focusKey) : null;
            let searchMatches = new Set();
            if (this.searchQuery) {
                if (!this._matchCache || this._matchCache.query !== this.searchQuery) {
                    vis.forEach((n) => { if (nodeSearchBlob(n).indexOf(this.searchQuery) >= 0) searchMatches.add(n.node_key); });
                    this._matchCache = { query: this.searchQuery, keys: searchMatches };
                }
                searchMatches = this._matchCache.keys;
            }
            this._packets = 0;

            const c = this.cam3;
            const radius = c.fitDist / 3;
            const nearD = c.dist - radius;
            const spanD = Math.max(1, radius * 2);
            const fade = (d) => Math.max(0.3, Math.min(1, 1.15 - ((d - nearD) / spanD) * 0.75));
            const dense = this.edges.length > 42;
            const big = vis.length > 150;

            // 1. Edges, far ones first; the ones touching the focus or active work on top
            const items = [];
            this.edges.forEach((e) => {
                const s = visMap.get(e.source_key);
                const t = visMap.get(e.target_key);
                if (!s || !t) return;
                const ps = this._p3.get(s.node_key);
                const pt = this._p3.get(t.node_key);
                const isHot = !!focusSet && (e.source_key === focusKey || e.target_key === focusKey);
                const isActive = s.status === 'running' || t.status === 'running' || t.status === 'pending';
                items.push({ e: e, s: s, t: t, ps: ps, pt: pt, d: (ps.d + pt.d) / 2, hot: isHot, active: isActive });
            });
            items.sort((a, b) => ((a.hot || a.active) - (b.hot || b.active)) || (b.d - a.d));
            items.forEach((item) => {
                const dimmed = (!!focusSet && !item.hot) || (this.searchQuery && !searchMatches.has(item.e.source_key) && !searchMatches.has(item.e.target_key));
                this._drawEdge3(ctx, item, { dimmed: !!dimmed, fade: fade(item.d), ts: ts, fast: dense });
            });

            // 2. Nodes, far to near; the hovered and the selected one last so their labels are never covered
            const rank = (n) => (n.node_key === this.selectedKey ? 2 : (n.node_key === this.hoveredKey ? 1 : 0));
            const drawOrder = order.slice().sort((a, b) => rank(a) - rank(b) || 0);
            // Array.sort is stable: equal ranks keep the far-to-near order from above.
            const zoom0 = this.cam.zoom;
            drawOrder.forEach((n) => {
                const p = this._p3.get(n.node_key);
                const box = this._nodeBox(n);
                const reach = (box.shape === 'card' ? box.w / 2 : box.r) * p.ke + 40;
                if (p.x < -reach || p.x > this.width + reach || p.y < -reach || p.y > this.height + reach) return;
                const isSelected = n.node_key === this.selectedKey;
                const isHovered = n.node_key === this.hoveredKey;
                const isNear = !!focusSet && focusSet.has(n.node_key) && !isSelected && !isHovered;
                const isMatch = this.searchQuery ? searchMatches.has(n.node_key) : false;
                const dimmed = (focusSet && !focusSet.has(n.node_key)) || (this.searchQuery && !isMatch);
                const running = n.status === 'running' || n.status === 'pending';
                if (big && p.ke < 0.4 && !isSelected && !isHovered && !isNear && !isMatch && !running && n.kind !== 'session') {
                    ctx.globalAlpha = dimmed ? 0.16 : 0.9 * fade(p.d);
                    ctx.fillStyle = nodeColor(n);
                    ctx.beginPath();
                    ctx.arc(p.x, p.y, Math.max(1.6, (box.shape === 'card' ? box.h / 2 : box.r) * p.ke * 0.8), 0, Math.PI * 2);
                    ctx.fill();
                    ctx.globalAlpha = 1;
                    return;
                }
                let proxy = p.proxy;
                if (!proxy || p.node !== n) { proxy = Object.create(n); p.proxy = proxy; p.node = n; }
                proxy.x = 0;
                proxy.y = 0;
                ctx.save();
                ctx.translate(p.x, p.y);
                ctx.scale(p.ke, p.ke);
                this.cam.zoom = Math.max(0.05, p.ke * 0.9);   // label and detail thresholds follow the distance
                this._drawNode(ctx, proxy, { isSelected: isSelected, isHovered: isHovered, isNear: isNear, isMatch: isMatch, dimmed: dimmed, ts: ts, isLargeGraph: vis.length > 42 });
                ctx.restore();
            });
            this.cam.zoom = zoom0;

            // 3. A small axis gizmo, so the orientation is readable after turning
            const gx = 38; const gy = 74; const gl = 18;
            const r = this._rot3;
            [['x', [1, 0, 0], '#f07171'], ['y', [0, 1, 0], '#34d399'], ['z', [0, 0, 1], '#5cb8f5']].forEach((axis) => {
                const v = axis[1];
                const x1 = v[0] * r.cy + v[2] * r.sy;
                const z1 = -v[0] * r.sy + v[2] * r.cy;
                const y2 = v[1] * r.cp - z1 * r.sp;
                ctx.strokeStyle = axis[2]; ctx.fillStyle = axis[2]; ctx.lineWidth = 1.6; ctx.globalAlpha = 0.85;
                ctx.beginPath(); ctx.moveTo(gx, gy); ctx.lineTo(gx + x1 * gl, gy + y2 * gl); ctx.stroke();
                ctx.font = '9px monospace'; ctx.textAlign = 'center'; ctx.textBaseline = 'middle';
                ctx.fillText(axis[0], gx + x1 * (gl + 7), gy + y2 * (gl + 7));
            });
            ctx.globalAlpha = 1;
            ctx.restore();
        }

        // One edge in screen space between the two projected nodes. Same colours, dashes, arrows, packets and
        // labels as the flat view; the line fades with its distance.
        _drawEdge3(ctx, item, opts) {
            const s = item.s; const t = item.t; const edge = item.e;
            const a = item.ps; const b = item.pt;
            const dx = b.x - a.x; const dy = b.y - a.y;
            const len = Math.sqrt(dx * dx + dy * dy);
            const ra = this._r3(s) * a.ke + 2;
            const rb = this._r3(t) * b.ke + 5;
            if (len <= ra + rb + 1) return;
            const ux = dx / len; const uy = dy / len;
            const sx = a.x + ux * ra; const sy = a.y + uy * ra;
            const tx = b.x - ux * rb; const ty = b.y - uy * rb;
            const bend = Math.min(18, len * 0.065);
            const cx = (sx + tx) / 2 - uy * bend; const cy = (sy + ty) / 2 + ux * bend;
            const isActive = item.active;
            const isCustom = edge.relation === 'custom_link';
            const isFeedback = edge.relation === 'fed_into' || edge.relation === 'next_turn';
            const ke = (a.ke + b.ke) / 2;

            ctx.save();
            ctx.globalAlpha = (opts.dimmed ? 0.12 : (item.hot ? 0.98 : (isActive ? 0.94 : (isFeedback ? 0.36 : 0.52)))) * (item.hot ? 1 : opts.fade);
            if (isCustom) ctx.strokeStyle = '#f08fc0';
            else if (isActive) ctx.strokeStyle = '#22d3ee';
            else if (edge.relation === 'fed_job') ctx.strokeStyle = '#34d399';
            else if (item.hot || !opts.fast) {
                const grad = ctx.createLinearGradient(sx, sy, tx, ty);
                grad.addColorStop(0, nodeColor(s) + (item.hot ? '' : 'cc'));
                grad.addColorStop(1, nodeColor(t) + (item.hot ? '' : 'ee'));
                ctx.strokeStyle = grad;
            } else ctx.strokeStyle = nodeColor(t) + 'cc';
            ctx.lineWidth = Math.max(0.6, (item.hot ? 2.2 : (isActive ? 2.0 : (isFeedback ? 1.15 : 1.35))) * Math.min(1.5, Math.max(0.6, ke)));
            if (isCustom || isFeedback || edge.relation === 'attached_context') ctx.setLineDash([5, 4]);
            ctx.beginPath();
            ctx.moveTo(sx, sy);
            ctx.quadraticCurveTo(cx, cy, tx, ty);
            ctx.stroke();
            ctx.setLineDash([]);

            if (item.hot || isActive || ke >= 0.6) {
                const angle = Math.atan2(ty - cy, tx - cx);
                const head = (item.hot ? 7.5 : 5.5) * Math.min(1.4, Math.max(0.7, ke));
                ctx.fillStyle = isCustom ? '#f08fc0' : (isActive ? '#22d3ee' : (edge.relation === 'fed_job' ? '#34d399' : nodeColor(t)));
                ctx.beginPath();
                ctx.moveTo(tx, ty);
                ctx.lineTo(tx - head * Math.cos(angle - Math.PI / 6.5), ty - head * Math.sin(angle - Math.PI / 6.5));
                ctx.lineTo(tx - head * Math.cos(angle + Math.PI / 6.5), ty - head * Math.sin(angle + Math.PI / 6.5));
                ctx.closePath();
                ctx.fill();
            }
            if (isActive && !opts.dimmed && !REDUCED_MOTION && this._packets < MAX_PACKETS) {
                this._packets += 1;
                const q = ((opts.ts || 0) * PACKET_RATE) % 1;
                const inv = 1 - q;
                ctx.fillStyle = '#22d3ee';
                ctx.fillRect(inv * inv * sx + 2 * inv * q * cx + q * q * tx - 2, inv * inv * sy + 2 * inv * q * cy + q * q * ty - 2, 4, 4);
            }
            if (item.hot && edge.label && !opts.dimmed) {
                ctx.font = '500 8.5px "IBM Plex Mono", ui-monospace, monospace';
                const text = truncateText(ctx, String(edge.label).toUpperCase(), 92);
                const lx = 0.25 * sx + 0.5 * cx + 0.25 * tx;
                const ly = 0.25 * sy + 0.5 * cy + 0.25 * ty;
                ctx.textAlign = 'center';
                ctx.textBaseline = 'middle';
                ctx.lineWidth = 3.4;
                ctx.strokeStyle = 'rgba(29, 40, 50, 0.96)';
                ctx.strokeText(text, lx, ly);
                ctx.fillStyle = '#F5F8FA';
                ctx.fillText(text, lx, ly);
            }
            ctx.restore();
        }

        _zoomAt(sx, sy, factor) {
            if (this.mode3d) { this._zoom3(factor); return; }
            this.cam.lerping = false;
            const prevZoom = this.cam.zoom;
            const nextZoom = Math.max(0.04, Math.min(3.0, prevZoom * factor));
            const wx = (sx - this.cam.x) / prevZoom;
            const wy = (sy - this.cam.y) / prevZoom;
            this.cam.zoom = nextZoom;
            this.cam.x = sx - wx * nextZoom;
            this.cam.y = sy - wy * nextZoom;
        }

        _zoomBy(factor) {
            this._zoomAt(this.width / 2, this.height / 2, factor);
        }

        _showTooltip(node, sx, sy) {
            if (!this.tooltip) return;
            clear(this.tooltip);
            const meta = KIND_META[node.kind] || { label: node.kind };
            this.tooltip.appendChild(h('div', { class: 'pag-tt-head' }, [
                h('span', { class: 'pag-tt-kind', style: { color: nodeColor(node) }, text: meta.label }),
                h('span', { class: 'pag-tt-status', style: { color: statusColor(node.status) }, text: node.status }),
            ]));
            this.tooltip.appendChild(h('div', { class: 'pag-tt-title', text: node.label }));
            if (node.subtitle) this.tooltip.appendChild(h('div', { class: 'pag-tt-sub', text: node.subtitle }));
            if (node.data && node.data.summary) {
                this.tooltip.appendChild(h('div', { class: 'pag-tt-summary', text: String(node.data.summary).slice(0, 140) }));
            }
            this.tooltip.appendChild(h('div', { class: 'pag-tt-hint', text: 'Click to inspect · Drag to pin' }));
            this.tooltip.hidden = false;
            const left = Math.min(this.width - 245, Math.max(10, sx + 16));
            const top = Math.min(this.height - 110, Math.max(10, sy + 16));
            this.tooltip.style.left = left + 'px';
            this.tooltip.style.top = top + 'px';
        }

        _hideTooltip() {
            if (this.tooltip) this.tooltip.hidden = true;
        }

        // ---------------------------------------------------------------------
        // Link Mode & Custom Note Creation
        // ---------------------------------------------------------------------
        _toggleLinkMode(initialSourceKey) {
            if (initialSourceKey) {
                this.linkMode = true;
                this.linkSourceKey = initialSourceKey;
            } else {
                this.linkMode = !this.linkMode;
                this.linkSourceKey = null;
            }
            this.linkBtn.classList.toggle('is-active', this.linkMode);
            this._updateLinkBanner();
        }

        _updateLinkBanner() {
            if (!this.linkBanner) return;
            if (!this.linkMode) {
                this.linkBanner.hidden = true;
                return;
            }
            clear(this.linkBanner);
            const srcNode = this.linkSourceKey ? this.nodesMap.get(this.linkSourceKey) : null;
            this.linkBanner.appendChild(h('span', {
                text: srcNode
                    ? ('Link from "' + srcNode.label + '" → click target node')
                    : 'Link mode: click a source node, then a target node',
            }));
            this.linkBanner.appendChild(h('button', {
                type: 'button',
                class: 'pag-btn',
                text: 'Cancel',
                onclick: () => this._toggleLinkMode(),
            }));
            this.linkBanner.hidden = false;
        }

        async _handleLinkClick(node) {
            if (!this.linkSourceKey) {
                this.linkSourceKey = node.node_key;
                this._updateLinkBanner();
                return;
            }
            if (this.linkSourceKey === node.node_key) return;
            const sourceKey = this.linkSourceKey;
            const targetKey = node.node_key;
            this._toggleLinkMode();
            const label = window.prompt('Link label (optional):', 'related') || 'linked';
            if (!this.chatId || !this.api) return;
            try {
                const res = await this.api('POST', '/chats/' + this.chatId + '/session-graph/edges', {
                    source_key: sourceKey,
                    target_key: targetKey,
                    label: label,
                });
                if (res.edge) this.applyDelta([], [res.edge]);
            } catch (err) {
                if (this.options.onError) this.options.onError(err.message);
            }
        }

        async _promptAddNote(connectToKey) {
            if (!this.chatId || !this.api) {
                if (this.options.onError) this.options.onError('Start or select a chat first to add a note node.');
                return;
            }
            const label = window.prompt('Note title for session graph:');
            if (!label || !label.trim()) return;
            const note = window.prompt('Note details (optional):') || '';
            const parent = connectToKey || this.selectedKey || ('session:' + this.chatId);
            try {
                const res = await this.api('POST', '/chats/' + this.chatId + '/session-graph/nodes', {
                    label: label.trim(),
                    note: note,
                    connect_to: parent,
                });
                if (res.node) {
                    this.applyDelta([res.node], res.edges || []);
                    this.selectNode(res.node.node_key);
                    this.focusNode(res.node.node_key, 1.05);
                }
            } catch (err) {
                if (this.options.onError) this.options.onError(err.message);
            }
        }

        async _persistNodePatch(nodeKey, patch) {
            if (!this.chatId || !this.api) return null;
            try {
                const res = await this.api('PATCH', '/chats/' + this.chatId + '/session-graph/nodes/' + encodeURIComponent(nodeKey), patch);
                if (res.node) {
                    const existing = this.nodesMap.get(nodeKey);
                    if (existing) existing.data = res.node.data;
                }
                return res.node;
            } catch (err) {
                if (this.options.onError) this.options.onError(err.message);
                return null;
            }
        }

        // ---------------------------------------------------------------------
        // Interactive Node Inspector Drawer
        // ---------------------------------------------------------------------
        async _loadDetails(node) {
            if (!this.api || !this.chatId || node._loading) return;
            node._loading = true;
            try {
                const res = await this.api('GET', '/chats/' + this.chatId + '/session-graph/nodes/' + encodeURIComponent(node.node_key));
                if (res.node) node.data = res.node.data || {};
            } catch (err) {
                node.data = Object.assign({}, node.data, { partial: false });   // show the short version, do not ask again
            } finally { node._loading = false; }
            if (this.selectedKey === node.node_key) this._renderInspector();
        }

        _renderInspector() {
            if (!this.inspector) return;
            const node = this.selectedKey ? this.nodesMap.get(this.selectedKey) : null;
            if (!node) {
                this.inspector.hidden = true;
                clear(this.inspector);
                return;
            }
            this.inspector.hidden = false;
            clear(this.inspector);
            if (node.data && node.data.partial) this._loadDetails(node);

            const meta = KIND_META[node.kind] || { label: node.kind };
            const d = node.data || {};
            const color = nodeColor(node);

            const head = h('div', { class: 'pag-insp-head' }, [
                h('div', { class: 'pag-insp-badges' }, [
                    h('span', { class: 'pag-insp-kind', style: { color: color, borderColor: color + '55', background: color + '16' }, text: meta.label }),
                    h('span', { class: 'pag-insp-status', style: { color: statusColor(node.status) }, text: node.status }),
                    node.turn_index ? h('span', { class: 'pag-insp-turn', text: 'Turn ' + node.turn_index }) : null,
                ]),
                h('button', {
                    type: 'button',
                    class: 'pag-icon-btn',
                    title: 'Close inspector',
                    onclick: () => this.selectNode(null),
                }, [svgIcon('close', 14)]),
            ]);
            this.inspector.appendChild(head);

            const body = h('div', { class: 'pag-insp-body' });
            body.appendChild(h('h3', { class: 'pag-insp-title', text: node.label }));
            if (node.subtitle) body.appendChild(h('p', { class: 'pag-insp-sub', text: node.subtitle }));

            const actions = h('div', { class: 'pag-insp-actions' });
            if (this.options.onAskAboutNode) {
                actions.appendChild(h('button', {
                    type: 'button',
                    class: 'pag-btn pag-btn-accent',
                    text: 'Ask Pandora',
                    onclick: () => this.options.onAskAboutNode(node),
                }));
            }
            actions.appendChild(h('button', {
                type: 'button',
                class: 'pag-btn',
                text: 'Link →',
                onclick: () => this._toggleLinkMode(node.node_key),
            }));
            actions.appendChild(h('button', {
                type: 'button',
                class: 'pag-btn',
                text: '+ Note',
                onclick: () => this._promptAddNote(node.node_key),
            }));
            if (node.pinned) {
                actions.appendChild(h('button', {
                    type: 'button',
                    class: 'pag-btn',
                    text: 'Unpin',
                    onclick: async () => {
                        node.pinned = false;
                        await this._persistNodePatch(node.node_key, { unpin: true });
                        this.simEnergy = Math.max(this.simEnergy, 0.7);
                        this._renderInspector();
                    },
                }));
            }
            const children = this.childrenByParent.get(node.node_key) || [];
            if (children.length) {
                const collapsed = this.collapsedKeys.has(node.node_key);
                actions.appendChild(h('button', {
                    type: 'button',
                    class: 'pag-btn',
                    text: collapsed ? ('Expand (' + children.length + ')') : ('Collapse (' + children.length + ')'),
                    onclick: async () => {
                        if (collapsed) {
                            this._placeFolded(node.node_key);
                            this.collapsedKeys.delete(node.node_key);
                        } else this.collapsedKeys.add(node.node_key);
                        node.data = Object.assign({}, node.data, { collapsed: !collapsed });
                        this._invalidateVisCache();
                        this._updateEmptyState();
                        this.simEnergy = Math.max(this.simEnergy, 0.5);
                        await this._persistNodePatch(node.node_key, { collapsed: !collapsed });
                        this._renderInspector();
                    },
                }));
            }
            if (d.artifact_type === 'copilot_artifact' && d.artifact_id && this.options.onOpenArtifact) {
                actions.appendChild(h('button', {
                    type: 'button',
                    class: 'pag-btn pag-btn-primary',
                    text: 'Open artifact',
                    onclick: () => this.options.onOpenArtifact(d.artifact_id),
                }));
            }
            if (d.artifact_type === 'bio_job' && d.job_id && this.options.onOpenJob) {
                actions.appendChild(h('button', {
                    type: 'button',
                    class: 'pag-btn',
                    text: 'Open job',
                    onclick: () => this.options.onOpenJob(d.job_id),
                }));
            }
            if (d.artifact_type === 'workspace_file' && d.path && this.options.onOpenWorkspaceFile) {
                actions.appendChild(h('button', {
                    type: 'button',
                    class: 'pag-btn',
                    text: 'Open file',
                    onclick: () => this.options.onOpenWorkspaceFile(d.path),
                }));
            }
            if (node.kind === 'note' && d.custom) {
                actions.appendChild(h('button', {
                    type: 'button',
                    class: 'pag-btn pag-btn-danger',
                    text: 'Delete',
                    onclick: async () => {
                        if (!this.chatId || !this.api) return;
                        try {
                            await this.api('DELETE', '/chats/' + this.chatId + '/session-graph/items', { node_key: node.node_key });
                            this.nodesMap.delete(node.node_key);
                            Array.from(this.edgesMap.keys()).forEach((ek) => {
                                const ed = this.edgesMap.get(ek);
                                if (ed.source_key === node.node_key || ed.target_key === node.node_key) this.edgesMap.delete(ek);
                            });
                            this._rebuildArrays();
                            this.selectNode(null);
                            this._renderLegendAndCounts();
                        } catch (err) {
                            if (this.options.onError) this.options.onError(err.message);
                        }
                    },
                }));
            }
            body.appendChild(actions);

            if (node.kind === 'approval' && node.status === 'pending' && d.approval_id && this.options.onApprovalDecision) {
                body.appendChild(h('div', { class: 'pag-insp-section pag-insp-gate' }, [
                    h('div', { class: 'pag-insp-label', text: 'Pending Approval Gate' }),
                    h('pre', { class: 'pag-insp-pre', text: d.summary || '' }),
                    h('div', { class: 'pag-insp-actions' }, [
                        h('button', { type: 'button', class: 'pag-btn pag-btn-ok', text: 'Approve', onclick: () => this.options.onApprovalDecision(d.approval_id, 'approve') }),
                        h('button', { type: 'button', class: 'pag-btn pag-btn-danger', text: 'Deny', onclick: () => this.options.onApprovalDecision(d.approval_id, 'deny') }),
                    ]),
                ]));
            }

            if (node.kind === 'input' && d.prompt) {
                body.appendChild(this._codeSection('User Prompt', d.prompt, true));
            }
            if (node.kind === 'model') {
                const kv = [];
                if (d.model) kv.push(['Model', d.model]);
                if (d.step) kv.push(['Step', String(d.step)]);
                if (d.tool_call_count != null) kv.push(['Tool calls', String(d.tool_call_count)]);
                if (d.usage && d.usage.total_tokens) kv.push(['Tokens', String(d.usage.total_tokens)]);
                if (kv.length) body.appendChild(this._kvSection('Model Round', kv));
                if (d.answer_preview) body.appendChild(this._codeSection('Model Output', d.answer_preview, true));
            }
            if (node.kind === 'subagent') {
                const kv = [];
                if (d.codename) kv.push(['Codename', d.codename]);
                kv.push(['Role', d.role_label || d.role || 'Helper']);
                kv.push(['State', d.finished ? (d.ok ? 'Finished (persisted)' : 'Failed') : node.status]);
                if (d.model) kv.push(['Model', d.model]);
                if (d.duration_s != null) kv.push(['Duration', d.duration_s + 's']);
                if (d.steps) kv.push(['Steps', String(d.steps)]);
                if (d.tools_count != null) kv.push(['Tools called', String(d.tools_count)]);
                body.appendChild(this._kvSection('Subagent Telemetry', kv));
                if (d.task) body.appendChild(this._codeSection('Delegated Task', d.task, true));
                if (d.answer) body.appendChild(this._codeSection('Subagent Answer', d.answer, true));
                if (d.error) body.appendChild(this._codeSection('Error', d.error, false));
            }
            if (node.kind === 'tool') {
                const kv = [['Tool', d.tool_name || node.label]];
                if (d.category) kv.push(['Category', String(d.category).replace(/_/g, ' ')]);
                if (d.duration_s != null) kv.push(['Duration', d.duration_s + 's']);
                if (d.from_subagent) kv.push(['Origin', 'Subagent (' + d.sub_id + ')']);
                body.appendChild(this._kvSection('Tool Call', kv));
                if (d.summary) body.appendChild(this._codeSection('Summary', d.summary, false));
                if (d.arguments) body.appendChild(this._codeSection('Arguments (Input)', prettyJson(d.arguments), true));
                if (d.preview) body.appendChild(this._codeSection('Result (Output)', prettyJson(d.preview), true));
                if (d.tool_name && !READONLY_RERUN_BLOCKLIST.has(d.tool_name) && this.options.onRerunTool) {
                    body.appendChild(this._buildRerunBox(node));
                }
            }
            if (node.kind === 'database') {
                const kv = [['Database', node.label]];
                if (d.last_query) kv.push(['Last query', d.last_query]);
                if (d.last_tool) kv.push(['Last tool', d.last_tool]);
                body.appendChild(this._kvSection('Database Hub', kv));
                if (d.last_summary) body.appendChild(this._codeSection('Last Summary', d.last_summary, false));
                if (d.sample_results && (!Array.isArray(d.sample_results) || d.sample_results.length)) {
                    body.appendChild(this._codeSection('Sample Entries', prettyJson(d.sample_results), true));
                }
            }
            if (node.kind === 'artifact') {
                const kv = [];
                if (d.artifact_type) kv.push(['Type', String(d.artifact_type).replace(/_/g, ' ')]);
                if (d.path) kv.push(['Path', d.path]);
                if (d.name) kv.push(['Name', d.name]);
                if (d.model) kv.push(['Model', d.model]);
                if (d.job_id) kv.push(['Job ID', d.job_id]);
                if (d.bytes != null) kv.push(['Size', Math.max(1, Math.round(d.bytes / 1024)) + ' KB']);
                if (kv.length) body.appendChild(this._kvSection('Artifact', kv));
                if (Array.isArray(d.steps) && d.steps.length) {
                    const list = h('ul', { class: 'pag-plan-list' });
                    d.steps.forEach((st) => {
                        list.appendChild(h('li', {}, [
                            h('span', { class: 'pag-plan-st', text: '[' + (st.status || 'pending') + '] ' }),
                            h('span', { text: st.step || '' }),
                        ]));
                    });
                    body.appendChild(h('div', { class: 'pag-insp-section' }, [
                        h('div', { class: 'pag-insp-label', text: 'Plan Steps' }),
                        list,
                    ]));
                }
            }
            if (node.kind === 'context') {
                body.appendChild(this._codeSection('Attached Context', prettyJson(d.viewer || d.entity || d), true));
            }

            // Connected Graph Neighbors
            const incoming = [];
            const outgoing = [];
            (this.edgesByNode.get(node.node_key) || []).forEach((e) => {
                if (e.target_key === node.node_key && this.nodesMap.has(e.source_key)) {
                    incoming.push({ edge: e, other: this.nodesMap.get(e.source_key) });
                } else if (e.source_key === node.node_key && this.nodesMap.has(e.target_key)) {
                    outgoing.push({ edge: e, other: this.nodesMap.get(e.target_key) });
                }
            });
            if (incoming.length || outgoing.length) {
                const nav = h('div', { class: 'pag-insp-section' }, [
                    h('div', { class: 'pag-insp-label', text: 'Connections (' + (incoming.length + outgoing.length) + ')' }),
                ]);
                const renderList = (dirLabel, items) => {
                    if (!items.length) return;
                    nav.appendChild(h('div', { class: 'pag-conn-dir', text: dirLabel }));
                    const list = h('div', { class: 'pag-conn-list' });
                    items.forEach((pair) => {
                        const row = h('div', { class: 'pag-conn-row' });
                        const jump = h('button', {
                            type: 'button',
                            class: 'pag-conn-btn',
                            onclick: () => {
                                this.selectNode(pair.other.node_key);
                                this.focusNode(pair.other.node_key, Math.max(this.cam.zoom, 0.95));
                            },
                        }, [
                            h('span', { class: 'pag-kind-dot', style: { background: nodeColor(pair.other) } }),
                            h('span', { class: 'pag-conn-name', text: displayLabel(pair.other) }),
                            h('span', { class: 'pag-conn-rel', text: pair.edge.label || pair.edge.relation }),
                        ]);
                        row.appendChild(jump);
                        if (pair.edge.relation === 'custom_link') {
                            row.appendChild(h('button', {
                                type: 'button',
                                class: 'pag-conn-del',
                                title: 'Remove custom link',
                                text: '×',
                                onclick: async () => {
                                    if (!this.chatId || !this.api) return;
                                    try {
                                        await this.api('DELETE', '/chats/' + this.chatId + '/session-graph/items', { edge_key: pair.edge.edge_key });
                                        this.edgesMap.delete(pair.edge.edge_key);
                                        this._rebuildArrays();
                                        this._renderInspector();
                                        this._updateEmptyState();
                                    } catch (err) {
                                        if (this.options.onError) this.options.onError(err.message);
                                    }
                                },
                            }));
                        }
                        list.appendChild(row);
                    });
                    nav.appendChild(list);
                };
                renderList('Incoming ←', incoming);
                renderList('Outgoing →', outgoing);
                body.appendChild(nav);
            }

            // Persistent User Annotation & Tags
            const noteArea = h('textarea', {
                class: 'pag-note-input',
                rows: '2',
                placeholder: 'Add annotation (saved to session graph DB)…',
            });
            noteArea.value = d.user_note || '';
            const tagsInput = h('input', {
                type: 'text',
                class: 'pag-tags-input',
                placeholder: 'Tags (comma-separated)',
            });
            tagsInput.value = Array.isArray(d.user_tags) ? d.user_tags.join(', ') : '';
            const saveStatus = h('span', { class: 'pag-save-status' });
            const saveBtn = h('button', {
                type: 'button',
                class: 'pag-btn pag-btn-primary',
                text: 'Save',
                onclick: async () => {
                    saveBtn.disabled = true;
                    saveStatus.textContent = 'Saving…';
                    const tags = tagsInput.value.split(',').map((t) => t.trim()).filter(Boolean);
                    const updated = await this._persistNodePatch(node.node_key, {
                        user_note: noteArea.value,
                        user_tags: tags,
                    });
                    saveBtn.disabled = false;
                    saveStatus.textContent = updated ? 'Saved' : 'Failed';
                },
            });
            body.appendChild(h('div', { class: 'pag-insp-section' }, [
                h('div', { class: 'pag-insp-label', text: 'Annotation & Tags' }),
                noteArea,
                tagsInput,
                h('div', { class: 'pag-insp-save-row' }, [saveBtn, saveStatus]),
            ]));

            this.inspector.appendChild(body);
        }

        _kvSection(title, rows) {
            const grid = h('div', { class: 'pag-kv-grid' });
            rows.forEach((pair) => {
                grid.appendChild(h('span', { class: 'pag-kv-k', text: pair[0] }));
                grid.appendChild(h('span', { class: 'pag-kv-v', text: String(pair[1]) }));
            });
            return h('div', { class: 'pag-insp-section' }, [
                h('div', { class: 'pag-insp-label', text: title }),
                grid,
            ]);
        }

        _codeSection(title, text, copyable) {
            const head = h('div', { class: 'pag-insp-label-row' }, [
                h('span', { class: 'pag-insp-label', text: title }),
            ]);
            if (copyable && navigator.clipboard) {
                const cp = h('button', {
                    type: 'button',
                    class: 'pag-link-btn',
                    text: 'Copy',
                    onclick: () => {
                        navigator.clipboard.writeText(String(text || '')).then(() => {
                            cp.textContent = 'Copied';
                            setTimeout(() => { cp.textContent = 'Copy'; }, 1200);
                        }).catch(() => {});
                    },
                });
                head.appendChild(cp);
            }
            return h('div', { class: 'pag-insp-section' }, [
                head,
                h('pre', { class: 'pag-insp-pre', text: String(text || '') }),
            ]);
        }

        _buildRerunBox(node) {
            const d = node.data || {};
            const details = h('details', { class: 'pag-insp-section pag-rerun-details' });
            details.appendChild(h('summary', { class: 'pag-insp-label', text: 'Re-run tool interactively' }));
            const argsBox = h('textarea', { class: 'pag-note-input pag-mono', rows: '4' });
            argsBox.value = prettyJson(d.arguments || {});
            const outPre = h('pre', { class: 'pag-insp-pre', hidden: true });
            const runBtn = h('button', {
                type: 'button',
                class: 'pag-btn pag-btn-accent',
                text: 'Run ' + d.tool_name,
                onclick: async () => {
                    let parsed = {};
                    try {
                        parsed = argsBox.value.trim() ? JSON.parse(argsBox.value) : {};
                    } catch (err) {
                        outPre.hidden = false;
                        outPre.textContent = 'Invalid JSON: ' + err.message;
                        return;
                    }
                    runBtn.disabled = true;
                    outPre.hidden = false;
                    outPre.textContent = 'Running…';
                    try {
                        const result = await this.options.onRerunTool(d.tool_name, parsed, node);
                        outPre.textContent = prettyJson(result);
                    } catch (err) {
                        outPre.textContent = 'Error: ' + err.message;
                    } finally {
                        runBtn.disabled = false;
                    }
                },
            });
            details.appendChild(argsBox);
            details.appendChild(h('div', { class: 'pag-insp-save-row' }, [runBtn]));
            details.appendChild(outPre);
            return details;
        }
    }

    window.PhonosAgentGraph = {
        mount: function (container, options) {
            return new AgentGraphController(container, options);
        },
        KIND_META: KIND_META,
    };
})();
