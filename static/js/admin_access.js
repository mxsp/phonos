/* Server Settings → Access: which group of accounts may run which model, and which models they see first.
   Plugs into the hub: Object.assign(Hub, window.HubAccess(util)). Rules live in helpers/model_access.py. */
window.HubAccess = function (util) {
    'use strict';
    const { api, esc, toast, T, $ } = util;
    // draft: the edited copy of the selected group; saved only by "Save changes".
    const st = { groups: [], models: [], users: [], sel: 'everyone', draft: null, dirty: false, loadSeq: 0 };

    const BUILTIN = {
        everyone: () => [T('hub.access.gEveryone', 'Everyone'), T('hub.access.gEveryoneHelp', 'All accounts except administrators. Rules of a role or of your own groups win over these.')],
        'role:scientist': () => [T('hub.access.gScientists', 'Scientists'), roleHelp()],
        'role:operator': () => [T('hub.access.gOperators', 'Operators'), roleHelp()],
        'role:viewer': () => [T('hub.access.gViewers', 'Viewers'), roleHelp()],
    };
    const roleHelp = () => T('hub.access.gRoleHelp', 'All accounts with this role (set under Users). Rules of your own groups win over these.');
    const SOURCES = {
        builtin: () => T('hub.access.srcBuiltin', 'Built-in'),
        selfhosted: () => T('hub.access.srcSelf', 'Self-hosted'),
        custom: () => T('hub.access.srcCustom', 'Custom model'),
    };

    const nameOf = (g) => (BUILTIN[g.id] ? BUILTIN[g.id]()[0] : g.name);
    const helpOf = (g) => (BUILTIN[g.id] ? BUILTIN[g.id]()[1] : T('hub.access.gCustomHelp', 'Rules here win over the person\'s role and over Everyone. If two groups disagree, the block wins.'));
    const group = (id) => st.groups.find((g) => g.id === id);
    const clone = (g) => JSON.parse(JSON.stringify(g));
    const ruleOf = (g, key) => (g.rules && g.rules[key]) || {};

    function summary(g) {
        const rules = Object.values(g.rules || {});
        const n = (f) => rules.filter(f).length;
        const parts = [];
        if (!g.builtin) parts.push(T('hub.access.nPeople', 'People: {n}', { n: g.members.length }));
        if (g.default === 'block') parts.push(T('hub.access.onlyN', 'only {n} allowed', { n: n((r) => r.access === 'allow') }));
        else if (n((r) => r.access === 'block')) parts.push(T('hub.access.nBlocked', '{n} blocked', { n: n((r) => r.access === 'block') }));
        if (n((r) => r.order === 'first')) parts.push(T('hub.access.nFirst', '{n} preferred', { n: n((r) => r.order === 'first') }));
        return parts.join(' · ') || T('hub.access.noRules', 'No rules');
    }

    /* ---------------- rendering ---------------- */
    function renderGroups() {
        $('ac-groups').innerHTML = st.groups.map((g) => `<li><button type="button" class="ac-group" data-ac-group="${esc(g.id)}" aria-current="${g.id === st.sel}">
            <b>${esc(nameOf(g))}</b><small>${esc(summary(g.id === st.sel && st.draft ? st.draft : g))}</small></button></li>`).join('');
    }

    function renderEditor() {
        const g = st.draft;
        $('ac-title').textContent = nameOf(g);
        $('ac-help').textContent = helpOf(g);
        $('ac-delete').hidden = !!g.builtin;
        $('ac-custom').hidden = !!g.builtin;
        if (!g.builtin) { $('ac-name').value = g.name; renderMembers(); }
        document.querySelectorAll('input[name="ac-default"]').forEach((r) => { r.checked = r.value === g.default; });
        renderModels();
        renderDirty();
    }

    function renderMembers() {
        const g = st.draft;
        const byId = new Map(st.users.map((u) => [u.id, u]));
        $('ac-members').innerHTML = g.members.map((id) => {
            const u = byId.get(id);
            const label = u ? u.username : '#' + id;
            return `<li class="ac-member">${esc(label)}${u && u.is_admin ? ` <small>${esc(T('hub.access.adminNote', 'admin, never blocked'))}</small>` : ''}<button type="button" data-ac-remove="${Number(id)}" aria-label="${esc(T('hub.access.removePerson', 'Remove {name}', { name: label }))}">×</button></li>`;
        }).join('') || `<li class="ml-muted">${esc(T('hub.access.noMembers', 'Nobody yet. Add people below.'))}</li>`;
        const rest = st.users.filter((u) => !g.members.includes(u.id) && !u.is_admin);
        $('ac-add').innerHTML = `<option value="">${esc(rest.length ? T('hub.access.addPerson', 'Add a person…') : T('hub.access.allAdded', 'No other accounts to add'))}</option>`
            + rest.map((u) => `<option value="${Number(u.id)}">${esc(u.username)}${u.name && u.name !== u.username ? ' (' + esc(u.name) + ')' : ''} · ${esc(u.role)}</option>`).join('');
        $('ac-add').disabled = !rest.length;
    }

    function shownModels() {
        const q = ($('ac-search').value || '').trim().toLowerCase();
        const all = $('ac-all').checked;
        return st.models.filter((m) => {
            const r = ruleOf(st.draft, m.key);
            if (!all && !m.installed && !r.access && !r.order) return false;  // a model with a rule always shows
            return !q || [m.name, m.key, m.category, m.owner].join(' ').toLowerCase().includes(q);
        });
    }

    function rowHtml(m) {
        const r = ruleOf(st.draft, m.key);
        const key = esc(m.key);
        const seg = [['', T('hub.access.noRule', 'No rule')], ['allow', T('hub.access.allow', 'Allow')], ['block', T('hub.access.block', 'Block')]]
            .map(([v, label]) => `<label class="ac-opt ac-opt--${v || 'none'}"><input type="radio" name="ac-a-${key}" value="${v}" data-ac-access="${key}"${(r.access || '') === v ? ' checked' : ''}><span>${esc(label)}</span></label>`).join('');
        const order = [['', T('hub.access.oNormal', 'Normal')], ['first', T('hub.access.oFirst', 'Preferred')], ['last', T('hub.access.oLast', 'Last')]]
            .map(([v, label]) => `<option value="${v}"${(r.order || '') === v ? ' selected' : ''}>${esc(label)}</option>`).join('');
        const src = m.installed ? m.sources.map((s) => (SOURCES[s] || (() => s))()).join(' · ') : T('hub.access.notInstalled', 'Not installed');
        const sub = [m.category && !m.sources.includes('custom') && m.category !== 'Built-in' ? m.category : '', src, m.owner].filter(Boolean).join(' · ');
        const blocked = (r.access || st.draft.default) === 'block';
        return `<tr class="${blocked ? 'ac-blocked' : ''}"><td class="hub-user"><b>${esc(m.name)}</b><small>${esc(sub)}</small></td>
            <td><div class="ac-seg" role="radiogroup" aria-label="${esc(T('hub.access.accessFor', 'Access to {name}', { name: m.name }))}">${seg}</div></td>
            <td><select class="form-select ac-order" data-ac-order="${key}" aria-label="${esc(T('hub.access.orderFor', 'Position of {name}', { name: m.name }))}">${order}</select></td></tr>`;
    }

    function renderModels() {
        const rows = shownModels();
        $('ac-tbody').innerHTML = rows.map(rowHtml).join('')
            || `<tr><td colspan="3" class="hub-empty">${esc(T('hub.access.noneFound', 'No model matches.'))}</td></tr>`;
        $('ac-count').textContent = T('hub.access.count', '{n} models', { n: rows.length });
    }

    function renderDirty() {
        $('ac-save').disabled = !st.dirty;
        $('ac-discard').hidden = !st.dirty;
        $('ac-state').textContent = st.dirty ? T('hub.access.unsaved', 'Unsaved changes') : '';
    }

    function changed() {
        st.dirty = true;
        renderDirty();
        renderGroups();
    }

    /* ---------------- editing ---------------- */
    function setRule(key, field, value) {
        const rule = Object.assign({}, ruleOf(st.draft, key));
        if (value) rule[field] = value; else delete rule[field];
        if (Object.keys(rule).length) st.draft.rules[key] = rule; else delete st.draft.rules[key];
    }

    function select(id) {
        st.sel = group(id) ? id : 'everyone';
        st.draft = clone(group(st.sel));
        st.dirty = false;
        renderGroups();
        renderEditor();
    }

    async function confirmLeave() {
        return !st.dirty || window.hubConfirm(T('hub.access.discardQ', 'Discard the unsaved changes to this group?'), { ok: T('hub.access.discard', 'Discard') });
    }

    function adopt(saved) {
        const i = st.groups.findIndex((g) => g.id === saved.id);
        if (i >= 0) st.groups[i] = saved; else st.groups.push(saved);
        select(saved.id);
        check();
    }

    async function save() {
        const g = st.draft;
        const body = { default: g.default, rules: g.rules };
        if (!g.builtin) Object.assign(body, { name: $('ac-name').value, members: g.members });
        $('ac-save').disabled = true;
        try {
            const res = await api('/api/admin/access/groups/' + encodeURIComponent(g.id), { method: 'PUT', body: JSON.stringify(body) });
            adopt(res.group);
            toast(T('hub.access.saved', 'Saved. The rules apply from now on.'));
        } catch (e) {
            toast(e.message, true);
            renderDirty();
        }
    }

    async function add() {
        if (!(await confirmLeave())) return;
        const name = await window.hubPrompt(T('hub.access.newName', 'Name of the new group:'), '', { ok: T('hub.access.create', 'Create') });
        if (name === null || !name.trim()) return;
        try {
            const res = await api('/api/admin/access/groups', { method: 'POST', body: JSON.stringify({ name }) });
            adopt(res.group);
        } catch (e) { toast(e.message, true); }
    }

    async function remove() {
        const g = group(st.sel);
        if (!(await window.hubConfirm(T('hub.access.deleteQ', 'Delete the group "{name}"? Its members fall back to the rules of their role and of Everyone.', { name: g.name }), { danger: true, ok: T('common.delete', 'Delete') }))) return;
        try {
            await api('/api/admin/access/groups/' + encodeURIComponent(g.id), { method: 'DELETE' });
            st.groups = st.groups.filter((x) => x.id !== g.id);
            select('everyone');
            check();
        } catch (e) { toast(e.message, true); }
    }

    /* ---------------- "what can this person run?" ---------------- */
    function renderCheckUsers() {
        const keep = $('ac-user').value;
        $('ac-user').innerHTML = `<option value="">${esc(T('hub.access.pick', 'Choose an account…'))}</option>`
            + st.users.map((u) => `<option value="${Number(u.id)}">${esc(u.username)} · ${esc(u.role)}</option>`).join('');
        $('ac-user').value = keep;
    }

    async function check() {
        const id = $('ac-user').value;
        const out = $('ac-check');
        if (!id) { out.innerHTML = ''; return; }
        const user = st.users.find((u) => u.id === Number(id));
        if (user && user.is_admin) {
            out.innerHTML = `<p class="hub-muted">${esc(T('hub.access.isAdmin', 'Administrators can always run every model.'))}</p>`;
            return;
        }
        try {
            const res = await api('/api/admin/access/check/' + id);
            if ($('ac-user').value !== id) return;  // another account was picked meanwhile
            const installed = st.models.filter((m) => m.installed && res.models[m.key]);
            const list = (title, cls, items, text) => `<div><h3 class="ac-check-h">${esc(title)} (${items.length})</h3><ul class="ac-check-list">${items.map((m) => `<li class="${cls}">${esc(m.name)}${text(res.models[m.key])}</li>`).join('') || `<li class="ml-muted">${esc(T('hub.access.none', 'None'))}</li>`}</ul></div>`;
            const why = (v) => {
                const g = st.groups.find((x) => x.name === v.group);
                return v.group ? ` <small>${esc(T('hub.access.by', 'by {name}', { name: g ? nameOf(g) : v.group }))}</small>` : '';
            };
            const rank = (m) => ({ first: 0, last: 2 }[res.models[m.key].order] ?? 1);
            const can = installed.filter((m) => res.models[m.key].allowed).sort((a, b) => rank(a) - rank(b));
            out.innerHTML = '<div class="ac-check-grid">'
                + list(T('hub.access.canRun', 'Can run'), 'ok', can, (v) => (v.order === 'first' ? ` <span class="hub-badge ok">${esc(T('hub.access.preferred', 'Preferred'))}</span>` : ''))
                + list(T('hub.access.cannotRun', 'Blocked'), 'no', installed.filter((m) => !res.models[m.key].allowed), why) + '</div>';
        } catch (e) { out.innerHTML = `<p class="hub-muted">${esc(e.message)}</p>`; }
    }

    /* ---------------- wiring ---------------- */
    function wire() {
        const panel = document.querySelector('.hub-panel[data-panel="access"]');
        if (!panel || panel.dataset.wired) return;
        panel.dataset.wired = '1';
        panel.addEventListener('click', async (e) => {
            const g = e.target.closest('[data-ac-group]');
            if (g) { if (g.dataset.acGroup !== st.sel && (await confirmLeave())) select(g.dataset.acGroup); return; }
            const rm = e.target.closest('[data-ac-remove]');
            if (rm) {
                st.draft.members = st.draft.members.filter((id) => id !== Number(rm.dataset.acRemove));
                renderMembers();
                changed();
                return;
            }
            const btn = e.target.closest('[data-ac-do]');
            if (btn) ({ add, remove, save, discard: () => select(st.sel) })[btn.dataset.acDo]();
        });
        panel.addEventListener('change', (e) => {
            const t = e.target;
            if (t.dataset.acAccess !== undefined) {
                setRule(t.dataset.acAccess, 'access', t.value);
                t.closest('tr').classList.toggle('ac-blocked', (t.value || st.draft.default) === 'block');
                changed();
            } else if (t.dataset.acOrder !== undefined) {
                setRule(t.dataset.acOrder, 'order', t.value);
                changed();
            } else if (t.name === 'ac-default') {
                st.draft.default = t.value;
                renderModels();
                changed();
            } else if (t.id === 'ac-add' && t.value) {
                st.draft.members.push(Number(t.value));
                renderMembers();
                changed();
            } else if (t.id === 'ac-bulk' && t.value) {
                const value = t.value === 'clear' ? '' : t.value;
                shownModels().forEach((m) => setRule(m.key, 'access', value));
                t.value = '';
                renderModels();
                changed();
            } else if (t.id === 'ac-all') renderModels();
            else if (t.id === 'ac-user') check();
        });
        panel.addEventListener('input', (e) => {
            if (e.target.id === 'ac-search') renderModels();
            else if (e.target.id === 'ac-name') { st.draft.name = e.target.value; changed(); }
        });
    }

    return {
        async loadAccess() {
            if (!$('ac-tbody')) return;
            wire();
            const seq = ++st.loadSeq;
            try {
                const res = await api('/api/admin/access');
                if (seq !== st.loadSeq || !$('ac-tbody')) return;
                Object.assign(st, { groups: res.groups, models: res.models, users: res.users });
                $('ac-body').hidden = false;
                renderCheckUsers();
                select(st.sel);
                $('ac-loading').hidden = true;
            } catch (e) {
                if ($('ac-loading')) $('ac-loading').textContent = e.message;
            }
        },
    };
};
