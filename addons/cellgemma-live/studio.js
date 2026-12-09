/* CellGemma Live — official Phonos add-on (SDK v1).
 *
 * Input follows the CellGemma model card ("Describing Perturbations"): a drug (name, SMILES, dose; optional
 * second drug), CRISPR knockdown (genes), cytokine (gene symbol), clinical treatment (name) or free text, on a
 * sample control cell or the user's own log1p baseline profile. Output: every gene CellGemma emitted, in its
 * ranked order, decomposed into the dataset mean shift and the model's residual, plus the exact Stage-1 prompt
 * and the raw +GENE/-GENE text. All requests go through /api/addons/v1/cellgemma/* (helpers/cellgemma_addon.py).
 */
(function () {
    'use strict';

    const DEFAULT_MAX_TOKENS = 8192;

    const state = {
        ctx: null,
        theme: 'dark',
        boot: null,
        presets: [],
        decoders: [],
        kind: 'drug',
        activePresetId: null,
        baselineSrc: 'sample',
        baselineText: '',
        baselineName: '',
        files: null,
        moleculeGraph: null,
        geneGraph: null,
        // 3D molecule viewport state
        molStyle: 'ball',       // 'ball' | 'stick' | 'vdw'
        molShowLabels: true,
        molAutoSpin: true,
        previewRotX: 0.34,
        previewRotY: 0.48,
        previewZoom: 1.0,
        previewDragging: false,
        previewLastX: 0,
        previewLastY: 0,
        previewVelX: 0,
        previewVelY: 0,
        // Cell stage interaction state
        hoveredZone: null,
        pinnedZone: null,
        running: false,
        runStarted: 0,
        result: null,
        savedJobId: null,
        listLimit: 25,
        tableSort: { key: 'dirRank', asc: true },
        flyingOrbs: [],
        cellOrbs: [],
        radialHits: [],
        hoveredGene: null,
        pinnedGene: null,
        mouseX: -9999,
        mouseY: -9999,
        t: 0,
    };

    const KIND_LABEL = { drug: 'Drugs', crispr: 'CRISPR', cytokine: 'Cytokines', clinical: 'Clinical', other: 'Other' };
    const DEFAULT_DATASET = { drug: 'tahoe', crispr: 'k562', cytokine: 'parse', clinical: 'tisch' };
    const GENE_RE = /^[A-Za-z0-9][A-Za-z0-9.\-]{0,19}$/;

    // CPK element visual metadata (covalent & VDW scale, shaded palette for dark & light)
    const ELEM_META = {
        C:  { dark: '#8fa0b8', light: '#475569', hi: '#e2e8f0', sh: '#334155', r: 0.78, vdw: 1.70, order: 1 },
        N:  { dark: '#3b82f6', light: '#2563eb', hi: '#bfdbfe', sh: '#1e3a8a', r: 0.74, vdw: 1.55, order: 2 },
        O:  { dark: '#ef4444', light: '#dc2626', hi: '#fecaca', sh: '#7f1d1d', r: 0.70, vdw: 1.52, order: 3 },
        S:  { dark: '#eab308', light: '#ca8a04', hi: '#fef08a', sh: '#713f12', r: 1.02, vdw: 1.80, order: 4 },
        P:  { dark: '#f97316', light: '#ea580c', hi: '#fed7aa', sh: '#7c2d12', r: 1.04, vdw: 1.80, order: 5 },
        F:  { dark: '#22c55e', light: '#16a34a', hi: '#bbf7d0', sh: '#14532d', r: 0.66, vdw: 1.47, order: 6 },
        Cl: { dark: '#10b981', light: '#059669', hi: '#a7f3d0', sh: '#064e3b', r: 0.96, vdw: 1.75, order: 7 },
        Br: { dark: '#d97706', light: '#b45309', hi: '#fde68a', sh: '#78350f', r: 1.08, vdw: 1.85, order: 8 },
        I:  { dark: '#a855f7', light: '#9333ea', hi: '#e9d5ff', sh: '#4c1d95', r: 1.18, vdw: 1.98, order: 9 },
        B:  { dark: '#fb7185', light: '#e11d48', hi: '#ffe4e6', sh: '#881337', r: 0.84, vdw: 1.65, order: 10 },
        Si: { dark: '#94a3b8', light: '#64748b', hi: '#f1f5f9', sh: '#334155', r: 1.08, vdw: 1.90, order: 11 },
    };
    const DEFAULT_ELEM = { dark: '#94a3b8', light: '#64748b', hi: '#e2e8f0', sh: '#334155', r: 0.82, vdw: 1.65, order: 99 };

    function elemInfo(sym) {
        return ELEM_META[sym] || DEFAULT_ELEM;
    }

    const $ = (id) => document.getElementById(id);
    function el(tag, attrs, children) {
        const node = document.createElement(tag);
        Object.keys(attrs || {}).forEach((key) => {
            const value = attrs[key];
            if (value == null || value === false) return;
            if (key === 'class') node.className = value;
            else if (key === 'text') node.textContent = value;
            else if (key === 'style') node.setAttribute('style', value);
            else if (key.indexOf('on') === 0 && typeof value === 'function') node.addEventListener(key.slice(2), value);
            else node.setAttribute(key, value);
        });
        (children || []).forEach((child) => { if (child != null) node.appendChild(typeof child === 'string' ? document.createTextNode(child) : child); });
        return node;
    }
    function clear(node) { while (node && node.firstChild) node.removeChild(node.firstChild); }
    function num(v) { const n = Number(v); return Number.isFinite(n) ? n : null; }
    function fmt(v, d) { const n = num(v); return n == null ? '–' : n.toFixed(d == null ? 3 : d); }
    function signed(v, d) { const n = num(v); return n == null ? '–' : (n >= 0 ? '+' : '−') + Math.abs(n).toFixed(d == null ? 2 : d); }
    function hashString(str) { let h = 2166136261 >>> 0; for (let i = 0; i < str.length; i++) { h ^= str.charCodeAt(i); h = Math.imul(h, 16777619) >>> 0; } return h; }
    function errMsg(err, fallback) { return (err && (err.message || err.error)) || fallback; }

    function applyTheme(theme) {
        state.theme = theme === 'light' ? 'light' : 'dark';
        document.documentElement.setAttribute('data-theme', state.theme);
        updateMoleculeHud();
    }

    // ------------------------------------------------------------------ banner
    function showBanner(text, opts) {
        const o = opts || {};
        $('cg-stage-banner-text').textContent = text;
        $('cg-stage-banner').classList.toggle('is-error', !!o.error);
        $('cg-stage-spinner').hidden = !o.loading;
        $('cg-stage-banner').hidden = false;
    }
    function hideBanner() { $('cg-stage-banner').hidden = true; }

    // ------------------------------------------------------------------ inputs
    function decoder(id) { return state.decoders.find((d) => d.id === id) || null; }
    function currentDecoder() { return decoder($('cg-dataset').value); }

    function syncDoseChips() {
        const val = Number($('cg-drug-conc').value);
        document.querySelectorAll('[data-dose]').forEach((b) => {
            b.classList.toggle('is-active', Math.abs(Number(b.dataset.dose) - val) < 1e-6);
        });
    }

    function syncTokenChips() {
        const val = parseInt($('cg-max-tokens').value, 10);
        document.querySelectorAll('[data-tokens]').forEach((b) => {
            b.classList.toggle('is-active', parseInt(b.dataset.tokens, 10) === val);
        });
    }

    function setKind(kind, opts) {
        state.kind = kind;
        document.querySelectorAll('.cg-ktab').forEach((btn) => {
            const on = btn.dataset.kind === kind;
            btn.classList.toggle('is-active', on);
            btn.setAttribute('aria-selected', on ? 'true' : 'false');
        });
        document.querySelectorAll('.cg-kind-panel').forEach((panel) => { panel.hidden = panel.dataset.kind.split(' ').indexOf(kind) < 0; });
        const showPreview = (kind === 'drug' || kind === 'crispr' || kind === 'cytokine');
        $('cg-preview-box').hidden = !showPreview;
        $('cg-mol-tools').hidden = kind !== 'drug';
        const geneInput = $('cg-target-gene');
        if (kind === 'cytokine') {
            $('cg-gene-label').textContent = 'Cytokine (gene symbol)';
            $('cg-gene-hint').textContent = 'The cytokine as its gene, e.g. IFNG for IFN-γ; combine with +. Written as the gene followed by its knowledge-graph sentence.';
            if (/^(MYC|DNMT1)?$/i.test(geneInput.value.trim())) geneInput.value = 'IFNG';
        } else if (kind === 'crispr') {
            $('cg-gene-label').textContent = 'Gene(s) to knock down';
            $('cg-gene-hint').textContent = 'HGNC symbol; combine with + (e.g. MYC+DNMT1). The server writes each gene\'s knowledge-graph sentence, not the bare symbol.';
            if (/^(IFNG)?$/i.test(geneInput.value.trim())) geneInput.value = 'MYC';
        }
        renderGeneChips();
        const dec = currentDecoder();
        if (!(opts && opts.keepDataset) && kind !== 'other' && dec && dec.kind !== kind) $('cg-dataset').value = DEFAULT_DATASET[kind];
        updateDatasetHint();
        updateMoleculeHud();
        refreshPreviewGraphic();
    }

    function renderGeneChips() {
        const host = $('cg-gene-chips');
        clear(host);
        const list = state.kind === 'cytokine' ? (state.boot && state.boot.featured_cytokines) || [] : (state.boot && state.boot.featured_genes) || [];
        list.slice(0, 10).forEach((g) => {
            host.appendChild(el('button', { type: 'button', class: 'cg-mini-chip', title: g.role || '', text: g.symbol,
                onclick: () => { $('cg-target-gene').value = g.symbol; refreshPreviewGraphic(); } }));
        });
    }

    function renderDatasets() {
        const sel = $('cg-dataset');
        clear(sel);
        ['drug', 'crispr', 'cytokine', 'clinical'].forEach((kind) => {
            const group = el('optgroup', { label: KIND_LABEL[kind] });
            state.decoders.filter((d) => d.kind === kind).forEach((d) => {
                group.appendChild(el('option', { value: d.id, text: d.name + (d.bundled_controls ? ' · sample cells' : '') }));
            });
            if (group.children.length) sel.appendChild(group);
        });
    }

    function updateDatasetHint() {
        const dec = currentDecoder();
        const hint = $('cg-dataset-hint');
        if (!dec) { hint.textContent = ''; return; }
        const notes = [dec.cell_context];
        let warn = false;
        if (state.kind !== 'other' && dec.kind !== state.kind) {
            notes.push(`trained on ${KIND_LABEL[dec.kind].toLowerCase()}; decoders do not transfer well across assays`);
            warn = true;
        }
        if (!dec.bundled_controls && state.baselineSrc === 'sample') {
            notes.push('no sample cells: give your own baseline profile');
            warn = true;
        }
        hint.textContent = notes.join(' · ');
        hint.className = 'cg-field-hint' + (warn ? ' is-warn' : '');
        const sampleBtn = document.querySelector('.cg-seg-btn[data-src="sample"]');
        if (sampleBtn) sampleBtn.disabled = !dec.bundled_controls;
        if (!dec.bundled_controls && state.baselineSrc === 'sample') setBaselineSrc('paste', true);
        if (dec.bundled_controls) {
            $('cg-cell-hint').textContent = `One of 100 untreated ${dec.id === 'tahoe' ? 'A549' : 'K562'} cells shipped with the ${dec.id} decoder.`;
        }
        updateBaselineStatus();
    }

    function setBaselineSrc(src, silent) {
        state.baselineSrc = src;
        document.querySelectorAll('.cg-seg-btn').forEach((b) => {
            const on = b.dataset.src === src;
            b.classList.toggle('is-active', on);
            b.setAttribute('aria-checked', on ? 'true' : 'false');
        });
        document.querySelectorAll('.cg-baseline-pane').forEach((p) => { p.hidden = p.dataset.src !== src; });
        if (src === 'file') loadProjectFiles();
        if (src === 'paste') state.baselineText = $('cg-baseline-text').value;
        if (!silent) updateDatasetHint(); else updateBaselineStatus();
    }

    /** Rough client-side reading of a profile, only to give feedback; the server parses it for real. */
    function summarizeProfile(text) {
        const t = (text || '').trim();
        if (!t) return null;
        try {
            if (t[0] === '{' || t[0] === '[') {
                const data = JSON.parse(t);
                let pairs = [];
                if (Array.isArray(data)) pairs = data.map((r) => Array.isArray(r) ? [r[0], r[1]] : [r.gene, r.expression != null ? r.expression : (r.predicted != null ? r.predicted : r.value)]);
                else if (Array.isArray(data.genes)) {
                    const vec = data.expression || data.predicted_expression || data.control_expression || data.values || (data.cells && data.cells[0] && data.cells[0].expression) || [];
                    pairs = data.genes.map((g, i) => [g, vec[i]]);
                } else pairs = Object.keys(data).map((k) => [k, data[k]]);
                const vals = pairs.map((p) => Number(p[1])).filter((v) => Number.isFinite(v));
                return { genes: vals.length, expressed: vals.filter((v) => v > 0).length, max: Math.max.apply(null, vals.concat([0])) };
            }
        } catch (e) { return { error: 'Not valid JSON.' }; }
        let genes = 0, expressed = 0, max = 0;
        t.split(/\r?\n/).forEach((line) => {
            if (!line.trim() || line.trim()[0] === '#') return;
            const parts = line.split(/[\t,;\s]+/).filter(Boolean);
            const v = Number(parts[1]);
            if (parts.length >= 2 && Number.isFinite(v)) { genes += 1; if (v > 0) expressed += 1; if (v > max) max = v; }
        });
        return genes ? { genes, expressed, max } : { error: 'No “GENE value” rows found.' };
    }

    function updateBaselineStatus() {
        const status = $('cg-baseline-status');
        if (state.baselineSrc === 'sample') {
            status.textContent = `Sample control cell #${$('cg-cell-idx').value || 0}.`;
            status.className = 'cg-field-hint';
            return;
        }
        const info = summarizeProfile(state.baselineText);
        if (!info) {
            status.textContent = state.baselineSrc === 'file' ? 'Pick a file with one cell (or pseudobulk) profile.' : 'Paste or upload a profile.';
            status.className = 'cg-field-hint is-warn';
        } else if (info.error) {
            status.textContent = info.error;
            status.className = 'cg-field-hint is-bad';
        } else {
            const parts = [`${info.genes.toLocaleString()} genes, ${info.expressed.toLocaleString()} expressed`];
            let cls = 'is-ok';
            if (info.expressed < 200) { parts.push('CellGemma reads up to 1,000 ranked genes'); cls = 'is-warn'; }
            if (info.max > 20) { parts.push('values look like raw counts; use log1p of library-size-normalised counts'); cls = 'is-warn'; }
            status.textContent = (state.baselineName ? state.baselineName + ': ' : '') + parts.join(' · ');
            status.className = 'cg-field-hint ' + cls;
        }
    }

    async function loadProjectFiles() {
        const sel = $('cg-project-file');
        if (state.files) return;
        clear(sel);
        if (!window.phonos || !window.phonos.can('files:read')) {
            sel.appendChild(el('option', { value: '', text: 'This add-on may not read project files (permission)' }));
            sel.disabled = true;
            return;
        }
        try {
            const files = await window.phonos.files.list();
            state.files = (files || []).filter((f) => /\.(json|csv|tsv|txt)$/i.test(f.name || f.filename || ''));
            sel.appendChild(el('option', { value: '', text: state.files.length ? 'Choose a file…' : 'No .json/.csv/.tsv/.txt files in this project' }));
            state.files.forEach((f) => sel.appendChild(el('option', { value: String(f.id), text: f.name || f.filename })));
        } catch (err) {
            sel.appendChild(el('option', { value: '', text: errMsg(err, 'Could not list project files') }));
        }
    }

    async function pickProjectFile() {
        const id = $('cg-project-file').value;
        state.baselineText = '';
        state.baselineName = '';
        if (!id) { updateBaselineStatus(); return; }
        const f = (state.files || []).find((x) => String(x.id) === id);
        $('cg-baseline-status').textContent = 'Reading file…';
        try {
            const blob = await window.phonos.files.download(id);
            if (blob.size > 2000000) throw new Error('The file is larger than 2 MB; keep one cell or pseudobulk profile.');
            state.baselineText = await blob.text();
            state.baselineName = f ? (f.name || f.filename) : 'file';
        } catch (err) {
            $('cg-baseline-status').textContent = errMsg(err, 'Could not read the file.');
            $('cg-baseline-status').className = 'cg-field-hint is-bad';
            return;
        }
        updateBaselineStatus();
    }

    function payload() {
        const p = {
            perturbation_type: state.kind,
            dataset: $('cg-dataset').value || DEFAULT_DATASET[state.kind] || 'tahoe',
            temperature: Number($('cg-temp').value),
            max_new_tokens: parseInt($('cg-max-tokens').value, 10) || DEFAULT_MAX_TOKENS,
        };
        const seed = $('cg-seed').value.trim();
        if (seed !== '') p.seed = parseInt(seed, 10);
        if (state.baselineSrc === 'sample') p.cell_idx = parseInt($('cg-cell-idx').value, 10) || 0;
        else if (state.baselineText.trim()) p.control_expression = state.baselineText;
        if (state.kind === 'drug') {
            p.drug_name = $('cg-drug-name').value.trim() || 'Compound';
            p.drug_smiles = $('cg-drug-smiles').value.replace(/\s+/g, '');
            p.concentration_um = Number($('cg-drug-conc').value);
            const s2 = $('cg-drug2-smiles').value.replace(/\s+/g, '');
            if ($('cg-combo').open && s2) {
                p.combination = [{ drug_name: $('cg-drug2-name').value.trim() || 'Compound 2', drug_smiles: s2,
                    concentration_um: Number($('cg-drug2-conc').value) || p.concentration_um }];
            }
        } else if (state.kind === 'crispr' || state.kind === 'cytokine') {
            p.target_gene = $('cg-target-gene').value.trim().toUpperCase();
        } else if (state.kind === 'clinical') {
            p.treatment = $('cg-treatment').value.trim();
        } else {
            p.perturbation_text = $('cg-custom-text').value.trim();
        }
        return p;
    }

    /** Quick client-side checks so obvious mistakes never reach the model server. */
    function validate(p) {
        if (p.perturbation_type === 'drug') {
            if (!p.drug_smiles) return 'Enter the drug\'s SMILES.';
            if (!(p.concentration_um > 0) || p.concentration_um > 100) return 'The dose must be between 0.001 and 100 µM.';
        } else if (p.perturbation_type === 'crispr' || p.perturbation_type === 'cytokine') {
            const genes = (p.target_gene || '').split(/[+,;]+/).map((g) => g.trim()).filter(Boolean);
            if (!genes.length) return p.perturbation_type === 'cytokine' ? 'Enter the cytokine\'s gene symbol, e.g. IFNG.' : 'Enter a gene symbol, e.g. MYC.';
            const bad = genes.find((g) => !GENE_RE.test(g));
            if (bad) return `“${bad}” is not a gene symbol.`;
            if (genes.length > 4) return 'Up to four genes can be combined.';
        } else if (p.perturbation_type === 'clinical') {
            if (!p.treatment) return 'Enter the treatment name.';
        } else if (!p.perturbation_text) {
            return 'Describe the perturbation.';
        }
        const dec = decoder(p.dataset);
        if (state.baselineSrc !== 'sample' && !p.control_expression) return 'Add a baseline expression profile, or switch to a sample cell.';
        if (dec && !dec.bundled_controls && !p.control_expression) return `The ${dec.id} decoder has no sample cells: add your baseline profile.`;
        const info = p.control_expression ? summarizeProfile(p.control_expression) : null;
        if (info && info.error) return 'Baseline profile: ' + info.error;
        return null;
    }

    function perturbationLabel() {
        if (state.kind === 'drug') {
            const one = `${$('cg-drug-name').value.trim() || 'Compound'} · ${$('cg-drug-conc').value || '0.5'} µM`;
            return ($('cg-combo').open && $('cg-drug2-smiles').value.trim()) ? `${one} + ${$('cg-drug2-name').value.trim() || 'drug 2'}` : one;
        }
        if (state.kind === 'crispr') return 'CRISPRi ' + ($('cg-target-gene').value.trim().toUpperCase() || '…');
        if (state.kind === 'cytokine') return 'Cytokine ' + ($('cg-target-gene').value.trim().toUpperCase() || '…');
        if (state.kind === 'clinical') return $('cg-treatment').value.trim() || 'Clinical treatment';
        return 'Custom perturbation';
    }

    function cellLabel() {
        if (state.baselineSrc !== 'sample') return state.baselineName ? 'Your profile · ' + state.baselineName : 'Your baseline profile';
        const dec = currentDecoder();
        return `${dec && dec.id === 'k562' ? 'K562' : 'A549'} control cell #${$('cg-cell-idx').value || 0}`;
    }

    // ------------------------------------------------------------------ presets
    function selectPreset(presetId) {
        const preset = state.presets.find((p) => p.id === presetId);
        if (!preset) return;
        state.activePresetId = presetId;
        document.querySelectorAll('.cg-preset-pill').forEach((pill) => pill.classList.toggle('is-active', pill.dataset.presetId === presetId));
        $('cg-dataset').value = preset.dataset;
        setKind(preset.kind === 'crispr' ? 'crispr' : 'drug', { keepDataset: true });
        setBaselineSrc('sample');
        if (preset.kind === 'drug') {
            $('cg-drug-name').value = preset.drug_name || preset.label;
            $('cg-drug-smiles').value = preset.drug_smiles || '';
            $('cg-drug-conc').value = String(preset.concentration_um != null ? preset.concentration_um : 0.5);
            $('cg-combo').open = false;
            syncDoseChips();
        } else {
            $('cg-target-gene').value = preset.target_gene || 'MYC';
        }
        if (!state.result) {
            $('cg-verdict').textContent = `${preset.label} — ${preset.badge}`;
            $('cg-subtitle').textContent = preset.summary;
        }
        refreshPreviewGraphic();
    }

    // ------------------------------------------------------------------ molecule & gene preview HUD
    function updateMoleculeHud() {
        const host = $('cg-mol-elements');
        const badge = $('cg-preview-badge');
        const cap = $('cg-preview-caption');
        clear(host);
        const isLight = state.theme === 'light';
        if (state.kind === 'drug') {
            const g = state.moleculeGraph;
            if (g && (g.atoms || []).length) {
                const counts = {};
                g.atoms.forEach((a) => { counts[a.element] = (counts[a.element] || 0) + 1; });
                Object.keys(counts)
                    .sort((a, b) => elemInfo(a).order - elemInfo(b).order)
                    .slice(0, 6)
                    .forEach((sym) => {
                        const info = elemInfo(sym);
                        const col = isLight ? info.light : info.dark;
                        host.appendChild(el('span', { class: 'cg-el-chip', title: `${sym}: ${counts[sym]} heavy atom${counts[sym] === 1 ? '' : 's'}` }, [
                            el('i', { class: 'cg-el-dot', style: `background:${col}` }),
                            sym,
                        ]));
                    });
                badge.textContent = g.formula ? `${g.formula} · ${g.mol_weight} Da` : `${g.atoms.length} heavy atoms`;
                cap.textContent = g.sketch ? 'Drag to rotate · Sketch' : 'Drag · Scroll to zoom · 3D RDKit';
            } else {
                badge.textContent = '';
                cap.textContent = 'Enter a valid SMILES to preview';
            }
            return;
        }
        if (state.kind === 'crispr' || state.kind === 'cytokine') {
            const g = state.geneGraph;
            const hubCol = state.kind === 'cytokine' ? '#f59e0b' : '#ec4899';
            if (g && g.gene) {
                host.appendChild(el('span', { class: 'cg-el-chip' }, [
                    el('i', { class: 'cg-el-dot', style: `background:${hubCol}` }),
                    g.gene,
                ]));
                host.appendChild(el('span', { class: 'cg-el-chip' }, [
                    el('i', { class: 'cg-el-dot', style: 'background:#14b8a6' }),
                    `${(g.partners || []).length} partners`,
                ]));
                badge.textContent = g.source === 'kg_sentences.json' ? 'KG network' : 'Illustrative KG';
                cap.textContent = 'Drag to rotate · Scroll to zoom';
            } else {
                badge.textContent = '';
                cap.textContent = 'Gene interaction preview';
            }
            return;
        }
        badge.textContent = '';
        cap.textContent = '';
    }

    let previewTimer = null;
    function refreshPreviewGraphic() {
        clearTimeout(previewTimer);
        previewTimer = setTimeout(async () => {
            try {
                if (state.kind === 'drug') {
                    const smi = $('cg-drug-smiles').value.trim();
                    const facts = $('cg-mol-facts');
                    if (!smi) { state.moleculeGraph = null; facts.textContent = ' '; updateMoleculeHud(); return; }
                    const g = await window.phonos.api.get('/cellgemma/molecule', { smiles: smi });
                    state.moleculeGraph = g;
                    $('cg-drug-smiles').classList.toggle('is-invalid', g.valid === false);
                    if (g.valid === false) { facts.textContent = g.error || 'Not a valid SMILES.'; facts.className = 'cg-field-hint is-bad'; }
                    else if (g.formula) { facts.textContent = `${g.formula} · ${g.mol_weight} g/mol · ${g.atom_count} heavy atoms · ${g.bond_count || (g.bonds || []).length} bonds`; facts.className = 'cg-field-hint'; }
                    else { facts.textContent = 'RDKit is not installed: structure sketch only.'; facts.className = 'cg-field-hint'; }
                    updateMoleculeHud();
                } else if (state.kind === 'crispr' || state.kind === 'cytokine') {
                    const gene = $('cg-target-gene').value.trim().toUpperCase() || 'MYC';
                    const g = await window.phonos.api.get('/cellgemma/gene_graph', { gene: gene, kind: state.kind });
                    state.geneGraph = g;
                    updateMoleculeHud();
                }
            } catch (_e) { /* preview only */ }
        }, 220);
    }

    // ------------------------------------------------------------------ prompt
    function renderPrompt(data) {
        const pre = $('cg-prompt-text');
        clear(pre);
        const badge = $('cg-prompt-badge');
        badge.textContent = data.exact ? 'exact prompt' : 'layout only';
        badge.className = 'cg-badge ' + (data.exact ? 'is-exact' : 'is-layout');
        const notes = (data.notes || []).concat(data.warnings || []);
        const cell = data.cell || {};
        if (data.exact && cell.cell_line) notes.unshift(`${cell.cell_line} cell #${cell.cell_index}` + (data.prompt_genes ? ` · ${data.prompt_genes} genes in Source` : ''));
        $('cg-prompt-note').textContent = notes.join(' · ');
        const prompt = data.prompt || '';
        pre.appendChild(el('span', { class: 'cg-p-turn', text: '<bos><|turn>user\n' }));
        const iSrc = prompt.indexOf('\n\nSource: ');
        const iMean = prompt.indexOf('\n\nMean Global prediction: ');
        const iTgt = prompt.lastIndexOf('\nTarget: ');
        const iPert = prompt.indexOf('\n\n');
        if (iPert < 0 || iSrc < 0 || iMean < 0 || iTgt < 0) {
            pre.appendChild(document.createTextNode(prompt));
        } else {
            pre.appendChild(el('span', { class: 'cg-p-pre', text: prompt.slice(0, iPert) }));
            pre.appendChild(document.createTextNode('\n\n'));
            pre.appendChild(el('span', { class: 'cg-p-pert', text: prompt.slice(iPert + 2, iSrc) }));
            pre.appendChild(document.createTextNode('\n\n'));
            pre.appendChild(el('span', { class: 'cg-p-label', text: 'Source:' }));
            pre.appendChild(el('span', { class: 'cg-p-genes', text: prompt.slice(iSrc + 9, iMean) }));
            pre.appendChild(document.createTextNode('\n\n'));
            pre.appendChild(el('span', { class: 'cg-p-label', text: 'Mean Global prediction:' }));
            pre.appendChild(el('span', { class: 'cg-p-genes', text: prompt.slice(iMean + 25, iTgt) }));
            pre.appendChild(document.createTextNode('\n'));
            pre.appendChild(el('span', { class: 'cg-p-label', text: 'Target: ' }));
        }
        pre.appendChild(el('span', { class: 'cg-p-turn', text: '<turn|>\n<|turn>model\n' }));
        state.lastPromptText = data.gemma4_turn || prompt;
    }

    async function buildPrompt() {
        setTab('prompt');
        const p = payload();
        const problem = validate(p);
        if (problem) { $('cg-prompt-note').textContent = problem; return; }
        $('cg-prompt-badge').textContent = 'building…';
        try {
            renderPrompt(await window.phonos.api.post('/cellgemma/prompt', p));
        } catch (err) {
            $('cg-prompt-badge').textContent = 'error';
            $('cg-prompt-note').textContent = errMsg(err, 'Could not build the prompt.');
        }
    }

    // ------------------------------------------------------------------ run
    function setRunning(running, startedAtMs) {
        state.running = running;
        ['cg-run-btn', 'cg-run-btn-2'].forEach((id) => { $(id).disabled = running; });
        $('cg-run-btn-label').textContent = running ? 'Running…' : 'Run CellGemma';
        clearInterval(state.runTimer);
        if (!running) {
            clearTimeout(state.pollTimer);
            state.pollTimer = null;
            state.activeRunId = null;
            return;
        }
        state.runStarted = startedAtMs || Date.now();
        const tick = () => showBanner(`CellGemma is writing the ranked gene list · ${Math.max(0, Math.round((Date.now() - state.runStarted) / 1000))} s`, { loading: true });
        tick();
        state.runTimer = setInterval(tick, 1000);
    }

    function syncSaveButton() {
        const btn = $('cg-save-btn');
        if (!state.result) {
            btn.disabled = true;
            btn.textContent = 'Save to project';
            return;
        }
        if (state.savedJobId) {
            btn.disabled = false;
            btn.textContent = 'Open job ↗';
        } else {
            btn.disabled = !(window.phonos && window.phonos.can('jobs:write'));
            btn.textContent = 'Save to project';
        }
    }

    async function autoSaveToProject(result) {
        if (!result || state.savedJobId || !(window.phonos && window.phonos.can('jobs:write'))) return;
        try {
            const data = await window.phonos.api.post('/cellgemma/save', {
                job_name: `${result.label || 'CellGemma'} (${result.dataset || 'tahoe'})`,
                result,
            });
            if (data && data.job_id) {
                state.savedJobId = data.job_id;
                syncSaveButton();
                window.phonos.ui.toast('Job recorded in project', 'success');
            }
        } catch (_err) {
            // Leave manual Save to project button enabled if auto-save fails.
            syncSaveButton();
        }
    }

    function pollRun(jobId) {
        clearTimeout(state.pollTimer);
        state.activeRunId = jobId;
        const step = async () => {
            if (state.activeRunId !== jobId) return;
            try {
                const status = await window.phonos.api.get('/cellgemma/run/' + encodeURIComponent(jobId));
                if (state.activeRunId !== jobId) return;
                if (status.status === 'processing' || status.status === 'submitted' || status.status === 'queued') {
                    state.pollTimer = setTimeout(step, 2000);
                    return;
                }
                setRunning(false);
                if (status.status === 'completed' && status.result) {
                    hideBanner();
                    const res = status.result;
                    res.saved_job_id = res.saved_job_id || jobId;
                    finalizeResult(res);
                    (res.top_degs || []).slice(0, 30).forEach((g, i) => setTimeout(() => spawnBridgeOrb(g), i * 40));
                    syncSaveButton();
                } else {
                    showBanner(status.error || 'CellGemma prediction failed.', { error: true });
                }
            } catch (err) {
                if (state.activeRunId !== jobId) return;
                // Transient network hiccup while polling: retry after a brief pause
                if (err && (err.status === 0 || err.status >= 500)) {
                    state.pollTimer = setTimeout(step, 3000);
                    return;
                }
                setRunning(false);
                showBanner(errMsg(err, 'Lost connection while tracking the CellGemma job.'), { error: true });
            }
        };
        state.pollTimer = setTimeout(step, 1500);
    }

    async function runPerturbation() {
        if (state.running) return;
        const p = payload();
        const problem = validate(p);
        if (problem) { showBanner(problem, { error: true }); return; }
        state.flyingOrbs = [];
        state.cellOrbs = [];
        state.savedJobId = null;
        state.pinnedGene = null;
        updateTooltip(null);
        setRunning(true);
        try {
            // Prefer non-blocking async start so long runs never hold an HTTP request open
            // and the job immediately appears as "processing" in Project & Dashboard Jobs.
            const started = await window.phonos.api.post('/cellgemma/start', p);
            if (started && started.job_id) {
                state.savedJobId = started.job_id;
                window.phonos.ui.toast('CellGemma job started — visible in Project Jobs', 'info');
                pollRun(started.job_id);
                return;
            }
        } catch (err) {
            // Fall back to synchronous /predict only if running against a server not yet restarted with /start
            if (!err || err.status !== 404) {
                setRunning(false);
                showBanner(errMsg(err, 'The CellGemma server did not answer. An administrator can deploy it in Server Settings → Model Library.'), { error: true });
                return;
            }
        }
        try {
            const result = await window.phonos.api.post('/cellgemma/predict', p);
            hideBanner();
            finalizeResult(result);
            (result.top_degs || []).slice(0, 30).forEach((g, i) => setTimeout(() => spawnBridgeOrb(g), i * 40));
            if (result.saved_job_id) {
                state.savedJobId = result.saved_job_id;
                syncSaveButton();
            } else {
                autoSaveToProject(result);
            }
        } catch (err) {
            showBanner(errMsg(err, 'The CellGemma server did not answer. An administrator can deploy it in Server Settings → Model Library.'), { error: true });
        } finally {
            setRunning(false);
        }
    }

    function finalizeResult(result) {
        state.result = result;
        state.savedJobId = result.saved_job_id || null;
        state.listLimit = 25;
        $('cg-verdict').textContent = result.verdict || 'Prediction complete';
        $('cg-subtitle').textContent = result.subtitle || '';
        $('cg-count-up').textContent = `↑ ${result.n_upregulated != null ? result.n_upregulated : (result.up_degs || []).length}`;
        $('cg-count-down').textContent = `↓ ${result.n_downregulated != null ? result.n_downregulated : (result.down_degs || []).length}`;
        const info = [];
        if (result.generated_tokens != null) info.push(`${result.generated_tokens}/${result.max_new_tokens} tok`);
        if (result.temperature != null) info.push(`T ${Number(result.temperature).toFixed(2)}`);
        if (result.seed != null) info.push(`seed ${result.seed}`);
        if (result.elapsed_sec) info.push(`${result.elapsed_sec} s`);
        $('cg-run-info').textContent = info.join(' · ');
        const warnings = result.warnings || [];
        const box = $('cg-warnings');
        clear(box);
        warnings.forEach((w) => {
            const isBudgetWarn = /token budget|max_new_tokens/i.test(w) && (result.max_new_tokens || 0) < DEFAULT_MAX_TOKENS;
            const row = el('div', { class: 'cg-warn-row' }, [
                el('span', { class: 'cg-warn-msg', text: w }),
                isBudgetWarn ? el('button', {
                    type: 'button',
                    class: 'cg-warn-action',
                    text: `Raise to ${DEFAULT_MAX_TOKENS} & re-run`,
                    onclick: () => {
                        $('cg-max-tokens').value = String(DEFAULT_MAX_TOKENS);
                        updateSamplingSummary();
                        runPerturbation();
                    },
                }) : null,
            ]);
            box.appendChild(row);
        });
        box.hidden = !warnings.length;
        $('cg-csv-btn').disabled = !(result.genes || []).length;
        syncSaveButton();
        $('cg-gene-count').textContent = (result.genes || []).length ? `(${result.genes.length})` : '';
        renderResponse();
        renderTable();
        renderRaw();
        if (result.prompt_preview) renderPrompt({ prompt: result.prompt_preview, exact: true, cell: result.cell, prompt_genes: result.prompt_genes });
        const top = (result.top_degs || []).slice(0, 42);
        state.cellOrbs = top.map(makeCellOrb);
    }

    // ------------------------------------------------------------------ response (Space-style pill bar charts)
    function decompBar(g, scale) {
        const bar = el('div', { class: 'cg-dbar' });
        const x = (v) => 50 + Math.max(-50, Math.min(50, (v / scale) * 50));
        const ms = num(g.mean_shift) || 0;
        const lfc = num(g.lfc) || 0;
        bar.appendChild(el('span', { class: 'cg-dbar-grid', style: 'left:25%' }));
        bar.appendChild(el('span', { class: 'cg-dbar-grid', style: 'left:75%' }));
        bar.appendChild(el('span', { class: 'cg-dbar-zero', style: 'left:50%' }));
        const seg = (a, b, cls) => {
            const l = Math.min(x(a), x(b)), w = Math.abs(x(b) - x(a));
            if (w > 0.25) bar.appendChild(el('span', { class: 'cg-dbar-seg ' + cls, style: `left:${l.toFixed(2)}%;width:${w.toFixed(2)}%` }));
        };
        seg(0, ms, 'is-mean');
        seg(ms, lfc, g.direction === 'down' ? 'is-down' : 'is-up');
        bar.appendChild(el('span', { class: 'cg-dbar-end', style: `left:calc(${x(lfc).toFixed(2)}% - 1px)` }));
        return bar;
    }

    function renderResponse() {
        const r = state.result;
        if (!r) return;
        const lists = [[r.up_degs || [], $('cg-list-up'), $('cg-up-note'), true], [r.down_degs || [], $('cg-list-down'), $('cg-down-note'), false]];
        const shown = lists.map(([rows]) => rows.slice(0, state.listLimit));
        const all = shown[0].concat(shown[1]);
        const scale = Math.max(0.05, ...all.map((g) => Math.max(Math.abs(num(g.lfc) || 0), Math.abs(num(g.mean_shift) || 0))));
        lists.forEach(([rows, host, note, isUp], i) => {
            clear(host);
            note.textContent = rows.length ? `${Math.min(rows.length, state.listLimit)} of ${rows.length}` : '';
            if (!rows.length) { host.appendChild(el('div', { class: 'cg-empty', text: 'None predicted.' })); return; }
            host.appendChild(el('div', { class: 'cg-resp-axis' }, [
                el('span', { text: '#' }),
                el('span', { text: 'Gene' }),
                el('div', { class: 'cg-resp-axis-ticks' }, [
                    el('span', { text: `−${scale.toFixed(1)}` }),
                    el('span', { text: 'Base' }),
                    el('span', { text: `+${scale.toFixed(1)}` }),
                ]),
                el('span', { style: 'text-align:right', text: '% shift' }),
                el('span', { style: 'text-align:right', text: 'Δlog1p' }),
            ]));
            shown[i].forEach((g) => {
                const dirCls = g.direction === 'down' ? 'is-down' : 'is-up';
                const pct = num(g.pct_change);
                const pctText = pct == null ? '' : (pct >= 0 ? '+' : '−') + Math.abs(pct).toFixed(1) + '%';
                const row = el('div', { class: 'cg-resp-row', 'data-gene': g.gene, title: 'Click to pin details' }, [
                    el('span', { class: 'cg-resp-rank', text: g.rank != null ? '#' + (g.rank + 1) : '' }),
                    el('span', { class: 'cg-resp-gene', text: (isUp ? '↑ ' : '↓ ') + g.gene }),
                    decompBar(g, scale),
                    el('span', { class: 'cg-resp-pct ' + dirCls, text: pctText }),
                    el('span', { class: 'cg-resp-val', text: signed(g.lfc) }),
                ]);
                row.addEventListener('mouseenter', () => { state.hoveredGene = g; const o = orbFor(g.gene); updateTooltip(g, o ? { x: o.screenX, y: o.screenY } : null); });
                row.addEventListener('mouseleave', () => { state.hoveredGene = null; updateTooltip(state.pinnedGene, null); });
                row.addEventListener('click', () => pinGene(g));
                host.appendChild(row);
            });
            if (rows.length > state.listLimit) {
                host.appendChild(el('button', { type: 'button', class: 'cg-mini-chip cg-more', text: `Show all ${rows.length}`,
                    onclick: () => { state.listLimit = 100000; renderResponse(); } }));
            }
        });
    }

    function pinGene(g) {
        state.pinnedGene = (state.pinnedGene && state.pinnedGene.gene === g.gene) ? null : g;
        updateTooltip(state.pinnedGene, null);
        document.querySelectorAll('.cg-resp-row').forEach((row) => row.classList.toggle('is-selected', !!(state.pinnedGene && row.dataset.gene === state.pinnedGene.gene)));
    }

    // ------------------------------------------------------------------ all-genes table
    function renderTable() {
        const r = state.result;
        const body = $('cg-gene-table').tBodies[0];
        clear(body);
        if (!r) return;
        const q = $('cg-gene-filter').value.trim().toUpperCase();
        const key = state.tableSort.key, asc = state.tableSort.asc;
        const rows = (r.genes || []).map((g) => Object.assign({ dirRank: (g.direction === 'up' ? 0 : 1e6) + (g.rank != null ? g.rank : 9e5) }, g))
            .filter((g) => !q || g.gene.indexOf(q) >= 0);
        rows.sort((a, b) => {
            const x = a[key], y = b[key];
            const c = (typeof x === 'number' || typeof y === 'number') ? (num(x) == null ? -Infinity : x) - (num(y) == null ? -Infinity : y) : String(x || '').localeCompare(String(y || ''));
            return asc ? c : -c;
        });
        const frag = document.createDocumentFragment();
        rows.slice(0, 2000).forEach((g) => {
            const dir = g.direction === 'down' ? 'is-down' : 'is-up';
            frag.appendChild(el('tr', {}, [
                el('td', { text: (g.direction === 'down' ? '−' : '+') + (g.rank != null ? g.rank : '') }),
                el('td', { class: dir, text: g.gene }),
                el('td', { text: fmt(g.control) }),
                el('td', { text: signed(g.mean_shift, 3) }),
                el('td', { class: dir, text: signed(g.residual, 3) }),
                el('td', { text: fmt(g.predicted) }),
                el('td', { class: dir, text: signed(g.lfc, 3) }),
                el('td', { text: num(g.pct_change) == null ? '' : signed(g.pct_change, 1) }),
                el('td', { text: g.location || '' }),
            ]));
        });
        body.appendChild(frag);
        $('cg-table-note').textContent = `${rows.length} gene${rows.length === 1 ? '' : 's'}${rows.length > 2000 ? ' (first 2000 shown; the CSV has all)' : ''} · values are log1p expression`;
        document.querySelectorAll('#cg-gene-table th').forEach((th) => {
            th.classList.toggle('is-sorted', th.dataset.k === key);
            th.classList.toggle('is-asc', th.dataset.k === key && asc);
        });
    }

    // ------------------------------------------------------------------ raw output
    function renderRaw() {
        const r = state.result;
        const host = $('cg-raw-text');
        clear(host);
        if (!r || !r.raw_output_text) { host.textContent = 'No output yet.'; return; }
        const known = new Set((r.genes || []).map((g) => g.gene));
        const tokens = r.raw_output_text.split(/\s+/).filter(Boolean);
        const frag = document.createDocumentFragment();
        tokens.slice(0, 5000).forEach((tok) => {
            const sign = tok[0], gene = tok.slice(1).toUpperCase();
            const cls = (sign === '+' || sign === '-') && known.has(gene) ? (sign === '+' ? 't-up' : 't-down') : 't-other';
            frag.appendChild(el('span', { class: cls, text: tok }));
        });
        host.appendChild(frag);
        $('cg-raw-note').textContent = `${tokens.length} tokens${r.truncated ? ' · cut at the token budget' : ''}. Green = up, pink = down, grey = not in the decoder's gene list (dropped).`;
    }

    // ------------------------------------------------------------------ tooltip
    function updateTooltip(g, anchor) {
        const tt = $('cg-gene-tooltip');
        if (!g) { tt.hidden = true; return; }
        const up = g.direction !== 'down';
        $('cg-tt-gene').textContent = g.gene;
        $('cg-tt-loc').textContent = g.location || '';
        const lfcEl = $('cg-tt-lfc');
        lfcEl.textContent = signed(g.lfc) + ' Δlog1p';
        lfcEl.className = 'cg-tt-lfc ' + (up ? 'is-up' : 'is-down');
        const d = $('cg-tt-decomp');
        clear(d);
        [['untreated', fmt(g.control)], ['+ mean shift', signed(g.mean_shift, 3)], ['+ CellGemma residual', signed(g.residual, 3)], ['= predicted', fmt(g.predicted)]]
            .forEach(([k, v]) => { d.appendChild(el('span', { text: k })); d.appendChild(el('b', { text: v })); });
        const parts = [];
        if (g.rank != null) parts.push(`rank ${g.rank} in the ${up ? 'up' : 'down'} list`);
        if (num(g.pct_change) != null) parts.push(`${signed(g.pct_change, 1)}% of (1 + expression)`);
        $('cg-tt-metrics').textContent = parts.join(' · ');
        const stage = $('cg-stage').getBoundingClientRect();
        let tx = anchor && anchor.x ? anchor.x + 16 : stage.width - 296;
        let ty = anchor && anchor.y ? anchor.y - 40 : 42;
        if (tx + 290 > stage.width) tx = Math.max(10, (anchor ? anchor.x : stage.width) - 296);
        if (ty + 135 > stage.height) ty = Math.max(40, stage.height - 142);
        tt.style.left = tx + 'px';
        tt.style.top = Math.max(38, ty) + 'px';
        tt.hidden = false;
    }

    // ------------------------------------------------------------------ 3D projection & molecule / network renderer
    function project3D(x, y, z, rx, ry, cx, cy, scale) {
        const cosY = Math.cos(ry), sinY = Math.sin(ry);
        const x1 = x * cosY - z * sinY, z1 = x * sinY + z * cosY;
        const cosX = Math.cos(rx), sinX = Math.sin(rx);
        const y2 = y * cosX - z1 * sinX, z2 = y * sinX + z1 * cosX;
        const p = 3.4 / (3.4 - z2 * 0.58);
        return { x: cx + x1 * scale * p, y: cy + y2 * scale * p, z: z2, p };
    }

    function drawRoundRect(ctx, x, y, w, h, r) {
        const rr = Math.min(r, w / 2, h / 2);
        ctx.beginPath();
        ctx.moveTo(x + rr, y);
        ctx.arcTo(x + w, y, x + w, y + h, rr);
        ctx.arcTo(x + w, y + h, x, y + h, rr);
        ctx.arcTo(x, y + h, x, y, rr);
        ctx.arcTo(x, y, x + w, y, rr);
        ctx.closePath();
    }

    function drawShadedSphere(ctx, x, y, r, hiCol, baseCol, shCol, rimAlpha, isLight) {
        if (r < 0.8) return;
        const grad = ctx.createRadialGradient(x - r * 0.34, y - r * 0.34, r * 0.08, x, y, r);
        grad.addColorStop(0, hiCol);
        grad.addColorStop(0.42, baseCol);
        grad.addColorStop(1, shCol);
        ctx.beginPath();
        ctx.arc(x, y, r, 0, Math.PI * 2);
        ctx.fillStyle = grad;
        ctx.fill();
        ctx.strokeStyle = isLight ? `rgba(15,23,42,${(0.24 * rimAlpha).toFixed(2)})` : `rgba(255,255,255,${(0.18 * rimAlpha).toFixed(2)})`;
        ctx.lineWidth = Math.max(0.6, r * 0.08);
        ctx.stroke();
    }

    function draw3DMolecule(ctx, cx, cy, scale, rx, ry, isLight, opts) {
        const g = state.moleculeGraph;
        const atoms = (g && g.atoms) || [];
        const bonds = (g && g.bonds) || [];
        if (!atoms.length) return false;
        const style = (opts && opts.style) || 'ball';
        const showLabels = !!(opts && opts.showLabels);
        const compact = !!(opts && opts.compact);

        // Normalize to bounding radius so every molecule fills the viewport cleanly
        let maxR = 0.4;
        for (let i = 0; i < atoms.length; i++) {
            const a = atoms[i];
            const d = Math.hypot(a.x, a.y, a.z);
            if (d > maxR) maxR = d;
        }
        const fitScale = scale / maxR;

        const proj = atoms.map((a) => ({
            atom: a,
            meta: elemInfo(a.element),
            pt: project3D(a.x, a.y, a.z, rx, ry, cx, cy, fitScale),
        }));

        // Build unified depth-sorted draw list (bonds + atoms interleaved by Z)
        const items = [];
        if (style !== 'vdw') {
            bonds.forEach((b) => {
                const u = proj[b.source], v = proj[b.target];
                if (!u || !v) return;
                items.push({
                    type: 'bond',
                    z: (u.pt.z + v.pt.z) * 0.5 - 0.015,
                    u,
                    v,
                    order: Number(b.order) || 1,
                });
            });
        }
        proj.forEach((p) => {
            items.push({ type: 'atom', z: p.pt.z, p });
        });
        items.sort((a, b) => a.z - b.z);

        const atomRadius = (p) => {
            const base = Math.max(3.2, (fitScale / 44) * 5.6);
            if (style === 'vdw') return Math.max(5.5, p.meta.vdw * base * 1.15 * p.pt.p);
            if (style === 'stick') return Math.max(2.1, base * 0.42 * p.pt.p);
            return Math.max(compact ? 2.4 : 3.6, p.meta.r * base * (compact ? 0.85 : 1.05) * p.pt.p);
        };

        ctx.lineCap = 'round';
        for (let i = 0; i < items.length; i++) {
            const item = items[i];
            const depthNorm = Math.max(0, Math.min(1, (item.z + 1.3) / 2.6));
            const depthAlpha = 0.48 + depthNorm * 0.52;

            if (item.type === 'bond') {
                const u = item.u, v = item.v;
                const dx = v.pt.x - u.pt.x, dy = v.pt.y - u.pt.y;
                const len = Math.hypot(dx, dy);
                if (len < 1.2) continue;
                const ux = dx / len, uy = dy / len;
                const nx = -uy, ny = ux;
                const avgP = (u.pt.p + v.pt.p) * 0.5;

                // Trim endpoints slightly inside atom spheres in ball mode
                const trimU = style === 'ball' ? Math.min(len * 0.34, atomRadius(u) * 0.65) : 0;
                const trimV = style === 'ball' ? Math.min(len * 0.34, atomRadius(v) * 0.65) : 0;
                const x1 = u.pt.x + ux * trimU, y1 = u.pt.y + uy * trimU;
                const x2 = v.pt.x - ux * trimV, y2 = v.pt.y - uy * trimV;

                const colA = isLight ? u.meta.light : u.meta.dark;
                const colB = isLight ? v.meta.light : v.meta.dark;
                const grad = ctx.createLinearGradient(x1, y1, x2, y2);
                grad.addColorStop(0, colA);
                grad.addColorStop(0.48, colA);
                grad.addColorStop(0.52, colB);
                grad.addColorStop(1, colB);

                const baseW = Math.max(compact ? 1.5 : 2.1, (style === 'stick' ? 4.4 : (compact ? 2.1 : 3.1)) * avgP * (fitScale / 58));
                const sep = Math.max(2.6, baseW * 1.05);

                const drawCylinder = (ox, oy, w, dashed, extraAlpha) => {
                    ctx.save();
                    ctx.globalAlpha = depthAlpha * (extraAlpha != null ? extraAlpha : 0.92);
                    if (dashed) ctx.setLineDash([Math.max(2.5, w * 1.3), Math.max(2.5, w * 1.2)]);
                    // Main split-color bond cylinder
                    ctx.strokeStyle = grad;
                    ctx.lineWidth = w;
                    ctx.beginPath();
                    ctx.moveTo(x1 + ox, y1 + oy);
                    ctx.lineTo(x2 + ox, y2 + oy);
                    ctx.stroke();
                    // Subtle top specular highlight along cylinder
                    if (!dashed && w >= 2.2) {
                        ctx.globalAlpha = depthAlpha * (isLight ? 0.25 : 0.22);
                        ctx.strokeStyle = '#ffffff';
                        ctx.lineWidth = Math.max(0.7, w * 0.26);
                        ctx.beginPath();
                        ctx.moveTo(x1 + ox - nx * w * 0.16, y1 + oy - ny * w * 0.16);
                        ctx.lineTo(x2 + ox - nx * w * 0.16, y2 + oy - ny * w * 0.16);
                        ctx.stroke();
                    }
                    ctx.restore();
                };

                if (item.order >= 2.5) {
                    drawCylinder(-nx * sep, -ny * sep, baseW * 0.62, false);
                    drawCylinder(0, 0, baseW * 0.62, false);
                    drawCylinder(nx * sep, ny * sep, baseW * 0.62, false);
                } else if (item.order >= 1.75) {
                    drawCylinder(-nx * sep * 0.55, -ny * sep * 0.55, baseW * 0.72, false);
                    drawCylinder(nx * sep * 0.55, ny * sep * 0.55, baseW * 0.72, false);
                } else if (item.order >= 1.25) {
                    // Aromatic 1.5 bond: primary cylinder + dashed pi-bond nudged toward centroid
                    const midX = (x1 + x2) * 0.5, midY = (y1 + y2) * 0.5;
                    const dir = ((cx - midX) * nx + (cy - midY) * ny) >= 0 ? 1 : -1;
                    drawCylinder(-nx * sep * 0.24 * dir, -ny * sep * 0.24 * dir, baseW * 0.84, false);
                    drawCylinder(nx * sep * 0.68 * dir, ny * sep * 0.68 * dir, baseW * 0.54, true, 0.76);
                } else {
                    drawCylinder(0, 0, baseW, false);
                }
            } else {
                const p = item.p;
                const r = atomRadius(p);
                const col = isLight ? p.meta.light : p.meta.dark;
                ctx.save();
                ctx.globalAlpha = style === 'vdw' ? (0.72 + depthNorm * 0.28) : depthAlpha;
                drawShadedSphere(ctx, p.pt.x, p.pt.y, r, p.meta.hi, col, p.meta.sh, depthNorm, isLight);
                // Crisp heteroatom symbol label
                if (showLabels && p.atom.element !== 'C' && r >= 5.0 && style !== 'stick') {
                    const fs = Math.max(8, Math.min(11.5, Math.round(r * 1.12)));
                    ctx.font = `700 ${fs}px ui-monospace, SFMono-Regular, monospace`;
                    ctx.textAlign = 'center';
                    ctx.textBaseline = 'middle';
                    ctx.fillStyle = 'rgba(8, 11, 18, 0.65)';
                    ctx.fillText(p.atom.element, p.pt.x + 0.6, p.pt.y + 1.0);
                    ctx.fillStyle = '#ffffff';
                    ctx.fillText(p.atom.element, p.pt.x, p.pt.y + 0.4);
                }
                ctx.restore();
            }
        }
        return true;
    }

    function draw3DGeneGraph(ctx, cx, cy, scale, rx, ry, isLight, compact) {
        const g = state.geneGraph;
        const nodes = (g && g.nodes) || [];
        const edges = (g && g.edges) || [];
        if (!nodes.length) return false;

        const proj = nodes.map((n) => ({ node: n, pt: project3D(n.x, n.y, n.z, rx, ry, cx, cy, scale) }));
        const hubCol = state.kind === 'cytokine' ? '#f59e0b' : '#ec4899';
        const hubHi = state.kind === 'cytokine' ? '#fef3c7' : '#fbcfe8';
        const hubSh = state.kind === 'cytokine' ? '#92400e' : '#831843';

        // Draw edges with subtle signal pulse
        edges.forEach((e, idx) => {
            const a = proj[e.source], b = proj[e.target];
            if (!a || !b) return;
            const depthAlpha = 0.25 + Math.max(0, Math.min(1, ((a.pt.z + b.pt.z) * 0.5 + 1.1) / 2.2)) * 0.42;
            const grad = ctx.createLinearGradient(a.pt.x, a.pt.y, b.pt.x, b.pt.y);
            grad.addColorStop(0, hubCol);
            grad.addColorStop(1, '#14b8a6');
            ctx.save();
            ctx.globalAlpha = depthAlpha;
            ctx.strokeStyle = grad;
            ctx.lineWidth = compact ? 1.1 : 1.5;
            ctx.beginPath();
            ctx.moveTo(a.pt.x, a.pt.y);
            ctx.lineTo(b.pt.x, b.pt.y);
            ctx.stroke();

            // Subtle travelling pulse along partner edges
            if (!compact) {
                const prog = (state.t * 0.45 + idx * 0.17) % 1;
                const px = a.pt.x + (b.pt.x - a.pt.x) * prog;
                const py = a.pt.y + (b.pt.y - a.pt.y) * prog;
                ctx.globalAlpha = Math.sin(prog * Math.PI) * 0.7;
                ctx.beginPath();
                ctx.arc(px, py, 1.8, 0, Math.PI * 2);
                ctx.fillStyle = '#5eead4';
                ctx.fill();
            }
            ctx.restore();
        });

        // Sort nodes back-to-front
        proj.sort((u, v) => u.pt.z - v.pt.z).forEach(({ node, pt }) => {
            const depthNorm = Math.max(0, Math.min(1, (pt.z + 1.1) / 2.2));
            const r = node.is_target
                ? Math.max(compact ? 6.5 : 9, scale * (compact ? 0.19 : 0.165))
                : Math.max(compact ? 3.5 : 4.8, scale * (compact ? 0.1 : 0.088) * pt.p);
            ctx.save();
            ctx.globalAlpha = 0.55 + depthNorm * 0.45;
            if (node.is_target) {
                // Target glow halo
                const halo = ctx.createRadialGradient(pt.x, pt.y, r * 0.4, pt.x, pt.y, r * 2.1);
                halo.addColorStop(0, state.kind === 'cytokine' ? 'rgba(245,158,11,0.35)' : 'rgba(236,72,153,0.35)');
                halo.addColorStop(1, 'rgba(0,0,0,0)');
                ctx.beginPath(); ctx.arc(pt.x, pt.y, r * 2.1, 0, Math.PI * 2); ctx.fillStyle = halo; ctx.fill();
                drawShadedSphere(ctx, pt.x, pt.y, r, hubHi, hubCol, hubSh, 1, isLight);
            } else {
                drawShadedSphere(ctx, pt.x, pt.y, r, '#99f6e4', '#14b8a6', '#115e59', depthNorm, isLight);
            }
            // Pill-backed gene symbol label
            if (!compact || node.is_target) {
                const font = node.is_target ? '700 10px ui-monospace, monospace' : '600 8.5px ui-monospace, monospace';
                ctx.font = font;
                const tw = ctx.measureText(node.id).width;
                const pw = tw + 8, ph = node.is_target ? 15 : 13;
                const lx = pt.x - pw / 2, ly = pt.y - r - ph - 3;
                drawRoundRect(ctx, lx, ly, pw, ph, 4);
                ctx.fillStyle = isLight ? 'rgba(255,255,255,0.88)' : 'rgba(8,11,18,0.82)';
                ctx.fill();
                ctx.strokeStyle = node.is_target ? hubCol : (isLight ? 'rgba(15,23,42,0.16)' : 'rgba(148,163,184,0.28)');
                ctx.lineWidth = 0.9;
                ctx.stroke();
                ctx.fillStyle = isLight ? '#0f172a' : '#f8fafc';
                ctx.textAlign = 'center';
                ctx.textBaseline = 'middle';
                ctx.fillText(node.id, pt.x, ly + ph / 2 + 0.5);
            }
            ctx.restore();
        });
        return true;
    }

    function draw3DPerturbation(ctx, cx, cy, scale, rx, ry, isLight, opts) {
        if (state.kind === 'drug' && draw3DMolecule(ctx, cx, cy, scale, rx, ry, isLight, opts)) return;
        if ((state.kind === 'crispr' || state.kind === 'cytokine') && draw3DGeneGraph(ctx, cx, cy, scale, rx, ry, isLight, !!(opts && opts.compact))) return;
        // Fallback ripple emblem (clinical / text / loading)
        for (let i = 0; i < 3; i++) {
            ctx.beginPath();
            ctx.arc(cx, cy, scale * (0.34 + i * 0.24) + Math.sin(state.t * 2 + i) * 2.5, 0, Math.PI * 2);
            ctx.strokeStyle = `rgba(20,184,166,${(0.55 - i * 0.14).toFixed(2)})`;
            ctx.lineWidth = 1.5;
            ctx.stroke();
        }
    }

    // ------------------------------------------------------------------ canvas: anatomical cells
    const RADIAL = {
        nucleus: [0.08, 0.30],
        mitochondrion: [0.46, 0.72],
        cytoplasm: [0.42, 0.79],
        surface: [0.89, 1.01],
        secreted: [1.11, 1.24],
    };
    const ZONE_LABELS = {
        nucleus: 'Nucleus',
        mitochondrion: 'Mitochondria',
        cytoplasm: 'Cytoplasm',
        surface: 'Plasma membrane',
        secreted: 'Secreted / extracellular',
    };

    function makeCellOrb(g) {
        const h = hashString(String(g.gene));
        const band = RADIAL[g.location] || RADIAL.cytoplasm;
        return {
            deg: g,
            angle: ((h % 3600) / 3600) * Math.PI * 2,
            radialNorm: band[0] + (((h >>> 12) % 1000) / 1000) * (band[1] - band[0]),
            phase: (h % 628) / 100,
            radius: Math.max(4.4, Math.min(11.5, 4.4 + Math.abs(num(g.lfc) || 0) * 3.1)),
            screenX: 0,
            screenY: 0,
        };
    }
    function orbFor(gene) { return state.cellOrbs.find((o) => o.deg.gene === gene); }
    function spawnBridgeOrb(g) {
        const h = hashString(String(g.gene));
        state.flyingOrbs.push({ deg: g, progress: 0, speed: 0.018 + ((h % 100) / 100) * 0.014, arcOffset: (((h >>> 8) % 100) / 100 - 0.5) * 76 });
    }

    function traceWobblyCircle(ctx, cx, cy, baseR, t, seed, amp) {
        ctx.beginPath();
        for (let i = 0; i <= 72; i++) {
            const a = (i / 72) * Math.PI * 2;
            const r = baseR
                + Math.sin(a * 3 + t * 0.9 + seed) * amp
                + Math.cos(a * 5 - t * 0.65 + seed * 1.7) * (amp * 0.5)
                + Math.sin(a * 2 + t * 0.4 + seed * 0.6) * (amp * 0.35);
            const x = cx + Math.cos(a) * r, y = cy + Math.sin(a) * r;
            if (i === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
        }
        ctx.closePath();
    }

    function drawMitochondrion(ctx, x, y, rx, ry, angle, strokeCol, fillCol, glow) {
        ctx.save();
        ctx.translate(x, y);
        ctx.rotate(angle);
        // Outer capsule
        ctx.beginPath();
        ctx.ellipse(0, 0, rx, ry, 0, 0, Math.PI * 2);
        ctx.fillStyle = fillCol;
        ctx.fill();
        ctx.strokeStyle = strokeCol;
        ctx.lineWidth = glow ? 1.5 : 1.05;
        ctx.stroke();
        // Inner cristae folds
        ctx.beginPath();
        const segs = 4;
        for (let i = 0; i <= segs; i++) {
            const px = -rx * 0.65 + (i / segs) * rx * 1.3;
            const py = (i % 2 === 0 ? -1 : 1) * ry * 0.46;
            if (i === 0) ctx.moveTo(px, py); else ctx.lineTo(px, py);
        }
        ctx.strokeStyle = strokeCol;
        ctx.globalAlpha = glow ? 0.85 : 0.55;
        ctx.lineWidth = 0.85;
        ctx.stroke();
        ctx.restore();
    }

    function drawYReceptor(ctx, x, y, angle, len, col, lw) {
        ctx.save();
        ctx.translate(x, y);
        ctx.rotate(angle);
        ctx.strokeStyle = col;
        ctx.lineWidth = lw || 1.25;
        ctx.lineCap = 'round';
        ctx.beginPath();
        ctx.moveTo(0, 0);
        ctx.lineTo(len * 0.65, 0);
        ctx.moveTo(len * 0.65, 0);
        ctx.lineTo(len, -len * 0.42);
        ctx.moveTo(len * 0.65, 0);
        ctx.lineTo(len, len * 0.42);
        ctx.stroke();
        ctx.restore();
    }

    function drawChromatinFloral(ctx, cx, cy, nucR, t, strokeCol) {
        ctx.save();
        ctx.translate(cx, cy);
        ctx.rotate(t * 0.06);
        ctx.strokeStyle = strokeCol;
        ctx.lineWidth = 1.05;
        // Outer 5-petal chromatin loop
        ctx.beginPath();
        for (let i = 0; i <= 120; i++) {
            const a = (i / 120) * Math.PI * 2;
            const r = nucR * (0.28 + 0.44 * Math.abs(Math.sin(a * 2.5)));
            const px = Math.cos(a) * r, py = Math.sin(a) * r;
            if (i === 0) ctx.moveTo(px, py); else ctx.lineTo(px, py);
        }
        ctx.closePath();
        ctx.stroke();
        // Inner counter-rotated 3-petal ribbon
        ctx.rotate(-t * 0.09 + 0.5);
        ctx.globalAlpha *= 0.65;
        ctx.beginPath();
        for (let i = 0; i <= 90; i++) {
            const a = (i / 90) * Math.PI * 2;
            const r = nucR * (0.18 + 0.36 * Math.abs(Math.cos(a * 1.5)));
            const px = Math.cos(a) * r, py = Math.sin(a) * r;
            if (i === 0) ctx.moveTo(px, py); else ctx.lineTo(px, py);
        }
        ctx.closePath();
        ctx.stroke();
        ctx.restore();
    }

    function drawConstellationCorner(ctx, w, h, isLight) {
        ctx.save();
        const pts = [
            [w - 190, 12], [w - 132, 34], [w - 78, 16], [w - 28, 44],
            [w - 156, 62], [w - 94, 58], [w - 42, 82],
        ];
        const edges = [[0, 1], [1, 2], [2, 3], [0, 4], [1, 4], [1, 5], [2, 5], [3, 5], [3, 6], [5, 6]];
        ctx.strokeStyle = isLight ? 'rgba(15,23,42,0.06)' : 'rgba(148,163,184,0.10)';
        ctx.lineWidth = 0.8;
        edges.forEach(([i, j]) => {
            ctx.beginPath();
            ctx.moveTo(pts[i][0], pts[i][1]);
            ctx.lineTo(pts[j][0], pts[j][1]);
            ctx.stroke();
        });
        ctx.fillStyle = isLight ? 'rgba(15,23,42,0.10)' : 'rgba(148,163,184,0.18)';
        pts.forEach(([px, py]) => {
            ctx.beginPath();
            ctx.arc(px, py, 1.5, 0, Math.PI * 2);
            ctx.fill();
        });
        ctx.restore();
    }

    function drawScalePill(ctx, x, y, text, isLight, highlight) {
        ctx.save();
        ctx.font = '600 9px ui-monospace, SFMono-Regular, monospace';
        const tw = ctx.measureText(text).width;
        const pw = tw + 10, ph = 15;
        drawRoundRect(ctx, x - pw / 2, y - ph / 2, pw, ph, 999);
        ctx.fillStyle = isLight ? 'rgba(255,255,255,0.92)' : 'rgba(11,17,30,0.92)';
        ctx.fill();
        ctx.strokeStyle = highlight || (isLight ? 'rgba(15,23,42,0.22)' : 'rgba(148,163,184,0.34)');
        ctx.lineWidth = 0.9;
        ctx.stroke();
        ctx.fillStyle = isLight ? '#334155' : '#cbd5e1';
        ctx.textAlign = 'center';
        ctx.textBaseline = 'middle';
        ctx.fillText(text, x, y + 0.5);
        ctx.restore();
    }

    function drawCellCore(ctx, cx, cy, radius, t, opts) {
        const isLight = state.theme === 'light';
        const perturbed = !!opts.perturbed;
        const activeZone = opts.activeZone || null;
        const seed = perturbed ? 2.1 : 0.4;
        const amp = perturbed ? 1.8 : 1.4;

        const pal = perturbed
            ? {
                halo: isLight ? 'rgba(13,148,136,0.10)' : 'rgba(20,184,166,0.18)',
                outerStroke: isLight ? '#0d9488' : '#2dd4bf',
                innerStroke: isLight ? 'rgba(13,148,136,0.38)' : 'rgba(45,212,191,0.42)',
                cytoCenter: isLight ? 'rgba(20,184,166,0.10)' : 'rgba(13,44,58,0.82)',
                cytoEdge: isLight ? 'rgba(15,23,42,0.04)' : 'rgba(8,18,34,0.90)',
                mesh: isLight ? 'rgba(13,148,136,0.16)' : 'rgba(45,212,191,0.18)',
                nucStroke: isLight ? 'rgba(13,148,136,0.75)' : 'rgba(153,246,228,0.78)',
                chromatin: isLight ? 'rgba(13,148,136,0.46)' : 'rgba(94,234,212,0.46)',
                recUp: isLight ? 'rgba(13,148,136,0.62)' : 'rgba(45,212,191,0.68)',
                recDown: isLight ? 'rgba(225,29,72,0.72)' : 'rgba(244,63,94,0.82)',
            }
            : {
                halo: isLight ? 'rgba(14,165,233,0.09)' : 'rgba(56,189,248,0.14)',
                outerStroke: isLight ? '#0284c7' : '#38bdf8',
                innerStroke: isLight ? 'rgba(2,132,199,0.30)' : 'rgba(125,211,252,0.34)',
                cytoCenter: isLight ? 'rgba(56,189,248,0.09)' : 'rgba(13,34,56,0.78)',
                cytoEdge: isLight ? 'rgba(15,23,42,0.03)' : 'rgba(8,15,28,0.88)',
                mesh: isLight ? 'rgba(2,132,199,0.14)' : 'rgba(125,211,252,0.14)',
                nucStroke: isLight ? 'rgba(2,132,199,0.62)' : 'rgba(125,211,252,0.64)',
                chromatin: isLight ? 'rgba(2,132,199,0.38)' : 'rgba(125,211,252,0.38)',
                recUp: isLight ? 'rgba(2,132,199,0.48)' : 'rgba(125,211,252,0.50)',
                recDown: isLight ? 'rgba(2,132,199,0.48)' : 'rgba(125,211,252,0.50)',
            };

        // 1. Ambient soft bio-glow
        const aura = ctx.createRadialGradient(cx, cy, radius * 0.5, cx, cy, radius * 1.28);
        aura.addColorStop(0, pal.halo);
        aura.addColorStop(1, 'rgba(0,0,0,0)');
        ctx.beginPath();
        ctx.arc(cx, cy, radius * 1.28, 0, Math.PI * 2);
        ctx.fillStyle = aura;
        ctx.fill();

        // 2. Outer plasma membrane & cytoplasm body
        traceWobblyCircle(ctx, cx, cy, radius, t, seed, amp);
        const cytoGrad = ctx.createRadialGradient(cx, cy, radius * 0.1, cx, cy, radius);
        cytoGrad.addColorStop(0, pal.cytoCenter);
        cytoGrad.addColorStop(1, pal.cytoEdge);
        ctx.fillStyle = cytoGrad;
        ctx.fill();

        // Glowing double-bilayer plasma membrane
        ctx.save();
        if (!isLight) {
            ctx.shadowColor = pal.outerStroke;
            ctx.shadowBlur = activeZone === 'surface' ? 14 : 8;
        }
        ctx.strokeStyle = activeZone === 'surface' ? '#99f6e4' : pal.outerStroke;
        ctx.lineWidth = activeZone === 'surface' ? 2.8 : 2.1;
        ctx.stroke();
        ctx.shadowBlur = 0;
        traceWobblyCircle(ctx, cx, cy, radius - 4.2, t, seed, amp * 0.85);
        ctx.strokeStyle = pal.innerStroke;
        ctx.lineWidth = 1.05;
        ctx.stroke();
        ctx.restore();

        // 3. Transmembrane Y-receptors sticking out of the plasma membrane
        const yCount = perturbed ? 14 : 10;
        for (let i = 0; i < yCount; i++) {
            const a = (i / yCount) * Math.PI * 2 + 0.18;
            const wobble = Math.sin(a * 3 + t * 0.9 + seed) * amp
                + Math.cos(a * 5 - t * 0.65 + seed * 1.7) * (amp * 0.5)
                + Math.sin(a * 2 + t * 0.4 + seed * 0.6) * (amp * 0.35);
            const rBase = radius + wobble - 0.5;
            const isLower = perturbed && a > 0.45 && a < 2.1;
            const col = activeZone === 'surface'
                ? '#5eead4'
                : (isLower && state.result ? pal.recDown : pal.recUp);
            drawYReceptor(ctx, cx + Math.cos(a) * rBase, cy + Math.sin(a) * rBase, a, isLower && state.result ? 8.5 : 6.2, col, isLower && state.result ? 1.5 : 1.1);
        }

        // 4. Internal cytoskeletal radial web + concentric arcs + junction dots
        ctx.save();
        ctx.strokeStyle = pal.mesh;
        ctx.lineWidth = 0.85;
        const nucR = radius * 0.38;
        const spokes = 8;
        for (let i = 0; i < spokes; i++) {
            const a = (i / spokes) * Math.PI * 2 + 0.28;
            const r0 = nucR + 3, r1 = radius - 6;
            const midR = (r0 + r1) * 0.5;
            const bend = (i % 2 === 0 ? 1 : -1) * 0.14;
            ctx.beginPath();
            ctx.moveTo(cx + Math.cos(a) * r0, cy + Math.sin(a) * r0);
            ctx.quadraticCurveTo(
                cx + Math.cos(a + bend) * midR,
                cy + Math.sin(a + bend) * midR,
                cx + Math.cos(a) * r1,
                cy + Math.sin(a) * r1
            );
            ctx.stroke();
            // Tiny cytoskeletal junction node
            ctx.beginPath();
            ctx.arc(cx + Math.cos(a + bend * 0.5) * midR, cy + Math.sin(a + bend * 0.5) * midR, 1.3, 0, Math.PI * 2);
            ctx.fillStyle = pal.innerStroke;
            ctx.fill();
        }
        // Faint concentric intracellular guide ring
        ctx.beginPath();
        ctx.arc(cx, cy, radius * 0.67, 0, Math.PI * 2);
        ctx.setLineDash([2, 5]);
        ctx.stroke();
        ctx.setLineDash([]);
        ctx.restore();

        // 5. Subtle Mitochondria capsules (highlighted when 'mitochondrion' zone active)
        const mitoGlow = perturbed && activeZone === 'mitochondrion';
        const mitoAngles = perturbed ? [2.35, 3.85, 5.45] : [2.1, 4.1];
        mitoAngles.forEach((ang, idx) => {
            const dist = radius * (0.64 + (idx % 2) * 0.08);
            const mx = cx + Math.cos(ang) * dist;
            const my = cy + Math.sin(ang) * dist;
            drawMitochondrion(
                ctx, mx, my,
                Math.max(5.5, radius * 0.115),
                Math.max(2.8, radius * 0.056),
                ang + Math.PI * 0.42,
                mitoGlow ? '#fbbf24' : (isLight ? 'rgba(217,119,6,0.34)' : 'rgba(251,191,36,0.26)'),
                mitoGlow ? 'rgba(251,191,36,0.22)' : 'rgba(245,158,11,0.06)',
                mitoGlow
            );
        });

        // 6. Active cytoplasm / secreted zone highlight
        if (perturbed && activeZone === 'cytoplasm') {
            ctx.save();
            ctx.beginPath();
            ctx.arc(cx, cy, radius * 0.67, 0, Math.PI * 2);
            ctx.strokeStyle = 'rgba(45,212,191,0.28)';
            ctx.lineWidth = radius * 0.36;
            ctx.stroke();
            ctx.restore();
        }

        // 7. Dashed Nuclear Envelope + Floral Chromatin Ribbon (matches CellGemma Space!)
        ctx.save();
        ctx.beginPath();
        ctx.arc(cx, cy, nucR, 0, Math.PI * 2);
        ctx.fillStyle = isLight ? 'rgba(13,148,136,0.07)' : 'rgba(10,28,44,0.72)';
        ctx.fill();
        ctx.strokeStyle = (perturbed && activeZone === 'nucleus') ? '#5eead4' : pal.nucStroke;
        ctx.lineWidth = (perturbed && activeZone === 'nucleus') ? 2.2 : 1.5;
        ctx.setLineDash([7, 4]);
        ctx.stroke();
        ctx.setLineDash([]);
        // Subtle inner ring
        ctx.beginPath();
        ctx.arc(cx, cy, nucR * 0.88, 0, Math.PI * 2);
        ctx.strokeStyle = pal.mesh;
        ctx.lineWidth = 0.7;
        ctx.stroke();
        drawChromatinFloral(ctx, cx, cy, nucR * 0.88, t, pal.chromatin);
        ctx.restore();

        // 8. Calm baseline expression dots on Untreated cell
        if (!perturbed) {
            ctx.save();
            for (let i = 0; i < 10; i++) {
                const a = i * 2.39996 + Math.sin(t * 0.4 + i) * 0.05;
                const dist = radius * (0.15 + ((i * 37) % 68) / 100);
                const pulse = 0.45 + 0.35 * (0.5 + 0.5 * Math.sin(t * 1.4 + i * 1.1));
                ctx.beginPath();
                ctx.arc(cx + Math.cos(a) * dist, cy + Math.sin(a) * dist, 2.2, 0, Math.PI * 2);
                ctx.fillStyle = isLight ? `rgba(2,132,199,${pulse.toFixed(2)})` : `rgba(125,211,252,${pulse.toFixed(2)})`;
                ctx.fill();
            }
            ctx.restore();
        }
    }

    function drawCurvedArrow(ctx, x1, y1, cx1, cy1, x2, y2, color, t, active) {
        ctx.save();
        ctx.strokeStyle = color;
        ctx.lineWidth = active ? 2.4 : 1.9;
        ctx.lineCap = 'round';
        ctx.beginPath();
        ctx.moveTo(x1, y1);
        ctx.quadraticCurveTo(cx1, cy1, x2, y2);
        ctx.stroke();

        // Travelling light pulse along quadratic curve
        const p = (t * (active ? 0.8 : 0.28)) % 1;
        const omt = 1 - p;
        const px = omt * omt * x1 + 2 * omt * p * cx1 + p * p * x2;
        const py = omt * omt * y1 + 2 * omt * p * cy1 + p * p * y2;
        ctx.globalAlpha = Math.sin(p * Math.PI) * (active ? 0.95 : 0.65);
        ctx.beginPath();
        ctx.arc(px, py, active ? 3.2 : 2.3, 0, Math.PI * 2);
        ctx.fillStyle = color;
        ctx.fill();
        ctx.globalAlpha = 1;

        // Crisp filled arrowhead tangent to curve end
        const tx = x2 - cx1, ty = y2 - cy1;
        const ang = Math.atan2(ty, tx);
        const hl = 7.5;
        ctx.fillStyle = color;
        ctx.beginPath();
        ctx.moveTo(x2, y2);
        ctx.lineTo(x2 - hl * Math.cos(ang - 0.42), y2 - hl * Math.sin(ang - 0.42));
        ctx.lineTo(x2 - hl * Math.cos(ang + 0.42), y2 - hl * Math.sin(ang + 0.42));
        ctx.closePath();
        ctx.fill();
        ctx.restore();
    }

    function pctToBarNorm(pct, isUp) {
        const mag = Math.abs(num(pct) || 0);
        if (isUp) {
            // +50% -> 0.40, +150% -> 0.88 (matches Space concentric arcs)
            if (mag <= 50) return Math.max(0.10, (mag / 50) * 0.40);
            if (mag <= 150) return 0.40 + ((mag - 50) / 100) * 0.48;
            return Math.min(1.04, 0.88 + Math.log1p((mag - 150) / 150) * 0.16);
        }
        // -33% -> 0.40, -60% -> 0.88 (matches Space concentric arcs)
        if (mag <= 33) return Math.max(0.10, (mag / 33) * 0.40);
        if (mag <= 60) return 0.40 + ((mag - 33) / 27) * 0.48;
        return Math.min(1.04, 0.88 + Math.min(1, (mag - 60) / 40) * 0.16);
    }

    function drawRadialPillBar(ctx, cx, cy, baseR, length, angle, barW, isUp, isSelected, isLight) {
        ctx.save();
        ctx.translate(cx, cy);
        ctx.rotate(angle);

        // Crisp white tick mark on Base ring
        ctx.strokeStyle = isLight ? 'rgba(15,23,42,0.55)' : 'rgba(241,245,249,0.85)';
        ctx.lineWidth = 1.6;
        ctx.beginPath();
        ctx.moveTo(baseR, -barW * 0.65);
        ctx.lineTo(baseR, barW * 0.65);
        ctx.stroke();

        // Rounded glowing radial bar extending outward along +X
        const x0 = baseR + 2;
        const barLen = Math.max(6, length);
        const grad = ctx.createLinearGradient(x0, 0, x0 + barLen, 0);
        if (isUp) {
            grad.addColorStop(0, '#059669');
            grad.addColorStop(0.55, '#10b981');
            grad.addColorStop(1, '#34d399');
        } else {
            grad.addColorStop(0, '#be123c');
            grad.addColorStop(0.55, '#f43f5e');
            grad.addColorStop(1, '#fb7185');
        }
        if (!isLight) {
            ctx.shadowColor = isUp ? 'rgba(16,185,129,0.55)' : 'rgba(244,63,94,0.55)';
            ctx.shadowBlur = isSelected ? 12 : 6;
        }
        drawRoundRect(ctx, x0, -barW / 2, barLen, barW, barW / 2);
        ctx.fillStyle = grad;
        ctx.fill();
        ctx.shadowBlur = 0;

        // Crisp specular rim
        ctx.strokeStyle = isSelected
            ? (isLight ? '#0f172a' : '#ffffff')
            : (isUp ? 'rgba(167,243,208,0.55)' : 'rgba(254,205,211,0.55)');
        ctx.lineWidth = isSelected ? 1.5 : 0.75;
        ctx.stroke();
        ctx.restore();
    }

    function drawCalloutCard(ctx, tipX, tipY, cardX, cardY, g, isUp, isSelected, isLight) {
        const arrow = isUp ? '↑' : '↓';
        const pct = num(g.pct_change);
        const pctTxt = pct != null ? `${pct >= 0 ? '+' : '−'}${Math.abs(pct).toFixed(1)}%` : signed(g.lfc);
        const geneTxt = g.gene;
        const accent = isUp ? '#10b981' : '#f43f5e';
        const borderCol = isSelected
            ? (isLight ? '#0f172a' : '#f8fafc')
            : (isUp ? 'rgba(16,185,129,0.55)' : 'rgba(244,63,94,0.55)');

        ctx.save();
        ctx.font = '700 10.5px ui-monospace, SFMono-Regular, monospace';
        const wGene = ctx.measureText(`${arrow} ${geneTxt}`).width;
        const wPct = ctx.measureText(pctTxt).width;
        const pw = Math.max(128, wGene + wPct + 26);
        const ph = 24;
        const cyCard = cardY;
        const boxX = cardX;
        const boxY = cyCard - ph / 2;

        // Horizontal leader line from radial bar tip to pill card
        ctx.strokeStyle = accent;
        ctx.lineWidth = isSelected ? 1.8 : 1.2;
        ctx.beginPath();
        ctx.moveTo(tipX, tipY);
        if (Math.abs(cyCard - tipY) > 2) {
            const bendX = tipX + Math.min(18, Math.max(8, (boxX - tipX) * 0.35));
            ctx.lineTo(bendX, cyCard);
        }
        ctx.lineTo(boxX, cyCard);
        ctx.stroke();

        // Small glowing anchor dot at tip
        ctx.beginPath();
        ctx.arc(tipX, tipY, 2.2, 0, Math.PI * 2);
        ctx.fillStyle = accent;
        ctx.fill();

        // Pill card backdrop
        drawRoundRect(ctx, boxX, boxY, pw, ph, 7);
        ctx.fillStyle = isLight ? 'rgba(255,255,255,0.94)' : 'rgba(12,18,32,0.92)';
        ctx.fill();
        ctx.strokeStyle = borderCol;
        ctx.lineWidth = isSelected ? 1.4 : 1.0;
        ctx.stroke();

        // Arrow + Gene symbol (left) and % shift (right)
        ctx.textBaseline = 'middle';
        ctx.textAlign = 'left';
        ctx.fillStyle = accent;
        ctx.fillText(arrow, boxX + 8, cyCard + 0.5);
        ctx.fillStyle = isLight ? '#0f172a' : '#f1f5f9';
        ctx.fillText(geneTxt, boxX + 20, cyCard + 0.5);
        ctx.textAlign = 'right';
        ctx.fillStyle = isUp ? (isLight ? '#059669' : '#34d399') : (isLight ? '#e11d48' : '#fb7185');
        ctx.fillText(pctTxt, boxX + pw - 8, cyCard + 0.5);
        ctx.restore();

        return { x1: boxX, y1: boxY, x2: boxX + pw, y2: boxY + ph };
    }

    function drawHeroFrame() {
        const canvas = $('cg-hero-canvas');
        const rect = canvas.getBoundingClientRect();
        const dpr = Math.min(window.devicePixelRatio || 1, 2);
        const w = Math.max(360, Math.floor(rect.width)), h = Math.max(260, Math.floor(rect.height));
        if (canvas.width !== Math.floor(w * dpr) || canvas.height !== Math.floor(h * dpr)) {
            canvas.width = Math.floor(w * dpr);
            canvas.height = Math.floor(h * dpr);
        }
        const ctx = canvas.getContext('2d');
        ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
        ctx.clearRect(0, 0, w, h);
        const isLight = state.theme === 'light';
        state.t += 0.016;

        // Subtle geometric constellation accent in top-right (Space aesthetic)
        drawConstellationCorner(ctx, w, h, isLight);

        // Layout coordinates tuned so Untreated cell, Perturbation medallion, Predicted radial cell,
        // concentric % arcs, and right-side horizontal callouts fit cleanly with zero overlap.
        const cy = h * 0.49;
        const predR = Math.max(46, Math.min(h * 0.172, w * 0.068, 60));
        const baseR = predR + 8;
        const barMax = Math.max(42, Math.min(predR * 0.94, 56));
        const outerR = baseR + barMax;
        const untreatedR = Math.round(predR * 0.88);
        const haloR = Math.round(Math.max(34, Math.min(46, predR * 0.76)));

        const wide = w >= 720;
        const leftX = wide ? w * 0.115 : w * 0.13;
        const midX = wide ? w * 0.305 : w * 0.33;
        const rightX = wide ? Math.min(w * 0.605, w - outerR - 176) : w * 0.68;

        const focusGene = state.hoveredGene || state.pinnedGene;
        const activeGeneName = (focusGene && focusGene.gene) || null;
        const activeZone = state.hoveredZone || state.pinnedZone || (focusGene && focusGene.location) || null;

        // Connector: Untreated cell -> Perturbation medallion
        drawCurvedArrow(
            ctx,
            leftX + untreatedR + 10, cy,
            (leftX + untreatedR + midX - haloR) * 0.5, cy,
            midX - haloR - 7, cy,
            isLight ? 'rgba(2,132,199,0.55)' : 'rgba(56,189,248,0.62)',
            state.t, state.running
        );

        // Dual curved emerald (up) & coral (down) arrows: Perturbation -> Predicted Single Cell
        const arrowStartX = midX + haloR + 8;
        const arrowEndX = rightX - baseR - 42;
        const arrowMidX = (arrowStartX + arrowEndX) * 0.5;
        drawCurvedArrow(
            ctx,
            arrowStartX, cy - 12,
            arrowMidX, cy - 26,
            arrowEndX, cy - 24,
            '#10b981',
            state.t, state.running
        );
        drawCurvedArrow(
            ctx,
            arrowStartX, cy + 12,
            arrowMidX, cy + 26,
            arrowEndX, cy + 24,
            '#f43f5e',
            state.t + 0.5, state.running
        );

        // Central perturbation glass medallion
        ctx.save();
        if (state.running) {
            const pulseR = haloR + 6 + Math.sin(state.t * 4) * 4;
            ctx.beginPath();
            ctx.arc(midX, cy, pulseR, 0, Math.PI * 2);
            ctx.strokeStyle = 'rgba(20,184,166,0.38)';
            ctx.lineWidth = 2;
            ctx.stroke();
        }
        const lensGrad = ctx.createRadialGradient(midX - haloR * 0.25, cy - haloR * 0.25, haloR * 0.1, midX, cy, haloR);
        lensGrad.addColorStop(0, isLight ? 'rgba(255,255,255,0.96)' : 'rgba(20,31,52,0.94)');
        lensGrad.addColorStop(1, isLight ? 'rgba(241,245,249,0.92)' : 'rgba(9,14,26,0.92)');
        ctx.beginPath();
        ctx.arc(midX, cy, haloR, 0, Math.PI * 2);
        ctx.fillStyle = lensGrad;
        ctx.fill();
        ctx.strokeStyle = state.running ? '#2dd4bf' : 'rgba(20,184,166,0.52)';
        ctx.lineWidth = 1.5;
        ctx.stroke();
        ctx.beginPath();
        ctx.arc(midX, cy, haloR - 4.5, 0, Math.PI * 2);
        ctx.strokeStyle = isLight ? 'rgba(13,148,136,0.16)' : 'rgba(94,234,212,0.16)';
        ctx.setLineDash([2, 5]);
        ctx.lineWidth = 1;
        ctx.stroke();
        ctx.setLineDash([]);
        ctx.restore();

        draw3DPerturbation(
            ctx, midX, cy, haloR * 0.80,
            0.34 + Math.sin(state.t * 0.55) * 0.18,
            state.t * 0.52,
            isLight,
            { style: state.molStyle, showLabels: state.molShowLabels && haloR >= 42, compact: true }
        );

        // Untreated single cell (left)
        drawCellCore(ctx, leftX, cy, untreatedR, state.t, { perturbed: false });

        // -------------------------------------------------------------- Predicted Single Cell (Space-style!)
        // 1. Concentric dashed % reference arcs (+50%, +150%, Base, -33%, -60%)
        const rMid = baseR + barMax * 0.40;
        const rHi = baseR + barMax * 0.88;
        ctx.save();
        // Base dashed circle
        ctx.beginPath();
        ctx.arc(rightX, cy, baseR, 0, Math.PI * 2);
        ctx.setLineDash([3, 4]);
        ctx.strokeStyle = isLight ? 'rgba(15,23,42,0.22)' : 'rgba(148,163,184,0.34)';
        ctx.lineWidth = 1.05;
        ctx.stroke();

        // Upper +50% and +150% reference arcs
        ctx.strokeStyle = isLight ? 'rgba(16,185,129,0.26)' : 'rgba(148,163,184,0.24)';
        ctx.beginPath();
        ctx.arc(rightX, cy, rMid, -Math.PI * 0.82, -Math.PI * 0.10);
        ctx.stroke();
        ctx.strokeStyle = isLight ? 'rgba(16,185,129,0.16)' : 'rgba(148,163,184,0.15)';
        ctx.beginPath();
        ctx.arc(rightX, cy, rHi, -Math.PI * 0.80, -Math.PI * 0.12);
        ctx.stroke();

        // Lower -33% and -60% reference arcs
        ctx.strokeStyle = isLight ? 'rgba(244,63,94,0.24)' : 'rgba(148,163,184,0.24)';
        ctx.beginPath();
        ctx.arc(rightX, cy, rMid, Math.PI * 0.10, Math.PI * 0.82);
        ctx.stroke();
        ctx.strokeStyle = isLight ? 'rgba(244,63,94,0.16)' : 'rgba(148,163,184,0.15)';
        ctx.beginPath();
        ctx.arc(rightX, cy, rHi, Math.PI * 0.12, Math.PI * 0.80);
        ctx.stroke();

        // Secreted zone outer halo when user hovers Secreted zone
        if (activeZone === 'secreted') {
            ctx.beginPath();
            ctx.arc(rightX, cy, predR * 1.18, 0, Math.PI * 2);
            ctx.strokeStyle = 'rgba(45,212,191,0.78)';
            ctx.lineWidth = 1.6;
            ctx.stroke();
        }
        ctx.setLineDash([]);
        ctx.restore();

        // Reference scale pill labels (left side of Predicted cell)
        drawScalePill(ctx, rightX - baseR - 6, cy, 'Base', isLight, 'rgba(45,212,191,0.45)');
        drawScalePill(ctx, rightX + Math.cos(-Math.PI * 0.82) * rMid - 14, cy + Math.sin(-Math.PI * 0.82) * rMid, '+50%', isLight);
        drawScalePill(ctx, rightX + Math.cos(-Math.PI * 0.78) * rHi - 16, cy + Math.sin(-Math.PI * 0.78) * rHi, '+150%', isLight);
        drawScalePill(ctx, rightX + Math.cos(Math.PI * 0.82) * rMid - 14, cy + Math.sin(Math.PI * 0.82) * rMid, '−33%', isLight);
        drawScalePill(ctx, rightX + Math.cos(Math.PI * 0.78) * rHi - 16, cy + Math.sin(Math.PI * 0.78) * rHi, '−60%', isLight);

        // 2. Predicted single cell core (double membrane, Y-receptors, cytoskeletal web, floral nucleus)
        drawCellCore(ctx, rightX, cy, predR, state.t, { perturbed: true, activeZone });

        // 3. Radial Expression Shift Bars + Right-side Horizontal Callouts
        const r = state.result;
        const radialHits = [];
        const barW = Math.max(5.5, Math.min(7.5, predR * 0.12));

        if (r && ((r.up_degs || []).length || (r.down_degs || []).length)) {
            // Up to 7 strongest up genes on upper arc; arrange so strongest 2 are rightmost for horizontal callouts!
            const upTop = (r.up_degs || []).slice().sort((a, b) => Math.abs(num(b.pct_change) || num(b.lfc) || 0) - Math.abs(num(a.pct_change) || num(a.lfc) || 0)).slice(0, 7);
            // Reverse so index 0..n-1 sweeps from upper-left (-128 deg) to upper-right (-28 deg), putting top 2 at rightmost angles!
            const upOrdered = upTop.slice().reverse();
            const upSlots = upOrdered.length;
            const upCallouts = [];

            upOrdered.forEach((g, idx) => {
                const frac = upSlots === 1 ? 0.75 : idx / (upSlots - 1);
                const angle = (-126 + frac * 98) * (Math.PI / 180);
                const len = pctToBarNorm(g.pct_change != null ? g.pct_change : (Math.exp(num(g.lfc) || 0) - 1) * 100, true) * barMax;
                const sel = activeGeneName === g.gene;
                drawRadialPillBar(ctx, rightX, cy, baseR, len, angle, barW, true, sel, isLight);

                const tipR = baseR + 2 + len;
                const tipX = rightX + Math.cos(angle) * tipR;
                const tipY = cy + Math.sin(angle) * tipR;
                const midBarR = baseR + 2 + len * 0.5;
                radialHits.push({
                    deg: g,
                    x: rightX + Math.cos(angle) * midBarR,
                    y: cy + Math.sin(angle) * midBarR,
                    tipX, tipY,
                    hitR: Math.max(12, len * 0.55),
                });
                if (idx >= upSlots - 2) upCallouts.push({ deg: g, tipX, tipY });
            });

            // Up to 7 strongest down genes on lower arc; strongest 2 at rightmost lower angles (+28 deg .. +50 deg)
            const downTop = (r.down_degs || []).slice().sort((a, b) => Math.abs(num(b.pct_change) || num(b.lfc) || 0) - Math.abs(num(a.pct_change) || num(a.lfc) || 0)).slice(0, 7);
            const downOrdered = downTop.slice().reverse();
            const downSlots = downOrdered.length;
            const downCallouts = [];

            downOrdered.forEach((g, idx) => {
                const frac = downSlots === 1 ? 0.75 : idx / (downSlots - 1);
                const angle = (126 - frac * 98) * (Math.PI / 180);
                const len = pctToBarNorm(g.pct_change != null ? g.pct_change : (Math.exp(num(g.lfc) || 0) - 1) * 100, false) * barMax;
                const sel = activeGeneName === g.gene;
                drawRadialPillBar(ctx, rightX, cy, baseR, len, angle, barW, false, sel, isLight);

                const tipR = baseR + 2 + len;
                const tipX = rightX + Math.cos(angle) * tipR;
                const tipY = cy + Math.sin(angle) * tipR;
                const midBarR = baseR + 2 + len * 0.5;
                radialHits.push({
                    deg: g,
                    x: rightX + Math.cos(angle) * midBarR,
                    y: cy + Math.sin(angle) * midBarR,
                    tipX, tipY,
                    hitR: Math.max(12, len * 0.55),
                });
                if (idx >= downSlots - 2) downCallouts.push({ deg: g, tipX, tipY });
            });

            // Draw right-side horizontal callout cards when width allows
            if (wide) {
                const cardX = Math.min(w - 148, rightX + outerR + 18);
                // Sort upCallouts top-to-bottom by tipY, ensure >= 28px vertical spacing
                upCallouts.sort((a, b) => a.tipY - b.tipY);
                let prevY = 44;
                upCallouts.forEach((c) => {
                    const cyCard = Math.max(prevY, Math.min(cy - 22, c.tipY));
                    prevY = cyCard + 30;
                    const box = drawCalloutCard(ctx, c.tipX, c.tipY, cardX, cyCard, c.deg, true, activeGeneName === c.deg.gene, isLight);
                    radialHits.push({ deg: c.deg, box, tipX: box.x1, tipY: cyCard });
                });
                // Sort downCallouts top-to-bottom by tipY, ensure >= 28px vertical spacing
                downCallouts.sort((a, b) => a.tipY - b.tipY);
                let prevDY = cy + 24;
                downCallouts.forEach((c) => {
                    const cyCard = Math.max(prevDY, Math.min(h - 52, c.tipY));
                    prevDY = cyCard + 30;
                    const box = drawCalloutCard(ctx, c.tipX, c.tipY, cardX, cyCard, c.deg, false, activeGeneName === c.deg.gene, isLight);
                    radialHits.push({ deg: c.deg, box, tipX: box.x1, tipY: cyCard });
                });
            }
        } else {
            // Subtle ghosted preview radial ticks before prediction runs so the Space layout is immediately legible
            ctx.save();
            ctx.globalAlpha = isLight ? 0.28 : 0.22;
            const ghostAnglesUp = [-122, -104, -86, -68, -50, -32];
            const ghostLens = [0.22, 0.36, 0.48, 0.30, 0.54, 0.42];
            ghostAnglesUp.forEach((deg, i) => {
                const a = deg * (Math.PI / 180);
                const len = barMax * ghostLens[i] * (0.92 + 0.08 * Math.sin(state.t * 1.4 + i));
                drawRadialPillBar(ctx, rightX, cy, baseR, len, a, barW * 0.85, true, false, isLight);
            });
            ghostAnglesUp.forEach((deg, i) => {
                const a = -deg * (Math.PI / 180);
                const len = barMax * ghostLens[(i + 2) % ghostLens.length] * (0.92 + 0.08 * Math.cos(state.t * 1.3 + i));
                drawRadialPillBar(ctx, rightX, cy, baseR, len, a, barW * 0.85, false, false, isLight);
            });
            ctx.restore();
        }
        state.radialHits = radialHits;

        // 4. Flying bridge orbs right after a prediction completes
        for (let i = state.flyingOrbs.length - 1; i >= 0; i--) {
            const fo = state.flyingOrbs[i];
            fo.progress += fo.speed;
            if (fo.progress >= 1) { state.flyingOrbs.splice(i, 1); continue; }
            const p = fo.progress;
            const x = midX + (rightX - midX) * p;
            const y = cy + Math.sin(p * Math.PI) * fo.arcOffset;
            const up = fo.deg.direction !== 'down';
            const col = up ? '#10b981' : '#f43f5e';
            ctx.save();
            ctx.beginPath(); ctx.arc(x, y, 4.2, 0, Math.PI * 2); ctx.fillStyle = col; ctx.fill();
            ctx.strokeStyle = '#ffffff'; ctx.lineWidth = 1; ctx.stroke();
            ctx.font = '700 9px ui-monospace, monospace'; ctx.fillStyle = col; ctx.textAlign = 'center';
            ctx.fillText(`${up ? '+' : '−'}${fo.deg.gene}`, x, y - 8);
            ctx.restore();
        }

        // 5. Intracellular white-ringed expression orbs inside Predicted Single Cell (matches Space!)
        let hitGene = null;
        let hitAnchor = null;
        let bestDist = 18;

        // First check callout card boxes & radial bars
        for (let i = 0; i < radialHits.length; i++) {
            const rh = radialHits[i];
            if (rh.box) {
                if (state.mouseX >= rh.box.x1 && state.mouseX <= rh.box.x2 && state.mouseY >= rh.box.y1 && state.mouseY <= rh.box.y2) {
                    hitGene = rh.deg;
                    hitAnchor = { x: rh.tipX, y: rh.tipY };
                    bestDist = 0;
                    break;
                }
            } else {
                const d = Math.hypot(state.mouseX - rh.x, state.mouseY - rh.y);
                if (d < rh.hitR && d < bestDist) {
                    bestDist = d;
                    hitGene = rh.deg;
                    hitAnchor = { x: rh.tipX, y: rh.tipY };
                }
            }
        }

        const zoneFilter = state.hoveredZone || state.pinnedZone;
        const innerOrbs = state.cellOrbs.slice(0, 18);
        innerOrbs.forEach((orb) => {
            const a = orb.angle + Math.sin(state.t * 0.55 + orb.phase) * 0.03;
            const cappedNorm = Math.min(0.95, orb.radialNorm);
            orb.screenX = rightX + Math.cos(a) * predR * cappedNorm;
            orb.screenY = cy + Math.sin(a) * predR * cappedNorm;
            const dist = Math.hypot(state.mouseX - orb.screenX, state.mouseY - orb.screenY);
            if (dist < 11 && dist < bestDist) {
                bestDist = dist;
                hitGene = orb.deg;
                hitAnchor = { x: orb.screenX, y: orb.screenY };
            }
        });

        innerOrbs.forEach((orb) => {
            const up = orb.deg.direction !== 'down';
            const sel = activeGeneName === orb.deg.gene || (hitGene && hitGene.gene === orb.deg.gene);
            const inZone = !zoneFilter || orb.deg.location === zoneFilter;
            const rr = sel ? 6.0 : 4.2;
            ctx.save();
            ctx.globalAlpha = sel ? 1 : (activeGeneName ? 0.40 : (inZone ? 0.96 : 0.22));
            ctx.beginPath();
            ctx.arc(orb.screenX, orb.screenY, rr, 0, Math.PI * 2);
            ctx.fillStyle = up ? '#10b981' : '#f43f5e';
            ctx.fill();
            ctx.strokeStyle = isLight ? '#ffffff' : '#f8fafc';
            ctx.lineWidth = sel ? 2.0 : 1.45;
            ctx.stroke();
            ctx.restore();
        });

        // Active zone badge cleanly above the Predicted cell if hovering a compartment pill
        if (activeZone && ZONE_LABELS[activeZone]) {
            drawScalePill(ctx, rightX, Math.max(46, cy - outerR - 8), ZONE_LABELS[activeZone], isLight, 'rgba(45,212,191,0.65)');
        }

        // 6. Crisp aligned titles & subtitles at bottom of stage (zero collision!)
        const titleY = Math.min(h - 28, Math.max(cy + outerR + 18, h - 34));
        const subY = titleY + 15;
        ctx.save();
        ctx.textAlign = 'center';
        ctx.textBaseline = 'alphabetic';

        // Untreated cell caption
        ctx.font = '700 12px Inter, -apple-system, sans-serif';
        ctx.fillStyle = isLight ? '#0f172a' : '#f1f5f9';
        ctx.fillText('Untreated Cell', leftX, titleY);
        ctx.font = '500 10px Inter, -apple-system, sans-serif';
        ctx.fillStyle = isLight ? '#64748b' : '#94a3b8';
        ctx.fillText(cellLabel(), leftX, subY);

        // Perturbation caption
        ctx.font = '700 11.5px Inter, -apple-system, sans-serif';
        ctx.fillStyle = isLight ? '#0f766e' : '#5eead4';
        ctx.fillText(perturbationLabel(), midX, titleY);
        ctx.font = '500 10px Inter, -apple-system, sans-serif';
        ctx.fillStyle = isLight ? '#64748b' : '#94a3b8';
        const decId = $('cg-dataset').value;
        ctx.fillText(
            state.running ? 'Gemma 4 E4B → Decoder…' : ('CellGemma E4B' + (decId ? ` · ${decId}` : '')),
            midX, subY
        );

        // Predicted Single Cell caption (matches CellGemma Space!)
        ctx.font = '700 13px Inter, -apple-system, sans-serif';
        ctx.fillStyle = isLight ? '#0f172a' : '#f8fafc';
        ctx.fillText('Predicted Single Cell', rightX, titleY);
        ctx.font = '600 10.5px Inter, -apple-system, sans-serif';
        ctx.fillStyle = isLight ? '#0d9488' : '#2dd4bf';
        ctx.fillText(
            r
                ? `Radial bar length = % expression shift vs baseline (${r.n_upregulated || 0} up · ${r.n_downregulated || 0} down)`
                : 'Radial bar length = % expression shift vs baseline',
            rightX, subY
        );
        ctx.restore();

        canvas.style.cursor = hitGene ? 'pointer' : 'default';
        if (hitGene && (!state.hoveredGene || state.hoveredGene.gene !== hitGene.gene)) {
            state.hoveredGene = hitGene;
            updateTooltip(hitGene, hitAnchor);
        } else if (!hitGene && state.hoveredGene && state.mouseX > 0 && !document.querySelector('.cg-resp-row:hover')) {
            state.hoveredGene = null;
            updateTooltip(state.pinnedGene, null);
        }
    }

    function drawPreviewFrame() {
        if ($('cg-preview-box').hidden) return;
        const canvas = $('cg-preview-canvas');
        const rect = canvas.getBoundingClientRect();
        const dpr = Math.min(window.devicePixelRatio || 1, 2);
        const w = Math.max(200, Math.floor(rect.width)), h = Math.max(120, Math.floor(rect.height));
        if (canvas.width !== Math.floor(w * dpr) || canvas.height !== Math.floor(h * dpr)) {
            canvas.width = Math.floor(w * dpr);
            canvas.height = Math.floor(h * dpr);
        }
        const ctx = canvas.getContext('2d');
        ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
        ctx.clearRect(0, 0, w, h);

        if (!state.previewDragging) {
            if (Math.abs(state.previewVelX) > 0.0004 || Math.abs(state.previewVelY) > 0.0004) {
                state.previewRotX += state.previewVelX;
                state.previewRotY += state.previewVelY;
                state.previewVelX *= 0.92;
                state.previewVelY *= 0.92;
            } else if (state.molAutoSpin) {
                state.previewRotY += 0.0085;
            }
        }
        const scale = Math.min(w, h) * 0.38 * state.previewZoom;
        draw3DPerturbation(
            ctx, w / 2, h / 2 + 4, scale,
            state.previewRotX, state.previewRotY,
            state.theme === 'light',
            { style: state.molStyle, showLabels: state.molShowLabels, compact: false }
        );
    }

    function animLoop() {
        drawHeroFrame();
        drawPreviewFrame();
        window.requestAnimationFrame(animLoop);
    }

    // ------------------------------------------------------------------ CSV / save / tabs / reset
    function csvCell(v) { const s = v == null ? '' : String(v); return /[",\n]/.test(s) ? '"' + s.replace(/"/g, '""') + '"' : s; }
    function downloadCsv() {
        const r = state.result;
        if (!r || !(r.genes || []).length) return;
        const head = ['gene', 'direction', 'model_rank', 'control_log1p', 'mean_shift_baseline_log1p', 'mean_shift', 'cellgemma_residual', 'predicted_log1p', 'delta_log1p', 'fold_change_1p', 'pct_change', 'location_approx'];
        const lines = [head.join(',')].concat(r.genes.map((g) => [g.gene, g.direction, g.rank, g.control, g.mean_baseline, g.mean_shift, g.residual, g.predicted, g.lfc, g.fold_change, g.pct_change, g.location].map(csvCell).join(',')));
        const what = (r.label || 'run').replace(/[^A-Za-z0-9_-]+/g, '-').replace(/^-|-$/g, '').toLowerCase();
        const cell = r.cell && r.cell.source === 'sample' ? 'cell' + r.cell.cell_index : 'profile';
        const a = el('a', { href: URL.createObjectURL(new Blob([lines.join('\n') + '\n'], { type: 'text/csv;charset=utf-8' })), download: `cellgemma_${r.dataset}_${cell}_${what}.csv` });
        document.body.appendChild(a); a.click();
        setTimeout(() => { URL.revokeObjectURL(a.href); a.remove(); }, 500);
    }

    async function saveToProject() {
        if (!state.result) return;
        if (state.savedJobId) {
            window.phonos.ui.open({ job: state.savedJobId });
            return;
        }
        const btn = $('cg-save-btn');
        btn.disabled = true;
        try {
            const data = await window.phonos.api.post('/cellgemma/save', { job_name: `${state.result.label || 'CellGemma'} (${state.result.dataset})`, result: state.result });
            if (data && data.job_id) {
                state.savedJobId = data.job_id;
                window.phonos.ui.toast('Saved the CellGemma prediction to the project\'s jobs', 'success');
                window.phonos.ui.open({ job: data.job_id });
            }
        } catch (err) {
            window.phonos.ui.toast(errMsg(err, 'Could not save the job'), 'error');
        } finally {
            syncSaveButton();
        }
    }

    function setTab(tab) {
        document.querySelectorAll('.cg-rtab').forEach((b) => { const on = b.dataset.tab === tab; b.classList.toggle('is-active', on); b.setAttribute('aria-selected', on ? 'true' : 'false'); });
        document.querySelectorAll('.cg-tab-body').forEach((p) => { p.hidden = p.dataset.tab !== tab; });
    }

    function resetStage() {
        state.result = null;
        state.savedJobId = null;
        state.flyingOrbs = [];
        state.cellOrbs = [];
        state.radialHits = [];
        state.pinnedGene = null;
        state.pinnedZone = null;
        document.querySelectorAll('.cg-comp-pill').forEach((p) => p.classList.remove('is-active'));
        hideBanner();
        updateTooltip(null);
        ['cg-list-up', 'cg-list-down', 'cg-raw-text'].forEach((id) => clear($(id)));
        $('cg-list-up').appendChild(el('div', { class: 'cg-empty', text: 'Run a perturbation to see the genes CellGemma ranks up.' }));
        $('cg-list-down').appendChild(el('div', { class: 'cg-empty', text: '…and the genes it ranks down.' }));
        clear($('cg-gene-table').tBodies[0]);
        $('cg-up-note').textContent = $('cg-down-note').textContent = $('cg-gene-count').textContent = $('cg-run-info').textContent = '';
        $('cg-count-up').textContent = '↑ 0';
        $('cg-count-down').textContent = '↓ 0';
        $('cg-csv-btn').disabled = true;
        syncSaveButton();
        $('cg-warnings').hidden = true;
        const preset = state.presets.find((p) => p.id === state.activePresetId);
        $('cg-verdict').textContent = preset ? `${preset.label} — ${preset.badge}` : 'Choose a perturbation and run CellGemma';
        $('cg-subtitle').textContent = preset ? preset.summary : '';
        setTab('response');
    }

    function updateSamplingSummary() {
        const tok = $('cg-max-tokens').value || DEFAULT_MAX_TOKENS;
        $('cg-temp-val').textContent = Number($('cg-temp').value).toFixed(2);
        $('cg-sampling-summary').textContent = `T ${Number($('cg-temp').value).toFixed(2)} · ${tok} tok${$('cg-seed').value ? ' · seed ' + $('cg-seed').value : ''}`;
        syncTokenChips();
    }

    function setHealth(health) {
        const pill = $('cg-health-pill');
        pill.classList.remove('is-checking', 'is-ready', 'is-loading', 'is-offline');
        const status = (health && health.status) || 'offline';
        pill.classList.add('is-' + status);
        pill.title = (health && health.detail) || '';
        $('cg-health-text').textContent = status === 'ready' ? 'Server ready' : status === 'loading' ? 'Server loading…' : 'Server offline';
    }

    // ------------------------------------------------------------------ init
    async function init() {
        if (!window.phonos) { showBanner('Phonos add-on SDK not found.', { error: true }); return; }
        state.ctx = await window.phonos.ready();
        applyTheme(document.documentElement.getAttribute('data-theme') || 'dark');
        window.phonos.on('theme', (t) => applyTheme(typeof t === 'string' ? t : (t && t.mode) || (t && t.theme)));
        window.phonos.ui.resize(980);
        try {
            const data = await window.phonos.api.get('/cellgemma/bootstrap');
            state.boot = data;
            state.presets = data.presets || [];
            state.decoders = data.decoders || [];
            setHealth(data.health);
            if (data.health && data.health.status !== 'ready') {
                showBanner(data.health.status === 'loading' ? 'The CellGemma server is starting: ' + (data.health.detail || 'loading the model') : (data.health.detail || 'No CellGemma server is connected.'), { error: data.health.status !== 'loading' });
            }
            if (data.defaults) {
                $('cg-temp').value = data.defaults.temperature;
                // Always prefer the full model-card budget (8192) by default so gene lists are not cut off at 1024.
                $('cg-max-tokens').value = data.defaults.max_new_tokens_full || data.defaults.max_new_tokens || DEFAULT_MAX_TOKENS;
                updateSamplingSummary();
            }
            const drugHost = $('cg-presets-drug'), crisprHost = $('cg-presets-crispr');
            clear(drugHost); clear(crisprHost);
            state.presets.forEach((p) => {
                const btn = el('button', { type: 'button', class: 'cg-preset-pill', 'data-preset-id': p.id, title: `${p.badge} — ${p.summary}`, text: p.label, onclick: () => selectPreset(p.id) });
                (p.kind === 'crispr' ? crisprHost : drugHost).appendChild(btn);
            });
            renderDatasets();
            renderGeneChips();
            if (state.presets.length) selectPreset(state.presets[0].id);
            // Reconnect to any in-flight CellGemma run in this project (survives tab/view switches).
            try {
                const runsResp = await window.phonos.api.get('/cellgemma/runs');
                const active = (runsResp && runsResp.runs || []).find((r) => r.status === 'processing');
                if (active && active.job_id) {
                    state.savedJobId = active.job_id;
                    setRunning(true, Date.now() - Math.round((Number(active.elapsed_sec) || 0) * 1000));
                    pollRun(active.job_id);
                }
            } catch (_e) { /* older server without /runs */ }
        } catch (err) {
            showBanner(errMsg(err, 'Could not start the CellGemma Live add-on.'), { error: true });
        }
    }

    function bindEvents() {
        document.querySelectorAll('.cg-ktab').forEach((b) => b.addEventListener('click', () => setKind(b.dataset.kind)));
        document.querySelectorAll('.cg-seg-btn').forEach((b) => b.addEventListener('click', () => { if (!b.disabled) setBaselineSrc(b.dataset.src); }));
        document.querySelectorAll('.cg-rtab').forEach((b) => b.addEventListener('click', () => setTab(b.dataset.tab)));
        document.querySelectorAll('[data-dose]').forEach((b) => b.addEventListener('click', () => { $('cg-drug-conc').value = b.dataset.dose; syncDoseChips(); }));
        $('cg-drug-conc').addEventListener('input', syncDoseChips);
        document.querySelectorAll('[data-tokens]').forEach((b) => b.addEventListener('click', () => { $('cg-max-tokens').value = b.dataset.tokens; updateSamplingSummary(); }));
        $('cg-dataset').addEventListener('change', updateDatasetHint);
        $('cg-cell-idx').addEventListener('input', updateBaselineStatus);
        $('cg-drug-smiles').addEventListener('input', refreshPreviewGraphic);
        $('cg-target-gene').addEventListener('input', refreshPreviewGraphic);
        ['cg-temp', 'cg-max-tokens', 'cg-seed'].forEach((id) => $(id).addEventListener('input', updateSamplingSummary));
        $('cg-project-file').addEventListener('change', pickProjectFile);
        $('cg-baseline-text').addEventListener('input', () => { state.baselineText = $('cg-baseline-text').value; state.baselineName = ''; updateBaselineStatus(); });
        $('cg-baseline-file').addEventListener('change', (e) => {
            const file = e.target.files && e.target.files[0];
            if (!file) return;
            if (file.size > 2000000) { $('cg-baseline-status').textContent = 'The file is larger than 2 MB.'; return; }
            const reader = new FileReader();
            reader.onload = () => { state.baselineText = String(reader.result || ''); state.baselineName = file.name; $('cg-baseline-text').value = state.baselineText.slice(0, 20000); updateBaselineStatus(); };
            reader.readAsText(file);
        });
        $('cg-gene-filter').addEventListener('input', renderTable);
        document.querySelectorAll('#cg-gene-table th').forEach((th) => th.addEventListener('click', () => {
            const k = th.dataset.k;
            state.tableSort = { key: k, asc: state.tableSort.key === k ? !state.tableSort.asc : (k === 'gene' || k === 'dirRank') };
            renderTable();
        }));

        // Molecule viewport controls
        document.querySelectorAll('[data-mol-style]').forEach((b) => b.addEventListener('click', () => {
            state.molStyle = b.dataset.molStyle;
            document.querySelectorAll('[data-mol-style]').forEach((x) => x.classList.toggle('is-active', x.dataset.molStyle === state.molStyle));
        }));
        $('cg-mol-labels-btn').addEventListener('click', (e) => {
            state.molShowLabels = !state.molShowLabels;
            e.currentTarget.classList.toggle('is-active', state.molShowLabels);
        });
        $('cg-mol-spin-btn').addEventListener('click', (e) => {
            state.molAutoSpin = !state.molAutoSpin;
            e.currentTarget.classList.toggle('is-active', state.molAutoSpin);
        });
        const resetCamera = () => {
            state.previewRotX = 0.34;
            state.previewRotY = 0.48;
            state.previewZoom = 1.0;
            state.previewVelX = 0;
            state.previewVelY = 0;
        };
        $('cg-mol-reset-btn').addEventListener('click', resetCamera);

        const prev = $('cg-preview-canvas');
        prev.addEventListener('pointerdown', (e) => {
            state.previewDragging = true;
            state.previewLastX = e.clientX;
            state.previewLastY = e.clientY;
            state.previewVelX = 0;
            state.previewVelY = 0;
            prev.setPointerCapture(e.pointerId);
        });
        prev.addEventListener('pointermove', (e) => {
            if (!state.previewDragging) return;
            const dy = (e.clientX - state.previewLastX) * 0.014;
            const dx = (e.clientY - state.previewLastY) * 0.014;
            state.previewRotY += dy;
            state.previewRotX += dx;
            state.previewVelY = dy * 0.55;
            state.previewVelX = dx * 0.55;
            state.previewLastX = e.clientX;
            state.previewLastY = e.clientY;
        });
        prev.addEventListener('pointerup', () => { state.previewDragging = false; });
        prev.addEventListener('pointercancel', () => { state.previewDragging = false; });
        prev.addEventListener('dblclick', resetCamera);
        prev.addEventListener('wheel', (e) => {
            e.preventDefault();
            const factor = e.deltaY > 0 ? 0.92 : 1.08;
            state.previewZoom = Math.max(0.65, Math.min(2.2, state.previewZoom * factor));
        }, { passive: false });

        // Cell compartment zone chips
        document.querySelectorAll('.cg-comp-pill').forEach((pill) => {
            const loc = pill.dataset.loc;
            pill.addEventListener('mouseenter', () => { state.hoveredZone = loc; });
            pill.addEventListener('mouseleave', () => { state.hoveredZone = null; });
            pill.addEventListener('click', () => {
                state.pinnedZone = state.pinnedZone === loc ? null : loc;
                document.querySelectorAll('.cg-comp-pill').forEach((p) => p.classList.toggle('is-active', p.dataset.loc === state.pinnedZone));
            });
        });

        const hero = $('cg-hero-canvas');
        hero.addEventListener('mousemove', (e) => { const r = hero.getBoundingClientRect(); state.mouseX = e.clientX - r.left; state.mouseY = e.clientY - r.top; });
        hero.addEventListener('mouseleave', () => { state.mouseX = -9999; state.mouseY = -9999; state.hoveredGene = null; updateTooltip(state.pinnedGene, null); });
        hero.addEventListener('click', () => { if (state.hoveredGene) pinGene(state.hoveredGene); else { state.pinnedGene = null; updateTooltip(null); } });
        $('cg-run-btn').addEventListener('click', runPerturbation);
        $('cg-run-btn-2').addEventListener('click', runPerturbation);
        $('cg-reset-btn').addEventListener('click', resetStage);
        $('cg-prompt-btn').addEventListener('click', buildPrompt);
        $('cg-prompt-refresh').addEventListener('click', buildPrompt);
        $('cg-csv-btn').addEventListener('click', downloadCsv);
        $('cg-save-btn').addEventListener('click', saveToProject);
        $('cg-copy-prompt-btn').addEventListener('click', () => navigator.clipboard && navigator.clipboard.writeText(state.lastPromptText || $('cg-prompt-text').textContent || ''));
        $('cg-copy-output-btn').addEventListener('click', () => navigator.clipboard && navigator.clipboard.writeText((state.result && state.result.raw_output_text) || ''));
    }

    document.addEventListener('DOMContentLoaded', () => {
        bindEvents();
        updateSamplingSummary();
        syncDoseChips();
        init();
        window.requestAnimationFrame(animLoop);
    });
})();
