"""Shape an Evo 2 generation result for the job output page.

The worker stores the Evo 2 response as-is: ``sequence`` (usually only the
generated bases, sometimes seed + generated), ``sampled_probs`` (the
probability the model gave each base it sampled, aligned with the generated
part), and optional ``elapsed_ms`` / ``elapsed_ms_per_token`` / ``logits``.
Older results may carry log-probabilities instead. Everything the page shows
for initial render is computed here once using the standard library only.
"""
from __future__ import annotations

import json
import math
from statistics import median
from typing import Any, Optional

LOW_PROB = 0.5  # below this a base counts as "low probability" on the page
BIN_EDGES = (0.3, 0.5, 0.8)
BASES = ('A', 'C', 'G', 'T')
COMPLEMENT = str.maketrans('ACGTUN', 'TGCAAN')
STOP_CODONS = frozenset(('TAA', 'TAG', 'TGA'))
MOTIF_KEYS = ('ATG', 'TAA', 'TAG', 'TGA', 'TATAAA')
RAW_PREVIEW_LIMIT = 12000

CODON_TABLE: dict[str, str] = {
    'TTT': 'F', 'TTC': 'F', 'TTA': 'L', 'TTG': 'L',
    'CTT': 'L', 'CTC': 'L', 'CTA': 'L', 'CTG': 'L',
    'ATT': 'I', 'ATC': 'I', 'ATA': 'I', 'ATG': 'M',
    'GTT': 'V', 'GTC': 'V', 'GTA': 'V', 'GTG': 'V',
    'TCT': 'S', 'TCC': 'S', 'TCA': 'S', 'TCG': 'S',
    'CCT': 'P', 'CCC': 'P', 'CCA': 'P', 'CCG': 'P',
    'ACT': 'T', 'ACC': 'T', 'ACA': 'T', 'ACG': 'T',
    'GCT': 'A', 'GCC': 'A', 'GCA': 'A', 'GCG': 'A',
    'TAT': 'Y', 'TAC': 'Y', 'TAA': '*', 'TAG': '*',
    'CAT': 'H', 'CAC': 'H', 'CAA': 'Q', 'CAG': 'Q',
    'AAT': 'N', 'AAC': 'N', 'AAA': 'K', 'AAG': 'K',
    'GAT': 'D', 'GAC': 'D', 'GAA': 'E', 'GAG': 'E',
    'TGT': 'C', 'TGC': 'C', 'TGA': '*', 'TGG': 'W',
    'CGT': 'R', 'CGC': 'R', 'CGA': 'R', 'CGG': 'R',
    'AGT': 'S', 'AGC': 'S', 'AGA': 'R', 'AGG': 'R',
    'GGT': 'G', 'GGC': 'G', 'GGA': 'G', 'GGG': 'G',
}

PARAM_LABELS: tuple[tuple[str, str], ...] = (
    ('num_tokens', 'Requested length'),
    ('temperature', 'Temperature'),
    ('top_k', 'Top-k'),
    ('top_p', 'Top-p'),
    ('random_seed', 'Random seed'),
    ('generation_type', 'Type'),
    ('enable_sampled_probs', 'Sampled probs'),
    ('enable_logits', 'Logits'),
    ('enable_elapsed_ms_per_token', 'Per-token timing'),
)


def reverse_complement(seq: str) -> str:
    return seq.upper().translate(COMPLEMENT)[::-1]


def _probabilities(result: dict) -> list[float]:
    raw = result.get('sampled_probs') or result.get('probs') or result.get('logprobs') or []
    if not isinstance(raw, list):
        return []
    values = [float(p) for p in raw if isinstance(p, (int, float)) and not isinstance(p, bool)]
    if len(values) != len(raw):
        return []
    # Log-probabilities are all <= 0; probabilities are in [0, 1].
    if values and all(p <= 0 for p in values):
        values = [math.exp(p) for p in values]
    return [min(1.0, max(0.0, p)) for p in values]


