"""Editable harness limits: time budgets, step budgets and character caps for Pandora.

Everything that used to be a hard-coded constant in ``subagents`` / ``teams`` / ``lessons`` /
``harness_edit`` and that an operator may reasonably want to tune lives here, stored as one JSON
settings row (``harness_limits``) and edited under Settings → Harness → Limits & time budgets.

Values are read at call time through :func:`get`, from a process-wide snapshot that
:func:`refresh` replaces whenever the settings are read (``settings.read_settings``) or saved, so a
change applies to the next turn in every worker without a restart.

Time awareness (:func:`clock_note`, :func:`wrap_up_due`): a helper is told its wall-clock budget in
its system prompt, gets a ``[harness] clock`` note as it crosses 50 % / 75 % of the budget, and is
switched to its final, tool-free answer step once less than ``wrap_up_reserve_s`` (or 10 %) is
left — so it writes an answer instead of being killed with "timed out".
"""

from __future__ import annotations

import json
import threading
import time

# key: (default, low, high, label, help)
SPEC: dict[str, tuple[int, int, int, str, str]] = {
    # Subagents (Tier 2 / delegate_task / delegate_parallel)
    "sub_timeout_s": (1800, 60, 14400, "Subagent time budget (s)",
                      "Wall-clock budget of one helper. It is told the budget and wraps up before it runs out."),
    "sub_llm_timeout_s": (300, 30, 1800, "Subagent model request timeout (s)",
                          "Read timeout of one model call by a helper (thinking models need more)."),
    "sub_max_steps": (12, 1, 200, "Subagent steps", "Tool steps of one helper (interactive / semi mode)."),
    "sub_max_steps_baller": (24, 1, 300, "Subagent steps (Baller)", "Tool steps of one helper in Baller mode."),
    "sub_max_parallel": (4, 1, 16, "Parallel subagents", "Helpers per delegate_parallel batch."),
    "sub_max_parallel_baller": (8, 1, 32, "Parallel subagents (Baller)", "Helpers per batch in Baller mode."),
    "sub_context_chars": (200_000, 20_000, 2_000_000, "Subagent context (chars)",
                          "Context window budget of one helper before its history is compacted."),
    "sub_brief_chars": (12_000, 1_000, 200_000, "Context handed to a subagent (chars)",
                        "How much of the orchestrator's context text a helper receives."),
    "sub_answer_chars": (16_000, 2_000, 200_000, "Subagent answer (chars)",
                         "Longest helper answer kept for the orchestrator."),
    # Team Leads (Tier 1)
    "lead_timeout_s": (2700, 120, 21600, "Team Lead time budget (s)",
                       "Wall-clock budget of one Team Lead (it waits on its own subagents and jobs)."),
    "lead_llm_timeout_s": (300, 30, 1800, "Team Lead model request timeout (s)",
                           "Read timeout of one model call by a Team Lead."),
    "lead_max_steps": (18, 2, 300, "Team Lead steps", "Tool steps of one Team Lead (interactive / semi)."),
    "lead_max_steps_baller": (26, 2, 400, "Team Lead steps (Baller)", "Tool steps of one Team Lead in Baller mode."),
    "lead_context_chars": (240_000, 20_000, 2_000_000, "Team Lead context (chars)",
                           "Context window budget of one Team Lead before compaction."),
    # Orchestrator (the main turn)
    "turn_time_budget_s": (0, 0, 86_400, "Turn time budget (s, 0 = none)",
                           "Soft wall-clock budget of one orchestrator turn: shown as a live clock in the "
                           "prompt and as wrap-up notes; 0 shows only the elapsed time."),
    # Time awareness
    "wrap_up_reserve_s": (90, 10, 1800, "Wrap-up reserve (s)",
                          "Time kept for the final answer: with less left, a helper gets its last, "
                          "tool-free step (at least 10 % of its budget is reserved)."),
    # Prompt sizes
    "harness_prompt_chars": (200_000, 4_000, 1_000_000, "Harness prompt (chars)",
                             "Longest custom harness instruction accepted in Settings."),
    "operator_prompt_chars": (32_000, 1_000, 400_000, "Operator instruction (chars)",
                              "Longest operator instruction accepted and injected into the prompt."),
    "message_chars": (200_000, 4_000, 2_000_000, "Chat message (chars)",
                      "Longest single user message Pandora accepts."),
    # Harness² ledger and proposer
    "lessons_in_prompt": (8, 0, 50, "Lessons in the prompt", "Most lessons injected per turn (0 = none)."),
    "lessons_chars": (2_400, 200, 40_000, "Lessons block (chars)", "Character cap of the injected lessons block."),
    "edit_max_additions": (5, 1, 20, "Proposer: additions", "Most additions the Harness² proposer may compose."),
    "edit_addition_chars": (600, 40, 4_000, "Proposer: chars per addition", "Longest single proposed rule."),
    "edit_added_chars": (3_000, 200, 40_000, "Proposer: total added chars", "Total length of accepted additions."),
    "edit_prompt_chars": (200_000, 10_000, 1_000_000, "Proposer: prompt cap (chars)",
                          "Longest prompt the proposer may produce."),
}

HARD_GRACE_S = 60  # a helper's last answer step may overrun its budget by this much before it is cut off

DEFAULTS: dict[str, int] = {key: spec[0] for key, spec in SPEC.items()}

