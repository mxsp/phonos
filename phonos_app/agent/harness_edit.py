"""Turning harness lessons into a candidate system-prompt edit — proposed, never applied automatically.

This is the production half of Harness²'s task-level recursion (``google-research/harness2``,
Propose–Probe–Compose) reduced to what is safe next to a live system prompt:

* **Propose** – a model reads the lessons ledger (``agent/lessons.py``: cue / lesson / evidence /
  confidence, only lessons that repeated) and may suggest at most ``MAX_ADDITIONS`` small additions to one
  existing section of ``harness.DEFAULT_HARNESS``.  "KEEP_BASE" — no addition — is a first-class answer.
* **Probe** – every suggestion is checked mechanically before anyone sees a diff: the section must exist,
  the text must be short and imperative, it must not restate a line that is already there, and the added
  text must stay inside ``MAX_ADDED_CHARS``.  A suggestion that fails is *dropped with its reason*, never
  silently trimmed.
* **Compose** – the surviving additions are rendered as a unified diff of ``phonos_app/agent/harness.py``
  for the owner to read; applying it is a separate, deliberate step (``scripts/propose_harness.py
  --apply``), and the script keeps a backup.

Nothing here calls a model or touches disk: the functions take and return plain text, so the rules that
decide whether a prompt change is allowed are tested as code (``tests/test_harness_propose.py``).
"""

from __future__ import annotations

import ast
import difflib
import re
from dataclasses import dataclass, field

from . import limits

# Live values come from Settings → Harness → Limits (agent/limits.py); these names stay for callers that
# read them, and ``cap()`` is what the checks use.
MAX_ADDITIONS = limits.DEFAULTS["edit_max_additions"]
MAX_ADDED_CHARS = limits.DEFAULTS["edit_added_chars"]
MAX_ADDITION_CHARS = limits.DEFAULTS["edit_addition_chars"]
WRAP = 118
# The whole instruction competes with the answer for context; past this, additions are refused outright.
# DEFAULT_HARNESS was ~23.3k chars on 2026-12-13, close to Harness²'s own 24k always-on cap, so this leaves
# room for a few hundred characters of lessons and nothing more.
MAX_PROMPT_CHARS = limits.DEFAULTS["edit_prompt_chars"]

_CAP_KEYS = {"MAX_ADDITIONS": "edit_max_additions", "MAX_ADDED_CHARS": "edit_added_chars",
             "MAX_ADDITION_CHARS": "edit_addition_chars", "MAX_PROMPT_CHARS": "edit_prompt_chars"}


def cap(name: str) -> int:
    """A proposer limit: a value patched onto this module wins (tests), else the live setting."""
    value = globals()[name]
    default = limits.DEFAULTS[_CAP_KEYS[name]]
    return int(value) if value != default else limits.get(_CAP_KEYS[name])
_SECTION = re.compile(r"^## (.+)$")
_DUPLICATE_RATIO = 0.82


@dataclass
class Decision:
    section: str
    text: str
    cues: list[str] = field(default_factory=list)
    kept: bool = False
    reason: str = ""

    def row(self) -> str:
        verdict = "kept" if self.kept else "dropped"
        return f"{verdict} -> {self.section or '(no section)'} -> {self.reason}"


def _literal_range(lines: list[str], name: str = "DEFAULT_HARNESS") -> tuple[int, int]:
    """``(first_line, closing_line)`` of the module-level string literal ``name``."""
    start = next((i for i, line in enumerate(lines) if line.startswith(f"{name} = ")), 0)
    return start, _last_body_line(lines, start)


def sections(lines: list[str], start: int | None = None, end: int | None = None) -> dict[str, tuple[int, int]]:
    """Section title -> ``(heading_line, end_line)`` inside one template literal.

    Sections start with a line that is exactly ``## Title`` at column 0 (the template is one string with
    real newlines between sections) and end before the next heading or the closing ``\"\"\"``.  The range is
    limited to ``DEFAULT_HARNESS``: other constants (onboarding, page guide) have their own headings.
    """
    if start is None or end is None:
        literal_start, literal_end = _literal_range(lines)
        start = literal_start if start is None else start
        end = literal_end if end is None else end
    found: dict[str, tuple[int, int]] = {}
    starts = [(index, match.group(1).strip()) for index, line in enumerate(lines[start:end], start)
              for match in [_SECTION.match(line)] if match]
    for position, (index, title) in enumerate(starts):
        stop = starts[position + 1][0] if position + 1 < len(starts) else end
        found[title] = (index, stop)
    return found


