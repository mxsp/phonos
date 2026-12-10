"""AMPLIFY (chandar-lab/AMPLIFY_120M / AMPLIFY_350M, MIT) protein language model server.

Supports three tasks over POST /biology/chandar/amplify/predict:
  - mode="embeddings" (default): mean-pooled protein embeddings (single or batch)
  - mode="mutate": zero-shot mutation log-likelihood ratios (log P(mut) - log P(wt)) for
                   explicit 1-based mutations (e.g. "M1V, K2R") or full-sequence beneficial scan
  - mode="score":  sequence pseudo-log-likelihood (masked-marginal up to 256 aa, else wild-type marginal)
"""
from contextlib import nullcontext
import math
import os
import re
import sys
import types

from phonos_server import DEVICE, create_app

NAME = os.environ.get("PHONOS_AMPLIFY_MODEL", "chandar-lab/AMPLIFY_120M")
MAX_LEN = 2046  # 2048 model context minus <bos> and <eos>
MAX_SEQS = 32
MAX_MASKED_PLL_LEN = 256
STANDARD_AA = "ACDEFGHIKLMNPQRSTVWY"
_ALLOWED_AA = set(STANDARD_AA + "XBZUOJ")
_MODES = {"embeddings", "mutate", "score"}
_MUT_RE = re.compile(r"^([ACDEFGHIKLMNPQRSTVWY])(\d+)([ACDEFGHIKLMNPQRSTVWY])$")

MODEL = {"model": None, "tok": None}


def _install_xformers_fallback():
    """Provide pure-PyTorch SwiGLU & SDPA when xformers is absent so AMPLIFY runs on CPU and any CUDA arch."""
    try:
        import xformers.ops  # noqa: F401
        return
    except ImportError:
        pass

    import torch.nn as nn
    import torch.nn.functional as F

    class SwiGLU(nn.Module):
        def __init__(self, in_features, hidden_features=None, out_features=None, bias=True, **_kw):
            super().__init__()
            out_features = out_features or in_features
            hidden_features = hidden_features or in_features
            self.w12 = nn.Linear(in_features, 2 * hidden_features, bias=bias)
            self.w3 = nn.Linear(hidden_features, out_features, bias=bias)

        def forward(self, x):
            x1, x2 = self.w12(x).chunk(2, dim=-1)
            return self.w3(F.silu(x1) * x2)

    def memory_efficient_attention(query, key, value, attn_bias=None, p=0.0, **_kw):
        # xformers uses (B, M, H, K); PyTorch SDPA uses (B, H, M, K).
        out = F.scaled_dot_product_attention(
            query.transpose(1, 2),
            key.transpose(1, 2),
            value.transpose(1, 2),
            attn_mask=attn_bias,
            dropout_p=p,
        )
        return out.transpose(1, 2)

    xf = types.ModuleType("xformers")
    ops = types.ModuleType("xformers.ops")
    ops.SwiGLU = SwiGLU
    ops.memory_efficient_attention = memory_efficient_attention
    xf.ops = ops
    sys.modules["xformers"] = xf
    sys.modules["xformers.ops"] = ops


def load():
    import torch
    from transformers import AutoModel, AutoTokenizer

    _install_xformers_fallback()
    if DEVICE != "cuda":
        torch.set_num_threads(max(1, os.cpu_count() or 1))
    tok = AutoTokenizer.from_pretrained(NAME, trust_remote_code=True)
    model = AutoModel.from_pretrained(NAME, trust_remote_code=True).eval()
    if DEVICE == "cuda" and torch.cuda.is_available():
        model = model.cuda()
    MODEL["tok"] = tok
    MODEL["model"] = model


def clean_seq(raw):
    lines = [ln.strip() for ln in str(raw or "").splitlines() if ln.strip() and not ln.strip().startswith(">")]
    seq = "".join("".join(lines).split()).upper()
    if not seq or set(seq) - _ALLOWED_AA:
        raise ValueError("Sequence must contain amino-acid letters only.")
    if len(seq) > MAX_LEN:
        raise ValueError(f"Sequence too long ({len(seq)} aa; max {MAX_LEN} residues).")
    return seq


