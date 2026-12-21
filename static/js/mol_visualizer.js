/**
 * PhonosVisualizerWorkbench — Pro 3D Molecular Workbench for Phonos (#visualizer)
 * Built on PhonosViewer (Mol* / pdbe-molstar)
 *
 * Features:
 *  - Docked command bar, slim left tool rail, uncluttered 3D stage, collapsible bottom sequence ruler,
 *    and 5-tab right inspector (Scene, Style, Inspect, 2D Map, Analysis)
 *  - Kabsch 3D C-alpha structural superposition + live RMSD readout
 *  - Real 3D distance, angle, dihedral, and 3D atom/residue label tools with per-item management
 *  - Camera orientation presets, Perspective/Orthographic toggle, 3D axes, bookmarks, near/slab clipping & fog
 *  - Multi-model / docking-pose conformer playback scrubber
 *  - Split-screen dual 3D comparison viewport with linked camera sync
 *  - Per-chain visibility/focus/isolate & custom selection / pocket neighborhood builder
 *  - Interactive Ramachandran plot, Contact Map, Residue Heatstrip, Physicochemical properties,
 *    and BioPython Deep Analysis (/api/analysis/deep) with Mol*-native 3D overlays
 *  - Session JSON save/load, hi-res/transparent PNG export, PDB/mmCIF download, keyboard shortcuts
 */