def _last_body_line(lines: list[str], heading: int) -> int:
    for index in range(heading + 1, len(lines)):
        if lines[index].lstrip().startswith('"""'):
            return index
    return len(lines)


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(text or "").lower()).strip()


def wrap(text: str, width: int = WRAP) -> list[str]:
    """Source lines for the template literal: `` \\`` continuations, like the rest of ``harness.py``."""
    words = str(text or "").split()
    lines: list[str] = []
    current = ""
    for word in words:
        if current and len(current) + 1 + len(word) > width:
            lines.append(current)
            current = word
        else:
            current = f"{current} {word}".strip()
    if current:
        lines.append(current)
    return [line + " \\" for line in lines[:-1]] + lines[-1:] if lines else []


def _logical_lines(body: list[str]) -> list[str]:
    """Rejoin backslash-continued template lines into logical bullets/paragraphs."""
    joined: list[str] = []
    buf: list[str] = []
    for raw in body:
        stripped = raw.rstrip()
        if stripped.endswith("\\"):
            buf.append(stripped[:-1].rstrip())
        else:
            buf.append(stripped)
            line = " ".join(part.strip() for part in buf if part.strip())
            if line:
                joined.append(line)
            buf = []
    if buf:
        line = " ".join(part.strip() for part in buf if part.strip())
        if line:
            joined.append(line)
    return joined


def _unsafe_literal_text(text: str) -> str:
    """Reject strings that could break the triple-quoted Python literal in ``harness.py``."""
    if '"""' in text:
        return "contains triple quotes that would terminate the harness literal"
    if "\\" in text:
        return "contains backslash escapes that could break the harness literal"
    if text.endswith('"'):
        return "ends with a quote that could collide with the closing triple quote"
    return ""


def _near_duplicate(text: str, body: list[str]) -> bool:
    wanted = _norm(text)
    if not wanted:
        return False
    for logical in _logical_lines(body):
        cleaned = re.sub(r"^(?:[-*]|\d+\.)\s+", "", logical.strip())
        candidates = [cleaned] + [s.strip() for s in re.split(r"(?<=[.!?])\s+", cleaned) if len(s.strip()) >= 20]
        for cand in candidates:
            existing = _norm(cand)
            if not existing or len(existing) < 20:
                continue
            if difflib.SequenceMatcher(None, wanted, existing).ratio() > _DUPLICATE_RATIO:
                return True
    return False


