/*
 * Simple-mode task list for the job wizard (data + pure helpers, no DOM).
 *
 * Simple mode is organised by TASK in plain words, not by model. Every task names one frontier model, the
 * fallbacks that take over when it is retired or offline, the few inputs a non-technical user fills in, a
 * Quality preset where it matters, and a build() that produces the same job payload the Advanced form sends.
 * The list and the reasoning are in docs/model-lists-simple-advanced.md.
 *
 * app.js renders from SimpleTasks.TASKS (App.renderSimpleModeCategories / renderSimpleTaskForm / submitInlineJob).
 * Loaded in the browser as window.SimpleTasks and in node (tests) through require().
 */
(function (root) {
    'use strict';

    // ------------------------------------------------------------------ icons (static, trusted markup)
    function svg(inner) {
        return '<svg width="28" height="28" viewBox="0 0 24 24" fill="none" stroke="white" stroke-width="2" ' +
            'stroke-linecap="round" stroke-linejoin="round">' + inner + '</svg>';
    }
    const ICONS = {
        fold: svg('<path d="M12 2L2 7l10 5 10-5-10-5z"/><path d="M2 17l10 5 10-5"/><path d="M2 12l10 5 10-5"/>'),
        bind: svg('<circle cx="8" cy="12" r="5"/><circle cx="17" cy="12" r="3"/><path d="M13 12h1"/>'),
        dock: svg('<circle cx="12" cy="12" r="9"/><path d="M8 12h8"/><path d="M12 8v8"/>'),
        binder: svg('<path d="M12 3c-3 2-5 5-5 9s2 7 5 9c3-2 5-5 5-9s-2-7-5-9z"/><path d="M12 3v18"/>' +
            '<circle cx="12" cy="8" r="1.5" fill="white"/><circle cx="12" cy="16" r="1.5" fill="white"/>'),
        mpnn: svg('<path d="M4 7h6M4 12h10M4 17h7"/><path d="M16 7l4 5-4 5"/>'),
        molecules: svg('<circle cx="8" cy="8" r="3"/><circle cx="16" cy="16" r="3"/><line x1="10" y1="10" x2="14" y2="14"/>' +
            '<circle cx="16" cy="8" r="2" fill="white" opacity="0.3"/>'),
        dna: svg('<path d="M6 3c0 3 2 5 6 5s6-2 6-5"/><path d="M6 21c0-3 2-5 6-5s6 2 6 5"/>' +
            '<path d="M6 12c0-2 2-3.5 6-3.5s6 1.5 6 3.5c0 2-2 3.5-6 3.5s-6-1.5-6-3.5"/>'),
        variant: svg('<path d="M3 12h4l2-6 4 12 2-6h6"/>'),
        cell: svg('<circle cx="12" cy="12" r="9"/><circle cx="12" cy="12" r="3"/><path d="M12 3v3M12 18v3M3 12h3M18 12h3"/>'),
    };

    // ------------------------------------------------------------------ small pure helpers
    const AA_RE = /^[ACDEFGHIKLMNPQRSTVWYXBZUO]+$/;
    const DNA_RE = /^[ACGTUN]+$/;

    /** Residues from pasted text: FASTA header lines, whitespace and digits (GenBank style) are dropped. */
    function cleanSequence(text) {
        return String(text || '')
            .split(/\r?\n/)
            .filter(function (line) { return !line.trim().startsWith('>'); })
            .join('')
            .replace(/[\s\d*-]/g, '')
            .toUpperCase();
    }

    function looksLikeSmiles(text) {
        const t = String(text || '').trim();
        return t.length > 0 && t.length <= 2000 && !/\s/.test(t) && /^[A-Za-z0-9@+\-\[\]()=#$:/\\.%*]+$/.test(t);
    }

    /** SMILES, SDF or MOL2 text pasted into a ligand cell. */
    function detectLigandFormat(text) {
        const t = String(text || '');
        if (t.indexOf('@<TRIPOS>') !== -1) return 'mol2';
        if (/M\s+END/.test(t) || t.indexOf('$$$$') !== -1) return 'sdf';
        return 'smiles';
    }

    /** {chain: {first, last, residues: [numbers]}} from the CA atoms of ATOM records. */
    function pdbChains(pdbText) {
        const chains = {};
        String(pdbText || '').split(/\r?\n/).forEach(function (line) {
            if (line.slice(0, 6) !== 'ATOM  ' || line.slice(12, 16).trim() !== 'CA') return;
            const alt = line.charAt(16);
            if (alt !== ' ' && alt !== 'A') return;
            const chain = line.charAt(21).trim() || 'A';
            const num = parseInt(line.slice(22, 26), 10);
            if (isNaN(num)) return;
            const c = chains[chain] || (chains[chain] = { residues: [] });
            if (c.residues.indexOf(num) === -1) c.residues.push(num);
        });
        Object.keys(chains).forEach(function (k) {
            const r = chains[k].residues.sort(function (a, b) { return a - b; });
            chains[k].first = r[0];
            chains[k].last = r[r.length - 1];
        });
        return chains;
    }

    /** Contiguous runs of residue numbers: [[1,50],[60,150]]. */
    function residueRuns(residues) {
        const runs = [];
        residues.forEach(function (n) {
            const last = runs[runs.length - 1];
            if (last && n === last[1] + 1) last[1] = n; else runs.push([n, n]);
        });
        return runs;
    }

    /**
     * RFdiffusion contig map for a binder: keep the target chain, then add a new chain of binderLen residues.
     * Example: "A1-150/0 80-80". Missing residues in the numbering become separate fixed segments.
     * Returns {contigs, chain} or {error}.
     */
    function targetContigs(pdbText, binderLen, chainWanted) {
        const chains = pdbChains(pdbText);
        const names = Object.keys(chains);
        if (!names.length) return { error: 'No protein chain was found in that structure file.' };
        const want = String(chainWanted || '').trim().toUpperCase();
        const chain = want || names[0];
        if (!chains[chain]) return { error: 'Chain ' + chain + ' is not in that structure (chains found: ' + names.join(', ') + ').' };
        const segs = residueRuns(chains[chain].residues).map(function (r) {
            return chain + r[0] + '-' + r[1];
        });
        const n = Math.round(binderLen);
        return { contigs: segs.join('/') + '/0 ' + n + '-' + n, chain: chain };
    }

    /** "A30, A33 A34" -> ["A30","A33","A34"] */
    function parseHotspots(text) {
        return String(text || '').split(/[\s,;]+/).map(function (s) { return s.trim().toUpperCase(); })
            .filter(function (s) { return s; });
    }

    function normaliseVariant(text) {
        let v = String(text || '').trim().replace(/\s+/g, '');
        if (!v) return '';
        if (!/^chr/i.test(v)) v = 'chr' + v;
        return v.replace(/^CHR/, 'chr');
    }
    const VARIANT_RE = /^chr(?:[0-9]{1,2}|X|Y|M|MT):\d+:[ACGTN]+>[ACGTN-]+$/i;

    function defaultsOf(model) {
        const out = {};
        ((model && model.custom_fields) || []).forEach(function (f) {
            if (f && f.default !== undefined && f.default !== null) out[f.name] = f.default;
        });
        return out;
    }

    // ------------------------------------------------------------------ Quality presets (per model, inside each field's allowed range)
    const QUALITY_LEVELS = [
        { id: 'fast', label: 'Fast', hint: 'A quick first look' },
        { id: 'standard', label: 'Standard', hint: 'Recommended' },
        { id: 'high', label: 'High', hint: 'Slowest, most careful' },
    ];
    const QUALITY = {
        'type-9': {
            fast: { recycling_steps: 2, sampling_steps: 20, diffusion_samples: 1 },
            standard: { recycling_steps: 3, sampling_steps: 50, diffusion_samples: 1 },
            high: { recycling_steps: 5, sampling_steps: 100, diffusion_samples: 3 },
        },
        'openfold3': {
            fast: { diffusion_samples: 1 }, standard: { diffusion_samples: 1 }, high: { diffusion_samples: 3 },
        },
        'diffdock': {
            fast: { num_poses: 5, steps: 10 }, standard: { num_poses: 10, steps: 18 }, high: { num_poses: 20, steps: 20 },
        },
    };
    function qualityParams(modelId, level) {
        const q = QUALITY[modelId];
        if (!q) return {};
        return Object.assign({}, q[level] || q.standard);
    }

    const CREATIVITY = { low: 0.3, medium: 0.7, high: 1.0 };

    // Tissue / cell type -> AlphaGenome 2 biosample condition CURIE. Empty uses organism default (K562 human / Liver mouse).
    const TISSUES = [
        { value: '', label: 'Default (K562 human / Liver mouse)' },
        { value: 'EFO:0002067', label: 'K562 (erythroleukemia cell line)' },
        { value: 'EFO:0001187', label: 'HepG2 (liver carcinoma cell line)' },
        { value: 'EFO:0002784', label: 'GM12878 (lymphoblastoid cell line)' },
        { value: 'UBERON:0000178_CL:0001054', label: 'Blood · CD14+ monocytes (composite)' },
        { value: 'UBERON:0000178_CL:0000084', label: 'Blood · T cells (composite)' },
        { value: 'UBERON:0000178_CL:0000236', label: 'Blood · B cells (composite)' },
        { value: 'UBERON:0000955', label: 'Brain' },
        { value: 'UBERON:0002107', label: 'Liver' },
        { value: 'UBERON:0002048', label: 'Lung' },
        { value: 'UBERON:0000948', label: 'Heart' },
        { value: 'UBERON:0002113', label: 'Kidney' },
        { value: 'UBERON:0001264', label: 'Pancreas' },
        { value: 'UBERON:0002106', label: 'Spleen' },
        { value: 'UBERON:0001157', label: 'Transverse colon' },
        { value: 'UBERON:0002097', label: 'Skin' },
    ];

    // ------------------------------------------------------------------ field kinds shared by several tasks
    const SEQ_FIELD = {
        name: 'sequence', kind: 'sequence', label: 'Protein sequence', required: true, uniprot: true,
        placeholder: '>My protein\nMKTVRQERLKSIVRILERSKEPVSGAQLAEELSVSRQVIVQDIAYLRSLGYNIVATPRGYVLAGG',
        help: 'Paste the amino-acid sequence (FASTA is fine), or fetch it from UniProt below.',
    };
    const DRUG_FIELD = {
        name: 'smiles', kind: 'smiles', label: 'Drug or molecule (SMILES)', required: true,
        placeholder: 'CC(=O)OC1=CC=CC=C1C(=O)O', help: 'The molecule written as a SMILES string, e.g. aspirin.',
    };

    function qualityOf(ctx) { return (ctx && ctx.quality) || 'standard'; }
    function base(ctx, model, extra) {
        // Every default of the model's own form, then the task's presets on top.
        return Object.assign({}, ctx.defaults || {}, extra || {});
    }

    // ------------------------------------------------------------------ the tasks
    const TASKS = [
        {
            id: 'fold', label: 'Predict a protein structure', description: 'See the 3D shape of a protein from its sequence',
            color: '#10b981', gradient: 'linear-gradient(135deg, #10b981, #0A6B43)', icon: ICONS.fold,
            models: ['type-9', 'openfold3'], quality: true,
            fields: [SEQ_FIELD],
            build: function (model, v, ctx) {
                const cp = base(ctx, model, qualityParams(model.id, qualityOf(ctx)));
                cp.molecule_type = 'protein';
                cp.ligand_input_type = 'none';
                if (model.id === 'type-9') cp.predict_affinity = false;
                return { input_type: 'sequence', sequence: cleanSequence(v.sequence), custom_params: cp };
            },
        },
        {
            id: 'bind', label: 'Predict how a drug binds a protein', description: 'Structure of the complex, plus how tightly it binds',
            color: '#0ea5e9', gradient: 'linear-gradient(135deg, #0ea5e9, #0369a1)', icon: ICONS.bind,
            models: ['type-9', 'openfold3'], quality: true,
            fields: [
                SEQ_FIELD,
                DRUG_FIELD,
                { name: 'affinity', kind: 'boolean', label: 'Also estimate binding strength', models: ['type-9'], default: true,
                  help: 'Adds an affinity estimate. Takes longer.' },
            ],
            build: function (model, v, ctx) {
                const cp = base(ctx, model, qualityParams(model.id, qualityOf(ctx)));
                cp.molecule_type = 'protein';
                cp.ligand_input_type = 'smiles';
                cp.ligand_smiles = String(v.smiles || '').trim();
                if (model.id === 'type-9') cp.predict_affinity = !!v.affinity;
                return { input_type: 'sequence', sequence: cleanSequence(v.sequence), custom_params: cp };
            },
        },
        {
            id: 'dock', label: 'Dock a molecule into a structure', description: 'Find where a molecule sits on a known protein',
            color: '#a855f7', gradient: 'linear-gradient(135deg, #a855f7, #9333ea)', icon: ICONS.dock,
            models: ['diffdock'], quality: true,
            fields: [
                { name: 'protein', kind: 'file', label: 'Protein structure', required: true, exts: ['pdb'],
                  help: 'A PDB file from this project. Upload one in the Files tab first if the list is empty.' },
                { name: 'ligand', kind: 'ligand', label: 'Molecule to dock', required: true,
                  placeholder: 'CC(=O)OC1=CC=CC=C1C(=O)O', help: 'A SMILES string, or paste SDF/MOL2 text.' },
            ],
            build: function (model, v, ctx) {
                const cp = base(ctx, model, qualityParams('diffdock', qualityOf(ctx)));
                delete cp.protein;
                const text = String(v.ligand || '').trim();
                cp.ligand = text;
                cp.ligand_file_type = detectLigandFormat(text);
                return { input_type: 'file', file_id: v.protein, custom_params: cp };
            },
        },
        {
            id: 'binder', label: 'Design a protein that binds a target', description: 'Generate a new protein backbone around your target',
            color: '#8b5cf6', gradient: 'linear-gradient(135deg, #8b5cf6, #7c3aed)', icon: ICONS.binder,
            models: ['type-12'], needsStructureText: 'target',
            fields: [
                { name: 'target', kind: 'file', label: 'Target structure', required: true, exts: ['pdb'],
                  help: 'The protein the new binder should attach to (PDB file).' },
                { name: 'length', kind: 'number', label: 'Binder length (amino acids)', required: true, default: 80, min: 30, max: 250, step: 5,
                  help: 'How long the new protein should be.' },
                { name: 'designs', kind: 'number', label: 'How many designs', default: 1, min: 1, max: 4, step: 1 },
                { name: 'hotspots', kind: 'text', label: 'Residues to touch (optional)', placeholder: 'A30, A33, A34',
                  help: 'Chain letter and residue number, separated by commas.' },
                { name: 'chain', kind: 'text', label: 'Target chain (optional)', placeholder: 'A',
                  help: 'Leave empty to use the first chain.' },
            ],
            build: function (model, v, ctx) {
                const tc = targetContigs(ctx.structureText, Number(v.length), v.chain);
                if (tc.error) return { error: tc.error };
                const cp = base(ctx, model, {});
                delete cp.input_pdb;
                cp.contigs = tc.contigs;
                cp.num_designs = Math.round(Number(v.designs) || 1);
                const hs = parseHotspots(v.hotspots);
                if (hs.length) cp.hotspot_res = hs;
                return { input_type: 'pdb', file_id: v.target, custom_params: cp };
            },
        },
        {
            id: 'mpnn', label: 'Design sequences for a structure', description: 'Get amino-acid sequences that fold into your backbone',
            color: '#6366f1', gradient: 'linear-gradient(135deg, #6366f1, #4338ca)', icon: ICONS.mpnn,
            models: ['proteinmpnn'],
            fields: [
                { name: 'structure', kind: 'file', label: 'Protein structure', required: true, exts: ['pdb'],
                  help: 'A PDB file from this project.' },
                { name: 'count', kind: 'number', label: 'How many sequences', required: true, default: 4, min: 1, max: 20, step: 1 },
            ],
            build: function (model, v, ctx) {
                const cp = base(ctx, model, {});
                delete cp.input_pdb;
                cp.num_seq_per_target = Math.round(Number(v.count) || 4);
                cp.sampling_temp = '0.1';
                return { input_type: 'file', file_id: v.structure, custom_params: cp };
            },
        },
        {
            id: 'molecules', label: 'Design or improve small molecules', description: 'Start from one molecule, get better-scoring variants',
            color: '#ec4899', gradient: 'linear-gradient(135deg, #ec4899, #db2777)', icon: ICONS.molecules,
            models: ['molmim', 'genmol'],
            fields: [
                { name: 'smiles', kind: 'smiles', label: 'Starting molecule (SMILES)', required: true,
                  placeholder: 'CC(=O)OC1=CC=CC=C1C(=O)O', help: 'The molecule to improve, written as a SMILES string.' },
                { name: 'count', kind: 'number', label: 'How many molecules', required: true, default: 10, min: 1, max: 100, step: 1 },
                { name: 'goal', kind: 'select', label: 'Improve for', default: 'qed',
                  options: [{ value: 'qed', label: 'Drug-likeness (QED)' }, { value: 'logp', label: 'Lipophilicity (logP)' }] },
            ],
            build: function (model, v, ctx) {
                const smi = String(v.smiles || '').trim();
                const cp = base(ctx, model, {});
                cp.num_molecules = Math.round(Number(v.count) || 10);
                if (model.id === 'genmol') {
                    cp.smiles = smi;
                    cp.scoring = v.goal === 'logp' ? 'LogP' : 'QED';
                } else {
                    cp.smi = smi;
                    cp.property_name = v.goal === 'logp' ? 'plogp' : 'QED';
                }
                cp.smiles_input_source = 'text';
                return { input_type: 'sequence', sequence: smi, custom_params: cp };
            },
        },
        {
            id: 'dna', label: 'Generate DNA', description: 'Continue a DNA sequence with a genome language model',
            color: '#f97316', gradient: 'linear-gradient(135deg, #f97316, #ea580c)', icon: ICONS.dna,
            models: ['evo2'],
            fields: [
                { name: 'prompt', kind: 'sequence', label: 'Starting DNA', required: true, alphabet: 'dna',
                  placeholder: 'ATGGCGTACGTTAGC', help: 'The DNA the model should continue (A, C, G, T).' },
                { name: 'length', kind: 'number', label: 'Bases to generate', required: true, default: 200, min: 1, max: 1200, step: 10 },
                { name: 'creativity', kind: 'select', label: 'Variety', default: 'medium',
                  options: [{ value: 'low', label: 'Low: stays close to likely DNA' }, { value: 'medium', label: 'Medium' },
                            { value: 'high', label: 'High: more varied' }] },
            ],
            build: function (model, v, ctx) {
                const cp = base(ctx, model, {});
                cp.num_tokens = Math.round(Number(v.length) || 200);
                cp.temperature = CREATIVITY[v.creativity] || CREATIVITY.medium;
                cp.top_k = 3;
                return { input_type: 'sequence', sequence: cleanSequence(v.prompt), custom_params: cp };
            },
        },
        {
            id: 'variant', label: 'What does this DNA variant do?', description: 'Predict a variant\'s effect on gene regulation',
            color: '#14b8a6', gradient: 'linear-gradient(135deg, #14b8a6, #0f766e)', icon: ICONS.variant,
            models: ['alphagenome'],
            fields: [
                { name: 'variant', kind: 'text', label: 'Variant', required: true, placeholder: 'chr22:36201698:A>C',
                  help: 'Chromosome, position, reference and alternate base (human hg38 or mouse mm10).' },
                { name: 'organism', kind: 'select', label: 'Organism', default: 'HOMO_SAPIENS',
                  options: [{ value: 'HOMO_SAPIENS', label: 'Human' }, { value: 'MUS_MUSCULUS', label: 'Mouse' }] },
                { name: 'tissue', kind: 'select', label: 'Biosample / tissue condition (AlphaGenome 2)', default: '', options: TISSUES,
                  help: 'AlphaGenome 2 biosample condition (single tissue/cell line or composite organ+cell-type). Defaults to K562 (human) or Liver (mouse).' },
            ],
            build: function (model, v, ctx) {
                const cp = base(ctx, model, {});
                cp.api_version = 'v2';
                cp.model_version = 'ALL_FOLDS';
                cp.prediction_mode = 'variant';
                cp.variant_str = normaliseVariant(v.variant);
                cp.organism = v.organism || 'HOMO_SAPIENS';
                cp.requested_outputs = 'RNA_SEQ,DNASE,ATAC,CAGE,METHYLATION';
                cp.run_variant_scorers = true;
                if (v.tissue) cp.condition = v.tissue;
                return { input_type: 'sequence', sequence: '', custom_params: cp };
            },
        },
        {
            id: 'cell', label: 'How does a cell respond to a drug or gene knockdown?', description: 'Predict changes in gene expression',
            color: '#eab308', gradient: 'linear-gradient(135deg, #eab308, #a16207)', icon: ICONS.cell,
            models: ['cellgemma'], custom: 'cellgemma', fields: [],
        },
    ];

    // ------------------------------------------------------------------ lookups
    function byId(id) {
        return TASKS.filter(function (t) { return t.id === id; })[0] || null;
    }

    /** First usable model of the task: {model, fallback}. Models come from /api/available_models. */
    function resolveModel(task, models) {
        for (let i = 0; i < task.models.length; i++) {
            const m = (models || []).filter(function (x) {
                return x.id === task.models[i] && x.is_active !== false && x.ui_state !== 'retired';
            })[0];
            if (m) return { model: m, fallback: i > 0 };
        }
        return { model: null, fallback: false };
    }

    function fieldsFor(task, modelId) {
        return (task.fields || []).filter(function (f) { return !f.models || f.models.indexOf(modelId) !== -1; });
    }

    // ------------------------------------------------------------------ validation: '' when fine, else a sentence for the user
    function validate(task, model, values) {
        const v = values || {};
        const fields = fieldsFor(task, model && model.id);
        for (let i = 0; i < fields.length; i++) {
            const f = fields[i];
            const raw = v[f.name];
            const empty = raw === undefined || raw === null || String(raw).trim() === '';
            if (empty) {
                if (f.required) return 'Please fill in "' + f.label + '".';
                continue;
            }
            if (f.kind === 'sequence') {
                const seq = cleanSequence(raw);
                if (f.alphabet === 'dna') {
                    if (!DNA_RE.test(seq) || seq.length < 4) return '"' + f.label + '" must be DNA letters (A, C, G, T), at least 4.';
                } else {
                    if (!AA_RE.test(seq)) return '"' + f.label + '" has letters that are not amino acids.';
                    if (seq.length < 5) return '"' + f.label + '" is too short.';
                }
            } else if (f.kind === 'smiles') {
                if (!looksLikeSmiles(raw)) return '"' + f.label + '" does not look like a SMILES string (no spaces allowed).';
            } else if (f.kind === 'number') {
                const n = Number(raw);
                if (isNaN(n)) return '"' + f.label + '" must be a number.';
                if (f.min !== undefined && n < f.min) return '"' + f.label + '" must be at least ' + f.min + '.';
                if (f.max !== undefined && n > f.max) return '"' + f.label + '" must be at most ' + f.max + '.';
            }
        }
        if (task.id === 'variant') {
            if (!VARIANT_RE.test(normaliseVariant(v.variant))) {
                return 'Write the variant as chromosome:position:ref>alt, for example chr22:36201698:A>C.';
            }
        }
        return '';
    }

    /** Job payload for the task, or {error}. ctx: {defaults, quality, structureText}. */
    function buildJob(task, model, values, ctx) {
        const problem = validate(task, model, values);
        if (problem) return { error: problem };
        if (typeof task.build !== 'function') return { error: 'This task has no form.' };
        const out = task.build(model, values, Object.assign({ defaults: {}, quality: 'standard' }, ctx || {}));
        if (out && out.error) return out;
        return { job: out };
    }

    /** [{label, value}] lines for the review step. */
    function summary(task, model, values, quality) {
        const rows = [{ label: 'Task', value: task.label }];
        fieldsFor(task, model && model.id).forEach(function (f) {
            const raw = (values || {})[f.name];
            if (raw === undefined || raw === null || raw === '') return;
            let shown = raw;
            if (f.kind === 'boolean') shown = raw ? 'Yes' : 'No';
            else if (f.kind === 'select') {
                const o = (f.options || []).filter(function (x) { return x.value === raw; })[0];
                shown = o ? o.label : raw;
            } else if (f.kind === 'sequence') {
                const s = f.alphabet === 'dna' ? cleanSequence(raw) : cleanSequence(raw);
                shown = s.length > 24 ? s.slice(0, 24) + '… (' + s.length + ')' : s;
            } else if (f.kind === 'file') {
                shown = (values && values['_label_' + f.name]) || raw;
            } else {
                shown = String(raw);
                if (shown.length > 40) shown = shown.slice(0, 40) + '…';
            }
            rows.push({ label: f.label, value: String(shown) });
        });
        if (task.quality && QUALITY[model && model.id]) {
            const q = QUALITY_LEVELS.filter(function (l) { return l.id === (quality || 'standard'); })[0];
            if (q) rows.push({ label: 'Quality', value: q.label });
        }
        return rows;
    }

    // Navigation only. A model can appear in more than one field.
    const fields = {
        'Genetics': ['dna', 'variant', 'cell'],
        'Folding': ['fold', 'bind'],
        'Small molecules': ['bind', 'dock', 'molecules'],
        'Protein design': ['binder', 'mpnn'],
    };
    const libraryIds = {
        'Genetics': ['dnabert2', 'nucleotide-transformer', 'segmentnt', 'type-8'],
        'Folding': ['type-0', 'type-2', 'esmfold', 'alphafold2', 'alphafold3', 'omegafold', 'chai1', 'boltz2', 'bioemu2'],
        'Small molecules': ['type-3', 'admet-ai', 'chemberta', 'gnina', 'reinvent4', 'p2rank', 'boltz2'],
        'Protein design': ['type-4', 'rfdiffusion', 'ligandmpnn', 'thermompnn'],
    };
    function jobFields(taskId, modelId) {
        return Object.keys(fields).filter(field => taskId
            ? fields[field].includes(taskId)
            : libraryIds[field].includes(modelId) ||
              TASKS.some(task => fields[field].includes(task.id) && task.models.includes(modelId)));
    }

    function mountFieldPicker(panel, userModels) {
        if (!panel) return;
        const grid = panel.querySelector('.simple-category-grid, .model-selection-grid');
        if (!grid) return;
        const ids = new Map(userModels.map(m => ['user-' + m.id, m.library_id]));
        const cards = Array.from(grid.children).filter(el => el.matches('.simple-category-card, .model-selection-card'));
        const groups = cards.map(card => jobFields(card.dataset.categoryId, ids.get(card.dataset.modelId) || card.dataset.modelId));
        const options = Object.keys(fields).filter(field => groups.some(group => group.includes(field)));
        if (groups.some(group => !group.length)) options.push('Other');
        if (options.length < 2) return;
        const bar = document.createElement('div');
        bar.className = 'job-field-picker';
        bar.setAttribute('role', 'group');
        bar.setAttribute('aria-label', 'Filter by field');
        bar.style.cssText = 'display:flex;flex-wrap:wrap;gap:var(--space-2);margin-bottom:var(--space-4)';
        const headings = Array.from(grid.children).filter(el => el.querySelector('h4'));
        function select(field) {
            for (const button of bar.children) {
                const active = button.dataset.field === field;
                button.setAttribute('aria-pressed', String(active));
                button.className = 'btn btn-sm ' + (active ? 'btn-primary' : 'btn-secondary');
            }
            cards.forEach((card, i) => {
                const visible = field === 'All' || (field === 'Other' ? !groups[i].length : groups[i].includes(field));
                card.style.display = visible ? '' : 'none';
            });
            for (const heading of headings) {
                let el = heading.nextElementSibling;
                while (el && cards.includes(el) && el.style.display === 'none') el = el.nextElementSibling;
                heading.style.display = field === 'All' || cards.includes(el) ? '' : 'none';
            }
        }
        for (const field of ['All', ...options]) {
            const button = document.createElement('button');
            button.type = 'button';
            button.dataset.field = field;
            const count = groups.filter(g => field === 'All' || (field === 'Other' ? !g.length : g.includes(field))).length;
            button.textContent = field + ' (' + count + ')';
            button.addEventListener('click', () => select(field));
            bar.appendChild(button);
        }
        grid.before(bar);
        select('All');
    }

    const api = {
        jobFields, mountFieldPicker,
        TASKS: TASKS, QUALITY: QUALITY, QUALITY_LEVELS: QUALITY_LEVELS, CREATIVITY: CREATIVITY, TISSUES: TISSUES,
        byId: byId, resolveModel: resolveModel, fieldsFor: fieldsFor, validate: validate, buildJob: buildJob, summary: summary,
        qualityParams: qualityParams, defaultsOf: defaultsOf, hasQuality: function (task, modelId) { return !!(task.quality && QUALITY[modelId]); },
        cleanSequence: cleanSequence, looksLikeSmiles: looksLikeSmiles, detectLigandFormat: detectLigandFormat,
        pdbChains: pdbChains, targetContigs: targetContigs, parseHotspots: parseHotspots, normaliseVariant: normaliseVariant,
    };

    if (typeof module !== 'undefined' && module.exports) module.exports = api;
    else root.SimpleTasks = api;
})(typeof window !== 'undefined' ? window : this);
