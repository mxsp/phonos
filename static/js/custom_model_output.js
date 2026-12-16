/* Specialized & generic output renderers for /view_user_model_output/<job_id>.
 * Covers all Model Library models (ThermoMPNN, REINVENT 4, ADMET-AI, P2Rank, Foldseek,
 * AMPLIFY, ProstT5, ESM-2, ProtT5, ChemBERTa-2, DNABERT-2, Nucleotide Transformer v2,
 * LigandMPNN, ProteinMPNN, ProtGPT2, GNINA, DiffDock, Chai-1, BioEmu-2, AlphaFold 2/3,
 * ESMFold, OmegaFold, RFdiffusion) plus clean generic fallback for custom BYOM models.
 *
 * All DOM construction uses createElement + textContent (no innerHTML interpolation).
 */
(function (global) {
    'use strict';

    const AA_ORDER = 'ACDEFGHIKLMNPQRSTVWY'.split('');
    const AA_COLORS = {
        A: '#C8C8C8', R: '#409CFF', N: '#64D2FF', D: '#FF6961', C: '#FFD60A',
        E: '#FF6961', Q: '#64D2FF', G: '#EBEBEB', H: '#9F9DFF', I: '#30D158',
        L: '#30D158', K: '#409CFF', M: '#FFD60A', F: '#7D7AFF', P: '#E09F7D',
        S: '#FF9F0A', T: '#FF9F0A', W: '#D28BFF', Y: '#7D7AFF', V: '#30D158',
    };

    function el(tag, opts, children) {
        const node = document.createElement(tag);
        if (opts) {
            if (opts.className) node.className = opts.className;
            if (opts.text !== undefined) node.textContent = String(opts.text);
            if (opts.style) node.style.cssText = opts.style;
            if (opts.title) node.title = String(opts.title);
            if (opts.id) node.id = opts.id;
            if (opts.attrs) {
                Object.entries(opts.attrs).forEach(([k, v]) => {
                    if (v !== undefined && v !== null) node.setAttribute(k, String(v));
                });
            }
            if (opts.onClick) node.addEventListener('click', opts.onClick);
        }
        if (children) {
            (Array.isArray(children) ? children : [children]).forEach(c => {
                if (c === null || c === undefined || c === false) return;
                node.appendChild(typeof c === 'string' ? document.createTextNode(c) : c);
            });
        }
        return node;
    }

    function fmtNum(n, digits) {
        if (typeof n !== 'number' || !Number.isFinite(n)) return String(n ?? '');
        const a = Math.abs(n);
        if (a !== 0 && (a < 0.0005 || a >= 1e6)) return n.toExponential(2);
        const p = digits !== undefined ? Math.pow(10, digits) : 10000;
        return String(Math.round(n * p) / p);
    }

    function prettyKey(k) {
        return String(k || '')
            .replace(/_/g, ' ')
            .replace(/\bddg\b/gi, 'ΔΔG')
            .replace(/\bptm\b/gi, 'pTM')
            .replace(/\biptm\b/gi, 'ipTM')
            .replace(/\bplddt\b/gi, 'pLDDT')
            .replace(/\brmsd\b/gi, 'RMSD')
            .replace(/\bca\b/gi, 'Cα')
            .replace(/\bsmiles\b/gi, 'SMILES')
            .replace(/\bcnn\b/gi, 'CNN')
            .replace(/\bmsa\b/gi, 'MSA')
            .replace(/\bqed\b/gi, 'QED')
            .replace(/\bmv\b/gi, 'MV')
            .replace(/\bmw\b/gi, 'MW')
            .replace(/\btpsa\b/gi, 'TPSA')
            .replace(/\bnll\b/gi, 'NLL')
            .replace(/\bllr\b/gi, 'LLR')
            .replace(/\bsas\b/gi, 'SAS')
            .replace(/\b\w/g, m => m.toUpperCase());
    }

    function isNumArray(v) {
        return Array.isArray(v) && v.length > 0 && v.every(x => typeof x === 'number' && Number.isFinite(x));
    }

    function summarizeNums(arr) {
        let min = Infinity, max = -Infinity, sum = 0;
        for (let i = 0; i < arr.length; i++) {
            const x = arr[i];
            if (x < min) min = x;
            if (x > max) max = x;
            sum += x;
        }
        const mean = sum / arr.length;
        return arr.length + ' values (min ' + fmtNum(min, 3) + ', max ' + fmtNum(max, 3) + ', mean ' + fmtNum(mean, 3) + ')';
    }

    function copyText(text, label) {
        const notify = typeof global.showToast === 'function' ? global.showToast : function () {};
        if (!navigator.clipboard) {
            notify('Clipboard unavailable', 'error');
            return;
        }
        navigator.clipboard.writeText(String(text)).then(
            () => notify(label || 'Copied to clipboard'),
            () => notify('Failed to copy', 'error')
        );
    }

    function downloadTextFile(text, filename, mime) {
        const blob = new Blob([text], { type: mime || 'text/plain;charset=utf-8' });
        const url = URL.createObjectURL(blob);
        const a = document.createElement('a');
        a.href = url;
        a.download = filename;
        document.body.appendChild(a);
        a.click();
        a.remove();
        URL.revokeObjectURL(url);
        if (typeof global.showToast === 'function') global.showToast('Downloaded ' + filename);
    }

    function csvEscape(v) {
        const s = v === null || v === undefined ? '' : String(v);
        return /[",\n\r]/.test(s) ? '"' + s.replace(/"/g, '""') + '"' : s;
    }

    function exportCsv(rows, cols, filename) {
        const header = cols.map(c => csvEscape(c.label || c.key)).join(',');
        const body = rows.map(r => cols.map(c => csvEscape(c.raw ? c.raw(r) : r[c.key])).join(',')).join('\n');
        downloadTextFile(header + '\n' + body + '\n', filename, 'text/csv;charset=utf-8');
    }

    function makeKpiGrid(items) {
        const grid = el('div', { className: 'cmo-kpi-grid' });
        items.forEach(item => {
            if (!item || item.value === undefined || item.value === null || item.value === '') return;
            const valStyle = item.color ? 'color:' + item.color + ';' : '';
            const card = el('div', { className: 'cmo-kpi-card' }, [
                el('div', { className: 'cmo-kpi-label', text: item.label }),
                el('div', { className: 'cmo-kpi-value' + (item.mono ? ' is-mono' : ''), text: item.value, style: valStyle }),
                item.sub ? el('div', { className: 'cmo-kpi-sub', text: item.sub }) : null,
            ]);
            grid.appendChild(card);
        });
        return grid;
    }

    function makeRawJsonDetails(data, title) {
        const details = el('details', { className: 'cmo-raw-details' });
        details.appendChild(el('summary', { text: title || 'Raw JSON Output' }));
        const txt = JSON.stringify(data, (k, v) => {
            if (typeof v === 'string' && v.length > 600) return '[' + v.length.toLocaleString() + ' characters]';
            if (isNumArray(v) && v.length > 32) return '[' + v.length + ' numbers: ' + v.slice(0, 4).map(x => fmtNum(x, 4)).join(', ') + ', …]';
            return v;
        }, 2);
        details.appendChild(el('pre', { text: txt }));
        return details;
    }

    function makeDataTable(rows, columns, opts) {
        opts = opts || {};
        let sortKey = opts.defaultSortKey || null;
        let sortAsc = opts.defaultSortAsc !== undefined ? opts.defaultSortAsc : true;
        let filterText = '';
        const maxRows = opts.maxRows || 250;

        const wrap = el('div', { className: 'cmo-table-wrap' });
        const table = el('table', { className: 'cmo-table' });
        const thead = el('thead');
        const tbody = el('tbody');
        table.appendChild(thead);
        table.appendChild(tbody);
        wrap.appendChild(table);
        const footer = el('div', { className: 'cmo-note-footer', style: 'display:none;' });
        wrap.appendChild(footer);

        const thEls = [];
        const htr = el('tr');
        columns.forEach(col => {
            const th = el('th', {
                className: col.sortable ? 'is-sortable' : '',
                text: col.label,
                style: col.align ? 'text-align:' + col.align + ';' : '',
            });
            if (col.sortable) {
                th.addEventListener('click', () => {
                    if (sortKey === col.key) sortAsc = !sortAsc;
                    else { sortKey = col.key; sortAsc = col.defaultAsc !== undefined ? col.defaultAsc : true; }
                    renderRows();
                });
            }
            thEls.push({ col, th });
            htr.appendChild(th);
        });
        thead.appendChild(htr);

        function getSortVal(row, col) {
            if (col.sortValue) return col.sortValue(row);
            return row[col.key];
        }

        function renderRows() {
            thEls.forEach(({ col, th }) => {
                if (!col.sortable) return;
                const ind = sortKey === col.key ? (sortAsc ? ' ▲' : ' ▼') : '';
                th.textContent = col.label + ind;
            });

            let list = rows.slice();
            if (filterText) {
                const q = filterText.toLowerCase();
                list = list.filter(r => {
                    if (opts.filterFn) return opts.filterFn(r, q);
                    return columns.some(c => {
                        const raw = c.raw ? c.raw(r) : r[c.key];
                        return raw !== null && raw !== undefined && String(raw).toLowerCase().includes(q);
                    });
                });
            }
            if (sortKey) {
                const col = columns.find(c => c.key === sortKey);
                if (col) {
                    list.sort((a, b) => {
                        const va = getSortVal(a, col);
                        const vb = getSortVal(b, col);
                        if (va === vb) return 0;
                        if (va === null || va === undefined || va === '') return 1;
                        if (vb === null || vb === undefined || vb === '') return -1;
                        if (typeof va === 'number' && typeof vb === 'number') return sortAsc ? va - vb : vb - va;
                        return sortAsc ? String(va).localeCompare(String(vb)) : String(vb).localeCompare(String(va));
                    });
                }
            }

            tbody.replaceChildren();
            const shown = list.slice(0, maxRows);
            shown.forEach((row, idx) => {
                const tr = el('tr');
                if (opts.onRowClick) {
                    tr.style.cursor = 'pointer';
                    tr.addEventListener('click', (e) => {
                        if (e.target && e.target.closest('button, a')) return;
                        tbody.querySelectorAll('tr.is-active').forEach(x => x.classList.remove('is-active'));
                        tr.classList.add('is-active');
                        opts.onRowClick(row, idx, tr);
                    });
                }
                if (opts.initialActiveIndex === idx) tr.classList.add('is-active');
                columns.forEach(col => {
                    const td = el('td', { style: col.align ? 'text-align:' + col.align + ';' : '' });
                    if (col.render) {
                        const content = col.render(row, idx);
                        if (content instanceof Node) td.appendChild(content);
                        else if (content !== null && content !== undefined) td.textContent = String(content);
                    } else {
                        const v = row[col.key];
                        td.textContent = typeof v === 'number' ? fmtNum(v) : (v ?? '—');
                        if (col.mono) td.className = 'cmo-mono';
                    }
                    tr.appendChild(td);
                });
                tbody.appendChild(tr);
            });

            if (list.length === 0) {
                const emptyTr = el('tr');
                const emptyTd = el('td', {
                    text: filterText ? 'No matching rows.' : 'No entries.',
                    style: 'text-align:center;padding:18px;color:var(--text-tertiary);',
                    attrs: { colspan: columns.length },
                });
                emptyTr.appendChild(emptyTd);
                tbody.appendChild(emptyTr);
            }

            if (list.length > maxRows) {
                footer.style.display = 'block';
                footer.textContent = 'Showing ' + maxRows + ' of ' + list.length + ' rows. Download for complete dataset.';
            } else {
                footer.style.display = 'none';
            }
        }

        renderRows();
        return {
            element: wrap,
            setFilter(q) { filterText = String(q || '').trim(); renderRows(); },
            refresh: renderRows,
        };
    }

    // -------------------------------------------------------------------------
    // 1. ThermoMPNN — Stability (ΔΔG) & Site-Saturation Mutagenesis
    // -------------------------------------------------------------------------
    function ddgColor(val) {
        if (typeof val !== 'number' || !Number.isFinite(val)) return '#242426';
        // Negative = stabilizing (blue/green), 0 = neutral slate, positive = destabilizing (amber/red)
        if (val <= -1.2) return '#0A84FF';
        if (val <= -0.6) return '#1B9E77';
        if (val <= -0.2) return '#248A3D';
        if (val < 0.25) return '#3A3A3C';
        if (val < 0.8) return '#9A6700';
        if (val < 1.6) return '#D9531E';
        return '#C92A2A';
    }

    function ddgPill(val) {
        if (typeof val !== 'number' || !Number.isFinite(val)) return el('span', { text: '—' });
        const cls = val <= -0.5 ? 'is-good' : (val < 0 ? 'is-accent' : (val >= 1.0 ? 'is-bad' : 'is-warn'));
        return el('span', { className: 'cmo-pill ' + cls, text: (val > 0 ? '+' : '') + fmtNum(val, 3) });
    }

    function renderThermoMPNN(data, jobName) {
        const root = el('div', { className: 'cmo-root' });
        const topStab = Array.isArray(data.top_stabilizing) ? data.top_stabilizing : [];
        const perPos = Array.isArray(data.per_position) ? data.per_position : [];
        const flatMuts = Array.isArray(data.mutations) ? data.mutations : [];
        const wtSeq = typeof data.wildtype_sequence === 'string' ? data.wildtype_sequence : '';
        const units = data.units || 'kcal/mol';

        // Count stabilizing mutations across per_position or flat mutations
        let stabCount = 0;
        let strongStabCount = 0;
        if (perPos.length) {
            perPos.forEach(p => {
                const map = p.ddg_by_aa || {};
                Object.values(map).forEach(v => {
                    if (typeof v === 'number') {
                        if (v < 0) stabCount++;
                        if (v <= -0.5) strongStabCount++;
                    }
                });
            });
        } else if (flatMuts.length) {
            flatMuts.forEach(m => {
                if (typeof m.ddg === 'number') {
                    if (m.ddg < 0) stabCount++;
                    if (m.ddg <= -0.5) strongStabCount++;
                }
            });
        }

        const best = topStab[0] || (flatMuts.length ? flatMuts.reduce((a, b) => ((b.ddg ?? 999) < (a.ddg ?? 999) ? b : a), flatMuts[0]) : null);

        root.appendChild(makeKpiGrid([
            { label: 'Best Stabilizing', value: best ? best.mutation : '—', sub: best && typeof best.ddg === 'number' ? fmtNum(best.ddg, 3) + ' ' + units : '', color: best && best.ddg < 0 ? 'var(--accent-success)' : undefined },
            { label: 'Stabilizing (ΔΔG < 0)', value: stabCount.toLocaleString(), sub: strongStabCount + ' strong (≤ -0.5 ' + units + ')', color: 'var(--accent-success)' },
            { label: 'Mutations Scored', value: (data.num_mutations_scored || flatMuts.length || (perPos.length * 19)).toLocaleString() },
            { label: 'Sequence Length', value: (data.sequence_length || wtSeq.length || perPos.length) + ' aa', sub: data.chain ? 'Chain ' + data.chain : '' },
            { label: 'Scan Mode', value: String(data.mode || (perPos.length ? 'ssm' : 'targeted')).toUpperCase(), sub: data.checkpoint || '' },
        ]));

        root.appendChild(el('div', { className: 'cmo-banner is-info' }, [
            el('span', { text: 'Sign convention: negative ΔΔG (' + units + ') indicates stabilizing mutations; positive ΔΔG indicates destabilizing mutations.' }),
            el('span', { className: 'cmo-pill is-good', text: 'ΔΔG ≤ -0.5 = strong stabilizing' }),
        ]));

        // Interactive SSM Heatmap (Position × 20 Amino Acids)
        if (perPos.length > 0 && perPos[0] && typeof perPos[0].ddg_by_aa === 'object') {
            const hmSection = el('div', { className: 'cmo-section' });
            hmSection.appendChild(el('div', { className: 'cmo-section-head' }, [
                el('div', { className: 'cmo-section-title' }, [
                    'Site-Saturation Mutagenesis (SSM) ΔΔG Heatmap',
                    el('span', { className: 'cmo-section-count', text: perPos.length + ' positions × 20 AA' }),
                ]),
            ]));

            const hmCard = el('div', { className: 'cmo-heatmap-card' });
            hmCard.appendChild(el('div', { className: 'cmo-heatmap-legend' }, [
                el('span', { text: 'Hover any cell to inspect ΔΔG; click to copy the full mutant sequence.' }),
                el('div', { style: 'display:flex;align-items:center;gap:8px;' }, [
                    el('span', { text: 'Stabilizing (-1.5)', style: 'color:var(--accent-primary-light);' }),
                    el('div', { className: 'cmo-heatmap-bar' }),
                    el('span', { text: 'Destabilizing (+2.0)', style: 'color:var(--accent-danger-light);' }),
                ]),
            ]));

            const readoutText = el('span', { text: 'Select or hover a mutation cell to inspect ΔΔG and best substitutions.' });
            const readoutAction = el('div', { style: 'display:flex;gap:6px;align-items:center;' });
            const readout = el('div', { className: 'cmo-heatmap-readout' }, [readoutText, readoutAction]);

            const scroll = el('div', { className: 'cmo-heatmap-scroll' });
            const htable = el('table', { className: 'cmo-heatmap-table' });
            const hhead = el('tr');
            hhead.appendChild(el('th', { className: 'is-aa', text: 'AA' }));
            perPos.forEach((p, idx) => {
                const label = (idx % 5 === 0 || idx === 0 || idx === perPos.length - 1) ? String(p.pdb_resnum ?? (idx + 1)) : '';
                hhead.appendChild(el('th', { text: label, title: (p.wildtype || '') + (p.pdb_resnum ?? (idx + 1)) }));
            });
            htable.appendChild(hhead);

            // WT letter row
            const wtRow = el('tr');
            wtRow.appendChild(el('th', { className: 'is-aa', text: 'WT' }));
            perPos.forEach(p => {
                wtRow.appendChild(el('th', { text: p.wildtype || '?', style: 'color:var(--text-primary);' }));
            });
            htable.appendChild(wtRow);

            AA_ORDER.forEach(aa => {
                const tr = el('tr');
                tr.appendChild(el('th', { className: 'is-aa', text: aa }));
                perPos.forEach((p, pIdx) => {
                    const wt = p.wildtype || '';
                    const resnum = p.pdb_resnum ?? (pIdx + 1);
                    const isWt = aa === wt;
                    const val = p.ddg_by_aa ? p.ddg_by_aa[aa] : undefined;
                    const td = el('td', {
                        className: 'cmo-heatmap-cell' + (isWt ? ' is-wt' : ''),
                        text: isWt ? '·' : '',
                        style: isWt ? '' : 'background:' + ddgColor(val) + ';',
                        title: isWt ? (wt + resnum + ' (wild-type)') : (wt + resnum + aa + ': ' + (typeof val === 'number' ? fmtNum(val, 3) + ' ' + units : 'N/A')),
                    });
                    if (!isWt && typeof val === 'number') {
                        const mutName = wt + resnum + aa;
                        const seqIdx = typeof p.seq_index === 'number' ? p.seq_index : pIdx;
                        const mutSeq = wtSeq && seqIdx >= 0 && seqIdx < wtSeq.length
                            ? wtSeq.slice(0, seqIdx) + aa + wtSeq.slice(seqIdx + 1)
                            : '';
                        const inspect = () => {
                            const tag = val <= -0.5 ? 'strong stabilizing' : (val < 0 ? 'mildly stabilizing' : (val >= 1.0 ? 'strongly destabilizing' : 'neutral / destabilizing'));
                            readoutText.textContent = mutName + ' (pos ' + resnum + ', ' + wt + ' → ' + aa + '): ΔΔG = ' + (val > 0 ? '+' : '') + fmtNum(val, 4) + ' ' + units + ' (' + tag + ')';
                            readoutAction.replaceChildren();
                            if (mutSeq) {
                                readoutAction.appendChild(el('button', {
                                    className: 'cmo-btn-mini',
                                    text: 'Copy ' + mutName + ' Sequence',
                                    onClick: () => copyText(mutSeq, 'Copied ' + mutName + ' sequence'),
                                }));
                            }
                        };
                        td.addEventListener('mouseenter', inspect);
                        td.addEventListener('click', () => {
                            inspect();
                            if (mutSeq) copyText(mutSeq, 'Copied ' + mutName + ' sequence');
                        });
                    }
                    tr.appendChild(td);
                });
                htable.appendChild(tr);
            });

            scroll.appendChild(htable);
            hmCard.appendChild(scroll);
            hmCard.appendChild(readout);
            hmSection.appendChild(hmCard);
            root.appendChild(hmSection);
        }

        // Top Stabilizing Mutations Table
        const primaryMuts = topStab.length ? topStab : flatMuts;
        if (primaryMuts.length) {
            const sec = el('div', { className: 'cmo-section' });
            const search = el('input', { className: 'cmo-input', attrs: { type: 'text', placeholder: 'Filter mutations (e.g. Q41, I)...' } });
            const cols = [
                { key: 'rank', label: 'Rank', sortable: true, raw: r => r.rank ?? '', render: (r, i) => '#' + (r.rank ?? (i + 1)) },
                { key: 'mutation', label: 'Mutation', sortable: true, mono: true, render: r => el('span', { className: 'cmo-mono', text: r.mutation, style: 'font-weight:700;color:var(--text-primary);' }) },
                { key: 'pdb_resnum', label: 'Position', sortable: true, sortValue: r => Number(r.pdb_resnum ?? r.seq_index ?? 0), render: r => String(r.pdb_resnum ?? (r.seq_index !== undefined ? r.seq_index + 1 : '—')) },
                { key: 'sub', label: 'WT → Mut', raw: r => (r.wildtype || '') + '->' + (r.mutant || ''), render: r => el('span', { className: 'cmo-mono', text: (r.wildtype || '?') + ' → ' + (r.mutant || '?') }) },
                { key: 'ddg', label: 'ΔΔG (' + units + ')', sortable: true, render: r => ddgPill(r.ddg) },
                {
                    key: 'actions', label: 'Variant Sequence', align: 'right', raw: r => r.sequence || '',
                    render: r => {
                        if (!r.sequence) return el('span', { text: '—', style: 'color:var(--text-tertiary);' });
                        return el('button', {
                            className: 'cmo-btn-mini',
                            text: 'Copy Sequence',
                            onClick: () => copyText(r.sequence, 'Copied ' + r.mutation + ' sequence'),
                        });
                    },
                },
            ];
            const tbl = makeDataTable(primaryMuts, cols, { defaultSortKey: 'ddg', defaultSortAsc: true });
            search.addEventListener('input', () => tbl.setFilter(search.value));

            const toolbar = el('div', { className: 'cmo-toolbar' }, [
                search,
                el('button', {
                    className: 'cmo-btn-mini',
                    text: 'Export CSV',
                    onClick: () => exportCsv(primaryMuts, [
                        { key: 'rank', label: 'rank' }, { key: 'mutation', label: 'mutation' },
                        { key: 'pdb_resnum', label: 'pdb_resnum' }, { key: 'wildtype', label: 'wildtype' },
                        { key: 'mutant', label: 'mutant' }, { key: 'ddg', label: 'ddg_kcal_mol' },
                        { key: 'sequence', label: 'sequence' },
                    ], (jobName || 'thermompnn') + '_mutations.csv'),
                }),
                primaryMuts.some(m => m.sequence) ? el('button', {
                    className: 'cmo-btn-mini',
                    text: 'Download FASTA',
                    onClick: () => {
                        const fasta = primaryMuts.filter(m => m.sequence).map(m =>
                            '>' + m.mutation + ' ddg=' + fmtNum(m.ddg, 4) + ' rank=' + (m.rank ?? '') + '\n' + m.sequence
                        ).join('\n') + '\n';
                        downloadTextFile(fasta, (jobName || 'thermompnn') + '_variants.fasta');
                    },
                }) : null,
            ]);

            sec.appendChild(el('div', { className: 'cmo-section-head' }, [
                el('div', { className: 'cmo-section-title' }, [
                    topStab.length ? 'Top Stabilizing Variants' : 'Scored Mutations',
                    el('span', { className: 'cmo-section-count', text: primaryMuts.length + ' variants' }),
                ]),
                toolbar,
            ]));
            sec.appendChild(tbl.element);
            root.appendChild(sec);
        }

        // Per-position summary table (compact — best substitution & mean ΔΔG instead of raw 19-key JSON!)
        if (perPos.length) {
            const sec = el('div', { className: 'cmo-section' });
            const posRows = perPos.map((p, idx) => {
                const map = p.ddg_by_aa || {};
                const entries = Object.entries(map).filter(([, v]) => typeof v === 'number');
                entries.sort((a, b) => a[1] - b[1]);
                const meanDdg = entries.length ? entries.reduce((s, [, v]) => s + v, 0) / entries.length : null;
                const stabCountPos = entries.filter(([, v]) => v < 0).length;
                const top3 = entries.slice(0, 3).map(([aa, v]) => aa + ' (' + fmtNum(v, 2) + ')').join(', ');
                return {
                    pdb_resnum: p.pdb_resnum ?? (idx + 1),
                    wildtype: p.wildtype || '?',
                    best_mutation: p.best_mutation || (entries[0] ? (p.wildtype || '') + (p.pdb_resnum ?? (idx + 1)) + entries[0][0] : '—'),
                    best_ddg: p.best_ddg !== undefined ? p.best_ddg : (entries[0] ? entries[0][1] : null),
                    mean_ddg: meanDdg,
                    stab_count: stabCountPos,
                    top3: top3,
                };
            });
            const posSearch = el('input', { className: 'cmo-input', attrs: { type: 'text', placeholder: 'Filter position or residue...' } });
            const posCols = [
                { key: 'pdb_resnum', label: 'Pos', sortable: true, sortValue: r => Number(r.pdb_resnum) || 0, mono: true },
                { key: 'wildtype', label: 'WT', sortable: true, mono: true },
                { key: 'best_mutation', label: 'Best Mutation', sortable: true, mono: true, render: r => el('span', { className: 'cmo-mono', text: r.best_mutation, style: 'font-weight:600;color:var(--text-primary);' }) },
                { key: 'best_ddg', label: 'Best ΔΔG', sortable: true, render: r => ddgPill(r.best_ddg) },
                { key: 'mean_ddg', label: 'Mean ΔΔG', sortable: true, render: r => r.mean_ddg !== null ? el('span', { className: 'cmo-mono', text: fmtNum(r.mean_ddg, 2) }) : '—' },
                { key: 'stab_count', label: 'ΔΔG < 0', sortable: true, render: r => el('span', { className: 'cmo-pill ' + (r.stab_count > 0 ? 'is-good' : 'is-neutral'), text: r.stab_count + '/19' }) },
                { key: 'top3', label: 'Top 3 Substitutions', mono: true },
            ];
            const posTbl = makeDataTable(posRows, posCols, { defaultSortKey: 'best_ddg', defaultSortAsc: true });
            posSearch.addEventListener('input', () => posTbl.setFilter(posSearch.value));

            sec.appendChild(el('div', { className: 'cmo-section-head' }, [
                el('div', { className: 'cmo-section-title' }, [
                    'Per-Position Stability Summary',
                    el('span', { className: 'cmo-section-count', text: posRows.length + ' positions' }),
                ]),
                el('div', { className: 'cmo-toolbar' }, [posSearch]),
            ]));
            sec.appendChild(posTbl.element);
            root.appendChild(sec);
        }

        if (wtSeq) {
            const wtSec = el('div', { className: 'cmo-section' });
            wtSec.appendChild(el('div', { className: 'cmo-section-head' }, [
                el('div', { className: 'cmo-section-title', text: 'Wild-Type Sequence (' + wtSeq.length + ' aa)' }),
                el('button', { className: 'cmo-btn-mini', text: 'Copy WT Sequence', onClick: () => copyText(wtSeq, 'Copied wild-type sequence') }),
            ]));
            wtSec.appendChild(el('div', { className: 'cmo-code-box', text: wtSeq }));
            root.appendChild(wtSec);
        }

        root.appendChild(makeRawJsonDetails(data));
        return root;
    }

    // -------------------------------------------------------------------------
    // 2. REINVENT 4 — Molecule Generation & Mol2Mol
    // -------------------------------------------------------------------------
    function renderReinvent4(data, jobName) {
        const root = el('div', { className: 'cmo-root' });
        const mols = Array.isArray(data.molecules) ? data.molecules : [];
        const uniqueSmiles = new Set(mols.map(m => m.smiles).filter(Boolean));
        const qeds = mols.map(m => m.qed).filter(x => typeof x === 'number' && Number.isFinite(x));
        const nlls = mols.map(m => m.nll).filter(x => typeof x === 'number' && Number.isFinite(x));
        const tanimotos = mols.map(m => m.tanimoto).filter(x => typeof x === 'number' && Number.isFinite(x));
        const seeds = Array.from(new Set(mols.map(m => m.input_smiles).filter(Boolean)));

        root.appendChild(makeKpiGrid([
            { label: 'Molecules Generated', value: (data.count || mols.length).toLocaleString() },
            { label: 'Unique SMILES', value: uniqueSmiles.size.toLocaleString() },
            { label: 'Design Mode', value: prettyKey(data.mode || 'de_novo') },
            qeds.length ? { label: 'Mean QED', value: fmtNum(qeds.reduce((a, b) => a + b, 0) / qeds.length, 3), sub: 'Best ' + fmtNum(Math.max(...qeds), 3), color: 'var(--accent-success)' } : null,
            nlls.length ? { label: 'Best NLL', value: fmtNum(Math.min(...nlls), 2), sub: 'Lower = higher prior likelihood' } : null,
            tanimotos.length ? { label: 'Mean Tanimoto', value: fmtNum(tanimotos.reduce((a, b) => a + b, 0) / tanimotos.length, 3) } : null,
        ]));

        if (seeds.length) {
            const seedBox = el('div', { className: 'cmo-banner is-info' }, [
                el('div', { style: 'min-width:0;flex:1;' }, [
                    el('div', { style: 'font-size:10px;text-transform:uppercase;color:var(--text-tertiary);margin-bottom:3px;', text: 'Seed SMILES (' + seeds.length + ')' }),
                    el('div', { className: 'cmo-mono', text: seeds.join('  |  '), style: 'word-break:break-all;color:var(--text-primary);' }),
                ]),
                el('button', { className: 'cmo-btn-mini', text: 'Copy Seed', onClick: () => copyText(seeds.join('\n'), 'Copied seed SMILES') }),
            ]);
            root.appendChild(seedBox);
        }

        let viewMode = 'cards';
        let query = '';
        let sortBy = nlls.length ? 'nll_asc' : (qeds.length ? 'qed_desc' : 'index');

        const search = el('input', { className: 'cmo-input', attrs: { type: 'text', placeholder: 'Filter by SMILES...' } });
        const sortSel = el('select', { className: 'cmo-select' }, [
            el('option', { text: 'Sort: Best NLL (Low → High)', attrs: { value: 'nll_asc' } }),
            el('option', { text: 'Sort: QED (High → Low)', attrs: { value: 'qed_desc' } }),
            el('option', { text: 'Sort: MW (Low → High)', attrs: { value: 'mw_asc' } }),
            tanimotos.length ? el('option', { text: 'Sort: Tanimoto (High → Low)', attrs: { value: 'tan_desc' } }) : null,
            el('option', { text: 'Sort: Original Order', attrs: { value: 'index' } }),
        ]);
        sortSel.value = sortBy;

        const btnCards = el('button', { className: 'cmo-btn-mini is-active', text: '2D Cards' });
        const btnTable = el('button', { className: 'cmo-btn-mini', text: 'Table' });
        const bodyHost = el('div');

        function getFiltered() {
            let list = mols.map((m, i) => ({ ...m, _idx: i + 1 }));
            if (query) {
                const q = query.toLowerCase();
                list = list.filter(m => String(m.smiles || '').toLowerCase().includes(q));
            }
            list.sort((a, b) => {
                if (sortBy === 'nll_asc') return (a.nll ?? 1e9) - (b.nll ?? 1e9);
                if (sortBy === 'qed_desc') return (b.qed ?? -1) - (a.qed ?? -1);
                if (sortBy === 'mw_asc') return (a.mw ?? 1e9) - (b.mw ?? 1e9);
                if (sortBy === 'tan_desc') return (b.tanimoto ?? -1) - (a.tanimoto ?? -1);
                return a._idx - b._idx;
            });
            return list;
        }

        function renderBody() {
            const list = getFiltered();
            bodyHost.replaceChildren();
            if (viewMode === 'cards') {
                const grid = el('div', { className: 'cmo-mol-grid' });
                list.slice(0, 60).forEach((m, i) => {
                    const imgWrap = el('div', { className: 'cmo-mol-img-wrap' });
                    if (m.smiles) {
                        const img = el('img', {
                            attrs: {
                                src: '/api/molmim/molecule/image?smiles=' + encodeURIComponent(m.smiles),
                                alt: '2D structure #' + (i + 1),
                                loading: 'lazy',
                            },
                        });
                        img.addEventListener('error', () => {
                            img.remove();
                            imgWrap.appendChild(el('span', { text: '2D preview unavailable', style: 'font-size:11px;color:var(--text-tertiary);' }));
                        });
                        imgWrap.appendChild(img);
                    }
                    const stats = el('div', { className: 'cmo-mol-metrics' }, [
                        m.nll !== undefined ? el('div', { className: 'cmo-mol-stat' }, [el('div', { className: 'cmo-mol-stat-k', text: 'NLL' }), el('div', { className: 'cmo-mol-stat-v', text: fmtNum(m.nll, 2) })]) : null,
                        m.qed !== undefined ? el('div', { className: 'cmo-mol-stat' }, [el('div', { className: 'cmo-mol-stat-k', text: 'QED' }), el('div', { className: 'cmo-mol-stat-v', text: fmtNum(m.qed, 3) })]) : null,
                        m.mw !== undefined ? el('div', { className: 'cmo-mol-stat' }, [el('div', { className: 'cmo-mol-stat-k', text: 'MW' }), el('div', { className: 'cmo-mol-stat-v', text: fmtNum(m.mw, 1) })]) : null,
                        m.logp !== undefined ? el('div', { className: 'cmo-mol-stat' }, [el('div', { className: 'cmo-mol-stat-k', text: 'LogP' }), el('div', { className: 'cmo-mol-stat-v', text: fmtNum(m.logp, 2) })]) : null,
                        m.tpsa !== undefined ? el('div', { className: 'cmo-mol-stat' }, [el('div', { className: 'cmo-mol-stat-k', text: 'TPSA' }), el('div', { className: 'cmo-mol-stat-v', text: fmtNum(m.tpsa, 1) })]) : null,
                        m.tanimoto !== undefined ? el('div', { className: 'cmo-mol-stat' }, [el('div', { className: 'cmo-mol-stat-k', text: 'Tanimoto' }), el('div', { className: 'cmo-mol-stat-v', text: fmtNum(m.tanimoto, 3) })]) : null,
                    ]);
                    grid.appendChild(el('div', { className: 'cmo-mol-card' }, [
                        el('div', { style: 'display:flex;justify-content:space-between;align-items:center;' }, [
                            el('span', { className: 'cmo-pill is-accent', text: '#' + m._idx }),
                            el('button', { className: 'cmo-btn-mini', text: 'Copy SMILES', onClick: () => copyText(m.smiles, 'Copied SMILES #' + m._idx) }),
                        ]),
                        imgWrap,
                        el('div', { className: 'cmo-mol-smiles', text: m.smiles || '', title: m.smiles || '' }),
                        stats,
                    ]));
                });
                bodyHost.appendChild(grid);
                if (list.length > 60) {
                    bodyHost.appendChild(el('div', { className: 'cmo-note-footer', text: 'Showing 60 of ' + list.length + ' molecules. Switch to Table or export .smi/.csv for all.' }));
                }
            } else {
                const cols = [
                    { key: '_idx', label: '#', sortable: true },
                    { key: 'smiles', label: 'SMILES', sortable: true, render: r => el('span', { className: 'cmo-mono', text: r.smiles && r.smiles.length > 52 ? r.smiles.slice(0, 50) + '…' : (r.smiles || ''), title: r.smiles || '' }) },
                    { key: 'nll', label: 'NLL', sortable: true, mono: true },
                    { key: 'mw', label: 'MW', sortable: true, mono: true },
                    { key: 'logp', label: 'LogP', sortable: true, mono: true },
                    { key: 'qed', label: 'QED', sortable: true, render: r => typeof r.qed === 'number' ? el('span', { className: 'cmo-pill ' + (r.qed >= 0.6 ? 'is-good' : (r.qed >= 0.4 ? 'is-warn' : 'is-neutral')), text: fmtNum(r.qed, 3) }) : '—' },
                    { key: 'tpsa', label: 'TPSA', sortable: true, mono: true },
                    ...(tanimotos.length ? [{ key: 'tanimoto', label: 'Tanimoto', sortable: true, mono: true }] : []),
                    { key: 'copy', label: '', align: 'right', render: r => el('button', { className: 'cmo-btn-mini', text: 'Copy', onClick: () => copyText(r.smiles, 'Copied SMILES') }) },
                ];
                bodyHost.appendChild(makeDataTable(list, cols).element);
            }
        }

        btnCards.addEventListener('click', () => { viewMode = 'cards'; btnCards.classList.add('is-active'); btnTable.classList.remove('is-active'); renderBody(); });
        btnTable.addEventListener('click', () => { viewMode = 'table'; btnTable.classList.add('is-active'); btnCards.classList.remove('is-active'); renderBody(); });
        search.addEventListener('input', () => { query = search.value.trim(); renderBody(); });
        sortSel.addEventListener('change', () => { sortBy = sortSel.value; renderBody(); });

        const sec = el('div', { className: 'cmo-section' });
        sec.appendChild(el('div', { className: 'cmo-section-head' }, [
            el('div', { className: 'cmo-section-title' }, [
                'Generated Molecules',
                el('span', { className: 'cmo-section-count', text: mols.length + ' molecules' }),
            ]),
            el('div', { className: 'cmo-toolbar' }, [
                search, sortSel, btnCards, btnTable,
                el('button', {
                    className: 'cmo-btn-mini',
                    text: 'Export .smi',
                    onClick: () => downloadTextFile(mols.map((m, i) => m.smiles + '\tmol_' + (i + 1)).join('\n') + '\n', (jobName || 'reinvent4') + '.smi'),
                }),
                el('button', {
                    className: 'cmo-btn-mini',
                    text: 'Export CSV',
                    onClick: () => exportCsv(mols, [
                        { key: 'smiles', label: 'smiles' }, { key: 'nll', label: 'nll' },
                        { key: 'mw', label: 'mw' }, { key: 'logp', label: 'logp' },
                        { key: 'qed', label: 'qed' }, { key: 'tpsa', label: 'tpsa' },
                        { key: 'tanimoto', label: 'tanimoto' },
                    ], (jobName || 'reinvent4') + '.csv'),
                }),
            ]),
        ]));
        renderBody();
        sec.appendChild(bodyHost);
        root.appendChild(sec);
        root.appendChild(makeRawJsonDetails(data));
        return root;
    }

    // -------------------------------------------------------------------------
    // 3. ADMET-AI — 41 ADMET & 11 Physicochemical Endpoints + DrugBank %
    // -------------------------------------------------------------------------
    function renderAdmetAI(data, jobName) {
        const root = el('div', { className: 'cmo-root' });
        const mols = Array.isArray(data.molecules) ? data.molecules : [];
        const summaryKeys = [];
        mols.forEach(m => Object.keys(m.summary || {}).forEach(k => { if (!summaryKeys.includes(k) && summaryKeys.length < 9) summaryKeys.push(k); }));
        const toxKeys = new Set(['hERG', 'AMES', 'DILI', 'ClinTox', 'Carcinogens_Lagunin', 'Skin_Reaction']);

        root.appendChild(makeKpiGrid([
            { label: 'Molecules Scored', value: (data.count || mols.length).toLocaleString() },
            { label: 'Property Group', value: prettyKey(data.property_group || 'all') },
            { label: 'DrugBank Reference', value: data.include_drugbank_percentiles === false ? 'Disabled' : (data.atc_code ? prettyKey(data.atc_code) : 'All Approved Drugs') },
            data.version ? { label: 'ADMET-AI Version', value: String(data.version) } : null,
        ]));

        const detailHost = el('div', { className: 'cmo-section' });

        function showMoleculeDetail(m) {
            detailHost.replaceChildren();
            const groups = m.groups || {};
            const pcts = m.drugbank_percentiles || {};
            const header = el('div', { className: 'cmo-section-head' }, [
                el('div', { className: 'cmo-section-title' }, [
                    'Full ADMET Profile: ' + (m.name || 'Molecule'),
                    el('span', { className: 'cmo-section-count', text: Object.keys(m.predictions || {}).length + ' endpoints' }),
                ]),
                el('button', { className: 'cmo-btn-mini', text: 'Copy SMILES', onClick: () => copyText(m.canonical_smiles || m.smiles, 'Copied SMILES') }),
            ]);
            detailHost.appendChild(header);

            const groupNames = Object.keys(groups);
            if (!groupNames.length && m.predictions) {
                groups['All Endpoints'] = m.predictions;
            }
            Object.entries(groups).forEach(([gname, props]) => {
                const rows = Object.entries(props || {}).map(([k, v]) => ({
                    endpoint: k,
                    value: v,
                    percentile: pcts[k],
                }));
                const details = el('details', { className: 'cmo-raw-details', attrs: { open: 'open' } });
                details.appendChild(el('summary', { text: gname + ' (' + rows.length + ' endpoints)' }));
                const gcols = [
                    { key: 'endpoint', label: 'Endpoint', sortable: true, mono: true },
                    {
                        key: 'value', label: 'Predicted Value', sortable: true,
                        render: r => {
                            if (typeof r.value !== 'number') return String(r.value ?? '—');
                            if (toxKeys.has(r.endpoint)) {
                                const cls = r.value >= 0.7 ? 'is-bad' : (r.value >= 0.3 ? 'is-warn' : 'is-good');
                                return el('span', { className: 'cmo-pill ' + cls, text: fmtNum(r.value, 3) });
                            }
                            return el('span', { className: 'cmo-mono', text: fmtNum(r.value, 3) });
                        },
                    },
                    ...(Object.keys(pcts).length ? [{
                        key: 'percentile', label: 'DrugBank Percentile', sortable: true,
                        render: r => {
                            if (typeof r.percentile !== 'number') return '—';
                            const pct = Math.max(0, Math.min(100, r.percentile));
                            return el('div', { className: 'cmo-bar-wrap' }, [
                                el('div', { className: 'cmo-bar-track' }, [el('div', { className: 'cmo-bar-fill', style: 'width:' + pct + '%;' })]),
                                el('span', { className: 'cmo-mono', text: fmtNum(pct, 1) + '%', style: 'min-width:44px;text-align:right;' }),
                            ]);
                        },
                    }] : []),
                ];
                const t = makeDataTable(rows, gcols, { maxRows: 100 });
                const inner = el('div', { style: 'padding:10px;' }, [t.element]);
                details.appendChild(inner);
                detailHost.appendChild(details);
            });
        }

        const cols = [
            { key: 'name', label: 'Molecule', sortable: true, render: r => el('span', { text: r.name || '—', style: 'font-weight:600;color:var(--text-primary);' }) },
            {
                key: 'smiles', label: 'SMILES',
                render: r => el('span', { className: 'cmo-mono', text: (r.smiles || '').length > 36 ? r.smiles.slice(0, 34) + '…' : (r.smiles || ''), title: r.smiles || '' }),
            },
            ...summaryKeys.map(k => ({
                key: 'sum_' + k,
                label: k.replace(/_/g, ' '),
                sortable: true,
                sortValue: r => (r.summary || {})[k],
                raw: r => (r.summary || {})[k],
                render: r => {
                    const v = (r.summary || {})[k];
                    if (typeof v !== 'number') return '—';
                    if (toxKeys.has(k)) {
                        const cls = v >= 0.7 ? 'is-bad' : (v >= 0.3 ? 'is-warn' : 'is-good');
                        return el('span', { className: 'cmo-pill ' + cls, text: fmtNum(v, 3) });
                    }
                    return el('span', { className: 'cmo-mono', text: fmtNum(v, 2) });
                },
            })),
        ];

        const tbl = makeDataTable(mols, cols, {
            initialActiveIndex: 0,
            onRowClick: m => showMoleculeDetail(m),
        });
        const sec = el('div', { className: 'cmo-section' });
        sec.appendChild(el('div', { className: 'cmo-section-head' }, [
            el('div', { className: 'cmo-section-title' }, [
                'ADMET Summary (click a molecule for all endpoints)',
                el('span', { className: 'cmo-section-count', text: mols.length + ' molecules' }),
            ]),
            el('button', {
                className: 'cmo-btn-mini',
                text: 'Export CSV',
                onClick: () => {
                    const allPredKeys = [];
                    mols.forEach(m => Object.keys(m.predictions || {}).forEach(k => { if (!allPredKeys.includes(k)) allPredKeys.push(k); }));
                    exportCsv(mols, [
                        { key: 'name', label: 'name' },
                        { key: 'smiles', label: 'smiles' },
                        ...allPredKeys.map(k => ({ key: k, label: k, raw: r => (r.predictions || {})[k] ?? '' })),
                    ], (jobName || 'admet_ai') + '_predictions.csv');
                },
            }),
        ]));
        sec.appendChild(tbl.element);
        root.appendChild(sec);
        if (mols.length) {
            showMoleculeDetail(mols[0]);
            root.appendChild(detailHost);
        }
        root.appendChild(makeRawJsonDetails(data));
        return root;
    }

    // -------------------------------------------------------------------------
    // 4. P2Rank — Ligand-Binding Pockets
    // -------------------------------------------------------------------------
    function renderP2Rank(data, jobName) {
        const root = el('div', { className: 'cmo-root' });
        const pockets = Array.isArray(data.pockets) ? data.pockets : [];
        const top = pockets[0];

        root.appendChild(makeKpiGrid([
            { label: 'Pockets Predicted', value: pockets.length.toLocaleString() },
            top && typeof top.score === 'number' ? { label: 'Top Pocket Score', value: fmtNum(top.score, 2), color: 'var(--accent-success)' } : null,
            top && typeof top.probability === 'number' ? { label: 'Top Probability', value: fmtNum(top.probability * 100, 1) + '%', color: 'var(--accent-primary-light)' } : null,
            top ? { label: 'Top Pocket Residues', value: String((top.residues || top.residue_ids || []).length) } : null,
        ]));

        const cols = [
            { key: 'rank', label: 'Rank', sortable: true, render: (r, i) => el('span', { className: 'cmo-pill ' + (i === 0 ? 'is-good' : 'is-neutral'), text: '#' + (r.rank ?? (i + 1)) }) },
            { key: 'name', label: 'Pocket', render: (r, i) => r.name || ('pocket_' + (r.rank ?? (i + 1))) },
            { key: 'score', label: 'Score', sortable: true, mono: true },
            {
                key: 'probability', label: 'Probability', sortable: true,
                render: r => {
                    if (typeof r.probability !== 'number') return '—';
                    const pct = Math.max(0, Math.min(100, r.probability * 100));
                    return el('div', { className: 'cmo-bar-wrap' }, [
                        el('div', { className: 'cmo-bar-track' }, [el('div', { className: 'cmo-bar-fill', style: 'width:' + pct + '%;background:' + (pct >= 50 ? 'var(--accent-success)' : 'var(--accent-primary)') + ';' })]),
                        el('span', { className: 'cmo-mono', text: fmtNum(pct, 1) + '%' }),
                    ]);
                },
            },
            {
                key: 'center', label: 'Center (Å)',
                render: r => Array.isArray(r.center) ? el('span', { className: 'cmo-mono', text: r.center.map(x => fmtNum(x, 1)).join(', ') }) : '—',
            },
            {
                key: 'residues', label: 'Pocket Residues',
                raw: r => (r.residues || r.residue_ids || []).join(' '),
                render: r => {
                    const res = r.residues || r.residue_ids || [];
                    const preview = res.slice(0, 10).join(', ') + (res.length > 10 ? ' … (+' + (res.length - 10) + ')' : '');
                    return el('div', { style: 'display:flex;align-items:center;gap:8px;justify-content:space-between;' }, [
                        el('span', { className: 'cmo-mono', text: preview || '—', title: res.join(', ') }),
                        res.length ? el('button', { className: 'cmo-btn-mini', text: 'Copy (' + res.length + ')', onClick: () => copyText(res.join(' '), 'Copied pocket residues') }) : null,
                    ]);
                },
            },
        ];

        const sec = el('div', { className: 'cmo-section' });
        sec.appendChild(el('div', { className: 'cmo-section-head' }, [
            el('div', { className: 'cmo-section-title' }, [
                'Predicted Binding Pockets',
                el('span', { className: 'cmo-section-count', text: pockets.length + ' pockets' }),
            ]),
            el('button', {
                className: 'cmo-btn-mini',
                text: 'Export CSV',
                onClick: () => exportCsv(pockets, [
                    { key: 'rank', label: 'rank' }, { key: 'score', label: 'score' },
                    { key: 'probability', label: 'probability' },
                    { key: 'center', label: 'center_xyz', raw: r => (r.center || []).join(' ') },
                    { key: 'residues', label: 'residues', raw: r => (r.residues || r.residue_ids || []).join(' ') },
                ], (jobName || 'p2rank') + '_pockets.csv'),
            }),
        ]));
        sec.appendChild(makeDataTable(pockets, cols).element);
        root.appendChild(sec);
        root.appendChild(makeRawJsonDetails(data));
        return root;
    }

    // -------------------------------------------------------------------------
    // 5. Foldseek — Structural Similarity Search
    // -------------------------------------------------------------------------
    function renderFoldseek(data, jobName) {
        const root = el('div', { className: 'cmo-root' });
        const hits = Array.isArray(data.hits) ? data.hits : [];
        const top = hits[0];

        root.appendChild(makeKpiGrid([
            { label: 'Database', value: String(data.database || 'PDB').toUpperCase() },
            { label: 'Structural Hits', value: hits.length.toLocaleString() },
            top ? { label: 'Top Hit', value: String(top.target || '—'), mono: true, color: 'var(--accent-primary-light)' } : null,
            top && top.evalue !== undefined ? { label: 'Best E-value', value: fmtNum(top.evalue, 2), mono: true, color: 'var(--accent-success)' } : null,
            top && (top.identity !== undefined || top.seq_id !== undefined) ? { label: 'Top Identity', value: fmtNum(top.identity ?? top.seq_id, 1) + '%' } : null,
        ]));

        const search = el('input', { className: 'cmo-input', attrs: { type: 'text', placeholder: 'Filter target ID...' } });
        const cols = [
            { key: 'rank', label: '#', render: (r, i) => '#' + (i + 1) },
            {
                key: 'target', label: 'Target Structure', sortable: true,
                render: r => {
                    const t = String(r.target || '');
                    const pdbMatch = t.match(/^([0-9][A-Za-z0-9]{3})(?:[._-]|$)/);
                    const afMatch = t.match(/^AF-([A-Za-z0-9]+)-F\d/);
                    if (pdbMatch) {
                        return el('a', {
                            className: 'cmo-mono',
                            text: t + ' ↗',
                            style: 'color:var(--accent-primary-light);text-decoration:none;font-weight:600;',
                            attrs: { href: 'https://www.rcsb.org/structure/' + pdbMatch[1].toUpperCase(), target: '_blank', rel: 'noopener noreferrer' },
                        });
                    }
                    if (afMatch) {
                        return el('a', {
                            className: 'cmo-mono',
                            text: t + ' ↗',
                            style: 'color:var(--accent-primary-light);text-decoration:none;font-weight:600;',
                            attrs: { href: 'https://alphafold.ebi.ac.uk/entry/' + afMatch[1], target: '_blank', rel: 'noopener noreferrer' },
                        });
                    }
                    return el('span', { className: 'cmo-mono', text: t, style: 'font-weight:600;color:var(--text-primary);' });
                },
            },
            {
                key: 'identity', label: 'Seq Identity', sortable: true,
                sortValue: r => r.identity ?? r.seq_id,
                render: r => {
                    const v = r.identity ?? r.seq_id;
                    if (typeof v !== 'number') return '—';
                    const pct = v <= 1 ? v * 100 : v;
                    return el('span', { className: 'cmo-pill ' + (pct >= 50 ? 'is-good' : (pct >= 25 ? 'is-accent' : 'is-neutral')), text: fmtNum(pct, 1) + '%' });
                },
            },
            { key: 'length', label: 'Aln Len', sortable: true, sortValue: r => r.length ?? r.aln_len, render: r => String(r.length ?? r.aln_len ?? '—'), mono: true },
            { key: 'evalue', label: 'E-value', sortable: true, mono: true },
            { key: 'bits', label: 'Bit Score', sortable: true, mono: true },
            ...(hits.some(h => h.alntmscore !== undefined) ? [{ key: 'alntmscore', label: 'TM-score', sortable: true, mono: true }] : []),
        ];

        const tbl = makeDataTable(hits, cols, { defaultSortKey: 'evalue', defaultSortAsc: true });
        search.addEventListener('input', () => tbl.setFilter(search.value));

        const sec = el('div', { className: 'cmo-section' });
        sec.appendChild(el('div', { className: 'cmo-section-head' }, [
            el('div', { className: 'cmo-section-title' }, [
                'Structural Alignment Hits',
                el('span', { className: 'cmo-section-count', text: hits.length + ' hits' }),
            ]),
            el('div', { className: 'cmo-toolbar' }, [
                search,
                el('button', {
                    className: 'cmo-btn-mini',
                    text: 'Export CSV',
                    onClick: () => exportCsv(hits, [
                        { key: 'target', label: 'target' },
                        { key: 'identity', label: 'identity', raw: r => r.identity ?? r.seq_id ?? '' },
                        { key: 'length', label: 'aln_len', raw: r => r.length ?? r.aln_len ?? '' },
                        { key: 'evalue', label: 'evalue' },
                        { key: 'bits', label: 'bits' },
                    ], (jobName || 'foldseek') + '_hits.csv'),
                }),
            ]),
        ]));
        sec.appendChild(tbl.element);
        root.appendChild(sec);
        root.appendChild(makeRawJsonDetails(data));
        return root;
    }

    // -------------------------------------------------------------------------
    // 6. AMPLIFY — Zero-shot Mutation Scoring & Sequence Naturalness
    // -------------------------------------------------------------------------
    function renderAmplify(data, jobName) {
        if (data.mode === 'embeddings' || Array.isArray(data.embeddings)) {
            return renderEmbeddings(data, jobName);
        }
        const root = el('div', { className: 'cmo-root' });
        if (data.mode === 'score' && Array.isArray(data.scores)) {
            const rows = data.scores;
            root.appendChild(makeKpiGrid([
                { label: 'Model', value: String(data.model || 'AMPLIFY') },
                { label: 'Mode', value: 'Sequence Scoring' },
                { label: 'Sequences Scored', value: String(rows.length) },
                rows[0] && rows[0].perplexity !== undefined ? { label: 'Top Perplexity', value: fmtNum(rows[0].perplexity, 3) } : null,
            ]));
            const cols = [
                { key: 'idx', label: '#', render: (r, i) => '#' + (i + 1) },
                { key: 'length', label: 'Length (aa)', sortable: true, mono: true },
                { key: 'pseudo_log_likelihood', label: 'Pseudo-Log-Likelihood', sortable: true, mono: true },
                { key: 'mean_log_likelihood', label: 'Mean Log-Prob', sortable: true, mono: true },
                { key: 'perplexity', label: 'Perplexity', sortable: true, mono: true },
            ];
            root.appendChild(makeDataTable(rows, cols).element);
            root.appendChild(makeRawJsonDetails(data));
            return root;
        }

        // Mutate mode
        const suggestions = Array.isArray(data.top_suggestions) ? data.top_suggestions : (Array.isArray(data.mutations) ? data.mutations : []);
        const best = suggestions[0];
        root.appendChild(makeKpiGrid([
            { label: 'Model', value: String(data.model || 'AMPLIFY') },
            { label: 'Best Variant', value: best ? best.mutation : '—', sub: best && typeof best.log_likelihood_ratio === 'number' ? 'LLR ' + (best.log_likelihood_ratio > 0 ? '+' : '') + fmtNum(best.log_likelihood_ratio, 3) : '', color: best && best.log_likelihood_ratio > 0 ? 'var(--accent-success)' : undefined },
            { label: 'Mutations Scored', value: (data.num_mutations_scored || suggestions.length).toLocaleString() },
            data.sequence_length ? { label: 'Sequence Length', value: data.sequence_length + ' aa' } : null,
        ]));
        root.appendChild(el('div', { className: 'cmo-banner is-info', text: 'Sign convention: positive log-likelihood ratio (LLR = log P(mut) − log P(wt)) indicates more evolutionarily favorable substitutions.' }));

        const cols = [
            { key: 'rank', label: 'Rank', sortable: true, render: (r, i) => '#' + (r.rank ?? (i + 1)) },
            { key: 'mutation', label: 'Mutation', sortable: true, mono: true, render: r => el('span', { className: 'cmo-mono', text: r.mutation, style: 'font-weight:700;color:var(--text-primary);' }) },
            { key: 'position', label: 'Pos', sortable: true, mono: true },
            { key: 'sub', label: 'WT → Mut', render: r => el('span', { className: 'cmo-mono', text: (r.wildtype || '?') + ' → ' + (r.mutant || '?') }) },
            {
                key: 'log_likelihood_ratio', label: 'LLR', sortable: true,
                render: r => {
                    const v = r.log_likelihood_ratio ?? r.llr;
                    if (typeof v !== 'number') return '—';
                    const cls = v >= 0.5 ? 'is-good' : (v > 0 ? 'is-accent' : (v <= -1.0 ? 'is-bad' : 'is-warn'));
                    return el('span', { className: 'cmo-pill ' + cls, text: (v > 0 ? '+' : '') + fmtNum(v, 3) });
                },
            },
            {
                key: 'sequence', label: 'Variant Sequence', align: 'right',
                render: r => r.sequence ? el('button', { className: 'cmo-btn-mini', text: 'Copy Sequence', onClick: () => copyText(r.sequence, 'Copied ' + r.mutation) }) : '—',
            },
        ];
        const sec = el('div', { className: 'cmo-section' });
        sec.appendChild(el('div', { className: 'cmo-section-head' }, [
            el('div', { className: 'cmo-section-title' }, [
                'Zero-Shot Mutation Scores',
                el('span', { className: 'cmo-section-count', text: suggestions.length + ' variants' }),
            ]),
            el('button', {
                className: 'cmo-btn-mini',
                text: 'Export CSV',
                onClick: () => exportCsv(suggestions, [
                    { key: 'rank', label: 'rank' }, { key: 'mutation', label: 'mutation' },
                    { key: 'position', label: 'position' }, { key: 'log_likelihood_ratio', label: 'llr' },
                    { key: 'sequence', label: 'sequence' },
                ], (jobName || 'amplify') + '_mutations.csv'),
            }),
        ]));
        sec.appendChild(makeDataTable(suggestions, cols, { defaultSortKey: 'log_likelihood_ratio', defaultSortAsc: false }).element);
        root.appendChild(sec);
        root.appendChild(makeRawJsonDetails(data));
        return root;
    }

    // -------------------------------------------------------------------------
    // 7. ProstT5 — Sequence <-> 3Di Structure Tokens
    // -------------------------------------------------------------------------
    function renderProstT5(data, jobName) {
        const root = el('div', { className: 'cmo-root' });
        if (typeof data.three_di === 'string') {
            root.appendChild(makeKpiGrid([
                { label: 'Task', value: 'Sequence → 3Di Tokens' },
                { label: 'Length', value: (data.length || data.three_di.length) + ' tokens' },
                { label: 'Alphabet', value: 'Foldseek 3Di (20 letters)' },
            ]));
            const sec = el('div', { className: 'cmo-section' });
            sec.appendChild(el('div', { className: 'cmo-section-head' }, [
                el('div', { className: 'cmo-section-title', text: 'Predicted 3Di Structure Sequence' }),
                el('div', { className: 'cmo-toolbar' }, [
                    el('button', { className: 'cmo-btn-mini', text: 'Copy 3Di', onClick: () => copyText(data.three_di, 'Copied 3Di string') }),
                    el('button', { className: 'cmo-btn-mini', text: 'Download .3di', onClick: () => downloadTextFile('>prostt5_3di\n' + data.three_di + '\n', (jobName || 'prostt5') + '.3di') }),
                ]),
            ]));
            sec.appendChild(el('div', { className: 'cmo-code-box', text: data.three_di }));
            root.appendChild(sec);
            root.appendChild(makeRawJsonDetails(data));
            return root;
        }

        const seqs = Array.isArray(data.sequences) ? data.sequences : [];
        root.appendChild(makeKpiGrid([
            { label: 'Task', value: 'Inverse Folding (3Di → AA)' },
            { label: 'Designed Sequences', value: String(seqs.length) },
            seqs[0] ? { label: 'Avg Length', value: Math.round(seqs.reduce((s, x) => s + x.length, 0) / seqs.length) + ' aa' } : null,
        ]));
        const list = el('div', { style: 'display:flex;flex-direction:column;gap:8px;' });
        seqs.forEach((s, idx) => {
            list.appendChild(el('div', { className: 'cmo-fasta-card' }, [
                el('div', { className: 'cmo-fasta-head' }, [
                    el('span', { className: 'cmo-pill is-accent', text: 'Design #' + (idx + 1) + ' · ' + s.length + ' aa' }),
                    el('button', { className: 'cmo-btn-mini', text: 'Copy Sequence', onClick: () => copyText(s, 'Copied sequence #' + (idx + 1)) }),
                ]),
                el('div', { className: 'cmo-fasta-body', text: s }),
            ]));
        });
        root.appendChild(list);
        root.appendChild(makeRawJsonDetails(data));
        return root;
    }

    // -------------------------------------------------------------------------
    // 8. Embeddings Models (ESM-2, ProtT5, ChemBERTa-2, DNABERT-2, NT-v2, etc.)
    // -------------------------------------------------------------------------
    function renderEmbeddings(data, jobName) {
        const root = el('div', { className: 'cmo-root' });
        const embs = Array.isArray(data.embeddings) ? data.embeddings : [];
        const dim = data.dim || (embs[0] && Array.isArray(embs[0].mean) ? embs[0].mean.length : 0);

        root.appendChild(makeKpiGrid([
            { label: 'Embedding Model', value: String(data.model || 'Language Model') },
            { label: 'Embedding Dim', value: dim.toLocaleString() },
            { label: 'Vectors Computed', value: embs.length.toLocaleString() },
        ]));

        const rows = embs.map((item, idx) => {
            const vec = Array.isArray(item.mean) ? item.mean : (Array.isArray(item.embedding) ? item.embedding : []);
            let min = Infinity, max = -Infinity, sum = 0, sq = 0;
            for (let i = 0; i < vec.length; i++) {
                const x = vec[i];
                if (x < min) min = x;
                if (x > max) max = x;
                sum += x;
                sq += x * x;
            }
            return {
                idx: idx + 1,
                label: item.smiles || (item.length ? item.length + ' residues/bp' : 'Item ' + (idx + 1)),
                min: vec.length ? min : null,
                max: vec.length ? max : null,
                mean: vec.length ? sum / vec.length : null,
                norm: vec.length ? Math.sqrt(sq) : null,
                preview: '[' + vec.slice(0, 5).map(x => fmtNum(x, 4)).join(', ') + (vec.length > 5 ? ', …' : '') + ']',
                vec: vec,
            };
        });

        const cols = [
            { key: 'idx', label: '#', sortable: true },
            { key: 'label', label: 'Input', mono: true },
            { key: 'min', label: 'Min', sortable: true, mono: true },
            { key: 'max', label: 'Max', sortable: true, mono: true },
            { key: 'mean', label: 'Mean', sortable: true, mono: true },
            { key: 'norm', label: 'L2 Norm', sortable: true, mono: true },
            { key: 'preview', label: 'Vector Preview', mono: true },
            {
                key: 'copy', label: '', align: 'right',
                render: r => el('button', { className: 'cmo-btn-mini', text: 'Copy Vector', onClick: () => copyText(JSON.stringify(r.vec), 'Copied ' + r.vec.length + '-D vector') }),
            },
        ];

        const sec = el('div', { className: 'cmo-section' });
        sec.appendChild(el('div', { className: 'cmo-section-head' }, [
            el('div', { className: 'cmo-section-title' }, [
                'Mean-Pooled Embedding Vectors',
                el('span', { className: 'cmo-section-count', text: rows.length + ' × ' + dim + 'D' }),
            ]),
            el('button', {
                className: 'cmo-btn-mini',
                text: 'Export CSV',
                onClick: () => {
                    const hdr = ['index', 'input'].concat(Array.from({ length: dim }, (_, i) => 'd' + i)).join(',');
                    const body = rows.map(r => [r.idx, csvEscape(r.label)].concat(r.vec).join(',')).join('\n');
                    downloadTextFile(hdr + '\n' + body + '\n', (jobName || 'embeddings') + '.csv', 'text/csv;charset=utf-8');
                },
            }),
        ]));
        sec.appendChild(makeDataTable(rows, cols).element);
        root.appendChild(sec);
        root.appendChild(makeRawJsonDetails(data));
        return root;
    }

    // -------------------------------------------------------------------------
    // 9. Generic Structured JSON Fallback (for arbitrary BYOM models)
    // -------------------------------------------------------------------------
    function cellSummary(v) {
        if (v === null || v === undefined) return '—';
        if (typeof v === 'number') return fmtNum(v);
        if (typeof v === 'boolean') return v ? 'Yes' : 'No';
        if (typeof v === 'string') return v.length > 90 ? v.slice(0, 87) + '…' : v;
        if (isNumArray(v)) return v.length > 5 ? summarizeNums(v) : '[' + v.map(x => fmtNum(x, 3)).join(', ') + ']';
        if (Array.isArray(v)) return v.length > 5 ? v.slice(0, 5).map(cellSummary).join(', ') + ' … (+' + (v.length - 5) + ')' : v.map(cellSummary).join(', ');
        if (typeof v === 'object') {
            const entries = Object.entries(v);
            if (entries.length <= 4) return entries.map(([k, val]) => k + ': ' + cellSummary(val)).join(' · ');
            return '{' + entries.length + ' fields}';
        }
        return String(v);
    }

    function renderGenericJson(data) {
        const root = el('div', { className: 'cmo-root' });
        const scalarItems = [];
        const complexEntries = [];

        Object.entries(data || {}).forEach(([k, v]) => {
            if (v === null || v === undefined || typeof v === 'number' || typeof v === 'boolean' || (typeof v === 'string' && v.length <= 120)) {
                scalarItems.push({ label: prettyKey(k), value: typeof v === 'boolean' ? (v ? 'Yes' : 'No') : (typeof v === 'number' ? fmtNum(v) : String(v ?? '—')) });
            } else {
                complexEntries.push([k, v]);
            }
        });

        if (scalarItems.length) root.appendChild(makeKpiGrid(scalarItems));

        complexEntries.forEach(([k, v]) => {
            const sec = el('div', { className: 'cmo-section' });
            if (Array.isArray(v) && v.length && v.every(x => x && typeof x === 'object' && !Array.isArray(x))) {
                const colKeys = [];
                v.forEach(r => Object.keys(r).forEach(ck => { if (!colKeys.includes(ck) && colKeys.length < 10) colKeys.push(ck); }));
                const cols = colKeys.map(ck => ({
                    key: ck,
                    label: prettyKey(ck),
                    sortable: typeof v[0][ck] === 'number' || typeof v[0][ck] === 'string',
                    render: r => el('span', { className: 'cmo-mono', text: cellSummary(r[ck]), title: typeof r[ck] === 'string' ? r[ck] : '' }),
                }));
                sec.appendChild(el('div', { className: 'cmo-section-head' }, [
                    el('div', { className: 'cmo-section-title' }, [
                        prettyKey(k),
                        el('span', { className: 'cmo-section-count', text: v.length + (v.length === 1 ? ' entry' : ' entries') }),
                    ]),
                ]));
                sec.appendChild(makeDataTable(v, cols).element);
            } else if (v && typeof v === 'object' && !Array.isArray(v)) {
                sec.appendChild(el('div', { className: 'cmo-section-title', text: prettyKey(k) }));
                const nestedItems = Object.entries(v).map(([nk, nv]) => ({ label: prettyKey(nk), value: cellSummary(nv), mono: typeof nv === 'number' }));
                sec.appendChild(makeKpiGrid(nestedItems));
            } else if (typeof v === 'string') {
                sec.appendChild(el('div', { className: 'cmo-section-head' }, [
                    el('div', { className: 'cmo-section-title', text: prettyKey(k) + ' (' + v.length.toLocaleString() + ' chars)' }),
                    el('button', { className: 'cmo-btn-mini', text: 'Copy', onClick: () => copyText(v, 'Copied ' + k) }),
                ]));
                sec.appendChild(el('div', { className: 'cmo-code-box', text: v.length > 2000 ? v.slice(0, 2000) + '… [truncated — download full output]' : v }));
            } else {
                sec.appendChild(el('div', { className: 'cmo-section-title', text: prettyKey(k) }));
                sec.appendChild(el('div', { className: 'cmo-code-box', text: cellSummary(v) }));
            }
            root.appendChild(sec);
        });

        root.appendChild(makeRawJsonDetails(data));
        return root;
    }

    // -------------------------------------------------------------------------
    // Dispatcher for JSON results
    // -------------------------------------------------------------------------
    function renderStructuredJson(container, data, opts) {
        if (!container || !data || typeof data !== 'object') return;
        const jobName = (opts && opts.jobName) || 'output';
        const modelStr = String(data.model || (opts && opts.modelName) || '').toLowerCase();

        let view;
        if (modelStr.includes('thermompnn') || Array.isArray(data.top_stabilizing) || (Array.isArray(data.per_position) && data.per_position[0] && data.per_position[0].ddg_by_aa)) {
            view = renderThermoMPNN(data, jobName);
        } else if (modelStr.includes('admet-ai') || modelStr.includes('admet_ai') || (Array.isArray(data.molecules) && data.molecules[0] && (data.molecules[0].predictions || data.molecules[0].groups))) {
            view = renderAdmetAI(data, jobName);
        } else if (modelStr.includes('reinvent4') || (Array.isArray(data.molecules) && data.molecules[0] && data.molecules[0].smiles)) {
            view = renderReinvent4(data, jobName);
        } else if (Array.isArray(data.pockets)) {
            view = renderP2Rank(data, jobName);
        } else if (Array.isArray(data.hits)) {
            view = renderFoldseek(data, jobName);
        } else if (modelStr.includes('amplify') || Array.isArray(data.top_suggestions) || (data.mode === 'score' && Array.isArray(data.scores))) {
            view = renderAmplify(data, jobName);
        } else if (typeof data.three_di === 'string' || (data.mode === 'fold2aa' && Array.isArray(data.sequences))) {
            view = renderProstT5(data, jobName);
        } else if (Array.isArray(data.embeddings) && (data.dim || (data.embeddings[0] && Array.isArray(data.embeddings[0].mean)))) {
            view = renderEmbeddings(data, jobName);
        } else {
            view = renderGenericJson(data);
        }

        container.replaceWith(view);
    }

    // -------------------------------------------------------------------------
    // 10. Enhanced FASTA Renderer (LigandMPNN, ProteinMPNN, ProtGPT2, Evo 2)
    // -------------------------------------------------------------------------
    function parseFastaRecords(fastaText, sidecar) {
        const records = [];
        let cur = null;
        String(fastaText || '').split('\n').forEach(raw => {
            const line = raw.trim();
            if (!line) return;
            if (line.startsWith('>')) {
                if (cur) records.push(cur);
                cur = { header: line.slice(1).trim(), sequence: '' };
            } else if (cur) {
                cur.sequence += line.replace(/\s+/g, '');
            }
        });
        if (cur) records.push(cur);

        const kvRe = /\b([A-Za-z_][A-Za-z0-9_]*)\s*=\s*([^\s,;]+)/g;
        const parsed = records.map((rec, idx) => {
            const kv = {};
            let m;
            while ((m = kvRe.exec(rec.header)) !== null) kv[m[1].toLowerCase()] = m[2];
            const num = k => (kv[k] !== undefined && Number.isFinite(Number(kv[k]))) ? Number(kv[k]) : null;
            const isNative = idx === 0 && records.length > 1 && kv.id === undefined && kv.sample === undefined && kv.t === undefined && !/^(?:ligand_)?design[_\s#-]?\d*/i.test(rec.header);
            return {
                index: idx + 1,
                header: rec.header,
                sequence: rec.sequence,
                length: rec.sequence.replace(/\//g, '').length,
                isNative: isNative,
                temp: num('t') ?? num('temp'),
                score: num('score'),
                overall_confidence: num('overall_confidence'),
                ligand_confidence: num('ligand_confidence'),
                seq_rec: num('seq_rec') ?? num('seq_recovery'),
            };
        });

        // Merge sidecar scores if available
        const scList = sidecar && Array.isArray(sidecar.scores) ? sidecar.scores : [];
        if (scList.length) {
            const targets = parsed.filter(r => !r.isNative);
            const list = targets.length === scList.length ? targets : parsed;
            list.forEach((r, i) => {
                const sc = scList[i];
                if (sc === undefined || sc === null) return;
                if (typeof sc === 'number' && r.score === null && r.overall_confidence === null) {
                    if (sidecar.model_type) r.overall_confidence = sc;
                    else r.score = sc;
                } else if (typeof sc === 'object') {
                    if (r.score === null && typeof sc.score === 'number') r.score = sc.score;
                    if (r.overall_confidence === null && typeof sc.overall_confidence === 'number') r.overall_confidence = sc.overall_confidence;
                    if (r.ligand_confidence === null && typeof sc.ligand_confidence === 'number') r.ligand_confidence = sc.ligand_confidence;
                    if (r.seq_rec === null && typeof (sc.seq_rec ?? sc.seq_recovery) === 'number') r.seq_rec = sc.seq_rec ?? sc.seq_recovery;
                }
            });
        }
        return parsed;
    }

    function renderEnhancedFasta(container, fastaText, opts) {
        if (!container || !fastaText) return;
        const sidecar = (opts && opts.sidecar) || {};
        const records = parseFastaRecords(fastaText, sidecar);
        const designed = records.filter(r => !r.isNative);
        const activeList = designed.length ? designed : records;
        const avgLen = activeList.length ? Math.round(activeList.reduce((s, r) => s + r.length, 0) / activeList.length) : 0;
        const confs = activeList.map(r => r.overall_confidence).filter(x => typeof x === 'number');
        const ligConfs = activeList.map(r => r.ligand_confidence).filter(x => typeof x === 'number');
        const scores = activeList.map(r => r.score).filter(x => typeof x === 'number');
        const recs = activeList.map(r => r.seq_rec).filter(x => typeof x === 'number');

        let useColors = true;
        let query = '';
        const root = el('div', { className: 'cmo-root' });

        root.appendChild(makeKpiGrid([
            { label: 'Sequences', value: String(designed.length || records.length), sub: records.some(r => r.isNative) ? '+ 1 native backbone' : '' },
            { label: 'Avg Length', value: avgLen + ' aa' },
            sidecar.model_type ? { label: 'Model Mode', value: prettyKey(sidecar.model_type) } : null,
            confs.length ? { label: 'Best Confidence', value: fmtNum(Math.max(...confs), 3), color: 'var(--accent-success)' } : null,
            ligConfs.length ? { label: 'Best Ligand Conf.', value: fmtNum(Math.max(...ligConfs), 3), color: 'var(--accent-primary-light)' } : null,
            scores.length ? { label: 'Best Score (NLL)', value: fmtNum(Math.min(...scores), 3), color: 'var(--accent-success)' } : null,
            recs.length ? { label: 'Avg Recovery', value: fmtNum((recs.reduce((a, b) => a + b, 0) / recs.length) * (recs[0] <= 1 ? 100 : 1), 1) + '%' } : null,
            sidecar.packed_pdbs_count ? { label: 'Packed Backbones', value: String(sidecar.packed_pdbs_count) } : null,
        ]));

        const search = el('input', { className: 'cmo-input', attrs: { type: 'text', placeholder: 'Filter header or motif...' } });
        const colorBtn = el('button', { className: 'cmo-btn-mini is-active', text: 'Color Residues' });
        const listHost = el('div', { style: 'display:flex;flex-direction:column;gap:10px;' });

        function renderCards() {
            listHost.replaceChildren();
            const q = query.toLowerCase();
            records.filter(r => !q || r.header.toLowerCase().includes(q) || r.sequence.toLowerCase().includes(q)).slice(0, 100).forEach((rec, i) => {
                const pills = [
                    el('span', { className: 'cmo-pill ' + (rec.isNative ? 'is-neutral' : 'is-accent'), text: rec.isNative ? 'NATIVE' : ('SEQ #' + (i + (records.some(x => x.isNative) ? 0 : 1))) }),
                    rec.overall_confidence !== null ? el('span', { className: 'cmo-pill is-good', text: 'conf ' + fmtNum(rec.overall_confidence, 3) }) : null,
                    rec.ligand_confidence !== null ? el('span', { className: 'cmo-pill is-accent', text: 'lig ' + fmtNum(rec.ligand_confidence, 3) }) : null,
                    rec.score !== null ? el('span', { className: 'cmo-pill is-good', text: 'score ' + fmtNum(rec.score, 3) }) : null,
                    rec.seq_rec !== null ? el('span', { className: 'cmo-pill is-neutral', text: 'rec ' + fmtNum(rec.seq_rec <= 1 ? rec.seq_rec * 100 : rec.seq_rec, 1) + '%' }) : null,
                    rec.temp !== null ? el('span', { className: 'cmo-pill is-neutral', text: 'T=' + rec.temp }) : null,
                    el('span', { style: 'font-size:11px;color:var(--text-tertiary);', text: rec.length + ' aa' }),
                    el('button', { className: 'cmo-btn-mini', text: 'Copy', onClick: () => copyText(rec.sequence, 'Copied sequence') }),
                ];

                const seqBody = el('div', { className: 'cmo-fasta-body' });
                if (useColors && rec.sequence.length <= 2000) {
                    const frag = document.createDocumentFragment();
                    for (let k = 0; k < rec.sequence.length; k++) {
                        const ch = rec.sequence[k];
                        const sp = document.createElement('span');
                        sp.textContent = ch;
                        sp.style.color = AA_COLORS[ch.toUpperCase()] || 'var(--text-tertiary)';
                        frag.appendChild(sp);
                    }
                    seqBody.appendChild(frag);
                } else {
                    seqBody.textContent = rec.sequence;
                }

                listHost.appendChild(el('div', { className: 'cmo-fasta-card' }, [
                    el('div', { className: 'cmo-fasta-head' }, [
                        el('span', { className: 'cmo-mono', text: rec.header, style: 'font-weight:600;color:var(--text-primary);word-break:break-all;' }),
                        el('div', { style: 'display:flex;gap:6px;align-items:center;flex-wrap:wrap;' }, pills),
                    ]),
                    seqBody,
                ]));
            });
        }

        colorBtn.addEventListener('click', () => {
            useColors = !useColors;
            colorBtn.classList.toggle('is-active', useColors);
            renderCards();
        });
        search.addEventListener('input', () => { query = search.value.trim(); renderCards(); });

        root.appendChild(el('div', { className: 'cmo-section-head' }, [
            el('div', { className: 'cmo-section-title' }, [
                'FASTA Records',
                el('span', { className: 'cmo-section-count', text: records.length + ' records' }),
            ]),
            el('div', { className: 'cmo-toolbar' }, [search, colorBtn]),
        ]));
        renderCards();
        root.appendChild(listHost);
        if (Object.keys(sidecar).length) {
            root.appendChild(makeRawJsonDetails(sidecar, 'Sidecar Scores & Metadata'));
        }
        container.replaceChildren(root);
    }

    // -------------------------------------------------------------------------
    // 11. Enhanced SDF Renderer (GNINA, DiffDock custom) — 3D + Scores Table
    // -------------------------------------------------------------------------
    function parseSdfBlocks(text, sidecar) {
        const blocks = String(text || '').split('$$$$').map(b => b.replace(/^\s*\n/, '')).filter(b => b.trim());
        const sideScores = sidecar && Array.isArray(sidecar.scores) ? sidecar.scores : [];
        const sideConf = sidecar && Array.isArray(sidecar.position_confidence) ? sidecar.position_confidence : [];

        return blocks.map((block, i) => {
            const lines = block.split('\n');
            const counts = (lines[3] || '').match(/^\s*(\d+)\s+(\d+)/);
            const pose = {
                pose: i + 1,
                name: (lines[0] || '').trim() || ('Pose ' + (i + 1)),
                atoms: counts ? Number(counts[1]) : null,
                _sdf: block.trimEnd() + '\n$$$$\n',
            };
            const tag = /^>\s*<([^>]+)>/;
            for (let n = 0; n < lines.length; n++) {
                const m = lines[n].match(tag);
                if (m && lines[n + 1] !== undefined) {
                    const raw = lines[n + 1].trim();
                    const num = Number(raw);
                    pose[m[1]] = raw !== '' && Number.isFinite(num) ? num : raw;
                }
            }
            const sc = sideScores[i];
            if (sc && typeof sc === 'object') {
                Object.entries(sc).forEach(([k, v]) => {
                    if (pose[k] === undefined && v !== null && v !== undefined) pose[k] = v;
                });
            }
            if (sideConf[i] !== undefined && pose.confidence === undefined) {
                pose.confidence = sideConf[i];
            }
            // Canonical aliases for GNINA
            if (pose.affinity === undefined && pose.minimizedAffinity !== undefined) pose.affinity = pose.minimizedAffinity;
            if (pose.cnn_score === undefined && pose.CNNscore !== undefined) pose.cnn_score = pose.CNNscore;
            if (pose.cnn_affinity === undefined && pose.CNNaffinity !== undefined) pose.cnn_affinity = pose.CNNaffinity;
            return pose;
        });
    }

    function renderEnhancedSdf(container, sdfText, opts) {
        if (!container || !sdfText) return;
        const sidecar = (opts && opts.sidecar) || {};
        const jobName = (opts && opts.jobName) || 'poses';
        const poses = parseSdfBlocks(sdfText, sidecar);
        const root = el('div', { className: 'cmo-root' });

        const affinities = poses.map(p => p.affinity).filter(x => typeof x === 'number');
        const cnnScores = poses.map(p => p.cnn_score).filter(x => typeof x === 'number');
        const cnnAffs = poses.map(p => p.cnn_affinity).filter(x => typeof x === 'number');
        const confs = poses.map(p => p.confidence).filter(x => typeof x === 'number');

        root.appendChild(makeKpiGrid([
            { label: 'Docked Poses', value: String(poses.length) },
            affinities.length ? { label: 'Best Vina Affinity', value: fmtNum(Math.min(...affinities), 2) + ' kcal/mol', color: 'var(--accent-success)' } : null,
            cnnScores.length ? { label: 'Best CNN Score', value: fmtNum(Math.max(...cnnScores), 3), color: 'var(--accent-primary-light)' } : null,
            cnnAffs.length ? { label: 'Best CNN Affinity', value: fmtNum(Math.max(...cnnAffs), 2) + ' pK' } : null,
            confs.length ? { label: 'Best Confidence', value: fmtNum(Math.max(...confs), 3), color: 'var(--accent-primary-light)' } : null,
        ]));

        // Interactive 3D Pose Viewer
        let sdfViewer = null;
        const viewerLabel = el('span', { className: 'cmo-pill is-accent', text: 'Viewing Pose #1' });
        const viewerWrap = el('div', { className: 'cmo-sdf-viewer-wrap' });
        const viewerDiv = el('div', { id: 'cmo-sdf-3d-viewer', style: 'width:100%;height:100%;', attrs: { 'data-phonos-viewer': '' } });
        viewerWrap.appendChild(viewerDiv);

        function loadPoseIn3D(poseObj) {
            viewerLabel.textContent = 'Viewing Pose #' + poseObj.pose + (typeof poseObj.affinity === 'number' ? ' · ' + fmtNum(poseObj.affinity, 2) + ' kcal/mol' : '');
            if (!global.PhonosViewer) return;
            if (!sdfViewer) {
                sdfViewer = global.PhonosViewer.create('cmo-sdf-3d-viewer', {
                    alphafoldView: false,
                    hideControls: true,
                    hideCanvasControls: ['animation', 'controlToggle', 'controlInfo'],
                    sequencePanel: false,
                    focusPanel: false,
                });
            }
            sdfViewer.loadData(poseObj._sdf, 'sdf').then(() => {
                if (sdfViewer.resetView) sdfViewer.resetView();
            }).catch(() => {});
        }

        if (global.PhonosViewer && poses.length) {
            const vSec = el('div', { className: 'cmo-section' }, [
                el('div', { className: 'cmo-section-head' }, [
                    el('div', { className: 'cmo-section-title' }, ['3D Ligand Pose Viewer', viewerLabel]),
                    el('span', { style: 'font-size:11px;color:var(--text-tertiary);', text: 'Click any pose row below to inspect its 3D conformation' }),
                ]),
                viewerWrap,
            ]);
            root.appendChild(vSec);
        }

        // Build clean poses table
        const cols = [
            { key: 'pose', label: 'Pose', sortable: true, render: r => el('span', { className: 'cmo-pill ' + (r.pose === 1 ? 'is-good' : 'is-neutral'), text: '#' + r.pose }) },
            { key: 'name', label: 'Name', mono: true },
            { key: 'atoms', label: 'Atoms', sortable: true, mono: true },
        ];
        if (affinities.length) {
            cols.push({
                key: 'affinity', label: 'Affinity (kcal/mol)', sortable: true,
                render: r => typeof r.affinity === 'number' ? el('span', { className: 'cmo-pill ' + (r.affinity <= -7 ? 'is-good' : (r.affinity <= -5 ? 'is-accent' : 'is-neutral')), text: fmtNum(r.affinity, 2) }) : '—',
            });
        }
        if (cnnScores.length) {
            cols.push({
                key: 'cnn_score', label: 'CNN Score', sortable: true,
                render: r => typeof r.cnn_score === 'number' ? el('span', { className: 'cmo-pill ' + (r.cnn_score >= 0.7 ? 'is-good' : (r.cnn_score >= 0.4 ? 'is-warn' : 'is-neutral')), text: fmtNum(r.cnn_score, 3) }) : '—',
            });
        }
        if (cnnAffs.length) {
            cols.push({ key: 'cnn_affinity', label: 'CNN Affinity', sortable: true, mono: true });
        }
        if (confs.length) {
            cols.push({ key: 'confidence', label: 'Confidence', sortable: true, mono: true });
        }
        cols.push({
            key: 'actions', label: 'Actions', align: 'right',
            render: r => el('div', { style: 'display:flex;gap:6px;justify-content:flex-end;' }, [
                global.PhonosViewer ? el('button', { className: 'cmo-btn-mini', text: 'View 3D', onClick: () => loadPoseIn3D(r) }) : null,
                el('button', { className: 'cmo-btn-mini', text: 'Download .sdf', onClick: () => downloadTextFile(r._sdf, jobName + '_pose_' + r.pose + '.sdf') }),
            ]),
        });

        const tbl = makeDataTable(poses, cols, {
            initialActiveIndex: 0,
            onRowClick: p => loadPoseIn3D(p),
        });
        root.appendChild(el('div', { className: 'cmo-section' }, [
            el('div', { className: 'cmo-section-head' }, [
                el('div', { className: 'cmo-section-title' }, ['Docked Poses', el('span', { className: 'cmo-section-count', text: poses.length + ' poses' })]),
            ]),
            tbl.element,
        ]));
        if (Object.keys(sidecar).length) {
            root.appendChild(makeRawJsonDetails(sidecar, 'Docking Scores & Sidecar Metadata'));
        }
        container.replaceChildren(root);

        if (global.PhonosViewer && poses.length) {
            setTimeout(() => loadPoseIn3D(poses[0]), 60);
        }
    }

    // -------------------------------------------------------------------------
    // 12. Sidecar Metadata Panel inside 3D Structure .viz-sidebar
    //     (Chai-1, AlphaFold 3, AlphaFold 2, BioEmu-2, Boltz-2, OpenFold3, etc.)
    // -------------------------------------------------------------------------
    function renderStructureSidecar(container, sidecar) {
        if (!container || !sidecar || typeof sidecar !== 'object' || Object.keys(sidecar).length === 0) return;

        const panel = el('div', { className: 'cmo-sidecar-panel' });
        panel.appendChild(el('h4', {
            text: 'Model Metrics & Scores',
            style: 'margin:0;font-size:12px;color:var(--text-secondary);text-transform:uppercase;letter-spacing:0.05em;',
        }));

        if (sidecar.all_frames_failed_physicality) {
            panel.appendChild(el('div', {
                className: 'cmo-banner is-warn',
                text: 'No sampled conformations passed the strict physicality filter; showing unfiltered frames.',
                style: 'padding:8px 10px;font-size:11px;',
            }));
        }

        // Flatten top-level scalars & key nested score objects cleanly
        const kvList = [];
        const addKv = (k, v) => {
            if (v === null || v === undefined || v === '') return;
            kvList.push([prettyKey(k), typeof v === 'number' ? fmtNum(v, 3) : (typeof v === 'boolean' ? (v ? 'Yes' : 'No') : String(v))]);
        };

        if (sidecar.num_passed !== undefined && sidecar.num_samples !== undefined) {
            kvList.push(['Physicality Pass', sidecar.num_passed + ' / ' + sidecar.num_samples]);
        }
        if (sidecar.structures_count !== undefined) addKv('Structures Returned', sidecar.structures_count);
        if (sidecar.pdbs_count !== undefined) addKv('Models Returned', sidecar.pdbs_count);

        // AlphaFold 3 confidences dict
        if (sidecar.confidences && typeof sidecar.confidences === 'object' && !Array.isArray(sidecar.confidences)) {
            ['ranking_score', 'ptm', 'iptm', 'fraction_disordered', 'has_clash'].forEach(k => {
                if (sidecar.confidences[k] !== undefined) addKv(k, sidecar.confidences[k]);
            });
        }
        // BioEmu-2 ensemble_stats dict
        if (sidecar.ensemble_stats && typeof sidecar.ensemble_stats === 'object') {
            Object.entries(sidecar.ensemble_stats).forEach(([k, v]) => {
                if (typeof v === 'number' || typeof v === 'string') addKv(k, v);
            });
        }
        // Chai-1 / AlphaFold2 / OpenFold3 top model scores
        if (Array.isArray(sidecar.scores) && sidecar.scores.length) {
            const s0 = sidecar.scores[0];
            if (s0 && typeof s0 === 'object') {
                Object.entries(s0).forEach(([k, v]) => {
                    if (k === 'model_idx' || k === 'rank') return;
                    if (typeof v === 'number' || typeof v === 'string') addKv('Top ' + k, v);
                });
            } else if (typeof s0 === 'number') {
                addKv('Top Score', s0);
            }
        }
        // Boltz-2 custom score arrays
        ['confidence_scores', 'ptm_scores', 'iptm_scores', 'complex_plddt_scores'].forEach(k => {
            if (Array.isArray(sidecar[k]) && typeof sidecar[k][0] === 'number') {
                addKv(k.replace('_scores', ''), sidecar[k][0]);
            }
        });
        // Useful scalar context fields
        ['mode', 'msa_mode', 'sampler', 'physicality_filter', 'data_pipeline', 'checkpoint'].forEach(k => {
            if (sidecar[k] !== undefined) addKv(k, sidecar[k]);
        });

        // Any other scalar fields
        const skip = new Set([
            'model', 'num_passed', 'num_samples', 'all_frames_failed_physicality', 'structures_count', 'pdbs_count',
            'confidences', 'ensemble_stats', 'scores', 'physicality', 'mode', 'msa_mode', 'sampler',
            'physicality_filter', 'data_pipeline', 'checkpoint', 'confidence_scores', 'ptm_scores', 'iptm_scores', 'complex_plddt_scores',
        ]);
        Object.entries(sidecar).forEach(([k, v]) => {
            if (skip.has(k)) return;
            if (typeof v === 'number' || typeof v === 'string' || typeof v === 'boolean') addKv(k, v);
        });

        kvList.forEach(([k, v]) => {
            panel.appendChild(el('div', { className: 'cmo-sidecar-kv' }, [
                el('span', { className: 'cmo-sidecar-k', text: k }),
                el('span', { className: 'cmo-sidecar-v', text: v }),
            ]));
        });

        // If multi-model scores array (e.g. Chai-1 5 models, AF2 ranked models), show compact collapsible list
        if (Array.isArray(sidecar.scores) && sidecar.scores.length > 1) {
            const det = el('details', { className: 'cmo-raw-details' });
            det.appendChild(el('summary', { text: 'All Ranked Models (' + sidecar.scores.length + ')', style: 'padding:7px 10px;font-size:11px;' }));
            const list = el('div', { style: 'padding:6px 8px;display:flex;flex-direction:column;gap:4px;' });
            sidecar.scores.slice(0, 10).forEach((s, i) => {
                const txt = typeof s === 'object'
                    ? Object.entries(s).filter(([k]) => k !== 'model_idx').map(([k, v]) => k + ': ' + (typeof v === 'number' ? fmtNum(v, 3) : v)).join(' · ')
                    : fmtNum(s, 3);
                list.appendChild(el('div', { className: 'cmo-sidecar-kv' }, [
                    el('span', { className: 'cmo-sidecar-k', text: '#' + (i + 1) }),
                    el('span', { className: 'cmo-sidecar-v', text: txt, style: 'font-size:10.5px;' }),
                ]));
            });
            det.appendChild(list);
            panel.appendChild(det);
        }

        container.replaceChildren(panel);
    }

    global.PhonosCustomModelOutput = {
        renderStructuredJson: renderStructuredJson,
        renderEnhancedFasta: renderEnhancedFasta,
        renderEnhancedSdf: renderEnhancedSdf,
        renderStructureSidecar: renderStructureSidecar,
    };
})(window);
