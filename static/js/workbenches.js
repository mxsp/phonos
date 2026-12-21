/* Phase 4 — Biological Data Workbenches (9 integrated scientific workbenches).
   Shares project permissions, revisioned snapshots, Analytics export and Pandora context. */
(function (global) {
    'use strict';

    const P = () => global.PhonosWorkbenchParsers;
    const esc = (v) => String(v ?? '').replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;').replaceAll('"', '&quot;');
    const fmt = (n, d = 2) => (Number.isFinite(Number(n)) ? Number(Number(n).toFixed(d)).toLocaleString('en-US') : '—');

    const CATALOG = [
        { id: 'microscopy', name: 'Microscopy', sub: 'TIFF, OME-TIFF, channels, calibration & annotations', accept: '.tif,.tiff,.png,.jpg,.jpeg,.webp' },
        { id: 'genomics', name: 'Genomics', sub: 'Genome browser, annotations, BED & VCF visualization', accept: '.bed,.vcf,.gff,.gff3,.gtf,.tsv' },
        { id: 'transcriptomics', name: 'Transcriptomics', sub: 'Expression matrices, volcano/MA plots & metadata', accept: '.csv,.tsv' },
        { id: 'proteomics', name: 'Proteomics', sub: 'MS/MS spectrum viewer, protein tables & IDs', accept: '.mgf,.csv,.tsv' },
        { id: 'metabolomics', name: 'Metabolomics', sub: 'Chromatograms, peak tables & compound references', accept: '.csv,.tsv' },
        { id: 'flow_cytometry', name: 'Flow Cytometry', sub: 'FCS import, scatter plots & population gating', accept: '.fcs,.csv,.tsv' },
        { id: 'pathology', name: 'Pathology', sub: 'Tiled slide viewport, ROIs & annotations', accept: '.tif,.tiff,.png,.jpg,.jpeg,.webp' },
        { id: 'chemistry', name: 'Chemistry', sub: '2D molecule editor, compound library & properties', accept: '.smi,.smiles,.csv,.tsv,.sdf,.mol' },
        { id: 'ecology', name: 'Ecology', sub: 'Geospatial observations, diversity & distribution maps', accept: '.geojson,.json,.csv,.tsv' },
    ];

    let root = null;
    let activeWb = 'microscopy';
    let projects = [];
    let selectedProjectId = '';
    let savedRecords = [];
    let state = {};

    function defaultState(wb) {
        if (wb === 'microscopy') {
            return {
                title: 'HeLa Fluorescence Stack (Demo)',
                umPerPx: 0.325,
                tiffMeta: { width: 512, height: 320, bitsPerSample: 16, samplesPerPixel: 3, isOme: true },
                channels: [
                    { name: 'DAPI (Nuclei)', color: '#3b82f6', visible: true, gain: 1.0 },
                    { name: 'GFP (Tubulin)', color: '#30d158', visible: true, gain: 1.0 },
                    { name: 'RFP (Mitochondria)', color: '#ff453a', visible: true, gain: 0.9 },
                ],
                annotations: [
                    { id: 1, label: 'Mitotic cell', x: 165, y: 120, area_um2: 142.4 },
                    { id: 2, label: 'Nuclear cluster', x: 355, y: 185, area_um2: 218.6 },
                ],
                imageBitmap: null,
            };
        }
        if (wb === 'genomics') {
            return {
                title: 'TP53 Locus (GRCh38 Demo)',
                chrom: 'chr17',
                viewStart: 7668000,
                viewEnd: 7688000,
                selected: null,
                features: [
                    { chrom: 'chr17', start: 7669609, end: 7670715, name: 'TP53_Exon11', score: 920, strand: '-', kind: 'exon' },
                    { chrom: 'chr17', start: 7673535, end: 7674290, name: 'TP53_Exon7-8', score: 980, strand: '-', kind: 'exon' },
                    { chrom: 'chr17', start: 7674859, end: 7675236, name: 'TP53_Exon5-6', score: 990, strand: '-', kind: 'exon' },
                    { chrom: 'chr17', start: 7676382, end: 7676622, name: 'TP53_Exon4', score: 870, strand: '-', kind: 'exon' },
                    { chrom: 'chr17', start: 7684000, end: 7687490, name: 'TP53_Promoter', score: 810, strand: '-', kind: 'regulatory' },
                ],
                variants: [
                    { chrom: 'chr17', pos: 7673802, id: 'rs28934576', ref: 'C', alt: 'T', qual: 99.4, filter: 'PASS', impact: 'HIGH', info: 'p.Arg273His' },
                    { chrom: 'chr17', pos: 7674220, id: 'rs121912651', ref: 'C', alt: 'T', qual: 96.2, filter: 'PASS', impact: 'HIGH', info: 'p.Arg248Gln' },
                    { chrom: 'chr17', pos: 7675088, id: 'rs28934578', ref: 'C', alt: 'T', qual: 91.8, filter: 'PASS', impact: 'MODERATE', info: 'p.Arg175His' },
                    { chrom: 'chr17', pos: 7676154, id: 'rs1042522', ref: 'G', alt: 'C', qual: 88.0, filter: 'PASS', impact: 'LOW', info: 'p.Pro72Arg' },
                    { chrom: 'chr17', pos: 7685210, id: 'rs17878362', ref: 'A', alt: 'G', qual: 62.5, filter: 'PASS', impact: 'MODIFIER', info: 'promoter_5UTR' },
                ],
            };
        }
        if (wb === 'transcriptomics') {
            const raw = [
                { gene: 'IFIT1', Ctrl_1: 42, Ctrl_2: 48, Ctrl_3: 45, Treat_1: 680, Treat_2: 720, Treat_3: 695 },
                { gene: 'ISG15', Ctrl_1: 55, Ctrl_2: 52, Ctrl_3: 59, Treat_1: 540, Treat_2: 510, Treat_3: 565 },
                { gene: 'MX1', Ctrl_1: 31, Ctrl_2: 29, Ctrl_3: 35, Treat_1: 390, Treat_2: 412, Treat_3: 378 },
                { gene: 'STAT1', Ctrl_1: 120, Ctrl_2: 115, Ctrl_3: 128, Treat_1: 340, Treat_2: 355, Treat_3: 332 },
                { gene: 'CXCL10', Ctrl_1: 18, Ctrl_2: 22, Ctrl_3: 19, Treat_1: 445, Treat_2: 468, Treat_3: 430 },
                { gene: 'MYC', Ctrl_1: 480, Ctrl_2: 460, Ctrl_3: 495, Treat_1: 135, Treat_2: 122, Treat_3: 148 },
                { gene: 'CDK4', Ctrl_1: 310, Ctrl_2: 325, Ctrl_3: 298, Treat_1: 98, Treat_2: 105, Treat_3: 92 },
                { gene: 'CCND1', Ctrl_1: 520, Ctrl_2: 505, Ctrl_3: 538, Treat_1: 195, Treat_2: 208, Treat_3: 182 },
                { gene: 'GAPDH', Ctrl_1: 1420, Ctrl_2: 1390, Ctrl_3: 1455, Treat_1: 1410, Treat_2: 1430, Treat_3: 1395 },
                { gene: 'ACTB', Ctrl_1: 1890, Ctrl_2: 1920, Ctrl_3: 1850, Treat_1: 1880, Treat_2: 1905, Treat_3: 1865 },
                { gene: 'RPL13A', Ctrl_1: 920, Ctrl_2: 940, Ctrl_3: 905, Treat_1: 912, Treat_2: 935, Treat_3: 928 },
                { gene: 'BCL2', Ctrl_1: 210, Ctrl_2: 224, Ctrl_3: 198, Treat_1: 82, Treat_2: 75, Treat_3: 89 },
                { gene: 'CDKN1A', Ctrl_1: 68, Ctrl_2: 74, Ctrl_3: 65, Treat_1: 285, Treat_2: 298, Treat_3: 274 },
                { gene: 'VEGFA', Ctrl_1: 190, Ctrl_2: 185, Ctrl_3: 204, Treat_1: 175, Treat_2: 192, Treat_3: 181 },
            ];
            return {
                title: 'Interferon Response RNA-seq (Demo)',
                plotMode: 'volcano',
                fcCut: 1.0,
                pCut: 0.05,
                rows: P().computeDifferentialExpression(raw, ['Ctrl_1', 'Ctrl_2', 'Ctrl_3'], ['Treat_1', 'Treat_2', 'Treat_3'], 'gene'),
                metadata: { conditions: ['Ctrl (n=3)', 'Treat (n=3)'] },
            };
        }
        if (wb === 'proteomics') {
            return {
                title: 'Tryptic Peptide MS/MS (Demo)',
                peptide: 'VLSPADKTNVK',
                precursorMz: 586.34,
                charge: '2+',
                mzMin: 100,
                mzMax: 1100,
                peaks: [
                    { mz: 147.11, intensity: 42, ion: 'y1+' },
                    { mz: 213.16, intensity: 58, ion: 'b2+' },
                    { mz: 246.18, intensity: 71, ion: 'y2+' },
                    { mz: 300.19, intensity: 35, ion: 'b3+' },
                    { mz: 360.22, intensity: 86, ion: 'y3+' },
                    { mz: 397.24, intensity: 49, ion: 'b4+' },
                    { mz: 461.27, intensity: 100, ion: 'y4+' },
                    { mz: 589.37, intensity: 92, ion: 'y5+' },
                    { mz: 704.39, intensity: 67, ion: 'y6+' },
                    { mz: 775.43, intensity: 53, ion: 'y7+' },
                    { mz: 872.48, intensity: 78, ion: 'y8+' },
                    { mz: 959.52, intensity: 44, ion: 'y9+' },
                ],
                proteins: [
                    { accession: 'P69905', protein: 'HBA_HUMAN', peptides: 14, coverage_pct: 68.4, score: 184.2, fdr: 0.001 },
                    { accession: 'P68871', protein: 'HBB_HUMAN', peptides: 12, coverage_pct: 61.9, score: 162.7, fdr: 0.001 },
                    { accession: 'P02768', protein: 'ALBU_HUMAN', peptides: 21, coverage_pct: 42.1, score: 215.0, fdr: 0.001 },
                    { accession: 'P60709', protein: 'ACTB_HUMAN', peptides: 9, coverage_pct: 33.5, score: 118.4, fdr: 0.004 },
                ],
            };
        }
        if (wb === 'metabolomics') {
            const pts = [];
            const refs = [
                { rt: 2.1, amp: 64000, sigma: 0.16, compound: 'L-Lactate', mz: 89.024, formula: 'C3H6O3' },
                { rt: 4.3, amp: 118000, sigma: 0.21, compound: 'Citrate', mz: 191.019, formula: 'C6H8O7' },
                { rt: 6.8, amp: 89000, sigma: 0.19, compound: 'L-Glutamate', mz: 146.045, formula: 'C5H9NO4' },
                { rt: 9.2, amp: 142000, sigma: 0.22, compound: 'ATP', mz: 505.988, formula: 'C10H16N5O13P3' },
                { rt: 12.1, amp: 76000, sigma: 0.24, compound: 'NAD+', mz: 662.101, formula: 'C21H27N7O14P2' },
            ];
            for (let i = 0; i <= 150; i++) {
                const rt = Math.round(i * 0.1 * 10) / 10;
                let intensity = 2200 + Math.sin(i * 0.7) * 450;
                let compound = '', mz = null;
                for (const c of refs) {
                    const contrib = c.amp * Math.exp(-0.5 * ((rt - c.rt) / c.sigma) ** 2);
                    intensity += contrib;
                    if (Math.abs(rt - c.rt) < 0.06) { compound = c.compound; mz = c.mz; }
                }
                pts.push({ rt, intensity: Math.round(intensity), compound, mz });
            }
            return {
                title: 'Central Carbon LC-MS TIC (Demo)',
                prominence: 0.15,
                points: pts,
                peaks: P().detectChromatogramPeaks(pts, 0.15),
                library: refs,
            };
        }
        if (wb === 'flow_cytometry') {
            const events = [];
            const clusters = [
                { n: 180, fx: 220, fy: 180, cd3: 120, cd4: 80, cd8: 90, sx: 45, sy: 40 },
                { n: 260, fx: 480, fy: 260, cd3: 780, cd4: 820, cd8: 110, sx: 55, sy: 48 },
                { n: 210, fx: 510, fy: 290, cd3: 810, cd4: 130, cd8: 840, sx: 52, sy: 44 },
                { n: 150, fx: 720, fy: 650, cd3: 140, cd4: 110, cd8: 120, sx: 65, sy: 70 },
            ];
            let seed = 42;
            const rand = () => { seed = (seed * 1664525 + 1013904223) % 4294967296; return seed / 4294967296; };
            const gauss = () => Math.sqrt(-2 * Math.log(Math.max(1e-6, rand()))) * Math.cos(2 * Math.PI * rand());
            for (const c of clusters) {
                for (let i = 0; i < c.n; i++) {
                    events.push({
                        'FSC-A': Math.max(10, Math.round(c.fx + gauss() * c.sx)),
                        'SSC-A': Math.max(10, Math.round(c.fy + gauss() * c.sy)),
                        'CD3-FITC': Math.max(5, Math.round(c.cd3 + gauss() * 70)),
                        'CD4-PE': Math.max(5, Math.round(c.cd4 + gauss() * 65)),
                        'CD8-APC': Math.max(5, Math.round(c.cd8 + gauss() * 65)),
                    });
                }
            }
            const defaultGate = { name: 'CD4+ T cells', xKey: 'CD4-PE', yKey: 'CD8-APC', xMin: 520, xMax: 980, yMin: 10, yMax: 320 };
            return {
                title: 'PBMC Immunophenotyping FCS 3.1 (Demo)',
                channels: ['FSC-A', 'SSC-A', 'CD3-FITC', 'CD4-PE', 'CD8-APC'],
                xKey: 'CD4-PE',
                yKey: 'CD8-APC',
                logScale: false,
                events,
                gates: [{ ...defaultGate, ...P().evaluateGate(events, defaultGate.xKey, defaultGate.yKey, defaultGate) }],
            };
        }
        if (wb === 'pathology') {
            return {
                title: 'H&E Biopsy Whole-Slide Tile Viewport (Demo)',
                zoom: 1.5,
                panX: 0,
                panY: 0,
                umPerPx: 0.5,
                drawLabel: 'Tumor',
                drawMode: true,
                rois: [
                    { id: 1, label: 'Tumor', x: 140, y: 95, w: 120, h: 90, area_um2: 2700 },
                    { id: 2, label: 'Immune infiltrate', x: 320, y: 180, w: 95, h: 75, area_um2: 1781.3 },
                ],
                imageBitmap: null,
            };
        }
        if (wb === 'chemistry') {
            return {
                title: 'Kinase Lead Series (Demo)',
                activeElement: 'C',
                bondOrder: 1,
                smilesInput: 'CC(=O)Oc1ccccc1C(=O)O',
                atoms: [
                    { id: 1, el: 'C', x: 180, y: 140 }, { id: 2, el: 'C', x: 230, y: 112 },
                    { id: 3, el: 'C', x: 280, y: 140 }, { id: 4, el: 'C', x: 280, y: 196 },
                    { id: 5, el: 'C', x: 230, y: 224 }, { id: 6, el: 'C', x: 180, y: 196 },
                    { id: 7, el: 'O', x: 330, y: 112 }, { id: 8, el: 'C', x: 330, y: 224 },
                    { id: 9, el: 'O', x: 380, y: 196 }, { id: 10, el: 'O', x: 330, y: 280 },
                ],
                bonds: [
                    { a: 1, b: 2, order: 2 }, { a: 2, b: 3, order: 1 }, { a: 3, b: 4, order: 2 },
                    { a: 4, b: 5, order: 1 }, { a: 5, b: 6, order: 2 }, { a: 6, b: 1, order: 1 },
                    { a: 3, b: 7, order: 1 }, { a: 4, b: 8, order: 1 }, { a: 8, b: 9, order: 2 }, { a: 8, b: 10, order: 1 },
                ],
                compounds: [
                    { name: 'Aspirin', smiles: 'CC(=O)Oc1ccccc1C(=O)O', formula: 'C9H8O4', mw: 180.16, logp: 1.31, tpsa: 63.6, hbd: 1, hba: 4, ro5_violations: 0, lipinski_pass: true },
                    { name: 'Caffeine', smiles: 'Cn1cnc2c1c(=O)n(C)c(=O)n2C', formula: 'C8H10N4O2', mw: 194.19, logp: -1.03, tpsa: 61.8, hbd: 0, hba: 6, ro5_violations: 0, lipinski_pass: true },
                    { name: 'Ibuprofen', smiles: 'CC(C)Cc1ccc(cc1)C(C)C(=O)O', formula: 'C13H18O2', mw: 206.28, logp: 3.07, tpsa: 37.3, hbd: 1, hba: 2, ro5_violations: 0, lipinski_pass: true },
                ],
            };
        }
        return {
            title: 'Alpine Watershed Biodiversity Survey (Demo)',
            speciesFilter: 'All',
            rows: [
                { species: 'Salmo trutta', lat: 47.42, lon: 11.08, count: 24, habitat: 'Stream', date: '2026-05-12' },
                { species: 'Cottus gobio', lat: 47.49, lon: 11.21, count: 18, habitat: 'Riffle', date: '2026-05-12' },
                { species: 'Cinclus cinclus', lat: 47.38, lon: 11.35, count: 6, habitat: 'Riparian', date: '2026-05-13' },
                { species: 'Salamandra atra', lat: 47.55, lon: 10.95, count: 11, habitat: 'Alpine Meadow', date: '2026-05-14' },
                { species: 'Salmo trutta', lat: 47.61, lon: 11.42, count: 31, habitat: 'Stream', date: '2026-05-15' },
                { species: 'Rana temporaria', lat: 47.44, lon: 11.51, count: 29, habitat: 'Wetland', date: '2026-05-16' },
                { species: 'Cottus gobio', lat: 47.34, lon: 10.89, count: 14, habitat: 'Riffle', date: '2026-05-17' },
            ],
        };
    }

    function getState(wb = activeWb) {
        if (!state[wb]) state[wb] = defaultState(wb);
        return state[wb];
    }

    function publishContext() {
        const s = getState(activeWb);
        global.PhonosWorkbenchContext = {
            workbench: activeWb,
            title: s.title,
            projectId: selectedProjectId ? Number(selectedProjectId) : null,
            summary: CATALOG.find((c) => c.id === activeWb)?.sub || '',
        };
    }

    function currentTableRows() {
        const s = getState(activeWb);
        if (activeWb === 'microscopy') return s.annotations || [];
        if (activeWb === 'genomics') return [...(s.variants || []), ...(s.features || [])];
        if (activeWb === 'transcriptomics') return s.rows || [];
        if (activeWb === 'proteomics') return s.proteins || [];
        if (activeWb === 'metabolomics') return s.peaks || [];
        if (activeWb === 'flow_cytometry') return (s.events || []).slice(0, 2000);
        if (activeWb === 'pathology') return s.rois || [];
        if (activeWb === 'chemistry') return s.compounds || [];
        return s.rows || [];
    }

    function buildPayload() {
        const s = getState(activeWb);
        if (activeWb === 'microscopy') return { channels: s.channels, annotations: s.annotations, metadata: { um_per_px: s.umPerPx, ...s.tiffMeta } };
        if (activeWb === 'genomics') return { features: s.features, variants: s.variants, metadata: { reference_genome: 'GRCh38', chrom: s.chrom } };
        if (activeWb === 'transcriptomics') return { rows: s.rows, metadata: { log2fc_threshold: s.fcCut, pvalue_threshold: s.pCut, ...s.metadata } };
        if (activeWb === 'proteomics') return { peaks: s.peaks, proteins: s.proteins, metadata: { peptide: s.peptide, precursor_mz: s.precursorMz } };
        if (activeWb === 'metabolomics') return { peaks: s.peaks, rows: s.peaks, metadata: { prominence: s.prominence } };
        if (activeWb === 'flow_cytometry') return { gates: s.gates, rows: (s.events || []).slice(0, 500), metadata: { event_count: (s.events || []).length, channels: s.channels } };
        if (activeWb === 'pathology') return { rois: s.rois, metadata: { um_per_px: s.umPerPx, zoom: s.zoom } };
        if (activeWb === 'chemistry') return { compounds: s.compounds, atoms: s.atoms, bonds: s.bonds };
        return { rows: s.rows, metadata: P().computeBiodiversity(s.rows) };
    }

    async function loadProjectsAndRecords() {
        try {
            const list = await global.API.get('/api/projects', { skipCache: true });
            projects = Array.isArray(list) ? list : (list?.projects || []);
            if (!selectedProjectId && projects.length) selectedProjectId = String(projects[0].id);
            if (selectedProjectId) await refreshSavedRecords();
        } catch (_) {
            projects = [];
        }
    }

    async function refreshSavedRecords() {
        if (!selectedProjectId) { savedRecords = []; return; }
        try {
            const res = await global.API.get(`/api/projects/${encodeURIComponent(selectedProjectId)}/workbenches?workbench=${encodeURIComponent(activeWb)}`, { skipCache: true });
            savedRecords = res?.records || [];
        } catch (_) {
            savedRecords = [];
        }
    }

    async function saveToProject() {
        if (!selectedProjectId) {
            global.Toast?.warning('Select a project to save this workbench snapshot.');
            return;
        }
        const s = getState(activeWb);
        try {
            const res = await global.API.post(`/api/projects/${encodeURIComponent(selectedProjectId)}/workbenches`, {
                workbench: activeWb,
                title: s.title || `${activeWb} snapshot`,
                state: 'Active',
                notes: `Saved from ${activeWb} workbench.`,
                source: activeWb,
                payload: buildPayload(),
            });
            global.Toast?.success(`Saved "${res.record.title}" (rev ${res.record.revision}) to project.`);
            await refreshSavedRecords();
            renderSavedList();
        } catch (err) {
            global.Toast?.error(err.message || 'Could not save workbench record.');
        }
    }

    function openInAnalytics() {
        const rows = currentTableRows();
        if (!rows.length) {
            global.Toast?.warning('No tabular measurements to send to Analytics.');
            return;
        }
        if (global.PhonosAnalytics && typeof global.PhonosAnalytics.fromWorkbench === 'function') {
            global.PhonosAnalytics.fromWorkbench(getState(activeWb).title || activeWb, rows, selectedProjectId ? Number(selectedProjectId) : null);
        } else {
            global.Views?.load('analytics');
        }
    }

    async function handleFileImport(file) {
        if (!file) return;
        const name = file.name.toLowerCase();
        const s = getState(activeWb);
        try {
            if (activeWb === 'microscopy' || activeWb === 'pathology') {
                if (name.endsWith('.tif') || name.endsWith('.tiff')) {
                    const buf = await file.arrayBuffer();
                    const meta = P().parseTiffMeta(buf);
                    s.tiffMeta = meta;
                    if (meta.umPerPx) s.umPerPx = meta.umPerPx;
                    s.title = file.name;
                    global.Toast?.success(`Parsed ${meta.isOme ? 'OME-TIFF' : 'TIFF'} (${meta.width}×${meta.height}, ${meta.bitsPerSample}-bit).`);
                } else {
                    s.imageBitmap = await createImageBitmap(file);
                    s.title = file.name;
                }
            } else if (activeWb === 'genomics') {
                const text = await file.text();
                if (name.endsWith('.vcf')) s.variants = P().parseVcf(text);
                else if (name.endsWith('.gff') || name.endsWith('.gff3') || name.endsWith('.gtf')) s.features = P().parseGff(text);
                else s.features = P().parseBed(text);
                const first = s.variants[0] || s.features[0];
                if (first) {
                    s.chrom = first.chrom;
                    const pos = first.pos || first.start || 0;
                    s.viewStart = Math.max(0, pos - 5000);
                    s.viewEnd = pos + 15000;
                }
                s.title = file.name;
            } else if (activeWb === 'transcriptomics') {
                const rows = P().parseTabular(await file.text());
                if (!rows.length) throw new Error('Empty expression matrix.');
                const keys = Object.keys(rows[0]);
                const numKeys = keys.filter((k) => typeof rows[0][k] === 'number');
                if (keys.includes('log2FC') && keys.includes('pvalue')) {
                    s.rows = rows.map((r) => ({ ...r, negLog10P: -Math.log10(Math.max(1e-12, Number(r.pvalue) || 1)) }));
                } else if (numKeys.length >= 2) {
                    const mid = Math.floor(numKeys.length / 2);
                    s.rows = P().computeDifferentialExpression(rows, numKeys.slice(0, mid), numKeys.slice(mid), keys[0]);
                } else {
                    throw new Error('Expected gene column plus at least two numeric sample columns.');
                }
                s.title = file.name;
            } else if (activeWb === 'proteomics') {
                const text = await file.text();
                if (name.endsWith('.mgf')) {
                    const parsed = P().parseMgf(text);
                    s.peaks = parsed.peaks;
                    if (parsed.meta.PEPMASS) s.precursorMz = Number(parsed.meta.PEPMASS.split(/\s+/)[0]);
                } else {
                    s.proteins = P().parseTabular(text);
                }
                s.title = file.name;
            } else if (activeWb === 'metabolomics') {
                const rows = P().parseTabular(await file.text());
                if (rows.length && ('rt' in rows[0] || 'RT' in rows[0])) {
                    s.points = rows.map((r) => ({ rt: Number(r.rt ?? r.RT), intensity: Number(r.intensity ?? r.Intensity ?? 0), compound: r.compound || '' }));
                    s.peaks = P().detectChromatogramPeaks(s.points, s.prominence);
                } else {
                    s.peaks = rows;
                }
                s.title = file.name;
            } else if (activeWb === 'flow_cytometry') {
                if (name.endsWith('.fcs')) {
                    const parsed = P().parseFcs(await file.arrayBuffer());
                    s.channels = parsed.channels;
                    s.events = parsed.events;
                    s.xKey = parsed.channels[0] || '';
                    s.yKey = parsed.channels[1] || parsed.channels[0] || '';
                    s.gates = [];
                } else {
                    const rows = P().parseTabular(await file.text());
                    s.channels = Object.keys(rows[0] || {}).filter((k) => typeof rows[0][k] === 'number');
                    s.events = rows;
                    s.xKey = s.channels[0] || '';
                    s.yKey = s.channels[1] || s.channels[0] || '';
                    s.gates = [];
                }
                s.title = file.name;
            } else if (activeWb === 'chemistry') {
                const text = await file.text();
                const lines = text.trim().split(/\r?\n/).filter(Boolean);
                if (name.endsWith('.smi') || name.endsWith('.smiles')) {
                    const smis = lines.slice(0, 40).map((l) => l.trim().split(/\s+/));
                    const res = await global.API.post('/api/workbenches/chemistry/descriptors', { smiles: smis.map((p) => p[0]) });
                    s.compounds = (res.descriptors || []).map((d, i) => ({ name: smis[i][1] || `Compound_${i + 1}`, ...d }));
                } else {
                    s.compounds = P().parseTabular(text);
                }
                s.title = file.name;
            } else if (activeWb === 'ecology') {
                const text = await file.text();
                s.rows = (name.endsWith('.geojson') || name.endsWith('.json')) ? P().parseGeoJson(text) : P().parseTabular(text);
                s.title = file.name;
            }
            renderWorkbenchBody();
        } catch (err) {
            global.Toast?.error(err.message || 'Could not import file.');
        }
    }

    function renderTable(rows, maxRows = 60) {
        if (!rows || !rows.length) return '<p style="padding:12px;color:var(--wb-muted);margin:0;">No rows yet.</p>';
        const cols = Object.keys(rows[0]);
        return `<table><thead><tr>${cols.map((c) => `<th>${esc(c)}</th>`).join('')}</tr></thead>
            <tbody>${rows.slice(0, maxRows).map((r) => `<tr>${cols.map((c) => `<td>${esc(r[c])}</td>`).join('')}</tr>`).join('')}</tbody></table>`;
    }

    // -----------------------------------------------------------------------
    // Canvas Renderers for Each of the 9 Workbenches
    // -----------------------------------------------------------------------
    function drawMicroscopy(canvas, s) {
        const ctx = canvas.getContext('2d');
        const w = canvas.width = 640, h = canvas.height = 380;
        ctx.fillStyle = '#070a0f';
        ctx.fillRect(0, 0, w, h);
        if (s.imageBitmap) {
            ctx.drawImage(s.imageBitmap, 0, 0, w, h);
        } else {
            ctx.globalCompositeOperation = 'lighter';
            const cells = [[165, 120, 42], [355, 185, 52], [490, 110, 36], [240, 275, 44], [470, 275, 39]];
            s.channels.forEach((ch, idx) => {
                if (!ch.visible) return;
                ctx.fillStyle = ch.color;
                ctx.globalAlpha = Math.min(1, 0.42 * ch.gain);
                cells.forEach(([cx, cy, r], j) => {
                    ctx.beginPath();
                    if (idx === 0) ctx.arc(cx, cy, r * 0.55, 0, Math.PI * 2);
                    else if (idx === 1) ctx.ellipse(cx + 8, cy - 6, r * 1.15, r * 0.72, j * 0.7, 0, Math.PI * 2);
                    else ctx.arc(cx - 14, cy + 12, r * 0.35, 0, Math.PI * 2);
                    ctx.fill();
                });
            });
            ctx.globalCompositeOperation = 'source-over';
            ctx.globalAlpha = 1;
        }
        // Annotations
        (s.annotations || []).forEach((a) => {
            ctx.strokeStyle = '#ffd60a';
            ctx.lineWidth = 1.6;
            ctx.beginPath();
            ctx.arc(a.x, a.y, 14, 0, Math.PI * 2);
            ctx.stroke();
            ctx.fillStyle = '#ffd60a';
            ctx.font = '11px Inter, sans-serif';
            ctx.fillText(`${a.label}`, a.x + 17, a.y + 4);
        });
        // Dynamic µm scale bar
        const umBar = 25;
        const barPx = Math.max(24, Math.min(180, umBar / Math.max(0.01, s.umPerPx)));
        ctx.fillStyle = 'rgba(0,0,0,0.65)';
        ctx.fillRect(16, h - 38, barPx + 24, 24);
        ctx.fillStyle = '#ffffff';
        ctx.fillRect(28, h - 22, barPx, 3);
        ctx.font = '11px Inter, sans-serif';
        ctx.fillText(`${umBar} µm`, 28, h - 26);
    }

    function drawGenomics(canvas, s) {
        const ctx = canvas.getContext('2d');
        const w = canvas.width = 680, h = canvas.height = 340;
        ctx.fillStyle = '#0d1016';
        ctx.fillRect(0, 0, w, h);
        const span = Math.max(100, s.viewEnd - s.viewStart);
        const toX = (pos) => 46 + ((pos - s.viewStart) / span) * (w - 72);

        // Coordinate ruler
        ctx.strokeStyle = 'rgba(255,255,255,0.22)';
        ctx.beginPath(); ctx.moveTo(46, 48); ctx.lineTo(w - 26, 48); ctx.stroke();
        ctx.fillStyle = '#aeaeb2'; ctx.font = '11px Inter, sans-serif';
        for (let i = 0; i <= 5; i++) {
            const p = Math.round(s.viewStart + (span * i) / 5);
            const x = toX(p);
            ctx.beginPath(); ctx.moveTo(x, 42); ctx.lineTo(x, 52); ctx.stroke();
            ctx.fillText(`${s.chrom}:${p.toLocaleString()}`, Math.max(4, x - 34), 34);
        }

        // Annotation / Exon track
        ctx.fillStyle = '#8e8e93';
        ctx.fillText('Annotations (BED/GFF)', 14, 92);
        (s.features || []).filter((f) => f.chrom === s.chrom).forEach((f) => {
            const x0 = Math.max(46, toX(f.start)), x1 = Math.min(w - 26, toX(f.end));
            if (x1 < 46 || x0 > w - 26) return;
            ctx.fillStyle = f.kind === 'regulatory' ? '#5e5ce6' : '#0a84ff';
            ctx.fillRect(x0, 108, Math.max(6, x1 - x0), 22);
            ctx.fillStyle = '#f5f5f7';
            ctx.fillText(f.name, x0 + 3, 146);
        });

        // Variant lollipop track
        ctx.fillStyle = '#8e8e93';
        ctx.fillText('Variants (VCF)', 14, 198);
        ctx.strokeStyle = 'rgba(255,255,255,0.16)';
        ctx.beginPath(); ctx.moveTo(46, 290); ctx.lineTo(w - 26, 290); ctx.stroke();
        (s.variants || []).filter((v) => v.chrom === s.chrom).forEach((v) => {
            const x = toX(v.pos);
            if (x < 46 || x > w - 26) return;
            const q = Number(v.qual || 50);
            const y = 290 - Math.min(78, (q / 100) * 78);
            const col = v.impact === 'HIGH' ? '#ff453a' : (v.impact === 'MODERATE' ? '#ff9f0a' : '#30d158');
            ctx.strokeStyle = col;
            ctx.beginPath(); ctx.moveTo(x, 290); ctx.lineTo(x, y); ctx.stroke();
            ctx.fillStyle = col;
            ctx.beginPath(); ctx.arc(x, y, 5.5, 0, Math.PI * 2); ctx.fill();
            ctx.fillStyle = '#e5e5ea';
            ctx.fillText(`${v.ref}>${v.alt}`, x - 12, y - 9);
        });
    }

    function drawTranscriptomics(canvas, s) {
        const ctx = canvas.getContext('2d');
        const w = canvas.width = 640, h = canvas.height = 360;
        ctx.fillStyle = '#0d1016';
        ctx.fillRect(0, 0, w, h);
        const pad = 48;
        const rows = s.rows || [];
        const isVolcano = s.plotMode === 'volcano';
        const xs = rows.map((r) => (isVolcano ? r.log2FC : Math.log10((r.baseMean || 1) + 1)));
        const ys = rows.map((r) => (isVolcano ? r.negLog10P : r.log2FC));
        const xMin = Math.min(...xs, isVolcano ? -4 : 0), xMax = Math.max(...xs, isVolcano ? 4 : 4);
        const yMin = Math.min(...ys, isVolcano ? 0 : -4), yMax = Math.max(...ys, isVolcano ? 5 : 4);
        const sx = (v) => pad + ((v - xMin) / ((xMax - xMin) || 1)) * (w - 2 * pad);
        const sy = (v) => h - pad - ((v - yMin) / ((yMax - yMin) || 1)) * (h - 2 * pad);

        ctx.strokeStyle = 'rgba(255,255,255,0.2)';
        ctx.strokeRect(pad, pad, w - 2 * pad, h - 2 * pad);
        if (isVolcano) {
            ctx.setLineDash([4, 4]);
            ctx.strokeStyle = 'rgba(255,159,10,0.45)';
            const py = sy(-Math.log10(s.pCut));
            ctx.beginPath(); ctx.moveTo(pad, py); ctx.lineTo(w - pad, py); ctx.stroke();
            ctx.beginPath(); ctx.moveTo(sx(s.fcCut), pad); ctx.lineTo(sx(s.fcCut), h - pad); ctx.stroke();
            ctx.beginPath(); ctx.moveTo(sx(-s.fcCut), pad); ctx.lineTo(sx(-s.fcCut), h - pad); ctx.stroke();
            ctx.setLineDash([]);
        }
        rows.forEach((r, i) => {
            const x = sx(xs[i]), y = sy(ys[i]);
            const sig = r.pvalue <= s.pCut && Math.abs(r.log2FC) >= s.fcCut;
            ctx.fillStyle = sig ? (r.log2FC > 0 ? '#ff453a' : '#0a84ff') : '#636366';
            ctx.beginPath(); ctx.arc(x, y, sig ? 5 : 3.5, 0, Math.PI * 2); ctx.fill();
            if (sig) {
                ctx.fillStyle = '#f5f5f7';
                ctx.font = '10.5px Inter, sans-serif';
                ctx.fillText(r.gene, x + 7, y + 3);
            }
        });
        ctx.fillStyle = '#aeaeb2'; ctx.font = '11px Inter, sans-serif';
        ctx.fillText(isVolcano ? 'log2 Fold Change' : 'log10(BaseMean + 1)', w / 2 - 48, h - 14);
        ctx.fillText(isVolcano ? '-log10(p-value)' : 'log2 Fold Change', 10, 26);
    }

    function drawProteomics(canvas, s) {
        const ctx = canvas.getContext('2d');
        const w = canvas.width = 640, h = canvas.height = 350;
        ctx.fillStyle = '#0d1016';
        ctx.fillRect(0, 0, w, h);
        const pad = 48;
        const vis = (s.peaks || []).filter((p) => p.mz >= s.mzMin && p.mz <= s.mzMax);
        const maxI = Math.max(...vis.map((p) => p.intensity), 1);
        const sx = (mz) => pad + ((mz - s.mzMin) / Math.max(1, s.mzMax - s.mzMin)) * (w - 2 * pad);
        const sy = (val) => h - pad - (val / maxI) * (h - 2 * pad);
        ctx.strokeStyle = 'rgba(255,255,255,0.22)';
        ctx.beginPath(); ctx.moveTo(pad, h - pad); ctx.lineTo(w - pad, h - pad); ctx.stroke();
        vis.forEach((p) => {
            const x = sx(p.mz), y = sy(p.intensity);
            const isY = String(p.ion || '').startsWith('y');
            ctx.strokeStyle = isY ? '#0a84ff' : (p.ion ? '#ff9f0a' : '#8e8e93');
            ctx.lineWidth = 2;
            ctx.beginPath(); ctx.moveTo(x, h - pad); ctx.lineTo(x, y); ctx.stroke();
            if (p.ion) {
                ctx.fillStyle = ctx.strokeStyle;
                ctx.font = '10.5px Inter, sans-serif';
                ctx.fillText(`${p.ion} (${p.mz.toFixed(1)})`, x - 18, y - 6);
            }
        });
        ctx.fillStyle = '#aeaeb2'; ctx.font = '11px Inter, sans-serif';
        ctx.fillText(`m/z (${s.mzMin}–${s.mzMax}) · Precursor ${s.precursorMz} (${s.charge})`, pad, h - 14);
    }

    function drawMetabolomics(canvas, s) {
        const ctx = canvas.getContext('2d');
        const w = canvas.width = 640, h = canvas.height = 350;
        ctx.fillStyle = '#0d1016';
        ctx.fillRect(0, 0, w, h);
        const pad = 48;
        const pts = s.points || [];
        if (!pts.length) return;
        const rtMin = pts[0].rt, rtMax = pts[pts.length - 1].rt;
        const maxI = Math.max(...pts.map((p) => p.intensity), 1);
        const sx = (rt) => pad + ((rt - rtMin) / Math.max(0.1, rtMax - rtMin)) * (w - 2 * pad);
        const sy = (val) => h - pad - (val / maxI) * (h - 2 * pad);

        // Shaded integrated peak areas
        (s.peaks || []).forEach((pk) => {
            ctx.fillStyle = 'rgba(10, 132, 255, 0.22)';
            ctx.beginPath();
            ctx.moveTo(sx(pk.rtStart), h - pad);
            pts.filter((p) => p.rt >= pk.rtStart && p.rt <= pk.rtEnd).forEach((p) => ctx.lineTo(sx(p.rt), sy(p.intensity)));
            ctx.lineTo(sx(pk.rtEnd), h - pad);
            ctx.closePath();
            ctx.fill();
        });

        ctx.strokeStyle = '#40c8e0';
        ctx.lineWidth = 2;
        ctx.beginPath();
        pts.forEach((p, idx) => {
            if (idx === 0) ctx.moveTo(sx(p.rt), sy(p.intensity));
            else ctx.lineTo(sx(p.rt), sy(p.intensity));
        });
        ctx.stroke();

        (s.peaks || []).forEach((pk) => {
            const x = sx(pk.rt), y = sy(pk.intensity);
            ctx.fillStyle = '#ffd60a';
            ctx.beginPath(); ctx.arc(x, y, 4, 0, Math.PI * 2); ctx.fill();
            ctx.fillStyle = '#f5f5f7'; ctx.font = '10.5px Inter, sans-serif';
            ctx.fillText(pk.compound || `RT ${pk.rt}`, x - 18, y - 8);
        });
        ctx.fillStyle = '#aeaeb2'; ctx.font = '11px Inter, sans-serif';
        ctx.fillText('Retention Time (min)', w / 2 - 48, h - 14);
    }

    function drawFlowCytometry(canvas, s) {
        const ctx = canvas.getContext('2d');
        const w = canvas.width = 640, h = canvas.height = 360;
        ctx.fillStyle = '#0d1016';
        ctx.fillRect(0, 0, w, h);
        const pad = 48;
        const events = s.events || [];
        const tx = (v) => (s.logScale ? Math.log10(Math.max(1, v)) : v);
        const xs = events.map((e) => tx(Number(e[s.xKey]) || 0));
        const ys = events.map((e) => tx(Number(e[s.yKey]) || 0));
        const xMin = Math.min(...xs, 0), xMax = Math.max(...xs, 1000);
        const yMin = Math.min(...ys, 0), yMax = Math.max(...ys, 1000);
        const sx = (v) => pad + ((tx(v) - xMin) / Math.max(1e-6, xMax - xMin)) * (w - 2 * pad);
        const sy = (v) => h - pad - ((tx(v) - yMin) / Math.max(1e-6, yMax - yMin)) * (h - 2 * pad);
        s._proj = { pad, w, h, xMin, xMax, yMin, yMax, logScale: s.logScale };

        ctx.strokeStyle = 'rgba(255,255,255,0.2)';
        ctx.strokeRect(pad, pad, w - 2 * pad, h - 2 * pad);
        ctx.fillStyle = 'rgba(64, 156, 255, 0.55)';
        events.forEach((ev) => {
            ctx.fillRect(sx(ev[s.xKey]) - 1.5, sy(ev[s.yKey]) - 1.5, 3, 3);
        });

        (s.gates || []).filter((g) => g.xKey === s.xKey && g.yKey === s.yKey).forEach((g) => {
            const gx0 = sx(Math.min(g.xMin, g.xMax)), gx1 = sx(Math.max(g.xMin, g.xMax));
            const gy0 = sy(Math.max(g.yMin, g.yMax)), gy1 = sy(Math.min(g.yMin, g.yMax));
            ctx.strokeStyle = '#30d158';
            ctx.fillStyle = 'rgba(48, 209, 88, 0.14)';
            ctx.lineWidth = 2;
            ctx.fillRect(gx0, gy0, gx1 - gx0, gy1 - gy0);
            ctx.strokeRect(gx0, gy0, gx1 - gx0, gy1 - gy0);
            ctx.fillStyle = '#30d158'; ctx.font = '11px Inter, sans-serif';
            ctx.fillText(`${g.name}: ${g.pct}% (n=${g.count})`, gx0 + 4, gy0 - 6);
        });
        ctx.fillStyle = '#aeaeb2'; ctx.font = '11px Inter, sans-serif';
        ctx.fillText(`${s.xKey}${s.logScale ? ' (log10)' : ''}`, w / 2 - 30, h - 14);
        ctx.fillText(`${s.yKey}${s.logScale ? ' (log10)' : ''}`, 10, 26);
    }

    function drawPathology(canvas, minimap, s) {
        const ctx = canvas.getContext('2d');
        const w = canvas.width = 640, h = canvas.height = 380;
        ctx.fillStyle = '#18101c';
        ctx.fillRect(0, 0, w, h);
        ctx.save();
        ctx.translate(w / 2 + s.panX, h / 2 + s.panY);
        ctx.scale(s.zoom, s.zoom);
        ctx.translate(-w / 2, -h / 2);

        if (s.imageBitmap) {
            ctx.drawImage(s.imageBitmap, 0, 0, w, h);
        } else {
            // Synthetic H&E histological tissue background
            ctx.fillStyle = '#f2c8d8';
            ctx.fillRect(40, 30, w - 80, h - 60);
            for (let i = 0; i < 160; i++) {
                const x = 60 + ((i * 97) % (w - 120));
                const y = 45 + ((i * 53) % (h - 90));
                ctx.fillStyle = i % 3 === 0 ? '#5b2a86' : '#c76b98';
                ctx.beginPath();
                ctx.ellipse(x, y, 5 + (i % 6), 3 + (i % 4), i, 0, Math.PI * 2);
                ctx.fill();
            }
        }
        (s.rois || []).forEach((r) => {
            const col = r.label === 'Tumor' ? '#ff453a' : (r.label === 'Immune infiltrate' ? '#0a84ff' : '#30d158');
            ctx.strokeStyle = col;
            ctx.lineWidth = 2 / s.zoom;
            ctx.fillStyle = 'rgba(10, 132, 255, 0.12)';
            ctx.fillRect(r.x, r.y, r.w, r.h);
            ctx.strokeRect(r.x, r.y, r.w, r.h);
            ctx.fillStyle = '#141416';
            ctx.fillRect(r.x, r.y - 16 / s.zoom, 110 / s.zoom, 15 / s.zoom);
            ctx.fillStyle = '#fff';
            ctx.font = `${Math.max(8, 11 / s.zoom)}px Inter, sans-serif`;
            ctx.fillText(`${r.label} (${r.area_um2} µm²)`, r.x + 3 / s.zoom, r.y - 4 / s.zoom);
        });
        ctx.restore();

        if (minimap) {
            const mctx = minimap.getContext('2d');
            minimap.width = 128; minimap.height = 86;
            mctx.fillStyle = '#25172c';
            mctx.fillRect(0, 0, 128, 86);
            mctx.fillStyle = '#c88ea8';
            mctx.fillRect(10, 8, 108, 70);
            const vw = 128 / s.zoom, vh = 86 / s.zoom;
            const vx = 64 - vw / 2 - (s.panX / w) * (128 / s.zoom);
            const vy = 43 - vh / 2 - (s.panY / h) * (86 / s.zoom);
            mctx.strokeStyle = '#0a84ff';
            mctx.lineWidth = 1.5;
            mctx.strokeRect(vx, vy, vw, vh);
        }
    }

    function drawChemistry(canvas, s) {
        const ctx = canvas.getContext('2d');
        const w = canvas.width = 640, h = canvas.height = 340;
        ctx.fillStyle = '#0d1016';
        ctx.fillRect(0, 0, w, h);
        const byId = new Map((s.atoms || []).map((a) => [a.id, a]));
        (s.bonds || []).forEach((b) => {
            const a1 = byId.get(b.a), a2 = byId.get(b.b);
            if (!a1 || !a2) return;
            const dx = a2.x - a1.x, dy = a2.y - a1.y, len = Math.hypot(dx, dy) || 1;
            const nx = (-dy / len) * 3.5, ny = (dx / len) * 3.5;
            ctx.strokeStyle = '#d1d1d6';
            ctx.lineWidth = 2;
            const offsets = b.order === 3 ? [-1, 0, 1] : (b.order === 2 ? [-0.6, 0.6] : [0]);
            offsets.forEach((o) => {
                ctx.beginPath();
                ctx.moveTo(a1.x + nx * o, a1.y + ny * o);
                ctx.lineTo(a2.x + nx * o, a2.y + ny * o);
                ctx.stroke();
            });
        });
        const colors = { C: '#f5f5f7', N: '#0a84ff', O: '#ff453a', S: '#ffd60a', P: '#ff9f0a', F: '#30d158', Cl: '#30d158', Br: '#bf5af2' };
        (s.atoms || []).forEach((a) => {
            ctx.fillStyle = '#0d1016';
            ctx.beginPath(); ctx.arc(a.x, a.y, 13, 0, Math.PI * 2); ctx.fill();
            ctx.strokeStyle = 'rgba(255,255,255,0.16)';
            ctx.lineWidth = 1;
            ctx.stroke();
            ctx.fillStyle = colors[a.el] || '#f5f5f7';
            ctx.font = 'bold 13px Inter, sans-serif';
            ctx.textAlign = 'center'; ctx.textBaseline = 'middle';
            ctx.fillText(a.el, a.x, a.y);
        });
        ctx.textAlign = 'left'; ctx.textBaseline = 'alphabetic';
    }

    function drawEcology(canvas, s) {
        const ctx = canvas.getContext('2d');
        const w = canvas.width = 640, h = canvas.height = 350;
        ctx.fillStyle = '#0c141d';
        ctx.fillRect(0, 0, w, h);
        const rows = (s.rows || []).filter((r) => s.speciesFilter === 'All' || r.species === s.speciesFilter);
        const pad = 44;
        const lats = rows.map((r) => Number(r.lat)).filter(Number.isFinite);
        const lons = rows.map((r) => Number(r.lon)).filter(Number.isFinite);
        const latMin = (lats.length ? Math.min(...lats) : 47) - 0.15;
        const latMax = (lats.length ? Math.max(...lats) : 48) + 0.15;
        const lonMin = (lons.length ? Math.min(...lons) : 10.5) - 0.2;
        const lonMax = (lons.length ? Math.max(...lons) : 12) + 0.2;
        const sx = (lon) => pad + ((lon - lonMin) / Math.max(0.01, lonMax - lonMin)) * (w - 2 * pad);
        const sy = (lat) => h - pad - ((lat - latMin) / Math.max(0.01, latMax - latMin)) * (h - 2 * pad);

        // Graticule
        ctx.strokeStyle = 'rgba(255,255,255,0.08)';
        for (let i = 0; i <= 4; i++) {
            const x = pad + (i * (w - 2 * pad)) / 4;
            const y = pad + (i * (h - 2 * pad)) / 4;
            ctx.beginPath(); ctx.moveTo(x, pad); ctx.lineTo(x, h - pad); ctx.stroke();
            ctx.beginPath(); ctx.moveTo(pad, y); ctx.lineTo(w - pad, y); ctx.stroke();
        }
        const palette = ['#30d158', '#0a84ff', '#ff9f0a', '#bf5af2', '#40c8e0', '#ff453a'];
        const speciesList = [...new Set((s.rows || []).map((r) => r.species))];
        rows.forEach((r) => {
            const x = sx(Number(r.lon)), y = sy(Number(r.lat));
            const col = palette[speciesList.indexOf(r.species) % palette.length];
            const rad = Math.max(5, Math.min(20, 4 + Math.sqrt(Number(r.count) || 1) * 2.2));
            ctx.fillStyle = col;
            ctx.globalAlpha = 0.78;
            ctx.beginPath(); ctx.arc(x, y, rad, 0, Math.PI * 2); ctx.fill();
            ctx.globalAlpha = 1;
            ctx.strokeStyle = '#ffffff';
            ctx.lineWidth = 1;
            ctx.stroke();
            ctx.fillStyle = '#f5f5f7'; ctx.font = '10.5px Inter, sans-serif';
            ctx.fillText(`${r.species} (${r.count})`, x + rad + 5, y + 3);
        });
        ctx.fillStyle = '#aeaeb2'; ctx.font = '11px Inter, sans-serif';
        ctx.fillText(`Lat ${latMin.toFixed(2)}°–${latMax.toFixed(2)}° · Lon ${lonMin.toFixed(2)}°–${lonMax.toFixed(2)}°`, pad, h - 14);
    }

    function renderSavedList() {
        const host = root?.querySelector('#wb-saved-list');
        if (!host) return;
        if (!savedRecords.length) {
            host.innerHTML = '<small style="color:var(--wb-dim)">No saved snapshots for this workbench in the selected project yet.</small>';
            return;
        }
        host.innerHTML = savedRecords.map((r) => `
            <div class="pi-item">
                <div class="pi-item-head">
                    <strong>${esc(r.title)}</strong>
                    <span class="wb-pill">rev ${r.revision} · ${esc(r.state)}</span>
                </div>
                <small>${esc(r.author || 'User')} · ${esc(r.saved || '')}</small>
            </div>`).join('');
    }

    function renderWorkbenchBody() {
        if (!root) return;
        publishContext();
        const s = getState(activeWb);
        const body = root.querySelector('#wb-body');
        if (!body) return;

        let metricsHtml = '';
        let controlsHtml = '';
        let sideHtml = '';
        let tableRows = currentTableRows();

        if (activeWb === 'microscopy') {
            metricsHtml = `
                <div class="wb-metric"><span>Channels</span><strong>${s.channels.length}</strong></div>
                <div class="wb-metric"><span>Calibration</span><strong>${s.umPerPx} µm/px</strong></div>
                <div class="wb-metric"><span>Format</span><strong>${s.tiffMeta?.isOme ? 'OME-TIFF' : 'Image'}</strong></div>
                <div class="wb-metric"><span>Annotations</span><strong>${s.annotations.length}</strong></div>`;
            controlsHtml = `
                <label>µm/px <input type="number" step="0.01" min="0.01" id="wb-um" value="${s.umPerPx}" style="width:84px"></label>
                ${s.channels.map((c, i) => `
                    <label><input type="checkbox" data-ch-vis="${i}" ${c.visible ? 'checked' : ''}> ${esc(c.name)}
                    <input type="range" min="0.2" max="2" step="0.1" data-ch-gain="${i}" value="${c.gain}" style="width:72px"></label>`).join('')}
                <button type="button" class="wb-btn" id="wb-clear-ann">Clear annotations</button>`;
            sideHtml = `<strong>Click image to add calibrated annotation</strong>
                <div class="wb-table-wrap">${renderTable(s.annotations)}</div>`;
        } else if (activeWb === 'genomics') {
            metricsHtml = `
                <div class="wb-metric"><span>Region</span><strong>${esc(s.chrom)}</strong></div>
                <div class="wb-metric"><span>Window</span><strong>${fmt(s.viewEnd - s.viewStart, 0)} bp</strong></div>
                <div class="wb-metric"><span>BED/GFF Features</span><strong>${s.features.length}</strong></div>
                <div class="wb-metric"><span>VCF Variants</span><strong>${s.variants.length}</strong></div>`;
            controlsHtml = `
                <button type="button" class="wb-btn" id="wb-gen-left">← Pan Left</button>
                <button type="button" class="wb-btn" id="wb-gen-zin">Zoom In</button>
                <button type="button" class="wb-btn" id="wb-gen-zout">Zoom Out</button>
                <button type="button" class="wb-btn" id="wb-gen-right">Pan Right →</button>`;
            sideHtml = `<strong>Variants &amp; Annotations</strong><div class="wb-table-wrap">${renderTable(s.variants)}</div>`;
        } else if (activeWb === 'transcriptomics') {
            const up = s.rows.filter((r) => r.pvalue <= s.pCut && r.log2FC >= s.fcCut).length;
            const down = s.rows.filter((r) => r.pvalue <= s.pCut && r.log2FC <= -s.fcCut).length;
            metricsHtml = `
                <div class="wb-metric"><span>Genes</span><strong>${s.rows.length}</strong></div>
                <div class="wb-metric"><span>Upregulated</span><strong style="color:#ff453a">${up}</strong></div>
                <div class="wb-metric"><span>Downregulated</span><strong style="color:#0a84ff">${down}</strong></div>
                <div class="wb-metric"><span>Conditions</span><strong>${esc((s.metadata?.conditions || ['2 groups']).join(' vs '))}</strong></div>`;
            controlsHtml = `
                <button type="button" class="wb-btn" id="wb-tx-volcano" aria-pressed="${s.plotMode === 'volcano'}">Volcano</button>
                <button type="button" class="wb-btn" id="wb-tx-ma" aria-pressed="${s.plotMode === 'ma'}">MA Plot</button>
                <label>|log2FC| ≥ <input type="number" id="wb-tx-fc" step="0.25" min="0" value="${s.fcCut}" style="width:74px"></label>
                <label>p ≤ <input type="number" id="wb-tx-p" step="0.01" min="0.0001" max="1" value="${s.pCut}" style="width:82px"></label>`;
            sideHtml = `<strong>Differential Expression Table</strong><div class="wb-table-wrap">${renderTable(s.rows)}</div>`;
        } else if (activeWb === 'proteomics') {
            metricsHtml = `
                <div class="wb-metric"><span>Peptide</span><strong>${esc(s.peptide)}</strong></div>
                <div class="wb-metric"><span>Precursor m/z</span><strong>${s.precursorMz} (${esc(s.charge)})</strong></div>
                <div class="wb-metric"><span>Fragment Peaks</span><strong>${s.peaks.length}</strong></div>
                <div class="wb-metric"><span>Identified Proteins</span><strong>${s.proteins.length}</strong></div>`;
            controlsHtml = `
                <label>m/z min <input type="number" id="wb-pr-min" value="${s.mzMin}" style="width:84px"></label>
                <label>m/z max <input type="number" id="wb-pr-max" value="${s.mzMax}" style="width:84px"></label>`;
            sideHtml = `<strong>Protein Identifications</strong><div class="wb-table-wrap">${renderTable(s.proteins)}</div>`;
        } else if (activeWb === 'metabolomics') {
            const matched = (s.peaks || []).filter((p) => p.compound).length;
            metricsHtml = `
                <div class="wb-metric"><span>Detected Peaks</span><strong>${s.peaks.length}</strong></div>
                <div class="wb-metric"><span>Matched Compounds</span><strong>${matched}</strong></div>
                <div class="wb-metric"><span>Prominence</span><strong>${Math.round(s.prominence * 100)}%</strong></div>`;
            controlsHtml = `
                <label>Peak prominence <input type="range" id="wb-met-prom" min="0.05" max="0.6" step="0.05" value="${s.prominence}"></label>`;
            sideHtml = `<strong>Peak &amp; Compound Table</strong><div class="wb-table-wrap">${renderTable(s.peaks)}</div>`;
        } else if (activeWb === 'flow_cytometry') {
            metricsHtml = `
                <div class="wb-metric"><span>Events</span><strong>${s.events.length}</strong></div>
                <div class="wb-metric"><span>Channels</span><strong>${s.channels.length}</strong></div>
                <div class="wb-metric"><span>Populations (Gates)</span><strong>${s.gates.length}</strong></div>`;
            controlsHtml = `
                <label>X <select id="wb-fc-x">${s.channels.map((c) => `<option ${c === s.xKey ? 'selected' : ''}>${esc(c)}</option>`).join('')}</select></label>
                <label>Y <select id="wb-fc-y">${s.channels.map((c) => `<option ${c === s.yKey ? 'selected' : ''}>${esc(c)}</option>`).join('')}</select></label>
                <label><input type="checkbox" id="wb-fc-log" ${s.logScale ? 'checked' : ''}> Log10 axes</label>
                <button type="button" class="wb-btn" id="wb-fc-clear">Clear gates</button>`;
            sideHtml = `<strong>Drag on plot to gate a population</strong><div class="wb-table-wrap">${renderTable(s.gates)}</div>`;
        } else if (activeWb === 'pathology') {
            const totalArea = (s.rois || []).reduce((acc, r) => acc + (Number(r.area_um2) || 0), 0);
            metricsHtml = `
                <div class="wb-metric"><span>Zoom</span><strong>${s.zoom.toFixed(1)}×</strong></div>
                <div class="wb-metric"><span>Calibration</span><strong>${s.umPerPx} µm/px</strong></div>
                <div class="wb-metric"><span>ROIs</span><strong>${s.rois.length}</strong></div>
                <div class="wb-metric"><span>Annotated Area</span><strong>${fmt(totalArea, 1)} µm²</strong></div>`;
            controlsHtml = `
                <button type="button" class="wb-btn" id="wb-path-zout">−</button>
                <button type="button" class="wb-btn" id="wb-path-zin">+</button>
                <button type="button" class="wb-btn" id="wb-path-fit">Fit</button>
                <button type="button" class="wb-btn" id="wb-path-mode" aria-pressed="${s.drawMode}">${s.drawMode ? 'Draw ROI' : 'Pan Slide'}</button>
                <label>Label <select id="wb-path-label">${['Tumor', 'Stroma', 'Necrosis', 'Immune infiltrate'].map((l) => `<option ${l === s.drawLabel ? 'selected' : ''}>${l}</option>`).join('')}</select></label>`;
            sideHtml = `<strong>Regions of Interest (Scroll to zoom)</strong><div class="wb-table-wrap">${renderTable(s.rois)}</div>`;
        } else if (activeWb === 'chemistry') {
            const est = P().estimateGraphProperties(s.atoms, s.bonds);
            metricsHtml = `
                <div class="wb-metric"><span>Sketch Formula</span><strong>${esc(est.formula)}</strong></div>
                <div class="wb-metric"><span>Sketch MW</span><strong>${est.mw} Da</strong></div>
                <div class="wb-metric"><span>cLogP / TPSA</span><strong>${est.logp} / ${est.tpsa}</strong></div>
                <div class="wb-metric"><span>Library</span><strong>${s.compounds.length} cmpds</strong></div>`;
            controlsHtml = `
                ${['C', 'N', 'O', 'S', 'F', 'Cl'].map((el) => `<button type="button" class="wb-btn" data-chem-el="${el}" aria-pressed="${s.activeElement === el}">${el}</button>`).join('')}
                <select id="wb-chem-order"><option value="1" ${s.bondOrder === 1 ? 'selected' : ''}>Single</option><option value="2" ${s.bondOrder === 2 ? 'selected' : ''}>Double</option><option value="3" ${s.bondOrder === 3 ? 'selected' : ''}>Triple</option></select>
                <input type="text" id="wb-chem-smi" value="${esc(s.smilesInput)}" placeholder="SMILES…" style="min-width:190px">
                <button type="button" class="wb-btn wb-btn--primary" id="wb-chem-rdkit">Add via RDKit</button>
                <button type="button" class="wb-btn" id="wb-chem-clear">Clear sketch</button>`;
            sideHtml = `<strong>Click canvas to place &amp; bond atoms · Compound Library</strong><div class="wb-table-wrap">${renderTable(s.compounds)}</div>`;
        } else {
            const bio = P().computeBiodiversity(s.rows);
            const species = ['All', ...new Set(s.rows.map((r) => r.species))];
            metricsHtml = `
                <div class="wb-metric"><span>Species Richness</span><strong>${bio.richness}</strong></div>
                <div class="wb-metric"><span>Shannon H'</span><strong>${bio.shannon}</strong></div>
                <div class="wb-metric"><span>Simpson 1−D</span><strong>${bio.simpson}</strong></div>
                <div class="wb-metric"><span>Individuals</span><strong>${bio.totalIndividuals}</strong></div>`;
            controlsHtml = `<label>Species <select id="wb-eco-sp">${species.map((sp) => `<option ${sp === s.speciesFilter ? 'selected' : ''}>${esc(sp)}</option>`).join('')}</select></label>`;
            sideHtml = `<strong>Geospatial Field Observations</strong><div class="wb-table-wrap">${renderTable(tableRows)}</div>`;
        }

        body.innerHTML = `
            <div class="wb-panel">
                <div class="wb-controls">
                    <strong style="font-size:15px">${esc(s.title)}</strong>
                    <div style="margin-left:auto" class="wb-actions">
                        <button type="button" class="wb-btn" id="wb-sample">Load Sample</button>
                        <button type="button" class="wb-btn" id="wb-import">Import File</button>
                        <input type="file" id="wb-file-input" hidden accept="${CATALOG.find((c) => c.id === activeWb)?.accept || '*'}">
                        <button type="button" class="wb-btn" id="wb-to-analytics">Open in Analytics ↗</button>
                        <button type="button" class="wb-btn wb-btn--primary" id="wb-save">Save to Project</button>
                    </div>
                </div>
                <div class="wb-controls">${controlsHtml}</div>
                <div class="wb-metrics">${metricsHtml}</div>
                <div class="wb-stage-grid">
                    <div class="wb-canvas-shell" id="wb-canvas-shell">
                        <canvas id="wb-canvas"></canvas>
                        ${activeWb === 'pathology' ? '<canvas class="wb-minimap" id="wb-minimap"></canvas>' : ''}
                    </div>
                    <div style="display:flex;flex-direction:column;gap:10px;min-width:0">${sideHtml}</div>
                </div>
            </div>
            <div class="wb-panel">
                <div class="pi-item-head"><strong>Saved ${esc(CATALOG.find((c) => c.id === activeWb)?.name)} Records in Project</strong></div>
                <div id="wb-saved-list" class="pi-list"></div>
            </div>`;

        body.querySelector('#wb-sample').onclick = () => { state[activeWb] = defaultState(activeWb); renderWorkbenchBody(); };
        body.querySelector('#wb-import').onclick = () => body.querySelector('#wb-file-input').click();
        body.querySelector('#wb-file-input').onchange = (e) => handleFileImport(e.target.files?.[0]);
        body.querySelector('#wb-to-analytics').onclick = openInAnalytics;
        body.querySelector('#wb-save').onclick = saveToProject;

        const canvas = body.querySelector('#wb-canvas');
        const redraw = () => {
            if (activeWb === 'microscopy') drawMicroscopy(canvas, s);
            else if (activeWb === 'genomics') drawGenomics(canvas, s);
            else if (activeWb === 'transcriptomics') drawTranscriptomics(canvas, s);
            else if (activeWb === 'proteomics') drawProteomics(canvas, s);
            else if (activeWb === 'metabolomics') drawMetabolomics(canvas, s);
            else if (activeWb === 'flow_cytometry') drawFlowCytometry(canvas, s);
            else if (activeWb === 'pathology') drawPathology(canvas, body.querySelector('#wb-minimap'), s);
            else if (activeWb === 'chemistry') drawChemistry(canvas, s);
            else drawEcology(canvas, s);
        };
        redraw();

        // Bind interactive controls per workbench
        if (activeWb === 'microscopy') {
            body.querySelector('#wb-um').onchange = (e) => { s.umPerPx = Math.max(0.01, Number(e.target.value) || 0.325); renderWorkbenchBody(); };
            body.querySelectorAll('[data-ch-vis]').forEach((el) => { el.onchange = () => { s.channels[+el.dataset.chVis].visible = el.checked; redraw(); }; });
            body.querySelectorAll('[data-ch-gain]').forEach((el) => { el.oninput = () => { s.channels[+el.dataset.chGain].gain = Number(el.value); redraw(); }; });
            body.querySelector('#wb-clear-ann').onclick = () => { s.annotations = []; renderWorkbenchBody(); };
            canvas.onclick = (e) => {
                const r = canvas.getBoundingClientRect();
                const x = Math.round(((e.clientX - r.left) / r.width) * canvas.width);
                const y = Math.round(((e.clientY - r.top) / r.height) * canvas.height);
                s.annotations.push({ id: s.annotations.length + 1, label: `ROI ${s.annotations.length + 1}`, x, y, area_um2: Math.round(Math.PI * (14 * s.umPerPx) ** 2 * 10) / 10 });
                renderWorkbenchBody();
            };
        } else if (activeWb === 'genomics') {
            const shift = (frac) => { const d = Math.round((s.viewEnd - s.viewStart) * frac); s.viewStart = Math.max(0, s.viewStart + d); s.viewEnd = s.viewStart + (s.viewEnd - s.viewStart); renderWorkbenchBody(); };
            const zoom = (f) => { const mid = (s.viewStart + s.viewEnd) / 2, half = Math.max(200, Math.round(((s.viewEnd - s.viewStart) * f) / 2)); s.viewStart = Math.max(0, Math.round(mid - half)); s.viewEnd = Math.round(mid + half); renderWorkbenchBody(); };
            body.querySelector('#wb-gen-left').onclick = () => shift(-0.25);
            body.querySelector('#wb-gen-right').onclick = () => shift(0.25);
            body.querySelector('#wb-gen-zin').onclick = () => zoom(0.6);
            body.querySelector('#wb-gen-zout').onclick = () => zoom(1.6);
        } else if (activeWb === 'transcriptomics') {
            body.querySelector('#wb-tx-volcano').onclick = () => { s.plotMode = 'volcano'; renderWorkbenchBody(); };
            body.querySelector('#wb-tx-ma').onclick = () => { s.plotMode = 'ma'; renderWorkbenchBody(); };
            body.querySelector('#wb-tx-fc').onchange = (e) => { s.fcCut = Math.max(0, Number(e.target.value) || 0); renderWorkbenchBody(); };
            body.querySelector('#wb-tx-p').onchange = (e) => { s.pCut = Math.max(0.0001, Math.min(1, Number(e.target.value) || 0.05)); renderWorkbenchBody(); };
        } else if (activeWb === 'proteomics') {
            body.querySelector('#wb-pr-min').onchange = (e) => { s.mzMin = Number(e.target.value) || 0; redraw(); };
            body.querySelector('#wb-pr-max').onchange = (e) => { s.mzMax = Number(e.target.value) || 1200; redraw(); };
        } else if (activeWb === 'metabolomics') {
            body.querySelector('#wb-met-prom').oninput = (e) => { s.prominence = Number(e.target.value); s.peaks = P().detectChromatogramPeaks(s.points, s.prominence); renderWorkbenchBody(); };
        } else if (activeWb === 'flow_cytometry') {
            body.querySelector('#wb-fc-x').onchange = (e) => { s.xKey = e.target.value; renderWorkbenchBody(); };
            body.querySelector('#wb-fc-y').onchange = (e) => { s.yKey = e.target.value; renderWorkbenchBody(); };
            body.querySelector('#wb-fc-log').onchange = (e) => { s.logScale = e.target.checked; redraw(); };
            body.querySelector('#wb-fc-clear').onclick = () => { s.gates = []; renderWorkbenchBody(); };
            let gStart = null;
            canvas.onpointerdown = (e) => {
                const r = canvas.getBoundingClientRect();
                gStart = { x: ((e.clientX - r.left) / r.width) * canvas.width, y: ((e.clientY - r.top) / r.height) * canvas.height };
            };
            canvas.onpointerup = (e) => {
                if (!gStart || !s._proj) return;
                const r = canvas.getBoundingClientRect();
                const ex = ((e.clientX - r.left) / r.width) * canvas.width, ey = ((e.clientY - r.top) / r.height) * canvas.height;
                const p = s._proj;
                const invX = (px) => { const v = p.xMin + ((px - p.pad) / (p.w - 2 * p.pad)) * (p.xMax - p.xMin); return p.logScale ? 10 ** v : v; };
                const invY = (py) => { const v = p.yMin + ((p.h - p.pad - py) / (p.h - 2 * p.pad)) * (p.yMax - p.yMin); return p.logScale ? 10 ** v : v; };
                if (Math.hypot(ex - gStart.x, ey - gStart.y) > 10) {
                    const gate = { name: `Gate ${s.gates.length + 1}`, xKey: s.xKey, yKey: s.yKey, xMin: Math.round(invX(gStart.x)), xMax: Math.round(invX(ex)), yMin: Math.round(invY(ey)), yMax: Math.round(invY(gStart.y)) };
                    s.gates.push({ ...gate, ...P().evaluateGate(s.events, s.xKey, s.yKey, gate) });
                    renderWorkbenchBody();
                }
                gStart = null;
            };
        } else if (activeWb === 'pathology') {
            body.querySelector('#wb-path-zin').onclick = () => { s.zoom = Math.min(16, s.zoom * 1.4); renderWorkbenchBody(); };
            body.querySelector('#wb-path-zout').onclick = () => { s.zoom = Math.max(1, s.zoom / 1.4); renderWorkbenchBody(); };
            body.querySelector('#wb-path-fit').onclick = () => { s.zoom = 1; s.panX = 0; s.panY = 0; renderWorkbenchBody(); };
            body.querySelector('#wb-path-mode').onclick = () => { s.drawMode = !s.drawMode; renderWorkbenchBody(); };
            body.querySelector('#wb-path-label').onchange = (e) => { s.drawLabel = e.target.value; };
            canvas.addEventListener('wheel', (e) => { e.preventDefault(); s.zoom = Math.max(1, Math.min(16, s.zoom * (e.deltaY < 0 ? 1.2 : 0.84))); redraw(); }, { passive: false });
            let drag = null;
            canvas.onpointerdown = (e) => { const r = canvas.getBoundingClientRect(); drag = { sx: e.clientX, sy: e.clientY, px: s.panX, py: s.panY, cx: ((e.clientX - r.left) / r.width) * canvas.width, cy: ((e.clientY - r.top) / r.height) * canvas.height }; };
            canvas.onpointermove = (e) => { if (!drag || s.drawMode) return; s.panX = drag.px + (e.clientX - drag.sx); s.panY = drag.py + (e.clientY - drag.sy); redraw(); };
            canvas.onpointerup = (e) => {
                if (drag && s.drawMode) {
                    const r = canvas.getBoundingClientRect();
                    const ex = ((e.clientX - r.left) / r.width) * canvas.width, ey = ((e.clientY - r.top) / r.height) * canvas.height;
                    const rw = Math.abs(ex - drag.cx) / s.zoom, rh = Math.abs(ey - drag.cy) / s.zoom;
                    if (rw > 8 && rh > 8) {
                        const x0 = (Math.min(drag.cx, ex) - canvas.width / 2 - s.panX) / s.zoom + canvas.width / 2;
                        const y0 = (Math.min(drag.cy, ey) - canvas.height / 2 - s.panY) / s.zoom + canvas.height / 2;
                        s.rois.push({ id: s.rois.length + 1, label: s.drawLabel, x: Math.round(x0), y: Math.round(y0), w: Math.round(rw), h: Math.round(rh), area_um2: Math.round(rw * rh * s.umPerPx * s.umPerPx * 10) / 10 });
                        renderWorkbenchBody();
                    }
                }
                drag = null;
            };
        } else if (activeWb === 'chemistry') {
            body.querySelectorAll('[data-chem-el]').forEach((b) => { b.onclick = () => { s.activeElement = b.dataset.chemEl; renderWorkbenchBody(); }; });
            body.querySelector('#wb-chem-order').onchange = (e) => { s.bondOrder = Number(e.target.value) || 1; };
            body.querySelector('#wb-chem-clear').onclick = () => { s.atoms = []; s.bonds = []; renderWorkbenchBody(); };
            body.querySelector('#wb-chem-rdkit').onclick = async () => {
                const smi = body.querySelector('#wb-chem-smi').value.trim();
                if (!smi) return;
                s.smilesInput = smi;
                try {
                    const res = await global.API.post('/api/workbenches/chemistry/descriptors', { smiles: smi });
                    s.compounds.unshift({ name: `Compound_${s.compounds.length + 1}`, ...res.descriptor });
                    global.Toast?.success(`Computed RDKit descriptors (${res.descriptor.formula}, MW ${res.descriptor.mw}).`);
                    renderWorkbenchBody();
                } catch (err) {
                    global.Toast?.error(err.message || 'Invalid SMILES.');
                }
            };
            canvas.onclick = (e) => {
                const r = canvas.getBoundingClientRect();
                const x = Math.round(((e.clientX - r.left) / r.width) * canvas.width);
                const y = Math.round(((e.clientY - r.top) / r.height) * canvas.height);
                const near = s.atoms.find((a) => Math.hypot(a.x - x, a.y - y) < 22);
                if (near) {
                    near.el = s.activeElement;
                } else {
                    const id = (s.atoms.reduce((m, a) => Math.max(m, a.id), 0)) + 1;
                    const closest = s.atoms.slice().sort((a, b) => Math.hypot(a.x - x, a.y - y) - Math.hypot(b.x - x, b.y - y))[0];
                    s.atoms.push({ id, el: s.activeElement, x, y });
                    if (closest && Math.hypot(closest.x - x, closest.y - y) < 110) s.bonds.push({ a: closest.id, b: id, order: s.bondOrder });
                }
                renderWorkbenchBody();
            };
        } else if (activeWb === 'ecology') {
            body.querySelector('#wb-eco-sp').onchange = (e) => { s.speciesFilter = e.target.value; renderWorkbenchBody(); };
        }
        renderSavedList();
    }

    function renderShell() {
        if (!root) return;
        root.innerHTML = `
            <header class="wb-head">
                <div>
                    <h2>Biological Data Workbenches</h2>
                    <p>Nine domain workbenches sharing project permissions, revisions, Analytics export and Pandora tools</p>
                </div>
                <div class="wb-actions">
                    <label style="display:inline-flex;align-items:center;gap:6px;font-size:12px;color:var(--wb-muted)">
                        Project
                        <select id="wb-project-select">
                            ${projects.length ? projects.map((p) => `<option value="${p.id}" ${String(p.id) === selectedProjectId ? 'selected' : ''}>${esc(p.name)}</option>`).join('') : '<option value="">No project</option>'}
                        </select>
                    </label>
                    <button type="button" class="wb-btn" id="wb-open-intel">Pandora Intelligence ↗</button>
                </div>
            </header>
            <div class="wb-tabs" role="tablist" aria-label="Biological workbenches">
                ${CATALOG.map((c) => `<button type="button" class="wb-tab" role="tab" data-wb="${c.id}" aria-selected="${c.id === activeWb}" title="${esc(c.sub)}">${esc(c.name)}</button>`).join('')}
            </div>
            <div id="wb-body"></div>`;

        root.querySelector('#wb-project-select').onchange = async (e) => {
            selectedProjectId = e.target.value;
            await refreshSavedRecords();
            renderSavedList();
            publishContext();
        };
        root.querySelector('#wb-open-intel').onclick = () => global.Views?.load('intelligence');
        root.querySelectorAll('[data-wb]').forEach((b) => {
            b.onclick = async () => {
                activeWb = b.dataset.wb;
                root.querySelectorAll('[data-wb]').forEach((x) => x.setAttribute('aria-selected', String(x.dataset.wb === activeWb)));
                await refreshSavedRecords();
                renderWorkbenchBody();
            };
        });
        renderWorkbenchBody();
    }

    global.PhonosWorkbenches = {
        catalog: CATALOG,
        async mount(host, opts = {}) {
            if (opts.workbench && CATALOG.some((c) => c.id === opts.workbench)) activeWb = opts.workbench;
            if (opts.projectId) selectedProjectId = String(opts.projectId);
            root = document.createElement('div');
            root.className = 'wb-suite';
            host.replaceChildren(root);
            root.ondragover = (e) => { e.preventDefault(); root.classList.add('wb-drop-active'); };
            root.ondragleave = () => root.classList.remove('wb-drop-active');
            root.ondrop = (e) => {
                e.preventDefault();
                root.classList.remove('wb-drop-active');
                if (e.dataTransfer?.files?.[0]) handleFileImport(e.dataTransfer.files[0]);
            };
            await loadProjectsAndRecords();
            renderShell();
        },
        unmount() {
            root = null;
            global.PhonosWorkbenchContext = null;
        },
    };
})(globalThis);
