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
        previewRotX: 0.35,
        previewRotY: 0.4,
        previewDragging: false,
        previewLastX: 0,
        previewLastY: 0,
        running: false,
        runStarted: 0,
        result: null,
        listLimit: 25,
        tableSort: { key: 'dirRank', asc: true },
        flyingOrbs: [],
        cellOrbs: [],
        hoveredGene: null,
        pinnedGene: null,
        mouseX: -9999,
        mouseY: -9999,
        t: 0,
    };

    const KIND_LABEL = { drug: 'Drugs', crispr: 'CRISPR', cytokine: 'Cytokines', clinical: 'Clinical', other: 'Other' };
    const DEFAULT_DATASET = { drug: 'tahoe', crispr: 'k562', cytokine: 'parse', clinical: 'tisch' };
    const GENE_RE = /^[A-Za-z0-9][A-Za-z0-9.\-]{0,19}$/;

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

    function setKind(kind, opts) {
        state.kind = kind;
        document.querySelectorAll('.cg-ktab').forEach((btn) => {
            const on = btn.dataset.kind === kind;
            btn.classList.toggle('is-active', on);
            btn.setAttribute('aria-selected', on ? 'true' : 'false');
        });
        document.querySelectorAll('.cg-kind-panel').forEach((panel) => { panel.hidden = panel.dataset.kind.split(' ').indexOf(kind) < 0; });
        $('cg-preview-box').hidden = !(kind === 'drug' || kind === 'crispr' || kind === 'cytokine');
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
        if (!window.phonos.can('files:read')) {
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
            max_new_tokens: parseInt($('cg-max-tokens').value, 10) || 1024,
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
        } else {
            $('cg-target-gene').value = preset.target_gene || 'MYC';
        }
        if (!state.result) {
            $('cg-verdict').textContent = `${preset.label} — ${preset.badge}`;
            $('cg-subtitle').textContent = preset.summary;
        }
        refreshPreviewGraphic();
    }

    // ------------------------------------------------------------------ previews (molecule / gene network)
    let previewTimer = null;
    function refreshPreviewGraphic() {
        clearTimeout(previewTimer);
        previewTimer = setTimeout(async () => {
            const cap = $('cg-preview-caption');
            try {
                if (state.kind === 'drug') {
                    const smi = $('cg-drug-smiles').value.trim();
                    const facts = $('cg-mol-facts');
                    if (!smi) { state.moleculeGraph = null; facts.textContent = ' '; return; }
                    const g = await window.phonos.api.get('/cellgemma/molecule', { smiles: smi });
                    state.moleculeGraph = g;
                    $('cg-drug-smiles').classList.toggle('is-invalid', g.valid === false);
                    if (g.valid === false) { facts.textContent = g.error || 'Not a valid SMILES.'; facts.className = 'cg-field-hint is-bad'; }
                    else if (g.formula) { facts.textContent = `${g.formula} · ${g.mol_weight} g/mol · ${g.atom_count} heavy atoms`; facts.className = 'cg-field-hint'; }
                    else { facts.textContent = 'RDKit is not installed: structure sketch only.'; facts.className = 'cg-field-hint'; }
                    cap.textContent = 'Drag to rotate · 3D conformer (RDKit)';
                } else if (state.kind === 'crispr' || state.kind === 'cytokine') {
                    const gene = $('cg-target-gene').value.trim().toUpperCase() || 'MYC';
                    const g = await window.phonos.api.get('/cellgemma/gene_graph', { gene: gene, kind: state.kind });
                    state.geneGraph = g;
                    cap.textContent = g.source === 'kg_sentences.json'
                        ? `${g.gene}: ${Math.min(g.partners.length, 10)} of ${g.total_partners} knowledge-graph partners (the prompt's sentence)`
                        : `${g.gene}: illustrative partners (connect the server for its kg sentence)`;
                }
            } catch (_e) { /* preview only */ }
        }, 250);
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
    function setRunning(running) {
        state.running = running;
        ['cg-run-btn', 'cg-run-btn-2'].forEach((id) => { $(id).disabled = running; });
        $('cg-run-btn-label').textContent = running ? 'Running…' : 'Run CellGemma';
        clearInterval(state.runTimer);
        if (running) {
            state.runStarted = Date.now();
            const tick = () => showBanner(`CellGemma is writing the ranked gene list · ${Math.round((Date.now() - state.runStarted) / 1000)} s`, { loading: true });
            tick();
            state.runTimer = setInterval(tick, 1000);
        }
    }

    async function runPerturbation() {
        if (state.running) return;
        const p = payload();
        const problem = validate(p);
        if (problem) { showBanner(problem, { error: true }); return; }
        state.flyingOrbs = [];
        state.cellOrbs = [];
        state.pinnedGene = null;
        updateTooltip(null);
        setRunning(true);
        try {
            const result = await window.phonos.api.post('/cellgemma/predict', p);
            hideBanner();
            finalizeResult(result);
            (result.top_degs || []).slice(0, 30).forEach((g, i) => setTimeout(() => spawnBridgeOrb(g), i * 40));
        } catch (err) {
            showBanner(errMsg(err, 'The CellGemma server did not answer. An administrator can deploy it in Server Settings → Model Library.'), { error: true });
        } finally {
            setRunning(false);
        }
    }

    function finalizeResult(result) {
        state.result = result;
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
        warnings.forEach((w) => box.appendChild(el('div', { text: w })));
        box.hidden = !warnings.length;
        $('cg-csv-btn').disabled = !(result.genes || []).length;
        $('cg-save-btn').disabled = !window.phonos.can('jobs:write');
        $('cg-gene-count').textContent = (result.genes || []).length ? `(${result.genes.length})` : '';
        renderResponse();
        renderTable();
        renderRaw();
        if (result.prompt_preview) renderPrompt({ prompt: result.prompt_preview, exact: true, cell: result.cell, prompt_genes: result.prompt_genes });
        const top = (result.top_degs || []).slice(0, 40);
        state.cellOrbs = top.map(makeCellOrb);
    }

    // ------------------------------------------------------------------ response (decomposition bars)
    function decompBar(g, scale) {
        const bar = el('div', { class: 'cg-dbar' });
        const x = (v) => 50 + Math.max(-50, Math.min(50, (v / scale) * 50));
        const ms = num(g.mean_shift) || 0;
        const lfc = num(g.lfc) || 0;
        bar.appendChild(el('span', { class: 'cg-dbar-zero', style: 'left:50%' }));
        const seg = (a, b, cls) => {
            const l = Math.min(x(a), x(b)), w = Math.abs(x(b) - x(a));
            if (w > 0.2) bar.appendChild(el('span', { class: 'cg-dbar-seg ' + cls, style: `left:${l.toFixed(2)}%;width:${w.toFixed(2)}%` }));
        };
        seg(0, ms, 'is-mean');
        seg(ms, lfc, g.direction === 'down' ? 'is-down' : 'is-up');
        bar.appendChild(el('span', { class: 'cg-dbar-end', style: `left:calc(${x(lfc).toFixed(2)}% - 1px)` }));
        return bar;
    }

    function renderResponse() {
        const r = state.result;
        if (!r) return;
        const lists = [[r.up_degs || [], $('cg-list-up'), $('cg-up-note')], [r.down_degs || [], $('cg-list-down'), $('cg-down-note')]];
        const shown = lists.map(([rows]) => rows.slice(0, state.listLimit));
        const all = shown[0].concat(shown[1]);
        const scale = Math.max(0.05, ...all.map((g) => Math.max(Math.abs(num(g.lfc) || 0), Math.abs(num(g.mean_shift) || 0))));
        lists.forEach(([rows, host, note], i) => {
            clear(host);
            note.textContent = rows.length ? `${Math.min(rows.length, state.listLimit)} of ${rows.length}` : '';
            if (!rows.length) { host.appendChild(el('div', { class: 'cg-empty', text: 'None predicted.' })); return; }
            shown[i].forEach((g) => {
                const row = el('div', { class: 'cg-resp-row', 'data-gene': g.gene, title: 'Click to pin details' }, [
                    el('span', { class: 'cg-resp-rank', text: g.rank != null ? '#' + g.rank : '' }),
                    el('span', { class: 'cg-resp-gene', text: g.gene }),
                    decompBar(g, scale),
                    el('span', { class: 'cg-resp-val ' + (g.direction === 'down' ? 'is-down' : 'is-up'), text: signed(g.lfc) }),
                    el('span', { class: 'cg-resp-pct', text: num(g.pct_change) == null ? '' : signed(g.pct_change, 0) + '%' }),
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
        let ty = anchor && anchor.y ? anchor.y - 40 : 12;
        if (tx + 290 > stage.width) tx = Math.max(10, (anchor ? anchor.x : stage.width) - 296);
        if (ty + 130 > stage.height) ty = Math.max(10, stage.height - 136);
        tt.style.left = tx + 'px';
        tt.style.top = Math.max(10, ty) + 'px';
        tt.hidden = false;
    }

    // ------------------------------------------------------------------ canvas: cells
    const RADIAL = { nucleus: [0.06, 0.3], mitochondrion: [0.45, 0.72], cytoplasm: [0.4, 0.78], surface: [0.9, 1.0], secreted: [1.12, 1.28] };
    function makeCellOrb(g) {
        const h = hashString(String(g.gene));
        const band = RADIAL[g.location] || RADIAL.cytoplasm;
        return {
            deg: g,
            angle: ((h % 3600) / 3600) * Math.PI * 2,
            radialNorm: band[0] + (((h >>> 12) % 1000) / 1000) * (band[1] - band[0]),
            phase: (h % 628) / 100,
            radius: Math.max(4.5, Math.min(13, 4.5 + Math.abs(num(g.lfc) || 0) * 3.4)),
            screenX: 0, screenY: 0,
        };
    }
    function orbFor(gene) { return state.cellOrbs.find((o) => o.deg.gene === gene); }
    function spawnBridgeOrb(g) {
        const h = hashString(String(g.gene));
        state.flyingOrbs.push({ deg: g, progress: 0, speed: 0.02 + ((h % 100) / 100) * 0.015, arcOffset: (((h >>> 8) % 100) / 100 - 0.5) * 80 });
    }

    function project3D(x, y, z, rx, ry, cx, cy, scale) {
        const cosY = Math.cos(ry), sinY = Math.sin(ry);
        const x1 = x * cosY - z * sinY, z1 = x * sinY + z * cosY;
        const cosX = Math.cos(rx), sinX = Math.sin(rx);
        const y2 = y * cosX - z1 * sinX, z2 = y * sinX + z1 * cosX;
        const p = 3.2 / (3.2 - z2 * 0.55);
        return { x: cx + x1 * scale * p, y: cy + y2 * scale * p, z: z2, p };
    }

    function draw3DPerturbation(ctx, cx, cy, scale, rx, ry, isLight) {
        if (state.kind === 'drug' && state.moleculeGraph && (state.moleculeGraph.atoms || []).length) {
            const atoms = state.moleculeGraph.atoms, bonds = state.moleculeGraph.bonds || [];
            const proj = atoms.map((a) => ({ atom: a, pt: project3D(a.x, a.y, a.z, rx, ry, cx, cy, scale) }));
            ctx.lineCap = 'round';
            bonds.forEach((b) => {
                const a = proj[b.source], c = proj[b.target];
                if (!a || !c) return;
                ctx.strokeStyle = isLight ? 'rgba(15,23,42,0.42)' : 'rgba(203,213,225,0.5)';
                ctx.lineWidth = b.order >= 2 ? 2.4 : 1.5;
                ctx.beginPath(); ctx.moveTo(a.pt.x, a.pt.y); ctx.lineTo(c.pt.x, c.pt.y); ctx.stroke();
            });
            proj.sort((u, v) => u.pt.z - v.pt.z).forEach(({ atom, pt }) => {
                ctx.beginPath(); ctx.arc(pt.x, pt.y, Math.max(2.4, (atom.element === 'C' ? 3.6 : 4.6) * pt.p * (scale / 48)), 0, Math.PI * 2);
                ctx.fillStyle = atom.color || '#94a3b8'; ctx.fill();
            });
            return;
        }
        if ((state.kind === 'crispr' || state.kind === 'cytokine') && state.geneGraph && (state.geneGraph.nodes || []).length) {
            const nodes = state.geneGraph.nodes, edges = state.geneGraph.edges || [];
            const proj = nodes.map((n) => ({ node: n, pt: project3D(n.x, n.y, n.z, rx, ry, cx, cy, scale) }));
            const hub = state.kind === 'cytokine' ? '#f59e0b' : '#ec4899';
            edges.forEach((e) => {
                const a = proj[e.source], b = proj[e.target];
                if (!a || !b) return;
                ctx.strokeStyle = isLight ? 'rgba(15,23,42,0.25)' : 'rgba(203,213,225,0.3)';
                ctx.lineWidth = 1;
                ctx.beginPath(); ctx.moveTo(a.pt.x, a.pt.y); ctx.lineTo(b.pt.x, b.pt.y); ctx.stroke();
            });
            proj.sort((u, v) => u.pt.z - v.pt.z).forEach(({ node, pt }) => {
                const r = node.is_target ? Math.max(6, scale * 0.16) : Math.max(3.4, scale * 0.085);
                ctx.beginPath(); ctx.arc(pt.x, pt.y, r, 0, Math.PI * 2);
                ctx.fillStyle = node.is_target ? hub : '#14b8a6'; ctx.fill();
                ctx.font = `${node.is_target ? '700 10px' : '600 8.5px'} ui-monospace, monospace`;
                ctx.fillStyle = isLight ? '#0f172a' : '#f8fafc'; ctx.textAlign = 'center';
                ctx.fillText(node.id, pt.x, pt.y - r - 3);
            });
            return;
        }
        for (let i = 0; i < 3; i++) {
            ctx.beginPath();
            ctx.arc(cx, cy, scale * (0.38 + i * 0.24) + Math.sin(state.t * 2 + i) * 3, 0, Math.PI * 2);
            ctx.strokeStyle = `rgba(20,184,166,${0.55 - i * 0.14})`;
            ctx.lineWidth = 1.5; ctx.stroke();
        }
    }

    function traceWobblyCircle(ctx, cx, cy, baseR, t, seed, amp) {
        ctx.beginPath();
        for (let i = 0; i <= 64; i++) {
            const a = (i / 64) * Math.PI * 2;
            const r = baseR + Math.sin(a * 3 + t * 1.1 + seed) * amp + Math.cos(a * 5 - t * 0.8 + seed * 1.7) * (amp * 0.55);
            const x = cx + Math.cos(a) * r, y = cy + Math.sin(a) * r;
            if (i === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
        }
        ctx.closePath();
    }

    function drawCell(ctx, cx, cy, radius, t, opts) {
        const isLight = state.theme === 'light', perturbed = !!opts.perturbed;
        traceWobblyCircle(ctx, cx, cy, radius, t, perturbed ? 2.1 : 0.4, perturbed ? 3 : 2);
        const grad = ctx.createRadialGradient(cx - radius * 0.25, cy - radius * 0.25, radius * 0.1, cx, cy, radius);
        grad.addColorStop(0, perturbed ? 'rgba(20,184,166,0.16)' : 'rgba(56,189,248,0.11)');
        grad.addColorStop(1, isLight ? 'rgba(15,23,42,0.04)' : 'rgba(15,23,42,0.5)');
        ctx.fillStyle = grad; ctx.fill();
        ctx.strokeStyle = perturbed ? 'rgba(45,212,191,0.65)' : 'rgba(56,189,248,0.48)';
        ctx.lineWidth = 2; ctx.stroke();
        traceWobblyCircle(ctx, cx, cy, radius * 0.36, t * 0.8, perturbed ? 4.4 : 1.2, 1.4);
        ctx.fillStyle = perturbed ? 'rgba(20,184,166,0.14)' : 'rgba(56,189,248,0.12)'; ctx.fill();
        ctx.strokeStyle = perturbed ? 'rgba(45,212,191,0.5)' : 'rgba(56,189,248,0.36)';
        ctx.setLineDash([4, 4]); ctx.lineWidth = 1.1; ctx.stroke(); ctx.setLineDash([]);
        ctx.textAlign = 'center';
        ctx.font = '700 12px Inter, -apple-system, sans-serif';
        ctx.fillStyle = isLight ? '#0f172a' : '#f1f5f9';
        ctx.fillText(opts.title, cx, cy + radius + 22);
        ctx.font = '500 10.5px Inter, -apple-system, sans-serif';
        ctx.fillStyle = isLight ? '#64748b' : '#94a3b8';
        ctx.fillText(opts.subtitle, cx, cy + radius + 37);
    }

    function drawHeroFrame() {
        const canvas = $('cg-hero-canvas');
        const rect = canvas.getBoundingClientRect();
        const dpr = Math.min(window.devicePixelRatio || 1, 2);
        const w = Math.max(320, Math.floor(rect.width)), h = Math.max(200, Math.floor(rect.height));
        if (canvas.width !== Math.floor(w * dpr) || canvas.height !== Math.floor(h * dpr)) { canvas.width = Math.floor(w * dpr); canvas.height = Math.floor(h * dpr); }
        const ctx = canvas.getContext('2d');
        ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
        ctx.clearRect(0, 0, w, h);
        const isLight = state.theme === 'light';
        state.t += 0.016;
        const cy = h * 0.43;
        const cellR = Math.max(48, Math.min(h * 0.3, w * 0.13, 92));
        const leftX = w * 0.18, midX = w * 0.5, rightX = w * 0.8;

        ctx.strokeStyle = 'rgba(20,184,166,0.45)';
        ctx.lineWidth = state.running ? 2.4 : 1.4;
        ctx.setLineDash([6, 6]); ctx.lineDashOffset = -state.t * (state.running ? 48 : 14);
        ctx.beginPath(); ctx.moveTo(leftX + cellR + 10, cy); ctx.lineTo(rightX - cellR - 18, cy); ctx.stroke();
        ctx.setLineDash([]);

        const haloR = Math.min(54, cellR * 0.62);
        ctx.beginPath(); ctx.arc(midX, cy, haloR, 0, Math.PI * 2);
        ctx.fillStyle = isLight ? 'rgba(255,255,255,0.75)' : 'rgba(15,21,34,0.78)'; ctx.fill();
        ctx.strokeStyle = 'rgba(20,184,166,0.45)'; ctx.lineWidth = 1.3; ctx.stroke();
        draw3DPerturbation(ctx, midX, cy, haloR * 0.72, 0.35 + Math.sin(state.t * 0.6) * 0.2, state.t * 0.6, isLight);
        ctx.textAlign = 'center';
        ctx.font = '700 11px Inter, -apple-system, sans-serif';
        ctx.fillStyle = isLight ? '#0f766e' : '#5eead4';
        ctx.fillText(perturbationLabel(), midX, cy + haloR + 18);
        ctx.font = '500 10px Inter, -apple-system, sans-serif';
        ctx.fillStyle = isLight ? '#64748b' : '#94a3b8';
        ctx.fillText(state.running ? 'Gemma 4 E4B → ExpressionDecoder…' : 'CellGemma E4B + ' + ($('cg-dataset').value || '') + ' decoder', midX, cy + haloR + 32);

        drawCell(ctx, leftX, cy, cellR, state.t, { perturbed: false, title: 'Untreated cell', subtitle: cellLabel() });
        const r = state.result;
        drawCell(ctx, rightX, cy, cellR, state.t, { perturbed: true, title: 'Predicted cell',
            subtitle: r ? `${r.n_upregulated || 0} up · ${r.n_downregulated || 0} down · top ${state.cellOrbs.length} drawn` : 'awaiting prediction' });

        for (let i = state.flyingOrbs.length - 1; i >= 0; i--) {
            const fo = state.flyingOrbs[i];
            fo.progress += fo.speed;
            if (fo.progress >= 1) { state.flyingOrbs.splice(i, 1); continue; }
            const p = fo.progress;
            const x = midX + (rightX - midX) * p, y = cy + Math.sin(p * Math.PI) * fo.arcOffset;
            const up = fo.deg.direction !== 'down';
            const col = up ? '#10b981' : '#ec4899';
            ctx.beginPath(); ctx.arc(x, y, 4.5, 0, Math.PI * 2); ctx.fillStyle = col; ctx.fill();
            ctx.font = '700 9.5px ui-monospace, monospace'; ctx.fillStyle = col; ctx.textAlign = 'center';
            ctx.fillText(`${up ? '+' : '−'}${fo.deg.gene}`, x, y - 8);
        }

        let hit = null, best = 18;
        const active = (state.hoveredGene || state.pinnedGene || {}).gene || null;
        state.cellOrbs.forEach((orb) => {
            const a = orb.angle + Math.sin(state.t * 0.7 + orb.phase) * 0.04;
            orb.screenX = rightX + Math.cos(a) * cellR * orb.radialNorm;
            orb.screenY = cy + Math.sin(a) * cellR * orb.radialNorm;
            const dist = Math.hypot(state.mouseX - orb.screenX, state.mouseY - orb.screenY);
            if (dist < Math.max(orb.radius + 6, 12) && dist < best) { best = dist; hit = orb; }
        });
        state.cellOrbs.forEach((orb) => {
            const up = orb.deg.direction !== 'down';
            const sel = active === orb.deg.gene || (hit && hit.deg.gene === orb.deg.gene);
            const rr = sel ? orb.radius + 3 : orb.radius;
            ctx.beginPath(); ctx.arc(orb.screenX, orb.screenY, rr, 0, Math.PI * 2);
            ctx.globalAlpha = sel || !active ? 1 : 0.55;
            ctx.fillStyle = up ? '#10b981' : '#ec4899'; ctx.fill();
            ctx.globalAlpha = 1;
            if (sel || orb.radius >= 10) {
                ctx.font = `${sel ? '700 11px' : '600 9px'} ui-monospace, monospace`;
                ctx.fillStyle = isLight ? '#0f172a' : '#f8fafc'; ctx.textAlign = 'center';
                ctx.fillText(orb.deg.gene, orb.screenX, orb.screenY - rr - 3);
            }
        });
        canvas.style.cursor = hit ? 'pointer' : 'default';
        if (hit && (!state.hoveredGene || state.hoveredGene.gene !== hit.deg.gene)) {
            state.hoveredGene = hit.deg;
            updateTooltip(hit.deg, { x: hit.screenX, y: hit.screenY });
        } else if (!hit && state.hoveredGene && state.mouseX > 0 && !document.querySelector('.cg-resp-row:hover')) {
            state.hoveredGene = null;
            updateTooltip(state.pinnedGene, null);
        }
    }

    function drawPreviewFrame() {
        if ($('cg-preview-box').hidden) return;
        const canvas = $('cg-preview-canvas');
        const ctx = canvas.getContext('2d');
        ctx.clearRect(0, 0, canvas.width, canvas.height);
        if (!state.previewDragging) state.previewRotY += 0.01;
        draw3DPerturbation(ctx, canvas.width / 2, canvas.height / 2, 46, state.previewRotX, state.previewRotY, state.theme === 'light');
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
        const btn = $('cg-save-btn');
        btn.disabled = true;
        try {
            const data = await window.phonos.api.post('/cellgemma/save', { job_name: `${state.result.label || 'CellGemma'} (${state.result.dataset})`, result: state.result });
            window.phonos.ui.toast('Saved the CellGemma prediction to the project\'s jobs', 'success');
            if (data && data.job_id) window.phonos.ui.open({ job: data.job_id });
        } catch (err) {
            window.phonos.ui.toast(errMsg(err, 'Could not save the job'), 'error');
        } finally {
            btn.disabled = false;
        }
    }

    function setTab(tab) {
        document.querySelectorAll('.cg-rtab').forEach((b) => { const on = b.dataset.tab === tab; b.classList.toggle('is-active', on); b.setAttribute('aria-selected', on ? 'true' : 'false'); });
        document.querySelectorAll('.cg-tab-body').forEach((p) => { p.hidden = p.dataset.tab !== tab; });
    }

    function resetStage() {
        state.result = null;
        state.flyingOrbs = [];
        state.cellOrbs = [];
        state.pinnedGene = null;
        hideBanner();
        updateTooltip(null);
        ['cg-list-up', 'cg-list-down', 'cg-raw-text'].forEach((id) => clear($(id)));
        $('cg-list-up').appendChild(el('div', { class: 'cg-empty', text: 'Run a perturbation to see the genes CellGemma ranks up.' }));
        $('cg-list-down').appendChild(el('div', { class: 'cg-empty', text: '…and the genes it ranks down.' }));
        clear($('cg-gene-table').tBodies[0]);
        $('cg-up-note').textContent = $('cg-down-note').textContent = $('cg-gene-count').textContent = $('cg-run-info').textContent = '';
        $('cg-count-up').textContent = '↑ 0';
        $('cg-count-down').textContent = '↓ 0';
        $('cg-csv-btn').disabled = $('cg-save-btn').disabled = true;
        $('cg-warnings').hidden = true;
        const preset = state.presets.find((p) => p.id === state.activePresetId);
        $('cg-verdict').textContent = preset ? `${preset.label} — ${preset.badge}` : 'Choose a perturbation and run CellGemma';
        $('cg-subtitle').textContent = preset ? preset.summary : '';
        setTab('response');
    }

    function updateSamplingSummary() {
        $('cg-temp-val').textContent = Number($('cg-temp').value).toFixed(2);
        $('cg-sampling-summary').textContent = `T ${Number($('cg-temp').value).toFixed(2)} · ${$('cg-max-tokens').value || 1024} tokens${$('cg-seed').value ? ' · seed ' + $('cg-seed').value : ''}`;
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
        window.phonos.ui.resize(900);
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
                $('cg-max-tokens').value = data.defaults.max_new_tokens;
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
        } catch (err) {
            showBanner(errMsg(err, 'Could not start the CellGemma Live add-on.'), { error: true });
        }
    }

    function bindEvents() {
        document.querySelectorAll('.cg-ktab').forEach((b) => b.addEventListener('click', () => setKind(b.dataset.kind)));
        document.querySelectorAll('.cg-seg-btn').forEach((b) => b.addEventListener('click', () => { if (!b.disabled) setBaselineSrc(b.dataset.src); }));
        document.querySelectorAll('.cg-rtab').forEach((b) => b.addEventListener('click', () => setTab(b.dataset.tab)));
        document.querySelectorAll('[data-dose]').forEach((b) => b.addEventListener('click', () => { $('cg-drug-conc').value = b.dataset.dose; }));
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
        const prev = $('cg-preview-canvas');
        prev.addEventListener('pointerdown', (e) => { state.previewDragging = true; state.previewLastX = e.clientX; state.previewLastY = e.clientY; prev.setPointerCapture(e.pointerId); });
        prev.addEventListener('pointermove', (e) => { if (!state.previewDragging) return; state.previewRotY += (e.clientX - state.previewLastX) * 0.015; state.previewRotX += (e.clientY - state.previewLastY) * 0.015; state.previewLastX = e.clientX; state.previewLastY = e.clientY; });
        prev.addEventListener('pointerup', () => { state.previewDragging = false; });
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
        init();
        window.requestAnimationFrame(animLoop);
    });
})();
