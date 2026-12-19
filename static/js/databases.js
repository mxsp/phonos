/**
 * Databases view: search and import from PDB, UniProt, AlphaFold DB, PubChem, NCBI and ChEMBL.
 *
 * Interaction
 * - Enter or Search runs a search; a pause while typing (3+ characters) runs it too. Only the
 *   newest answer is shown, so a slow early request never overwrites a later one.
 * - Results, filters and selection survive leaving the view and coming back.
 * - "Load more" pages through the real total. UniProt/AlphaFold filters re-run the search.
 * - An ID that belongs to another database ("P69905" in the PDB tab) gets a one-click hint.
 * - Tick cards (or press x on a focused card) and import them into a project in one go.
 * - Details open in a drawer (Esc closes) with cross-links and "Ask Pandora".
 * - Keyboard: "/" focuses the search box, Enter on a card opens its details.
 * - Online / Offline: Offline lists only the databases installed on this server (Model Library → Database)
 *   and sends source=offline with every request; the server then never contacts an outside service.
 *
 * The Pandora reads the database, query, visible results, selection and the open entry
 * through window.PhonosViewContext.databases (see agent-context.js).
 *
 * Everything that comes from an external API is escaped before it reaches the DOM.
 */

const DatabasesModule = {
    state: {
        source: 'online',
        offlineMessage: '',
        currentDatabase: 'pdb',
        searchQuery: '',
        results: [],
        isLoading: false,
        projects: [],
        databases: null,
        pagination: null,
        suggestions: [],
        matched: null,
        via: null,
        lastSearchError: null,
        retryable: false,
        filters: {},
        selected: {},
        view: 'grid',
        container: null,
        openEntry: null
    },
    _seq: 0,
    _globalBound: false,
    STORE_KEY: 'db_view_state',
    PROJECT_KEY: 'db_import_project',
    SOURCE_KEY: 'phonos-db-source',

    databaseIcons: {
        pdb: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M12 2L2 7l10 5 10-5-10-5z"/><path d="M2 17l10 5 10-5"/><path d="M2 12l10 5 10-5"/></svg>',
        uniprot: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8"/><line x1="16" y1="13" x2="8" y2="13"/><line x1="16" y1="17" x2="8" y2="17"/></svg>',
        alphafold: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="10"/><path d="M12 6v6l4 2"/><circle cx="12" cy="12" r="2"/></svg>',
        pubchem: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="3"/><circle cx="19" cy="12" r="2"/><circle cx="5" cy="12" r="2"/><circle cx="12" cy="5" r="2"/><circle cx="12" cy="19" r="2"/><line x1="15" y1="12" x2="17" y2="12"/><line x1="7" y1="12" x2="9" y2="12"/><line x1="12" y1="9" x2="12" y2="7"/><line x1="12" y1="15" x2="12" y2="17"/></svg>',
        ncbi_protein: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M3 17c3 0 3-10 6-10s3 10 6 10 3-10 6-10"/></svg>',
        ncbi_nucleotide: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M7 3c0 6 10 6 10 12v6"/><path d="M17 3c0 6-10 6-10 12v6"/><line x1="8" y1="6" x2="16" y2="6"/><line x1="8" y1="18" x2="16" y2="18"/></svg>',
        chebi: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M9 3l5 3v6l-5 3-5-3V6z"/><path d="M14 12l6 3v4"/></svg>',
        go: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="4" r="2"/><circle cx="5" cy="19" r="2"/><circle cx="19" cy="19" r="2"/><path d="M12 6v5M12 11l-6 6M12 11l6 6"/></svg>',
        clinvar: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M22 12h-4l-3 8L9 4l-3 8H2"/></svg>',
        chembl: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M12 3l7.8 4.5v9L12 21l-7.800-4.500v-9z"/><circle cx="12" cy="12" r="3"/></svg>'
    },

    icons: {
        search: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="11" cy="11" r="8"/><path d="M21 21l-4.35-4.35"/></svg>',
        close: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg>',
        external: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"/><polyline points="15 3 21 3 21 9"/><line x1="10" y1="14" x2="21" y2="3"/></svg>',
        details: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polyline points="15 3 21 3 21 9"/><polyline points="9 21 3 21 3 15"/><line x1="21" y1="3" x2="14" y2="10"/><line x1="3" y1="21" x2="10" y2="14"/></svg>',
        download: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg>',
        save: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M19 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h11l5 5v11a2 2 0 0 1-2 2z"/><polyline points="17 21 17 13 7 13 7 21"/><polyline points="7 3 7 8 15 8"/></svg>',
        copy: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg>',
        spark: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M12 3l1.9 5.8L20 10l-6.1 1.2L12 17l-1.9-5.8L4 10l6.1-1.2z"/></svg>',
        grid: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="3" y="3" width="7" height="7"/><rect x="14" y="3" width="7" height="7"/><rect x="14" y="14" width="7" height="7"/><rect x="3" y="14" width="7" height="7"/></svg>',
        list: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><line x1="8" y1="6" x2="21" y2="6"/><line x1="8" y1="12" x2="21" y2="12"/><line x1="8" y1="18" x2="21" y2="18"/><line x1="3" y1="6" x2="3.01" y2="6"/><line x1="3" y1="12" x2="3.01" y2="12"/><line x1="3" y1="18" x2="3.01" y2="18"/></svg>',
        alert: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="10"/><line x1="12" y1="8" x2="12" y2="12"/><line x1="12" y1="16" x2="12.01" y2="16"/></svg>',
        empty: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="11" cy="11" r="8"/><path d="M21 21l-4.35-4.35"/><line x1="8" y1="11" x2="14" y2="11"/></svg>'
    },

    // ------------------------------------------------------------------
    // setup
    // ------------------------------------------------------------------
    async init() {
        this._restore();
        const [projects] = await Promise.all([
            API.get('/api/projects').catch(function () { return []; }),
            this._loadDatabases()
        ]);
        this.state.projects = Array.isArray(projects) ? projects : (projects && projects.projects) || [];
        await this._preferInstalled();
        this._bindGlobal();
        this._registerAgentContext();
    },

    /** Offline database mode is disabled for now; always stay on Online. */
    async _preferInstalled() {
        this._sourceChosen = true;
        this.state.source = 'online';
    },

    /** Load online databases (offline/local-only databases are hidden for now). */
    async _loadDatabases() {
        this.state.source = 'online';
        const available = await API.get('/api/databases/available').catch(function () { return null; });
        const apiDatabases = (Array.isArray(available) ? available : ((available && available.databases) || []))
            .filter(function (d) { return d && !d.localOnly; });
        const defaults = this.getDefaultDatabases();
        const merged = defaults.map(function (def) {
            const apiDb = apiDatabases.find(function (d) { return d.id === def.id; });
            return apiDb ? Object.assign({}, def, apiDb) : def;
        });
        apiDatabases.forEach(function (apiDb) {
            if (!merged.find(function (d) { return d.id === apiDb.id; })) {
                merged.push(Object.assign({ color: '#64748b', shortName: String(apiDb.name || apiDb.id).split(' ')[0] }, apiDb));
            }
        });
        this.state.databases = merged;
        if (!merged.find(function (d) { return d.id === DatabasesModule.state.currentDatabase; })) {
            this.state.currentDatabase = merged[0].id;
        }
    },

    getDefaultDatabases() {
        // Fallback when /api/databases/available is unreachable; the API version wins when present.
        return [
            { id: 'pdb', name: 'Protein Data Bank', shortName: 'PDB', color: '#10b981', formats: [{ id: 'pdb', label: 'PDB' }, { id: 'cif', label: 'mmCIF' }], defaultFormat: 'pdb', searchPlaceholder: 'Protein name, keyword or PDB ID (4HHB)…', exampleQueries: ['hemoglobin', '4HHB', 'insulin'], description: 'Experimentally determined structures of proteins and nucleic acids.', filters: [] },
            { id: 'uniprot', name: 'UniProt', shortName: 'UniProt', color: '#6366f1', formats: [{ id: 'fasta', label: 'FASTA' }, { id: 'txt', label: 'Text' }], defaultFormat: 'fasta', searchPlaceholder: 'Protein, gene or accession (P69905)…', exampleQueries: ['insulin', 'BRCA1', 'P69905'], description: 'Protein sequences and functional information.', filters: [] },
            { id: 'alphafold', name: 'AlphaFold Database', shortName: 'AlphaFold', color: '#8b5cf6', formats: [{ id: 'pdb', label: 'PDB' }, { id: 'cif', label: 'mmCIF' }], defaultFormat: 'pdb', searchPlaceholder: 'Gene, protein or UniProt accession…', exampleQueries: ['P69905', 'BRCA1'], description: 'Predicted protein structures with confidence scores.', filters: [] },
            { id: 'pubchem', name: 'PubChem', shortName: 'PubChem', color: '#f59e0b', formats: [{ id: 'sdf', label: 'SDF' }, { id: 'mol', label: 'MOL' }], defaultFormat: 'sdf', searchPlaceholder: 'Compound name, CID or formula…', exampleQueries: ['aspirin', 'caffeine', '2244'], description: 'Chemical compounds and their properties.', filters: [] }
        ];
    },

    getCurrentDatabase() {
        const databases = this.state.databases || this.getDefaultDatabases();
        return databases.find(db => db.id === this.state.currentDatabase) || databases[0];
    },

    _db(id) {
        return (this.state.databases || this.getDefaultDatabases()).find(function (d) { return d.id === id; }) || null;
    },

    _formats(db) {
        // API sends [{id, label}]; older payloads sent plain strings.
        return (db.formats || []).map(function (f) { return typeof f === 'string' ? { id: f, label: f.toUpperCase() } : f; });
    },

    getSourceUrl(dbId, id) {
        if (!id) return null;
        const enc = encodeURIComponent(id);
        switch (dbId) {
            case 'pdb': return 'https://www.rcsb.org/structure/' + enc;
            case 'uniprot': return 'https://www.uniprot.org/uniprotkb/' + enc + '/entry';
            case 'alphafold': return 'https://alphafold.ebi.ac.uk/entry/' + encodeURIComponent(String(id).replace(/^AF-/i, '').split('-')[0]);
            case 'pubchem': return 'https://pubchem.ncbi.nlm.nih.gov/compound/' + enc;
            case 'ncbi_protein': return 'https://www.ncbi.nlm.nih.gov/protein/' + enc;
            case 'ncbi_nucleotide': return 'https://www.ncbi.nlm.nih.gov/nuccore/' + enc;
            case 'chembl': return 'https://www.ebi.ac.uk/chembl/explore/compound/' + enc;
            default: return null;
        }
    },

    _phase(value) {
        // ChEMBL: 4 = approved, 0.5 = early phase 1, -1 = unknown, null = preclinical.
        const phase = Number(value);
        if (value == null || isNaN(phase) || phase < 0) return '';
        return phase === 4 ? 'Approved' : 'Phase ' + phase;
    },

    _filters(dbId) {
        const id = dbId || this.state.currentDatabase;
        if (!this.state.filters[id]) this.state.filters[id] = {};
        return this.state.filters[id];
    },

    _selection(dbId) {
        const id = dbId || this.state.currentDatabase;
        if (!this.state.selected[id]) this.state.selected[id] = {};
        return this.state.selected[id];
    },

    _persist() {
        try {
            sessionStorage.setItem(this.STORE_KEY, JSON.stringify({
                db: this.state.currentDatabase, q: this.state.searchQuery, filters: this.state.filters, view: this.state.view
            }));
        } catch (e) { /* storage may be unavailable */ }
    },

    _restore() {
        if (this._restored) return;
        this._restored = true;
        this.state.source = 'online';
        this._sourceChosen = true;
        try { localStorage.removeItem(this.SOURCE_KEY); } catch (e) { /* ignore */ }
        try {
            const saved = JSON.parse(sessionStorage.getItem(this.STORE_KEY) || 'null');
            if (!saved) return;
            if (saved.db) this.state.currentDatabase = String(saved.db);
            if (saved.q) this.state.searchQuery = String(saved.q).slice(0, 300);
            if (saved.filters && typeof saved.filters === 'object') this.state.filters = saved.filters;
            if (saved.view === 'list' || saved.view === 'grid') this.state.view = saved.view;
            this._pendingRestore = !!saved.q;
        } catch (e) { /* ignore a broken entry */ }
    },

    _isMounted() {
        return !!(this.state.container && document.body.contains(this.state.container) && this.state.container.querySelector('.databases-container'));
    },

    // ------------------------------------------------------------------
    // rendering
    // ------------------------------------------------------------------
    render(container) {
        this.state.container = container;
        this.state.source = 'online';
        const hasResults = this.state.results.length > 0 || !!this.state.lastSearchError;
        container.innerHTML = '<div class="databases-container' + (hasResults ? ' db-has-results' : '') + '">' +
            this.renderHero() + '<div class="db-top-row">' + this.renderTabs() + '</div>' + this.renderSearchBar() +
            '<div class="databases-content" id="databases-content" aria-live="polite">' + this._contentHtml() + '</div>' +
            '<div class="db-bulk-bar" id="db-bulk-bar" hidden></div>' +
            '</div>';
        this.bindEvents();
        this._renderBulkBar();
        if (this._pendingRestore && !this.state.results.length && this.state.searchQuery) {
            this._pendingRestore = false;
            this.search(this.state.searchQuery, 1, { quiet: true });
        }
    },

    _contentHtml() {
        if (this.state.isLoading && !this.state.results.length) return this.renderLoading();
        if (this.state.results.length || this.state.lastSearchError || (this.state.searchQuery || this._browsable()) && this.state.pagination) {
            return this.renderResults();
        }
        return this.renderWelcome();
    },

    renderHero() {
        const offline = this.state.source === 'offline';
        return '<div class="databases-hero' + (offline ? ' is-offline' : '') + '">' +
            '<div class="databases-hero-bg"></div>' +
            '<div class="databases-hero-content">' +
            '<div class="databases-hero-icon"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5"><ellipse cx="12" cy="5" rx="9" ry="3"/><path d="M21 12c0 1.66-4 3-9 3s-9-1.34-9-3"/><path d="M3 5v14c0 1.66 4 3 9 3s9-1.34 9-3V5"/></svg></div>' +
            '<div class="databases-hero-text">' +
            '<h1 class="databases-hero-title">' + (offline ? 'Databases on this server' : 'Public Databases') + '</h1>' +
            '<p class="databases-hero-description">' + (offline ? 'Search the databases installed here. Nothing you search leaves this server. Press <kbd>/</kbd> to search.</p>' : 'Search PDB, UniProt, AlphaFold, PubChem, NCBI and ChEMBL, then import structures, sequences and compounds into your projects. Press <kbd>/</kbd> to search.</p>') +
            '</div></div></div>';
    },

    renderTabs() {
        const self = this;
        const databases = this.state.databases || this.getDefaultDatabases();
        let html = '<div class="databases-tabs" role="tablist" aria-label="Database">';
        databases.forEach(function (db) {
            const isActive = db.id === self.state.currentDatabase;
            const count = Object.keys(self._selection(db.id)).length;
            html += '<button type="button" role="tab" class="database-tab ' + (isActive ? 'active' : '') + '" data-db="' + self.escapeHtml(db.id) + '"' +
                ' aria-selected="' + (isActive ? 'true' : 'false') + '" tabindex="' + (isActive ? '0' : '-1') + '" title="' + self.escapeHtml(db.description || db.name) + '">';
            html += '<span class="database-tab-icon" style="color: ' + (isActive ? 'white' : self.escapeHtml(db.color)) + ';">' + (self.databaseIcons[db.id] || '') + '</span>';
            html += '<span class="database-tab-name">' + self.escapeHtml(db.shortName || db.name) + '</span>';
            if (count) html += '<span class="db-tab-count" title="' + count + ' selected">' + count + '</span>';
            html += '</button>';
        });
        return html + '</div>';
    },

    renderSearchBar() {
        const db = this.getCurrentDatabase();
        const self = this;
        let html = '<div class="databases-search-section">';
        html += '<form class="databases-search-container" id="databases-search-form" role="search" onsubmit="return false;">';
        html += '<div class="databases-search-wrapper">';
        html += '<span class="databases-search-icon">' + this.icons.search + '</span>';
        html += '<input type="search" class="databases-search-input" id="databases-search-input" autocomplete="off" spellcheck="false"' +
            ' aria-label="Search ' + this.escapeHtml(db.name) + '" placeholder="' + this.escapeHtml(db.searchPlaceholder || 'Search…') + '" value="' + this.escapeHtml(this.state.searchQuery) + '">';
        html += '<div class="databases-search-actions">';
        html += '<button type="button" class="databases-clear-btn" id="databases-clear-btn" title="Clear search" aria-label="Clear search" style="display: ' + (this.state.searchQuery ? 'flex' : 'none') + ';">' + this.icons.close + '</button>';
        html += '</div></div>';
        html += '<button type="submit" class="databases-search-btn" id="databases-search-btn">' + this.icons.search + 'Search</button>';
        html += '</form>';
        html += this.renderFilters(db);
        html += '<div class="databases-examples">';
        html += '<span class="databases-examples-label">Try:</span>';
        (db.exampleQueries || []).forEach(function (q, i) {
            html += '<button type="button" class="databases-example-chip" data-query="' + self.escapeHtml(q) + '" style="animation-delay: ' + (i * 0.06) + 's;">' + self.escapeHtml(q) + '</button>';
        });
        if (db.idFormat) html += '<span class="db-id-format" title="Identifier format">ID: ' + this.escapeHtml(db.idFormat) + '</span>';
        html += '</div>';
        html += '<div class="databases-examples" id="db-recent-searches-row" style="margin-top:4px;min-height:0;"></div>';
        html += '<div class="db-suggestion-row" id="db-suggestion-row" hidden></div>';
        html += '</div>';
        return html;
    },

    renderFilters(db) {
        const filters = db.filters || [];
        if (!filters.length) return '';
        const current = this._filters(db.id);
        const self = this;
        let html = '<div class="db-filter-row" role="group" aria-label="Filters">';
        filters.forEach(function (f) {
            const key = self.escapeHtml(f.key);
            if (f.type === 'toggle') {
                html += '<label class="db-filter-toggle"><input type="checkbox" data-filter="' + key + '"' + (current[f.key] ? ' checked' : '') + '> ' + self.escapeHtml(f.label) + '</label>';
            } else if (f.type === 'select') {
                html += '<label class="db-filter-select"><span>' + self.escapeHtml(f.label) + '</span><select data-filter="' + key + '">';
                (f.options || []).forEach(function (o) {
                    const value = String(o.value == null ? '' : o.value);
                    html += '<option value="' + self.escapeHtml(value) + '"' + (String(current[f.key] || '') === value ? ' selected' : '') + '>' + self.escapeHtml(o.label) + '</option>';
                });
                html += '</select></label>';
            }
        });
        return html + '</div>';
    },

    _renderRecentChipsDOM(row) {
        row.textContent = '';
        const recent = this._getRecentSearches();
        if (recent.length === 0) return;
        const label = document.createElement('span');
        label.className = 'databases-examples-label';
        label.style.color = 'var(--text-tertiary)';
        label.textContent = 'Recent:';
        row.appendChild(label);
        recent.forEach(q => {
            const chip = document.createElement('button');
            chip.type = 'button';
            chip.className = 'databases-example-chip db-recent-chip';
            chip.textContent = q;
            chip.addEventListener('click', () => this._runFromChip(q));
            row.appendChild(chip);
        });
        const clearBtn = document.createElement('button');
        clearBtn.type = 'button';
        clearBtn.className = 'databases-example-chip db-recent-clear';
        clearBtn.title = 'Clear recent searches';
        clearBtn.textContent = '\u00d7 clear';
        clearBtn.addEventListener('click', () => this._clearRecentSearches());
        row.appendChild(clearBtn);
    },

    _refreshRecentChips() {
        const row = document.getElementById('db-recent-searches-row');
        if (row) this._renderRecentChipsDOM(row);
    },

    _clearRecentSearches() {
        try { localStorage.removeItem(this._recentKey()); } catch (e) { /* ignore */ }
        const row = document.getElementById('db-recent-searches-row');
        if (row) row.textContent = '';
    },

    _renderSuggestions() {
        const row = document.getElementById('db-suggestion-row');
        if (!row) return;
        row.textContent = '';
        const list = (this.state.suggestions || []).filter(s => this._db(s.database));
        if (!list.length) { row.hidden = true; return; }
        row.hidden = false;
        const label = document.createElement('span');
        label.className = 'databases-examples-label';
        label.textContent = 'Looks like:';
        row.appendChild(label);
        list.forEach(s => {
            const chip = document.createElement('button');
            chip.type = 'button';
            chip.className = 'db-suggestion-chip';
            const db = this._db(s.database);
            chip.textContent = s.label + ' \u2192 search ' + (db.shortName || db.name);
            chip.addEventListener('click', () => this.switchDatabase(s.database, s.id));
            row.appendChild(chip);
        });
    },

    renderWelcome() {
        const db = this.getCurrentDatabase();
        let html = '<div class="databases-empty">';
        html += '<div class="databases-empty-visual"><div class="databases-empty-icon-wrapper" style="background: ' + this.escapeHtml(db.color) + '20;">' + (this.databaseIcons[db.id] || '') + '</div></div>';
        html += '<h3 class="databases-empty-title">Search ' + this.escapeHtml(db.name) + '</h3>';
        html += '<p class="databases-empty-description">' + this.escapeHtml(db.description || 'Enter a search term above to find entries.') + '</p>';
        html += '<div class="databases-empty-features">';
        html += '<div class="empty-feature">' + this.icons.download + 'Direct downloads</div>';
        html += '<div class="empty-feature">' + this.icons.save + 'Import several entries at once</div>';
        html += '<div class="empty-feature">' + this.icons.spark + 'Ask Pandora about any entry</div>';
        html += '</div></div>';
        return html;
    },

    renderLoading() {
        return '<div class="databases-loading">' +
            '<div class="databases-loading-visual"><div class="databases-loading-spinner"></div><div class="databases-loading-glow"></div></div>' +
            '<p class="databases-loading-text">Searching ' + this.escapeHtml(this.getCurrentDatabase().name) + '…</p>' +
            '<p class="databases-loading-hint">' + (this.state.source === 'offline' ? 'Searching the copy on this server.' : 'Results come straight from the source; this can take a few seconds.') + '</p>' +
            '</div>';
    },

    renderResults() {
        const query = this.escapeHtml(this.state.searchQuery);
        if (this.state.results.length === 0) {
            const retry = '<button type="button" class="databases-search-btn" data-action="retry" style="margin-top:12px;">Try again</button>';
            if (this.state.lastSearchError && !this.state.searchQuery && this._browsable()) {
                return '<div class="databases-empty"><span class="databases-empty-icon">' + this.icons.empty + '</span><h3 class="databases-empty-title">Search the downloaded entries</h3>' +
                    '<p class="databases-empty-description">This server cannot list its downloaded entries yet (it needs a restart). Search by name or ID above.</p></div>';
            }
            if (this.state.lastSearchError) {
                return '<div class="databases-empty"><span class="databases-empty-icon">' + this.icons.alert + '</span><h3 class="databases-empty-title">Search failed</h3><p class="databases-empty-description">' + this.escapeHtml(this.state.lastSearchError) + '</p>' + retry + '</div>';
            }
            const db = this.getCurrentDatabase();
            const hasFilters = Object.keys(this._filters()).some(k => this._filters()[k]);
            if (!this.state.searchQuery && this._browsable()) return this.renderEmptyBrowse(db, hasFilters);
            return '<div class="databases-empty"><span class="databases-empty-icon">' + this.icons.empty + '</span><h3 class="databases-empty-title">No results for “' + query + '”</h3>' +
                '<p class="databases-empty-description">' + (hasFilters ? 'Filters are on: clear them or try a broader term.' : 'Check the spelling or try a broader term. ' + this.escapeHtml(db.idFormat ? 'IDs look like: ' + db.idFormat + '.' : '')) + '</p>' +
                (hasFilters ? '<button type="button" class="databases-search-btn" data-action="clear-filters" style="margin-top:12px;">Clear filters</button>' : '') + '</div>';
        }
        const pagination = this.state.pagination || {};
        const total = pagination.total || this.state.results.length;
        const selection = this._selection();
        const pageAllSelected = this.state.results.every(r => selection[r.id]);
        let html = '<div class="databases-summary">';
        html += '<div class="databases-summary-info">';
        html += '<label class="db-select-all" title="Select all shown results"><input type="checkbox" data-action="select-page"' + (pageAllSelected ? ' checked' : '') + ' aria-label="Select all shown results"></label>';
        if (this.state.searchQuery) html += '<span class="databases-summary-count"><strong>' + total.toLocaleString() + '</strong> result' + (total === 1 ? '' : 's') + ' for “' + query + '”';
        else html += '<span class="databases-summary-count"><strong>' + total.toLocaleString() + '</strong> entr' + (total === 1 ? 'y' : 'ies') + ' downloaded' + this._packNote();
        if (total > this.state.results.length) html += ' <span class="db-summary-shown">· showing ' + this.state.results.length.toLocaleString() + '</span>';
        if (this.state.matched) html += ' <span class="db-summary-note">· ' + this.escapeHtml(this.state.matched) + '</span>';
        if (this.state.source === 'offline' && this.state.searchQuery) html += ' <span class="db-summary-note">· from this server</span>';
        if (this.state.via === 'uniprot') html += ' <span class="db-summary-note">· found via UniProt</span>';
        html += '</span></div>';
        html += '<div class="databases-summary-actions">';
        html += '<button type="button" class="databases-view-toggle' + (this.state.view === 'grid' ? ' databases-view-toggle-active' : '') + '" data-view="grid" title="Grid view" aria-label="Grid view" aria-pressed="' + (this.state.view === 'grid') + '">' + this.icons.grid + '</button>';
        html += '<button type="button" class="databases-view-toggle' + (this.state.view === 'list' ? ' databases-view-toggle-active' : '') + '" data-view="list" title="List view" aria-label="List view" aria-pressed="' + (this.state.view === 'list') + '">' + this.icons.list + '</button>';
        html += '</div></div>';
        html += '<div class="databases-grid' + (this.state.view === 'list' ? ' databases-grid-list' : '') + '">';
        this.state.results.forEach((result, index) => { html += this.renderResultCard(result, index); });
        html += '</div>';
        if (pagination.has_next) {
            html += '<div class="databases-load-more-wrapper"><button type="button" class="databases-load-more-btn" id="databases-load-more" data-page="' + ((pagination.page || 1) + 1) + '">' +
                'Load more <span class="databases-load-more-hint">' + this.state.results.length.toLocaleString() + ' of ' + total.toLocaleString() + '</span></button></div>';
        } else if (total > 20) {
            html += '<div class="databases-load-more-wrapper"><span class="databases-all-loaded">' + (total > this.state.results.length ? 'Showing the first ' + this.state.results.length.toLocaleString() + ' results; refine the search to see others.' : 'All ' + total.toLocaleString() + ' results loaded') + '</span></div>';
        }
        return html;
    },

    renderResultCard(result, index) {
        const dbId = this.state.currentDatabase;
        const dbConfig = this.getCurrentDatabase();
        const id = String(result.id || '');
        const eid = this.escapeHtml(id);
        const selected = !!this._selection()[id];
        const delay = Math.min(index, 12) * 0.03;
        let html = '<article class="database-card' + (selected ? ' db-card-selected' : '') + '" data-id="' + eid + '" tabindex="0" aria-label="' + this.escapeHtml((result.title || id) + ' (' + id + ')') + '" style="animation-delay: ' + delay + 's;">';
        html += '<div class="database-card-header">';
        html += '<div class="database-card-id-wrapper">';
        html += '<label class="db-card-check" title="Select for import"><input type="checkbox" data-action="select" data-id="' + eid + '"' + (selected ? ' checked' : '') + ' aria-label="Select ' + eid + '"></label>';
        html += '<button type="button" class="database-card-id ' + this.escapeHtml(dbId) + '" data-action="copy" data-id="' + eid + '" title="Copy ID">' + eid + '</button>';
        html += '</div>';
        html += '<div class="db-card-badges">' + this.renderBadges(result, dbId) + '<span class="database-card-badge" style="background: ' + this.escapeHtml(dbConfig.color) + '20; color: ' + this.escapeHtml(dbConfig.color) + ';">' + this.escapeHtml(dbConfig.shortName) + '</span></div>';
        html += '</div>';
        html += '<div class="database-card-body">';
        html += '<h4 class="database-card-title"><button type="button" class="db-card-title-btn" data-action="expand" data-id="' + eid + '">' + this.escapeHtml(this._titleCase(result.title || id)) + '</button></h4>';
        const desc = result.description && result.description !== result.title ? result.description : '';
        if (desc) html += '<p class="database-card-description">' + this.escapeHtml(desc) + '</p>';
        html += '<div class="database-card-meta">' + this.renderCardMeta(result, dbId) + '</div>';
        html += '</div>';
        html += '<div class="database-card-footer"><div class="database-card-actions">';
        html += '<button type="button" class="database-card-btn database-card-btn-secondary" data-action="expand" data-id="' + eid + '" title="Details">' + this.icons.details + 'Details</button>';
        html += '<button type="button" class="database-card-btn database-card-btn-secondary" data-action="download" data-id="' + eid + '" title="Download ' + this.escapeHtml((dbConfig.defaultFormat || '').toUpperCase()) + '">' + this.icons.download + 'Download</button>';
        const url = this._safeUrl(result.url) || this.getSourceUrl(dbId, id);
        if (url) html += '<a href="' + this.escapeHtml(url) + '" target="_blank" rel="noopener noreferrer" class="database-card-btn database-card-btn-secondary db-card-icon-btn" title="Open on the source website" aria-label="Open ' + eid + ' on the source website">' + this.icons.external + '</a>';
        html += '</div>';
        html += '<button type="button" class="database-card-btn database-card-btn-primary" data-action="save" data-id="' + eid + '">' + this.icons.save + 'Import</button>';
        html += '</div></article>';
        return html;
    },

    renderBadges(result, dbId) {
        const out = [];
        if (dbId === 'pdb' && (result.offline_formats || []).some(f => f !== 'fasta')) {
            out.push('<span class="db-badge db-badge-good" title="The structure file is stored on this server">Structure here</span>');
        }
        if (dbId === 'clinvar' && result.significance) {
            const s = String(result.significance);
            const cls = /^(likely )?benign/i.test(s) ? 'db-badge-good' : /pathogenic/i.test(s) && !/conflicting/i.test(s) ? 'db-badge-low' : 'db-badge-ok';
            out.push('<span class="db-badge ' + cls + '" title="Reported clinical significance">' + this.escapeHtml(s.split(/[;|]/)[0]) + '</span>');
        }
        if (dbId === 'go' && result.obsolete) out.push('<span class="db-badge db-badge-low">Obsolete</span>');
        if (dbId === 'pdb' && result.resolution) {
            const r = Number(result.resolution);
            out.push('<span class="db-badge ' + (r <= 2 ? 'db-badge-good' : r <= 3 ? 'db-badge-ok' : 'db-badge-low') + '" title="Resolution">' + this.escapeHtml(r.toFixed(2)) + ' \u00C5</span>');
        }
        if ((dbId === 'uniprot' || dbId === 'alphafold') && result.reviewed) {
            out.push('<span class="db-badge db-badge-good" title="Reviewed (Swiss-Prot)">Reviewed</span>');
        }
        if (dbId === 'alphafold' && result.plddt != null) {
            const p = Number(result.plddt);
            out.push('<span class="db-badge ' + (p >= 90 ? 'db-badge-good' : p >= 70 ? 'db-badge-ok' : 'db-badge-low') + '" title="Mean pLDDT (model confidence)">pLDDT ' + this.escapeHtml(p.toFixed(1)) + '</span>');
        }
        return out.join('');
    },

    renderCardMeta(result, dbId) {
        const items = [];
        const add = (value, title, mono) => {
            if (value === null || value === undefined || value === '' || value === 'N/A') return;
            items.push('<span class="database-card-meta-item' + (mono ? ' db-mono' : '') + '"' + (title ? ' title="' + this.escapeHtml(title) + '"' : '') + '>' + this.escapeHtml(String(value)) + '</span>');
        };
        if (dbId === 'pdb') {
            add(result.organism, 'Organism');
            add(this._titleCase(result.method || ''), 'Method');
            add(result.release_date ? result.release_date.slice(0, 4) : '', 'Released');
            (result.ligands || []).slice(0, 3).forEach(l => add(l, 'Ligand', true));
        } else if (dbId === 'uniprot') {
            add(result.gene, 'Gene');
            add(result.organism, 'Organism');
            add(result.sequence_length ? result.sequence_length + ' aa' : '', 'Length');
            add(result.entry_name, 'Entry name', true);
        } else if (dbId === 'alphafold') {
            add(result.gene, 'Gene');
            add(result.organism, 'Organism');
            add(result.sequence_length ? result.sequence_length + ' aa' : '', 'Length');
            add(result.uniprot_id, 'UniProt', true);
        } else if (dbId === 'pubchem') {
            add(result.formula, 'Formula', true);
            add(result.molecular_weight ? result.molecular_weight + ' g/mol' : '', 'Molecular weight');
            add(result.xlogp != null ? 'XLogP ' + result.xlogp : '', 'XLogP');
        } else if (dbId === 'ncbi_protein' || dbId === 'ncbi_nucleotide') {
            add(result.organism, 'Organism');
            add(result.sequence_length ? Number(result.sequence_length).toLocaleString() + ' ' + (result.unit || '') : '', 'Length');
            add(result.molecule, 'Molecule');
            add(result.source, 'Source');
        } else if (dbId === 'chembl') {
            add(result.formula, 'Formula', true);
            add(result.molecular_weight ? result.molecular_weight + ' g/mol' : '', 'Molecular weight');
            add(this._phase(result.max_phase), 'Development phase');
            add(result.first_approval, 'First approval');
            if (!result.formula) add(result.inchikey, 'InChIKey', true);
        } else if (dbId === 'chebi') {
            add(result.formula, 'Formula', true);
            add(result.molecular_weight ? result.molecular_weight + ' g/mol' : '', 'Molecular weight');
            add((result.cas || [])[0], 'CAS number', true);
        } else if (dbId === 'go') {
            add(this._titleCase(result.namespace || ''), 'Ontology');
        } else if (dbId === 'clinvar') {
            add(result.gene, 'Gene');
            add((result.conditions || [])[0], 'Condition');
            add(result.rs, 'dbSNP', true);
        } else {
            add(result.organism, 'Organism');
        }
        return items.join('');
    },

    _renderBulkBar() {
        const bar = document.getElementById('db-bulk-bar');
        if (!bar) return;
        const selection = this._selection();
        const ids = Object.keys(selection);
        if (!ids.length) { bar.hidden = true; bar.textContent = ''; return; }
        bar.hidden = false;
        const db = this.getCurrentDatabase();
        const self = this;
        let html = '<span class="db-bulk-count"><strong>' + ids.length + '</strong> selected</span>';
        html += '<span class="db-bulk-ids">' + ids.slice(0, 6).map(function (i) { return self.escapeHtml(i); }).join(', ') + (ids.length > 6 ? ' …' : '') + '</span>';
        html += '<span class="db-bulk-spacer"></span>';
        html += this._projectSelectHtml('db-bulk-project');
        html += '<select class="db-expand-select" id="db-bulk-format" aria-label="File format">' + this._formatOptions(db) + '</select>';
        html += '<button type="button" class="database-card-btn database-card-btn-primary" data-bulk="import"' + (this.state.projects.length ? '' : ' disabled title="Create a project first"') + '>' + this.icons.save + 'Import ' + ids.length + '</button>';
        html += '<button type="button" class="database-card-btn database-card-btn-secondary" data-bulk="ask">' + this.icons.spark + 'Ask Pandora</button>';
        html += '<button type="button" class="database-card-btn database-card-btn-secondary" data-bulk="clear">Clear</button>';
        bar.innerHTML = html;
    },

    _projectSelectHtml(id) {
        if (!this.state.projects.length) return '<span class="db-bulk-note">No project yet</span>';
        let last = null;
        try { last = localStorage.getItem(this.PROJECT_KEY); } catch (e) { /* ignore */ }
        const self = this;
        let html = '<select class="db-expand-select" id="' + id + '" aria-label="Project to import into">';
        this.state.projects.forEach(function (p) {
            html += '<option value="' + self.escapeHtml(String(p.id)) + '"' + (String(p.id) === last ? ' selected' : '') + '>' + self.escapeHtml(p.name) + '</option>';
        });
        return html + '</select>';
    },

    _formatOptions(db, preferred) {
        const self = this;
        const pick = preferred || db.defaultFormat;
        return this._formats(db).map(function (f) {
            return '<option value="' + self.escapeHtml(f.id) + '"' + (f.id === pick ? ' selected' : '') + '>' + self.escapeHtml(f.label) + '</option>';
        }).join('');
    },

    // ------------------------------------------------------------------
    // events
    // ------------------------------------------------------------------
    bindEvents() {
        const root = this.state.container.querySelector('.databases-container');
        if (!root) return;

        root.querySelectorAll('.database-tab').forEach(tab => {
            tab.addEventListener('click', () => this.switchDatabase(tab.dataset.db));
        });
        const tablist = root.querySelector('.databases-tabs');
        if (tablist) {
            tablist.addEventListener('keydown', (e) => {
                if (e.key !== 'ArrowRight' && e.key !== 'ArrowLeft') return;
                const tabs = Array.from(tablist.querySelectorAll('.database-tab'));
                const index = tabs.findIndex(t => t.classList.contains('active'));
                const next = tabs[(index + (e.key === 'ArrowRight' ? 1 : tabs.length - 1)) % tabs.length];
                if (next) { this.switchDatabase(next.dataset.db); e.preventDefault(); }
            });
        }

        const input = root.querySelector('#databases-search-input');
        const clearBtn = root.querySelector('#databases-clear-btn');
        const form = root.querySelector('#databases-search-form');
        let debounceTimer = null;
        if (form) {
            form.addEventListener('submit', (e) => {
                e.preventDefault();
                clearTimeout(debounceTimer);
                if (input && input.value.trim()) this.search(input.value, 1, { explicit: true });
            });
        }
        if (input) {
            input.addEventListener('input', () => {
                if (clearBtn) clearBtn.style.display = input.value ? 'flex' : 'none';
                clearTimeout(debounceTimer);
                const value = input.value.trim();
                if (value.length >= 3 && value !== this.state.searchQuery) {
                    debounceTimer = setTimeout(() => this.search(value, 1), 650);
                }
            });
            input.addEventListener('keydown', (e) => {
                if (e.key === 'Escape' && input.value) { e.preventDefault(); this.clearSearch(); }
                if (e.key === 'ArrowDown') {
                    const first = root.querySelector('.database-card');
                    if (first) { e.preventDefault(); first.focus(); }
                }
            });
        }
        if (clearBtn) clearBtn.addEventListener('click', () => this.clearSearch());

        root.querySelectorAll('.databases-example-chip[data-query]').forEach(chip => {
            chip.addEventListener('click', () => this._runFromChip(chip.dataset.query));
        });
        root.querySelectorAll('[data-filter]').forEach(control => {
            control.addEventListener('change', () => {
                const filters = this._filters();
                filters[control.dataset.filter] = control.type === 'checkbox' ? control.checked : control.value;
                this._persist();
                if (this.state.searchQuery || this._browsable()) this.search(this.state.searchQuery, 1);
            });
        });

        const recentRow = root.querySelector('#db-recent-searches-row');
        if (recentRow) this._renderRecentChipsDOM(recentRow);
        this._renderSuggestions();

        const content = root.querySelector('#databases-content');
        content.addEventListener('click', (e) => this._onContentClick(e));
        content.addEventListener('change', (e) => this._onContentChange(e));
        content.addEventListener('keydown', (e) => this._onCardKey(e));

        const bar = root.querySelector('#db-bulk-bar');
        bar.addEventListener('click', (e) => {
            const btn = e.target.closest('[data-bulk]');
            if (!btn || btn.disabled) return;
            if (btn.dataset.bulk === 'import') this.importSelected(btn);
            else if (btn.dataset.bulk === 'clear') this.clearSelection();
            else if (btn.dataset.bulk === 'ask') this.askCopilotAboutSelection();
        });
        bar.addEventListener('change', (e) => {
            if (e.target.id === 'db-bulk-project') {
                try { localStorage.setItem(this.PROJECT_KEY, e.target.value); } catch (err) { /* ignore */ }
            }
        });
    },

    _bindGlobal() {
        if (this._globalBound) return;
        this._globalBound = true;
        document.addEventListener('keydown', (e) => {
            if (!this._isMounted()) return;
            const tag = (e.target && e.target.tagName) || '';
            const typing = /INPUT|TEXTAREA|SELECT/.test(tag) || (e.target && e.target.isContentEditable);
            if (e.key === 'Escape' && document.getElementById('db-expand-overlay')) {
                e.preventDefault();
                this.closeDrawer();
                return;
            }
            if (e.key === '/' && !typing && !e.ctrlKey && !e.metaKey && !e.altKey && !document.getElementById('db-expand-overlay')) {
                const input = document.getElementById('databases-search-input');
                if (input) { e.preventDefault(); input.focus(); input.select(); }
            }
        });
        document.addEventListener('click', (e) => {
            if (!e.target.closest || e.target.closest('.project-selector')) return;
            document.querySelectorAll('.db-project-pop').forEach(p => p.remove());
        });
    },

    _onContentClick(e) {
        const loadMore = e.target.closest('#databases-load-more');
        if (loadMore && !loadMore.disabled) {
            this.search(this.state.searchQuery, parseInt(loadMore.dataset.page, 10) || 2);
            return;
        }
        const toggle = e.target.closest('.databases-view-toggle');
        if (toggle) {
            this.state.view = toggle.dataset.view === 'list' ? 'list' : 'grid';
            this._persist();
            document.querySelectorAll('.databases-view-toggle').forEach(b => {
                const on = b.dataset.view === this.state.view;
                b.classList.toggle('databases-view-toggle-active', on);
                b.setAttribute('aria-pressed', String(on));
            });
            const grid = document.querySelector('.databases-grid');
            if (grid) grid.classList.toggle('databases-grid-list', this.state.view === 'list');
            return;
        }
        const pick = e.target.closest('.project-selector-item[data-project-id]');
        if (pick) {
            const entryId = pick.dataset.entryId;
            const projectId = pick.dataset.projectId;
            document.querySelectorAll('.db-project-pop').forEach(p => p.remove());
            try { localStorage.setItem(this.PROJECT_KEY, projectId); } catch (err) { /* ignore */ }
            const btn = document.querySelector('button[data-action="save"][data-id="' + this._cssEscape(entryId) + '"]');
            this._withBusy(btn, 'Importing…', () => this.saveToProject(entryId, projectId));
            return;
        }
        const btn = e.target.closest('[data-action]');
        if (!btn || btn.tagName === 'INPUT') return;
        const id = btn.dataset.id;
        switch (btn.dataset.action) {
            case 'download': this.downloadEntry(id); break;
            case 'expand': this.expandEntry(id); break;
            case 'save': e.stopPropagation(); this.toggleProjectDropdown(id, btn); break;
            case 'copy': this._copy(id); break;
            case 'retry': this.search(this.state.searchQuery, 1, { explicit: true }); break;
            case 'search-local': this.setSource('offline', this.state.searchQuery); break;
            case 'clear-filters':
                this.state.filters[this.state.currentDatabase] = {};
                this._persist();
                this.render(this.state.container);
                this.search(this.state.searchQuery, 1);
                break;
            default: break;
        }
    },

    _onContentChange(e) {
        const box = e.target;
        if (box.dataset.action === 'select') {
            this._setSelected(box.dataset.id, box.checked);
        } else if (box.dataset.action === 'select-page') {
            this.state.results.forEach(r => this._setSelected(r.id, box.checked, true));
            document.querySelectorAll('.database-card input[data-action="select"]').forEach(cb => {
                cb.checked = box.checked;
                const card = cb.closest('.database-card');
                if (card) card.classList.toggle('db-card-selected', box.checked);
            });
            this._afterSelectionChange();
        }
    },

    _onCardKey(e) {
        const card = e.target.closest('.database-card');
        if (!card || e.target !== card) return;
        const id = card.dataset.id;
        if (e.key === 'Enter') { e.preventDefault(); this.expandEntry(id); }
        else if (e.key === 'x' || e.key === ' ') {
            e.preventDefault();
            const cb = card.querySelector('input[data-action="select"]');
            if (cb) { cb.checked = !cb.checked; this._setSelected(id, cb.checked); }
        } else if (e.key === 'ArrowDown' || e.key === 'ArrowRight' || e.key === 'ArrowUp' || e.key === 'ArrowLeft') {
            const cards = Array.from(document.querySelectorAll('.database-card'));
            const index = cards.indexOf(card);
            const next = cards[index + ((e.key === 'ArrowDown' || e.key === 'ArrowRight') ? 1 : -1)];
            if (next) { e.preventDefault(); next.focus(); }
            else if (index === 0 && e.key === 'ArrowUp') {
                const input = document.getElementById('databases-search-input');
                if (input) { e.preventDefault(); input.focus(); }
            }
        }
    },

    _setSelected(id, on, silent) {
        const selection = this._selection();
        if (on) {
            const result = this.state.results.find(r => String(r.id) === String(id));
            selection[id] = { id: id, title: result ? String(result.title || '') : '' };
        } else {
            delete selection[id];
        }
        const card = document.querySelector('.database-card[data-id="' + this._cssEscape(id) + '"]');
        if (card) {
            card.classList.toggle('db-card-selected', !!on);
            const box = card.querySelector('input[data-action="select"]');
            if (box) box.checked = !!on;
        }
        if (!silent) this._afterSelectionChange();
    },

    _afterSelectionChange() {
        this._renderBulkBar();
        const all = document.querySelector('input[data-action="select-page"]');
        if (all) all.checked = this.state.results.length > 0 && this.state.results.every(r => this._selection()[r.id]);
        const tab = document.querySelector('.database-tab.active');
        if (tab) {
            const count = Object.keys(this._selection()).length;
            let badge = tab.querySelector('.db-tab-count');
            if (count && !badge) { badge = document.createElement('span'); badge.className = 'db-tab-count'; tab.appendChild(badge); }
            if (badge) { if (count) badge.textContent = String(count); else badge.remove(); }
        }
    },

    clearSelection() {
        this.state.selected[this.state.currentDatabase] = {};
        document.querySelectorAll('.database-card input[data-action="select"]').forEach(cb => { cb.checked = false; });
        document.querySelectorAll('.db-card-selected').forEach(c => c.classList.remove('db-card-selected'));
        this._afterSelectionChange();
    },

    _runFromChip(query) {
        const input = document.getElementById('databases-search-input');
        if (input) input.value = query;
        const clearBtn = document.getElementById('databases-clear-btn');
        if (clearBtn) clearBtn.style.display = 'flex';
        this.search(query, 1, { explicit: true });
    },

    clearSearch() {
        const input = document.getElementById('databases-search-input');
        if (input) { input.value = ''; input.focus(); }
        this._seq += 1;  // drop any answer still on its way
        Object.assign(this.state, { searchQuery: '', results: [], pagination: null, suggestions: [], matched: null, via: null, lastSearchError: null, isLoading: false });
        const clearBtn = document.getElementById('databases-clear-btn');
        if (clearBtn) clearBtn.style.display = 'none';
        const root = document.querySelector('.databases-container');
        if (root) root.classList.remove('db-has-results');
        this._persist();
        if (this._browsable()) { this.search('', 1); return; }
        this.updateContent(this.renderWelcome());
        this._renderSuggestions();
    },

    async switchDatabase(dbId, query) {
        if (!this._db(dbId)) return;
        const keepQuery = query !== undefined ? String(query) : '';
        this._seq += 1;
        Object.assign(this.state, {
            currentDatabase: dbId, results: [], searchQuery: keepQuery, pagination: null, suggestions: [],
            matched: null, via: null, lastSearchError: null, isLoading: false
        });
        this.closeDrawer();
        this._persist();
        if (this.state.container) {
            this.render(this.state.container);
            const tab = document.querySelector('.database-tab.active');
            if (tab && !keepQuery) tab.focus();
        }
        if (keepQuery) this.search(keepQuery, 1, { explicit: true });
    },

    // ------------------------------------------------------------------
    // search
    // ------------------------------------------------------------------
    _recentKey() { return 'db_recent_searches_' + this.state.currentDatabase; },

    _saveRecentSearch(query) {
        try {
            const key = this._recentKey();
            let recent = JSON.parse(localStorage.getItem(key) || '[]');
            recent = [query].concat(recent.filter(q => q.toLowerCase() !== query.toLowerCase())).slice(0, 8);
            localStorage.setItem(key, JSON.stringify(recent));
        } catch (e) { /* ignore */ }
    },

    _getRecentSearches() {
        try {
            const list = JSON.parse(localStorage.getItem(this._recentKey()) || '[]');
            return Array.isArray(list) ? list.filter(q => typeof q === 'string').slice(0, 8) : [];
        } catch (e) { return []; }
    },

    async search(query, page, options) {
        const opts = options || {};
        const text = String(query || '').trim();
        const browse = !text && this._browsable();
        if (text.length < 2 && !browse) {
            if (opts.explicit && typeof Toast !== 'undefined') Toast.warning('Enter at least 2 characters');
            return;
        }
        const currentPage = page || 1;
        const seq = ++this._seq;
        const dbId = this.state.currentDatabase;
        this.state.searchQuery = text;
        this.state.isLoading = true;
        this._persist();
        const input = document.getElementById('databases-search-input');
        if (input && input.value.trim() !== text && document.activeElement !== input) {
            input.value = text;
            const clearBtn = document.getElementById('databases-clear-btn');
            if (clearBtn) clearBtn.style.display = 'flex';
        }
        let countBefore = this.state.results.length;
        if (currentPage === 1) {
            Object.assign(this.state, { results: [], pagination: null, lastSearchError: null, matched: null, via: null });
            countBefore = 0;
            this.updateContent(this.renderLoading());
            if (opts.explicit && text) { this._saveRecentSearch(text); this._refreshRecentChips(); }
        } else {
            const more = document.getElementById('databases-load-more');
            if (more) { more.disabled = true; more.textContent = 'Loading…'; }
        }
        const filters = this._filters(dbId);
        let url = '/api/databases/' + encodeURIComponent(dbId) + '/search?query=' + encodeURIComponent(text) + '&limit=20&page=' + currentPage + this._src('&');
        Object.keys(filters).forEach(function (key) {
            const value = filters[key];
            if (value === true) url += '&' + encodeURIComponent(key) + '=true';
            else if (value) url += '&' + encodeURIComponent(key) + '=' + encodeURIComponent(value);
        });
        let response = null;
        let error = null;
        try {
            response = await API.get(url, { silent: true, cacheTTL: 0 });
        } catch (e) {
            error = e;
        }
        if (seq !== this._seq || dbId !== this.state.currentDatabase) return;  // a newer search took over
        this.state.isLoading = false;
        if (response && response.status === 'success') {
            const fresh = (response.results || []).filter(r => r && r.id);
            if (currentPage === 1) this.state.results = fresh;
            else {
                const known = new Set(this.state.results.map(r => String(r.id)));
                this.state.results = this.state.results.concat(fresh.filter(r => !known.has(String(r.id))));
            }
            this.state.pagination = response.pagination || null;
            this.state.suggestions = response.suggestions || [];
            this.state.matched = response.matched || null;
            this.state.via = response.via || null;
            this.state.lastSearchError = null;
        } else {
            const message = (error && error.message) || (response && response.message) || 'Search failed';
            if (currentPage === 1) {
                this.state.results = [];
                this.state.lastSearchError = message;
            } else if (typeof Toast !== 'undefined') {
                Toast.error('Loading more failed: ' + message);
            }
        }
        const root = document.querySelector('.databases-container');
        if (root) root.classList.toggle('db-has-results', true);
        this.updateContent(this.renderResults());
        this._renderSuggestions();
        if (currentPage > 1) {
            const cards = document.querySelectorAll('.database-card');
            if (cards[countBefore]) { cards[countBefore].scrollIntoView({ behavior: 'smooth', block: 'nearest' }); cards[countBefore].focus({ preventScroll: true }); }
        }
    },

    // ------------------------------------------------------------------
    // actions
    // ------------------------------------------------------------------
    downloadEntry(entryId, format, dbId) {
        const database = dbId || this.state.currentDatabase;
        const db = this._db(database) || this.getCurrentDatabase();
        const fmt = format || db.defaultFormat;
        const link = document.createElement('a');
        link.href = '/api/databases/' + encodeURIComponent(database) + '/' + encodeURIComponent(entryId) + '/download?format=' + encodeURIComponent(fmt) + this._src('&');
        link.rel = 'noopener';
        document.body.appendChild(link);
        link.click();
        link.remove();
        if (typeof Toast !== 'undefined') Toast.info('Downloading ' + entryId + ' (' + String(fmt).toUpperCase() + ')');
    },

    toggleProjectDropdown(entryId, anchor) {
        const existing = document.querySelector('.db-project-pop');
        if (existing) {
            const same = existing.dataset.entryId === entryId;
            existing.remove();
            if (same) return;
        }
        if (!this.state.projects.length) {
            if (typeof Toast !== 'undefined') Toast.warning('Create a project first, then import into it.');
            return;
        }
        const pop = document.createElement('div');
        pop.className = 'project-selector-dropdown open db-project-pop project-selector';
        pop.dataset.entryId = entryId;
        let html = '<div class="project-selector-header">Import ' + this.escapeHtml(entryId) + ' into</div>';
        this.state.projects.forEach(p => {
            html += '<button type="button" class="project-selector-item" data-project-id="' + this.escapeHtml(String(p.id)) + '" data-entry-id="' + this.escapeHtml(entryId) + '">' +
                '<span class="project-selector-item-name">' + this.escapeHtml(p.name) + '</span></button>';
        });
        pop.innerHTML = html;
        const host = anchor.closest('.database-card-footer') || anchor.parentNode;
        host.style.position = 'relative';
        host.appendChild(pop);
        const first = pop.querySelector('button');
        if (first) first.focus();
        pop.addEventListener('keydown', (e) => {
            if (e.key === 'Escape') { e.stopPropagation(); pop.remove(); anchor.focus(); }
        });
    },

    closeAllDropdowns() {
        document.querySelectorAll('.db-project-pop').forEach(p => p.remove());
    },

    async saveToProject(entryId, projectId, format, dbId) {
        const database = dbId || this.state.currentDatabase;
        const db = this._db(database) || this.getCurrentDatabase();
        try {
            const response = await API.post('/api/databases/' + encodeURIComponent(database) + '/import', {
                project_id: parseInt(projectId, 10),
                identifier: entryId,
                file_format: format || db.defaultFormat,
                source: this.state.source
            });
            if (response.status !== 'success') throw new Error(response.message || 'Import failed');
            const project = response.file && response.file.project_name ? response.file.project_name : 'the project';
            if (typeof Toast !== 'undefined') Toast.success('Imported ' + (response.file ? response.file.filename : entryId) + ' into ' + project);
            return true;
        } catch (e) {
            if (typeof Toast !== 'undefined') Toast.error('Import failed: ' + (e.message || 'Unknown error'));
            return false;
        }
    },

    async importSelected(btn) {
        const ids = Object.keys(this._selection());
        const projectSelect = document.getElementById('db-bulk-project');
        const formatSelect = document.getElementById('db-bulk-format');
        if (!ids.length || !projectSelect) return;
        const projectId = projectSelect.value;
        try { localStorage.setItem(this.PROJECT_KEY, projectId); } catch (e) { /* ignore */ }
        await this._withBusy(btn, 'Importing ' + ids.length + '…', async () => {
            try {
                const response = await API.post('/api/databases/' + encodeURIComponent(this.state.currentDatabase) + '/import', {
                    project_id: parseInt(projectId, 10),
                    identifiers: ids.slice(0, 20),
                    file_format: formatSelect ? formatSelect.value : undefined,
                    source: this.state.source
                });
                const failed = response.failed || [];
                if (typeof Toast !== 'undefined') {
                    if (failed.length) Toast.warning(response.message + '. Failed: ' + failed.map(f => f.identifier + ' (' + f.message + ')').slice(0, 3).join('; '));
                    else Toast.success(response.message || ('Imported ' + ids.length + ' entries'));
                }
                (response.imported || []).forEach(item => this._setSelected(item.identifier, false, true));
                this._afterSelectionChange();
                if (ids.length > 20 && typeof Toast !== 'undefined') Toast.info('The first 20 were imported; import the rest in a second step.');
            } catch (e) {
                if (typeof Toast !== 'undefined') Toast.error('Import failed: ' + (e.message || 'Unknown error'));
            }
        });
    },

    askCopilot(prompt) {
        if (typeof window.PhonosCopilotAsk === 'function') {
            window.PhonosCopilotAsk(prompt);
        } else if (typeof Toast !== 'undefined') {
            Toast.warning('Pandora is not available on this server.');
        }
    },

    askCopilotAboutSelection() {
        const db = this.getCurrentDatabase();
        const ids = Object.keys(this._selection());
        if (!ids.length) return;
        this.askCopilot('Compare these ' + db.shortName + ' entries and tell me which suits my project best, with the evidence: ' + ids.slice(0, 12).join(', ') + '.');
    },

    _copy(text) {
        const done = () => { if (typeof Toast !== 'undefined') Toast.success('Copied ' + text); };
        if (navigator.clipboard && navigator.clipboard.writeText) {
            navigator.clipboard.writeText(text).then(done).catch(() => { /* clipboard blocked */ });
        }
    },

    async _withBusy(btn, label, work) {
        let original = null;
        if (btn) { original = btn.innerHTML; btn.disabled = true; btn.textContent = label; }
        try { return await work(); } finally {
            if (btn && document.body.contains(btn)) { btn.disabled = false; btn.innerHTML = original; }
        }
    },

    // ------------------------------------------------------------------
    // details drawer
    // ------------------------------------------------------------------
    async expandEntry(entryId, dbId) {
        const database = dbId || this.state.currentDatabase;
        const btn = document.querySelector('.database-card-btn[data-action="expand"][data-id="' + this._cssEscape(entryId) + '"]');
        if (btn?.disabled) return;
        const request = {};
        this._previewRequest = request;
        const original = btn ? btn.innerHTML : null;
        this._returnFocus = document.activeElement;
        if (btn) { btn.disabled = true; btn.textContent = 'Loading…'; }
        try {
            const response = await API.get('/api/databases/' + encodeURIComponent(database) + '/preview/' + encodeURIComponent(entryId) + this._src('?'),
                this.state.source === 'offline' ? { silent: true, cacheTTL: 0 } : { silent: true });
            if (request !== this._previewRequest) return;
            if (response.status === 'success') this.renderModal(response.metadata || {}, entryId, database);
            else if (typeof Toast !== 'undefined') Toast.error(response.message || 'Failed to load details');
        } catch (e) {
            if (request === this._previewRequest && typeof Toast !== 'undefined') Toast.error('Details could not be loaded: ' + (e.message || 'Unknown error'));
        } finally {
            if (btn && document.body.contains(btn)) { btn.disabled = false; btn.innerHTML = original; }
        }
    },

    closeDrawer() {
        this._previewRequest = null;
        const overlay = document.getElementById('db-expand-overlay');
        if (!overlay) return;
        this.destroyViewer();
        overlay.remove();
        this.state.openEntry = null;
        if (this._returnFocus && document.body.contains(this._returnFocus)) this._returnFocus.focus();
        this._notifyContext();
    },

    renderModal(metadata, identifier, dbIdArg) {
        const existing = document.getElementById('db-expand-overlay');
        if (existing) { this.destroyViewer(); existing.remove(); }

        const dbId = dbIdArg || this.state.currentDatabase;
        const dbConfig = this._drawerConfig(this._db(dbId) || this.getCurrentDatabase(), metadata);
        const entityId = String(identifier || metadata.id || 'Unknown');
        const stored = metadata.offline_formats;  // only for PDB entries of the local copy
        const has3D = ['pdb', 'alphafold', 'pubchem'].includes(dbId) && (!stored || stored.includes('pdb') || stored.includes('cif'));
        const sequence = metadata.sequence || '';
        const title = this._titleCase(metadata.title || entityId);
        this.state.openEntry = { database: dbId, id: entityId, title: String(metadata.title || entityId).slice(0, 120) };
        this._notifyContext();

        let tabsHtml = '<button type="button" class="db-expand-tab active" data-tab="overview" role="tab" aria-selected="true">Overview</button>';
        if (has3D) tabsHtml += '<button type="button" class="db-expand-tab" data-tab="3d-viewer" role="tab" aria-selected="false">3D structure</button>';
        if (sequence) tabsHtml += '<button type="button" class="db-expand-tab" data-tab="sequence" role="tab" aria-selected="false">Sequence</button>';
        tabsHtml += '<button type="button" class="db-expand-tab" data-tab="details" role="tab" aria-selected="false">All properties</button>';

        const self = this;
        let detailsHtml = '';
        Object.keys(metadata).forEach(function (k) {
            const v = metadata[k];
            if (k === 'sequence' || v === null || v === '' || v === undefined) return;
            let text;
            if (Array.isArray(v)) text = v.filter(x => typeof x !== 'object').join(', ');
            else if (typeof v === 'object') return;
            else text = String(v);
            if (!text) return;
            detailsHtml += '<div class="db-expand-detail-row"><div class="db-expand-detail-key">' + self.escapeHtml(k.replace(/_/g, ' ').replace(/\b\w/g, l => l.toUpperCase())) + '</div>' +
                '<div class="db-expand-detail-value">' + self.escapeHtml(text) + '</div></div>';
        });

        let html = '<div class="db-expand-overlay" id="db-expand-overlay">';
        html += '<div class="db-expand-drawer" role="dialog" aria-modal="true" aria-labelledby="db-expand-title">';
        html += '<div class="db-expand-header"><div class="db-expand-title-group">';
        html += '<span class="db-expand-badge" style="background: ' + this.escapeHtml(dbConfig.color) + '20; color: ' + this.escapeHtml(dbConfig.color) + ';">' + this.escapeHtml(dbConfig.shortName) + ' · ' + this.escapeHtml(entityId) + '</span>';
        html += '<h2 class="db-expand-title" id="db-expand-title">' + this.escapeHtml(title) + '</h2>';
        html += '</div><button type="button" class="db-expand-close" id="db-record-focus" aria-pressed="false" aria-label="Expand record" title="Expand record">' + this.icons.details + '</button><button type="button" class="db-expand-close" id="db-expand-close" aria-label="Close details (Esc)">' + this.icons.close + '</button></div>';
        html += '<div class="db-expand-tabs" role="tablist">' + tabsHtml + '</div>';
        html += '<div class="db-expand-body">';
        html += '<div class="db-expand-content active" id="tab-overview">' + this.renderOverviewTab(metadata, dbId) + '</div>';
        if (has3D) {
            const isProtein = dbId !== 'pubchem';
            html += '<div class="db-expand-content" id="tab-3d-viewer"><div class="db-expand-viewer-container" id="db-viewer-container">';
            html += '<div class="db-expand-loading" role="status" id="db-viewer-loading"><div class="db-expand-spinner"></div><span>Loading 3D structure…</span></div>';
            html += '<div class="db-expand-viewer-controls" style="display:none;" id="db-viewer-controls"><div class="db-expand-viewer-toolbar">';
            html += '<button type="button" class="db-expand-viewer-btn ' + (isProtein ? 'active' : '') + '" data-style="cartoon">Cartoon</button>';
            html += '<button type="button" class="db-expand-viewer-btn ' + (!isProtein ? 'active' : '') + '" data-style="stick">Stick</button>';
            html += '<button type="button" class="db-expand-viewer-btn" data-style="sphere">Sphere</button>';
            html += '<button type="button" class="db-expand-viewer-btn" data-style="surface">Surface</button>';
            html += '</div><div class="db-expand-viewer-actions">';
            html += '<button type="button" class="db-expand-viewer-action" id="viewer-spin" aria-pressed="false" title="Toggle spin" aria-label="Toggle spin"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M21.5 2v6h-6M21.34 15.57a10 10 0 1 1-.59-9.21l-3.23 2.14"></path></svg></button>';
            html += '<button type="button" class="db-expand-viewer-action" id="viewer-reset" title="Reset view" aria-label="Reset view"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M3 9l9-7 9 7v11a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"></path></svg></button>';
            html += '<button type="button" class="db-expand-viewer-action" id="db-viewer-expand" aria-label="Expand viewer" title="Expand viewer" aria-pressed="false">' + this.icons.details + '</button>';
            html += '</div></div><div class="db-expand-viewer-canvas" id="db-viewer-canvas"></div>';
            html += '<div class="db-expand-viewer-stats" id="db-viewer-stats" style="display:none;"></div></div></div>';
        }
        if (sequence) {
            html += '<div class="db-expand-content" id="tab-sequence"><div class="db-expand-sequence-container">';
            html += '<div class="db-expand-sequence-toolbar"><span>' + sequence.replace(/\s/g, '').length + ' residues</span><button type="button" class="db-expand-btn" id="db-copy-sequence">' + this.icons.copy + 'Copy sequence</button></div>';
            html += '<div class="db-expand-sequence-legend">';
            ['hydrophobic', 'polar', 'positive', 'negative', 'other'].forEach(function (c) {
                html += '<div class="db-expand-legend-item"><div class="db-expand-legend-color ' + c + '"></div>' + c.charAt(0).toUpperCase() + c.slice(1) + '</div>';
            });
            html += '</div><div class="db-expand-sequence-grid" id="db-sequence-grid">' + this.renderSequenceViewer(sequence) + '</div>';
            html += '<div class="db-expand-sequence-stats"><canvas id="db-sequence-chart"></canvas></div></div></div>';
        }
        html += '<div class="db-expand-content" id="tab-details"><div class="db-property-search"><input type="search" aria-label="Filter properties" placeholder="Filter by property or value" id="db-property-filter"><span role="status" id="db-property-count"></span></div><div class="db-no-match" hidden>No matching properties. <button type="button" class="db-expand-btn">Clear filter</button></div><div class="db-expand-details-grid">' + (detailsHtml || '<p class="db-muted">No further properties.</p>') + '</div></div>';
        html += '</div>';

        html += '<div class="db-expand-footer"><div class="db-expand-format-select">';
        html += '<select class="db-expand-select" id="db-download-format" aria-label="File format">' + this._formatOptions(dbConfig) + '</select>';
        if (this.state.projects.length) html += this._projectSelectHtml('db-expand-project-select');
        html += '</div><div class="db-expand-actions">';
        if (this._canKeep(dbId)) html += '<button type="button" class="db-expand-btn" id="db-btn-keep" title="Store the structure file on this server so that it is available without internet">' + this.icons.save + 'Keep offline</button>';
        else if (this.state.source === 'offline' && has3D && stored && this._isAdmin()) html += '<button type="button" class="db-expand-btn" id="db-btn-unkeep">' + this.icons.close + 'Remove offline structure</button>';
        html += '<button type="button" class="db-expand-btn" id="db-btn-ask">' + this.icons.spark + 'Ask Pandora</button>';
        html += '<button type="button" class="db-expand-btn" id="db-btn-view-source">' + this.icons.external + 'Source</button>';
        html += '<button type="button" class="db-expand-btn" id="db-btn-save-project"' + (this.state.projects.length ? '' : ' disabled title="Create a project first"') + '>' + this.icons.save + 'Import</button>';
        html += '<button type="button" class="db-expand-btn primary" id="db-btn-download">' + this.icons.download + 'Download</button>';
        html += '</div></div></div></div>';

        document.body.insertAdjacentHTML('beforeend', html);
        this.bindExpandEvents(metadata, dbId, entityId);
        const closeBtn = document.getElementById('db-expand-close');
        if (closeBtn) closeBtn.focus();
    },

    renderOverviewTab(metadata, dbId) {
        let html = '';
        const description = metadata.function || metadata.description || '';
        if (description && !(dbId === 'pdb' && description === metadata.description)) html += '<div class="db-expand-description">' + this.escapeHtml(description) + '</div>';
        html += '<div class="db-expand-meta-panel">' + this.renderDatabaseSpecificMeta(metadata, dbId) + '</div>';
        html += this.renderLinks(metadata, dbId);
        if (metadata.citation && metadata.citation.title) {
            const c = metadata.citation;
            const doi = c.doi ? 'https://doi.org/' + encodeURIComponent(c.doi).replace(/%2F/g, '/') : null;
            html += '<div class="db-expand-citation"><span class="db-expand-meta-label">Primary citation</span><p>' + this.escapeHtml(c.title) + '</p>' +
                '<span class="db-muted">' + this.escapeHtml([c.journal, c.year].filter(Boolean).join(' ')) + '</span>' +
                (doi ? ' · <a href="' + this.escapeHtml(doi) + '" target="_blank" rel="noopener noreferrer">DOI ' + this.escapeHtml(c.doi) + '</a>' : '') + '</div>';
        }
        return html;
    },

    renderLinks(metadata, dbId) {
        // Cross-links open the related entry in the matching tab.
        const links = [];
        const self = this;
        const add = function (db, id, label) {
            if (!id || !self._db(db)) return;
            links.push('<button type="button" class="db-link-chip" data-link-db="' + self.escapeHtml(db) + '" data-link-id="' + self.escapeHtml(String(id)) + '">' + self.escapeHtml(label) + '</button>');
        };
        if (dbId === 'pdb') {
            (metadata.uniprot_ids || []).slice(0, 6).forEach(function (acc) { add('uniprot', acc, 'UniProt ' + acc); add('alphafold', acc, 'AlphaFold ' + acc); });
        } else if (dbId === 'uniprot') {
            if (metadata.alphafold !== false) add('alphafold', metadata.id, 'AlphaFold model');
            (metadata.pdb_ids || []).slice(0, 8).forEach(function (pid) { add('pdb', pid, 'PDB ' + pid); });
            if ((metadata.pdb_count || 0) > 8) add('pdb', metadata.id, 'All ' + metadata.pdb_count + ' PDB entries');
        } else if (dbId === 'alphafold') {
            add('uniprot', metadata.uniprot_id, 'UniProt ' + (metadata.uniprot_id || ''));
            add('pdb', metadata.uniprot_id, 'Experimental structures');
        }
        if (!links.length) return '';
        return '<div class="db-expand-links"><span class="db-expand-meta-label">Related</span><div class="db-link-row">' + links.join('') + '</div></div>';
    },

    renderDatabaseSpecificMeta(metadata, dbId) {
        const self = this;
        const item = function (label, value, mono) {
            if (value === null || value === undefined || value === '' || value === 'N/A') return '';
            return '<div class="db-expand-meta-group"><span class="db-expand-meta-label">' + self.escapeHtml(label) + '</span>' +
                '<span class="db-expand-meta-value' + (mono ? ' monospace' : '') + '">' + self.escapeHtml(String(value)) + '</span></div>';
        };
        let html = '';
        if (dbId === 'pdb') {
            html += item('Resolution', metadata.resolution ? Number(metadata.resolution).toFixed(2) + ' \u00C5' : null);
            html += item('Method', this._titleCase(metadata.method || ''));
            html += item('Organism', metadata.organism);
            html += item('Molecules', metadata.description);
            html += item('Classification', this._titleCase(metadata.classification || ''));
            html += item('Ligands', (metadata.ligands || []).join(', '), true);
            html += item('Weight', metadata.molecular_weight_kda ? metadata.molecular_weight_kda + ' kDa' : null);
            html += item('Released', metadata.release_date);
            html += item('Authors', metadata.authors);
        } else if (dbId === 'uniprot') {
            html += item('Gene', metadata.gene_name || metadata.gene);
            html += item('Organism', metadata.organism);
            html += item('Length', metadata.sequence_length ? metadata.sequence_length + ' aa' : null);
            html += item('Mass', metadata.mass ? Number(metadata.mass).toLocaleString() + ' Da' : null);
            html += item('Status', metadata.status);
            html += item('Location', metadata.subcellular_location);
            html += item('Entry name', metadata.entry_name, true);
        } else if (dbId === 'alphafold') {
            const confidence = metadata.plddt != null ? Number(metadata.plddt) : null;
            if (confidence != null && !isNaN(confidence)) {
                const cls = confidence >= 90 ? 'high' : confidence >= 70 ? 'medium' : 'low';
                html += '<div class="db-expand-meta-group"><span class="db-expand-meta-label">Mean pLDDT</span>' +
                    '<span class="db-expand-meta-value" style="font-weight:700;">' + this.escapeHtml(confidence.toFixed(1)) + '</span>' +
                    '<div class="db-expand-confidence-bar" role="img" aria-label="Confidence ' + this.escapeHtml(confidence.toFixed(0)) + ' of 100"><div class="db-expand-confidence-fill ' + cls + '" style="width: ' + Math.max(0, Math.min(100, confidence)) + '%"></div></div></div>';
            }
            const bands = metadata.plddt_bands || {};
            if (Object.keys(bands).length) {
                const pct = function (v) { return v == null ? '–' : Math.round(v * 100) + '%'; };
                html += item('Confidence bands', 'very high ' + pct(bands.very_high) + ' · confident ' + pct(bands.confident) + ' · low ' + pct(bands.low) + ' · very low ' + pct(bands.very_low));
            }
            html += item('Model version', metadata.model_version ? 'v' + metadata.model_version : null);
            html += item('UniProt', metadata.uniprot_id, true);
            html += item('Gene', metadata.gene);
            html += item('Organism', metadata.organism);
            html += item('Length', metadata.sequence_length ? metadata.sequence_length + ' aa' : null);
            html += item('Model date', metadata.model_date);
        } else if (dbId === 'pubchem') {
            html += item('Formula', metadata.molecular_formula || metadata.formula, true);
            html += item('Molecular weight', metadata.molecular_weight ? metadata.molecular_weight + ' g/mol' : null);
            html += item('XLogP', metadata.xlogp);
            html += item('TPSA', metadata.tpsa != null ? metadata.tpsa + ' \u00C5\u00B2' : null);
            html += item('H-bond donors / acceptors', (metadata.h_bond_donor_count != null || metadata.h_bond_acceptor_count != null) ? (metadata.h_bond_donor_count ?? '–') + ' / ' + (metadata.h_bond_acceptor_count ?? '–') : null);
            html += item('IUPAC name', metadata.iupac_name);
            html += item('SMILES', metadata.isomeric_smiles || metadata.smiles, true);
            html += item('InChIKey', metadata.inchikey, true);
        } else if (dbId === 'ncbi_protein' || dbId === 'ncbi_nucleotide') {
            html += item('Organism', metadata.organism);
            html += item('Length', metadata.sequence_length ? Number(metadata.sequence_length).toLocaleString() + ' ' + (metadata.unit || '') : null);
            html += item('Molecule', metadata.molecule);
            html += item('Source', metadata.source);
            html += item('Updated', metadata.release_date);
        } else if (dbId === 'chembl') {
            html += item('Development phase', this._phase(metadata.max_phase));
            html += item('First approval', metadata.first_approval);
            html += item('Formula', metadata.formula, true);
            html += item('Molecular weight', metadata.molecular_weight ? metadata.molecular_weight + ' g/mol' : null);
            html += item('ALogP', metadata.xlogp);
            html += item('TPSA', metadata.tpsa != null ? metadata.tpsa + ' \u00C5\u00B2' : null);
            html += item('QED', metadata.qed);
            html += item('Rule-of-five violations', metadata.ro5_violations);
            html += item('Synonyms', (metadata.synonyms || []).slice(0, 8).join(', '));
            html += item('SMILES', metadata.smiles, true);
            html += item('InChIKey', metadata.inchikey, true);
        } else if (dbId === 'chebi') {
            html += item('Formula', metadata.formula, true);
            html += item('Molecular weight', metadata.molecular_weight ? metadata.molecular_weight + ' g/mol' : null);
            html += item('Synonyms', (metadata.synonyms || []).slice(0, 8).join(', '));
            html += item('IUPAC name', metadata.iupac_name);
            html += item('CAS number', (metadata.cas || []).join(', '), true);
            html += item('SMILES', metadata.smiles, true);
            html += item('InChIKey', metadata.inchikey, true);
        } else if (dbId === 'go') {
            html += item('Ontology', this._titleCase(metadata.namespace || ''));
            html += item('Synonyms', (metadata.synonyms || []).join(', '));
            html += item('Parents', (metadata.parents || []).map(p => p.name ? p.name + ' (' + p.id + ')' : p.id).join(', '));
        } else if (dbId === 'clinvar') {
            html += item('Significance', metadata.significance);
            html += item('Review status', metadata.review_status);
            html += item('Conditions', (metadata.conditions || []).join(', '));
            html += item('Gene', metadata.gene);
            html += item('Type', metadata.variant_type);
            html += item('Position (GRCh38)', metadata.chromosome && metadata.start ? metadata.chromosome + ':' + metadata.start + (metadata.stop !== metadata.start ? '-' + metadata.stop : '') : null, true);
            html += item('dbSNP', metadata.rs, true);
            html += item('Last evaluated', metadata.last_evaluated);
        } else {
            let count = 0;
            Object.keys(metadata).forEach(function (k) {
                if (count < 6 && k !== 'id' && typeof metadata[k] !== 'object' && metadata[k]) { html += item(k.replace(/_/g, ' '), metadata[k]); count++; }
            });
        }
        return html;
    },

    bindExpandEvents(metadata, dbId, entityId) {
        const overlay = document.getElementById('db-expand-overlay');
        document.getElementById('db-expand-close').addEventListener('click', () => this.closeDrawer());
        overlay.addEventListener('click', (e) => { if (e.target === overlay) this.closeDrawer(); });

        const focusButton = overlay.querySelector('#db-record-focus');
        focusButton.addEventListener('click', () => {
            const focused = overlay.classList.toggle('db-record-focused');
            focusButton.setAttribute('aria-pressed', String(focused));
            focusButton.title = focused ? 'Restore record (Esc)' : 'Expand record';
            focusButton.setAttribute('aria-label', focusButton.title);
            this.viewer?.resize();
        });
        const filter = overlay.querySelector('#db-property-filter');
        const noMatch = overlay.querySelector('.db-no-match');
        const clearFilter = () => {
            filter.value = '';
            updateFilter();
            filter.focus();
        };
        noMatch.querySelector('button').addEventListener('click', clearFilter);
        overlay.addEventListener('keydown', e => {
            if (e.key !== 'Escape' || overlay.classList.contains('db-viewer-wide')) return;
            if (e.target === filter && filter.value) clearFilter();
            else if (overlay.classList.contains('db-record-focused')) {
                focusButton.click();
                focusButton.focus();
            } else return;
            e.preventDefault();
            e.stopPropagation();
        });
        const rows = Array.from(overlay.querySelectorAll('.db-expand-detail-row'));
        const updateFilter = () => {
            const query = filter.value.trim().toLowerCase();
            let matches = 0;
            rows.forEach(row => {
                row.hidden = !row.textContent.toLowerCase().includes(query);
                if (!row.hidden) matches++;
            });
            noMatch.hidden = !query || matches > 0 || !rows.length;
            overlay.querySelector('#db-property-count').textContent = matches + ' of ' + rows.length;
        };
        filter.addEventListener('input', updateFilter);
        updateFilter();

        const expand = overlay.querySelector('#db-viewer-expand');
        if (expand) {
            expand.addEventListener('click', () => {
                const wide = overlay.classList.toggle('db-viewer-wide');
                expand.setAttribute('aria-pressed', String(wide));
                expand.title = wide ? 'Restore viewer (Esc)' : 'Expand viewer';
                expand.setAttribute('aria-label', expand.title);
                this.viewer?.resize();
            });
            overlay.addEventListener('keydown', e => {
                if (e.key === 'Escape' && overlay.classList.contains('db-viewer-wide')) {
                    e.preventDefault();
                    e.stopPropagation();
                    expand.click();
                    expand.focus();
                }
            }, true);
        }

        const tabs = Array.from(overlay.querySelectorAll('.db-expand-tab'));
        tabs.forEach((tab, index) => {
            const panel = overlay.querySelector('#tab-' + tab.dataset.tab);
            tab.id = 'db-tab-' + tab.dataset.tab;
            tab.tabIndex = index ? -1 : 0;
            tab.setAttribute('aria-controls', panel.id);
            panel.setAttribute('role', 'tabpanel');
            panel.setAttribute('aria-labelledby', tab.id);
            tab.addEventListener('keydown', e => {
                const next = {ArrowRight: index + 1, ArrowLeft: index - 1, Home: 0, End: tabs.length - 1}[e.key];
                if (typeof next !== 'number') return;
                e.preventDefault();
                const target = tabs[(next + tabs.length) % tabs.length];
                target.focus();
                target.click();
            });
        });
        const body = overlay.querySelector('.db-expand-body');
        const scrollPositions = new Map();
        tabs.forEach(tab => {
            tab.addEventListener('click', () => {
                const targetId = tab.dataset.tab;
                const current = tabs.find(t => t.classList.contains('active'));
                if (current === tab) return;
                if (current) scrollPositions.set(current.dataset.tab, body.scrollTop);
                tabs.forEach(t => {
                    t.tabIndex = t === tab ? 0 : -1;
                    t.classList.toggle('active', t === tab);
                    t.setAttribute('aria-selected', String(t === tab));
                });
                overlay.querySelectorAll('.db-expand-content').forEach(c => c.classList.remove('active'));
                const panel = document.getElementById('tab-' + targetId);
                if (panel) panel.classList.add('active');
                body.scrollTop = scrollPositions.get(targetId) || 0;
                if (targetId === '3d-viewer') {
                    if (!this.viewerLoaded) this.loadViewer(entityId, dbId);
                    else this.viewer?.resize();
                }
                if (targetId === 'sequence' && !this.sequenceStatsLoaded && metadata.sequence) this.renderSequenceStats(metadata.sequence);
            });
        });

        overlay.querySelectorAll('[data-link-db]').forEach(chip => {
            chip.addEventListener('click', () => this.switchDatabase(chip.dataset.linkDb, chip.dataset.linkId));
        });

        const sourceUrl = this._safeUrl(metadata.url) || this.getSourceUrl(dbId, entityId);
        document.getElementById('db-btn-view-source').addEventListener('click', () => {
            if (sourceUrl) window.open(sourceUrl, '_blank', 'noopener');
            else if (typeof Toast !== 'undefined') Toast.warning('No source link available for this entry');
        });
        document.getElementById('db-btn-download').addEventListener('click', () => {
            const format = document.getElementById('db-download-format');
            this.downloadEntry(entityId, format ? format.value : null, dbId);
        });
        document.getElementById('db-btn-save-project').addEventListener('click', async (e) => {
            const projectSelect = document.getElementById('db-expand-project-select');
            if (!projectSelect || !projectSelect.value) {
                if (typeof Toast !== 'undefined') Toast.warning('Create a project first');
                return;
            }
            try { localStorage.setItem(this.PROJECT_KEY, projectSelect.value); } catch (err) { /* ignore */ }
            const format = document.getElementById('db-download-format');
            await this._withBusy(e.currentTarget, 'Importing…', () => this.saveToProject(entityId, projectSelect.value, format ? format.value : null, dbId));
        });
        const keepBtn = document.getElementById('db-btn-keep') || document.getElementById('db-btn-unkeep');
        if (keepBtn) keepBtn.addEventListener('click', () => this._withBusy(keepBtn, 'Working…', () => this.keepOffline(entityId, keepBtn.id === 'db-btn-keep')));
        document.getElementById('db-btn-ask').addEventListener('click', () => {
            const db = this._db(dbId) || this.getCurrentDatabase();
            const label = metadata.title ? ' (' + String(metadata.title).slice(0, 80) + ')' : '';
            this.askCopilot('Tell me about ' + db.shortName + ' entry ' + entityId + label + ': what it is, how reliable it is, and how I could use it in my project.');
        });
        const copySeq = document.getElementById('db-copy-sequence');
        if (copySeq) copySeq.addEventListener('click', () => {
            const seq = String(metadata.sequence || '').replace(/\s/g, '');
            if (navigator.clipboard) navigator.clipboard.writeText(seq).then(() => { if (typeof Toast !== 'undefined') Toast.success('Sequence copied (' + seq.length + ' aa)'); }).catch(() => { /* blocked */ });
        });

        overlay.querySelectorAll('.db-expand-viewer-btn').forEach(btn => {
            btn.addEventListener('click', () => {
                overlay.querySelectorAll('.db-expand-viewer-btn').forEach(b => b.classList.remove('active'));
                btn.classList.add('active');
                this.setViewerStyle(btn.dataset.style, dbId);
            });
        });
        const spin = document.getElementById('viewer-spin');
        if (spin) spin.addEventListener('click', () => this.toggleViewerSpin());
        const reset = document.getElementById('viewer-reset');
        if (reset) reset.addEventListener('click', () => { if (this.viewer && this.viewer._plugin) this.viewer.resetView(); });

        // Keep Tab inside the drawer.
        overlay.addEventListener('keydown', (e) => {
            if (e.key !== 'Tab') return;
            const focusable = Array.from(overlay.querySelectorAll('button:not([disabled]):not([tabindex="-1"]), input, select, a[href], [tabindex="0"]')).filter(el => el.offsetParent !== null);
            if (!focusable.length) return;
            const first = focusable[0];
            const last = focusable[focusable.length - 1];
            if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
            else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
        });
    },

    async loadViewer(entityId, dbId) {
        this.viewerLoaded = true;
        const loading = document.getElementById('db-viewer-loading');
        const canvas = document.getElementById('db-viewer-canvas');
        const current = () => canvas.isConnected && this._loadingCanvas === canvas;
        this._loadingCanvas = canvas;
        try {
            if (typeof PhonosViewer === 'undefined') throw new Error('The 3D viewer library is not loaded');
            canvas.setAttribute('data-phonos-viewer', '');
            const isAlphafold = dbId === 'alphafold';
            this.viewer = PhonosViewer.create(canvas, { alphafoldView: isAlphafold, hideControls: true, sequencePanel: false, focusPanel: false });
            this.viewerSpinning = false;
            const requested = dbId === 'pubchem' ? 'sdf3d' : 'pdb';
            const res = await API.get('/api/databases/' + encodeURIComponent(dbId) + '/content/' + encodeURIComponent(entityId) + '?format=' + requested + this._src('&'), { silent: true });
            if (!current()) return;
            if (!(res.status === 'success' && res.content)) throw new Error(res.message || 'No structural content available');
            const served = (res.format || requested).replace('sdf3d', 'sdf');
            const format = served === 'cif' ? 'mmcif' : served;
            await this.viewer.loadData(res.content, format === 'mmcif' ? 'cif' : format, { alphafoldView: isAlphafold });
            if (!current()) return;
            loading.style.display = 'none';
            document.getElementById('db-viewer-controls').style.display = 'flex';
            const activeStyle = document.querySelector('.db-expand-viewer-btn.active');
            if (activeStyle) this.setViewerStyle(activeStyle.dataset.style, dbId);
            const atoms = res.content.split('\n').filter(l => l.startsWith('ATOM') || l.startsWith('HETATM')).length;
            const stats = document.getElementById('db-viewer-stats');
            stats.textContent = '';
            [atoms ? atoms.toLocaleString() + ' atoms' : '', 'Format: ' + served.toUpperCase()].filter(Boolean).forEach(text => {
                const span = document.createElement('span');
                span.textContent = text;
                stats.appendChild(span);
            });
            stats.style.display = 'flex';
        } catch (e) {
            if (!current()) return;
            if (loading) {
                loading.style.display = 'flex';
                loading.textContent = '';
                const msg = document.createElement('span');
                msg.style.color = 'var(--accent-danger)';
                msg.textContent = 'Failed to load the structure';
                const detail = document.createElement('span');
                detail.style.fontSize = '0.75rem';
                detail.style.opacity = '0.7';
                detail.textContent = e.message || '';
                loading.appendChild(msg);
                loading.appendChild(detail);
                const retry = document.createElement('button');
                retry.type = 'button';
                retry.className = 'db-expand-btn';
                retry.textContent = 'Try again';
                retry.addEventListener('click', () => {
                    this.viewer?.destroy();
                    this.viewer = null;
                    canvas.replaceChildren();
                    loading.textContent = 'Loading 3D structure…';
                    this.loadViewer(entityId, dbId);
                }, {once: true});
                loading.appendChild(retry);
            }
        }
    },

    setViewerStyle(styleName, dbId) {
        if (!this.viewer || !this.viewer._plugin) return;
        if (this.viewer.setVisualStyle) this.viewer.setVisualStyle(styleName);
        if (dbId === 'alphafold') this.viewer.applyConfidenceColoring();
        else this.viewer.applyDefaultColoring();
    },

    toggleViewerSpin() {
        if (!this.viewer || !this.viewer._plugin) return;
        const btn = document.getElementById('viewer-spin');
        this.viewerSpinning = !this.viewerSpinning;
        this.viewer.toggleSpin(this.viewerSpinning);
        if (btn) {
            btn.classList.toggle('active', this.viewerSpinning);
            btn.setAttribute('aria-pressed', String(this.viewerSpinning));
        }
    },

    destroyViewer() {
        this._loadingCanvas = null;
        if (this.viewer) {
            if (this.viewerSpinning && this.viewer._plugin) this.viewer.toggleSpin(false);
            if (this.viewer.destroy) this.viewer.destroy();
            this.viewer = null;
        }
        this.viewerLoaded = false;
        this.sequenceStatsLoaded = false;
        if (this.seqChart) { this.seqChart.destroy(); this.seqChart = null; }
    },

    renderSequenceViewer(sequence) {
        if (!sequence) return 'No sequence available';
        const hydrophobic = 'AILMFWYV', polar = 'STNQ', positive = 'RHK', negative = 'DE';
        const clean = sequence.replace(/\s/g, '').toUpperCase().replace(/[^A-Z*-]/g, '');
        let html = '';
        for (let i = 0; i < clean.length; i++) {
            if (i > 0 && i % 60 === 0) html += '<br>';
            else if (i > 0 && i % 10 === 0) html += '<span class="db-expand-sequence-chunk"></span>';
            const aa = clean[i];
            const cls = hydrophobic.includes(aa) ? 'hydrophobic' : polar.includes(aa) ? 'polar' : positive.includes(aa) ? 'positive' : negative.includes(aa) ? 'negative' : 'other';
            html += '<span class="db-expand-aa ' + cls + '" title="' + aa + (i + 1) + '">' + aa + '</span>';
        }
        return html;
    },

    renderSequenceStats(sequence) {
        this.sequenceStatsLoaded = true;
        const ctx = document.getElementById('db-sequence-chart');
        if (!ctx || !sequence || typeof Chart === 'undefined') return;
        const clean = sequence.replace(/\s/g, '').toUpperCase();
        const counts = {};
        for (const aa of clean) counts[aa] = (counts[aa] || 0) + 1;
        const sorted = Object.keys(counts).sort((a, b) => counts[b] - counts[a]);
        const color = aa => 'AILMFWYV'.includes(aa) ? 'rgb(14, 165, 233)' : 'STNQ'.includes(aa) ? 'rgb(16, 185, 129)' : 'RHK'.includes(aa) ? 'rgb(239, 68, 68)' : 'DE'.includes(aa) ? 'rgb(59, 130, 246)' : 'rgb(113, 113, 122)';
        this.seqChart = new Chart(ctx, {
            type: 'bar',
            data: { labels: sorted, datasets: [{ label: 'Residues', data: sorted.map(aa => counts[aa]), backgroundColor: sorted.map(color), borderRadius: 4 }] },
            options: {
                responsive: true, maintainAspectRatio: false, plugins: { legend: { display: false } },
                scales: {
                    y: { beginAtZero: true, grid: { color: 'rgba(255, 255, 255, 0.05)', drawBorder: false }, ticks: { color: '#71717a' } },
                    x: { grid: { display: false }, ticks: { color: '#a1a1aa', font: { family: 'monospace', weight: 'bold' } } }
                }
            }
        });
    },

    // ------------------------------------------------------------------
    // Pandora page context
    // ------------------------------------------------------------------
    agentContext() {
        if (!this._isMounted()) return null;
        const db = this.getCurrentDatabase();
        const out = { settings: { source: this.state.source }, facts: [], selection: [] };
        if (!db) { out.facts.push('Offline databases: ' + (this.state.offlineMessage || 'none installed')); return out; }
        out.settings.database = db.id;
        if (this.state.source === 'offline') out.facts.push('Offline view: use source=offline in database_search / database_import');
        if (this.state.searchQuery) out.settings.query = this.state.searchQuery.slice(0, 80);
        const filters = this._filters();
        Object.keys(filters).forEach(function (k) { if (filters[k]) out.settings['filter_' + k] = filters[k] === true ? true : String(filters[k]); });
        const pagination = this.state.pagination;
        if (this.state.lastSearchError) out.facts.push('Last search failed: ' + this.state.lastSearchError);
        else if (this.state.searchQuery && pagination) out.facts.push(db.shortName + ' search: ' + (pagination.total || 0) + ' hits, ' + this.state.results.length + ' shown');
        this.state.results.slice(0, 8).forEach(r => {
            const bits = [r.organism, r.gene, r.method, r.resolution ? Number(r.resolution).toFixed(2) + ' A' : '', r.plddt != null ? 'pLDDT ' + r.plddt : '', r.formula].filter(Boolean);
            out.facts.push(db.id + ':' + r.id + ' ' + String(r.title || '').slice(0, 70) + (bits.length ? ' (' + bits.join(', ').slice(0, 60) + ')' : ''));
        });
        Object.keys(this.state.selected).forEach(dbId => {
            Object.keys(this.state.selected[dbId] || {}).forEach(id => {
                const item = this.state.selected[dbId][id];
                out.selection.push({ type: 'db_entry', id: dbId + ':' + id, label: item && item.title ? item.title.slice(0, 90) : undefined });
            });
        });
        if (this.state.openEntry) {
            out.entity = { type: 'db_entry', id: this.state.openEntry.database + ':' + this.state.openEntry.id, label: this.state.openEntry.title };
        }
        return out;
    },

    // ------------------------------------------------------------------
    // online / offline
    // ------------------------------------------------------------------
    _isAdmin() {
        const c = window.PHONOS_CONFIG || {};
        return !!(c.isAdmin || c.systemRole === 'admin');
    },

    _src(joiner) {
        return this.state.source === 'offline' ? joiner + 'source=offline' : '';
    },

    renderSourceSwitch() {
        return '';
    },

    /** Offline, an empty search lists every downloaded entry of the current database. */
    _browsable() {
        return this.state.source === 'offline' && !!(this.state.databases || []).length;
    },

    /** " · AlphaFold DB: E. coli (release Aug 2025)" for the downloaded packs of the current database. */
    _packNote() {
        const packs = this.getCurrentDatabase().packs || [];
        if (!packs.length) return ' <span class="db-summary-note">· on this server</span>';
        const self = this;
        return packs.map(function (p) {
            const when = p.release ? new Date(p.release) : null;
            const release = when && !isNaN(when) ? ' (release ' + when.toLocaleDateString(undefined, { month: 'short', year: 'numeric' }) + ')' : '';
            return ' <span class="db-summary-note">· ' + self.escapeHtml(p.name || p.id) + release + '</span>';
        }).join('');
    },

    renderEmptyBrowse(db, hasFilters) {
        const stored = (db.packs || []).reduce(function (n, p) { return n + (Number(p.entries) || 0); }, 0);
        const text = hasFilters ? 'No downloaded entry matches the filters.'
            : stored ? 'The local database service is older than this Phonos and cannot list entries yet. Search by name or ID above, or ask an administrator to update the service in Model Library → Database.'
                : 'This database has no entries on this server yet.';
        return '<div class="databases-empty"><span class="databases-empty-icon">' + this.icons.empty + '</span><h3 class="databases-empty-title">Nothing to list</h3>' +
            '<p class="databases-empty-description">' + this.escapeHtml(text) + '</p>' +
            (hasFilters ? '<button type="button" class="databases-search-btn" data-action="clear-filters" style="margin-top:12px;">Clear filters</button>' : '') + '</div>';
    },

    renderNothingOffline() {
        const link = this._isAdmin()
            ? '<a class="databases-search-btn db-offline-link" href="#model-library/database">Open Model Library → Database</a>' : '';
        return '<div class="databases-empty"><span class="databases-empty-icon">' + this.icons.empty + '</span>' +
            '<h3 class="databases-empty-title">No offline database available</h3>' +
            '<p class="databases-empty-description">' + this.escapeHtml(this.state.offlineMessage || 'Nothing is installed on this server yet.') + '</p>' + link + '</div>';
    },

    _bindSource(root) {
        root.querySelectorAll('[data-source]').forEach(btn => {
            btn.addEventListener('click', () => { if (btn.dataset.source !== this.state.source) this.setSource(btn.dataset.source); });
        });
    },

    async setSource(source, query) {
        const keep = query !== undefined ? String(query) : this.state.searchQuery;
        this._seq += 1;  // an answer of the other source must not arrive here
        this.closeDrawer();
        Object.assign(this.state, {
            source: 'online', databases: null, results: [], searchQuery: keep, pagination: null,
            suggestions: [], matched: null, via: null, lastSearchError: null, isLoading: false
        });
        try { localStorage.removeItem(this.SOURCE_KEY); } catch (e) { /* ignore */ }
        const seq = this._seq;
        await this._loadDatabases();
        if (seq !== this._seq || !this.state.container || !document.body.contains(this.state.container)) return;
        this.render(this.state.container);
        const active = this.state.container.querySelector('.db-source-option.active');
        if (active) active.focus();
        this._notifyContext();
        if (keep && (this.state.databases || []).length) this.search(keep, 1);
    },

    /** Offline PDB entries offer only the formats that are really stored. */
    _drawerConfig(db, metadata) {
        if (!metadata.offline_formats) return db;
        const formats = this._formats(db).filter(f => metadata.offline_formats.includes(f.id));
        return Object.assign({}, db, { formats: formats.length ? formats : db.formats });
    },

    _canKeep() {
        return false;
    },

    async keepOffline(pdbId, on) {
        const url = '/api/admin/local-databases/structures/' + encodeURIComponent(pdbId);
        try {
            const r = on ? await API.put(url, {}) : await API.delete(url);
            if (r.status !== 'success') throw new Error(r.message || 'Failed');
            if (typeof Toast !== 'undefined') Toast.success(on ? pdbId + ' is now available offline' : 'The offline structure of ' + pdbId + ' was removed');
            if (!on) { this.closeDrawer(); if (this.state.searchQuery || this._browsable()) this.search(this.state.searchQuery, 1); }
        } catch (e) {
            if (typeof Toast !== 'undefined') Toast.error(e.message || 'That did not work');
        }
    },

    _registerAgentContext() {
        window.PhonosViewContext = window.PhonosViewContext || {};
        window.PhonosViewContext.databases = () => this.agentContext();
    },

    _notifyContext() {
        // agent-context.js listens to clicks and DOM changes; the drawer lives outside #content-area.
        try { document.dispatchEvent(new CustomEvent('phonos:view-context')); } catch (e) { /* old browsers */ }
    },

    // ------------------------------------------------------------------
    // helpers
    // ------------------------------------------------------------------
    updateContent(html) {
        const content = document.getElementById('databases-content');
        if (content) content.innerHTML = html;
        this._notifyContext();
    },

    escapeHtml(text) {
        if (text === null || text === undefined || text === '') return '';
        return String(text).replace(/[&<>"']/g, function (ch) {
            return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[ch];
        });
    },

    _cssEscape(value) {
        return window.CSS && CSS.escape ? CSS.escape(String(value)) : String(value).replace(/["\\]/g, '\\$&');
    },

    _safeUrl(url) {
        return typeof url === 'string' && /^https:\/\//i.test(url) ? url : null;
    },

    _titleCase(text) {
        // RCSB titles and methods arrive in upper case; show them in sentence case.
        const value = String(text || '');
        if (value.length < 4 || value !== value.toUpperCase() || !/[A-Z]{4}/.test(value)) return value;
        const lower = value.toLowerCase()
            .replace(/\b(nmr|dna|rna|mrna|trna|atp|adp|gtp|nad|nadh|nadph|fad|hiv|sars|cov|mers|mhc|tcr|fab|scfv|ec)\b/g, m => m.toUpperCase())
            .replace(/([\s-])(ii|iii|iv)\b/g, (m, sep, num) => sep + num.toUpperCase());
        return lower.charAt(0).toUpperCase() + lower.slice(1);
    }
};

window.DatabasesModule = DatabasesModule;
