/* CellGemma Studio: presets, experiment form, run, cell visual, bar lists, prompt modal and CSV. */
(function () {
    'use strict';

    const CSRF = (document.querySelector('meta[name="csrf-token"]') || {}).content || '';
    const $ = function (id) { return document.getElementById(id); };
    const state = { kind: 'drug', boot: null, result: null, running: false, timer: null, molTimer: null, preset: null };

    function el(tag, attrs, children) {
        const node = document.createElement(tag);
        Object.keys(attrs || {}).forEach(function (key) {
            const value = attrs[key];
            if (value == null || value === false) return;
            if (key === 'class') node.className = value;
            else if (key === 'text') node.textContent = value;
            else if (key.indexOf('on') === 0 && typeof value === 'function') node.addEventListener(key.slice(2), value);
            else node.setAttribute(key, value);
        });
        (children || []).forEach(function (child) {
            if (child != null) node.appendChild(typeof child === 'string' ? document.createTextNode(child) : child);
        });
        return node;
    }
    function svg(tag, attrs) {
        const node = document.createElementNS('http://www.w3.org/2000/svg', tag);
        Object.keys(attrs || {}).forEach(function (key) { node.setAttribute(key, attrs[key]); });
        return node;
    }
    function clear(node) { while (node && node.firstChild) node.removeChild(node.firstChild); }

    async function api(method, path, body) {
        const options = { method: method, credentials: 'same-origin', headers: { Accept: 'application/json' } };
        if (body !== undefined) {
            options.headers['Content-Type'] = 'application/json';
            options.headers['X-CSRF-Token'] = CSRF;
            options.body = JSON.stringify(body);
        }
        const response = await fetch(path, options);
        let data = null;
        try { data = await response.json(); } catch (err) { data = null; }
        if (!response.ok) throw new Error((data && data.message) || ('Request failed (' + response.status + ')'));
        return data || {};
    }

    // ------------------------------------------------------------------ server status
    function renderServer(server) {
        const box = $('cg-server');
        if (!server) { box.hidden = true; return; }
        box.hidden = server.state === 'ready';
        box.className = 'cg-server is-' + server.state;
        clear(box);
        const text = server.state === 'loading'
            ? 'CellGemma is starting: ' + (server.detail || 'loading the model')
            : (server.detail || 'CellGemma is not connected.');
        box.appendChild(el('span', { text: text }));
        if (server.state === 'missing' && document.body.dataset.isAdmin === '1') {
            box.appendChild(el('a', { href: '/admin/settings#models', text: 'Open Model Library' }));
        }
        if (server.state === 'loading') setTimeout(refreshServer, 15000);
    }
    async function refreshServer() {
        try { const data = await api('GET', '/api/cellgemma/bootstrap'); state.boot.server = data.server; renderServer(data.server); } catch (err) { /* keep */ }
    }

    // ------------------------------------------------------------------ form
    function setKind(kind) {
        state.kind = kind;
        document.querySelectorAll('.cg-tab').forEach(function (tab) {
            const on = tab.dataset.kind === kind;
            tab.classList.toggle('is-active', on);
            tab.setAttribute('aria-selected', on ? 'true' : 'false');
        });
        document.querySelectorAll('.cg-kind').forEach(function (block) {
            block.hidden = block.dataset.kind.split(' ').indexOf(kind) < 0;
        });
        $('cg-gene-label').textContent = kind === 'cytokine' ? 'Cytokine (gene symbol)' : 'Target human gene';
        // Pick a dataset trained on this kind of perturbation if the current one is not.
        const ds = (state.boot.datasets || []).find(function (d) { return d.id === $('cg-dataset').value; });
        if (ds && ds.kinds.indexOf(kind) < 0) {
            const match = state.boot.datasets.find(function (d) { return d.kinds.indexOf(kind) >= 0; });
            if (match) $('cg-dataset').value = match.id;
        }
        updateDatasetHint();
    }

    function updateDatasetHint() {
        const ds = (state.boot.datasets || []).find(function (d) { return d.id === $('cg-dataset').value; });
        $('cg-dataset-hint').textContent = ds && ds.sample_cells
            ? 'Sample control cells available.'
            : 'No sample cells for this dataset: paste your own control cell below.';
        updateCellReadout();
    }

    function cellLine() {
        const id = $('cg-dataset').value;
        return id === 'tahoe' ? 'A549' : id === 'k562' ? 'K562' : id.toUpperCase();
    }
    function updateCellReadout() { $('cg-cell-out').textContent = 'Untreated ' + cellLine() + ' cell #' + $('cg-cell').value; }
    function updateDose() { $('cg-dose-out').textContent = Number($('cg-dose').value).toFixed(2) + ' µM'; }
    function updateTemp() {
        const t = Number($('cg-temp').value);
        $('cg-temp-out').textContent = t.toFixed(1) + (t === 0 ? ' (deterministic)' : ' (sampling)');
    }

    function scheduleMolecule() {
        clearTimeout(state.molTimer);
        state.molTimer = setTimeout(loadMolecule, 350);
    }
    async function loadMolecule() {
        const smiles = $('cg-smiles').value.trim();
        const img = $('cg-molecule-img');
        const facts = $('cg-molecule-facts');
        clear(img); clear(facts);
        if (!smiles) return;
        try {
            const data = await api('GET', '/api/cellgemma/molecule?smiles=' + encodeURIComponent(smiles));
            // RDKit SVG is generated server-side from a parsed molecule; render it via <img> so nothing in it can run.
            img.appendChild(el('img', { alt: '2D structure', src: 'data:image/svg+xml;base64,' + btoa(unescape(encodeURIComponent(data.svg))) }));
            [['Formula', data.formula], ['MW', data.mol_weight + ' g/mol'], ['Heavy atoms', data.num_atoms], ['Rings', data.num_rings]]
                .forEach(function (pair) { facts.appendChild(el('dt', { text: pair[0] })); facts.appendChild(el('dd', { text: String(pair[1]) })); });
        } catch (err) {
            facts.appendChild(el('dd', { class: 'cg-bad', text: err.message }));
        }
    }

    function applyPreset(preset) {
        state.preset = preset.id;
        document.querySelectorAll('.cg-pill').forEach(function (pill) { pill.classList.toggle('is-active', pill.dataset.id === preset.id); });
        $('cg-dataset').value = preset.dataset;
        setKind(preset.kind);
        $('cg-cell').value = preset.cell_idx || 0;
        if (preset.kind === 'drug') {
            $('cg-drug-name').value = preset.name;
            $('cg-smiles').value = preset.smiles;
            $('cg-dose').value = preset.concentration_um || 0.5;
            updateDose();
            loadMolecule();
        } else {
            $('cg-gene').value = preset.gene;
        }
        updateCellReadout();
    }

    function renderPresets() {
        const drugs = $('cg-drug-presets');
        const crispr = $('cg-crispr-presets');
        (state.boot.presets || []).forEach(function (preset) {
            const pill = el('button', { type: 'button', class: 'cg-pill', 'data-id': preset.id, title: preset.role,
                onclick: function () { applyPreset(preset); } }, [preset.name]);
            (preset.kind === 'drug' ? drugs : crispr).appendChild(pill);
        });
        const chips = $('cg-gene-chips');
        (state.boot.featured_genes || []).forEach(function (gene) {
            chips.appendChild(el('button', { type: 'button', class: 'cg-chip', onclick: function () { $('cg-gene').value = gene; } }, [gene]));
        });
        const select = $('cg-dataset');
        (state.boot.datasets || []).forEach(function (d) { select.appendChild(el('option', { value: d.id, text: d.label })); });
    }

    function payload() {
        const body = {
            kind: state.kind, dataset: $('cg-dataset').value, cell_idx: Number($('cg-cell').value),
            temperature: Number($('cg-temp').value), max_new_tokens: Number($('cg-tokens').value) || 1024,
        };
        if (state.kind === 'drug') {
            body.drug_name = $('cg-drug-name').value.trim();
            body.smiles = $('cg-smiles').value.trim();
            body.concentration_um = Number($('cg-dose').value);
        } else if (state.kind === 'other') {
            body.description = $('cg-description').value.trim();
        } else {
            body.gene = $('cg-gene').value.trim();
        }
        const control = $('cg-control').value.trim();
        if (control) body.control_expression = control;
        return body;
    }

    function perturbationLabel(req) {
        if (!req) return '';
        if (req.perturbation_type === 'drug') return req.drug_name + ' · ' + req.concentration;
        if (req.perturbation_type === 'crispr') return 'CRISPRi ' + req.gene;
        if (req.perturbation_type === 'cytokine') return 'Cytokine ' + req.gene;
        return 'Custom perturbation';
    }

    // ------------------------------------------------------------------ run
    function setRunning(running) {
        state.running = running;
        $('cg-run').disabled = running;
        $('cg-run').textContent = running ? 'Running…' : '▶ Run CellGemma';
        clearInterval(state.timer);
        if (running) {
            const started = Date.now();
            const tick = function () {
                $('cg-verdict').textContent = 'Running CellGemma · ' + ((Date.now() - started) / 1000).toFixed(0) + ' s';
            };
            tick();
            state.timer = setInterval(tick, 1000);
            drawStage(null, true);
        }
    }

    function showError(message) {
        const box = $('cg-error');
        box.hidden = !message;
        box.textContent = message || '';
    }

    async function run(event) {
        if (event) event.preventDefault();
        if (state.running) return;
        showError('');
        setRunning(true);
        try {
            const data = await api('POST', '/api/cellgemma/predict', payload());
            state.result = data.result;
            renderResult(data.result);
        } catch (err) {
            showError(err.message);
            $('cg-verdict').textContent = 'The run did not finish';
            drawStage(state.result, false);
        } finally {
            setRunning(false);
            if (state.result) $('cg-verdict').textContent = state.result.headline;
        }
    }

    // ------------------------------------------------------------------ results
    function pct(row) {
        const v = Number(row.pct_change || 0);
        return (v >= 0 ? '+' : '') + (Math.abs(v) >= 100 ? v.toFixed(0) : v.toFixed(1)) + '%';
    }

    function renderBars(host, rows, direction) {
        clear(host);
        if (!rows.length) { host.appendChild(el('li', { class: 'cg-empty', text: 'None predicted.' })); return; }
        const max = Math.max.apply(null, rows.map(function (r) { return Math.abs(Number(r.pct_change || 0)); }).concat([1]));
        rows.slice(0, 8).forEach(function (row) {
            const width = Math.max(3, Math.round(100 * Math.abs(Number(row.pct_change || 0)) / max));
            host.appendChild(el('li', { class: 'cg-bar-row is-' + direction, title: 'Untreated ' + row.baseline + ' → predicted ' + row.predicted + ' (log1p)' }, [
                el('span', { class: 'cg-bar-gene', text: row.gene }),
                el('span', { class: 'cg-bar-track' }, [el('span', { class: 'cg-bar-fill', style: 'width:' + width + '%' })]),
                el('span', { class: 'cg-bar-pct', text: pct(row) }),
                el('span', { class: 'cg-bar-lfc', text: 'Δlog ' + (row.lfc >= 0 ? '+' : '') + Number(row.lfc).toFixed(2) }),
            ]));
        });
    }

    function renderResult(result) {
        $('cg-verdict').textContent = result.headline;
        const cell = result.cell || {};
        const sub = [perturbationLabel(result.request), (result.dataset || '').toUpperCase(),
            cell.source === 'user' ? 'your control cell' : ('cell #' + (cell.cell_index != null ? cell.cell_index : '?') + (cell.cell_line ? ' · ' + cell.cell_line : '')),
            result.expressed_genes ? result.expressed_genes.toLocaleString() + ' expressed genes' : ''].filter(Boolean);
        $('cg-verdict-sub').textContent = sub.join(' · ');
        $('cg-count-up').textContent = '↑ ' + (result.count_up || 0) + ' up';
        $('cg-count-down').textContent = '↓ ' + (result.count_down || 0) + ' down';
        $('cg-prompt-btn').disabled = false;
        $('cg-csv-btn').disabled = !(result.all_genes && result.all_genes.length);
        renderBars($('cg-bars-up'), result.top_up || [], 'up');
        renderBars($('cg-bars-down'), result.top_down || [], 'down');
        if (!result.decoded && (result.up_genes || []).length) {
            showError('Stage 2 (expression decoder) did not run; the gene lists are ranked but have no magnitudes.');
        }
        if (result.note) showError(result.note);
        drawStage(result, false);
    }

    // Untreated cell (left) and predicted cell (right): each gene is a radial bar from the base ring,
    // outward for up, inward for down, length = |% shift| (log-scaled).
    function drawStage(result, running) {
        const host = $('cg-stage');
        clear(host);
        const W = 760, H = 330, R = 88, UX = 150, PX = 560, CY = 150;
        const root = svg('svg', { viewBox: '0 0 ' + W + ' ' + H, role: 'img', class: 'cg-stage-svg',
            'aria-label': result ? ('Predicted cell with ' + ((result.top_up || []).length + (result.top_down || []).length) + ' genes drawn') : 'Untreated and predicted cell' });
        function cellShape(cx, cy, label, cls) {
            root.appendChild(svg('circle', { cx: cx, cy: cy, r: R, class: 'cg-cell ' + (cls || '') }));
            root.appendChild(svg('circle', { cx: cx, cy: cy, r: R * 0.38, class: 'cg-nucleus' }));
            const t = svg('text', { x: cx, y: H - 10, class: 'cg-stage-label', 'text-anchor': 'middle' });
            t.textContent = label;
            root.appendChild(t);
        }
        cellShape(UX, CY, 'Untreated cell');
        cellShape(PX, CY, result ? 'Predicted cell' : 'Predicted cell (pending)', running ? 'is-running' : '');
        // engine box
        root.appendChild(svg('rect', { x: 285, y: CY - 42, width: 140, height: 84, rx: 10, class: 'cg-engine' + (running ? ' is-running' : '') }));
        [['Gemma 4 E4B', CY - 12], ['+ residual decoder', CY + 8], [running ? 'running…' : (result ? 'complete' : 'ready'), CY + 28]].forEach(function (line, i) {
            const t = svg('text', { x: 355, y: line[1], 'text-anchor': 'middle', class: i === 2 ? 'cg-engine-status' : 'cg-engine-text' });
            t.textContent = line[0];
            root.appendChild(t);
        });
        root.appendChild(svg('path', { d: 'M' + (UX + R + 6) + ' ' + CY + ' H281', class: 'cg-arrow' }));
        root.appendChild(svg('path', { d: 'M429 ' + CY + ' H' + (PX - R - 6), class: 'cg-arrow' }));
        // baseline "pearls" in the untreated cell
        for (let i = 0; i < 18; i += 1) {
            const a = (i / 18) * Math.PI * 2;
            root.appendChild(svg('circle', { cx: UX + Math.cos(a) * R * 0.68, cy: CY + Math.sin(a) * R * 0.68, r: 3.2, class: 'cg-pearl' }));
        }
        if (result) {
            const genes = (result.top_up || []).slice(0, 10).map(function (r) { return [r, 'up']; })
                .concat((result.top_down || []).slice(0, 10).map(function (r) { return [r, 'down']; }));
            const n = Math.max(genes.length, 1);
            genes.forEach(function (pair, i) {
                const row = pair[0];
                const up = pair[1] === 'up';
                const a = -Math.PI / 2 + (i / n) * Math.PI * 2;
                const mag = Math.min(1, Math.log10(1 + Math.abs(Number(row.pct_change || 0))) / 2.3);
                const r0 = R;
                const r1 = up ? R + 10 + mag * 40 : R - 8 - mag * 38;
                const x0 = PX + Math.cos(a) * r0, y0 = CY + Math.sin(a) * r0;
                const x1 = PX + Math.cos(a) * r1, y1 = CY + Math.sin(a) * r1;
                const line = svg('line', { x1: x0, y1: y0, x2: x1, y2: y1, class: 'cg-ray is-' + pair[1] });
                const title = svg('title', {});
                title.textContent = row.gene + ' ' + pct(row);
                line.appendChild(title);
                root.appendChild(line);
                if (i < 4 || (i >= (result.top_up || []).slice(0, 10).length && i < (result.top_up || []).slice(0, 10).length + 2)) {
                    const lx = PX + Math.cos(a) * (up ? r1 + 10 : R + 14);
                    const ly = CY + Math.sin(a) * (up ? r1 + 10 : R + 14);
                    const t = svg('text', { x: lx, y: ly + 4, class: 'cg-ray-label is-' + pair[1], 'text-anchor': Math.cos(a) >= 0 ? 'start' : 'end' });
                    t.textContent = row.gene;
                    root.appendChild(t);
                }
            });
        }
        host.appendChild(root);
    }

    // ------------------------------------------------------------------ prompt + CSV
    function openModal() {
        if (!state.result) return;
        $('cg-modal-prompt').textContent = state.result.prompt || '(The server did not return the prompt.)';
        $('cg-modal-output').textContent = state.result.raw_output || '';
        $('cg-modal').hidden = false;
        $('cg-modal-close').focus();
    }
    function closeModal() { $('cg-modal').hidden = true; $('cg-prompt-btn').focus(); }

    function csvCell(value) {
        const text = value == null ? '' : String(value);
        return /[",\n]/.test(text) ? '"' + text.replace(/"/g, '""') + '"' : text;
    }
    function downloadCsv() {
        const rows = (state.result && state.result.all_genes) || [];
        if (!rows.length) return;
        const head = ['gene', 'direction', 'rank', 'untreated_log_expr', 'global_mean_log_expr', 'predicted_log_expr', 'residual', 'delta_log_expr', 'pct_change', 'fold_change'];
        const lines = [head.join(',')].concat(rows.map(function (r) {
            return [r.gene, r.direction, r.rank, r.baseline, r.global_mean, r.predicted, r.residual, r.lfc, r.pct_change, r.fold_change].map(csvCell).join(',');
        }));
        const req = state.result.request || {};
        const what = (req.drug_name || req.gene || 'custom').replace(/[^A-Za-z0-9_-]+/g, '-').toLowerCase();
        const name = 'cellgemma_' + (state.result.dataset || 'run') + '_cell' + ((state.result.cell || {}).cell_index != null ? state.result.cell.cell_index : 'own') + '_' + what + '.csv';
        const blob = new Blob([lines.join('\n') + '\n'], { type: 'text/csv' });
        const a = el('a', { href: URL.createObjectURL(blob), download: name });
        document.body.appendChild(a);
        a.click();
        setTimeout(function () { URL.revokeObjectURL(a.href); a.remove(); }, 500);
    }

    function reset() {
        state.result = null;
        showError('');
        const first = (state.boot.presets || [])[0];
        if (first) applyPreset(first);
        $('cg-temp').value = 0; updateTemp();
        $('cg-tokens').value = 1024;
        $('cg-control').value = '';
        $('cg-verdict').textContent = 'Awaiting simulation — choose a preset and run CellGemma';
        $('cg-verdict-sub').textContent = '';
        $('cg-count-up').textContent = '↑ —';
        $('cg-count-down').textContent = '↓ —';
        $('cg-prompt-btn').disabled = true;
        $('cg-csv-btn').disabled = true;
        clear($('cg-bars-up')); clear($('cg-bars-down'));
        drawStage(null, false);
    }

    // ------------------------------------------------------------------ boot
    async function boot() {
        try {
            state.boot = await api('GET', '/api/cellgemma/bootstrap');
        } catch (err) {
            showError(err.message);
            return;
        }
        renderPresets();
        renderServer(state.boot.server);
        document.querySelectorAll('.cg-tab').forEach(function (tab) { tab.addEventListener('click', function () { setKind(tab.dataset.kind); }); });
        $('cg-dataset').addEventListener('change', updateDatasetHint);
        $('cg-cell').addEventListener('input', updateCellReadout);
        $('cg-dose').addEventListener('input', updateDose);
        $('cg-temp').addEventListener('input', updateTemp);
        $('cg-smiles').addEventListener('input', scheduleMolecule);
        $('cg-form').addEventListener('submit', run);
        $('cg-reset').addEventListener('click', reset);
        $('cg-prompt-btn').addEventListener('click', openModal);
        $('cg-csv-btn').addEventListener('click', downloadCsv);
        $('cg-modal-close').addEventListener('click', closeModal);
        $('cg-modal').addEventListener('click', function (e) { if (e.target === $('cg-modal')) closeModal(); });
        document.addEventListener('keydown', function (e) { if (e.key === 'Escape' && !$('cg-modal').hidden) closeModal(); });
        $('cg-modal-copy').addEventListener('click', function () {
            if (navigator.clipboard && state.result) navigator.clipboard.writeText(state.result.prompt || '').catch(function () { /* ignore */ });
        });
        reset();
    }

    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', boot); else boot();
})();
