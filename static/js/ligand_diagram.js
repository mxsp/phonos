/**
 * PhonosLigandDiagram - Schrödinger Maestro-style 2D protein-ligand interaction diagram.
 *
 * Features:
 * - Authentic Maestro teardrop/leaf-shaped residue petals oriented toward contacted ligand atoms
 * - Continuous color-coded binding-pocket contour band with dashed solvent-accessible portals
 * - Two visual themes: Maestro Light (publication white) & Dark Lab (carried into SVG/PNG export)
 * - Maestro-style connectors: curved directional H-bond arrows, red-to-blue gradient salt bridges,
 *   green pi-pi stacking with ring centroid markers, red cation-pi with (+) badge, halogen arrows,
 *   metal coordination lines, and dog-leg water bridges
 * - Grey-blue solvent exposure halos around exposed ligand atoms, pill-backed Å distance labels,
 *   drag-to-rearrange residues (with live petal rotation & localStorage persistence), pan/zoom,
 *   and interactive floating chemistry hover tooltip.
 *
 * All SVG nodes are built with createElementNS (never innerHTML).
 */
(function (global) {
    'use strict';

    var SVG_NS = 'http://www.w3.org/2000/svg';

    // Themes: 'maestro' (classic Schrödinger publication light) and 'dark' (Phonos dark lab)
    var THEMES = {
        maestro: {
            bg: '#ffffff',
            bond: '#1e293b',
            carbon: '#1e293b',
            atomBg: '#ffffff',
            chargeColor: '#b45309',
            distBg: '#ffffff',
            distBorder: 'rgba(15, 23, 42, 0.16)',
            solventColor: '#94a3b8',
            solventOpacity: '0.42',
            pocketGap: '#94a3b8',
            waterFill: '#e0f2fe',
            waterStroke: '#0284c7',
            waterText: '#0369a1',
            resText: '#0f172a',
            resNumText: '#334155',
            elements: {
                N: '#1d4ed8', O: '#dc2626', S: '#ca8a04', P: '#ea580c',
                F: '#15803d', CL: '#15803d', BR: '#7e22ce', I: '#6d28d9',
                SE: '#ca8a04', B: '#be185d'
            },
            interactions: {
                hydrogen_bond:      { color: '#9333ea', dash: '0',       width: 2.1, label: 'H-bond', directional: true, curved: true },
                halogen_bond:       { color: '#0891b2', dash: '5 3',     width: 1.9, label: 'Halogen bond', directional: true, curved: true },
                hydrophobic:        { color: '#16a34a', dash: '2 4',     width: 1.8, label: 'Hydrophobic' },
                salt_bridge:        { color: '#e11d48', dash: '0',       width: 2.3, label: 'Salt bridge', gradient: true },
                pi_stacking:        { color: '#15803d', dash: '0',       width: 2.0, label: 'π–π stacking', ring: true, piSymbol: true },
                cation_pi:          { color: '#dc2626', dash: '0',       width: 2.0, label: 'π–cation', ring: true, cationSymbol: true },
                metal_coordination: { color: '#64748b', dash: '0',       width: 2.2, label: 'Metal coord.', metalDot: true },
                water_bridge:       { color: '#0284c7', dash: '4 3',     width: 1.8, label: 'Water bridge', viaWater: true },
                contact:            { color: '#64748b', dash: '2 4',     width: 1.3, label: 'Contact' }
            },
            residues: {
                charged_positive: { fill: '#dbeafe', stroke: '#2563eb', band: '#3b82f6', label: 'Charged (+)' },
                charged_negative: { fill: '#fee2e2', stroke: '#dc2626', band: '#ef4444', label: 'Charged (−)' },
                polar:            { fill: '#cffafe', stroke: '#0891b2', band: '#06b6d4', label: 'Polar' },
                hydrophobic:      { fill: '#dcfce7', stroke: '#16a34a', band: '#22c55e', label: 'Hydrophobic' },
                glycine:          { fill: '#f1f5f9', stroke: '#64748b', band: '#94a3b8', label: 'Glycine' },
                metal:            { fill: '#ede9fe', stroke: '#7c3aed', band: '#8b5cf6', label: 'Metal' },
                water:            { fill: '#e0f2fe', stroke: '#0284c7', band: '#38bdf8', label: 'Water' },
                other:            { fill: '#f1f5f9', stroke: '#64748b', band: '#94a3b8', label: 'Other' }
            }
        },
        dark: {
            bg: '#0f1722',
            bond: '#cbd5e1',
            carbon: '#e5e7eb',
            atomBg: '#0f1722',
            chargeColor: '#fbbf24',
            distBg: '#0f1722',
            distBorder: 'rgba(148, 163, 184, 0.28)',
            solventColor: '#38bdf8',
            solventOpacity: '0.32',
            pocketGap: '#475569',
            waterFill: '#1e3a5f',
            waterStroke: '#60a5fa',
            waterText: '#bfdbfe',
            resText: '#f8fafc',
            resNumText: '#cbd5e1',
            elements: {
                N: '#60a5fa', O: '#f87171', S: '#fbbf24', P: '#fb923c',
                F: '#4ade80', CL: '#4ade80', BR: '#c084fc', I: '#a78bfa',
                SE: '#fbbf24', B: '#fda4af'
            },
            interactions: {
                hydrogen_bond:      { color: '#c084fc', dash: '0',       width: 2.1, label: 'H-bond', directional: true, curved: true },
                halogen_bond:       { color: '#22d3ee', dash: '5 3',     width: 1.9, label: 'Halogen bond', directional: true, curved: true },
                hydrophobic:        { color: '#4ade80', dash: '2 4',     width: 1.8, label: 'Hydrophobic' },
                salt_bridge:        { color: '#f472b6', dash: '0',       width: 2.3, label: 'Salt bridge', gradient: true },
                pi_stacking:        { color: '#34d399', dash: '0',       width: 2.0, label: 'π–π stacking', ring: true, piSymbol: true },
                cation_pi:          { color: '#f87171', dash: '0',       width: 2.0, label: 'π–cation', ring: true, cationSymbol: true },
                metal_coordination: { color: '#a78bfa', dash: '0',       width: 2.2, label: 'Metal coord.', metalDot: true },
                water_bridge:       { color: '#60a5fa', dash: '4 3',     width: 1.8, label: 'Water bridge', viaWater: true },
                contact:            { color: '#94a3b8', dash: '2 4',     width: 1.3, label: 'Contact' }
            },
            residues: {
                charged_positive: { fill: '#1e3a8a', stroke: '#60a5fa', band: '#3b82f6', label: 'Charged (+)' },
                charged_negative: { fill: '#7f1d1d', stroke: '#f87171', band: '#ef4444', label: 'Charged (−)' },
                polar:            { fill: '#155e63', stroke: '#22d3ee', band: '#06b6d4', label: 'Polar' },
                hydrophobic:      { fill: '#14532d', stroke: '#4ade80', band: '#22c55e', label: 'Hydrophobic' },
                glycine:          { fill: '#334155', stroke: '#94a3b8', band: '#64748b', label: 'Glycine' },
                metal:            { fill: '#4c1d95', stroke: '#c084fc', band: '#a855f7', label: 'Metal' },
                water:            { fill: '#1e3a5f', stroke: '#60a5fa', band: '#38bdf8', label: 'Water' },
                other:            { fill: '#334155', stroke: '#94a3b8', band: '#64748b', label: 'Other' }
            }
        }
    };

    var INTERACTION_STYLES = THEMES.dark.interactions;
    var RESIDUE_CATEGORY_STYLES = THEMES.dark.residues;

    var LIGAND_TARGET_RADIUS = 108;
    var RESIDUE_RADIUS = 25;
    var RESIDUE_RING_GAP = 80;
    var RELAX_ITERATIONS = 220;

    function svgEl(tag, attrs) {
        var node = document.createElementNS(SVG_NS, tag);
        if (attrs) {
            Object.keys(attrs).forEach(function (key) {
                if (attrs[key] === null || attrs[key] === undefined) return;
                node.setAttribute(key, String(attrs[key]));
            });
        }
        return node;
    }

    function textNode(tag, attrs, content) {
        var node = svgEl(tag, attrs);
        node.textContent = content === null || content === undefined ? '' : String(content);
        return node;
    }

    // Build a Schrödinger Maestro teardrop/petal SVG path centred at (0,0) with tip pointing +X
    function teardropPath(r) {
        var tip = r * 1.38;
        var w = r * 0.96;
        return [
            'M', tip.toFixed(2), '0',
            'C', (r * 0.72).toFixed(2), (-w * 0.92).toFixed(2),
                 (-r * 0.45).toFixed(2), (-w * 1.15).toFixed(2),
                 (-r * 0.95).toFixed(2), (-w * 0.55).toFixed(2),
            'C', (-r * 1.24).toFixed(2), (-w * 0.22).toFixed(2),
                 (-r * 1.24).toFixed(2), (w * 0.22).toFixed(2),
                 (-r * 0.95).toFixed(2), (w * 0.55).toFixed(2),
            'C', (-r * 0.45).toFixed(2), (w * 1.15).toFixed(2),
                 (r * 0.72).toFixed(2), (w * 0.92).toFixed(2),
                 tip.toFixed(2), '0', 'Z'
        ].join(' ');
    }

    function LigandDiagram(container, options) {
        this.container = typeof container === 'string'
            ? document.getElementById(container) : container;
        this.options = options || {};
        this.data = null;
        this.view = { scale: 1, x: 0, y: 0 };
        this.typeFilter = null;
        this.selectedResidue = null;
        this._layout = null;
        this._svg = null;
        this._tooltip = null;

        var savedTheme = null;
        try { savedTheme = window.localStorage.getItem('phonosLidTheme'); } catch (e) {}
        this.theme = this.options.theme || savedTheme || 'maestro';
        this.showPocketContour = this.options.showPocketContour !== false;
        this.showSolventExposure = this.options.showSolventExposure !== false;
        this.showDistances = this.options.showDistances !== false;
    }

    LigandDiagram.prototype._themeObj = function () {
        return THEMES[this.theme] || THEMES.maestro;
    };

    LigandDiagram.prototype._elementColor = function (element) {
        var t = this._themeObj();
        return t.elements[String(element || '').toUpperCase()] || t.carbon;
    };

    LigandDiagram.prototype._residueStyle = function (category) {
        var t = this._themeObj();
        return t.residues[category] || t.residues.other;
    };

    LigandDiagram.prototype._interactionStyle = function (type) {
        var t = this._themeObj();
        return t.interactions[type] || t.interactions.contact;
    };

    LigandDiagram.prototype.setTheme = function (themeName) {
        this.theme = (themeName === 'dark') ? 'dark' : 'maestro';
        try { window.localStorage.setItem('phonosLidTheme', this.theme); } catch (e) {}
        this.render();
        return this;
    };

    LigandDiagram.prototype.setShowPocketContour = function (on) {
        this.showPocketContour = !!on;
        this.render();
        return this;
    };

    LigandDiagram.prototype.setShowSolventExposure = function (on) {
        this.showSolventExposure = !!on;
        this.render();
        return this;
    };

    LigandDiagram.prototype.setShowDistances = function (on) {
        this.showDistances = !!on;
        this.render();
        return this;
    };

    /** Replace the rendered payload. Pass null to clear. */
    LigandDiagram.prototype.setData = function (payload) {
        this.data = payload && payload.success ? payload : null;
        this.view = { scale: 1, x: 0, y: 0 };
        this.selectedResidue = null;
        this._externalHighlightKey = null;
        this._loadOverrides();
        this.render();
        return this;
    };

    /** Restrict rendering to a set of interaction types (object of type->bool). */
    LigandDiagram.prototype.setTypeFilter = function (filter) {
        this.typeFilter = filter || null;
        this.render();
        return this;
    };

    LigandDiagram.prototype.findResidueKey = function (chain, resnum) {
        if (!this.data) return null;
        var match = (this.data.residues || []).filter(function (res) {
            return String(res.chain || '') === String(chain || '')
                && Number(res.resnum) === Number(resnum);
        })[0];
        return match ? match.key : null;
    };

    LigandDiagram.prototype.highlightResidueByPosition = function (chain, resnum) {
        var key = this.findResidueKey(chain, resnum);
        this._setExternalHighlight(key);
        return !!key;
    };

    LigandDiagram.prototype.clearExternalHighlight = function () {
        this._setExternalHighlight(null);
        return this;
    };

    LigandDiagram.prototype._setExternalHighlight = function (key) {
        if (!this._svg) return;
        if (this._externalHighlightKey === key) return;
        this._externalHighlightKey = key;

        var groups = this._svg.querySelectorAll('.lid-residue');
        Array.prototype.forEach.call(groups, function (group) {
            group.classList.toggle('is-external-highlight',
                !!key && group.getAttribute('data-residue-key') === key);
        });
        var lines = this._svg.querySelectorAll('.lid-interaction');
        Array.prototype.forEach.call(lines, function (line) {
            line.classList.toggle('is-highlighted',
                !!key && line.getAttribute('data-residue-key') === key);
        });
    };

    LigandDiagram.prototype.selectResidueByPosition = function (chain, resnum) {
        var key = this.findResidueKey(chain, resnum);
        if (!key) return false;
        this.selectedResidue = key;
        this.render();
        return true;
    };

    LigandDiagram.prototype._typeEnabled = function (type) {
        if (!this.typeFilter) return true;
        return this.typeFilter[type] !== false;
    };

    LigandDiagram.prototype._showMessage = function (message) {
        if (!this.container) return;
        this.container.textContent = '';
        this.container.classList.remove('lid-theme-maestro', 'lid-theme-dark');
        var note = document.createElement('div');
        note.className = 'lid-empty';
        note.textContent = message;
        this.container.appendChild(note);
    };

    LigandDiagram.prototype._computeLayout = function () {
        var data = this.data;
        var ligand = data.ligand || {};
        var atoms = ligand.atoms || [];
        var heavy = atoms.filter(function (a) { return !a.is_hydrogen; });
        if (!heavy.length) return null;

        var minX = Infinity, maxX = -Infinity, minY = Infinity, maxY = -Infinity;
        heavy.forEach(function (a) {
            minX = Math.min(minX, a.x); maxX = Math.max(maxX, a.x);
            minY = Math.min(minY, a.y); maxY = Math.max(maxY, a.y);
        });
        var spanX = Math.max(maxX - minX, 0.001);
        var spanY = Math.max(maxY - minY, 0.001);
        var scale = (LIGAND_TARGET_RADIUS * 2) / Math.max(spanX, spanY);
        var midX = (minX + maxX) / 2;
        var midY = (minY + maxY) / 2;

        var positions = {};
        atoms.forEach(function (a) {
            positions[a.idx] = {
                x: (a.x - midX) * scale,
                y: -(a.y - midY) * scale
            };
        });

        var ligandRadius = 0;
        heavy.forEach(function (a) {
            var p = positions[a.idx];
            ligandRadius = Math.max(ligandRadius, Math.hypot(p.x, p.y));
        });
        ligandRadius = Math.max(ligandRadius, 42);

        var self = this;
        var residues = (data.residues || []).filter(function (res) {
            return (res.types || []).some(function (type) { return self._typeEnabled(type); });
        });

        var slotArc = RESIDUE_RADIUS * 2 + 16;
        var requiredRadius = residues.length
            ? (residues.length * slotArc) / (2 * Math.PI) : 0;
        var ringRadius = Math.max(ligandRadius + RESIDUE_RING_GAP, requiredRadius);

        var nodes = residues.map(function (res, index) {
            var anchors = (res.ligand_atoms || [])
                .map(function (idx) { return positions[idx]; })
                .filter(Boolean);
            var ax = 0, ay = 0;
            if (anchors.length) {
                anchors.forEach(function (p) { ax += p.x; ay += p.y; });
                ax /= anchors.length;
                ay /= anchors.length;
            }
            var dist = Math.hypot(ax, ay);
            var angle = dist < 1e-3
                ? (index / Math.max(residues.length, 1)) * Math.PI * 2
                : Math.atan2(ay, ax);
            return {
                residue: res,
                anchor: { x: ax, y: ay },
                angle: angle,
                x: Math.cos(angle) * ringRadius,
                y: Math.sin(angle) * ringRadius
            };
        });

        this._spreadAngles(nodes, ringRadius);
        nodes.forEach(function (node) {
            node.x = Math.cos(node.angle) * ringRadius;
            node.y = Math.sin(node.angle) * ringRadius;
        });
        this._relaxNodes(nodes, ligandRadius);

        var overrides = this._positionOverrides || {};
        nodes.forEach(function (node) {
            var saved = overrides[node.residue.key];
            if (saved) {
                node.x = saved.x;
                node.y = saved.y;
                node.pinned = true;
            }
        });

        var bounds = { minX: -ligandRadius, maxX: ligandRadius, minY: -ligandRadius, maxY: ligandRadius };
        nodes.forEach(function (n) {
            bounds.minX = Math.min(bounds.minX, n.x - RESIDUE_RADIUS * 1.45);
            bounds.maxX = Math.max(bounds.maxX, n.x + RESIDUE_RADIUS * 1.45);
            bounds.minY = Math.min(bounds.minY, n.y - RESIDUE_RADIUS * 1.45);
            bounds.maxY = Math.max(bounds.maxY, n.y + RESIDUE_RADIUS * 1.45);
        });

        return {
            positions: positions,
            atoms: atoms,
            heavy: heavy,
            nodes: nodes,
            ligandRadius: ligandRadius,
            bounds: bounds
        };
    };

    LigandDiagram.prototype._spreadAngles = function (nodes, ringRadius) {
        if (nodes.length < 2) return;
        var minGap = Math.min((RESIDUE_RADIUS * 2 + 12) / ringRadius,
                              (2 * Math.PI) / nodes.length);
        var TWO_PI = Math.PI * 2;
        var norm = function (a) {
            var v = a % TWO_PI;
            return v < 0 ? v + TWO_PI : v;
        };
        nodes.forEach(function (node) { node.angle = norm(node.angle); });
        nodes.sort(function (a, b) { return a.angle - b.angle; });

        for (var pass = 0; pass < 60; pass++) {
            var moved = false;
            for (var i = 0; i < nodes.length; i++) {
                var current = nodes[i];
                var next = nodes[(i + 1) % nodes.length];
                var gap = next.angle - current.angle;
                if (i === nodes.length - 1) gap += TWO_PI;
                if (gap >= minGap) continue;
                var push = (minGap - gap) / 2;
                current.angle = norm(current.angle - push);
                next.angle = norm(next.angle + push);
                moved = true;
            }
            if (!moved) break;
            nodes.sort(function (a, b) { return a.angle - b.angle; });
        }
    };

    LigandDiagram.prototype._relaxNodes = function (nodes, ligandRadius) {
        if (nodes.length < 2) {
            if (nodes.length === 1) {
                var only = nodes[0];
                var minR = ligandRadius + RESIDUE_RADIUS + 28;
                var r = Math.hypot(only.x, only.y);
                if (r < minR) {
                    var s = minR / (r || 1);
                    only.x *= s; only.y *= s;
                }
            }
            return;
        }

        var minSeparation = RESIDUE_RADIUS * 2 + 12;
        var minRadius = ligandRadius + RESIDUE_RADIUS + 26;

        for (var iter = 0; iter < RELAX_ITERATIONS; iter++) {
            var cooling = 1 - (iter / RELAX_ITERATIONS);
            for (var i = 0; i < nodes.length; i++) {
                for (var j = i + 1; j < nodes.length; j++) {
                    var a = nodes[i], b = nodes[j];
                    var dx = b.x - a.x, dy = b.y - a.y;
                    var d = Math.hypot(dx, dy);
                    if (d >= minSeparation) continue;
                    if (d < 1e-6) {
                        dx = Math.cos(i); dy = Math.sin(i); d = 1;
                    }
                    var push = ((minSeparation - d) / 2) * 0.55;
                    var ux = dx / d, uy = dy / d;
                    a.x -= ux * push; a.y -= uy * push;
                    b.x += ux * push; b.y += uy * push;
                }
            }
            for (var k = 0; k < nodes.length; k++) {
                var n = nodes[k];
                var r = Math.hypot(n.x, n.y);
                if (r < minRadius) {
                    var scale = minRadius / (r || 1);
                    n.x *= scale; n.y *= scale;
                }
                var targetAngle = n.angle;
                var currentAngle = Math.atan2(n.y, n.x);
                var delta = Math.atan2(Math.sin(targetAngle - currentAngle),
                                       Math.cos(targetAngle - currentAngle));
                var corrected = currentAngle + delta * 0.06 * cooling;
                var radius = Math.hypot(n.x, n.y);
                n.x = Math.cos(corrected) * radius;
                n.y = Math.sin(corrected) * radius;
            }
        }
    };

    LigandDiagram.prototype.render = function () {
        if (!this.container) return this;
        if (!this.data) {
            this._showMessage(this.options.emptyMessage
                || 'Load a protein–ligand complex to map interactions.');
            return this;
        }

        var layout = this._layout = this._computeLayout();
        if (!layout) {
            this._showMessage('The ligand has no drawable heavy atoms.');
            return this;
        }

        var theme = this._themeObj();
        this.container.classList.toggle('lid-theme-maestro', this.theme === 'maestro');
        this.container.classList.toggle('lid-theme-dark', this.theme === 'dark');

        var pad = 32;
        var width = (layout.bounds.maxX - layout.bounds.minX) + pad * 2;
        var height = (layout.bounds.maxY - layout.bounds.minY) + pad * 2;
        var originX = layout.bounds.minX - pad;
        var originY = layout.bounds.minY - pad;

        this.container.textContent = '';

        var svg = svgEl('svg', {
            class: 'lid-svg lid-svg-' + this.theme,
            viewBox: originX + ' ' + originY + ' ' + width + ' ' + height,
            preserveAspectRatio: 'xMidYMid meet',
            role: 'img',
            'aria-label': 'Schrödinger-style protein–ligand interaction diagram',
            style: 'background:' + theme.bg + ';'
        });
        this._svg = svg;
        this._viewBoxBase = { x: originX, y: originY, w: width, h: height };

        svg.appendChild(this._buildDefs(layout));

        var scene = svgEl('g', { class: 'lid-scene' });
        this._scene = scene;
        svg.appendChild(scene);

        var labelLayer = svgEl('g', { class: 'lid-label-layer' });
        // Draw order: pocket contour -> solvent halos -> interactions -> ligand -> residue petals -> distance pills
        if (this.showPocketContour) {
            scene.appendChild(this._buildPocketContourLayer(layout));
        }
        scene.appendChild(this._buildSolventLayer(layout));
        scene.appendChild(this._buildInteractionLayer(layout, labelLayer));
        scene.appendChild(this._buildLigandLayer(layout));
        scene.appendChild(this._buildResidueLayer(layout));
        scene.appendChild(labelLayer);

        this.container.appendChild(svg);

        // Floating rich tooltip inside container
        var tip = document.createElement('div');
        tip.className = 'lid-hover-tooltip';
        tip.hidden = true;
        this.container.appendChild(tip);
        this._tooltip = tip;

        this._attachInteractionHandlers();
        this._applyView();
        return this;
    };

    LigandDiagram.prototype._buildDefs = function () {
        var defs = svgEl('defs');
        var theme = this._themeObj();

        Object.keys(theme.interactions).forEach(function (type) {
            var style = theme.interactions[type];
            if (!style.directional) return;
            var marker = svgEl('marker', {
                id: 'lid-arrow-' + type,
                viewBox: '0 0 10 10',
                refX: 8.5, refY: 5,
                markerWidth: 6, markerHeight: 6,
                orient: 'auto-start-reverse'
            });
            marker.appendChild(svgEl('path', { d: 'M 0 1.2 L 9 5 L 0 8.8 L 2.2 5 z', fill: style.color }));
            defs.appendChild(marker);
        });

        // Classic Schrödinger salt-bridge red-to-blue gradient
        var sbGrad = svgEl('linearGradient', { id: 'lid-salt-bridge-grad', x1: '0%', y1: '0%', x2: '100%', y2: '0%' });
        sbGrad.appendChild(svgEl('stop', { offset: '0%', 'stop-color': '#ef4444' }));
        sbGrad.appendChild(svgEl('stop', { offset: '100%', 'stop-color': '#2563eb' }));
        defs.appendChild(sbGrad);

        // Soft drop shadow for residue petals
        var shadow = svgEl('filter', { id: 'lid-petal-shadow', x: '-20%', y: '-20%', width: '140%', height: '140%' });
        shadow.appendChild(svgEl('feDropShadow', {
            dx: '0', dy: '1.2', stdDeviation: '1.6',
            'flood-color': this.theme === 'maestro' ? '#0f172a' : '#000000',
            'flood-opacity': this.theme === 'maestro' ? '0.12' : '0.35'
        }));
        defs.appendChild(shadow);

        // Solvent-exposure radial halo
        var gradient = svgEl('radialGradient', { id: 'lid-solvent-halo' });
        gradient.appendChild(svgEl('stop', { offset: '0%', 'stop-color': theme.solventColor, 'stop-opacity': theme.solventOpacity }));
        gradient.appendChild(svgEl('stop', { offset: '65%', 'stop-color': theme.solventColor, 'stop-opacity': '0.14' }));
        gradient.appendChild(svgEl('stop', { offset: '100%', 'stop-color': theme.solventColor, 'stop-opacity': '0' }));
        defs.appendChild(gradient);

        return defs;
    };

    /**
     * Iconic Schrödinger Maestro binding-pocket contour band:
     * Connects adjacent protein residues along the inner pocket perimeter with
     * smooth quadratic segments colored by each residue's chemical category,
     * leaving dashed solvent portals where angular gaps exceed ~55°.
     */
    LigandDiagram.prototype._buildPocketContourLayer = function (layout) {
        var group = svgEl('g', { class: 'lid-pocket-layer' });
        var self = this;
        var theme = this._themeObj();

        // Exclude waters/metals from the protein backbone pocket wall
        var wallNodes = layout.nodes.filter(function (n) {
            var cat = n.residue.category;
            return cat !== 'water' && cat !== 'metal';
        });
        if (wallNodes.length < 3) return group;

        // Sort around the ligand center by actual rendered angle
        var ordered = wallNodes.slice().sort(function (a, b) {
            return Math.atan2(a.y, a.x) - Math.atan2(b.y, b.x);
        });

        // Compute inner contour anchor point (inward from each residue petal)
        var pts = ordered.map(function (n) {
            var r = Math.hypot(n.x, n.y) || 1;
            var ux = n.x / r, uy = n.y / r;
            var inset = Math.max(layout.ligandRadius + 16, r - RESIDUE_RADIUS - 7);
            return {
                x: ux * inset,
                y: uy * inset,
                angle: Math.atan2(n.y, n.x),
                band: self._residueStyle(n.residue.category).band
            };
        });

        var TWO_PI = Math.PI * 2;
        var nCount = pts.length;
        for (var i = 0; i < nCount; i++) {
            var curr = pts[i];
            var next = pts[(i + 1) % nCount];
            var dAng = next.angle - curr.angle;
            if (dAng < 0) dAng += TWO_PI;

            // Midpoint pulled gently outward for a smooth pocket curve
            var midAng = curr.angle + dAng / 2;
            var rCurr = Math.hypot(curr.x, curr.y);
            var rNext = Math.hypot(next.x, next.y);
            var rMid = ((rCurr + rNext) / 2) * (dAng > 1.0 ? 1.04 : 1.02);
            var cx = Math.cos(midAng) * rMid;
            var cy = Math.sin(midAng) * rMid;

            var dPath = 'M ' + curr.x.toFixed(2) + ' ' + curr.y.toFixed(2)
                + ' Q ' + cx.toFixed(2) + ' ' + cy.toFixed(2)
                + ' ' + next.x.toFixed(2) + ' ' + next.y.toFixed(2);

            var isSolventOpening = dAng > 1.05; // >60° gap = open solvent portal
            if (isSolventOpening) {
                group.appendChild(svgEl('path', {
                    d: dPath,
                    fill: 'none',
                    stroke: theme.pocketGap,
                    'stroke-width': '1.6',
                    'stroke-dasharray': '4 5',
                    'stroke-linecap': 'round',
                    opacity: '0.55',
                    class: 'lid-pocket-portal'
                }));
            } else {
                // Split segment into two halves so each residue contributes its own color
                var mx = 0.25 * curr.x + 0.5 * cx + 0.25 * next.x;
                var my = 0.25 * curr.y + 0.5 * cy + 0.25 * next.y;
                var c1x = 0.5 * (curr.x + cx), c1y = 0.5 * (curr.y + cy);
                var c2x = 0.5 * (cx + next.x), c2y = 0.5 * (cy + next.y);

                group.appendChild(svgEl('path', {
                    d: 'M ' + curr.x.toFixed(2) + ' ' + curr.y.toFixed(2)
                        + ' Q ' + c1x.toFixed(2) + ' ' + c1y.toFixed(2)
                        + ' ' + mx.toFixed(2) + ' ' + my.toFixed(2),
                    fill: 'none',
                    stroke: curr.band,
                    'stroke-width': '4.2',
                    'stroke-linecap': 'round',
                    opacity: this.theme === 'maestro' ? '0.68' : '0.52',
                    class: 'lid-pocket-band'
                }));
                group.appendChild(svgEl('path', {
                    d: 'M ' + mx.toFixed(2) + ' ' + my.toFixed(2)
                        + ' Q ' + c2x.toFixed(2) + ' ' + c2y.toFixed(2)
                        + ' ' + next.x.toFixed(2) + ' ' + next.y.toFixed(2),
                    fill: 'none',
                    stroke: next.band,
                    'stroke-width': '4.2',
                    'stroke-linecap': 'round',
                    opacity: this.theme === 'maestro' ? '0.68' : '0.52',
                    class: 'lid-pocket-band'
                }));
            }
        }
        return group;
    };

    /** Soft grey-blue clouds over solvent-exposed ligand atoms (Maestro style). */
    LigandDiagram.prototype._buildSolventLayer = function (layout) {
        var group = svgEl('g', { class: 'lid-solvent-layer' });
        var exposure = (this.data.ligand || {}).solvent_exposure || [];
        if (!exposure.length || !this.showSolventExposure) return group;

        layout.heavy.forEach(function (atom) {
            var info = exposure[atom.idx];
            if (!info) return;
            var exposed = 1 - (info.buried_fraction || 0);
            if (exposed < 0.22) return;
            var p = layout.positions[atom.idx];
            group.appendChild(svgEl('circle', {
                cx: p.x.toFixed(2), cy: p.y.toFixed(2),
                r: (11 + exposed * 16).toFixed(2),
                fill: 'url(#lid-solvent-halo)',
                class: 'lid-solvent-halo'
            }));
        });
        return group;
    };

    /** The ligand's 2D chemical structure. */
    LigandDiagram.prototype._buildLigandLayer = function (layout) {
        var group = svgEl('g', { class: 'lid-ligand-layer' });
        var positions = layout.positions;
        var atoms = layout.atoms;
        var bonds = (this.data.ligand || {}).bonds || [];
        var theme = this._themeObj();
        var self = this;

        var byIdx = {};
        atoms.forEach(function (a) { byIdx[a.idx] = a; });

        var bondGroup = svgEl('g', { class: 'lid-bonds' });
        bonds.forEach(function (bond) {
            var a = byIdx[bond.begin], b = byIdx[bond.end];
            if (!a || !b || a.is_hydrogen || b.is_hydrogen) return;
            var p1 = positions[bond.begin], p2 = positions[bond.end];
            if (!p1 || !p2) return;

            var dx = p2.x - p1.x, dy = p2.y - p1.y;
            var len = Math.hypot(dx, dy) || 1;
            var trimA = a.element === 'C' ? 0 : 9.5;
            var trimB = b.element === 'C' ? 0 : 9.5;
            var ux = dx / len, uy = dy / len;
            var x1 = p1.x + ux * trimA, y1 = p1.y + uy * trimA;
            var x2 = p2.x - ux * trimB, y2 = p2.y - uy * trimB;

            var order = bond.aromatic ? 2 : (bond.order || 1);
            if (order >= 2) {
                var offset = 2.7;
                var px = -uy * offset, py = ux * offset;
                bondGroup.appendChild(svgEl('line', {
                    x1: (x1 + px).toFixed(2), y1: (y1 + py).toFixed(2),
                    x2: (x2 + px).toFixed(2), y2: (y2 + py).toFixed(2),
                    stroke: theme.bond,
                    class: 'lid-bond'
                }));
                bondGroup.appendChild(svgEl('line', {
                    x1: (x1 - px).toFixed(2), y1: (y1 - py).toFixed(2),
                    x2: (x2 - px).toFixed(2), y2: (y2 - py).toFixed(2),
                    stroke: theme.bond,
                    class: 'lid-bond' + (bond.aromatic ? ' lid-bond-aromatic' : '')
                }));
                if (order >= 3) {
                    bondGroup.appendChild(svgEl('line', {
                        x1: x1.toFixed(2), y1: y1.toFixed(2),
                        x2: x2.toFixed(2), y2: y2.toFixed(2),
                        stroke: theme.bond,
                        class: 'lid-bond'
                    }));
                }
            } else {
                bondGroup.appendChild(svgEl('line', {
                    x1: x1.toFixed(2), y1: y1.toFixed(2),
                    x2: x2.toFixed(2), y2: y2.toFixed(2),
                    stroke: theme.bond,
                    class: 'lid-bond'
                }));
            }
        });
        group.appendChild(bondGroup);

        var labelGroup = svgEl('g', { class: 'lid-atoms' });
        layout.heavy.forEach(function (atom) {
            var p = positions[atom.idx];
            var isCarbon = String(atom.element).toUpperCase() === 'C';
            if (isCarbon && !atom.charge) return;

            var label = atom.element;
            if (atom.h_count === 1) label += 'H';
            else if (atom.h_count > 1) label += 'H' + atom.h_count;

            labelGroup.appendChild(svgEl('circle', {
                cx: p.x.toFixed(2), cy: p.y.toFixed(2), r: 9.8,
                fill: theme.atomBg,
                class: 'lid-atom-bg'
            }));
            labelGroup.appendChild(textNode('text', {
                x: p.x.toFixed(2), y: (p.y + 4).toFixed(2),
                class: 'lid-atom-label',
                fill: self._elementColor(atom.element),
                'data-atom': atom.idx
            }, label));

            if (atom.charge) {
                labelGroup.appendChild(textNode('text', {
                    x: (p.x + 9.5).toFixed(2), y: (p.y - 6).toFixed(2),
                    fill: theme.chargeColor,
                    class: 'lid-atom-charge'
                }, atom.charge > 0 ? (atom.charge > 1 ? atom.charge + '+' : '+')
                                   : (atom.charge < -1 ? Math.abs(atom.charge) + '−' : '−')));
            }
        });
        group.appendChild(labelGroup);
        return group;
    };

    /** Maestro teardrop petals (or circles for water/metal) per binding-site residue. */
    LigandDiagram.prototype._buildResidueLayer = function (layout) {
        var group = svgEl('g', { class: 'lid-residue-layer' });
        var self = this;
        var theme = this._themeObj();
        var petalD = teardropPath(RESIDUE_RADIUS);

        layout.nodes.forEach(function (node) {
            var res = node.residue;
            var style = self._residueStyle(res.category);
            var isSelected = self.selectedResidue === res.key;
            var isWater = res.category === 'water';
            var isMetal = res.category === 'metal';

            // Point the teardrop tip straight toward the contacted ligand anchor
            var aimX = node.anchor ? node.anchor.x : 0;
            var aimY = node.anchor ? node.anchor.y : 0;
            var deg = (Math.atan2(aimY - node.y, aimX - node.x) * 180) / Math.PI;

            var g = svgEl('g', {
                class: 'lid-residue' + (isSelected ? ' is-selected' : '')
                    + (node.pinned ? ' is-pinned' : ''),
                'data-residue-key': res.key,
                'data-chain': res.chain,
                'data-resi': res.resnum,
                'data-resname': res.resname,
                'data-category': style.label,
                'data-types': (res.types || []).map(function (t) { return self._interactionStyle(t).label; }).join(', '),
                'data-dist': res.min_distance != null ? Number(res.min_distance).toFixed(2) : '',
                tabindex: '0',
                role: 'button',
                'aria-label': res.resname + ' ' + res.chain + res.resnum
                    + ', ' + (res.types || []).join(', ')
            });

            if (isWater || isMetal) {
                g.appendChild(svgEl('circle', {
                    cx: node.x.toFixed(2), cy: node.y.toFixed(2),
                    r: (isWater ? 19 : 22),
                    fill: style.fill, stroke: style.stroke,
                    'stroke-width': isSelected ? 3 : 1.9,
                    filter: 'url(#lid-petal-shadow)',
                    class: 'lid-residue-disc'
                }));
            } else {
                var shape = svgEl('path', {
                    d: petalD,
                    transform: 'translate(' + node.x.toFixed(2) + ',' + node.y.toFixed(2) + ') rotate(' + deg.toFixed(1) + ')',
                    fill: style.fill,
                    stroke: style.stroke,
                    'stroke-width': isSelected ? 3 : 1.9,
                    filter: 'url(#lid-petal-shadow)',
                    class: 'lid-residue-disc lid-residue-petal'
                });
                g.appendChild(shape);
            }

            g.appendChild(textNode('text', {
                x: node.x.toFixed(2), y: (node.y - 2).toFixed(2),
                fill: theme.resText,
                class: 'lid-residue-name'
            }, res.resname));
            g.appendChild(textNode('text', {
                x: node.x.toFixed(2), y: (node.y + 10).toFixed(2),
                fill: theme.resNumText,
                class: 'lid-residue-num'
            }, String(res.chain || '') + res.resnum));

            group.appendChild(g);
        });
        return group;
    };

    LigandDiagram.prototype._aggregateInteractions = function (positions) {
        var self = this;
        var merged = {};
        var order = [];

        (this.data.interactions || []).forEach(function (item) {
            if (!self._typeEnabled(item.type)) return;
            var protein = item.protein || {};
            var residueKey = (protein.chain || '') + ':'
                + (protein.resnum != null ? protein.resnum : '') + ':'
                + (protein.resname || '').toUpperCase();
            var key = residueKey + '|' + item.type;

            var atomIds = (item.ligand_atom_indices && item.ligand_atom_indices.length)
                ? item.ligand_atom_indices
                : (item.ligand_atom_index != null ? [item.ligand_atom_index] : []);

            var entry = merged[key];
            if (!entry) {
                entry = merged[key] = {
                    residueKey: residueKey, type: item.type, protein: protein,
                    distance: item.distance, angle: item.angle, geometry: item.geometry,
                    water: item.water, ligandWaterDistance: item.ligand_water_distance,
                    count: 0, atomIds: []
                };
                order.push(key);
            }
            entry.count++;
            if (item.distance != null && (entry.distance == null || item.distance < entry.distance)) {
                entry.distance = item.distance;
                entry.angle = item.angle;
                entry.geometry = item.geometry;
                entry.ligandWaterDistance = item.ligand_water_distance;
            }
            atomIds.forEach(function (idx) {
                if (positions[idx] && entry.atomIds.indexOf(idx) === -1) entry.atomIds.push(idx);
            });
        });

        return order.map(function (key) { return merged[key]; });
    };

    LigandDiagram.prototype._buildInteractionLayer = function (layout, labelGroup) {
        var group = svgEl('g', { class: 'lid-interaction-layer' });
        var self = this;
        var theme = this._themeObj();
        var positions = layout.positions;

        var nodeByKey = {};
        layout.nodes.forEach(function (n) { nodeByKey[n.residue.key] = n; });

        var aggregated = this._aggregateInteractions(positions);

        var perResidue = {};
        aggregated.forEach(function (item) {
            perResidue[item.residueKey] = (perResidue[item.residueKey] || 0) + 1;
        });
        var drawnPerResidue = {};

        aggregated.forEach(function (item) {
            var key = item.residueKey;
            var protein = item.protein || {};
            var node = nodeByKey[key];
            if (!node) return;

            var style = self._interactionStyle(item.type);
            var total = perResidue[key];
            var ordinal = (drawnPerResidue[key] = (drawnPerResidue[key] || 0) + 1) - 1;
            var fanOffset = total > 1 ? (ordinal - (total - 1) / 2) * 12 : 0;

            var target = null;
            if (item.atomIds.length) {
                var sx = 0, sy = 0, n = 0;
                item.atomIds.forEach(function (idx) {
                    var p = positions[idx];
                    if (p) { sx += p.x; sy += p.y; n++; }
                });
                if (n) target = { x: sx / n, y: sy / n };
            }
            if (!target) target = { x: 0, y: 0 };

            var dx = target.x - node.x, dy = target.y - node.y;
            var len = Math.hypot(dx, dy) || 1;
            var ux = dx / len, uy = dy / len;
            var px = -uy * fanOffset, py = ux * fanOffset;
            var startOffset = (node.residue.category === 'water' || node.residue.category === 'metal') ? 20 : RESIDUE_RADIUS * 1.28;
            var startX = node.x + ux * startOffset + px;
            var startY = node.y + uy * startOffset + py;
            var endX = target.x - ux * 11 + px;
            var endY = target.y - uy * 11 + py;

            var waterPoint = null;
            if (style.viaWater && item.water) {
                waterPoint = {
                    x: (startX + endX) / 2 - uy * 18,
                    y: (startY + endY) / 2 + ux * 18
                };
            }

            var midCtrl = null;
            var elem;
            if (waterPoint) {
                elem = svgEl('polyline', {
                    points: startX.toFixed(2) + ',' + startY.toFixed(2) + ' '
                        + waterPoint.x.toFixed(2) + ',' + waterPoint.y.toFixed(2) + ' '
                        + endX.toFixed(2) + ',' + endY.toFixed(2),
                    fill: 'none'
                });
            } else if (style.curved) {
                // Maestro gently curved H-bond / halogen arrow
                var curveSign = (ordinal % 2 === 0 ? 1 : -1) * (total > 1 ? 14 : 10);
                var mx = (startX + endX) / 2 - uy * curveSign;
                var my = (startY + endY) / 2 + ux * curveSign;
                midCtrl = { x: mx, y: my };
                elem = svgEl('path', {
                    d: 'M ' + startX.toFixed(2) + ' ' + startY.toFixed(2)
                        + ' Q ' + mx.toFixed(2) + ' ' + my.toFixed(2)
                        + ' ' + endX.toFixed(2) + ' ' + endY.toFixed(2),
                    fill: 'none'
                });
            } else {
                elem = svgEl('line', {
                    x1: startX.toFixed(2), y1: startY.toFixed(2),
                    x2: endX.toFixed(2), y2: endY.toFixed(2)
                });
            }

            var strokePaint = style.gradient ? 'url(#lid-salt-bridge-grad)' : style.color;
            [['stroke', strokePaint], ['stroke-width', style.width],
             ['stroke-dasharray', style.dash], ['stroke-linecap', 'round'],
             ['class', 'lid-interaction lid-interaction-' + item.type],
             ['data-residue-key', key],
             ['data-type', item.type],
             ['data-label', style.label],
             ['data-res', (protein.resname || '') + ' ' + (protein.chain || '') + (protein.resnum != null ? protein.resnum : '')],
             ['data-dist', item.distance != null ? Number(item.distance).toFixed(2) : ''],
             ['data-angle', item.angle != null ? Math.round(item.angle) : ''],
             ['data-geometry', item.geometry || ''],
             ['data-count', item.count || 1]
            ].forEach(function (pair) { elem.setAttribute(pair[0], String(pair[1])); });

            if (style.directional) {
                elem.setAttribute('marker-end', 'url(#lid-arrow-' + item.type + ')');
            }

            group.appendChild(elem);

            // Maestro aromatic π–π centroid ring markers
            if (style.piSymbol) {
                [[startX, startY], [endX, endY]].forEach(function (pt) {
                    group.appendChild(svgEl('circle', {
                        cx: pt[0].toFixed(2), cy: pt[1].toFixed(2), r: '4.5',
                        fill: theme.bg, stroke: style.color, 'stroke-width': '1.6',
                        class: 'lid-pi-ring'
                    }));
                });
            }

            // Maestro π–cation (+) badge at midpoint
            if (style.cationSymbol) {
                var cxm = (startX + endX) / 2, cym = (startY + endY) / 2;
                group.appendChild(svgEl('circle', {
                    cx: cxm.toFixed(2), cy: cym.toFixed(2), r: '6.5',
                    fill: theme.bg, stroke: style.color, 'stroke-width': '1.5'
                }));
                group.appendChild(textNode('text', {
                    x: cxm.toFixed(2), y: (cym + 3.2).toFixed(2),
                    fill: style.color, class: 'lid-cation-plus'
                }, '+'));
            }

            // Metal coordination terminal dot
            if (style.metalDot) {
                group.appendChild(svgEl('circle', {
                    cx: endX.toFixed(2), cy: endY.toFixed(2), r: '3.6',
                    fill: style.color
                }));
            }

            // Water bridge node
            if (waterPoint) {
                group.appendChild(svgEl('circle', {
                    cx: waterPoint.x.toFixed(2), cy: waterPoint.y.toFixed(2), r: 9,
                    fill: theme.waterFill, stroke: theme.waterStroke, 'stroke-width': 1.5,
                    class: 'lid-water-node'
                }));
                group.appendChild(textNode('text', {
                    x: waterPoint.x.toFixed(2), y: (waterPoint.y + 3).toFixed(2),
                    fill: theme.waterText,
                    class: 'lid-water-label'
                }, 'H₂O'));
            }

            // Crisp pill-backed distance label
            if (self.showDistances && labelGroup) {
                var labelled = style.viaWater ? item.ligandWaterDistance : item.distance;
                if (labelled != null) {
                    var lx, ly;
                    if (midCtrl) {
                        lx = 0.25 * startX + 0.5 * midCtrl.x + 0.25 * endX;
                        ly = 0.25 * startY + 0.5 * midCtrl.y + 0.25 * endY;
                    } else {
                        var fromX = waterPoint ? waterPoint.x : startX;
                        var fromY = waterPoint ? waterPoint.y : startY;
                        lx = fromX + (endX - fromX) * 0.55;
                        ly = fromY + (endY - fromY) * 0.55;
                    }
                    var labelStr = Number(labelled).toFixed(1) + ' Å';
                    var pillW = 28;
                    labelGroup.appendChild(svgEl('rect', {
                        x: (lx - pillW / 2).toFixed(2), y: (ly - 6.8).toFixed(2),
                        width: pillW, height: 12.5, rx: 3,
                        fill: theme.distBg, stroke: theme.distBorder, 'stroke-width': '0.8',
                        class: 'lid-distance-pill'
                    }));
                    labelGroup.appendChild(textNode('text', {
                        x: lx.toFixed(2), y: (ly + 2.4).toFixed(2),
                        class: 'lid-distance-label',
                        fill: style.color
                    }, labelStr));
                }
            }
        });
        return group;
    };

    LigandDiagram.prototype._showTooltip = function (event, lines) {
        if (!this._tooltip || !this.container) return;
        this._tooltip.textContent = '';
        lines.forEach(function (row, idx) {
            var div = document.createElement('div');
            div.className = idx === 0 ? 'lid-tip-title' : 'lid-tip-row';
            div.textContent = row;
            this._tooltip.appendChild(div);
        }, this);
        this._tooltip.hidden = false;
        var rect = this.container.getBoundingClientRect();
        var x = Math.min(rect.width - 175, Math.max(8, event.clientX - rect.left + 12));
        var y = Math.min(rect.height - 84, Math.max(8, event.clientY - rect.top - 10));
        this._tooltip.style.left = x + 'px';
        this._tooltip.style.top = y + 'px';
    };

    LigandDiagram.prototype._hideTooltip = function () {
        if (this._tooltip) this._tooltip.hidden = true;
    };

    LigandDiagram.prototype._attachInteractionHandlers = function () {
        var self = this;
        if (!this._svg) return;

        this._svg.addEventListener('click', function (event) {
            var target = event.target.closest ? event.target.closest('.lid-residue') : null;
            if (!target) return;
            var key = target.getAttribute('data-residue-key');
            self.selectedResidue = self.selectedResidue === key ? null : key;
            self.render();
            if (typeof self.options.onResidueClick === 'function') {
                self.options.onResidueClick({
                    key: key,
                    chain: target.getAttribute('data-chain'),
                    resi: parseInt(target.getAttribute('data-resi'), 10)
                });
            }
        });

        this._svg.addEventListener('keydown', function (event) {
            if (event.key !== 'Enter' && event.key !== ' ') return;
            var target = event.target.closest ? event.target.closest('.lid-residue') : null;
            if (!target) return;
            event.preventDefault();
            target.dispatchEvent(new MouseEvent('click', { bubbles: true }));
        });

        this._svg.addEventListener('mouseover', function (event) {
            var resTarget = event.target.closest ? event.target.closest('.lid-residue') : null;
            if (resTarget) {
                var rKey = resTarget.getAttribute('data-residue-key');
                self._highlightResidue(rKey, true);
                var lines = [
                    resTarget.getAttribute('data-resname') + ' ' + (resTarget.getAttribute('data-chain') || '') + resTarget.getAttribute('data-resi'),
                    resTarget.getAttribute('data-category') || '',
                    resTarget.getAttribute('data-types') || ''
                ];
                if (resTarget.getAttribute('data-dist')) lines.push('Closest: ' + resTarget.getAttribute('data-dist') + ' Å');
                self._showTooltip(event, lines.filter(Boolean));
                if (typeof self.options.onResidueHover === 'function') {
                    self.options.onResidueHover({
                        key: rKey,
                        chain: resTarget.getAttribute('data-chain'),
                        resi: parseInt(resTarget.getAttribute('data-resi'), 10)
                    });
                }
                return;
            }
            var intTarget = event.target.closest ? event.target.closest('.lid-interaction') : null;
            if (intTarget) {
                intTarget.classList.add('is-highlighted');
                var iLines = [
                    (intTarget.getAttribute('data-label') || 'Interaction') + ' · ' + (intTarget.getAttribute('data-res') || '')
                ];
                if (intTarget.getAttribute('data-dist')) iLines.push('Distance: ' + intTarget.getAttribute('data-dist') + ' Å');
                if (intTarget.getAttribute('data-angle')) iLines.push('Angle: ' + intTarget.getAttribute('data-angle') + '°');
                if (intTarget.getAttribute('data-geometry')) iLines.push('Geometry: ' + intTarget.getAttribute('data-geometry'));
                var cnt = parseInt(intTarget.getAttribute('data-count'), 10) || 1;
                if (cnt > 1) iLines.push(cnt + ' atom contacts');
                self._showTooltip(event, iLines);
            }
        });

        this._svg.addEventListener('mouseout', function (event) {
            var resTarget = event.target.closest ? event.target.closest('.lid-residue') : null;
            if (resTarget) {
                self._highlightResidue(resTarget.getAttribute('data-residue-key'), false);
                self._hideTooltip();
                if (typeof self.options.onResidueHoverEnd === 'function') {
                    self.options.onResidueHoverEnd();
                }
                return;
            }
            var intTarget = event.target.closest ? event.target.closest('.lid-interaction') : null;
            if (intTarget) {
                intTarget.classList.remove('is-highlighted');
                self._hideTooltip();
            }
        });

        this._attachResidueDragHandlers();

        this._svg.addEventListener('wheel', function (event) {
            event.preventDefault();
            var factor = event.deltaY < 0 ? 1.12 : 1 / 1.12;
            self.view.scale = Math.max(0.4, Math.min(6, self.view.scale * factor));
            self._applyView();
        }, { passive: false });

        var dragging = false, lastX = 0, lastY = 0;
        this._svg.addEventListener('pointerdown', function (event) {
            if (event.target.closest && event.target.closest('.lid-residue')) return;
            dragging = true;
            lastX = event.clientX; lastY = event.clientY;
            self._svg.classList.add('is-panning');
            self._svg.setPointerCapture(event.pointerId);
        });
        this._svg.addEventListener('pointermove', function (event) {
            if (!dragging) return;
            var rect = self._svg.getBoundingClientRect();
            var unitsPerPx = self._viewBoxBase.w / (rect.width || 1);
            self.view.x += (event.clientX - lastX) * unitsPerPx / self.view.scale;
            self.view.y += (event.clientY - lastY) * unitsPerPx / self.view.scale;
            lastX = event.clientX; lastY = event.clientY;
            self._applyView();
        });
        var endDrag = function (event) {
            if (!dragging) return;
            dragging = false;
            self._svg.classList.remove('is-panning');
            try { self._svg.releasePointerCapture(event.pointerId); } catch (e) {}
        };
        this._svg.addEventListener('pointerup', endDrag);
        this._svg.addEventListener('pointercancel', endDrag);
    };

    LigandDiagram.prototype._attachResidueDragHandlers = function () {
        var self = this;
        var active = null;

        var toDiagramUnits = function () {
            var rect = self._svg.getBoundingClientRect();
            var unitsPerPx = self._viewBoxBase.w / (rect.width || 1);
            return unitsPerPx / self.view.scale;
        };

        this._svg.addEventListener('pointerdown', function (event) {
            var group = event.target.closest ? event.target.closest('.lid-residue') : null;
            if (!group) return;
            var key = group.getAttribute('data-residue-key');
            var node = (self._layout && self._layout.nodes || []).filter(function (candidate) {
                return candidate.residue.key === key;
            })[0];
            if (!node) return;

            event.stopPropagation();
            active = {
                key: key, group: group, node: node,
                startX: event.clientX, startY: event.clientY,
                originX: node.x, originY: node.y,
                moved: false, captured: false
            };
        });

        this._svg.addEventListener('pointermove', function (event) {
            if (!active) return;
            var scale = toDiagramUnits();
            var dx = (event.clientX - active.startX) * scale;
            var dy = (event.clientY - active.startY) * scale;
            if (!active.moved && Math.hypot(dx, dy) < 3) return;
            if (!active.moved) {
                active.moved = true;
                self._hideTooltip();
                try {
                    self._svg.setPointerCapture(event.pointerId);
                    active.captured = true;
                } catch (e) {}
            }

            active.node.x = active.originX + dx;
            active.node.y = active.originY + dy;
            self._redrawResidue(active.group, active.node);
        });

        var endDrag = function (event) {
            if (!active) return;
            if (active.moved) {
                self._positionOverrides = self._positionOverrides || {};
                self._positionOverrides[active.key] = { x: active.node.x, y: active.node.y };
                self._persistOverrides();
                self.render();
            }
            if (active.captured) {
                try { self._svg.releasePointerCapture(event.pointerId); } catch (e) {}
            }
            active = null;
        };
        this._svg.addEventListener('pointerup', endDrag);
        this._svg.addEventListener('pointercancel', endDrag);

        this._svg.addEventListener('click', function (event) {
            if (self._suppressNextClick) {
                self._suppressNextClick = false;
                event.stopImmediatePropagation();
                event.preventDefault();
            }
        }, true);
        this._svg.addEventListener('pointerup', function () {
            self._suppressNextClick = !!(active && active.moved);
        }, true);
    };

    LigandDiagram.prototype._redrawResidue = function (group, node) {
        var petal = group.querySelector('.lid-residue-petal');
        if (petal) {
            var aimX = node.anchor ? node.anchor.x : 0;
            var aimY = node.anchor ? node.anchor.y : 0;
            var deg = (Math.atan2(aimY - node.y, aimX - node.x) * 180) / Math.PI;
            petal.setAttribute('transform', 'translate(' + node.x.toFixed(2) + ',' + node.y.toFixed(2) + ') rotate(' + deg.toFixed(1) + ')');
        } else {
            var circle = group.querySelector('.lid-residue-disc');
            if (circle) {
                circle.setAttribute('cx', node.x.toFixed(2));
                circle.setAttribute('cy', node.y.toFixed(2));
            }
        }
        var texts = group.querySelectorAll('text');
        if (texts[0]) {
            texts[0].setAttribute('x', node.x.toFixed(2));
            texts[0].setAttribute('y', (node.y - 2).toFixed(2));
        }
        if (texts[1]) {
            texts[1].setAttribute('x', node.x.toFixed(2));
            texts[1].setAttribute('y', (node.y + 10).toFixed(2));
        }
    };

    LigandDiagram.prototype.resetLayout = function () {
        this._positionOverrides = {};
        this._persistOverrides();
        this.render();
        return this;
    };

    LigandDiagram.prototype._storageKey = function () {
        if (!this.data) return null;
        var ligand = this.data.ligand || {};
        return 'phonosLidLayout:' + (ligand.name || 'LIG') + ':' + (ligand.atoms || []).length;
    };

    LigandDiagram.prototype._persistOverrides = function () {
        var key = this._storageKey();
        if (!key) return;
        try {
            var overrides = this._positionOverrides || {};
            if (Object.keys(overrides).length) {
                window.localStorage.setItem(key, JSON.stringify(overrides));
            } else {
                window.localStorage.removeItem(key);
            }
        } catch (e) {}
    };

    LigandDiagram.prototype._loadOverrides = function () {
        this._positionOverrides = {};
        var key = this._storageKey();
        if (!key) return;
        try {
            var stored = window.localStorage.getItem(key);
            if (stored) this._positionOverrides = JSON.parse(stored) || {};
        } catch (e) {
            this._positionOverrides = {};
        }
    };

    LigandDiagram.prototype._highlightResidue = function (key, on) {
        if (!this._svg) return;
        var lines = this._svg.querySelectorAll('.lid-interaction[data-residue-key="'
            + (window.CSS && CSS.escape ? CSS.escape(key) : key) + '"]');
        Array.prototype.forEach.call(lines, function (line) {
            line.classList.toggle('is-highlighted', !!on);
        });
    };

    LigandDiagram.prototype._applyView = function () {
        if (!this._scene) return;
        this._scene.setAttribute('transform',
            'scale(' + this.view.scale + ') translate(' + this.view.x + ',' + this.view.y + ')');
    };

    LigandDiagram.prototype.resetView = function () {
        this.view = { scale: 1, x: 0, y: 0 };
        this._applyView();
        return this;
    };

    LigandDiagram.prototype.zoomBy = function (factor) {
        this.view.scale = Math.max(0.4, Math.min(6, this.view.scale * factor));
        this._applyView();
        return this;
    };

    LigandDiagram.prototype.getLegend = function () {
        if (!this.data) return { interactions: [], residues: [] };
        var counts = this.data.counts || {};
        var self = this;
        var interactions = Object.keys(counts)
            .filter(function (type) { return counts[type]; })
            .map(function (type) {
                var style = self._interactionStyle(type);
                return {
                    type: type, label: style.label, color: style.color,
                    count: counts[type], enabled: self._typeEnabled(type)
                };
            });

        var seen = {};
        (this.data.residues || []).forEach(function (res) { seen[res.category] = true; });
        var residues = Object.keys(seen).map(function (category) {
            var style = self._residueStyle(category);
            return { category: category, label: style.label, fill: style.fill, stroke: style.stroke };
        });
        return { interactions: interactions, residues: residues };
    };

    LigandDiagram.prototype.toSVGString = function () {
        if (!this._svg) return '';
        var theme = this._themeObj();
        var clone = this._svg.cloneNode(true);
        clone.setAttribute('xmlns', SVG_NS);
        var style = document.createElementNS(SVG_NS, 'style');
        style.textContent = [
            '.lid-svg{background:' + theme.bg + ';}',
            '.lid-bond{stroke:' + theme.bond + ';stroke-width:1.95;stroke-linecap:round;}',
            '.lid-bond-aromatic{stroke-dasharray:5 3;}',
            '.lid-atom-bg{fill:' + theme.atomBg + ';}',
            '.lid-atom-label{font:700 12px system-ui,sans-serif;text-anchor:middle;}',
            '.lid-atom-charge{font:700 10px system-ui,sans-serif;text-anchor:middle;}',
            '.lid-residue-name{font:700 10.5px system-ui,sans-serif;text-anchor:middle;}',
            '.lid-residue-num{font:600 8.5px system-ui,sans-serif;text-anchor:middle;}',
            '.lid-distance-label{font:700 8px system-ui,sans-serif;text-anchor:middle;}',
            '.lid-cation-plus{font:700 10px system-ui,sans-serif;text-anchor:middle;}',
            '.lid-water-label{font:700 7.5px system-ui,sans-serif;text-anchor:middle;}'
        ].join('');
        clone.insertBefore(style, clone.firstChild);
        var rect = this._viewBoxBase;
        clone.setAttribute('width', Math.round(rect.w));
        clone.setAttribute('height', Math.round(rect.h));
        return new XMLSerializer().serializeToString(clone);
    };

    LigandDiagram.prototype.downloadSVG = function (filename) {
        var svgText = this.toSVGString();
        if (!svgText) return;
        var blob = new Blob([svgText], { type: 'image/svg+xml;charset=utf-8' });
        var url = URL.createObjectURL(blob);
        var link = document.createElement('a');
        link.href = url;
        link.download = filename || 'ligand-interaction-diagram.svg';
        document.body.appendChild(link);
        link.click();
        document.body.removeChild(link);
        setTimeout(function () { URL.revokeObjectURL(url); }, 1000);
    };

    LigandDiagram.prototype.downloadPNG = function (filename, scale) {
        var svgText = this.toSVGString();
        if (!svgText) return;
        var rect = this._viewBoxBase;
        var factor = scale || 2;
        var bg = this._themeObj().bg;
        var blob = new Blob([svgText], { type: 'image/svg+xml;charset=utf-8' });
        var url = URL.createObjectURL(blob);
        var image = new Image();
        image.onload = function () {
            var canvas = document.createElement('canvas');
            canvas.width = Math.round(rect.w * factor);
            canvas.height = Math.round(rect.h * factor);
            var ctx = canvas.getContext('2d');
            ctx.fillStyle = bg;
            ctx.fillRect(0, 0, canvas.width, canvas.height);
            ctx.drawImage(image, 0, 0, canvas.width, canvas.height);
            URL.revokeObjectURL(url);
            canvas.toBlob(function (pngBlob) {
                if (!pngBlob) return;
                var pngUrl = URL.createObjectURL(pngBlob);
                var link = document.createElement('a');
                link.href = pngUrl;
                link.download = filename || 'ligand-interaction-diagram.png';
                document.body.appendChild(link);
                link.click();
                document.body.removeChild(link);
                setTimeout(function () { URL.revokeObjectURL(pngUrl); }, 1000);
            }, 'image/png');
        };
        image.onerror = function () { URL.revokeObjectURL(url); };
        image.src = url;
    };

    LigandDiagram.THEMES = THEMES;
    LigandDiagram.INTERACTION_STYLES = INTERACTION_STYLES;
    LigandDiagram.RESIDUE_CATEGORY_STYLES = RESIDUE_CATEGORY_STYLES;

    LigandDiagram.create = function (container, options) {
        return new LigandDiagram(container, options);
    };

    global.PhonosLigandDiagram = LigandDiagram;
})(window);
