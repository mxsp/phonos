/**
 * PhonosLigandDiagram - Schrödinger Maestro-style 2D protein-ligand interaction diagram.
 *
 * Features:
 * - Authentic Maestro teardrop/leaf-shaped residue petals oriented toward contacted ligand atoms
 * - Elliptical hull-following layout with edge-crossing minimization & collision relaxation
 * - Smooth gradient-blended binding-pocket contour band with dashed solvent-accessible portals
 * - ChemDraw / Maestro-grade 2D ligand depiction: inward-offset ring double bonds, triple bonds,
 *   stereo wedges/dashes, clean aromatic ring fallback circles, subscripted labels (NH₂, OH, CH₃),
 *   and dynamic atom masks
 * - Two high-contrast themes: Maestro Light (publication white) & Dark Lab (carried into SVG/PNG export)
 * - Accurate chemical connectors: Donor → Acceptor H-bond arrows (solid backbone / dashed sidechain),
 *   red-to-blue gradient salt bridges, green π–π stacking with ring centroid markers, red π–cation
 *   with (+) badge, halogen arrows, metal coordination, dual-leg water bridges, and short-routed
 *   hydrophobic contacts
 * - Iterative 2D collision-avoidance solver for distance pills (zero overlaps with atoms or other pills)
 * - Spotlight hover dimming, per-atom solvent-exposure tooltips, drag-to-rearrange residues
 *   (with live petal rotation & localStorage persistence), pan/zoom, and 3D viewer bidirectional sync
 *
 * All SVG nodes are built with createElementNS (never innerHTML).
 */
