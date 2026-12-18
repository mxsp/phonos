"""Open language models offered in Model Library -> Ollama.

Download sizes are estimates in decimal GB and vary by tag and quantization. ``tools``: the model can call tools, which Pandora needs.
Any other model can be pulled by name; this list is only the short way.
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

APACHE, MIT = "Apache-2.0", "MIT"
_LLAMA = {"license": "Llama Community License", "terms": "https://www.llama.com/license/"}
_GEMMA = {"license": "Gemma Terms of Use", "terms": "https://ai.google.dev/gemma/terms"}
_HAIDEF = {"license": "Health AI Developer Foundations terms",
           "terms": "https://developers.google.com/health-ai-developer-foundations/terms"}

# name, label, parameters, download GB, licence, tools, what it is good for
_ROWS = [
    ("qwen3:0.6b", "Qwen3 0.6B", "0.6B", 0.52, APACHE, True, "Smallest useful model: short answers on almost any machine."),
    ("qwen3:1.7b", "Qwen3 1.7B", "1.7B", 1.36, APACHE, True, "Fast on a CPU, for simple questions and summaries."),
    ("qwen3:4b", "Qwen3 4B", "4B", 2.50, APACHE, True, "Good balance on a machine without a GPU."),
    ("llama3.2:3b", "Llama 3.2 3B", "3B", 2.02, _LLAMA, True, "Compact general model by Meta."),
    ("phi4-mini:3.8b", "Phi-4 mini", "3.8B", 2.49, MIT, True, "Strong at reasoning and maths for its size."),
    ("granite4:3b", "Granite 4 3B", "3B", 2.10, APACHE, True, "IBM model made for tool calling and documents."),
    ("ministral-3:3b", "Ministral 3 3B", "3B", 2.95, APACHE, True, "Small multilingual model by Mistral, also reads images."),
    ("gemma3:4b", "Gemma 3 4B", "4B", 3.35, _GEMMA, False, "Good writing in many languages, also reads images."),
    ("medgemma:4b", "MedGemma 4B", "4B", 3.34, _HAIDEF, False, "Tuned on medical text and images. For research, not for diagnosis."),
    ("qwen3.5:4b", "Qwen3.5 4B", "4B", 3.32, APACHE, True, "Newer Qwen generation, also reads images."),
    ("gemma4:e4b", "Gemma 4 E4B", "E4B", 6.58, APACHE, True, "Efficient current Gemma, also reads images."),
    ("qwen3:8b", "Qwen3 8B", "8B", 5.23, APACHE, True, "Solid all-rounder; a good first model for Pandora with a GPU."),
    ("qwen3.5:9b", "Qwen3.5 9B", "9B", 6.55, APACHE, True, "Stronger reasoning and tool use at moderate size."),
    ("ministral-3:8b", "Ministral 3 8B", "8B", 6.02, APACHE, True, "Multilingual, reliable tool calls."),
    ("qwen2.5-coder:7b", "Qwen2.5 Coder 7B", "7B", 4.68, APACHE, True, "Writes and explains code."),
    ("deepseek-r1:8b", "DeepSeek-R1 8B", "8B", 5.23, MIT, False, "Thinks step by step before it answers."),
    ("qwen3:14b", "Qwen3 14B", "14B", 9.3, APACHE, True, "Mid-size reasoning and tool use for reviewing evidence."),
    ("gpt-oss:20b", "gpt-oss 20B", "20B", 13.79, APACHE, True, "Open model by OpenAI with good tool use; wants a 16 GB GPU."),
    ("mistral-small3.2:24b", "Mistral Small 3.2", "24B", 15.18, APACHE, True, "Strong general model, also reads images."),
    ("qwen3.5:27b", "Qwen3.5 27B", "27B", 17.48, APACHE, True, "High quality on a 24 GB GPU."),
    ("medgemma:27b", "MedGemma 27B", "27B", 17.40, _HAIDEF, False, "Large medical text model. For research, not for diagnosis."),
    ("qwen3-coder:30b", "Qwen3 Coder 30B", "30B", 19.0, APACHE, True, "Code review, debugging and multi-file edits with tools."),
    ("qwen3:32b", "Qwen3 32B", "32B", 20.20, APACHE, True, "High quality reasoning and tool use on a 24 GB GPU."),
    ("gpt-oss:120b", "gpt-oss 120B", "120B", 65.37, APACHE, True, "For servers with 80 GB of GPU memory or more."),
]


def _row(r) -> Dict[str, Any]:
    name, label, params, size, licence, tools, about = r
    special = licence if isinstance(licence, dict) else None
    return {"name": name, "label": label, "params": params, "size_bytes": int(size * 1e9), "tools": tools, "about": about,
            "license": special["license"] if special else licence,
            "terms_url": special["terms"] if special else "", "requires_acceptance": bool(special),
            "page": "https://ollama.com/library/" + name.split(":")[0]}


CATALOG: List[Dict[str, Any]] = [_row(r) for r in _ROWS]
BY_NAME = {m["name"]: m for m in CATALOG}

_PART = r"[A-Za-z0-9](?:[A-Za-z0-9._-]{0,95})"
_NAME_RE = re.compile(rf"^(?:(?P<host>hf\.co|huggingface\.co)/)?(?P<path>{_PART}(?:/{_PART}){{0,1}})(?::(?P<tag>[A-Za-z0-9_][A-Za-z0-9._-]{{0,127}}))?$")


def clean_name(value: Any) -> str:
    """A model name Phonos will hand to Ollama: the Ollama library or Hugging Face, nothing else.

    Other registries are refused (a typed address would make the server call any host), and so are
    Ollama's ``cloud`` tags, which run on somebody else's computer.
    """
    text = str(value or "").strip()
    for prefix in ("https://ollama.com/library/", "https://ollama.com/", "ollama run ", "ollama pull ", "https://"):
        if text.startswith(prefix):
            text = text[len(prefix):]
    m = _NAME_RE.match(text)
    if not m or ".." in text:
        raise ValueError("Use a name from ollama.com (qwen3:4b, user/model) or a GGUF repository (hf.co/user/model:Q4_K_M).")
    path, tag = m.group("path"), m.group("tag") or "latest"
    if m.group("host") and "/" not in path:
        raise ValueError("Hugging Face models need the form hf.co/user/model.")
    if not m.group("host") and "." in path.split("/")[0] and "/" in path:
        raise ValueError("Only the Ollama library and Hugging Face are supported, not other registries.")
    if tag.lower() == "cloud" or tag.lower().endswith("-cloud"):
        raise ValueError("That is an Ollama cloud model: it does not run on this server. Choose a local tag.")
    return f"{'hf.co/' if m.group('host') else ''}{path}:{tag}"


def entry(name: str) -> Optional[Dict[str, Any]]:
    return BY_NAME.get(name)


def license_record(name: str) -> Dict[str, Any]:
    """The catalog entry in the shape ``model_licenses.require_acceptance`` expects."""
    m = entry(name) or {}
    return {"id": f"ollama:{name}", "name": m.get("label") or name, "license": m.get("license") or "see the model page",
            "terms_url": m.get("terms_url") or "", "requires_acceptance": bool(m.get("requires_acceptance"))}


# --------------------------------------------------------------------------- does it fit?
def need_bytes(size_bytes: int, context: int) -> int:
    """Memory a model takes while it answers: its weights, the context cache and Ollama itself (rough)."""
    cache = size_bytes * 0.10 * (max(2048, int(context or 0)) / 8192) ** 0.8
    return int(size_bytes * 1.08 + cache + 0.5 * 1024 ** 3)


def fit(size_bytes: int, context: int, limit_bytes: int, cap_bytes: int, vram_bytes: int = 0) -> Dict[str, str]:
    """``{level: good|slow|tight|no, reason}`` for a container limit and what the host could give at most."""
    need = need_bytes(size_bytes, context)
    text = f"Needs about {need / 1024 ** 3:.1f} GB"
    if vram_bytes and need <= vram_bytes:
        return {"level": "good", "reason": f"{text}; fits into the GPU's {vram_bytes / 1024 ** 3:.0f} GB."}
    if not cap_bytes:
        return {"level": "slow", "reason": f"{text} of memory."}
    if need > cap_bytes:
        return {"level": "no", "reason": f"{text} of memory; Phonos can give models at most {cap_bytes / 1024 ** 3:.1f} GB here."}
    if limit_bytes and need > limit_bytes:
        return {"level": "tight", "reason": f"{text} of memory, more than Ollama's limit of {limit_bytes / 1024 ** 3:.0f} GB. "
                                           "Raise the limit in the engine settings."}
    if vram_bytes:
        return {"level": "slow", "reason": f"{text}; larger than the GPU memory, so part of it runs on the CPU."}
    if size_bytes <= 2.6e9:
        return {"level": "good", "reason": f"{text} of memory. Runs on the CPU at a usable speed."}
    return {"level": "slow", "reason": f"{text} of memory. Runs on the CPU, slowly."}
