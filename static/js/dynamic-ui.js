/* ==========================================================================
   PHONOS — DYNAMIC UI ENGINE
   - Tactile pointer click ripples & pointer-reactive card spotlights
   - Accessible keyboard activation for clickable role="button" elements
   - Dashboard widget drag-and-drop reordering with localStorage persistence
   - Interactive Frame Zoom focus viewport (zoom controls, wheel zoom, pan)
   - View-aware File Manager drag-and-drop upload overlay
   ========================================================================== */
(function (global) {
    'use strict';

    const LAYOUT_STORAGE_KEY = 'phonos.dashboard.widget_layout_v1';
    const MIN_FRAME_ZOOM = 0.75;
    const MAX_FRAME_ZOOM = 2.25;
    const FRAME_ZOOM_STEP = 0.15;

    function clampZoom(scale, min = MIN_FRAME_ZOOM, max = MAX_FRAME_ZOOM) {
        const n = Number(scale);
        if (!Number.isFinite(n)) return 1;
        return Math.round(Math.max(min, Math.min(max, n)) * 100) / 100;
    }

    function reorderWidgetIds(order, sourceId, targetId, position = 'before') {
        const list = Array.isArray(order) ? order.filter(Boolean) : [];
        if (!sourceId || !targetId || sourceId === targetId) return list.slice();
        const without = list.filter((id) => id !== sourceId);
        const targetIndex = without.indexOf(targetId);
        if (targetIndex === -1) return [...without, sourceId];
        const insertAt = position === 'after' ? targetIndex + 1 : targetIndex;
        without.splice(insertAt, 0, sourceId);
        return without;
    }

    function computeBoxZoomRange(startPx, endPx, axisStartPx, axisEndPx, dataMin, dataMax) {
        const spanPx = axisEndPx - axisStartPx;
        if (!Number.isFinite(spanPx) || Math.abs(spanPx) < 1) return null;
        const loPx = Math.min(startPx, endPx);
        const hiPx = Math.max(startPx, endPx);
        if (hiPx - loPx < 6) return null;
        const t0 = Math.max(0, Math.min(1, (loPx - axisStartPx) / spanPx));
        const t1 = Math.max(0, Math.min(1, (hiPx - axisStartPx) / spanPx));
        const v0 = dataMin + (dataMax - dataMin) * t0;
        const v1 = dataMin + (dataMax - dataMin) * t1;
        const nextMin = Math.min(v0, v1);
        const nextMax = Math.max(v0, v1);
        if (!Number.isFinite(nextMin) || !Number.isFinite(nextMax) || nextMax <= nextMin) return null;
        return { min: nextMin, max: nextMax };
    }

    function serializeLayout(layout) {
        if (!layout || typeof layout !== 'object') return '{}';
        const clean = {};
        for (const zone of ['top', 'main', 'rail']) {
            if (Array.isArray(layout[zone])) {
                clean[zone] = layout[zone].map(String).filter(Boolean);
            }
        }
        return JSON.stringify(clean);
    }

    function parseLayout(raw) {
        if (!raw) return null;
        try {
            const parsed = typeof raw === 'string' ? JSON.parse(raw) : raw;
            if (!parsed || typeof parsed !== 'object') return null;
            const out = {};
            for (const zone of ['top', 'main', 'rail']) {
                if (Array.isArray(parsed[zone])) {
                    out[zone] = parsed[zone].map(String).filter(Boolean);
                }
            }
            return Object.keys(out).length ? out : null;
        } catch (_) {
            return null;
        }
    }

    if (typeof module !== 'undefined' && module.exports) {
        module.exports = {
            clampZoom,
            reorderWidgetIds,
            computeBoxZoomRange,
            serializeLayout,
            parseLayout,
            LAYOUT_STORAGE_KEY,
        };
        return;
    }

    const prefersReducedMotion = () =>
        global.matchMedia && global.matchMedia('(prefers-reduced-motion: reduce)').matches;

    const RIPPLE_SELECTOR = [
        '.btn',
        '.dash-v5-btn',
        '.dash-v4-btn',
        '.dash-v5-kpi',
        '.dash-v5-shortcut',
        '.dash-v5-project',
        '.dash-v5-filter',
        '.dash-v5-copilot-chip',
        '.sidebar .nav-item',
        '.an-suite button',
        '.view-toggle-btn',
        '.fm-filter-chip',
        '.project-card',
        '.ui-zoom-ctrl-btn',
    ].join(', ');

    const SPOTLIGHT_SELECTOR = [
        '.dash-v5-kpi',
        '.dash-v5-shortcut',
        '.dash-v5-panel',
        '.dash-v5-copilot',
        '.project-card',
        '.an-panel',
    ].join(', ');

    const WIDGET_LABELS = {
        kpis: 'Workspace Metrics',
        shortcuts: 'Quick Launch',
        copilot: 'Pandora Workspace Assistant',
        activity: 'Activity & Jobs',
        trends: 'Usage Charts',
        results: 'Recent Results',
        performance: 'Performance Snapshot',
        projects: 'Recent Projects',
    };

    // =========================================================================
    // 1. Tactile Click Ripples, Pointer Spotlights & Keyboard Activation
    // =========================================================================
    let spotlightRaf = 0;
    let lastSpotlightEvent = null;

    function spawnRipple(target, clientX, clientY) {
        if (!target || prefersReducedMotion()) return;
        if (target.disabled || target.getAttribute('aria-disabled') === 'true') return;
        const rect = target.getBoundingClientRect();
        if (rect.width < 12 || rect.height < 12) return;
        const size = Math.min(360, Math.max(rect.width, rect.height) * 1.65);
        const x = Number.isFinite(clientX) && clientX > 0 ? clientX - rect.left : rect.width / 2;
        const y = Number.isFinite(clientY) && clientY > 0 ? clientY - rect.top : rect.height / 2;

        const ring = document.createElement('span');
        ring.className = 'ui-ripple-ring';
        ring.setAttribute('aria-hidden', 'true');
        ring.style.width = `${size}px`;
        ring.style.height = `${size}px`;
        ring.style.left = `${x}px`;
        ring.style.top = `${y}px`;
        target.appendChild(ring);
        const cleanup = () => ring.remove();
        ring.addEventListener('animationend', cleanup, { once: true });
        setTimeout(cleanup, 520);
    }

    function initGlobalInteractions() {
        // Tactile ripple on pointerdown
        document.addEventListener('pointerdown', (e) => {
            if (e.button !== 0 && e.pointerType === 'mouse') return;
            const target = e.target && e.target.closest ? e.target.closest(RIPPLE_SELECTOR) : null;
            if (!target) return;
            // Don't ripple the whole panel if clicking inside an input or button inside it
            if (
                (target.classList.contains('project-card') || target.classList.contains('dash-v5-project')) &&
                e.target.closest('button, a, input, select')
            ) {
                return;
            }
            spawnRipple(target, e.clientX, e.clientY);
        }, { passive: true });

        // Prevent stale focus outline from lingering on sidebar nav buttons after pointer click
        document.addEventListener('click', (e) => {
            const navBtn = e.target && e.target.closest ? e.target.closest('.sidebar .nav-item') : null;
            if (navBtn && e.detail > 0) {
                requestAnimationFrame(() => navBtn.blur());
            }
        }, true);

        // Pointer-tracked ambient sheen on cards
        document.addEventListener('pointermove', (e) => {
            if (e.pointerType !== 'mouse' || prefersReducedMotion()) return;
            lastSpotlightEvent = e;
            if (spotlightRaf) return;
            spotlightRaf = requestAnimationFrame(() => {
                spotlightRaf = 0;
                const ev = lastSpotlightEvent;
                if (!ev || !ev.target || !ev.target.closest) return;
                const card = ev.target.closest(SPOTLIGHT_SELECTOR);
                if (!card) return;
                if (!card.classList.contains('ui-spotlight')) card.classList.add('ui-spotlight');
                const rect = card.getBoundingClientRect();
                card.style.setProperty('--mx', `${Math.round(ev.clientX - rect.left)}px`);
                card.style.setProperty('--my', `${Math.round(ev.clientY - rect.top)}px`);
            });
        }, { passive: true });

        // Keyboard Enter/Space activation for role="button" cards (KPIs, recent projects)
        document.addEventListener('keydown', (e) => {
            if (e.key !== 'Enter' && e.key !== ' ') return;
            const el = e.target;
            if (!el || el.tagName === 'BUTTON' || el.tagName === 'A' || el.tagName === 'INPUT' || el.tagName === 'TEXTAREA') {
                return;
            }
            if (el.getAttribute && el.getAttribute('role') === 'button') {
                e.preventDefault();
                spawnRipple(el, 0, 0);
                el.click();
            }
        });
    }

    // =========================================================================
    // 2. Interactive Frame Zoom Focus Stage
    // =========================================================================
    let activeZoomSession = null;

    function closeFrameZoom() {
        if (!activeZoomSession) return;
        const { backdrop, element, placeholder, onKeyDown, originalClass } = activeZoomSession;
        activeZoomSession = null;
        document.removeEventListener('keydown', onKeyDown, true);
        if (placeholder && placeholder.parentNode) {
            placeholder.parentNode.replaceChild(element, placeholder);
        }
        element.className = originalClass;
        element.removeAttribute('data-frame-zoomed');
        backdrop.remove();
        document.body.style.overflow = '';
        requestAnimationFrame(() => global.dispatchEvent(new Event('resize')));
    }

    function openFrameZoom(element, title) {
        if (!element || !element.parentNode) return;
        if (activeZoomSession) {
            const same = activeZoomSession.element === element;
            closeFrameZoom();
            if (same) return;
        }

        const label =
            title ||
            element.querySelector('h2, h3, .dash-v4-panel-title')?.textContent?.trim() ||
            WIDGET_LABELS[element.getAttribute('data-dash-widget')] ||
            'Focused Frame';

        const rect = element.getBoundingClientRect();
        const placeholder = document.createElement('div');
        placeholder.className = 'ui-frame-placeholder';
        placeholder.style.height = `${Math.max(88, Math.round(rect.height))}px`;
        placeholder.textContent = `${label} — opened in Frame Zoom`;

        const originalClass = element.className;
        element.parentNode.replaceChild(placeholder, element);
        element.setAttribute('data-frame-zoomed', 'true');

        let zoomScale = 1;
        let panX = 0;
        let panY = 0;

        const backdrop = document.createElement('div');
        backdrop.id = 'ui-frame-zoom-backdrop';
        backdrop.className = 'ui-frame-zoom-backdrop';
        backdrop.setAttribute('role', 'dialog');
        backdrop.setAttribute('aria-modal', 'true');
        backdrop.setAttribute('aria-label', `${label} frame zoom`);

        backdrop.innerHTML = `
            <div class="ui-frame-zoom-bar">
                <div class="ui-frame-zoom-title">
                    <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true">
                        <circle cx="11" cy="11" r="8"/><line x1="21" y1="21" x2="16.65" y2="16.65"/>
                        <line x1="11" y1="8" x2="11" y2="14"/><line x1="8" y1="11" x2="14" y2="11"/>
                    </svg>
                    <span></span>
                    <small>Ctrl + Scroll to zoom · Drag background when zoomed · Esc to close</small>
                </div>
                <div class="ui-frame-zoom-actions">
                    <button type="button" class="ui-zoom-ctrl-btn" data-fz="out" title="Zoom out (-)" aria-label="Zoom out">−</button>
                    <span class="ui-zoom-pill" data-fz-readout>100%</span>
                    <button type="button" class="ui-zoom-ctrl-btn" data-fz="in" title="Zoom in (+)" aria-label="Zoom in">+</button>
                    <button type="button" class="ui-zoom-ctrl-btn" data-fz="reset" title="Reset zoom (0)">Reset</button>
                    <button type="button" class="ui-zoom-ctrl-btn ui-zoom-ctrl-btn--close" data-fz="close" title="Close frame zoom (Esc)">Done</button>
                </div>
            </div>
            <div class="ui-frame-zoom-viewport" data-fz-viewport>
                <div class="ui-frame-zoom-canvas" data-fz-canvas></div>
            </div>
        `;

        backdrop.querySelector('.ui-frame-zoom-title span').textContent = label;
        const viewport = backdrop.querySelector('[data-fz-viewport]');
        const canvas = backdrop.querySelector('[data-fz-canvas]');
        const readout = backdrop.querySelector('[data-fz-readout]');
        canvas.appendChild(element);

        function applyTransform() {
            if (zoomScale <= 1) {
                panX = 0;
                panY = 0;
            }
            canvas.style.transform = `translate3d(${Math.round(panX)}px, ${Math.round(panY)}px, 0) scale(${zoomScale})`;
            readout.textContent = `${Math.round(zoomScale * 100)}%`;
            viewport.classList.toggle('is-pannable', zoomScale > 1.01);
        }

        function setZoom(next) {
            zoomScale = clampZoom(next);
            applyTransform();
        }

        backdrop.querySelector('[data-fz="in"]').addEventListener('click', () => setZoom(zoomScale + FRAME_ZOOM_STEP));
        backdrop.querySelector('[data-fz="out"]').addEventListener('click', () => setZoom(zoomScale - FRAME_ZOOM_STEP));
        backdrop.querySelector('[data-fz="reset"]').addEventListener('click', () => {
            panX = 0;
            panY = 0;
            setZoom(1);
        });
        backdrop.querySelector('[data-fz="close"]').addEventListener('click', closeFrameZoom);

        backdrop.addEventListener('click', (e) => {
            if (e.target === backdrop || e.target === viewport) closeFrameZoom();
        });

        // Ctrl/Meta + wheel zoom inside Frame Zoom viewport
        viewport.addEventListener('wheel', (e) => {
            if (!e.ctrlKey && !e.metaKey) return;
            e.preventDefault();
            const delta = e.deltaY < 0 ? FRAME_ZOOM_STEP : -FRAME_ZOOM_STEP;
            setZoom(zoomScale + delta);
        }, { passive: false });

        // Drag-to-pan when zoomed > 100%
        let panning = false;
        let panStartX = 0;
        let panStartY = 0;
        let origPanX = 0;
        let origPanY = 0;

        viewport.addEventListener('pointerdown', (e) => {
            if (zoomScale <= 1.01 || e.button !== 0) return;
            if (e.target.closest('button, input, select, textarea, a, canvas')) return;
            panning = true;
            panStartX = e.clientX;
            panStartY = e.clientY;
            origPanX = panX;
            origPanY = panY;
            viewport.classList.add('is-panning');
            viewport.setPointerCapture?.(e.pointerId);
        });

        viewport.addEventListener('pointermove', (e) => {
            if (!panning) return;
            panX = origPanX + (e.clientX - panStartX);
            panY = origPanY + (e.clientY - panStartY);
            applyTransform();
        });

        const stopPan = () => {
            if (!panning) return;
            panning = false;
            viewport.classList.remove('is-panning');
        };
        viewport.addEventListener('pointerup', stopPan);
        viewport.addEventListener('pointercancel', stopPan);

        const onKeyDown = (e) => {
            if (e.key === 'Escape') {
                e.preventDefault();
                e.stopPropagation();
                closeFrameZoom();
                return;
            }
            const tag = e.target?.tagName;
            if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT') return;
            if (e.key === '+' || e.key === '=') {
                e.preventDefault();
                setZoom(zoomScale + FRAME_ZOOM_STEP);
            } else if (e.key === '-' || e.key === '_') {
                e.preventDefault();
                setZoom(zoomScale - FRAME_ZOOM_STEP);
            } else if (e.key === '0') {
                e.preventDefault();
                panX = 0;
                panY = 0;
                setZoom(1);
            }
        };
        document.addEventListener('keydown', onKeyDown, true);

        document.body.appendChild(backdrop);
        document.body.style.overflow = 'hidden';
        activeZoomSession = { backdrop, element, placeholder, onKeyDown, originalClass };
        applyTransform();
        requestAnimationFrame(() => global.dispatchEvent(new Event('resize')));
    }

    // =========================================================================
    // 3. Dashboard Widget Drag-and-Drop Reordering & Frame Zoom Controls
    // =========================================================================
    function readSavedDashboardLayout() {
        try {
            return parseLayout(global.localStorage?.getItem(LAYOUT_STORAGE_KEY));
        } catch (_) {
            return null;
        }
    }

    function saveDashboardLayout(dash) {
        if (!dash) return;
        const main = dash.querySelector('.dash-v5-main');
        const rail = dash.querySelector('.dash-v5-rail');
        const layout = {
            top: Array.from(dash.children)
                .filter((el) => el.hasAttribute('data-dash-widget'))
                .map((el) => el.getAttribute('data-dash-widget')),
            main: main
                ? Array.from(main.children)
                    .filter((el) => el.hasAttribute('data-dash-widget'))
                    .map((el) => el.getAttribute('data-dash-widget'))
                : [],
            rail: rail
                ? Array.from(rail.children)
                    .filter((el) => el.hasAttribute('data-dash-widget'))
                    .map((el) => el.getAttribute('data-dash-widget'))
                : [],
        };
        try {
            global.localStorage?.setItem(LAYOUT_STORAGE_KEY, serializeLayout(layout));
        } catch (_) {
            /* storage unavailable */
        }
    }

    function applySavedDashboardLayout(dash) {
        const saved = readSavedDashboardLayout();
        if (!saved || !dash) return;

        const widgetsById = new Map();
        dash.querySelectorAll('[data-dash-widget]').forEach((el) => {
            widgetsById.set(el.getAttribute('data-dash-widget'), el);
        });

        const grid = dash.querySelector('.dash-v5-grid');
        const main = dash.querySelector('.dash-v5-main');
        const rail = dash.querySelector('.dash-v5-rail');

        if (Array.isArray(saved.top) && grid) {
            saved.top.forEach((id) => {
                const el = widgetsById.get(id);
                if (el && (id === 'kpis' || id === 'shortcuts')) {
                    dash.insertBefore(el, grid);
                }
            });
        }
        if (Array.isArray(saved.main) && main) {
            saved.main.forEach((id) => {
                const el = widgetsById.get(id);
                if (el && id !== 'kpis' && id !== 'shortcuts') {
                    main.appendChild(el);
                }
            });
        }
        if (Array.isArray(saved.rail) && rail) {
            saved.rail.forEach((id) => {
                const el = widgetsById.get(id);
                if (el && id !== 'kpis' && id !== 'shortcuts') {
                    rail.appendChild(el);
                }
            });
        }
    }

    function resetDashboardLayout() {
        try {
            global.localStorage?.removeItem(LAYOUT_STORAGE_KEY);
        } catch (_) {
            /* ignore */
        }
        if (global.Views && typeof global.Views.renderDashboard === 'function') {
            global.Views.renderDashboard();
        }
        if (global.Toast && typeof global.Toast.info === 'function') {
            global.Toast.info('Dashboard layout reset');
        }
    }

    function createFrameControls(widgetEl, opts = {}) {
        const controls = document.createElement('div');
        controls.className = 'ui-frame-controls' + (opts.floating ? ' ui-frame-controls--floating' : '');

        if (opts.draggable) {
            const dragBtn = document.createElement('button');
            dragBtn.type = 'button';
            dragBtn.className = 'ui-frame-btn ui-frame-btn--drag';
            dragBtn.title = 'Drag to reorder frame (or Alt + ↑/↓)';
            dragBtn.setAttribute('aria-label', `Reorder ${opts.title || 'widget'}`);
            dragBtn.innerHTML = `<svg width="14" height="14" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true">
                <circle cx="9" cy="6" r="1.7"/><circle cx="15" cy="6" r="1.7"/>
                <circle cx="9" cy="12" r="1.7"/><circle cx="15" cy="12" r="1.7"/>
                <circle cx="9" cy="18" r="1.7"/><circle cx="15" cy="18" r="1.7"/>
            </svg>`;
            dragBtn.addEventListener('pointerdown', () => {
                widgetEl.dataset.dragArmed = '1';
                widgetEl.setAttribute('draggable', 'true');
            });
            dragBtn.addEventListener('pointerup', () => {
                delete widgetEl.dataset.dragArmed;
                widgetEl.setAttribute('draggable', 'false');
            });
            // Accessible keyboard reordering
            dragBtn.addEventListener('keydown', (e) => {
                if (!e.altKey || (e.key !== 'ArrowUp' && e.key !== 'ArrowDown')) return;
                e.preventDefault();
                const parent = widgetEl.parentElement;
                if (!parent) return;
                const siblings = Array.from(parent.children).filter((c) => c.hasAttribute('data-dash-widget'));
                const idx = siblings.indexOf(widgetEl);
                if (e.key === 'ArrowUp' && idx > 0) {
                    parent.insertBefore(widgetEl, siblings[idx - 1]);
                } else if (e.key === 'ArrowDown' && idx >= 0 && idx < siblings.length - 1) {
                    parent.insertBefore(siblings[idx + 1], widgetEl);
                }
                saveDashboardLayout(widgetEl.closest('.dash-v5'));
                dragBtn.focus();
            });
            controls.appendChild(dragBtn);
        }

        if (opts.zoomable !== false) {
            const zoomBtn = document.createElement('button');
            zoomBtn.type = 'button';
            zoomBtn.className = 'ui-frame-btn ui-frame-btn--zoom';
            zoomBtn.title = 'Frame Zoom (expand & inspect)';
            zoomBtn.setAttribute('aria-label', `Zoom ${opts.title || 'frame'}`);
            zoomBtn.innerHTML = `<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true">
                <polyline points="15 3 21 3 21 9"/><polyline points="9 21 3 21 3 15"/>
                <line x1="21" y1="3" x2="14" y2="10"/><line x1="3" y1="21" x2="10" y2="14"/>
            </svg>`;
            zoomBtn.addEventListener('click', (e) => {
                e.stopPropagation();
                openFrameZoom(widgetEl, opts.title);
            });
            controls.appendChild(zoomBtn);
        }

        return controls;
    }

    function enhanceDashboard() {
        const dash = document.querySelector('#content-area .dash-v5');
        if (!dash || dash.dataset.uiEnhanced === '1') return;
        dash.dataset.uiEnhanced = '1';

        applySavedDashboardLayout(dash);

        const widgets = Array.from(dash.querySelectorAll('[data-dash-widget]'));
        let draggedEl = null;

        const clearIndicators = () => {
            dash.querySelectorAll('.is-drop-before, .is-drop-after').forEach((el) => {
                el.classList.remove('is-drop-before', 'is-drop-after');
            });
            dash.querySelectorAll('.dash-v5-drop-zone-active').forEach((el) => {
                el.classList.remove('dash-v5-drop-zone-active');
            });
        };

        const isTopStrip = (el) => {
            const id = el?.getAttribute('data-dash-widget');
            return id === 'kpis' || id === 'shortcuts';
        };

        widgets.forEach((widget, idx) => {
            const id = widget.getAttribute('data-dash-widget');
            const title =
                widget.querySelector('.dash-v5-panel-head h2')?.textContent?.trim() ||
                WIDGET_LABELS[id] ||
                'Widget';

            widget.classList.add('ui-frame-enhanced', 'ui-enter');
            widget.style.setProperty('--ui-enter-delay', `${Math.min(idx * 35, 220)}ms`);

            // Attach Frame Controls into panel header when present, or floating top-right
            const head = widget.matches('.dash-v5-panel') ? widget.querySelector(':scope > .dash-v5-panel-head') : null;
            if (!widget.querySelector(':scope > .ui-frame-controls, :scope > .dash-v5-panel-head > .ui-frame-controls')) {
                const controls = createFrameControls(widget, {
                    draggable: true,
                    zoomable: true,
                    floating: !head,
                    title,
                });
                if (head) {
                    head.appendChild(controls);
                    // Double-click panel header to toggle Frame Zoom
                    head.addEventListener('dblclick', (e) => {
                        if (e.target.closest('button, input, select, a')) return;
                        openFrameZoom(widget, title);
                    });
                } else {
                    widget.appendChild(controls);
                }
            }

            // Allow drag directly from the panel header as well as the grip handle
            if (head) {
                head.style.cursor = 'grab';
                head.addEventListener('pointerdown', (e) => {
                    if (e.target.closest('button, input, select, a')) return;
                    widget.dataset.dragArmed = '1';
                    widget.setAttribute('draggable', 'true');
                });
                head.addEventListener('pointerup', () => {
                    delete widget.dataset.dragArmed;
                    widget.setAttribute('draggable', 'false');
                });
            }

            widget.addEventListener('dragstart', (e) => {
                if (widget.dataset.dragArmed !== '1') {
                    e.preventDefault();
                    return;
                }
                draggedEl = widget;
                widget.classList.add('is-dragging-frame');
                dash.classList.add('is-reordering-widgets');
                if (e.dataTransfer) {
                    e.dataTransfer.effectAllowed = 'move';
                    try {
                        e.dataTransfer.setData('text/plain', id || 'widget');
                    } catch (_) {
                        /* ignore */
                    }
                }
            });

            widget.addEventListener('dragend', () => {
                delete widget.dataset.dragArmed;
                widget.setAttribute('draggable', 'false');
                widget.classList.remove('is-dragging-frame');
                dash.classList.remove('is-reordering-widgets');
                clearIndicators();
                draggedEl = null;
            });

            widget.addEventListener('dragover', (e) => {
                if (!draggedEl || draggedEl === widget) return;
                // Keep top strips (kpis/shortcuts) swapping with top strips, and column panels with column panels
                if (isTopStrip(draggedEl) !== isTopStrip(widget)) return;
                e.preventDefault();
                if (e.dataTransfer) e.dataTransfer.dropEffect = 'move';
                clearIndicators();
                const rect = widget.getBoundingClientRect();
                const after = e.clientY > rect.top + rect.height / 2;
                widget.classList.add(after ? 'is-drop-after' : 'is-drop-before');
                widget.parentElement?.classList.add('dash-v5-drop-zone-active');
            });

            widget.addEventListener('drop', (e) => {
                if (!draggedEl || draggedEl === widget) return;
                if (isTopStrip(draggedEl) !== isTopStrip(widget)) return;
                e.preventDefault();
                e.stopPropagation();
                const rect = widget.getBoundingClientRect();
                const after = e.clientY > rect.top + rect.height / 2;
                const parent = widget.parentElement;
                if (parent) {
                    parent.insertBefore(draggedEl, after ? widget.nextSibling : widget);
                    saveDashboardLayout(dash);
                    requestAnimationFrame(() => global.dispatchEvent(new Event('resize')));
                }
                clearIndicators();
            });
        });

        // Allow dropping onto an empty or bottom area of .dash-v5-main or .dash-v5-rail
        [dash.querySelector('.dash-v5-main'), dash.querySelector('.dash-v5-rail')].forEach((zone) => {
            if (!zone) return;
            zone.addEventListener('dragover', (e) => {
                if (!draggedEl || isTopStrip(draggedEl)) return;
                e.preventDefault();
                zone.classList.add('dash-v5-drop-zone-active');
            });
            zone.addEventListener('dragleave', (e) => {
                if (!zone.contains(e.relatedTarget)) {
                    zone.classList.remove('dash-v5-drop-zone-active');
                }
            });
            zone.addEventListener('drop', (e) => {
                if (!draggedEl || isTopStrip(draggedEl)) return;
                if (e.target.closest('[data-dash-widget]')) return;
                e.preventDefault();
                zone.appendChild(draggedEl);
                saveDashboardLayout(dash);
                clearIndicators();
                requestAnimationFrame(() => global.dispatchEvent(new Event('resize')));
            });
        });
    }

    // =========================================================================
    // 4. View-Aware File Manager Drag-and-Drop Overlay
    // =========================================================================
    let dropOverlay = null;
    let fileDragDepth = 0;

    function ensureDropOverlay() {
        if (dropOverlay && dropOverlay.isConnected) return dropOverlay;
        dropOverlay = document.createElement('div');
        dropOverlay.id = 'ui-file-drop-overlay';
        dropOverlay.className = 'ui-file-drop-overlay';
        dropOverlay.setAttribute('aria-hidden', 'true');
        dropOverlay.innerHTML = `
            <div class="ui-file-drop-overlay__icon">
                <svg width="28" height="28" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                    <path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/>
                    <polyline points="17 8 12 3 7 8"/><line x1="12" y1="3" x2="12" y2="15"/>
                </svg>
            </div>
            <div class="ui-file-drop-overlay__title" data-drop-title>Drop files to upload</div>
            <div class="ui-file-drop-overlay__sub" data-drop-sub>Release to attach files to your current workspace</div>
        `;
        document.body.appendChild(dropOverlay);
        return dropOverlay;
    }

    function initFileDropHandler() {
        const isExternalFileDrag = (e) =>
            e.dataTransfer && Array.from(e.dataTransfer.types || []).includes('Files');

        window.addEventListener('dragenter', (e) => {
            if (!isExternalFileDrag(e)) return;
            const currentView = global.Views?.current;
            if (currentView !== 'files') return;
            fileDragDepth++;
            const ov = ensureDropOverlay();
            const projName = document.querySelector('#fm-breadcrumb .fm-breadcrumb-item.active')?.textContent?.trim();
            ov.querySelector('[data-drop-title]').textContent = 'Drop files to upload';
            ov.querySelector('[data-drop-sub]').textContent =
                projName && projName !== 'All Files'
                    ? `Target project: ${projName}`
                    : 'Choose a project in the upload dialog after dropping';
            ov.classList.add('is-visible');
        });

        window.addEventListener('dragover', (e) => {
            if (!isExternalFileDrag(e)) return;
            if (global.Views?.current !== 'files') return;
            e.preventDefault();
        });

        window.addEventListener('dragleave', (e) => {
            if (!isExternalFileDrag(e)) return;
            if (global.Views?.current !== 'files') return;
            fileDragDepth = Math.max(0, fileDragDepth - 1);
            if (fileDragDepth === 0 && dropOverlay) {
                dropOverlay.classList.remove('is-visible');
            }
        });

        window.addEventListener('drop', (e) => {
            fileDragDepth = 0;
            if (dropOverlay) dropOverlay.classList.remove('is-visible');
            if (!isExternalFileDrag(e)) return;
            if (global.Views?.current !== 'files') return;
            // Don't hijack drops already aimed at an open upload modal dropzone
            if (e.target && e.target.closest && e.target.closest('#files-drop-zone, .modal')) return;
            e.preventDefault();
            const dropped = Array.from(e.dataTransfer.files || []);
            if (dropped.length && global.App && typeof global.App.uploadFiles === 'function') {
                global.App.uploadFiles(dropped);
            }
        });
    }

    // =========================================================================
    // 5. Observe Content Area for Dynamic View Enhancements
    // =========================================================================
    function enhanceCurrentView() {
        enhanceDashboard();
        // Add subtle staggered entrance to project cards
        const projectCards = document.querySelectorAll('#content-area .project-card:not(.ui-enter)');
        projectCards.forEach((card, i) => {
            card.classList.add('ui-enter');
            card.style.setProperty('--ui-enter-delay', `${Math.min(i * 40, 240)}ms`);
        });
    }

    function start() {
        initGlobalInteractions();
        initFileDropHandler();
        enhanceCurrentView();

        const contentArea = document.getElementById('content-area');
        if (contentArea && 'MutationObserver' in global) {
            let scheduled = false;
            const mo = new MutationObserver(() => {
                if (scheduled) return;
                scheduled = true;
                requestAnimationFrame(() => {
                    scheduled = false;
                    enhanceCurrentView();
                });
            });
            mo.observe(contentArea, { childList: true, subtree: false });
        }
    }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', start);
    } else {
        start();
    }

    global.PhonosDynamicUI = {
        clampZoom,
        reorderWidgetIds,
        computeBoxZoomRange,
        serializeLayout,
        parseLayout,
        openFrameZoom,
        closeFrameZoom,
        enhanceDashboard,
        resetDashboardLayout,
        spawnRipple,
    };
})(globalThis);
