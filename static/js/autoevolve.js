/* AutoEvolve view (roadmap 62): the project's background Pandora.
 *
 * Mounted by App.setEvolveView() in the project's "AutoEvolve" tab. All data comes from
 * GET /api/agent/evolve?project=<id>; changes go through PUT /api/agent/evolve, POST .../pause, .../run and
 * .../proposals/<id>. The view polls (fast while an episode runs, slowly otherwise) only while it is on screen.
 */
(function () {
    'use strict';

    const FAST_MS = 4000;
    const SLOW_MS = 20000;
    const mounts = new Map();

    const SETTING_FIELDS = [
        ['episode_interval_h', 'Hours between episodes', 'number', { min: 0.25, max: 168, step: 0.25 }],
        ['max_episodes_per_day', 'Episodes per day', 'number', { min: 0, max: 48, step: 1 }],
        ['max_tokens_per_day', 'Tokens per day', 'number', { min: 0, max: 50000000, step: 100000 }],
        ['episode_max_min', 'Stop an episode after (min)', 'number', { min: 3, max: 120, step: 1 }],
        ['quiet_from', 'Quiet from (server time)', 'time', {}],
        ['quiet_to', 'Quiet until', 'time', {}],
        ['watch_interval_h', 'Hours between paper checks', 'number', { min: 1, max: 168, step: 1 }],
        ['watch_entities', 'Hottest entities to watch', 'number', { min: 0, max: 25, step: 1 }],
        ['watch_lookback_days', 'Look back (days)', 'number', { min: 1, max: 365, step: 1 }],
        ['watch_max_per_run', 'New papers per check', 'number', { min: 0, max: 50, step: 1 }],
        ['digest_hour', 'Digest after hour (0-23)', 'number', { min: 0, max: 23, step: 1 }],
        ['max_fail_streak', 'Pause after failed episodes', 'number', { min: 1, max: 20, step: 1 }],
    ];
    const KIND_LABEL = {
        level: 'Level', pause: 'Pause', resume: 'Resume', watch: 'Papers', episode_start: 'Episode',
        episode_end: 'Episode', proposal: 'Proposal', digest: 'Digest', timeout: 'Timeout', skip: 'Postponed',
        error: 'Error',
    };
    const TARGET_KIND_LABEL = {
        paper: 'Paper', job: 'Job', file: 'File', hypothesis: 'Hypothesis', entity: 'Entity', edge: 'Link',
    };

    function esc(value) {
        return String(value == null ? '' : value).replace(/[&<>"']/g, (c) => (
            { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
    }

    function parseUtc(text) {
        if (!text) return null;
        const d = new Date(String(text).replace(' ', 'T').replace(/Z?$/, 'Z'));
        return isNaN(d.getTime()) ? null : d;
    }

    function ago(text) {
        const d = parseUtc(text);
        if (!d) return '';
        const s = Math.round((Date.now() - d.getTime()) / 1000);
        if (s < 45) return 'just now';
        if (s < 3600) return Math.round(s / 60) + ' min ago';
        if (s < 86400) return Math.round(s / 3600) + ' h ago';
        return Math.round(s / 86400) + ' d ago';
    }

    function inFuture(text) {
        const d = parseUtc(text);
        if (!d) return '';
        const s = Math.round((d.getTime() - Date.now()) / 1000);
        if (s <= 60) return 'any minute now';
        if (s < 3600) return 'in ' + Math.round(s / 60) + ' min';
        if (s < 86400) return 'in ' + (Math.round(s / 360) / 10) + ' h';
        return 'in ' + Math.round(s / 86400) + ' d';
    }

    function num(n) {
        return Number(n || 0).toLocaleString();
    }

    async function api(method, url, body) {
        const response = await fetch(url, {
            method,
            credentials: 'same-origin',
            headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': (window.PHONOS_CONFIG && window.PHONOS_CONFIG.csrfToken) || '' },
            body: body ? JSON.stringify(body) : undefined,
        });
        let data = {};
        try { data = await response.json(); } catch (err) { data = {}; }
        if (!response.ok || data.status === 'error') {
            throw new Error(data.message || data.error || ('Request failed (' + response.status + ')'));
        }
        return data;
    }

    // ---- one mounted view ------------------------------------------------------------------------------
    class View {
        constructor(host, projectId) {
            this.host = host;
            this.projectId = Number(projectId);
            this.data = null;
            this.timer = null;
            this.active = false;
            this.busy = false;
            this.settingsOpen = false;
            this.cache = {};
            this.pendingLevel = null;      // level picked in the <select> but not saved yet (debounced)
            this.levelTimer = null;
            this.lastAnnounce = null;
            this.actionError = '';         // message of the last failed action; a poll must not wipe it
            this.sayTimer = null;
            this.host.classList.add('aev');
            this.host.innerHTML = this.shell();
            this.parts = {};
            this.host.querySelectorAll('[data-part]').forEach((el) => { this.parts[el.dataset.part] = el; });
            this.host.addEventListener('click', (ev) => this.onClick(ev));
            this.host.addEventListener('change', (ev) => this.onChange(ev));
            this.host.addEventListener('submit', (ev) => { ev.preventDefault(); this.saveSettings(); });
            this.onResize = () => {
                if (!this.host.isConnected) { window.removeEventListener('resize', this.onResize); return; }
                this.syncScrollers(this.host);
            };
            window.addEventListener('resize', this.onResize);
        }

        shell() {
            const pid = this.projectId;
            return `
<div class="aev-alert" data-part="alert" role="alert"></div>
<div class="aev-card aev-head">
  <h3 class="aev-title">Overview</h3>
  <p class="aev-status" data-part="status">Loading…</p>
  <div data-part="focus"></div>
  <span class="aev-sr" role="status" data-part="announce"></span>
  <div class="aev-controls" data-part="controls"></div>
  <form class="aev-settings" data-part="settings" hidden></form>
</div>
<div class="aev-grid">
  <div class="aev-card aev-inbox">
    <h3 id="aev-i-${pid}" class="aev-h" tabindex="-1" data-part="inbox-h">Inbox <span class="aev-count" data-part="inbox-count"></span></h3>
    <div data-part="inbox"></div>
  </div>
  <div class="aev-card">
    <h3 class="aev-h">Up next</h3>
    <div data-part="targets"></div>
  </div>
  <div class="aev-card">
    <h3 class="aev-h">Activity</h3>
    <div data-part="feed"></div>
  </div>
  <div class="aev-card">
    <h3 class="aev-h">Hottest nodes</h3>
    <div data-part="hot"></div>
  </div>
  <div class="aev-card aev-wide">
    <h3 class="aev-h">Graph changes, last 30 days</h3>
    <div data-part="timeline"></div>
  </div>
  <div class="aev-card aev-wide">
    <h3 class="aev-h">Latest digest</h3>
    <div data-part="digest"></div>
  </div>
</div>`;
        }

        // ---- polling -----------------------------------------------------------------------------------
        start() {
            this.active = true;
            clearTimeout(this.timer);
            // The tab's click handler runs before the pane is shown; let it finish, then load.
            this.timer = setTimeout(() => this.refresh(), 50);
        }

        stop() {
            this.active = false;
            clearTimeout(this.timer);
            this.timer = null;
        }

        schedule() {
            clearTimeout(this.timer);
            if (!this.active) return;
            const running = this.data && this.data.state && this.data.state.status === 'running';
            this.timer = setTimeout(() => this.refresh(), running ? FAST_MS : SLOW_MS);
        }

        async refresh(keepAlert) {
            if (!this.host.isConnected) { this.stop(); mounts.delete(this.projectId); return; }
            if (document.hidden || !this.host.offsetParent) {   // not on screen: look again soon, fetch nothing
                clearTimeout(this.timer);
                if (this.active) this.timer = setTimeout(() => this.refresh(), 1000);
                return;
            }
            try {
                this.data = await api('GET', '/api/agent/evolve?project=' + this.projectId);
                if (!keepAlert && !this.actionError) this.alert('');   // a failed GET still clears itself
                this.render();
            } catch (err) {
                this.actionError = '';      // the GET message replaces it and clears itself on the next good poll
                this.alert(err.message);
            }
            this.schedule();
        }

        alert(message) {
            const el = this.parts.alert;
            const text = message || '';
            if (el.textContent === text) return;      // the same message again must not be announced again
            el.textContent = text;        // .aev-alert:empty collapses; the live region stays in the DOM
        }

        // Success status (WCAG 4.1.3): clear, then set a moment later so the same text is announced again.
        say(text) {
            const el = this.parts.announce;
            clearTimeout(this.sayTimer);
            el.textContent = '';
            this.sayTimer = setTimeout(() => { el.textContent = text; }, 80);
        }

        // Writes a section. A re-render must not cost the user their place: focus, scroll position of the
        // two lists and open <details> are remembered before the write and put back after it.
        set(part, html) {
            if (this.cache[part] === html) return;
            this.cache[part] = html;
            const root = this.parts[part];
            const snap = this.snapshot(root);
            root.innerHTML = html;
            this.restore(root, snap);
        }

        snapshot(root) {
            const snap = { scroll: [], open: [], focus: null };
            root.querySelectorAll('.aev-scroll').forEach((el) => snap.scroll.push(el.scrollTop));
            root.querySelectorAll('details').forEach((el, i) => { if (el.open) snap.open.push(el.dataset.key || ('#' + i)); });
            const el = document.activeElement;
            if (el && el !== document.body && root.contains(el)) snap.focus = this.focusKey(root, el);
            return snap;
        }

        focusKey(root, el) {
            const d = el.dataset;
            if (d.act) {
                return { sel: '[data-act="' + d.act + '"]' + (d.id ? '[data-id="' + d.id + '"]' : '') +
                    (d.decision ? '[data-decision="' + d.decision + '"]' : '') + (d.what ? '[data-what="' + d.what + '"]' : '') };
            }
            if (d.actChange) return { sel: '[data-act-change="' + d.actChange + '"]' };
            const owner = el.matches('summary') && el.parentElement && el.parentElement.dataset.key;
            if (owner) return { sel: 'details[data-key="' + owner + '"] > summary' };
            for (const sel of ['summary', 'a.aev-chip', '.aev-scroll']) {
                if (el.matches(sel)) return { sel, i: Array.prototype.indexOf.call(root.querySelectorAll(sel), el) };
            }
            return null;
        }

        restore(root, snap) {
            root.querySelectorAll('details').forEach((el, i) => { if (snap.open.indexOf(el.dataset.key || ('#' + i)) >= 0) el.open = true; });
            root.querySelectorAll('.aev-scroll').forEach((el, i) => { if (snap.scroll[i]) el.scrollTop = snap.scroll[i]; });
            this.syncScrollers(root);
            if (snap.focus) {
                const f = snap.focus;
                const target = f.i == null ? root.querySelector(f.sel) : root.querySelectorAll(f.sel)[f.i];
                if (target) target.focus({ preventScroll: true });
            }
        }

        // A scroll box is a keyboard stop (and a named region) only while it really scrolls.
        syncScrollers(root) {
            root.querySelectorAll('.aev-scroll').forEach((el) => {
                if (el.scrollHeight > el.clientHeight + 1) {
                    el.tabIndex = 0;
                    el.setAttribute('role', 'region');
                    el.setAttribute('aria-label', el.dataset.label || '');
                } else {
                    el.removeAttribute('tabindex');
                    el.removeAttribute('role');
                    el.removeAttribute('aria-label');
                }
            });
        }

        // ---- rendering ---------------------------------------------------------------------------------
        render() {
            const d = this.data;
            this.renderStatus(d);
            this.renderFocus(d);
            this.renderControls(d);
            this.renderInbox(d);
            this.renderTargets(d);
            this.renderFeed(d);
            this.renderHot(d);
            this.renderTimeline(d);
            this.renderDigest(d);
        }

        renderFocus(d) {
            const focus = String((d.state && d.state.settings && d.state.settings.focus) || '').trim();
            if (!focus) {
                this.set('focus', '');
                return;
            }
            const edit = d.can_manage
                ? ' <button type="button" class="aev-link-btn" data-act="focus">Edit focus</button>'
                : '';
            this.set('focus', '<p class="aev-focus-bar"><span class="aev-kind">Focus</span> <span>' + esc(focus) + '</span>' + edit + '</p>');
        }

        renderStatus(d) {
            const s = d.state;
            const st = s.settings || {};
            let text;
            let tone = 'idle';
            if (s.level === 'off') {
                text = 'AutoEvolve is off. Nothing runs in the background. Choose Observe for new findings or Evolve to review earlier decisions. Both leave changes for you to approve.';
                tone = 'off';
            } else if (s.paused) {
                text = s.last_error ? s.last_error : 'Nothing runs until you resume.';
                tone = 'paused';
            } else if (s.status === 'running') {
                const r = d.running || {};
                text = 'Episode ' + s.episode + ' ' + (r.status === 'queued' ? 'is waiting to start' : 'is running') +
                    (r.events ? ' · ' + r.events + ' steps so far' : '') + '.';
                tone = 'running';
            } else {
                text = (s.episode ? 'Episode ' + s.episode + ' finished ' + (ago(s.last_episode_at) || 'earlier') + '. ' : 'No episode yet. ') +
                    (s.next_episode_at ? 'Next ' + inFuture(s.next_episode_at) + '. ' : '') +
                    'Today: ' + s.episodes_today + ' of ' + st.max_episodes_per_day + ' episodes, ' + num(s.tokens_today) + ' of ' + num(st.max_tokens_per_day) + ' tokens.';
                if (s.last_error) text += ' Last problem: ' + s.last_error;
            }
            this.set('status', '<span class="aev-pill aev-pill--' + tone + '">' + esc({ off: 'Off', paused: 'Paused', running: 'Running', idle: s.level === 'evolve' ? 'Evolve' : 'Observe' }[tone]) + '</span> ' + esc(text));
            this.announce(tone, s.episode, s.level);
        }

        // The status line itself is silent (it changes every few seconds while an episode runs). Screen readers
        // hear one short sentence, and only when the state or the episode number changes.
        announce(tone, episode, level) {
            const key = level + '|' + tone + '|' + (episode || 0);
            if (key === this.lastAnnounce) return;
            const first = this.lastAnnounce === null;
            this.lastAnnounce = key;
            if (first) return;                         // the first render is not news
            const word = { off: 'off', paused: 'paused', running: 'running', idle: level === 'evolve' ? 'reviewing previous decisions' : 'observing' }[tone];
            this.parts.announce.textContent = 'AutoEvolve: ' + word + (episode ? ', episode ' + episode : '');
        }

        renderControls(d) {
            if (!d.can_manage) {
                this.set('controls', '<p class="aev-note">Only a project owner or manager can change AutoEvolve. You can ' +
                    (d.can_write ? 'accept or reject proposals below.' : 'read what it found.') + '</p>');
                return;
            }
            if (this.pendingLevel != null) return;     // the user is still picking a level: do not touch the <select>
            const s = d.state;
            const options = d.levels.map((lv) =>
                '<option value="' + esc(lv.id) + '"' + (lv.id === s.level ? ' selected' : '') + (lv.available ? '' : ' disabled') + '>' +
                esc(lv.id.charAt(0).toUpperCase() + lv.id.slice(1)) + (lv.available ? '' : ' (coming)') + '</option>').join('');
            const info = (d.levels.find((lv) => lv.id === s.level) || {}).info || '';
            const on = s.level !== 'off';
            this.set('controls', `
<div class="aev-row">
  <label class="aev-field"><span>Level</span>
    <select data-act-change="level" aria-describedby="aev-lvl-${this.projectId}">${options}</select></label>
  ${on ? `<button type="button" class="aev-btn" data-act="pause" data-paused="${s.paused ? '0' : '1'}">${s.paused ? 'Resume' : 'Pause'}</button>
  <button type="button" class="aev-btn" data-act="run" data-what="episode"${s.status === 'running' ? ' aria-disabled="true"' : ''}>Run an episode now</button>
  <button type="button" class="aev-btn" data-act="run" data-what="watch">Check papers now</button>` : ''}
  <button type="button" class="aev-btn aev-btn--ghost" data-act="settings" aria-controls="aev-set-${this.projectId}">Settings</button>
</div>
<p class="aev-note" id="aev-lvl-${this.projectId}">${esc(info)}</p>`);
            this.renderSettings(d);
        }

        // Settings open and close without a re-render of the controls: only aria-expanded and [hidden] change.
        renderSettings(d) {
            const form = this.parts.settings;
            form.id = 'aev-set-' + this.projectId;
            form.hidden = !this.settingsOpen;
            const btn = this.parts.controls.querySelector('[data-act="settings"]');
            if (btn) btn.setAttribute('aria-expanded', this.settingsOpen ? 'true' : 'false');
            if (!this.settingsOpen || form.dataset.built === '1') return;
            const st = d.state.settings || {};
            const fields = SETTING_FIELDS.map(([key, label, type, attrs]) => {
                const a = Object.keys(attrs).map((k) => k + '="' + attrs[k] + '"').join(' ');
                const value = st[key] == null ? '' : st[key];
                return '<label class="aev-field"><span>' + esc(label) + '</span><input name="' + key + '" type="' + type + '" value="' + esc(value) + '" ' + a + '></label>';
            }).join('');
            form.innerHTML =
                '<label class="aev-field aev-field--wide"><span>Research focus (guides what AutoEvolve prioritizes each episode)</span>' +
                '<textarea name="focus" rows="2" maxlength="600" placeholder="e.g. EGFR T790M resistance mutations, compare recent docking jobs, or prioritize wet-lab validation assays">' +
                esc(st.focus || '') + '</textarea></label>' +
                fields +
                '<label class="aev-field aev-field--wide"><span>Extra search terms for new papers (comma separated)</span><input name="watch_terms" type="text" value="' + esc((st.watch_terms || []).join(', ')) + '"></label>' +
                '<div class="aev-row aev-field--wide"><button type="submit" class="aev-btn aev-btn--primary">Save settings</button>' +
                '<span class="aev-note">Budgets are enforced by the server. Watching: ' + esc((d.watch_targets || []).join(', ') || 'nothing yet') + '</span></div>';
            form.dataset.built = '1';
        }

        renderInbox(d) {
            const items = d.proposals || [];
            this.parts['inbox-count'].textContent = d.proposals_open ? '(' + d.proposals_open + ')' : '';
            if (!items.length) {
                this.set('inbox', '<p class="aev-empty">Nothing waiting. New papers and findings appear here for you to accept or reject.</p>');
                return;
            }
            this.set('inbox', '<div class="aev-scroll" data-label="Inbox, scrollable"><ul class="aev-list">' + items.map((p) => {
                const refs = ((p.payload && p.payload.refs) || []).map((r) => {
                    const m = /^PMID:(\d+)$/i.exec(r);
                    return m ? '<a class="aev-chip" href="https://pubmed.ncbi.nlm.nih.gov/' + m[1] + '/" target="_blank" rel="noopener">' + esc(r) + '<span class="aev-sr"> (opens in new tab)</span></a>'
                        : '<span class="aev-chip">' + esc(r) + '</span>';
                }).join('');
                const decide = d.can_write
                    ? '<div class="aev-row"><button type="button" class="aev-btn aev-btn--primary" data-act="decide" data-id="' + p.id + '" data-decision="accept" aria-label="Accept: ' + esc(p.title) + '">Accept</button>' +
                      '<button type="button" class="aev-btn" data-act="decide" data-id="' + p.id + '" data-decision="reject" aria-label="Reject: ' + esc(p.title) + '">Reject</button></div>'
                    : '';
                return '<li class="aev-item" data-id="' + p.id + '"><div class="aev-item-top"><span class="aev-kind">' + esc(p.kind) + '</span><span class="aev-when">' + esc(p.origin === 'watch' ? 'paper check' : 'episode') + ' · ' + esc(ago(p.at)) + '</span></div>' +
                    '<p class="aev-item-title">' + esc(p.title) + '</p>' +
                    (p.body ? '<p class="aev-item-body">' + esc(p.body) + '</p>' : '') +
                    (refs ? '<div class="aev-chips">' + refs + '</div>' : '') + decide + '</li>';
            }).join('') + '</ul></div>');
        }

        renderTargets(d) {
            const items = d.next_targets || [];
            if (!items.length) {
                this.set('targets', '<p class="aev-empty">No specific targets queued yet. The next episode will inspect project jobs, files, notes and the graph for open gaps.</p>');
                return;
            }
            this.set('targets', '<div class="aev-scroll" data-label="Upcoming targets, scrollable"><ul class="aev-list">' + items.map((t) => {
                const tags = [];
                if (t.primary) tags.push('<span class="aev-tag aev-tag--next">Next</span>');
                if (t.focus_match) tags.push('<span class="aev-tag aev-tag--focus">Focus match</span>');
                if (t.covered) tags.push('<span class="aev-tag aev-tag--done">Checked</span>');
                return '<li class="aev-target' + (t.covered ? ' aev-target--covered' : '') + '">' +
                    '<div class="aev-item-top"><span class="aev-kind">' + esc(TARGET_KIND_LABEL[t.kind] || t.kind) + '</span>' +
                    '<span class="aev-tags">' + tags.join('') + '</span></div>' +
                    '<p class="aev-item-title">' + esc(t.title) + '</p>' +
                    (t.detail ? '<p class="aev-when">' + esc(t.detail) + '</p>' : '') + '</li>';
            }).join('') + '</ul></div>');
        }

        renderFeed(d) {
            const events = d.events || [];
            if (!events.length) { this.set('feed', '<p class="aev-empty">No activity yet.</p>'); return; }
            this.set('feed', '<div class="aev-scroll" data-label="Activity, scrollable"><ul class="aev-feed">' + events.map((e) => {
                const target = e.refs && e.refs.primary_target ? ' · ' + e.refs.primary_target : '';
                return '<li class="aev-ev aev-ev--' + esc(e.kind) + '"><span class="aev-kind">' + esc(KIND_LABEL[e.kind] || e.kind) + '</span>' +
                    '<div><p class="aev-item-title">' + esc(e.title) + ' <span class="aev-when">' + esc(ago(e.at) + target) + '</span></p>' +
                    (e.body ? '<details data-key="' + esc(e.id) + '"><summary>Details</summary><p class="aev-pre">' + esc(e.body) + '</p></details>' : '') + '</div></li>';
            }).join('') + '</ul></div>');
        }

        renderHot(d) {
            const nodes = (d.graph && d.graph.hottest) || [];
            if (!nodes.length) { this.set('hot', '<p class="aev-empty">The graph has no activity yet. Nodes warm up when jobs, chats or episodes touch them and cool down over about three days.</p>'); return; }
            this.set('hot', '<ul class="aev-hot">' + nodes.map((n) => {
                const real = Math.max(0, Math.min(100, Math.round((n.heat || 0) * 100)));
                const pct = Math.max(2, real);      // the bar stays visible at 0 %; the number does not lie
                return '<li><div class="aev-hot-top"><span class="aev-hot-name">' + esc(n.name) + '</span><span class="aev-when">' + esc(n.label || '') +
                    (n.proposed ? ' · proposed' : '') + ' · heat ' + real + ' % · ' + (n.touches || 0) + '× · ' + esc(ago(n.last_touched_at)) + '</span></div>' +
                    '<div class="aev-bar" role="meter" aria-valuemin="0" aria-valuemax="100" aria-valuenow="' + real + '" aria-valuetext="' + real + ' %" aria-label="Heat of ' + esc(n.name) + '"><span style="width:' + pct + '%"></span></div></li>';
            }).join('') + '</ul>');
        }

        renderTimeline(d) {
            const days = (d.graph && d.graph.timeline) || [];
            const max = Math.max(1, ...days.map((x) => x.changes));
            const total = days.reduce((a, x) => a + x.changes, 0);
            const evolve = days.reduce((a, x) => a + x.evolve, 0);
            if (!total) { this.set('timeline', '<p class="aev-empty">No changes to the graph in the last 30 days.</p>'); return; }
            const bars = days.map((x) => {
                const h = Math.round((x.changes / max) * 100);
                const eh = x.changes ? Math.round((x.evolve / x.changes) * h) : 0;
                return '<span class="aev-day" title="' + esc(x.day) + ': ' + x.changes + ' changes, ' + x.evolve + ' by AutoEvolve"><i class="aev-day-all" style="height:' + h + '%"></i><i class="aev-day-evo" style="height:' + eh + '%"></i></span>';
            }).join('');
            const rows = days.map((x) => '<tr><th scope="row">' + esc(x.day) + '</th><td>' + num(x.changes) + '</td><td>' + num(x.evolve) + '</td></tr>').join('');
            this.set('timeline', '<div class="aev-chart" role="img" aria-label="Graph changes per day over the last 30 days: ' + total + ' in total, ' + evolve + ' by AutoEvolve.">' + bars + '</div>' +
                '<p class="aev-note"><span class="aev-key aev-key--all"></span>All changes (' + num(total) + ') <span class="aev-key aev-key--evo"></span>by AutoEvolve (' + num(evolve) + ')</p>' +
                '<details class="aev-data"><summary>Show daily numbers</summary><table class="aev-table"><caption class="aev-sr">Graph changes per day, last 30 days</caption>' +
                '<thead><tr><th scope="col">Day</th><th scope="col">All changes</th><th scope="col">By AutoEvolve</th></tr></thead><tbody>' + rows + '</tbody></table></details>');
        }

        renderDigest(d) {
            const g = d.digest;
            if (!g) { this.set('digest', '<p class="aev-empty">No digest yet. One is written each day after the digest hour, once AutoEvolve has run.</p>'); return; }
            this.set('digest', '<p class="aev-item-title">' + esc(g.title) + ' <span class="aev-when">' + esc(ago(g.at)) + '</span></p><p class="aev-pre">' + esc(g.body) + '</p>');
        }

        // ---- actions -----------------------------------------------------------------------------------
        // While a request runs the controls are not re-rendered (that would drop the keyboard focus): the host
        // gets is-busy / aria-busy, and onClick ignores repeats. `after` returns the element to focus once the
        // action has succeeded and the view is fresh.
        async act(fn, after, success) {
            if (this.busy) return;
            this.busy = true;
            this.actionError = '';
            this.host.classList.add('is-busy');
            this.host.setAttribute('aria-busy', 'true');
            this.alert('');
            let ok = false;
            try {
                await fn();
                ok = true;
            } catch (err) {
                this.actionError = err.message || 'Request failed';   // shown below, once aria-busy is gone
            } finally {
                this.busy = false;
                this.host.classList.remove('is-busy');
                this.host.removeAttribute('aria-busy');
                if (!ok) this.alert(this.actionError);   // announced: the host is no longer busy
                await this.refresh(!ok);                 // a failed action keeps its error on screen (also across polls)
            }
            if (ok && success) this.say(success);
            if (ok && after) {
                const el = after();
                if (el) el.focus();
            }
        }

        onClick(ev) {
            const btn = ev.target.closest('[data-act]');
            if (!btn || btn.getAttribute('aria-disabled') === 'true') return;
            const pid = this.projectId;
            if (this.busy && btn.dataset.act !== 'settings' && btn.dataset.act !== 'focus') return;
            switch (btn.dataset.act) {
                case 'settings':
                    this.settingsOpen = !this.settingsOpen;
                    this.parts.settings.dataset.built = '';
                    this.renderSettings(this.data);
                    break;
                case 'focus': {
                    this.settingsOpen = true;
                    this.parts.settings.dataset.built = '';
                    this.renderSettings(this.data);
                    const box = this.parts.settings.querySelector('textarea[name="focus"]');
                    if (box) box.focus();
                    break;
                }
                case 'pause':
                    this.act(() => api('POST', '/api/agent/evolve/pause', { project_id: pid, paused: btn.dataset.paused === '1' }));
                    break;
                case 'run':
                    this.act(() => api('POST', '/api/agent/evolve/run', { project_id: pid, what: btn.dataset.what }), null,
                        btn.dataset.what === 'watch' ? 'Paper check started' : '');
                    break;
                case 'decide': {
                    const next = btn.closest('li') && btn.closest('li').nextElementSibling;
                    const nextId = next ? next.dataset.id : null;
                    this.act(async () => {
                        await api('POST', '/api/agent/evolve/proposals/' + btn.dataset.id, { project_id: pid, decision: btn.dataset.decision });
                        document.dispatchEvent(new CustomEvent('phonos-graph-changed', { detail: { projectId: pid } }));
                    }, () => (nextId && this.parts.inbox.querySelector('[data-act="decide"][data-decision="accept"][data-id="' + nextId + '"]')) || this.parts['inbox-h'],
                    btn.dataset.decision === 'accept' ? 'Proposal accepted' : 'Proposal rejected');
                    break;
                }
                default:
            }
        }

        // The <select> fires "change" on every arrow key. Saving each step would flip the level several times
        // (and run side effects), so only the value the user settles on, 600 ms after the last key, is sent.
        onChange(ev) {
            const el = ev.target.closest('[data-act-change="level"]');
            if (!el) return;
            this.pendingLevel = el.value;
            clearTimeout(this.levelTimer);
            this.levelTimer = setTimeout(() => this.saveLevel(), 600);
        }

        saveLevel() {
            if (this.pendingLevel == null) return;
            if (this.busy) { this.levelTimer = setTimeout(() => this.saveLevel(), 300); return; }
            const level = this.pendingLevel;
            this.act(() => api('PUT', '/api/agent/evolve', { project_id: this.projectId, level })).then(() => {
                if (this.pendingLevel === level) {
                    this.pendingLevel = null;
                    this.cache.controls = null;          // show the saved level again (also when the save failed)
                    if (this.data) this.renderControls(this.data);
                }
            });
        }

        saveSettings() {
            const form = this.parts.settings;
            const settings = {};
            new FormData(form).forEach((value, key) => { settings[key] = value; });
            this.act(async () => {
                const out = await api('PUT', '/api/agent/evolve', { project_id: this.projectId, settings });
                this.data = Object.assign({}, this.data, { state: out.state });
                this.parts.settings.dataset.built = '';
                this.settingsOpen = false;
            }, () => {
                this.renderSettings(this.data);          // hides the form, sets aria-expanded back
                return this.parts.controls.querySelector('[data-act="settings"]');
            }, 'Settings saved');
        }
    }

    // ---- public API ------------------------------------------------------------------------------------
    window.AutoEvolveView = {
        mount(host, projectId) {
            const id = Number(projectId);
            const existing = mounts.get(id);
            if (existing && existing.host === host && host.isConnected) { existing.start(); return existing; }
            if (existing) existing.stop();
            const view = new View(host, id);
            mounts.set(id, view);
            view.start();
            return view;
        },
        activate(projectId) { const v = mounts.get(Number(projectId)); if (v) v.start(); },
        deactivate(projectId) { const v = mounts.get(Number(projectId)); if (v) v.stop(); },
    };
}());
