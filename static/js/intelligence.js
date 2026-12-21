/* Phase 5 — Pandora Intelligence Hub UI: persistent project memory, evidence-linked claims,
   automatic experiment summaries, cross-experiment comparison, statistical assistant,
   auto chart generation, data-quality & contradiction detection, reproducibility checks,
   research report generation, and unified activity/approval history. */
(function (global) {
    'use strict';

    const esc = (v) => String(v ?? '').replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;').replaceAll('"', '&quot;');
    const ep = (pid, path) => `/api/projects/${encodeURIComponent(pid)}/intelligence${path}`;

    let root = null;
    let projects = [];
    let projectId = '';
    let activeTab = 'overview';
    let overviewData = null;
    let researchRecords = [];
    let workbenchRecords = [];
    let lastStats = null;
    let lastCompare = null;
    let lastChart = null;
    let lastReport = null;
    let activityFilter = '';

    async function fetchAll() {
        if (!projectId) { overviewData = null; return; }
        const [ov, resRecs, wbRecs] = await Promise.all([
            global.API.get(ep(projectId, '/overview'), { skipCache: true }),
            global.API.get(`/api/projects/${encodeURIComponent(projectId)}/research`, { skipCache: true }).catch(() => ({ records: [] })),
            global.API.get(`/api/projects/${encodeURIComponent(projectId)}/workbenches`, { skipCache: true }).catch(() => ({ records: [] })),
        ]);
        overviewData = ov;
        researchRecords = resRecs?.records || [];
        workbenchRecords = wbRecs?.records || [];
    }

    function downloadText(text, filename, mime = 'text/markdown;charset=utf-8') {
        const a = document.createElement('a');
        a.href = URL.createObjectURL(new Blob([text], { type: mime }));
        a.download = filename;
        a.click();
        setTimeout(() => URL.revokeObjectURL(a.href), 8000);
    }

    function renderOverview() {
        const ov = overviewData;
        if (!ov) return '<div class="pi-panel"><p>Select a project to inspect Pandora Intelligence.</p></div>';
        const q = ov.quality || { quality_score: 100, issue_count: 0, issues: [] };
        const r = ov.reproducibility || { reproducibility_score: 100, passed: 0, total: 0, checks: [] };
        const c = ov.contradictions || { contradiction_count: 0, contradictions: [] };
        const ex = ov.experiments || { count: 0, experiments: [] };
        const mems = ov.memory || [];

        const scoreClass = (s) => (s >= 80 ? 'pi-pill--pass' : (s >= 55 ? 'pi-pill--warn' : 'pi-pill--high'));
        return `
            <div class="pi-kpis">
                <div class="pi-kpi"><span>Data Quality</span><strong>${q.quality_score}/100</strong></div>
                <div class="pi-kpi"><span>Reproducibility</span><strong>${r.reproducibility_score}/100</strong></div>
                <div class="pi-kpi"><span>Contradictions</span><strong>${c.contradiction_count}</strong></div>
                <div class="pi-kpi"><span>Experiments</span><strong>${ex.count}</strong></div>
                <div class="pi-kpi"><span>Memory &amp; Claims</span><strong>${mems.length}</strong></div>
            </div>
            <div class="pi-grid-2">
                <div class="pi-panel">
                    <div class="pi-item-head"><strong>Automatic Experiment Summaries</strong><span class="pi-pill pi-pill--info">${ex.count}</span></div>
                    <div class="pi-list">
                        ${ex.experiments.length ? ex.experiments.map((e) => `
                            <div class="pi-item">
                                <div class="pi-item-head"><strong>${esc(e.title)}</strong><span class="pi-pill">${esc(e.state)} · rev ${e.revision}</span></div>
                                <p>${esc(e.summary_text)}</p>
                            </div>`).join('') : '<small style="color:var(--wb-dim)">No registered experiments in this project yet. Add one in Project → Research.</small>'}
                    </div>
                </div>
                <div class="pi-panel">
                    <div class="pi-item-head"><strong>Reproducibility Checklist</strong><span class="pi-pill ${scoreClass(r.reproducibility_score)}">${r.passed}/${r.total} passed</span></div>
                    <div class="pi-list">
                        ${(r.checks || []).map((chk) => `
                            <div class="pi-item">
                                <div class="pi-item-head"><strong>${esc(chk.check)}</strong><span class="pi-pill ${chk.passed ? 'pi-pill--pass' : 'pi-pill--warn'}">${chk.passed ? 'Pass' : 'Action needed'}</span></div>
                                <small>${esc(chk.detail)}</small>
                            </div>`).join('')}
                    </div>
                </div>
            </div>
            <div class="pi-grid-2">
                <div class="pi-panel">
                    <div class="pi-item-head"><strong>Contradiction Detection</strong><span class="pi-pill ${c.contradiction_count ? 'pi-pill--high' : 'pi-pill--pass'}">${c.contradiction_count} flagged</span></div>
                    <div class="pi-list">
                        ${c.contradictions.length ? c.contradictions.map((it) => `
                            <div class="pi-item">
                                <div class="pi-item-head"><strong>${esc(it.claim || it.title || it.type)}</strong><span class="pi-pill pi-pill--high">${esc(it.severity)}</span></div>
                                <p>${esc(it.explanation)}</p>
                            </div>`).join('') : '<small style="color:var(--wb-dim)">No contradictions detected across project claims and findings.</small>'}
                    </div>
                </div>
                <div class="pi-panel">
                    <div class="pi-item-head"><strong>Data-Quality &amp; Inconsistency Audit</strong><span class="pi-pill ${scoreClass(q.quality_score)}">${q.issue_count} issue(s)</span></div>
                    <div class="pi-list">
                        ${q.issues.length ? q.issues.map((iss) => `
                            <div class="pi-item">
                                <div class="pi-item-head"><strong>${esc(iss.title)}</strong><span class="pi-pill ${iss.severity === 'high' ? 'pi-pill--high' : 'pi-pill--warn'}">${esc(iss.severity)} · ${esc(iss.code)}</span></div>
                                <p>${esc(iss.message)}</p>
                            </div>`).join('') : '<small style="color:var(--wb-dim)">No data-quality or provenance issues detected.</small>'}
                    </div>
                </div>
            </div>`;
    }

    function renderMemoryTab() {
        const ov = overviewData || {};
        const items = ov.memory || [];
        const linkOptions = [
            ...researchRecords.map((r) => ({ ref: `${r.kind}:${r.id}`, label: `${r.kind} · ${r.title}` })),
            ...workbenchRecords.map((w) => ({ ref: `workbench:${w.id}`, label: `${w.workbench} · ${w.title}` })),
        ];
        return `
            ${ov.writable ? `
            <div class="pi-panel">
                <strong>Add Project Scientific Memory or Evidence-Linked Claim</strong>
                <div class="pi-controls">
                    <select id="pi-mem-kind">${(ov.memory_kinds || ['finding', 'claim', 'protocol_note', 'constraint', 'decision']).map((k) => `<option value="${esc(k)}">${esc(k)}</option>`).join('')}</select>
                    <select id="pi-mem-stance">
                        <option value="supports">supports</option>
                        <option value="refutes">refutes</option>
                        <option value="inconclusive">inconclusive</option>
                    </select>
                    <input id="pi-mem-conf" type="number" min="0" max="1" step="0.05" value="0.85" placeholder="Confidence" style="width:92px" title="Confidence (0–1)">
                    <input id="pi-mem-title" type="text" placeholder="Title or scientific claim…" style="flex:1;min-width:220px">
                </div>
                <textarea id="pi-mem-content" rows="2" placeholder="Details, quantitative evidence, rationale or protocol note…"></textarea>
                <div class="pi-controls">
                    <input id="pi-mem-tags" type="text" placeholder="Tags (comma-separated)" style="min-width:190px">
                    <select id="pi-mem-link" style="min-width:210px">
                        <option value="">Link project record (optional)</option>
                        ${linkOptions.map((o) => `<option value="${esc(o.ref)}">${esc(o.label)}</option>`).join('')}
                    </select>
                    <button type="button" class="pi-btn pi-btn--primary" id="pi-mem-save">Save Memory / Claim</button>
                </div>
            </div>` : ''}
            <div class="pi-panel">
                <div class="pi-item-head"><strong>Persistent Project Scientific Memory (${items.length})</strong></div>
                <div class="pi-list">
                    ${items.length ? items.map((m) => `
                        <div class="pi-item">
                            <div class="pi-item-head">
                                <strong>${esc(m.title)}</strong>
                                <div class="pi-actions">
                                    <span class="pi-pill pi-pill--info">${esc(m.kind)}</span>
                                    ${m.stance ? `<span class="pi-pill ${m.stance === 'refutes' ? 'pi-pill--high' : 'pi-pill--pass'}">${esc(m.stance)}</span>` : ''}
                                    ${m.confidence != null ? `<span class="pi-pill">conf ${m.confidence}</span>` : ''}
                                    <span class="pi-pill">rev ${m.revision}</span>
                                </div>
                            </div>
                            ${m.content ? `<p>${esc(m.content)}</p>` : ''}
                            <small>${esc(m.author || 'User')} · ${esc(m.saved || '')}${m.links?.length ? ' · refs: ' + esc(m.links.join(', ')) : ''}</small>
                        </div>`).join('') : '<small style="color:var(--wb-dim)">No project scientific memory entries saved yet.</small>'}
                </div>
            </div>`;
    }

    function renderStatsAndCompareTab() {
        const tabularOptions = [
            ...researchRecords.filter((r) => r.kind === 'analysis').map((r) => ({ id: r.id, label: `Analysis · ${r.title}` })),
            ...workbenchRecords.map((w) => ({ id: w.id, label: `Workbench (${w.workbench}) · ${w.title}` })),
        ];
        const compOptions = [
            ...researchRecords.filter((r) => r.kind === 'experiment' || r.kind === 'analysis').map((r) => ({ id: r.id, label: `${r.kind} · ${r.title}` })),
        ];
        return `
            <div class="pi-grid-2">
                <div class="pi-panel">
                    <strong>Statistical Analysis Assistant</strong>
                    <div class="pi-controls">
                        <select id="pi-st-rec" style="flex:1;min-width:180px">
                            ${tabularOptions.length ? tabularOptions.map((o) => `<option value="${esc(o.id)}">${esc(o.label)}</option>`).join('') : '<option value="">Save an Analysis or Workbench record first</option>'}
                        </select>
                        <select id="pi-st-test">
                            <option value="descriptive">Descriptive + 95% CI + Shapiro-Wilk</option>
                            <option value="ttest">Welch t-test + Cohen's d</option>
                            <option value="mannwhitney">Mann-Whitney U</option>
                            <option value="anova">One-way ANOVA</option>
                            <option value="correlation">Pearson &amp; Spearman Correlation</option>
                        </select>
                    </div>
                    <div class="pi-controls">
                        <input id="pi-st-col" type="text" value="" placeholder="Column (auto: first numeric)" style="width:185px">
                        <input id="pi-st-col2" type="text" placeholder="Group or 2nd column (optional)" style="flex:1;min-width:160px">
                        <button type="button" class="pi-btn pi-btn--primary" id="pi-st-run" ${tabularOptions.length ? '' : 'disabled'}>Run Test</button>
                    </div>
                    ${lastStats ? `<div class="pi-item"><strong>${esc(lastStats.interpretation)}</strong><pre class="pi-report-box" style="max-height:180px">${esc(JSON.stringify(lastStats.result || lastStats.statistics, null, 2))}</pre></div>` : ''}
                </div>
                <div class="pi-panel">
                    <strong>Automatic Chart &amp; Figure Generation</strong>
                    <div class="pi-controls">
                        <select id="pi-ch-rec" style="flex:1;min-width:180px">
                            ${tabularOptions.length ? tabularOptions.map((o) => `<option value="${esc(o.id)}">${esc(o.label)}</option>`).join('') : '<option value="">Save an Analysis or Workbench record first</option>'}
                        </select>
                        <select id="pi-ch-type">
                            <option value="line">Line</option>
                            <option value="scatter">Scatter</option>
                            <option value="bar">Bar</option>
                        </select>
                        <button type="button" class="pi-btn pi-btn--primary" id="pi-ch-run" ${tabularOptions.length ? '' : 'disabled'}>Generate Figure</button>
                    </div>
                    ${lastChart ? `<div class="pi-svg-preview">${lastChart.svg}</div><div class="pi-actions"><button type="button" class="pi-btn" id="pi-ch-dl">Download SVG</button></div>` : '<small style="color:var(--wb-dim)">Generate a publication SVG figure directly from any saved analysis or workbench table.</small>'}
                </div>
            </div>
            <div class="pi-panel">
                <strong>Cross-Experiment Comparison</strong>
                <div class="pi-controls">
                    <select id="pi-cmp-a" style="flex:1;min-width:180px">${compOptions.length ? compOptions.map((o) => `<option value="${esc(o.id)}">${esc(o.label)}</option>`).join('') : '<option value="">Need ≥ 2 experiments or analyses</option>'}</select>
                    <select id="pi-cmp-b" style="flex:1;min-width:180px">${compOptions.length ? compOptions.map((o, i) => `<option value="${esc(o.id)}" ${i === 1 ? 'selected' : ''}>${esc(o.label)}</option>`).join('') : '<option value="">—</option>'}</select>
                    <button type="button" class="pi-btn pi-btn--primary" id="pi-cmp-run" ${compOptions.length >= 2 ? '' : 'disabled'}>Compare</button>
                </div>
                ${lastCompare ? `<pre class="pi-report-box" style="max-height:220px">${esc(JSON.stringify(lastCompare, null, 2))}</pre>` : ''}
            </div>`;
    }

    function renderReportTab() {
        return `
            <div class="pi-panel">
                <div class="pi-controls">
                    <input id="pi-rep-title" type="text" placeholder="Optional custom report title…" style="flex:1;min-width:220px">
                    <button type="button" class="pi-btn pi-btn--primary" id="pi-rep-run">Generate Research Report</button>
                    ${lastReport ? '<button type="button" class="pi-btn" id="pi-rep-dl">Download Markdown</button>' : ''}
                </div>
                ${lastReport ? `<div class="pi-report-box">${esc(lastReport.markdown)}</div>` : '<small style="color:var(--wb-dim)">Synthesizes project experiments, evidence-linked claims, scientific memory, workbench metrics, contradictions, data quality, and reproducibility checks into a single citable Markdown report.</small>'}
            </div>`;
    }

    function renderActivityTab() {
        const events = (overviewData?.activity || []).filter((e) => !activityFilter || e.category === activityFilter);
        return `
            <div class="pi-panel">
                <div class="pi-controls">
                    <strong>Unified Activity &amp; Approval History</strong>
                    <select id="pi-act-filter" style="margin-left:auto">
                        ${['', 'registry', 'workbench', 'memory', 'claim', 'intelligence', 'approval'].map((c) => `<option value="${c}" ${c === activityFilter ? 'selected' : ''}>${c || 'All categories'}</option>`).join('')}
                    </select>
                </div>
                <div class="pi-table-wrap">
                    <table>
                        <thead><tr><th>Time</th><th>Category</th><th>Action</th><th>Status</th><th>Actor</th><th>Title</th></tr></thead>
                        <tbody>
                            ${events.length ? events.map((e) => `
                                <tr>
                                    <td>${esc(e.timestamp)}</td>
                                    <td><span class="pi-pill pi-pill--info">${esc(e.category)}</span></td>
                                    <td>${esc(e.action)}</td>
                                    <td><span class="pi-pill">${esc(e.status)}</span></td>
                                    <td>${esc(e.actor)}</td>
                                    <td>${esc(e.title)}</td>
                                </tr>`).join('') : '<tr><td colspan="6" style="color:var(--wb-dim)">No project activity logged yet.</td></tr>'}
                        </tbody>
                    </table>
                </div>
            </div>`;
    }

    function renderBody() {
        const host = root?.querySelector('#pi-body');
        if (!host) return;
        if (activeTab === 'overview') host.innerHTML = renderOverview();
        else if (activeTab === 'memory') host.innerHTML = renderMemoryTab();
        else if (activeTab === 'stats') host.innerHTML = renderStatsAndCompareTab();
        else if (activeTab === 'report') host.innerHTML = renderReportTab();
        else host.innerHTML = renderActivityTab();

        // Bind tab-specific handlers
        const saveBtn = host.querySelector('#pi-mem-save');
        if (saveBtn) {
            saveBtn.onclick = async () => {
                const title = host.querySelector('#pi-mem-title').value.trim();
                if (!title) return global.Toast?.warning('Enter a title or claim.');
                const kind = host.querySelector('#pi-mem-kind').value;
                const stance = host.querySelector('#pi-mem-stance').value;
                const conf = host.querySelector('#pi-mem-conf').value;
                const content = host.querySelector('#pi-mem-content').value.trim();
                const tags = host.querySelector('#pi-mem-tags').value.split(',').map((s) => s.trim()).filter(Boolean);
                const link = host.querySelector('#pi-mem-link').value;
                try {
                    await global.API.post(ep(projectId, '/memory'), {
                        kind,
                        title,
                        claim: kind === 'claim' ? title : '',
                        stance: kind === 'claim' ? stance : '',
                        confidence: conf ? Number(conf) : null,
                        content,
                        tags,
                        links: link ? [link] : [],
                    });
                    global.Toast?.success('Saved to project scientific memory.');
                    await fetchAll();
                    renderBody();
                } catch (err) {
                    global.Toast?.error(err.message || 'Could not save memory.');
                }
            };
        }

        const stBtn = host.querySelector('#pi-st-run');
        if (stBtn) {
            stBtn.onclick = async () => {
                const rec = host.querySelector('#pi-st-rec').value;
                const testType = host.querySelector('#pi-st-test').value;
                const col = host.querySelector('#pi-st-col').value.trim() || 'auto';
                const col2 = host.querySelector('#pi-st-col2').value.trim() || null;
                const payload = { record_id: rec, test_type: testType, column: col };
                if (col2) {
                    if (testType === 'correlation') payload.second_column = col2;
                    else payload.group_column = col2;
                }
                try {
                    lastStats = await global.API.post(ep(projectId, '/stats'), payload);
                    renderBody();
                } catch (err) {
                    global.Toast?.error(err.message || 'Statistical test failed.');
                }
            };
        }

        const chBtn = host.querySelector('#pi-ch-run');
        if (chBtn) {
            chBtn.onclick = async () => {
                try {
                    lastChart = await global.API.post(ep(projectId, '/chart'), {
                        record_id: host.querySelector('#pi-ch-rec').value,
                        chart_type: host.querySelector('#pi-ch-type').value,
                    });
                    renderBody();
                } catch (err) {
                    global.Toast?.error(err.message || 'Chart generation failed.');
                }
            };
        }
        const chDl = host.querySelector('#pi-ch-dl');
        if (chDl && lastChart) chDl.onclick = () => downloadText(lastChart.svg, 'phonos-figure.svg', 'image/svg+xml');

        const cmpBtn = host.querySelector('#pi-cmp-run');
        if (cmpBtn) {
            cmpBtn.onclick = async () => {
                try {
                    lastCompare = await global.API.post(ep(projectId, '/compare'), {
                        record_ids: [host.querySelector('#pi-cmp-a').value, host.querySelector('#pi-cmp-b').value],
                    });
                    renderBody();
                } catch (err) {
                    global.Toast?.error(err.message || 'Comparison failed.');
                }
            };
        }

        const repBtn = host.querySelector('#pi-rep-run');
        if (repBtn) {
            repBtn.onclick = async () => {
                try {
                    lastReport = await global.API.post(ep(projectId, '/report'), {
                        title: host.querySelector('#pi-rep-title').value.trim() || undefined,
                    });
                    await fetchAll();
                    renderBody();
                } catch (err) {
                    global.Toast?.error(err.message || 'Report generation failed.');
                }
            };
        }
        const repDl = host.querySelector('#pi-rep-dl');
        if (repDl && lastReport) repDl.onclick = () => downloadText(lastReport.markdown, 'phonos-intelligence-report.md');

        const actSel = host.querySelector('#pi-act-filter');
        if (actSel) actSel.onchange = (e) => { activityFilter = e.target.value; renderBody(); };
    }

    function renderShell() {
        if (!root) return;
        const tabs = [
            ['overview', 'Overview & Audits'],
            ['memory', 'Memory & Claims'],
            ['stats', 'Compare, Stats & Figures'],
            ['report', 'Research Report'],
            ['activity', 'Activity & Approvals'],
        ];
        root.innerHTML = `
            <header class="pi-head">
                <div>
                    <h2>Pandora Intelligence</h2>
                    <p>Persistent scientific memory, evidence-linked claims, contradiction &amp; reproducibility audits, statistical assistant and unified history</p>
                </div>
                <div class="pi-actions">
                    <label style="display:inline-flex;align-items:center;gap:6px;font-size:12px;color:var(--wb-muted)">
                        Project
                        <select id="pi-project-select">
                            ${projects.length ? projects.map((p) => `<option value="${p.id}" ${String(p.id) === projectId ? 'selected' : ''}>${esc(p.name)}</option>`).join('') : '<option value="">No project</option>'}
                        </select>
                    </label>
                    <button type="button" class="pi-btn" id="pi-refresh">Refresh</button>
                    <button type="button" class="pi-btn" id="pi-open-wb">Workbenches ↗</button>
                </div>
            </header>
            <div class="pi-tabs" role="tablist" aria-label="Pandora Intelligence sections">
                ${tabs.map(([id, label]) => `<button type="button" class="pi-tab" role="tab" data-pi-tab="${id}" aria-selected="${id === activeTab}">${label}</button>`).join('')}
            </div>
            <div id="pi-body"></div>`;

        root.querySelector('#pi-project-select').onchange = async (e) => {
            projectId = e.target.value;
            lastStats = lastCompare = lastChart = lastReport = null;
            await fetchAll();
            renderBody();
        };
        root.querySelector('#pi-refresh').onclick = async () => { await fetchAll(); renderBody(); };
        root.querySelector('#pi-open-wb').onclick = () => global.Views?.load('workbenches');
        root.querySelectorAll('[data-pi-tab]').forEach((b) => {
            b.onclick = () => {
                activeTab = b.dataset.piTab;
                root.querySelectorAll('[data-pi-tab]').forEach((x) => x.setAttribute('aria-selected', String(x.dataset.piTab === activeTab)));
                renderBody();
            };
        });
        renderBody();
    }

    global.PhonosIntelligence = {
        async mount(host, opts = {}) {
            if (opts.projectId) projectId = String(opts.projectId);
            if (opts.tab) activeTab = opts.tab;
            root = document.createElement('div');
            root.className = 'pi-suite';
            host.replaceChildren(root);
            try {
                const list = await global.API.get('/api/projects', { skipCache: true });
                projects = Array.isArray(list) ? list : (list?.projects || []);
                if (!projectId && projects.length) projectId = String(projects[0].id);
                await fetchAll();
            } catch (_) {
                projects = [];
            }
            renderShell();
        },
        unmount() { root = null; },
    };
})(globalThis);