def _parse_mutations(raw, seq):
    if raw is None or str(raw).strip() == "":
        return []
    tokens = raw if isinstance(raw, list) else re.split(r"[\s,;]+", str(raw).strip())
    out = []
    seen = set()
    for tok in tokens:
        t = str(tok or "").strip().upper()
        if not t:
            continue
        m = _MUT_RE.match(t)
        if not m:
            raise ValueError(f"Invalid mutation {t!r}. Use 1-based format like 'M1V' or 'K2R'.")
        wt, pos_s, mut = m.groups()
        pos = int(pos_s)
        if not 1 <= pos <= len(seq):
            raise ValueError(f"Mutation {t!r}: position {pos} out of range (1..{len(seq)}).")
        if seq[pos - 1] != wt:
            raise ValueError(f"Mutation {t!r}: expected wildtype {seq[pos - 1]} at position {pos}, got {wt}.")
        if (wt, pos, mut) not in seen:
            seen.add((wt, pos, mut))
            out.append({"mutation": f"{wt}{pos}{mut}", "wildtype": wt, "position": pos, "mutant": mut})
    return out


def _as_int(value, default, lo, hi, name):
    if value is None or value == "":
        return default
    try:
        n = int(float(value))
    except (TypeError, ValueError, OverflowError):
        raise ValueError(f"'{name}' must be a number.") from None
    if not lo <= n <= hi:
        raise ValueError(f"'{name}' must be between {lo} and {hi}.")
    return n


def parse(body):
    if not isinstance(body, dict):
        raise ValueError("Request body must be a JSON object.")
    mode = str(body.get("mode") or "embeddings").strip().lower()
    if mode not in _MODES:
        raise ValueError(f"Unknown mode {mode!r}; choose one of {', '.join(sorted(_MODES))}.")

    raw_batch = body.get("sequences")
    seqs = []
    if isinstance(raw_batch, list) and any(str(s or "").strip() for s in raw_batch):
        seqs = [clean_seq(s) for s in raw_batch if str(s or "").strip()]
    elif isinstance(raw_batch, str) and raw_batch.strip():
        seqs = [clean_seq(s) for s in raw_batch.splitlines() if s.strip() and not s.strip().startswith(">")]
    elif body.get("sequence"):
        seqs = [clean_seq(body.get("sequence"))]

    if not seqs:
        raise ValueError("'sequence' (or 'sequences') is required.")
    if len(seqs) > MAX_SEQS:
        raise ValueError(f"At most {MAX_SEQS} sequences per request.")
    if mode == "mutate" and len(seqs) > 1:
        seqs = [seqs[0]]

    mutations = _parse_mutations(body.get("mutations"), seqs[0]) if mode == "mutate" else []
    top_k = _as_int(body.get("top_k"), 10, 1, 100, "top_k")
    return {"mode": mode, "sequences": seqs, "mutations": mutations, "top_k": top_k}


def _forward(model, tok, seq, *, output_hidden_states=False):
    ids = tok.encode(seq, return_tensors="pt")
    if DEVICE == "cuda":
        ids = ids.cuda()
    return ids, model(ids, output_hidden_states=output_hidden_states)


def _embed(model, tok, seqs):
    out = []
    for seq in seqs:
        _, res = _forward(model, tok, seq, output_hidden_states=True)
        # Drop <bos> (index 0) and <eos> (last index) from final transformer layer hidden state.
        hidden = res.hidden_states[-1][0, 1:-1]
        if hidden.shape[0] == 0:
            raise ValueError("Empty hidden representation for sequence.")
        vec = [round(float(x), 5) for x in hidden.float().mean(0).cpu()]
        out.append({"length": len(seq), "mean": vec})
    return {"model": NAME, "mode": "embeddings", "dim": len(out[0]["mean"]), "embeddings": out}


