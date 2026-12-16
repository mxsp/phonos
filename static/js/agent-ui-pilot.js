/* Phonos Pandora — Level 3 UI Pilot executor, interactive tour & live HUD.
 *
 * Runs inside the active Phonos browser tab (dashboard, notebook, etc.) when
 * Pandora is in Privilege Level 3 (UI Pilot). Receives tool_call events from
 * agent.js, executes DOM inspection / navigation / highlighting / interactive
 * multi-step tours / clicks / inputs / batch form fills / waits / scrolling /
 * toasts, and POSTs structured results back to POST /api/agent/ui-pilot/result.
 */
(function () {
    'use strict';
    if (window.PhonosUIPilot) return;

    const UI_TOOLS = new Set([
        'ui_inspect', 'ui_navigate', 'ui_highlight', 'ui_tour',
        'ui_annotate', 'ui_clear_annotations',
        'ui_click', 'ui_input', 'ui_fill_form', 'ui_wait_for',
        'ui_scroll', 'ui_toast',
    ]);
    const DESTRUCTIVE_RE = /\b(delete|remove|destroy|wipe|purge|reset|revoke|drop|terminate|uninstall)\b/i;
    const SECRET_NAME_RE = /\b(password|passwd|api[_ -]?key|secret|token)\b/i;

    function csrfToken() {
        return (window.PHONOS_CONFIG && window.PHONOS_CONFIG.csrfToken)
            || (document.querySelector('meta[name="csrf-token"]') || {}).content
            || (document.querySelector('input[name="csrf_token"]') || {}).value || '';
    }

    function clip(val, max) {
        return String(val == null ? '' : val).replace(/\s+/g, ' ').trim().slice(0, max || 120);
    }

    function isOwnOverlay(el) {
        if (!el || !el.closest) return false;
        return !!el.closest(
            '#pa-panel, #pa-orb, #pa-header-toggle, #pa-welcome-pop, #phonos-agent-root, '
            + '.pa-uipilot-ring, .pa-uipilot-tip, .pa-uipilot-pulse, '
            + '.pa-uipilot-tour, .pa-uipilot-hud, .pa-uipilot-toast, '
            + '.pa-uipilot-annot-box, .pa-uipilot-annot-pin, .pa-uipilot-annot-clear'
        );
    }

    function isVisible(el) {
        if (!el || !el.getBoundingClientRect || isOwnOverlay(el)) return false;
        const rect = el.getBoundingClientRect();
        if (rect.width <= 0 || rect.height <= 0) return false;
        const style = window.getComputedStyle(el);
        return style.display !== 'none' && style.visibility !== 'hidden' && style.opacity !== '0';
    }

    function selectorFor(el) {
        if (!el || el.nodeType !== 1) return '';
        if (el.id && /^[A-Za-z_][A-Za-z0-9_\-:.]*$/.test(el.id)) {
            return '#' + CSS.escape(el.id);
        }
        const attrs = ['data-view', 'data-tab', 'data-model-id', 'data-action', 'data-testid', 'name'];
        for (let i = 0; i < attrs.length; i++) {
            const v = el.getAttribute(attrs[i]);
            if (v) {
                const cand = el.tagName.toLowerCase() + '[' + attrs[i] + '="' + v.replace(/"/g, '\\"') + '"]';
                try {
                    if (document.querySelectorAll(cand).length === 1) return cand;
                } catch (_) { /* ignore */ }
            }
        }
        const parts = [];
        let cur = el;
        while (cur && cur.nodeType === 1 && parts.length < 4) {
            let seg = cur.tagName.toLowerCase();
            if (cur.id && /^[A-Za-z_][A-Za-z0-9_\-:.]*$/.test(cur.id)) {
                parts.unshift('#' + CSS.escape(cur.id));
                break;
            }
            const parent = cur.parentElement;
            if (parent) {
                const siblings = Array.prototype.filter.call(parent.children, function (c) {
                    return c.tagName === cur.tagName;
                });
                if (siblings.length > 1) {
                    seg += ':nth-of-type(' + (siblings.indexOf(cur) + 1) + ')';
                }
            }
            parts.unshift(seg);
            cur = parent;
        }
        return parts.join(' > ');
    }

    function labelFor(el) {
        if (!el) return '';
        const aria = el.getAttribute('aria-label') || el.getAttribute('title');
        if (aria) return clip(aria, 100);
        if (el.id) {
            const lbl = document.querySelector('label[for="' + CSS.escape(el.id) + '"]');
            if (lbl) return clip(lbl.textContent, 100);
        }
        const wrapLabel = el.closest && el.closest('label');
        if (wrapLabel) return clip(wrapLabel.textContent, 100);
        if (el.placeholder) return clip(el.placeholder, 100);
        return clip(el.innerText || el.textContent || el.value || '', 100);
    }

    function isSecretInput(el) {
        if (!el) return false;
        const type = String(el.getAttribute('type') || '').toLowerCase();
        if (type === 'password') return true;
        const meta = [el.name, el.id, el.getAttribute('aria-label'), el.getAttribute('placeholder'), labelFor(el)].join(' ');
        return SECRET_NAME_RE.test(meta);
    }

    function findElement(opts) {
        const selector = opts && opts.selector ? String(opts.selector).trim() : '';
        const text = opts && opts.text ? String(opts.text).trim().toLowerCase() : '';
        const label = opts && opts.label ? String(opts.label).trim().toLowerCase() : '';
        const placeholder = opts && opts.placeholder ? String(opts.placeholder).trim().toLowerCase() : '';
        const idx = Math.max(0, Number((opts && opts.index) || 0) || 0);

        if (selector) {
            try {
                const list = Array.prototype.filter.call(document.querySelectorAll(selector), function (el) {
                    return !isOwnOverlay(el) && isVisible(el);
                });
                if (list[idx]) return list[idx];
                const any = Array.prototype.filter.call(document.querySelectorAll(selector), function (el) {
                    return !isOwnOverlay(el);
                });
                if (any[idx]) return any[idx];
            } catch (_) { /* invalid selector falls through */ }
        }

        const needle = text || label || placeholder;
        if (!needle) return null;

        const query = opts && opts._inputsOnly
            ? 'input, textarea, select, [contenteditable="true"]'
            : 'button, a, [role="button"], [role="tab"], [data-view], [data-tab], .model-selection-card, input, textarea, select, label, h1, h2, h3, .card, section';
        const candidates = Array.prototype.filter.call(document.querySelectorAll(query), isVisible);
        const exact = [];
        const partial = [];
        for (let i = 0; i < candidates.length; i++) {
            const el = candidates[i];
            const lbl = labelFor(el).toLowerCase();
            const txt = clip(el.textContent || '', 120).toLowerCase();
            const ph = clip(el.getAttribute('placeholder') || '', 80).toLowerCase();
            const hay = lbl + ' ' + ph + ' ' + txt;
            if (!hay.trim()) continue;
            if (lbl === needle || txt === needle) exact.push(el);
            else if (hay.indexOf(needle) !== -1) partial.push(el);
        }
        return exact[idx] || partial[idx] || null;
    }

    // ---------------------------------------------------------------------
    // Visual indicators: HUD pill, spotlight ring, tour card, click pulse, toast
    // ---------------------------------------------------------------------
    let activeRing = null;
    let activeTip = null;
    let activeTourCard = null;
    let activeTimer = null;
    let hudEl = null;
    let hudTimer = null;
    let toastEl = null;
    let toastTimer = null;
    let activeAnnotations = [];
    let annotClearBtn = null;
    let activeRingEl = null;     // the element the spotlight ring points at
    let activeRingPage = '';     // the page it was drawn on
    let staleTimer = null;

    // Which page the dashboard shows. Views switch with history.pushState (no event), so the address is
    // compared instead of listening for one.
    function pageKey() {
        return window.location.pathname + (window.location.hash || '').split('?')[0];
    }

    function isShown(el) {
        if (!el || !el.isConnected) return false;
        if (el.getClientRects().length === 0) return false;   // display:none or inside a hidden view
        const style = window.getComputedStyle(el);
        return style.visibility !== 'hidden';
    }

    // Removes spotlight and annotations that belong to a page the user has left, or whose element is gone.
    function sweepStale() {
        const page = pageKey();
        if ((activeRing || activeTip || activeTourCard) && activeRingPage && activeRingPage !== page) {
            clearHighlight();
        } else if (activeRing && activeRingEl && !isShown(activeRingEl)) {
            clearHighlight();
        }
        const keep = [];
        activeAnnotations.forEach(function (a) {
            if (a.page !== page || !isShown(a.el)) {
                if (a.box && a.box.parentNode) a.box.parentNode.removeChild(a.box);
                if (a.pin && a.pin.parentNode) a.pin.parentNode.removeChild(a.pin);
            } else {
                keep.push(a);
            }
        });
        if (keep.length !== activeAnnotations.length) {
            activeAnnotations = keep;
            syncAnnotClearBtn();
        }
        watchStale();
    }

    function watchStale() {
        const busy = activeRing || activeTip || activeTourCard || activeAnnotations.length;
        if (busy && !staleTimer) {
            staleTimer = setInterval(sweepStale, 300);
        } else if (!busy && staleTimer) {
            clearInterval(staleTimer);
            staleTimer = null;
        }
    }
    window.addEventListener('hashchange', sweepStale);
    window.addEventListener('popstate', sweepStale);

    function clearAnnotations() {
        activeAnnotations.forEach(function (a) {
            if (a.box && a.box.parentNode) a.box.parentNode.removeChild(a.box);
            if (a.pin && a.pin.parentNode) a.pin.parentNode.removeChild(a.pin);
        });
        activeAnnotations = [];
        if (annotClearBtn && annotClearBtn.parentNode) {
            annotClearBtn.parentNode.removeChild(annotClearBtn);
        }
        annotClearBtn = null;
    }

    function syncAnnotClearBtn() {
        if (!activeAnnotations.length) {
            if (annotClearBtn && annotClearBtn.parentNode) annotClearBtn.parentNode.removeChild(annotClearBtn);
            annotClearBtn = null;
            return;
        }
        if (!annotClearBtn) {
            annotClearBtn = document.createElement('button');
            annotClearBtn.type = 'button';
            annotClearBtn.className = 'pa-uipilot-annot-clear';
            annotClearBtn.addEventListener('click', function () {
                clearAnnotations();
                clearHighlight();
            });
            document.body.appendChild(annotClearBtn);
        }
        annotClearBtn.textContent = 'Clear annotations (' + activeAnnotations.length + ')';
    }

    function repositionAnnotations() {
        activeAnnotations.forEach(function (a) {
            if (!a.el || !document.body.contains(a.el)) return;
            const rect = a.el.getBoundingClientRect();
            const pad = 4;
            a.box.style.left = Math.max(2, rect.left - pad) + 'px';
            a.box.style.top = Math.max(2, rect.top - pad) + 'px';
            a.box.style.width = Math.max(16, rect.width + pad * 2) + 'px';
            a.box.style.height = Math.max(16, rect.height + pad * 2) + 'px';
            const pr = a.pin.getBoundingClientRect();
            let top = rect.top - pr.height - 8;
            if (top < 10) top = Math.min(window.innerHeight - pr.height - 10, rect.bottom + 8);
            let left = rect.left;
            if (left + pr.width > window.innerWidth - 10) left = Math.max(10, window.innerWidth - pr.width - 10);
            a.pin.style.left = Math.max(10, left) + 'px';
            a.pin.style.top = Math.max(10, top) + 'px';
        });
    }
    window.addEventListener('resize', repositionAnnotations);
    window.addEventListener('scroll', repositionAnnotations, true);

    function clearHighlight() {
        if (activeTimer) { clearTimeout(activeTimer); activeTimer = null; }
        if (activeRing && activeRing.parentNode) activeRing.parentNode.removeChild(activeRing);
        if (activeTip && activeTip.parentNode) activeTip.parentNode.removeChild(activeTip);
        if (activeTourCard && activeTourCard.parentNode) activeTourCard.parentNode.removeChild(activeTourCard);
        activeRing = null;
        activeTip = null;
        activeTourCard = null;
        activeRingEl = null;
        activeRingPage = '';
        watchStale();
    }

    function placeRingOver(el) {
        const rect = el.getBoundingClientRect();
        const pad = 6;
        const ring = document.createElement('div');
        ring.className = 'pa-uipilot-ring';
        ring.style.left = Math.max(2, rect.left - pad) + 'px';
        ring.style.top = Math.max(2, rect.top - pad) + 'px';
        ring.style.width = Math.max(16, rect.width + pad * 2) + 'px';
        ring.style.height = Math.max(16, rect.height + pad * 2) + 'px';
        document.body.appendChild(ring);
        return { ring: ring, rect: rect };
    }

    function positionPopover(pop, rect) {
        const pr = pop.getBoundingClientRect();
        let top = rect.bottom + 14;
        if (top + pr.height > window.innerHeight - 14) {
            top = Math.max(12, rect.top - pr.height - 14);
        }
        let left = rect.left;
        if (left + pr.width > window.innerWidth - 14) {
            left = Math.max(12, window.innerWidth - pr.width - 14);
        }
        pop.style.left = Math.max(12, left) + 'px';
        pop.style.top = Math.max(12, top) + 'px';
    }

    function showHighlight(el, caption, durationMs) {
        clearHighlight();
        el.scrollIntoView({ behavior: 'smooth', block: 'center', inline: 'nearest' });
        const page = pageKey();
        setTimeout(function () {
            if (pageKey() !== page || !isShown(el)) return;   // the user moved on before it was drawn
            const placed = placeRingOver(el);
            activeRing = placed.ring;
            activeRingEl = el;
            activeRingPage = page;
            watchStale();
            if (caption) {
                const tip = document.createElement('div');
                tip.className = 'pa-uipilot-tip';
                tip.textContent = clip(caption, 200);
                tip.title = 'Click to dismiss';
                tip.addEventListener('click', clearHighlight);
                document.body.appendChild(tip);
                positionPopover(tip, placed.rect);
                activeTip = tip;
            }
        }, 180);
        const ms = Math.max(1500, Math.min(20000, Number(durationMs) || 6000));
        activeTimer = setTimeout(clearHighlight, ms);
    }

    function showHud(text) {
        if (hudTimer) { clearTimeout(hudTimer); hudTimer = null; }
        if (!hudEl) {
            hudEl = document.createElement('div');
            hudEl.className = 'pa-uipilot-hud';
            hudEl.innerHTML =
                '<img src="/static/img/copilot-protein.svg" class="pa-uipilot-hud-img" alt="">'
                + '<span class="pa-uipilot-hud-text"></span>'
                + '<button type="button" class="pa-uipilot-hud-close" title="Dismiss">&times;</button>';
            hudEl.querySelector('.pa-uipilot-hud-close').addEventListener('click', hideHud);
            document.body.appendChild(hudEl);
        }
        hudEl.querySelector('.pa-uipilot-hud-text').textContent = clip(text, 100);
        hudEl.classList.add('is-visible');
    }

    function hideHud(delayMs) {
        if (hudTimer) clearTimeout(hudTimer);
        hudTimer = setTimeout(function () {
            if (hudEl) hudEl.classList.remove('is-visible');
        }, typeof delayMs === 'number' ? delayMs : 900);
    }

    function showToast(message, tone, durationMs) {
        if (toastTimer) clearTimeout(toastTimer);
        if (!toastEl) {
            toastEl = document.createElement('div');
            toastEl.className = 'pa-uipilot-toast';
            toastEl.addEventListener('click', function () { toastEl.classList.remove('is-visible'); });
            document.body.appendChild(toastEl);
        }
        toastEl.dataset.tone = tone || 'info';
        toastEl.textContent = clip(message, 180);
        toastEl.classList.add('is-visible');
        const ms = Math.max(1500, Math.min(10000, Number(durationMs) || 4000));
        toastTimer = setTimeout(function () {
            if (toastEl) toastEl.classList.remove('is-visible');
        }, ms);
    }

    function flashPulse(el) {
        try {
            const rect = el.getBoundingClientRect();
            const pulse = document.createElement('div');
            pulse.className = 'pa-uipilot-pulse';
            pulse.style.left = (rect.left + rect.width / 2) + 'px';
            pulse.style.top = (rect.top + rect.height / 2) + 'px';
            document.body.appendChild(pulse);
            setTimeout(function () {
                if (pulse.parentNode) pulse.parentNode.removeChild(pulse);
            }, 650);
        } catch (_) { /* ignore */ }
    }

    function setOrbState(stateName) {
        const next = stateName || 'idle';
        const targets = document.querySelectorAll('#pa-orb, #pa-header-toggle, [data-agent-open="panel"]');
        if (!targets.length) return;
        targets.forEach(function (el) {
            if (el && el.dataset) el.dataset.state = next;
        });
    }

    // ---------------------------------------------------------------------
    // Tool implementations
    // ---------------------------------------------------------------------
    function execInspect(args) {
        const scope = String((args && args.scope) || 'all').toLowerCase();
        const query = String((args && args.query) || '').trim().toLowerCase();
        const openModal = document.querySelector('.modal.show, .modal[style*="display: block"], .modal-overlay.active, [role="dialog"]:not(#pa-panel)');
        let root = document.body;
        if (scope === 'nav') {
            root = document.querySelector('nav, .sidebar, .side-nav, .nav-rail') || document.body;
        } else if (scope === 'main') {
            root = document.querySelector('#content-area, main, .main-content') || document.body;
        } else if (scope === 'modal') {
            root = openModal || document.body;
        } else if (scope === 'form') {
            root = document.querySelector('#content-area form, main form, .inline-job-submission, form') || document.body;
        }

        const headings = [];
        root.querySelectorAll('h1, h2, h3, h4').forEach(function (h) {
            if (!isVisible(h) || headings.length >= 14) return;
            const t = clip(h.textContent, 80);
            if (t) headings.push(t);
        });

        const alerts = [];
        document.querySelectorAll('[role="alert"], .alert, .toast, .error-message, .warning-banner').forEach(function (a) {
            if (!isVisible(a) || alerts.length >= 6) return;
            const t = clip(a.textContent, 140);
            if (t) alerts.push(t);
        });

        const tabs = [];
        root.querySelectorAll('[role="tab"], .tab-v2, .nav-tab, .inline-job-step').forEach(function (t) {
            if (!isVisible(t) || tabs.length >= 14) return;
            tabs.push({
                label: labelFor(t),
                selector: selectorFor(t),
                active: t.classList.contains('active') || t.getAttribute('aria-selected') === 'true',
            });
        });

        const controls = [];
        const nodes = root.querySelectorAll(
            'button, a[href], [role="button"], [role="tab"], [data-view], [data-tab], '
            + '.model-selection-card, input, textarea, select'
        );
        for (let i = 0; i < nodes.length && controls.length < 55; i++) {
            const el = nodes[i];
            if (!isVisible(el)) continue;
            const lbl = labelFor(el);
            const tag = el.tagName.toLowerCase();
            const type = el.getAttribute('type') || (el.getAttribute('role') || tag);
            if (!lbl && tag !== 'input' && tag !== 'textarea' && tag !== 'select') continue;
            if (query && lbl.toLowerCase().indexOf(query) === -1 && tag.indexOf(query) === -1) continue;
            const entry = {
                tag: tag,
                type: type,
                label: lbl,
                selector: selectorFor(el),
            };
            if (el.dataset && el.dataset.view) entry.view = el.dataset.view;
            if (el.dataset && el.dataset.tab) entry.tab = el.dataset.tab;
            if (el.dataset && el.dataset.modelId) entry.model_id = el.dataset.modelId;
            if (el.classList.contains('btn-danger') || DESTRUCTIVE_RE.test(lbl)) entry.danger = true;
            if (el.classList.contains('btn-primary') || el.classList.contains('btn-success')) entry.primary = true;
            if (tag === 'input' || tag === 'textarea' || tag === 'select') {
                entry.placeholder = clip(el.getAttribute('placeholder') || '', 60);
                if (el.required) entry.required = true;
                if (type === 'checkbox' || type === 'radio') {
                    entry.checked = !!el.checked;
                } else if (!isSecretInput(el)) {
                    entry.value = clip(el.value || '', 60);
                } else {
                    entry.secret = true;
                }
                if (tag === 'select') {
                    entry.options = Array.prototype.slice.call(el.options, 0, 12).map(function (o) {
                        return { value: clip(o.value, 50), text: clip(o.text, 60) };
                    });
                }
            }
            if (el.disabled) entry.disabled = true;
            controls.push(entry);
        }

        const currentView = (window.Views && window.Views.current)
            || window.location.hash.replace(/^#/, '')
            || document.body.dataset.page
            || 'dashboard';
        const modalTitle = openModal && isVisible(openModal)
            ? clip((openModal.querySelector('h1, h2, h3, .modal-title') || {}).textContent || 'Modal open', 100)
            : '';

        return {
            ok: true,
            summary: 'Inspected ' + currentView + ' (' + controls.length + ' controls' + (modalTitle ? ', modal: ' + modalTitle : '') + ').',
            data: {
                url: window.location.pathname + window.location.hash,
                view: currentView,
                title: clip(document.title, 100),
                modal: modalTitle,
                alerts: alerts,
                headings: headings,
                tabs: tabs,
                controls: controls,
            },
        };
    }

    function navigateToView(view, tab, url) {
        return new Promise(function (resolve) {
            try {
                if (url) {
                    if (/^https?:\/\//i.test(url) && url.indexOf(window.location.origin) !== 0) {
                        resolve({ ok: false, error: 'Only same-origin Phonos URLs are allowed in ui_navigate.' });
                        return;
                    }
                    if (url.charAt(0) === '#') {
                        window.location.hash = url;
                    } else if (url.indexOf(window.location.pathname + '#') === 0) {
                        window.location.hash = url.slice(window.location.pathname.length);
                    } else {
                        window.location.assign(url);
                        resolve({ ok: true, summary: 'Navigating to ' + url, data: { url: url } });
                        return;
                    }
                } else if (view) {
                    const navEl = document.querySelector('[data-view="' + CSS.escape(view) + '"]');
                    if (navEl && !isOwnOverlay(navEl)) {
                        flashPulse(navEl);
                        navEl.click();
                    } else if (window.Views && typeof window.Views.load === 'function') {
                        window.Views.load(view);
                    } else if (window.Views && typeof window.Views.show === 'function') {
                        window.Views.show(view);
                    } else {
                        window.location.hash = '#' + view;
                    }
                }
                setTimeout(function () {
                    if (tab) {
                        const tabEl = findElement({ text: tab });
                        if (tabEl) {
                            flashPulse(tabEl);
                            tabEl.click();
                        }
                    }
                    setTimeout(function () {
                        const cur = (window.Views && window.Views.current) || window.location.hash.replace(/^#/, '') || window.location.pathname;
                        resolve({
                            ok: true,
                            summary: 'Navigated to ' + (view || url || cur) + (tab ? ' → ' + tab : '') + '.',
                            data: { view: cur, url: window.location.pathname + window.location.hash },
                        });
                    }, 240);
                }, 280);
            } catch (err) {
                resolve({ ok: false, error: 'Navigation failed: ' + (err && err.message ? err.message : String(err)) });
            }
        });
    }

    function execNavigate(args) {
        return navigateToView(
            args && args.view ? String(args.view).trim() : '',
            args && args.tab ? String(args.tab).trim() : '',
            args && args.url ? String(args.url).trim() : ''
        );
    }

    function execHighlight(args) {
        const el = findElement(args);
        if (!el) return { ok: false, error: 'Could not find a visible element matching that selector or text.' };
        showHighlight(el, args && args.caption, args && args.duration_ms);
        return {
            ok: true,
            summary: 'Highlighted "' + (labelFor(el) || selectorFor(el)) + '".',
            data: { selector: selectorFor(el), label: labelFor(el) },
        };
    }

    function execTour(args) {
        const steps = Array.isArray(args && args.steps) ? args.steps : [];
        if (!steps.length) return { ok: false, error: 'Tour requires at least one step.' };
        const tourTitle = clip((args && args.title) || 'Phonos Pandora Tour', 80);
        let idx = 0;

        function renderStep(i) {
            idx = Math.max(0, Math.min(steps.length - 1, i));
            const step = steps[idx];
            const go = function () {
                clearHighlight();
                const el = findElement(step);
                let rect = { left: window.innerWidth / 2 - 140, top: window.innerHeight / 2 - 60, bottom: window.innerHeight / 2 + 20, width: 280, height: 80 };
                if (el) {
                    el.scrollIntoView({ behavior: 'smooth', block: 'center', inline: 'nearest' });
                    setTimeout(function () {
                        const placed = placeRingOver(el);
                        activeRing = placed.ring;
                        activeRingEl = el;
                        mountCard(placed.rect, step);
                    }, 180);
                } else {
                    mountCard(rect, step);
                }
            };
            if (step.view && ((window.Views && window.Views.current) !== step.view)) {
                navigateToView(step.view, '', '').then(go);
            } else {
                go();
            }
        }

        function mountCard(rect, step) {
            const card = document.createElement('div');
            card.className = 'pa-uipilot-tour';
            const stepHeading = clip(step.title || ('Step ' + (idx + 1)), 90);
            const caption = clip(step.caption || '', 260);
            card.innerHTML =
                '<div class="pa-uipilot-tour-head">'
                + '<span class="pa-uipilot-tour-kicker"></span>'
                + '<button type="button" class="pa-uipilot-tour-close" aria-label="Close tour">&times;</button>'
                + '</div>'
                + '<div class="pa-uipilot-tour-title"></div>'
                + '<p class="pa-uipilot-tour-body"></p>'
                + '<div class="pa-uipilot-tour-foot">'
                + '<span class="pa-uipilot-tour-count"></span>'
                + '<div class="pa-uipilot-tour-btns">'
                + '<button type="button" class="pa-uipilot-tour-btn" data-act="back">Back</button>'
                + '<button type="button" class="pa-uipilot-tour-btn is-primary" data-act="next"></button>'
                + '</div></div>';
            card.querySelector('.pa-uipilot-tour-kicker').textContent = tourTitle;
            card.querySelector('.pa-uipilot-tour-title').textContent = stepHeading;
            card.querySelector('.pa-uipilot-tour-body').textContent = caption;
            card.querySelector('.pa-uipilot-tour-count').textContent = 'Step ' + (idx + 1) + ' of ' + steps.length;
            const backBtn = card.querySelector('[data-act="back"]');
            const nextBtn = card.querySelector('[data-act="next"]');
            backBtn.hidden = idx === 0;
            nextBtn.textContent = idx === steps.length - 1 ? 'Done' : 'Next';
            card.querySelector('.pa-uipilot-tour-close').addEventListener('click', clearHighlight);
            backBtn.addEventListener('click', function () { renderStep(idx - 1); });
            nextBtn.addEventListener('click', function () {
                if (idx === steps.length - 1) clearHighlight();
                else renderStep(idx + 1);
            });
            document.body.appendChild(card);
            positionPopover(card, rect);
            activeTourCard = card;
            activeRingPage = pageKey();   // this step's page; leaving it ends the tour
            watchStale();
        }

        renderStep(0);
        return {
            ok: true,
            summary: 'Started interactive tour "' + tourTitle + '" (' + steps.length + ' step(s)).',
            data: { title: tourTitle, steps: steps.length },
        };
    }

    function execClick(args) {
        const el = findElement(args);
        if (!el) return { ok: false, error: 'Could not find a visible clickable element matching that selector or text.' };
        const lbl = labelFor(el) || selectorFor(el);
        if ((DESTRUCTIVE_RE.test(lbl) || el.classList.contains('btn-danger') || el.classList.contains('pshell-btn--danger'))
            && !(args && args.confirmed)) {
            return {
                ok: false,
                error: 'Blocked click on potentially destructive control "' + lbl + '". Ask the user to confirm first.',
            };
        }
        el.scrollIntoView({ behavior: 'smooth', block: 'center', inline: 'nearest' });
        flashPulse(el);
        el.click();
        return {
            ok: true,
            summary: 'Clicked "' + lbl + '".',
            data: { selector: selectorFor(el), label: lbl },
        };
    }

    function applyFieldValue(args) {
        const el = findElement(Object.assign({}, args, { _inputsOnly: true }));
        if (!el) return { ok: false, error: 'Could not find a visible input, textarea, checkbox, or select.' };
        if (isSecretInput(el)) {
            return { ok: false, error: 'Refused to type into a password/secret/API-key field for security.' };
        }
        const value = String(args && args.value != null ? args.value : '');
        const type = String(el.getAttribute('type') || '').toLowerCase();
        el.scrollIntoView({ behavior: 'smooth', block: 'center', inline: 'nearest' });
        el.focus();
        flashPulse(el);

        if (type === 'checkbox' || type === 'radio') {
            const want = value === 'true' || value === '1' || value === 'yes' || value === 'on';
            el.checked = want;
            el.dispatchEvent(new Event('input', { bubbles: true }));
            el.dispatchEvent(new Event('change', { bubbles: true }));
        } else if (el.tagName === 'SELECT') {
            let matched = false;
            const low = value.toLowerCase();
            for (let i = 0; i < el.options.length; i++) {
                const opt = el.options[i];
                if (opt.value === value || opt.value.toLowerCase() === low || opt.text.trim().toLowerCase() === low) {
                    el.selectedIndex = i;
                    matched = true;
                    break;
                }
            }
            if (!matched) el.value = value;
            el.dispatchEvent(new Event('input', { bubbles: true }));
            el.dispatchEvent(new Event('change', { bubbles: true }));
        } else if (el.isContentEditable) {
            el.textContent = value;
            el.dispatchEvent(new Event('input', { bubbles: true }));
        } else {
            const proto = el.tagName === 'TEXTAREA' ? window.HTMLTextAreaElement.prototype : window.HTMLInputElement.prototype;
            const setter = Object.getOwnPropertyDescriptor(proto, 'value');
            if (setter && setter.set) setter.set.call(el, value);
            else el.value = value;
            el.dispatchEvent(new Event('input', { bubbles: true }));
            el.dispatchEvent(new Event('change', { bubbles: true }));
        }

        if (args && args.submit) {
            el.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', code: 'Enter', bubbles: true }));
            if (el.form && typeof el.form.requestSubmit === 'function') {
                el.form.requestSubmit();
            }
        }
        return { ok: true, selector: selectorFor(el), label: labelFor(el) };
    }

    function execInput(args) {
        const res = applyFieldValue(args);
        if (!res.ok) return res;
        return {
            ok: true,
            summary: 'Entered value into "' + (res.label || res.selector) + '".',
            data: { selector: res.selector, label: res.label },
        };
    }

    function execFillForm(args) {
        const fields = Array.isArray(args && args.fields) ? args.fields : [];
        if (!fields.length) return { ok: false, error: 'No fields provided.' };
        const filled = [];
        const failed = [];
        return fields.reduce(function (chain, f, idx) {
            return chain.then(function () {
                return new Promise(function (resolve) {
                    setTimeout(function () {
                        const r = applyFieldValue(f);
                        if (r.ok) filled.push(r.label || r.selector);
                        else failed.push({ target: f.label || f.selector || f.placeholder || ('#' + idx), error: r.error });
                        resolve();
                    }, idx === 0 ? 0 : 120);
                });
            });
        }, Promise.resolve()).then(function () {
            const ok = filled.length > 0 && failed.length === 0;
            return {
                ok: filled.length > 0,
                summary: 'Filled ' + filled.length + '/' + fields.length + ' field(s)' + (failed.length ? ' (' + failed.length + ' failed).' : '.'),
                data: { filled: filled, failed: failed, all_succeeded: ok },
            };
        });
    }

    function execWaitFor(args) {
        const wantState = String((args && args.state) || 'visible').toLowerCase();
        const timeoutMs = Math.max(500, Math.min(8000, Number(args && args.timeout_ms) || 5000));
        const started = Date.now();
        return new Promise(function (resolve) {
            function tick() {
                const el = findElement(args);
                const visible = !!(el && isVisible(el));
                if ((wantState === 'visible' && visible) || (wantState === 'hidden' && !visible)) {
                    resolve({
                        ok: true,
                        summary: 'Condition met (' + wantState + ') in ' + (Date.now() - started) + ' ms.',
                        data: { state: wantState, elapsed_ms: Date.now() - started },
                    });
                    return;
                }
                if (Date.now() - started >= timeoutMs) {
                    resolve({
                        ok: false,
                        error: 'Timed out after ' + timeoutMs + ' ms waiting for element to be ' + wantState + '.',
                    });
                    return;
                }
                setTimeout(tick, 150);
            }
            tick();
        });
    }

    function execScroll(args) {
        if (args && (args.selector || args.text)) {
            const el = findElement(args);
            if (!el) return { ok: false, error: 'Could not find element to scroll to.' };
            el.scrollIntoView({ behavior: 'smooth', block: 'center', inline: 'nearest' });
            return { ok: true, summary: 'Scrolled "' + (labelFor(el) || selectorFor(el)) + '" into view.', data: { selector: selectorFor(el) } };
        }
        const dir = String((args && args.direction) || 'down').toLowerCase();
        const target = document.querySelector('#content-area, main, .main-content') || window;
        const delta = Math.round(window.innerHeight * 0.7);
        if (target === window) {
            if (dir === 'top') window.scrollTo({ top: 0, behavior: 'smooth' });
            else if (dir === 'bottom') window.scrollTo({ top: document.body.scrollHeight, behavior: 'smooth' });
            else window.scrollBy({ top: dir === 'up' ? -delta : delta, behavior: 'smooth' });
        } else {
            if (dir === 'top') target.scrollTo({ top: 0, behavior: 'smooth' });
            else if (dir === 'bottom') target.scrollTo({ top: target.scrollHeight, behavior: 'smooth' });
            else target.scrollBy({ top: dir === 'up' ? -delta : delta, behavior: 'smooth' });
        }
        return { ok: true, summary: 'Scrolled ' + dir + '.', data: { direction: dir } };
    }

    function execToast(args) {
        showToast(args && args.message, args && args.tone, args && args.duration_ms);
        return { ok: true, summary: 'Displayed Pandora status toast.' };
    }

    function execAnnotate(args) {
        const items = Array.isArray(args && args.annotations) ? args.annotations : [];
        if (!items.length) return { ok: false, error: 'No annotations provided.' };
        if (args.replace !== false) clearAnnotations();
        const pinned = [];
        const missed = [];
        items.forEach(function (item, i) {
            const el = findElement(item);
            if (!el) {
                missed.push(item.text || item.selector || ('#' + (i + 1)));
                return;
            }
            if (i === 0) el.scrollIntoView({ behavior: 'smooth', block: 'center', inline: 'nearest' });
            const tone = String(item.tone || 'info').toLowerCase();
            const badgeText = clip(item.badge || String(activeAnnotations.length + 1), 16);
            const noteText = clip(item.note || '', 180);

            const box = document.createElement('div');
            box.className = 'pa-uipilot-annot-box';
            box.dataset.tone = tone;
            document.body.appendChild(box);

            const pin = document.createElement('div');
            pin.className = 'pa-uipilot-annot-pin';
            pin.dataset.tone = tone;
            const badge = document.createElement('span');
            badge.className = 'pa-uipilot-annot-badge';
            badge.textContent = badgeText;
            const text = document.createElement('span');
            text.className = 'pa-uipilot-annot-text';
            text.textContent = noteText;
            const close = document.createElement('button');
            close.type = 'button';
            close.className = 'pa-uipilot-annot-x';
            close.innerHTML = '&times;';
            close.title = 'Dismiss annotation';
            pin.appendChild(badge);
            pin.appendChild(text);
            pin.appendChild(close);
            document.body.appendChild(pin);

            const rec = { el: el, box: box, pin: pin, page: pageKey() };
            close.addEventListener('click', function () {
                if (box.parentNode) box.parentNode.removeChild(box);
                if (pin.parentNode) pin.parentNode.removeChild(pin);
                activeAnnotations = activeAnnotations.filter(function (x) { return x !== rec; });
                syncAnnotClearBtn();
            });
            activeAnnotations.push(rec);
            pinned.push(labelFor(el) || selectorFor(el));
        });
        setTimeout(repositionAnnotations, 160);
        syncAnnotClearBtn();
        watchStale();
        return {
            ok: pinned.length > 0,
            summary: 'Pinned ' + pinned.length + ' annotation(s)' + (missed.length ? ' (' + missed.length + ' target(s) not found).' : '.'),
            data: { pinned: pinned, missed: missed, active_count: activeAnnotations.length },
        };
    }

    function execClearAnnotations() {
        const prev = activeAnnotations.length;
        clearAnnotations();
        clearHighlight();
        return { ok: true, summary: 'Cleared ' + prev + ' annotation(s) and active spotlight.' };
    }

    function hudLabelFor(toolName, args) {
        const a = args || {};
        if (toolName === 'ui_inspect') return 'Inspecting page…';
        if (toolName === 'ui_navigate') return 'Opening ' + (a.view || a.tab || a.url || 'page') + '…';
        if (toolName === 'ui_highlight') return 'Highlighting ' + (a.text || a.selector || 'element') + '…';
        if (toolName === 'ui_tour') return 'Starting guided tour…';
        if (toolName === 'ui_annotate') return 'Annotating ' + ((a.annotations && a.annotations.length) || 1) + ' part(s) of the page…';
        if (toolName === 'ui_clear_annotations') return 'Clearing annotations…';
        if (toolName === 'ui_click') return 'Clicking ' + (a.text || a.selector || 'control') + '…';
        if (toolName === 'ui_input') return 'Typing into ' + (a.label || a.placeholder || a.selector || 'field') + '…';
        if (toolName === 'ui_fill_form') return 'Filling ' + ((a.fields && a.fields.length) || 0) + ' form field(s)…';
        if (toolName === 'ui_wait_for') return 'Waiting for UI…';
        if (toolName === 'ui_scroll') return 'Scrolling page…';
        if (toolName === 'ui_toast') return 'Updating status…';
        return 'Running UI action…';
    }

    // Which project the page shows: the server keeps the content of other projects out of a project chat.
    function currentPage() {
        const ctx = window.PhonosAgentContext;
        try { return ctx && typeof ctx.collect === 'function' ? ctx.collect() : null; } catch (err) { return null; }
    }

    function postResult(callId, res) {
        return fetch('/api/agent/ui-pilot/result', {
            method: 'POST',
            credentials: 'same-origin',
            headers: {
                'Content-Type': 'application/json',
                'X-CSRFToken': csrfToken(),
            },
            body: JSON.stringify(Object.assign({ call_id: callId, page: currentPage() }, res)),
        }).catch(function () { /* best-effort */ });
    }

    function execute(callId, toolName, args) {
        if (!UI_TOOLS.has(toolName)) return Promise.resolve();
        setOrbState('acting');
        showHud('Phonos Pandora · ' + hudLabelFor(toolName, args));
        let work;
        try {
            if (toolName === 'ui_inspect') work = Promise.resolve(execInspect(args));
            else if (toolName === 'ui_navigate') work = Promise.resolve(execNavigate(args));
            else if (toolName === 'ui_highlight') work = Promise.resolve(execHighlight(args));
            else if (toolName === 'ui_tour') work = Promise.resolve(execTour(args));
            else if (toolName === 'ui_annotate') work = Promise.resolve(execAnnotate(args));
            else if (toolName === 'ui_clear_annotations') work = Promise.resolve(execClearAnnotations());
            else if (toolName === 'ui_click') work = Promise.resolve(execClick(args));
            else if (toolName === 'ui_input') work = Promise.resolve(execInput(args));
            else if (toolName === 'ui_fill_form') work = Promise.resolve(execFillForm(args));
            else if (toolName === 'ui_wait_for') work = Promise.resolve(execWaitFor(args));
            else if (toolName === 'ui_scroll') work = Promise.resolve(execScroll(args));
            else if (toolName === 'ui_toast') work = Promise.resolve(execToast(args));
            else work = Promise.resolve({ ok: false, error: 'Unsupported UI tool: ' + toolName });
        } catch (err) {
            work = Promise.resolve({ ok: false, error: err && err.message ? err.message : String(err) });
        }
        return work.then(function (res) {
            return postResult(callId, res);
        }).finally(function () {
            hideHud(1100);
            setTimeout(function () { setOrbState('idle'); }, 700);
        });
    }

    window.PhonosUIPilot = {
        TOOLS: UI_TOOLS,
        execute: execute,
        clearHighlight: clearHighlight,
        clearAnnotations: clearAnnotations,
        setOrbState: setOrbState,
        showToast: showToast,
    };
})();