(function (global) {
    'use strict';

    var SVG_NS = 'http://www.w3.org/2000/svg';
    var INSTANCE_COUNTER = 0;

    // Themes: 'maestro' (classic Schrödinger publication light) and 'dark' (Phonos dark lab)
    var THEMES = {
        maestro: {
            bg: '#ffffff',
            bond: '#0f172a',
            carbon: '#0f172a',
            atomBg: '#ffffff',
            chargeColor: '#b45309',
            distBg: '#ffffff',
            distBorder: 'rgba(15, 23, 42, 0.22)',
            solventColor: '#64748b',
            solventOpacity: '0.28',
            pocketGap: '#94a3b8',
            waterFill: '#e0f2fe',
            waterStroke: '#0284c7',
            waterText: '#0369a1',
            resText: '#0f172a',
            resNumText: '#334155',
            aromaticCircle: '#475569',
            elements: {
                N: '#1d4ed8', O: '#dc2626', S: '#b45309', P: '#ea580c',
                F: '#15803d', CL: '#15803d', BR: '#7e22ce', I: '#6d28d9',
                SE: '#b45309', B: '#be185d'
            },
            interactions: {
                hydrogen_bond:      { color: '#9333ea', dash: '0',       width: 2.15, label: 'H-bond', directional: true, curved: true },
                halogen_bond:       { color: '#0891b2', dash: '5 3',     width: 1.95, label: 'Halogen bond', directional: true, curved: true },
                hydrophobic:        { color: '#16a34a', dash: '2.5 3.5', width: 1.45, label: 'Hydrophobic', subtle: true },
                salt_bridge:        { color: '#e11d48', dash: '0',       width: 2.35, label: 'Salt bridge', gradient: true },
                pi_stacking:        { color: '#059669', dash: '0',       width: 2.05, label: 'π–π stacking', ring: true, piSymbol: true },
                cation_pi:          { color: '#dc2626', dash: '0',       width: 2.05, label: 'π–cation', ring: true, cationSymbol: true },
                metal_coordination: { color: '#7c3aed', dash: '0',       width: 2.2,  label: 'Metal coord.', metalDot: true },
                water_bridge:       { color: '#0284c7', dash: '4 3',     width: 1.85, label: 'Water bridge', viaWater: true },
                contact:            { color: '#64748b', dash: '2 4',     width: 1.25, label: 'Contact', subtle: true }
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
            bg: '#0b1118',
            bond: '#e2e8f0',
            carbon: '#f1f5f9',
            atomBg: '#0b1118',
            chargeColor: '#fbbf24',
            distBg: '#0f172a',
            distBorder: 'rgba(148, 163, 184, 0.36)',
            solventColor: '#38bdf8',
            solventOpacity: '0.24',
            pocketGap: '#475569',
            waterFill: '#0c2d48',
            waterStroke: '#38bdf8',
            waterText: '#e0f2fe',
            resText: '#f8fafc',
            resNumText: '#cbd5e1',
            aromaticCircle: '#94a3b8',
            elements: {
                N: '#60a5fa', O: '#f87171', S: '#fbbf24', P: '#fb923c',
                F: '#4ade80', CL: '#4ade80', BR: '#c084fc', I: '#a78bfa',
                SE: '#fbbf24', B: '#fda4af'
            },
            interactions: {
                hydrogen_bond:      { color: '#c084fc', dash: '0',       width: 2.15, label: 'H-bond', directional: true, curved: true },
                halogen_bond:       { color: '#22d3ee', dash: '5 3',     width: 1.95, label: 'Halogen bond', directional: true, curved: true },
                hydrophobic:        { color: '#4ade80', dash: '2.5 3.5', width: 1.45, label: 'Hydrophobic', subtle: true },
                salt_bridge:        { color: '#f472b6', dash: '0',       width: 2.35, label: 'Salt bridge', gradient: true },
                pi_stacking:        { color: '#34d399', dash: '0',       width: 2.05, label: 'π–π stacking', ring: true, piSymbol: true },
                cation_pi:          { color: '#f87171', dash: '0',       width: 2.05, label: 'π–cation', ring: true, cationSymbol: true },
                metal_coordination: { color: '#a78bfa', dash: '0',       width: 2.2,  label: 'Metal coord.', metalDot: true },
                water_bridge:       { color: '#60a5fa', dash: '4 3',     width: 1.85, label: 'Water bridge', viaWater: true },
                contact:            { color: '#94a3b8', dash: '2 4',     width: 1.25, label: 'Contact', subtle: true }
            },
            residues: {
                charged_positive: { fill: '#172554', stroke: '#60a5fa', band: '#3b82f6', label: 'Charged (+)' },
                charged_negative: { fill: '#450a0a', stroke: '#f87171', band: '#ef4444', label: 'Charged (−)' },
                polar:            { fill: '#083344', stroke: '#22d3ee', band: '#06b6d4', label: 'Polar' },
                hydrophobic:      { fill: '#052e16', stroke: '#4ade80', band: '#22c55e', label: 'Hydrophobic' },
                glycine:          { fill: '#1e293b', stroke: '#94a3b8', band: '#64748b', label: 'Glycine' },
                metal:            { fill: '#3b0764', stroke: '#c084fc', band: '#a855f7', label: 'Metal' },
                water:            { fill: '#0c2d48', stroke: '#38bdf8', band: '#38bdf8', label: 'Water' },
                other:            { fill: '#1e293b', stroke: '#94a3b8', band: '#64748b', label: 'Other' }
            }
        }
    };

    var INTERACTION_STYLES = THEMES.dark.interactions;
    var RESIDUE_CATEGORY_STYLES = THEMES.dark.residues;

    var LIGAND_TARGET_RADIUS = 118;
    var RESIDUE_RADIUS = 25;
    var RESIDUE_RING_GAP = 76;
    var RELAX_ITERATIONS = 200;

    var SPECIFIC_TYPES = {
        hydrogen_bond: true,
        halogen_bond: true,
        salt_bridge: true,
        pi_stacking: true,
        cation_pi: true,
        metal_coordination: true,
        water_bridge: true
    };

    var SUBSCRIPT_DIGITS = { '0': '₀', '1': '₁', '2': '₂', '3': '₃', '4': '₄', '5': '₅', '6': '₆', '7': '₇', '8': '₈', '9': '₉' };

    function toSubscript(n) {
        return String(n).replace(/[0-9]/g, function (d) { return SUBSCRIPT_DIGITS[d] || d; });
    }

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

    // Check if two line segments (a->b) and (c->d) strictly cross
    function segmentsCross(ax, ay, bx, by, cx, cy, dx, dy) {
        function orient(px, py, qx, qy, rx, ry) {
            return (qx - px) * (ry - py) - (qy - py) * (rx - px);
        }
        var o1 = orient(ax, ay, bx, by, cx, cy);
        var o2 = orient(ax, ay, bx, by, dx, dy);
        var o3 = orient(cx, cy, dx, dy, ax, ay);
        var o4 = orient(cx, cy, dx, dy, bx, by);
        return (o1 * o2 < -1e-3) && (o3 * o4 < -1e-3);
    }

    function LigandDiagram(container, options) {
        this.container = typeof container === 'string'
            ? document.getElementById(container) : container;
        this.options = options || {};
        this._uid = 'lid' + (++INSTANCE_COUNTER);
        this.data = null;
        this.view = { scale: 1, x: 0, y: 0 };
        this.typeFilter = null;
        this.selectedResidue = null;
        this._layout = null;
        this._svg = null;
        this._defs = null;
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
        this._svg = null;
        this._layout = null;
        if (!this.container) return;
        this.container.textContent = '';
        this.container.classList.remove('lid-theme-maestro', 'lid-theme-dark');
        var note = document.createElement('div');
        note.className = 'lid-empty';
        note.textContent = message;
        this.container.appendChild(note);
    };

    // Align 2D ligand heavy atoms along their horizontal principal axis if tilted/vertical
    LigandDiagram.prototype._normalizeLigandCoords = function (atoms, heavy) {
        var cx = 0, cy = 0;
        heavy.forEach(function (a) { cx += a.x; cy += a.y; });
        cx /= heavy.length;
        cy /= heavy.length;

        var sxx = 0, syy = 0, sxy = 0;
        heavy.forEach(function (a) {
            var dx = a.x - cx, dy = a.y - cy;
            sxx += dx * dx; syy += dy * dy; sxy += dx * dy;
        });

        var theta = 0;
        if (heavy.length >= 3 && Math.hypot(sxx - syy, 2 * sxy) > 1e-4) {
            theta = 0.5 * Math.atan2(2 * sxy, sxx - syy);
            var ct0 = Math.cos(-theta), st0 = Math.sin(-theta);
            var rxMin = Infinity, rxMax = -Infinity, ryMin = Infinity, ryMax = -Infinity;
            heavy.forEach(function (a) {
                var dx = a.x - cx, dy = a.y - cy;
                var rx = dx * ct0 - dy * st0;
                var ry = dx * st0 + dy * ct0;
                if (rx < rxMin) rxMin = rx; if (rx > rxMax) rxMax = rx;
                if (ry < ryMin) ryMin = ry; if (ry > ryMax) ryMax = ry;
            });
            if ((ryMax - ryMin) > (rxMax - rxMin) * 1.05) {
                theta += Math.PI / 2;
            }
            // Only rotate when clearly tilted (>12 deg off horizontal) so already-clean RDKit orientations stay stable
            var normDeg = Math.abs(((theta * 180 / Math.PI) % 180 + 180) % 180);
            if (normDeg < 12 || normDeg > 168) theta = 0;
        }

        var ct = Math.cos(-theta), st = Math.sin(-theta);
        var raw = {};
        var minX = Infinity, maxX = -Infinity, minY = Infinity, maxY = -Infinity;
        atoms.forEach(function (a) {
            var dx = a.x - cx, dy = a.y - cy;
            var rx = dx * ct - dy * st;
            var ry = -(dx * st + dy * ct);
            raw[a.idx] = { x: rx, y: ry };
            if (!a.is_hydrogen) {
                if (rx < minX) minX = rx; if (rx > maxX) maxX = rx;
                if (ry < minY) minY = ry; if (ry > maxY) maxY = ry;
            }
        });

        var spanX = Math.max(maxX - minX, 0.001);
        var spanY = Math.max(maxY - minY, 0.001);
        var scale = (LIGAND_TARGET_RADIUS * 2) / Math.max(spanX, spanY);
        var midX = (minX + maxX) / 2;
        var midY = (minY + maxY) / 2;

        var positions = {};
        atoms.forEach(function (a) {
            var p = raw[a.idx];
            positions[a.idx] = {
                x: (p.x - midX) * scale,
                y: (p.y - midY) * scale
            };
        });

        var halfW = Math.max((spanX * scale) / 2, 40);
        var halfH = Math.max((spanY * scale) / 2, 34);
        var ligandRadius = 0;
        heavy.forEach(function (a) {
            var p = positions[a.idx];
            ligandRadius = Math.max(ligandRadius, Math.hypot(p.x, p.y));
        });
        ligandRadius = Math.max(ligandRadius, 46);

        return {
            positions: positions,
            halfW: halfW,
            halfH: halfH,
            ligandRadius: ligandRadius
        };
    };

    LigandDiagram.prototype._computeLayout = function () {
        var data = this.data;
        var ligand = data.ligand || {};
        var atoms = ligand.atoms || [];
        var heavy = atoms.filter(function (a) { return !a.is_hydrogen; });
        if (!heavy.length) return null;

        var norm = this._normalizeLigandCoords(atoms, heavy);
        var positions = norm.positions;
        var halfW = norm.halfW;
        var halfH = norm.halfH;
        var ligandRadius = norm.ligandRadius;

        var self = this;
        var residues = (data.residues || []).filter(function (res) {
            return (res.types || []).some(function (type) { return self._typeEnabled(type); });
        });

        // Build per-residue specific-interaction atom lists so H-bond / salt-bridge /
        // water-bridge / pi-stacking residues anchor directly beside their key ligand atoms.
        var specificAtomsByRes = {};
        (data.interactions || []).forEach(function (item) {
            if (!self._typeEnabled(item.type) || !SPECIFIC_TYPES[item.type]) return;
            var protein = item.protein || {};
            var rKey = (protein.chain || '') + ':'
                + (protein.resnum != null ? protein.resnum : '') + ':'
                + (protein.resname || '').toUpperCase();
            var ids = (item.ligand_atom_indices && item.ligand_atom_indices.length)
                ? item.ligand_atom_indices
                : (item.ligand_atom_index != null ? [item.ligand_atom_index] : []);
            if (!specificAtomsByRes[rKey]) specificAtomsByRes[rKey] = [];
            ids.forEach(function (id) {
                if (positions[id] && specificAtomsByRes[rKey].indexOf(id) === -1) {
                    specificAtomsByRes[rKey].push(id);
                }
            });
        });

        // Elliptical orbit hugging the ligand's real 2D aspect ratio
        var slotArc = RESIDUE_RADIUS * 2 + 22;
        var rx = halfW + RESIDUE_RING_GAP;
        var ry = Math.max(halfH + RESIDUE_RING_GAP * 0.96, rx * 0.72);
        // Ramanujan ellipse circumference approximation
        var hE = Math.pow(rx - ry, 2) / Math.pow(rx + ry, 2);
        var perim = Math.PI * (rx + ry) * (1 + (3 * hE) / (10 + Math.sqrt(4 - 3 * hE)));
        var neededPerim = residues.length * slotArc;
        if (neededPerim > perim && perim > 0) {
            var grow = neededPerim / perim;
            rx *= grow;
            ry *= grow;
        }

        var nodes = residues.map(function (res, index) {
            var keyIds = (specificAtomsByRes[res.key] && specificAtomsByRes[res.key].length)
                ? specificAtomsByRes[res.key]
                : (res.ligand_atoms || []);
            var anchors = keyIds.map(function (idx) { return positions[idx]; }).filter(Boolean);
            var ax = 0, ay = 0;
            if (anchors.length) {
                anchors.forEach(function (p) { ax += p.x; ay += p.y; });
                ax /= anchors.length;
                ay /= anchors.length;
            }
            var dist = Math.hypot(ax, ay);
            var angle = dist < 1e-3
                ? (index / Math.max(residues.length, 1)) * Math.PI * 2
                : Math.atan2(ay / Math.max(halfH, 1), ax / Math.max(halfW, 1));
            return {
                residue: res,
                anchor: { x: ax, y: ay },
                angle: angle,
                x: Math.cos(angle) * rx,
                y: Math.sin(angle) * ry
            };
        });

        this._spreadAngles(nodes, (rx + ry) * 0.5);
        nodes.forEach(function (node) {
            node.x = Math.cos(node.angle) * rx;
            node.y = Math.sin(node.angle) * ry;
        });

        // 2-opt adjacent crossing minimization along the contour
        this._minimizeCrossings(nodes, rx, ry);

        this._relaxNodes(nodes, halfW, halfH);

        var overrides = this._positionOverrides || {};
        nodes.forEach(function (node) {
            var saved = overrides[node.residue.key];
            if (saved) {
                node.x = saved.x;
                node.y = saved.y;
                node.pinned = true;
            }
        });

        var bounds = {
            minX: -halfW - 28, maxX: halfW + 28,
            minY: -halfH - 28, maxY: halfH + 28
        };
        nodes.forEach(function (n) {
            bounds.minX = Math.min(bounds.minX, n.x - RESIDUE_RADIUS * 1.5);
            bounds.maxX = Math.max(bounds.maxX, n.x + RESIDUE_RADIUS * 1.5);
            bounds.minY = Math.min(bounds.minY, n.y - RESIDUE_RADIUS * 1.5);
            bounds.maxY = Math.max(bounds.maxY, n.y + RESIDUE_RADIUS * 1.5);
        });

        return {
            positions: positions,
            atoms: atoms,
            heavy: heavy,
            nodes: nodes,
            halfW: halfW,
            halfH: halfH,
            rx: rx,
            ry: ry,
            ligandRadius: ligandRadius,
            bounds: bounds
        };
    };

    LigandDiagram.prototype._minimizeCrossings = function (nodes, rx, ry) {
        if (nodes.length < 3) return;
        for (var pass = 0; pass < 8; pass++) {
            var swapped = false;
            for (var i = 0; i < nodes.length; i++) {
                var j = (i + 1) % nodes.length;
                var a = nodes[i], b = nodes[j];
                var curCross = segmentsCross(a.x, a.y, a.anchor.x, a.anchor.y, b.x, b.y, b.anchor.x, b.anchor.y);
                var curDist = Math.hypot(a.x - a.anchor.x, a.y - a.anchor.y) + Math.hypot(b.x - b.anchor.x, b.y - b.anchor.y);
                var swapDist = Math.hypot(b.x - a.anchor.x, b.y - a.anchor.y) + Math.hypot(a.x - b.anchor.x, a.y - b.anchor.y);
                if (curCross || swapDist < curDist - 6) {
                    var tmpA = a.angle; a.angle = b.angle; b.angle = tmpA;
                    a.x = Math.cos(a.angle) * rx; a.y = Math.sin(a.angle) * ry;
                    b.x = Math.cos(b.angle) * rx; b.y = Math.sin(b.angle) * ry;
                    var tmpNode = nodes[i]; nodes[i] = nodes[j]; nodes[j] = tmpNode;
                    swapped = true;
                }
            }
            if (!swapped) break;
        }
    };

    LigandDiagram.prototype._spreadAngles = function (nodes, avgRadius) {
        if (nodes.length < 2) return;
        var minGap = Math.min((RESIDUE_RADIUS * 2 + 18) / Math.max(avgRadius, 60),
                              (2 * Math.PI) / nodes.length);
        var TWO_PI = Math.PI * 2;
        var norm = function (a) {
            var v = a % TWO_PI;
            return v < 0 ? v + TWO_PI : v;
        };
        nodes.forEach(function (node) { node.angle = norm(node.angle); });
        nodes.sort(function (a, b) { return a.angle - b.angle; });

        for (var pass = 0; pass < 70; pass++) {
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

    LigandDiagram.prototype._relaxNodes = function (nodes, halfW, halfH) {
        var padX = halfW + RESIDUE_RADIUS + 34;
        var padY = halfH + RESIDUE_RADIUS + 32;

        if (nodes.length < 2) {
            if (nodes.length === 1) {
                var only = nodes[0];
                var er = Math.hypot(only.x / padX, only.y / padY);
                if (er < 1) {
                    var s = 1 / (er || 1);
                    only.x *= s; only.y *= s;
                }
            }
            return;
        }

        var minSeparation = RESIDUE_RADIUS * 2 + 16;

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
                // Keep outside the ligand's elliptical clearance zone
                var er2 = Math.hypot(n.x / padX, n.y / padY);
                if (er2 < 1) {
                    var sc = 1 / (er2 || 1);
                    n.x *= sc; n.y *= sc;
                }
                // Gentle pull toward assigned ellipse angle
                var targetAngle = n.angle;
                var curAngle = Math.atan2(n.y / padY, n.x / padX);
                var delta = Math.atan2(Math.sin(targetAngle - curAngle), Math.cos(targetAngle - curAngle));
                var nextAng = curAngle + delta * 0.05 * cooling;
                var curE = Math.max(1, Math.hypot(n.x / padX, n.y / padY));
                n.x = Math.cos(nextAng) * padX * curE;
                n.y = Math.sin(nextAng) * padY * curE;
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

        var pad = 26;
        var width = (layout.bounds.maxX - layout.bounds.minX) + pad * 2;
        var height = (layout.bounds.maxY - layout.bounds.minY) + pad * 2;
        var originX = layout.bounds.minX - pad;
        var originY = layout.bounds.minY - pad;

        this.container.textContent = '';

        var svg = svgEl('svg', {
            class: 'lid-svg lid-svg-' + this.theme,
            viewBox: originX.toFixed(1) + ' ' + originY.toFixed(1) + ' ' + width.toFixed(1) + ' ' + height.toFixed(1),
            preserveAspectRatio: 'xMidYMid meet',
            'shape-rendering': 'geometricPrecision',
            'text-rendering': 'geometricPrecision',
            role: 'img',
            'aria-label': 'Schrödinger-style protein–ligand interaction diagram',
            style: 'background:' + theme.bg + ';'
        });
        this._svg = svg;
        this._viewBoxBase = { x: originX, y: originY, w: width, h: height };

        var defs = this._buildDefs(layout);
        this._defs = defs;
        svg.appendChild(defs);

        var scene = svgEl('g', { class: 'lid-scene' });
        this._scene = scene;
        svg.appendChild(scene);

        var labelLayer = svgEl('g', { class: 'lid-label-layer' });
        // Draw order: pocket contour -> solvent halos -> interactions -> ligand -> residue petals -> distance pills
        if (this.showPocketContour) {
            scene.appendChild(this._buildPocketContourLayer(layout, defs));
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

    LigandDiagram.prototype._id = function (suffix) {
        return this._uid + '-' + suffix;
    };

    LigandDiagram.prototype._buildDefs = function () {
        var defs = svgEl('defs');
        var theme = this._themeObj();
        var self = this;

        Object.keys(theme.interactions).forEach(function (type) {
            var style = theme.interactions[type];
            if (!style.directional) return;
            var marker = svgEl('marker', {
                id: self._id('arrow-' + type),
                viewBox: '0 0 10 10',
                refX: 8.5, refY: 5,
                markerWidth: 6.2, markerHeight: 6.2,
                orient: 'auto-start-reverse'
            });
            marker.appendChild(svgEl('path', { d: 'M 0 1.2 L 9.2 5 L 0 8.8 L 2.2 5 z', fill: style.color }));
            defs.appendChild(marker);
        });

        // Classic Schrödinger salt-bridge red-to-blue gradient
        var sbGrad = svgEl('linearGradient', { id: this._id('salt-bridge-grad'), x1: '0%', y1: '0%', x2: '100%', y2: '0%' });
        sbGrad.appendChild(svgEl('stop', { offset: '0%', 'stop-color': '#ef4444' }));
        sbGrad.appendChild(svgEl('stop', { offset: '100%', 'stop-color': '#2563eb' }));
        defs.appendChild(sbGrad);

        // Solvent-exposure radial halo
        var gradient = svgEl('radialGradient', { id: this._id('solvent-halo') });
        gradient.appendChild(svgEl('stop', { offset: '0%', 'stop-color': theme.solventColor, 'stop-opacity': theme.solventOpacity }));
        gradient.appendChild(svgEl('stop', { offset: '62%', 'stop-color': theme.solventColor, 'stop-opacity': '0.11' }));
        gradient.appendChild(svgEl('stop', { offset: '100%', 'stop-color': theme.solventColor, 'stop-opacity': '0' }));
        defs.appendChild(gradient);

        return defs;
    };

    /**
     * Iconic Schrödinger Maestro binding-pocket contour band:
     * Connects adjacent protein residues along the inner pocket perimeter with
     * smooth gradient-blended quadratic segments colored by each residue's chemical
     * category, leaving dashed solvent portals where angular gaps exceed ~58°.
     */
    LigandDiagram.prototype._buildPocketContourLayer = function (layout, defs) {
        var group = svgEl('g', { class: 'lid-pocket-layer' });
        var self = this;
        var theme = this._themeObj();

        var wallNodes = layout.nodes.filter(function (n) {
            var cat = n.residue.category;
            return cat !== 'water' && cat !== 'metal';
        });
        if (wallNodes.length < 3) return group;

        var ordered = wallNodes.slice().sort(function (a, b) {
            return Math.atan2(a.y, a.x) - Math.atan2(b.y, b.x);
        });

        var pts = ordered.map(function (n) {
            var r = Math.hypot(n.x, n.y) || 1;
            var ux = n.x / r, uy = n.y / r;
            var inset = Math.max(Math.min(layout.halfW, layout.halfH) + 18, r - RESIDUE_RADIUS - 8);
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

            var midAng = curr.angle + dAng / 2;
            var rCurr = Math.hypot(curr.x, curr.y);
            var rNext = Math.hypot(next.x, next.y);
            var rMid = ((rCurr + rNext) / 2) * (dAng > 1.0 ? 1.05 : 1.02);
            var cx = Math.cos(midAng) * rMid;
            var cy = Math.sin(midAng) * rMid;

            var dPath = 'M ' + curr.x.toFixed(2) + ' ' + curr.y.toFixed(2)
                + ' Q ' + cx.toFixed(2) + ' ' + cy.toFixed(2)
                + ' ' + next.x.toFixed(2) + ' ' + next.y.toFixed(2);

            var isSolventOpening = dAng > 1.02; // ~58 deg gap = open solvent portal
            if (isSolventOpening) {
                group.appendChild(svgEl('path', {
                    d: dPath,
                    fill: 'none',
                    stroke: theme.pocketGap,
                    'stroke-width': '1.6',
                    'stroke-dasharray': '4 5',
                    'stroke-linecap': 'round',
                    opacity: '0.5',
                    class: 'lid-pocket-portal'
                }));
            } else {
                var strokePaint = curr.band;
                if (curr.band !== next.band && defs) {
                    var gid = this._id('pocket-seg-' + i);
                    var lg = svgEl('linearGradient', {
                        id: gid,
                        gradientUnits: 'userSpaceOnUse',
                        x1: curr.x.toFixed(2), y1: curr.y.toFixed(2),
                        x2: next.x.toFixed(2), y2: next.y.toFixed(2)
                    });
                    lg.appendChild(svgEl('stop', { offset: '0%', 'stop-color': curr.band }));
                    lg.appendChild(svgEl('stop', { offset: '100%', 'stop-color': next.band }));
                    defs.appendChild(lg);
                    strokePaint = 'url(#' + gid + ')';
                }
                group.appendChild(svgEl('path', {
                    d: dPath,
                    fill: 'none',
                    stroke: strokePaint,
                    'stroke-width': '4.4',
                    'stroke-linecap': 'round',
                    opacity: this.theme === 'maestro' ? '0.68' : '0.54',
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
        var haloFill = 'url(#' + this._id('solvent-halo') + ')';

        layout.heavy.forEach(function (atom) {
            var info = exposure[atom.idx];
            if (!info) return;
            var exposed = 1 - (info.buried_fraction || 0);
            if (exposed < 0.25) return;
            var p = layout.positions[atom.idx];
            group.appendChild(svgEl('circle', {
                cx: p.x.toFixed(2), cy: p.y.toFixed(2),
                r: (11 + exposed * 14).toFixed(2),
                fill: haloFill,
                class: 'lid-solvent-halo'
            }));
        });
        return group;
    };

    /** The ligand's 2D chemical structure (ChemDraw / Maestro quality). */
    LigandDiagram.prototype._buildLigandLayer = function (layout) {
        var group = svgEl('g', { class: 'lid-ligand-layer' });
        var positions = layout.positions;
        var atoms = layout.atoms;
        var ligand = this.data.ligand || {};
        var bonds = ligand.bonds || [];
        var rings = ligand.rings || [];
        var exposure = ligand.solvent_exposure || [];
        var theme = this._themeObj();
        var self = this;

        var byIdx = {};
        atoms.forEach(function (a) { byIdx[a.idx] = a; });

        // Precompute ring centroids so ring double bonds offset cleanly INWARD
        var ringCentroidsByEdge = {};
        var unkekulizedAromaticRings = [];
        var bondLookup = {};
        bonds.forEach(function (b) {
            var k = b.begin < b.end ? (b.begin + ':' + b.end) : (b.end + ':' + b.begin);
            bondLookup[k] = b;
        });

        rings.forEach(function (ring) {
            if (!ring || ring.length < 3) return;
            var cx = 0, cy = 0, cnt = 0;
            ring.forEach(function (idx) {
                var p = positions[idx];
                if (p) { cx += p.x; cy += p.y; cnt++; }
            });
            if (!cnt) return;
            cx /= cnt; cy /= cnt;
            var allAromatic = true;
            var hasKekulizedDouble = false;
            var avgR = 0;
            for (var i = 0; i < ring.length; i++) {
                var aIdx = ring[i];
                var bIdx = ring[(i + 1) % ring.length];
                var p = positions[aIdx];
                if (p) avgR += Math.hypot(p.x - cx, p.y - cy);
                var edgeKey = aIdx < bIdx ? (aIdx + ':' + bIdx) : (bIdx + ':' + aIdx);
                if (!ringCentroidsByEdge[edgeKey]) ringCentroidsByEdge[edgeKey] = [];
                ringCentroidsByEdge[edgeKey].push({ x: cx, y: cy });
                var bd = bondLookup[edgeKey];
                if (!bd || !bd.aromatic) allAromatic = false;
                if (bd && bd.kekulized && bd.order === 2) hasKekulizedDouble = true;
            }
            if (allAromatic && !hasKekulizedDouble && ring.length >= 5 && ring.length <= 7) {
                unkekulizedAromaticRings.push({ x: cx, y: cy, r: (avgR / cnt) * 0.58 });
            }
        });

        var bondGroup = svgEl('g', { class: 'lid-bonds' });

        // Draw dashed aromatic ring circles ONLY for rings that were not Kekulized
        unkekulizedAromaticRings.forEach(function (rc) {
            bondGroup.appendChild(svgEl('circle', {
                cx: rc.x.toFixed(2), cy: rc.y.toFixed(2),
                r: Math.max(6, rc.r).toFixed(2),
                fill: 'none',
                stroke: theme.aromaticCircle,
                'stroke-width': '1.4',
                'stroke-dasharray': '4 2.8',
                opacity: '0.82'
            }));
        });

        bonds.forEach(function (bond) {
            var a = byIdx[bond.begin], b = byIdx[bond.end];
            if (!a || !b || a.is_hydrogen || b.is_hydrogen) return;
            var p1 = positions[bond.begin], p2 = positions[bond.end];
            if (!p1 || !p2) return;

            var dx = p2.x - p1.x, dy = p2.y - p1.y;
            var len = Math.hypot(dx, dy) || 1;
            var ux = dx / len, uy = dy / len;
            var trimA = String(a.element).toUpperCase() === 'C' && !a.charge ? 0 : 9.5;
            var trimB = String(b.element).toUpperCase() === 'C' && !b.charge ? 0 : 9.5;
            if (trimA + trimB >= len - 3) { trimA = len * 0.25; trimB = len * 0.25; }
            var x1 = p1.x + ux * trimA, y1 = p1.y + uy * trimA;
            var x2 = p2.x - ux * trimB, y2 = p2.y - uy * trimB;

            // Only draw double bond when truly order === 2 (avoid doubling every edge of un-kekulized aromatic rings)
            var order = bond.order || 1;
            if (bond.aromatic && !bond.kekulized) order = 1;

            if (order === 1 && (bond.wedge === 'up' || bond.wedge === 'down')) {
                var nx = -uy, ny = ux;
                if (bond.wedge === 'up') {
                    var halfBase = 3.6;
                    bondGroup.appendChild(svgEl('polygon', {
                        points: x1.toFixed(2) + ',' + y1.toFixed(2) + ' '
                            + (x2 + nx * halfBase).toFixed(2) + ',' + (y2 + ny * halfBase).toFixed(2) + ' '
                            + (x2 - nx * halfBase).toFixed(2) + ',' + (y2 - ny * halfBase).toFixed(2),
                        fill: theme.bond,
                        class: 'lid-bond-wedge'
                    }));
                } else {
                    for (var s = 1; s <= 5; s++) {
                        var t = s / 5.4;
                        var cxw = x1 + (x2 - x1) * t;
                        var cyw = y1 + (y2 - y1) * t;
                        var hw = 0.8 + t * 2.9;
                        bondGroup.appendChild(svgEl('line', {
                            x1: (cxw + nx * hw).toFixed(2), y1: (cyw + ny * hw).toFixed(2),
                            x2: (cxw - nx * hw).toFixed(2), y2: (cyw - ny * hw).toFixed(2),
                            stroke: theme.bond,
                            'stroke-width': '1.35',
                            'stroke-linecap': 'round'
                        }));
                    }
                }
                return;
            }

            if (order >= 3) {
                var off3 = 3.2;
                var px3 = -uy * off3, py3 = ux * off3;
                var s3 = Math.min(3.5, len * 0.12);
                bondGroup.appendChild(svgEl('line', {
                    x1: x1.toFixed(2), y1: y1.toFixed(2), x2: x2.toFixed(2), y2: y2.toFixed(2),
                    stroke: theme.bond, class: 'lid-bond'
                }));
                bondGroup.appendChild(svgEl('line', {
                    x1: (x1 + ux * s3 + px3).toFixed(2), y1: (y1 + uy * s3 + py3).toFixed(2),
                    x2: (x2 - ux * s3 + px3).toFixed(2), y2: (y2 - uy * s3 + py3).toFixed(2),
                    stroke: theme.bond, class: 'lid-bond-secondary'
                }));
                bondGroup.appendChild(svgEl('line', {
                    x1: (x1 + ux * s3 - px3).toFixed(2), y1: (y1 + uy * s3 - py3).toFixed(2),
                    x2: (x2 - ux * s3 - px3).toFixed(2), y2: (y2 - uy * s3 - py3).toFixed(2),
                    stroke: theme.bond, class: 'lid-bond-secondary'
                }));
                return;
            }

            if (order === 2) {
                var edgeKey = bond.begin < bond.end ? (bond.begin + ':' + bond.end) : (bond.end + ':' + bond.begin);
                var centroids = ringCentroidsByEdge[edgeKey];
                if (centroids && centroids.length) {
                    // Authentic ChemDraw/Maestro inward-offset ring double bond
                    var rc = centroids[0];
                    var mx = (p1.x + p2.x) * 0.5, my = (p1.y + p2.y) * 0.5;
                    var nx2 = -uy, ny2 = ux;
                    if ((rc.x - mx) * nx2 + (rc.y - my) * ny2 < 0) {
                        nx2 = -nx2; ny2 = -ny2;
                    }
                    var insetDist = 3.7;
                    var shorten = Math.min(len * 0.16, 4.8);
                    bondGroup.appendChild(svgEl('line', {
                        x1: x1.toFixed(2), y1: y1.toFixed(2),
                        x2: x2.toFixed(2), y2: y2.toFixed(2),
                        stroke: theme.bond, class: 'lid-bond'
                    }));
                    bondGroup.appendChild(svgEl('line', {
                        x1: (x1 + ux * shorten + nx2 * insetDist).toFixed(2),
                        y1: (y1 + uy * shorten + ny2 * insetDist).toFixed(2),
                        x2: (x2 - ux * shorten + nx2 * insetDist).toFixed(2),
                        y2: (y2 - uy * shorten + ny2 * insetDist).toFixed(2),
                        stroke: theme.bond, class: 'lid-bond-secondary'
                    }));
                } else {
                    var offset = 2.15;
                    var px = -uy * offset, py = ux * offset;
                    bondGroup.appendChild(svgEl('line', {
                        x1: (x1 + px).toFixed(2), y1: (y1 + py).toFixed(2),
                        x2: (x2 + px).toFixed(2), y2: (y2 + py).toFixed(2),
                        stroke: theme.bond, class: 'lid-bond'
                    }));
                    bondGroup.appendChild(svgEl('line', {
                        x1: (x1 - px).toFixed(2), y1: (y1 - py).toFixed(2),
                        x2: (x2 - px).toFixed(2), y2: (y2 - py).toFixed(2),
                        stroke: theme.bond, class: 'lid-bond'
                    }));
                }
                return;
            }

            bondGroup.appendChild(svgEl('line', {
                x1: x1.toFixed(2), y1: y1.toFixed(2),
                x2: x2.toFixed(2), y2: y2.toFixed(2),
                stroke: theme.bond, class: 'lid-bond'
            }));
        });
        group.appendChild(bondGroup);

        // Atom highlight spots (lit on residue/connector hover) + labels + interactive hit zones
        var spotGroup = svgEl('g', { class: 'lid-atom-spots' });
        var labelGroup = svgEl('g', { class: 'lid-atoms' });
        var hitGroup = svgEl('g', { class: 'lid-atom-hits' });

        layout.heavy.forEach(function (atom) {
            var p = positions[atom.idx];
            var elemUpper = String(atom.element || 'C').toUpperCase();
            var isCarbon = elemUpper === 'C';

            spotGroup.appendChild(svgEl('circle', {
                cx: p.x.toFixed(2), cy: p.y.toFixed(2), r: '11.5',
                class: 'lid-atom-spot',
                'data-atom-spot': atom.idx
            }));

            if (!isCarbon || atom.charge) {
                var label = atom.element;
                if (atom.h_count === 1) label += 'H';
                else if (atom.h_count > 1) label += 'H' + toSubscript(atom.h_count);

                var maskW = Math.max(15, label.length * 7.8 + 4);
                var maskH = 15.5;
                labelGroup.appendChild(svgEl('rect', {
                    x: (p.x - maskW / 2).toFixed(2),
                    y: (p.y - maskH / 2).toFixed(2),
                    width: maskW.toFixed(2),
                    height: maskH.toFixed(2),
                    rx: '6.5',
                    fill: theme.atomBg,
                    class: 'lid-atom-bg'
                }));
                labelGroup.appendChild(textNode('text', {
                    x: p.x.toFixed(2), y: (p.y + 4.1).toFixed(2),
                    class: 'lid-atom-label',
                    fill: self._elementColor(atom.element),
                    'data-atom': atom.idx
                }, label));

                if (atom.charge) {
                    labelGroup.appendChild(textNode('text', {
                        x: (p.x + maskW * 0.48 + 3).toFixed(2), y: (p.y - 5.2).toFixed(2),
                        fill: theme.chargeColor,
                        class: 'lid-atom-charge'
                    }, atom.charge > 0 ? (atom.charge > 1 ? atom.charge + '+' : '+')
                                       : (atom.charge < -1 ? Math.abs(atom.charge) + '−' : '−')));
                }
            }

            var exp = exposure[atom.idx];
            var exposedPct = exp ? Math.round((1 - (exp.buried_fraction || 0)) * 100) : '';
            var sasaVal = exp && exp.sasa != null ? Number(exp.sasa).toFixed(1) : '';
            hitGroup.appendChild(svgEl('circle', {
                cx: p.x.toFixed(2), cy: p.y.toFixed(2), r: '11',
                class: 'lid-atom-hit',
                'data-atom-idx': atom.idx,
                'data-element': atom.element,
                'data-hcount': atom.h_count || 0,
                'data-charge': atom.charge || 0,
                'data-aromatic': atom.aromatic ? '1' : '0',
                'data-exposed': exposedPct,
                'data-sasa': sasaVal
            }));
        });

        group.appendChild(spotGroup);
        group.appendChild(labelGroup);
        group.appendChild(hitGroup);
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
                'data-ligand-atoms': (res.ligand_atoms || []).join(','),
                tabindex: '0',
                role: 'button',
                'aria-label': res.resname + ' ' + res.chain + res.resnum
                    + ', ' + (res.types || []).join(', ')
            });

            if (isWater || isMetal) {
                g.appendChild(svgEl('circle', {
                    cx: node.x.toFixed(2), cy: node.y.toFixed(2),
                    r: (isWater ? 20 : 22),
                    fill: style.fill, stroke: style.stroke,
                    'stroke-width': isSelected ? 3 : 2,
                    class: 'lid-residue-disc'
                }));
            } else {
                g.appendChild(svgEl('path', {
                    d: petalD,
                    transform: 'translate(' + node.x.toFixed(2) + ',' + node.y.toFixed(2) + ') rotate(' + deg.toFixed(1) + ')',
                    fill: style.fill,
                    stroke: style.stroke,
                    'stroke-width': isSelected ? 3 : 2,
                    class: 'lid-residue-disc lid-residue-petal'
                }));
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

    /**
     * Aggregate interactions cleanly:
     * - Specific directional interactions (H-bond, halogen, salt bridge, metal, water bridge)
     *   preserve distinct ligand atoms so bidentate contacts draw both real arrows.
     * - Ring interactions (pi-stacking, cation-pi) anchor to the ring centroid.
     * - Hydrophobic contacts pick the ligand carbon closest to the residue petal so arcs stay
     *   short and never cut across the ligand core.
     */
    LigandDiagram.prototype._aggregateInteractions = function (positions, nodeByKey) {
        var self = this;
        var merged = {};
        var order = [];

        (this.data.interactions || []).forEach(function (item) {
            if (!self._typeEnabled(item.type)) return;
            var protein = item.protein || {};
            var residueKey = (protein.chain || '') + ':'
                + (protein.resnum != null ? protein.resnum : '') + ':'
                + (protein.resname || '').toUpperCase();

            var atomIds = (item.ligand_atom_indices && item.ligand_atom_indices.length)
                ? item.ligand_atom_indices
                : (item.ligand_atom_index != null ? [item.ligand_atom_index] : []);

            var key;
            if (item.type === 'hydrophobic' || item.type === 'contact') {
                key = residueKey + '|' + item.type;
            } else if (item.type === 'pi_stacking' || item.type === 'cation_pi') {
                key = residueKey + '|' + item.type + '|' + atomIds.slice().sort().join(',');
            } else {
                var primaryAtom = atomIds.length ? atomIds[0] : 'none';
                key = residueKey + '|' + item.type + '|' + primaryAtom;
            }

            var entry = merged[key];
            if (!entry) {
                entry = merged[key] = {
                    residueKey: residueKey,
                    type: item.type,
                    role: item.role || null,
                    protein: protein,
                    distance: item.distance,
                    angle: item.angle,
                    geometry: item.geometry,
                    water: item.water,
                    ligandWaterDistance: item.ligand_water_distance,
                    proteinWaterDistance: item.protein_water_distance,
                    ligandElement: item.ligand_element || null,
                    count: 0,
                    atomIds: []
                };
                order.push(key);
            }
            entry.count++;
            if (item.distance != null && (entry.distance == null || item.distance < entry.distance)) {
                entry.distance = item.distance;
                entry.angle = item.angle;
                entry.geometry = item.geometry;
                entry.role = item.role || entry.role;
                entry.protein = protein;
                entry.ligandWaterDistance = item.ligand_water_distance;
                entry.proteinWaterDistance = item.protein_water_distance;
            }
            atomIds.forEach(function (idx) {
                if (positions[idx] && entry.atomIds.indexOf(idx) === -1) entry.atomIds.push(idx);
            });
        });

        // For hydrophobic contacts, select the ligand atom physically closest to the residue petal
        var list = order.map(function (key) {
            var entry = merged[key];
            if ((entry.type === 'hydrophobic' || entry.type === 'contact') && entry.atomIds.length > 1) {
                var node = nodeByKey[entry.residueKey];
                if (node) {
                    var bestId = entry.atomIds[0];
                    var bestD = Infinity;
                    entry.atomIds.forEach(function (idx) {
                        var p = positions[idx];
                        if (!p) return;
                        var d = Math.hypot(p.x - node.x, p.y - node.y);
                        if (d < bestD) { bestD = d; bestId = idx; }
                    });
                    entry.primaryHydroAtom = bestId;
                }
            }
            return entry;
        });

        // Draw subtle hydrophobic lines underneath bold specific directional interactions
        list.sort(function (a, b) {
            var sa = SPECIFIC_TYPES[a.type] ? 1 : 0;
            var sb = SPECIFIC_TYPES[b.type] ? 1 : 0;
            return sa - sb;
        });
        return list;
    };

    /**
     * Resolve overlapping 2D distance pills against each other and against ligand atoms,
     * water nodes, and residue petals so labels stay crisp and legible.
     */
    LigandDiagram.prototype._resolveLabelCollisions = function (pills, obstacles) {
        if (!pills.length) return;
        for (var iter = 0; iter < 48; iter++) {
            var moved = false;
            // Pill vs pill repulsion
            for (var i = 0; i < pills.length; i++) {
                for (var j = i + 1; j < pills.length; j++) {
                    var a = pills[i], b = pills[j];
                    var minDx = (a.w + b.w) * 0.5 + 4;
                    var minDy = (a.h + b.h) * 0.5 + 3.5;
                    var dx = b.x - a.x, dy = b.y - a.y;
                    var ox = minDx - Math.abs(dx);
                    var oy = minDy - Math.abs(dy);
                    if (ox > 0 && oy > 0) {
                        if (ox < oy) {
                            var sx = dx >= 0 ? 1 : -1;
                            var pushX = ox * 0.52;
                            a.x -= sx * pushX; b.x += sx * pushX;
                        } else {
                            var sy = dy >= 0 ? 1 : -1;
                            var pushY = oy * 0.52;
                            a.y -= sy * pushY; b.y += sy * pushY;
                        }
                        moved = true;
                    }
                }
            }
            // Pill vs circular obstacle repulsion (ligand atoms, water badges, residue petals)
            for (var pIdx = 0; pIdx < pills.length; pIdx++) {
                var pill = pills[pIdx];
                var halfW = pill.w * 0.5 + 2;
                var halfH = pill.h * 0.5 + 2;
                for (var oIdx = 0; oIdx < obstacles.length; oIdx++) {
                    var ob = obstacles[oIdx];
                    var nearestX = Math.max(pill.x - halfW, Math.min(ob.x, pill.x + halfW));
                    var nearestY = Math.max(pill.y - halfH, Math.min(ob.y, pill.y + halfH));
                    var ddx = pill.x - ob.x;
                    var ddy = pill.y - ob.y;
                    var distToBox = Math.hypot(nearestX - ob.x, nearestY - ob.y);
                    if (distToBox < ob.r) {
                        var dirLen = Math.hypot(ddx, ddy) || 1;
                        var ux = ddx / dirLen, uy = ddy / dirLen;
                        var push = (ob.r - distToBox) * 0.65 + 0.8;
                        pill.x += ux * push;
                        pill.y += uy * push;
                        moved = true;
                    }
                }
                // Soft tether back toward ideal anchor so pills stay near their connector
                var driftX = pill.x - pill.anchorX;
                var driftY = pill.y - pill.anchorY;
                var drift = Math.hypot(driftX, driftY);
                if (drift > 28) {
                    pill.x = pill.anchorX + (driftX / drift) * 28;
                    pill.y = pill.anchorY + (driftY / drift) * 28;
                }
            }
            if (!moved) break;
        }
    };

    LigandDiagram.prototype._buildInteractionLayer = function (layout, labelGroup) {
        var group = svgEl('g', { class: 'lid-interaction-layer' });
        var self = this;
        var theme = this._themeObj();
        var positions = layout.positions;

        var nodeByKey = {};
        layout.nodes.forEach(function (n) { nodeByKey[n.residue.key] = n; });

        var aggregated = this._aggregateInteractions(positions, nodeByKey);

        var perResidue = {};
        aggregated.forEach(function (item) {
            perResidue[item.residueKey] = (perResidue[item.residueKey] || 0) + 1;
        });
        var drawnPerResidue = {};

        var pills = [];
        var obstacles = [];

        // Obstacle circles: ligand heavy atoms + residue petals
        layout.heavy.forEach(function (a) {
            var p = positions[a.idx];
            if (!p) return;
            var isHet = String(a.element).toUpperCase() !== 'C' || !!a.charge;
            obstacles.push({ x: p.x, y: p.y, r: isHet ? 16 : 10 });
        });
        layout.nodes.forEach(function (n) {
            obstacles.push({ x: n.x, y: n.y, r: RESIDUE_RADIUS + 8 });
        });

        aggregated.forEach(function (item, idxItem) {
            var key = item.residueKey;
            var protein = item.protein || {};
            var node = nodeByKey[key];
            if (!node) return;

            var style = self._interactionStyle(item.type);
            var total = perResidue[key];
            var ordinal = (drawnPerResidue[key] = (drawnPerResidue[key] || 0) + 1) - 1;
            var fanOffset = total > 1 ? (ordinal - (total - 1) / 2) * 10 : 0;

            var target = null;
            if (item.primaryHydroAtom != null && positions[item.primaryHydroAtom]) {
                target = positions[item.primaryHydroAtom];
            } else if (item.atomIds.length) {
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
            var startOffset = (node.residue.category === 'water' || node.residue.category === 'metal')
                ? 21 : RESIDUE_RADIUS * 1.28;
            var startX = node.x + ux * startOffset + px;
            var startY = node.y + uy * startOffset + py;
            var endOffset = (item.type === 'pi_stacking' || item.type === 'cation_pi') ? 4 : 12;
            var endX = target.x - ux * endOffset + px * 0.45;
            var endY = target.y - uy * endOffset + py * 0.45;

            var isBackboneHBond = item.type === 'hydrogen_bond' && (protein.atom === 'N' || protein.atom === 'O');
            var isLigandDonor = item.role === 'ligand_donor';

            var waterPoint = null;
            if (style.viaWater && item.water) {
                var perpSign = (ordinal % 2 === 0 ? 1 : -1);
                var wOff = Math.min(16, len * 0.14) * perpSign;
                waterPoint = {
                    x: (startX + endX) * 0.5 - uy * wOff,
                    y: (startY + endY) * 0.5 + ux * wOff
                };
                obstacles.push({ x: waterPoint.x, y: waterPoint.y, r: 17 });
            }

            var midCtrl = null;
            var pathD = null;
            var elem;
            var hitElem;
            var dashValue = style.dash;
            if (item.type === 'hydrogen_bond') {
                // Maestro convention: solid purple = backbone H-bond, dashed purple = sidechain H-bond
                dashValue = isBackboneHBond ? '0' : '5 3';
            }

            if (waterPoint) {
                pathD = 'M ' + startX.toFixed(2) + ' ' + startY.toFixed(2)
                    + ' L ' + waterPoint.x.toFixed(2) + ' ' + waterPoint.y.toFixed(2)
                    + ' L ' + endX.toFixed(2) + ' ' + endY.toFixed(2);
                elem = svgEl('path', { d: pathD, fill: 'none' });
                hitElem = svgEl('path', { d: pathD, class: 'lid-interaction-hit' });
            } else if (style.curved) {
                var curveSign = (ordinal % 2 === 0 ? 1 : -1) * (total > 1 ? 15 : 10);
                var mx = (startX + endX) / 2 - uy * curveSign;
                var my = (startY + endY) / 2 + ux * curveSign;
                midCtrl = { x: mx, y: my };
                // Point arrow from Donor -> Acceptor
                var pStartX = isLigandDonor ? endX : startX;
                var pStartY = isLigandDonor ? endY : startY;
                var pEndX = isLigandDonor ? startX : endX;
                var pEndY = isLigandDonor ? startY : endY;
                pathD = 'M ' + pStartX.toFixed(2) + ' ' + pStartY.toFixed(2)
                    + ' Q ' + mx.toFixed(2) + ' ' + my.toFixed(2)
                    + ' ' + pEndX.toFixed(2) + ' ' + pEndY.toFixed(2);
                elem = svgEl('path', { d: pathD, fill: 'none' });
                hitElem = svgEl('path', { d: pathD, class: 'lid-interaction-hit' });
            } else {
                pathD = 'M ' + startX.toFixed(2) + ' ' + startY.toFixed(2)
                    + ' L ' + endX.toFixed(2) + ' ' + endY.toFixed(2);
                elem = svgEl('path', { d: pathD, fill: 'none' });
                hitElem = svgEl('path', { d: pathD, class: 'lid-interaction-hit' });
            }

            var intId = 'int-' + idxItem;
            var strokePaint = style.gradient ? ('url(#' + self._id('salt-bridge-grad') + ')') : style.color;
            var atomIdsStr = item.atomIds.join(',');
            var resLabel = (protein.resname || '') + ' ' + (protein.chain || '') + (protein.resnum != null ? protein.resnum : '');

            var sharedAttrs = [
                ['data-int-id', intId],
                ['data-residue-key', key],
                ['data-chain', protein.chain || ''],
                ['data-resi', protein.resnum != null ? protein.resnum : ''],
                ['data-type', item.type],
                ['data-label', style.label],
                ['data-res', resLabel],
                ['data-prot-atom', protein.atom || ''],
                ['data-role', item.role || ''],
                ['data-backbone', isBackboneHBond ? '1' : '0'],
                ['data-dist', item.distance != null ? Number(item.distance).toFixed(2) : ''],
                ['data-lig-water-dist', item.ligandWaterDistance != null ? Number(item.ligandWaterDistance).toFixed(2) : ''],
                ['data-prot-water-dist', item.proteinWaterDistance != null ? Number(item.proteinWaterDistance).toFixed(2) : ''],
                ['data-angle', item.angle != null ? Math.round(item.angle) : ''],
                ['data-geometry', item.geometry || ''],
                ['data-count', item.count || 1],
                ['data-ligand-atoms', atomIdsStr]
            ];

            elem.setAttribute('stroke', strokePaint);
            elem.setAttribute('stroke-width', String(style.width));
            if (dashValue && dashValue !== '0') elem.setAttribute('stroke-dasharray', dashValue);
            elem.setAttribute('stroke-linecap', 'round');
            elem.setAttribute('class', 'lid-interaction lid-interaction-' + item.type);
            sharedAttrs.forEach(function (pair) {
                elem.setAttribute(pair[0], String(pair[1]));
                hitElem.setAttribute(pair[0], String(pair[1]));
            });

            if (style.directional) {
                elem.setAttribute('marker-end', 'url(#' + self._id('arrow-' + item.type) + ')');
            }

            group.appendChild(elem);
            group.appendChild(hitElem);

            // Maestro aromatic π–π centroid ring markers
            if (style.piSymbol) {
                [[startX, startY], [endX, endY]].forEach(function (pt) {
                    group.appendChild(svgEl('circle', {
                        cx: pt[0].toFixed(2), cy: pt[1].toFixed(2), r: '4.5',
                        fill: theme.bg, stroke: style.color, 'stroke-width': '1.7',
                        class: 'lid-pi-ring'
                    }));
                });
            }

            // Maestro π–cation (+) badge at midpoint
            if (style.cationSymbol) {
                var cxm = (startX + endX) / 2, cym = (startY + endY) / 2;
                group.appendChild(svgEl('circle', {
                    cx: cxm.toFixed(2), cy: cym.toFixed(2), r: '6.8',
                    fill: theme.bg, stroke: style.color, 'stroke-width': '1.6'
                }));
                group.appendChild(textNode('text', {
                    x: cxm.toFixed(2), y: (cym + 3.2).toFixed(2),
                    fill: style.color, class: 'lid-cation-plus'
                }, '+'));
                obstacles.push({ x: cxm, y: cym, r: 10 });
            }

            // Metal coordination terminal dot
            if (style.metalDot) {
                group.appendChild(svgEl('circle', {
                    cx: endX.toFixed(2), cy: endY.toFixed(2), r: '3.8',
                    fill: style.color
                }));
            }

            // Water bridge H₂O node
            if (waterPoint) {
                group.appendChild(svgEl('circle', {
                    cx: waterPoint.x.toFixed(2), cy: waterPoint.y.toFixed(2), r: '12',
                    fill: theme.waterFill, stroke: theme.waterStroke, 'stroke-width': '1.6',
                    class: 'lid-water-node'
                }));
                group.appendChild(textNode('text', {
                    x: waterPoint.x.toFixed(2), y: (waterPoint.y + 3.1).toFixed(2),
                    fill: theme.waterText,
                    class: 'lid-water-label'
                }, 'H₂O'));
            }

            // Queue distance pill(s) for collision-free placement
            if (self.showDistances && labelGroup) {
                if (waterPoint) {
                    if (item.ligandWaterDistance != null) {
                        var lwx = (waterPoint.x + endX) * 0.5;
                        var lwy = (waterPoint.y + endY) * 0.5;
                        pills.push({
                            intId: intId, residueKey: key, color: style.color,
                            text: Number(item.ligandWaterDistance).toFixed(1) + ' Å',
                            x: lwx, y: lwy, anchorX: lwx, anchorY: lwy, w: 30, h: 13
                        });
                    }
                    if (item.proteinWaterDistance != null) {
                        var pwx = (startX + waterPoint.x) * 0.5;
                        var pwy = (startY + waterPoint.y) * 0.5;
                        pills.push({
                            intId: intId, residueKey: key, color: style.color,
                            text: Number(item.proteinWaterDistance).toFixed(1) + ' Å',
                            x: pwx, y: pwy, anchorX: pwx, anchorY: pwy, w: 30, h: 13
                        });
                    }
                } else if (item.distance != null) {
                    var lx, ly;
                    if (midCtrl) {
                        lx = 0.25 * startX + 0.5 * midCtrl.x + 0.25 * endX;
                        ly = 0.25 * startY + 0.5 * midCtrl.y + 0.25 * endY;
                    } else {
                        var frac = style.subtle ? 0.36 : 0.48;
                        lx = startX + (endX - startX) * frac;
                        ly = startY + (endY - startY) * frac;
                    }
                    pills.push({
                        intId: intId, residueKey: key, color: style.color,
                        text: Number(item.distance).toFixed(1) + ' Å',
                        x: lx, y: ly, anchorX: lx, anchorY: ly, w: 30, h: 13,
                        subtle: !!style.subtle
                    });
                }
            }
        });

        // Resolve all distance-pill overlaps before appending them to labelGroup
        if (pills.length && labelGroup) {
            this._resolveLabelCollisions(pills, obstacles);
            pills.forEach(function (pill) {
                var g = svgEl('g', {
                    class: 'lid-distance-group',
                    'data-int-id': pill.intId,
                    'data-residue-key': pill.residueKey
                });
                var drift = Math.hypot(pill.x - pill.anchorX, pill.y - pill.anchorY);
                if (drift > 11) {
                    g.appendChild(svgEl('line', {
                        x1: pill.anchorX.toFixed(2), y1: pill.anchorY.toFixed(2),
                        x2: pill.x.toFixed(2), y2: pill.y.toFixed(2),
                        stroke: pill.color, 'stroke-width': '0.8', opacity: '0.45',
                        'stroke-dasharray': '2 2'
                    }));
                }
                g.appendChild(svgEl('rect', {
                    x: (pill.x - pill.w / 2).toFixed(2),
                    y: (pill.y - pill.h / 2).toFixed(2),
                    width: pill.w, height: pill.h, rx: '3.5',
                    fill: theme.distBg,
                    stroke: theme.distBorder,
                    'stroke-width': '0.9',
                    opacity: pill.subtle ? '0.9' : '0.98',
                    class: 'lid-distance-pill'
                }));
                g.appendChild(textNode('text', {
                    x: pill.x.toFixed(2), y: (pill.y + 2.8).toFixed(2),
                    class: 'lid-distance-label',
                    fill: pill.color
                }, pill.text));
                labelGroup.appendChild(g);
            });
        }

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
        var tipW = this._tooltip.offsetWidth || 180;
        var tipH = this._tooltip.offsetHeight || 68;
        var x = event.clientX - rect.left + 14;
        var y = event.clientY - rect.top - 12;
        if (x + tipW > rect.width - 8) x = Math.max(8, event.clientX - rect.left - tipW - 12);
        if (y + tipH > rect.height - 8) y = Math.max(8, rect.height - tipH - 8);
        if (y < 8) y = 8;
        this._tooltip.style.left = x + 'px';
        this._tooltip.style.top = y + 'px';
    };

    LigandDiagram.prototype._hideTooltip = function () {
        if (this._tooltip) this._tooltip.hidden = true;
    };

    LigandDiagram.prototype._setAtomSpotlights = function (atomIds) {
        if (!this._svg) return;
        var map = {};
        (atomIds || []).forEach(function (id) {
            if (id !== '' && id != null) map[String(id)] = true;
        });
        var spots = this._svg.querySelectorAll('.lid-atom-spot');
        Array.prototype.forEach.call(spots, function (el) {
            el.classList.toggle('is-highlighted', !!map[el.getAttribute('data-atom-spot')]);
        });
    };

    LigandDiagram.prototype._setHoverFocus = function (opts) {
        if (!this._svg) return;
        if (!opts) {
            this._svg.classList.remove('has-hover-focus');
            Array.prototype.forEach.call(this._svg.querySelectorAll('.is-hover-active'), function (n) { n.classList.remove('is-hover-active'); });
            Array.prototype.forEach.call(this._svg.querySelectorAll('.lid-interaction.is-highlighted, .lid-distance-group.is-highlighted'), function (n) {
                n.classList.remove('is-highlighted');
            });
            this._setAtomSpotlights([]);
            return;
        }
        this._svg.classList.add('has-hover-focus');
        var rKey = opts.residueKey || null;
        var intId = opts.intId || null;
        Array.prototype.forEach.call(this._svg.querySelectorAll('.lid-residue'), function (n) {
            n.classList.toggle('is-hover-active', !!rKey && n.getAttribute('data-residue-key') === rKey);
        });
        Array.prototype.forEach.call(this._svg.querySelectorAll('.lid-interaction'), function (n) {
            var match = intId
                ? n.getAttribute('data-int-id') === intId
                : (!!rKey && n.getAttribute('data-residue-key') === rKey);
            n.classList.toggle('is-highlighted', match);
        });
        Array.prototype.forEach.call(this._svg.querySelectorAll('.lid-distance-group'), function (n) {
            var match = intId
                ? n.getAttribute('data-int-id') === intId
                : (!!rKey && n.getAttribute('data-residue-key') === rKey);
            n.classList.toggle('is-highlighted', match);
        });
        this._setAtomSpotlights(opts.atomIds || []);
    };

    LigandDiagram.prototype._attachInteractionHandlers = function () {
        var self = this;
        if (!this._svg) return;

        this._svg.addEventListener('click', function (event) {
            var resTarget = event.target.closest ? event.target.closest('.lid-residue') : null;
            if (resTarget) {
                var key = resTarget.getAttribute('data-residue-key');
                self.selectedResidue = self.selectedResidue === key ? null : key;
                self.render();
                if (typeof self.options.onResidueClick === 'function') {
                    self.options.onResidueClick({
                        key: key,
                        chain: resTarget.getAttribute('data-chain'),
                        resi: parseInt(resTarget.getAttribute('data-resi'), 10)
                    });
                }
                return;
            }
            var intTarget = event.target.closest ? event.target.closest('.lid-interaction, .lid-interaction-hit') : null;
            if (intTarget) {
                var iKey = intTarget.getAttribute('data-residue-key');
                var iChain = intTarget.getAttribute('data-chain');
                var iResi = parseInt(intTarget.getAttribute('data-resi'), 10);
                self.selectedResidue = iKey;
                self.render();
                if (typeof self.options.onResidueClick === 'function' && iChain && !isNaN(iResi)) {
                    self.options.onResidueClick({ key: iKey, chain: iChain, resi: iResi });
                }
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
                var rawAtoms = (resTarget.getAttribute('data-ligand-atoms') || '').split(',').filter(Boolean);
                self._setHoverFocus({ residueKey: rKey, atomIds: rawAtoms });
                var lines = [
                    resTarget.getAttribute('data-resname') + ' ' + (resTarget.getAttribute('data-chain') || '') + resTarget.getAttribute('data-resi'),
                    resTarget.getAttribute('data-category') || '',
                    resTarget.getAttribute('data-types') || ''
                ];
                if (resTarget.getAttribute('data-dist')) lines.push('Closest approach: ' + resTarget.getAttribute('data-dist') + ' Å');
                lines.push('Click to focus in 3D · Drag to reposition');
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
            var intTarget = event.target.closest ? event.target.closest('.lid-interaction, .lid-interaction-hit') : null;
            if (intTarget) {
                var intId = intTarget.getAttribute('data-int-id');
                var iResKey = intTarget.getAttribute('data-residue-key');
                var iAtoms = (intTarget.getAttribute('data-ligand-atoms') || '').split(',').filter(Boolean);
                self._setHoverFocus({ residueKey: iResKey, intId: intId, atomIds: iAtoms });

                var iType = intTarget.getAttribute('data-type');
                var iLabel = intTarget.getAttribute('data-label') || 'Interaction';
                var iRes = intTarget.getAttribute('data-res') || '';
                var pAtom = intTarget.getAttribute('data-prot-atom') || '';
                var role = intTarget.getAttribute('data-role') || '';
                var isBB = intTarget.getAttribute('data-backbone') === '1';

                var title = iLabel + (iType === 'hydrogen_bond' ? (isBB ? ' (backbone)' : ' (sidechain)') : '') + ' · ' + iRes;
                var iLines = [title];
                if (pAtom && pAtom !== 'ring_centroid' && pAtom !== 'charge_centre') {
                    var dirNote = role === 'ligand_donor' ? 'Ligand (donor) → ' + iRes + '.' + pAtom
                        : role === 'protein_donor' ? (iRes + '.' + pAtom + ' (donor) → Ligand')
                        : ('Protein atom: ' + pAtom);
                    iLines.push(dirNote);
                }
                if (iType === 'water_bridge') {
                    var lw = intTarget.getAttribute('data-lig-water-dist');
                    var pw = intTarget.getAttribute('data-prot-water-dist');
                    if (lw) iLines.push('Ligand ↔ H₂O: ' + lw + ' Å');
                    if (pw) iLines.push('H₂O ↔ ' + iRes + ': ' + pw + ' Å');
                } else if (intTarget.getAttribute('data-dist')) {
                    iLines.push('Distance: ' + intTarget.getAttribute('data-dist') + ' Å');
                }
                if (intTarget.getAttribute('data-angle')) iLines.push('Angle: ' + intTarget.getAttribute('data-angle') + '°');
                if (intTarget.getAttribute('data-geometry')) iLines.push('Geometry: ' + intTarget.getAttribute('data-geometry'));
                var cnt = parseInt(intTarget.getAttribute('data-count'), 10) || 1;
                if (cnt > 1) iLines.push(cnt + ' atom contacts');
                self._showTooltip(event, iLines);

                if (typeof self.options.onResidueHover === 'function') {
                    var c = intTarget.getAttribute('data-chain');
                    var r = parseInt(intTarget.getAttribute('data-resi'), 10);
                    if (c && !isNaN(r)) self.options.onResidueHover({ key: iResKey, chain: c, resi: r });
                }
                return;
            }
            var atomTarget = event.target.closest ? event.target.closest('.lid-atom-hit') : null;
            if (atomTarget) {
                var aIdx = atomTarget.getAttribute('data-atom-idx');
                self._setAtomSpotlights([aIdx]);
                var el = atomTarget.getAttribute('data-element') || 'C';
                var hc = parseInt(atomTarget.getAttribute('data-hcount'), 10) || 0;
                var chg = parseInt(atomTarget.getAttribute('data-charge'), 10) || 0;
                var arom = atomTarget.getAttribute('data-aromatic') === '1';
                var expPct = atomTarget.getAttribute('data-exposed');
                var sasa = atomTarget.getAttribute('data-sasa');
                var formula = el + (hc === 1 ? 'H' : (hc > 1 ? 'H' + toSubscript(hc) : ''));
                var aLines = ['Ligand atom ' + formula + ' (#' + aIdx + ')'];
                if (arom) aLines.push('Aromatic ring atom');
                if (chg) aLines.push('Formal charge: ' + (chg > 0 ? '+' + chg : chg));
                if (expPct !== '') aLines.push('Solvent exposed: ' + expPct + '%' + (sasa ? ' (' + sasa + ' Å²)' : ''));
                self._showTooltip(event, aLines);
            }
        });

        this._svg.addEventListener('mouseout', function (event) {
            var related = event.relatedTarget;
            if (related && self._svg.contains(related)) {
                var stillHot = related.closest && related.closest('.lid-residue, .lid-interaction, .lid-interaction-hit, .lid-atom-hit');
                if (stillHot) return;
            }
            self._setHoverFocus(null);
            self._hideTooltip();
            if (typeof self.options.onResidueHoverEnd === 'function') {
                self.options.onResidueHoverEnd();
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
            try { self._svg.setPointerCapture(event.pointerId); } catch (e) {}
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
                self._setHoverFocus(null);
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
        // Strip interactive-only invisible hit targets & spotlights from exported vector art
        Array.prototype.forEach.call(clone.querySelectorAll('.lid-interaction-hit, .lid-atom-hit, .lid-atom-spot'), function (el) {
            if (el.parentNode) el.parentNode.removeChild(el);
        });
        var style = document.createElementNS(SVG_NS, 'style');
        style.textContent = [
            '.lid-svg{background:' + theme.bg + ';}',
            '.lid-bond{stroke-width:2.05;stroke-linecap:round;stroke-linejoin:round;}',
            '.lid-bond-secondary{stroke-width:1.65;stroke-linecap:round;}',
            '.lid-bond-aromatic{stroke-dasharray:4.5 3;}',
            '.lid-atom-label{font:700 12px system-ui,-apple-system,sans-serif;text-anchor:middle;}',
            '.lid-atom-charge{font:700 9.5px system-ui,-apple-system,sans-serif;text-anchor:middle;}',
            '.lid-residue-name{font:700 10.5px system-ui,-apple-system,sans-serif;text-anchor:middle;}',
            '.lid-residue-num{font:600 8.8px ui-monospace,monospace;text-anchor:middle;}',
            '.lid-distance-label{font:700 8.2px ui-monospace,monospace;text-anchor:middle;}',
            '.lid-cation-plus{font:700 10px system-ui,sans-serif;text-anchor:middle;}',
            '.lid-water-label{font:700 8.5px system-ui,sans-serif;text-anchor:middle;}',
            '.lid-interaction-hydrophobic{opacity:0.65;}'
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
        var factor = scale || 3;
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
