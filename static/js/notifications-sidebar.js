/**
 * Phonos Notifications Popup
 * Anchored Apple HIG popover with filtering, date grouping, live updates,
 * inline invitation actions, per-item read/dismiss controls, and desktop alert prefs.
 */

(function () {
    'use strict';

    const PAGE_SIZE = 30;

    const ICONS = {
        checkCircle: '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M22 11.08V12a10 10 0 1 1-5.93-9.14"/><polyline points="22 4 12 14.01 9 11.01"/></svg>',
        alertCircle: '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="10"/><line x1="12" y1="8" x2="12" y2="12"/><line x1="12" y1="16" x2="12.01" y2="16"/></svg>',
        alertTriangle: '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M10.29 3.86 1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0z"/><line x1="12" y1="9" x2="12" y2="13"/><line x1="12" y1="17" x2="12.01" y2="17"/></svg>',
        cube: '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M21 16V8a2 2 0 0 0-1-1.73l-7-4a2 2 0 0 0-2 0l-7 4A2 2 0 0 0 3 8v8a2 2 0 0 0 1 1.73l7 4a2 2 0 0 0 2 0l7-4A2 2 0 0 0 21 16z"/><polyline points="3.27 6.96 12 12.01 20.73 6.96"/><line x1="12" y1="22.08" x2="12" y2="12"/></svg>',
        flow: '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="18" cy="18" r="3"/><circle cx="6" cy="6" r="3"/><path d="M13 6h3a2 2 0 0 1 2 2v7"/><line x1="6" y1="9" x2="6" y2="21"/></svg>',
        userPlus: '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M16 21v-2a4 4 0 0 0-4-4H5a4 4 0 0 0-4 4v2"/><circle cx="8.5" cy="7" r="4"/><line x1="20" y1="8" x2="20" y2="14"/><line x1="23" y1="11" x2="17" y2="11"/></svg>',
        folder: '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z"/></svg>',
        users: '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M17 21v-2a4 4 0 0 0-4-4H5a4 4 0 0 0-4 4v2"/><circle cx="9" cy="7" r="4"/><path d="M23 21v-2a4 4 0 0 0-3-3.87"/><path d="M16 3.13a4 4 0 0 1 0 7.75"/></svg>',
        support: '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/></svg>',
        key: '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m21 2-2 2m-7.61 7.61a5.5 5.5 0 1 1-7.778 7.778 5.5 5.5 0 0 1 7.777-7.777zm0 0L15.5 7.5m0 0 3 3L22 7l-3-3m-3.5 3.5L19 4"/></svg>',
        bell: '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M18 8A6 6 0 0 0 6 8c0 7-3 9-3 9h18s-3-2-3-9"/><path d="M13.73 21a2 2 0 0 1-3.46 0"/></svg>',
        bellOff: '<svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M18 8A6 6 0 0 0 6 8c0 7-3 9-3 9h18s-3-2-3-9"/><path d="M13.73 21a2 2 0 0 1-3.46 0"/></svg>',
        checkSmall: '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="20 6 9 17 4 12"/></svg>',
        dotSmall: '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><circle cx="12" cy="12" r="5" fill="currentColor"/></svg>',
        dismissSmall: '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" aria-hidden="true"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg>',
        arrowRight: '<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><line x1="5" y1="12" x2="19" y2="12"/><polyline points="12 5 19 12 12 19"/></svg>'
    };

    const NotificationsSidebar = {
        isOpen: false,
        sidebar: null,
        backdrop: null,
        toggleBtn: null,
        badge: null,
        list: null,
        unreadPill: null,
        markAllBtn: null,
        prefsBtn: null,
        prefsBar: null,
        desktopToggle: null,
        desktopStatus: null,
        filterUnreadCount: null,
        footerMeta: null,
        clearBtn: null,
        clearConfirm: null,
        confirmClearBtn: null,
        cancelClearBtn: null,

        activeFilter: 'all',
        notifications: [],
        unreadCount: 0,
        totalCount: 0,
        hasMore: false,
        hasLoadedOnce: false,
        isLoading: false,
        isLoadingMore: false,
        lastError: null,

        pollTimer: null,
        _relativeTimeTimer: null,
        _socketDebounceTimer: null,
        _closeTimer: null,
        _lastBadgeCount: 0,
        _socketBound: false,
        _repositionRaf: null,
        _htmlObserver: null,

        init() {
            this.sidebar = document.getElementById('notifications-sidebar');
            this.backdrop = document.getElementById('notifications-backdrop');
            this.toggleBtn = document.getElementById('notifications-btn');
            this.badge = document.getElementById('notification-count');
            this.list = document.getElementById('notifications-list');
            this.unreadPill = document.getElementById('notifications-unread-pill');
            this.markAllBtn = document.getElementById('mark-all-read-btn');
            this.prefsBtn = document.getElementById('notifications-prefs-btn');
            this.prefsBar = document.getElementById('notifications-prefs-bar');
            this.desktopToggle = document.getElementById('notif-desktop-toggle');
            this.desktopStatus = document.getElementById('notif-desktop-status');
            this.filterUnreadCount = document.getElementById('notif-filter-unread-count');
            this.footerMeta = document.getElementById('notifications-footer-meta');
            this.clearBtn = document.getElementById('clear-notifications-btn');
            this.clearConfirm = document.getElementById('notifications-clear-confirm');
            this.confirmClearBtn = document.getElementById('confirm-clear-notifications-btn');
            this.cancelClearBtn = document.getElementById('cancel-clear-notifications-btn');

            if (!this.sidebar || !this.toggleBtn) return;

            this.attachEvents();
            this.updateBadge();
            this.startPolling();
        },

        t(key, fallback, params) {
            if (window.i18n && typeof window.i18n.t === 'function') {
                const translated = window.i18n.t(key, params);
                if (translated && translated !== key) return translated;
            }
            if (!params) return fallback;
            return String(fallback).replace(/\{(\w+)\}/g, (match, name) => (
                Object.prototype.hasOwnProperty.call(params, name) ? String(params[name]) : match
            ));
        },

        getCsrfToken() {
            return (
                (window.PHONOS_CONFIG && window.PHONOS_CONFIG.csrfToken) ||
                (document.querySelector('meta[name="csrf-token"]') && document.querySelector('meta[name="csrf-token"]').content) ||
                ''
            );
        },

        escapeHtml(str) {
            if (str === null || str === undefined) return '';
            return String(str)
                .replace(/&/g, '&amp;')
                .replace(/</g, '&lt;')
                .replace(/>/g, '&gt;')
                .replace(/"/g, '&quot;')
                .replace(/'/g, '&#39;');
        },

        // Fallback when the socket is down: refresh the unread badge every 60s.
        startPolling() {
            if (this.pollTimer) return;
            this.pollTimer = setInterval(() => {
                if (window.socket && window.socket.connected) return;
                this.updateBadge();
            }, 60000);
            window.addEventListener('beforeunload', () => this.stopPolling());
        },

        stopPolling() {
            if (this.pollTimer) {
                clearInterval(this.pollTimer);
                this.pollTimer = null;
            }
            if (this._relativeTimeTimer) {
                clearInterval(this._relativeTimeTimer);
                this._relativeTimeTimer = null;
            }
        },

        attachEvents() {
            this.toggleBtn.addEventListener('click', (e) => {
                e.preventDefault();
                e.stopPropagation();
                this.toggle();
            });

            const closeBtn = document.getElementById('close-notifications-btn');
            if (closeBtn) {
                closeBtn.addEventListener('click', () => this.close());
            }

            if (this.backdrop) {
                this.backdrop.addEventListener('click', () => this.close());
            }

            if (this.markAllBtn) {
                this.markAllBtn.addEventListener('click', () => this.markAllRead());
            }

            // Collapsible preferences strip
            if (this.prefsBtn && this.prefsBar) {
                this.prefsBtn.addEventListener('click', () => {
                    const willShow = this.prefsBar.hidden;
                    this.prefsBar.hidden = !willShow;
                    this.prefsBtn.classList.toggle('is-active', willShow);
                    this.prefsBtn.setAttribute('aria-expanded', willShow ? 'true' : 'false');
                    if (willShow) this.syncDesktopPrefsUI();
                });
            }

            if (this.desktopToggle) {
                this.desktopToggle.addEventListener('change', (e) => {
                    this.handleDesktopToggle(Boolean(e.target.checked));
                });
            }

            // Filter tabs
            const filterBar = this.sidebar.querySelector('.notif-filters');
            if (filterBar) {
                filterBar.addEventListener('click', (e) => {
                    const tab = e.target.closest('.notif-filter-tab[data-filter]');
                    if (!tab) return;
                    this.setFilter(tab.dataset.filter);
                });
                filterBar.addEventListener('keydown', (e) => {
                    if (e.key !== 'ArrowLeft' && e.key !== 'ArrowRight') return;
                    const tabs = Array.from(filterBar.querySelectorAll('.notif-filter-tab[data-filter]'));
                    const idx = tabs.indexOf(document.activeElement);
                    if (idx < 0) return;
                    e.preventDefault();
                    const nextIdx = (idx + (e.key === 'ArrowRight' ? 1 : -1) + tabs.length) % tabs.length;
                    tabs[nextIdx].focus();
                    this.setFilter(tabs[nextIdx].dataset.filter);
                });
            }

            // Footer inline clear-all confirmation
            if (this.clearBtn) {
                this.clearBtn.addEventListener('click', () => this.showClearConfirm(true));
            }
            if (this.cancelClearBtn) {
                this.cancelClearBtn.addEventListener('click', () => this.showClearConfirm(false));
            }
            if (this.confirmClearBtn) {
                this.confirmClearBtn.addEventListener('click', () => this.clearAll());
            }

            // Single delegated click & keyboard handler for the list
            if (this.list) {
                this.list.addEventListener('click', (e) => this.handleListClick(e));
                this.list.addEventListener('keydown', (e) => {
                    if (e.key !== 'Enter' && e.key !== ' ') return;
                    const item = e.target.closest('.notification-item.is-clickable');
                    if (!item || e.target !== item) return;
                    e.preventDefault();
                    this.activateNotification(item.dataset.id);
                });
            }

            // Click outside closes popup cleanly (ignore detached nodes from inner re-renders)
            document.addEventListener('click', (e) => {
                if (!this.isOpen) return;
                if (!e.target || !document.contains(e.target)) return;
                if (this.sidebar.contains(e.target) || this.toggleBtn.contains(e.target)) return;
                this.close();
            });

            // Escape closes confirm bar first, then popup (returning focus to bell)
            document.addEventListener('keydown', (e) => {
                if (e.key !== 'Escape' || !this.isOpen) return;
                if (this.clearConfirm && !this.clearConfirm.hidden) {
                    this.showClearConfirm(false);
                    return;
                }
                this.close();
                try { this.toggleBtn.focus(); } catch (err) { /* ignore */ }
            });

            // Reposition dynamically on viewport / layout shifts
            const schedulePos = () => this.scheduleReposition();
            window.addEventListener('resize', schedulePos, { passive: true });
            window.addEventListener('scroll', schedulePos, { passive: true });
            if (typeof MutationObserver !== 'undefined') {
                this._htmlObserver = new MutationObserver(schedulePos);
                this._htmlObserver.observe(document.documentElement, {
                    attributes: true,
                    attributeFilter: ['class', 'style']
                });
            }

            // Re-render translated strings when language loads or changes
            window.addEventListener('i18n:ready', () => {
                if (this.isOpen) {
                    this.updateChrome();
                    this.render();
                    this.syncDesktopPrefsUI();
                }
            });
            if (window.i18n && typeof window.i18n.onChange === 'function') {
                window.i18n.onChange(() => {
                    this.updateChrome();
                    if (this.isOpen) {
                        this.render();
                        this.syncDesktopPrefsUI();
                    }
                });
            }

            // Real-time socket events
            this.bindSocket();
            window.addEventListener('phonos:socket-ready', () => this.bindSocket());

            // Custom event dispatched by app.js or other modules
            window.addEventListener('notification', (e) => {
                this.handleNewNotification(e.detail);
            });
        },

        bindSocket() {
            if (this._socketBound || !window.socket) return;
            this._socketBound = true;
            window.socket.on('notification', (data) => {
                this.handleNewNotification(data);
            });
            window.socket.on('notification_update', () => {
                this.scheduleSocketRefresh();
            });
        },

        scheduleSocketRefresh() {
            clearTimeout(this._socketDebounceTimer);
            this._socketDebounceTimer = setTimeout(() => {
                if (this.isOpen) {
                    this.fetch({ silent: true });
                } else {
                    this.updateBadge();
                }
            }, 220);
        },

        scheduleReposition() {
            if (!this.isOpen) return;
            if (this._repositionRaf) return;
            this._repositionRaf = requestAnimationFrame(() => {
                this._repositionRaf = null;
                this.positionPopover();
            });
        },

        positionPopover() {
            if (!this.sidebar || !this.toggleBtn) return;
            const rect = this.toggleBtn.getBoundingClientRect();
            const top = Math.max(8, Math.round(rect.bottom + 8));
            this.sidebar.style.setProperty('--notif-top', top + 'px');

            if (window.innerWidth > 640) {
                const desiredRight = Math.round(window.innerWidth - rect.right);
                const maxRight = Math.max(12, window.innerWidth - 432);
                const clampedRight = Math.max(12, Math.min(desiredRight, maxRight));
                this.sidebar.style.setProperty('--notif-right', clampedRight + 'px');
            }
        },

        toggle() {
            if (this.isOpen) {
                this.close();
            } else {
                this.open();
            }
        },

        open() {
            clearTimeout(this._closeTimer);

            // Close user dropdown if open so header popovers never overlap
            const userDropdown = document.getElementById('user-dropdown');
            if (userDropdown) userDropdown.classList.remove('active');

            this.positionPopover();
            this.showClearConfirm(false);
            this.sidebar.classList.remove('hidden');
            this.sidebar.setAttribute('aria-hidden', 'false');
            this.toggleBtn.classList.add('is-open');
            this.toggleBtn.setAttribute('aria-expanded', 'true');

            if (this.backdrop) {
                this.backdrop.hidden = false;
                requestAnimationFrame(() => this.backdrop.classList.add('active'));
            }

            this.isOpen = true;
            requestAnimationFrame(() => {
                if (!this.isOpen) return;
                this.sidebar.classList.add('active');
            });

            if (this.hasLoadedOnce) {
                this.updateChrome();
                this.render();
                this.fetch({ silent: true });
            } else {
                this.fetch({ silent: false });
            }

            if (this.prefsBar && !this.prefsBar.hidden) {
                this.syncDesktopPrefsUI();
            }

            // Refresh relative timestamps every minute while open
            if (!this._relativeTimeTimer) {
                this._relativeTimeTimer = setInterval(() => {
                    if (this.isOpen && this.hasLoadedOnce && !this.isLoading) {
                        this.refreshRelativeTimestamps();
                    }
                }, 60000);
            }
        },

        close() {
            if (!this.isOpen) return;
            this.isOpen = false;
            this.sidebar.classList.remove('active');
            this.sidebar.setAttribute('aria-hidden', 'true');
            this.toggleBtn.classList.remove('is-open');
            this.toggleBtn.setAttribute('aria-expanded', 'false');
            this.showClearConfirm(false);

            if (this.backdrop) {
                this.backdrop.classList.remove('active');
            }

            clearTimeout(this._closeTimer);
            this._closeTimer = setTimeout(() => {
                if (!this.isOpen) {
                    this.sidebar.classList.add('hidden');
                    if (this.backdrop) this.backdrop.hidden = true;
                }
            }, 210);
        },

        setFilter(filter) {
            const valid = ['all', 'unread', 'jobs', 'projects', 'system'];
            if (!valid.includes(filter)) filter = 'all';
            this.activeFilter = filter;

            const tabs = this.sidebar.querySelectorAll('.notif-filter-tab[data-filter]');
            tabs.forEach((tab) => {
                const active = tab.dataset.filter === filter;
                tab.classList.toggle('is-active', active);
                tab.setAttribute('aria-selected', active ? 'true' : 'false');
            });

            this.render();
        },

        showClearConfirm(show) {
            if (!this.clearBtn || !this.clearConfirm) return;
            const hasItems = this.notifications.length > 0;
            if (show && hasItems) {
                this.clearBtn.hidden = true;
                this.clearConfirm.hidden = false;
            } else {
                this.clearConfirm.hidden = true;
                this.clearBtn.hidden = !hasItems;
            }
        },

        async fetch(options = {}) {
            if (!this.list) return;
            const silent = Boolean(options.silent);
            const append = Boolean(options.append);

            if (append) {
                if (this.isLoadingMore || !this.hasMore) return;
                this.isLoadingMore = true;
                this.renderLoadMoreState();
            } else {
                this.isLoading = true;
                this.lastError = null;
                if (!silent) {
                    this.renderSkeleton();
                }
            }

            const offset = append ? this.notifications.length : 0;
            try {
                const response = await fetch(`/api/notifications?limit=${PAGE_SIZE}&offset=${offset}`, {
                    credentials: 'same-origin'
                });
                if (!response.ok) {
                    throw new Error(`HTTP ${response.status}`);
                }
                const data = await response.json();
                const incoming = Array.isArray(data.notifications) ? data.notifications : [];

                if (append) {
                    const seen = new Set(this.notifications.map((n) => String(n.id)));
                    incoming.forEach((n) => {
                        if (!seen.has(String(n.id))) this.notifications.push(n);
                    });
                } else {
                    this.notifications = incoming;
                }

                this.unreadCount = typeof data.unread_count === 'number'
                    ? data.unread_count
                    : this.notifications.filter((n) => !n.is_read).length;
                this.totalCount = typeof data.total_count === 'number'
                    ? data.total_count
                    : this.notifications.length;
                this.hasMore = typeof data.has_more === 'boolean'
                    ? data.has_more
                    : this.notifications.length < this.totalCount;
                this.hasLoadedOnce = true;
                this.lastError = null;

                this.updateBadge(this.unreadCount);
                this.updateChrome();
                this.render();
            } catch (err) {
                console.error('[Notifications] Fetch failed:', err);
                if (!append && !this.hasLoadedOnce) {
                    this.lastError = err;
                    this.renderError();
                }
            } finally {
                this.isLoading = false;
                this.isLoadingMore = false;
                this.renderLoadMoreState();
            }
        },

        renderSkeleton() {
            if (!this.list) return;
            const row = `
                <div class="notif-skeleton-item" aria-hidden="true">
                    <div class="notif-skel notif-skel-icon"></div>
                    <div class="notif-skel-body">
                        <div class="notif-skel notif-skel-title"></div>
                        <div class="notif-skel notif-skel-line"></div>
                        <div class="notif-skel notif-skel-line is-short"></div>
                    </div>
                </div>
            `;
            this.list.innerHTML = `<div class="notif-skeleton-list" role="status" aria-label="Loading notifications">${row}${row}${row}</div>`;
        },

        renderError() {
            if (!this.list) return;
            this.list.innerHTML = `
                <div class="notifications-error">
                    <div class="notif-empty-icon is-error">${ICONS.alertCircle}</div>
                    <div class="notif-empty-title">${this.escapeHtml(this.t('notifications.errorTitle', "Couldn't load notifications"))}</div>
                    <button type="button" class="notif-retry-btn" data-action="retry">${this.escapeHtml(this.t('notifications.retry', 'Try again'))}</button>
                </div>
            `;
        },

        updateChrome() {
            const unread = Math.max(0, Number(this.unreadCount) || 0);
            const hasItems = this.notifications.length > 0;

            if (this.unreadPill) {
                if (unread > 0) {
                    this.unreadPill.textContent = this.t('notifications.unreadCount', '{count} unread', { count: unread });
                    this.unreadPill.hidden = false;
                } else {
                    this.unreadPill.hidden = true;
                }
            }

            if (this.filterUnreadCount) {
                if (unread > 0) {
                    this.filterUnreadCount.textContent = unread > 99 ? '99+' : String(unread);
                    this.filterUnreadCount.hidden = false;
                } else {
                    this.filterUnreadCount.hidden = true;
                }
            }

            if (this.markAllBtn) {
                this.markAllBtn.disabled = unread === 0;
            }

            if (this.clearBtn && this.clearConfirm && this.clearConfirm.hidden) {
                this.clearBtn.hidden = !hasItems;
            }
            if (!hasItems) {
                this.showClearConfirm(false);
            }

            if (this.footerMeta) {
                if (this.totalCount > this.notifications.length && this.notifications.length > 0) {
                    this.footerMeta.textContent = this.t(
                        'notifications.showingCount',
                        'Showing {shown} of {total}',
                        { shown: this.notifications.length, total: this.totalCount }
                    );
                } else {
                    this.footerMeta.textContent = this.t('notifications.lastDays', 'Last 30 days');
                }
            }
        },

        matchesFilter(n, filter) {
            if (filter === 'all') return true;
            if (filter === 'unread') return !n.is_read;
            const cat = (n.category || 'system').toLowerCase();
            if (filter === 'jobs') return cat === 'job' || cat === 'flow';
            if (filter === 'projects') return cat === 'project' || cat === 'organization';
            if (filter === 'system') return !['job', 'flow', 'project', 'organization'].includes(cat);
            return true;
        },

        getFilteredNotifications() {
            return this.notifications.filter((n) => this.matchesFilter(n, this.activeFilter));
        },

        render() {
            if (!this.list) return;
            const filtered = this.getFilteredNotifications();

            if (filtered.length === 0) {
                this.renderEmptyState();
                return;
            }

            const groups = { today: [], yesterday: [], earlier: [] };
            filtered.forEach((n) => {
                const date = this.parseTimestamp(n.created_at);
                const bucket = this.getDateGroup(date);
                groups[bucket].push(n);
            });

            const groupLabels = {
                today: this.t('notifications.groupToday', 'Today'),
                yesterday: this.t('notifications.groupYesterday', 'Yesterday'),
                earlier: this.t('notifications.groupEarlier', 'Earlier')
            };

            const parts = [];
            ['today', 'yesterday', 'earlier'].forEach((key) => {
                if (groups[key].length === 0) return;
                parts.push(`<div class="notif-group-label" role="presentation">${this.escapeHtml(groupLabels[key])}</div>`);
                groups[key].forEach((n) => parts.push(this.renderItemHtml(n)));
            });

            const showLoadMore = this.hasMore && (
                this.activeFilter !== 'unread' || this.unreadCount > filtered.length
            );
            if (showLoadMore) {
                parts.push(`
                    <div class="notif-load-more-wrap">
                        <button type="button" class="notif-load-more" data-action="load-more"${this.isLoadingMore ? ' disabled' : ''}>
                            ${this.escapeHtml(this.isLoadingMore
                                ? this.t('notifications.loadingMore', 'Loading…')
                                : this.t('notifications.loadMore', 'Load older notifications'))}
                        </button>
                    </div>
                `);
            }

            this.list.innerHTML = parts.join('');
        },

        renderLoadMoreState() {
            if (!this.list) return;
            const btn = this.list.querySelector('.notif-load-more');
            if (!btn) return;
            btn.disabled = this.isLoadingMore;
            btn.textContent = this.isLoadingMore
                ? this.t('notifications.loadingMore', 'Loading…')
                : this.t('notifications.loadMore', 'Load older notifications');
        },

        renderEmptyState() {
            let iconHtml = ICONS.bellOff;
            let iconMod = '';
            let title = this.t('notifications.emptyTitle', 'No notifications yet');
            let desc = this.t('notifications.emptyDesc', 'Updates on jobs, invitations, and system activity will appear here.');

            if (this.activeFilter === 'unread') {
                iconHtml = ICONS.checkCircle;
                iconMod = ' is-success';
                title = this.t('notifications.emptyUnreadTitle', 'All caught up');
                desc = this.t('notifications.emptyUnreadDesc', 'You have no unread notifications.');
            } else if (this.activeFilter !== 'all') {
                const filterNames = {
                    jobs: this.t('notifications.filterJobs', 'Jobs'),
                    projects: this.t('notifications.filterProjects', 'Projects'),
                    system: this.t('notifications.filterSystem', 'System')
                };
                title = this.t('notifications.emptyFilterTitle', 'Nothing in {filter}', {
                    filter: filterNames[this.activeFilter] || this.activeFilter
                });
                desc = this.t('notifications.emptyFilterDesc', 'No recent notifications match this filter.');
            }

            const showLoadMore = this.hasMore && (
                this.activeFilter !== 'unread' || this.unreadCount > 0
            );
            const loadMoreHtml = showLoadMore
                ? `<button type="button" class="notif-retry-btn" data-action="load-more">${this.escapeHtml(this.t('notifications.loadMore', 'Load older notifications'))}</button>`
                : '';

            this.list.innerHTML = `
                <div class="notifications-empty">
                    <div class="notif-empty-icon${iconMod}">${iconHtml}</div>
                    <div class="notif-empty-title">${this.escapeHtml(title)}</div>
                    <div class="notif-empty-desc">${this.escapeHtml(desc)}</div>
                    ${loadMoreHtml}
                </div>
            `;
        },

        renderItemHtml(n) {
            const visual = this.getVisualStyle(n);
            const target = this.resolveTarget(n);
            const invite = this.getInlineInvite(n);
            const date = this.parseTimestamp(n.created_at);
            const relTime = this.formatRelativeTime(date);
            const fullTime = this.formatFullDate(date);
            const isClickable = Boolean(target);

            const toggleLabel = n.is_read
                ? this.t('notifications.markUnread', 'Mark as unread')
                : this.t('notifications.markRead', 'Mark as read');
            const toggleIcon = n.is_read ? ICONS.dotSmall : ICONS.checkSmall;
            const dismissLabel = this.t('notifications.dismiss', 'Dismiss');

            let extraHtml = '';
            if (invite) {
                if (invite.status === 'pending') {
                    extraHtml = `
                        <div class="notif-item-footer">
                            <button type="button" class="notif-cta-btn notif-cta-btn--primary" data-action="accept-invite" data-id="${this.escapeHtml(n.id)}">${this.escapeHtml(this.t('notifications.accept', 'Accept'))}</button>
                            <button type="button" class="notif-cta-btn notif-cta-btn--secondary" data-action="decline-invite" data-id="${this.escapeHtml(n.id)}">${this.escapeHtml(this.t('notifications.decline', 'Decline'))}</button>
                        </div>
                    `;
                } else {
                    const chipMap = {
                        accepted: { cls: 'is-accepted', text: this.t('notifications.accepted', 'Accepted') },
                        declined: { cls: 'is-declined', text: this.t('notifications.declined', 'Declined') }
                    };
                    const chip = chipMap[invite.status] || { cls: 'is-expired', text: this.t('notifications.expired', 'Expired') };
                    extraHtml = `
                        <div class="notif-item-footer">
                            <span class="notif-status-chip ${chip.cls}">${this.escapeHtml(chip.text)}</span>
                        </div>
                    `;
                }
            }

            if (target && !(invite && invite.status === 'pending')) {
                extraHtml += `
                    <div class="notif-link-hint">
                        <span>${this.escapeHtml(target.label)}</span>
                        ${ICONS.arrowRight}
                    </div>
                `;
            }

            return `
                <div class="notification-item${n.is_read ? '' : ' unread'}${isClickable ? ' is-clickable' : ''}"
                     role="listitem"
                     ${isClickable ? 'tabindex="0"' : ''}
                     data-id="${this.escapeHtml(n.id)}"
                     data-created="${this.escapeHtml(n.created_at || '')}"${n.related_job_id ? ` data-job-id="${this.escapeHtml(n.related_job_id)}"` : ''}>
                    <div class="notification-icon ${visual.iconClass}">
                        ${visual.svg}
                    </div>
                    <div class="notification-content">
                        <div class="notif-item-top">
                            <div class="notification-title">${this.escapeHtml(n.title)}</div>
                            <div class="notif-item-meta">
                                <span class="notification-time" title="${this.escapeHtml(fullTime)}">${this.escapeHtml(relTime)}</span>
                                ${n.is_read ? '' : '<span class="unread-indicator" aria-label="Unread"></span>'}
                            </div>
                        </div>
                        <div class="notification-message">${this.escapeHtml(n.message)}</div>
                        ${extraHtml}
                    </div>
                    <div class="notif-item-actions">
                        <button type="button" class="notif-quick-btn" data-action="toggle-read" data-id="${this.escapeHtml(n.id)}" title="${this.escapeHtml(toggleLabel)}" aria-label="${this.escapeHtml(toggleLabel)}">
                            ${toggleIcon}
                        </button>
                        <button type="button" class="notif-quick-btn notif-quick-btn--dismiss" data-action="dismiss" data-id="${this.escapeHtml(n.id)}" title="${this.escapeHtml(dismissLabel)}" aria-label="${this.escapeHtml(dismissLabel)}">
                            ${ICONS.dismissSmall}
                        </button>
                    </div>
                </div>
            `;
        },

        getVisualStyle(n) {
            const cat = (n.category || 'system').toLowerCase();
            const title = String(n.title || '');
            const meta = n.metadata || {};

            if (cat === 'job') {
                if (/fail|error/i.test(title)) return { iconClass: 'is-job-failed', svg: ICONS.alertCircle };
                if (/complet|finish|done|succeed/i.test(title)) return { iconClass: 'is-job-success', svg: ICONS.checkCircle };
                return { iconClass: 'is-job', svg: ICONS.cube };
            }
            if (cat === 'flow') {
                if (/fail|error/i.test(title)) return { iconClass: 'is-job-failed', svg: ICONS.alertCircle };
                if (/complet|succeed/i.test(title)) return { iconClass: 'is-job-success', svg: ICONS.checkCircle };
                return { iconClass: 'is-flow', svg: ICONS.flow };
            }
            if (cat === 'project') {
                const isInvite = Boolean(meta.invitation_id || meta.invitation_token || /invit/i.test(title));
                return { iconClass: 'is-project', svg: isInvite ? ICONS.userPlus : ICONS.folder };
            }
            if (cat === 'organization') {
                return { iconClass: 'is-organization', svg: ICONS.users };
            }
            if (cat === 'support') {
                return { iconClass: 'is-support', svg: ICONS.support };
            }
            if (cat === 'warning') {
                return { iconClass: 'is-warning', svg: ICONS.alertTriangle };
            }
            if (cat === 'error') {
                return { iconClass: 'is-error', svg: ICONS.alertCircle };
            }
            if (meta.kind === 'password_reset_request') {
                return { iconClass: 'is-warning', svg: ICONS.key };
            }
            return { iconClass: 'is-system', svg: ICONS.bell };
        },

        getInlineInvite(n) {
            const meta = n.metadata || {};
            const cat = (n.category || '').toLowerCase();
            if (meta.invitation_id !== undefined && meta.invitation_id !== null) {
                return {
                    kind: 'project',
                    invitationId: meta.invitation_id,
                    projectId: meta.project_id,
                    status: n.invitation_status || 'pending'
                };
            }
            if (cat === 'organization' && meta.invitation_token) {
                return {
                    kind: 'organization',
                    token: meta.invitation_token,
                    teamId: meta.team_id,
                    status: n.invitation_status || 'pending'
                };
            }
            return null;
        },

        resolveTarget(n) {
            const meta = n.metadata || {};
            const cat = (n.category || 'system').toLowerCase();

            if (n.related_job_id) {
                return {
                    type: 'job',
                    jobId: n.related_job_id,
                    label: this.t('notifications.viewOutput', 'View output')
                };
            }
            if (meta.kind === 'password_reset_request') {
                return {
                    type: 'accounts',
                    label: this.t('notifications.openAccounts', 'Open accounts')
                };
            }

            const invite = this.getInlineInvite(n);
            if (invite) {
                if (invite.kind === 'project' && invite.status === 'accepted' && invite.projectId) {
                    return {
                        type: 'project',
                        projectId: invite.projectId,
                        label: this.t('notifications.openProject', 'Open project')
                    };
                }
                if (invite.kind === 'organization' && invite.status === 'accepted') {
                    return {
                        type: 'teams',
                        label: this.t('notifications.openTeams', 'Open teams')
                    };
                }
                if (invite.status === 'pending') {
                    return {
                        type: invite.kind === 'organization' ? 'org_invite' : 'invitations',
                        token: invite.token,
                        label: this.t('notifications.openInvitations', 'Review invitation')
                    };
                }
                return null;
            }

            if (meta.invitation_token) {
                return {
                    type: 'invitations',
                    label: this.t('notifications.openInvitations', 'Review invitation')
                };
            }
            if (cat === 'project' && meta.project_id) {
                return {
                    type: 'project',
                    projectId: meta.project_id,
                    label: this.t('notifications.openProject', 'Open project')
                };
            }
            if (cat === 'organization') {
                return {
                    type: 'teams',
                    label: this.t('notifications.openTeams', 'Open teams')
                };
            }
            if (cat === 'flow') {
                return {
                    type: 'flows',
                    label: this.t('notifications.openFlows', 'Open flows')
                };
            }
            if (cat === 'support') {
                return {
                    type: 'support',
                    label: this.t('notifications.openSupport', 'Open support')
                };
            }
            if (meta.source === 'trusted_tester') {
                return {
                    type: 'url',
                    href: '/trusted-tester',
                    label: this.t('notifications.openInvitations', 'View details')
                };
            }
            return null;
        },

        handleListClick(e) {
            const actionBtn = e.target.closest('[data-action]');
            if (actionBtn) {
                e.stopPropagation();
                const action = actionBtn.dataset.action;
                const id = actionBtn.dataset.id;

                if (action === 'toggle-read') {
                    this.toggleRead(id);
                } else if (action === 'dismiss') {
                    this.dismissNotification(id);
                } else if (action === 'accept-invite') {
                    this.respondToInvite(id, true, actionBtn);
                } else if (action === 'decline-invite') {
                    this.respondToInvite(id, false, actionBtn);
                } else if (action === 'load-more') {
                    this.fetch({ append: true });
                } else if (action === 'retry') {
                    this.fetch({ silent: false });
                }
                return;
            }

            const item = e.target.closest('.notification-item');
            if (!item) return;
            this.activateNotification(item.dataset.id);
        },

        async activateNotification(id) {
            const notif = this.notifications.find((n) => String(n.id) === String(id));
            if (!notif) return;

            if (!notif.is_read) {
                await this.setReadState(notif.id, true);
            }

            const target = this.resolveTarget(notif);
            if (!target) return;

            if (target.type === 'job') {
                this.close();
                window.location.href = `/view_output/${encodeURIComponent(target.jobId)}`;
            } else if (target.type === 'accounts') {
                this.close();
                if (window.ServerViews && typeof window.ServerViews.open === 'function') {
                    window.ServerViews.open('users');
                } else {
                    window.location.href = '/admin/accounts#users';
                }
            } else if (target.type === 'invitations') {
                this.close();
                if (window.Views && typeof window.Views.load === 'function') {
                    window.Views.load('dashboard');
                } else {
                    window.location.href = '/dashboard';
                }
            } else if (target.type === 'org_invite' && target.token) {
                this.close();
                window.location.href = `/team_invitations/${encodeURIComponent(target.token)}`;
            } else if (target.type === 'project' && target.projectId) {
                this.close();
                if (window.Views && typeof window.Views.load === 'function') {
                    window.Views.load('project', { projectId: target.projectId });
                } else {
                    window.location.href = '/dashboard#projects';
                }
            } else if (target.type === 'teams') {
                this.close();
                if (window.Views && typeof window.Views.load === 'function') {
                    window.Views.load('teams');
                } else {
                    window.location.href = '/dashboard#teams';
                }
            } else if (target.type === 'flows') {
                this.close();
                if (window.Views && typeof window.Views.load === 'function') {
                    window.Views.load('flows');
                } else {
                    window.location.href = '/dashboard#flows';
                }
            } else if (target.type === 'support') {
                this.close();
                if (window.Views && typeof window.Views.load === 'function') {
                    window.Views.load('settings');
                } else {
                    window.location.href = '/help_desk';
                }
            } else if (target.type === 'url' && target.href) {
                this.close();
                window.location.href = target.href;
            }
        },

        async toggleRead(id) {
            const notif = this.notifications.find((n) => String(n.id) === String(id));
            if (!notif) return;
            await this.setReadState(notif.id, !notif.is_read);
        },

        async markRead(id) {
            return this.setReadState(id, true);
        },

        async setReadState(id, isRead) {
            const notif = this.notifications.find((n) => String(n.id) === String(id));
            if (!notif || notif.is_read === isRead) return;

            const prevRead = notif.is_read;
            const prevUnread = this.unreadCount;
            notif.is_read = isRead;
            this.unreadCount = Math.max(0, prevUnread + (isRead ? -1 : 1));
            this.updateBadge(this.unreadCount);
            this.updateChrome();
            this.render();

            try {
                const res = await fetch('/api/notifications/mark_read', {
                    method: 'POST',
                    credentials: 'same-origin',
                    headers: {
                        'Content-Type': 'application/json',
                        'X-CSRFToken': this.getCsrfToken()
                    },
                    body: JSON.stringify({ ids: [notif.id], is_read: isRead })
                });
                if (!res.ok) throw new Error(`HTTP ${res.status}`);
                const data = await res.json();
                if (typeof data.unread_count === 'number') {
                    this.unreadCount = data.unread_count;
                    this.updateBadge(this.unreadCount);
                    this.updateChrome();
                }
            } catch (err) {
                console.error('[Notifications] Failed to update read state:', err);
                notif.is_read = prevRead;
                this.unreadCount = prevUnread;
                this.updateBadge(this.unreadCount);
                this.updateChrome();
                this.render();
            }
        },

        async markAllRead() {
            if (this.unreadCount <= 0) return;

            const prevReadStates = this.notifications.map((n) => [n.id, n.is_read]);
            const prevUnread = this.unreadCount;
            this.notifications.forEach((n) => { n.is_read = true; });
            this.unreadCount = 0;
            this.updateBadge(0);
            this.updateChrome();
            this.render();

            try {
                const res = await fetch('/api/notifications/mark_read', {
                    method: 'POST',
                    credentials: 'same-origin',
                    headers: {
                        'Content-Type': 'application/json',
                        'X-CSRFToken': this.getCsrfToken()
                    },
                    body: JSON.stringify({ all: true })
                });
                if (!res.ok) throw new Error(`HTTP ${res.status}`);
                const data = await res.json();
                if (typeof data.unread_count === 'number') {
                    this.unreadCount = data.unread_count;
                    this.updateBadge(this.unreadCount);
                    this.updateChrome();
                }
            } catch (err) {
                console.error('[Notifications] Mark all read failed:', err);
                const stateMap = new Map(prevReadStates);
                this.notifications.forEach((n) => {
                    if (stateMap.has(n.id)) n.is_read = stateMap.get(n.id);
                });
                this.unreadCount = prevUnread;
                this.updateBadge(prevUnread);
                this.updateChrome();
                this.render();
            }
        },

        async dismissNotification(id) {
            const idx = this.notifications.findIndex((n) => String(n.id) === String(id));
            if (idx < 0) return;
            const removed = this.notifications[idx];

            const safeId = (typeof CSS !== 'undefined' && typeof CSS.escape === 'function')
                ? CSS.escape(String(id))
                : String(id).replace(/"/g, '\\"');
            const rowEl = this.list && this.list.querySelector(`.notification-item[data-id="${safeId}"]`);
            if (rowEl) {
                rowEl.classList.add('is-dismissing');
                await new Promise((r) => setTimeout(r, 150));
            }

            const prevUnread = this.unreadCount;
            const prevTotal = this.totalCount;
            this.notifications.splice(idx, 1);
            if (!removed.is_read) {
                this.unreadCount = Math.max(0, this.unreadCount - 1);
            }
            this.totalCount = Math.max(0, this.totalCount - 1);
            this.updateBadge(this.unreadCount);
            this.updateChrome();
            this.render();

            try {
                const res = await fetch(`/api/notifications/${encodeURIComponent(removed.id)}`, {
                    method: 'DELETE',
                    credentials: 'same-origin',
                    headers: { 'X-CSRFToken': this.getCsrfToken() }
                });
                if (!res.ok) throw new Error(`HTTP ${res.status}`);
                const data = await res.json();
                if (typeof data.unread_count === 'number') {
                    this.unreadCount = data.unread_count;
                    this.updateBadge(this.unreadCount);
                    this.updateChrome();
                }
            } catch (err) {
                console.error('[Notifications] Dismiss failed:', err);
                this.notifications.splice(idx, 0, removed);
                this.unreadCount = prevUnread;
                this.totalCount = prevTotal;
                this.updateBadge(prevUnread);
                this.updateChrome();
                this.render();
            }
        },

        async clearAll() {
            const prevItems = this.notifications.slice();
            const prevUnread = this.unreadCount;
            const prevTotal = this.totalCount;
            const prevHasMore = this.hasMore;

            this.notifications = [];
            this.unreadCount = 0;
            this.totalCount = 0;
            this.hasMore = false;
            this.showClearConfirm(false);
            this.updateBadge(0);
            this.updateChrome();
            this.render();

            try {
                const res = await fetch('/api/notifications/clear', {
                    method: 'POST',
                    credentials: 'same-origin',
                    headers: {
                        'Content-Type': 'application/json',
                        'X-CSRFToken': this.getCsrfToken()
                    }
                });
                if (!res.ok) throw new Error(`HTTP ${res.status}`);
            } catch (err) {
                console.error('[Notifications] Clear all failed:', err);
                this.notifications = prevItems;
                this.unreadCount = prevUnread;
                this.totalCount = prevTotal;
                this.hasMore = prevHasMore;
                this.updateBadge(prevUnread);
                this.updateChrome();
                this.render();
            }
        },

        async respondToInvite(id, accept, triggerBtn) {
            const notif = this.notifications.find((n) => String(n.id) === String(id));
            if (!notif) return;
            const invite = this.getInlineInvite(notif);
            if (!invite || invite.status !== 'pending') return;

            const footer = triggerBtn && triggerBtn.closest('.notif-item-footer');
            const buttons = footer ? Array.from(footer.querySelectorAll('button')) : [];
            buttons.forEach((b) => { b.disabled = true; });

            const action = accept ? 'accept' : 'decline';
            const url = invite.kind === 'organization'
                ? `/api/team_invitations/${encodeURIComponent(invite.token)}/${action}`
                : `/api/invitations/${encodeURIComponent(invite.invitationId)}/${action}`;

            try {
                const res = await fetch(url, {
                    method: 'POST',
                    credentials: 'same-origin',
                    headers: {
                        'Content-Type': 'application/json',
                        'X-CSRFToken': this.getCsrfToken()
                    }
                });
                const payload = await res.json().catch(() => ({}));

                if (!res.ok) {
                    const msg = payload.message || 'Could not update invitation.';
                    if (res.status === 404 || res.status === 400) {
                        notif.invitation_status = 'expired';
                        this.render();
                    } else {
                        buttons.forEach((b) => { b.disabled = false; });
                    }
                    if (window.Toast && typeof window.Toast.error === 'function') {
                        window.Toast.error(msg);
                    }
                    return;
                }

                notif.invitation_status = accept ? 'accepted' : 'declined';
                if (!notif.is_read) {
                    await this.setReadState(notif.id, true);
                } else {
                    this.render();
                }

                if (window.Toast && typeof window.Toast.success === 'function') {
                    window.Toast.success(payload.message || (accept ? 'Invitation accepted.' : 'Invitation declined.'));
                }
                if (window.App && typeof window.App.refreshInvitationsPanel === 'function') {
                    window.App.refreshInvitationsPanel();
                }
                if (window.API && typeof window.API.invalidateCache === 'function') {
                    window.API.invalidateCache('/api/projects');
                    window.API.invalidateCache('/api/teams');
                }
            } catch (err) {
                console.error('[Notifications] Invitation response failed:', err);
                buttons.forEach((b) => { b.disabled = false; });
                if (window.Toast && typeof window.Toast.error === 'function') {
                    window.Toast.error('Network error while updating invitation.');
                }
            }
        },

        // Sync inline desktop-alerts toggle with window.DesktopNotifications
        syncDesktopPrefsUI() {
            if (!this.desktopToggle || !this.desktopStatus) return;

            this.desktopStatus.classList.remove('is-warn', 'is-ok');

            if (!('Notification' in window)) {
                this.desktopToggle.checked = false;
                this.desktopToggle.disabled = true;
                this.desktopStatus.textContent = window.isSecureContext === false
                    ? this.t('notifications.desktopAlertsHttps', 'Requires a secure (HTTPS) connection')
                    : this.t('notifications.desktopAlertsUnsupported', 'Not supported in this browser');
                this.desktopStatus.classList.add('is-warn');
                return;
            }

            const perm = Notification.permission;
            const dn = window.DesktopNotifications;
            const isEnabled = Boolean(dn && dn.enabled && perm === 'granted');

            if (perm === 'denied') {
                this.desktopToggle.checked = false;
                this.desktopToggle.disabled = true;
                this.desktopStatus.textContent = this.t('notifications.desktopAlertsBlocked', 'Blocked in browser settings');
                this.desktopStatus.classList.add('is-warn');
            } else if (isEnabled) {
                this.desktopToggle.checked = true;
                this.desktopToggle.disabled = false;
                this.desktopStatus.textContent = this.t('notifications.desktopAlertsEnabled', 'Enabled in this browser');
                this.desktopStatus.classList.add('is-ok');
            } else {
                this.desktopToggle.checked = false;
                this.desktopToggle.disabled = false;
                this.desktopStatus.textContent = this.t('notifications.desktopAlertsDesc', 'Browser alerts for finished jobs');
            }
        },

        async handleDesktopToggle(enabled) {
            if (window.App && typeof window.App.toggleDesktopNotifications === 'function') {
                await window.App.toggleDesktopNotifications(enabled);
                this.syncDesktopPrefsUI();
                return;
            }
            const dn = window.DesktopNotifications;
            if (!dn) {
                this.syncDesktopPrefsUI();
                return;
            }
            if (enabled) {
                if (Notification.permission !== 'granted') {
                    await dn.requestPermission();
                } else {
                    dn.enabled = true;
                    dn.savePreference(true);
                }
            } else {
                dn.enabled = false;
                dn.savePreference(false);
            }
            this.syncDesktopPrefsUI();
        },

        handleNewNotification() {
            this.scheduleSocketRefresh();
        },

        updateBadge(count) {
            if (!this.badge) return;

            if (count === undefined) {
                fetch('/api/notifications?limit=1', { credentials: 'same-origin' })
                    .then((r) => (r.ok ? r.json() : null))
                    .then((d) => {
                        if (d && typeof d.unread_count === 'number') {
                            this.updateBadge(d.unread_count);
                        }
                    })
                    .catch(() => {});
                return;
            }

            const numeric = Math.max(0, Number(count) || 0);
            const increased = numeric > this._lastBadgeCount;
            this._lastBadgeCount = numeric;
            this.unreadCount = numeric;

            if (numeric > 0) {
                this.badge.textContent = numeric > 99 ? '99+' : String(numeric);
                this.badge.style.display = 'flex';
                if (increased) {
                    this.badge.classList.remove('is-bumping');
                    void this.badge.offsetWidth;
                    this.badge.classList.add('is-bumping');
                }
            } else {
                this.badge.style.display = 'none';
            }

            if (this.isOpen) {
                this.updateChrome();
            }
        },

        parseTimestamp(raw) {
            if (!raw) return new Date(NaN);
            if (raw instanceof Date) return raw;
            const s = String(raw).trim();
            // Naive SQLite/Postgres UTC timestamp ("YYYY-MM-DD HH:MM:SS")
            if (/^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(\.\d+)?$/.test(s)) {
                return new Date(s.replace(' ', 'T') + 'Z');
            }
            return new Date(s);
        },

        getDateGroup(date) {
            if (!date || Number.isNaN(date.getTime())) return 'earlier';
            const now = new Date();
            const startOfToday = new Date(now.getFullYear(), now.getMonth(), now.getDate());
            const startOfYesterday = new Date(startOfToday);
            startOfYesterday.setDate(startOfYesterday.getDate() - 1);

            if (date >= startOfToday) return 'today';
            if (date >= startOfYesterday) return 'yesterday';
            return 'earlier';
        },

        formatRelativeTime(date) {
            if (!date || Number.isNaN(date.getTime())) return '';
            const diffSec = Math.floor((Date.now() - date.getTime()) / 1000);
            if (diffSec < 45) return this.t('notifications.justNow', 'Just now');
            const diffMin = Math.floor(diffSec / 60);
            if (diffMin < 60) return this.t('notifications.minutesAgo', '{count}m ago', { count: diffMin });
            const diffHours = Math.floor(diffMin / 60);
            if (diffHours < 24) return this.t('notifications.hoursAgo', '{count}h ago', { count: diffHours });
            const diffDays = Math.floor(diffHours / 24);
            if (diffDays < 7) return this.t('notifications.daysAgo', '{count}d ago', { count: diffDays });

            const now = new Date();
            const sameYear = date.getFullYear() === now.getFullYear();
            const locale = (window.i18n && window.i18n.currentLang) || undefined;
            try {
                return date.toLocaleDateString(locale, sameYear
                    ? { month: 'short', day: 'numeric' }
                    : { month: 'short', day: 'numeric', year: 'numeric' });
            } catch (e) {
                return date.toLocaleDateString();
            }
        },

        formatFullDate(date) {
            if (!date || Number.isNaN(date.getTime())) return '';
            const locale = (window.i18n && window.i18n.currentLang) || undefined;
            try {
                return date.toLocaleString(locale, {
                    dateStyle: 'medium',
                    timeStyle: 'short'
                });
            } catch (e) {
                return date.toLocaleString();
            }
        },

        refreshRelativeTimestamps() {
            if (!this.list) return;
            this.list.querySelectorAll('.notification-item[data-created]').forEach((item) => {
                const timeEl = item.querySelector('.notification-time');
                if (!timeEl) return;
                const date = this.parseTimestamp(item.dataset.created);
                timeEl.textContent = this.formatRelativeTime(date);
            });
        }
    };

    window.NotificationsSidebar = NotificationsSidebar;
    window.NotificationsPopup = NotificationsSidebar;

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', () => NotificationsSidebar.init());
    } else {
        NotificationsSidebar.init();
    }
})();
