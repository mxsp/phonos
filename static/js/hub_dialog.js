/* In-page confirm / prompt dialogs for Server Settings.
 *
 * Replaces window.confirm / window.prompt: those block the page, cannot be styled, and some
 * browsers and embedded views (including the desktop app's browser pane) suppress them and
 * answer "cancel", which made actions like Model Library → Remove silently do nothing.
 *
 *   if (!(await hubConfirm('Remove it?', { danger: true, ok: 'Remove' }))) return;
 *   const url = await hubPrompt('Address:', 'http://…');   // null when cancelled
 */
(function () {
    'use strict';
    if (window.hubConfirm) return;

    const T = (key, fallback) => {
        try {
            const v = window.i18n && window.i18n.t ? window.i18n.t(key) : key;
            return v && v !== key ? v : fallback;
        } catch (e) { return fallback; }
    };

    function open(message, opts, withInput) {
        opts = opts || {};
        return new Promise((resolve) => {
            const prev = document.activeElement;
            const wrap = document.createElement('div');
            wrap.className = 'hub-modal hub-dialog';
            wrap.setAttribute('role', withInput ? 'dialog' : 'alertdialog');
            wrap.setAttribute('aria-modal', 'true');
            const id = 'hd-' + Math.random().toString(36).slice(2, 8);
            wrap.setAttribute('aria-labelledby', id);
            wrap.innerHTML = `<form class="hub-modal-box">
                <p id="${id}" class="hub-dialog-msg"></p>
                ${withInput ? '<input type="text" class="form-input hub-mono hub-dialog-input" autocomplete="off">' : ''}
                <div class="hub-modal-actions">
                    <button type="button" class="btn btn-secondary" data-hd="cancel"></button>
                    <button type="submit" class="btn ${opts.danger ? 'btn-danger' : 'btn-primary'}" data-hd="ok"></button>
                </div>
            </form>`;
            wrap.querySelector('.hub-dialog-msg').textContent = message;
            wrap.querySelector('[data-hd="cancel"]').textContent = opts.cancel || T('common.cancel', 'Cancel');
            wrap.querySelector('[data-hd="ok"]').textContent = opts.ok || T('common.ok', 'OK');
            const input = wrap.querySelector('.hub-dialog-input');
            if (input) input.value = opts.value || '';

            const done = (val) => {
                document.removeEventListener('keydown', onKey, true);
                wrap.remove();
                if (prev && prev.focus) prev.focus();
                resolve(val);
            };
            const onKey = (e) => {
                if (e.key === 'Escape') { e.stopPropagation(); e.preventDefault(); done(withInput ? null : false); }
            };
            document.addEventListener('keydown', onKey, true);
            wrap.querySelector('form').addEventListener('submit', (e) => {
                e.preventDefault();
                done(withInput ? input.value : true);
            });
            wrap.querySelector('[data-hd="cancel"]').addEventListener('click', () => done(withInput ? null : false));
            wrap.addEventListener('mousedown', (e) => { if (e.target === wrap) done(withInput ? null : false); });
            document.body.appendChild(wrap);
            (input || wrap.querySelector(opts.danger ? '[data-hd="cancel"]' : '[data-hd="ok"]')).focus();
            if (input) input.select();
        });
    }

    window.hubConfirm = (message, opts) => open(message, opts, false);
    window.hubPrompt = (message, value, opts) => open(message, Object.assign({}, opts, { value }), true);
})();