def _mutate(model, tok, seq, mutations, top_k):
    import torch

    ids, res = _forward(model, tok, seq, output_hidden_states=False)
    # logits shape: (1, L+2, V); residue i (1-based) lives at token index i.
    log_probs = torch.log_softmax(res.logits[0].float(), dim=-1).cpu()
    aa_to_id = {aa: tok.convert_tokens_to_ids(aa) for aa in STANDARD_AA}

    def score_mut(wt, pos, mut):
        wt_id = aa_to_id.get(wt)
        mut_id = aa_to_id.get(mut)
        if wt_id is None or mut_id is None:
            raise ValueError(f"Unsupported residue in mutation {wt}{pos}{mut}.")
        return round(float(log_probs[pos, mut_id] - log_probs[pos, wt_id]), 4)

    if mutations:
        scored = []
        for item in mutations:
            llr = score_mut(item["wildtype"], item["position"], item["mutant"])
            mut_seq = seq[:item["position"] - 1] + item["mutant"] + seq[item["position"]:]
            scored.append({**item, "log_likelihood_ratio": llr, "sequence": mut_seq})
        scored.sort(key=lambda r: r["log_likelihood_ratio"], reverse=True)
        return {
            "model": NAME,
            "mode": "mutate",
            "scoring": "wildtype_marginal",
            "sign_convention": "positive_is_more_favorable",
            "sequence_length": len(seq),
            "wildtype_sequence": seq,
            "mutations": scored,
            "top_suggestions": scored[:top_k],
        }

    # Full-sequence single-pass wild-type marginal scan.
    all_cands = []
    for pos in range(1, len(seq) + 1):
        wt = seq[pos - 1]
        if wt not in aa_to_id:
            continue
        wt_lp = float(log_probs[pos, aa_to_id[wt]])
        for mut in STANDARD_AA:
            if mut == wt:
                continue
            llr = round(float(log_probs[pos, aa_to_id[mut]]) - wt_lp, 4)
            all_cands.append((llr, wt, pos, mut))

    all_cands.sort(key=lambda t: t[0], reverse=True)
    top = []
    for rank, (llr, wt, pos, mut) in enumerate(all_cands[:top_k], 1):
        mut_seq = seq[:pos - 1] + mut + seq[pos:]
        top.append({
            "rank": rank,
            "mutation": f"{wt}{pos}{mut}",
            "wildtype": wt,
            "position": pos,
            "mutant": mut,
            "log_likelihood_ratio": llr,
            "sequence": mut_seq,
        })
    return {
        "model": NAME,
        "mode": "mutate",
        "scoring": "wildtype_marginal",
        "sign_convention": "positive_is_more_favorable",
        "sequence_length": len(seq),
        "wildtype_sequence": seq,
        "num_mutations_scored": len(all_cands),
        "top_suggestions": top,
    }


def _score(model, tok, seqs):
    import torch

    mask_id = getattr(tok, "mask_token_id", 2)
    results = []
    for seq in seqs:
        ids = tok.encode(seq, return_tensors="pt")
        if DEVICE == "cuda":
            ids = ids.cuda()
        L = len(seq)
        if L <= MAX_MASKED_PLL_LEN:
            # Exact masked pseudo-log-likelihood in small batches.
            method = "masked_pseudo_log_likelihood"
            total_ll = 0.0
            batch_size = 32
            for start in range(1, L + 1, batch_size):
                end = min(L + 1, start + batch_size)
                b = end - start
                masked = ids.repeat(b, 1)
                targets = []
                for idx, pos in enumerate(range(start, end)):
                    targets.append(int(ids[0, pos].item()))
                    masked[idx, pos] = mask_id
                logits = model(masked).logits.float()
                lp = torch.log_softmax(logits, dim=-1)
                for idx, (pos, tgt) in enumerate(zip(range(start, end), targets)):
                    total_ll += float(lp[idx, pos, tgt].item())
        else:
            method = "wildtype_marginal_log_likelihood"
            logits = model(ids).logits[0].float()
            lp = torch.log_softmax(logits, dim=-1)
            total_ll = sum(float(lp[pos, int(ids[0, pos].item())].item()) for pos in range(1, L + 1))

        mean_ll = total_ll / max(1, L)
        results.append({
            "length": L,
            "method": method,
            "pseudo_log_likelihood": round(total_ll, 4),
            "mean_log_likelihood": round(mean_ll, 4),
            "pseudo_perplexity": round(math.exp(-mean_ll), 4),
        })
    return {"model": NAME, "mode": "score", "scores": results}


def infer(body):
    try:
        import torch
        no_grad = torch.no_grad
    except ImportError:
        no_grad = nullcontext

    spec = parse(body)
    model, tok = MODEL["model"], MODEL["tok"]
    if model is None or tok is None:
        raise RuntimeError("AMPLIFY model is not loaded.")

    with no_grad():
        if spec["mode"] == "embeddings":
            return _embed(model, tok, spec["sequences"])
        if spec["mode"] == "mutate":
            return _mutate(model, tok, spec["sequences"][0], spec["mutations"], spec["top_k"])
        return _score(model, tok, spec["sequences"])


app = create_app("AMPLIFY", "/biology/chandar/amplify/predict", load, infer)