def _composition(seq: str) -> dict[str, Any]:
    counts = {b: seq.count(b) for b in BASES}
    total = len(seq)
    acgt = sum(counts.values())
    other = total - acgt
    gc = counts['G'] + counts['C']
    at = counts['A'] + counts['T']
    return {
        'length': total,
        'acgt': acgt,
        'counts': counts,
        'other': other,
        'pcts': {b: round(c / total * 100, 1) if total else 0.0 for b, c in counts.items()},
        'gc_pct': round(gc / total * 100, 1) if total else None,
        'at_pct': round(at / total * 100, 1) if total else None,
    }


def _longest_homopolymer(seq: str) -> tuple[int, str, int]:
    """(length, base, 0-based start) of the longest single-base run."""
    best = (0, '', 0)
    run_start = 0
    for i in range(1, len(seq) + 1):
        if i == len(seq) or seq[i] != seq[run_start]:
            if i - run_start > best[0]:
                best = (i - run_start, seq[run_start], run_start)
            run_start = i
    return best


def _biophysics(seq: str, comp: dict[str, Any]) -> dict[str, Any]:
    """Compute standard DNA composition/biophysical descriptors over ACGT bases."""
    counts = comp['counts']
    a, c, g, t = counts['A'], counts['C'], counts['G'], counts['T']
    acgt = comp['acgt']
    if acgt == 0:
        return {
            'entropy': None,
            'complexity_pct': None,
            'distinct_bases': 0,
            'tm_c': None,
            'tm_method': None,
            'mw_da': None,
            'mw_label': None,
            'gc_skew': None,
            'at_skew': None,
            'purine_pct': None,
            'pyrimidine_pct': None,
            'cpg_count': 0,
            'cpg_oe': None,
        }

    entropy = 0.0
    for count in (a, c, g, t):
        if count:
            p = count / acgt
            entropy -= p * math.log2(p)
    distinct = sum(1 for count in (a, c, g, t) if count > 0)

    tm_c: Optional[float] = None
    tm_method: Optional[str] = None
    if acgt >= 14:
        tm_c = round(64.9 + 41.0 * (g + c - 16.4) / acgt, 1)
        tm_method = 'basic'
    elif acgt >= 6:
        tm_c = round(float(4 * (g + c) + 2 * (a + t)), 1)
        tm_method = 'Wallace'

    mw_da = round(max(0.0, 313.21 * a + 289.18 * c + 329.21 * g + 304.20 * t - 61.96), 1)
    mw_label = f"{mw_da / 1000:.2f} kDa" if mw_da >= 1000 else f"{mw_da:.0f} Da"

    gc = g + c
    at = a + t
    gc_skew = round((g - c) / gc, 3) if gc else None
    at_skew = round((a - t) / at, 3) if at else None
    purine_pct = round((a + g) / acgt * 100, 1)
    pyrimidine_pct = round((c + t) / acgt * 100, 1)

    cpg_count = sum(1 for i in range(len(seq) - 1) if seq[i:i + 2] == 'CG')
    cpg_oe = round((cpg_count * acgt) / (c * g), 2) if (c > 0 and g > 0) else None

    return {
        'entropy': round(entropy, 2),
        'complexity_pct': round(entropy / 2.0 * 100),
        'distinct_bases': distinct,
        'tm_c': tm_c,
        'tm_method': tm_method,
        'mw_da': mw_da,
        'mw_label': mw_label,
        'gc_skew': gc_skew,
        'at_skew': at_skew,
        'purine_pct': purine_pct,
        'pyrimidine_pct': pyrimidine_pct,
        'cpg_count': cpg_count,
        'cpg_oe': cpg_oe,
    }


def _count_motifs(seq: str) -> dict[str, int]:
    """Count overlapping occurrences of key DNA motifs."""
    out: dict[str, int] = {}
    for motif in MOTIF_KEYS:
        count = 0
        start = 0
        while True:
            idx = seq.find(motif, start)
            if idx == -1:
                break
            count += 1
            start = idx + 1
        out[motif] = count
    return out


def _translate_span(seq: str, start: int, end: int) -> str:
    aa: list[str] = []
    for i in range(start, end - 2, 3):
        codon = seq[i:i + 3]
        if codon in STOP_CODONS:
            break
        aa.append(CODON_TABLE.get(codon, 'X'))
    return ''.join(aa)


