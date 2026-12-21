/* Client-side scientific parsers & calculations for Phonos Phase 4 Biological Data Workbenches.
   Zero external dependencies; shared between browser UI and Node unit tests. */
(function (global) {
    'use strict';

    // -----------------------------------------------------------------------
    // 1. Microscopy: Baseline TIFF / OME-TIFF IFD Header & Calibration Parser
    // -----------------------------------------------------------------------
    function parseTiffMeta(buffer) {
        const bytes = buffer instanceof Uint8Array ? buffer : new Uint8Array(buffer);
        if (bytes.byteLength < 8) throw new Error('File too small to be a TIFF.');
        const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
        const endianTag = String.fromCharCode(bytes[0], bytes[1]);
        if (endianTag !== 'II' && endianTag !== 'MM') throw new Error('Not a valid TIFF header.');
        const le = endianTag === 'II';
        const magic = view.getUint16(2, le);
        if (magic !== 42) throw new Error('Unsupported TIFF magic number.');
        const ifdOffset = view.getUint32(4, le);
        if (ifdOffset + 2 > bytes.byteLength) throw new Error('Truncated TIFF IFD.');
        const count = view.getUint16(ifdOffset, le);
        const tags = {};
        const decoder = new TextDecoder('utf-8', { fatal: false });
        for (let i = 0; i < count; i++) {
            const off = ifdOffset + 2 + i * 12;
            if (off + 12 > bytes.byteLength) break;
            const tag = view.getUint16(off, le);
            const type = view.getUint16(off + 2, le);
            const cnt = view.getUint32(off + 4, le);
            let value = null;
            if (type === 3 && cnt === 1) value = view.getUint16(off + 8, le);
            else if (type === 4 && cnt === 1) value = view.getUint32(off + 8, le);
            else if (type === 2 && cnt > 0) {
                const strOff = cnt <= 4 ? off + 8 : view.getUint32(off + 8, le);
                if (strOff + cnt <= bytes.byteLength) {
                    value = decoder.decode(bytes.subarray(strOff, strOff + cnt)).replace(/\0+$/, '');
                }
            }
            tags[tag] = value;
        }
        const desc = String(tags[270] || '');
        const isOme = /OME|ome-xml/i.test(desc);
        const physX = desc.match(/PhysicalSizeX="([0-9.eE+-]+)"/);
        const channelMatches = [...desc.matchAll(/<Channel[^>]*Name="([^"]+)"/g)].map((m) => m[1]);
        return {
            width: Number(tags[256] || 0),
            height: Number(tags[257] || 0),
            bitsPerSample: Number(tags[258] || 8),
            samplesPerPixel: Number(tags[277] || 1),
            isOme,
            umPerPx: physX ? Number(physX[1]) : null,
            channels: channelMatches,
            description: desc.slice(0, 500),
        };
    }

    // -----------------------------------------------------------------------
    // 2. Genomics: BED, VCF & GFF3/GTF Parsers
    // -----------------------------------------------------------------------
    function parseBed(text) {
        const features = [];
        for (const raw of String(text || '').split(/\r?\n/)) {
            const line = raw.trim();
            if (!line || line.startsWith('#') || line.startsWith('track') || line.startsWith('browser')) continue;
            const p = line.split(/\t|\s+/);
            if (p.length < 3) continue;
            const start = Number(p[1]), end = Number(p[2]);
            if (!Number.isFinite(start) || !Number.isFinite(end)) continue;
            features.push({
                chrom: p[0],
                start,
                end,
                name: p[3] || `${p[0]}:${start}-${end}`,
                score: p[4] !== undefined && Number.isFinite(Number(p[4])) ? Number(p[4]) : 0,
                strand: p[5] || '+',
                kind: 'BED',
            });
        }
        return features;
    }

    function parseVcf(text) {
        const variants = [];
        for (const raw of String(text || '').split(/\r?\n/)) {
            const line = raw.trim();
            if (!line || line.startsWith('#')) continue;
            const p = line.split('\t');
            if (p.length < 5) continue;
            const pos = Number(p[1]);
            if (!Number.isFinite(pos)) continue;
            const qual = p[5] && p[5] !== '.' && Number.isFinite(Number(p[5])) ? Number(p[5]) : null;
            const info = p[7] || '';
            const impactMatch = info.match(/(?:IMPACT|EFFECT|CLNSIG)=([^;]+)/i);
            variants.push({
                chrom: p[0],
                pos,
                id: p[2] || '.',
                ref: p[3],
                alt: p[4],
                qual,
                filter: p[6] || 'PASS',
                impact: impactMatch ? impactMatch[1] : 'MODIFIER',
                info,
            });
        }
        return variants;
    }

    function parseGff(text) {
        const features = [];
        for (const raw of String(text || '').split(/\r?\n/)) {
            const line = raw.trim();
            if (!line || line.startsWith('#')) continue;
            const p = line.split('\t');
            if (p.length < 8) continue;
            const start = Number(p[3]), end = Number(p[4]);
            if (!Number.isFinite(start) || !Number.isFinite(end)) continue;
            const attrs = p[8] || '';
            const nameMatch = attrs.match(/(?:Name|gene_name)[=\s]+"?([^";]+)"?/i) || attrs.match(/ID[=\s]+"?([^";]+)"?/i);
            features.push({
                chrom: p[0],
                start,
                end,
                name: nameMatch ? nameMatch[1] : p[2],
                score: Number.isFinite(Number(p[5])) ? Number(p[5]) : 0,
                strand: p[6] || '+',
                kind: p[2] || 'feature',
            });
        }
        return features;
    }

    // -----------------------------------------------------------------------
    // 3. Generic Delimited Table & Transcriptomics Differential Expression
    // -----------------------------------------------------------------------
    function parseTabular(text, delimiter) {
        const lines = String(text || '').trim().split(/\r?\n/).filter(Boolean);
        if (lines.length < 2) return [];
        const delim = delimiter || (lines[0].includes('\t') ? '\t' : ',');
        const splitRow = (row) => {
            const out = [];
            let cur = '', q = false;
            for (let i = 0; i <= row.length; i++) {
                const ch = row[i];
                if (ch === '"') q = !q;
                else if (i === row.length || (!q && ch === delim)) {
                    out.push(cur.trim());
                    cur = '';
                } else cur += ch;
            }
            return out;
        };
        const headers = splitRow(lines[0]);
        const rows = [];
        for (let i = 1; i < lines.length; i++) {
            const cells = splitRow(lines[i]);
            if (cells.length !== headers.length) continue;
            const obj = {};
            headers.forEach((h, idx) => {
                const v = cells[idx];
                obj[h] = v !== '' && Number.isFinite(Number(v)) ? Number(v) : v;
            });
            rows.push(obj);
        }
        return rows;
    }

    function _erfc(x) {
        // Abramowitz & Stegun 7.1.26 approximation for two-sided normal/Welch p-value
        const z = Math.abs(x);
        const t = 1 / (1 + 0.5 * z);
        const ans = t * Math.exp(
            -z * z - 1.26551223 + t * (1.00002368 + t * (0.37409196 + t * (0.09678418 +
                t * (-0.18628806 + t * (0.27886807 + t * (-1.13520398 + t * (1.48851587 +
                    t * (-0.82215223 + t * 0.17087277))))))))
        );
        return x >= 0 ? ans : 2 - ans;
    }

    function computeDifferentialExpression(rows, groupACols, groupBCols, geneCol) {
        const out = [];
        for (const r of rows) {
            const a = groupACols.map((c) => Number(r[c])).filter(Number.isFinite);
            const b = groupBCols.map((c) => Number(r[c])).filter(Number.isFinite);
            if (!a.length || !b.length) continue;
            const meanA = a.reduce((s, v) => s + v, 0) / a.length;
            const meanB = b.reduce((s, v) => s + v, 0) / b.length;
            const baseMean = (meanA + meanB) / 2;
            const log2FC = Math.log2((meanB + 1) / (meanA + 1));
            const varA = a.length > 1 ? a.reduce((s, v) => s + (v - meanA) ** 2, 0) / (a.length - 1) : 0;
            const varB = b.length > 1 ? b.reduce((s, v) => s + (v - meanB) ** 2, 0) / (b.length - 1) : 0;
            const se = Math.sqrt(varA / a.length + varB / b.length);
            const tStat = se > 1e-12 ? (meanB - meanA) / se : 0;
            const pvalue = Math.max(1e-12, Math.min(1, _erfc(Math.abs(tStat) / Math.SQRT2)));
            out.push({
                gene: String(r[geneCol] || 'Gene'),
                baseMean: Math.round(baseMean * 100) / 100,
                meanCtrl: Math.round(meanA * 100) / 100,
                meanTreat: Math.round(meanB * 100) / 100,
                log2FC: Math.round(log2FC * 1000) / 1000,
                pvalue: Number(pvalue.toPrecision(4)),
                negLog10P: Math.round((-Math.log10(pvalue)) * 1000) / 1000,
            });
        }
        return out;
    }

    // -----------------------------------------------------------------------
    // 4. Proteomics: MGF Spectrum Parser
    // -----------------------------------------------------------------------
    function parseMgf(text) {
        const peaks = [];
        const meta = {};
        for (const raw of String(text || '').split(/\r?\n/)) {
            const line = raw.trim();
            if (!line || line === 'BEGIN IONS' || line === 'END IONS') continue;
            if (line.includes('=')) {
                const [k, ...rest] = line.split('=');
                meta[k.trim().toUpperCase()] = rest.join('=').trim();
                continue;
            }
            const parts = line.split(/\s+/);
            if (parts.length >= 2 && Number.isFinite(Number(parts[0])) && Number.isFinite(Number(parts[1]))) {
                peaks.push({ mz: Number(parts[0]), intensity: Number(parts[1]), ion: parts[2] || '' });
            }
        }
        return { meta, peaks };
    }

    // -----------------------------------------------------------------------
    // 5. Metabolomics: Chromatogram Peak Detector & Trapezoidal Area
    // -----------------------------------------------------------------------
    function detectChromatogramPeaks(points, prominenceRatio = 0.12) {
        if (!Array.isArray(points) || points.length < 3) return [];
        const maxInt = Math.max(...points.map((p) => Number(p.intensity) || 0), 1);
        const minHeight = maxInt * Math.max(0.01, Number(prominenceRatio) || 0.12);
        const peaks = [];
        for (let i = 1; i < points.length - 1; i++) {
            const prev = Number(points[i - 1].intensity) || 0;
            const cur = Number(points[i].intensity) || 0;
            const next = Number(points[i + 1].intensity) || 0;
            if (cur >= minHeight && cur >= prev && cur > next) {
                let left = i, right = i;
                while (left > 0 && points[left - 1].intensity <= points[left].intensity && points[left - 1].intensity > minHeight * 0.15) left--;
                while (right < points.length - 1 && points[right + 1].intensity <= points[right].intensity && points[right + 1].intensity > minHeight * 0.15) right++;
                let area = 0;
                for (let j = left; j < right; j++) {
                    const dt = Math.max(0, Number(points[j + 1].rt) - Number(points[j].rt));
                    area += 0.5 * (Number(points[j].intensity) + Number(points[j + 1].intensity)) * dt;
                }
                peaks.push({
                    peak: peaks.length + 1,
                    rt: Number(points[i].rt),
                    rtStart: Number(points[left].rt),
                    rtEnd: Number(points[right].rt),
                    intensity: Math.round(cur),
                    area: Math.round(area),
                    compound: points[i].compound || '',
                    mz: points[i].mz || null,
                });
            }
        }
        return peaks;
    }

    // -----------------------------------------------------------------------
    // 6. Flow Cytometry: Binary FCS 2.0/3.0/3.1 Parser & Gate Evaluation
    // -----------------------------------------------------------------------
    function parseFcs(buffer) {
        const bytes = buffer instanceof Uint8Array ? buffer : new Uint8Array(buffer);
        if (bytes.byteLength < 58) throw new Error('File too small to be an FCS file.');
        const ascii = new TextDecoder('ascii');
        const version = ascii.decode(bytes.subarray(0, 6)).trim();
        if (!version.startsWith('FCS')) throw new Error('Not a valid FCS file header.');
        const textStart = parseInt(ascii.decode(bytes.subarray(10, 18)).trim(), 10);
        const textEnd = parseInt(ascii.decode(bytes.subarray(18, 26)).trim(), 10);
        const dataStart = parseInt(ascii.decode(bytes.subarray(26, 34)).trim(), 10);
        const dataEnd = parseInt(ascii.decode(bytes.subarray(34, 42)).trim(), 10);
        if (!Number.isFinite(textStart) || !Number.isFinite(textEnd) || textEnd >= bytes.byteLength) {
            throw new Error('Invalid FCS TEXT segment offsets.');
        }
        const rawText = ascii.decode(bytes.subarray(textStart, textEnd + 1));
        const delim = rawText[0];
        const parts = rawText.slice(1).split(delim);
        const keywords = {};
        for (let i = 0; i + 1 < parts.length; i += 2) {
            if (parts[i]) keywords[parts[i].toUpperCase()] = parts[i + 1];
        }
        const nPar = parseInt(keywords.$PAR || '0', 10);
        const nTot = parseInt(keywords.$TOT || '0', 10);
        const dataType = (keywords.$DATATYPE || 'F').toUpperCase();
        const byteOrd = keywords.$BYTEORD || '1,2,3,4';
        const le = byteOrd.startsWith('1');
        const channels = [];
        for (let p = 1; p <= nPar; p++) {
            channels.push(keywords[`$P${p}S`] || keywords[`$P${p}N`] || `CH${p}`);
        }
        const events = [];
        if (nPar > 0 && nTot > 0 && Number.isFinite(dataStart) && dataStart < bytes.byteLength) {
            const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
            const maxEvents = Math.min(nTot, 20000);
            let offset = dataStart;
            for (let e = 0; e < maxEvents; e++) {
                const ev = {};
                let ok = true;
                for (let p = 0; p < nPar; p++) {
                    if (dataType === 'F') {
                        if (offset + 4 > bytes.byteLength) { ok = false; break; }
                        ev[channels[p]] = Math.round(view.getFloat32(offset, le) * 100) / 100;
                        offset += 4;
                    } else if (dataType === 'I') {
                        const bits = parseInt(keywords[`$P${p + 1}B`] || '16', 10);
                        const step = bits >= 32 ? 4 : 2;
                        if (offset + step > bytes.byteLength) { ok = false; break; }
                        ev[channels[p]] = step === 4 ? view.getUint32(offset, le) : view.getUint16(offset, le);
                        offset += step;
                    } else {
                        ok = false; break;
                    }
                }
                if (!ok) break;
                events.push(ev);
                if (Number.isFinite(dataEnd) && offset > dataEnd) break;
            }
        }
        return { version, keywords, channels, events };
    }

    function evaluateGate(events, xKey, yKey, gate) {
        const inside = [];
        const x0 = Math.min(gate.xMin, gate.xMax), x1 = Math.max(gate.xMin, gate.xMax);
        const y0 = Math.min(gate.yMin, gate.yMax), y1 = Math.max(gate.yMin, gate.yMax);
        let sumX = 0, sumY = 0;
        for (const ev of events) {
            const xv = Number(ev[xKey]), yv = Number(ev[yKey]);
            if (xv >= x0 && xv <= x1 && yv >= y0 && yv <= y1) {
                inside.push(ev);
                sumX += xv;
                sumY += yv;
            }
        }
        const n = inside.length;
        return {
            count: n,
            pct: events.length ? Math.round((n / events.length) * 10000) / 100 : 0,
            mfiX: n ? Math.round((sumX / n) * 100) / 100 : 0,
            mfiY: n ? Math.round((sumY / n) * 100) / 100 : 0,
        };
    }

    // -----------------------------------------------------------------------
    // 7. Ecology: GeoJSON Parser & Biodiversity Metrics
    // -----------------------------------------------------------------------
    function parseGeoJson(text) {
        const doc = typeof text === 'string' ? JSON.parse(text) : text;
        const feats = Array.isArray(doc?.features) ? doc.features : [];
        const rows = [];
        for (const f of feats) {
            const coords = f?.geometry?.coordinates;
            if (!Array.isArray(coords) || coords.length < 2) continue;
            const props = f.properties || {};
            rows.push({
                species: String(props.species || props.name || 'Unknown'),
                lat: Number(coords[1]),
                lon: Number(coords[0]),
                count: Number(props.count ?? 1),
                habitat: String(props.habitat || props.biome || 'Field'),
                date: String(props.date || ''),
            });
        }
        return rows;
    }

    function computeBiodiversity(rows) {
        const counts = new Map();
        for (const r of rows || []) {
            const sp = String(r.species || '').trim();
            const n = Number(r.count ?? 1);
            if (!sp || !Number.isFinite(n) || n <= 0) continue;
            counts.set(sp, (counts.get(sp) || 0) + n);
        }
        const richness = counts.size;
        let total = 0;
        for (const v of counts.values()) total += v;
        let shannon = 0, simpsonSum = 0;
        if (total > 0) {
            for (const v of counts.values()) {
                const p = v / total;
                shannon -= p * Math.log(p);
                simpsonSum += p * p;
            }
        }
        const evenness = richness > 1 ? shannon / Math.log(richness) : 0;
        return {
            observations: (rows || []).length,
            totalIndividuals: Math.round(total),
            richness,
            shannon: Math.round(shannon * 1000) / 1000,
            simpson: total > 0 ? Math.round((1 - simpsonSum) * 1000) / 1000 : 0,
            evenness: Math.round(evenness * 1000) / 1000,
        };
    }

    // -----------------------------------------------------------------------
    // 8. Chemistry: Lightweight 2D Sketch Graph -> Formula & Property Estimate
    // -----------------------------------------------------------------------
    const ATOMIC_MASS = { C: 12.011, N: 14.007, O: 15.999, S: 32.06, P: 30.974, F: 18.998, Cl: 35.45, Br: 79.904, H: 1.008 };
    const VALENCE = { C: 4, N: 3, O: 2, S: 2, P: 3, F: 1, Cl: 1, Br: 1 };

    function estimateGraphProperties(atoms, bonds) {
        const counts = {};
        const bondOrders = new Map();
        for (const a of atoms) {
            counts[a.el] = (counts[a.el] || 0) + 1;
            bondOrders.set(a.id, 0);
        }
        for (const b of bonds) {
            bondOrders.set(b.a, (bondOrders.get(b.a) || 0) + (b.order || 1));
            bondOrders.set(b.b, (bondOrders.get(b.b) || 0) + (b.order || 1));
        }
        let implicitH = 0, hbd = 0, hba = 0;
        for (const a of atoms) {
            const h = Math.max(0, (VALENCE[a.el] || 0) - (bondOrders.get(a.id) || 0));
            implicitH += h;
            if ((a.el === 'N' || a.el === 'O') && h > 0) hbd += h;
            if (a.el === 'N' || a.el === 'O') hba += 1;
        }
        if (implicitH > 0) counts.H = (counts.H || 0) + implicitH;
        let mw = 0;
        for (const [el, cnt] of Object.entries(counts)) mw += (ATOMIC_MASS[el] || 12) * cnt;
        const order = ['C', 'H', ...Object.keys(counts).filter((k) => k !== 'C' && k !== 'H').sort()];
        const formula = order.filter((k) => counts[k]).map((k) => `${k}${counts[k] > 1 ? counts[k] : ''}`).join('');
        const tpsa = ((counts.N || 0) * 12.0) + ((counts.O || 0) * 17.5);
        const logp = Math.round(((counts.C || 0) * 0.42 - ((counts.N || 0) + (counts.O || 0)) * 0.95) * 100) / 100;
        const violations = (mw > 500 ? 1 : 0) + (logp > 5 ? 1 : 0) + (hbd > 5 ? 1 : 0) + (hba > 10 ? 1 : 0);
        return {
            formula: formula || '—',
            mw: Math.round(mw * 100) / 100,
            logp,
            tpsa: Math.round(tpsa * 10) / 10,
            hbd,
            hba,
            ro5_violations: violations,
            lipinski_pass: violations <= 1,
        };
    }

    const api = {
        parseTiffMeta,
        parseBed,
        parseVcf,
        parseGff,
        parseTabular,
        computeDifferentialExpression,
        parseMgf,
        detectChromatogramPeaks,
        parseFcs,
        evaluateGate,
        parseGeoJson,
        computeBiodiversity,
        estimateGraphProperties,
    };

    if (typeof module !== 'undefined' && module.exports) {
        module.exports = api;
    } else {
        global.PhonosWorkbenchParsers = api;
    }
})(globalThis);