def apply_additions(lines: list[str], additions: list[dict], *,
                    max_total: int | None = None) -> tuple[list[str], list[Decision], str]:
    """Check each suggestion and insert the survivors; returns ``(candidate_lines, decisions, notes)``."""
    if max_total is None:
        max_total = cap("MAX_ADDED_CHARS")
    max_additions, max_addition_chars = cap("MAX_ADDITIONS"), cap("MAX_ADDITION_CHARS")
    table = sections(lines)
    decisions: list[Decision] = []
    accepted: dict[str, list[str]] = {}
    budget = max_total
    body_start, body_end = _literal_range(lines)
    body = lines[body_start:body_end]
    for item in additions or []:
        if not isinstance(item, dict):
            continue
        section = str(item.get("section") or "").strip()
        text = " ".join(str(item.get("text") or "").split())
        cues = [str(cue)[:200] for cue in (item.get("cues") or []) if str(cue).strip()][:4]
        decision = Decision(section, text, cues)
        decisions.append(decision)
        if sum(1 for other in decisions if other.kept) >= max_additions:
            decision.reason = f"more than {max_additions} additions accepted"
            continue
        if not section or section not in table:
            decision.reason = "no such section in the harness prompt"
            continue
        if not text or len(text) < 20:
            decision.reason = "the addition is empty or too vague to change behaviour"
            continue
        unsafe = _unsafe_literal_text(text)
        if unsafe:
            decision.reason = unsafe
            continue
        if len(text) > max_addition_chars:
            decision.reason = f"longer than {max_addition_chars} chars; shorten it to one rule"
            continue
        if len(text) > budget:
            decision.reason = f"the added text would exceed {max_total} chars"
            continue
        if _near_duplicate(text, body):
            decision.reason = "restates a rule that is already in the prompt"
            continue
        if any(_norm(text)[:60] == _norm(other)[:60] for group in accepted.values() for other in group):
            decision.reason = "duplicate of another proposed addition"
            continue
        decision.kept = True
        decision.reason = f"backed by {len(cues)} lesson cue(s)" if cues else "no cue given (weak evidence)"
        accepted.setdefault(section, []).append(text)
        budget -= len(text)
    candidate = list(lines)
    # Insert from the bottom up so earlier line numbers stay valid.
    for section, texts in sorted(accepted.items(), key=lambda pair: table[pair[0]][0], reverse=True):
        end = table[section][1]
        insert_at = end
        while insert_at > table[section][0] + 1 and not candidate[insert_at - 1].strip():
            insert_at -= 1  # keep the blank line before the next heading
        block: list[str] = []
        for text in texts:
            block.extend(wrap(f"- {text}"))
        candidate[insert_at:insert_at] = block
    notes = ""
    cand_start, cand_end = _literal_range(candidate)
    literal = "\n".join(candidate[cand_start:cand_end])
    if not any(decision.kept for decision in decisions):
        notes = "KEEP_BASE: no suggestion passed the checks, so the prompt stays as it is."
    elif len(literal) > cap("MAX_PROMPT_CHARS"):
        for decision in decisions:
            if decision.kept:
                decision.kept, decision.reason = False, "the resulting prompt exceeds the length cap"
        candidate, notes = list(lines), "KEEP_BASE: the candidate prompt would be over the length cap."
    else:
        # Belt-and-suspenders: if original lines parsed as Python, ensure candidate still parses cleanly.
        orig_valid = True
        try:
            ast.parse("\n".join(lines))
        except SyntaxError:
            orig_valid = False
        if orig_valid:
            try:
                ast.parse("\n".join(candidate))
            except SyntaxError as exc:
                for decision in decisions:
                    if decision.kept:
                        decision.kept, decision.reason = False, f"candidate failed syntax check: {exc.msg}"
                candidate, notes = list(lines), "KEEP_BASE: the candidate prompt failed Python syntax verification."
    return candidate, decisions, notes


def render_diff(lines: list[str], candidate: list[str], *, path: str = "phonos_app/agent/harness.py") -> str:
    """A unified diff the owner can read, or apply with ``git apply``/``patch``."""
    left = [line + "\n" for line in lines]
    right = [line + "\n" for line in candidate]
    return "".join(difflib.unified_diff(left, right, fromfile=f"a/{path}", tofile=f"b/{path}", n=3))


def rank_variants(lines: list[str], additions: list[dict], lessons: list[dict]) -> list[dict]:
    """Compare bounded subsets against the unchanged prompt, without another model call.

    Coverage is a proxy for relevance, not a measurement of answer quality. Count a
    lesson once regardless of how many proposed sentences cite it.
    """
    from itertools import combinations

    weights = {}
    for row in lessons:
        cue = _norm(row.get("cue") or "")
        if cue:
            confidence = {"high": 3, "medium": 2}.get(row.get("confidence"), 1)
            weights[cue] = max(weights.get(cue, 0), confidence * min(10, max(1, int(row.get("hits") or 1))))
    variants = [{"indices": (), "score": 0, "added_chars": 0}]
    supported = {}
    for index, item in enumerate(additions[:max(5, cap("MAX_ADDITIONS"))]):
        if not isinstance(item, dict) or not isinstance(item.get("cues"), list):
            continue
        cues = {_norm(cue) for cue in item["cues"] if isinstance(cue, str)}
        if cues and len(item["cues"]) <= 4 and cues <= weights.keys():
            supported[index] = cues
    for size in range(1, min(cap("MAX_ADDITIONS"), 6) + 1):
        for indices in combinations(supported, size):
            candidate, decisions, _ = apply_additions(lines, [additions[i] for i in indices])
            if not all(d.kept for d in decisions):
                continue
            covered = set().union(*(supported[i] for i in indices))
            variants.append({"indices": indices, "score": sum(weights[c] for c in covered),
                             "added_chars": len("\n".join(candidate)) - len("\n".join(lines))})
    return sorted(variants, key=lambda v: (-v["score"], v["added_chars"], v["indices"]))