(function (global) {
    'use strict';

    /* ======================================================================
       Utilities
       ====================================================================== */

    function esc(str) {
        if (typeof global.escapeHtml === 'function') return global.escapeHtml(String(str == null ? '' : str));
        return String(str == null ? '' : str)
            .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
    }

    function toast(kind, msg) {
        if (typeof global.Toast !== 'undefined' && typeof global.Toast[kind] === 'function') {
            global.Toast[kind](msg);
        }
    }

    function csrfToken() {
        return (global.PHONOS_CONFIG && global.PHONOS_CONFIG.csrfToken)
            || (document.querySelector('meta[name="csrf-token"]') || {}).content || '';
    }

    function downloadText(content, filename, mime) {
        const blob = new Blob([content], { type: mime || 'text/plain;charset=utf-8' });
        const url = URL.createObjectURL(blob);
        const a = document.createElement('a');
        a.href = url;
        a.download = filename;
        document.body.appendChild(a);
        a.click();
        a.remove();
        setTimeout(() => { try { URL.revokeObjectURL(url); } catch (e) {} }, 1500);
    }

    /* ======================================================================
       Pure Client-Side Kabsch 3D Structural Superposition (C-alpha / C4')
       ====================================================================== */

    const KabschAligner = {
        extractBackbone(text) {
            const pts = [];
            if (!text) return pts;
            const isCif = /(^|\n)\s*(data_|loop_)|_atom_site\./.test(text.slice(0, 4000));
            const seen = new Set();
            const lines = text.split(/\r?\n/);

            if (isCif) {
                let inLoop = false, fields = [], col = {};
                let firstModel = null;
                for (let i = 0; i < lines.length; i++) {
                    const ln = lines[i].trim();
                    if (ln === 'loop_') { inLoop = true; fields = []; col = {}; continue; }
                    if (ln.indexOf('_atom_site.') === 0) {
                        col[ln.slice(11).split(/\s+/)[0]] = fields.length;
                        fields.push(ln); inLoop = true; continue;
                    }
                    if (!inLoop || !fields.length) continue;
                    if (!ln || ln[0] === '#' || ln[0] === '_') { if (pts.length) break; continue; }
                    const parts = ln.split(/\s+/);
                    if (parts.length < fields.length) continue;
                    if (col.pdbx_PDB_model_num !== undefined) {
                        const mn = parts[col.pdbx_PDB_model_num];
                        if (firstModel === null) firstModel = mn;
                        else if (mn !== firstModel) break;
                    }
                    const atom = (parts[col.auth_atom_id != null ? col.auth_atom_id : col.label_atom_id] || '').replace(/['"]/g, '');
                    if (atom !== 'CA' && atom !== "C4'") continue;
                    const ch = parts[col.auth_asym_id != null ? col.auth_asym_id : col.label_asym_id] || 'A';
                    const resi = parseInt(parts[col.auth_seq_id != null ? col.auth_seq_id : col.label_seq_id], 10);
                    const x = parseFloat(parts[col.Cartn_x]), y = parseFloat(parts[col.Cartn_y]), z = parseFloat(parts[col.Cartn_z]);
                    if (Number.isNaN(resi) || Number.isNaN(x) || Number.isNaN(y) || Number.isNaN(z)) continue;
                    const key = ch + ':' + resi;
                    if (seen.has(key)) continue;
                    seen.add(key);
                    pts.push({ chain: ch, resi, key, x, y, z });
                }
            } else {
                let sawModel = false;
                for (let i = 0; i < lines.length; i++) {
                    const line = lines[i];
                    if (line.startsWith('MODEL ')) { if (sawModel) break; sawModel = true; continue; }
                    if (line.startsWith('ENDMDL') && pts.length) break;
                    if (!line.startsWith('ATOM  ')) continue;
                    const atom = line.substring(12, 16).trim();
                    if (atom !== 'CA' && atom !== "C4'") continue;
                    const ch = line.substring(21, 22).trim() || 'A';
                    const resi = parseInt(line.substring(22, 26).trim(), 10);
                    const x = parseFloat(line.substring(30, 38));
                    const y = parseFloat(line.substring(38, 46));
                    const z = parseFloat(line.substring(46, 54));
                    if (Number.isNaN(resi) || Number.isNaN(x) || Number.isNaN(y) || Number.isNaN(z)) continue;
                    const key = ch + ':' + resi;
                    if (seen.has(key)) continue;
                    seen.add(key);
                    pts.push({ chain: ch, resi, key, x, y, z });
                }
            }
            return pts;
        },

        // Jacobi eigen-decomposition for a real symmetric 3x3 matrix S
        jacobi3x3(S) {
            const A = [[S[0][0], S[0][1], S[0][2]], [S[1][0], S[1][1], S[1][2]], [S[2][0], S[2][1], S[2][2]]];
            const V = [[1, 0, 0], [0, 1, 0], [0, 0, 1]];
            for (let iter = 0; iter < 50; iter++) {
                let p = 0, q = 1, max = Math.abs(A[0][1]);
                if (Math.abs(A[0][2]) > max) { p = 0; q = 2; max = Math.abs(A[0][2]); }
                if (Math.abs(A[1][2]) > max) { p = 1; q = 2; max = Math.abs(A[1][2]); }
                if (max < 1e-12) break;
                const diff = A[q][q] - A[p][p];
                let t;
                if (Math.abs(diff) < 1e-15) {
                    t = 1;
                } else {
                    const tau = diff / (2 * A[p][q]);
                    t = (tau >= 0 ? 1 : -1) / (Math.abs(tau) + Math.sqrt(1 + tau * tau));
                }
                const c = 1 / Math.sqrt(1 + t * t);
                const s = t * c;
                const app = A[p][p], aqq = A[q][q], apq = A[p][q];
                A[p][p] = c * c * app - 2 * s * c * apq + s * s * aqq;
                A[q][q] = s * s * app + 2 * s * c * apq + c * c * aqq;
                A[p][q] = A[q][p] = 0;
                for (let k = 0; k < 3; k++) {
                    if (k !== p && k !== q) {
                        const akp = A[k][p], akq = A[k][q];
                        A[k][p] = A[p][k] = c * akp - s * akq;
                        A[k][q] = A[q][k] = s * akp + c * akq;
                    }
                    const vkp = V[k][p], vkq = V[k][q];
                    V[k][p] = c * vkp - s * vkq;
                    V[k][q] = s * vkp + c * vkq;
                }
            }
            // Sort eigenvalues descending
            const order = [0, 1, 2].sort((a, b) => A[b][b] - A[a][a]);
            const vals = order.map((i) => A[i][i]);
            const vecs = [
                [V[0][order[0]], V[0][order[1]], V[0][order[2]]],
                [V[1][order[0]], V[1][order[1]], V[1][order[2]]],
                [V[2][order[0]], V[2][order[1]], V[2][order[2]]]
            ];
            return { vals, vecs };
        },

        det3(M) {
            return M[0][0] * (M[1][1] * M[2][2] - M[1][2] * M[2][1])
                - M[0][1] * (M[1][0] * M[2][2] - M[1][2] * M[2][0])
                + M[0][2] * (M[1][0] * M[2][1] - M[1][1] * M[2][0]);
        },

        // Solve optimal R, t minimizing sum || (R * mob_i + t) - ref_i ||^2
        solve(refPts, mobPts) {
            const n = refPts.length;
            if (n < 3) throw new Error('At least 3 matched backbone atoms are required to align');
            let rx = 0, ry = 0, rz = 0, mx = 0, my = 0, mz = 0;
            for (let i = 0; i < n; i++) {
                rx += refPts[i].x; ry += refPts[i].y; rz += refPts[i].z;
                mx += mobPts[i].x; my += mobPts[i].y; mz += mobPts[i].z;
            }
            const cR = [rx / n, ry / n, rz / n];
            const cM = [mx / n, my / n, mz / n];

            // H = sum (mob_i - cM) * (ref_i - cR)^T   (3x3)
            const H = [[0, 0, 0], [0, 0, 0], [0, 0, 0]];
            for (let i = 0; i < n; i++) {
                const p = [mobPts[i].x - cM[0], mobPts[i].y - cM[1], mobPts[i].z - cM[2]];
                const q = [refPts[i].x - cR[0], refPts[i].y - cR[1], refPts[i].z - cR[2]];
                for (let r = 0; r < 3; r++) {
                    for (let c = 0; c < 3; c++) H[r][c] += p[r] * q[c];
                }
            }

            // Symmetric HtH = H^T * H; eigenvectors are V (columns)
            const HtH = [[0, 0, 0], [0, 0, 0], [0, 0, 0]];
            for (let r = 0; r < 3; r++) {
                for (let c = 0; c < 3; c++) {
                    HtH[r][c] = H[0][r] * H[0][c] + H[1][r] * H[1][c] + H[2][r] * H[2][c];
                }
            }
            const { vals, vecs: V } = this.jacobi3x3(HtH);
            const U = [[0, 0, 0], [0, 0, 0], [0, 0, 0]];
            for (let col = 0; col < 3; col++) {
                const sigma = Math.sqrt(Math.max(0, vals[col]));
                if (sigma > 1e-9) {
                    for (let r = 0; r < 3; r++) {
                        U[r][col] = (H[r][0] * V[0][col] + H[r][1] * V[1][col] + H[r][2] * V[2][col]) / sigma;
                    }
                }
            }
            // If rank 2 (planar), complete 3rd column of U via cross product
            if (vals[2] <= 1e-9) {
                U[0][2] = U[1][0] * U[2][1] - U[2][0] * U[1][1];
                U[1][2] = U[2][0] * U[0][1] - U[0][0] * U[2][1];
                U[2][2] = U[0][0] * U[1][1] - U[1][0] * U[0][1];
            }

            // R = V * diag(1, 1, sign) * U^T
            const buildR = (sign) => {
                const R = [[0, 0, 0], [0, 0, 0], [0, 0, 0]];
                const d = [1, 1, sign];
                for (let r = 0; r < 3; r++) {
                    for (let c = 0; c < 3; c++) {
                        R[r][c] = V[r][0] * d[0] * U[c][0] + V[r][1] * d[1] * U[c][1] + V[r][2] * d[2] * U[c][2];
                    }
                }
                return R;
            };

            let R = buildR(1);
            if (this.det3(R) < 0) R = buildR(-1);

            const t = [
                cR[0] - (R[0][0] * cM[0] + R[0][1] * cM[1] + R[0][2] * cM[2]),
                cR[1] - (R[1][0] * cM[0] + R[1][1] * cM[1] + R[1][2] * cM[2]),
                cR[2] - (R[2][0] * cM[0] + R[2][1] * cM[1] + R[2][2] * cM[2])
            ];

            let sqSum = 0;
            const perResidue = [];
            for (let i = 0; i < n; i++) {
                const m = mobPts[i], r = refPts[i];
                const ax = R[0][0] * m.x + R[0][1] * m.y + R[0][2] * m.z + t[0];
                const ay = R[1][0] * m.x + R[1][1] * m.y + R[1][2] * m.z + t[1];
                const az = R[2][0] * m.x + R[2][1] * m.y + R[2][2] * m.z + t[2];
                const d2 = (ax - r.x) ** 2 + (ay - r.y) ** 2 + (az - r.z) ** 2;
                sqSum += d2;
                perResidue.push({ chain: m.chain, resi: m.resi, dist: Math.sqrt(d2) });
            }
            return { R, t, rmsd: Math.sqrt(sqSum / n), pairs: n, perResidue };
        },

        applyTransformToText(text, R, t) {
            const isCif = /(^|\n)\s*(data_|loop_)|_atom_site\./.test(text.slice(0, 4000));
            const lines = text.split(/\r?\n/);
            if (!isCif) {
                return lines.map((line) => {
                    if (!(line.startsWith('ATOM  ') || line.startsWith('HETATM')) || line.length < 54) return line;
                    const x = parseFloat(line.substring(30, 38));
                    const y = parseFloat(line.substring(38, 46));
                    const z = parseFloat(line.substring(46, 54));
                    if (Number.isNaN(x) || Number.isNaN(y) || Number.isNaN(z)) return line;
                    const nx = (R[0][0] * x + R[0][1] * y + R[0][2] * z + t[0]).toFixed(3).padStart(8);
                    const ny = (R[1][0] * x + R[1][1] * y + R[1][2] * z + t[1]).toFixed(3).padStart(8);
                    const nz = (R[2][0] * x + R[2][1] * y + R[2][2] * z + t[2]).toFixed(3).padStart(8);
                    return line.substring(0, 30) + nx + ny + nz + line.substring(54);
                }).join('\n');
            }

            let inLoop = false, fields = [], col = {};
            return lines.map((raw) => {
                const ln = raw.trim();
                if (ln === 'loop_') { inLoop = true; fields = []; col = {}; return raw; }
                if (ln.indexOf('_atom_site.') === 0) {
                    col[ln.slice(11).split(/\s+/)[0]] = fields.length;
                    fields.push(ln); inLoop = true; return raw;
                }
                if (!inLoop || !fields.length || col.Cartn_x == null) return raw;
                if (!ln || ln[0] === '#' || ln[0] === '_') { inLoop = false; return raw; }
                const parts = ln.split(/\s+/);
                if (parts.length < fields.length) return raw;
                const x = parseFloat(parts[col.Cartn_x]);
                const y = parseFloat(parts[col.Cartn_y]);
                const z = parseFloat(parts[col.Cartn_z]);
                if (Number.isNaN(x) || Number.isNaN(y) || Number.isNaN(z)) return raw;
                parts[col.Cartn_x] = (R[0][0] * x + R[0][1] * y + R[0][2] * z + t[0]).toFixed(3);
                parts[col.Cartn_y] = (R[1][0] * x + R[1][1] * y + R[1][2] * z + t[1]).toFixed(3);
                parts[col.Cartn_z] = (R[2][0] * x + R[2][1] * y + R[2][2] * z + t[2]).toFixed(3);
                return parts.join(' ');
            }).join('\n');
        },

        alignTexts(refText, mobText) {
            const refAll = this.extractBackbone(refText);
            const mobAll = this.extractBackbone(mobText);
            if (refAll.length < 3 || mobAll.length < 3) {
                throw new Error('Both structures need at least 3 protein/nucleic backbone residues for Cα alignment');
            }
            const refMap = new Map();
            refAll.forEach((p) => refMap.set(p.key, p));

            let matchedRef = [], matchedMob = [];
            mobAll.forEach((m) => {
                const r = refMap.get(m.key);
                if (r) { matchedRef.push(r); matchedMob.push(m); }
            });

            // Fallback: match by residue number ignoring chain, or sequential order
            if (matchedRef.length < 4) {
                matchedRef = []; matchedMob = [];
                const refByNum = new Map();
                refAll.forEach((p) => { if (!refByNum.has(p.resi)) refByNum.set(p.resi, p); });
                mobAll.forEach((m) => {
                    const r = refByNum.get(m.resi);
                    if (r) { matchedRef.push(r); matchedMob.push(m); }
                });
            }
            if (matchedRef.length < 4) {
                const k = Math.min(refAll.length, mobAll.length);
                matchedRef = refAll.slice(0, k);
                matchedMob = mobAll.slice(0, k);
            }

            const result = this.solve(matchedRef, matchedMob);
            const alignedText = this.applyTransformToText(mobText, result.R, result.t);
            return Object.assign(result, { alignedText });
        }
    };

    /* ======================================================================
       Secondary Structure Inference Fallback (Phi/Psi for Predicted Models)
       ====================================================================== */

    function inferSecondaryStructureFromCoords(views, analysisData) {
        if (!analysisData || !analysisData.residueDetails || !analysisData.residueDetails.length) return;
        const ss = analysisData.secondaryStructure || { helix: 0, sheet: 0, coil: 0, total: 0 };
        // Only infer if file had no HELIX/SHEET annotations at all
        if (ss.helix > 0 || ss.sheet > 0) return;

        const prot = analysisData.residueDetails.filter((r) => r.isProtein);
        if (prot.length < 4) return;
        let helix = 0, sheet = 0, coil = 0;
        for (let i = 0; i < prot.length; i++) {
            let assigned = 'coil';
            if (i > 0 && i < prot.length - 1) {
                const prev = prot[i - 1], curr = prot[i], next = prot[i + 1];
                if (prev.chain === curr.chain && curr.chain === next.chain) {
                    const pC = prev.atoms.find((a) => a.atomName === 'C');
                    const cN = curr.atoms.find((a) => a.atomName === 'N');
                    const cCA = curr.atoms.find((a) => a.atomName === 'CA');
                    const cC = curr.atoms.find((a) => a.atomName === 'C');
                    const nN = next.atoms.find((a) => a.atomName === 'N');
                    if (pC && cN && cCA && cC && nN && typeof views._dihedralAngle === 'function') {
                        const phi = views._dihedralAngle(pC, cN, cCA, cC);
                        const psi = views._dihedralAngle(cN, cCA, cC, nN);
                        if (Number.isFinite(phi) && Number.isFinite(psi)) {
                            if (phi >= -100 && phi <= -30 && psi >= -75 && psi <= -5) assigned = 'helix';
                            else if (phi >= -170 && phi <= -60 && (psi >= 85 || psi <= -150)) assigned = 'sheet';
                        }
                    }
                }
            }
            prot[i].ss = assigned;
            if (assigned === 'helix') helix++;
            else if (assigned === 'sheet') sheet++;
            else coil++;
        }
        // Sync sequences map too
        Object.keys(analysisData.sequences || {}).forEach((ch) => {
            const lookup = new Map();
            prot.filter((r) => r.chain === ch).forEach((r) => lookup.set(r.num, r.ss));
            analysisData.sequences[ch].forEach((entry) => {
                if (lookup.has(entry.num)) entry.ss = lookup.get(entry.num);
            });
        });
        analysisData.secondaryStructure = { helix, sheet, coil, total: helix + sheet + coil };
    }

    /* ======================================================================
       Physicochemical Protein Properties Calculator
       ====================================================================== */

    const AA_WEIGHTS = {
        A: 71.0788, R: 156.1875, N: 114.1038, D: 115.0886, C: 103.1388,
        E: 129.1155, Q: 128.1307, G: 57.0519, H: 137.1411, I: 113.1594,
        L: 113.1594, K: 128.1741, M: 131.1926, F: 147.1766, P: 97.1167,
        S: 87.0782, T: 101.1051, W: 186.2132, Y: 163.1760, V: 99.1326
    };
    const AA_HYDRO = {
        A: 1.8, R: -4.5, N: -3.5, D: -3.5, C: 2.5, Q: -3.5, E: -3.5, G: -0.4,
        H: -3.2, I: 4.5, L: 3.8, K: -3.9, M: 1.9, F: 2.8, P: -1.6, S: -0.8,
        T: -0.7, W: -0.9, Y: -1.3, V: 4.2
    };

    function computeProteinMetrics(analysisData) {
        const prot = (analysisData && analysisData.proteinResidues) || [];
        if (!prot.length) return null;
        const counts = {};
        let mw = 18.01528 * Math.max(1, analysisData.chainCount || 1);
        let hydroSum = 0;
        prot.forEach((r) => {
            const c = r.code || 'X';
            counts[c] = (counts[c] || 0) + 1;
            mw += (AA_WEIGHTS[c] || 110);
            hydroSum += (AA_HYDRO[c] || 0);
        });
        const n = prot.length;
        const gravy = hydroSum / n;
        const molPct = (k) => ((counts[k] || 0) / n) * 100;
        const aliphatic = molPct('A') + 2.9 * molPct('V') + 3.9 * (molPct('I') + molPct('L'));
        const extinction = (counts.W || 0) * 5500 + (counts.Y || 0) * 1490 + Math.floor((counts.C || 0) / 2) * 125;

        const chargeAt = (pH) => {
            const chains = Math.max(1, analysisData.chainCount || 1);
            let q = chains / (1 + Math.pow(10, pH - 9.6)) - chains / (1 + Math.pow(10, 2.34 - pH));
            q += (counts.K || 0) / (1 + Math.pow(10, pH - 10.53));
            q += (counts.R || 0) / (1 + Math.pow(10, pH - 12.48));
            q += (counts.H || 0) / (1 + Math.pow(10, pH - 6.0));
            q -= (counts.D || 0) / (1 + Math.pow(10, 3.86 - pH));
            q -= (counts.E || 0) / (1 + Math.pow(10, 4.25 - pH));
            q -= (counts.C || 0) / (1 + Math.pow(10, 8.33 - pH));
            q -= (counts.Y || 0) / (1 + Math.pow(10, 10.07 - pH));
            return q;
        };
        let lo = 1, hi = 14;
        for (let iter = 0; iter < 30; iter++) {
            const mid = (lo + hi) / 2;
            if (chargeAt(mid) > 0) lo = mid; else hi = mid;
        }
        const pI = (lo + hi) / 2;
        const netCharge = chargeAt(7.4);

        const hydroCount = ['A', 'V', 'I', 'L', 'M', 'F', 'W', 'P'].reduce((s, k) => s + (counts[k] || 0), 0);
        const polarCount = ['S', 'T', 'N', 'Q', 'Y', 'C', 'G'].reduce((s, k) => s + (counts[k] || 0), 0);
        const posCount = ['K', 'R', 'H'].reduce((s, k) => s + (counts[k] || 0), 0);
        const negCount = ['D', 'E'].reduce((s, k) => s + (counts[k] || 0), 0);

        return {
            mwKDa: mw / 1000,
            pI,
            netCharge,
            gravy,
            aliphatic,
            extinction,
            counts,
            n,
            hydroPct: (hydroCount / n) * 100,
            polarPct: (polarCount / n) * 100,
            posPct: (posCount / n) * 100,
            negPct: (negCount / n) * 100
        };
    }

    /* ======================================================================
       Parse NGL-style selection strings returned by /api/analysis/deep
       e.g., "(42-55:A) or (78:A) or (12-19:B)" -> [{chain, start, end}]
       ====================================================================== */

    function parseBackendSelection(selStr) {
        const out = [];
        if (!selStr) return out;
        const parts = String(selStr).replace(/[()]/g, ' ').split(/\bor\b|,/i);
        parts.forEach((tok) => {
            const s = tok.trim();
            if (!s) return;
            const m = s.match(/^(\d+)(?:\s*-\s*(\d+))?(?:\s*:\s*([A-Za-z0-9_]+))?$/);
            if (m) {
                const start = parseInt(m[1], 10);
                const end = m[2] ? parseInt(m[2], 10) : start;
                const chain = m[3] || 'A';
                out.push({ chain, start, end });
                return;
            }
            const m2 = s.match(/^([A-Za-z0-9_]+)\s*:\s*(\d+)(?:\s*-\s*(\d+))?$/);
            if (m2) {
                const start = parseInt(m2[2], 10);
                const end = m2[3] ? parseInt(m2[3], 10) : start;
                out.push({ chain: m2[1], start, end });
            }
        });
        return out;
    }

    /* ======================================================================
       Workbench Controller
       ====================================================================== */

    // Keep each scene's center, scale and clipping envelope when comparing
    // unrelated coordinate systems. Exact mode is for already aligned scenes.
    function linkedCamera(snapshot, source, destination, exact) {
        if (exact) return snapshot;
        if (!(source?.radius > 0 && destination?.radius > 0)) return null;
        const ratio = destination.radius / source.radius;
        const transform = point => point.map((n, i) => destination.center[i] + (n - source.center[i]) * ratio);
        return { ...snapshot, position: transform(snapshot.position), target: transform(snapshot.target),
            radius: snapshot.radius * ratio, radiusMax: destination.radius };
    }

    function scaleMark(unitsPerPixel, available) {
        if (!Number.isFinite(unitsPerPixel) || unitsPerPixel <= 0 || available < 48) return null;
        const max = unitsPerPixel * Math.min(104, available);
        const unit = 10 ** Math.floor(Math.log10(max));
        const value = [5, 2, 1].find(n => n * unit <= max) * unit;
        return { label: Number(value.toPrecision(3)) + ' Å', width: value / unitsPerPixel };
    }

    function sameCamera(a, b) {
        return a && b && a.mode === b.mode &&
            ['position', 'target', 'up'].every(key => a[key].every((n, i) => Math.abs(n - b[key][i]) < 1e-5)) &&
            ['fov', 'radius', 'fog'].every(key => a[key] === b[key] || Math.abs(a[key] - b[key]) < 1e-5);
    }

    const navigationHTML = `
        <div class="mv-navigation" hidden>
            <div class="mv-scale" title="Scale at the camera target plane">
                <span class="mv-scale-line"></span><span class="mv-scale-label"></span>
            </div>
            <div class="mv-camera-tools" role="group" aria-label="View navigation">
                <button type="button" data-camera="back" title="Previous view ([)" aria-label="Previous view" disabled><svg viewBox="0 0 20 20"><path d="M8 5 3 10l5 5M3 10h14"/></svg></button>
                <button type="button" data-camera="forward" title="Next view (])" aria-label="Next view" disabled><svg viewBox="0 0 20 20"><path d="m12 5 5 5-5 5M17 10H3"/></svg></button>
                <span></span>
                <button type="button" data-camera="out" title="Zoom out (−)" aria-label="Zoom out"><svg viewBox="0 0 20 20"><path d="M4 10h12"/></svg></button>
                <button type="button" data-camera="fit" title="Fit scene (R)" aria-label="Fit scene"><svg viewBox="0 0 20 20"><path d="M3 8V3h5m4 0h5v5m0 4v5h-5m-4 0H3v-5"/><circle cx="10" cy="10" r="2.5"/></svg></button>
                <button type="button" data-camera="in" title="Zoom in (+)" aria-label="Zoom in"><svg viewBox="0 0 20 20"><path d="M4 10h12M10 4v12"/></svg></button>
                <span></span>
                <button type="button" data-camera="iso" title="Isometric view (I)" aria-label="Isometric view">ISO</button>
            </div>
        </div>`;

    function bindNavigation(viewer, side, workbench) {
        const host = viewer.container;
        const frame = host.parentElement;
        const hud = frame.querySelector('.mv-navigation');
        const bar = hud.querySelector('.mv-scale');
        const line = bar.querySelector('.mv-scale-line');
        const label = bar.querySelector('.mv-scale-label');
        const back = hud.querySelector('[data-camera="back"]');
        const forward = hud.querySelector('[data-camera="forward"]');
        const life = new AbortController();
        const signal = life.signal;
        let history = [], index = -1, timer, raf, drawing, scene, canvas, last, dragging = false;
        const refresh = () => {
            back.disabled = index < 1;
            forward.disabled = index >= history.length - 1;
        };
        let alignOnSettle = side === 'right';
        function record() {
            // Loading a scene can trigger a deferred Mol* camera reset.
            if (alignOnSettle && workbench._cameraSide !== side) {
                alignOnSettle = false;
                workbench._syncCamera(workbench._cameraSide);
            }
            if (dragging || viewer._spinning || !viewer._hasLoadedStructure) return;
            const snap = viewer.getCameraSnapshot();
            if (!snap || sameCamera(snap, history[index])) return;
            history.splice(index + 1);
            history.push(snap);
            if (history.length > 40) history.shift();
            index = history.length - 1;
            refresh();
        }
        function settle() {
            clearTimeout(timer);
            if (!dragging && !viewer._spinning) timer = setTimeout(record, 320);
        }
        function activate() {
            alignOnSettle = false;
            workbench._cameraSide = side;
            if (workbench._splitCompareOn) {
                frame.parentElement.querySelectorAll('.mv-viewport-wrap').forEach(el =>
                    el.classList.toggle('is-active-frame', el === frame));
            }
        }
        function act(action) {
            if (!viewer._hasLoadedStructure) return;
            activate();
            if (viewer._spinning) workbench.setSpin(false);
            record();
            if (action === 'back' || action === 'forward') {
                const next = index + (action === 'back' ? -1 : 1);
                if (!history[next]) return;
                index = next;
                const snap = history[index];
                if (viewer.getCameraMode() !== snap.mode) viewer.setCameraMode(snap.mode);
                viewer.setCameraSnapshot(snap, 0);
                refresh();
            } else if (action === 'fit') viewer.resetView();
            else if (action === 'iso') {
                viewer.setCameraMode('orthographic');
                viewer.setCameraOrientation('iso');
            }
            else {
                const snap = viewer.getCameraSnapshot();
                if (!snap) return;
                const delta = snap.position.map((n, i) => n - snap.target[i]);
                const distance = Math.hypot(...delta);
                if (!distance) return;
                const scale = Math.max(0.01 / distance, action === 'in' ? 0.8 : 1.25);
                viewer.setCameraSnapshot({ ...snap, position: delta.map((d, i) => snap.target[i] + d * scale) }, 0);
            }
        }
        function render() {
            raf = 0;
            if (!host.isConnected || !host.clientWidth || !viewer._hasLoadedStructure || viewer._contextLost) return;
            const snap = viewer.getCameraSnapshot();
            if (!snap || !canvas?.camera || !(snap.radiusMax > 0)) return;
            hud.hidden = false;
            const cam = canvas.camera;
            const px = cam.getPixelSize?.(snap.target) * cam.viewport?.height / host.clientHeight;
            const mark = scaleMark(px, host.clientWidth * 0.26);
            bar.hidden = !mark;
            if (mark) {
                line.style.width = mark.width.toFixed(2) + 'px';
                if (label.textContent !== mark.label) label.textContent = mark.label;
            }
            if (sameCamera(snap, last)) return;
            last = snap;
            if (side === 'left') {
                frame.closest('.mv-workbench')?.querySelectorAll('[data-mv-proj]').forEach(btn =>
                    btn.classList.toggle('active', btn.dataset.mvProj === snap.mode));
                document.getElementById('mv-rail-ortho')?.classList.toggle('active', snap.mode === 'orthographic');
            }
            settle();
            workbench._syncCamera(side, snap);
        }
        function schedule() {
            if (!raf && !signal.aborted) raf = requestAnimationFrame(render);
        }
        function bind() {
            if (scene !== viewer._currentSource || !viewer._hasLoadedStructure) {
                scene = viewer._currentSource;
                alignOnSettle = side === 'right';
                history = [];
                index = -1;
                last = null;
                clearTimeout(timer);
                hud.hidden = true;
                refresh();
            }
            const next = viewer.instance?.plugin?.canvas3d;
            if (next && canvas !== next) {
                drawing?.unsubscribe();
                canvas = next;
                drawing = (canvas.didDraw || canvas.camera?.stateChanged)?.subscribe(schedule);
            }
            schedule();
        }
        hud.addEventListener('click', e => {
            const btn = e.target.closest('[data-camera]');
            if (btn) act(btn.dataset.camera);
        }, { signal });
        host.addEventListener('phonos:viewport-ready', bind, { signal });
        host.addEventListener('pointerdown', () => { activate(); record(); dragging = true; }, { signal, capture: true });
        host.addEventListener('wheel', activate, { signal, passive: true, capture: true });
        ['pointerup', 'pointercancel', 'blur'].forEach(name => window.addEventListener(name, () => {
            if (dragging) { dragging = false; settle(); }
        }, { signal, capture: true }));
        bind();
        return { act, activate, bind, destroy() {
            life.abort();
            clearTimeout(timer);
            cancelAnimationFrame(raf);
            drawing?.unsubscribe();
        } };
    }

    const PhonosVisualizerWorkbench = {
        _views: null,
        _activeTab: 'scene',
        _activeAnalysisSubtab: 'overview',
        _seqColorMode: 'plddt',
        _seqChainFilter: 'all',
        _seqRangeAnchor: null,
        _selectedRange: null,
        _customSelections: [],
        _bookmarks: [],
        _lastPickedInfo: null,
        _activeOverlayMode: 'off',
        _legendDismissed: false,
        _splitCompareOn: false,
        _splitViewer: null,
        _splitLinked: true,
        _cameraSide: 'left',
        _exactLink: false,
        _modelPlayTimer: null,
        _sdfPoses: null,
        _plots3DSync: true,
        _plotsDockedSplit: false,
        _cmapChainFilter: 'all',
        _cmapSampled: [],
        _plotHoverTimer: null,
        _plotPinnedResidue: null,
        _plotHoverResidue: null,

        /* ---- SVG Icon Helpers ---- */
        icons: {
            cursor: '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M4 4l7 16 2.5-6.5L20 11z"/></svg>',
            ruler: '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M4 20L20 4"/><circle cx="4" cy="20" r="2"/><circle cx="20" cy="4" r="2"/></svg>',
            angle: '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M4 19L12 5L20 19"/><path d="M7.5 14a6 6 0 0 1 9 0"/></svg>',
            dihedral: '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polyline points="3 17 9 7 15 17 21 7"/><circle cx="3" cy="17" r="1.5"/><circle cx="9" cy="7" r="1.5"/><circle cx="15" cy="17" r="1.5"/><circle cx="21" cy="7" r="1.5"/></svg>',
            label: '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M20.59 13.41l-7.17 7.17a2 2 0 0 1-2.83 0L2 12V2h10l8.59 8.59a2 2 0 0 1 0 2.82z"/><line x1="7" y1="7" x2="7.01" y2="7"/></svg>',
            clear: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg>',
            spin: '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M21.5 2v6h-6M2.5 22v-6h6M2 11.5a10 10 0 0 1 18.8-4.3M22 12.5a10 10 0 0 1-18.8 4.3"/></svg>',
            reset: '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M3 12a9 9 0 1 0 9-9 9.75 9.75 0 0 0-6.74 2.74L3 8"/><path d="M3 3v5h5"/></svg>',
            ortho: '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M21 16V8l-9-5-9 5v8l9 5 9-5z"/><polyline points="3.27 6.96 12 12 20.73 6.96"/><line x1="12" y1="22" x2="12" y2="12"/></svg>',
            seq: '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="3" y="4" width="18" height="16"/><line x1="3" y1="12" x2="21" y2="12"/><line x1="8" y1="12" x2="8" y2="20"/><line x1="14" y1="12" x2="14" y2="20"/></svg>',
            fullscreen: '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M8 3H5a2 2 0 0 0-2 2v3m18 0V5a2 2 0 0 0-2-2h-3m0 18h3a2 2 0 0 0 2-2v-3M3 16v3a2 2 0 0 0 2 2h3"/></svg>',
            panelRight: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="3" y="3" width="18" height="18"/><line x1="15" y1="3" x2="15" y2="21"/></svg>'
        },

        /* ---- Mount Full Workbench into Views.contentArea ---- */
        async mount(views) {
            this._views = views;
            const seq = views._loadSeq;
            const state = views.molecularVisualizerState;

            views.cleanupMolVisRuntime();
            this.cleanup();

            if (views.contentArea) views.contentArea.classList.add('mol-vis-active');

            let projects = [];
            try {
                projects = await global.API.get('/api/projects');
                if (!Array.isArray(projects)) projects = [];
            } catch (e) {
                if (views.isStaleLoad(seq)) return;
                console.error('[MolVis] Failed to load projects', e);
                toast('error', 'Failed to load projects');
            }
            if (views.isStaleLoad(seq)) return;
            state.projects = projects;

            this._loadPersistedBookmarks();
            const availW = (views.contentArea && views.contentArea.clientWidth) || window.innerWidth || 1280;
            const defaultW = availW < 1100 ? Math.min(325, Math.max(285, Math.round(availW * 0.36))) : 370;
            const sidebarWidth = Math.min(Math.max(state.sidebarWidth || defaultW, 285), Math.max(340, Math.round(availW * 0.48)));

            views.contentArea.innerHTML = this._buildShellHTML(views, projects, sidebarWidth);

            // Wire legacy + upgraded event handlers
            views.initMolecularVisualizerEvents();
            this._bindWorkbenchEvents();

            // Load pending target if navigated from job/file/project
            const handledPending = await views.loadPendingMolVisTarget();
            if (!handledPending) {
                try { await views.clearMolVisPersistedStructure(); } catch (e) {}
            }
        },

        cleanup() {
            this._welcomeObserver?.disconnect();
            this._inspectorObserver?.disconnect();
            this._restoreSequence = false;
            this._autoCollapsedFor2D = false;
            this._stopModelPlayback();
            this._leftNav?.destroy();
            this._rightNav?.destroy();
            this._leftNav = this._rightNav = null;
            this._cameraSide = 'left';
            this._splitLinked = true;
            this._exactLink = false;
            if (this._splitViewer) {
                try { this._splitViewer.destroy(); } catch (e) {}
                this._splitViewer = null;
            }
            this._splitCompareOn = false;
            this._autoCollapsedForSplit3D = false;
            this._lastPickedInfo = null;
            this._selectedRange = null;
            this._seqRangeAnchor = null;
            this._sdfPoses = null;
            this._activeOverlayMode = 'off';
            this._plotsDockedSplit = false;
            this._plotPinnedResidue = null;
            this._plotHoverResidue = null;
            this._cmapSampled = [];
            if (this._plotHoverTimer) { cancelAnimationFrame(this._plotHoverTimer); this._plotHoverTimer = null; }
            document.getElementById('mv-shortcuts-backdrop')?.remove();
        },

        /* ---- Build Complete Workbench Shell HTML ---- */
        _buildShellHTML(views, projects, sidebarWidth) {
            const ic = this.icons;
            return `
            <div class="molecular-visualizer-container mol-vis-shell mv-workbench mv-welcome" id="mv-workbench">
                <!-- TOP COMMAND BAR -->
                <header class="mv-topbar" role="toolbar" aria-label="3D Visualizer Toolbar">
                    <div class="mv-topbar-group">
                        <button type="button" class="mv-btn mv-btn-primary" id="mol-vis-hud-add-file" title="Add or load structure from Project, PC, or RCSB PDB">+ Add file</button>
                        <button type="button" class="mv-btn" id="mv-analytics" title="Analyze the primary structure as a table">Analytics ↗</button>
                        <input type="file" id="mol-vis-add-structure-input" accept=".pdb,.ent,.cif,.mmcif,.sdf,.mol,.mol2" multiple style="display:none;">
                        <div class="mv-struct-badge" id="mv-struct-badge" title="Active structure">
                            <span class="mv-struct-name" id="mol-vis-file-info">No file selected</span>
                            <span class="mv-struct-meta" id="mv-struct-meta"></span>
                        </div>
                    </div>

                    <div class="mv-topbar-group mv-topbar-center">
                        <div class="mv-preset-strip" aria-label="Quick style presets">
                            <button type="button" class="mv-btn" data-vis-preset="confidence" title="AlphaFold / pLDDT confidence">Conf</button>
                            <button type="button" class="mv-btn" data-vis-preset="pocket" title="Semi-transparent surface + ligand pocket spotlight">Pocket</button>
                            <button type="button" class="mv-btn" data-vis-preset="illustrative" title="Bold outlines + publication AO">Illustr</button>
                            <button type="button" class="mv-btn" data-vis-preset="hydrophobic" title="Hydrophobic molecular surface">Surface</button>
                            <button type="button" class="mv-btn" data-vis-preset="secondary" title="Secondary structure (Helix/Sheet/Coil)">2° Struct</button>
                            <button type="button" class="mv-btn" data-vis-preset="publication" title="Crisp white background + illustrative outlines">Pub White</button>
                        </div>
                    </div>

                    <div class="mv-topbar-group">
                        <!-- Camera Popover -->
                        <div class="mv-popover-anchor">
                            <button type="button" class="mv-btn" data-mv-popover="camera" title="Camera orientation, projection, axes & spin">Camera ▾</button>
                            <div class="mv-popover" id="mv-pop-camera" hidden>
                                <div class="mv-popover-title">
                                    <span>Camera &amp; Projection</span>
                                    <button type="button" class="mv-btn mv-btn-sm" data-mv-cam="reset">Reset (R)</button>
                                </div>
                                <div>
                                    <span class="mv-label">Standard Views</span>
                                    <div class="mv-popover-grid">
                                        <button type="button" class="mv-btn mv-btn-sm" data-mv-orient="front">Front +Z</button>
                                        <button type="button" class="mv-btn mv-btn-sm" data-mv-orient="back">Back −Z</button>
                                        <button type="button" class="mv-btn mv-btn-sm" data-mv-orient="top">Top +Y</button>
                                        <button type="button" class="mv-btn mv-btn-sm" data-mv-orient="bottom">Bot −Y</button>
                                        <button type="button" class="mv-btn mv-btn-sm" data-mv-orient="right">Right +X</button>
                                        <button type="button" class="mv-btn mv-btn-sm" data-mv-orient="left">Left −X</button>
                                    </div>
                                </div>
                                <div>
                                    <span class="mv-label">Projection</span>
                                    <div class="mv-popover-grid-2">
                                        <button type="button" class="mv-btn mv-btn-sm active" data-mv-proj="perspective">Perspective</button>
                                        <button type="button" class="mv-btn mv-btn-sm" data-mv-proj="orthographic">Orthographic</button>
                                    </div>
                                </div>
                                <div class="mv-popover-grid-2">
                                    <label style="display:flex;align-items:center;gap:6px;font-size:10.5px;cursor:pointer;"><input type="checkbox" id="mv-axes-toggle" style="accent-color:#10b981;"> 3D Axes</label>
                                    <label style="display:flex;align-items:center;gap:6px;font-size:10.5px;cursor:pointer;"><input type="checkbox" id="mv-pop-spin-toggle" style="accent-color:#10b981;"> Auto-Spin</label>
                                </div>
                                <div class="mv-slider-row">
                                    <div class="mv-slider-head"><span>Spin Speed</span><span id="mv-spin-speed-val">1.0×</span></div>
                                    <input type="range" id="mv-spin-speed" min="0.2" max="4" step="0.2" value="1">
                                </div>
                                <label class="mv-link-control" hidden>Compare cameras
                                    <select id="mv-link-space" class="mv-select">
                                        <option value="relative">Relative to each scene</option>
                                        <option value="exact">Exact coordinates</option>
                                    </select>
                                </label>
                                <button type="button" class="mv-btn mv-btn-primary mv-btn-sm" id="mv-save-bookmark-quick">+ Save View Bookmark</button>
                            </div>
                        </div>

                        <!-- Clip & Fog Popover -->
                        <div class="mv-popover-anchor">
                            <button type="button" class="mv-btn" data-mv-popover="clip" title="Near/Far Z-clipping slab & depth fog">Clip ▾</button>
                            <div class="mv-popover" id="mv-pop-clip" hidden>
                                <div class="mv-popover-title">
                                    <span>Clipping Slab &amp; Fog</span>
                                    <button type="button" class="mv-btn mv-btn-sm" id="mv-clip-reset">Reset</button>
                                </div>
                                <div class="mv-slider-row">
                                    <div class="mv-slider-head"><span>Slab Depth Slice</span><span id="mv-clip-slab-val">0%</span></div>
                                    <input type="range" id="mv-clip-slab" min="0" max="90" step="2" value="0">
                                </div>
                                <div class="mv-slider-row">
                                    <div class="mv-slider-head"><span>Near Plane Cut</span><span id="mv-clip-near-val">0%</span></div>
                                    <input type="range" id="mv-clip-near" min="0" max="85" step="2" value="0">
                                </div>
                                <div class="mv-slider-row">
                                    <div class="mv-slider-head"><span>Depth Fog</span><span id="mv-clip-fog-val">15%</span></div>
                                    <input type="range" id="mv-clip-fog" min="0" max="90" step="5" value="15">
                                </div>
                                <span class="mv-note">Slice front/back planes to peer inside buried binding pockets and channels.</span>
                            </div>
                        </div>

                        <button type="button" class="mv-btn" id="mv-split-3d-btn" title="Side-by-side 3D structure comparison with linked camera">Split 3D</button>
                        <button type="button" class="mv-btn" id="mol-vis-dock-diagram-btn" title="Open 2D Protein–Ligand Interaction Map side-by-side">2D Map</button>
                        <button type="button" class="mv-btn" id="mol-vis-3d-bonds-btn" title="Draw atom-specific 3D ligand interaction bonds">3D Bonds</button>

                        <!-- Export Popover -->
                        <div class="mv-popover-anchor">
                            <button type="button" class="mv-btn" data-mv-popover="export" title="Export images, coordinates, reports & workspace sessions">Export ▾</button>
                            <div class="mv-popover" id="mv-pop-export" hidden>
                                <div class="mv-popover-title"><span>Export &amp; Session</span></div>
                                <div>
                                    <span class="mv-label">PNG Image Capture</span>
                                    <div class="mv-popover-grid">
                                        <button type="button" class="mv-btn mv-btn-sm" data-mv-png="1">1× PNG</button>
                                        <button type="button" class="mv-btn mv-btn-sm mv-btn-primary" data-mv-png="2">2× PNG</button>
                                        <button type="button" class="mv-btn mv-btn-sm" data-mv-png="4">4× PNG</button>
                                    </div>
                                    <label style="display:flex;align-items:center;gap:6px;font-size:10px;margin-top:6px;cursor:pointer;color:var(--mv-text-dim);">
                                        <input type="checkbox" id="mv-export-transparent" style="accent-color:#10b981;"> Transparent background
                                    </label>
                                </div>
                                <div class="mv-popover-grid-2">
                                    <button type="button" class="mv-btn mv-btn-sm" id="mv-copy-png-btn">Copy PNG (C)</button>
                                    <button type="button" class="mv-btn mv-btn-sm" id="mv-export-coords-btn">Save PDB/CIF</button>
                                    <button type="button" class="mv-btn mv-btn-sm" id="mv-export-report-btn">Analysis JSON</button>
                                    <button type="button" class="mv-btn mv-btn-sm" id="mv-save-session-btn">Save Session</button>
                                </div>
                                <button type="button" class="mv-btn mv-btn-sm" id="mv-load-session-btn">Load Session JSON…</button>
                                <input type="file" id="mv-load-session-input" accept=".json" style="display:none;">
                            </div>
                        </div>

                        <button type="button" class="mv-btn" id="mv-native-molstar-btn" title="Toggle Mol*'s full native power-user panels">Mol*</button>
                        <button type="button" class="mv-btn mv-btn-icon" id="mv-shortcuts-btn" aria-label="Viewer controls and shortcuts" title="Viewer controls and shortcuts (?)">?</button>
                        <button type="button" class="mv-btn mv-btn-icon active" id="mv-toggle-inspector-btn" aria-controls="mol-vis-sidebar" aria-label="Toggle inspector" title="Show / hide right inspector panel">${ic.panelRight}<span>Panels</span></button>
                    </div>
                </header>

                <!-- MAIN WORKSPACE BODY -->
                <div class="mv-body">
                    <!-- LEFT SLIM TOOL RAIL -->
                    <nav class="mv-tool-rail" aria-label="3D Viewport Tools">
                        <button type="button" class="mv-rail-btn active" data-mv-tool="select" title="Inspect / Pick Residue (Esc)">${ic.cursor}</button>
                        <button type="button" class="mv-rail-btn" data-mv-tool="distance" title="Measure 3D Distance — 2 atoms (M)">${ic.ruler}</button>
                        <button type="button" class="mv-rail-btn" data-mv-tool="angle" title="Measure 3D Angle — 3 atoms (A)">${ic.angle}</button>
                        <button type="button" class="mv-rail-btn" data-mv-tool="dihedral" title="Measure 3D Dihedral Torsion — 4 atoms (T)">${ic.dihedral}</button>
                        <button type="button" class="mv-rail-btn" data-mv-tool="label" title="Pin 3D Atom/Residue Label (L)">${ic.label}</button>
                        <button type="button" class="mv-rail-btn" id="mv-rail-clear-meas" title="Clear all 3D measurements &amp; labels">${ic.clear}</button>
                        <div class="mv-rail-sep"></div>
                        <button type="button" class="mv-rail-btn" id="mv-rail-spin" title="Toggle Auto-Spin (S)">${ic.spin}</button>
                        <button type="button" class="mv-rail-btn" id="mv-rail-reset" title="Reset Camera &amp; Focus (R)">${ic.reset}</button>
                        <button type="button" class="mv-rail-btn" id="mv-rail-ortho" title="Toggle Orthographic / Perspective (O)">${ic.ortho}</button>
                        <div class="mv-rail-spacer"></div>
                        <button type="button" class="mv-rail-btn" id="mv-rail-seq" title="Toggle Bottom Sequence Ruler (V)">${ic.seq}</button>
                        <button type="button" class="mv-rail-btn" id="mv-rail-fullscreen" title="Fullscreen Workbench (F)">${ic.fullscreen}</button>
                    </nav>

                    <!-- CENTER: 3D STAGE(S) + SPLIT 2D + BOTTOM SEQUENCE RULER -->
                    <div class="mv-center-col">
                        <div class="mv-tool-guide">
                            <strong id="mv-guide-mode">Inspect</strong>
                            <span id="mv-guide-info" role="status">Drag to rotate · Scroll to zoom · Shift + drag to pan</span>
                            <button type="button" class="mv-btn mv-btn-sm" id="mv-guide-help">Controls <kbd>?</kbd></button>
                        </div>
                        <div class="mv-stage-row" id="mol-vis-viewport-area">
                            <!-- PRIMARY 3D STAGE -->
                            <main id="mol-vis-main" class="mv-viewport-wrap is-active-frame">
                                <div id="mol-vis-viewport" class="mv-canvas-host"></div>
                                ${navigationHTML}

                                <div class="mv-split-frame-bar" id="mv-split-bar-left" hidden>
                                    <span style="color:#34d399;font-weight:700;">LEFT · PRIMARY</span>
                                    <span id="mv-split-name-left" style="color:var(--mv-text-dim);max-width:140px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;"></span>
                                </div>

                                <!-- TOP-RIGHT COLOR SCALE LEGEND -->
                                <div class="mv-legend-hud" id="mv-legend-hud" hidden></div>

                                <!-- BOTTOM-LEFT UNIFIED TELEMETRY & PICK ACTION BAR -->
                                <div class="mv-telemetry-bar" id="mv-telemetry-bar" hidden>
                                    <span id="mv-telemetry-text"></span>
                                    <span class="mv-telemetry-actions" id="mv-telemetry-actions" hidden>
                                        <button type="button" class="mv-btn mv-btn-sm" data-mv-pick-act="focus">Focus</button>
                                        <button type="button" class="mv-btn mv-btn-sm" data-mv-pick-act="pocket">Pocket 5Å</button>
                                        <button type="button" class="mv-btn mv-btn-sm" data-mv-pick-act="label">Label</button>
                                        <button type="button" class="mv-btn mv-btn-sm" data-mv-pick-act="isolate">Isolate</button>
                                        <button type="button" class="mv-btn mv-btn-sm" data-mv-pick-act="clear" title="Clear focus">×</button>
                                    </span>
                                </div>

                                <!-- BOTTOM-CENTER MODEL / POSE PLAYBACK BAR -->
                                <div class="mv-model-bar" id="mv-model-bar" hidden>
                                    <button type="button" class="mv-btn mv-btn-sm" id="mv-model-prev" title="Previous model/pose">◀</button>
                                    <button type="button" class="mv-btn mv-btn-sm mv-btn-primary" id="mv-model-play" title="Play / Pause models">▶</button>
                                    <button type="button" class="mv-btn mv-btn-sm" id="mv-model-next" title="Next model/pose">▶|</button>
                                    <input type="range" id="mv-model-slider" min="0" max="0" value="0">
                                    <span id="mv-model-label">1 / 1</span>
                                </div>

                                <!-- BOTTOM-RIGHT LOADING PILL -->
                                <div id="mol-vis-loading" class="mv-loading-pill">
                                    <div class="spinner" style="width:13px;height:13px;border-width:2px;"></div>
                                    <span>Loading structure…</span>
                                </div>

                                <!-- DRAG & DROP OVERLAY -->
                                <div id="mol-vis-drop-overlay" class="mv-drop-overlay" hidden>
                                    <svg width="34" height="34" viewBox="0 0 24 24" fill="none" stroke="#34d399" stroke-width="2"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="17 8 12 3 7 8"/><line x1="12" y1="3" x2="12" y2="15"/></svg>
                                    <div style="font-size:13px;font-weight:700;font-family:var(--font-mono);">DROP STRUCTURE FILE(S) INTO SCENE</div>
                                    <div style="font-size:11px;color:var(--mv-muted);">.pdb, .ent, .cif, .mmcif, .sdf, .mol, .mol2 · Hold Shift to replace scene</div>
                                </div>

                                <!-- EMPTY STATE -->
                                <div id="mol-vis-empty" class="mv-empty-overlay">
                                    <div class="mv-empty-card">
                                        <div class="mv-welcome-title">
                                            <svg width="32" height="32" viewBox="0 0 32 32" fill="none" stroke="currentColor" stroke-width="2" stroke-linejoin="round" aria-hidden="true">
                                                <path d="M16 2 29 9.5V23L16 30 3 23V9.5ZM3 9.5 16 17 29 9.5M16 17V30"/>
                                            </svg>
                                            <h3>Open a structure</h3>
                                        </div>
                                        <p>Drop files here to compare them in one scene, or choose a source.</p>
                                        <div class="mv-empty-actions">
                                            <button type="button" class="mv-btn" id="mol-vis-empty-pc-btn" aria-label="Local files">
                                                <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 16V3m-5 5 5-5 5 5M3 15v4a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2v-4"/></svg>
                                                <span>Local files<small>Choose one or more files</small></span>
                                            </button>
                                            <button type="button" class="mv-btn" id="mol-vis-empty-project-btn" aria-label="Browse project">
                                                <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M3 5a2 2 0 0 1 2-2h5l3 4h6a2 2 0 0 1 2 2v10a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2ZM3 9h18"/></svg>
                                                <span>Browse project<small>Uploads and job results</small></span>
                                            </button>
                                            <button type="button" class="mv-btn" id="mol-vis-empty-pdb-btn" aria-label="RCSB PDB ID">
                                                <svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="10" cy="10" r="7"/><path d="m15 15 6 6"/></svg>
                                                <span>RCSB PDB ID<small>Look up a structure</small></span>
                                            </button>
                                        </div>
                                        <div class="mv-file-types" aria-label="Supported formats">PDB · ENT · CIF · mmCIF · SDF · MOL · MOL2</div>
                                        <div class="mv-empty-examples">
                                            <span>Examples</span>
                                            <button type="button" class="mv-btn mv-btn-sm" data-mv-quick-pdb="1CRN">1CRN</button>
                                            <button type="button" class="mv-btn mv-btn-sm" data-mv-quick-pdb="1UBQ">1UBQ</button>
                                            <button type="button" class="mv-btn mv-btn-sm" data-mv-quick-pdb="4HHB">4HHB</button>
                                            <button type="button" class="mv-btn mv-btn-sm" data-mv-quick-pdb="1ERE">1ERE (Ligand)</button>
                                        </div>
                                    </div>
                                </div>
                            </main>

                            <!-- SECONDARY SPLIT 3D COMPARE VIEWPORT -->
                            <section id="mv-viewport-secondary" class="mv-viewport-wrap mv-viewport-secondary" hidden>
                                <div id="mol-vis-viewport-2" class="mv-canvas-host"></div>
                                ${navigationHTML}
                                <div class="mv-split-frame-bar">
                                    <span style="color:#22d3ee;font-weight:700;">RIGHT · COMPARE</span>
                                    <span id="mv-split-name-right" style="color:var(--mv-text-dim);max-width:120px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">Empty</span>
                                    <button type="button" class="mv-btn mv-btn-sm mv-btn-primary" id="mv-split-load-pdb-btn">PDB</button>
                                    <button type="button" class="mv-btn mv-btn-sm" id="mv-split-load-pc-btn">PC</button>
                                    <input type="file" id="mv-split-file-input" accept=".pdb,.ent,.cif,.mmcif,.sdf,.mol,.mol2" style="display:none;">
                                    <label style="display:inline-flex;align-items:center;gap:4px;font-size:9.5px;cursor:pointer;color:var(--mv-text-dim);margin-left:4px;" title="Sync camera rotation & zoom between Left and Right viewports">
                                        <input type="checkbox" id="mv-split-link-cam" checked style="accent-color:#10b981;"> Link Cam
                                    </label>
                                </div>
                            </section>

                            <!-- SPLIT 2D LIGAND INTERACTION MAP PANE -->
                            <div class="mv-diagram-resize" id="mol-vis-diagram-resize" hidden title="Drag to resize 2D Protein–Ligand Map"></div>
                            <aside id="mol-vis-diagram-split" class="mol-vis-diagram-split" hidden>
                                <div class="mol-vis-diagram-split-head">
                                    <span style="font-family:var(--font-mono);font-size:10px;font-weight:700;letter-spacing:0.07em;text-transform:uppercase;color:#34d399;">2D Protein–Ligand Map</span>
                                    <div style="display:flex;align-items:center;gap:5px;">
                                        <button type="button" class="mv-btn mv-btn-sm" id="mol-vis-split-focus-pocket-btn" title="Zoom 3D viewport onto the active ligand binding pocket">Focus Pocket</button>
                                        <button type="button" class="mv-btn mv-btn-sm" id="mol-vis-undock-diagram-btn" title="Dock back into 2D Map tab">Dock</button>
                                    </div>
                                </div>
                                <div class="mol-vis-diagram-split-body" id="mol-vis-diagram-split-body"></div>
                            </aside>

                            <!-- SPLIT INTERACTIVE PLOTS ↔ 3D PANE -->
                            <aside id="mv-plots-split" class="mv-plots-split" hidden>
                                <div class="mol-vis-diagram-split-head">
                                    <span style="font-family:var(--font-mono);font-size:10px;font-weight:700;letter-spacing:0.07em;text-transform:uppercase;color:#22d3ee;">Interactive Plots ↔ 3D</span>
                                    <button type="button" class="mv-btn mv-btn-sm" id="mv-plots-undock-btn" title="Dock back into Analysis → Plots tab">Dock</button>
                                </div>
                                <div class="mv-plots-split-body" id="mv-plots-split-body"></div>
                            </aside>
                        </div>

                        <!-- BOTTOM SEQUENCE RULER RESIZE + DOCK -->
                        <div class="mv-seq-resize-handle" id="mv-seq-resize-handle" hidden title="Drag to resize sequence bar"></div>
                        <section class="mv-seq-dock" id="mv-seq-dock" hidden aria-label="Interactive Sequence Bar">
                            <div class="mv-seq-dock-head">
                                <div class="mv-seq-dock-group">
                                    <span class="mv-sequence-label">Sequence</span>
                                    <select id="mv-seq-chain-filter" class="mv-select" style="width:auto;height:22px;padding:0 6px;font-size:10px;">
                                        <option value="all">All Chains</option>
                                    </select>
                                    <select id="mv-seq-color-mode" class="mv-select" style="width:auto;height:22px;padding:0 6px;font-size:10px;">
                                        <option value="plddt">Color: pLDDT</option>
                                        <option value="ss">Color: 2° Struct</option>
                                        <option value="hydro">Color: Hydropathy</option>
                                        <option value="charge">Color: Charge</option>
                                        <option value="plain">Color: Plain</option>
                                    </select>
                                    <label style="display:inline-flex;align-items:center;gap:4px;font-size:9.5px;color:var(--mv-muted);cursor:pointer;">
                                        <input type="checkbox" id="mol-vis-seq-zoom" checked style="accent-color:#10b981;"> Zoom
                                    </label>
                                    <input type="checkbox" id="mol-vis-seq-conf" checked style="display:none;">
                                </div>
                                <div class="mv-seq-dock-group">
                                    <input type="search" id="mv-seq-search" class="mv-seq-search" placeholder="Jump 42 / A:10-30 / motif GXG…" title="Jump to residue (42), range (A:10-30), or amino-acid motif (GXGXXG, X=any)">
                                    <span id="mv-seq-search-status" style="font-family:var(--font-mono);font-size:9px;color:var(--mv-cyan);"></span>
                                    <span id="mv-seq-range-actions" hidden style="display:inline-flex;gap:4px;">
                                        <button type="button" class="mv-btn mv-btn-sm mv-btn-primary" id="mv-seq-focus-range">Focus</button>
                                        <button type="button" class="mv-btn mv-btn-sm" id="mv-seq-isolate-range">Isolate</button>
                                        <button type="button" class="mv-btn mv-btn-sm" id="mv-seq-clear-range">Clear</button>
                                    </span>
                                    <button type="button" class="mv-btn mv-btn-sm" id="mv-seq-close-btn" title="Collapse sequence bar">▾</button>
                                </div>
                            </div>
                            <div class="mv-seq-track-wrap" id="mol-vis-seq-body">
                                <div class="mv-note">Load a structure to inspect its sequence. Click a residue to focus · Shift+click to select a range.</div>
                            </div>
                        </section>
                    </div>

                    <!-- RIGHT RESIZE HANDLE -->
                    <div id="mol-vis-resize-handle" class="mv-resize-v" title="Drag to resize inspector"></div>

                    <!-- RIGHT 5-TAB INSPECTOR -->
                    <aside class="mol-vis-sidebar mv-inspector" id="mol-vis-sidebar" style="width:${sidebarWidth}px;flex:0 0 ${sidebarWidth}px;">
                        <nav class="mv-inspector-tabs" role="tablist" aria-label="Inspector sections">
                            <button type="button" class="mv-tab-btn active" data-mv-tab="scene" role="tab" aria-selected="true"><svg aria-hidden="true" viewBox="0 0 24 24"><path d="M2 7l10-5 10 5-10 5z M2 12l10 5 10-5 M2 17l10 5 10-5"/></svg>Scene <span class="mv-tab-badge" id="mv-badge-scene"></span></button>
                            <button type="button" class="mv-tab-btn" data-mv-tab="style" role="tab" aria-selected="false"><svg aria-hidden="true" viewBox="0 0 24 24"><path d="M3 6h5m4 0h9M3 18h10m4 0h4M8 3h4v6H8zM13 15h4v6h-4z"/></svg>Style</button>
                            <button type="button" class="mv-tab-btn" data-mv-tab="inspect" role="tab" aria-selected="false"><svg aria-hidden="true" viewBox="0 0 24 24"><path d="M17 10a7 7 0 1 1-14 0 7 7 0 1 1 14 0M15 15l6 6"/></svg>Inspect <span class="mv-tab-badge" id="mv-badge-inspect"></span></button>
                            <button type="button" class="mv-tab-btn" data-mv-tab="ligand" role="tab" aria-selected="false"><svg aria-hidden="true" viewBox="0 0 24 24"><path d="M4 7l8-5 8 5v10l-8 5-8-5zM8 9v6m4 3 5-3"/></svg>2D Map <span class="mv-tab-badge" id="mv-badge-ligand"></span></button>
                            <button type="button" class="mv-tab-btn" data-mv-tab="analysis" role="tab" aria-selected="false"><svg aria-hidden="true" viewBox="0 0 24 24"><path d="M3 3v18h18M8 16v-5m5 5V6m5 10V9"/></svg>Analysis</button>
                        </nav>

                        <label class="mv-target-bar" hidden>
                            File of interest
                            <select class="mv-select" id="mv-edit-file" title="Choose the file for Style and 2D Map"></select>
                        </label>
                        <div class="mv-inspector-body">
                            <!-- TAB 1: SCENE -->
                            <div class="mv-tab-pane" data-mv-pane="scene">
                                <div class="mv-card">
                                    <div class="mv-card-head">
                                        <span class="mv-card-title">Scene files <span id="mol-vis-scene-count" style="color:#34d399;"></span></span>
                                        <div style="display:flex;gap:4px;">
                                            <button type="button" class="mv-btn mv-btn-sm mv-btn-primary" id="mol-vis-scene-add-project-btn">+ Project</button>
                                            <button type="button" class="mv-btn mv-btn-sm" id="mol-vis-scene-add-btn">+ Files</button>
                                        </div>
                                    </div>
                                    <div class="mv-card-body">
                                        <div id="mol-vis-scene-tree" style="display:flex;flex-direction:column;gap:6px;">
                                            <div class="mv-note">No structures loaded. Click <strong>+ Add file</strong> or drop files onto the viewport.</div>
                                        </div>
                                        <div id="mol-vis-scene-bulk-actions" style="display:none;grid-template-columns:1fr 1fr;gap:6px;margin-top:2px;">
                                            <button type="button" class="mv-btn mv-btn-sm" id="mol-vis-scene-fit-all-btn">Fit All</button>
                                            <button type="button" class="mv-btn mv-btn-sm mv-btn-danger" id="mol-vis-scene-clear-overlays-btn">Clear Overlays</button>
                                        </div>
                                    </div>
                                </div>

                                <div class="mv-card">
                                    <div class="mv-card-head">
                                        <span class="mv-card-title">Chains</span>
                                        <button type="button" class="mv-btn mv-btn-sm" id="mv-chains-show-all">Show All</button>
                                    </div>
                                    <div class="mv-card-body" id="mv-chains-list">
                                        <div class="mv-note">Load a structure to manage individual chains.</div>
                                    </div>
                                </div>

                                <div class="mv-card">
                                    <div class="mv-card-head">
                                        <span class="mv-card-title">Ligands &amp; Small Molecules</span>
                                        <button type="button" class="mv-btn mv-btn-sm" id="mol-vis-zoom-ligand-btn" title="Zoom to detected ligand(s)">Zoom</button>
                                    </div>
                                    <div class="mv-card-body">
                                        <div id="mol-vis-structure-ligands-wrap" style="display:none;">
                                            <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:5px;">
                                                <span class="mv-label" style="margin:0;">Embedded in structure</span>
                                                <a href="#" id="mol-vis-structure-ligands-reset" style="font-size:10px;color:#34d399;">Reset focus</a>
                                            </div>
                                            <div id="mol-vis-structure-ligands" class="mol-vis-ligand-chips"></div>
                                        </div>
                                        <div id="interactions-panel" style="display:none;border:1px solid rgba(52,211,153,0.28);padding:8px;background:rgba(16,185,129,0.05);">
                                            <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:5px;">
                                                <span style="font-family:var(--font-mono);font-size:10px;font-weight:700;color:#34d399;text-transform:uppercase;">Contact Shell (≤4 Å)</span>
                                                <span style="display:flex;gap:4px;">
                                                    <button type="button" id="zoom-contacts-btn" class="mv-btn mv-btn-sm">Zoom</button>
                                                    <button type="button" id="close-interactions-btn" class="mv-btn mv-btn-sm">×</button>
                                                </span>
                                            </div>
                                            <div id="interactions-summary" style="font-size:10px;color:var(--mv-text-dim);margin-bottom:6px;"></div>
                                            <div id="interactions-list" style="font-size:10px;font-family:var(--font-mono);max-height:180px;overflow-y:auto;"></div>
                                        </div>
                                        <div>
                                            <label class="mv-label">Overlay Ligand (Docking Pose / SDF / MOL2)</label>
                                            <select class="mv-select" id="mol-vis-ligand-select" disabled>
                                                <option value="">Select project ligand file…</option>
                                            </select>
                                        </div>
                                        <label class="mv-btn mv-btn-sm" style="cursor:pointer;justify-content:center;">
                                            + Upload Ligand File (.sdf, .mol, .mol2, .pdb)
                                            <input type="file" id="mol-vis-ligand-upload" accept=".sdf,.mol,.mol2,.pdb,.ent" multiple style="display:none;">
                                        </label>
                                        <div id="mol-vis-ligand-list" class="mol-vis-ligand-chips" style="display:none;"></div>
                                    </div>
                                </div>

                                <div class="mv-card">
                                    <div class="mv-card-head">
                                        <span class="mv-card-title">Project files</span>
                                        <div style="display:flex;gap:3px;">
                                            <button type="button" id="source-jobs-btn" class="mv-btn mv-btn-sm source-toggle-btn active">Jobs</button>
                                            <button type="button" id="source-uploads-btn" class="mv-btn mv-btn-sm source-toggle-btn">Uploads</button>
                                        </div>
                                    </div>
                                    <div class="mv-card-body">
                                        <div>
                                            <label class="mv-label">Project</label>
                                            <select class="mv-select" id="mol-vis-project-select">
                                                <option value="">Select Project…</option>
                                                ${projects.map((p) => `<option value="${p.id}">${esc(p.name)}</option>`).join('')}
                                            </select>
                                        </div>
                                        <div id="job-outputs-section">
                                            <div style="display:flex;flex-direction:column;gap:7px;">
                                                <div>
                                                    <label class="mv-label">Completed Job</label>
                                                    <select class="mv-select" id="mol-vis-job-select" disabled>
                                                        <option value="">Select Job…</option>
                                                    </select>
                                                </div>
                                                <div>
                                                    <label class="mv-label">Output Structure</label>
                                                    <select class="mv-select" id="mol-vis-file-select" disabled>
                                                        <option value="">Select File…</option>
                                                    </select>
                                                </div>
                                                <button type="button" class="mv-btn mv-btn-sm mv-btn-primary" id="mol-vis-source-add-job-btn">+ Overlay Selected onto Scene</button>
                                            </div>
                                        </div>
                                        <div id="uploads-section" style="display:none;">
                                            <div style="display:flex;flex-direction:column;gap:7px;">
                                                <div>
                                                    <label class="mv-label">Uploaded Structure</label>
                                                    <select class="mv-select" id="mol-vis-upload-select" disabled>
                                                        <option value="">Select File…</option>
                                                    </select>
                                                </div>
                                                <button type="button" class="mv-btn mv-btn-sm mv-btn-primary" id="mol-vis-source-add-upload-btn">+ Overlay Selected onto Scene</button>
                                                <label class="mv-btn mv-btn-sm" style="cursor:pointer;justify-content:center;">
                                                    Upload Local Structure…
                                                    <input type="file" id="mol-vis-file-upload" accept=".pdb,.ent,.sdf,.mol2,.cif,.mmcif" multiple style="display:none;">
                                                </label>
                                            </div>
                                        </div>
                                    </div>
                                </div>
                            </div>

                            <!-- TAB 2: STYLE -->
                            <div class="mv-tab-pane" data-mv-pane="style" hidden>
                                <div class="mv-card">
                                    <div class="mv-card-head"><span class="mv-card-title">Appearance</span></div>
                                    <div class="mv-card-body" id="mol-vis-appearance-body">
                                        ${views.renderMolVisAppearanceControls()}
                                    </div>
                                </div>

                                <div class="mv-card">
                                    <div class="mv-card-head"><span class="mv-card-title">Molecular Components</span></div>
                                    <div class="mv-card-body">
                                        <div style="display:grid;grid-template-columns:1fr 1fr;gap:6px;font-size:11px;">
                                            <label style="display:flex;align-items:center;gap:6px;cursor:pointer;"><input type="checkbox" data-disp="polymer" checked style="accent-color:#10b981;"> Protein / NA</label>
                                            <label style="display:flex;align-items:center;gap:6px;cursor:pointer;"><input type="checkbox" data-disp="het" checked style="accent-color:#10b981;"> Ligands / Ions</label>
                                            <label style="display:flex;align-items:center;gap:6px;cursor:pointer;"><input type="checkbox" data-disp="water" style="accent-color:#10b981;"> Water (HOH)</label>
                                            <label style="display:flex;align-items:center;gap:6px;cursor:pointer;"><input type="checkbox" data-disp="carbs" style="accent-color:#10b981;"> Carbohydrates</label>
                                        </div>
                                        <div style="display:flex;align-items:center;justify-content:space-between;padding-top:6px;border-top:1px solid rgba(255,255,255,0.06);">
                                            <label style="display:flex;align-items:center;gap:6px;font-size:11px;cursor:pointer;"><input type="checkbox" id="mol-vis-disp-spin" style="accent-color:#10b981;"> Auto-spin turntable</label>
                                            <button type="button" class="mv-btn mv-btn-sm" id="mv-show-legend-btn">Show Legend</button>
                                        </div>
                                    </div>
                                </div>
                            </div>

                            <!-- TAB 3: INSPECT (SELECTIONS, MEASUREMENTS, BOOKMARKS) -->
                            <div class="mv-tab-pane" data-mv-pane="inspect" hidden>
                                <div class="mv-card">
                                    <div class="mv-card-head">
                                        <span class="mv-card-title">Selection &amp; Pocket Builder</span>
                                        <button type="button" class="mv-btn mv-btn-sm" id="mv-sel-clear-all">Reset Focus</button>
                                    </div>
                                    <div class="mv-card-body">
                                        <div style="display:grid;grid-template-columns:62px 1fr 1fr;gap:5px;">
                                            <div><label class="mv-label">Chain</label><input type="text" id="mv-sel-chain" class="mv-input" value="A" maxlength="4"></div>
                                            <div><label class="mv-label">From</label><input type="number" id="mv-sel-from" class="mv-input" placeholder="1"></div>
                                            <div><label class="mv-label">To</label><input type="number" id="mv-sel-to" class="mv-input" placeholder="50"></div>
                                        </div>
                                        <div style="display:flex;gap:5px;">
                                            <button type="button" class="mv-btn mv-btn-sm mv-btn-primary" id="mv-sel-focus-btn" style="flex:1;">Focus</button>
                                            <button type="button" class="mv-btn mv-btn-sm" id="mv-sel-isolate-btn" style="flex:1;">Isolate</button>
                                            <button type="button" class="mv-btn mv-btn-sm" id="mv-sel-save-btn" title="Save selection to list">+ Save</button>
                                        </div>
                                        <div style="padding-top:6px;border-top:1px solid rgba(255,255,255,0.06);">
                                            <label class="mv-label">Quick Confidence &amp; Pocket Spotlights</label>
                                            <div style="display:grid;grid-template-columns:1fr 1fr;gap:4px;">
                                                <button type="button" class="mv-btn mv-btn-sm" data-mv-qfocus="high-conf" style="border-left:3px solid #0053D6;">pLDDT &gt; 90</button>
                                                <button type="button" class="mv-btn mv-btn-sm" data-mv-qfocus="low-conf" style="border-left:3px solid #FF7D45;">pLDDT &lt; 50</button>
                                                <button type="button" class="mv-btn mv-btn-sm" data-mv-qfocus="med-conf" style="border-left:3px solid #FFDB13;">pLDDT 50–70</button>
                                                <button type="button" class="mv-btn mv-btn-sm" data-mv-qfocus="termini" style="border-left:3px solid #34d399;">N / C Termini</button>
                                            </div>
                                        </div>
                                        <div style="padding-top:6px;border-top:1px solid rgba(255,255,255,0.06);">
                                            <div class="mv-slider-head"><span>Pocket Neighborhood Radius</span><span id="mv-pocket-rad-val">5.0 Å</span></div>
                                            <div style="display:flex;gap:6px;align-items:center;margin-top:4px;">
                                                <input type="range" id="mv-pocket-radius" min="3.5" max="10" step="0.5" value="5.0" style="flex:1;accent-color:#10b981;">
                                                <button type="button" class="mv-btn mv-btn-sm mv-btn-primary" id="mv-pocket-around-lig">Around Ligand</button>
                                            </div>
                                        </div>
                                        <div id="mv-saved-selections" style="display:flex;flex-direction:column;gap:4px;"></div>
                                    </div>
                                </div>

                                <div class="mv-card">
                                    <div class="mv-card-head">
                                        <span class="mv-card-title">3D Measurements &amp; Labels</span>
                                        <button type="button" class="mv-btn mv-btn-sm mv-btn-danger" id="mv-clear-measurements-btn">Clear All</button>
                                    </div>
                                    <div class="mv-card-body">
                                        <div style="display:grid;grid-template-columns:repeat(4,1fr);gap:4px;">
                                            <button type="button" class="mv-btn mv-btn-sm" data-mv-tool="distance" title="Pick 2 atoms">Dist</button>
                                            <button type="button" class="mv-btn mv-btn-sm" data-mv-tool="angle" title="Pick 3 atoms">Angle</button>
                                            <button type="button" class="mv-btn mv-btn-sm" data-mv-tool="dihedral" title="Pick 4 atoms">Dihed</button>
                                            <button type="button" class="mv-btn mv-btn-sm" data-mv-tool="label" title="Pick 1 atom">Label</button>
                                        </div>
                                        <div id="mv-measurements-list" style="display:flex;flex-direction:column;gap:5px;">
                                            <div class="mv-note">Pick Dist, Angle, Dihed, or Label above (or on the left rail), then click atoms directly in 3D.</div>
                                        </div>
                                    </div>
                                </div>

                                <div class="mv-card">
                                    <div class="mv-card-head">
                                        <span class="mv-card-title">Camera Bookmarks</span>
                                        <button type="button" class="mv-btn mv-btn-sm mv-btn-primary" id="mv-add-bookmark-btn">+ Save View</button>
                                    </div>
                                    <div class="mv-card-body">
                                        <div id="mv-bookmarks-list" style="display:flex;flex-direction:column;gap:5px;">
                                            <div class="mv-note">Save camera angles to jump back between binding pockets and overview shots.</div>
                                        </div>
                                    </div>
                                </div>
                            </div>

                            <!-- TAB 4: 2D MAP & LIGAND ANALYTICS -->
                            <div class="mv-tab-pane" data-mv-pane="ligand" hidden>
                                <div class="mv-card">
                                    <div class="mv-card-head">
                                        <span class="mv-card-title">2D Protein–Ligand Diagram</span>
                                        <button type="button" class="mv-btn mv-btn-sm" id="mol-vis-diagram-split-btn">Split Pane</button>
                                    </div>
                                    <div class="mv-card-body" id="mol-vis-diagram-sidebar-slot">
                                        <div style="display:flex;flex-direction:column;gap:7px;" id="mol-vis-diagram-host">
                                            <div style="display:grid;grid-template-columns:1fr 118px;gap:8px;align-items:end;">
                                                <div>
                                                    <label class="mv-label" for="mol-vis-interaction-ligand">Ligand</label>
                                                    <select class="mv-select" id="mol-vis-interaction-ligand">
                                                        <option value="">No ligands</option>
                                                    </select>
                                                </div>
                                                <div>
                                                    <label class="mv-label" for="mol-vis-interaction-cutoff">Cutoff · <span id="mol-vis-interaction-cutoff-val">4.0</span> Å</label>
                                                    <input type="range" id="mol-vis-interaction-cutoff" min="3.5" max="6" step="0.5" value="4" style="width:100%;accent-color:#10b981;">
                                                </div>
                                            </div>
                                            <details id="mol-vis-int-filters" class="lid-filter-details">
                                                <summary class="lid-filter-summary">Filter interaction types ▾</summary>
                                                <div class="mol-vis-int-typetoggles" style="margin-top:6px;">
                                                    <label class="mol-vis-int-typetoggle"><input type="checkbox" data-int-type="hydrogen_bond" checked><i style="background:#c084fc;"></i>H-bond</label>
                                                    <label class="mol-vis-int-typetoggle"><input type="checkbox" data-int-type="hydrophobic" checked><i style="background:#4ade80;"></i>Hydrophobic</label>
                                                    <label class="mol-vis-int-typetoggle"><input type="checkbox" data-int-type="salt_bridge" checked><i style="background:#f472b6;"></i>Salt bridge</label>
                                                    <label class="mol-vis-int-typetoggle"><input type="checkbox" data-int-type="pi_stacking" checked><i style="background:#34d399;"></i>π-stacking</label>
                                                    <label class="mol-vis-int-typetoggle"><input type="checkbox" data-int-type="cation_pi" checked><i style="background:#f87171;"></i>Cation-π</label>
                                                    <label class="mol-vis-int-typetoggle"><input type="checkbox" data-int-type="halogen_bond" checked><i style="background:#22d3ee;"></i>Halogen</label>
                                                    <label class="mol-vis-int-typetoggle"><input type="checkbox" data-int-type="metal_coordination" checked><i style="background:#a78bfa;"></i>Metal</label>
                                                    <label class="mol-vis-int-typetoggle"><input type="checkbox" data-int-type="water_bridge" checked><i style="background:#60a5fa;"></i>Water</label>
                                                    <label class="mol-vis-int-typetoggle"><input type="checkbox" data-int-type="contact" checked><i style="background:#94a3b8;"></i>Contact</label>
                                                </div>
                                            </details>
                                            <div class="lid-toolbar">
                                                <button type="button" class="lid-toolbar-btn" data-lid-act="zoom-in" title="Zoom in">+</button>
                                                <button type="button" class="lid-toolbar-btn" data-lid-act="zoom-out" title="Zoom out">−</button>
                                                <button type="button" class="lid-toolbar-btn" data-lid-act="reset" title="Fit diagram">Fit</button>
                                                <button type="button" class="lid-toolbar-btn" data-lid-act="reset-layout" title="Reset dragged residues">Re-layout</button>
                                                <button type="button" class="lid-toolbar-btn active" data-lid-act="toggle-theme" id="mol-vis-lid-theme-btn" title="Switch Maestro Light / Dark Lab theme">Maestro</button>
                                                <button type="button" class="lid-toolbar-btn active" data-lid-act="toggle-pocket" id="mol-vis-lid-pocket-btn" title="Toggle pocket contour band">Pocket</button>
                                                <button type="button" class="lid-toolbar-btn active" data-lid-act="toggle-solvent" id="mol-vis-lid-solvent-btn" title="Toggle solvent exposure halos">Solvent</button>
                                                <button type="button" class="lid-toolbar-btn active" data-lid-act="toggle-dist" id="mol-vis-lid-dist-btn" title="Toggle Å distance labels">Å</button>
                                                <button type="button" class="lid-toolbar-btn" id="mol-vis-diagram-3d-sync-btn" title="Toggle 3D dashed interaction bonds">3D Bonds</button>
                                                <span class="lid-toolbar-spacer"></span>
                                                <button type="button" class="lid-toolbar-btn" data-lid-act="export-svg" title="Download vector SVG">SVG</button>
                                                <button type="button" class="lid-toolbar-btn" data-lid-act="export-png" title="Download hi-res PNG">PNG</button>
                                            </div>
                                            <div id="mol-vis-interaction-diagram" class="mol-vis-interaction-diagram lid-container">
                                                <div class="lid-empty">Load a protein–ligand complex to map interactions.</div>
                                            </div>
                                            <div id="mol-vis-interaction-legend" class="lid-legend"></div>
                                            <div id="mol-vis-interaction-source" class="lid-source-note"></div>
                                        </div>
                                    </div>
                                </div>

                                <div class="mv-card">
                                    <div class="mv-card-head">
                                        <span class="mv-card-title">Ligand MedChem &amp; Contacts</span>
                                        <button type="button" class="mv-btn mv-btn-sm" id="mol-vis-export-csv-btn">CSV</button>
                                    </div>
                                    <div class="mv-card-body">
                                        <div class="lid-analytics" id="mol-vis-analytics-body">
                                            <div id="mol-vis-an-empty" class="lid-empty" style="padding:10px 6px;">
                                                Load a protein–ligand complex (or overlay a ligand) to compute interaction fingerprint, oral bioavailability radar, QED, Ro5/Veber/CNS rules, and binding-site contacts.
                                            </div>
                                            <div id="mol-vis-an-content" style="display:none;flex-direction:column;gap:10px;">
                                                <div class="lid-an-section">
                                                    <div class="lid-an-head"><span class="lid-an-title">Interaction Fingerprint</span><span class="lid-an-sub" id="mol-vis-an-total-contacts">0 contacts</span></div>
                                                    <div class="lid-stack-bar" id="mol-vis-an-fp-bar"></div>
                                                    <div class="lid-fp-pills" id="mol-vis-an-fp-pills"></div>
                                                </div>
                                                <div class="lid-an-section">
                                                    <div class="lid-an-head"><span class="lid-an-title">Oral Bioavailability Radar</span><span class="lid-an-sub">Ro5 / Veber zone</span></div>
                                                    <div class="lid-radar-wrap" id="mol-vis-an-radar"></div>
                                                </div>
                                                <div class="lid-gauge-row" id="mol-vis-an-gauges"></div>
                                                <div class="lid-an-section">
                                                    <div class="lid-an-head"><span class="lid-an-title">Drug-Likeness &amp; MedChem</span></div>
                                                    <div id="mol-vis-druglikeness" class="lid-toolbar" style="margin:0;"></div>
                                                    <div id="mol-vis-ligand-properties" class="lid-prop-grid"></div>
                                                </div>
                                                <div class="lid-an-section">
                                                    <div class="lid-an-head"><span class="lid-an-title">Pocket Chemical Composition</span><span class="lid-an-sub" id="mol-vis-an-pocket-count">0 residues</span></div>
                                                    <div class="lid-stack-bar" id="mol-vis-an-pocket-bar"></div>
                                                    <div class="lid-fp-pills" id="mol-vis-an-pocket-pills"></div>
                                                </div>
                                                <div class="lid-an-section">
                                                    <div class="lid-an-head"><span class="lid-an-title">Binding-Site Contacts</span></div>
                                                    <div class="lid-table-controls">
                                                        <input type="search" id="mol-vis-residue-search" class="lid-table-search" placeholder="Filter residue / type…">
                                                        <select id="mol-vis-residue-sort" class="lid-table-sort" aria-label="Sort contacts">
                                                            <option value="dist">Closest (Å)</option>
                                                            <option value="count">Most contacts</option>
                                                            <option value="resi">Residue #</option>
                                                        </select>
                                                    </div>
                                                    <div style="max-height:240px;overflow:auto;">
                                                        <table class="lid-residue-table">
                                                            <thead><tr><th>Residue</th><th>Interactions</th><th>Å</th></tr></thead>
                                                            <tbody id="mol-vis-residue-table"></tbody>
                                                        </table>
                                                    </div>
                                                </div>
                                                <div id="mol-vis-interaction-criteria" class="lid-source-note"></div>
                                            </div>
                                        </div>
                                    </div>
                                </div>
                            </div>

                            <!-- TAB 5: PROTEIN STRUCTURE & DEEP ANALYSIS -->
                            <div class="mv-tab-pane" data-mv-pane="analysis" hidden>
                                <div class="mv-subtabs" role="tablist">
                                    <button type="button" class="mv-subtab-btn active" data-mv-an-tab="overview">Props</button>
                                    <button type="button" class="mv-subtab-btn" data-mv-an-tab="structure">2° / AA</button>
                                    <button type="button" class="mv-subtab-btn" data-mv-an-tab="plots">Plots</button>
                                    <button type="button" class="mv-subtab-btn" data-mv-an-tab="deep">Deep 3D</button>
                                </div>

                                <!-- Subtab 1: Overview & Physicochemical Properties -->
                                <div data-mv-an-pane="overview" style="display:flex;flex-direction:column;gap:8px;">
                                    <div class="mv-card">
                                        <div class="mv-card-head"><span class="mv-card-title">Structure Metadata</span><span id="mv-an-pdbid" style="font-family:var(--font-mono);font-size:10px;color:#22d3ee;font-weight:700;">—</span></div>
                                        <div class="mv-card-body" id="mv-an-header-body">
                                            <div class="mv-note">Load a structure to compute metadata and biophysical properties.</div>
                                        </div>
                                    </div>
                                    <div class="mv-card" id="mv-an-props-card">
                                        <div class="mv-card-head"><span class="mv-card-title">Physicochemical Profile</span></div>
                                        <div class="mv-card-body" id="mv-an-props-body">
                                            <div class="mv-note">No protein sequence parsed yet.</div>
                                        </div>
                                    </div>
                                </div>

                                <!-- Subtab 2: Secondary Structure & AA Composition -->
                                <div data-mv-an-pane="structure" hidden style="display:flex;flex-direction:column;gap:8px;">
                                    <div class="mv-card">
                                        <div class="mv-card-head"><span class="mv-card-title">Secondary Structure</span></div>
                                        <div class="mv-card-body" id="mv-an-ss-body">
                                            <div class="mv-note">Load a protein structure to view helix/sheet/coil distribution.</div>
                                        </div>
                                    </div>
                                    <div class="mv-card">
                                        <div class="mv-card-head"><span class="mv-card-title">Residue Composition</span></div>
                                        <div class="mv-card-body" id="mv-an-aa-body">
                                            <div class="mv-note">Load a structure to inspect amino acid or nucleotide composition.</div>
                                        </div>
                                    </div>
                                </div>

                                <!-- Subtab 3: Interactive Plots ↔ 3D (Ramachandran, Contact Map, Heatstrip) -->
                                <div data-mv-an-pane="plots" id="mv-plots-sidebar-slot" hidden style="display:flex;flex-direction:column;gap:8px;">
                                    <div id="mv-plots-host" style="display:flex;flex-direction:column;gap:8px;">
                                        <div class="mv-plot-syncbar">
                                            <label style="display:inline-flex;align-items:center;gap:5px;cursor:pointer;color:var(--mv-text);">
                                                <input type="checkbox" id="mv-plots-3d-sync" checked style="accent-color:#10b981;">
                                                <span>Live 3D Sync</span>
                                            </label>
                                            <div style="display:flex;gap:4px;">
                                                <button type="button" class="mv-btn mv-btn-sm" id="mv-plots-reset-3d" title="Clear plot brush/focus in 3D">Clear 3D</button>
                                                <button type="button" class="mv-btn mv-btn-sm mv-btn-primary" id="mv-plots-split-btn" title="Open Interactive Plots side-by-side next to 3D">Split Pane</button>
                                            </div>
                                        </div>

                                        <div class="mv-card">
                                            <div class="mv-card-head">
                                                <span class="mv-card-title">Ramachandran (φ / ψ)</span>
                                                <div style="display:flex;gap:3px;">
                                                    <button type="button" class="mv-btn mv-btn-sm" data-mv-rama-region="helix" title="Spotlight all α-helix residues in 3D">α</button>
                                                    <button type="button" class="mv-btn mv-btn-sm" data-mv-rama-region="sheet" title="Spotlight all β-sheet residues in 3D">β</button>
                                                    <button type="button" class="mv-btn mv-btn-sm" id="mv-rama-outliers-btn" title="Focus Ramachandran outliers in 3D">Outliers</button>
                                                </div>
                                            </div>
                                            <div class="mv-card-body">
                                                <div class="mv-plot-frame" id="mv-rama-frame">
                                                    <canvas id="ramachandranCanvas"></canvas>
                                                    <canvas id="ramachandranOverlay" class="mv-plot-overlay"></canvas>
                                                    <div id="mv-rama-tip" class="mv-plot-tip" hidden></div>
                                                </div>
                                                <div style="display:flex;justify-content:space-between;font-family:var(--font-mono);font-size:9.5px;">
                                                    <span>Favored: <strong id="rama-favored" style="color:#34d399;">—</strong></span>
                                                    <span>Allowed: <strong id="rama-allowed" style="color:#fbbf24;">—</strong></span>
                                                    <span>Outlier: <strong id="rama-outlier" style="color:#f87171;">—</strong></span>
                                                </div>
                                                <div class="mv-note" id="mv-rama-status">Hover: 3D preview · Click: focus · Drag box: isolate (φ, ψ) cluster in 3D.</div>
                                            </div>
                                        </div>

                                        <div class="mv-card">
                                            <div class="mv-card-head">
                                                <span class="mv-card-title">Cα Contact Map</span>
                                                <div style="display:flex;gap:4px;">
                                                    <select id="mv-cmap-chain" class="mv-select" style="width:auto;height:22px;padding:0 5px;font-size:9.5px;" title="Filter Contact Map chain">
                                                        <option value="all">All Ch</option>
                                                    </select>
                                                    <select id="contact-map-threshold" class="mv-select" style="width:auto;height:22px;padding:0 5px;font-size:9.5px;">
                                                        <option value="8">8 Å</option>
                                                        <option value="10" selected>10 Å</option>
                                                        <option value="12">12 Å</option>
                                                    </select>
                                                </div>
                                            </div>
                                            <div class="mv-card-body">
                                                <div class="mv-plot-frame" id="mv-cmap-frame">
                                                    <canvas id="contactMapCanvas"></canvas>
                                                    <canvas id="contactMapOverlay" class="mv-plot-overlay"></canvas>
                                                    <div id="mv-cmap-tip" class="mv-plot-tip" hidden></div>
                                                </div>
                                                <div class="mv-note" id="mv-cmap-status">Hover: 3D pair · Click: focus · Shift+Click: 3D Cα distance · Drag box: isolate contact patch.</div>
                                            </div>
                                        </div>

                                        <div class="mv-card">
                                            <div class="mv-card-head">
                                                <span class="mv-card-title">Property Heatstrip</span>
                                                <div style="display:flex;gap:4px;">
                                                    <select id="heatstrip-property" class="mv-select" style="width:auto;height:22px;padding:0 5px;font-size:9.5px;">
                                                        <option value="hydropathy">Hydropathy</option>
                                                        <option value="bfactor">B-Factor / pLDDT</option>
                                                        <option value="charge">Charge</option>
                                                        <option value="ss">2° Structure</option>
                                                    </select>
                                                    <button type="button" class="mv-btn mv-btn-sm mv-btn-primary" id="mv-heatstrip-paint-3d" title="Apply this property as the 3D color scheme">Paint 3D</button>
                                                </div>
                                            </div>
                                            <div class="mv-card-body">
                                                <div class="mv-plot-strip-frame" id="mv-heat-frame">
                                                    <canvas id="heatstripCanvas"></canvas>
                                                    <canvas id="heatstripOverlay" class="mv-plot-overlay"></canvas>
                                                    <div id="mv-heat-tip" class="mv-plot-tip" hidden></div>
                                                </div>
                                                <div id="heatstrip-legend" style="display:flex;justify-content:space-between;font-family:var(--font-mono);font-size:9px;color:var(--mv-muted);"></div>
                                                <div class="mv-note" id="mv-heat-status">Hover: 3D preview · Click: jump · Drag range: isolate stretch in 3D.</div>
                                            </div>
                                        </div>
                                    </div>
                                </div>

                                <!-- Subtab 4: Deep BioPython Analysis + Mol* 3D Overlays -->
                                <div data-mv-an-pane="deep" hidden style="display:flex;flex-direction:column;gap:8px;">
                                    <div class="mv-card">
                                        <div class="mv-card-head">
                                            <span class="mv-card-title">Deep Structural Analysis</span>
                                            <span style="font-family:var(--font-mono);font-size:9px;color:#c4b5fd;">BIOPYTHON</span>
                                        </div>
                                        <div class="mv-card-body">
                                            <div class="mv-note">Server-side SASA binding pockets, Coulomb electrostatics, domain decomposition, GNM flexibility &amp; hinges, and inter-chain interfaces — mapped directly onto 3D.</div>
                                            <button type="button" class="mv-btn mv-btn-primary" id="mv-run-deep-btn" style="width:100%;">Run Deep Analysis</button>
                                            <div id="mv-deep-status" class="mv-note" style="display:none;text-align:center;"></div>
                                            <div id="mv-deep-overlays" style="display:none;">
                                                <label class="mv-label">3D Color Overlays</label>
                                                <div class="mv-overlay-grid">
                                                    <button type="button" class="mv-btn mv-btn-sm" data-mv-overlay="pockets">Pockets</button>
                                                    <button type="button" class="mv-btn mv-btn-sm" data-mv-overlay="electrostatic">Electrostatics</button>
                                                    <button type="button" class="mv-btn mv-btn-sm" data-mv-overlay="domains">Domains</button>
                                                    <button type="button" class="mv-btn mv-btn-sm" data-mv-overlay="flexibility">GNM Flex</button>
                                                    <button type="button" class="mv-btn mv-btn-sm" data-mv-overlay="interfaces">Interfaces</button>
                                                    <button type="button" class="mv-btn mv-btn-sm mv-btn-danger" data-mv-overlay="off">Clear</button>
                                                </div>
                                            </div>
                                        </div>
                                    </div>
                                    <div id="mv-deep-results" style="display:none;flex-direction:column;gap:8px;"></div>
                                </div>
                            </div>
                        </div>
                    </aside>
                </div>
            </div>`;
        },

        /* ==================================================================
           Event Binding
           ================================================================== */

        _bindWorkbenchEvents() {
            const views = this._views;
            const state = views.molecularVisualizerState;
            const root = document.getElementById('mv-workbench');
            if (!root) return;

            if (state.viewer) this._leftNav = bindNavigation(state.viewer, 'left', this);
            // Camera menu and inspector commands operate on the primary view.
            root.addEventListener('pointerdown', e => {
                if (!e.target.closest('.mv-viewport-wrap')) this._leftNav?.activate();
            }, true);

            // --- Inspector Tabs ---
            root.querySelectorAll('[data-mv-tab]').forEach((btn) => {
                btn.addEventListener('click', () => this.switchInspectorTab(btn.dataset.mvTab));
                btn.addEventListener('keydown', (event) => {
                    const tabs = Array.from(root.querySelectorAll('[data-mv-tab]'));
                    const i = tabs.indexOf(btn);
                    const next = { ArrowRight: i+1, ArrowLeft: i-1, Home: 0, End: tabs.length-1 }[event.key];
                    if (next == null) return;
                    event.preventDefault();
                    event.stopPropagation();
                    const target = tabs[(next + tabs.length) % tabs.length];
                    this.switchInspectorTab(target.dataset.mvTab);
                    target.focus();
                });
            });
            root.querySelectorAll('[data-mv-an-tab]').forEach((btn) => {
                btn.addEventListener('click', () => this.switchAnalysisSubtab(btn.dataset.mvAnTab));
            });

            // The empty workspace keeps the source picker and session import accessible.
            const empty = root.querySelector('#mol-vis-empty');
            const syncWelcome = () => root.classList.toggle('mv-welcome',
                !!empty && !empty.hidden && empty.style.display !== 'none' && !this._splitCompareOn);
            const welcomeObserver = new MutationObserver(syncWelcome);
            welcomeObserver.observe(empty, {attributes:true, attributeFilter:['style','hidden']});
            this._welcomeObserver = welcomeObserver;
            syncWelcome();
            // --- Collapse Right Inspector ---
            const toggleInspBtn = document.getElementById('mv-toggle-inspector-btn');
            const inspector = document.getElementById('mol-vis-sidebar');
            const resizeHandle = document.getElementById('mol-vis-resize-handle');
            // Allow space for the canvas when notices or small screens reduce the stage.
            if (root.clientWidth <= 820 && root.clientHeight < 620) {
                inspector.classList.add('is-collapsed');
                if (resizeHandle) resizeHandle.hidden = true;
                toggleInspBtn?.classList.remove('active');
            }
            const syncInspector = () => {
                const shown = !root.classList.contains('mv-welcome') && !inspector.classList.contains('is-collapsed');
                toggleInspBtn?.setAttribute('aria-expanded', String(shown));
                toggleInspBtn?.classList.toggle('active', shown);
            };
            syncInspector();
            this._inspectorObserver = new MutationObserver(syncInspector);
            for (const element of [root, inspector]) {
                this._inspectorObserver.observe(element, {attributes:true, attributeFilter:['class']});
            }
            toggleInspBtn?.addEventListener('click', () => {
                if (root.classList.contains('mv-welcome')) {
                    root.classList.remove('mv-welcome');
                    inspector.classList.remove('is-collapsed');
                    toggleInspBtn.classList.add('active');
                    if (resizeHandle) resizeHandle.hidden = false;
                    return;
                }
                const collapsed = inspector.classList.toggle('is-collapsed');
                if (resizeHandle) resizeHandle.hidden = collapsed;
                toggleInspBtn.classList.toggle('active', !collapsed);
            });

            // --- Topbar Popovers ---
            const closeAllPopovers = () => {
                root.querySelectorAll('.mv-popover').forEach((p) => { p.hidden = true; });
                root.querySelectorAll('[data-mv-popover]').forEach((b) => {
                    b.classList.remove('active');
                    b.setAttribute('aria-expanded', 'false');
                });
            };
            root.querySelectorAll('[data-mv-popover]').forEach((btn) => {
                btn.setAttribute('aria-controls', 'mv-pop-' + btn.dataset.mvPopover);
                btn.setAttribute('aria-expanded', 'false');
                btn.addEventListener('click', (e) => {
                    e.stopPropagation();
                    const pop = document.getElementById('mv-pop-' + btn.dataset.mvPopover);
                    const willOpen = pop ? pop.hidden : false;
                    closeAllPopovers();
                    if (pop && willOpen) {
                        if (btn.dataset.mvPopover === 'export') {
                            pop.querySelectorAll('[data-mv-png]').forEach(option => {
                                const size = state.viewer?.getImageSize?.(option.dataset.mvPng);
                                const caption = option.dataset.mvPng + '× PNG';
                                option.textContent = size ? caption + '\n' + size.width + ' × ' + size.height : caption;
                            });
                        }
                        pop.hidden = false;
                        btn.setAttribute('aria-expanded', 'true');
                        btn.classList.add('active');
                    }
                });
            });
            const onDocClick = (e) => {
                if (!e.target.closest('.mv-popover-anchor')) closeAllPopovers();
            };
            document.addEventListener('click', onDocClick);
            views.trackMolVisCleanup(() => document.removeEventListener('click', onDocClick));

            // --- Topbar Presets ---
            root.querySelectorAll('.mv-topbar [data-vis-preset]').forEach((btn) => {
                btn.addEventListener('click', () => this.applyPreset(btn.dataset.visPreset));
            });

            // --- Quick Example PDBs in Empty State ---
            root.querySelectorAll('[data-mv-quick-pdb]').forEach((btn) => {
                btn.addEventListener('click', () => views.appendMolVisFromPdbId(btn.dataset.mvQuickPdb, { replace: true }));
            });

            // --- Camera Popover Controls ---
            root.querySelectorAll('[data-mv-orient]').forEach((btn) => {
                btn.addEventListener('click', () => {
                    if (state.viewer && typeof state.viewer.setCameraOrientation === 'function') {
                        state.viewer.setCameraOrientation(btn.dataset.mvOrient);
                    }
                });
            });
            root.querySelector('[data-mv-cam="reset"]')?.addEventListener('click', () => {
                if (state.viewer) state.viewer.resetView();
            });
            root.querySelectorAll('[data-mv-proj]').forEach((btn) => {
                btn.addEventListener('click', () => this.setProjection(btn.dataset.mvProj));
            });
            document.getElementById('mv-axes-toggle')?.addEventListener('change', (e) => {
                if (state.viewer && typeof state.viewer.setAxesVisible === 'function') {
                    state.viewer.setAxesVisible(e.target.checked);
                }
            });
            document.getElementById('mv-pop-spin-toggle')?.addEventListener('change', (e) => {
                this.setSpin(e.target.checked);
            });
            document.getElementById('mv-spin-speed')?.addEventListener('input', (e) => {
                const spd = parseFloat(e.target.value) || 1;
                const lbl = document.getElementById('mv-spin-speed-val');
                if (lbl) lbl.textContent = spd.toFixed(1) + '×';
                if (state.viewer && typeof state.viewer.setSpinSpeed === 'function') {
                    state.viewer.setSpinSpeed(spd);
                }
            });

            // --- Clip & Fog Popover ---
            const applyClipInputs = () => {
                const slab = parseInt(document.getElementById('mv-clip-slab')?.value || '0', 10);
                const near = parseInt(document.getElementById('mv-clip-near')?.value || '0', 10);
                const fog = parseInt(document.getElementById('mv-clip-fog')?.value || '15', 10);
                const sEl = document.getElementById('mv-clip-slab-val');
                const nEl = document.getElementById('mv-clip-near-val');
                const fEl = document.getElementById('mv-clip-fog-val');
                if (sEl) sEl.textContent = slab + '%';
                if (nEl) nEl.textContent = near + '%';
                if (fEl) fEl.textContent = fog + '%';
                if (state.viewer && typeof state.viewer.setClipping === 'function') {
                    state.viewer.setClipping({ slab, near, fog, far: true });
                }
            };
            ['mv-clip-slab', 'mv-clip-near', 'mv-clip-fog'].forEach((id) => {
                document.getElementById(id)?.addEventListener('input', applyClipInputs);
            });
            document.getElementById('mv-clip-reset')?.addEventListener('click', () => {
                const s = document.getElementById('mv-clip-slab'); if (s) s.value = '0';
                const n = document.getElementById('mv-clip-near'); if (n) n.value = '0';
                const f = document.getElementById('mv-clip-fog'); if (f) f.value = '15';
                applyClipInputs();
            });

            // --- Export Popover ---
            root.querySelectorAll('[data-mv-png]').forEach((btn) => {
                btn.addEventListener('click', () => {
                    const scale = parseInt(btn.dataset.mvPng, 10) || 2;
                    const transparent = !!document.getElementById('mv-export-transparent')?.checked;
                    if (state.viewer && typeof state.viewer.screenshot === 'function') {
                        state.viewer.screenshot({ scale, transparent });
                    }
                    closeAllPopovers();
                });
            });
            document.getElementById('mv-copy-png-btn')?.addEventListener('click', () => {
                const transparent = !!document.getElementById('mv-export-transparent')?.checked;
                if (state.viewer && typeof state.viewer.copyScreenshot === 'function') {
                    state.viewer.copyScreenshot({ scale: 2, transparent });
                }
                closeAllPopovers();
            });
            document.getElementById('mv-export-coords-btn')?.addEventListener('click', () => {
                if (state.viewer && typeof state.viewer.exportCoordinates === 'function') {
                    state.viewer.exportCoordinates(state.currentStructureName || undefined);
                }
                closeAllPopovers();
            });
            document.getElementById('mv-export-report-btn')?.addEventListener('click', () => {
                this.exportAnalysisReport();
                closeAllPopovers();
            });
            document.getElementById('mv-save-session-btn')?.addEventListener('click', () => {
                this.saveSessionFile();
                closeAllPopovers();
            });
            document.getElementById('mv-load-session-btn')?.addEventListener('click', () => {
                document.getElementById('mv-load-session-input')?.click();
                closeAllPopovers();
            });
            document.getElementById('mv-load-session-input')?.addEventListener('change', async (e) => {
                const f = e.target.files && e.target.files[0];
                if (f) await this.loadSessionFile(f);
                e.target.value = '';
            });

            // --- Topbar Direct Buttons ---
            document.getElementById('mv-split-3d-btn')?.addEventListener('click', () => this.toggleSplit3D());
            document.getElementById('mv-native-molstar-btn')?.addEventListener('click', (e) => {
                if (!state.viewer || typeof state.viewer.toggleMolstarNativeUI !== 'function') return;
                const on = state.viewer.toggleMolstarNativeUI();
                e.currentTarget.classList.toggle('active', on);
            });
            document.getElementById('mv-shortcuts-btn')?.addEventListener('click', () => this.openShortcutsModal());
            document.getElementById('mv-analytics')?.addEventListener('click', () => {
                const state = views.molecularVisualizerState;
                global.PhonosAnalytics.fromViewer(state.currentStructureText, state.currentStructureName);
            });
            document.getElementById('mol-vis-hud-add-file')?.addEventListener('click', () => views.openMolVisAddStructureModal('project'));
            views.syncMolVisMapControls();
            document.getElementById('mol-vis-dock-diagram-btn')?.addEventListener('click', () => views.toggleMolVisDiagramDock());
            document.getElementById('mol-vis-3d-bonds-btn')?.addEventListener('click', () => views.toggleMolVis3DBonds());
            document.getElementById('mol-vis-split-focus-pocket-btn')?.addEventListener('click', () => {
                if (typeof views.focusMolVisActiveLigandPocket === 'function') {
                    views.focusMolVisActiveLigandPocket();
                }
            });

            // Draggable resize handle for the 2D Protein–Ligand Map split pane
            const diagResize = document.getElementById('mol-vis-diagram-resize');
            const diagSplit = document.getElementById('mol-vis-diagram-split');
            if (diagResize && diagSplit) {
                let draggingDiag = false;
                let startX = 0;
                let startW = 0;
                diagResize.addEventListener('pointerdown', (e) => {
                    draggingDiag = true;
                    startX = e.clientX;
                    startW = diagSplit.getBoundingClientRect().width;
                    diagResize.classList.add('is-dragging');
                    try { diagResize.setPointerCapture(e.pointerId); } catch (err) {}
                    e.preventDefault();
                });
                diagResize.addEventListener('pointermove', (e) => {
                    if (!draggingDiag) return;
                    const maxW = Math.min(640, Math.max(360, window.innerWidth * 0.54));
                    const nextW = Math.max(290, Math.min(maxW, startW - (e.clientX - startX)));
                    diagSplit.style.width = nextW + 'px';
                    diagSplit.style.flex = '0 0 ' + nextW + 'px';
                    diagSplit.style.maxWidth = 'none';
                });
                const endDiagResize = (e) => {
                    if (!draggingDiag) return;
                    draggingDiag = false;
                    diagResize.classList.remove('is-dragging');
                    try { diagResize.releasePointerCapture(e.pointerId); } catch (err) {}
                    window.dispatchEvent(new Event('resize'));
                };
                diagResize.addEventListener('pointerup', endDiagResize);
                diagResize.addEventListener('pointercancel', endDiagResize);
            }

            // Keep the tool descriptions available to keyboard and pointer users.
            root.querySelector('#mv-guide-help')?.addEventListener('click', () => this.openShortcutsModal());
            const guide = root.querySelector('#mv-guide-info');
            root.querySelectorAll('.mv-rail-btn[title], [data-vis-preset][title]').forEach(btn => {
                if (!btn.hasAttribute('aria-label')) btn.setAttribute('aria-label', btn.title);
                const show = () => { guide.textContent = btn.title; };
                const restore = () => { guide.textContent = guide.dataset.current || 'Drag to rotate · Scroll to zoom · Shift + drag to pan'; };
                btn.addEventListener('mouseenter', show);
                btn.addEventListener('mouseleave', restore);
                btn.addEventListener('focus', show);
                btn.addEventListener('blur', restore);
            });
            // --- Left Tool Rail & Measurement Mode Buttons ---
            root.querySelectorAll('[data-mv-tool]').forEach((btn) => {
                btn.setAttribute('aria-pressed', String(btn.dataset.mvTool === 'select'));
                btn.addEventListener('click', () => this.setActiveTool(btn.dataset.mvTool));
            });
            document.getElementById('mv-rail-clear-meas')?.addEventListener('click', () => this.clearAllMeasurements());
            document.getElementById('mv-clear-measurements-btn')?.addEventListener('click', () => this.clearAllMeasurements());
            document.getElementById('mv-rail-spin')?.addEventListener('click', () => this.setSpin(!state.spinning));
            document.getElementById('mv-rail-reset')?.addEventListener('click', () => {
                if (state.viewer) {
                    state.viewer.resetView();
                    this._hideTelemetryActions();
                }
            });
            document.getElementById('mv-rail-ortho')?.addEventListener('click', () => {
                const cur = state.viewer && typeof state.viewer.getCameraMode === 'function' ? state.viewer.getCameraMode() : 'perspective';
                this.setProjection(cur === 'orthographic' ? 'perspective' : 'orthographic');
            });
            document.getElementById('mv-rail-seq')?.addEventListener('click', () => this.toggleSequenceDock());
            document.getElementById('mv-seq-close-btn')?.addEventListener('click', () => this.toggleSequenceDock(false));
            const fullscreenBtn = root.querySelector('#mv-rail-fullscreen');
            const toggleFullscreen = global.PhonosViewer?.bindFullscreen(root, active => {
                fullscreenBtn.setAttribute('aria-pressed', String(active));
                fullscreenBtn.title = active ? 'Exit fullscreen (F)' : 'Fullscreen Workbench (F)';
            });
            fullscreenBtn.setAttribute('aria-pressed', 'false');
            if (toggleFullscreen) fullscreenBtn.addEventListener('click', toggleFullscreen);
            else fullscreenBtn.disabled = true;

            // --- Split 3D Right Frame Controls ---
            document.getElementById('mv-split-load-pdb-btn')?.addEventListener('click', async () => {
                const id = prompt('Enter 4-character RCSB PDB ID for Right Compare viewport (e.g. 1UBQ, 4HHB):', '1UBQ');
                if (id) await this.loadSplitRightPdb(id.trim());
            });
            document.getElementById('mv-split-load-pc-btn')?.addEventListener('click', () => {
                document.getElementById('mv-split-file-input')?.click();
            });
            document.getElementById('mv-split-file-input')?.addEventListener('change', async (e) => {
                const f = e.target.files && e.target.files[0];
                if (f) await this.loadSplitRightFile(f);
                e.target.value = '';
            });
            document.getElementById('mv-split-link-cam')?.addEventListener('change', (e) => {
                this._splitLinked = !!e.target.checked;
                document.getElementById('mv-link-space').disabled = !this._splitLinked;
                if (this._splitLinked) this._syncCamera(this._cameraSide);
            });
            document.getElementById('mv-link-space')?.addEventListener('change', e => {
                this._exactLink = e.target.value === 'exact';
                this._syncCamera(this._cameraSide);
            });

            // --- Telemetry Pick Quick Actions ---
            document.getElementById('mv-telemetry-actions')?.addEventListener('click', (e) => {
                const btn = e.target.closest('[data-mv-pick-act]');
                if (!btn) return;
                this._handlePickedAction(btn.dataset.mvPickAct);
            });

            // --- Model / Pose Playback Controls ---
            document.getElementById('mv-model-prev')?.addEventListener('click', () => this.stepModel(-1));
            document.getElementById('mv-model-next')?.addEventListener('click', () => this.stepModel(1));
            document.getElementById('mv-model-play')?.addEventListener('click', () => this.toggleModelPlayback());
            document.getElementById('mv-model-slider')?.addEventListener('input', (e) => {
                this.setModelIndex(parseInt(e.target.value, 10) || 0);
            });

            // --- Bottom Sequence Dock Controls & Resize ---
            document.getElementById('mv-seq-chain-filter')?.addEventListener('change', (e) => {
                this._seqChainFilter = e.target.value || 'all';
                this.renderSequenceDock();
            });
            document.getElementById('mv-seq-color-mode')?.addEventListener('change', (e) => {
                this._seqColorMode = e.target.value || 'plddt';
                this.renderSequenceDock();
            });
            document.getElementById('mv-seq-search')?.addEventListener('input', (e) => {
                this._handleSequenceSearch(e.target.value, false);
            });
            document.getElementById('mv-seq-search')?.addEventListener('keydown', (e) => {
                if (e.key === 'Enter') this._handleSequenceSearch(e.target.value, true);
            });
            document.getElementById('mv-seq-focus-range')?.addEventListener('click', () => this._applySelectedSequenceRange(false));
            document.getElementById('mv-seq-isolate-range')?.addEventListener('click', () => this._applySelectedSequenceRange(true));
            document.getElementById('mv-seq-clear-range')?.addEventListener('click', () => {
                this._selectedRange = null;
                this._seqRangeAnchor = null;
                this.renderSequenceDock();
                if (state.viewer) state.viewer.clearFocusBallAndStick();
            });
            this._bindSequenceDockResize();

            // --- Scene Tab: Chains & Show Legend ---
            document.getElementById('mv-chains-show-all')?.addEventListener('click', () => {
                if (!state.viewer) return;
                state.viewer.setHiddenChains({});
                views.applyMolVisDisplayLayers();
                this.renderChainsPanel();
            });
            document.getElementById('mv-show-legend-btn')?.addEventListener('click', () => {
                this._legendDismissed = false;
                this.renderColorLegend();
            });

            // --- Inspect Tab: Selection Builder, Quick Focus, Pocket, Bookmarks ---
            document.getElementById('mv-sel-focus-btn')?.addEventListener('click', () => this._applySelectionBuilder(false));
            document.getElementById('mv-sel-isolate-btn')?.addEventListener('click', () => this._applySelectionBuilder(true));
            document.getElementById('mv-sel-save-btn')?.addEventListener('click', () => this._saveBuilderSelection());
            document.getElementById('mv-sel-clear-all')?.addEventListener('click', () => {
                if (state.viewer) { state.viewer.clearFocusBallAndStick(); state.viewer.resetView(); }
                this._activeOverlayMode = 'off';
                this.renderColorLegend();
            });
            root.querySelectorAll('[data-mv-qfocus]').forEach((btn) => {
                btn.addEventListener('click', () => {
                    const v = state.viewer;
                    if (!v || !state.currentStructureText) { toast('info', 'Load a structure first'); return; }
                    const k = btn.dataset.mvQfocus;
                    if (k === 'high-conf') v.focusConfidenceRange(90, 101);
                    else if (k === 'med-conf') v.focusConfidenceRange(50, 70);
                    else if (k === 'low-conf') v.focusConfidenceRange(0, 50);
                    else if (k === 'termini') v.focusTermini(15);
                });
            });
            document.getElementById('mv-pocket-radius')?.addEventListener('input', (e) => {
                const lbl = document.getElementById('mv-pocket-rad-val');
                if (lbl) lbl.textContent = parseFloat(e.target.value).toFixed(1) + ' Å';
            });
            document.getElementById('mv-pocket-around-lig')?.addEventListener('click', () => this.selectPocketAroundLigand());
            document.getElementById('mv-add-bookmark-btn')?.addEventListener('click', () => this.saveCameraBookmark());
            document.getElementById('mv-save-bookmark-quick')?.addEventListener('click', () => {
                this.saveCameraBookmark();
                closeAllPopovers();
            });

            // --- Analysis Tab: Plots ↔ 3D & Deep Analysis ---
            document.getElementById('mv-plots-3d-sync')?.addEventListener('change', (e) => {
                this._plots3DSync = !!e.target.checked;
                if (!this._plots3DSync && state.viewer && state.viewer.clearHighlight) {
                    try { state.viewer.clearHighlight(); } catch (err) {}
                }
                toast('info', this._plots3DSync ? 'Plots ↔ 3D Live Sync ON' : 'Plots ↔ 3D Live Sync OFF');
            });
            document.getElementById('mv-plots-split-btn')?.addEventListener('click', () => this.togglePlotsSplit(true));
            document.getElementById('mv-plots-undock-btn')?.addEventListener('click', () => this.togglePlotsSplit(false));
            document.getElementById('mv-plots-reset-3d')?.addEventListener('click', () => {
                this._plotPinnedResidue = null;
                this._plotHoverResidue = null;
                if (state.viewer) { state.viewer.clearFocusBallAndStick(); state.viewer.resetView(); }
                this._drawAllPlotOverlays();
            });
            document.getElementById('mv-cmap-chain')?.addEventListener('change', (e) => {
                this._cmapChainFilter = e.target.value || 'all';
                this._renderContactMapForChain();
                this._drawAllPlotOverlays();
            });
            document.getElementById('contact-map-threshold')?.addEventListener('change', () => {
                this._renderContactMapForChain();
                this._drawAllPlotOverlays();
            });
            document.getElementById('heatstrip-property')?.addEventListener('change', () => {
                views._renderHeatstrip();
                this._drawAllPlotOverlays();
            });
            document.getElementById('mv-heatstrip-paint-3d')?.addEventListener('click', () => this.paintHeatstripPropertyOn3D());
            document.getElementById('mv-rama-outliers-btn')?.addEventListener('click', () => this.focusRamachandranOutliers());
            root.querySelectorAll('[data-mv-rama-region]').forEach((btn) => {
                btn.addEventListener('click', () => this.focusSecondaryStructureIn3D(btn.dataset.mvRamaRegion));
            });
            document.getElementById('mv-run-deep-btn')?.addEventListener('click', () => this.runDeepAnalysisMolstar());
            root.querySelectorAll('[data-mv-overlay]').forEach((btn) => {
                btn.addEventListener('click', () => this.applyDeepOverlayMolstar(btn.dataset.mvOverlay));
            });
            this._bindInteractivePlots();

            // --- Viewer Events (Measurements, Picking, Keyboard) ---
            this._bindViewerCustomEvents();
            this._bindWorkbenchKeyboard();
            this.renderBookmarksList();
        },

        _bindViewerCustomEvents() {
            const state = this._views.molecularVisualizerState;
            const vp = document.getElementById('mol-vis-viewport');
            if (!vp) return;
            const onMeas = () => this.renderMeasurementsList();
            const onStep = (e) => this._updateMeasurementStepHUD(e.detail);
            vp.addEventListener('phonos:measurements', onMeas);
            vp.addEventListener('phonos:measurement-step', onStep);
            this._views.trackMolVisCleanup(() => {
                vp.removeEventListener('phonos:measurements', onMeas);
                vp.removeEventListener('phonos:measurement-step', onStep);
            });

            // Hook picking cleanly once viewer loads
            if (state.viewer && typeof state.viewer.onLoaded === 'function') {
                state.viewer.onLoaded(() => {
                    this._bindEnhancedPicking();
                    this._refreshModelBar();
                });
            }
        },

        _bindEnhancedPicking() {
            const views = this._views;
            const state = views.molecularVisualizerState;
            const v = state.viewer;
            if (!v || typeof v.enablePicking !== 'function') return;
            v.enablePicking({
                onPick: (info) => {
                    if (!info) return;
                    this._lastPickedInfo = info;
                    this._showTelemetry(info, true);
                    const diagram = state._ligandDiagram;
                    if (diagram && typeof diagram.selectResidueByPosition === 'function') {
                        diagram.selectResidueByPosition(info.chain, info.resnum);
                    }
                    views.focusMolVisResidueRow(info.chain, info.resnum);
                    this._highlightSequenceCell(info.chain, info.resnum, true);
                    this._syncPlotsToResidue(info.chain, info.resnum, true);
                },
                onHover: (info) => {
                    const diagram = state._ligandDiagram;
                    if (diagram && typeof diagram.highlightResidueByPosition === 'function') {
                        if (info) diagram.highlightResidueByPosition(info.chain, info.resnum);
                        else diagram.clearExternalHighlight();
                    }
                    this._syncPlotsToResidue(info ? info.chain : null, info ? info.resnum : null, false);
                    if (!v.getMeasurementMode()) {
                        if (info) this._showTelemetry(info, false);
                        else if (this._lastPickedInfo) this._showTelemetry(this._lastPickedInfo, true);
                        else this._hideTelemetry();
                    }
                }
            });
        },

        _bindWorkbenchKeyboard() {
            const onKey = (e) => {
                if (e.ctrlKey || e.metaKey || e.altKey) return;
                const modal = document.getElementById('mv-shortcuts-backdrop');
                if (modal) {
                    if (e.key === 'Escape') {
                        e.preventDefault();
                        e.stopPropagation();
                        modal.querySelector('#mv-shortcuts-close')?.click();
                    }
                    return;
                }
                if (e.key === 'Escape') {
                    const menu = document.querySelector('#mv-workbench [data-mv-popover][aria-expanded="true"]');
                    if (menu) {
                        e.preventDefault();
                        e.stopPropagation();
                        menu.click();
                        menu.focus();
                        return;
                    }
                }
                const tag = (e.target && e.target.tagName || '').toLowerCase();
                if (tag === 'input' || tag === 'textarea' || tag === 'select' || (e.target && e.target.isContentEditable)) return;
                if (!document.getElementById('mv-workbench')) return;
                const k = (e.key || '').toLowerCase();
                const state = this._views.molecularVisualizerState;
                const v = state.viewer;
                const cameraAction = { '[': 'back', ']': 'forward', '+': 'in', '=': 'in', '-': 'out', i: 'iso' }[k];
                if (cameraAction) {
                    const nav = this._cameraSide === 'right' ? this._rightNav : this._leftNav;
                    if (!nav || document.getElementById('mv-shortcuts-backdrop')) return;
                    e.preventDefault(); e.stopPropagation();
                    nav.act(cameraAction);
                } else if (k === 'm') {
                    e.preventDefault(); e.stopPropagation();
                    this.setActiveTool(v && v.getMeasurementMode() === 'distance' ? 'select' : 'distance');
                } else if (k === 'a') {
                    e.preventDefault(); e.stopPropagation();
                    this.setActiveTool(v && v.getMeasurementMode() === 'angle' ? 'select' : 'angle');
                } else if (k === 't') {
                    e.preventDefault(); e.stopPropagation();
                    this.setActiveTool(v && v.getMeasurementMode() === 'dihedral' ? 'select' : 'dihedral');
                } else if (k === 'l') {
                    e.preventDefault(); e.stopPropagation();
                    this.setActiveTool(v && v.getMeasurementMode() === 'label' ? 'select' : 'label');
                } else if (k === 'o') {
                    e.preventDefault(); e.stopPropagation();
                    const cur = v && v.getCameraMode ? v.getCameraMode() : 'perspective';
                    this.setProjection(cur === 'orthographic' ? 'perspective' : 'orthographic');
                } else if (k === 'v') {
                    e.preventDefault(); e.stopPropagation();
                    this.toggleSequenceDock();
                } else if (k === 's') {
                    e.preventDefault(); e.stopPropagation();
                    this.setSpin(!state.spinning);
                } else if (k === 'r') {
                    e.preventDefault(); e.stopPropagation();
                    const active = this._cameraSide === 'right' ? this._splitViewer : v;
                    if (active) { active.resetView(); this._hideTelemetryActions(); }
                } else if (k === 'f') {
                    e.preventDefault(); e.stopPropagation();
                    if (!e.repeat) document.getElementById('mv-rail-fullscreen')?.click();
                } else if (k === 'p') {
                    e.preventDefault(); e.stopPropagation();
                    if (v && v.screenshot) v.screenshot({ scale: 2, transparent: !!e.shiftKey });
                } else if (k === 'c') {
                    e.preventDefault(); e.stopPropagation();
                    if (v && v.copyScreenshot) v.copyScreenshot({ scale: 2 });
                } else if (k === 'b') {
                    e.preventDefault(); e.stopPropagation();
                    if (v && v.cycleBackground) v.cycleBackground();
                } else if (k === 'q') {
                    e.preventDefault(); e.stopPropagation();
                    if (v && v.setRenderQuality && v.getRenderQuality) {
                        const order = ['standard', 'illustrative', 'cinematic', 'flat'];
                        const next = order[(order.indexOf(v.getRenderQuality()) + 1) % order.length];
                        v.setRenderQuality(next);
                        this._views.refreshMolVisAppearancePanel();
                    }
                } else if (k === '?') {
                    e.preventDefault(); e.stopPropagation();
                    this.openShortcutsModal();
                } else if (k === 'escape') {
                    e.preventDefault(); e.stopPropagation();
                    if (document.querySelector('#mv-workbench.pfp-expanded')) {
                        document.getElementById('mv-rail-fullscreen')?.click();
                        return;
                    }
                    this.setActiveTool('select');
                    if (v && v.clearFocusBallAndStick) v.clearFocusBallAndStick();
                    this._hideTelemetryActions();
                }
            };
            // Capture phase so workbench owns shortcuts cleanly without double-firing on PhonosViewer container
            document.addEventListener('keydown', onKey, true);
            this._views.trackMolVisCleanup(() => document.removeEventListener('keydown', onKey, true));
        },

        /* ==================================================================
           Called after every primary structure load (processMolVisPDB)
           ================================================================== */

        onStructureLoaded(structureText, fileName, plddtScores) {
            const views = this._views;
            if (!views) return;
            const state = views.molecularVisualizerState;

            // Compute full client-side structural analysis (metadata, MW, pI, SS, Rama, Contact Map)
            try {
                const analysis = views.analyzeMolVisPDB(structureText, plddtScores);
                inferSecondaryStructureFromCoords(views, analysis);
                state.currentAnalysisData = analysis;
                state._analyticsCache = {};
            } catch (e) {
                console.warn('[MolVis] analyzeMolVisPDB failed', e);
                state.currentAnalysisData = null;
            }
            state.deepAnalysisResult = null;
            this._activeOverlayMode = 'off';
            this._lastPickedInfo = null;
            this._selectedRange = null;
            this._seqRangeAnchor = null;
            this._sdfPoses = this._extractSdfPoses(structureText, fileName);

            // Reset deep analysis UI
            const deepRes = document.getElementById('mv-deep-results');
            const deepOvs = document.getElementById('mv-deep-overlays');
            if (deepRes) { deepRes.style.display = 'none'; deepRes.innerHTML = ''; }
            if (deepOvs) deepOvs.style.display = 'none';

            // Auto-switch sequence bar coloring: pLDDT for predicted models, 2° Struct for experimental structures
            const hasRealConf = state.viewer && typeof state.viewer.hasConfidence === 'function'
                ? state.viewer.hasConfidence()
                : !!(state.viewer?.confidenceData && state.viewer.confidenceData.hasScores !== false && state.viewer.confidenceData.scores?.length);
            if (!hasRealConf && this._seqColorMode === 'plddt') {
                this._seqColorMode = 'ss';
                const seqModeSel = document.getElementById('mv-seq-color-mode');
                if (seqModeSel) seqModeSel.value = 'ss';
            } else if (hasRealConf && this._seqColorMode === 'ss') {
                this._seqColorMode = 'plddt';
                const seqModeSel = document.getElementById('mv-seq-color-mode');
                if (seqModeSel) seqModeSel.value = 'plddt';
            }

            this._updateTopbarBadge(fileName);
            this._bindEnhancedPicking();
            this.renderSceneTree();
            this.renderChainsPanel();
            this.renderSequenceDock();
            this.renderColorLegend();
            this.renderMeasurementsList();
            this.renderAnalysisPanels();
            this._refreshModelBar();
            setTimeout(() => {
                if (document.getElementById('mv-workbench')) this._refreshModelBar();
            }, 450);

            // Leave room to manipulate the structure on shorter screens.
            const chains = views.buildMolVisSequenceData();
            const workbench = document.getElementById('mv-workbench');
            const compact = workbench.clientWidth <= 820;
            this.toggleSequenceDock(!!chains?.length && workbench.clientHeight >= (compact ? 780 : 480));

            // Update tab count badges
            this._updateTabBadges();
        },

        onAppearanceChanged() {
            this.renderColorLegend();
            this._syncTopbarPresetHighlight();
            const entry = this._views?.molecularVisualizerState?.viewer?.getActiveEntry?.();
            if (entry) {
                const row = document.querySelector('[data-scene-row="' + CSS.escape(entry.id) + '"]');
                const style = row?.querySelector('[data-scene-style]');
                if (!row) return;
                const layers = this._views.molecularVisualizerState.displayLayers;
                const enabled = this._views.molVisLayerOrder.filter(k => layers?.[k]?.on);
                const first = layers?.[enabled[0]];
                if (style) {
                    style.querySelector('[data-summary]')?.remove();
                    if (enabled.length === 1) style.value = enabled[0] === 'stick' ? 'ball-and-stick' : enabled[0];
                    else {
                        const summary = new Option(enabled.length ? enabled.length + ' layers' : 'No layers', '', false, true);
                        summary.disabled = true;
                        summary.dataset.summary = '';
                        style.prepend(summary);
                        style.value = '';
                    }
                }
                if (first) {
                    const pct = Math.round((first.opacity ?? 1) * 100);
                    row.querySelector('[data-scene-op]').value = pct;
                    row.querySelector('[data-scene-opval]').textContent = pct + '%';
                    row.querySelector('[data-scene-color]').value = first.color || this._views.molVisDefaultLayerColors[enabled[0]];
                }
            }
        },

        /* ==================================================================
           Tabs & Navigation
           ================================================================== */

        switchInspectorTab(tab) {
            this._activeTab = tab;
            const root = document.getElementById('mv-workbench');
            if (!root) return;
            root.querySelectorAll('[data-mv-tab]').forEach((b) => {
                const active = b.dataset.mvTab === tab;
                b.classList.toggle('active', active);
                b.setAttribute('aria-selected', active ? 'true' : 'false');
            });
            root.querySelectorAll('[data-mv-pane]').forEach((p) => {
                p.hidden = p.dataset.mvPane !== tab;
            });
            if (tab === 'analysis' && this._activeAnalysisSubtab === 'plots') {
                setTimeout(() => this._renderPlotsSafe(), 40);
            }
            if (tab === 'ligand' && this._views?.molecularVisualizerState?.currentLigandDiagram &&
                this._views.molecularVisualizerState._ligandDiagram) {
                try { this._views.molecularVisualizerState._ligandDiagram.render(); } catch (e) {}
            }
        },

        switchAnalysisSubtab(subtab) {
            this._activeAnalysisSubtab = subtab;
            const root = document.getElementById('mv-workbench');
            if (!root) return;
            root.querySelectorAll('[data-mv-an-tab]').forEach((b) => {
                b.classList.toggle('active', b.dataset.mvAnTab === subtab);
            });
            root.querySelectorAll('[data-mv-an-pane]').forEach((p) => {
                p.hidden = p.dataset.mvAnPane !== subtab;
            });
            if (subtab === 'plots') {
                setTimeout(() => this._renderPlotsSafe(), 40);
            }
        },

        _updateTabBadges() {
            const state = this._views?.molecularVisualizerState;
            if (!state) return;
            const entries = state.viewer && typeof state.viewer.getSceneEntries === 'function'
                ? state.viewer.getSceneEntries() : [];
            const meas = state.viewer && typeof state.viewer.getMeasurements === 'function'
                ? state.viewer.getMeasurements() : [];
            const ligs = state._mapLigandCount ?? ((state.structureLigands || []).length + (state.addedLigands || []).length);
            const bScene = document.getElementById('mv-badge-scene');
            const bInsp = document.getElementById('mv-badge-inspect');
            const bLig = document.getElementById('mv-badge-ligand');
            if (bScene) bScene.textContent = entries.length > 0 ? String(entries.length) : '';
            if (bInsp) bInsp.textContent = meas.length > 0 ? String(meas.length) : '';
            if (bLig) bLig.textContent = ligs > 0 ? String(ligs) : '';
        },

        _updateTopbarBadge(fileName) {
            const state = this._views.molecularVisualizerState;
            const nameEl = document.getElementById('mol-vis-file-info');
            const metaEl = document.getElementById('mv-struct-meta');
            if (nameEl) nameEl.textContent = fileName || 'Structure';
            const data = state.currentAnalysisData;
            const leftSplit = document.getElementById('mv-split-name-left');
            if (leftSplit) leftSplit.textContent = fileName || '';
            if (!metaEl) return;
            if (!data) { metaEl.textContent = ''; return; }
            const parts = [];
            if (data.chainCount) parts.push(`${data.chainCount}ch`);
            if (data.residueCount) parts.push(`${data.residueCount}r`);
            if (data.atomCount) parts.push(`${data.atomCount.toLocaleString()}a`);
            const hasConf = state.viewer && typeof state.viewer.hasConfidence === 'function'
                ? state.viewer.hasConfidence() : false;
            const cStats = hasConf && typeof state.viewer.getConfidenceStats === 'function'
                ? state.viewer.getConfidenceStats() : null;
            if (cStats && cStats.count > 0) parts.push(`pLDDT ${cStats.mean}`);
            metaEl.textContent = parts.join(' · ');
        },

        /* ==================================================================
           Presets, Camera, Projection & Spin
           ================================================================== */

        async applyPreset(preset) {
            const views = this._views;
            const state = views.molecularVisualizerState;
            const v = state.viewer;
            if (!v || !state.currentStructureText) {
                toast('info', 'Load a structure first to apply a preset');
                return;
            }
            if (preset === 'publication') {
                const layers = views.ensureMolVisDisplayLayers();
                views.molVisLayerOrder.forEach((k) => { layers[k].on = false; layers[k].color = null; layers[k].opacity = 1; });
                layers.cartoon.on = true;
                state.colorScheme = 'chainid';
                views.cancelMolVisLayerUpdates();
                if (state.activeStylePreset === 'pocket') views.toggleMolVis3DBonds(false);
                v.clearStyleFocus?.();
                state.activeStylePreset = 'publication';
                state.userPickedColor = true;
                if (typeof v.setBackgroundPreset === 'function') v.setBackgroundPreset('light');
                if (typeof v.setRenderQuality === 'function') v.setRenderQuality('illustrative');
                views.refreshMolVisAppearancePanel();
                views.applyMolVisDisplayLayers();
                this._syncTopbarPresetHighlight();
                this.renderColorLegend();
                return;
            }
            await views.applyMolVisStylePreset(preset);
            this._syncTopbarPresetHighlight();
            this.renderColorLegend();
        },

        _syncTopbarPresetHighlight() {
            const active = this._views?.molecularVisualizerState?.activeStylePreset || '';
            document.querySelectorAll('#mv-workbench [data-vis-preset]').forEach((b) => {
                b.classList.toggle('active', b.dataset.visPreset === active);
            });
        },

        setProjection(mode) {
            this._leftNav?.activate();
            const v = this._views?.molecularVisualizerState?.viewer;
            if (v && typeof v.setCameraMode === 'function') v.setCameraMode(mode);
            document.querySelectorAll('[data-mv-proj]').forEach((b) => {
                b.classList.toggle('active', b.dataset.mvProj === mode);
            });
            document.getElementById('mv-rail-ortho')?.classList.toggle('active', mode === 'orthographic');
            toast('info', mode === 'orthographic' ? 'Orthographic projection' : 'Perspective projection');
        },

        setSpin(on) {
            const state = this._views.molecularVisualizerState;
            const v = state.viewer;
            state.spinning = !!on;
            if (v && typeof v.toggleSpin === 'function') v.toggleSpin(state.spinning);
            document.getElementById('mv-rail-spin')?.classList.toggle('active', state.spinning);
            const popCb = document.getElementById('mv-pop-spin-toggle');
            if (popCb) popCb.checked = state.spinning;
            const dispCb = document.getElementById('mol-vis-disp-spin');
            if (dispCb) dispCb.checked = state.spinning;
        },

        /* ==================================================================
           Left Tool Rail & Measurements
           ================================================================== */

        setActiveTool(tool) {
            const v = this._views?.molecularVisualizerState?.viewer;
            const root = document.getElementById('mv-workbench');
            if (!root) return;
            const normalized = tool || 'select';
            root.querySelectorAll('[data-mv-tool]').forEach((b) => {
                b.classList.toggle('active', b.dataset.mvTool === normalized);
                b.setAttribute('aria-pressed', String(b.dataset.mvTool === normalized));
            });
            const tips = {
                select: ['Inspect', 'Drag to rotate · Scroll to zoom · Shift + drag to pan'],
                distance: ['Distance', 'Pick two atoms to measure the distance between them.'],
                angle: ['Angle', 'Pick three atoms. The second is the vertex.'],
                dihedral: ['Dihedral', 'Pick four atoms in order. The middle two define the rotation axis.'],
                label: ['Label', 'Pick an atom to place a label. Select Inspect to finish.']
            };
            const guide = root.querySelector('#mv-guide-info');
            if (guide) {
                const [mode, hint] = tips[normalized] || tips.select;
                root.querySelector('#mv-guide-mode').textContent = mode;
                guide.dataset.current = hint;
                guide.textContent = hint;
            }
            if (!v) return;
            if (normalized === 'distance') v.enableDistanceMeasurement();
            else if (normalized === 'angle') v.enableAngleMeasurement();
            else if (normalized === 'dihedral') v.enableDihedralMeasurement();
            else if (normalized === 'label') v.enableLabelMode();
            else v.disableMeasurementMode();
        },

        clearAllMeasurements() {
            const v = this._views?.molecularVisualizerState?.viewer;
            if (v && typeof v.clearMeasurements === 'function') v.clearMeasurements();
            this.setActiveTool('select');
            this.renderMeasurementsList();
            toast('info', 'Cleared all measurements and labels');
        },

        _updateMeasurementStepHUD(detail) {
            const bar = document.getElementById('mv-telemetry-bar');
            const txt = document.getElementById('mv-telemetry-text');
            const acts = document.getElementById('mv-telemetry-actions');
            if (!bar || !txt) return;
            if (!detail || !detail.mode) {
                bar.classList.remove('is-measuring');
                if (this._lastPickedInfo) this._showTelemetry(this._lastPickedInfo, true);
                else bar.hidden = true;
                return;
            }
            const names = { distance: 'DISTANCE', angle: 'ANGLE', dihedral: 'DIHEDRAL', label: '3D LABEL' };
            bar.hidden = false;
            bar.classList.add('is-measuring');
            if (acts) acts.hidden = true;
            const nextStep = (detail.picked || 0) + 1;
            const fromStr = detail.lastAtom
                ? ` · picked ${detail.lastAtom.chain || 'A'}:${detail.lastAtom.resname}${detail.lastAtom.resnum}.${detail.lastAtom.atomName}`
                : '';
            txt.textContent = `${names[detail.mode] || detail.mode}: Click atom ${nextStep} of ${detail.needed}${fromStr} (Esc to exit)`;
        },

        renderMeasurementsList() {
            const listEl = document.getElementById('mv-measurements-list');
            const v = this._views?.molecularVisualizerState?.viewer;
            if (!listEl) return;
            const items = (v && typeof v.getMeasurements === 'function') ? v.getMeasurements() : [];
            this._updateTabBadges();
            if (!items.length) {
                listEl.innerHTML = '<div class="mv-note">Pick Dist, Angle, Dihed, or Label above (or on the left rail), then click atoms directly in 3D.</div>';
                return;
            }
            const tagColors = { distance: '#34d399', angle: '#fbbf24', dihedral: '#a78bfa', label: '#22d3ee' };
            listEl.innerHTML = items.map((m) => `
                <div class="mv-list-row">
                    <div class="mv-list-main">
                        <div class="mv-list-title" title="${esc(m.label)}">
                            <span style="display:inline-block;width:7px;height:7px;background:${tagColors[m.type] || '#94a3b8'};margin-right:5px;"></span>${esc(m.label)}
                        </div>
                        ${m.note ? `<div class="mv-list-sub">${esc(m.note)}</div>` : ''}
                    </div>
                    <span class="mv-val-pill">${esc(m.valueText)}</span>
                    <button type="button" class="mv-btn mv-btn-sm" data-mv-meas-focus="${esc(m.id)}" title="Zoom to measurement">Fit</button>
                    <button type="button" class="mv-btn mv-btn-sm mv-btn-danger" data-mv-meas-del="${esc(m.id)}" title="Delete">×</button>
                </div>
            `).join('');
            listEl.querySelectorAll('[data-mv-meas-focus]').forEach((b) => {
                b.addEventListener('click', () => v && v.focusMeasurement && v.focusMeasurement(b.dataset.mvMeasFocus));
            });
            listEl.querySelectorAll('[data-mv-meas-del]').forEach((b) => {
                b.addEventListener('click', () => v && v.removeMeasurement && v.removeMeasurement(b.dataset.mvMeasDel));
            });
        },

        /* ==================================================================
           Unified Telemetry & Picked-Residue Quick Actions
           ================================================================== */

        _showTelemetry(info, showActions) {
            const bar = document.getElementById('mv-telemetry-bar');
            const txt = document.getElementById('mv-telemetry-text');
            const acts = document.getElementById('mv-telemetry-actions');
            if (!bar || !txt || !info) return;
            const v = this._views?.molecularVisualizerState?.viewer;
            const hasConf = v && typeof v.hasConfidence === 'function' ? v.hasConfidence() : false;
            const conf = (hasConf && typeof v.getResidueConfidence === 'function')
                ? v.getResidueConfidence(info.chain, info.resnum) : null;
            const parts = [
                `${info.chain || 'A'}:${info.resname || '?'} ${info.resnum != null ? info.resnum : ''}`,
                info.atomName ? `${info.atomName}${info.element ? ' (' + info.element + ')' : ''}` : ''
            ].filter(Boolean);
            if (hasConf && conf && conf.score != null) {
                parts.push(`pLDDT ${conf.score.toFixed(1)}`);
            } else if (info.bFactor != null && isFinite(info.bFactor)) {
                parts.push(`B ${info.bFactor.toFixed(1)}`);
            }
            bar.hidden = false;
            bar.classList.remove('is-measuring');
            txt.textContent = parts.join(' · ');
            if (acts) acts.hidden = !showActions;
        },

        _hideTelemetry() {
            const bar = document.getElementById('mv-telemetry-bar');
            if (bar && !bar.classList.contains('is-measuring')) bar.hidden = true;
        },

        _hideTelemetryActions() {
            this._lastPickedInfo = null;
            const acts = document.getElementById('mv-telemetry-actions');
            if (acts) acts.hidden = true;
            this._hideTelemetry();
        },

        _handlePickedAction(act) {
            const info = this._lastPickedInfo;
            const v = this._views?.molecularVisualizerState?.viewer;
            if (!v) return;
            if (act === 'clear') {
                v.clearFocusBallAndStick();
                this._hideTelemetryActions();
                return;
            }
            if (!info) return;
            if (act === 'focus') {
                v.focusBallAndStick(info.chain, info.resnum, '#10b981', { zoom: true });
            } else if (act === 'label') {
                v.addLabelForResidue(info.chain, info.resnum, info.atomName || 'CA');
            } else if (act === 'isolate') {
                v.focusRegion([{ chain: info.chain, start: info.resnum, end: info.resnum }], { isolate: true });
            } else if (act === 'pocket') {
                this._selectNeighborhoodAroundCoords(info.x, info.y, info.z, 5.0, `${info.chain}:${info.resname}${info.resnum} (5 Å)`);
            }
        },

        /* ==================================================================
           Top-Right Auto Color-Scale Legend HUD
           ================================================================== */

        renderColorLegend(customTitle, customItems) {
            const hud = document.getElementById('mv-legend-hud');
            if (!hud) return;
            if (this._legendDismissed && !customTitle) { hud.hidden = true; return; }
            const state = this._views?.molecularVisualizerState;
            const v = state?.viewer;
            if (!state?.currentStructureText) { hud.hidden = true; return; }

            let title = customTitle || '';
            let bodyHtml = '';

            if (customTitle && Array.isArray(customItems)) {
                bodyHtml = `<div class="mv-legend-swatches">${customItems.map((it) =>
                    `<div class="mv-legend-swatch"><i style="background:${esc(it.color)};"></i><span>${esc(it.label)}</span></div>`
                ).join('')}</div>`;
            } else {
                const scheme = document.getElementById('mol-vis-color-scheme')?.value || state.colorScheme || 'chainid';
                if (scheme === 'plddt') {
                    const hasConf = v && typeof v.hasConfidence === 'function' ? v.hasConfidence() : false;
                    if (!hasConf) {
                        title = 'pLDDT (Unavailable)';
                        bodyHtml = '<div style="font-size:9px;color:var(--mv-muted);">Experimental structure — use B-Factor or By Chain.</div>';
                    } else {
                        const stats = v && v.getConfidenceStats ? v.getConfidenceStats() : null;
                        title = stats && stats.count ? `pLDDT · Mean ${stats.mean}` : 'pLDDT Confidence';
                        bodyHtml = `<div class="mv-legend-swatches">
                            <div class="mv-legend-swatch"><i style="background:#0053D6;"></i><span>Very high (&gt;90)</span></div>
                            <div class="mv-legend-swatch"><i style="background:#65CBF3;"></i><span>Confident (70–90)</span></div>
                            <div class="mv-legend-swatch"><i style="background:#FFDB13;"></i><span>Low (50–70)</span></div>
                            <div class="mv-legend-swatch"><i style="background:#FF7D45;"></i><span>Very low (&lt;50)</span></div>
                        </div>`;
                    }
                } else if (scheme === 'hydrophobicity') {
                    title = 'Hydrophobicity (KD)';
                    bodyHtml = `<div class="mv-legend-ramp" style="background:linear-gradient(90deg,#2dd4bf,#94a3b8,#f97316);"></div>
                        <div class="mv-legend-ramp-labels"><span>Hydrophilic</span><span>Hydrophobic</span></div>`;
                } else if (scheme === 'rainbow') {
                    title = 'Spectrum (N → C)';
                    bodyHtml = `<div class="mv-legend-ramp" style="background:linear-gradient(90deg,#3b82f6,#22d3ee,#22c55e,#eab308,#ef4444);"></div>
                        <div class="mv-legend-ramp-labels"><span>N-term</span><span>C-term</span></div>`;
                } else if (scheme === 'bfactor') {
                    title = 'B-Factor / Flex';
                    bodyHtml = `<div class="mv-legend-ramp" style="background:linear-gradient(90deg,#3b82f6,#22d3ee,#fbbf24,#ef4444);"></div>
                        <div class="mv-legend-ramp-labels"><span>Rigid</span><span>Flexible</span></div>`;
                } else if (scheme === 'charge') {
                    title = 'Charge & Polarity';
                    bodyHtml = `<div class="mv-legend-swatches">
                        <div class="mv-legend-swatch"><i style="background:#3b82f6;"></i><span>Basic (+ Arg, Lys, His)</span></div>
                        <div class="mv-legend-swatch"><i style="background:#ef4444;"></i><span>Acidic (− Asp, Glu)</span></div>
                        <div class="mv-legend-swatch"><i style="background:#10b981;"></i><span>Polar (Ser, Thr, Asn, Gln)</span></div>
                        <div class="mv-legend-swatch"><i style="background:#f59e0b;"></i><span>Aromatic (Phe, Trp)</span></div>
                        <div class="mv-legend-swatch"><i style="background:#94a3b8;"></i><span>Hydrophobic</span></div>
                    </div>`;
                } else if (scheme === 'secondary') {
                    title = 'Secondary Structure';
                    bodyHtml = `<div class="mv-legend-swatches">
                        <div class="mv-legend-swatch"><i style="background:#ff0080;"></i><span>α-Helix</span></div>
                        <div class="mv-legend-swatch"><i style="background:#ffc800;"></i><span>β-Sheet</span></div>
                        <div class="mv-legend-swatch"><i style="background:#cbd5e1;"></i><span>Coil / Loop</span></div>
                    </div>`;
                } else if (scheme === 'chainid' || scheme === 'chain') {
                    const summaries = v && v.getChainSummaries ? v.getChainSummaries() : [];
                    if (summaries.length < 2) { hud.hidden = true; return; }
                    const colors = (global.PhonosViewer && global.PhonosViewer.CHAIN_COLORS) || ['#10b981', '#60a5fa', '#fb923c', '#a78bfa'];
                    title = `Chains (${summaries.length})`;
                    bodyHtml = `<div class="mv-legend-swatches">${summaries.slice(0, 8).map((c, i) =>
                        `<div class="mv-legend-swatch"><i style="background:${colors[i % colors.length]};"></i><span>Chain ${esc(c.chain)} (${c.count} res)</span></div>`
                    ).join('')}</div>`;
                } else {
                    hud.hidden = true;
                    return;
                }
            }

            hud.hidden = false;
            hud.innerHTML = `<div class="mv-legend-head"><span>${esc(title)}</span><button type="button" class="mv-legend-close" title="Hide legend">×</button></div>${bodyHtml}`;
            hud.querySelector('.mv-legend-close')?.addEventListener('click', () => {
                this._legendDismissed = true;
                hud.hidden = true;
            });
        },

        /* ==================================================================
           Scene Objects Tree (with Kabsch Cα Structural Superposition + RMSD!)
           ================================================================== */

        syncSceneBadge() {
            const state = this._views?.molecularVisualizerState;
            const entry = state?.viewer?.getActiveEntry?.();
            if (!entry) return;
            const label = entry.isPrimary ? state.currentStructureName || entry.label : entry.label;
            this._updateTopbarBadge(label);
            const meta = document.getElementById('mv-struct-meta');
            if (meta && !entry.isPrimary) meta.textContent = 'Overlay';
            const badge = document.getElementById('mv-struct-badge');
            if (badge) badge.title = 'Editing ' + label;
            this._syncTopbarPresetHighlight();
            this.renderColorLegend();
        },

        renderSceneTree() {
            const views = this._views;
            const tree = document.getElementById('mol-vis-scene-tree');
            const countEl = document.getElementById('mol-vis-scene-count');
            const bulkEl = document.getElementById('mol-vis-scene-bulk-actions');
            const v = views?.molecularVisualizerState?.viewer;
            if (!tree) return;

            const entries = (v && typeof v.getSceneEntries === 'function') ? v.getSceneEntries() : [];
            if (entries.length) {
                views.syncMolVisEditTarget();
                this.syncSceneBadge();
            }
            const picker = document.getElementById('mv-edit-file');
            if (picker) {
                picker.parentElement.hidden = entries.length < 2;
                picker.replaceChildren(...entries.map((entry, index) =>
                    new Option((index + 1) + ' · ' + entry.label, entry.id, false, entry.id === v.getActiveEntryId())));
            }
            if (countEl) countEl.textContent = entries.length ? `(${entries.length})` : '';
            if (bulkEl) bulkEl.style.display = entries.length > 1 ? 'grid' : 'none';
            this._updateTabBadges();

            if (!entries.length) {
                tree.innerHTML = '<div class="mv-note">No structures loaded. Click <strong>+ Add file</strong> or drop files onto the viewport.</div>';
                return;
            }

            const styleOpts = [
                ['cartoon', 'Cartoon'], ['surface', 'Surface'], ['gaussian-surface', 'Gaussian'],
                ['ball-and-stick', 'Ball & Stick'], ['spacefill', 'Spacefill'], ['line', 'Lines'], ['backbone', 'Backbone']
            ];

            const hint = entries.length > 1
                ? '<div class="mv-note">Check one file for Style and 2D Map. Use the eye to show or hide it.</div>' : '';
            tree.innerHTML = hint + entries.map((e, idx) => {
                const opPct = Math.round((typeof e.opacity === 'number' ? e.opacity : 1) * 100);
                const swatchColor = e.color || (e.isPrimary
                    ? (views.molVisDefaultLayerColors.cartoon || '#3b82f6')
                    : views.molVisOverlayPalette[Math.max(0, idx - 1) % views.molVisOverlayPalette.length]);
                const optsHtml = styleOpts.map(([val, lbl]) =>
                    `<option value="${val}"${e.style === val ? ' selected' : ''}>${lbl}</option>`
                ).join('');
                const rmsdHtml = e.alignment
                    ? `<span class="mv-rmsd-pill" title="Cα RMSD across ${e.alignment.pairs} matched residues">RMSD ${e.alignment.rmsd.toFixed(2)} Å · ${e.alignment.pairs} Cα</span>`
                    : '';
                const activeId = (v && typeof v.getActiveEntryId === 'function') ? v.getActiveEntryId() : null;

                return `
                    <div class="mv-scene-item${e.id === activeId ? ' is-active' : ''}" data-scene-row="${esc(e.id)}">
                        <div class="mv-scene-item-top">
                            <input type="checkbox" data-scene-target="${esc(e.id)}" ${e.id === activeId ? 'checked' : ''} aria-label="File of interest ${idx + 1} · ${esc(e.label)}" title="Use for Style and 2D Map">
                            <div style="min-width:0;">
                                <button type="button" class="mv-scene-item-name" aria-pressed="${e.id === activeId}" title="Edit ${esc(e.label)}">${esc(e.label)}</button>
                                <div class="mv-scene-item-sub">
                                    <span>${esc((e.format || 'pdb').toUpperCase())}${e.isPrimary ? ' · Primary' : ' · Overlay'}</span>
                                    ${rmsdHtml}
                                </div>
                            </div>
                            <div style="display:flex;gap:3px;">
                                <label class="mv-eye" title="Show or hide file">
                                    <input type="checkbox" data-scene-vis="${esc(e.id)}" ${e.visible !== false ? 'checked' : ''} aria-label="Show ${esc(e.label)}">
                                    <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M2 12Q12 -3 22 12Q12 27 2 12Z"/><circle cx="12" cy="12" r="3"/><path class="mv-eye-slash" d="M3 3L21 21"/></svg>
                                </label>
                                ${e.isPrimary ? '' : `<button type="button" class="mv-btn mv-btn-sm mv-btn-primary" data-scene-align="${esc(e.id)}" title="Superpose onto Primary via Kabsch Cα alignment">Align</button>`}
                                <button type="button" class="mv-btn mv-btn-sm" data-scene-focus="${esc(e.id)}" aria-label="Fit ${esc(e.label)}" title="Zoom to structure">Fit</button>
                                ${e.isPrimary ? '' : `<button type="button" class="mv-btn mv-btn-sm mv-btn-danger" data-scene-remove="${esc(e.id)}" aria-label="Remove ${esc(e.label)}" title="Remove">×</button>`}
                            </div>
                        </div>
                        <div class="mv-scene-controls">
                            <input type="color" class="mv-color-swatch" data-scene-color="${esc(e.id)}" value="${esc(swatchColor)}" title="Structure color">
                            <select class="mv-select" data-scene-style="${esc(e.id)}" style="padding:3px 6px;font-size:10px;">${optsHtml}</select>
                            <input type="range" data-scene-op="${esc(e.id)}" min="0" max="100" value="${opPct}" style="height:3px;accent-color:#10b981;">
                            <span data-scene-opval="${esc(e.id)}" style="font-family:var(--font-mono);font-size:9px;color:var(--mv-muted);text-align:right;">${opPct}%</span>
                        </div>
                    </div>`;
            }).join('');

            if (entries.length) this.onAppearanceChanged();
            // Wire Kabsch Align buttons (other scene buttons are already delegated on #mol-vis-scene-tree)
            tree.querySelectorAll('[data-scene-align]').forEach((btn) => {
                btn.addEventListener('click', () => this.alignOverlayToPrimary(btn.dataset.sceneAlign, btn));
            });
        },

        async alignOverlayToPrimary(entryId, btn) {
            const v = this._views?.molecularVisualizerState?.viewer;
            if (!v || typeof v.getSceneEntries !== 'function') return;
            const entries = v.getSceneEntries();
            const primary = entries.find((e) => e.isPrimary) || entries[0];
            const target = entries.find((e) => e.id === entryId);
            if (!primary || !target || !primary.rawData || !target.rawData) {
                toast('warning', 'Both structures must have coordinate data loaded');
                return;
            }
            if (btn) { btn.disabled = true; btn.textContent = '…'; }
            try {
                const res = KabschAligner.alignTexts(primary.rawData, target.rawData);
                await v.replaceStructureData(entryId, res.alignedText, target.format, {
                    rmsd: res.rmsd,
                    pairs: res.pairs
                });
                this.renderSceneTree();
                if (v.getActiveEntryId() === entryId) this._views.renderMolVisInteractionDiagram();
                v.resetView();
                toast('success', `Aligned ${target.label} → RMSD ${res.rmsd.toFixed(2)} Å (${res.pairs} Cα pairs)`);
            } catch (err) {
                console.error('[MolVis] Kabsch alignment failed', err);
                toast('error', 'Alignment failed: ' + err.message);
            } finally {
                if (btn) { btn.disabled = false; btn.textContent = 'Align'; }
            }
        },

        /* ==================================================================
           Per-Chain Manager Panel
           ================================================================== */

        renderChainsPanel() {
            const host = document.getElementById('mv-chains-list');
            const v = this._views?.molecularVisualizerState?.viewer;
            if (!host) return;
            const summaries = (v && typeof v.getChainSummaries === 'function') ? v.getChainSummaries() : [];
            if (!summaries.length) {
                host.innerHTML = '<div class="mv-note">Load a structure to manage individual chains.</div>';
                return;
            }
            const hidden = (v && typeof v.getHiddenChains === 'function') ? v.getHiddenChains() : {};
            const colors = (global.PhonosViewer && global.PhonosViewer.CHAIN_COLORS) || ['#10b981', '#60a5fa', '#fb923c', '#a78bfa', '#fb7185', '#facc15', '#22d3ee', '#f472b6'];

            host.innerHTML = summaries.map((c, i) => `
                <div class="mv-chain-row">
                    <label style="display:flex;align-items:center;gap:6px;cursor:pointer;min-width:0;">
                        <input type="checkbox" data-mv-chain-vis="${esc(c.chain)}" ${hidden[c.chain] ? '' : 'checked'} style="accent-color:#10b981;">
                        <span class="mv-chain-dot" style="background:${colors[i % colors.length]};"></span>
                        <strong>Chain ${esc(c.chain)}</strong>
                        <span style="color:var(--mv-muted);font-size:9.5px;">${c.count}r${c.meanScore != null ? ` · ${c.meanScore}` : ''}</span>
                    </label>
                    <div style="display:flex;gap:3px;">
                        <button type="button" class="mv-btn mv-btn-sm" data-mv-chain-focus="${esc(c.chain)}" title="Zoom to chain ${esc(c.chain)}">Fit</button>
                        <button type="button" class="mv-btn mv-btn-sm" data-mv-chain-iso="${esc(c.chain)}" title="Isolate chain ${esc(c.chain)}">Iso</button>
                    </div>
                </div>
            `).join('');

            host.querySelectorAll('[data-mv-chain-vis]').forEach((cb) => {
                cb.addEventListener('change', async () => {
                    const nextHidden = Object.assign({}, v.getHiddenChains ? v.getHiddenChains() : {});
                    if (cb.checked) delete nextHidden[cb.dataset.mvChainVis];
                    else nextHidden[cb.dataset.mvChainVis] = true;
                    // Rebuild primary layers cleanly then apply hidden-chain filter
                    this._views.applyMolVisDisplayLayers();
                    if (Object.keys(nextHidden).length) {
                        await v.setHiddenChains(nextHidden);
                    } else {
                        v.setHiddenChains({});
                    }
                });
            });
            host.querySelectorAll('[data-mv-chain-focus]').forEach((b) => {
                b.addEventListener('click', () => v.focusChain(b.dataset.mvChainFocus, { isolate: false }));
            });
            host.querySelectorAll('[data-mv-chain-iso]').forEach((b) => {
                b.addEventListener('click', () => v.focusChain(b.dataset.mvChainIso, { isolate: true }));
            });
        },

        /* ==================================================================
           Bottom Docked Sequence & Selection Ruler
           ================================================================== */

        toggleSequenceDock(force) {
            const dock = document.getElementById('mv-seq-dock');
            const handle = document.getElementById('mv-seq-resize-handle');
            const railBtn = document.getElementById('mv-rail-seq');
            if (!dock) return;
            const show = (typeof force === 'boolean') ? force : dock.hidden;
            dock.hidden = !show;
            if (handle) handle.hidden = !show;
            if (railBtn) railBtn.classList.toggle('active', show);
            if (show) this.renderSequenceDock();
        },

        _bindSequenceDockResize() {
            const handle = document.getElementById('mv-seq-resize-handle');
            const dock = document.getElementById('mv-seq-dock');
            if (!handle || !dock) return;
            let dragging = false, startY = 0, startH = 124;
            const onMove = (ev) => {
                if (!dragging) return;
                const h = Math.max(78, Math.min(280, startH + (startY - ev.clientY)));
                dock.style.flexBasis = h + 'px';
                dock.style.height = h + 'px';
            };
            const onUp = () => {
                dragging = false;
                document.removeEventListener('mousemove', onMove);
                document.removeEventListener('mouseup', onUp);
            };
            handle.addEventListener('mousedown', (ev) => {
                ev.preventDefault();
                dragging = true;
                startY = ev.clientY;
                startH = dock.getBoundingClientRect().height || 124;
                document.addEventListener('mousemove', onMove);
                document.addEventListener('mouseup', onUp);
            });
            this._views.trackMolVisCleanup(() => {
                document.removeEventListener('mousemove', onMove);
                document.removeEventListener('mouseup', onUp);
            });
        },

        renderSequenceDock() {
            const views = this._views;
            const state = views?.molecularVisualizerState;
            const body = document.getElementById('mol-vis-seq-body');
            const chainSel = document.getElementById('mv-seq-chain-filter');
            if (!body || !views) return;

            const chains = views.buildMolVisSequenceData();
            if (!chains.length) {
                body.innerHTML = '<div class="mv-note">Load a structure to inspect its sequence. Click a residue to focus · Shift+click to select a range.</div>';
                if (chainSel) chainSel.innerHTML = '<option value="all">All Chains</option>';
                return;
            }

            // Populate chain dropdown
            if (chainSel) {
                const prev = this._seqChainFilter || 'all';
                chainSel.innerHTML = '<option value="all">All Chains (' + chains.length + ')</option>' +
                    chains.map((c) => `<option value="${esc(c.chain)}"${prev === c.chain ? ' selected' : ''}>Chain ${esc(c.chain)} (${c.residues.length})</option>`).join('');
                if (prev !== 'all' && !chains.some((c) => c.chain === prev)) this._seqChainFilter = 'all';
            }

            const hasConf = state.viewer && typeof state.viewer.hasConfidence === 'function'
                ? state.viewer.hasConfidence()
                : !!(state.viewer?.confidenceData && state.viewer.confidenceData.hasScores !== false);
            const confByChain = state.viewer?.confidenceData?.byChain || {};
            const ssLookup = {};
            ((state.currentAnalysisData && state.currentAnalysisData.residueDetails) || []).forEach((r) => {
                ssLookup[r.chain + ':' + r.num] = r.ss || 'coil';
            });

            const mode = this._seqColorMode || (hasConf ? 'plddt' : 'ss');
            const active = state.seqActive || null;
            const selRange = this._selectedRange;
            const visibleChains = this._seqChainFilter === 'all' ? chains : chains.filter((c) => c.chain === this._seqChainFilter);

            const rangeActionsEl = document.getElementById('mv-seq-range-actions');
            if (rangeActionsEl) rangeActionsEl.hidden = !selRange;

            let html = '';
            visibleChains.forEach((ch) => {
                const cmap = {};
                const bmap = {};
                (confByChain[ch.chain] || []).forEach((e) => {
                    cmap[e.resi] = e.score;
                    if (e.rawB != null) bmap[e.resi] = e.rawB;
                });
                html += `<div class="mv-seq-chain-row"><button type="button" class="mv-seq-chain-tag" data-seq-chain-fit="${esc(ch.chain)}" title="Focus Chain ${esc(ch.chain)}">${esc(ch.chain)} · ${ch.residues.length}</button><div class="mv-seq-cells-strip">`;
                ch.residues.forEach((r, idx) => {
                    const score = hasConf ? cmap[r.resi] : null;
                    const rawB = bmap[r.resi];
                    const ss = ssLookup[ch.chain + ':' + r.resi] || 'coil';
                    let cellStyle = '';
                    if (mode === 'plddt' && hasConf && score != null) {
                        const c = views.getMolVisConfColor(score);
                        cellStyle = `background:${c.bg};color:${c.fg};`;
                    } else if (mode === 'ss' || (mode === 'plddt' && !hasConf)) {
                        if (ss === 'helix') cellStyle = 'background:rgba(239,68,68,0.45);color:#fff;';
                        else if (ss === 'sheet') cellStyle = 'background:rgba(59,130,246,0.45);color:#fff;';
                    } else if (mode === 'hydro') {
                        const h = AA_HYDRO[r.aa];
                        if (h != null) {
                            const bg = h >= 2 ? 'rgba(249,115,22,0.55)' : (h <= -2 ? 'rgba(45,212,191,0.45)' : 'rgba(148,163,184,0.2)');
                            cellStyle = `background:${bg};color:#fff;`;
                        }
                    } else if (mode === 'charge') {
                        if (r.aa === 'R' || r.aa === 'K' || r.aa === 'H') cellStyle = 'background:rgba(59,130,246,0.6);color:#fff;';
                        else if (r.aa === 'D' || r.aa === 'E') cellStyle = 'background:rgba(239,68,68,0.6);color:#fff;';
                    }

                    const isActive = active && active.chain === ch.chain && active.resi === r.resi;
                    const inRange = selRange && selRange.chain === ch.chain && r.resi >= selRange.start && r.resi <= selRange.end;
                    const showTick = (idx === 0) || (r.resi % 10 === 0);
                    const metricTip = (hasConf && score != null)
                        ? ` · pLDDT ${Math.round(score <= 1 ? score * 100 : score)}`
                        : (rawB != null ? ` · B ${rawB.toFixed(1)}` : '');
                    const tip = `${ch.chain}${r.resi} ${r.resName}${metricTip} · ${ss}`;
                    html += `<div class="mv-seq-unit">
                        <span class="mv-seq-tick">${showTick ? r.resi : ''}</span>
                        <span class="mv-seq-ss ss-${ss}"></span>
                        <span class="mol-vis-seq-cell${isActive ? ' active' : ''}${inRange ? ' in-range' : ''}" data-chain="${esc(ch.chain)}" data-resi="${r.resi}" style="${cellStyle}" title="${esc(tip)}">${esc(r.aa)}</span>
                    </div>`;
                });
                html += '</div></div>';
            });
            body.innerHTML = html;

            // Chain fit tag + Shift-click range selection
            body.querySelectorAll('[data-seq-chain-fit]').forEach((b) => {
                b.addEventListener('click', () => state.viewer && state.viewer.focusChain(b.dataset.seqChainFit));
            });
            // Intercept shift-click on cells for range selection (normal click is handled by app.js delegation)
            body.querySelectorAll('.mol-vis-seq-cell').forEach((cell) => {
                cell.addEventListener('click', (e) => {
                    const ch = cell.dataset.chain;
                    const resi = parseInt(cell.dataset.resi, 10);
                    if (e.shiftKey && this._seqRangeAnchor && this._seqRangeAnchor.chain === ch) {
                        e.stopPropagation();
                        const start = Math.min(this._seqRangeAnchor.resi, resi);
                        const end = Math.max(this._seqRangeAnchor.resi, resi);
                        this._selectedRange = { chain: ch, start, end };
                        this.renderSequenceDock();
                        this._applySelectedSequenceRange(false);
                    } else {
                        this._seqRangeAnchor = { chain: ch, resi };
                        this._selectedRange = null;
                        const ra = document.getElementById('mv-seq-range-actions');
                        if (ra) ra.hidden = true;
                        this._syncPlotsToResidue(ch, resi, true);
                    }
                }, true);
            });
        },

        _highlightSequenceCell(chain, resnum, scroll) {
            const body = document.getElementById('mol-vis-seq-body');
            if (!body || !chain || resnum == null) return;
            body.querySelectorAll('.mol-vis-seq-cell.active').forEach((el) => el.classList.remove('active'));
            const cell = body.querySelector(`.mol-vis-seq-cell[data-chain="${CSS.escape(String(chain))}"][data-resi="${CSS.escape(String(resnum))}"]`);
            if (cell) {
                cell.classList.add('active');
                if (scroll) {
                    try { cell.scrollIntoView({ behavior: 'smooth', inline: 'center', block: 'nearest' }); } catch (e) {}
                }
            }
        },

        _applySelectedSequenceRange(isolate) {
            const r = this._selectedRange;
            const v = this._views?.molecularVisualizerState?.viewer;
            if (!r || !v) return;
            v.focusResiduesList([{ chain: r.chain, start: r.start, end: r.end, color: '#fbbf24' }], {
                isolate,
                zoom: true,
                ballAndStick: true
            });
            toast('info', `${isolate ? 'Isolated' : 'Focused'} ${r.chain}:${r.start}–${r.end}`);
        },

        _handleSequenceSearch(rawQuery, focusNow) {
            const statusEl = document.getElementById('mv-seq-search-status');
            const body = document.getElementById('mol-vis-seq-body');
            const v = this._views?.molecularVisualizerState?.viewer;
            if (body) body.querySelectorAll('.mol-vis-seq-cell.motif-hit').forEach((el) => el.classList.remove('motif-hit'));
            const q = String(rawQuery || '').trim();
            if (!q) { if (statusEl) statusEl.textContent = ''; return; }

            // 1) Range or residue number syntax: "42", "40-65", "A:40-65", "A42"
            const mRange = q.match(/^(?:([A-Za-z0-9_]+)\s*:\s*)?(\d+)(?:\s*-\s*(\d+))?$/);
            if (mRange) {
                const chains = this._views.buildMolVisSequenceData();
                const ch = mRange[1] ? mRange[1].toUpperCase() : (chains[0] ? chains[0].chain : 'A');
                const start = parseInt(mRange[2], 10);
                const end = mRange[3] ? parseInt(mRange[3], 10) : start;
                if (statusEl) statusEl.textContent = `${ch}:${start}${end !== start ? '-' + end : ''}`;
                if (body) {
                    for (let r = start; r <= end; r++) {
                        const cell = body.querySelector(`.mol-vis-seq-cell[data-chain="${CSS.escape(ch)}"][data-resi="${r}"]`);
                        if (cell) cell.classList.add('motif-hit');
                    }
                    const first = body.querySelector(`.mol-vis-seq-cell[data-chain="${CSS.escape(ch)}"][data-resi="${start}"]`);
                    if (first) first.scrollIntoView({ behavior: 'smooth', inline: 'center', block: 'nearest' });
                }
                if (focusNow && v) {
                    v.focusResiduesList([{ chain: ch, start, end, color: '#22d3ee' }], { zoom: true, ballAndStick: true });
                }
                return;
            }

            // 2) Amino-acid motif search with X/. wildcard (e.g., GXGXXG, C..C)
            const motif = q.toUpperCase().replace(/[^A-Z.]/g, '');
            if (motif.length < 2) { if (statusEl) statusEl.textContent = ''; return; }
            const re = new RegExp(motif.replace(/X/g, '.'), 'g');
            const chains = this._views.buildMolVisSequenceData();
            const hits = [];
            chains.forEach((ch) => {
                const seqStr = ch.residues.map((r) => r.aa).join('');
                let match;
                re.lastIndex = 0;
                while ((match = re.exec(seqStr)) !== null) {
                    const startRes = ch.residues[match.index].resi;
                    const endRes = ch.residues[match.index + match[0].length - 1].resi;
                    hits.push({ chain: ch.chain, start: startRes, end: endRes, color: '#22d3ee' });
                    if (body) {
                        for (let k = match.index; k < match.index + match[0].length; k++) {
                            const r = ch.residues[k].resi;
                            const cell = body.querySelector(`.mol-vis-seq-cell[data-chain="${CSS.escape(ch.chain)}"][data-resi="${r}"]`);
                            if (cell) cell.classList.add('motif-hit');
                        }
                    }
                    re.lastIndex = match.index + 1;
                }
            });
            if (statusEl) statusEl.textContent = hits.length ? `${hits.length} hit${hits.length === 1 ? '' : 's'}` : '0 hits';
            if (focusNow && hits.length && v) {
                v.focusResiduesList(hits, { zoom: true, ballAndStick: true, isolate: false });
                toast('success', `Found ${hits.length} motif match${hits.length === 1 ? '' : 'es'} for ${motif}`);
            }
        },

        /* ==================================================================
           Inspect Tab: Selection Builder, Pocket Neighborhood & Bookmarks
           ================================================================== */

        _applySelectionBuilder(isolate) {
            const v = this._views?.molecularVisualizerState?.viewer;
            if (!v || !this._views.molecularVisualizerState.currentStructureText) {
                toast('info', 'Load a structure first');
                return;
            }
            const chain = (document.getElementById('mv-sel-chain')?.value || 'A').trim() || 'A';
            const from = parseInt(document.getElementById('mv-sel-from')?.value || '', 10);
            const to = parseInt(document.getElementById('mv-sel-to')?.value || '', 10);
            if (Number.isNaN(from) && Number.isNaN(to)) {
                v.focusChain(chain, { isolate });
                return;
            }
            const start = Number.isNaN(from) ? 1 : from;
            const end = Number.isNaN(to) ? start : Math.max(start, to);
            v.focusResiduesList([{ chain, start, end, color: '#10b981' }], { isolate, zoom: true, ballAndStick: true });
        },

        _saveBuilderSelection() {
            const chain = (document.getElementById('mv-sel-chain')?.value || 'A').trim() || 'A';
            const from = parseInt(document.getElementById('mv-sel-from')?.value || '1', 10) || 1;
            const to = parseInt(document.getElementById('mv-sel-to')?.value || String(from), 10) || from;
            const item = {
                id: 'sel-' + Date.now(),
                label: `${chain}:${from}–${to}`,
                ranges: [{ chain, start: Math.min(from, to), end: Math.max(from, to), color: '#10b981' }]
            };
            this._customSelections.push(item);
            this._renderSavedSelections();
        },

        _renderSavedSelections() {
            const host = document.getElementById('mv-saved-selections');
            const v = this._views?.molecularVisualizerState?.viewer;
            if (!host) return;
            host.innerHTML = this._customSelections.map((s) => `
                <div class="mv-list-row">
                    <span class="mv-list-title">${esc(s.label)}</span>
                    <div style="display:flex;gap:3px;">
                        <button type="button" class="mv-btn mv-btn-sm" data-mv-ssel-fit="${esc(s.id)}">Focus</button>
                        <button type="button" class="mv-btn mv-btn-sm" data-mv-ssel-iso="${esc(s.id)}">Iso</button>
                        <button type="button" class="mv-btn mv-btn-sm mv-btn-danger" data-mv-ssel-del="${esc(s.id)}">×</button>
                    </div>
                </div>
            `).join('');
            host.querySelectorAll('[data-mv-ssel-fit]').forEach((b) => {
                b.addEventListener('click', () => {
                    const s = this._customSelections.find((x) => x.id === b.dataset.mvSselFit);
                    if (s && v) v.focusResiduesList(s.ranges, { zoom: true, isolate: false });
                });
            });
            host.querySelectorAll('[data-mv-ssel-iso]').forEach((b) => {
                b.addEventListener('click', () => {
                    const s = this._customSelections.find((x) => x.id === b.dataset.mvSselIso);
                    if (s && v) v.focusResiduesList(s.ranges, { zoom: true, isolate: true });
                });
            });
            host.querySelectorAll('[data-mv-ssel-del]').forEach((b) => {
                b.addEventListener('click', () => {
                    this._customSelections = this._customSelections.filter((x) => x.id !== b.dataset.mvSselDel);
                    this._renderSavedSelections();
                });
            });
        },

        selectPocketAroundLigand() {
            const views = this._views;
            const state = views?.molecularVisualizerState;
            const v = state?.viewer;
            if (!v || !state?.currentStructureText) { toast('info', 'Load a structure first'); return; }
            const radius = parseFloat(document.getElementById('mv-pocket-radius')?.value || '5.0') || 5.0;
            const atoms = views.collectMolVisAllAtoms();
            const ligs = views.detectMolVisLigands(atoms);
            if (!ligs.length) { toast('warning', 'No ligand detected in structure'); return; }
            const key = state.interactionLigandKey || ligs[0].key;
            const ligAtoms = atoms.filter((a) => `${a.chain}:${a.resi}:${a.resName}` === key);
            if (!ligAtoms.length) return;
            const r2 = radius * radius;
            const seen = new Set();
            const ranges = [];
            for (const a of atoms) {
                if (!views.molVisIsPolymerResidue(a.resName)) continue;
                const rkey = `${a.chain}:${a.resi}`;
                if (seen.has(rkey)) continue;
                for (const l of ligAtoms) {
                    const d2 = (a.x - l.x) ** 2 + (a.y - l.y) ** 2 + (a.z - l.z) ** 2;
                    if (d2 <= r2) {
                        seen.add(rkey);
                        ranges.push({ chain: a.chain, start: a.resi, end: a.resi, color: '#34d399' });
                        break;
                    }
                }
            }
            if (!ranges.length) { toast('info', `No polymer residues within ${radius.toFixed(1)} Å`); return; }
            v.focusResiduesList(ranges, { isolate: true, zoom: true, ballAndStick: true });
            toast('success', `Pocket spotlight: ${ranges.length} residues within ${radius.toFixed(1)} Å`);
        },

        _selectNeighborhoodAroundCoords(cx, cy, cz, radius, label) {
            const views = this._views;
            const v = views?.molecularVisualizerState?.viewer;
            if (!v || cx == null) return;
            const atoms = views.collectMolVisAllAtoms();
            const r2 = radius * radius;
            const seen = new Set();
            const ranges = [];
            for (const a of atoms) {
                if (!views.molVisIsPolymerResidue(a.resName)) continue;
                const rkey = `${a.chain}:${a.resi}`;
                if (seen.has(rkey)) continue;
                const d2 = (a.x - cx) ** 2 + (a.y - cy) ** 2 + (a.z - cz) ** 2;
                if (d2 <= r2) {
                    seen.add(rkey);
                    ranges.push({ chain: a.chain, start: a.resi, end: a.resi, color: '#34d399' });
                }
            }
            if (ranges.length) {
                v.focusResiduesList(ranges, { isolate: true, zoom: true, ballAndStick: true });
                toast('success', `${label}: ${ranges.length} neighboring residues`);
            }
        },

        _loadPersistedBookmarks() {
            try {
                const raw = sessionStorage.getItem('mvCameraBookmarks');
                this._bookmarks = raw ? JSON.parse(raw) : [];
                if (!Array.isArray(this._bookmarks)) this._bookmarks = [];
            } catch (e) { this._bookmarks = []; }
        },

        _persistBookmarks() {
            try { sessionStorage.setItem('mvCameraBookmarks', JSON.stringify(this._bookmarks.slice(0, 20))); } catch (e) {}
        },

        saveCameraBookmark() {
            const state = this._views?.molecularVisualizerState;
            const v = state?.viewer;
            if (!v || typeof v.getCameraSnapshot !== 'function') return;
            const snap = v.getCameraSnapshot();
            if (!snap) { toast('warning', 'Load a structure before saving a camera view'); return; }
            const idx = this._bookmarks.length + 1;
            const defaultName = `${(state.currentStructureName || 'View').slice(0, 18)} #${idx}`;
            this._bookmarks.push({ id: 'bm-' + Date.now(), name: defaultName, snapshot: snap });
            this._persistBookmarks();
            this.renderBookmarksList();
            toast('success', `Saved camera view: ${defaultName}`);
        },

        renderBookmarksList() {
            const host = document.getElementById('mv-bookmarks-list');
            const v = this._views?.molecularVisualizerState?.viewer;
            if (!host) return;
            if (!this._bookmarks.length) {
                host.innerHTML = '<div class="mv-note">Save camera angles to jump back between binding pockets and overview shots.</div>';
                return;
            }
            host.innerHTML = this._bookmarks.map((bm) => `
                <div class="mv-list-row">
                    <span class="mv-list-title" title="${esc(bm.name)}">${esc(bm.name)}</span>
                    <div style="display:flex;gap:3px;">
                        <button type="button" class="mv-btn mv-btn-sm mv-btn-primary" data-mv-bm-go="${esc(bm.id)}">Go</button>
                        <button type="button" class="mv-btn mv-btn-sm mv-btn-danger" data-mv-bm-del="${esc(bm.id)}">×</button>
                    </div>
                </div>
            `).join('');
            host.querySelectorAll('[data-mv-bm-go]').forEach((b) => {
                b.addEventListener('click', () => {
                    const bm = this._bookmarks.find((x) => x.id === b.dataset.mvBmGo);
                    if (bm && v && v.setCameraSnapshot) v.setCameraSnapshot(bm.snapshot, 300);
                });
            });
            host.querySelectorAll('[data-mv-bm-del]').forEach((b) => {
                b.addEventListener('click', () => {
                    this._bookmarks = this._bookmarks.filter((x) => x.id !== b.dataset.mvBmDel);
                    this._persistBookmarks();
                    this.renderBookmarksList();
                });
            });
        },

        /* ==================================================================
           Multi-Model / Docking Pose Conformer Playback
           ================================================================== */

        _extractSdfPoses(text, fileName) {
            if (!text) return null;
            const isSdf = /\.(sdf|mol)$/i.test(fileName || '') || /\$\$\$\$/.test(text);
            if (!isSdf) return null;
            const blocks = text.split(/\$\$\$\$/).map((b) => b.trim()).filter((b) => b.length > 20);
            return blocks.length > 1 ? blocks.map((b) => b + '\n$$$$\n') : null;
        },

        _refreshModelBar() {
            const bar = document.getElementById('mv-model-bar');
            const slider = document.getElementById('mv-model-slider');
            const label = document.getElementById('mv-model-label');
            const v = this._views?.molecularVisualizerState?.viewer;
            if (!bar || !slider || !label) return;

            const total = this._sdfPoses
                ? this._sdfPoses.length
                : (v && typeof v.getModelCount === 'function' ? v.getModelCount() : 1);
            if (total <= 1) {
                bar.hidden = true;
                this._stopModelPlayback();
                return;
            }
            const cur = this._sdfPoses ? (this._sdfPoseIdx || 0) : (v.getCurrentModelIndex ? v.getCurrentModelIndex() : 0);
            bar.hidden = false;
            slider.max = String(total - 1);
            slider.value = String(cur);
            label.textContent = `${this._sdfPoses ? 'Pose' : 'Model'} ${cur + 1} / ${total}`;
        },

        async setModelIndex(idx) {
            const v = this._views?.molecularVisualizerState?.viewer;
            const slider = document.getElementById('mv-model-slider');
            const label = document.getElementById('mv-model-label');
            if (!v) return;
            if (this._sdfPoses && this._sdfPoses.length > 1) {
                const total = this._sdfPoses.length;
                const clamped = ((idx % total) + total) % total;
                this._sdfPoseIdx = clamped;
                const snap = v.getCameraSnapshot ? v.getCameraSnapshot() : null;
                await v.loadData(this._sdfPoses[clamped], 'sdf', { label: `Pose ${clamped + 1}` });
                if (snap && v.setCameraSnapshot) v.setCameraSnapshot(snap, 0);
                if (slider) slider.value = String(clamped);
                if (label) label.textContent = `Pose ${clamped + 1} / ${total}`;
                return;
            }
            const total = v.getModelCount ? v.getModelCount() : 1;
            if (total <= 1) return;
            const clamped = ((idx % total) + total) % total;
            await v.setModelIndex(clamped);
            if (slider) slider.value = String(clamped);
            if (label) label.textContent = `Model ${clamped + 1} / ${total}`;
        },

        stepModel(delta) {
            const slider = document.getElementById('mv-model-slider');
            const cur = parseInt(slider?.value || '0', 10) || 0;
            this.setModelIndex(cur + delta);
        },

        toggleModelPlayback() {
            const btn = document.getElementById('mv-model-play');
            if (this._modelPlayTimer) {
                this._stopModelPlayback();
                return;
            }
            if (btn) btn.textContent = '⏸';
            this._modelPlayTimer = setInterval(() => this.stepModel(1), 450);
        },

        _stopModelPlayback() {
            if (this._modelPlayTimer) { clearInterval(this._modelPlayTimer); this._modelPlayTimer = null; }
            const btn = document.getElementById('mv-model-play');
            if (btn) btn.textContent = '▶';
        },

        /* ==================================================================
           Split-Screen Dual 3D Comparison with Linked Camera Sync
           ================================================================== */

        toggleSplit3D(force) {
            const sec = document.getElementById('mv-viewport-secondary');
            const leftBar = document.getElementById('mv-split-bar-left');
            const btn = document.getElementById('mv-split-3d-btn');
            if (!sec) return;
            const next = typeof force === 'boolean' ? force : !this._splitCompareOn;
            if (next === this._splitCompareOn) return;
            this._splitCompareOn = next;
            sec.hidden = !next;
            if (leftBar) leftBar.hidden = !next;
            if (btn) btn.classList.toggle('active', next);
            document.getElementById('mv-workbench')?.classList.toggle('is-split-3d', next);

            const linkControl = document.querySelector('.mv-link-control');
            if (linkControl) linkControl.hidden = !next;
            this._cameraSide = 'left';
            sec.classList.remove('is-active-frame');
            document.getElementById('mol-vis-main')?.classList.add('is-active-frame');

            const insp = document.getElementById('mol-vis-sidebar');
            const handle = document.getElementById('mol-vis-resize-handle');
            const inspBtn = document.getElementById('mv-toggle-inspector-btn');
            const wb = document.getElementById('mv-workbench');

            if (next) {
                // Close competing side split panes so dual 3D viewports stay wide and legible
                if (this._views?.molecularVisualizerState?.diagramDockedSplit && typeof this._views.toggleMolVisDiagramDock === 'function') {
                    try { this._views.toggleMolVisDiagramDock(false); } catch (e) {}
                }
                if (this._plotsDockedSplit) {
                    try { this.togglePlotsSplit(false); } catch (e) {}
                }
                if (insp && wb && wb.clientWidth < 1260 && !insp.classList.contains('is-collapsed')) {
                    insp.classList.add('is-collapsed');
                    if (handle) handle.hidden = true;
                    if (inspBtn) inspBtn.classList.remove('active');
                    this._autoCollapsedForSplit3D = true;
                }
                if (!this._splitViewer && typeof global.PhonosViewer !== 'undefined') {
                    this._splitViewer = global.PhonosViewer.create('mol-vis-viewport-2', {
                        hideControls: true,
                        visualStyle: 'cartoon',
                        bgColor: { r: 9, g: 9, b: 11 }
                    });
                }
                if (this._splitViewer) {
                    this._rightNav = bindNavigation(this._splitViewer, 'right', this);
                    this._syncCamera('left');
                }
                toast('info', 'Split 3D Compare ON — load a second structure in the right viewport');
            } else {
                this._rightNav?.destroy();
                this._rightNav = null;
                if (insp && this._autoCollapsedForSplit3D) {
                    insp.classList.remove('is-collapsed');
                    if (handle) handle.hidden = false;
                    if (inspBtn) inspBtn.classList.add('active');
                    this._autoCollapsedForSplit3D = false;
                }
            }
            this._views.molecularVisualizerState.viewer?.resize();
            if (next) this._splitViewer?.resize();
        },

        async loadSplitRightPdb(pdbId) {
            if (!this._splitViewer) return;
            const clean = String(pdbId || '').trim().toUpperCase().replace(/[^A-Z0-9]/g, '');
            if (clean.length < 4) { toast('warning', 'Enter a valid 4-char PDB ID'); return; }
            try {
                const r = await fetch(`/api/databases/pdb/${encodeURIComponent(clean)}/download?format=pdb`);
                if (!r.ok) throw new Error('HTTP ' + r.status);
                const ct = r.headers.get('content-type') || '';
                const text = ct.includes('application/json') ? ((await r.json()).content || '') : await r.text();
                await this._splitViewer.loadData(text, 'pdb', { label: clean + '.pdb' });
                this._syncCamera('left');
                const lbl = document.getElementById('mv-split-name-right');
                if (lbl) lbl.textContent = clean + '.pdb';
                toast('success', `Loaded ${clean} in Right Compare viewport`);
            } catch (err) {
                toast('error', `Failed to load PDB ${clean}: ${err.message}`);
            }
        },

        async loadSplitRightFile(file) {
            if (!this._splitViewer || !file) return;
            try {
                const raw = await file.text();
                const fmt = this._views.getMolVisMolstarFormat(raw, file.name);
                await this._splitViewer.loadData(raw, fmt, { label: file.name });
                this._syncCamera('left');
                const lbl = document.getElementById('mv-split-name-right');
                if (lbl) lbl.textContent = file.name;
                toast('success', `Loaded ${file.name} in Right Compare viewport`);
            } catch (err) {
                toast('error', `Failed to load ${file.name}: ${err.message}`);
            }
        },

        _syncCamera(side, snapshot) {
            if (!this._splitCompareOn || !this._splitLinked || side !== this._cameraSide) return;
            const left = this._views?.molecularVisualizerState?.viewer;
            const right = this._splitViewer;
            if (!left?._hasLoadedStructure || !right?._hasLoadedStructure) return;
            const [source, dest] = side === 'left' ? [left, right] : [right, left];
            const snap = snapshot || source.getCameraSnapshot();
            if (!snap || !snap.radiusMax) return;
            const mapped = linkedCamera(snap, source.instance?.plugin?.canvas3d?.boundingSphere,
                dest.instance?.plugin?.canvas3d?.boundingSphere, this._exactLink);
            if (!mapped || sameCamera(mapped, dest.getCameraSnapshot())) return;
            if (dest.getCameraMode() !== mapped.mode) dest.setCameraMode(mapped.mode);
            dest.setCameraSnapshot(mapped, 0);
        },

        /* ==================================================================
           Protein Structure & Deep BioPython Analysis Panels
           ================================================================== */

        renderAnalysisPanels() {
            const views = this._views;
            const data = views?.molecularVisualizerState?.currentAnalysisData;
            const headerBody = document.getElementById('mv-an-header-body');
            const pdbBadge = document.getElementById('mv-an-pdbid');
            const propsBody = document.getElementById('mv-an-props-body');
            const ssBody = document.getElementById('mv-an-ss-body');
            const aaBody = document.getElementById('mv-an-aa-body');
            if (!headerBody) return;

            if (!data) {
                headerBody.innerHTML = '<div class="mv-note">Load a structure to compute metadata and biophysical properties.</div>';
                if (pdbBadge) pdbBadge.textContent = '—';
                if (propsBody) propsBody.innerHTML = '<div class="mv-note">No sequence parsed yet.</div>';
                if (ssBody) ssBody.innerHTML = '<div class="mv-note">Load a protein structure to view helix/sheet/coil distribution.</div>';
                if (aaBody) aaBody.innerHTML = '<div class="mv-note">Load a structure to inspect composition.</div>';
                return;
            }

            if (pdbBadge) pdbBadge.textContent = data.header?.id && data.header.id !== 'N/A' ? data.header.id : 'LOCAL';
            headerBody.innerHTML = `
                <div class="mv-metric-grid">
                    <div class="mv-metric-box"><span>Atoms</span><strong>${data.atomCount.toLocaleString()}</strong></div>
                    <div class="mv-metric-box"><span>Residues</span><strong>${data.residueCount.toLocaleString()}</strong></div>
                    <div class="mv-metric-box"><span>Chains</span><strong>${data.chainCount}</strong></div>
                    <div class="mv-metric-box"><span>Resolution</span><strong>${esc(data.header?.resolution || '—')}</strong></div>
                </div>
                <div style="font-size:10px;color:var(--mv-text-dim);margin-top:4px;"><strong>Method:</strong> ${esc(data.header?.method || 'Predicted / Unknown')}</div>
                ${data.header?.title && data.header.title !== 'N/A' ? `<div class="mv-note">${esc(data.header.title)}</div>` : ''}
            `;

            const metrics = computeProteinMetrics(data);
            if (propsBody) {
                if (metrics) {
                    const chargePos = Math.max(4, Math.min(96, 50 + metrics.netCharge * 2));
                    propsBody.innerHTML = `
                        <div class="mv-metric-grid">
                            <div class="mv-metric-box"><span>Mol. Weight</span><strong>${metrics.mwKDa.toFixed(2)} kDa</strong></div>
                            <div class="mv-metric-box"><span>Isoelectric pI</span><strong>${metrics.pI.toFixed(2)}</strong></div>
                            <div class="mv-metric-box"><span>GRAVY</span><strong>${metrics.gravy.toFixed(3)}</strong><small>${metrics.gravy >= 0 ? 'Hydrophobic' : 'Hydrophilic'}</small></div>
                            <div class="mv-metric-box"><span>Aliphatic Idx</span><strong>${metrics.aliphatic.toFixed(1)}</strong><small>Thermostability</small></div>
                            <div class="mv-metric-box"><span>Extinction ε</span><strong>${metrics.extinction.toLocaleString()}</strong><small>M⁻¹cm⁻¹ (280 nm)</small></div>
                            <div class="mv-metric-box"><span>Net Charge (7.4)</span><strong>${metrics.netCharge >= 0 ? '+' : ''}${metrics.netCharge.toFixed(1)}</strong></div>
                        </div>
                        <div style="margin-top:4px;">
                            <div style="height:6px;background:linear-gradient(90deg,#ef4444,#fbbf24,#22c55e,#3b82f6);position:relative;">
                                <div style="position:absolute;top:-2px;left:${chargePos}%;width:10px;height:10px;background:#fff;border:2px solid #09090b;transform:translateX(-50%);"></div>
                            </div>
                            <div style="display:flex;justify-content:space-between;font-family:var(--font-mono);font-size:8.5px;color:var(--mv-muted);margin-top:3px;"><span>Acidic (−)</span><span>Neutral</span><span>Basic (+)</span></div>
                        </div>
                    `;
                } else if (data.isNucleic) {
                    propsBody.innerHTML = `
                        <div class="mv-metric-grid">
                            <div class="mv-metric-box"><span>Nucleic Type</span><strong>${esc(data.nucleicType || 'DNA/RNA')}</strong></div>
                            <div class="mv-metric-box"><span>GC Content</span><strong>${esc(data.gcContent || '0')}%</strong></div>
                        </div>`;
                } else {
                    propsBody.innerHTML = '<div class="mv-note">Small molecule / non-polymer structure.</div>';
                }
            }

            // Secondary structure (clickable to spotlight in 3D)
            if (ssBody) {
                const ss = data.secondaryStructure || { helix: 0, sheet: 0, coil: 0, total: 0 };
                const tot = ss.total || 1;
                const hPct = (ss.helix / tot) * 100, sPct = (ss.sheet / tot) * 100, cPct = (ss.coil / tot) * 100;
                ssBody.innerHTML = `
                    <div style="display:flex;height:14px;border:1px solid var(--mv-line);overflow:hidden;">
                        <div style="width:${hPct.toFixed(1)}%;background:#ff0080;" title="Helix: ${ss.helix}"></div>
                        <div style="width:${sPct.toFixed(1)}%;background:#ffc800;" title="Sheet: ${ss.sheet}"></div>
                        <div style="width:${cPct.toFixed(1)}%;background:#64748b;" title="Coil: ${ss.coil}"></div>
                    </div>
                    <div style="display:grid;grid-template-columns:repeat(3,1fr);gap:6px;">
                        <button type="button" class="mv-ss-click" data-mv-ss-focus="helix" title="Spotlight all α-helices in 3D"><span style="color:#ff0080;">● Helix</span><br><strong>${hPct.toFixed(1)}%</strong> (${ss.helix})</button>
                        <button type="button" class="mv-ss-click" data-mv-ss-focus="sheet" title="Spotlight all β-sheets in 3D"><span style="color:#ffc800;">● Sheet</span><br><strong>${sPct.toFixed(1)}%</strong> (${ss.sheet})</button>
                        <button type="button" class="mv-ss-click" data-mv-ss-focus="coil" title="Spotlight all coils/loops in 3D"><span style="color:#cbd5e1;">● Coil</span><br><strong>${cPct.toFixed(1)}%</strong> (${ss.coil})</button>
                    </div>
                    <div class="mv-note">Click Helix, Sheet, or Coil to spotlight those segments in 3D.</div>`;
                ssBody.querySelectorAll('[data-mv-ss-focus]').forEach((b) => {
                    b.addEventListener('click', () => this.focusSecondaryStructureIn3D(b.dataset.mvSsFocus));
                });
            }

            // AA composition bars (clickable to spotlight every residue of that type in 3D)
            if (aaBody) {
                if (metrics) {
                    const topAAs = Object.entries(metrics.counts).sort((a, b) => b[1] - a[1]);
                    const maxC = topAAs[0] ? topAAs[0][1] : 1;
                    aaBody.innerHTML = `
                        <div class="mv-metric-grid" style="margin-bottom:6px;">
                            <div class="mv-metric-box"><span>Hydrophobic</span><strong>${metrics.hydroPct.toFixed(1)}%</strong></div>
                            <div class="mv-metric-box"><span>Polar</span><strong>${metrics.polarPct.toFixed(1)}%</strong></div>
                            <div class="mv-metric-box"><span>Basic (+)</span><strong style="color:#60a5fa;">${metrics.posPct.toFixed(1)}%</strong></div>
                            <div class="mv-metric-box"><span>Acidic (−)</span><strong style="color:#f87171;">${metrics.negPct.toFixed(1)}%</strong></div>
                        </div>
                        <div style="display:grid;grid-template-columns:repeat(2,1fr);gap:2px 8px;font-family:var(--font-mono);font-size:9.5px;">
                            ${topAAs.map(([aa, cnt]) => `
                                <button type="button" class="mv-aa-click" data-mv-aa-focus="${esc(aa)}" title="Spotlight all ${esc(aa)} residues (${cnt}) in 3D">
                                    <span style="width:14px;font-weight:700;color:var(--mv-text);">${esc(aa)}</span>
                                    <div style="flex:1;height:6px;background:rgba(255,255,255,0.06);"><div style="height:100%;width:${(cnt / maxC * 100).toFixed(0)}%;background:#10b981;"></div></div>
                                    <span style="width:28px;text-align:right;color:var(--mv-muted);">${cnt}</span>
                                </button>`).join('')}
                        </div>
                        <div class="mv-note">Click any amino acid to highlight all occurrences in 3D.</div>`;
                    aaBody.querySelectorAll('[data-mv-aa-focus]').forEach((b) => {
                        b.addEventListener('click', () => this.focusAminoAcidIn3D(b.dataset.mvAaFocus));
                    });
                } else {
                    aaBody.innerHTML = '<div class="mv-note">No amino acid composition available.</div>';
                }
            }

            // Populate Contact Map chain selector
            const cmapChainSel = document.getElementById('mv-cmap-chain');
            if (cmapChainSel) {
                const chainNames = Array.from(new Set((data.residueDetails || []).filter((r) => r.isProtein).map((r) => r.chain)));
                this._cmapChainFilter = 'all';
                cmapChainSel.innerHTML = `<option value="all">All Ch (${chainNames.length})</option>`
                    + chainNames.map((c) => `<option value="${esc(c)}">Chain ${esc(c)}</option>`).join('');
            }
            this._plotPinnedResidue = null;
            this._plotHoverResidue = null;

            if ((this._activeTab === 'analysis' && this._activeAnalysisSubtab === 'plots') || this._plotsDockedSplit) {
                setTimeout(() => this._renderPlotsSafe(), 50);
            }
        },

        _renderPlotsSafe() {
            const views = this._views;
            if (!views || !views.molecularVisualizerState?.currentAnalysisData) return;
            try {
                const stats = views.molecularVisualizerState.currentAnalysisData;
                if (!views.molecularVisualizerState._analyticsCache) views.molecularVisualizerState._analyticsCache = {};
                if (!views.molecularVisualizerState._analyticsCache.ramaData && stats.residueDetails) {
                    views.molecularVisualizerState._analyticsCache.ramaData = views._computeRamachandranData(stats.residueDetails);
                }
                views._renderRamachandranPlot();
                this._renderContactMapForChain();
                views._renderHeatstrip();
                this._drawAllPlotOverlays();
            } catch (e) { console.warn('[MolVis] plot render failed', e); }
        },

        togglePlotsSplit(forceState) {
            const splitPane = document.getElementById('mv-plots-split');
            const splitBody = document.getElementById('mv-plots-split-body');
            const sidebarSlot = document.getElementById('mv-plots-sidebar-slot');
            const host = document.getElementById('mv-plots-host');
            if (!splitPane || !splitBody || !sidebarSlot || !host) return;
            const open = typeof forceState === 'boolean' ? forceState : splitPane.hidden;
            this._plotsDockedSplit = open;
            splitPane.hidden = !open;
            if (open) {
                // Close 2D diagram split if open so 3D stays wide
                if (this._views?.molecularVisualizerState?.diagramDockedSplit) {
                    try { this._views.toggleMolVisDiagramDock(false); } catch (e) {}
                }
                splitBody.appendChild(host);
                const insp = document.getElementById('mol-vis-sidebar');
                const handle = document.getElementById('mol-vis-resize-handle');
                const btn = document.getElementById('mv-toggle-inspector-btn');
                const wb = document.getElementById('mv-workbench');
                if (insp && wb && wb.clientWidth < 1280 && !insp.classList.contains('is-collapsed')) {
                    insp.classList.add('is-collapsed');
                    if (handle) handle.hidden = true;
                    if (btn) btn.classList.remove('active');
                    this._autoCollapsedForPlots = true;
                }
            } else {
                sidebarSlot.appendChild(host);
                if (this._autoCollapsedForPlots) {
                    const insp = document.getElementById('mol-vis-sidebar');
                    const handle = document.getElementById('mol-vis-resize-handle');
                    const btn = document.getElementById('mv-toggle-inspector-btn');
                    if (insp) insp.classList.remove('is-collapsed');
                    if (handle) handle.hidden = false;
                    if (btn) btn.classList.add('active');
                    this._autoCollapsedForPlots = false;
                }
            }
            setTimeout(() => {
                window.dispatchEvent(new Event('resize'));
                this._renderPlotsSafe();
            }, 60);
        },

        _renderContactMapForChain() {
            const canvas = document.getElementById('contactMapCanvas');
            const stats = this._views?.molecularVisualizerState?.currentAnalysisData;
            if (!canvas || !stats || !stats.residueDetails) return;
            const threshold = parseFloat(document.getElementById('contact-map-threshold')?.value || '10') || 10;
            const chainFilter = this._cmapChainFilter || 'all';
            const residues = stats.residueDetails.filter((r) =>
                r.isProtein && r.anchor && (chainFilter === 'all' || r.chain === chainFilter)
            );
            const parent = canvas.parentElement;
            const rect = parent ? parent.getBoundingClientRect() : { width: 0, height: 0 };
            if (rect.width < 10) return;
            const dpr = window.devicePixelRatio || 1;
            const size = rect.width;
            canvas.width = size * dpr;
            canvas.height = size * dpr;
            const ctx = canvas.getContext('2d');
            ctx.scale(dpr, dpr);
            ctx.clearRect(0, 0, size, size);

            if (residues.length < 2) {
                this._cmapSampled = [];
                ctx.fillStyle = 'rgba(255,255,255,0.35)';
                ctx.font = '11px monospace';
                ctx.textAlign = 'center';
                ctx.fillText('No protein Cα residues', size / 2, size / 2);
                return;
            }

            const step = Math.max(1, Math.floor(residues.length / 260));
            const sampled = [];
            for (let si = 0; si < residues.length; si += step) sampled.push(residues[si]);
            this._cmapSampled = sampled;
            const sn = sampled.length;
            const cellSize = size / sn;

            for (let ci = 0; ci < sn; ci++) {
                const a1 = sampled[ci].anchor;
                for (let cj = ci; cj < sn; cj++) {
                    const a2 = sampled[cj].anchor;
                    const d = Math.hypot(a1.x - a2.x, a1.y - a2.y, a1.z - a2.z);
                    if (d <= threshold) {
                        const t = d / threshold;
                        const r = Math.round(16 * (1 - t) + 99 * t);
                        const g = Math.round(185 * (1 - t) + 102 * t);
                        const b = Math.round(129 * (1 - t) + 241 * t);
                        ctx.fillStyle = `rgb(${r},${g},${b})`;
                        ctx.globalAlpha = 0.95 - t * 0.3;
                        ctx.fillRect(ci * cellSize, cj * cellSize, Math.ceil(cellSize), Math.ceil(cellSize));
                        if (ci !== cj) ctx.fillRect(cj * cellSize, ci * cellSize, Math.ceil(cellSize), Math.ceil(cellSize));
                    }
                }
            }
            ctx.globalAlpha = 1;

            // Chain boundary gridlines when viewing multiple chains
            if (chainFilter === 'all') {
                ctx.strokeStyle = 'rgba(255,255,255,0.22)';
                ctx.setLineDash([3, 3]);
                ctx.lineWidth = 0.8;
                ctx.fillStyle = 'rgba(245,248,250,0.7)';
                ctx.font = 'bold 9px monospace';
                let prevCh = sampled[0].chain;
                ctx.fillText(prevCh, 4, 11);
                for (let k = 1; k < sn; k++) {
                    if (sampled[k].chain !== prevCh) {
                        const pos = k * cellSize;
                        ctx.beginPath(); ctx.moveTo(pos, 0); ctx.lineTo(pos, size); ctx.stroke();
                        ctx.beginPath(); ctx.moveTo(0, pos); ctx.lineTo(size, pos); ctx.stroke();
                        prevCh = sampled[k].chain;
                        ctx.fillText(prevCh, pos + 3, pos + 11);
                    }
                }
                ctx.setLineDash([]);
            }

            // Diagonal
            ctx.strokeStyle = 'rgba(255,255,255,0.12)';
            ctx.lineWidth = 0.6;
            ctx.beginPath(); ctx.moveTo(0, 0); ctx.lineTo(size, size); ctx.stroke();
        },

        _previewIn3D(selections) {
            if (!this._plots3DSync) return;
            const v = this._views?.molecularVisualizerState?.viewer;
            if (!v || typeof v.highlightResidues !== 'function') return;
            if (this._plotHoverTimer) cancelAnimationFrame(this._plotHoverTimer);
            this._plotHoverTimer = requestAnimationFrame(() => {
                this._plotHoverTimer = null;
                if (!selections || !selections.length) {
                    try { if (v.clearHighlight) v.clearHighlight(); } catch (e) {}
                } else {
                    try { v.highlightResidues(selections); } catch (e) {}
                }
            });
        },

        _syncPlotsToResidue(chain, resnum, pinned) {
            const entry = (chain && resnum != null) ? { chain: String(chain), num: Number(resnum) } : null;
            if (pinned) this._plotPinnedResidue = entry;
            else this._plotHoverResidue = entry;
            if ((this._activeTab === 'analysis' && this._activeAnalysisSubtab === 'plots') || this._plotsDockedSplit) {
                this._drawAllPlotOverlays();
            }
        },

        _showPlotTip(tipId, frameEl, mx, my, text) {
            const tip = document.getElementById(tipId);
            if (!tip || !frameEl) return;
            if (!text) { tip.hidden = true; return; }
            tip.hidden = false;
            tip.textContent = text;
            const fw = frameEl.clientWidth || 300;
            const fh = frameEl.clientHeight || 300;
            const tw = tip.offsetWidth || 140;
            const left = Math.max(4, Math.min(fw - tw - 4, mx + 10));
            const top = my > fh * 0.72 ? Math.max(4, my - 26) : Math.min(fh - 24, my + 10);
            tip.style.left = left + 'px';
            tip.style.top = top + 'px';
        },

        _prepOverlayCanvas(id) {
            const ov = document.getElementById(id);
            if (!ov || !ov.parentElement) return null;
            const rect = ov.parentElement.getBoundingClientRect();
            if (rect.width < 10 || rect.height < 10) return null;
            const dpr = window.devicePixelRatio || 1;
            const w = Math.round(rect.width * dpr);
            const h = Math.round(rect.height * dpr);
            if (ov.width !== w || ov.height !== h) { ov.width = w; ov.height = h; }
            const ctx = ov.getContext('2d');
            ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
            ctx.clearRect(0, 0, rect.width, rect.height);
            return { ctx, w: rect.width, h: rect.height };
        },

        _drawAllPlotOverlays(opts) {
            opts = opts || {};
            const views = this._views;
            const cache = views?.molecularVisualizerState?._analyticsCache;
            const stats = views?.molecularVisualizerState?.currentAnalysisData;
            const activeRes = this._plotHoverResidue || this._plotPinnedResidue;

            // 1. Ramachandran Overlay (hover dot, pinned dot, brush box)
            const rOv = this._prepOverlayCanvas('ramachandranOverlay');
            if (rOv && cache && cache.ramaData) {
                const { ctx, w, h } = rOv;
                const pad = 28, pw = w - pad * 2, ph = h - pad * 2;
                const toX = (phi) => pad + ((phi + 180) / 360) * pw;
                const toY = (psi) => pad + ((180 - psi) / 360) * ph;

                if (opts.ramaBrush) {
                    const b = opts.ramaBrush;
                    const x = Math.min(b.x0, b.x1), y = Math.min(b.y0, b.y1);
                    const bw = Math.abs(b.x1 - b.x0), bh = Math.abs(b.y1 - b.y0);
                    ctx.fillStyle = 'rgba(52, 211, 153, 0.16)';
                    ctx.strokeStyle = '#34d399';
                    ctx.lineWidth = 1.4;
                    ctx.fillRect(x, y, bw, bh);
                    ctx.strokeRect(x, y, bw, bh);
                }
                const drawRamaMarker = (res, color, r) => {
                    if (!res) return;
                    const pt = cache.ramaData.find((p) => p.chain === res.chain && Number(p.num) === Number(res.num));
                    if (!pt) return;
                    const px = toX(pt.phi), py = toY(pt.psi);
                    ctx.strokeStyle = color;
                    ctx.lineWidth = 1;
                    ctx.setLineDash([2, 3]);
                    ctx.beginPath(); ctx.moveTo(px, pad); ctx.lineTo(px, h - pad); ctx.stroke();
                    ctx.beginPath(); ctx.moveTo(pad, py); ctx.lineTo(w - pad, py); ctx.stroke();
                    ctx.setLineDash([]);
                    ctx.beginPath(); ctx.arc(px, py, r, 0, Math.PI * 2);
                    ctx.fillStyle = color; ctx.fill();
                    ctx.strokeStyle = '#09090b'; ctx.lineWidth = 1.5; ctx.stroke();
                };
                if (this._plotPinnedResidue) drawRamaMarker(this._plotPinnedResidue, '#fbbf24', 5);
                if (this._plotHoverResidue) drawRamaMarker(this._plotHoverResidue, '#22d3ee', 4.5);
            }

            // 2. Contact Map Overlay (crosshairs, pair marker, brush patch)
            const cOv = this._prepOverlayCanvas('contactMapOverlay');
            if (cOv && this._cmapSampled && this._cmapSampled.length) {
                const { ctx, w, h } = cOv;
                const sn = this._cmapSampled.length;
                const cell = w / sn;
                if (opts.cmapBrush) {
                    const b = opts.cmapBrush;
                    const x = Math.min(b.x0, b.x1), y = Math.min(b.y0, b.y1);
                    const bw = Math.abs(b.x1 - b.x0), bh = Math.abs(b.y1 - b.y0);
                    ctx.fillStyle = 'rgba(34, 211, 238, 0.16)';
                    ctx.strokeStyle = '#22d3ee';
                    ctx.lineWidth = 1.4;
                    ctx.fillRect(x, y, bw, bh);
                    ctx.strokeRect(x, y, bw, bh);
                }
                if (opts.cmapPair) {
                    const { i, j } = opts.cmapPair;
                    const px = (i + 0.5) * cell, py = (j + 0.5) * cell;
                    ctx.strokeStyle = 'rgba(34, 211, 238, 0.7)';
                    ctx.lineWidth = 1;
                    ctx.beginPath(); ctx.moveTo(px, 0); ctx.lineTo(px, h); ctx.stroke();
                    ctx.beginPath(); ctx.moveTo(0, py); ctx.lineTo(w, py); ctx.stroke();
                    ctx.fillStyle = '#fbbf24';
                    ctx.beginPath(); ctx.arc(px, py, 4, 0, Math.PI * 2); ctx.fill();
                    ctx.beginPath(); ctx.arc(py, px, 3, 0, Math.PI * 2); ctx.fill();
                } else if (activeRes) {
                    const idx = this._cmapSampled.findIndex((r) => r.chain === activeRes.chain && Number(r.num) === Number(activeRes.num));
                    if (idx >= 0) {
                        const p = (idx + 0.5) * cell;
                        ctx.strokeStyle = 'rgba(251, 191, 36, 0.7)';
                        ctx.lineWidth = 1;
                        ctx.beginPath(); ctx.moveTo(p, 0); ctx.lineTo(p, h); ctx.stroke();
                        ctx.beginPath(); ctx.moveTo(0, p); ctx.lineTo(w, p); ctx.stroke();
                    }
                }
            }

            // 3. Heatstrip Overlay (vertical cursor, brushed range)
            const hOv = this._prepOverlayCanvas('heatstripOverlay');
            if (hOv && stats && stats.residueDetails && stats.residueDetails.length) {
                const { ctx, w, h } = hOv;
                const n = stats.residueDetails.length;
                if (opts.heatBrush) {
                    const x0 = Math.min(opts.heatBrush.x0, opts.heatBrush.x1);
                    const bw = Math.abs(opts.heatBrush.x1 - opts.heatBrush.x0);
                    ctx.fillStyle = 'rgba(251, 191, 36, 0.25)';
                    ctx.strokeStyle = '#fbbf24';
                    ctx.lineWidth = 1.5;
                    ctx.fillRect(x0, 0, bw, h);
                    ctx.strokeRect(x0, 0.5, bw, h - 1);
                }
                const drawHeatLine = (res, color) => {
                    if (!res) return;
                    const idx = stats.residueDetails.findIndex((r) => r.chain === res.chain && Number(r.num) === Number(res.num));
                    if (idx < 0) return;
                    const x = ((idx + 0.5) / n) * w;
                    ctx.strokeStyle = color;
                    ctx.lineWidth = 2;
                    ctx.beginPath(); ctx.moveTo(x, 0); ctx.lineTo(x, h); ctx.stroke();
                };
                if (this._plotPinnedResidue) drawHeatLine(this._plotPinnedResidue, '#fbbf24');
                if (this._plotHoverResidue) drawHeatLine(this._plotHoverResidue, '#22d3ee');
            }
        },

        _bindInteractivePlots() {
            const views = this._views;

            // --- 1. Ramachandran: Hover 3D preview, Click focus, Drag box brush -> 3D isolate ---
            const ramaFrame = document.getElementById('mv-rama-frame');
            if (ramaFrame) {
                let drag = null;
                const nearestPoint = (mx, my, rect) => {
                    const cache = views.molecularVisualizerState._analyticsCache;
                    if (!cache || !cache.ramaData || !cache.ramaData.length) return null;
                    const pad = 28, pw = rect.width - pad * 2, ph = rect.height - pad * 2;
                    let best = null, bestD = 16;
                    for (const pt of cache.ramaData) {
                        const px = pad + ((pt.phi + 180) / 360) * pw;
                        const py = pad + ((180 - pt.psi) / 360) * ph;
                        const d = Math.hypot(px - mx, py - my);
                        if (d < bestD) { bestD = d; best = pt; }
                    }
                    return best;
                };
                ramaFrame.addEventListener('pointerdown', (e) => {
                    const rect = ramaFrame.getBoundingClientRect();
                    drag = { x0: e.clientX - rect.left, y0: e.clientY - rect.top, x1: e.clientX - rect.left, y1: e.clientY - rect.top, moved: false };
                    try { ramaFrame.setPointerCapture(e.pointerId); } catch (err) {}
                });
                ramaFrame.addEventListener('pointermove', (e) => {
                    const rect = ramaFrame.getBoundingClientRect();
                    const mx = e.clientX - rect.left, my = e.clientY - rect.top;
                    if (drag) {
                        drag.x1 = Math.max(0, Math.min(rect.width, mx));
                        drag.y1 = Math.max(0, Math.min(rect.height, my));
                        if (Math.hypot(drag.x1 - drag.x0, drag.y1 - drag.y0) > 6) drag.moved = true;
                        this._drawAllPlotOverlays({ ramaBrush: drag });
                        return;
                    }
                    const pt = nearestPoint(mx, my, rect);
                    if (pt) {
                        const cls = views._isRamaFavored(pt.phi, pt.psi) ? 'Favored' : (views._isRamaAllowed(pt.phi, pt.psi) ? 'Allowed' : 'Outlier');
                        this._plotHoverResidue = { chain: pt.chain, num: pt.num };
                        this._drawAllPlotOverlays();
                        this._showPlotTip('mv-rama-tip', ramaFrame, mx, my, `${pt.chain}:${pt.name}${pt.num} · φ=${pt.phi.toFixed(0)}° ψ=${pt.psi.toFixed(0)}° · ${cls}`);
                        this._previewIn3D([{ chain: pt.chain, start: pt.num, end: pt.num, color: '#22d3ee' }]);
                    } else {
                        this._plotHoverResidue = null;
                        this._drawAllPlotOverlays();
                        this._showPlotTip('mv-rama-tip', ramaFrame, 0, 0, '');
                        this._previewIn3D([]);
                    }
                });
                ramaFrame.addEventListener('pointerup', (e) => {
                    const rect = ramaFrame.getBoundingClientRect();
                    const v = views.molecularVisualizerState.viewer;
                    const cache = views.molecularVisualizerState._analyticsCache;
                    if (drag && drag.moved && cache && cache.ramaData && v) {
                        const pad = 28, pw = rect.width - pad * 2, ph = rect.height - pad * 2;
                        const xMin = Math.min(drag.x0, drag.x1), xMax = Math.max(drag.x0, drag.x1);
                        const yMin = Math.min(drag.y0, drag.y1), yMax = Math.max(drag.y0, drag.y1);
                        const hits = cache.ramaData.filter((pt) => {
                            const px = pad + ((pt.phi + 180) / 360) * pw;
                            const py = pad + ((180 - pt.psi) / 360) * ph;
                            return px >= xMin && px <= xMax && py >= yMin && py <= yMax;
                        });
                        drag = null;
                        this._drawAllPlotOverlays();
                        if (hits.length) {
                            v.focusResiduesList(hits.map((h) => ({ chain: h.chain, start: h.num, end: h.num, color: '#34d399' })), {
                                isolate: true, zoom: true, ballAndStick: hits.length <= 40
                            });
                            const st = document.getElementById('mv-rama-status');
                            if (st) st.textContent = `Brushed ${hits.length} residue${hits.length === 1 ? '' : 's'} — isolated in 3D.`;
                            toast('success', `Ramachandran brush: ${hits.length} residues isolated in 3D`);
                        }
                        return;
                    }
                    const mx = e.clientX - rect.left, my = e.clientY - rect.top;
                    drag = null;
                    const pt = nearestPoint(mx, my, rect);
                    if (pt && v) {
                        this._plotPinnedResidue = { chain: pt.chain, num: pt.num };
                        this._drawAllPlotOverlays();
                        v.focusBallAndStick(pt.chain, pt.num, '#a78bfa', { zoom: true });
                        this._highlightSequenceCell(pt.chain, pt.num, true);
                        toast('info', `${pt.chain}:${pt.name}${pt.num} · φ=${pt.phi.toFixed(0)}°, ψ=${pt.psi.toFixed(0)}°`);
                    }
                });
                ramaFrame.addEventListener('pointerleave', () => {
                    if (drag) return;
                    this._plotHoverResidue = null;
                    this._drawAllPlotOverlays();
                    this._showPlotTip('mv-rama-tip', ramaFrame, 0, 0, '');
                    this._previewIn3D([]);
                });
            }

            // --- 2. Contact Map: Hover pair preview, Click focus, Shift+Click 3D Cα distance, Drag patch -> 3D ---
            const cmapFrame = document.getElementById('mv-cmap-frame');
            if (cmapFrame) {
                let drag = null;
                const pairAt = (mx, my, rect) => {
                    const s = this._cmapSampled || [];
                    if (s.length < 2) return null;
                    const i = Math.min(s.length - 1, Math.max(0, Math.floor((mx / rect.width) * s.length)));
                    const j = Math.min(s.length - 1, Math.max(0, Math.floor((my / rect.height) * s.length)));
                    const r1 = s[i], r2 = s[j];
                    const dist = Math.hypot(r1.anchor.x - r2.anchor.x, r1.anchor.y - r2.anchor.y, r1.anchor.z - r2.anchor.z);
                    return { i, j, r1, r2, dist };
                };
                cmapFrame.addEventListener('pointerdown', (e) => {
                    const rect = cmapFrame.getBoundingClientRect();
                    drag = { x0: e.clientX - rect.left, y0: e.clientY - rect.top, x1: e.clientX - rect.left, y1: e.clientY - rect.top, moved: false };
                    try { cmapFrame.setPointerCapture(e.pointerId); } catch (err) {}
                });
                cmapFrame.addEventListener('pointermove', (e) => {
                    const rect = cmapFrame.getBoundingClientRect();
                    const mx = e.clientX - rect.left, my = e.clientY - rect.top;
                    if (drag) {
                        drag.x1 = Math.max(0, Math.min(rect.width, mx));
                        drag.y1 = Math.max(0, Math.min(rect.height, my));
                        if (Math.hypot(drag.x1 - drag.x0, drag.y1 - drag.y0) > 6) drag.moved = true;
                        this._drawAllPlotOverlays({ cmapBrush: drag });
                        return;
                    }
                    const p = pairAt(mx, my, rect);
                    if (!p) return;
                    this._drawAllPlotOverlays({ cmapPair: { i: p.i, j: p.j } });
                    this._showPlotTip('mv-cmap-tip', cmapFrame, mx, my, `${p.r1.chain}:${p.r1.name}${p.r1.num} ↔ ${p.r2.chain}:${p.r2.name}${p.r2.num} · ${p.dist.toFixed(1)} Å`);
                    this._previewIn3D([
                        { chain: p.r1.chain, start: p.r1.num, end: p.r1.num, color: '#34d399' },
                        { chain: p.r2.chain, start: p.r2.num, end: p.r2.num, color: '#22d3ee' }
                    ]);
                });
                cmapFrame.addEventListener('pointerup', (e) => {
                    const rect = cmapFrame.getBoundingClientRect();
                    const v = views.molecularVisualizerState.viewer;
                    const s = this._cmapSampled || [];
                    if (drag && drag.moved && s.length >= 2 && v) {
                        const i0 = Math.min(s.length - 1, Math.max(0, Math.floor((Math.min(drag.x0, drag.x1) / rect.width) * s.length)));
                        const i1 = Math.min(s.length - 1, Math.max(0, Math.floor((Math.max(drag.x0, drag.x1) / rect.width) * s.length)));
                        const j0 = Math.min(s.length - 1, Math.max(0, Math.floor((Math.min(drag.y0, drag.y1) / rect.height) * s.length)));
                        const j1 = Math.min(s.length - 1, Math.max(0, Math.floor((Math.max(drag.y0, drag.y1) / rect.height) * s.length)));
                        drag = null;
                        this._drawAllPlotOverlays();
                        const sels = [];
                        for (let k = i0; k <= i1; k++) sels.push({ chain: s[k].chain, start: s[k].num, end: s[k].num, color: '#34d399' });
                        for (let k = j0; k <= j1; k++) sels.push({ chain: s[k].chain, start: s[k].num, end: s[k].num, color: '#22d3ee' });
                        if (sels.length) {
                            v.focusResiduesList(sels, { isolate: true, zoom: true, ballAndStick: sels.length <= 50 });
                            const st = document.getElementById('mv-cmap-status');
                            if (st) st.textContent = `Contact patch: ${s[i0].chain}:${s[i0].num}–${s[i1].num} (green) ↔ ${s[j0].chain}:${s[j0].num}–${s[j1].num} (cyan).`;
                            toast('success', `Isolated contact patch in 3D (${i1 - i0 + 1} ↔ ${j1 - j0 + 1} residues)`);
                        }
                        return;
                    }
                    const mx = e.clientX - rect.left, my = e.clientY - rect.top;
                    drag = null;
                    const p = pairAt(mx, my, rect);
                    if (p && v) {
                        this._plotPinnedResidue = { chain: p.r1.chain, num: p.r1.num };
                        this._drawAllPlotOverlays({ cmapPair: { i: p.i, j: p.j } });
                        v.focusResiduesList([
                            { chain: p.r1.chain, start: p.r1.num, end: p.r1.num, color: '#34d399' },
                            { chain: p.r2.chain, start: p.r2.num, end: p.r2.num, color: '#22d3ee' }
                        ], { zoom: true, ballAndStick: true });
                        if (e.shiftKey && typeof v.addDistanceBetweenResidues === 'function') {
                            v.addDistanceBetweenResidues(p.r1.chain, p.r1.num, 'CA', p.r2.chain, p.r2.num, 'CA');
                        } else {
                            toast('info', `${p.r1.chain}:${p.r1.name}${p.r1.num} ↔ ${p.r2.chain}:${p.r2.name}${p.r2.num} · Cα ${p.dist.toFixed(1)} Å (Shift+Click to measure in 3D)`);
                        }
                    }
                });
                cmapFrame.addEventListener('pointerleave', () => {
                    if (drag) return;
                    this._drawAllPlotOverlays();
                    this._showPlotTip('mv-cmap-tip', cmapFrame, 0, 0, '');
                    this._previewIn3D([]);
                });
            }

            // --- 3. Heatstrip: Hover preview, Click focus, Drag range -> 3D isolate ---
            const heatFrame = document.getElementById('mv-heat-frame');
            if (heatFrame) {
                let drag = null;
                const resAtX = (mx, rect) => {
                    const list = views.molecularVisualizerState.currentAnalysisData?.residueDetails || [];
                    if (!list.length) return null;
                    const idx = Math.min(list.length - 1, Math.max(0, Math.floor((mx / rect.width) * list.length)));
                    return { idx, r: list[idx] };
                };
                heatFrame.addEventListener('pointerdown', (e) => {
                    const rect = heatFrame.getBoundingClientRect();
                    drag = { x0: e.clientX - rect.left, x1: e.clientX - rect.left, moved: false };
                    try { heatFrame.setPointerCapture(e.pointerId); } catch (err) {}
                });
                heatFrame.addEventListener('pointermove', (e) => {
                    const rect = heatFrame.getBoundingClientRect();
                    const mx = Math.max(0, Math.min(rect.width, e.clientX - rect.left));
                    if (drag) {
                        drag.x1 = mx;
                        if (Math.abs(drag.x1 - drag.x0) > 5) drag.moved = true;
                        this._drawAllPlotOverlays({ heatBrush: drag });
                        return;
                    }
                    const hit = resAtX(mx, rect);
                    if (!hit) return;
                    const r = hit.r;
                    this._plotHoverResidue = { chain: r.chain, num: r.num };
                    this._drawAllPlotOverlays();
                    const prop = document.getElementById('heatstrip-property')?.value || 'hydropathy';
                    const valStr = prop === 'hydropathy' ? `KD ${(r.hydropathy || 0).toFixed(1)}`
                        : (prop === 'bfactor' ? `B ${(r.b || 0).toFixed(1)}` : (prop === 'ss' ? (r.ss || 'coil') : r.code));
                    this._showPlotTip('mv-heat-tip', heatFrame, mx, 6, `${r.chain}:${r.name}${r.num} · ${valStr}`);
                    this._previewIn3D([{ chain: r.chain, start: r.num, end: r.num, color: '#fbbf24' }]);
                });
                heatFrame.addEventListener('pointerup', (e) => {
                    const rect = heatFrame.getBoundingClientRect();
                    const v = views.molecularVisualizerState.viewer;
                    const list = views.molecularVisualizerState.currentAnalysisData?.residueDetails || [];
                    if (drag && drag.moved && list.length && v) {
                        const i0 = Math.min(list.length - 1, Math.max(0, Math.floor((Math.min(drag.x0, drag.x1) / rect.width) * list.length)));
                        const i1 = Math.min(list.length - 1, Math.max(0, Math.floor((Math.max(drag.x0, drag.x1) / rect.width) * list.length)));
                        drag = null;
                        this._drawAllPlotOverlays();
                        const sels = [];
                        for (let k = i0; k <= i1; k++) {
                            sels.push({ chain: list[k].chain, start: list[k].num, end: list[k].num, color: '#fbbf24' });
                        }
                        if (sels.length) {
                            v.focusResiduesList(sels, { isolate: true, zoom: true, ballAndStick: sels.length <= 45 });
                            toast('success', `Heatstrip range: ${list[i0].chain}:${list[i0].num}–${list[i1].chain}:${list[i1].num} (${sels.length} residues) isolated in 3D`);
                        }
                        return;
                    }
                    const mx = Math.max(0, Math.min(rect.width, e.clientX - rect.left));
                    drag = null;
                    const hit = resAtX(mx, rect);
                    if (hit && v) {
                        const r = hit.r;
                        this._plotPinnedResidue = { chain: r.chain, num: r.num };
                        this._drawAllPlotOverlays();
                        v.focusBallAndStick(r.chain, r.num, '#fbbf24', { zoom: true });
                        this._highlightSequenceCell(r.chain, r.num, true);
                        toast('info', `Jumped to ${r.chain}:${r.name}${r.num}`);
                    }
                });
                heatFrame.addEventListener('pointerleave', () => {
                    if (drag) return;
                    this._plotHoverResidue = null;
                    this._drawAllPlotOverlays();
                    this._showPlotTip('mv-heat-tip', heatFrame, 0, 0, '');
                    this._previewIn3D([]);
                });
            }
        },

        paintHeatstripPropertyOn3D() {
            const views = this._views;
            const state = views?.molecularVisualizerState;
            const v = state?.viewer;
            if (!v || !state?.currentStructureText) { toast('info', 'Load a structure first'); return; }
            const prop = document.getElementById('heatstrip-property')?.value || 'hydropathy';
            const hasConf = typeof v.hasConfidence === 'function' ? v.hasConfidence() : false;
            const schemeMap = {
                hydropathy: 'hydrophobicity',
                bfactor: hasConf ? 'plddt' : 'bfactor',
                charge: 'charge',
                ss: 'secondary'
            };
            const scheme = schemeMap[prop] || 'hydrophobicity';
            state.colorScheme = scheme;
            state.userPickedColor = true;
            state.activeStylePreset = '';
            const sel = document.getElementById('mol-vis-color-scheme');
            if (sel) sel.value = scheme;
            views.applyMolVisDisplayLayers({ skipStyleReload: true });
            this._legendDismissed = false;
            this.renderColorLegend();
            toast('success', `Painted 3D structure by ${prop === 'ss' ? 'Secondary Structure' : prop}`);
        },

        focusSecondaryStructureIn3D(ssType) {
            const state = this._views?.molecularVisualizerState;
            const v = state?.viewer;
            const list = state?.currentAnalysisData?.residueDetails || [];
            if (!v || !list.length) { toast('info', 'Load a protein structure first'); return; }
            const colors = { helix: '#ff0080', sheet: '#ffc800', coil: '#94a3b8' };
            const col = colors[ssType] || '#34d399';
            const hits = list.filter((r) => r.isProtein && (r.ss || 'coil') === ssType);
            if (!hits.length) { toast('info', `No ${ssType} residues found`); return; }
            v.focusResiduesList(hits.map((r) => ({ chain: r.chain, start: r.num, end: r.num, color: col })), {
                isolate: true, zoom: true, ballAndStick: false
            });
            toast('success', `Spotlighted ${hits.length} ${ssType} residues in 3D`);
        },

        focusAminoAcidIn3D(aaCode) {
            const state = this._views?.molecularVisualizerState;
            const v = state?.viewer;
            const list = state?.currentAnalysisData?.residueDetails || [];
            if (!v || !list.length) { toast('info', 'Load a protein structure first'); return; }
            const hits = list.filter((r) => r.isProtein && r.code === aaCode);
            if (!hits.length) { toast('info', `No ${aaCode} residues found`); return; }
            v.focusResiduesList(hits.map((r) => ({ chain: r.chain, start: r.num, end: r.num, color: '#34d399' })), {
                isolate: true, zoom: true, ballAndStick: hits.length <= 60
            });
            toast('success', `Spotlighted ${hits.length} ${aaCode} residues in 3D`);
        },

        focusRamachandranOutliers() {
            const views = this._views;
            const cache = views.molecularVisualizerState._analyticsCache;
            const v = views.molecularVisualizerState.viewer;
            if (!v || !cache || !cache.ramaData) { toast('info', 'Load a protein structure first'); return; }
            const outliers = cache.ramaData.filter((pt) => !views._isRamaFavored(pt.phi, pt.psi) && !views._isRamaAllowed(pt.phi, pt.psi));
            if (!outliers.length) { toast('success', 'No Ramachandran outliers found!'); return; }
            v.focusResiduesList(outliers.map((o) => ({ chain: o.chain, start: o.num, end: o.num, color: '#ef4444' })), {
                isolate: true, zoom: true, ballAndStick: true
            });
            toast('warning', `Focused ${outliers.length} Ramachandran outlier${outliers.length === 1 ? '' : 's'}`);
        },

        /* ---- Deep BioPython Analysis + Mol*-Native 3D Overlays ---- */

        async runDeepAnalysisMolstar() {
            const state = this._views.molecularVisualizerState;
            if (!state.currentStructureText) { toast('warning', 'Load a structure first'); return; }
            const btn = document.getElementById('mv-run-deep-btn');
            const status = document.getElementById('mv-deep-status');
            const ovs = document.getElementById('mv-deep-overlays');
            const resEl = document.getElementById('mv-deep-results');

            if (btn) { btn.disabled = true; btn.textContent = 'Running BioPython Analysis…'; }
            if (status) { status.style.display = 'block'; status.style.color = ''; status.textContent = 'Computing SASA pockets, electrostatics, domains, GNM modes, interfaces…'; }

            try {
                const resp = await fetch('/api/analysis/deep', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': csrfToken() },
                    body: JSON.stringify({ pdb_text: state.currentStructureText })
                });
                const data = await resp.json().catch(() => ({}));
                if (!resp.ok || !data.success) throw new Error(data.error || ('HTTP ' + resp.status));

                state.deepAnalysisResult = data;
                if (ovs) ovs.style.display = 'block';
                if (status) status.style.display = 'none';
                if (resEl) { resEl.style.display = 'flex'; this._renderDeepAnalysisCards(resEl, data); }
                toast('success', 'Deep structural analysis complete — pick a 3D overlay or click any feature');
            } catch (err) {
                console.error('[MolVis] Deep analysis failed', err);
                if (status) { status.style.display = 'block'; status.style.color = '#f87171'; status.textContent = err.message; }
                toast('error', 'Deep analysis failed: ' + err.message);
            } finally {
                if (btn) { btn.disabled = false; btn.textContent = state.deepAnalysisResult ? 'Re-run Deep Analysis' : 'Run Deep Analysis'; }
            }
        },

        _renderDeepAnalysisCards(container, data) {
            const v = this._views.molecularVisualizerState.viewer;
            const sections = [];

            const addSection = (title, items, emptyText) => {
                const listHtml = (items && items.length)
                    ? items.map((it, idx) => `
                        <div class="mv-insight-item" style="border-left-color:${esc(it.color)};" data-mv-ins-sel="${esc(it.selection || '')}" data-mv-ins-col="${esc(it.color)}">
                            <div style="font-family:var(--font-mono);font-size:10.5px;font-weight:700;color:var(--mv-text);">${esc(it.title)}</div>
                            <div style="font-size:9.5px;color:var(--mv-muted);margin-top:2px;">${esc(it.meta)}</div>
                        </div>`).join('')
                    : `<div class="mv-note">${esc(emptyText)}</div>`;
                sections.push(`<div class="mv-card"><div class="mv-card-head"><span class="mv-card-title">${esc(title)}</span></div><div class="mv-card-body">${listHtml}</div></div>`);
            };

            addSection(`SASA Pockets (${(data.pockets || []).length})`, (data.pockets || []).map((p) => ({
                title: p.title,
                meta: `${p.residue_count} res · ~${Math.round(p.volume_approx || 0)} Å³ · Druggability: ${p.druggability}`,
                selection: p.selection,
                color: p.druggability === 'High' ? '#22c55e' : (p.druggability === 'Medium' ? '#f59e0b' : '#94a3b8')
            })), 'No significant cavities detected.');

            const domColors = ['#c084fc', '#f472b6', '#fb923c', '#a3e635', '#38bdf8'];
            addSection(`Domains (${(data.domains || []).length})`, (data.domains || []).map((d, i) => ({
                title: d.title,
                meta: `${d.residue_count} res · Rg=${d.radius_of_gyration} Å · ${d.fold_annotation || d.compactness || ''}`,
                selection: d.selection,
                color: domColors[i % domColors.length]
            })), 'Single compact domain.');

            const flexItems = []
                .concat((data.flexibility?.hinges || []).map((h) => ({ title: h.title, meta: 'GNM Hinge Point', selection: h.selection, color: '#ef4444' })))
                .concat((data.flexibility?.mobile_regions || []).map((r) => ({ title: r.title, meta: `${r.residue_count} res · Mobile loop`, selection: r.selection, color: '#f97316' })));
            addSection('GNM Flexibility & Hinges', flexItems, 'No prominent hinges or mobile regions.');

            addSection(`Chain Interfaces (${(data.quaternary?.interfaces || []).length})`, (data.quaternary?.interfaces || []).map((f) => ({
                title: `Interface ${f.chains}`,
                meta: `${f.total_interface_residues} res · ~${Math.round(f.buried_sasa_approx || 0)} Å² · ${f.interface_type || ''}`,
                selection: f.selection,
                color: '#22d3ee'
            })), data.quaternary ? `${data.quaternary.oligomeric_state} (no interfaces)` : 'Monomer.');

            container.innerHTML = sections.join('');
            container.querySelectorAll('[data-mv-ins-sel]').forEach((el) => {
                el.addEventListener('click', () => {
                    const ranges = parseBackendSelection(el.dataset.mvInsSel);
                    if (!ranges.length || !v) return;
                    const col = el.dataset.mvInsCol || '#34d399';
                    v.focusResiduesList(ranges.map((r) => Object.assign(r, { color: col })), {
                        isolate: true, zoom: true, ballAndStick: true
                    });
                });
            });
        },

        applyDeepOverlayMolstar(mode) {
            const state = this._views.molecularVisualizerState;
            const v = state.viewer;
            const data = state.deepAnalysisResult;
            this._activeOverlayMode = mode;
            document.querySelectorAll('[data-mv-overlay]').forEach((b) => {
                b.classList.toggle('active', b.dataset.mvOverlay === mode && mode !== 'off');
            });
            if (!v) return;
            if (mode === 'off' || !data) {
                v.restoreColoring();
                this._legendDismissed = false;
                this.renderColorLegend();
                return;
            }

            const sels = [];
            let legendTitle = '';
            let legendItems = [];

            if (mode === 'pockets') {
                const cols = ['#22c55e', '#3b82f6', '#f59e0b', '#ef4444', '#a78bfa'];
                (data.pockets || []).forEach((p, i) => {
                    const col = cols[i % cols.length];
                    parseBackendSelection(p.selection).forEach((r) => sels.push(Object.assign(r, { color: col })));
                    legendItems.push({ label: `${p.title} (${p.druggability})`, color: col });
                });
                legendTitle = 'SASA Binding Pockets';
            } else if (mode === 'domains') {
                const cols = ['#c084fc', '#f472b6', '#fb923c', '#a3e635', '#38bdf8', '#fbbf24'];
                (data.domains || []).forEach((d, i) => {
                    const col = cols[i % cols.length];
                    parseBackendSelection(d.selection).forEach((r) => sels.push(Object.assign(r, { color: col })));
                    legendItems.push({ label: `${d.title} (${d.residue_count}r)`, color: col });
                });
                legendTitle = 'Structural Domains';
            } else if (mode === 'electrostatic') {
                (data.residue_map || []).forEach((r) => {
                    const q = Number(r.charge || 0);
                    const col = q < -0.5 ? '#ef4444' : (q < -0.1 ? '#fca5a5' : (q > 0.5 ? '#3b82f6' : (q > 0.1 ? '#93c5fd' : '#cbd5e1')));
                    sels.push({ chain: r.chain, start: r.resnum, end: r.resnum, color: col });
                });
                legendTitle = 'Coulomb Electrostatics';
                legendItems = [
                    { label: 'Negative (−)', color: '#ef4444' },
                    { label: 'Neutral', color: '#cbd5e1' },
                    { label: 'Positive (+)', color: '#3b82f6' }
                ];
            } else if (mode === 'flexibility') {
                (data.residue_map || []).forEach((r) => {
                    const f = Number(r.fluctuation || 0);
                    const col = f >= 0.8 ? '#ef4444' : (f >= 0.6 ? '#fca5a5' : (f >= 0.4 ? '#fbbf24' : (f >= 0.2 ? '#93c5fd' : '#3b82f6')));
                    sels.push({ chain: r.chain, start: r.resnum, end: r.resnum, color: col });
                });
                legendTitle = 'GNM Flexibility';
                legendItems = [
                    { label: 'Rigid Core', color: '#3b82f6' },
                    { label: 'Moderate', color: '#fbbf24' },
                    { label: 'Mobile / Hinge', color: '#ef4444' }
                ];
            } else if (mode === 'interfaces') {
                const cols = ['#22d3ee', '#f472b6', '#a3e635', '#fbbf24'];
                (data.quaternary?.interfaces || []).forEach((f, i) => {
                    const col = cols[i % cols.length];
                    parseBackendSelection(f.selection).forEach((r) => sels.push(Object.assign(r, { color: col })));
                    legendItems.push({ label: `Interface ${f.chains} (${f.total_interface_residues}r)`, color: col });
                });
                legendTitle = 'Chain Interfaces';
            }

            if (!sels.length) {
                toast('info', `No ${mode} residues detected for this structure`);
                return;
            }
            v.selectResidues(sels, '#334155', { persist: false });
            this._legendDismissed = false;
            this.renderColorLegend(legendTitle, legendItems);
        },

        /* ==================================================================
           Export, Session Save/Load & Keyboard Shortcuts Modal
           ================================================================== */

        exportAnalysisReport() {
            const state = this._views?.molecularVisualizerState;
            if (!state?.currentStructureText) { toast('warning', 'Load a structure first'); return; }
            const data = state.currentAnalysisData;
            const payload = {
                exportedAt: new Date().toISOString(),
                structureName: state.currentStructureName || 'structure',
                header: data?.header || null,
                counts: data ? { atoms: data.atomCount, residues: data.residueCount, chains: data.chainCount } : null,
                secondaryStructure: data?.secondaryStructure || null,
                proteinProperties: computeProteinMetrics(data),
                confidenceStats: state.viewer?.getConfidenceStats ? state.viewer.getConfidenceStats() : null,
                measurements: state.viewer?.getMeasurements ? state.viewer.getMeasurements() : [],
                ligandDiagram: state.currentLigandDiagram || null,
                deepAnalysis: state.deepAnalysisResult || null
            };
            const base = (state.currentStructureName || 'structure').replace(/[^\w.-]+/g, '_');
            downloadText(JSON.stringify(payload, null, 2), `${base}-analysis-report.json`, 'application/json');
            toast('success', 'Exported analysis report JSON');
        },

        saveSessionFile() {
            const state = this._views?.molecularVisualizerState;
            const v = state?.viewer;
            const session = {
                format: 'phonos-molvis-session-v1',
                savedAt: new Date().toISOString(),
                structureName: state?.currentStructureName || null,
                colorScheme: state?.colorScheme || 'chainid',
                activeStylePreset: state?.activeStylePreset || '',
                displayLayers: state?.displayLayers || null,
                ligandDisplay: state?.ligandDisplay || null,
                renderQuality: v?.getRenderQuality ? v.getRenderQuality() : 'standard',
                cameraMode: v?.getCameraMode ? v.getCameraMode() : 'perspective',
                camera: v?.getCameraSnapshot ? v.getCameraSnapshot() : null,
                bookmarks: this._bookmarks,
                customSelections: this._customSelections
            };
            downloadText(JSON.stringify(session, null, 2), 'phonos-visualizer-session.json', 'application/json');
            toast('success', 'Saved workspace session JSON');
        },

        async loadSessionFile(file) {
            try {
                const session = JSON.parse(await file.text());
                if (!session || session.format !== 'phonos-molvis-session-v1') {
                    throw new Error('Unrecognized Phonos visualizer session file');
                }
                const views = this._views;
                const state = views.molecularVisualizerState;
                const v = state.viewer;
                if (session.displayLayers) state.displayLayers = session.displayLayers;
                if (session.ligandDisplay) state.ligandDisplay = session.ligandDisplay;
                if (session.colorScheme) state.colorScheme = session.colorScheme;
                if (Array.isArray(session.bookmarks)) {
                    this._bookmarks = session.bookmarks;
                    this._persistBookmarks();
                    this.renderBookmarksList();
                }
                if (Array.isArray(session.customSelections)) {
                    this._customSelections = session.customSelections;
                    this._renderSavedSelections();
                }
                views.refreshMolVisAppearancePanel();
                views.applyMolVisDisplayLayers();
                if (v) {
                    if (session.renderQuality && v.setRenderQuality) v.setRenderQuality(session.renderQuality);
                    if (session.cameraMode) this.setProjection(session.cameraMode);
                    if (session.camera && v.setCameraSnapshot) setTimeout(() => v.setCameraSnapshot(session.camera, 300), 250);
                }
                this.renderColorLegend();
                toast('success', 'Restored visualizer session');
            } catch (err) {
                toast('error', 'Failed to load session: ' + err.message);
            }
        },

        openShortcutsModal() {
            document.getElementById('mv-shortcuts-backdrop')?.remove();
            const previous = document.activeElement;
            const backdrop = document.createElement('dialog');
            backdrop.id = 'mv-shortcuts-backdrop';
            backdrop.setAttribute('aria-label', 'Viewer controls and shortcuts');
            backdrop.className = 'mv-modal-backdrop';
            const rows = [
                ['[ / ]', 'Previous / next view'], ['+ / −', 'Zoom in / out'],
                ['I', 'Isometric view'], ['R', 'Reset camera & focus'], ['S', 'Toggle auto-spin'],
                ['M', 'Measure 3D distance'], ['A', 'Measure 3D angle'],
                ['T', 'Measure 3D dihedral'], ['L', 'Pin 3D residue label'],
                ['O', 'Ortho / Perspective'], ['V', 'Toggle sequence bar'],
                ['P', 'Save 2× PNG'], ['Shift+P', 'Transparent PNG'],
                ['C', 'Copy PNG to clipboard'], ['B', 'Cycle background'],
                ['Q', 'Cycle render quality'], ['F', 'Fullscreen workbench'],
                ['Esc', 'Cancel tool / clear'], ['?', 'Show shortcuts']
            ];
            backdrop.innerHTML = `
                <div class="mv-shortcuts-dialog">
                    <div style="display:flex;align-items:center;justify-content:space-between;padding-bottom:8px;border-bottom:1px solid var(--mv-line);">
                        <strong style="font-family:var(--font-mono);font-size:12px;text-transform:uppercase;letter-spacing:0.08em;color:#34d399;">Keyboard Shortcuts &amp; Mouse</strong>
                        <button type="button" class="mv-btn mv-btn-sm" id="mv-shortcuts-close" aria-label="Close shortcuts">×</button>
                    </div>
                    <div class="mv-shortcuts-grid">
                        ${rows.map(([k, d]) => `<div class="mv-shortcut-row"><span>${esc(d)}</span><kbd>${esc(k)}</kbd></div>`).join('')}
                    </div>
                    <div style="margin-top:12px;padding-top:8px;border-top:1px solid var(--mv-line);font-family:var(--font-mono);font-size:10px;color:var(--mv-muted);">
                        Drag: Rotate · Scroll: Zoom · Right-drag / Shift+drag: Pan · Shift+Click sequence: Select range
                    </div>
                </div>`;
            document.body.appendChild(backdrop);
            backdrop.addEventListener('close', () => {
                backdrop.remove();
                if (previous?.isConnected) previous.focus();
            });
            backdrop.querySelector('#mv-shortcuts-close').addEventListener('click', () => backdrop.close());
            backdrop.addEventListener('click', e => { if (e.target === backdrop) backdrop.close(); });
            backdrop.showModal();
        }
    };

    /* ======================================================================
       Hook cleanly onto global.Views without duplicating monolithic app.js
       ====================================================================== */

    function attachToViews() {
        if (!global.Views || global.Views.__mvWorkbenchPatched) return;
        global.Views.__mvWorkbenchPatched = true;

        const origRender = global.Views.renderMolecularVisualizer;
        global.Views.renderMolecularVisualizer = async function () {
            try {
                return await PhonosVisualizerWorkbench.mount(this);
            } catch (err) {
                console.error('[MolVis Workbench] mount failed, falling back to legacy view', err);
                return origRender.apply(this, arguments);
            }
        };

        const origCleanup = global.Views.cleanupMolVisRuntime;
        global.Views.cleanupMolVisRuntime = function () {
            try { PhonosVisualizerWorkbench.cleanup(); } catch (e) {}
            return origCleanup.apply(this, arguments);
        };

        const origProcess = global.Views.processMolVisPDB;
        global.Views.processMolVisPDB = async function (structureText, fileName, plddtScores, options) {
            const res = await origProcess.apply(this, arguments);
            if (res === false) return false;
            if (document.getElementById('mv-workbench') && this.molecularVisualizerState.currentStructureText) {
                try {
                    PhonosVisualizerWorkbench.onStructureLoaded(
                        this.molecularVisualizerState.currentStructureText,
                        this.molecularVisualizerState.currentStructureName || fileName,
                        plddtScores
                    );
                } catch (e) { console.warn('[MolVis Workbench] onStructureLoaded failed', e); }
            }
            return res;
        };

        const origSceneTree = global.Views.refreshMolVisSceneTree;
        global.Views.refreshMolVisSceneTree = function () {
            if (document.getElementById('mv-workbench')) {
                PhonosVisualizerWorkbench.renderSceneTree();
                return;
            }
            return origSceneTree.apply(this, arguments);
        };

        const origSeqRender = global.Views.renderMolVisSequenceViewer;
        global.Views.renderMolVisSequenceViewer = function () {
            if (document.getElementById('mv-workbench')) {
                PhonosVisualizerWorkbench.renderSequenceDock();
                return;
            }
            return origSeqRender.apply(this, arguments);
        };

        const origApplyLayers = global.Views.applyMolVisDisplayLayers;
        global.Views.applyMolVisDisplayLayers = function () {
            const res = origApplyLayers.apply(this, arguments);
            if (document.getElementById('mv-workbench')) {
                try { PhonosVisualizerWorkbench.onAppearanceChanged(); } catch (e) {}
            }
            return res;
        };

        // Keep picking routed to the workbench's unified telemetry bar
        const origPicking = global.Views.enableMolVisPicking;
        global.Views.enableMolVisPicking = function () {
            if (document.getElementById('mv-workbench')) {
                PhonosVisualizerWorkbench._bindEnhancedPicking();
                return;
            }
            return origPicking.apply(this, arguments);
        };

        // Auto-collapse right inspector on narrow viewports when 2D Map Split opens so 3D stays wide
        const origDock = global.Views.toggleMolVisDiagramDock;
        if (typeof origDock === 'function') {
            global.Views.toggleMolVisDiagramDock = function () {
                const r = origDock.apply(this, arguments);
                if (document.getElementById('mv-workbench')) {
                    const splitOpen = !!this.molecularVisualizerState?.diagramDockedSplit;
                    const diagResize = document.getElementById('mol-vis-diagram-resize');
                    if (diagResize) diagResize.hidden = !splitOpen;
                    const insp = document.getElementById('mol-vis-sidebar');
                    const handle = document.getElementById('mol-vis-resize-handle');
                    const btn = document.getElementById('mv-toggle-inspector-btn');
                    const wb = document.getElementById('mv-workbench');
                    if (insp && wb) {
                        if (splitOpen && PhonosVisualizerWorkbench._plotsDockedSplit) {
                            PhonosVisualizerWorkbench.togglePlotsSplit(false);
                        }
                        if (splitOpen && wb.clientWidth < 1180 && !insp.classList.contains('is-collapsed')) {
                            insp.classList.add('is-collapsed');
                            if (handle) handle.hidden = true;
                            if (btn) btn.classList.remove('active');
                            PhonosVisualizerWorkbench._autoCollapsedFor2D = true;
                        } else if (!splitOpen && PhonosVisualizerWorkbench._autoCollapsedFor2D) {
                            insp.classList.remove('is-collapsed');
                            if (handle) handle.hidden = false;
                            if (btn) btn.classList.add('active');
                            PhonosVisualizerWorkbench._autoCollapsedFor2D = false;
                        }
                    }
                    // Docking changes layout only. Focus Pocket is an explicit action.
                    const dock = document.getElementById('mv-seq-dock');
                    if (splitOpen && dock && !dock.hidden && wb?.clientHeight < 740) {
                        PhonosVisualizerWorkbench._restoreSequence = true;
                        PhonosVisualizerWorkbench.toggleSequenceDock(false);
                    } else if (!splitOpen && PhonosVisualizerWorkbench._restoreSequence) {
                        PhonosVisualizerWorkbench._restoreSequence = false;
                        PhonosVisualizerWorkbench.toggleSequenceDock(true);
                    }
                    btn?.setAttribute('aria-expanded', String(!insp?.classList.contains('is-collapsed')));
                    requestAnimationFrame(() => window.dispatchEvent(new Event('resize')));
                }
                return r;
            };
        }

        // Keep ligand tab badge synced whenever embedded or overlaid ligands change
        ['renderMolVisStructureLigands', 'renderMolVisLigandList'].forEach((fnName) => {
            const origFn = global.Views[fnName];
            if (typeof origFn === 'function') {
                global.Views[fnName] = function () {
                    const r = origFn.apply(this, arguments);
                    if (document.getElementById('mv-workbench')) {
                        try { PhonosVisualizerWorkbench._updateTabBadges(); } catch (e) {}
                    }
                    return r;
                };
            }
        });
    }

    global.PhonosVisualizerWorkbench = PhonosVisualizerWorkbench;
    global.PhonosKabschAligner = KabschAligner;

    if (global.Views) attachToViews();
    else document.addEventListener('DOMContentLoaded', attachToViews);

})(window);