_LOCK = threading.Lock()
_current: dict[str, int] = dict(DEFAULTS)


class LimitError(ValueError):
    pass


def _coerce(key: str, value) -> int:
    default, low, high, label, _help = SPEC[key]
    try:
        number = int(float(str(value).replace(",", "").replace("_", "").strip()))
    except (TypeError, ValueError) as exc:
        raise LimitError(f"{label} must be a whole number.") from exc
    if not low <= number <= high:
        raise LimitError(f"{label} must be between {low:,} and {high:,}.")
    return number


def parse(raw) -> dict[str, int]:
    """Stored JSON (or a dict) → a complete limits dict; bad or unknown entries fall back to defaults."""
    data = raw
    if isinstance(raw, str):
        try:
            data = json.loads(raw) if raw.strip() else {}
        except ValueError:
            data = {}
    out = dict(DEFAULTS)
    if isinstance(data, dict):
        for key, value in data.items():
            if key in SPEC:
                try:
                    out[key] = _coerce(key, value)
                except LimitError:
                    pass
    return out


def clean(payload) -> dict[str, int]:
    """Validate an edit from the settings UI; returns only the keys that differ from the defaults."""
    if not isinstance(payload, dict):
        raise LimitError("harness_limits must be an object.")
    out: dict[str, int] = {}
    for key, value in payload.items():
        if key not in SPEC:
            continue
        if value in (None, ""):
            continue
        number = _coerce(key, value)
        if number != DEFAULTS[key]:
            out[key] = number
    return out


def refresh(values) -> dict[str, int]:
    """Replace the process snapshot (called on every settings read and save)."""
    full = parse(values)
    with _LOCK:
        _current.clear()
        _current.update(full)
    return full


def snapshot() -> dict[str, int]:
    with _LOCK:
        return dict(_current)


def get(key: str) -> int:
    with _LOCK:
        return int(_current.get(key, DEFAULTS[key]))


def spec_public() -> list[dict]:
    return [{"key": key, "default": d, "min": lo, "max": hi, "label": label, "help": help_}
            for key, (d, lo, hi, label, help_) in SPEC.items()]


# ---------------------------------------------------------------------------
# time awareness
# ---------------------------------------------------------------------------
def fmt_duration(seconds: float) -> str:
    seconds = max(0, int(round(seconds)))
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours}h{minutes:02d}m"
    if minutes:
        return f"{minutes}m{secs:02d}s"
    return f"{secs}s"


def reserve(budget_s: float) -> float:
    """Seconds kept back for the final answer of a run with this budget."""
    if budget_s <= 0:
        return 0.0
    return min(budget_s * 0.5, max(float(get("wrap_up_reserve_s")), budget_s * 0.10))


def grace(budget_s: float) -> float:
    """How long past its budget a run may go to finish its last answer step."""
    return min(float(HARD_GRACE_S), max(0.0, float(budget_s)) * 0.25)


def budget_line(budget_s: float, *, who: str = "you") -> str:
    """One sentence for a system prompt: the budget and how the harness enforces it."""
    if budget_s <= 0:
        return ""
    return (f"Time budget: {who} have {fmt_duration(budget_s)} of wall-clock time for this task (model calls and "
            "tool runs both count). The harness posts `[harness] clock` notes with the time left; when less than "
            f"{fmt_duration(reserve(budget_s))} remains you get one last step without tools to write your answer. "
            "Plan for it: start with the most informative calls, batch independent ones, and do not start a long "
            "tool run you cannot finish — report a partial, honest answer instead of running out of time.")


class Clock:
    """Wall-clock tracker for one run: threshold notes and the wrap-up switch."""

    def __init__(self, budget_s: float, *, started: float | None = None):
        self.budget_s = float(budget_s or 0)
        self.started = time.monotonic() if started is None else started
        self._sent: set[int] = set()

    def elapsed(self) -> float:
        return time.monotonic() - self.started

    def remaining(self) -> float:
        return self.budget_s - self.elapsed() if self.budget_s > 0 else float("inf")

    def expired(self) -> bool:
        return self.budget_s > 0 and self.elapsed() >= self.budget_s

    def hard_expired(self) -> bool:
        """Budget plus a grace period, so the final answer step started in time can still finish."""
        return self.budget_s > 0 and self.elapsed() >= self.budget_s + grace(self.budget_s)

    def wrap_up_due(self) -> bool:
        return self.budget_s > 0 and self.remaining() <= reserve(self.budget_s)

    def status(self) -> str:
        if self.budget_s <= 0:
            return f"{fmt_duration(self.elapsed())} elapsed"
        return (f"{fmt_duration(self.elapsed())} elapsed of {fmt_duration(self.budget_s)}, "
                f"~{fmt_duration(max(0.0, self.remaining()))} left")

    def note(self) -> str:
        """A ``[harness] clock`` message the first time 50 % / 75 % of the budget is crossed, else ''."""
        if self.budget_s <= 0:
            return ""
        frac = self.elapsed() / self.budget_s
        for mark, advice in ((75, "Converge now: finish the call in flight, skip nice-to-have checks and start "
                                  "writing the answer soon."),
                             (50, "Half the time is gone: prioritise what the brief needs most.")):
            if frac * 100 >= mark:
                if mark in self._sent:
                    return ""
                self._sent.update(m for m in (50, 75) if m <= mark)
                return f"[harness] clock: {self.status()}. {advice}"
        return ""
