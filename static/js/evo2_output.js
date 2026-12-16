/*
 * Evo 2 job output view (templates/partials/_evo2_overview.html + _evo2_sequence.html).
 *
 * Reads the payload from <script id="evo2-data" type="application/json">, built by
 * phonos_app/helpers/evo2_view.py: job_id, seed, generated, probs (aligned with
 * generated bases), optional token_ms, and default_gc_window.
 */
(function (global) {
    'use strict';

    var MAX_GROUPS = 6;   // at most 60 bases per row
    var GROUP = 10;       // bases per spaced group
    var BIN_EDGES = [0.3, 0.5, 0.8];
    var PREVIEW_MAX = 360;
    var PREVIEW_SEED_TAIL = 120;
    var PREVIEW_GEN_HEAD = 240;

    var COMP = { A: 'T', T: 'A', U: 'A', C: 'G', G: 'C', N: 'N' };
    var CODON = {
        TTT: 'F', TTC: 'F', TTA: 'L', TTG: 'L', CTT: 'L', CTC: 'L', CTA: 'L', CTG: 'L',
        ATT: 'I', ATC: 'I', ATA: 'I', ATG: 'M', GTT: 'V', GTC: 'V', GTA: 'V', GTG: 'V',
        TCT: 'S', TCC: 'S', TCA: 'S', TCG: 'S', CCT: 'P', CCC: 'P', CCA: 'P', CCG: 'P',
        ACT: 'T', ACC: 'T', ACA: 'T', ACG: 'T', GCT: 'A', GCC: 'A', GCA: 'A', GCG: 'A',
        TAT: 'Y', TAC: 'Y', TAA: '*', TAG: '*', CAT: 'H', CAC: 'H', CAA: 'Q', CAG: 'Q',
        AAT: 'N', AAC: 'N', AAA: 'K', AAG: 'K', GAT: 'D', GAC: 'D', GAA: 'E', GAG: 'E',
        TGT: 'C', TGC: 'C', TGA: '*', TGG: 'W', CGT: 'R', CGC: 'R', CGA: 'R', CGG: 'R',
        AGT: 'S', AGC: 'S', AGA: 'R', AGG: 'R', GGT: 'G', GGC: 'G', GGA: 'G', GGG: 'G'
    };

    function tr(key, fallback, params) {
        var i18n = global.i18n;
        if (i18n && typeof i18n.t === 'function') {
            var full = 'viewOutput.evo2.' + key;
            var value = i18n.t(full, params || {});
            if (value && value !== full) return value;
        }
        return String(fallback).replace(/\{(\w+)\}/g, function (m, k) {
            return params && Object.prototype.hasOwnProperty.call(params, k) ? params[k] : m;
        });
    }

    function el(tag, className, text) {
        var node = document.createElement(tag);
        if (className) node.className = className;
        if (text !== undefined && text !== null) node.textContent = text;
        return node;
    }

    function bin(p) {
        if (p < BIN_EDGES[0]) return 0;
        if (p < BIN_EDGES[1]) return 1;
        if (p < BIN_EDGES[2]) return 2;
        return 3;
    }

    function revComp(seq) {
        var out = new Array(seq.length);
        for (var i = 0; i < seq.length; i++) {
            var c = seq[seq.length - 1 - i];
            out[i] = COMP[c] || 'N';
        }
        return out.join('');
    }

    function toRna(seq) {
        return seq.replace(/T/g, 'U');
    }

    function translate(dna, frame) {
        var out = [];
        for (var i = frame; i + 3 <= dna.length; i += 3) {
            out.push(CODON[dna.slice(i, i + 3)] || 'X');
        }
        return out.join('');
    }

    function cssVar(name, fallback) {
        var node = document.querySelector('.evo2-view') || document.documentElement;
        var v = getComputedStyle(node).getPropertyValue(name).trim();
        return v || fallback;
    }

    function ntClass(base) {
        return (base === 'A' || base === 'C' || base === 'G' || base === 'T' || base === 'U')
            ? 'evo2-nt-text-' + base : 'evo2-nt-text-N';
    }

    var Evo2View = {
        data: null,
        full: '',
        strand: 'dna',
        colorMode: 'base',
        previewScope: 'full',
        gcWindow: 10,
        selected: null,
        row: GROUP * MAX_GROUPS,
        matches: [],
        matchIndex: -1,
        _motifLen: 0,
        _framesRendered: false,
        chart: null,
        gcChart: null,
        latencyChart: null,

        init: function () {
            var node = document.getElementById('evo2-data');
            if (!node) return;
            try { this.data = JSON.parse(node.textContent); } catch (e) { return; }
            this.data.seed = String(this.data.seed || '');
            this.data.generated = String(this.data.generated || '');
            this.data.probs = Array.isArray(this.data.probs) ? this.data.probs : [];
            this.data.token_ms = Array.isArray(this.data.token_ms) ? this.data.token_ms : [];
            this.full = this.data.seed + this.data.generated;
            this.colorMode = this.data.probs.length ? 'prob' : 'base';
            this.previewScope = this.data.seed.length ? 'full' : 'generated';
            this.gcWindow = Number(this.data.default_gc_window) || (this.full.length < 30 ? 5 : (this.full.length < 150 ? 10 : 20));

            this.renderPreview();
            this.renderSequence();
            this.setColorMode(this.colorMode);
            this.renderStrip();
            this.renderChart();
            this.renderGcChart(this.gcWindow);
            this.renderLatencyChart();
            this.bindToolbar();
            this.bindPreview();
            this.bindGcWindow();
            this.bindJumps();
            this.bindFrames();
            this.clearInfo();
        },

        onTabChange: function (tabId) {
            if (tabId !== 'sequence') return;
            var self = this;
            requestAnimationFrame(function () {
                var host = document.getElementById('evo2-seq');
                if (host) {
                    var row = self.fitRow(host);
                    if (row !== self.row) {
                        self.row = row;
                        self.layoutRows(host);
                    }
                }
                if (self._drawStrip) self._drawStrip();
            });
        },

        /* ---- strand & position helpers ------------------------------- */

        displaySeq: function () {
            if (this.strand === 'rc') return revComp(this.full);
            if (this.strand === 'rna') return toRna(this.full);
            return this.full;
        },

        // Map 1-based position in the active strand back to 1-based forward position.
        forwardPos: function (pos) {
            return this.strand === 'rc' ? (this.full.length - pos + 1) : pos;
        },

        probAtForward: function (fwdPos) {
            var i = fwdPos - this.data.seed.length - 1;
            return i >= 0 && i < this.data.probs.length ? this.data.probs[i] : null;
        },

        isSeedForward: function (fwdPos) {
            return fwdPos <= this.data.seed.length;
        },

        probAt: function (pos) {
            return this.probAtForward(this.forwardPos(pos));
        },

        isSeed: function (pos) {
            return this.isSeedForward(this.forwardPos(pos));
        },

        /* ---- inline overview preview --------------------------------- */

        renderPreview: function () {
            var host = document.getElementById('evo2-preview-seq');
            if (!host) return;
            var note = document.getElementById('evo2-preview-note');
            var seed = this.data.seed;
            var gen = this.data.generated;
            var scope = this.previewScope;
            var hasProbs = this.data.probs.length > 0;
            var colorMode = (hasProbs && scope !== 'rc') ? 'prob' : 'base';
            host.dataset.color = colorMode;

            var wrap = el('div', 'evo2-preview-chunk');
            var self = this;

            function makeBase(ch, fwdPos, isSeedBase) {
                var span = el('span', 'evo2-pb ' + ntClass(ch) + (isSeedBase ? ' is-seed' : ''), ch);
                if (!isSeedBase && colorMode === 'prob') {
                    var p = self.probAtForward(fwdPos);
                    if (p !== null) span.classList.add('evo2-bin-' + bin(p));
                }
                if (fwdPos !== null) {
                    span.dataset.pos = fwdPos;
                    var pVal = isSeedBase ? null : self.probAtForward(fwdPos);
                    span.title = 'pos ' + fwdPos + ' · ' + ch
                        + (isSeedBase ? ' (seed)' : (pVal !== null ? ' · ' + (pVal * 100).toFixed(1) + '%' : ' (generated)'));
                }
                return span;
            }

            var truncatedMsg = '';
            if (scope === 'rc') {
                var rc = revComp(this.full);
                var showRc = rc.length > PREVIEW_MAX ? rc.slice(0, PREVIEW_MAX) : rc;
                for (var r = 0; r < showRc.length; r++) {
                    var origPos = this.full.length - r;
                    wrap.appendChild(makeBase(showRc[r], origPos, this.isSeedForward(origPos)));
                    if (seed.length && r === gen.length - 1 && r < showRc.length - 1) {
                        var jRc = el('span', 'evo2-preview-junction');
                        jRc.title = 'Generated → seed boundary';
                        wrap.appendChild(jRc);
                    }
                }
                if (rc.length > PREVIEW_MAX) {
                    wrap.appendChild(el('span', 'evo2-preview-ellipsis', '+' + (rc.length - PREVIEW_MAX) + ' bp'));
                    truncatedMsg = 'Showing first ' + PREVIEW_MAX + ' of ' + rc.length + ' bp (reverse complement)';
                }
            } else if (scope === 'generated') {
                var showGen = gen.length > PREVIEW_MAX ? gen.slice(0, PREVIEW_MAX) : gen;
                for (var g = 0; g < showGen.length; g++) {
                    wrap.appendChild(makeBase(showGen[g], seed.length + g + 1, false));
                }
                if (gen.length > PREVIEW_MAX) {
                    wrap.appendChild(el('span', 'evo2-preview-ellipsis', '+' + (gen.length - PREVIEW_MAX) + ' bp'));
                    truncatedMsg = 'Showing first ' + PREVIEW_MAX + ' of ' + gen.length + ' generated bp';
                }
            } else {
                var sStart = 0;
                var gEnd = gen.length;
                if (this.full.length > PREVIEW_MAX) {
                    sStart = Math.max(0, seed.length - PREVIEW_SEED_TAIL);
                    gEnd = Math.min(gen.length, PREVIEW_GEN_HEAD);
                }
                if (sStart > 0) {
                    wrap.appendChild(el('span', 'evo2-preview-ellipsis', '…' + sStart + ' bp'));
                }
                for (var si = sStart; si < seed.length; si++) {
                    wrap.appendChild(makeBase(seed[si], si + 1, true));
                }
                if (seed.length > 0 && gEnd > 0) {
                    var junc = el('span', 'evo2-preview-junction');
                    junc.title = 'Seed ends (pos ' + seed.length + ') · generated starts (pos ' + (seed.length + 1) + ')';
                    wrap.appendChild(junc);
                }
                for (var gi = 0; gi < gEnd; gi++) {
                    wrap.appendChild(makeBase(gen[gi], seed.length + gi + 1, false));
                }
                if (gEnd < gen.length) {
                    wrap.appendChild(el('span', 'evo2-preview-ellipsis', '+' + (gen.length - gEnd) + ' bp'));
                }
                if (sStart > 0 || gEnd < gen.length) {
                    truncatedMsg = 'Showing junction window · open Inspect for all ' + this.full.length + ' bp';
                }
            }

            host.replaceChildren(wrap);
            if (note) note.textContent = truncatedMsg || 'Click any base to inspect in full view.';
            this._syncPreviewLegend(colorMode);
        },

        _syncPreviewLegend: function (colorMode) {
            var legend = document.getElementById('evo2-preview-legend');
            if (!legend) return;
            legend.replaceChildren();
            if (this.data.seed.length) {
                var sItem = el('span');
                sItem.appendChild(el('i', 'evo2-swatch evo2-seed-swatch'));
                sItem.appendChild(document.createTextNode(tr('seed', 'Seed')));
                legend.appendChild(sItem);
            }
            if (colorMode === 'prob') {
                [['0', '<30%'], ['1', '30–50%'], ['2', '50–80%'], ['3', '≥80%']].forEach(function (pair) {
                    var item = el('span');
                    item.appendChild(el('i', 'evo2-swatch evo2-bin-' + pair[0]));
                    item.appendChild(document.createTextNode(pair[1]));
                    legend.appendChild(item);
                });
            } else {
                ['A', 'C', 'G', 'T'].forEach(function (b) {
                    var item = el('span');
                    item.appendChild(el('b', 'evo2-nt-text-' + b, b));
                    legend.appendChild(item);
                });
            }
        },

        bindPreview: function () {
            var self = this;
            document.querySelectorAll('#evo2-overview [data-preview-scope]').forEach(function (btn) {
                btn.addEventListener('click', function () {
                    self.previewScope = btn.dataset.previewScope;
                    document.querySelectorAll('#evo2-overview [data-preview-scope]').forEach(function (b) {
                        b.setAttribute('aria-checked', String(b === btn));
                    });
                    self.renderPreview();
                });
            });
            var host = document.getElementById('evo2-preview-seq');
            if (host) {
                host.addEventListener('click', function (e) {
                    var t = e.target.closest('.evo2-pb');
                    if (t && t.dataset.pos) self.goTo(+t.dataset.pos);
                });
            }
        },

        /* ---- sequence grid ------------------------------------------- */

        fitRow: function (host) {
            var width = host.clientWidth;
            if (!width) return this.row;
            var probe = el('div', 'evo2-row');
            probe.style.visibility = 'hidden';
            var digits = Math.max(4, String(this.full.length).length);
            var pad = new Array(digits + 1).join('0');
            var posEl = el('span', 'evo2-row-pos', pad);
            var basesEl = el('span', 'evo2-row-bases');
            var groupEl = el('span', 'evo2-group');
            for (var i = 0; i < GROUP; i++) groupEl.appendChild(el('span', 'evo2-b', 'A'));
            basesEl.appendChild(groupEl);
            var endEl = el('span', 'evo2-row-end', pad);
            probe.appendChild(posEl);
            probe.appendChild(basesEl);
            probe.appendChild(endEl);
            host.appendChild(probe);

            var groupW = groupEl.getBoundingClientRect().width;
            var rowGap = parseFloat(getComputedStyle(probe).columnGap) || 0;
            var fixed = posEl.getBoundingClientRect().width + endEl.getBoundingClientRect().width + 2 * rowGap;
            var gap = parseFloat(getComputedStyle(basesEl).columnGap) || 0;
            var style = getComputedStyle(host);
            var inner = width - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight);
            probe.remove();
            if (!groupW) return this.row;
            var groups = Math.floor((inner - fixed + gap) / (groupW + gap));
            return GROUP * Math.max(1, Math.min(MAX_GROUPS, groups));
        },

        layoutRows: function (host) {
            var frag = document.createDocumentFragment();
            var seq = this.displaySeq();
            var seedLen = this.data.seed.length;
            var genLen = this.data.generated.length;
            var digits = Math.max(4, String(seq.length).length) + 1;

            for (var start = 0; start < seq.length; start += this.row) {
                var row = el('div', 'evo2-row');
                var label = el('span', 'evo2-row-pos', String(start + 1));
                label.style.width = digits + 'ch';
                row.appendChild(label);

                var bases = el('span', 'evo2-row-bases');
                var rowEnd = Math.min(start + this.row, seq.length);
                for (var g = start; g < rowEnd; g += GROUP) {
                    var group = el('span', 'evo2-group');
                    var gEnd = Math.min(g + GROUP, seq.length);
                    for (var i = g; i < gEnd; i++) {
                        var pos = i + 1;
                        var base = seq[i];
                        var cls = 'evo2-b ' + ntClass(base);
                        if (this.isSeed(pos)) {
                            cls += ' is-seed';
                        } else {
                            var p = this.probAt(pos);
                            if (p !== null) cls += ' evo2-bin-' + bin(p);
                        }
                        if (seedLen > 0 && this.strand !== 'rc' && pos === seedLen + 1 && i > g) {
                            var jL = el('span', 'evo2-seq-junction');
                            jL.title = 'Seed ends (pos ' + seedLen + ') · generated starts (pos ' + pos + ')';
                            group.appendChild(jL);
                        }
                        var b = el('span', cls, base);
                        b.dataset.pos = pos;
                        group.appendChild(b);
                        if (seedLen > 0 && this.strand === 'rc' && pos === genLen && i + 1 < gEnd) {
                            var jR = el('span', 'evo2-seq-junction');
                            jR.title = 'Generated ends · seed starts (reverse complement)';
                            group.appendChild(jR);
                        }
                    }
                    if (seedLen > 0 && this.strand !== 'rc' && g === seedLen && g > start) {
                        var jGapL = el('span', 'evo2-seq-junction is-gap');
                        jGapL.title = 'Seed ends (pos ' + seedLen + ') · generated starts (pos ' + (seedLen + 1) + ')';
                        bases.appendChild(jGapL);
                    }
                    bases.appendChild(group);
                    if (seedLen > 0 && this.strand === 'rc' && gEnd === genLen && gEnd < rowEnd) {
                        var jGapR = el('span', 'evo2-seq-junction is-gap');
                        jGapR.title = 'Generated ends · seed starts (reverse complement)';
                        bases.appendChild(jGapR);
                    }
                }
                row.appendChild(bases);

                var end = el('span', 'evo2-row-end', String(rowEnd));
                end.style.width = digits + 'ch';
                row.appendChild(end);
                frag.appendChild(row);
            }
            host.replaceChildren(frag);

            var self = this;
            this.matches.forEach(function (mStart) {
                for (var j = 0; j < self._motifLen; j++) {
                    var node = self.baseEl(mStart + j);
                    if (node) node.classList.add('is-match');
                }
            });
            if (this.matchIndex >= 0 && this.matches[this.matchIndex] !== undefined) {
                for (var k = 0; k < this._motifLen; k++) {
                    var cur = self.baseEl(this.matches[this.matchIndex] + k);
                    if (cur) cur.classList.add('is-match-current');
                }
            }
            if (this.selected) {
                var sel = this.baseEl(this.selected);
                if (sel) sel.classList.add('is-selected');
            }
        },

        renderSequence: function () {
            var host = document.getElementById('evo2-seq');
            if (!host) return;
            this.row = this.fitRow(host);
            this.layoutRows(host);

            var self = this;
            if (global.ResizeObserver) {
                new global.ResizeObserver(function () {
                    var row = self.fitRow(host);
                    if (row !== self.row) {
                        self.row = row;
                        self.layoutRows(host);
                    }
                }).observe(host);
            }

            host.addEventListener('mouseover', function (e) {
                var t = e.target.closest('.evo2-b');
                if (t) self.showInfo(+t.dataset.pos, false);
            });
            host.addEventListener('mouseleave', function () {
                if (self.selected) self.showInfo(self.selected, true); else self.clearInfo();
            });
            host.addEventListener('click', function (e) {
                var t = e.target.closest('.evo2-b');
                if (t) self.select(+t.dataset.pos, false);
            });
            host.addEventListener('keydown', function (e) {
                if (!self.selected) return;
                var step = { ArrowLeft: -1, ArrowRight: 1, ArrowUp: -self.row, ArrowDown: self.row }[e.key];
                if (!step) return;
                e.preventDefault();
                self.select(Math.min(self.full.length, Math.max(1, self.selected + step)), true);
            });
        },

        baseEl: function (pos) {
            return document.querySelector('#evo2-seq .evo2-b[data-pos="' + pos + '"]');
        },

        select: function (pos, scroll) {
            var clamped = Math.min(this.full.length, Math.max(1, pos));
            var prev = document.querySelector('#evo2-seq .evo2-b.is-selected');
            if (prev) prev.classList.remove('is-selected');
            var node = this.baseEl(clamped);
            if (!node) return;
            node.classList.add('is-selected');
            this.selected = clamped;
            this.showInfo(clamped, true);
            if (this._drawStrip) this._drawStrip();
            if (scroll) node.scrollIntoView({ block: 'center', inline: 'nearest', behavior: 'smooth' });
        },

        showInfo: function (pos, pinned) {
            var info = document.getElementById('evo2-info');
            if (!info) return;
            var seq = this.displaySeq();
            var base = seq[pos - 1];
            var fwdPos = this.forwardPos(pos);
            var isSeed = this.isSeedForward(fwdPos);

            var mainParts = [tr('infoPosition', 'Position {pos}', { pos: pos }), base];
            if (this.strand === 'rc') {
                mainParts.push('fwd ' + fwdPos);
            }
            if (isSeed) {
                mainParts.push(tr('infoSeed', 'seed (your input)'));
            } else {
                var genIdx = fwdPos - this.data.seed.length;
                var p = this.probAtForward(fwdPos);
                mainParts.push(tr('infoGenerated', 'generated') + ' #' + genIdx);
                if (p !== null) {
                    mainParts.push(tr('infoProb', 'probability {p}%', { p: (p * 100).toFixed(1) }));
                }
            }

            var comp = COMP[base] || 'N';
            var rna = base === 'T' ? 'U' : base;
            var metaParts = ['comp ' + comp];
            if (this.strand !== 'rna') metaParts.push('RNA ' + rna);
            if (pos + 2 <= seq.length) {
                var cod = seq.slice(pos - 1, pos + 2).replace(/U/g, 'T');
                metaParts.push('triplet ' + seq.slice(pos - 1, pos + 2) + ' (' + (CODON[cod] || 'X') + ')');
            }

            var ctxStart = Math.max(0, pos - 6);
            var before = seq.slice(ctxStart, pos - 1);
            var after = seq.slice(pos, pos + 5);

            info.replaceChildren();
            info.appendChild(el('span', 'evo2-info-main', mainParts.join(' · ')));
            var ctx = el('span', 'evo2-mono evo2-info-ctx');
            ctx.appendChild(document.createTextNode(before));
            ctx.appendChild(el('b', null, base));
            ctx.appendChild(document.createTextNode(after));
            info.appendChild(ctx);
            info.appendChild(el('span', 'evo2-info-meta', metaParts.join(' · ')));
            info.classList.toggle('is-pinned', !!pinned);
        },

        clearInfo: function () {
            var info = document.getElementById('evo2-info');
            if (!info) return;
            info.replaceChildren();
            var hasProbs = this.data && this.data.probs.length > 0;
            var text = hasProbs
                ? tr('infoHint', 'Hover or click a base to see its position and probability.')
                : tr('infoHintNoProb', 'Hover or click a base to inspect its position and context.');
            info.appendChild(el('span', 'evo2-info-empty', text));
            info.classList.remove('is-pinned');
        },

        /* ---- minimap strip ------------------------------------------- */

        renderStrip: function () {
            var canvas = document.getElementById('evo2-strip');
            if (!canvas || !this.full.length) return;
            var self = this;
            var draw = function () {
                var w = canvas.clientWidth;
                if (!w) return;
                var dpr = global.devicePixelRatio || 1;
                canvas.width = Math.round(w * dpr);
                canvas.height = Math.round(12 * dpr);
                var ctx = canvas.getContext('2d');
                ctx.clearRect(0, 0, canvas.width, canvas.height);

                var seq = self.displaySeq();
                var n = seq.length;
                var cw = canvas.width / n;
                var binColors = [0, 1, 2, 3].map(function (k) { return cssVar('--evo2-bin-solid-' + k, '#888'); });
                var ntColors = {
                    A: cssVar('--evo2-nt-A', '#30D158'),
                    C: cssVar('--evo2-nt-C', '#64D2FF'),
                    G: cssVar('--evo2-nt-G', '#FFB340'),
                    T: cssVar('--evo2-nt-T', '#FF6961'),
                    U: cssVar('--evo2-nt-T', '#FF6961'),
                    N: cssVar('--evo2-nt-N', '#8E8E93')
                };
                var seedColor = cssVar('--evo2-seed-solid', '#48484A');
                var useProb = self.colorMode === 'prob' && self.data.probs.length > 0;

                for (var i = 0; i < n; i++) {
                    var pos = i + 1;
                    if (self.isSeed(pos)) {
                        ctx.fillStyle = seedColor;
                    } else if (useProb) {
                        var p = self.probAt(pos);
                        ctx.fillStyle = p === null ? seedColor : binColors[bin(p)];
                    } else if (self.colorMode === 'base') {
                        ctx.fillStyle = ntColors[seq[i]] || ntColors.N;
                    } else {
                        ctx.fillStyle = '#636366';
                    }
                    ctx.fillRect(Math.floor(i * cw), 0, Math.ceil(cw) + 1, canvas.height);
                }

                // Junction tick
                if (self.data.seed.length > 0) {
                    var jIdx = self.strand === 'rc' ? self.data.generated.length : self.data.seed.length;
                    var jx = Math.round(jIdx * cw);
                    ctx.fillStyle = cssVar('--accent-primary', '#0A84FF');
                    ctx.fillRect(Math.max(0, jx - dpr), 0, Math.max(2, Math.round(2 * dpr)), canvas.height);
                }

                // Selection indicator
                if (self.selected) {
                    var sx = Math.round((self.selected - 0.5) * cw);
                    ctx.fillStyle = '#FFFFFF';
                    ctx.fillRect(Math.max(0, sx - dpr), 0, Math.max(2, Math.round(2 * dpr)), canvas.height);
                }
            };
            draw();
            if (global.ResizeObserver) new global.ResizeObserver(draw).observe(canvas);
            else global.addEventListener('resize', draw);
            canvas.addEventListener('click', function (e) {
                var r = canvas.getBoundingClientRect();
                var pos = Math.min(self.full.length, Math.max(1, Math.ceil((e.clientX - r.left) / r.width * self.full.length)));
                self.select(pos, true);
            });
            this._drawStrip = draw;
        },

        /* ---- probability chart --------------------------------------- */

        renderChart: function () {
            var canvas = document.getElementById('evo2-prob-chart');
            if (!canvas || !global.Chart || !this.data.probs.length) return;
            var probs = this.data.probs;
            var offset = this.data.seed.length;
            var labels = probs.map(function (_, i) { return offset + i + 1; });
            var colors = [0, 1, 2, 3].map(function (k) { return cssVar('--evo2-bin-solid-' + k, '#888'); });
            var win = Math.min(10, Math.max(3, Math.floor(probs.length / 2) || 1));
            var rollLabel = tr('rollingMeanN', '{n}-bp average', { n: win });
            var rollNode = document.getElementById('evo2-rolling-label');
            if (rollNode && win !== 10) rollNode.textContent = rollLabel;

            var halfL = Math.floor((win - 1) / 2);
            var halfR = win - halfL;
            var rolling = probs.map(function (_, i) {
                var a = Math.max(0, i - halfL), b = Math.min(probs.length, i + halfR), s = 0;
                for (var k = a; k < b; k++) s += probs[k];
                return s / (b - a);
            });
            var grid = cssVar('--border-color', 'rgba(255,255,255,0.10)');
            var tick = cssVar('--text-tertiary', '#8E8E93');
            var line = cssVar('--text-primary', '#F5F5F7');
            var self = this;
            this.chart = new global.Chart(canvas, {
                data: {
                    labels: labels,
                    datasets: [
                        {
                            type: 'line', label: rollLabel, data: rolling,
                            borderColor: line, borderWidth: 1.5, pointRadius: 0, tension: 0.3, order: 0
                        },
                        {
                            type: 'bar', label: tr('probability', 'Probability'), data: probs,
                            backgroundColor: probs.map(function (p) { return colors[bin(p)]; }),
                            barPercentage: 0.92, categoryPercentage: 0.96, order: 1
                        }
                    ]
                },
                options: {
                    responsive: true,
                    maintainAspectRatio: false,
                    animation: false,
                    interaction: { mode: 'index', intersect: false },
                    plugins: {
                        legend: { display: false },
                        tooltip: {
                            callbacks: {
                                title: function (items) {
                                    var pos = +items[0].label;
                                    var b = self.full[pos - 1];
                                    var ctx = self.full.slice(Math.max(0, pos - 4), pos - 1) + '[' + b + ']' + self.full.slice(pos, pos + 3);
                                    return tr('infoPosition', 'Position {pos}', { pos: pos }) + ' · ' + b + '  (' + ctx + ')';
                                },
                                label: function (item) {
                                    return item.dataset.label + ': ' + (item.raw * 100).toFixed(1) + '%';
                                }
                            }
                        }
                    },
                    scales: {
                        x: {
                            grid: { display: false },
                            ticks: { color: tick, maxTicksLimit: 12, autoSkip: true, maxRotation: 0 },
                            title: { display: true, text: tr('position', 'Position'), color: tick, font: { size: 11 } }
                        },
                        y: {
                            min: 0, max: 1,
                            grid: {
                                color: function (c) { return c.tick && c.tick.value === 0.5 ? 'rgba(255,255,255,0.22)' : grid; },
                                lineWidth: 1
                            },
                            ticks: { color: tick, stepSize: 0.25, callback: function (v) { return Math.round(v * 100) + '%'; } }
                        }
                    },
                    onClick: function (_evt, elements) {
                        if (!elements.length) return;
                        self.goTo(labels[elements[0].index]);
                    }
                }
            });
        },

        /* ---- sliding-window GC profile chart ------------------------- */

        renderGcChart: function (windowSize) {
            var canvas = document.getElementById('evo2-gc-chart');
            if (!canvas || !global.Chart || this.full.length < 12) return;
            var w = Math.max(3, Math.min(this.full.length, Number(windowSize) || 10));
            this.gcWindow = w;
            var seq = this.full;
            var points = [];
            var gc = 0;
            for (var i = 0; i < seq.length; i++) {
                if (seq[i] === 'G' || seq[i] === 'C') gc++;
                if (i >= w && (seq[i - w] === 'G' || seq[i - w] === 'C')) gc--;
                if (i >= w - 1) {
                    var center = i - (w - 1) / 2 + 1;
                    points.push({ x: Math.round(center * 10) / 10, y: Math.round(gc / w * 1000) / 10 });
                }
            }
            if (this.gcChart) {
                this.gcChart.destroy();
                this.gcChart = null;
            }

            var seedLen = this.data.seed.length;
            var accent = cssVar('--accent-primary', '#0A84FF');
            var grid = cssVar('--border-color', 'rgba(255,255,255,0.10)');
            var tick = cssVar('--text-tertiary', '#8E8E93');
            var self = this;

            var boundaryPlugin = {
                id: 'evo2Boundary',
                afterDatasetsDraw: function (chart) {
                    if (!seedLen) return;
                    var xScale = chart.scales.x;
                    var yScale = chart.scales.y;
                    var x = xScale.getPixelForValue(seedLen + 0.5);
                    if (x < xScale.left || x > xScale.right) return;
                    var c = chart.ctx;
                    c.save();
                    c.fillStyle = 'rgba(255, 255, 255, 0.03)';
                    c.fillRect(xScale.left, yScale.top, x - xScale.left, yScale.bottom - yScale.top);
                    c.strokeStyle = 'rgba(10, 132, 255, 0.7)';
                    c.lineWidth = 1.5;
                    c.setLineDash([4, 4]);
                    c.beginPath();
                    c.moveTo(x, yScale.top);
                    c.lineTo(x, yScale.bottom);
                    c.stroke();
                    c.restore();
                }
            };

            this.gcChart = new global.Chart(canvas, {
                type: 'line',
                data: {
                    datasets: [{
                        label: 'GC% (' + w + ' bp)',
                        data: points,
                        borderColor: accent,
                        backgroundColor: 'rgba(10, 132, 255, 0.12)',
                        borderWidth: 1.8,
                        pointRadius: points.length <= 60 ? 2 : 0,
                        pointHoverRadius: 4,
                        fill: true,
                        tension: 0.25
                    }]
                },
                plugins: [boundaryPlugin],
                options: {
                    responsive: true,
                    maintainAspectRatio: false,
                    animation: false,
                    parsing: false,
                    interaction: { mode: 'nearest', axis: 'x', intersect: false },
                    plugins: {
                        legend: { display: false },
                        tooltip: {
                            callbacks: {
                                title: function (items) {
                                    var cx = Math.round(items[0].parsed.x);
                                    return 'Center pos ' + cx + ' (' + (cx <= seedLen ? 'seed' : 'generated') + ')';
                                },
                                label: function (item) {
                                    return 'GC (' + w + '-bp window): ' + item.parsed.y.toFixed(1) + '%';
                                }
                            }
                        }
                    },
                    scales: {
                        x: {
                            type: 'linear',
                            min: 1,
                            max: seq.length,
                            grid: { display: false },
                            ticks: { color: tick, maxTicksLimit: 10, precision: 0 },
                            title: { display: true, text: tr('position', 'Position (bp)'), color: tick, font: { size: 11 } }
                        },
                        y: {
                            min: 0,
                            max: 100,
                            grid: {
                                color: function (c) { return c.tick && c.tick.value === 50 ? 'rgba(255,255,255,0.22)' : grid; }
                            },
                            ticks: { color: tick, stepSize: 25, callback: function (v) { return v + '%'; } }
                        }
                    },
                    onClick: function (_evt, elements) {
                        if (!elements.length) return;
                        var pt = points[elements[0].index];
                        if (pt) self.goTo(Math.round(pt.x));
                    }
                }
            });
        },

        bindGcWindow: function () {
            var self = this;
            document.querySelectorAll('#evo2-gc-window-seg [data-gc-win]').forEach(function (btn) {
                btn.addEventListener('click', function () {
                    var w = Number(btn.dataset.gcWin);
                    document.querySelectorAll('#evo2-gc-window-seg [data-gc-win]').forEach(function (b) {
                        b.setAttribute('aria-checked', String(b === btn));
                    });
                    self.renderGcChart(w);
                });
            });
        },

        /* ---- per-token latency chart (optional) ---------------------- */

        renderLatencyChart: function () {
            var canvas = document.getElementById('evo2-latency-chart');
            if (!canvas || !global.Chart || !this.data.token_ms.length) return;
            var offset = this.data.seed.length;
            var labels = this.data.token_ms.map(function (_, i) { return offset + i + 1; });
            var tick = cssVar('--text-tertiary', '#8E8E93');
            var grid = cssVar('--border-color', 'rgba(255,255,255,0.10)');
            this.latencyChart = new global.Chart(canvas, {
                type: 'line',
                data: {
                    labels: labels,
                    datasets: [{
                        label: 'Latency (ms)',
                        data: this.data.token_ms,
                        borderColor: cssVar('--accent-cyan', '#64D2FF'),
                        backgroundColor: 'rgba(100, 210, 255, 0.12)',
                        borderWidth: 1.5,
                        pointRadius: 0,
                        fill: true,
                        tension: 0.2
                    }]
                },
                options: {
                    responsive: true,
                    maintainAspectRatio: false,
                    animation: false,
                    plugins: { legend: { display: false } },
                    scales: {
                        x: { grid: { display: false }, ticks: { color: tick, maxTicksLimit: 10, maxRotation: 0 } },
                        y: { beginAtZero: true, grid: { color: grid }, ticks: { color: tick, callback: function (v) { return v + ' ms'; } } }
                    }
                }
            });
        },

        /* ---- toolbar: strand, colour mode, motif search -------------- */

        bindToolbar: function () {
            var self = this;
            document.querySelectorAll('#evo2-sequence [data-strand]').forEach(function (btn) {
                btn.addEventListener('click', function () { self.setStrand(btn.dataset.strand); });
            });
            document.querySelectorAll('#evo2-sequence [data-color]').forEach(function (btn) {
                btn.addEventListener('click', function () { self.setColorMode(btn.dataset.color); });
            });
            var input = document.getElementById('evo2-motif');
            if (input) {
                var timer;
                input.addEventListener('input', function () {
                    clearTimeout(timer);
                    timer = setTimeout(function () { self.findMotif(input.value); }, 150);
                });
                input.addEventListener('keydown', function (e) {
                    if (e.key === 'Enter') { e.preventDefault(); self.stepMatch(e.shiftKey ? -1 : 1); }
                    if (e.key === 'Escape') { input.value = ''; self.findMotif(''); }
                });
            }
            var prev = document.getElementById('evo2-motif-prev');
            var next = document.getElementById('evo2-motif-next');
            if (prev) prev.addEventListener('click', function () { self.stepMatch(-1); });
            if (next) next.addEventListener('click', function () { self.stepMatch(1); });
        },

        setStrand: function (strand) {
            if (this.strand === strand) return;
            var prevFwd = this.selected ? this.forwardPos(this.selected) : null;
            this.strand = strand;
            document.querySelectorAll('#evo2-sequence [data-strand]').forEach(function (btn) {
                btn.setAttribute('aria-checked', String(btn.dataset.strand === strand));
            });
            var tSym = document.getElementById('evo2-legend-t');
            var tName = document.getElementById('evo2-legend-t-name');
            if (tSym) tSym.textContent = strand === 'rna' ? 'U' : 'T';
            if (tName) tName.textContent = strand === 'rna' ? 'Uracil' : 'Thymine';

            this.selected = prevFwd ? (strand === 'rc' ? this.full.length - prevFwd + 1 : prevFwd) : null;
            this.matches = [];
            this.matchIndex = -1;
            var host = document.getElementById('evo2-seq');
            if (host) this.layoutRows(host);
            var input = document.getElementById('evo2-motif');
            if (input && input.value.trim()) this.findMotif(input.value);
            if (this.selected) this.showInfo(this.selected, true); else this.clearInfo();
            if (this._drawStrip) this._drawStrip();
        },

        setColorMode: function (mode) {
            if (mode === 'prob' && !this.data.probs.length) mode = 'base';
            this.colorMode = mode;
            var host = document.getElementById('evo2-seq');
            if (host) host.dataset.color = mode;
            document.querySelectorAll('#evo2-sequence [data-color]').forEach(function (btn) {
                btn.setAttribute('aria-checked', String(btn.dataset.color === mode));
            });
            var lp = document.getElementById('evo2-legend-prob');
            var lb = document.getElementById('evo2-legend-base');
            var ln = document.getElementById('evo2-legend-none');
            if (lp) lp.hidden = mode !== 'prob';
            if (lb) lb.hidden = mode !== 'base';
            if (ln) ln.hidden = mode !== 'none';
            if (this._drawStrip) this._drawStrip();
        },

        findMotif: function (raw) {
            document.querySelectorAll('#evo2-seq .is-match, #evo2-seq .is-match-current').forEach(function (node) {
                node.classList.remove('is-match', 'is-match-current');
            });
            var seq = this.displaySeq();
            var motif = String(raw || '').toUpperCase().replace(/[^ACGTUN]/g, '');
            motif = this.strand === 'rna' ? motif.replace(/T/g, 'U') : motif.replace(/U/g, 'T');
            var count = document.getElementById('evo2-motif-count');
            this.matches = [];
            this.matchIndex = -1;
            if (motif.length >= 2) {
                var re = new RegExp('(?=' + motif.replace(/N/g, '[ACGTU]') + ')', 'g');
                var m;
                while ((m = re.exec(seq)) !== null) {
                    this.matches.push(m.index + 1);
                    re.lastIndex = m.index + 1;
                }
                for (var k = 0; k < this.matches.length; k++) {
                    for (var j = 0; j < motif.length; j++) {
                        var node = this.baseEl(this.matches[k] + j);
                        if (node) node.classList.add('is-match');
                    }
                }
            }
            if (count) {
                count.textContent = motif.length < 2 ? ''
                    : tr('matches', '{n} matches', { n: this.matches.length });
            }
            this._motifLen = motif.length;
            var disabled = this.matches.length === 0;
            ['evo2-motif-prev', 'evo2-motif-next'].forEach(function (id) {
                var b = document.getElementById(id);
                if (b) b.disabled = disabled;
            });
            if (this.matches.length) this.stepMatch(1);
        },

        stepMatch: function (dir) {
            if (!this.matches.length) return;
            document.querySelectorAll('#evo2-seq .is-match-current').forEach(function (node) {
                node.classList.remove('is-match-current');
            });
            this.matchIndex = (this.matchIndex + dir + this.matches.length) % this.matches.length;
            var start = this.matches[this.matchIndex];
            for (var j = 0; j < this._motifLen; j++) {
                var node = this.baseEl(start + j);
                if (node) node.classList.add('is-match-current');
            }
            var count = document.getElementById('evo2-motif-count');
            if (count) {
                count.textContent = tr('matchOf', '{i} of {n}', { i: this.matchIndex + 1, n: this.matches.length });
            }
            this.select(start, true);
        },

        searchMotif: function (motif, stayOnTab) {
            var self = this;
            var run = function () {
                var input = document.getElementById('evo2-motif');
                if (input) input.value = motif;
                self.findMotif(motif);
            };
            if (stayOnTab) {
                run();
                return;
            }
            if (this.strand !== 'dna') this.setStrand('dna');
            this.openSequenceTab();
            requestAnimationFrame(run);
        },

        /* ---- six-frame translation ----------------------------------- */

        bindFrames: function () {
            var details = document.getElementById('evo2-frames-details');
            if (!details) return;
            var self = this;
            details.addEventListener('toggle', function () {
                if (details.open && !self._framesRendered) self.renderSixFrames();
            });
        },

        renderSixFrames: function () {
            var host = document.getElementById('evo2-frames');
            if (!host) return;
            this._framesRendered = true;
            var dna = this.full.replace(/U/g, 'T');
            var rc = revComp(dna);
            var defs = [
                ['+1', dna, 0], ['+2', dna, 1], ['+3', dna, 2],
                ['-1', rc, 0], ['-2', rc, 1], ['-3', rc, 2]
            ];
            var frag = document.createDocumentFragment();
            var self = this;
            defs.forEach(function (d) {
                var aa = translate(d[1], d[2]);
                var row = el('div', 'evo2-frame-row');
                row.appendChild(el('span', 'evo2-frame-id', d[0]));
                var seqEl = el('div', 'evo2-frame-seq');
                if (!aa) {
                    seqEl.textContent = '—';
                } else if (aa.length > 1000) {
                    seqEl.textContent = aa;
                } else {
                    for (var i = 0; i < aa.length; i++) {
                        var ch = aa[i];
                        if (ch === 'M') seqEl.appendChild(el('span', 'evo2-aa-start', 'M'));
                        else if (ch === '*') seqEl.appendChild(el('span', 'evo2-aa-stop', '*'));
                        else seqEl.appendChild(document.createTextNode(ch));
                    }
                }
                row.appendChild(seqEl);
                var btn = el('button', 'btn btn-secondary btn-sm', 'Copy');
                btn.type = 'button';
                btn.disabled = !aa;
                btn.addEventListener('click', function () { self._copyRaw(aa, btn, 'aa'); });
                row.appendChild(btn);
                frag.appendChild(row);
            });
            host.replaceChildren(frag);
        },

        /* ---- cross-tab navigation, copy, download -------------------- */

        bindJumps: function () {
            var self = this;
            document.querySelectorAll('#evo2-overview .evo2-jump').forEach(function (node) {
                var go = function (e) { e.preventDefault(); self.goTo(+node.dataset.pos); };
                node.addEventListener('click', go);
                node.addEventListener('keydown', function (e) { if (e.key === 'Enter' || e.key === ' ') go(e); });
            });
        },

        openSequenceTab: function () {
            if (typeof global.switchTab === 'function') global.switchTab('sequence');
            this.onTabChange('sequence');
        },

        jumpToJunction: function () {
            if (!this.data || !this.data.seed.length) return;
            var pos = this.strand === 'rc' ? this.data.generated.length : this.data.seed.length + 1;
            this.select(pos, true);
        },

        goTo: function (fwdPos) {
            if (this.strand === 'rc') this.setStrand('dna');
            this.openSequenceTab();
            var self = this;
            requestAnimationFrame(function () { self.select(fwdPos, true); });
        },

        text: function (which) {
            if (which === 'generated') return this.data.generated;
            if (which === 'rc') return revComp(this.full);
            if (which === 'rna') return toRna(this.full);
            if (which === 'view') return this.displaySeq();
            if (which === 'view-generated') {
                if (this.strand === 'rc') return revComp(this.data.generated);
                if (this.strand === 'rna') return toRna(this.data.generated);
                return this.data.generated;
            }
            return this.full;
        },

        copy: function (which, btnEl) {
            this._copyRaw(this.text(which), btnEl, 'bp');
        },

        _copyRaw: function (text, btnEl, unit) {
            var done = function () {
                if (global.Toast && typeof global.Toast.success === 'function') {
                    var msg = unit === 'aa'
                        ? 'Copied ' + text.length + ' amino acids'
                        : tr('copied', 'Copied {n} bases', { n: text.length });
                    global.Toast.success(msg);
                }
                if (btnEl) {
                    var label = btnEl.querySelector('span') || btnEl;
                    if (!btnEl.dataset.origLabel) btnEl.dataset.origLabel = label.textContent;
                    label.textContent = tr('copiedShort', 'Copied');
                    btnEl.classList.add('evo2-copied');
                    clearTimeout(btnEl._copyTimer);
                    btnEl._copyTimer = setTimeout(function () {
                        label.textContent = btnEl.dataset.origLabel;
                        btnEl.classList.remove('evo2-copied');
                    }, 1800);
                }
            };
            if (navigator.clipboard && navigator.clipboard.writeText) {
                navigator.clipboard.writeText(text).then(done, function () { Evo2View._fallbackCopy(text); done(); });
            } else {
                this._fallbackCopy(text);
                done();
            }
        },

        _fallbackCopy: function (text) {
            var ta = document.createElement('textarea');
            ta.value = text;
            ta.setAttribute('readonly', '');
            ta.style.position = 'fixed';
            ta.style.opacity = '0';
            document.body.appendChild(ta);
            ta.select();
            try { document.execCommand('copy'); } catch (e) { /* ignore */ }
            ta.remove();
        },

        _triggerDownload: function (filename, content, mime) {
            var blob = new Blob([content], { type: mime || 'text/plain;charset=utf-8' });
            var a = document.createElement('a');
            a.href = URL.createObjectURL(blob);
            a.download = filename;
            document.body.appendChild(a);
            a.click();
            setTimeout(function () { URL.revokeObjectURL(a.href); a.remove(); }, 0);
        },

        downloadFasta: function (which) {
            var resolved = which === 'view' ? (this.strand === 'dna' ? 'full' : this.strand) : which;
            var seq = this.text(resolved);
            var id = this.data.job_id || 'evo2';
            var suffix = { full: '_full', generated: '_generated', rc: '_revcomp', rna: '_rna' }[resolved] || '_full';
            var header = '>evo2_' + id + suffix
                + (this.data.seed && resolved === 'full' ? ' seed=1-' + this.data.seed.length : '')
                + ' len=' + seq.length;
            var body = (seq.match(/.{1,80}/g) || []).join('\n');
            this._triggerDownload('evo2_' + id + (suffix === '_full' ? '' : suffix) + '.fasta', header + '\n' + body + '\n');
        },

        downloadCsv: function () {
            var hasProbs = this.data.probs.length > 0;
            var lines = [hasProbs ? 'position,region,base,complement,rna,probability' : 'position,region,base,complement,rna'];
            for (var i = 0; i < this.full.length; i++) {
                var pos = i + 1;
                var b = this.full[i];
                var region = this.isSeedForward(pos) ? 'seed' : 'generated';
                var cols = [pos, region, b, COMP[b] || 'N', b === 'T' ? 'U' : b];
                if (hasProbs) {
                    var p = this.probAtForward(pos);
                    cols.push(p === null ? '' : p.toFixed(4));
                }
                lines.push(cols.join(','));
            }
            var id = this.data.job_id || 'evo2';
            this._triggerDownload('evo2_' + id + '_bases.csv', lines.join('\n') + '\n', 'text/csv;charset=utf-8');
        }
    };

    global.Evo2View = Evo2View;
    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', function () { Evo2View.init(); });
    } else {
        Evo2View.init();
    }
})(window);
