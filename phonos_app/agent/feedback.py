"""System feedback for long agent turns: notice when work goes wrong and say so.

The runner feeds every tool call of a turn into a :class:`TurnMonitor`.  After
each step the monitor returns short :class:`Note` objects that the runner sends
to the model as one ``[harness]`` message (and to the browser as a
``harness_feedback`` event).  Notes are advice; the only hard block stays in the
runner (an identical call that already failed twice).

Detectors:

* ``error_streak``   – three or more failed calls in a row, whatever the tool,
* ``tool_failing``   – one tool failed three times with different arguments,
* ``repeat``         – the same call returned the very same result again,
* ``no_progress``    – the last three steps produced nothing new,
* ``budget``         – two tool steps are left before the step limit,
* ``context``        – the turn uses three quarters of the context budget,
* ``plan_stale``     – a plan has open steps but was not updated for six steps,
* ``job_wait``       – the same job was waited on twice and is still running,
* ``delegate``       – six or more research reads over three or more steps and
  no subagent yet: suggest ``delegate_parallel`` (once per turn).

Each kind is reported at most once every ``COOLDOWN`` steps so the notes stay
rare enough to be read.  Everything is plain state: no threads, no I/O, so the
monitor is easy to test with tables of calls.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field

COOLDOWN = 3
STREAK = 3
NO_PROGRESS_STEPS = 3
PLAN_STALE_STEPS = 6
CONTEXT_WARN = 0.75
# Serial research reads (literature, databases, web, sequence/structure analysis) before the monitor
# suggests handing the remaining independent strands to subagents.
DELEGATE_AFTER_CALLS = 6
DELEGATE_AFTER_STEPS = 3
DELEGABLE_CATEGORIES = {"Science", "Web", "Databases", "Literature", "Bio"}
DELEGATE_TOOLS = {"delegate_task", "delegate_parallel", "spawn_team_lead", "spawn_team_parallel", "message_team_lead", "spawn_subgoals"}
DISCOVERY_GATE_TOOLS = {"discovery_validation"}

# Error categories the runner attaches to failed tool results, with the hint
# the model gets alongside the error.
ERROR_HINTS = {
    "invalid_args": "Fix the arguments (see the error) and call again.",
    "truncated": "Your call was cut off at the output token limit. Send smaller arguments: split large "
                 "content into several calls (e.g. ws_write a first part, then ws_edit/append the rest).",
    "unknown_tool": "Use one of the offered tools; tool_search can find and load more.",
    "blocked_repeat": "Change the approach or explain the problem to the user; do not repeat this call.",
    "denied": "The user said no. Do not retry and do not work around it with another tool; ask what to do.",
    "approval_timeout": "Nobody approved the action in time. Ask the user before trying again.",
    "tool_crash": "This is a Phonos fault, not your input. Retry at most once, then report it to the user.",
    "not_found": "Check the id or name (list or search first) instead of guessing another one.",
    "permission": "The user lacks access for this. Do not try other ways around the check; tell the user.",
    "timeout": "It took too long. Narrow the request, or tell the user it is still running.",
    "unavailable": "This feature is not available here. Tell the user what is missing and offer an alternative.",
    "rate_limit": "Respect Retry-After. Work on an independent step until the provider is available.",
    "resource": "Check memory or disk pressure. Reduce the workload before any retry.",
    "dependency": "Check the selected runtime and its installed dependencies before retrying.",
    "execution": "Inspect the final diagnostic, fix the cause, then run a focused check before claiming success.",
    "interrupted": "Completion is unknown. Check for partial changes before retrying any action.",
    "tool_error": "Read the error, adjust once, or explain the problem to the user.",
}

# Tools whose repeated identical results are expected (polling, live status).
POLLING_TOOLS = {
    "wait_for_job", "get_job", "get_job_logs", "get_job_queue", "get_job_timeline", "get_model_runtime",
    "job_scores", "platform_status", "get_page_context", "get_viewer_context", "browser_snapshot", "browser_screenshot",
}


def classify_error(message: str) -> str:
    """A coarse category for a tool error message (used when the tool did not set one)."""
    text = (message or "").lower()
    if "rate limit" in text or "too many requests" in text or "http 429" in text:
        return "rate_limit"
    if any(s in text for s in ("out of memory", "memoryerror", "no space left", "disk full")):
        return "resource"
    if "modulenotfounderror" in text or "no module named" in text or "command not found" in text:
        return "dependency"
    if any(s in text for s in ("permission", "access denied", "not have access", "not allowed",
                               "forbidden", "read-only", "administrators only")):
        return "permission"
    if "not found" in text or "no such" in text or "does not exist" in text or "unknown " in text:
        return "not_found"
    if "timed out" in text or "timeout" in text or "took too long" in text:
        return "timeout"
    if "not available" in text or "switched off" in text or "disabled" in text or "not configured" in text:
        return "unavailable"
    return "tool_error"


def annotate_error(result: dict, kind: str = "") -> dict:
    """Add ``error_kind`` and ``hint`` to a failed tool result (in place) and return it."""
    if not isinstance(result, dict) or result.get("ok", True):
        return result
    kind = kind or str(result.get("error_kind") or "") or classify_error(str(result.get("error") or ""))
    if result.get("stopped"):
        kind = "interrupted"
    elif result.get("timed_out"):
        kind = "timeout"
    if result.get("denied"):
        kind = "denied"
    result["error_kind"] = kind
    result.setdefault("hint", ERROR_HINTS.get(kind, ERROR_HINTS["tool_error"]))
    return result


def result_refs(result: dict) -> dict:
    """Small scalar handles only. Arbitrary output stays in the original tool message."""
    refs = {}
    for key in ("artifact_uid", "file_id", "job_id", "pmid", "doi", "exit_code"):
        value = result.get(key)
        if type(value) in (str, int) and re.fullmatch(r"[a-zA-Z0-9._:/-]{1,96}", str(value)):
            refs[key] = value
    return refs


def result_hash(result) -> str:
    try:
        text = json.dumps(result, sort_keys=True, default=str, ensure_ascii=False)
    except (TypeError, ValueError):
        text = str(result)
    return hashlib.sha1(text.encode("utf-8", "replace")).hexdigest()[:16]


@dataclass
class Note:
    kind: str
    severity: str  # info | warn
    text: str

    def as_dict(self) -> dict:
        return {"kind": self.kind, "severity": self.severity, "text": self.text}


def _job_progress_info(result: dict) -> tuple[bool, bool, str]:
    """Inspect a ``wait_for_job`` result: ``(is_gpu_boot, has_progress, fingerprint)``."""
    progress = result.get("progress") if isinstance(result.get("progress"), dict) else {}
    message = str(result.get("message") or "")
    status = str(result.get("status") or "")
    label = str(progress.get("label") or "")
    stage = str(progress.get("stage") or "").lower()
    kind = str(progress.get("kind") or "").lower()
    msg_low = message.lower()
    is_gpu_boot = bool(
        kind == "gpu"
        or stage in ("booting", "provisioning", "starting", "cold_start", "queued")
        or "gpu" in label.lower()
        or any(token in msg_low for token in ("fyrefly", "starting the", "booting", "cold start", "gpu"))
    )
    has_progress = bool(
        any(progress.get(k) is not None for k in ("pct", "label", "stage", "eta_s"))
        or message.strip()
    )
    fingerprint = result_hash({
        "status": status,
        "progress": progress,
        "message": message,
        "recent_log": result.get("recent_log"),
        "finished_count": result.get("finished_count"),
    })
    return is_gpu_boot, has_progress, fingerprint


@dataclass
class TurnMonitor:
    max_steps: int
    baller: bool = False
    streak: int = 0
    failures_by_tool: dict = field(default_factory=dict)       # name -> set(signatures)
    last_error_by_tool: dict = field(default_factory=dict)     # name -> message
    seen_results: dict = field(default_factory=dict)           # (signature, hash) -> step
    step_new: dict = field(default_factory=dict)               # step -> produced something new
    last_reported: dict = field(default_factory=dict)          # kind -> step
    plan_updated_step: int = 0
    plan_set_this_turn: bool = False
    job_waits: dict = field(default_factory=dict)              # job id -> unfinished waits
    job_progress: dict = field(default_factory=dict)           # job id -> last progress fingerprint
    research_calls: int = 0                                    # successful research reads this turn
    research_steps: set = field(default_factory=set)           # steps that made them
    delegated: bool = False                                    # a subagent ran this turn
    delegate_suggested: bool = False
    discovery_required: bool = False                           # important discovery task: gate recommended
    discovery_checked: bool = False                            # discovery_validation was called
    discovery_suggested: bool = False
    # Track which steps produced useful evidence for a potential extension.
    useful_steps: set = field(default_factory=set)
    recent_failures: dict = field(default_factory=dict)
    _pending: list = field(default_factory=list)               # notes found while recording

    # -- recording ---------------------------------------------------------
    def record(self, step: int, name: str, signature: str, ok: bool, result: dict | None,
               category: str = "") -> None:
        result = result if isinstance(result, dict) else {}
        self.step_new.setdefault(step, False)
        if name in DELEGATE_TOOLS:
            self.delegated = True
        if name in DISCOVERY_GATE_TOOLS and ok:
            self.discovery_checked = True
        if name not in DELEGATE_TOOLS and ok and category in DELEGABLE_CATEGORIES and not result.get("reused"):
            self.research_calls += 1
            self.research_steps.add(step)
        if name == "update_plan" and ok:
            self.plan_updated_step = step
            self.plan_set_this_turn = True
        if ok:
            if result.get("reused"):
                return
            self.streak = 0
            self.failures_by_tool.pop(name, None)
            self.last_error_by_tool.pop(name, None)
            self.recent_failures.pop(name, None)
            ignored = {"duration_ms", "waited_s"}
            if name == "wait_for_job":
                ignored.add("summary")
            digest = result_hash({k: v for k, v in result.items() if k not in ignored})
            key = (signature, digest)
            first = self.seen_results.get(key)
            if first is None:
                self.seen_results[key] = step
                if name != "update_plan" and not (name in DELEGATE_TOOLS and result.get("partial")):
                    self.step_new[step] = True
                    if name not in POLLING_TOOLS or result.get("finished"):
                        self.useful_steps.add(step)
            elif name not in POLLING_TOOLS:
                self._pending.append(Note("repeat", "info", (
                    f"{name} returned exactly the same result as in step {first}. You already have it; "
                    "use that result instead of calling again.")))
            if name == "wait_for_job":
                job = str(result.get("job_id") or "")
                if not job and isinstance(result.get("unfinished"), list) and result["unfinished"]:
                    job = ",".join(sorted(str(x) for x in result["unfinished"]))
                if job and not result.get("finished") and not result.get("failed"):
                    is_gpu_boot, has_progress, fp = _job_progress_info(result)
                    prev_fp = self.job_progress.get(job)
                    advanced = prev_fp is not None and fp != prev_fp
                    self.job_progress[job] = fp
                    if advanced:
                        self.step_new[step] = True
                        self.useful_steps.add(step)
                    self.job_waits[job] = self.job_waits.get(job, 0) + 1
                    waits = self.job_waits[job]
                    if is_gpu_boot or advanced:
                        limit = 6 if self.baller else 4
                    elif self.baller:
                        limit = 4
                    else:
                        limit = 2
                    if waits >= limit:
                        if is_gpu_boot or advanced:
                            self._pending.append(Note("job_wait", "info", (
                                f"Job {job} is still making progress after {waits} waits "
                                "(GPU boot / active execution). You may wait again if the next stage depends "
                                "on it, or do other useful work meanwhile and report progress to the user.")))
                        elif self.baller:
                            self._pending.append(Note("job_wait", "info", (
                                f"Job {job} is still running after {waits} waits"
                                + ("" if has_progress else " with no visible progress update")
                                + ". Do other useful work (prepare next stages, check literature/inputs) "
                                "meanwhile, or wait again if the next stage requires its output.")))
                        else:
                            self._pending.append(Note("job_wait", "warn", (
                                f"Job {job} is still running after {waits} waits. It continues in the "
                                "background: tell the user, and end the turn instead of waiting again.")))
            return
        # failure
        kind = result.get("error_kind") or classify_error(str(result.get("error") or ""))
        self.recent_failures[name] = kind
        self.streak += 1
        error = str(result.get("error") or "")[:240]
        self.last_error_by_tool[name] = error
        self.failures_by_tool.setdefault(name, set()).add(signature)
        if kind in ("denied", "approval_timeout", "blocked_repeat", "permission", "interrupted"):
            # Already handled by the result itself; a denial is not a reason to nag.
            return
        if kind in ("resource", "dependency", "rate_limit", "execution", "timeout"):
            self._pending.append(Note("recovery", "warn", f"{name} ({kind}). {ERROR_HINTS[kind]}"))
        if len(self.failures_by_tool[name]) >= STREAK:
            self._pending.append(Note("tool_failing", "warn", (
                f"{name} has failed {len(self.failures_by_tool[name])} times with different arguments "
                f"(last error: {error or 'unknown'}). Stop trying variations: check its inputs with a "
                "read/list tool, use another tool, or explain the problem to the user.")))

    # -- per step ----------------------------------------------------------
    def end_step(self, step: int, *, plan: list | None = None, context_ratio: float | None = None) -> list[Note]:
        notes = list(self._pending)
        self._pending.clear()
        if self.streak >= STREAK and not set(self.recent_failures.values()) <= {
                "denied", "approval_timeout", "permission", "interrupted", "blocked_repeat"}:
            notes.append(Note("error_streak", "warn", (
                f"The last {self.streak} tool calls failed. Pause and rethink: re-read the errors and hints, "
                "check your assumptions (ids, file names, inputs), change the approach, or tell the user "
                "what is blocking you.")))
        recent = [self.step_new.get(s) for s in range(step - NO_PROGRESS_STEPS + 1, step + 1)]
        if step >= NO_PROGRESS_STEPS and all(flag is False for flag in recent):
            notes.append(Note("no_progress", "warn", (
                f"The last {NO_PROGRESS_STEPS} steps produced no new information. Either try a clearly "
                "different approach or stop and report what you have.")))
        left = self.max_steps - step
        if self.max_steps >= 5 and left == 2:
            notes.append(Note("budget", "info", (
                "Two tool steps are left in this turn. Prioritise what matters most, save intermediate results "
                "(workspace, artifact or update_plan) and prepare a summary of what is done and what is left.")))
        if context_ratio is not None and context_ratio >= CONTEXT_WARN:
            notes.append(Note("context", "info", (
                f"This turn uses {int(context_ratio * 100)}% of the context budget; older tool results are "
                "being shortened. Keep key facts (ids, numbers) in update_plan, a workspace file or an "
                "artifact, and request narrower results.")))
        if isinstance(plan, list) and plan:
            open_steps = [p for p in plan if isinstance(p, dict) and p.get("status") in ("pending", "in_progress")]
            since = step - (self.plan_updated_step or 0)
            if open_steps and self.plan_set_this_turn and since >= PLAN_STALE_STEPS:
                notes.append(Note("plan_stale", "info", (
                    f"The plan was last updated {since} steps ago and has {len(open_steps)} open step(s). "
                    "Update it with update_plan so progress is visible and survives into the next turn.")))
        if (not self.delegated and not self.delegate_suggested and left > 2
                and self.research_calls >= DELEGATE_AFTER_CALLS
                and len(self.research_steps) >= DELEGATE_AFTER_STEPS):
            self.delegate_suggested = True
            notes.append(Note("delegate", "info", (
                f"You have made {self.research_calls} research calls one step after another. If what is left "
                "splits into independent strands (other papers, proteins, compounds, candidates or databases), "
                "hand them to subagents with delegate_parallel: 2-4 run at once in one step and their tool output "
                "stays out of your context. Then continue with the part that depends on their answers.")))
        if (self.discovery_required and not self.discovery_checked
                and not self.discovery_suggested and left > 0):
            self.discovery_suggested = True
            notes.append(Note("discovery_gate", "info", (
                "This looks like an important discovery task (oncology / chronic disease / aging trade-off / target "
                "safety). Run discovery_validation(action=\"collect\", task=..., target=..., disease=..., modality=...) "
                "now to get the six-lane tool collection and evidence plan (cross-entity retrieval, disease-vs-aging "
                "dual lens, structure/affinity, safety/off-tumor/ADMET, literature/trial precedent, adversarial "
                "verification), then use discovery_validation(action=\"validate\", dossier=..., evidence_corpus=..., "
                "tools_used=[...]) before final synthesis.")))
        return self._throttle(step, notes)

    def _throttle(self, step: int, notes: list[Note]) -> list[Note]:
        out: list[Note] = []
        kinds: set[str] = set()
        for note in notes:
            if note.kind in kinds:
                continue
            last = self.last_reported.get(note.kind)
            if last is not None and step - last < COOLDOWN:
                continue
            kinds.add(note.kind)
            self.last_reported[note.kind] = step
            out.append(note)
        return out


def render(notes: list[Note]) -> str:
    """The text of the ``[harness]`` message for a list of notes."""
    lines = ["[harness] System feedback (from Phonos, not from the user):"]
    lines += [f"- {note.text}" for note in notes]
    return "\n".join(lines)


def open_plan_steps(plan) -> list[dict]:
    if not isinstance(plan, list):
        return []
    return [p for p in plan if isinstance(p, dict) and p.get("status") in ("pending", "in_progress")]