def _find_orfs(full: str, seed_len: int) -> dict[str, Any]:
    """Find longest complete (and open-ended partial) ORFs across all 6 frames."""
    n = len(full)
    min_aa = 5 if n < 150 else (10 if n < 600 else 20)
    dna = full.replace('U', 'T')
    found: list[dict[str, Any]] = []

    for strand, strand_seq in (('+', dna), ('-', reverse_complement(dna))):
        for frame in range(3):
            open_start: Optional[int] = None
            i = frame
            while i + 3 <= n:
                codon = strand_seq[i:i + 3]
                if open_start is None:
                    if codon == 'ATG':
                        open_start = i
                elif codon in STOP_CODONS:
                    aa_len = (i - open_start) // 3
                    if aa_len >= min_aa:
                        found.append(_make_orf(strand, frame + 1, strand_seq, open_start, i + 3, n, seed_len, True))
                    open_start = None
                i += 3
            if open_start is not None:
                end = open_start + ((n - open_start) // 3) * 3
                aa_len = (end - open_start) // 3
                if aa_len >= min_aa:
                    found.append(_make_orf(strand, frame + 1, strand_seq, open_start, end, n, seed_len, False))

    found.sort(key=lambda o: (not o['complete'], -o['aa_length'], not o['touches_generated'], o['start']))
    return {
        'min_aa': min_aa,
        'complete_count': sum(1 for o in found if o['complete']),
        'partial_count': sum(1 for o in found if not o['complete']),
        'items': found[:6],
    }


def _make_orf(
    strand: str,
    frame_num: int,
    strand_seq: str,
    s_idx: int,
    e_idx: int,
    total_len: int,
    seed_len: int,
    complete: bool,
) -> dict[str, Any]:
    if strand == '+':
        start = s_idx + 1
        end = e_idx
    else:
        start = total_len - e_idx + 1
        end = total_len - s_idx
    protein = _translate_span(strand_seq, s_idx, e_idx)
    return {
        'strand': strand,
        'frame': f'{strand}{frame_num}',
        'start': start,
        'end': end,
        'bp_length': e_idx - s_idx,
        'aa_length': len(protein),
        'complete': complete,
        'touches_generated': end > seed_len,
        'protein': protein,
        'protein_preview': protein if len(protein) <= 28 else protein[:25] + '…',
    }


def _prob_bins(probs: list[float]) -> list[dict[str, Any]]:
    counts = [0, 0, 0, 0]
    for p in probs:
        if p < BIN_EDGES[0]:
            counts[0] += 1
        elif p < BIN_EDGES[1]:
            counts[1] += 1
        elif p < BIN_EDGES[2]:
            counts[2] += 1
        else:
            counts[3] += 1
    total = len(probs)
    specs = (
        (3, '≥80%', 'High'),
        (2, '50–80%', 'Moderate'),
        (1, '30–50%', 'Low'),
        (0, '<30%', 'Very low'),
    )
    return [
        {
            'bin': idx,
            'range': rng,
            'label': label,
            'count': counts[idx],
            'pct': round(counts[idx] / total * 100, 1) if total else 0.0,
        }
        for idx, rng, label in specs
    ]


def _format_duration_ms(ms: float) -> str:
    if ms < 1000:
        return f'{round(ms)} ms'
    if ms < 60000:
        return f'{ms / 1000:.2f} s'
    mins = int(ms // 60000)
    secs = round((ms % 60000) / 1000)
    if secs == 60:
        mins += 1
        secs = 0
    return f'{mins}m {secs:02d}s'


def _extract_timing(result: dict, execution_time: Optional[float], gen_len: int) -> dict[str, Any]:
    elapsed_ms: Optional[float] = None
    timing_is_inference = False
    raw_ms = result.get('elapsed_ms')
    if isinstance(raw_ms, (int, float)) and not isinstance(raw_ms, bool) and raw_ms > 0:
        elapsed_ms = float(raw_ms)
        timing_is_inference = True
    elif isinstance(execution_time, (int, float)) and not isinstance(execution_time, bool) and execution_time > 0:
        elapsed_ms = float(execution_time) * 1000.0

    total_job_label: Optional[str] = None
    if (
        timing_is_inference
        and elapsed_ms is not None
        and isinstance(execution_time, (int, float))
        and not isinstance(execution_time, bool)
        and execution_time >= 5.0
        and execution_time * 1000.0 > elapsed_ms * 2.0
    ):
        total_job_label = _format_duration_ms(float(execution_time) * 1000.0)

    raw_tok = result.get('elapsed_ms_per_token')
    token_ms: list[float] = []
    token_ms_uniform = True
    if isinstance(raw_tok, list):
        vals = [float(v) for v in raw_tok if isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0]
        if len(vals) == len(raw_tok) and vals:
            token_ms = [round(v, 2) for v in vals[:gen_len]]
            token_ms_uniform = (max(token_ms) - min(token_ms)) <= 0.05

    elapsed_label: Optional[str] = None
    bases_per_sec: Optional[float] = None
    if elapsed_ms is not None:
        elapsed_label = _format_duration_ms(elapsed_ms)
        if gen_len > 0:
            bases_per_sec = round(gen_len / (elapsed_ms / 1000.0), 1)

    return {
        'elapsed_ms': round(elapsed_ms, 1) if elapsed_ms is not None else None,
        'elapsed_label': elapsed_label,
        'timing_is_inference': timing_is_inference,
        'total_job_label': total_job_label,
        'bases_per_sec': bases_per_sec,
        'token_ms': [] if token_ms_uniform else token_ms,
        'avg_token_ms': round(sum(token_ms) / len(token_ms), 2) if token_ms else None,
    }


def _extract_params(metadata: Optional[dict]) -> list[dict[str, str]]:
    if not isinstance(metadata, dict):
        return []
    custom = metadata.get('custom_params')
    if not isinstance(custom, dict):
        return []
    items: list[dict[str, str]] = []
    for key, label in PARAM_LABELS:
        val = custom.get(key)
        if val is None or val == '':
            continue
        if isinstance(val, bool):
            formatted = 'On' if val else 'Off'
        elif key == 'num_tokens':
            formatted = f'{val} bp'
        elif key in ('top_p', 'top_k'):
            try:
                formatted = 'Off' if float(val) == 0.0 else str(val)
            except (TypeError, ValueError):
                formatted = str(val)
        else:
            formatted = str(val)
        items.append({'key': key, 'label': label, 'value': formatted})
    return items


def _raw_preview(result: dict) -> tuple[str, bool]:
    sanitized: dict[str, Any] = {}
    for k, v in result.items():
        if k == 'logits' and isinstance(v, list) and len(v) > 8:
            sanitized[k] = f'[{len(v)} entries omitted — download raw JSON]'
        elif isinstance(v, list) and len(v) > 400:
            sanitized[k] = v[:200] + [f'… {len(v) - 200} more omitted']
        else:
            sanitized[k] = v
    text = json.dumps(sanitized, indent=2, default=str)
    if len(text) > RAW_PREVIEW_LIMIT:
        return text[:RAW_PREVIEW_LIMIT] + '\n… (truncated — download raw JSON for full payload)', True
    return text, False


def _model_label(result: dict, metadata: Optional[dict]) -> str:
    if isinstance(metadata, dict):
        for key in ('model_name', 'model_used'):
            val = str(metadata.get(key) or '').strip()
            if val and val.lower() not in ('evo2', 'type-8'):
                return val
    val = str(result.get('model') or '').strip()
    if val:
        return val
    return 'Arc Evo 2'


def build_evo2_view(
    result: Optional[dict],
    seed: Optional[str],
    metadata: Optional[dict] = None,
    execution_time: Optional[float] = None,
) -> Optional[dict]:
    """Return the data the Evo 2 output view renders, or None if there is no usable result."""
    if not isinstance(result, dict):
        return None
    full = str(result.get('sequence') or '').strip().upper()
    if not full:
        return None
    seed = str(seed or '').strip().upper()

    # Some responses repeat the seed in front of the generated bases.
    if seed and full.startswith(seed) and len(full) > len(seed):
        generated = full[len(seed):]
    else:
        generated = full

    combined = seed + generated
    probs = _probabilities(result)
    # Probabilities belong to the generated bases; drop any surplus so the
    # positions on the page never point past the sequence.
    probs = probs[:len(generated)]
    has_probs = bool(probs)

    gen_comp = _composition(generated)
    seed_comp = _composition(seed) if seed else None
    full_comp = _composition(combined)
    total_len = len(combined)

    stats: dict[str, Any] = {
        'seed_length': len(seed),
        'generated_length': len(generated),
        'total_length': total_len,
        'seed_share_pct': round(len(seed) / total_len * 100, 1) if total_len else 0.0,
        'gen_share_pct': round(len(generated) / total_len * 100, 1) if total_len else 0.0,
        'seed': seed_comp,
        'generated': gen_comp,
        'full': full_comp,
    }
    if seed_comp and seed_comp['gc_pct'] is not None and gen_comp['gc_pct'] is not None:
        stats['gc_delta_pp'] = round(gen_comp['gc_pct'] - seed_comp['gc_pct'], 1)
        stats['base_deltas_pp'] = {
            b: round(gen_comp['pcts'][b] - seed_comp['pcts'][b], 1) for b in BASES
        }
    else:
        stats['gc_delta_pp'] = None
        stats['base_deltas_pp'] = None

    run_len, run_base, run_start = _longest_homopolymer(generated)
    stats['longest_run'] = {'length': run_len, 'base': run_base, 'position': len(seed) + run_start + 1}

    timing = _extract_timing(result, execution_time, len(generated))
    stats.update({
        'elapsed_ms': timing['elapsed_ms'],
        'elapsed_label': timing['elapsed_label'],
        'timing_is_inference': timing['timing_is_inference'],
        'total_job_label': timing['total_job_label'],
        'bases_per_sec': timing['bases_per_sec'],
        'avg_token_ms': timing['avg_token_ms'],
    })

    lowest: list[dict] = []
    prob_bins: list[dict] = []
    if has_probs:
        low = [p for p in probs if p < LOW_PROB]
        mean_log_prob = sum(math.log(max(p, 1e-12)) for p in probs) / len(probs)
        perplexity = math.exp(-mean_log_prob)
        stats.update({
            'mean_prob': round(sum(probs) / len(probs) * 100, 1),
            'median_prob': round(median(probs) * 100, 1),
            'min_prob': round(min(probs) * 100, 1),
            'max_prob': round(max(probs) * 100, 1),
            'low_count': len(low),
            'low_pct': round(len(low) / len(probs) * 100, 1),
            'scored_count': len(probs),
            'mean_log_prob': round(mean_log_prob, 3),
            'perplexity': round(perplexity, 2) if perplexity < 10000 else None,
            'perplexity_label': '>9999' if perplexity >= 10000 else f'{perplexity:.2f}',
        })
        prob_bins = _prob_bins(probs)
        for i in sorted(range(len(probs)), key=lambda k: probs[k])[:8]:
            pos = len(seed) + i + 1  # 1-based position in seed + generated
            lowest.append({
                'position': pos,
                'base': generated[i],
                'prob': round(probs[i] * 100, 1),
                'before': combined[max(0, pos - 6):pos - 1],
                'after': combined[pos:pos + 5],
            })

    params = _extract_params(metadata)
    requested_tokens: Optional[int] = None
    if isinstance(metadata, dict) and isinstance(metadata.get('custom_params'), dict):
        rt = metadata['custom_params'].get('num_tokens')
        if isinstance(rt, (int, float)) and not isinstance(rt, bool) and int(rt) > 0:
            requested_tokens = int(rt)

    raw_json, raw_truncated = _raw_preview(result)
    bio_gen = _biophysics(generated, gen_comp)
    bio_full = _biophysics(combined, full_comp)
    default_gc_window = 5 if total_len < 30 else (10 if total_len < 150 else (20 if total_len < 500 else 50))

    return {
        'model_label': _model_label(result, metadata),
        'seed': seed,
        'generated': generated,
        'probs': [round(p, 4) for p in probs],
        'has_probs': has_probs,
        'prob_bins': prob_bins,
        'low_threshold': LOW_PROB,
        'stats': stats,
        'requested_tokens': requested_tokens,
        'biophysics': bio_gen,
        'biophysics_full': bio_full,
        'motifs': _count_motifs(combined),
        'motifs_generated': _count_motifs(generated),
        'orfs': _find_orfs(combined, len(seed)),
        'default_gc_window': default_gc_window,
        'token_ms': timing['token_ms'],
        'params': params,
        'lowest': lowest,
        'raw_json': raw_json,
        'raw_truncated': raw_truncated,
    }
