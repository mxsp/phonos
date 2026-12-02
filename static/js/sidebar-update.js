/*
 * Sidebar update button (pattern from mxsp/gimel's SidebarUpdateButton).
 *
 * Checks GitHub Releases through /api/updates/status. The button appears in the
 * sidebar footer only while a newer release exists; it opens a dialog with the
 * version change, install kind, release notes and — for admins — "Update & restart",
 * which installs the verified release, waits for the server to come back and reloads.
 * It also fills the footer's version label (#sidebar-version).
 */
(function () {
    'use strict';

    const CHECK_EVERY_MS = 6 * 60 * 60 * 1000; // re-check every 6 h while the tab is open
    const KIND_LABEL = {
        binary: 'Standalone binary',
        docker: 'Docker container',
        git: 'Git checkout',
        package: 'Python package',
    };

    const cfg = () => window.PHONOS_CONFIG || {};
    const isAdmin = () => Boolean(cfg().isAdmin);
    const esc = (s) => String(s == null ? '' : s).replace(/[&<>"']/g, (c) => ({
        '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
    }[c]));

    let info = null;
    let checking = false;
    let applying = false;
    let restarting = false;
    let result = null;
    let pollTimer = null;

    async function getJSON(url, opts) {
        const res = await fetch(url, Object.assign({
            credentials: 'same-origin',
            cache: 'no-store',
            headers: {
                'Content-Type': 'application/json',
                'X-CSRF-Token': cfg().csrfToken || '',
            },
        }, opts || {}));
        let data = null;
        try { data = await res.json(); } catch (e) { /* non-JSON */ }
        if (!res.ok) throw new Error((data && (data.message || data.error)) || ('HTTP ' + res.status));
        return data;
    }

    function toast(msg, isError) {
        const T = window.Toast;
        if (T && typeof T[isError ? 'error' : 'success'] === 'function') T[isError ? 'error' : 'success'](msg);
    }

    /* ---------- footer button + version label ---------- */
    function renderButton() {
        const versionEl = document.getElementById('sidebar-version');
        if (versionEl && info && info.current_version) versionEl.textContent = 'v' + String(info.current_version).replace(/^v/, '');

        const slot = document.getElementById('sidebar-update-slot');
        if (!slot) return;
        const hasUpdate = Boolean(info && info.update_available);
        slot.hidden = !hasUpdate;
        if (!hasUpdate) { slot.innerHTML = ''; return; }
        const tag = esc(info.latest_tag || '');
        slot.innerHTML = `
            <button type="button" class="sidebar-update-btn" title="New Phonos release available: ${tag}">
                <svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true">
                    <path d="M20 16.6A5 5 0 0 0 18 7h-1.3A8 8 0 1 0 4 15.3"/><polyline points="8 17 12 21 16 17"/><line x1="12" y1="12" x2="12" y2="21"/>
                </svg>
                <span class="sidebar-update-label">Update ${tag}</span>
                <span class="sidebar-update-dot" aria-label="Update available"></span>
            </button>`;
        slot.querySelector('button').addEventListener('click', openDialog);
    }

    async function check(force) {
        if (checking) return;
        checking = true;
        renderDialog();
        try {
            info = await getJSON('/api/updates/status' + (force && isAdmin() ? '?force=true' : ''));
        } catch (e) {
            if (force) toast(e.message || 'Update check failed.', true);
        } finally {
            checking = false;
            renderButton();
            renderDialog();
        }
    }

    /* ---------- dialog ---------- */
    function dialogEl() {
        let el = document.getElementById('sidebar-update-dialog');
        if (el) return el;
        el = document.createElement('div');
        el.id = 'sidebar-update-dialog';
        el.className = 'supd-backdrop';
        el.hidden = true;
        el.setAttribute('role', 'dialog');
        el.setAttribute('aria-modal', 'true');
        el.setAttribute('aria-labelledby', 'supd-title');
        el.addEventListener('click', (e) => { if (e.target === el) closeDialog(); });
        document.addEventListener('keydown', (e) => { if (e.key === 'Escape' && !el.hidden) closeDialog(); });
        document.body.appendChild(el);
        return el;
    }

    function openDialog() {
        result = null;
        dialogEl().hidden = false;
        renderDialog();
        const btn = dialogEl().querySelector('.supd-primary, .supd-actions button');
        if (btn) btn.focus();
    }

    function closeDialog() {
        if (restarting) return;
        dialogEl().hidden = true;
    }

    function fmtDate(s) {
        if (!s) return '';
        const d = new Date(s);
        return isNaN(d.getTime()) ? '' : d.toLocaleString();
    }

    function renderDialog() {
        const el = document.getElementById('sidebar-update-dialog');
        if (!el || el.hidden) return;
        let body;
        if (restarting) {
            body = `<div class="supd-restart"><span class="supd-spinner" aria-hidden="true"></span>
                <div><strong>Phonos is restarting…</strong>
                <p>The new version is loading. This page reloads itself in a few seconds.</p></div></div>`;
        } else if (!info) {
            body = '<p class="supd-muted">Checking GitHub Releases…</p>';
        } else {
            const kind = KIND_LABEL[info.install_kind] || info.install_kind || '';
            let callout;
            if (info.error) {
                callout = `<div class="supd-callout supd-warn"><strong>Update check</strong><p>${esc(info.error)}</p></div>`;
            } else if (info.update_available) {
                const asset = info.matched_asset;
                callout = `<div class="supd-callout supd-info"><strong>New release: ${esc(info.latest_tag)}</strong>
                    <p>Installed <code>v${esc(String(info.current_version).replace(/^v/, ''))}</code> → new <code>${esc(info.latest_tag)}</code>${info.published_at ? ' · ' + esc(fmtDate(info.published_at)) : ''}</p>
                    ${asset ? `<p class="supd-muted">Package: <code>${esc(asset.name)}</code> (${(asset.size / 1048576).toFixed(1)} MB)</p>` : ''}</div>`;
            } else {
                callout = `<div class="supd-callout supd-ok"><strong>Phonos v${esc(String(info.current_version).replace(/^v/, ''))} is up to date</strong><p>No newer release is available.</p></div>`;
            }
            const res = result ? `<div class="supd-callout ${result.ok ? 'supd-ok' : 'supd-warn'}">
                    <strong>${result.ok ? 'Update applied' : 'Manual step needed'}</strong><p>${esc(result.detail || '')}</p>
                    ${result.command_hint ? `<pre class="supd-pre">${esc(result.command_hint)}</pre>` : ''}</div>` : '';
            const notes = info.release_notes ? `<div class="supd-notes-head">What's new (${esc(info.release_name || info.latest_tag || '')})</div>
                    <pre class="supd-pre supd-notes">${esc(info.release_notes)}</pre>` : '';
            body = `<div class="supd-meta"><span class="supd-muted">Source: <code>github.com/${esc(info.repo || '')}</code></span>
                    ${kind ? `<span class="supd-tag">${esc(kind)}</span>` : ''}</div>${callout}${res}${notes}
                    ${info.update_available && !isAdmin() ? '<p class="supd-muted">Ask a lab admin to install this update.</p>' : ''}`;
        }

        const actions = restarting ? '' : `
            ${info && info.release_url ? `<a class="btn btn-ghost btn-sm" href="${esc(info.release_url)}" target="_blank" rel="noopener noreferrer">GitHub</a>` : ''}
            <button type="button" class="btn btn-secondary btn-sm" data-act="check" ${checking ? 'disabled' : ''}>${checking ? 'Checking…' : 'Check again'}</button>
            ${info && info.update_available && isAdmin() ? `<button type="button" class="btn btn-primary btn-sm supd-primary" data-act="apply" ${applying ? 'disabled' : ''}>${applying ? 'Installing…' : (info.install_kind === 'docker' ? 'Show update command' : 'Update &amp; restart')}</button>` : ''}
            <button type="button" class="btn btn-secondary btn-sm" data-act="close">Close</button>`;

        el.innerHTML = `<div class="supd-dialog">
            <div class="supd-head"><h2 id="supd-title">${info && info.update_available ? 'Phonos update available' : 'Phonos updates'}</h2>
            ${restarting ? '' : '<button type="button" class="supd-x" data-act="close" aria-label="Close">×</button>'}</div>
            <div class="supd-body">${body}</div>
            <div class="supd-actions">${actions}</div></div>`;
        el.querySelectorAll('[data-act]').forEach((b) => b.addEventListener('click', () => {
            const act = b.getAttribute('data-act');
            if (act === 'close') closeDialog();
            else if (act === 'check') check(true);
            else if (act === 'apply') apply();
        }));
    }

    async function apply() {
        if (!info || !isAdmin() || applying) return;
        applying = true;
        result = null;
        renderDialog();
        try {
            const res = await getJSON('/api/updates/apply', {
                method: 'POST',
                body: JSON.stringify({ tag: info.latest_tag, auto_restart: true }),
            });
            result = res;
            if (res.ok && res.restarting) {
                toast('Update ' + (res.to_version ? 'to v' + res.to_version + ' ' : '') + 'installed — Phonos is restarting…');
                waitForRestart(res.to_version);
            } else if (res.ok) {
                toast(res.detail || 'Update installed.');
                await check(true);
            } else {
                toast(res.detail || 'This install cannot update itself automatically.', true);
            }
        } catch (e) {
            toast(e.message || 'Update failed.', true);
        } finally {
            applying = false;
            renderDialog();
        }
    }

    // Poll until the server went away and came back (or reports the new version), then reload.
    function waitForRestart(targetVersion) {
        restarting = true;
        renderDialog();
        let sawDown = false;
        let ticks = 0;
        clearInterval(pollTimer);
        pollTimer = setInterval(async () => {
            ticks += 1;
            try {
                const r = await fetch('/api/updates/status', { cache: 'no-store', credentials: 'same-origin' });
                if (r.ok) {
                    const v = await r.json();
                    const cur = String(v.current_version || '').replace(/^v/, '');
                    const want = String(targetVersion || '').replace(/^v/, '');
                    if ((want && cur === want) || (sawDown && ticks >= 2)) {
                        clearInterval(pollTimer);
                        window.location.reload();
                    }
                } else if (r.status >= 500) {
                    sawDown = true;
                }
            } catch (e) {
                sawDown = true;
            }
            if (ticks >= 90) {
                clearInterval(pollTimer);
                restarting = false;
                result = { ok: false, detail: 'The server has not come back yet. Reload this page in a moment.' };
                renderDialog();
            }
        }, 1000);
    }

    function init() {
        if (!document.getElementById('sidebar-update-slot') && !document.getElementById('sidebar-version')) return;
        check(false);
        setInterval(() => { if (!document.hidden) check(false); }, CHECK_EVERY_MS);
        window.PhonosUpdate = { check: () => check(true), open: openDialog };
    }

    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
    else init();
})();
