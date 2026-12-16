/* Interactive AlphaGenome 2 Regulatory Genomics Workbench
 * Renders: Overview, Interactive Genome Browser (Single + Stacked Multi-Modality),
 * Quantitative Scores (Tornado + Raw/Quantile Table), 3D Contact Maps (45° Pyramid + Square),
 * Interactive Sashimi Splicing, ISM Signed Logo + Heatmap, E2G Input Gradients,
 * Single-Cell CPM Expression, and Single-Cell Latent Embeddings (2D PCA).
 */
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
        if (Math.abs(n) >= 1e6) return (n / 1e6).toFixed(4) + ' Mb';
        if (Math.abs(n) >= 1e3) return (n / 1e3).toFixed(2) + ' kb';
        return Math.round(n) + ' bp';
    };

    const fmtSigned = (v, digits = 4) => {
        if (v == null || Number.isNaN(Number(v))) return '—';
        const n = Number(v);
        return (n > 0 ? '+' : '') + n.toFixed(digits);
    };

    const hexToRgba = (hex, alpha) => {
        const clean = String(hex || '#38bdf8').replace('#', '');
        const full = clean.length === 3 ? clean.split('').map((c) => c + c).join('') : clean;
        const num = parseInt(full, 16);
        if (Number.isNaN(num)) return `rgba(56,189,248,${alpha})`;
        const r = (num >> 16) & 255;
        const g = (num >> 8) & 255;
        const b = num & 255;
        return `rgba(${r},${g},${b},${alpha})`;
    };

    const modAccent = (mod) => (DATA.modality_accents && DATA.modality_accents[mod]) || '#38bdf8';

    const impBadgeHtml = (mode) => {
        const m = String(mode || '').toLowerCase();
        if (m === 'observed') return '<span class="agv-tag-imp is-obs" title="Experimentally observed">OBS</span>';
        if (m === 'imputed_supported') return '<span class="agv-tag-imp is-sup" title="Imputed (supported)">SUP</span>';
        if (m === 'imputed_exploratory') return '<span class="agv-tag-imp is-exp" title="Imputed (exploratory)">EXP</span>';
        return '';
    };

    const saveCanvasPng = (canvas, filename) => {
        if (!canvas || typeof canvas.toDataURL !== 'function') return;
        const a = document.createElement('a');
        a.href = canvas.toDataURL('image/png');
        a.download = filename || 'alphagenome_plot.png';
        document.body.appendChild(a);
        a.click();
        a.remove();
    };

    const copyText = (text, btn, fallbackLabel) => {
        if (!navigator.clipboard) return;
        navigator.clipboard.writeText(text).then(() => {
            if (btn) {
                const orig = fallbackLabel || btn.textContent;
                btn.textContent = 'Copied ✓';
                setTimeout(() => { btn.textContent = orig; }, 1500);
            }
        }).catch(() => {});
    };

    const downloadBlob = (content, filename, mime) => {
        const blob = new Blob([content], { type: mime || 'text/plain;charset=utf-8' });
        const url = URL.createObjectURL(blob);
        const a = document.createElement('a');
        a.href = url;
        a.download = filename;
        document.body.appendChild(a);
        a.click();
        a.remove();
        setTimeout(() => URL.revokeObjectURL(url), 1000);
    };

    // Per-panel Chart.js instances so re-rendering one panel never destroys another
    const trackCharts = [];
    let overviewChart = null;
    let tornadoChart = null;
    let insulChart = null;
    let gradChart = null;
    let scChart = null;
    let embChart = null;

    const destroyList = (arr) => {
        while (arr.length) {
            try { arr.pop().destroy(); } catch (e) {}
        }
    };
    const destroySingle = (ch) => {
        if (ch) { try { ch.destroy(); } catch (e) {} }
        return null;
    };

    // -----------------------------------------------------------------------
    // 0. Cross-Modality Overview Bar Chart
    // -----------------------------------------------------------------------
    function renderOverviewChart() {
        const cv = document.getElementById('agv-overview-chart');
        const cap = document.getElementById('agv-overview-chart-caption');
        if (!cv || typeof Chart === 'undefined') return;
        const cards = DATA.modality_cards || [];
        if (cards.length < 2) return;

        const hasDiffs = cards.some((c) => c.max_abs_diff != null && c.max_abs_diff > 0);
        const hasTopScores = !hasDiffs && cards.some((c) => c.top_score != null);
        const labels = [];
        const vals = [];
        const colors = [];
        cards.forEach((c) => {
            let v = 0;
            if (hasDiffs) v = Number(c.max_abs_diff || 0);
            else if (hasTopScores) v = Math.abs(Number(c.top_score || 0));
            else v = Number(c.max_signal || c.count || 0);
            labels.push(c.name);
            vals.push(v);
            colors.push(hexToRgba(c.accent || modAccent(c.name), 0.78));
        });
        if (cap) {
            cap.textContent = hasDiffs
                ? 'Cross-Modality Peak Perturbation (max |Alt − Ref|)'
                : (hasTopScores ? 'Cross-Modality Peak |Effect Score|' : 'Cross-Modality Peak Predicted Signal');
        }
        overviewChart = destroySingle(overviewChart);
        overviewChart = new Chart(cv.getContext('2d'), {
            type: 'bar',
            data: {
                labels,
                datasets: [{
                    data: vals,
                    backgroundColor: colors,
                    borderColor: cards.map((c) => c.accent || modAccent(c.name)),
                    borderWidth: 1,
                }],
            },
            options: {
                indexAxis: 'y',
                responsive: true,
                maintainAspectRatio: false,
                animation: false,
                plugins: { legend: { display: false } },
                scales: {
                    x: { ticks: { color: '#94a3b8', font: { size: 10 }, maxTicksLimit: 5 }, grid: { color: 'rgba(148,163,184,0.1)' } },
                    y: { ticks: { color: '#cbd5e1', font: { size: 10, family: 'monospace' } }, grid: { display: false } },
                },
            },
        });
    }

    // -----------------------------------------------------------------------
    // 1. Interactive Genome Browser (Single Modality + Stacked Multi-Modality)
    // -----------------------------------------------------------------------
    const trackState = {
        layout: 'single', // 'single' | 'stacked'
        modality: (DATA.track_modalities || [])[0] || '',
        strand: 'all',
        imputation: 'all',
        condition: 'all',
        query: '',
        viewMode: 'overlay', // 'overlay' | 'diff'
        zoomed: true,
        sharedY: false,
        rangeStart: 0,
        rangeEnd: 100,
        limit: 6,
    };
    let syncedCrosshairIdx = -1;

    function populateTrackConditionFilter() {
        const sel = document.getElementById('agv-cond-filter');
        if (!sel) return;
        const conds = new Set();
        (DATA.track_modalities || []).forEach((m) => {
            ((DATA.track_groups[m] || {}).tracks || []).forEach((t) => {
                const c = t.biosample_curie || t.ontology_curie;
                if (c) conds.add(String(c));
            });
        });
        if (conds.size > 1) {
            sel.style.display = '';
            sel.innerHTML = '<option value="all">All conditions (' + conds.size + ')</option>' +
                Array.from(conds).sort().map((c) => `<option value="${esc(c)}">${esc(c)}</option>`).join('');
        }
    }

    function filterTracks(tracks) {
        const q = trackState.query.trim().toLowerCase();
        return (tracks || []).filter((tr) => {
            if (trackState.strand !== 'all' && (tr.strand || '.') !== trackState.strand) return false;
            if (trackState.imputation !== 'all' && String(tr.imputation_mode || '').toLowerCase() !== trackState.imputation) return false;
            if (trackState.condition !== 'all') {
                const c = String(tr.biosample_curie || tr.ontology_curie || '');
                if (c !== trackState.condition) return false;
            }
            if (q) {
                const hay = [
                    tr.name, tr.biosample_name, tr.biosample_curie, tr.ontology_curie,
                    tr.gtex_tissue, tr.transcription_factor, tr.histone_mark,
                    tr.splice_site_type, tr['Assay title'], tr.imputation_mode,
                ].filter(Boolean).join(' ').toLowerCase();
                if (!hay.includes(q)) return false;
            }
            return true;
        });
    }

    function sliceSeries(arr, startPct, endPct) {
        if (!Array.isArray(arr) || !arr.length) return { data: [], i0: 0, i1: 0 };
        const n = arr.length;
        const i0 = Math.max(0, Math.min(n - 2, Math.floor((startPct / 100) * n)));
        const i1 = Math.max(i0 + 2, Math.min(n, Math.ceil((endPct / 100) * n)));
        return { data: arr.slice(i0, i1), i0, i1 };
    }

    function renderTrackBrowser() {
        const container = document.getElementById('agv-tracks-list');
        const pillsEl = document.getElementById('agv-mod-pills');
        const stackReadout = document.getElementById('agv-stack-readout');
        if (!container || !pillsEl) return;

        const mods = DATA.track_modalities || [];
        if (!mods.length) return;
        if (!trackState.modality || !DATA.track_groups[trackState.modality]) {
            trackState.modality = mods[0];
        }

        // Modality pills
        pillsEl.style.display = trackState.layout === 'stacked' ? 'none' : '';
        pillsEl.innerHTML = mods.map((m) => {
            const g = DATA.track_groups[m] || {};
            const cnt = (g.tracks || []).length;
            const acc = modAccent(m);
            return `<button type="button" class="agv-pill${trackState.modality === m ? ' active' : ''}" style="--agv-accent:${acc};" data-agv-mod="${esc(m)}"><span class="agv-pill-dot"></span>${esc(m)} (${cnt})</button>`;
        }).join('');

        // Build list of { mod, modObj, tr } entries to plot
        const entries = [];
        let totalMatched = 0;
        let hasZoom = false;
        let hasVariant = false;

        if (trackState.layout === 'stacked') {
            const perMod = Math.max(1, Math.min(2, Math.floor(trackState.limit / Math.max(1, mods.length)) || 1));
            mods.forEach((m) => {
                const modObj = DATA.track_groups[m] || {};
                const filt = filterTracks(modObj.tracks || []);
                totalMatched += filt.length;
                if (filt.some((t) => t.zoom_ref_profile && t.zoom_ref_profile.length)) hasZoom = true;
                if (filt.some((t) => t.alt_binned_profile || t.zoom_alt_profile)) hasVariant = true;
                filt.slice(0, perMod).forEach((tr) => entries.push({ mod: m, modObj, tr }));
            });
        } else {
            const modObj = DATA.track_groups[trackState.modality] || {};
            const allTracks = modObj.tracks || [];
            if (allTracks.some((t) => t.zoom_ref_profile && t.zoom_ref_profile.length)) hasZoom = true;
            if (allTracks.some((t) => t.alt_binned_profile || t.zoom_alt_profile)) hasVariant = true;
            const filt = filterTracks(allTracks);
            totalMatched = filt.length;
            filt.slice(0, trackState.limit).forEach((tr) => entries.push({ mod: trackState.modality, modObj, tr }));
        }

        const zoomWrap = document.getElementById('agv-zoom-wrap');
        const diffWrap = document.getElementById('agv-diff-wrap');
        if (zoomWrap) zoomWrap.style.display = hasZoom ? '' : 'none';
        if (diffWrap) diffWrap.style.display = hasVariant ? '' : 'none';
        if (stackReadout) stackReadout.style.display = trackState.layout === 'stacked' ? '' : 'none';

        // Update range label
        const rangeLbl = document.getElementById('agv-range-label');
        if (rangeLbl) {
            const baseIv = (DATA.track_groups[trackState.modality] || {}).interval || DATA.interval;
            if (baseIv && baseIv.start != null && baseIv.end > baseIv.start) {
                const span = baseIv.end - baseIv.start;
                const sBp = baseIv.start + (trackState.rangeStart / 100) * span;
                const eBp = baseIv.start + (trackState.rangeEnd / 100) * span;
                rangeLbl.textContent = `${fmtBp(sBp)} – ${fmtBp(eBp)} (${trackState.rangeStart}%–${trackState.rangeEnd}%)`;
            } else {
                rangeLbl.textContent = `${trackState.rangeStart}% – ${trackState.rangeEnd}%`;
            }
        }

        destroyList(trackCharts);
        const infoEl = document.getElementById('agv-track-count');
        if (!entries.length) {
            if (infoEl) infoEl.textContent = '0 matching tracks';
            container.innerHTML = '<div class="agv-note">No tracks match the current provenance / condition / strand / text filters.</div>';
            return;
        }
        if (infoEl) {
            const activeObj = DATA.track_groups[trackState.modality] || {};
            infoEl.textContent = trackState.layout === 'stacked'
                ? `Stacked ${entries.length} tracks across ${mods.length} modalities`
                : `Showing ${entries.length} of ${totalMatched} tracks` + (activeObj.resolution ? ` · ${activeObj.resolution} bp native` : '');
        }

        // Compute optional shared Y bounds in single-modality mode
        let sharedYMin = null;
        let sharedYMax = null;
        if (trackState.sharedY && trackState.layout === 'single') {
            let mn = Infinity, mx = -Infinity;
            entries.forEach(({ tr }) => {
                const useZoom = hasZoom && trackState.zoomed && tr.zoom_ref_profile && tr.zoom_ref_profile.length;
                const arrs = trackState.viewMode === 'diff'
                    ? [useZoom ? tr.zoom_diff_profile : tr.diff_binned_profile]
                    : [useZoom ? tr.zoom_ref_profile : tr.binned_profile, useZoom ? tr.zoom_alt_profile : tr.alt_binned_profile];
                arrs.forEach((a) => {
                    if (!Array.isArray(a)) return;
                    const sl = sliceSeries(a, trackState.rangeStart, trackState.rangeEnd).data;
                    sl.forEach((v) => { if (v < mn) mn = v; if (v > mx) mx = v; });
                });
            });
            if (Number.isFinite(mn) && Number.isFinite(mx) && mx > mn) {
                sharedYMin = mn;
                sharedYMax = mx;
            }
        }

        const isCompact = trackState.layout === 'stacked';
        container.innerHTML = entries.map(({ mod, tr }, i) => {
            const title = tr.biosample_name || tr.name || `${mod} #${tr.track_index}`;
            const curie = tr.biosample_curie || tr.ontology_curie;
            const acc = modAccent(mod);
            const tags = [
                curie,
                tr.strand ? `strand ${tr.strand}` : null,
                tr.splice_site_type || tr.transcription_factor || tr.histone_mark || tr['Assay title'],
                tr.max_abs_diff != null ? `max |Δ|=${tr.max_abs_diff}` : `max=${tr.max}`,
                tr.p95 != null ? `p95=${tr.p95}` : null,
                tr.peak_genomic_position != null ? `peak ${fmtBp(tr.peak_genomic_position)}` : null,
            ].filter(Boolean);
            const modChip = isCompact ? `<span class="agv-badge" style="border-color:${acc};color:${acc};">${esc(mod)}</span>` : '';
            return `<div class="agv-track-card${isCompact ? ' is-compact' : ''}" style="--agv-accent:${acc};">
                <div class="agv-track-meta">
                    <span class="agv-track-name">${modChip}${impBadgeHtml(tr.imputation_mode)}<span>${esc(title)}</span></span>
                    <span class="agv-track-tags">${tags.map((t) => `<span>${esc(t)}</span>`).join(' · ')}<button type="button" class="agv-mini-btn" data-agv-save-track="${i}" title="Download track PNG">PNG</button></span>
                </div>
                <div class="agv-chart-box"><canvas id="agv-track-cv-${i}"></canvas></div>
            </div>`;
        }).join('');

        if (typeof Chart === 'undefined') return;

        const varPos = DATA.variant ? Number(DATA.variant.position) : null;
        const chartMeta = [];

        entries.forEach(({ mod, modObj, tr }, i) => {
            const canvas = document.getElementById(`agv-track-cv-${i}`);
            if (!canvas) return;
            const acc = modAccent(mod);
            const useZoom = hasZoom && trackState.zoomed && tr.zoom_ref_profile && tr.zoom_ref_profile.length;
            const fullRef = useZoom ? tr.zoom_ref_profile : (tr.binned_profile || []);
            const fullAlt = useZoom ? tr.zoom_alt_profile : tr.alt_binned_profile;
            const fullDiff = useZoom ? tr.zoom_diff_profile : tr.diff_binned_profile;
            const baseIv = (useZoom && modObj.zoom_interval) ? modObj.zoom_interval : (modObj.interval || DATA.interval);

            const slRef = sliceSeries(fullRef, trackState.rangeStart, trackState.rangeEnd);
            const refProf = slRef.data;
            const altProf = fullAlt ? fullAlt.slice(slRef.i0, slRef.i1) : null;
            const diffProf = fullDiff ? fullDiff.slice(slRef.i0, slRef.i1) : null;
            const totalN = Math.max(1, fullRef.length);
            const n = refProf.length;

            let sliceIv = baseIv;
            if (baseIv && baseIv.start != null && baseIv.end > baseIv.start) {
                const span = baseIv.end - baseIv.start;
                sliceIv = {
                    chromosome: baseIv.chromosome,
                    start: baseIv.start + (slRef.i0 / totalN) * span,
                    end: baseIv.start + (slRef.i1 / totalN) * span,
                };
            }

            const labels = [];
            let varBinIdx = -1;
            for (let b = 0; b < n; b++) {
                if (sliceIv && sliceIv.start != null && sliceIv.end > sliceIv.start && n > 1) {
                    const pos = sliceIv.start + ((b + 0.5) * (sliceIv.end - sliceIv.start)) / n;
                    labels.push(fmtBp(pos));
                } else {
                    labels.push(`bin ${slRef.i0 + b + 1}`);
                }
            }
            if (varPos != null && sliceIv && sliceIv.start != null && sliceIv.end > sliceIv.start && varPos >= sliceIv.start && varPos <= sliceIv.end) {
                varBinIdx = Math.round(((varPos - sliceIv.start) / (sliceIv.end - sliceIv.start)) * (n - 1));
            }

            const datasets = [];
            if (trackState.viewMode === 'diff' && diffProf && diffProf.length === n) {
                datasets.push({
                    label: 'Δ (Alt − Ref)',
                    data: diffProf,
                    borderColor: '#f59e0b',
                    backgroundColor: 'rgba(245, 158, 11, 0.24)',
                    borderWidth: 1.5,
                    pointRadius: 0,
                    fill: true,
                    tension: 0.14,
                });
            } else {
                datasets.push({
                    label: altProf ? 'Reference' : mod,
                    data: refProf,
                    borderColor: acc,
                    backgroundColor: hexToRgba(acc, altProf ? 0.12 : 0.24),
                    borderWidth: 1.6,
                    pointRadius: 0,
                    fill: !altProf,
                    tension: 0.14,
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
                        tension: 0.14,
                    });
                }
            }

            const overlayPlugin = {
                id: 'agvTrackOverlay',
                afterDatasetsDraw(chart) {
                    const ctx = chart.ctx;
                    const xScale = chart.scales.x;
                    const yScale = chart.scales.y;
                    ctx.save();
                    // Variant marker line
                    if (varBinIdx >= 0) {
                        const x = xScale.getPixelForValue(varBinIdx);
                        ctx.strokeStyle = 'rgba(245, 158, 11, 0.9)';
                        ctx.lineWidth = 1.4;
                        ctx.setLineDash([4, 3]);
                        ctx.beginPath();
                        ctx.moveTo(x, yScale.top);
                        ctx.lineTo(x, yScale.bottom);
                        ctx.stroke();
                    }
                    // Methylation 0.5 dashed midline
                    if (mod === 'METHYLATION' && trackState.viewMode !== 'diff') {
                        const y5 = yScale.getPixelForValue(0.5);
                        if (y5 >= yScale.top && y5 <= yScale.bottom) {
                            ctx.strokeStyle = 'rgba(245, 158, 11, 0.4)';
                            ctx.lineWidth = 1;
                            ctx.setLineDash([3, 3]);
                            ctx.beginPath();
                            ctx.moveTo(xScale.left, y5);
                            ctx.lineTo(xScale.right, y5);
                            ctx.stroke();
                        }
                    }
                    // Synchronized stacked crosshair
                    if (isCompact && syncedCrosshairIdx >= 0 && syncedCrosshairIdx < n) {
                        const cx = xScale.getPixelForValue(syncedCrosshairIdx);
                        ctx.strokeStyle = 'rgba(226, 232, 240, 0.55)';
                        ctx.lineWidth = 1;
                        ctx.setLineDash([]);
                        ctx.beginPath();
                        ctx.moveTo(cx, yScale.top);
                        ctx.lineTo(cx, yScale.bottom);
                        ctx.stroke();
                    }
                    ctx.restore();
                },
            };

            const yScaleOpts = {
                ticks: { color: '#94a3b8', maxTicksLimit: isCompact ? 3 : 4, font: { size: 10 } },
                grid: { color: 'rgba(148,163,184,0.1)' },
            };
            if (mod === 'METHYLATION' && trackState.viewMode !== 'diff') {
                yScaleOpts.min = 0;
                yScaleOpts.max = 1;
            } else if (sharedYMin != null && sharedYMax != null) {
                yScaleOpts.min = sharedYMin;
                yScaleOpts.max = sharedYMax;
            }

            const ch = new Chart(canvas.getContext('2d'), {
                type: 'line',
                data: { labels, datasets },
                plugins: [overlayPlugin],
                options: {
                    responsive: true,
                    maintainAspectRatio: false,
                    animation: false,
                    interaction: { mode: 'index', intersect: false },
                    onHover: isCompact ? (_ev, activeEls) => {
                        if (activeEls && activeEls.length) {
                            const idx = activeEls[0].index;
                            if (idx !== syncedCrosshairIdx) {
                                syncedCrosshairIdx = idx;
                                trackCharts.forEach((c) => c.draw());
                                if (stackReadout) {
                                    const posLbl = labels[idx] || `bin ${idx + 1}`;
                                    const parts = chartMeta.map((cm) => {
                                        const v = cm.values[Math.min(idx, cm.values.length - 1)];
                                        return `${cm.mod}=${v != null ? Number(v).toFixed(3) : '—'}`;
                                    });
                                    stackReadout.textContent = `${posLbl}  |  ${parts.join('  ·  ')}`;
                                }
                            }
                        }
                    } : undefined,
                    plugins: {
                        legend: { display: datasets.length > 1 && !isCompact, labels: { color: '#cbd5e1', boxWidth: 12, font: { size: 11 } } },
                    },
                    scales: {
                        x: {
                            ticks: {
                                display: !isCompact || i === entries.length - 1,
                                color: '#94a3b8',
                                maxTicksLimit: 7,
                                font: { size: 10 },
                            },
                            grid: { color: 'rgba(148,163,184,0.08)' },
                        },
                        y: yScaleOpts,
                    },
                },
            });
            trackCharts.push(ch);
            chartMeta.push({ mod, values: datasets[0].data });
        });
    }

    // -----------------------------------------------------------------------
    // 2. Quantitative Variant & Interval Scores (Tornado + Smart Table)
    // -----------------------------------------------------------------------
    const hasQuantiles = Boolean(DATA.has_quantiles || (DATA.variant_scores && DATA.variant_scores.has_quantiles));
    const scoreState = {
        query: '',
        modality: 'ALL',
        scorer: 'ALL',
        imputation: 'ALL',
        variant: 'ALL',
        codingOnly: false,
        sortCol: hasQuantiles ? 'quantile_score' : 'raw_score',
        asc: false,
        lastFiltered: [],
    };

    function populateScoreFilters(rows) {
        const modSel = document.getElementById('agv-scores-mod');
        const scSel = document.getElementById('agv-scores-scorer');
        const varSel = document.getElementById('agv-scores-variant');
        if (modSel && modSel.options.length <= 1) {
            const mods = Array.from(new Set(rows.map((r) => r.output_type || r.variant_scorer || 'OTHER'))).sort();
            modSel.innerHTML = '<option value="ALL">All modalities</option>' + mods.map((m) => `<option value="${esc(m)}">${esc(m)}</option>`).join('');
        }
        if (scSel && scSel.options.length <= 1) {
            const scs = Array.from(new Set(rows.map((r) => r.variant_scorer).filter(Boolean))).sort();
            scSel.innerHTML = '<option value="ALL">All scorers</option>' + scs.map((s) => `<option value="${esc(s)}">${esc(s)}</option>`).join('');
        }
        if (varSel) {
            const vars = Array.from(new Set(rows.map((r) => r.variant_id || r.variant).filter(Boolean)));
            if (vars.length > 1) {
                varSel.style.display = '';
                if (varSel.options.length <= 1) {
                    varSel.innerHTML = '<option value="ALL">All variants (' + vars.length + ')</option>' + vars.map((v) => `<option value="${esc(v)}">${esc(v)}</option>`).join('');
                }
            }
        }
    }

    function renderScoresTornado(filtered) {
        const cv = document.getElementById('agv-scores-tornado');
        if (!cv || typeof Chart === 'undefined') return;
        const metricKey = hasQuantiles ? 'quantile_score' : 'raw_score';
        const valid = filtered.filter((r) => r[metricKey] != null && !Number.isNaN(Number(r[metricKey])));
        const top = valid
            .slice()
            .sort((a, b) => Math.abs(Number(b[metricKey])) - Math.abs(Number(a[metricKey])))
            .slice(0, 14);
        tornadoChart = destroySingle(tornadoChart);
        if (!top.length) return;

        const labels = top.map((r) => {
            const tgt = r.target_label || r.gene_name || r.biosample_name || r.track_name || 'track';
            const mod = r.output_type || '';
            const lbl = `${tgt} · ${mod}`;
            return lbl.length > 34 ? lbl.slice(0, 33) + '…' : lbl;
        });
        const vals = top.map((r) => Number(r[metricKey]));
        tornadoChart = new Chart(cv.getContext('2d'), {
            type: 'bar',
            data: {
                labels,
                datasets: [{
                    label: hasQuantiles ? 'Quantile score' : 'Raw effect score (v2)',
                    data: vals,
                    backgroundColor: vals.map((v) => v >= 0 ? 'rgba(16, 185, 129, 0.72)' : 'rgba(251, 113, 133, 0.72)'),
                    borderColor: vals.map((v) => v >= 0 ? '#10b981' : '#fb7185'),
                    borderWidth: 1,
                }],
            },
            options: {
                indexAxis: 'y',
                responsive: true,
                maintainAspectRatio: false,
                animation: false,
                plugins: { legend: { display: false } },
                scales: {
                    x: { ticks: { color: '#94a3b8', font: { size: 10 }, maxTicksLimit: 7 }, grid: { color: 'rgba(148,163,184,0.12)' } },
                    y: { ticks: { color: '#e2e8f0', font: { size: 10.5, family: 'monospace' } }, grid: { display: false } },
                },
            },
        });
    }

    function renderScoresTable() {
        const thead = document.getElementById('agv-scores-thead');
        const tbody = document.getElementById('agv-scores-tbody');
        if (!tbody) return;
        const rows = (DATA.variant_scores && DATA.variant_scores.rows) || [];
        if (!rows.length) return;

        populateScoreFilters(rows);
        const multiVariant = new Set(rows.map((r) => r.variant_id || r.variant).filter(Boolean)).size > 1;
        const hasImp = rows.some((r) => r.imputation_mode);

        // Build dynamic header with sort indicators
        if (thead) {
            const cols = [];
            if (multiVariant) cols.push({ key: 'variant_id', label: 'Variant' });
            cols.push({ key: 'output_type', label: 'Modality' });
            cols.push({ key: 'target_label', label: 'Gene / Target' });
            cols.push({ key: 'biosample_name', label: 'Biosample / Track' });
            cols.push({ key: 'biosample_curie', label: 'Condition' });
            if (hasImp) cols.push({ key: 'imputation_mode', label: 'Prov.' });
            cols.push({ key: 'variant_scorer', label: 'Scorer' });
            cols.push({ key: 'raw_score', label: hasQuantiles ? 'Raw score' : 'Effect score (v2)', num: true });
            if (hasQuantiles) cols.push({ key: 'quantile_score', label: 'Quantile score', num: true });

            thead.innerHTML = '<tr>' + cols.map((c) => {
                const sorted = scoreState.sortCol === c.key;
                const arrow = sorted ? (scoreState.asc ? ' ▲' : ' ▼') : '';
                return `<th class="${c.num ? 'num ' : ''}${sorted ? 'is-sorted' : ''}" data-sort="${esc(c.key)}">${esc(c.label)}${arrow}</th>`;
            }).join('') + '</tr>';
        }

        const q = scoreState.query.trim().toLowerCase();
        const filtered = rows.filter((r) => {
            const m = r.output_type || r.variant_scorer || 'OTHER';
            if (scoreState.modality !== 'ALL' && m !== scoreState.modality) return false;
            if (scoreState.scorer !== 'ALL' && (r.variant_scorer || '') !== scoreState.scorer) return false;
            if (scoreState.imputation !== 'ALL' && String(r.imputation_mode || '').toLowerCase() !== scoreState.imputation) return false;
            if (scoreState.variant !== 'ALL' && (r.variant_id || r.variant || '') !== scoreState.variant) return false;
            if (scoreState.codingOnly && String(r.gene_type || '').toLowerCase() !== 'protein_coding') return false;
            if (q) {
                const hay = [
                    r.variant_id, r.variant, r.target_label, r.gene_name, r.gene_id, r.gene_type,
                    r.track_name, r.biosample_name, r.biosample_curie, r.ontology_curie,
                    r.output_type, r.variant_scorer, r.imputation_mode,
                ].filter(Boolean).join(' ').toLowerCase();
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

        scoreState.lastFiltered = filtered;
        renderScoresTornado(filtered);

        const countEl = document.getElementById('agv-scores-count');
        if (countEl) countEl.textContent = `${filtered.length} of ${DATA.variant_scores.total_scores || rows.length} scores`;

        const maxAbsRaw = Math.max(1e-6, ...filtered.slice(0, 300).map((r) => Math.abs(Number(r.raw_score || 0))));

        const makeBarCell = (val, normDenom) => {
            if (val == null || Number.isNaN(Number(val))) return '—';
            const n = Number(val);
            const pct = Math.min(50, (Math.abs(n) / normDenom) * 50);
            const cls = n >= 0 ? 'pos' : 'neg';
            return `<span class="agv-qbar-wrap"><span class="agv-qbar"><span class="agv-qbar-mid"></span><span class="agv-qbar-fill ${cls}" style="width:${pct.toFixed(1)}%"></span></span><span class="${cls === 'pos' ? 'agv-pos' : 'agv-neg'}">${n >= 0 ? '+' : ''}${n.toFixed(4)}</span></span>`;
        };

        tbody.innerHTML = filtered.slice(0, 300).map((r) => {
            const qv = r.quantile_score != null ? Number(r.quantile_score) : null;
            const rv = r.raw_score != null ? Number(r.raw_score) : null;
            const target = r.target_label || r.gene_name || (r.cpg_position != null ? `CpG:${r.cpg_position}` : (r.gene_id || '—'));
            const bioChip = r.gene_type ? `<span class="agv-biotype">${esc(r.gene_type)}</span>` : '';
            const curie = r.biosample_curie || r.ontology_curie || '—';
            const acc = modAccent(r.output_type);
            return `<tr>
                ${multiVariant ? `<td><code>${esc(r.variant_id || r.variant || '—')}</code></td>` : ''}
                <td><code style="color:${acc};">${esc(r.output_type || '—')}</code></td>
                <td><b>${esc(target)}</b>${bioChip}</td>
                <td>${esc(r.biosample_name || r.track_name || '—')}</td>
                <td><code>${esc(curie)}</code></td>
                ${hasImp ? `<td>${impBadgeHtml(r.imputation_mode) || '—'}</td>` : ''}
                <td>${esc(r.variant_scorer || '—')}</td>
                <td class="num">${hasQuantiles ? (rv != null ? rv.toFixed(4) : '—') : makeBarCell(rv, maxAbsRaw)}</td>
                ${hasQuantiles ? `<td class="num">${makeBarCell(qv, 1.0)}</td>` : ''}
            </tr>`;
        }).join('');
    }

    // -----------------------------------------------------------------------
    // 3. 3D Chromatin Contact Maps (45° TAD Pyramid + Square + Colormaps)
    // -----------------------------------------------------------------------
    function sampleColormap(name, t) {
        const x = Math.max(0, Math.min(1, t));
        if (name === 'viridis') {
            const r = Math.round(68 + 185 * Math.pow(x, 1.4));
            const g = Math.round(1 + 230 * Math.pow(x, 0.85));
            const b = Math.round(84 + 90 * Math.sin(Math.PI * x) - 50 * x);
            return [r, Math.max(0, Math.min(255, g)), Math.max(0, Math.min(255, b))];
        }
        if (name === 'icefire') {
            const r = Math.round(16 + 235 * Math.pow(x, 1.1));
            const g = Math.round(38 + 180 * Math.sin(Math.PI * x * 0.85));
            const b = Math.round(92 + 150 * Math.pow(1 - x, 1.2));
            return [r, Math.max(0, Math.min(255, g)), Math.max(0, Math.min(255, b))];
        }
        // inferno (default)
        const r = Math.round(12 + 243 * Math.pow(x, 0.7));
        const g = Math.round(14 + 218 * Math.pow(x, 1.55));
        const b = Math.round(36 + 115 * Math.sin(Math.PI * Math.pow(x, 0.8)) + 80 * Math.pow(x, 3));
        return [Math.min(255, r), Math.min(255, g), Math.min(255, b)];
    }

    function sampleDiverging(t) {
        const x = Math.max(-1, Math.min(1, t));
        if (Math.abs(x) < 0.04) return [30, 41, 59];
        if (x > 0) return [Math.round(30 + 214 * x), Math.round(41 + 22 * x), Math.round(59 + 35 * x)];
        const a = -x;
        return [Math.round(30 + 26 * a), Math.round(41 + 148 * a), Math.round(59 + 189 * a)];
    }

    function renderContactMap() {
        const cv = document.getElementById('agv-contact-canvas');
        const sel = document.getElementById('agv-contact-track');
        const modeSel = document.getElementById('agv-contact-mode');
        const geomSel = document.getElementById('agv-contact-geom');
        const cmapSel = document.getElementById('agv-contact-cmap');
        const clipEl = document.getElementById('agv-contact-clip');
        const clipValEl = document.getElementById('agv-contact-clip-val');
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
        if (modeSel) modeSel.style.display = hasDiff ? '' : 'none';
        const mMode = (modeSel && hasDiff) ? modeSel.value : 'ref';
        const geom = geomSel ? geomSel.value : 'pyramid';
        const cmap = cmapSel ? cmapSel.value : 'inferno';
        const clipPct = clipEl ? Number(clipEl.value || 98) : 98;
        if (clipValEl) clipValEl.textContent = clipPct + '%';

        const mat = mMode === 'diff' ? tr.diff_matrix : (mMode === 'alt' ? tr.alt_matrix : tr.matrix);
        if (!mat || !mat.length) return;

        const N = mat.length;
        const flat = [];
        for (let r = 0; r < N; r++) {
            for (let c = r; c < N; c++) flat.push(mMode === 'diff' ? Math.abs(mat[r][c]) : mat[r][c]);
        }
        flat.sort((a, b) => a - b);
        const qIdx = Math.min(flat.length - 1, Math.floor((clipPct / 100) * (flat.length - 1)));
        const minV = mMode === 'diff' ? -Math.max(1e-6, flat[qIdx]) : flat[0];
        const maxV = Math.max(minV + 1e-6, flat[qIdx]);

        const iv = modObj.interval || DATA.interval;
        const varPos = DATA.variant ? Number(DATA.variant.position) : null;
        let varBin = -1;
        if (varPos != null && iv && iv.start != null && iv.end > iv.start && varPos >= iv.start && varPos <= iv.end) {
            varBin = ((varPos - iv.start) / (iv.end - iv.start)) * N;
        }

        const ctx = cv.getContext('2d');
        if (geom === 'pyramid') {
            const W = 520, H = 268, padX = 10, padB = 18;
            cv.width = W;
            cv.height = H;
            ctx.fillStyle = '#0b1120';
            ctx.fillRect(0, 0, W, H);
            const plotW = W - 2 * padX;
            const plotH = H - padB - 8;
            const stepX = plotW / N;
            const stepY = plotH / (N * 0.52);

            for (let r = 0; r < N; r++) {
                for (let c = r; c < N; c++) {
                    const v = mat[r][c];
                    const [rr, gg, bb] = mMode === 'diff'
                        ? sampleDiverging(v / Math.max(1e-6, maxV))
                        : sampleColormap(cmap, (v - minV) / (maxV - minV));
                    const cx = padX + ((r + c + 1) * 0.5) * stepX;
                    const cy = H - padB - ((c - r) * 0.5) * stepY;
                    const dx = stepX * 0.54;
                    const dy = stepY * 0.54;
                    ctx.fillStyle = `rgb(${rr},${gg},${bb})`;
                    ctx.beginPath();
                    ctx.moveTo(cx, cy - dy);
                    ctx.lineTo(cx + dx, cy);
                    ctx.lineTo(cx, cy + dy);
                    ctx.lineTo(cx - dx, cy);
                    ctx.closePath();
                    ctx.fill();
                }
            }
            if (varBin >= 0) {
                const vx = padX + varBin * stepX;
                ctx.save();
                ctx.strokeStyle = 'rgba(245, 158, 11, 0.9)';
                ctx.lineWidth = 1.4;
                ctx.setLineDash([4, 3]);
                ctx.beginPath();
                ctx.moveTo(vx, H - padB);
                ctx.lineTo(vx, 8);
                ctx.stroke();
                ctx.restore();
            }
            if (iv && iv.start != null) {
                ctx.fillStyle = '#94a3b8';
                ctx.font = '10px monospace';
                ctx.textAlign = 'left';
                ctx.fillText(fmtBp(iv.start), padX, H - 4);
                ctx.textAlign = 'right';
                ctx.fillText(fmtBp(iv.end), W - padX, H - 4);
            }
            cv.onmousemove = (ev) => {
                if (!readout) return;
                const rect = cv.getBoundingClientRect();
                const mx = (ev.clientX - rect.left) * (W / rect.width);
                const my = (ev.clientY - rect.top) * (H / rect.height);
                const u = (mx - padX) / stepX; // (r + c + 1)/2
                const d = (H - padB - my) / (stepY * 0.5); // c - r
                const r = Math.max(0, Math.min(N - 1, Math.floor(u - d * 0.5)));
                const c = Math.max(r, Math.min(N - 1, Math.floor(u + d * 0.5)));
                const val = mat[r][c];
                let txt = `bin (${r + 1}, ${c + 1}) · value = ${val}`;
                if (iv && iv.start != null && iv.end > iv.start) {
                    const p1 = iv.start + ((r + 0.5) * (iv.end - iv.start)) / N;
                    const p2 = iv.start + ((c + 0.5) * (iv.end - iv.start)) / N;
                    txt = `${fmtBp(p1)} × ${fmtBp(p2)} (dist ${fmtBp(Math.abs(p2 - p1))}) · contact = ${val}`;
                }
                readout.textContent = txt;
            };
        } else {
            const pxSize = 336;
            cv.width = pxSize;
            cv.height = pxSize;
            const cell = pxSize / N;
            for (let r = 0; r < N; r++) {
                for (let c = 0; c < N; c++) {
                    const v = mat[r][c];
                    const [rr, gg, bb] = mMode === 'diff'
                        ? sampleDiverging(v / Math.max(1e-6, maxV))
                        : sampleColormap(cmap, (v - minV) / (maxV - minV));
                    ctx.fillStyle = `rgb(${rr},${gg},${bb})`;
                    ctx.fillRect(c * cell, r * cell, Math.ceil(cell), Math.ceil(cell));
                }
            }
            if (varBin >= 0) {
                const vpx = varBin * cell;
                ctx.save();
                ctx.strokeStyle = 'rgba(245, 158, 11, 0.85)';
                ctx.lineWidth = 1.2;
                ctx.setLineDash([4, 3]);
                ctx.beginPath();
                ctx.moveTo(vpx, 0); ctx.lineTo(vpx, pxSize);
                ctx.moveTo(0, vpx); ctx.lineTo(pxSize, vpx);
                ctx.stroke();
                ctx.restore();
            }
            cv.onmousemove = (ev) => {
                if (!readout) return;
                const rect = cv.getBoundingClientRect();
                const c = Math.max(0, Math.min(N - 1, Math.floor(((ev.clientX - rect.left) / rect.width) * N)));
                const r = Math.max(0, Math.min(N - 1, Math.floor(((ev.clientY - rect.top) / rect.height) * N)));
                const val = mat[r][c];
                let txt = `bin (${r + 1}, ${c + 1}) · value = ${val}`;
                if (iv && iv.start != null && iv.end > iv.start) {
                    const p1 = iv.start + ((r + 0.5) * (iv.end - iv.start)) / N;
                    const p2 = iv.start + ((c + 0.5) * (iv.end - iv.start)) / N;
                    txt = `${fmtBp(p1)} × ${fmtBp(p2)} (dist ${fmtBp(Math.abs(p2 - p1))}) · contact = ${val}`;
                }
                readout.textContent = txt;
            };
        }

        // Render colorbar
        const cbar = document.getElementById('agv-contact-cbar');
        if (cbar) {
            const cctx = cbar.getContext('2d');
            for (let x = 0; x < cbar.width; x++) {
                const frac = x / Math.max(1, cbar.width - 1);
                const [rr, gg, bb] = mMode === 'diff'
                    ? sampleDiverging(frac * 2 - 1)
                    : sampleColormap(cmap, frac);
                cctx.fillStyle = `rgb(${rr},${gg},${bb})`;
                cctx.fillRect(x, 0, 1, cbar.height);
            }
            const cMin = document.getElementById('agv-contact-cbar-min');
            const cMid = document.getElementById('agv-contact-cbar-mid');
            const cMax = document.getElementById('agv-contact-cbar-max');
            if (cMin) cMin.textContent = minV.toFixed(3);
            if (cMid) cMid.textContent = ((minV + maxV) * 0.5).toFixed(3);
            if (cMax) cMax.textContent = maxV.toFixed(3);
        }

        // Diagonal insulation profile
        const insulWrap = document.getElementById('agv-contact-insul-wrap');
        const insulCv = document.getElementById('agv-contact-insul-canvas');
        if (insulWrap && insulCv && Array.isArray(tr.insulation_profile) && tr.insulation_profile.length && typeof Chart !== 'undefined') {
            insulWrap.style.display = '';
            const prof = tr.insulation_profile;
            const labels = prof.map((_, i) => (iv && iv.start != null && iv.end > iv.start)
                ? fmtBp(iv.start + ((i + 0.5) * (iv.end - iv.start)) / prof.length)
                : `bin ${i + 1}`);
            insulChart = destroySingle(insulChart);
            insulChart = new Chart(insulCv.getContext('2d'), {
                type: 'line',
                data: {
                    labels,
                    datasets: [{
                        label: 'Local diagonal contact',
                        data: prof,
                        borderColor: '#60a5fa',
                        backgroundColor: 'rgba(96, 165, 250, 0.2)',
                        borderWidth: 1.5,
                        pointRadius: 0,
                        fill: true,
                        tension: 0.2,
                    }],
                },
                options: {
                    responsive: true,
                    maintainAspectRatio: false,
                    animation: false,
                    plugins: { legend: { display: false } },
                    scales: {
                        x: { ticks: { color: '#94a3b8', maxTicksLimit: 5, font: { size: 9 } }, grid: { display: false } },
                        y: { ticks: { color: '#94a3b8', maxTicksLimit: 3, font: { size: 9 } }, grid: { color: 'rgba(148,163,184,0.1)' } },
                    },
                },
            });
        }
    }

    // -----------------------------------------------------------------------
    // 4. Interactive Sashimi Splice Junctions
    // -----------------------------------------------------------------------
    function renderSashimi() {
        const svg = document.getElementById('agv-sashimi-svg');
        const tbody = document.getElementById('agv-junc-tbody');
        const strandEl = document.getElementById('agv-sashimi-strand');
        const minEl = document.getElementById('agv-sashimi-min');
        const minValEl = document.getElementById('agv-sashimi-min-val');
        const readout = document.getElementById('agv-sashimi-readout');
        if (!svg || !DATA.junction_modalities || !DATA.junction_modalities.length) return;

        const jmod = DATA.track_groups[DATA.junction_modalities[0]] || {};
        const allJuncs = jmod.junctions || [];
        if (!allJuncs.length) return;

        const strandF = strandEl ? strandEl.value : 'all';
        const minPct = minEl ? Number(minEl.value || 0) : 0;
        if (minValEl) minValEl.textContent = minPct + '%';

        const globalMax = Math.max(1e-6, ...allJuncs.map((j) => Math.abs(j.delta != null ? j.delta : (j.score || 0))));
        const thresh = (minPct / 100) * globalMax;

        const juncs = allJuncs.filter((j) => {
            if (strandF !== 'all' && (j.strand || '.') !== strandF) return false;
            const mag = Math.abs(j.delta != null ? j.delta : (j.score || 0));
            return mag >= thresh;
        });

        const iv = DATA.interval || {
            start: Math.min(...allJuncs.map((j) => j.start)),
            end: Math.max(...allJuncs.map((j) => j.end)),
        };
        const span = Math.max(1, iv.end - iv.start);
        const W = 920, baseY = 174;
        const maxScore = Math.max(1e-6, ...juncs.map((j) => Math.abs(j.delta != null ? j.delta : (j.score || 0))));

        const shown = juncs.slice(0, 45);
        const arcs = shown.map((j, idx) => {
            const x1 = Math.max(14, Math.min(W - 14, 14 + ((j.start - iv.start) / span) * (W - 28)));
            const x2 = Math.max(14, Math.min(W - 14, 14 + ((j.end - iv.start) / span) * (W - 28)));
            const mid = (x1 + x2) / 2;
            const val = j.delta != null ? j.delta : (j.score || 0);
            const norm = Math.abs(val) / maxScore;
            const ctrlY = Math.max(14, baseY - 26 - norm * 136);
            const stroke = j.delta != null ? (j.delta >= 0 ? '#10b981' : '#fb7185') : '#38bdf8';
            const sw = (1.1 + norm * 2.9).toFixed(1);
            const tip = `${j.chromosome}:${Number(j.start).toLocaleString()}-${Number(j.end).toLocaleString()} (${j.strand || '.'}, ${Number(j.width_bp || 0).toLocaleString()} bp) · ${j.biosample_name || j.name || ''} · score=${j.score}` + (j.delta != null ? ` · Δ=${j.delta > 0 ? '+' : ''}${j.delta}` : '');
            return `<path class="agv-sashimi-arc" data-jidx="${idx}" data-tip="${esc(tip)}" d="M ${x1.toFixed(1)} ${baseY} Q ${mid.toFixed(1)} ${ctrlY.toFixed(1)} ${x2.toFixed(1)} ${baseY}" fill="none" stroke="${stroke}" stroke-width="${sw}" stroke-opacity="0.76"><title>${esc(tip)}</title></path>`;
        }).join('');

        let varLine = '';
        if (DATA.variant && DATA.variant.position >= iv.start && DATA.variant.position <= iv.end) {
            const vx = 14 + ((DATA.variant.position - iv.start) / span) * (W - 28);
            varLine = `<line x1="${vx.toFixed(1)}" y1="8" x2="${vx.toFixed(1)}" y2="${baseY + 8}" stroke="#f59e0b" stroke-width="1.6" stroke-dasharray="4 3"/>`;
        }
        const midBp = (iv.start + iv.end) / 2;
        svg.innerHTML = `<line x1="14" y1="${baseY}" x2="${W - 14}" y2="${baseY}" stroke="#475569" stroke-width="1.5"/>
            ${arcs}${varLine}
            <text x="14" y="198" fill="#94a3b8" font-size="11" font-family="monospace">${esc(fmtBp(iv.start))}</text>
            <text x="${W / 2}" y="198" text-anchor="middle" fill="#64748b" font-size="11" font-family="monospace">${esc(fmtBp(midBp))}</text>
            <text x="${W - 14}" y="198" text-anchor="end" fill="#94a3b8" font-size="11" font-family="monospace">${esc(fmtBp(iv.end))}</text>`;

        svg.querySelectorAll('.agv-sashimi-arc').forEach((el) => {
            el.addEventListener('mouseenter', () => {
                if (readout) readout.textContent = el.getAttribute('data-tip') || '';
            });
        });

        if (tbody) {
            tbody.innerHTML = juncs.slice(0, 80).map((j) => `<tr>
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
    // 5. ISM Signed Ref-Base Contribution Logo + 4xL Heatmap
    // -----------------------------------------------------------------------
    function renderISM() {
        const cv = document.getElementById('agv-ism-canvas');
        const modeSel = document.getElementById('agv-ism-mode');
        const readout = document.getElementById('agv-ism-readout');
        const tbody = document.getElementById('agv-ism-tbody');
        if (!cv || !DATA.ism || !DATA.ism.matrix || !DATA.ism.matrix.length) return;

        const mat = DATA.ism.matrix;
        const L = mat.length;
        const bases = ['A', 'C', 'G', 'T'];
        const baseColors = { A: '#10b981', C: '#38bdf8', G: '#f59e0b', T: '#fb7185' };
        const refSeq = DATA.ism.reference_sequence || '';
        const logoMode = modeSel ? modeSel.value : 'signed';
        const colW = Math.max(18, Math.min(34, Math.floor(860 / Math.max(1, L))));
        const padL = 44, logoTop = 14, logoH = 104, heatY = 136, rowH = 26, rulerH = 28;
        cv.width = padL + L * colW + 24;
        cv.height = heatY + 4 * rowH + rulerH;
        const ctx = cv.getContext('2d');
        ctx.fillStyle = '#0b1120';
        ctx.fillRect(0, 0, cv.width, cv.height);

        let vmax = 1e-5;
        for (let i = 0; i < L; i++) {
            for (let b = 0; b < 4; b++) vmax = Math.max(vmax, Math.abs(mat[i][b] || 0));
        }

        // Top panel: Signed Reference Contribution Logo or Total Importance
        const signedScores = DATA.ism.logo_scores && DATA.ism.logo_scores.length === L
            ? DATA.ism.logo_scores
            : mat.map((row, i) => {
                const rb = refSeq[i] || 'N';
                const alts = bases.map((b, bi) => (b !== rb ? row[bi] : null)).filter((x) => x != null);
                return alts.length ? -alts.reduce((s, x) => s + x, 0) / alts.length : 0;
            });
        const imp = DATA.ism.position_importance || mat.map((r) => r.reduce((s, x) => s + Math.abs(x), 0));

        if (logoMode === 'signed') {
            const baseY = logoTop + logoH * 0.55;
            const maxSigned = Math.max(1e-5, ...signedScores.map((x) => Math.abs(x)));
            ctx.strokeStyle = '#475569';
            ctx.beginPath();
            ctx.moveTo(padL, baseY);
            ctx.lineTo(cv.width - 12, baseY);
            ctx.stroke();

            ctx.fillStyle = '#64748b';
            ctx.font = '10px monospace';
            ctx.textAlign = 'right';
            ctx.fillText('+', padL - 6, logoTop + 10);
            ctx.fillText('0', padL - 6, baseY + 3);
            ctx.fillText('−', padL - 6, logoTop + logoH);

            for (let i = 0; i < L; i++) {
                const x = padL + i * colW;
                const refB = refSeq[i] || 'N';
                const s = signedScores[i] || 0;
                const mag = Math.abs(s) / maxSigned;
                const h = Math.max(5, mag * (logoH * 0.48));
                ctx.save();
                ctx.fillStyle = baseColors[refB] || '#94a3b8';
                ctx.font = `700 ${Math.round(colW * 0.85)}px monospace`;
                ctx.textAlign = 'center';
                ctx.textBaseline = 'bottom';
                if (s >= 0) {
                    ctx.translate(x + colW / 2, baseY - 2);
                    ctx.scale(1, Math.max(0.28, h / (colW * 0.72)));
                } else {
                    ctx.translate(x + colW / 2, baseY + 2);
                    ctx.scale(1, -Math.max(0.28, h / (colW * 0.72)));
                }
                ctx.fillText(refB, 0, 0);
                ctx.restore();
            }
        } else {
            const baseY = logoTop + logoH;
            const maxImp = Math.max(1e-5, ...imp);
            ctx.strokeStyle = '#475569';
            ctx.beginPath();
            ctx.moveTo(padL, baseY);
            ctx.lineTo(cv.width - 12, baseY);
            ctx.stroke();
            for (let i = 0; i < L; i++) {
                const x = padL + i * colW;
                const refB = refSeq[i] || 'N';
                const h = Math.max(6, (imp[i] / maxImp) * (logoH - 12));
                ctx.save();
                ctx.fillStyle = baseColors[refB] || '#94a3b8';
                ctx.font = `700 ${Math.round(colW * 0.85)}px monospace`;
                ctx.textAlign = 'center';
                ctx.textBaseline = 'bottom';
                ctx.translate(x + colW / 2, baseY - 2);
                ctx.scale(1, Math.max(0.32, h / (colW * 0.72)));
                ctx.fillText(refB, 0, 0);
                ctx.restore();
            }
        }

        // Bottom panel: 4 x L heatmap with reference base dot markers
        ctx.font = '700 12px monospace';
        ctx.textAlign = 'right';
        ctx.textBaseline = 'middle';
        bases.forEach((b, bi) => {
            ctx.fillStyle = baseColors[b];
            ctx.fillText(b, padL - 10, heatY + bi * rowH + rowH / 2);
        });

        for (let i = 0; i < L; i++) {
            const x = padL + i * colW;
            const refB = refSeq[i] || '';
            for (let bi = 0; bi < 4; bi++) {
                const v = mat[i][bi] || 0;
                const t = Math.max(-1, Math.min(1, v / vmax));
                if (Math.abs(t) < 0.04) ctx.fillStyle = '#1e293b';
                else if (t > 0) ctx.fillStyle = `rgba(16, 185, 129, ${(0.22 + 0.78 * t).toFixed(2)})`;
                else ctx.fillStyle = `rgba(251, 113, 133, ${(0.22 + 0.78 * (-t)).toFixed(2)})`;
                ctx.fillRect(x + 1, heatY + bi * rowH + 1, colW - 2, rowH - 2);
                if (bases[bi] === refB) {
                    ctx.fillStyle = 'rgba(248, 250, 252, 0.85)';
                    ctx.beginPath();
                    ctx.arc(x + colW / 2, heatY + bi * rowH + rowH / 2, 2.3, 0, Math.PI * 2);
                    ctx.fill();
                }
            }
        }

        // Coordinate ruler ticks
        const startBp = (DATA.ism.ism_interval && DATA.ism.ism_interval.start) || 0;
        const tickStep = L > 40 ? 10 : 5;
        ctx.fillStyle = '#94a3b8';
        ctx.font = '10px monospace';
        ctx.textAlign = 'center';
        ctx.textBaseline = 'top';
        for (let i = 0; i < L; i += tickStep) {
            const cx = padL + i * colW + colW / 2;
            ctx.fillText(String(startBp + i + 1), cx, heatY + 4 * rowH + 6);
        }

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
                readout.textContent = `pos ${pos.toLocaleString()} (${refB}→${bases[row]}): mut score = ${mat[col][row]} · ref logo = ${signedScores[col] != null ? Number(signedScores[col]).toFixed(4) : '—'}`;
            }
        };

        if (tbody) {
            tbody.innerHTML = (DATA.ism.top_mutations || []).slice(0, 40).map((m) => `<tr>
                <td><code>${esc(m.chromosome)}:${Number(m.position).toLocaleString()}</code></td>
                <td><code>${esc(m.reference_bases)} → ${esc(m.alternate_bases)}</code></td>
                <td class="num ${m.score >= 0 ? 'agv-pos' : 'agv-neg'}">${m.score >= 0 ? '+' : ''}${m.score}</td>
            </tr>`).join('');
        }
    }

    // -----------------------------------------------------------------------
    // 6. Enhancer-to-Gene Input Gradients (v2 Signed + TSS Zoom + Threshold)
    // -----------------------------------------------------------------------
    function getActiveGradient() {
        const batch = DATA.gradients_batch;
        const sel = document.getElementById('agv-grad-batch');
        if (Array.isArray(batch) && batch.length > 1) {
            if (sel) {
                sel.style.display = '';
                if (!sel.options.length) {
                    sel.innerHTML = batch.map((g, i) => {
                        const tg = g.target_gene || {};
                        const gname = tg.gene_name || tg.name || tg.gene_id || `Gene #${i + 1}`;
                        const cond = g.condition || g.biosample_name || '';
                        return `<option value="${i}">${esc(gname)}${cond ? ' · ' + esc(cond) : ''}</option>`;
                    }).join('');
                }
                return batch[Number(sel.value || 0)] || batch[0];
            }
            return batch[0];
        }
        return DATA.gradients;
    }

    function renderGradients() {
        const cv = document.getElementById('agv-grad-canvas');
        const metaEl = document.getElementById('agv-grad-meta');
        const tbody = document.getElementById('agv-grad-tbody');
        const modeSel = document.getElementById('agv-grad-mode');
        const winSel = document.getElementById('agv-grad-window');
        const g = getActiveGradient();
        if (!cv || !g || !g.binned_saliency || !g.binned_saliency.length) return;

        // Target gene metadata strip
        if (metaEl) {
            const tg = g.target_gene || {};
            const gname = tg.gene_name || tg.name || tg.gene_id || 'Target gene';
            const locus = tg.chromosome && tg.start != null ? `${tg.chromosome}:${Number(tg.start).toLocaleString()}-${Number(tg.end).toLocaleString()}${tg.strand ? ':' + tg.strand : ''}` : '';
            const bits = [
                `<span>Gene: <b>${esc(gname)}</b>${tg.gene_id && tg.gene_id !== gname ? ` (<code>${esc(tg.gene_id)}</code>)` : ''}</span>`,
                tg.gene_type ? `<span>Biotype: <b>${esc(tg.gene_type)}</b></span>` : '',
                locus ? `<span>Gene locus: <code>${esc(locus)}</code></span>` : '',
                g.biosample_name || g.condition ? `<span>Condition: <b>${esc(g.biosample_name || g.condition)}</b> ${impBadgeHtml(g.imputation_mode)}</span>` : '',
                g.scalar_score != null ? `<span>Scalar score: <b>${Number(g.scalar_score).toFixed(4)}</b></span>` : '',
                g.calibrated_threshold != null ? `<span>Active enhancers (&ge;${g.calibrated_threshold}): <b class="agv-pos">${g.enhancers_above_threshold || 0}</b></span>` : '',
            ].filter(Boolean);
            metaEl.innerHTML = bits.join('');
        }

        const useSigned = (modeSel ? modeSel.value : 'signed') === 'signed' && Array.isArray(g.binned_signed_saliency) && g.binned_signed_saliency.length;
        const hasTssZoom = Array.isArray(g.tss_zoom_saliency) && g.tss_zoom_saliency.length > 0;
        if (winSel) {
            const zOpt = winSel.querySelector('option[value="tss_zoom"]');
            if (zOpt) zOpt.disabled = !hasTssZoom;
        }
        const useTssZoom = hasTssZoom && (winSel ? winSel.value : 'full') === 'tss_zoom';

        const prof = useTssZoom
            ? (useSigned && g.tss_zoom_signed_saliency && g.tss_zoom_signed_saliency.length ? g.tss_zoom_signed_saliency : g.tss_zoom_saliency)
            : (useSigned ? g.binned_signed_saliency : g.binned_saliency);
        const iv = (useTssZoom && g.tss_zoom_interval) ? g.tss_zoom_interval : g.interval;

        const labels = prof.map((_, idx) => (iv && iv.start != null && iv.end > iv.start)
            ? fmtBp(iv.start + ((idx + 0.5) * (iv.end - iv.start)) / prof.length)
            : `bin ${idx + 1}`);

        let tssIdx = -1;
        if (g.tss_position != null && iv && iv.start != null && iv.end > iv.start && g.tss_position >= iv.start && g.tss_position <= iv.end) {
            tssIdx = Math.round(((g.tss_position - iv.start) / (iv.end - iv.start)) * (prof.length - 1));
        }

        let geneSpan = null;
        const tg = g.target_gene || {};
        if (tg.start != null && tg.end != null && iv && iv.start != null && iv.end > iv.start) {
            const gs = Math.max(iv.start, Number(tg.start));
            const ge = Math.min(iv.end, Number(tg.end));
            if (ge > gs) {
                geneSpan = [
                    ((gs - iv.start) / (iv.end - iv.start)) * (prof.length - 1),
                    ((ge - iv.start) / (iv.end - iv.start)) * (prof.length - 1),
                ];
            }
        }

        const thr = g.calibrated_threshold;
        const gradOverlayPlugin = {
            id: 'agvGradOverlay',
            afterDatasetsDraw(chart) {
                const ctx = chart.ctx;
                const xScale = chart.scales.x;
                const yScale = chart.scales.y;
                ctx.save();
                if (geneSpan) {
                    const x0 = xScale.getPixelForValue(geneSpan[0]);
                    const x1 = xScale.getPixelForValue(geneSpan[1]);
                    ctx.fillStyle = 'rgba(56, 189, 248, 0.12)';
                    ctx.fillRect(x0, yScale.top, Math.max(2, x1 - x0), yScale.bottom - yScale.top);
                }
                if (tssIdx >= 0) {
                    const tx = xScale.getPixelForValue(tssIdx);
                    ctx.strokeStyle = 'rgba(245, 158, 11, 0.9)';
                    ctx.lineWidth = 1.5;
                    ctx.setLineDash([4, 3]);
                    ctx.beginPath();
                    ctx.moveTo(tx, yScale.top);
                    ctx.lineTo(tx, yScale.bottom);
                    ctx.stroke();
                    ctx.fillStyle = '#f59e0b';
                    ctx.font = '700 10px monospace';
                    ctx.fillText('TSS', tx + 4, yScale.top + 12);
                }
                if (thr != null && !useSigned) {
                    const ty = yScale.getPixelForValue(thr);
                    if (ty >= yScale.top && ty <= yScale.bottom) {
                        ctx.strokeStyle = 'rgba(234, 179, 8, 0.85)';
                        ctx.lineWidth = 1.2;
                        ctx.setLineDash([5, 4]);
                        ctx.beginPath();
                        ctx.moveTo(xScale.left, ty);
                        ctx.lineTo(xScale.right, ty);
                        ctx.stroke();
                        ctx.fillStyle = '#fde047';
                        ctx.font = '10px monospace';
                        ctx.fillText(`thr ${thr}`, xScale.left + 6, ty - 4);
                    }
                }
                ctx.restore();
            },
        };

        if (typeof Chart !== 'undefined') {
            gradChart = destroySingle(gradChart);
            const datasets = useSigned ? [
                {
                    label: `Activating (+) · ${g.output_type || 'RNA_SEQ'}`,
                    data: prof.map((v) => (v > 0 ? v : 0)),
                    borderColor: '#10b981',
                    backgroundColor: 'rgba(16, 185, 129, 0.30)',
                    borderWidth: 1.4,
                    pointRadius: 0,
                    fill: true,
                },
                {
                    label: `Repressive (−) · ${g.output_type || 'RNA_SEQ'}`,
                    data: prof.map((v) => (v < 0 ? v : 0)),
                    borderColor: '#fb7185',
                    backgroundColor: 'rgba(251, 113, 133, 0.30)',
                    borderWidth: 1.4,
                    pointRadius: 0,
                    fill: true,
                },
            ] : [{
                label: `|Input Gradient| (${g.output_type || 'RNA_SEQ'})`,
                data: prof,
                borderColor: '#c084fc',
                backgroundColor: 'rgba(168, 85, 247, 0.28)',
                borderWidth: 1.5,
                pointRadius: 0,
                fill: true,
            }];

            gradChart = new Chart(cv.getContext('2d'), {
                type: 'line',
                data: { labels, datasets },
                plugins: [gradOverlayPlugin],
                options: {
                    responsive: true,
                    maintainAspectRatio: false,
                    animation: false,
                    interaction: { mode: 'index', intersect: false },
                    plugins: { legend: { display: true, labels: { color: '#cbd5e1', boxWidth: 12, font: { size: 11 } } } },
                    scales: {
                        x: { ticks: { color: '#94a3b8', maxTicksLimit: 8, font: { size: 10 } }, grid: { color: 'rgba(148,163,184,0.08)' } },
                        y: { ticks: { color: '#94a3b8', maxTicksLimit: 5, font: { size: 10 } }, grid: { color: 'rgba(148,163,184,0.1)' } },
                    },
                },
            });
        }

        if (tbody) {
            tbody.innerHTML = (g.top_enhancer_peaks || []).map((p, idx) => {
                const locus = p.chromosome && p.start != null && p.end != null
                    ? `${p.chromosome}:${Number(p.start).toLocaleString()}-${Number(p.end).toLocaleString()}`
                    : `${Number(p.position || 0).toLocaleString()}`;
                const dir = String(p.direction || ((p.signed_score || 0) >= 0 ? 'activating' : 'repressive'));
                const dirPill = dir === 'activating'
                    ? '<span class="agv-dir-pill is-act">Activating +</span>'
                    : '<span class="agv-dir-pill is-rep">Repressive −</span>';
                const callPill = p.passes_threshold
                    ? '<span class="agv-call-pill is-called">Called ✓</span>'
                    : '<span class="agv-call-pill is-below">Candidate</span>';
                const dist = Number(p.distance_to_tss_bp || 0);
                return `<tr>
                    <td>#${idx + 1}</td>
                    <td><code>${esc(locus)}</code></td>
                    <td class="num">${dist >= 0 ? '+' : ''}${dist.toLocaleString()} bp</td>
                    <td>${dirPill}</td>
                    <td class="num">${p.gradient_score != null ? p.gradient_score : p.saliency}</td>
                    <td class="num ${(p.signed_score || 0) >= 0 ? 'agv-pos' : 'agv-neg'}">${p.signed_score != null ? fmtSigned(p.signed_score, 5) : '—'}</td>
                    <td>${callPill}</td>
                </tr>`;
            }).join('');
        }
    }

    // -----------------------------------------------------------------------
    // 7. Single-Cell Gene Expression (CPM + Log2FC Bar Chart)
    // -----------------------------------------------------------------------
    let scFilteredCache = [];
    function renderGeneExpr() {
        const tbody = document.getElementById('agv-geneexpr-tbody');
        const modSel = document.getElementById('agv-sc-mod');
        const strandEl = document.getElementById('agv-sc-strand');
        const searchEl = document.getElementById('agv-sc-search');
        const cv = document.getElementById('agv-sc-chart');
        const cap = document.getElementById('agv-sc-chart-caption');
        if (!tbody || !DATA.gene_expr_modalities || !DATA.gene_expr_modalities.length) return;

        if (modSel && DATA.gene_expr_modalities.length > 1) {
            modSel.style.display = '';
            if (!modSel.options.length) {
                modSel.innerHTML = DATA.gene_expr_modalities.map((m) => `<option value="${esc(m)}">${esc(m)}</option>`).join('');
            }
        }
        const activeMod = (modSel && modSel.value) || DATA.gene_expr_modalities[0];
        const gmod = DATA.track_groups[activeMod] || {};
        const strandF = strandEl ? strandEl.value : 'all';
        const q = (searchEl ? searchEl.value : '').trim().toLowerCase();

        const filtered = (gmod.genes || []).filter((g) => {
            if (strandF !== 'all' && (g.strand || '.') !== strandF) return false;
            if (q) {
                const hay = [g.gene_name, g.gene_id, g.gene_type, g.chromosome].filter(Boolean).join(' ').toLowerCase();
                if (!hay.includes(q)) return false;
            }
            return true;
        });
        scFilteredCache = filtered;

        const hasLfc = filtered.some((g) => g.log2fc != null);
        if (cv && typeof Chart !== 'undefined') {
            scChart = destroySingle(scChart);
            const top = filtered.slice(0, 15);
            if (cap) cap.textContent = hasLfc ? `Top Differential Single-Cell Genes (${activeMod} · Log2FC)` : `Top Expressed Single-Cell Genes (${activeMod} · CPM)`;
            if (top.length) {
                const vals = top.map((g) => Number(hasLfc ? g.log2fc : (g.ref_cpm != null ? g.ref_cpm : g.cpm)));
                scChart = new Chart(cv.getContext('2d'), {
                    type: 'bar',
                    data: {
                        labels: top.map((g) => g.gene_name || g.gene_id),
                        datasets: [{
                            data: vals,
                            backgroundColor: hasLfc
                                ? vals.map((v) => v >= 0 ? 'rgba(16,185,129,0.72)' : 'rgba(251,113,133,0.72)')
                                : 'rgba(234, 179, 8, 0.72)',
                            borderColor: hasLfc ? vals.map((v) => v >= 0 ? '#10b981' : '#fb7185') : '#eab308',
                            borderWidth: 1,
                        }],
                    },
                    options: {
                        indexAxis: 'y',
                        responsive: true,
                        maintainAspectRatio: false,
                        animation: false,
                        plugins: { legend: { display: false } },
                        scales: {
                            x: { ticks: { color: '#94a3b8', font: { size: 10 } }, grid: { color: 'rgba(148,163,184,0.1)' } },
                            y: { ticks: { color: '#e2e8f0', font: { size: 10.5, family: 'monospace' } }, grid: { display: false } },
                        },
                    },
                });
            }
        }

        tbody.innerHTML = filtered.slice(0, 120).map((g) => {
            const loc = g.chromosome && g.start != null ? `${g.chromosome}:${Number(g.start).toLocaleString()}-${Number(g.end || g.start).toLocaleString()}` : '—';
            return `<tr>
                <td><b>${esc(g.gene_name)}</b> <small class="agv-note">${esc(g.gene_id)}</small></td>
                <td>${g.gene_type ? `<span class="agv-biotype">${esc(g.gene_type)}</span>` : '—'}</td>
                <td><code>${esc(loc)}</code></td>
                <td>${esc(g.strand || '.')}</td>
                <td class="num">${g.ref_cpm != null ? g.ref_cpm : g.cpm}</td>
                <td class="num">${g.alt_cpm != null ? g.alt_cpm : '—'}</td>
                <td class="num ${g.log2fc > 0 ? 'agv-pos' : (g.log2fc < 0 ? 'agv-neg' : '')}">${g.log2fc != null ? (g.log2fc > 0 ? '+' : '') + g.log2fc : '—'}</td>
            </tr>`;
        }).join('');
    }

    // -----------------------------------------------------------------------
    // 8. Single-Cell Latent Embeddings (2D PCA Scatter + QC Table)
    // -----------------------------------------------------------------------
    const PALETTE = ['#38bdf8', '#10b981', '#f59e0b', '#fb7185', '#a78bfa', '#22d3ee', '#eab308', '#f97316', '#34d399', '#e879f9'];
    let embFilteredCache = [];

    function renderCellEmbeddings() {
        const cv = document.getElementById('agv-emb-canvas');
        const tbody = document.getElementById('agv-emb-tbody');
        const colorSel = document.getElementById('agv-emb-color');
        const searchEl = document.getElementById('agv-emb-search');
        const emb = DATA.cell_embeddings;
        if (!cv || !emb || !Array.isArray(emb.cells) || !emb.cells.length) return;

        const q = (searchEl ? searchEl.value : '').trim().toLowerCase();
        const cells = emb.cells.filter((c) => {
            if (!q) return true;
            return `${c.cell_id || ''} ${c.label || ''}`.toLowerCase().includes(q);
        });
        embFilteredCache = cells;

        const colorMode = colorSel ? colorSel.value : 'label';
        if (typeof Chart !== 'undefined') {
            embChart = destroySingle(embChart);
            let datasets = [];
            if (colorMode === 'umi' && cells.some((c) => c.total_umi != null)) {
                const umis = cells.map((c) => Number(c.total_umi || 0));
                const mn = Math.min(...umis);
                const mx = Math.max(mn + 1, ...umis);
                datasets = [{
                    label: 'Cells (colored by Total UMI)',
                    data: cells.map((c) => ({ x: c.pc1, y: c.pc2, cell: c })),
                    pointRadius: 5,
                    pointHoverRadius: 7,
                    pointBackgroundColor: cells.map((c) => {
                        const t = (Number(c.total_umi || 0) - mn) / (mx - mn);
                        const [r, g, b] = sampleColormap('viridis', t);
                        return `rgb(${r},${g},${b})`;
                    }),
                }];
            } else {
                const byLabel = new Map();
                cells.forEach((c) => {
                    const k = c.label || 'cell';
                    if (!byLabel.has(k)) byLabel.set(k, []);
                    byLabel.get(k).push({ x: c.pc1, y: c.pc2, cell: c });
                });
                let idx = 0;
                byLabel.forEach((pts, lbl) => {
                    const col = PALETTE[idx % PALETTE.length];
                    datasets.push({
                        label: `${lbl} (${pts.length})`,
                        data: pts,
                        backgroundColor: hexToRgba(col, 0.8),
                        borderColor: col,
                        pointRadius: 5,
                        pointHoverRadius: 7,
                    });
                    idx++;
                });
            }

            embChart = new Chart(cv.getContext('2d'), {
                type: 'scatter',
                data: { datasets },
                options: {
                    responsive: true,
                    maintainAspectRatio: false,
                    animation: false,
                    plugins: {
                        legend: { display: true, labels: { color: '#cbd5e1', boxWidth: 10, font: { size: 11 } } },
                        tooltip: {
                            callbacks: {
                                label(ctx) {
                                    const c = ctx.raw && ctx.raw.cell;
                                    if (!c) return '';
                                    const extra = c.total_umi != null ? ` · UMI ${c.total_umi} · ${c.detected_genes || 0} genes` : '';
                                    return `${c.cell_id} (${c.label}): PC1=${c.pc1}, PC2=${c.pc2}${extra}`;
                                },
                            },
                        },
                    },
                    scales: {
                        x: { title: { display: true, text: `PC1 (${emb.variance_explained_pc1 || 0}% var)`, color: '#94a3b8' }, ticks: { color: '#94a3b8', font: { size: 10 } }, grid: { color: 'rgba(148,163,184,0.1)' } },
                        y: { title: { display: true, text: `PC2 (${emb.variance_explained_pc2 || 0}% var)`, color: '#94a3b8' }, ticks: { color: '#94a3b8', font: { size: 10 } }, grid: { color: 'rgba(148,163,184,0.1)' } },
                    },
                },
            });
        }

        if (tbody) {
            tbody.innerHTML = cells.slice(0, 200).map((c) => `<tr>
                <td><code>${esc(c.cell_id)}</code></td>
                <td>${esc(c.label || '—')}</td>
                <td class="num">${c.pc1}</td>
                <td class="num">${c.pc2}</td>
                <td class="num">${c.embedding_norm}</td>
                <td class="num">${c.total_umi != null ? Number(c.total_umi).toLocaleString() : '—'}</td>
                <td class="num">${c.detected_genes != null ? Number(c.detected_genes).toLocaleString() : '—'}</td>
            </tr>`).join('');
        }
    }

    // -----------------------------------------------------------------------
    // Global Event Wiring
    // -----------------------------------------------------------------------
    document.addEventListener('click', (ev) => {
        // Sticky section jump
        const jumpBtn = ev.target.closest('[data-agv-jump]');
        if (jumpBtn) {
            const target = document.getElementById(jumpBtn.dataset.agvJump);
            if (target) target.scrollIntoView({ behavior: 'smooth', block: 'start' });
            document.querySelectorAll('.agv-nav-btn').forEach((b) => b.classList.toggle('active', b === jumpBtn));
            return;
        }

        // Modality overview card click -> jump + activate modality
        const modCard = ev.target.closest('[data-agv-card-mod]');
        if (modCard) {
            const mod = modCard.dataset.agvCardMod;
            const jump = modCard.dataset.agvCardJump || '';
            if (jump === '#agv-sec-tracks' && (DATA.track_modalities || []).includes(mod)) {
                trackState.layout = 'single';
                trackState.modality = mod;
                const sBtn = document.getElementById('agv-layout-single');
                const stBtn = document.getElementById('agv-layout-stacked');
                if (sBtn) sBtn.classList.add('active');
                if (stBtn) stBtn.classList.remove('active');
                renderTrackBrowser();
            } else if (jump === '#agv-sec-scores') {
                const modSel = document.getElementById('agv-scores-mod');
                if (modSel) { modSel.value = mod; scoreState.modality = mod; renderScoresTable(); }
            }
            const sec = jump ? document.querySelector(jump) : null;
            if (sec) sec.scrollIntoView({ behavior: 'smooth', block: 'start' });
            return;
        }

        // Imputation provenance pill click -> filter tracks + scores
        const impBtn = ev.target.closest('[data-agv-imp-filter]');
        if (impBtn) {
            const mode = impBtn.dataset.agvImpFilter;
            const tImp = document.getElementById('agv-imputation-filter');
            if (tImp) { tImp.value = mode; trackState.imputation = mode; renderTrackBrowser(); }
            const sImp = document.getElementById('agv-scores-imp');
            if (sImp) { sImp.value = mode; scoreState.imputation = mode; renderScoresTable(); }
            const sec = document.getElementById('agv-sec-tracks') || document.getElementById('agv-sec-scores');
            if (sec) sec.scrollIntoView({ behavior: 'smooth', block: 'start' });
            return;
        }

        // Modality pill in Genome Browser
        const pill = ev.target.closest('[data-agv-mod]');
        if (pill) {
            trackState.modality = pill.dataset.agvMod;
            renderTrackBrowser();
            return;
        }

        // Save individual track PNG
        const saveTrack = ev.target.closest('[data-agv-save-track]');
        if (saveTrack) {
            const cv = document.getElementById(`agv-track-cv-${saveTrack.dataset.agvSaveTrack}`);
            saveCanvasPng(cv, `alphagenome_${trackState.modality || 'track'}_${saveTrack.dataset.agvSaveTrack}.png`);
            return;
        }

        // Sort scores table header
        const th = ev.target.closest('#agv-scores-table th[data-sort]');
        if (th) {
            const col = th.dataset.sort;
            if (scoreState.sortCol === col) scoreState.asc = !scoreState.asc;
            else { scoreState.sortCol = col; scoreState.asc = false; }
            renderScoresTable();
            return;
        }

        // Python snippet drawer toggle & copy
        if (ev.target && ev.target.id === 'agv-toggle-code') {
            const drawer = document.getElementById('agv-code-drawer');
            if (drawer) drawer.style.display = drawer.style.display === 'none' ? '' : 'none';
            return;
        }
        if (ev.target && ev.target.id === 'agv-copy-code') {
            copyText(DATA.python_snippet || '', ev.target, 'Copy Python');
            return;
        }

        // Copy TSV / Download CSV for scores
        if (ev.target && (ev.target.id === 'agv-copy-tsv' || ev.target.id === 'agv-dl-csv')) {
            const rows = scoreState.lastFiltered.length ? scoreState.lastFiltered : ((DATA.variant_scores && DATA.variant_scores.rows) || []);
            if (!rows.length) return;
            const cols = ['variant_id', 'output_type', 'target_label', 'gene_name', 'gene_id', 'gene_type', 'biosample_name', 'biosample_curie', 'imputation_mode', 'variant_scorer', 'raw_score', 'quantile_score'];
            const sep = ev.target.id === 'agv-dl-csv' ? ',' : '\t';
            const fmtCell = (v) => {
                const s = v == null ? '' : String(v);
                return sep === ',' && /[,"\n]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s;
            };
            const body = [cols.join(sep)].concat(rows.map((r) => cols.map((c) => fmtCell(r[c])).join(sep))).join('\n');
            if (ev.target.id === 'agv-dl-csv') downloadBlob(body, 'alphagenome_scores.csv', 'text/csv;charset=utf-8');
            else copyText(body, ev.target, 'Copy TSV');
            return;
        }

        // Copy BED for gradients enhancers
        if (ev.target && ev.target.id === 'agv-grad-copy-bed') {
            const g = getActiveGradient();
            const peaks = (g && g.top_enhancer_peaks) || [];
            if (!peaks.length) return;
            const gname = (g.target_gene && (g.target_gene.gene_name || g.target_gene.gene_id)) || 'gene';
            const lines = peaks.map((p, idx) => {
                const chrom = p.chromosome || (g.interval && g.interval.chromosome) || 'chr1';
                const st = p.start != null ? p.start : Math.max(0, (p.position || 0) - 250);
                const en = p.end != null ? p.end : ((p.position || 0) + 250);
                const score = Math.min(1000, Math.round(Math.abs(Number(p.gradient_score || p.saliency || 0)) * 100000));
                const strand = (p.signed_score || 0) >= 0 ? '+' : '-';
                return `${chrom}\t${st}\t${en}\t${gname}_enh_${idx + 1}\t${score}\t${strand}`;
            });
            copyText(lines.join('\n') + '\n', ev.target, 'Copy BED');
            return;
        }

        // Copy TSV for single-cell genes / embeddings
        if (ev.target && ev.target.id === 'agv-sc-copy-tsv') {
            if (!scFilteredCache.length) return;
            const cols = ['gene_name', 'gene_id', 'gene_type', 'chromosome', 'start', 'end', 'strand', 'cpm', 'ref_cpm', 'alt_cpm', 'log2fc'];
            const tsv = [cols.join('\t')].concat(scFilteredCache.map((r) => cols.map((c) => r[c] == null ? '' : r[c]).join('\t'))).join('\n');
            copyText(tsv, ev.target, 'Copy TSV');
            return;
        }
        if (ev.target && ev.target.id === 'agv-emb-copy-tsv') {
            if (!embFilteredCache.length) return;
            const cols = ['cell_id', 'label', 'pc1', 'pc2', 'embedding_norm', 'total_umi', 'detected_genes'];
            const tsv = [cols.join('\t')].concat(embFilteredCache.map((r) => cols.map((c) => r[c] == null ? '' : r[c]).join('\t'))).join('\n');
            copyText(tsv, ev.target, 'Copy TSV');
            return;
        }

        // PNG exports for Contact Map, ISM, Gradients, Embeddings
        if (ev.target && ev.target.id === 'agv-contact-png') saveCanvasPng(document.getElementById('agv-contact-canvas'), 'alphagenome_contact_map.png');
        if (ev.target && ev.target.id === 'agv-ism-png') saveCanvasPng(document.getElementById('agv-ism-canvas'), 'alphagenome_ism_logo.png');
        if (ev.target && ev.target.id === 'agv-grad-png') saveCanvasPng(document.getElementById('agv-grad-canvas'), 'alphagenome_e2g_gradients.png');
        if (ev.target && ev.target.id === 'agv-emb-png') saveCanvasPng(document.getElementById('agv-emb-canvas'), 'alphagenome_cell_embeddings_pca.png');
    });

    // Layout switcher for Genome Browser
    const singleBtn = document.getElementById('agv-layout-single');
    const stackedBtn = document.getElementById('agv-layout-stacked');
    if (singleBtn && stackedBtn) {
        singleBtn.addEventListener('click', () => {
            trackState.layout = 'single';
            singleBtn.classList.add('active');
            stackedBtn.classList.remove('active');
            renderTrackBrowser();
        });
        stackedBtn.addEventListener('click', () => {
            trackState.layout = 'stacked';
            stackedBtn.classList.add('active');
            singleBtn.classList.remove('active');
            renderTrackBrowser();
        });
    }

    // Track browser controls
    const bind = (id, evName, fn) => { const el = document.getElementById(id); if (el) el.addEventListener(evName, fn); };
    bind('agv-strand', 'change', (e) => { trackState.strand = e.target.value; renderTrackBrowser(); });
    bind('agv-imputation-filter', 'change', (e) => { trackState.imputation = e.target.value; renderTrackBrowser(); });
    bind('agv-cond-filter', 'change', (e) => { trackState.condition = e.target.value; renderTrackBrowser(); });
    bind('agv-track-search', 'input', (e) => { trackState.query = e.target.value; renderTrackBrowser(); });
    bind('agv-diff-mode', 'change', (e) => { trackState.viewMode = e.target.checked ? 'diff' : 'overlay'; renderTrackBrowser(); });
    bind('agv-zoom-toggle', 'change', (e) => { trackState.zoomed = e.target.checked; renderTrackBrowser(); });
    bind('agv-shared-y-toggle', 'change', (e) => { trackState.sharedY = e.target.checked; renderTrackBrowser(); });
    bind('agv-track-limit', 'change', (e) => { trackState.limit = Number(e.target.value || 6); renderTrackBrowser(); });

    bind('agv-range-start', 'input', (e) => {
        const v = Number(e.target.value || 0);
        trackState.rangeStart = Math.min(v, trackState.rangeEnd - 5);
        e.target.value = String(trackState.rangeStart);
        renderTrackBrowser();
    });
    bind('agv-range-end', 'input', (e) => {
        const v = Number(e.target.value || 100);
        trackState.rangeEnd = Math.max(v, trackState.rangeStart + 5);
        e.target.value = String(trackState.rangeEnd);
        renderTrackBrowser();
    });
    bind('agv-range-reset', 'click', () => {
        trackState.rangeStart = 0;
        trackState.rangeEnd = 100;
        const rs = document.getElementById('agv-range-start');
        const re = document.getElementById('agv-range-end');
        if (rs) rs.value = '0';
        if (re) re.value = '100';
        renderTrackBrowser();
    });

    // Scores controls
    bind('agv-scores-search', 'input', (e) => { scoreState.query = e.target.value; renderScoresTable(); });
    bind('agv-scores-mod', 'change', (e) => { scoreState.modality = e.target.value; renderScoresTable(); });
    bind('agv-scores-scorer', 'change', (e) => { scoreState.scorer = e.target.value; renderScoresTable(); });
    bind('agv-scores-imp', 'change', (e) => { scoreState.imputation = e.target.value; renderScoresTable(); });
    bind('agv-scores-variant', 'change', (e) => { scoreState.variant = e.target.value; renderScoresTable(); });
    bind('agv-scores-coding', 'change', (e) => { scoreState.codingOnly = e.target.checked; renderScoresTable(); });

    // Contact map controls
    bind('agv-contact-track', 'change', renderContactMap);
    bind('agv-contact-mode', 'change', renderContactMap);
    bind('agv-contact-geom', 'change', renderContactMap);
    bind('agv-contact-cmap', 'change', renderContactMap);
    bind('agv-contact-clip', 'input', renderContactMap);

    // Sashimi controls
    bind('agv-sashimi-strand', 'change', renderSashimi);
    bind('agv-sashimi-min', 'input', renderSashimi);

    // ISM controls
    bind('agv-ism-mode', 'change', renderISM);

    // Gradients controls
    bind('agv-grad-batch', 'change', renderGradients);
    bind('agv-grad-mode', 'change', renderGradients);
    bind('agv-grad-window', 'change', renderGradients);

    // Single-cell CPM controls
    bind('agv-sc-mod', 'change', renderGeneExpr);
    bind('agv-sc-strand', 'change', renderGeneExpr);
    bind('agv-sc-search', 'input', renderGeneExpr);

    // Cell embeddings controls
    bind('agv-emb-color', 'change', renderCellEmbeddings);
    bind('agv-emb-search', 'input', renderCellEmbeddings);

    // Initial render
    populateTrackConditionFilter();
    renderOverviewChart();
    renderTrackBrowser();
    renderContactMap();
    renderSashimi();
    renderScoresTable();
    renderISM();
    renderGradients();
    renderGeneExpr();
    renderCellEmbeddings();
})();
