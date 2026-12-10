"""Arc Evo 2 (ArcInstitute/evo2) behind the NVIDIA Evo 2 API shape.

Supports evo2_1b_base, evo2_7b (default), and evo2_40b via PHONOS_EVO2_MODEL.
Uses the 7B model by default: it needs no Transformer Engine / FP8 hardware
(evo2_40b requires FP8-capable / multi-GPU hardware such as H100).
Per-token sampled probabilities are not exposed by the documented local API,
so ``sampled_probs`` is returned empty.
"""
import os
import time

from phonos_server import create_app

MODEL_NAME = os.environ.get("PHONOS_EVO2_MODEL", "evo2_7b")
MODEL = {}


def load():
    from evo2 import Evo2

    MODEL["model"] = Evo2(MODEL_NAME)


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
    resp = {"sequence": generated_seq, "sampled_probs": [], "elapsed_ms": elapsed_ms}
    if body.get("enable_elapsed_ms_per_token"):
        n_gen = max(1, len(generated_seq))
        resp["elapsed_ms_per_token"] = [round(elapsed_ms / n_gen, 3)] * n_gen
    if body.get("enable_logits"):
        resp["logits"] = []
    return resp


app = create_app("Evo 2", "/biology/arc/evo2-40b/generate", load, infer)
