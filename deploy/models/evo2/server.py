"""Evo 2 (ArcInstitute/evo2) behind the NVIDIA Evo 2 API shape.

Uses the 7B model by default: it needs no Transformer Engine / FP8 hardware.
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
    kwargs = {"prompt_seqs": [seq], "n_tokens": n_tokens, "temperature": temperature,
              "top_k": max(1, int(float(body.get("top_k") or 3)))}
    if body.get("top_p"):
        kwargs["top_p"] = float(body["top_p"])
    seed = body.get("random_seed")
    if seed not in (None, "", "null"):
        import torch

        torch.manual_seed(min(max(0, int(seed)), 4294967295))
    started = time.time()
    output = MODEL["model"].generate(**kwargs)
    return {"sequence": output.sequences[0], "sampled_probs": [], "elapsed_ms": int((time.time() - started) * 1000)}


app = create_app("Evo 2", "/biology/arc/evo2-40b/generate", load, infer)
