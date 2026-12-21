"""SegmentNT (InstaDeepAI, CC-BY-NC-SA-4.0: non-commercial): per-nucleotide annotation of a DNA sequence.

POST /biology/instadeep/segmentnt/segment
     {"sequence": "ACGT...", "threshold": 0.5, "min_length": 1, "include_tracks": true}
-> {"model": ..., "length": L, "features": [...14 element names...], "threshold": 0.5,
    "segments": [{"feature", "start", "end", "length", "score", "max_score"}],
    "tracks": {"exon": [p_0 ... p_{L-1}], ...}}

``start`` and ``end`` are 1-based and inclusive; ``tracks`` are the probability of each element at each base.
The model works on 6-mer tokens and needs a multiple of four tokens, so the sequence is padded at the end with up
to 23 "A" to a multiple of 24 bases; the padding is cut off again and reported as ``padded_nt``.
"""
import math
import os

from phonos_server import DEVICE, create_app

NAME = os.environ.get("PHONOS_SEGNT_MODEL", "segment_nt")
# The default model was trained on 3 kb windows and generalises to about 50 kb; a CPU needs far less than a GPU.
MAX_LEN = int(os.environ.get("PHONOS_SEGNT_MAX_LEN", "30000" if DEVICE == "cuda" else "12000"))
KMER = 6
TOKEN_MULTIPLE = 4  # the U-Net head down- and up-samples the token axis, so the token count must divide by 4
BLOCK = KMER * TOKEN_MULTIPLE
# Only a fallback: the checkpoint's own config.features (in this order) is used when present.
DEFAULT_FEATURES = [
    "protein_coding_gene", "lncRNA", "exon", "intron", "splice_donor", "splice_acceptor", "5UTR", "3UTR",
    "CTCF-bound", "polyA_signal", "enhancer_Tissue_specific", "enhancer_Tissue_invariant",
    "promoter_Tissue_specific", "promoter_Tissue_invariant",
]
MODEL = {}


def load():
    import torch
    from transformers import AutoModel, AutoTokenizer

    repo = f"InstaDeepAI/{NAME}"
    MODEL["tok"] = AutoTokenizer.from_pretrained(repo, trust_remote_code=True)
    model = AutoModel.from_pretrained(repo, trust_remote_code=True).eval()
    MODEL["features"] = list(getattr(model.config, "features", None) or DEFAULT_FEATURES)
    if DEVICE == "cuda":
        model = model.cuda()
    else:
        torch.set_num_threads(max(1, os.cpu_count() or 1))
    MODEL["model"] = model


def clean(seq):
    seq = "".join(str(seq or "").split()).upper().replace("U", "T")
    if not seq:
        raise ValueError("'sequence' is required.")
    if set(seq) - set("ACGT"):
        raise ValueError("The sequence must be DNA made of A, C, G and T only (N bases are not supported).")
    if len(seq) > MAX_LEN:
        raise ValueError(f"Sequence too long (max {MAX_LEN} bases on this server).")
    return seq


def number(body, key, default, lo, hi, cast=float):
    raw = body.get(key)
    if raw in (None, ""):
        return default
    try:
        value = cast(raw)
    except (TypeError, ValueError):
        raise ValueError(f"'{key}' must be a number.") from None
    if not lo <= value <= hi:
        raise ValueError(f"'{key}' must be between {lo} and {hi}.")
    return value


def flag(body, key, default):
    raw = body.get(key, default)
    if isinstance(raw, str):
        return raw.strip().lower() not in ("", "0", "false", "no", "off")
    return bool(raw)


def pad_to_block(seq):
    """Pad with "A" to a multiple of 24 bases (4 tokens of 6 bases). Returns the padded sequence and the pad size."""
    extra = (-len(seq)) % BLOCK
    return seq + "A" * extra, extra


def call_segments(probs, threshold, min_length=1):
    """Runs of consecutive positions at or above ``threshold`` for one element, as 1-based inclusive intervals."""
    out, start, total = [], None, 0.0
    for i, p in enumerate(list(probs) + [-1.0]):  # the sentinel closes a run that reaches the end
        if p >= threshold:
            if start is None:
                start, total, peak = i, 0.0, 0.0
            total += p
            peak = max(peak, p)
        elif start is not None:
            length = i - start
            if length >= min_length:
                out.append({"start": start + 1, "end": i, "length": length,
                            "score": round(total / length, 4), "max_score": round(peak, 4)})
            start = None
    return out


def to_probabilities(logits, n_features):
    """Turn the head's output of one sequence into ``[feature][position]`` probabilities of "element present".

    The head returns ``(positions, features, 2)`` (a softmax over absent / present) or ``(positions, features)``
    (one logit per element, sigmoid)."""
    import torch

    if logits.dim() == 3 and logits.shape[-1] == 2:
        probs = torch.softmax(logits.float(), dim=-1)[..., 1]
    elif logits.dim() == 2:
        probs = torch.sigmoid(logits.float())
    else:
        raise RuntimeError(f"Unexpected SegmentNT output shape {tuple(logits.shape)}.")
    if probs.shape[-1] != n_features:
        raise RuntimeError(f"SegmentNT returned {probs.shape[-1]} elements, expected {n_features}.")
    return probs.transpose(0, 1).cpu().tolist()


def build_result(seq, per_feature, features, padded, threshold, min_length, include_tracks):
    length = len(seq)
    segments, tracks = [], {}
    for name, probs in zip(features, per_feature):
        probs = probs[:length]
        if len(probs) < length:
            raise RuntimeError(f"SegmentNT returned {len(probs)} positions for {length} bases.")
        for seg in call_segments(probs, threshold, min_length):
            segments.append({"feature": name, **seg})
        if include_tracks:
            tracks[name] = [round(p, 3) for p in probs]
    segments.sort(key=lambda s: (s["start"], s["feature"]))
    out = {"model": NAME, "length": length, "padded_nt": padded, "features": list(features), "threshold": threshold,
           "min_length": min_length, "segment_count": len(segments), "segments": segments}
    if include_tracks:
        out["tracks"] = tracks
    return out


def infer(body):
    import torch

    seq = clean(body.get("sequence") if body.get("sequence") else (body.get("sequences") or [None])[0])
    threshold = number(body, "threshold", 0.5, 0.01, 0.99)
    min_length = number(body, "min_length", 1, 1, 10000, int)
    include_tracks = flag(body, "include_tracks", True)
    padded_seq, padded = pad_to_block(seq)
    model, tok, features = MODEL["model"], MODEL["tok"], MODEL["features"]
    n_tokens = len(padded_seq) // KMER
    enc = tok(padded_seq, return_tensors="pt")["input_ids"]
    if enc.shape[1] != n_tokens + 1:  # one CLS token + one per 6-mer
        raise ValueError("The sequence could not be split into 6-mers; use plain A, C, G and T.")
    mask = enc != tok.pad_token_id
    if DEVICE == "cuda":
        enc, mask = enc.cuda(), mask.cuda()
    with torch.no_grad():
        logits = model(enc, attention_mask=mask).logits[0]
    per_feature = to_probabilities(logits, len(features))
    return build_result(seq, per_feature, features, padded, threshold, min_length, include_tracks)


app = create_app("SegmentNT", "/biology/instadeep/segmentnt/segment", load, infer)
