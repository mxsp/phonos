/* Interactive renderer for AlphaGenome job output (tracks, contact maps, sashimi, scores, ISM, gradients). */
(function () {
    'use strict';

    const dataEl = document.getElementById('alphagenome-data');
    if (!dataEl) return;
    let DATA = null;
    try {
        DATA = JSON.parse(dataEl.textContent || '{}');
    } catch (e) {
        console.error('AlphaGenome output JSON parse failed:', e);
        return;
    }

    const esc = (s) => String(s == null ? '' : s)
        .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');

    const fmtBp = (pos) => {
        if (pos == null || Number.isNaN(Number(pos))) return '';
        const n = Number(pos);
        if (n >= 1e6) return (n / 1e6).toFixed(4) + ' Mb';
        if (n >= 1e3) return (n / 1e3).toFixed(2) + ' kb';
        return Math.round(n) + ' bp';
    };

    const charts = [];
    const destroyCharts = () => {
        while (charts.length) {
            try { charts.pop().destroy(); } catch (e) {}
        }
    };

    // -----------------------------------------------------------------------
    // 1. Multi-Track Genomic Browser (Chart.js)
    // -----------------------------------------------------------------------
    const trackState = {
        modality: (DATA.track_modalities || [])[0] || '',
        strand: 'all',
        query: '',
        viewMode: 'overlay', // 'overlay' | 'diff'
        zoomed: true,
        limit: 6,
    };

    function renderTrackBrowser() {
        const container = document.getElementById('agv-tracks-list');
        const pillsEl = document.getElementById('agv-mod-pills');
        if (!container || !pillsEl) return;

        const mods = DATA.track_modalities || [];
        if (!mods.length) return;

        pillsEl.innerHTML = mods.map((m) => {
            const g = DATA.track_groups[m] || {};
            const cnt = (g.tracks || []).length;
            return `<button type="button" class="agv-pill${trackState.modality === m ? ' active' : ''}" data-agv-mod="${esc(m)}">${esc(m)} (${cnt})</button>`;
        }).join('');

        const modObj = DATA.track_groups[trackState.modality] || {};
        const allTracks = modObj.tracks || [];
        const q = trackState.query.trim().toLowerCase();
        const filtered = allTracks.filter((tr) => {
            if (trackState.strand !== 'all' && (tr.strand || '.') !== trackState.strand) return false;
            if (q) {
                const hay = [tr.name, tr.biosample_name, tr.ontology_curie, tr.gtex_tissue, tr.transcription_factor, tr.histone_mark, tr['Assay title']]
                    .filter(Boolean).join(' ').toLowerCase();
                if (!hay.includes(q)) return false;
            }
            return true;
        });

        const hasVariant = !!(DATA.variant && allTracks.some((t) => t.alt_binned_profile || t.zoom_alt_profile));
        const hasZoom = allTracks.some((t) => t.zoom_ref_profile && t.zoom_ref_profile.length);
        const zoomWrap = document.getElementById('agv-zoom-wrap');
        const diffWrap = document.getElementById('agv-diff-wrap');
        if (zoomWrap) zoomWrap.style.display = hasZoom ? '' : 'none';
        if (diffWrap) diffWrap.style.display = hasVariant ? '' : 'none';

        destroyCharts();
        if (!filtered.length) {
            container.innerHTML = '<div class="agv-note">No tracks match the current strand/biosample filter.</div>';
            return;
        }

        const shown = filtered.slice(0, trackState.limit);
        const infoEl = document.getElementById('agv-track-count');
        if (infoEl) infoEl.textContent = `Showing ${shown.length} of ${filtered.length} tracks` + (modObj.resolution ? ` · ${modObj.resolution} bp native resolution` : '');

        container.innerHTML = shown.map((tr, i) => {
            const title = tr.biosample_name || tr.name || `${trackState.modality} #${tr.track_index}`;
            const tags = [
                tr.ontology_curie,
                tr.strand ? `strand ${tr.strand}` : null,
                tr.transcription_factor || tr.histone_mark || tr['Assay title'],
                tr.imputation_mode,
                tr.max_abs_diff != null ? `max |Δ|=${tr.max_abs_diff}` : `max=${tr.max}`,
                tr.peak_genomic_position != null ? `peak ${fmtBp(tr.peak_genomic_position)}` : null,
            ].filter(Boolean);
            return `<div class="agv-track-card">
                <div class="agv-track-meta">
                    <span class="agv-track-name">${esc(title)}</span>
                    <span class="agv-track-tags">${tags.map((t) => `<span>${esc(t)}</span>`).join(' · ')}</span>
                </div>
                <div class="agv-chart-box"><canvas id="agv-track-cv-${i}"></canvas></div>
            </div>`;
        }).join('');

        if (typeof Chart === 'undefined') return;

        const varPos = DATA.variant ? Number(DATA.variant.position) : null;
        shown.forEach((tr, i) => {
            const canvas = document.getElementById(`agv-track-cv-${i}`);
            if (!canvas) return;
            const useZoom = hasZoom && trackState.zoomed && tr.zoom_ref_profile && tr.zoom_ref_profile.length;
            const refProf = useZoom ? tr.zoom_ref_profile : (tr.binned_profile || []);
            const altProf = useZoom ? tr.zoom_alt_profile : tr.alt_binned_profile;
            const diffProf = useZoom ? tr.zoom_diff_profile : tr.diff_binned_profile;
            const iv = (useZoom && modObj.zoom_interval) ? modObj.zoom_interval : (modObj.interval || DATA.interval);
            const n = refProf.length;
            const labels = [];
            let varBinIdx = -1;
            for (let b = 0; b < n; b++) {
                if (iv && iv.start != null && iv.end != null && n > 1) {
                    const pos = iv.start + (b + 0.5) * (iv.end - iv.start) / n;
                    labels.push(fmtBp(pos));
                } else {
                    labels.push(`bin ${b + 1}`);
                }
            }
            if (varPos != null && iv && iv.start != null && iv.end > iv.start && varPos >= iv.start && varPos <= iv.end) {
                varBinIdx = Math.round(((varPos - iv.start) / (iv.end - iv.start)) * (n - 1));
            }

            const datasets = [];
            if (trackState.viewMode === 'diff' && diffProf && diffProf.length === n) {
                datasets.push({
                    label: 'Δ (Alt − Ref)',
                    data: diffProf,
                    borderColor: '#f59e0b',
                    backgroundColor: 'rgba(245, 158, 11, 0.22)',
                    borderWidth: 1.5,
                    pointRadius: 0,
                    fill: true,
                    tension: 0.15,
                });
            } else {
                datasets.push({
                    label: altProf ? 'Reference' : trackState.modality,
                    data: refProf,
                    borderColor: '#38bdf8',
                    backgroundColor: altProf ? 'rgba(56, 189, 248, 0.10)' : 'rgba(56, 189, 248, 0.22)',
                    borderWidth: 1.6,
                    pointRadius: 0,
                    fill: !altProf,
                    tension: 0.15,
                });
                if (altProf && altProf.length === n) {
                    datasets.push({
                        label: 'Alternate',
                        data: altProf,
                        borderColor: '#fb7185',
                        backgroundColor: 'rgba(251, 113, 133, 0.12)',
                        borderWidth: 1.6,
                        pointRadius: 0,
                        fill: false,
                        tension: 0.15,
                    });
                }
            }

            const variantLinePlugin = {
                id: 'agvVariantLine',
                afterDatasetsDraw(chart) {
                    if (varBinIdx < 0) return;
                    const xScale = chart.scales.x;
                    const yScale = chart.scales.y;
                    const x = xScale.getPixelForValue(varBinIdx);
                    const ctx = chart.ctx;
                    ctx.save();
                    ctx.strokeStyle = 'rgba(245, 158, 11, 0.85)';
                    ctx.lineWidth = 1.4;
                    ctx.setLineDash([4, 3]);
                    ctx.beginPath();
                    ctx.moveTo(x, yScale.top);
                    ctx.lineTo(x, yScale.bottom);
                    ctx.stroke();
                    ctx.restore();
                },
            };

            const ch = new Chart(canvas.getContext('2d'), {
                type: 'line',
                data: { labels, datasets },
                plugins: [variantLinePlugin],
                options: {
                    responsive: true,
                    maintainAspectRatio: false,
                    animation: false,
                    interaction: { mode: 'index', intersect: false },
                    plugins: {
                        legend: { display: datasets.length > 1, labels: { color: '#cbd5e1', boxWidth: 12, font: { size: 11 } } },
                    },
                    scales: {
                        x: { ticks: { color: '#94a3b8', maxTicksLimit: 7, font: { size: 10 } }, grid: { color: 'rgba(148,163,184,0.08)' } },
                        y: { ticks: { color: '#94a3b8', maxTicksLimit: 4, font: { size: 10 } }, grid: { color: 'rgba(148,163,184,0.1)' } },
                    },
                },
            });
            charts.push(ch);
        });
    }

    // -----------------------------------------------------------------------
    // 2. 2D Contact Maps Heatmap Canvas
    // -----------------------------------------------------------------------
    function renderContactMap() {
        const cv = document.getElementById('agv-contact-canvas');
        const sel = document.getElementById('agv-contact-track');
        const modeSel = document.getElementById('agv-contact-mode');
        const readout = document.getElementById('agv-contact-readout');
        if (!cv || !DATA.contact_modalities || !DATA.contact_modalities.length) return;

        const modObj = DATA.track_groups[DATA.contact_modalities[0]] || {};
        const tracks = modObj.tracks || [];
        if (!tracks.length) return;

        if (sel && !sel.options.length) {
            sel.innerHTML = tracks.map((t, i) => `<option value="${i}">${esc(t.biosample_name || t.name || `Track #${i}`)}</option>`).join('');
        }
        const tIdx = sel ? Number(sel.value || 0) : 0;
        const tr = tracks[tIdx] || tracks[0];
        const hasDiff = !!(tr.diff_matrix && tr.diff_matrix.length);
        if (modeSel) {
            modeSel.style.display = hasDiff ? '' : 'none';
        }
        const mMode = (modeSel && hasDiff) ? modeSel.value : 'ref';
        const mat = mMode === 'diff' ? tr.diff_matrix : (mMode === 'alt' ? tr.alt_matrix : tr.matrix);
        if (!mat || !mat.length) return;

        const N = mat.length;
        const pxSize = 320;
        cv.width = pxSize;
        cv.height = pxSize;
        const ctx = cv.getContext('2d');
        const cell = pxSize / N;

        let minV = Infinity, maxV = -Infinity;
        for (let r = 0; r < N; r++) {
            for (let c = 0; c < N; c++) {
                const v = mat[r][c];
                if (v < minV) minV = v;
                if (v > maxV) maxV = v;
            }
        }
        const absMax = Math.max(1e-6, Math.abs(minV), Math.abs(maxV));

        for (let r = 0; r < N; r++) {
            for (let c = 0; c < N; c++) {
                const v = mat[r][c];
                if (mMode === 'diff') {
                    const t = Math.max(-1, Math.min(1, v / absMax));
                    if (t >= 0) {
                        const g = Math.round(255 * (1 - t));
                        ctx.fillStyle = `rgb(239, ${Math.round(68 + 187 * (1 - t))}, ${Math.round(68 + 187 * (1 - t))})`;
                        if (t < 0.05) ctx.fillStyle = '#1e293b';
                    } else {
                        const a = -t;
                        ctx.fillStyle = `rgb(${Math.round(56 + 199 * (1 - a))}, ${Math.round(189 + 66 * (1 - a))}, 248)`;
                        if (a < 0.05) ctx.fillStyle = '#1e293b';
                    }
                } else {
                    const t = maxV > minV ? (v - minV) / (maxV - minV) : 0;
                    const rr = Math.round(15 + 240 * Math.pow(t, 0.75));
                    const gg = Math.round(23 + 180 * Math.pow(t, 1.3));
                    const bb = Math.round(42 + 80 * (1 - t));
                    ctx.fillStyle = `rgb(${rr},${gg},${bb})`;
                }
                ctx.fillRect(c * cell, r * cell, Math.ceil(cell), Math.ceil(cell));
            }
        }

        const iv = modObj.interval || DATA.interval;
        cv.onmousemove = (ev) => {
            if (!readout) return;
            const rect = cv.getBoundingClientRect();
            const c = Math.max(0, Math.min(N - 1, Math.floor(((ev.clientX - rect.left) / rect.width) * N)));
            const r = Math.max(0, Math.min(N - 1, Math.floor(((ev.clientY - rect.top) / rect.height) * N)));
            const val = mat[r][c];
            let coordTxt = `bin (${r + 1}, ${c + 1})`;
            if (iv && iv.start != null && iv.end > iv.start) {
                const p1 = iv.start + ((r + 0.5) * (iv.end - iv.start)) / N;
                const p2 = iv.start + ((c + 0.5) * (iv.end - iv.start)) / N;
                coordTxt = `${fmtBp(p1)} × ${fmtBp(p2)}`;
            }
            readout.textContent = `${coordTxt} · value = ${val}`;
        };
    }

    // -----------------------------------------------------------------------
    // 3. Sashimi Splice Junction Arcs + Table
    // -----------------------------------------------------------------------
    function renderSashimi() {
        const svg = document.getElementById('agv-sashimi-svg');
        const tbody = document.getElementById('agv-junc-tbody');
        if (!svg || !DATA.junction_modalities || !DATA.junction_modalities.length) return;

        const jmod = DATA.track_groups[DATA.junction_modalities[0]] || {};
        const juncs = jmod.junctions || [];
        if (!juncs.length) return;

        const iv = DATA.interval || {
            start: Math.min(...juncs.map((j) => j.start)),
            end: Math.max(...juncs.map((j) => j.end)),
        };
        const span = Math.max(1, iv.end - iv.start);
        const W = 900, H = 190, baseY = 162;
        const maxScore = Math.max(1e-6, ...juncs.map((j) => Math.abs(j.delta != null ? j.delta : (j.score || 0))));

        const arcs = juncs.slice(0, 35).map((j) => {
            const x1 = Math.max(10, Math.min(W - 10, 10 + ((j.start - iv.start) / span) * (W - 20)));
            const x2 = Math.max(10, Math.min(W - 10, 10 + ((j.end - iv.start) / span) * (W - 20)));
            const mid = (x1 + x2) / 2;
            const val = j.delta != null ? j.delta : (j.score || 0);
            const norm = Math.abs(val) / maxScore;
            const ctrlY = Math.max(14, baseY - 25 - norm * 125);
            const stroke = j.delta != null ? (j.delta >= 0 ? '#10b981' : '#fb7185') : '#38bdf8';
            const sw = (1 + norm * 2.8).toFixed(1);
            const tip = `${j.chromosome}:${j.start}-${j.end} (${j.strand}) score=${j.score}` + (j.delta != null ? ` Δ=${j.delta}` : '');
            return `<path d="M ${x1.toFixed(1)} ${baseY} Q ${mid.toFixed(1)} ${ctrlY.toFixed(1)} ${x2.toFixed(1)} ${baseY}" fill="none" stroke="${stroke}" stroke-width="${sw}" stroke-opacity="0.78"><title>${esc(tip)}</title></path>`;
        }).join('');

        let varLine = '';
        if (DATA.variant && DATA.variant.position >= iv.start && DATA.variant.position <= iv.end) {
            const vx = 10 + ((DATA.variant.position - iv.start) / span) * (W - 20);
            varLine = `<line x1="${vx.toFixed(1)}" y1="8" x2="${vx.toFixed(1)}" y2="${baseY + 8}" stroke="#f59e0b" stroke-width="1.5" stroke-dasharray="4 3"/>`;
        }
        svg.innerHTML = `<line x1="10" y1="${baseY}" x2="${W - 10}" y2="${baseY}" stroke="#475569" stroke-width="1.5"/>
            ${arcs}${varLine}
            <text x="12" y="182" fill="#94a3b8" font-size="11" font-family="monospace">${esc(fmtBp(iv.start))}</text>
            <text x="${W - 12}" y="182" text-anchor="end" fill="#94a3b8" font-size="11" font-family="monospace">${esc(fmtBp(iv.end))}</text>`;

        if (tbody) {
            tbody.innerHTML = juncs.slice(0, 60).map((j) => `<tr>
                <td><code>${esc(j.chromosome)}:${Number(j.start).toLocaleString()}-${Number(j.end).toLocaleString()}</code></td>
                <td>${esc(j.strand || '.')}</td>
                <td class="num">${Number(j.width_bp || 0).toLocaleString()}</td>
                <td>${esc(j.biosample_name || j.name || '—')}</td>
                <td class="num">${j.ref_score != null ? j.ref_score : j.score}</td>
                <td class="num">${j.alt_score != null ? j.alt_score : '—'}</td>
                <td class="num ${j.delta > 0 ? 'agv-pos' : (j.delta < 0 ? 'agv-neg' : '')}">${j.delta != null ? (j.delta > 0 ? '+' : '') + j.delta : '—'}</td>
            </tr>`).join('');
        }
    }

    // -----------------------------------------------------------------------
    // 4. Sortable & Filterable Quantitative Variant Scores Table
    // -----------------------------------------------------------------------
    const scoreState = { query: '', modality: 'ALL', sortCol: 'quantile_score', asc: false };

    function renderScoresTable() {
        const tbody = document.getElementById('agv-scores-tbody');
        const modSel = document.getElementById('agv-scores-mod');
        if (!tbody) return;
        const rows = (DATA.variant_scores && DATA.variant_scores.rows) || [];
        if (!rows.length) return;

        if (modSel && modSel.options.length <= 1) {
            const mods = Array.from(new Set(rows.map((r) => r.output_type || r.variant_scorer || 'OTHER'))).sort();
            modSel.innerHTML = '<option value="ALL">All modalities</option>' + mods.map((m) => `<option value="${esc(m)}">${esc(m)}</option>`).join('');
        }

        const q = scoreState.query.trim().toLowerCase();
        let filtered = rows.filter((r) => {
            const m = r.output_type || r.variant_scorer || 'OTHER';
            if (scoreState.modality !== 'ALL' && m !== scoreState.modality) return false;
            if (q) {
                const hay = [r.variant_id, r.variant, r.gene_name, r.gene_id, r.track_name, r.biosample_name, r.ontology_curie, r.output_type, r.variant_scorer]
                    .filter(Boolean).join(' ').toLowerCase();
                if (!hay.includes(q)) return false;
            }
            return true;
        });

        filtered.sort((a, b) => {
            const ka = a[scoreState.sortCol];
            const kb = b[scoreState.sortCol];
            const na = Number(ka), nb = Number(kb);
            if (!Number.isNaN(na) && !Number.isNaN(nb) && ka !== '' && kb !== '' && ka != null && kb != null) {
                return scoreState.asc ? (na - nb) : (Math.abs(nb) - Math.abs(na));
            }
            return scoreState.asc
                ? String(ka || '').localeCompare(String(kb || ''))
                : String(kb || '').localeCompare(String(ka || ''));
        });

        const countEl = document.getElementById('agv-scores-count');
        if (countEl) countEl.textContent = `${filtered.length} of ${DATA.variant_scores.total_scores || rows.length} scores`;

        tbody.innerHTML = filtered.slice(0, 300).map((r) => {
            const qv = r.quantile_score != null ? Number(r.quantile_score) : null;
            const rv = r.raw_score != null ? Number(r.raw_score) : null;
            const pct = qv != null ? Math.min(50, Math.abs(qv) * 50) : 0;
            const cls = (qv != null ? qv : (rv || 0)) >= 0 ? 'pos' : 'neg';
            const qCell = qv != null
                ? `<span class="agv-qbar-wrap"><span class="agv-qbar"><span class="agv-qbar-mid"></span><span class="agv-qbar-fill ${cls}" style="width:${pct.toFixed(1)}%"></span></span><span class="${cls === 'pos' ? 'agv-pos' : 'agv-neg'}">${qv >= 0 ? '+' : ''}${qv.toFixed(4)}</span></span>`
                : '—';
            return `<tr>
                <td><code>${esc(r.output_type || '—')}</code></td>
                <td><b>${esc(r.gene_name || r.gene_id || '—')}</b></td>
                <td>${esc(r.biosample_name || r.track_name || '—')}</td>
                <td><code>${esc(r.ontology_curie || '—')}</code></td>
                <td>${esc(r.variant_scorer || '—')}</td>
                <td class="num">${rv != null ? rv.toFixed(4) : '—'}</td>
                <td class="num">${qCell}</td>
            </tr>`;
        }).join('');
    }

    // -----------------------------------------------------------------------
    // 5. ISM Sequence Logo + 4xL Heatmap
    // -----------------------------------------------------------------------
    function renderISM() {
        const cv = document.getElementById('agv-ism-canvas');
        const readout = document.getElementById('agv-ism-readout');
        const tbody = document.getElementById('agv-ism-tbody');
        if (!cv || !DATA.ism || !DATA.ism.matrix || !DATA.ism.matrix.length) return;

        const mat = DATA.ism.matrix;
        const L = mat.length;
        const bases = ['A', 'C', 'G', 'T'];
        const baseColors = { A: '#10b981', C: '#38bdf8', G: '#f59e0b', T: '#fb7185' };
        const refSeq = DATA.ism.reference_sequence || '';
        const colW = Math.max(18, Math.min(34, Math.floor(860 / Math.max(1, L))));
        const padL = 36, logoH = 84, heatY = 104, rowH = 24;
        cv.width = padL + L * colW + 12;
        cv.height = heatY + 4 * rowH + 24;
        const ctx = cv.getContext('2d');
        ctx.fillStyle = '#0b1120';
        ctx.fillRect(0, 0, cv.width, cv.height);

        let vmax = 1e-5;
        for (let i = 0; i < L; i++) {
            for (let b = 0; b < 4; b++) {
                vmax = Math.max(vmax, Math.abs(mat[i][b] || 0));
            }
        }

        // Top panel: position importance sequence logo for reference base
        ctx.strokeStyle = '#334155';
        ctx.beginPath();
        ctx.moveTo(padL, logoH);
        ctx.lineTo(cv.width - 8, logoH);
        ctx.stroke();

        const imp = DATA.ism.position_importance || mat.map((r) => r.reduce((s, x) => s + Math.abs(x), 0));
        const maxImp = Math.max(1e-5, ...imp);
        for (let i = 0; i < L; i++) {
            const x = padL + i * colW;
            const refB = refSeq[i] || 'N';
            const h = Math.max(6, (imp[i] / maxImp) * (logoH - 14));
            ctx.save();
            ctx.fillStyle = baseColors[refB] || '#94a3b8';
            ctx.font = `700 ${Math.round(colW * 0.85)}px monospace`;
            ctx.textAlign = 'center';
            ctx.textBaseline = 'bottom';
            ctx.translate(x + colW / 2, logoH - 2);
            ctx.scale(1, Math.max(0.35, h / (colW * 0.72)));
            ctx.fillText(refB, 0, 0);
            ctx.restore();
        }

        // Bottom panel: 4 x L heatmap
        ctx.font = '700 12px monospace';
        ctx.textAlign = 'right';
        ctx.textBaseline = 'middle';
        bases.forEach((b, bi) => {
            ctx.fillStyle = baseColors[b];
            ctx.fillText(b, padL - 8, heatY + bi * rowH + rowH / 2);
        });

        for (let i = 0; i < L; i++) {
            const x = padL + i * colW;
            for (let bi = 0; bi < 4; bi++) {
                const v = mat[i][bi] || 0;
                const t = Math.max(-1, Math.min(1, v / vmax));
                if (Math.abs(t) < 0.04) {
                    ctx.fillStyle = '#1e293b';
                } else if (t > 0) {
                    ctx.fillStyle = `rgba(16, 185, 129, ${(0.2 + 0.8 * t).toFixed(2)})`;
                } else {
                    ctx.fillStyle = `rgba(251, 113, 133, ${(0.2 + 0.8 * (-t)).toFixed(2)})`;
                }
                ctx.fillRect(x + 1, heatY + bi * rowH + 1, colW - 2, rowH - 2);
            }
        }

        const startBp = (DATA.ism.ism_interval && DATA.ism.ism_interval.start) || 0;
        cv.onmousemove = (ev) => {
            if (!readout) return;
            const rect = cv.getBoundingClientRect();
            const px = (ev.clientX - rect.left) * (cv.width / rect.width);
            const py = (ev.clientY - rect.top) * (cv.height / rect.height);
            const col = Math.floor((px - padL) / colW);
            const row = Math.floor((py - heatY) / rowH);
            if (col >= 0 && col < L && row >= 0 && row < 4) {
                const pos = startBp + col + 1;
                const refB = refSeq[col] || 'N';
                readout.textContent = `pos ${pos.toLocaleString()} (${refB}→${bases[row]}): score = ${mat[col][row]}`;
            }
        };

        if (tbody) {
            tbody.innerHTML = (DATA.ism.top_mutations || []).slice(0, 30).map((m) => `<tr>
                <td><code>${esc(m.chromosome)}:${Number(m.position).toLocaleString()}</code></td>
                <td><code>${esc(m.reference_bases)} → ${esc(m.alternate_bases)}</code></td>
                <td class="num ${m.score >= 0 ? 'agv-pos' : 'agv-neg'}">${m.score >= 0 ? '+' : ''}${m.score}</td>
            </tr>`).join('');
        }
    }

    // -----------------------------------------------------------------------
    // 6. Enhancer-to-Gene Input Gradients (v2)
    // -----------------------------------------------------------------------
    function renderGradients() {
        const cv = document.getElementById('agv-grad-canvas');
        const tbody = document.getElementById('agv-grad-tbody');
        if (!cv || !DATA.gradients || !DATA.gradients.binned_saliency || !DATA.gradients.binned_saliency.length) return;

        const g = DATA.gradients;
        const sal = g.binned_saliency;
        const iv = g.interval;
        const labels = sal.map((_, idx) => (iv && iv.start != null && iv.end > iv.start)
            ? fmtBp(iv.start + ((idx + 0.5) * (iv.end - iv.start)) / sal.length)
            : `bin ${idx + 1}`);

        if (typeof Chart !== 'undefined') {
            charts.push(new Chart(cv.getContext('2d'), {
                type: 'line',
                data: {
                    labels,
                    datasets: [{
                        label: `Input Gradient Saliency (${g.output_type || 'RNA_SEQ'})`,
                        data: sal,
                        borderColor: '#c084fc',
                        backgroundColor: 'rgba(168, 85, 247, 0.28)',
                        borderWidth: 1.5,
                        pointRadius: 0,
                        fill: true,
                    }],
                },
                options: {
                    responsive: true,
                    maintainAspectRatio: false,
                    animation: false,
                    scales: {
                        x: { ticks: { color: '#94a3b8', maxTicksLimit: 8, font: { size: 10 } }, grid: { color: 'rgba(148,163,184,0.08)' } },
                        y: { ticks: { color: '#94a3b8', maxTicksLimit: 4, font: { size: 10 } }, grid: { color: 'rgba(148,163,184,0.1)' } },
                    },
                },
            }));
        }

        if (tbody) {
            tbody.innerHTML = (g.top_enhancer_peaks || []).map((p, idx) => `<tr>
                <td>#${idx + 1}</td>
                <td><code>${Number(p.position).toLocaleString()}</code></td>
                <td class="num">${p.distance_to_tss_bp >= 0 ? '+' : ''}${Number(p.distance_to_tss_bp).toLocaleString()} bp</td>
                <td class="num">${p.saliency}</td>
            </tr>`).join('');
        }
    }

    // -----------------------------------------------------------------------
    // 7. v2 Single-Cell Gene Expression Table
    // -----------------------------------------------------------------------
    function renderGeneExpr() {
        const tbody = document.getElementById('agv-geneexpr-tbody');
        if (!tbody || !DATA.gene_expr_modalities || !DATA.gene_expr_modalities.length) return;
        const gmod = DATA.track_groups[DATA.gene_expr_modalities[0]] || {};
        tbody.innerHTML = (gmod.genes || []).slice(0, 100).map((g) => `<tr>
            <td><b>${esc(g.gene_name)}</b> <small class="agv-note">${esc(g.gene_id)}</small></td>
            <td>${esc(g.strand || '.')}</td>
            <td class="num">${g.ref_cpm != null ? g.ref_cpm : g.cpm}</td>
            <td class="num">${g.alt_cpm != null ? g.alt_cpm : '—'}</td>
            <td class="num ${g.log2fc > 0 ? 'agv-pos' : (g.log2fc < 0 ? 'agv-neg' : '')}">${g.log2fc != null ? (g.log2fc > 0 ? '+' : '') + g.log2fc : '—'}</td>
        </tr>`).join('');
    }

    // -----------------------------------------------------------------------
    // Event wiring
    // -----------------------------------------------------------------------
    document.addEventListener('click', (ev) => {
        const pill = ev.target.closest('[data-agv-mod]');
        if (pill) {
            trackState.modality = pill.dataset.agvMod;
            renderTrackBrowser();
            return;
        }
        const th = ev.target.closest('#agv-scores-table th[data-sort]');
        if (th) {
            const col = th.dataset.sort;
            if (scoreState.sortCol === col) scoreState.asc = !scoreState.asc;
            else { scoreState.sortCol = col; scoreState.asc = false; }
            renderScoresTable();
            return;
        }
        if (ev.target && ev.target.id === 'agv-copy-tsv') {
            const rows = (DATA.variant_scores && DATA.variant_scores.rows) || [];
            if (!rows.length) return;
            const cols = ['output_type', 'gene_name', 'biosample_name', 'ontology_curie', 'variant_scorer', 'raw_score', 'quantile_score'];
            const tsv = [cols.join('\t')].concat(rows.map((r) => cols.map((c) => r[c] == null ? '' : r[c]).join('\t'))).join('\n');
            navigator.clipboard && navigator.clipboard.writeText(tsv).then(() => {
                ev.target.textContent = 'Copied TSV ✓';
                setTimeout(() => { ev.target.textContent = 'Copy TSV'; }, 1600);
            });
        }
    });

    const strandEl = document.getElementById('agv-strand');
    if (strandEl) strandEl.addEventListener('change', () => { trackState.strand = strandEl.value; renderTrackBrowser(); });
    const searchEl = document.getElementById('agv-track-search');
    if (searchEl) searchEl.addEventListener('input', () => { trackState.query = searchEl.value; renderTrackBrowser(); });
    const diffEl = document.getElementById('agv-diff-mode');
    if (diffEl) diffEl.addEventListener('change', () => { trackState.viewMode = diffEl.checked ? 'diff' : 'overlay'; renderTrackBrowser(); });
    const zoomEl = document.getElementById('agv-zoom-toggle');
    if (zoomEl) zoomEl.addEventListener('change', () => { trackState.zoomed = zoomEl.checked; renderTrackBrowser(); });
    const limitEl = document.getElementById('agv-track-limit');
    if (limitEl) limitEl.addEventListener('change', () => { trackState.limit = Number(limitEl.value || 6); renderTrackBrowser(); });

    const contactTrackEl = document.getElementById('agv-contact-track');
    if (contactTrackEl) contactTrackEl.addEventListener('change', renderContactMap);
    const contactModeEl = document.getElementById('agv-contact-mode');
    if (contactModeEl) contactModeEl.addEventListener('change', renderContactMap);

    const scoreSearchEl = document.getElementById('agv-scores-search');
    if (scoreSearchEl) scoreSearchEl.addEventListener('input', () => { scoreState.query = scoreSearchEl.value; renderScoresTable(); });
    const scoreModEl = document.getElementById('agv-scores-mod');
    if (scoreModEl) scoreModEl.addEventListener('change', () => { scoreState.modality = scoreModEl.value; renderScoresTable(); });

    renderTrackBrowser();
    renderContactMap();
    renderSashimi();
    renderScoresTable();
    renderISM();
    renderGradients();
    renderGeneExpr();
})();
