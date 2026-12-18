/**
 * One-time login popup. An administrator writes a notice (Settings -> Admin -> Login popup); the next time a
 * signed-in user opens the dashboard they see it once and dismiss it for good. Text is set with textContent only.
 */
(function () {
    'use strict';
    var EYEBROW = { info: 'What\u2019s new', warning: 'Heads-up', error: 'Important' };
    var ICONS = {   // 20x20 stroke icons, built with the DOM (no innerHTML)
        info: ['M12 16v-4', 'M12 8h.01', 'circle'],
        warning: ['M12 9v4', 'M12 17h.01', 'M10.3 3.9 1.8 18a2 2 0 0 0 1.7 3h17a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0z'],
        error: ['M12 8v5', 'M12 16.5h.01', 'M8.3 2.5h7.4L21.5 8.3v7.4l-5.8 5.8H8.3L2.5 15.7V8.3z']
    };
    var SVG_NS = 'http://www.w3.org/2000/svg';

    function csrf() {
        return (window.PHONOS_CONFIG && window.PHONOS_CONFIG.csrfToken) || '';
    }

    function el(tag, cls, text) {
        var node = document.createElement(tag);
        if (cls) node.className = cls;
        if (text != null) node.textContent = text;
        return node;
    }

    function icon(level) {
        var svg = document.createElementNS(SVG_NS, 'svg');
        svg.setAttribute('viewBox', '0 0 24 24');
        svg.setAttribute('fill', 'none');
        svg.setAttribute('stroke', 'currentColor');
        svg.setAttribute('stroke-width', '2');
        svg.setAttribute('stroke-linecap', 'round');
        svg.setAttribute('stroke-linejoin', 'round');
        svg.setAttribute('aria-hidden', 'true');
        (ICONS[level] || ICONS.info).forEach(function (d) {
            var shape;
            if (d === 'circle') {
                shape = document.createElementNS(SVG_NS, 'circle');
                shape.setAttribute('cx', '12'); shape.setAttribute('cy', '12'); shape.setAttribute('r', '10');
            } else {
                shape = document.createElementNS(SVG_NS, 'path');
                shape.setAttribute('d', d);
            }
            svg.appendChild(shape);
        });
        return svg;
    }

    // The page head normally links the stylesheet; if it does not, load it and keep the popup hidden until it is there.
    function ensureStyles(overlay) {
        if (document.getElementById('login-notice-css') || document.querySelector('link[href*="login_notice.css"]')) return;
        overlay.style.visibility = 'hidden';
        var reveal = function () { overlay.style.visibility = ''; };
        var link = document.createElement('link');
        link.id = 'login-notice-css';
        link.rel = 'stylesheet';
        link.href = '/static/css/login_notice.css';
        link.onload = reveal;
        link.onerror = reveal;
        document.head.appendChild(link);
    }

    function dismiss(notice, overlay, previousFocus) {
        document.removeEventListener('keydown', overlay._onKey, true);
        overlay.remove();
        if (previousFocus && previousFocus.focus) { try { previousFocus.focus(); } catch (e) { /* ignore */ } }
        fetch('/api/system/login-notice/' + encodeURIComponent(notice.id) + '/seen', {
            method: 'POST', credentials: 'same-origin',
            headers: { 'X-CSRF-Token': csrf(), 'Content-Type': 'application/json' }, body: '{}'
        }).catch(function () { /* shown again next time; harmless */ });
    }

    function show(notice) {
        if (document.getElementById('login-notice-overlay')) return;
        var level = ICONS[notice.level] ? notice.level : 'info';
        var previousFocus = document.activeElement;
        var overlay = el('div', 'ln-overlay');
        overlay.id = 'login-notice-overlay';
        var card = el('div', 'ln-card ln-card--' + level);
        card.tabIndex = -1;  // the dialog takes focus first; the button shows a focus ring only for keyboard users
        card.setAttribute('role', 'dialog');
        card.setAttribute('aria-modal', 'true');
        card.setAttribute('aria-labelledby', 'login-notice-title');
        card.setAttribute('aria-describedby', 'login-notice-body');

        var head = el('div', 'ln-head');
        var badge = el('div', 'ln-icon');
        badge.appendChild(icon(level));
        var heading = el('div');
        heading.appendChild(el('p', 'ln-eyebrow', EYEBROW[level]));
        var title = el('h2', 'ln-title', notice.title);
        title.id = 'login-notice-title';
        heading.appendChild(title);
        head.appendChild(badge);
        head.appendChild(heading);

        var body = el('p', 'ln-body', notice.message);
        body.id = 'login-notice-body';

        var foot = el('div', 'ln-foot');
        var button = el('button', 'ln-button', 'Got it');
        button.type = 'button';
        button.addEventListener('click', function () { dismiss(notice, overlay, previousFocus); });
        foot.appendChild(button);

        card.appendChild(head); card.appendChild(body); card.appendChild(foot);
        overlay.appendChild(card);
        overlay._onKey = function (event) {
            if (event.key === 'Escape' || (event.key === 'Enter' && document.activeElement === card)) {
                event.stopPropagation(); event.preventDefault(); dismiss(notice, overlay, previousFocus);
            }
            else if (event.key === 'Tab') { event.preventDefault(); button.focus(); }  // one control: keep focus inside
        };
        document.addEventListener('keydown', overlay._onKey, true);
        ensureStyles(overlay);
        document.body.appendChild(overlay);
        card.focus({ preventScroll: true });
    }

    function check() {
        fetch('/api/system/login-notice', { credentials: 'same-origin', cache: 'no-store' })
            .then(function (res) { return res.ok ? res.json() : null; })
            .then(function (data) { if (data && data.notice && data.notice.id) show(data.notice); })
            .catch(function () { /* no popup */ });
    }

    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', check);
    else check();
})();
