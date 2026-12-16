"""Arc Evo 2 (ArcInstitute/evo2) behind the NVIDIA Evo 2 API shape.

Supports evo2_1b_base, evo2_7b (default), and evo2_40b via PHONOS_EVO2_MODEL.
Uses the 7B model by default: it needs no Transformer Engine / FP8 hardware
(evo2_40b requires FP8-capable / multi-GPU hardware such as H100).

Per-token sampled probabilities are not part of ``generate()``'s return value, so the server computes them
itself: one extra forward pass over prompt+generated and a softmax gives the probability the model assigned to
each generated base. That is what the NVIDIA Evo 2 API calls ``sampled_probs``, and it is what the job view
turns into the per-base confidence heat map and the average/min/max confidence. If the pass fails (no model
handle, too long, version mismatch) the list stays empty and the job still succeeds — a missing confidence
score must never cost a run.
"""
import os
import time

from phonos_server import create_app

MODEL_NAME = os.environ.get("PHONOS_EVO2_MODEL", "evo2_7b")
MODEL = {}
# One forward pass over prompt+generated; longer requests skip the confidence pass rather than risk an OOM.
CONFIDENCE_MAX_TOKENS = int(os.environ.get("PHONOS_EVO2_CONFIDENCE_MAX_TOKENS", "4096"))


def load():
    from evo2 import Evo2

    MODEL["model"] = Evo2(MODEL_NAME)


def sampled_probabilities(model, prompt: str, generated: str):
    """Per-base probability of each generated base, in generated order (``[]`` when it cannot be computed)."""
    try:
        import torch

        tok = getattr(model, "tokenizer", None)
        net = getattr(model, "model", None)
        prompt = (prompt or "").upper()
        generated = (generated or "").upper()
        if tok is None or net is None or not generated:
            return []
        full = generated if generated.startswith(prompt) and len(generated) > len(prompt) else prompt + generated
        ids = list(tok.tokenize(full))
        if len(ids) < 2 or len(ids) > CONFIDENCE_MAX_TOKENS:
            return []
        device = next(net.parameters()).device
        with torch.no_grad():
            logits, _ = model.forward(torch.tensor([ids], dtype=torch.long, device=device))
            probs = torch.softmax(logits[0].float(), dim=-1)
        # Token i is predicted from position i-1; report only the generated part (the prompt is given).
        prompt_ids = list(tok.tokenize(prompt)) if prompt else []
        first = len(prompt_ids)
        out = [float(probs[i - 1, ids[i]]) for i in range(max(1, first), len(ids))]
        return [round(max(0.0, min(1.0, p)), 6) for p in out]
    except Exception:
        return []


def _flag(val, default=False):
    if val is None or val == "":
        return default
    if isinstance(val, bool):
        return val
    s = str(val).strip().lower()
    if s in ("1", "true", "yes", "on"):
        return True
    if s in ("0", "false", "no", "off"):
        return False
    return bool(val)


def infer(body):
    seq = "".join(str(body.get("sequence") or "").split()).upper()
    if not seq or set(seq) - set("ACGTUN"):
        raise ValueError("'sequence' must be a DNA/RNA sequence.")
    n_tokens = max(1, min(int(float(body.get("num_tokens") or 100)), 4096))
    temperature = body.get("temperature")
    temperature = 0.7 if temperature in (None, "") else max(0.01, float(temperature))
    raw_top_k = body.get("top_k")
    top_k = 3 if raw_top_k in (None, "") else max(0, int(float(raw_top_k)))
    kwargs = {"prompt_seqs": [seq], "n_tokens": n_tokens, "temperature": temperature}
    if top_k > 0:
        kwargs["top_k"] = top_k
    if body.get("top_p") not in (None, "", 0, 0.0, "0", "0.0"):
        kwargs["top_p"] = float(body["top_p"])
    seed = body.get("random_seed")
    if seed not in (None, "", "null"):
        import torch

        torch.manual_seed(min(max(0, int(seed)), 4294967295))
    started = time.time()
    output = MODEL["model"].generate(**kwargs)
    elapsed_ms = int((time.time() - started) * 1000)
    generated_seq = output.sequences[0]
    probs = sampled_probabilities(MODEL["model"], seq, generated_seq) if _flag(body.get("enable_sampled_probs")) else []
    resp = {"sequence": generated_seq, "sampled_probs": probs, "elapsed_ms": elapsed_ms}
    if _flag(body.get("enable_elapsed_ms_per_token")):
        n_gen = max(1, len(generated_seq))
        resp["elapsed_ms_per_token"] = [round(elapsed_ms / n_gen, 3)] * n_gen
    if _flag(body.get("enable_logits")):
        resp["logits"] = []
    return resp


app = create_app("Evo 2", "/biology/arc/evo2-40b/generate", load, infer)
