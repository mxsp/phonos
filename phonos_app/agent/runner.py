"""One assistant turn: call the model, execute tools, stream events.

Cowork additions (mxgpt parity):

* endpoint profiles and thinking effort per chat (``store.get_prefs``),
* persistent memory in the system prompt (``notes.prompt_block``),
* approval gates: tools flagged ``approval`` pause the turn and emit an
  ``approval`` event until the user decides (``approvals.py``),
* live subagents: ``delegate_task`` / ``delegate_parallel`` stream
  ``subagent_*`` events while helpers work in parallel threads,
* plans: ``update_plan`` emits a ``plan`` event and is stored on the chat.

Harness (v2):

* the system prompt comes from ``harness.build`` (editable harness instruction),
* tool calls are repaired/validated by ``toolcalls`` before anything runs; bad
  calls get an error result the model can correct instead of running with ``{}``,
* endpoints without native function calling fall back to the text tool protocol
  (``tool_mode`` auto) and are remembered for the rest of the process,
* at the step limit the model gets one tool-free step to summarise.

Long-horizon (v3):

* history is loaded by user turns (``history_turns``), not raw rows, so a long
  tool loop no longer pushes the previous turns out of the window,
* inside a turn, older tool results are elided deterministically when the turn
  outgrows the context budget (``context_budget.compact_turn``),
* a ``feedback.TurnMonitor`` watches the loop (error streaks, a tool failing
  repeatedly, repeated identical results, no progress, budget, stale plan,
  stuck jobs) and sends rare ``[harness]`` notes to the model plus a
  ``harness_feedback`` event to the browser,
* failed tool results carry ``error_kind`` and a recovery ``hint``,
* answers cut off at the output limit are continued automatically (twice),
* a turn that ends with open plan steps gets one reminder before it stops,
* at the step limit the work is checkpointed (``prefs.checkpoint``) and the next
  turn's system prompt shows what was left, so "continue" picks it up,
* provider errors: ``context`` → compact harder and retry once; ``overloaded`` /
  ``rate_limit`` / 5xx → switch to the fallback model if configured,
* tools are offered in packs (``tools.PACKS``); ``tool_search`` or a direct call
  to a deferred tool loads its pack.

Resilience (v4):

* at the step limit a turn that is still making progress (no error streak, new
  information in the last two steps) gets ``max_steps`` more steps, up to
  ``MAX_EXTENSIONS`` times, before the wrap-up (``auto_continue``),
* a reply that announces a step ("Let me check the schema:") without calling a
  tool gets a nudge (``MAX_NUDGES``); an empty reply is asked for once more,
* provider retries are visible: ``retry`` events while ``llm._send`` waits; when
  those are used up, transient errors wait longer and repeat the step, and a
  stream that breaks off mid-reply keeps its text and is continued
  (``MAX_RECOVERIES``),
* tool calls written as text in other formats (Llama ``<function=…>``, Qwen
  parameters, ``<invoke>``, Mistral ``[TOOL_CALLS]``, Kimi/DeepSeek tokens) are
  executed in native mode too.
"""

from __future__ import annotations

import contextlib
import dataclasses
import functools
import json
import queue
import re
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from datetime import datetime, timezone

# ``tools`` must be imported before ``cowork_tools``: tools.py registers the
# cowork and science catalogs at its end.
from . import chat_summary  # noqa: E402
from .tools import TOOLS, ToolContext, ToolError, execute_tool, schemas_for  # isort: skip
from . import approvals, autonomy, boundary, campaign, discovery, feedback, harness, helios, hindsight, lessons, model_aliases, routing, session_graph, settings as agent_settings, store, subagents, teams, tiers, toolcalls, verifier
from . import limits, runlog
from . import tools as tool_registry
from .concurrency import pause
from .context_budget import compact_history, compact_tool_schemas, compact_turn, tools_size, total_size
from .cowork_tools import delegate_result, parse_delegate_args
from . import llm, llm_access
from .llm import ProviderError, stream_completion
from .toolcalls import StreamFilter

MAX_STEPS_CAP = agent_settings.MAX_STEPS_LIMIT
APPROVAL_TIMEOUT_S = 600
MAX_CONTINUATIONS = 2
# Model calls a turn may make beyond its tool steps (wrap-up, continuations, reminders, nudges).
EXTRA_MODEL_CALLS = 10
# Long-horizon: at the step limit a turn that is still making progress gets more steps
# (``auto_continue``), up to MAX_EXTENSIONS more blocks of ``max_steps``.
MAX_EXTENSIONS = 2
# Replies that end by announcing a step ("Let me check:") without calling a tool get a nudge.
MAX_NUDGES = 2
# Provider failures after the request-level retries: wait and repeat the step (before any output),
# or keep the partial reply and ask the model to continue (after output started).
MAX_RECOVERIES = 3
MAX_TIMEOUT_RECOVERIES = 1
RECOVERY_WAITS = (8.0, 20.0, 45.0)
_PERMANENT_CODES = ("auth", "context", "tools_unsupported", "not_found")
# Independent read-only lookups of one step (tools with ``parallel=True``) run side by side.
PARALLEL_WORKERS = 6
PARALLEL_PING_S = 10.0


class _GuardedDB:
    """Stands in for the database connection while a tool runs in a worker thread.

    ``commit``/``rollback`` are no-ops (``execute_tool`` calls them); any other use marks the
    call as not parallel-safe, and the runner runs it again in the main thread.
    """

    _guarded = True

    def __init__(self) -> None:
        self.touched = False

    def commit(self) -> None:
        return None

    def rollback(self) -> None:
        return None

    def __getattr__(self, name):
        self.touched = True
        raise RuntimeError("this tool needs the database and cannot run in parallel")


def _run_guarded(tool_ctx, name: str, arguments: dict, web_enabled: bool, app) -> dict:
    guard = _GuardedDB()
    ctx = dataclasses.replace(tool_ctx, db=guard)
    started = time.monotonic()
    with (app.app_context() if app is not None else contextlib.nullcontext()):
        try:
            outcome = ("ok", execute_tool(ctx, name, arguments, web_enabled=web_enabled))
        except ToolError as exc:
            outcome = ("tool_error", exc)
        except Exception as exc:  # noqa: BLE001 - reported like a crash in the main loop
            outcome = ("crash", exc)
    return {"touched": guard.touched, "outcome": outcome, "elapsed": time.monotonic() - started}


def plan_parallel(calls: list[dict], *, available, known, skip_ids=(), failures=None, reuse=None) -> dict:
    """The calls of one step that may run concurrently: ``call_id -> (name, arguments)``.

    Only valid calls to parallel-safe tools count, each distinct call once; fewer than two
    means there is nothing to gain and the step runs as before.
    """
    failures, reuse = failures or {}, reuse or {}
    chosen: dict[str, tuple[str, dict]] = {}
    seen: set[str] = set()
    for call in calls:
        if not isinstance(call, dict):
            continue
        function = call.get("function") or {}
        name = str(function.get("name") or "")
        call_id = str(call.get("id"))
        spec = TOOLS.get(name)
        if call_id in skip_ids or spec is None or name not in available or name not in known:
            continue
        try:
            parsed = toolcalls.parse_arguments(function.get("arguments"))
        except toolcalls.ArgumentError:
            continue
        parsed, issues = toolcalls.validate(parsed, spec.parameters)
        if issues or not tool_registry.parallel_safe(spec, parsed):
            continue
        signature = toolcalls.call_signature(name, parsed)
        if signature in seen or signature in reuse or failures.get(signature, 0) >= 2:
            continue
        seen.add(signature)
        chosen[call_id] = (name, parsed)
    return chosen if len(chosen) >= 2 else {}


def start_parallel(chosen: dict, tool_ctx, *, web_enabled: bool, app=None) -> dict:
    """Start the chosen calls in worker threads; returns ``call_id -> Future``."""
    if not chosen:
        return {}
    pool = ThreadPoolExecutor(max_workers=min(PARALLEL_WORKERS, len(chosen)), thread_name_prefix="copilot-tool")
    futures = {call_id: pool.submit(_run_guarded, tool_ctx, name, args, web_enabled, app)
               for call_id, (name, args) in chosen.items()}
    pool.shutdown(wait=False)
    return futures


def _until_stopped(make_events, should_stop, poll_s: float = 0.25) -> Iterator[dict]:
    """Iterate ``make_events()`` in a pump thread, checking ``should_stop`` while it is silent.

    A provider stream blocks in a socket read until its next event; a slow first token or a long,
    unstreamed reasoning phase would otherwise keep a stopped turn alive for minutes. On a stop this
    yields one ``{"type": "stopped"}`` event (so the caller's own stop check runs) and leaves the pump
    to close the provider stream at its next event. Errors from the stream are re-raised here.
    """
    items: queue.Queue = queue.Queue()
    abandoned = threading.Event()

    def pump() -> None:
        events = None
        try:
            events = make_events()
            for event in events:
                if abandoned.is_set():
                    break
                items.put(("event", event))
            items.put(("end", None))
        except BaseException as exc:  # noqa: BLE001 - handed to the consumer
            items.put(("error", exc))
        finally:
            close = getattr(events, "close", None)
            if close is not None:
                try:
                    close()
                except Exception:  # noqa: BLE001
                    pass

    threading.Thread(target=pump, daemon=True, name="copilot-model-stream").start()
    try:
        while True:
            try:
                kind, value = items.get(timeout=poll_s)
            except queue.Empty:
                if should_stop():
                    yield {"type": "stopped"}
                    return
                continue
            if kind == "event":
                yield value
            elif kind == "error":
                raise value
            else:
                return
    finally:
        abandoned.set()


def _transient(exc) -> bool:
    code = getattr(exc, "code", "")
    if code in _PERMANENT_CODES:
        return False
    return code in ("overloaded", "rate_limit", "timeout") or int(getattr(exc, "status", 0) or 0) >= 500


def _making_progress(monitor) -> bool:
    """Require fresh work or measurable progress in the last two steps."""
    if monitor.streak >= feedback.STREAK:
        return False
    recent = sorted(monitor.step_new)[-2:]
    return any(s in monitor.useful_steps for s in recent)


def _extension_size(monitor, block_steps: int) -> int:
    """Spend a full block only on sustained progress, a short block on mixed results."""
    recent = sorted(monitor.step_new)[-6:]
    if not _making_progress(monitor):
        return 0
    useful = sum(s in monitor.useful_steps for s in recent)
    if 2 * useful <= len(recent) or monitor.streak:
        return min(block_steps, 3)
    return block_steps


def _now() -> datetime:
    return datetime.now(timezone.utc)


def permission_mode(settings: dict, prefs: dict) -> str:
    """``ask`` | ``smart`` | ``auto`` for approval-gated tools (see ``autonomy``)."""
    return autonomy.resolve(settings, prefs).permission


def resolve_privilege_level(settings: dict, prefs: dict, chat: dict | None = None) -> str:
    return autonomy.resolve(settings, prefs, chat).level


def _warm_sandbox(settings: dict, user: dict, scope=None, *, force: bool = False) -> None:
    """A session (re)starts (or Baller mode is active): apply the operator's container lifecycle and deploy
    the chat's sandbox in the background, downloading/building the image again if needed."""
    if str(settings.get("exec_backend") or "sandbox") != "sandbox" and scope is None:
        return
    try:
        from ..helpers import sandbox_container as sbx

        sbx.configure(settings)
        sbx.warm(int(user["id"]), network=bool(settings.get("sandbox_network")),
                 project_id=getattr(scope, "project_id", None), force=force)
    except Exception:  # noqa: BLE001 - warming is a convenience; the code run reports real problems
        pass


def _warm_browser() -> None:
    """Deploy the integrated browser sidecar in the background when Baller mode is active."""
    try:
        from ..helpers import browser_container as bc

        bc.warm(build=True)
    except Exception:  # noqa: BLE001
        pass


def turn_steps(settings: dict, free: autonomy.Autonomy) -> int:
    """Tool steps of one block of a turn; Baller mode raises a lower setting."""
    steps = max(1, min(agent_settings.numeric(settings, "max_steps", 10, int), MAX_STEPS_CAP))
    return max(steps, autonomy.BALLER_STEPS) if free.baller else steps


def resolve_superadmin(user: dict, prefs: dict) -> bool:
    return bool(user.get("is_admin")) and bool((prefs or {}).get("superadmin"))


def project_block(db, scope) -> str:
    return harness.project_block(db, scope)


def system_prompt(db, user: dict, chat: dict, context: dict | None, *, prefs: dict | None = None,
                  shell_ready: bool = False, scope=None, tools: list[dict] | None = None,
                  text_tools: bool = False, settings: dict | None = None, model: str = "",
                  profile: str = "", alias_name: str = "",
                  packs_loaded: set[str] | None = None, browser_ready: bool = False, knowledge: str = "",
                  extra_session: str = "", max_steps: int | None = None,
                  mark_lessons_shown: bool = False, query: str = "") -> str:
    """The assembled system prompt (harness + session + rules + operator instruction)."""
    current = settings if settings is not None else agent_settings.read_settings(db)
    prefs = prefs or {}
    free = autonomy.resolve(current, prefs, chat, user)
    if max_steps is None:
        max_steps = turn_steps(current, free)
    return harness.build(
        db, user, chat, context, settings=current, prefs=prefs, shell_ready=shell_ready, scope=scope,
        mode=free.permission, max_steps=max_steps, tools=tools, text_tools=text_tools,
        model=model, profile=profile, alias_name=alias_name,
        packs_loaded=packs_loaded, browser_ready=browser_ready, knowledge=knowledge,
        extra_session=extra_session, mark_lessons_shown=mark_lessons_shown, query=query,
    )


def journal_context(db, user: dict, scope) -> str:
    """The project's research journal digest for the Session part ("" when empty)."""
    try:
        from . import graph, journal

        key = graph.scope_key(project_id=getattr(scope, "project_id", None), user_id=user["id"])
        return journal.prompt_block(db, key)
    except Exception:  # noqa: BLE001
        db.rollback()
        return ""


def _summary_writer(db, *, model: str, info: dict, profile_arg, should_stop=None,
                    session_id: str = "", reasoning_effort: str | None = "low"):
    """A ``complete(system, text)`` callable for chat summaries using the chat's own endpoint."""
    from . import llm

    def complete(system: str, text: str) -> str | None:
        parts: list[str] = []
        events_fn = functools.partial(
            llm.stream_completion,
            db=db, model=model, info=info, profile_id=profile_arg,
            messages=[{"role": "system", "content": system}, {"role": "user", "content": text}],
            temperature=0.1, timeout_s=60, max_tokens=2048, deadline_s=60,
            reasoning_effort=reasoning_effort, session_id=session_id,
        )
        stream = _until_stopped(events_fn, should_stop) if (should_stop and info) else events_fn()
        for event in stream:
            if event.get("type") == "stopped" or (should_stop and should_stop()):
                return None
            if event.get("type") == "text":
                parts.append(event.get("text") or "")
        return "".join(parts).strip() or None

    return complete


def library_context(db, user: dict, scope, prompt: str, settings: dict) -> str:
    """Passages from the paper library that match ``prompt`` (setting ``library_context``: auto | off)."""
    if str(settings.get("library_context") or "auto") == "off" or not str(prompt or "").strip():
        return ""
    try:
        from . import graph, library

        key = graph.scope_key(project_id=getattr(scope, "project_id", None), user_id=user["id"])
        return library.context_block(db, key, str(prompt)[:2000])
    except Exception:  # noqa: BLE001 - never block a turn on the library
        db.rollback()
        return ""


# Endpoints/models that rejected native tools in this process: start them in text mode.  Shared with
# the subagents (``routing.TEXT_MODE``), keyed by endpoint profile, base URL and model.
_TEXT_MODE: set[str] = routing.TEXT_MODE
# Endpoints/models that rejected image input in this process: tool images are not attached for them.
_NO_VISION: set[str] = set()
_IMAGE_ERROR = re.compile(r"image|vision|multimodal|multi-modal|image_url|media type|content.?type|"
                          r"pdf|document|file_data|input_file|unsupported.?(?:part|content)", re.I)


def _text_mode_key(profile_id: str, model: str) -> str:
    return f"{profile_id}|{model}"


def _unique_call_id(value: str, used: set[str]) -> str:
    base = value or "call"
    candidate = base
    index = 2
    while candidate in used:
        candidate = f"{base}_{index}"
        index += 1
    used.add(candidate)
    return candidate


def _approval_summary(name: str, args: dict) -> str:
    if name == "run_command":
        return str(args.get("command") or "")
    if name in ("run_python", "python_session"):
        return str(args.get("code") or ("(reset the Python session)" if args.get("reset") else ""))
    if name == "phonos_cli":
        raw = args.get("args")
        return "phonos " + (" ".join(map(str, raw)) if isinstance(raw, list) else str(raw or ""))
    if name == "ui_click":
        return str(args.get("text") or args.get("selector") or "")[:400]
    if name in ("ui_input", "ui_fill_form"):
        fields = args.get("fields") if isinstance(args.get("fields"), list) else [args]
        return "\n".join(f"{f.get('label') or f.get('placeholder') or f.get('selector')}: {f.get('value')}"
                         for f in fields if isinstance(f, dict))[:2000]
    return json.dumps(args, ensure_ascii=False)[:4000]


def _strip_raw(messages: list[dict]) -> list[dict]:
    """Drop provider-specific replay blocks (thinking signatures, reasoning) before switching models."""
    return [
        {k: v for k, v in m.items() if k not in ("_raw", "_reasoning")}
        if ("_raw" in m or "_reasoning" in m) else m
        for m in messages
    ]


def _turn_start(messages: list[dict]) -> int:
    """Index after the user's message that started this turn (harness notes do not count)."""
    for index in range(len(messages) - 1, 0, -1):
        message = messages[index]
        if message.get("role") != "user":
            continue
        if not hindsight.content_text(message.get("content")).startswith("[harness]"):
            return index + 1
    return 1


def _checkpoint(steps: int, plan, last_calls: list[dict], reason: str) -> dict:
    # Store only typed references. Tool prose and command lines must not become system instructions.
    recent = last_calls[-8:]
    earlier = [c for c in last_calls[:-8] if c.get("refs") and c.get("ok")]
    return {
        "reason": reason,
        "steps": steps,
        "open_steps": [str(p.get("step"))[:200] for p in feedback.open_plan_steps(plan)][:12],
        "last_calls": [{k: v for k, v in call.items() if k != "summary"} for call in recent],
        "milestones": [{k: v for k, v in call.items() if k != "summary"} for call in earlier[-6:]],
        "ts": _now().isoformat(timespec="seconds"),
    }


SYSTEM_SENDER = "system"  # phonos_agent_messages.name of a user-role message Phonos wrote, not the user
RESUME_NOTE = ("System: The server restarted. Resume the saved request and preserve completed work. "
               "Retry safe reads only. A missing result does not mean a write failed. Check the actual state "
               "before another action. Never repeat an uncertain write or claim success without evidence.")


def run_stream(
    *,
    db,
    user: dict,
    chat: dict,
    prompt: str,
    context: dict | None,
    cancel_event,
    extras: dict | None = None,
    app=None,
) -> Iterator[dict]:
    """Yield assistant events for one user message. The caller holds the per-chat lock."""
    extras = dict(extras or {})
    # A resume finishes a turn that a server restart cut off (helpers/startup_recovery.py): it saves no new user
    # message and tells the model, in a note only the model sees, to carry on where it stopped.
    run_id = runlog.current.get()
    queued_id = extras.pop("_queued_id", None)
    resume = bool(extras.pop("resume", False)) and queued_id is None
    # Messages Phonos writes itself (a campaign waking up when its jobs finished) are stored as the user turn the
    # model needs, but marked name="system" so the chat shows them as a System notice, not as the user's words.
    system_turn = bool(extras.get("campaign_wake"))
    settings = agent_settings.read_settings(db)
    prefs = store.get_prefs(db, chat["id"])
    # An AutoEvolve episode runs unattended under the Observe rules (see evolve.py): the strictest approval level, no
    # Helios or judge, a read-only project scope, only the allowlisted tools and no write switches in their arguments.
    # The stored level of the project decides, not a chat preference.
    from . import evolve as _evolve

    observe = _evolve.observe_mode(db, chat["id"])
    if observe:
        prefs = _evolve.lock_prefs(prefs)
        extras["observe"] = True
    orchestrator = routing.chat_route(db, settings, chat, prefs)  # chat's choice, else the admin default
    # A non-admin's pick must be on the admin's list (Settings → Models for users); else the first allowed model.
    orchestrator = llm_access.enforce(db, settings, user, orchestrator)
    if llm_access.restricted(settings, user) and prefs.get("sub_profile") and not (
            prefs.get("sub_model") and llm_access.is_allowed(db, settings, user, prefs["sub_profile"], prefs["sub_model"])):
        prefs = {**prefs, "sub_profile": "", "sub_model": ""}
    profile_id, model = orchestrator.profile, orchestrator.model
    effort = str(prefs.get("effort") or settings.get("reasoning_effort") or agent_settings.DEFAULT_EFFORT)
    if effort == "off":
        effort = ""  # sends no reasoning_effort
    free = autonomy.resolve(settings, prefs, chat, user)
    mode = free.permission
    raw_settings = settings
    settings = routing.with_chat_agents(db, settings, prefs)
    chat_sub_pin = settings is not raw_settings  # with_chat_agents only copies a usable override
    tier_plan = tiers.resolve_plan(db, raw_settings, orchestrator, prefs=prefs)
    scope = None
    if chat.get("project_id"):
        from . import project_scope

        try:
            scope = project_scope.resolve(db, user, chat["project_id"])
        except project_scope.ScopeError as exc:
            yield {"type": "error", "detail": f"This chat's project is not available: {exc}"}
            return
        if observe:
            scope = _evolve.readonly_scope(scope)  # no graph, workspace, transcript or seed writes from this chat
        # Tools default to the open entity: make the chat's project that entity unless the
        # page already points at something inside it (a job or file).
        context = dict(boundary.page(db, scope.project_id, context) or {})
        if not context.get("entity"):
            context["entity"] = {"type": "project", "id": scope.project_id, "label": scope.name}
    # Files attached to this message (uploaded into the chat's workspace by the composer).
    attached: list[dict] = []
    if extras.get("attachments"):
        from . import attachments as attach_mod

        try:
            attached = attach_mod.describe(scope if scope is not None else user["id"],
                                           attach_mod.clean_paths(extras.pop("attachments")))
        except attach_mod.AttachmentError as exc:
            yield {"type": "error", "detail": str(exc)}
            return
    title = chat.get("title") if (resume or system_turn) else store.auto_title(chat, prompt)
    if title != chat.get("title"):
        db.execute(
            "UPDATE phonos_agent_chats SET title = %s, updated_at = CURRENT_TIMESTAMP WHERE id = %s",
            (title, chat["id"]),
        )
    stored_prompt = prompt
    if attached:
        from .attachments import block as attachment_block

        stored_prompt = prompt + attachment_block(attached)
    user_message = store.last_user_message(db, chat["id"]) if resume else None
    if resume:
        if not user_message or user_message["id"] != extras.pop("_resume_input_id", user_message["id"]):
            yield {"type": "done", "stopped": True}
            return
        runlog.bind_input(db, run_id, chat["id"], user_message["id"])
    if user_message is None:
        resume = False
        # add_message commits both changes. If insertion fails, keep the queued
        # input for recovery. A removal or competing consumer wins only once.
        from . import msgqueue

        try:
            if queued_id is not None and not msgqueue.take(db, chat["id"], user["id"], queued_id):
                db.rollback()
                yield {"type": "done", "stopped": True}
                return
            user_message = store.add_message(db, chat["id"], "user", stored_prompt, run_id=run_id,
                                             **({"name": SYSTEM_SENDER} if system_turn else {}))
        except Exception:
            db.rollback()
            raise
    store.touch(db, chat["id"])
    db.commit()

    def _graph_event(delta: dict | None) -> dict | None:
        if not isinstance(delta, dict):
            return None
        nodes = delta.get("nodes") or []
        edges = delta.get("edges") or []
        replace_nodes = delta.get("replace_nodes") or None
        remove_nodes = delta.get("remove_nodes") or None
        if not nodes and not edges and not replace_nodes and not remove_nodes:
            return None
        ev = {"type": "graph_update", "chat_id": chat["id"], "nodes": nodes, "edges": edges}
        if replace_nodes:
            ev["replace_nodes"] = replace_nodes
        if remove_nodes:
            ev["remove_nodes"] = remove_nodes
        return ev

    graph_turn_index = 1
    graph_source_key = f"input:{user_message['id']}"
    turn_graph_delta = None
    try:
        if not resume:  # the cut-off turn already has its input node
            fresh_chat = dict(chat)
            fresh_chat["title"] = title
            fresh_chat["model"] = model
            turn_graph_delta = session_graph.record_turn_start(
                db, fresh_chat, user_message, context, model=model,
            )
            graph_turn_index = int(turn_graph_delta.get("turn_index") or 1)
            graph_source_key = str(turn_graph_delta.get("input_key") or graph_source_key)
    except Exception:  # noqa: BLE001 - session graph must never break a turn
        db.rollback()

    yield {
        "type": "start",
        "chat_id": chat["id"],
        "user_message_id": user_message["id"],
        "title": title,
        "model": model,
        "profile": profile_id,
        **({"alias_name": orchestrator.alias_name} if orchestrator.alias_name else {}),
        "permission": mode,
        "level": free.level,
        "baller": free.baller,
        "effort": effort,
    }
    ge = _graph_event(turn_graph_delta)
    if ge:
        yield ge
    if scope is not None and getattr(scope, "writable", False):
        try:
            from . import graph as project_graph

            seeded = project_graph.ensure_project_seeded(db, getattr(scope, "project_id", None))
            if seeded:
                yield {"type": "graph_changed", "tool": "project_seed", "auto": True}
        except Exception:  # noqa: BLE001
            db.rollback()

    if not model:
        detail = "No model is selected. Pick one in the composer, or an administrator can set one in Pandora settings."
        message = store.add_message(db, chat["id"], "assistant", detail, interrupted=True)
        yield {"type": "error", "detail": detail, "message_id": message["id"]}
        return

    profile_arg = None if profile_id == agent_settings.DEFAULT_PROFILE else profile_id
    try:
        info = agent_settings.provider(db, profile_arg)
    except agent_settings.SettingsError as exc:
        message = store.add_message(db, chat["id"], "assistant", str(exc), interrupted=True)
        yield {"type": "error", "detail": str(exc), "message_id": message["id"]}
        return

    web_enabled = bool(settings.get("web_enabled"))
    is_admin = bool(user.get("is_admin"))
    onboarding_mode = autonomy.is_tour(prefs)
    privilege_level, superadmin, is_baller = free.level, free.superadmin, free.baller
    max_steps = turn_steps(settings, free)
    # The prompt states the block size; extensions during the turn announce themselves.
    prompt_steps = max_steps
    from .shell_exec import availability, execution_settings

    settings = {**settings, **execution_settings(settings, user, project=scope is not None)}
    shell_enabled = settings["shell_enabled"]
    shell_ready = shell_enabled and not onboarding_mode and bool(
        availability(is_admin, settings["exec_backend"], users_allowed=settings["sandbox_users"]).get("available"))
    if shell_ready and (scope is None or scope.writable):
        _warm_sandbox(settings, user, scope, force=is_baller)
    browser_ready = False
    if settings.get("browser_enabled") and web_enabled and not onboarding_mode:
        from . import browser as browser_mod

        browser_ready = bool(browser_mod.availability(is_admin).get("available"))
        if is_baller and browser_ready:
            _warm_browser()
    tool_loading = str(settings.get("tool_loading") or "deferred")
    packs_loaded: set[str] = set(prefs.get("tools_loaded") or []) | tool_registry.packs_for_turn(prompt, context)
    if (privilege_level == "ui_pilot" and not is_baller) or onboarding_mode:
        packs_loaded.add("ui_pilot")  # smart and Baller chats load it when the message or the model asks for it
    if superadmin:
        packs_loaded.add("admin")
    packs_loaded = set(tool_registry.tool_tree.minimal(packs_loaded & set(tool_registry.PACKS)))
    # The project wall, plus AutoEvolve: an Observe chat only gets its read-only allowlist, and
    # ``evolve_propose`` exists only in AutoEvolve chats.
    from . import evolve as _evolve

    hidden_tools = boundary.hidden_tools(scope) | _evolve.hidden_tools(
        prefs, tool_registry.TOOLS.keys(), db=db, chat_id=chat["id"])
    available_specs = tool_registry.available_specs(
        web_enabled=web_enabled, is_admin=is_admin, shell_enabled=shell_enabled and shell_ready,
        browser_enabled=browser_ready, privilege_level=privilege_level, superadmin=superadmin,
        onboarding_mode=onboarding_mode, exclude=hidden_tools)
    available = {spec.name for spec in available_specs}

    def offered_tools() -> list[dict]:
        return compact_tool_schemas(schemas_for(
            web_enabled=web_enabled, is_admin=is_admin, shell_enabled=shell_enabled and shell_ready,
            packs=None if (tool_loading == "all" or onboarding_mode) else packs_loaded,
            browser_enabled=browser_ready, privilege_level=privilege_level, superadmin=superadmin,
            onboarding_mode=onboarding_mode, exclude=hidden_tools,
        ))

    tools = offered_tools()
    known = {tool["function"]["name"] for tool in tools}
    tool_mode = str(settings.get("tool_mode") or "auto")
    text_key = _text_mode_key(profile_id + "@" + info.get("base_url", ""), model)
    text_tools = bool(tools) and (tool_mode == "text" or (tool_mode == "auto" and text_key in _TEXT_MODE))
    # Tool results may carry images (notebook plots, screenshots, captures of the page); send them to the
    # model unless vision is off or this model already refused them.
    vision = str(settings.get("vision") or "auto") != "off" and text_key not in _NO_VISION

    knowledge = library_context(db, user, scope, prompt, settings)
    journal_text = journal_context(db, user, scope)
    extra_packs = ({"literature"} if knowledge else set()) | ({"journal"} if journal_text else set())
    extra_packs &= set(tool_registry.PACKS)
    if extra_packs - packs_loaded and tool_loading != "all":
        packs_loaded.update(extra_packs)
        tools = offered_tools()
        known = {tool["function"]["name"] for tool in tools}

    # Turns that left the history window are folded into the chat's running summary.
    history_turns = agent_settings.numeric(settings, "history_turns", 8, int)
    chat_digest = None
    try:
        before = chat_summary.load(db, chat["id"]).get("upto")
        chat_digest = chat_summary.update(
            db, chat["id"], user["id"], history_turns,
            complete=None if str(settings.get("chat_summary") or "auto") == "off" else
            _summary_writer(db, model=model, info=info, profile_arg=profile_arg,
                            should_stop=cancel_event.is_set,
                            session_id=f"phonos-summary-{chat['id']}",
                            reasoning_effort="low" if effort else None))
        if chat_digest and chat_digest.get("upto") != before and not cancel_event.is_set():
            yield {"type": "context", "summarized": True, "detail": "Earlier turns of this chat were summarized."}
    except Exception:  # noqa: BLE001 - a summary must never block the turn
        db.rollback()

    active_alias_name = orchestrator.alias_name

    def build_system(*, mark_lessons: bool = False) -> str:
        return system_prompt(db, user, chat, context, prefs=prefs, shell_ready=shell_ready, scope=scope,
                             tools=tools, text_tools=text_tools, settings=settings, model=model,
                             profile=profile_id, alias_name=active_alias_name,
                             packs_loaded=None if tool_loading == "all" else packs_loaded,
                             browser_ready=browser_ready, knowledge=knowledge,
                             extra_session=journal_text + chat_summary.prompt_block(chat_digest),
                             max_steps=prompt_steps, mark_lessons_shown=mark_lessons, query=prompt)

    messages = [{"role": "system", "content": build_system(mark_lessons=not observe)}]
    history = store.history(db, chat["id"], agent_settings.numeric(settings, "history_messages", 24, int),
                            turns=history_turns)
    budget = agent_settings.numeric(settings, "context_chars", 160_000, int)

    def effective_budget() -> int:
        if budget <= 0:
            return 0
        schema_chars = 0 if text_tools else tools_size(tools)
        return max(min(budget, 8000), budget - schema_chars)

    eff_initial = effective_budget()
    history_budget = max(0, eff_initial - len(messages[0]["content"])) if eff_initial > 0 else 0
    history, dropped = compact_history(history, history_budget)
    messages.extend(history)
    if attached:
        from .attachments import apply_to_message

        for index in range(len(messages) - 1, 0, -1):
            if messages[index].get("role") == "user":
                messages[index] = apply_to_message(messages[index], attached, vision=vision)
                break
        else:
            messages.append(apply_to_message({"role": "user", "content": stored_prompt}, attached,
                                             vision=vision))
    if resume and len(messages) > 1 and messages[-1].get("role") != "user":
        # Only the model sees this; the user sees the answer simply continue.
        messages.append({"role": "user", "content": RESUME_NOTE})
    db.commit()
    if dropped:
        yield {"type": "context", "dropped_messages": dropped,
               "detail": f"{dropped} older message(s) were left out to fit the context budget."}
    totals = {"prompt_tokens": 0, "completion_tokens": 0, "cache_read_tokens": 0, "cache_write_tokens": 0,
              "reasoning_tokens": 0, "cost": 0.0, "tool_calls": 0, "tool_errors": 0, "retries": 0}
    role_totals = {
        role_k: {"rounds": 0, "prompt_tokens": 0, "completion_tokens": 0,
                 "cache_read_tokens": 0, "cache_write_tokens": 0, "reasoning_tokens": 0, "cost": 0.0}
        for role_k in ("orchestrator", "subagents", "judge", "helios")
    }

    def _accumulate_usage(role_key: str, u: dict | None, *, rounds_inc: int = 1) -> None:
        if not isinstance(u, dict):
            return
        any_tok = False
        rb = role_totals[role_key]
        for key in ("prompt_tokens", "completion_tokens", "cache_read_tokens",
                    "cache_write_tokens", "reasoning_tokens"):
            try:
                val = int(u.get(key) or 0)
            except (TypeError, ValueError):
                val = 0
            if val:
                any_tok = True
                totals[key] += val
                rb[key] += val
        try:
            cost_val = float(u.get("cost") or 0.0)
        except (TypeError, ValueError):
            cost_val = 0.0
        if cost_val:
            any_tok = True
            totals["cost"] = round(float(totals["cost"]) + cost_val, 6)
            rb["cost"] = round(float(rb["cost"]) + cost_val, 6)
        if any_tok:
            rb["rounds"] += rounds_inc

    turn_started = time.monotonic()
    turn_clock = limits.Clock(limits.get("turn_time_budget_s"), started=turn_started)

    temperature = agent_settings.numeric(settings, "temperature", 0.2, float)
    timeout_s = agent_settings.numeric(settings, "timeout_s", 180, int)
    max_tokens = agent_settings.numeric(settings, "max_tokens", 8192, int)
    auto_continue = True if is_baller else bool(settings.get("auto_continue", True))
    max_extensions = autonomy.BALLER_EXTENSIONS if is_baller else MAX_EXTENSIONS
    max_continuations = autonomy.BALLER_CONTINUATIONS if is_baller else MAX_CONTINUATIONS
    sub_max_parallel = limits.get("sub_max_parallel_baller") if is_baller else limits.get("sub_max_parallel")
    sub_max_steps = limits.get("sub_max_steps_baller") if is_baller else limits.get("sub_max_steps")
    # Agents: each role runs on its own endpoint + model (see ``routing``); a failing agent endpoint
    # retries on the orchestrator's route.
    sub_extras = routing.tool_extras(db, settings, orchestrator)
    if tier_plan.enabled and not chat_sub_pin:
        tier_sub_routes = tiers.subagent_routes(db, raw_settings, orchestrator, tier_plan, prefs=prefs)
        sub_extras = {
            **sub_extras,
            "sub_routes": {k: rt.call() for k, rt in tier_sub_routes.items()},
            "sub_profile": tier_plan.economy.profile_arg,
            "sub_model": tier_plan.economy.model,
        }
    sub_profile_arg, sub_model = sub_extras["sub_profile"], sub_extras["sub_model"]
    try:
        if tier_plan.enabled:
            lead_routes = {k: rt.call() for k, rt in tiers.lead_routes(db, raw_settings, orchestrator, tier_plan, prefs=prefs).items()}
        else:
            lead_routes = {k: rt.call() for k, rt in routing.team_lead_routes(db, raw_settings, orchestrator, prefs=prefs).items()}
    except Exception:  # noqa: BLE001
        lead_routes = {}
    lead_max_steps = limits.get("lead_max_steps_baller") if is_baller else limits.get("lead_max_steps")
    lead_max_children = teams.BALLER_LEAD_MAX_CHILDREN if is_baller else teams.LEAD_MAX_CHILDREN
    lead_max_jobs = teams.BALLER_LEAD_MAX_JOBS if is_baller else teams.LEAD_MAX_JOBS
    scope_key = campaign.scope_key_from(scope, user.get("id"))
    verifier_revised = False
    last_verifier_report: dict | None = None

    # Ordered multi-provider fallback chain (the orchestrator alias's own fallbacks, then the global
    # ``fallback_chain``), walked one entry at a time after N failed retries (default 3).  A missing
    # model or a rejected key moves on at once: the next entry is normally another provider.
    try:
        fb_chain = routing.chain_for(db, settings, orchestrator)
    except Exception:  # noqa: BLE001 - a broken setting must not stop the turn
        fb_chain = []
    fallback_after_retries = max(0, min(10, agent_settings.numeric(settings, "fallback_after_retries", 3, int)))
    using_fallback = False
    fallback_hops: list[str] = []

    if web_enabled:
        from ..helpers import service_keys

        service_keys.refresh(db)  # database API keys, read once here: lookups run in threads without a connection
    extras.update({
        "web_enabled": web_enabled,
        "shell_enabled": shell_enabled,
        "shell_ready": shell_ready,
        "browser_enabled": browser_ready,
        "exec_backend": str(settings.get("exec_backend") or "sandbox"),
        "sandbox_network": bool(settings.get("sandbox_network")),
        "sandbox_users": bool(settings.get("sandbox_users", True)),
        "packs_loaded": sorted(packs_loaded),
        "username": user.get("username"),
        **sub_extras,
        "lead_routes": lead_routes,
        "tier_plan": tier_plan,
        "tiers": tiers.describe(tier_plan),
        "should_stop": cancel_event.is_set,
        "scope": scope,
        "personal_chat": scope is None,
    })
    tool_ctx = ToolContext(
        db=db,
        user_id=user["id"],
        is_admin=is_admin,
        chat_id=chat["id"],
        context=context,
        auto_run=free.auto_run,
        user=user,
        privilege_level=privilege_level,
        superadmin=superadmin,
        onboarding_mode=onboarding_mode,
        policy=free.policy,
        extras=extras,
    )
    full_text = ""
    draft_text = ""
    last_assistant = None
    step = 0             # tool steps executed
    model_calls = 0
    continuations = 0
    output_continuations = 0
    extensions = 0
    nudges = 0
    recoveries = 0
    timeout_recoveries = 0
    empty_retried = False
    pending_revise = False
    block_steps = max_steps
    verification_warned = False
    verification_warnings = []
    plan_reminded = False
    stopped = False
    wrap_up = False
    failures: dict[str, int] = {}
    reuse: dict[str, tuple[int, dict]] = {}  # identical read-only calls in this turn
    try:
        discovery_required = discovery.requires_gate(prompt, work_mode="baller" if is_baller else "semi")
    except Exception:  # noqa: BLE001 - the gate hint must never break a turn
        discovery_required = False
    monitor = feedback.TurnMonitor(max_steps=max_steps, baller=is_baller, discovery_required=discovery_required)
    notes_sent = 0
    last_calls: list[dict] = []
    had_checkpoint = bool(prefs.get("checkpoint"))

    def save_progress(reason: str) -> None:
        nonlocal had_checkpoint
        if not last_calls:
            return
        store.set_prefs(db, user["id"], chat["id"], {
            "checkpoint": {**_checkpoint(step, prefs.get("plan"), last_calls, reason),
                           "input_id": user_message["id"], "run_id": run_id}})
        had_checkpoint = True

    def load_packs(new_packs) -> list[str]:
        """Load tool packs for this chat; returns the packs that were new."""
        nonlocal tools, known
        added = [
            p for p in tool_registry.tool_tree.minimal(p for p in new_packs if p in tool_registry.PACKS)
            if not tool_registry.tool_tree.covers(packs_loaded, p)
        ]
        if not added or tool_loading == "all":
            return []
        packs_loaded.update(added)
        packs_loaded.intersection_update(tool_registry.tool_tree.minimal(packs_loaded))
        extras["packs_loaded"] = sorted(packs_loaded)
        tools = offered_tools()
        known = {tool["function"]["name"] for tool in tools}
        store.set_prefs(db, user["id"], chat["id"], {"tools_loaded": sorted(packs_loaded)})
        messages[0] = {"role": "system", "content": build_system()}
        return added

    # Backpropagation (hindsight) judge: an independent model beside the orchestrator and subagents.
    # Resolved from raw_settings + per-chat judge prefs so picking a subagent model in the composer
    # never hijacks the judge route, while picking an explicit chat judge overrides it cleanly.
    hindsight_route = None
    reviews_done = 0
    reviewed_answers: set[str] = set()
    used_subagents = False
    turn_heavy = False
    last_revise_review = None
    prev_issue_sig = ""
    revision_bonus_granted = False
    heavy_steps_threshold = agent_settings.numeric(raw_settings, "hindsight_heavy_steps", hindsight.HEAVY_STEPS_DEFAULT, int)
    max_heavy_loops = agent_settings.numeric(raw_settings, "hindsight_max_loops", hindsight.BALLER_REVIEWS, int)
    if not onboarding_mode and not observe:  # an unattended episode records no lessons in the shared ledger
        try:
            hindsight_route = hindsight.route(db, raw_settings, orchestrator, prefs=prefs)
        except Exception:  # noqa: BLE001 - no reviewer is better than no turn
            db.rollback()
            hindsight_route = None

    # Helios — dedicated parallel Session Visualizer & Artifact Agent (yields when orchestrator handles visuals).
    helios_mode = "off" if (onboarding_mode or observe) else helios.mode_for(raw_settings, prefs)
    helios_route = None
    if helios_mode != "off":
        try:
            helios_route = helios.route(db, raw_settings, orchestrator, prefs=prefs)
        except Exception:  # noqa: BLE001
            db.rollback()
            helios_route = None
    orchestrator_visual_artifacts = 0
    helios_suppressed = False
    helios_force_refresh = False
    helios_focus = ""
    helios_future = None
    helios_future_fp = ""
    helios_final_answer = ""
    helios_pool: ThreadPoolExecutor | None = None

    def _start_helios_bg(ans_text: str, fp: str) -> bool:
        nonlocal helios_future, helios_future_fp, helios_pool
        if helios_route is None or cancel_event.is_set():
            return False
        if helios_future is not None and helios_future_fp == fp:
            return False
        try:
            h_provider = agent_settings.provider(db, helios_route.profile_arg)
            existing_uid = str(prefs.get("helios_artifact_uid") or "").strip() or None
            existing_title = ""
            if existing_uid:
                from . import artifacts as _arts
                cur = _arts.get(db, user["id"], existing_uid)
                existing_title = str((cur or {}).get("title") or "")
            digest = helios.build_session_digest(
                chat_title=chat.get("title") or "Session",
                request=prompt,
                answer=ans_text,
                tool_calls=last_calls,
                plan=prefs.get("plan"),
                stats={"tool_calls": totals["tool_calls"], "tool_errors": totals["tool_errors"], "steps": step},
                focus=helios_focus,
                campaign_snapshot=campaign.snapshot_for_helios(db, scope_key, chat["id"]),
                verifier_report=last_verifier_report,
            )
            if helios_pool is None:
                helios_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="pandora-helios")
            helios_future_fp = fp
            helios_future = helios_pool.submit(
                helios.visualize,
                None,
                helios_route,
                digest=digest,
                existing_title=existing_title,
                should_stop=cancel_event.is_set,
                session_id=f"phonos-helios-{chat['id']}",
                allow_fallback=False,
                provider=h_provider,
            )
            return True
        except Exception:  # noqa: BLE001
            db.rollback()
            return False

    live_model_key: str | None = None
    graph_fed_from: list[str] = []
    try:
        while True:
            if cancel_event.is_set():
                stopped = True
                break
            if run_id is not None:
                meter = tier_plan.budget.snapshot()
                totals.update(escalations=meter["used"], escalations_blocked=meter["blocked"],
                              escalation_limit=meter["limit"] if tier_plan.frontier else 0)
                pct = round(100 * (total_size(messages) + (0 if text_tools else tools_size(tools))) / budget, 1) if budget else None
                runlog.boundary(db, run_id, step, totals, time.monotonic() - turn_started, pct)
                command = runlog.control(db, run_id)
                if command == "pause":
                    save_progress("paused")
                    db.execute("UPDATE phonos_agent_runs SET control='paused' WHERE id=%s AND control='pause'", (run_id,))
                    db.commit()
                last_ping = time.monotonic()
                while command in ("pause", "paused") and not cancel_event.is_set():
                    pause(0.75)
                    command = runlog.control(db, run_id)
                    if time.monotonic() - last_ping >= 10:
                        yield {"type": "ping"}
                        last_ping = time.monotonic()
                if command == "stop" or cancel_event.is_set():
                    stopped = True
                    break
            if turn_clock.wrap_up_due() and not wrap_up and step > 0:
                # Time budget of the turn nearly used: write the answer now instead of being cut off.
                wrap_up = True
                messages.append({"role": "user", "content": (
                    f"[harness] The time budget of this turn is nearly used ({turn_clock.status()}). Do not call "
                    "tools. Reply with: **Done** (what you did), **Findings** (with exact ids and numbers), "
                    "**Remaining** (what is left) and **Next** (the first call you would make). The user can "
                    "say 'continue' to resume from there."
                )})
            if model_calls >= max_steps + EXTRA_MODEL_CALLS and not wrap_up:
                step = max(step, max_steps)
            if (step >= max_steps and not wrap_up and auto_continue and extensions < max_extensions
                    and model_calls < max_steps + EXTRA_MODEL_CALLS and _making_progress(monitor)):
                # Long-horizon: the work is still moving, so keep going instead of stopping.
                extensions += 1
                extra = _extension_size(monitor, block_steps)
                max_steps += extra
                monitor.max_steps = max_steps
                yield {"type": "notice", "text": (
                    f"Step limit reached while the work is still progressing; Pandora continues with "
                    f"{extra} more steps (extension {extensions} of {max_extensions}).")}
            if step >= max_steps and not wrap_up:
                # Step limit reached while the model still wanted tools: ask for a summary, no tools.
                wrap_up = True
                messages.append({"role": "user", "content": (
                    f"[harness] The step limit ({max_steps} tool steps) for this turn is reached. Do not call "
                    "tools. Reply with: **Done** (what you did), **Findings** (with exact ids and numbers), "
                    "**Remaining** (what is left) and **Next** (the first call you would make). The user can "
                    "say 'continue' to resume from there."
                )})
            elif model_calls >= max_steps + EXTRA_MODEL_CALLS + 1 and not pending_revise:
                break
            pending_revise = False
            # Keep the growing tool loop inside the context budget (older results are elided).
            eff_budget = effective_budget()
            if eff_budget > 0:
                messages, elided = compact_turn(messages, eff_budget)
                if elided:
                    yield {"type": "context", "elided_results": elided,
                           "detail": f"{elided} older tool result(s) were shortened to fit the context budget."}
            content_parts: list[str] = []
            calls: list[dict] = []
            usage: dict = {}
            raw_blocks = None
            finish_reason = ""
            reasoning_text = ""
            hold = StreamFilter()
            context_retried = False
            step_retries = 0
            model_calls += 1
            live_model_key = None
            try:
                ms_delta = session_graph.record_model_step_start(
                    db, chat["id"], source_key=graph_source_key,
                    model=model, turn_index=graph_turn_index, step=model_calls,
                )
                live_model_key = str(ms_delta.get("model_key") or "") or None
                ms_ge = _graph_event(ms_delta)
                if ms_ge:
                    yield ms_ge
            except Exception:  # noqa: BLE001
                db.rollback()
            # -- one model call, with in-place recovery for a few provider errors --------------
            while True:
                content_parts, calls, usage, raw_blocks, finish_reason, reasoning_text = [], [], {}, None, "", ""
                hold = StreamFilter()
                native_tools = None if (text_tools or not tools) else tools
                # The wrap-up step keeps the tool definitions (Anthropic requires them while the
                # history holds tool calls) but forbids new calls.
                send_tools = native_tools
                choice = "none" if (wrap_up and native_tools) else None
                send_messages = toolcalls.to_text_protocol(messages) if text_tools else messages
                retry_reason = ""
                try:
                    model_events = functools.partial(
                        stream_completion,
                        db=db,
                        model=model,
                        messages=send_messages,
                        tools=send_tools,
                        temperature=temperature,
                        timeout_s=timeout_s,
                        session_id=f"phonos-agent-{chat['id']}",
                        profile_id=profile_arg,
                        reasoning_effort=effort or None,
                        max_tokens=max_tokens,
                        info=info,
                        tool_choice=choice,
                    )
                    # With resolved connection details the call never touches ``db``, so it can run in a
                    # pump thread: Stop then also ends a model that is silent (first token, unstreamed
                    # reasoning) instead of waiting for its next event.
                    for event in (_until_stopped(model_events, cancel_event.is_set) if info
                                  else model_events()):
                        if cancel_event.is_set():
                            stopped = True
                            break
                        kind = event.get("type")
                        if kind == "text":
                            content_parts.append(event["text"])
                            visible = hold.feed(event["text"])
                            if visible:
                                full_text += visible
                                yield {"type": "delta", "text": visible}
                        elif kind == "reasoning":
                            yield {"type": "reasoning", "text": event["text"]}
                        elif kind == "retry":
                            step_retries += 1
                            totals["retries"] += 1
                            yield event
                        elif kind == "done":
                            calls = event.get("tool_calls") or []
                            usage = event.get("usage") or {}
                            _accumulate_usage("orchestrator", usage, rounds_inc=1)
                            raw_blocks = event.get("raw_blocks")
                            finish_reason = event.get("finish_reason") or ""
                            reasoning_text = event.get("reasoning") or ""
                except ProviderError as exc:
                    code = getattr(exc, "code", "")
                    nothing_yet = not content_parts
                    if (vision and nothing_yet and llm.has_images(messages) and code not in ("auth", "context")
                            and _IMAGE_ERROR.search(str(getattr(exc, "detail", exc)))):
                        # The endpoint does not take images: drop them, remember it, repeat the step.
                        vision = False
                        _NO_VISION.add(text_key)
                        messages = llm.strip_images(messages)
                        yield {"type": "notice", "text": f"{model} does not accept images here; Pandora continues "
                                                         "with the text descriptions of tool images."}
                        retry_reason = "no_vision"
                    elif code == "tools_unsupported" and send_tools and tool_mode == "auto" and nothing_yet:
                        # The endpoint/model has no native function calling: describe the tools in
                        # the prompt instead and repeat this step.
                        _TEXT_MODE.add(text_key)
                        text_tools = True
                        messages[0] = {"role": "system", "content": build_system()}
                        yield {"type": "notice", "text": f"{model} has no native tool calling here; "
                                                         "Pandora switched to the text tool protocol."}
                        retry_reason = "text_tools"
                    elif code == "context" and nothing_yet and not context_retried:
                        # Too long for the model: drop older turns, elide more tool results, and lower budget
                        # for the rest of this turn so later steps stay within the model's real window.
                        context_retried = True
                        current_chars = total_size(messages) + (0 if text_tools else tools_size(tools))
                        base_cap = effective_budget() or 160_000
                        half = max(8000, min(base_cap, current_chars) // 2)
                        budget = half
                        rest, more_dropped = compact_history(messages[1:], max(4000, half - len(messages[0]["content"])))
                        messages = [messages[0], *rest]
                        messages, elided = compact_turn(messages, half, keep_recent=2)
                        yield {"type": "context", "dropped_messages": more_dropped, "elided_results": elided,
                               "detail": "The model's context window was exceeded; older messages and tool "
                                         "results were shortened and the step was retried."}
                        retry_reason = "context"
                    elif (fb_chain and nothing_yet and code not in ("context", "tools_unsupported")
                          and (code in ("auth", "not_found", "overloaded", "rate_limit", "timeout")
                               or exc.status >= 500 or _transient(exc))):
                        hard = code in ("auth", "not_found")  # retrying the same provider cannot help
                        if not hard and step_retries < fallback_after_retries and _transient(exc):
                            step_retries += 1
                            recoveries += 1
                            if code == "timeout":
                                timeout_recoveries += 1
                            wait = RECOVERY_WAITS[min(step_retries, len(RECOVERY_WAITS)) - 1]
                            totals["retries"] += 1
                            yield {"type": "retry", "attempt": step_retries, "max_retries": fallback_after_retries,
                                   "wait_s": wait,
                                   "http_status": getattr(exc, "http_status", None) or exc.status,
                                   "detail": str(exc.detail)[:200]}
                            waited = 0.0
                            while waited < wait and not cancel_event.is_set():
                                pause(min(1.0, wait - waited))
                                waited += 1.0
                            stopped = cancel_event.is_set()
                            retry_reason = "transient"
                        else:
                            fb_route, fb_info, skipped = None, None, []
                            while fb_chain and fb_info is None:
                                candidate = fb_chain.pop(0)
                                try:
                                    fb_info = agent_settings.provider(db, candidate.profile_arg)
                                    fb_route = candidate
                                except agent_settings.SettingsError as fb_exc:
                                    skipped.append(f"{candidate.label or candidate.model} ({fb_exc})"[:120])
                            if fb_info is not None and fb_route is not None:
                                using_fallback = True
                                prev_label = model_aliases.display_name(
                                    settings, model, profile=profile_id, is_admin=is_admin, star=True)
                                fb_label = model_aliases.display_name(
                                    settings, fb_route.model, profile=fb_route.profile, is_admin=is_admin, star=True)
                                fallback_hops.append(f"{prev_label} → {fb_label}")
                                model, info, profile_arg, profile_id = (
                                    fb_route.model, fb_info, fb_route.profile_arg, fb_route.profile)
                                active_alias_name = fb_route.alias_name
                                text_key = _text_mode_key(profile_id + "@" + info.get("base_url", ""), model)
                                # Agents that fail now retry on the endpoint this turn is actually running on.
                                extras["sub_fallback"] = fb_route.call()
                                # Thinking signatures belong to one model: never replay them to another.
                                messages = _strip_raw(messages)
                                messages[0] = {"role": "system", "content": build_system()}
                                failed_n = step_retries
                                step_retries = 0
                                reason_txt = (
                                    f"failed after {failed_n} failed {'retry' if failed_n == 1 else 'retries'}"
                                    if failed_n else "is unavailable"
                                )
                                more = f" ({len(fb_chain)} more in the fallback chain)" if fb_chain else ""
                                skip_txt = f" Skipped: {'; '.join(skipped)}." if skipped else ""
                                yield {"type": "notice", "text": f"{prev_label} {reason_txt} ({exc.detail[:160]}); "
                                                                 f"this turn continues with the fallback model {fb_label}"
                                                                 f"{more}.{skip_txt}"}
                                retry_reason = "fallback"
                    if (not retry_reason and _transient(exc) and recoveries < MAX_RECOVERIES
                            and (code != "timeout" or timeout_recoveries < MAX_TIMEOUT_RECOVERIES)):
                        recoveries += 1
                        if code == "timeout":
                            timeout_recoveries += 1
                        if nothing_yet:
                            # The request-level retries are used up: wait longer and repeat the step.
                            wait = RECOVERY_WAITS[min(recoveries, len(RECOVERY_WAITS)) - 1]
                            totals["retries"] += 1
                            yield {"type": "retry", "attempt": recoveries, "wait_s": wait,
                                   "http_status": getattr(exc, "http_status", None) or exc.status,
                                   "detail": str(exc.detail)[:200]}
                            waited = 0.0
                            while waited < wait and not cancel_event.is_set():
                                pause(min(1.0, wait - waited))
                                waited += 1.0
                            stopped = cancel_event.is_set()
                            retry_reason = "transient"
                        else:
                            # The stream broke off mid-reply: keep what arrived, let the model continue.
                            finish_reason = "interrupted"
                            calls = []
                            yield {"type": "notice", "text": "The connection to the model dropped mid-reply; "
                                                             "Pandora asks it to continue where it stopped."}
                            break
                    if not retry_reason:
                        text = "".join(content_parts)
                        detail = str(exc.detail if hasattr(exc, "detail") else exc)
                        stored = (text + "\n\nError: " + detail).strip() if text else detail
                        message = store.add_message(
                            db, chat["id"], "assistant", stored,
                            model=model, usage=usage, interrupted=True,
                        )
                        save_progress("provider_error")
                        yield {"type": "error", "detail": detail, "code": code,
                               "message_id": message["id"]}
                        return
                if retry_reason and not stopped:
                    continue
                break
            if stopped:
                break

            content = "".join(content_parts)
            if not calls and not wrap_up and known and (toolcalls.has_text_call(content) or text_tools):
                content, calls = toolcalls.extract_text_calls(content, available or known, allow_fenced=text_tools)
                raw_blocks = None
            tail = hold.flush() if calls else (hold.flush() + hold.release())
            if tail:
                full_text += tail
                yield {"type": "delta", "text": tail}
            if wrap_up:
                calls = []
            if (not calls and not content.strip() and not wrap_up and finish_reason != "length"
                    and not empty_retried):
                # An empty reply ends nothing: ask once more instead of stopping silently.
                empty_retried = True
                messages.append({"role": "user", "content": (
                    "[harness] Your last reply was empty. Continue the task: make the next tool call, or "
                    "give your final answer.")})
                yield {"type": "notice", "text": "The model returned an empty reply; asking it to continue."}
                continue
            interrupted = finish_reason == "interrupted"
            # A dropped stream must not spend the allowance for output-token cuts.
            continue_cut = not calls and not wrap_up and (
                (interrupted and continuations - output_continuations < MAX_RECOVERIES)
                or (finish_reason == "length" and auto_continue and output_continuations < max_continuations)
            )
            if finish_reason == "length" and not calls and not continue_cut:
                note = "\n\n_(The answer was cut off at the output token limit.)_"
                content += note
                full_text += note
                yield {"type": "delta", "text": note}

            used_ids: set[str] = set()
            truncated_ids: set[str] = set()
            for call in calls:
                if isinstance(call, dict):
                    new_id = _unique_call_id(str(call.get("id") or ""), used_ids)
                    if new_id != call.get("id"):
                        raw_blocks = None  # ids changed: replaying raw blocks would mismatch
                    call["id"] = new_id
                    if call.pop("truncated", False):
                        truncated_ids.add(new_id)
                    fn = call.setdefault("function", {})
                    names = available or known
                    fn["name"] = toolcalls.normalize_name(fn.get("name") or "", names) if names else fn.get("name")
            if not calls and not continue_cut and not interrupted and not cancel_event.is_set():
                verification_warnings = runlog.completion_warnings(content, last_calls)
                if verification_warnings:
                    if not verification_warned and not wrap_up and step < max_steps and model_calls < max_steps:
                        verification_warned = True
                        draft_text = ""
                        messages.append({"role": "assistant", "content": content})
                        reason = " ".join(verification_warnings) + " Correct the claim or state what is unverified. Do not repeat writes."
                        messages.append({"role": "user", "content": "[harness] " + reason})
                        yield {"type": "harness_feedback", "notes": [feedback.Note("completion", "warn", reason).as_dict()]}
                        yield {"type": "notice", "text": "Checking the answer against the saved action results."}
                        continue
                    caution = "\n\n**Verification warning** — " + " ".join(verification_warnings)
                    content += caution
                    full_text += caution
                    yield {"type": "delta", "text": caution}
            assistant = store.add_message(
                db, chat["id"], "assistant", content,
                tool_calls=calls, model=model, usage=usage,
            )
            last_assistant = assistant
            model_node_key = f"model:{assistant['id']}"
            try:
                mdelta = session_graph.record_model_step(
                    db, chat["id"], message_id=assistant["id"], source_key=graph_source_key,
                    model=model, content=content, tool_calls=calls, usage=usage,
                    turn_index=graph_turn_index, step=step + 1, status="done",
                    live_key=live_model_key, fed_from=graph_fed_from,
                )
                live_model_key = None
                graph_fed_from = []
                model_node_key = str(mdelta.get("model_key") or model_node_key)
                mge = _graph_event(mdelta)
            except Exception:  # noqa: BLE001
                db.rollback()
                mge = None
            yield {
                "type": "assistant",
                "message_id": assistant["id"],
                "content": content,
                "tool_calls": calls,
                "usage": usage,
            }
            if mge:
                yield mge
            if not calls:
                if continue_cut:
                    # Cut off mid-answer (output limit or a dropped stream): continue where it stopped.
                    continuations += 1
                    if not interrupted:
                        output_continuations += 1
                    reasoning_only_cut = finish_reason == "length" and not content.strip() and bool(reasoning_text)
                    if content.strip():
                        draft_text += content
                        messages.append({"role": "assistant", "content": content})
                    elif reasoning_only_cut:
                        # Avoid back-to-back user messages when a thinking model exhausted max_tokens in reasoning.
                        messages.append({"role": "assistant", "content": "(thinking reached the output token limit before a reply was emitted)"})
                    elif messages and messages[-1].get("role") == "user":
                        messages.append({"role": "assistant", "content": "(cut off before any text was emitted)"})
                    if reasoning_only_cut:
                        messages.append({"role": "user", "content": (
                            "[harness] Your thinking reached the output token limit before producing a reply or tool "
                            "call. Keep your reasoning brief and immediately make the next tool call or give your "
                            "concise final answer.")})
                    else:
                        why = ("was interrupted by a connection problem" if interrupted
                               else "was cut off at the output token limit")
                        messages.append({"role": "user", "content": (
                            f"[harness] Your reply {why}. Continue exactly where you stopped, without repeating "
                            "anything; if you were about to call a tool, call it now.")})
                    if not interrupted:
                        yield {"type": "notice", "text": "The answer reached the output limit; continuing."}
                    continue
                if (not wrap_up and nudges < MAX_NUDGES and step < max_steps and known
                        and toolcalls.announces_action(content)):
                    # The reply announces a next step but calls nothing: the model stopped too early.
                    nudges += 1
                    draft_text = ""
                    messages.append({"role": "assistant", "content": content})
                    nudge = feedback.Note("announced_no_call", "info", (
                        "Your reply announces a next step but makes no tool call, so nothing happened. If work "
                        "remains, make the call now. If you are finished, give the final answer and say so."))
                    messages.append({"role": "user", "content": feedback.render([nudge])})
                    notes_sent += 1
                    yield {"type": "harness_feedback", "notes": [nudge.as_dict()]}
                    continue
                open_steps = feedback.open_plan_steps(prefs.get("plan"))
                if (open_steps and monitor.plan_set_this_turn and not plan_reminded and not wrap_up
                        and step < max_steps):
                    # About to stop with an unfinished plan: one reminder, then the model decides.
                    plan_reminded = True
                    draft_text = ""
                    messages.append({"role": "assistant", "content": content})
                    reminder = feedback.Note("plan_open", "info", (
                        f"You are ending the turn while the plan has {len(open_steps)} open step(s): "
                        + "; ".join(str(p.get("step"))[:80] for p in open_steps[:4])
                        + ". Continue with them, or mark them done/skipped with update_plan and say why."))
                    messages.append({"role": "user", "content": feedback.render([reminder])})
                    notes_sent += 1
                    yield {"type": "harness_feedback", "notes": [reminder.as_dict()]}
                    continue
                answer_text = (draft_text + content) if draft_text else content
                helios_final_answer = answer_text
                answer_fingerprint = hindsight.answer_key(answer_text)
                # Fast zero-LLM deterministic scientific audit before Hindsight & Helios.
                det_audit_block = ""
                det_report = None
                if not onboarding_mode and not cancel_event.is_set() and hindsight.worth_reviewing(answer_text, step):
                    try:
                        det_report = verifier.audit_turn(
                            answer_text, messages=messages, turn_start=_turn_start(messages),
                            request=prompt, db=db, scope_key=scope_key,
                        )
                        last_verifier_report = det_report.as_dict()
                        det_audit_block = det_report.prompt_block()
                        if det_report.critical_issues or det_report.warnings or det_report.verified_ids:
                            yield det_report.as_event()
                    except Exception:  # noqa: BLE001 - verifier never blocks a turn
                        db.rollback()
                        det_report = None
                # Launch Helios in parallel alongside the Hindsight judge when eligible.
                if helios_route is not None and not cancel_event.is_set():
                    h_ok, _h_why = helios.should_run(
                        mode=helios_mode,
                        orchestrator_visual_artifacts=orchestrator_visual_artifacts,
                        suppressed=helios_suppressed,
                        answer_text=answer_text,
                        tool_steps=step,
                        tool_calls=totals["tool_calls"],
                        force=helios_force_refresh,
                        route_source=helios_route.source,
                    )
                    if h_ok and _start_helios_bg(answer_text, answer_fingerprint):
                        yield {
                            "type": "helios", "status": "running",
                            "model": helios_route.model, "alias_name": helios_route.alias_name,
                        }
                turn_heavy = hindsight.is_heavy_task(
                    tool_steps=step, tool_calls=totals["tool_calls"], used_subagents=used_subagents,
                    answer_chars=len(answer_text), is_baller=is_baller, extensions=extensions,
                    heavy_steps=heavy_steps_threshold,
                )
                allowed_reviews = hindsight.reviews_allowed(
                    is_baller, heavy=turn_heavy, max_heavy_loops=max_heavy_loops,
                )
                hindsight_revised_this_pass = False
                if (hindsight_route is not None and not cancel_event.is_set()
                        and reviews_done < allowed_reviews
                        and answer_fingerprint not in reviewed_answers
                        and hindsight.worth_reviewing(answer_text, step)):
                    # Independent backpropagation judge reads Finish -> Step N -> ... -> Step 1 -> Request.
                    reviews_done += 1
                    reviewed_answers.add(answer_fingerprint)
                    yield {
                        "type": "hindsight", "verdict": "running", "model": hindsight_route.model,
                        "alias_name": hindsight_route.alias_name, "heavy": turn_heavy,
                        "round": reviews_done, "max_rounds": allowed_reviews,
                    }
                    review = hindsight.review(
                        db, hindsight_route, request=prompt,
                        trace=hindsight.build_reverse_trace(messages, _turn_start(messages), plan=prefs.get("plan")),
                        answer=answer_text, should_stop=cancel_event.is_set,
                        tools=sorted(known), cut_short=wrap_up,
                        reasoning_effort="low" if effort else None,
                        session_id=f"phonos-hindsight-{chat['id']}",
                        heavy=turn_heavy, round_num=reviews_done, max_rounds=allowed_reviews,
                        previous_issues=last_revise_review.issues if last_revise_review is not None else None,
                        deterministic_audit=det_audit_block,
                    )
                    if review.usage:
                        _accumulate_usage("judge", review.usage, rounds_inc=1)
                        if last_assistant and last_assistant.get("id"):
                            try:
                                existing_judge = list((last_assistant.get("usage") or {}).get("_judge") or [])
                                existing_judge.append({"model": hindsight_route.model, **review.usage})
                                store.update_message_usage(db, last_assistant["id"], {"_judge": existing_judge})
                                last_assistant["usage"] = {**(last_assistant.get("usage") or {}), "_judge": existing_judge}
                            except Exception:  # noqa: BLE001
                                db.rollback()
                    yield review.as_event()
                    if review.verdict == "ok" and not review.audited:
                        yield {"type": "notice", "text": "Backprop judge check: the judge recorded no checks, so "
                                                         "this answer was not audited."}
                    if review.verdict == "ok" and review.audited and last_revise_review is not None:
                        # Harness2 behavioral contrast: Attempt 1 failed -> Attempt 2 verified clean!
                        prev_lesson = last_revise_review.lesson or {}
                        if prev_lesson.get("cue") and prev_lesson.get("lesson"):
                            try:
                                lessons.record_contrast(
                                    db, cue=prev_lesson["cue"], lesson=prev_lesson["lesson"],
                                    before_issues=last_revise_review.issues,
                                    fix_summary=f"Resolved in feedback round {reviews_done} (score {review.score or 'ok'})",
                                    confidence=prev_lesson.get("confidence") or "medium",
                                    model=hindsight_route.model,
                                )
                            except Exception:  # noqa: BLE001
                                db.rollback()
                    if review.verdict == "revise" and not cancel_event.is_set():
                        sig = hindsight.issue_signature(review.issues, review.root_cause_step)
                        if reviews_done >= 2 and sig and sig == prev_issue_sig:
                            yield {"type": "notice", "text": "Backprop feedback loop stopped: same root-cause "
                                                             "issues repeated after revision."}
                            break
                        prev_issue_sig = sig
                        last_revise_review = review
                        if review.lesson:
                            try:
                                lessons.record(db, cue=review.lesson.get("cue"),
                                               lesson=review.lesson.get("lesson"),
                                               evidence="; ".join(review.issues[:2]),
                                               confidence=review.lesson.get("confidence") or "low",
                                               model=hindsight_route.model)
                            except Exception:  # noqa: BLE001 - a lesson never breaks a turn
                                db.rollback()
                        if turn_heavy and not wrap_up and step >= max_steps - 1 and not revision_bonus_granted:
                            revision_bonus_granted = True
                            max_steps += 3
                            monitor.max_steps = max_steps
                        draft_text = ""
                        pending_revise = True
                        hindsight_revised_this_pass = True
                        messages.append({"role": "assistant", "content": content})
                        advice = feedback.Note("hindsight", "warn", hindsight.note_text(review, cut_short=wrap_up))
                        messages.append({"role": "user", "content": feedback.render([advice])})
                        notes_sent += 1
                        yield {"type": "harness_feedback", "notes": [advice.as_dict()]}
                        continue
                if (not hindsight_revised_this_pass and det_report is not None
                        and det_report.critical_issues and not verifier_revised
                        and not cancel_event.is_set() and not wrap_up):
                    # Deterministic critical violation (e.g. fabricated ID / invalid SMILES / failed job claimed ok):
                    # trigger one targeted self-correction even when LLM hindsight is disabled or skipped.
                    verifier_revised = True
                    draft_text = ""
                    pending_revise = True
                    messages.append({"role": "assistant", "content": content})
                    v_note = feedback.Note(
                        "verifier", "warn",
                        "Deterministic scientific audit found critical issue(s) in your draft answer: "
                        + " | ".join(det_report.critical_issues[:4])
                        + ". Verify with tools or remove/correct every ungrounded ID, broken SMILES, or misreported job status before replying.",
                    )
                    messages.append({"role": "user", "content": feedback.render([v_note])})
                    notes_sent += 1
                    yield {"type": "harness_feedback", "notes": [v_note.as_dict()]}
                    continue
                break

            step += 1
            draft_text = ""
            graph_source_key = model_node_key
            graph_fed_from = []
            if observe:
                calls = _evolve.sanitize_calls(calls)  # add_to_graph, save, show, mark_pareto … forced to false
            entry = {"role": "assistant", "content": content or "", "tool_calls": calls}
            if raw_blocks:
                entry["_raw"] = raw_blocks
            if reasoning_text:
                entry["_reasoning"] = reasoning_text
            messages.append(entry)
            prefetched = {}
            if not cancel_event.is_set():
                prefetched = start_parallel(
                    plan_parallel(calls, available=available, known=known, skip_ids=truncated_ids,
                                  failures=failures, reuse=reuse),
                    tool_ctx, web_enabled=web_enabled, app=app)
            for call in calls:
                function = call.get("function") or {}
                name = str(function.get("name") or "")
                call_id = str(call.get("id"))
                spec = TOOLS.get(name)
                parsed: dict = {}
                problem = ""
                error_kind = ""
                action_id = None
                elapsed_s = None
                ran_parallel = False
                if call_id in truncated_ids:
                    extra_tip = (
                        " For large HTML/Markdown/code outputs, write a tighter version or split edits with "
                        "update_artifact/ws_edit (or let Helios visualize the session)."
                        if name in ("create_artifact", "update_artifact", "ws_write") else ""
                    )
                    problem = (f"Your call to {name} was cut off at the output token limit (max_tokens="
                               f"{max_tokens}), so its arguments are incomplete and it did not run.{extra_tip}")
                    error_kind = "truncated"
                if not problem:
                    try:
                        parsed = toolcalls.parse_arguments(function.get("arguments"))
                    except toolcalls.ArgumentError as exc:
                        problem = f"Your arguments for {name} could not be read ({exc}). Send a valid JSON object."
                        error_kind = "invalid_args"
                if not problem and (spec is None or name not in available):
                    hints = toolcalls.suggest(name, available or known, limit=4)
                    hint_parts = []
                    for hname in hints:
                        hspec = TOOLS.get(hname)
                        hreq = list((hspec.parameters or {}).get("required") or []) if hspec else []
                        hint_parts.append(f"{hname}({', '.join(hreq)})" if hreq else hname)
                    problem = f"There is no tool named '{name}' available here." + (
                        f" Did you mean: {', '.join(hint_parts)}?" if hint_parts else " Call tool_search(query=...) to discover and load tools.")
                    error_kind = "unknown_tool"
                if not problem and name not in known:
                    # A deferred tool called by name: load its pack and run it.
                    added = load_packs([tool_registry.pack_of(spec)])
                    if added:
                        yield {"type": "tools_loaded", "packs": added, "tool_count": len(tools)}
                if not problem:
                    parsed, issues = toolcalls.validate(parsed, spec.parameters)
                    if issues:
                        props = (spec.parameters or {}).get("properties") or {}
                        req_keys = set((spec.parameters or {}).get("required") or [])
                        valid_parts = []
                        for pkey in list(props)[:12]:
                            pspec = props.get(pkey) if isinstance(props.get(pkey), dict) else {}
                            ptype = pspec.get("type") or ""
                            mark = "*" if pkey in req_keys else ""
                            valid_parts.append(f"{pkey}{mark}:{ptype}" if ptype else f"{pkey}{mark}")
                        valid = ", ".join(valid_parts)
                        unknown_keys = [k for k in parsed if props and k not in props][:6]
                        unknown_note = (f" Unexpected parameter(s): {', '.join(unknown_keys)}." if unknown_keys else "")
                        problem = (f"Invalid arguments for {name}: " + "; ".join(issues) + "."
                                   + unknown_note
                                   + (f" Valid parameters (*=required): {valid}." if valid else ""))
                        error_kind = "invalid_args"
                signature = toolcalls.call_signature(name, parsed)
                started = time.monotonic()
                if not problem and failures.get(signature, 0) >= 2:
                    problem = ("This exact call already failed twice in this turn. Do not repeat it; "
                               "change the approach or explain the problem to the user.")
                    error_kind = "blocked_repeat"
                if cancel_event.is_set():
                    # Every announced call still needs a result so the history stays valid.
                    stopped = True
                    result, ok = {"ok": False, "error": "Stopped by the user before this tool ran."}, False
                elif problem:
                    yield {"type": "tool_call", "id": call_id, "name": name, "arguments": parsed,
                           "write": False, "approval": False}
                    try:
                        tc_ge = _graph_event(session_graph.record_tool_call(
                            db, chat["id"], parent_key=model_node_key, call_id=call_id,
                            name=name, arguments=parsed, turn_index=graph_turn_index,
                        ))
                        if tc_ge:
                            yield tc_ge
                    except Exception:  # noqa: BLE001
                        db.rollback()
                    result, ok = {"ok": False, "error": problem}, False
                else:
                    ask_why = autonomy.approval_reason(free, spec, parsed, tool_ctx) if spec is not None else ""
                    needs_approval = bool(ask_why)
                    observe_denied = bool(observe and needs_approval)
                    if observe_denied:
                        needs_approval = False  # nobody is there to click: no approval card and no 600 s wait
                    yield {
                        "type": "tool_call",
                        "id": call_id,
                        "name": name,
                        "arguments": parsed,
                        "write": bool(spec and spec.mutates),
                        "approval": needs_approval,
                        "parallel": call_id in prefetched,
                    }
                    try:
                        tc_ge = _graph_event(session_graph.record_tool_call(
                            db, chat["id"], parent_key=model_node_key, call_id=call_id,
                            name=name, arguments=parsed, turn_index=graph_turn_index,
                            write=bool(spec and spec.mutates), approval=needs_approval,
                        ))
                        if tc_ge:
                            yield tc_ge
                    except Exception:  # noqa: BLE001
                        db.rollback()
                    result = None
                    ok = True
                    if observe_denied:
                        result, ok = {"ok": False, "error": f"{name} needs approval, and an AutoEvolve episode runs "
                                                             f"unattended. It did not run. {ask_why}",
                                      "hint": "Nobody is there to approve it. Do not retry it or work around it; "
                                              "continue with the read-only tools."}, False
                        error_kind = "permission"
                    # -- approval gate ------------------------------------------------
                    if needs_approval:
                        approval_id = approvals.create(chat["id"])
                        approval_summary = _approval_summary(name, parsed)
                        yield {
                            "type": "approval",
                            "approval_id": approval_id,
                            "id": call_id,
                            "name": name,
                            "summary": approval_summary,
                            "reason": ask_why,
                            "arguments": parsed,
                        }
                        try:
                            ap_ge = _graph_event(session_graph.record_approval(
                                db, chat["id"], call_id=call_id, approval_id=approval_id,
                                name=name, summary=approval_summary, decision=None,
                                turn_index=graph_turn_index,
                            ))
                            if ap_ge:
                                yield ap_ge
                        except Exception:  # noqa: BLE001
                            db.rollback()
                        decision = None
                        waited = 0.0
                        last_ping = time.monotonic()
                        while decision is None and waited < APPROVAL_TIMEOUT_S:
                            if cancel_event.is_set():
                                break
                            decision = approvals.poll(approval_id)
                            if decision is None:
                                pause(0.3)
                                waited += 0.3
                                if time.monotonic() - last_ping > 10:
                                    last_ping = time.monotonic()
                                    yield {"type": "ping"}
                        approvals.discard(approval_id)
                        final_decision = decision or ("stopped" if cancel_event.is_set() else "timeout")
                        yield {"type": "approval_result", "approval_id": approval_id, "id": call_id,
                               "decision": final_decision}
                        try:
                            ap_ge2 = _graph_event(session_graph.record_approval(
                                db, chat["id"], call_id=call_id, approval_id=approval_id,
                                name=name, summary=approval_summary, decision=final_decision,
                                turn_index=graph_turn_index,
                            ))
                            if ap_ge2:
                                yield ap_ge2
                        except Exception:  # noqa: BLE001
                            db.rollback()
                        if decision != "approve":
                            reason = {
                                "deny": "The user denied this action. Do not retry it; ask what to do instead.",
                                None: "No decision was made in time; the action did not run.",
                            }.get(decision, "The action did not run.")
                            error_kind = "denied" if decision == "deny" else "approval_timeout"
                            if cancel_event.is_set():
                                stopped = True
                                reason = "Stopped by the user before this tool ran."
                            result, ok = {"ok": False, "error": reason, "denied": decision == "deny"}, False
                    # Reserve only after approval. Repeated reads and plan edits remain independent.
                    if result is None and cancel_event.is_set():
                        stopped = True
                        result, ok = {"ok": False, "error": "Stopped before dispatch."}, False
                    if result is None and run_id is not None:
                        guarded = bool(spec and (spec.mutates or spec.write or spec.approval or spec.action)
                                       and name != "update_plan")
                        action_id, prior = runlog.start(db, run_id, user_message["id"], step,
                                                       name, signature, guarded)
                        if prior is not None:
                            result, ok = {"ok": False, "prior_status": prior.get("state"),
                                          "prior_message_id": prior.get("message_id"),
                                          "error": "This action was already attempted for this request. "
                                                   "Check its outcome. Do not repeat it."}, False
                            error_kind = "duplicate_action"
                    # -- subagents (streamed) ---------------------------------------
                    if result is None and spec is not None and spec.special == "delegate" and app is not None:
                        try:
                            tasks = parse_delegate_args(name, parsed, sub_max_parallel)
                        except ToolError as exc:
                            result, ok = {"ok": False, "error": str(exc)}, False
                            error_kind = "invalid_args"
                        else:
                            results: list[dict] = []
                            try:
                                avoid_names = session_graph.used_subagent_codenames(db, chat["id"])
                            except Exception:  # noqa: BLE001
                                avoid_names = set()
                            for event in subagents.run_many(
                                app=app, user=user, tasks=tasks, profile_id=sub_profile_arg, model=sub_model,
                                web_enabled=web_enabled, reasoning_effort=None,
                                should_stop=cancel_event.is_set, page_context=context,
                                id_prefix=f"{call_id}", max_tokens=max_tokens, scope=scope, chat_id=chat["id"],
                                routes=extras.get("sub_routes"), fallback=extras.get("sub_fallback"),
                                tool_mode=tool_mode, avoid_codenames=avoid_names,
                                max_parallel=sub_max_parallel, sub_max_steps=sub_max_steps,
                            ):
                                if event.get("type") == "_results":
                                    results = event["results"]
                                else:
                                    yield {**event, "call_id": call_id}
                                    try:
                                        etype = event.get("type")
                                        sge = None
                                        if etype == "subagent_start":
                                            sge = _graph_event(session_graph.record_subagent_start(
                                                db, chat["id"], parent_call_id=call_id,
                                                sub_id=str(event.get("sub_id") or ""),
                                                role=str(event.get("role") or "general"),
                                                role_label=str(event.get("role_label") or event.get("role") or "Helper"),
                                                task=str(event.get("task") or ""),
                                                model=str(event.get("model") or sub_model),
                                                codename=str(event.get("codename") or ""),
                                                turn_index=graph_turn_index,
                                            ))
                                        elif etype == "subagent_tool":
                                            sge = _graph_event(session_graph.record_subagent_tool(
                                                db, chat["id"],
                                                sub_id=str(event.get("sub_id") or ""),
                                                tool_index=int(event.get("tool_index") or 1),
                                                name=str(event.get("name") or "tool"),
                                                arguments=event.get("arguments") if isinstance(event.get("arguments"), dict) else {},
                                                result={"summary": event.get("summary") or ""},
                                                ok=bool(event.get("ok", True)),
                                                summary=str(event.get("summary") or ""),
                                                preview=str(event.get("preview") or ""),
                                                duration_s=event.get("duration_s"),
                                                turn_index=graph_turn_index,
                                            ))
                                        elif etype == "subagent_done":
                                            sid_done = str(event.get("sub_id") or "")
                                            if sid_done:
                                                graph_fed_from.append(f"subagent:{sid_done}")
                                            sge = _graph_event(session_graph.record_subagent_done(
                                                db, chat["id"],
                                                sub_id=str(event.get("sub_id") or ""),
                                                ok=bool(event.get("ok", True)),
                                                answer=str(event.get("answer") or ""),
                                                error=str(event.get("error") or ""),
                                                duration_s=event.get("duration_s"),
                                                steps=int(event.get("steps") or 0),
                                                tools_used=event.get("tools_list") if isinstance(event.get("tools_list"), list) else event.get("tools_used"),
                                                turn_index=graph_turn_index,
                                            ))
                                        if sge:
                                            yield sge
                                        if etype == "subagent_tool" and event.get("graph_changed"):
                                            yield {"type": "graph_changed", "tool": str(event.get("name") or "subagent"),
                                                   "subagent": str(event.get("codename") or ""), "auto": True}
                                    except Exception:  # noqa: BLE001
                                        db.rollback()
                            used_subagents = True
                            sub_usage_records = []
                            for sub_res in results or []:
                                if isinstance(sub_res, dict) and isinstance(sub_res.get("usage"), dict):
                                    su = dict(sub_res["usage"])
                                    sub_rounds = max(1, int(sub_res.get("steps") or 1))
                                    _accumulate_usage("subagents", su, rounds_inc=sub_rounds)
                                    sub_usage_records.append({
                                        "model": str(sub_res.get("model") or sub_model or model),
                                        "rounds": sub_rounds,
                                        **su,
                                    })
                            if sub_usage_records and assistant and assistant.get("id"):
                                try:
                                    existing_subs = list((assistant.get("usage") or {}).get("_subagents") or [])
                                    existing_subs.extend(sub_usage_records)
                                    store.update_message_usage(db, assistant["id"], {"_subagents": existing_subs})
                                    assistant["usage"] = {**(assistant.get("usage") or {}), "_subagents": existing_subs}
                                except Exception:  # noqa: BLE001
                                    db.rollback()
                            result = delegate_result(results, ctx=tool_ctx,
                                                     save=bool(parsed.get("save_as_artifacts")))
                            ok = bool(result.get("ok"))
                    # -- hierarchical Tier-1 Team Leads (streamed, spawning Tier-2 Leaves) --
                    if result is None and spec is not None and spec.special == "team_lead" and app is not None:
                        try:
                            lead_specs = teams.parse_team_args(name, parsed, teams.MAX_PARALLEL_LEADS)
                        except ToolError as exc:
                            result, ok = {"ok": False, "error": str(exc)}, False
                            error_kind = "invalid_args"
                        else:
                            lead_results: list[dict] = []
                            try:
                                avoid_names = session_graph.used_subagent_codenames(db, chat["id"])
                            except Exception:  # noqa: BLE001
                                avoid_names = set()
                            for event in teams.run_many_leads(
                                app=app, user=user, specs=lead_specs,
                                lead_routes=lead_routes, sub_routes=extras.get("sub_routes"),
                                sub_profile=sub_profile_arg, sub_model=sub_model,
                                fallback=extras.get("sub_fallback"), web_enabled=web_enabled,
                                reasoning_effort=effort, should_stop=cancel_event.is_set,
                                page_context=context, max_tokens=max_tokens, scope=scope,
                                chat_id=chat["id"], tool_mode=tool_mode,
                                avoid_codenames=avoid_names, max_parallel=teams.MAX_PARALLEL_LEADS,
                                lead_max_steps=lead_max_steps, lead_max_children=lead_max_children,
                                lead_max_jobs=lead_max_jobs, sub_max_steps=sub_max_steps,
                                free=free, exec_extras=extras, tier_plan=tier_plan,
                            ):
                                if event.get("type") == "_results":
                                    lead_results = event["results"]
                                else:
                                    yield {**event, "call_id": call_id}
                                    try:
                                        etype = event.get("type")
                                        sge = None
                                        if etype == "subagent_start":
                                            sge = _graph_event(session_graph.record_subagent_start(
                                                db, chat["id"], parent_call_id=call_id,
                                                sub_id=str(event.get("sub_id") or ""),
                                                role=str(event.get("role") or "literature_lead"),
                                                role_label=str(event.get("role_label") or event.get("role") or "Team Lead"),
                                                task=str(event.get("task") or ""),
                                                model=str(event.get("model") or model),
                                                codename=str(event.get("codename") or ""),
                                                turn_index=graph_turn_index,
                                                parent_sub_id=str(event.get("parent_sub_id") or ""),
                                                is_team_lead=bool(event.get("is_team_lead")),
                                                tier=event.get("tier"),
                                            ))
                                        elif etype == "subagent_tool":
                                            sge = _graph_event(session_graph.record_subagent_tool(
                                                db, chat["id"],
                                                sub_id=str(event.get("sub_id") or ""),
                                                tool_index=int(event.get("tool_index") or 1),
                                                name=str(event.get("name") or "tool"),
                                                arguments=event.get("arguments") if isinstance(event.get("arguments"), dict) else {},
                                                result={"summary": event.get("summary") or ""},
                                                ok=bool(event.get("ok", True)),
                                                summary=str(event.get("summary") or ""),
                                                preview=str(event.get("preview") or ""),
                                                duration_s=event.get("duration_s"),
                                                turn_index=graph_turn_index,
                                            ))
                                        elif etype == "subagent_done":
                                            sid_done = str(event.get("sub_id") or "")
                                            if sid_done and event.get("is_team_lead"):
                                                graph_fed_from.append(f"subagent:{sid_done}")
                                            sge = _graph_event(session_graph.record_subagent_done(
                                                db, chat["id"],
                                                sub_id=sid_done,
                                                ok=bool(event.get("ok", True)),
                                                answer=str(event.get("answer") or ""),
                                                error=str(event.get("error") or ""),
                                                duration_s=event.get("duration_s"),
                                                steps=int(event.get("steps") or 0),
                                                tools_used=event.get("tools_list") if isinstance(event.get("tools_list"), list) else event.get("tools_used"),
                                                turn_index=graph_turn_index,
                                            ))
                                        if sge:
                                            yield sge
                                    except Exception:  # noqa: BLE001
                                        db.rollback()
                            used_subagents = True
                            lead_usage_records = []
                            for lres in lead_results or []:
                                if isinstance(lres, dict) and isinstance(lres.get("usage"), dict):
                                    lu = dict(lres["usage"])
                                    lrounds = max(1, int(lres.get("steps") or 1))
                                    _accumulate_usage("subagents", lu, rounds_inc=lrounds)
                                    lead_usage_records.append({
                                        "model": str(lres.get("model") or model),
                                        "rounds": lrounds,
                                        "tier": 1,
                                        **lu,
                                    })
                            if lead_usage_records and assistant and assistant.get("id"):
                                try:
                                    existing_subs = list((assistant.get("usage") or {}).get("_subagents") or [])
                                    existing_subs.extend(lead_usage_records)
                                    store.update_message_usage(db, assistant["id"], {"_subagents": existing_subs})
                                    assistant["usage"] = {**(assistant.get("usage") or {}), "_subagents": existing_subs}
                                except Exception:  # noqa: BLE001
                                    db.rollback()
                            result = teams.team_result(lead_results, ctx=tool_ctx,
                                                       save=bool(parsed.get("save_as_artifacts")))
                            ok = bool(result.get("ok"))
                    # -- waiting on a job (keeps the stream alive with pings) ----------
                    if result is None and spec is not None and spec.special == "wait":
                        from .bio_tools import poll_job

                        try:
                            for item in poll_job(tool_ctx, parsed):
                                if isinstance(item, dict):
                                    result = item
                                else:
                                    yield {"type": "ping"}
                            ok = bool(result and not result.get("failed"))
                        except ToolError as exc:
                            result, ok = {"ok": False, "error": str(exc)}, False
                        if result is None:
                            result, ok = {"ok": False, "error": "The job could not be read."}, False
                        elif ok and not result.get("finished"):
                            result["still_running"] = True
                            result.setdefault("hint", "The job is still running. Wait once more if the user "
                                                      "expects the result now; otherwise tell them it continues "
                                                      "in the background.")
                    # -- identical read-only call earlier in this turn: reuse it ---------
                    if result is None and signature in reuse:
                        first_step, cached = reuse[signature]
                        result = dict(cached)
                        result["reused"] = True
                        result["note"] = (f"[harness] Same call as in step {first_step} of this turn; the result was "
                                          "reused, not fetched again. Use it instead of repeating the call.")
                        ok = True
                    # -- started in parallel with the step's other lookups -------------
                    future = prefetched.pop(call_id, None)
                    if result is None and future is not None:
                        done = None
                        last_ping = time.monotonic()
                        while done is None:
                            if cancel_event.is_set():
                                break
                            try:
                                done = future.result(timeout=0.5)
                            except FutureTimeout:
                                if cancel_event.is_set():
                                    break
                                if time.monotonic() - last_ping >= PARALLEL_PING_S:
                                    last_ping = time.monotonic()
                                    yield {"type": "ping"}
                        if done is None:
                            stopped = True
                            result, ok = {"ok": False, "error": "Stopped by the user while this tool ran."}, False
                        elif not done["touched"]:
                            kind, value = done["outcome"]
                            ran_parallel, elapsed_s = True, done["elapsed"]
                            if kind == "ok":
                                result = value
                                ok = bool(result.get("ok", True))
                            elif kind == "tool_error":
                                result, ok = {"ok": False, "error": str(value)}, False
                                error_kind = getattr(value, "kind", "") or ""
                            else:
                                result, ok = {"ok": False, "error": f"The tool crashed: {type(value).__name__}: "
                                                                     f"{value}"}, False
                                error_kind = "tool_crash"
                        # touched: the tool needed the database after all; run it normally below.
                    # -- normal tools -----------------------------------------------
                    if result is None:
                        tool_ctx.extras["current_call_id"] = call_id
                        try:
                            result = execute_tool(tool_ctx, name, parsed, web_enabled=web_enabled)
                            ok = bool(result.get("ok", True))
                        except ToolError as exc:
                            result = {"ok": False, "error": str(exc)}
                            error_kind = getattr(exc, "kind", "") or ""
                            ok = False
                        except Exception as exc:  # noqa: BLE001 - a broken tool must not end the turn
                            db.rollback()
                            result = {"ok": False, "error": f"The tool crashed: {type(exc).__name__}: {exc}"}
                            error_kind = "tool_crash"
                            ok = False
                if not isinstance(result, dict):
                    result = {"ok": ok, "result": result}
                if spec is not None and (spec.mutates or spec.approval or spec.write or spec.action):
                    # Even a failed command can have written files before exiting.
                    reuse.clear()
                if ok:
                    failures.pop(signature, None)
                if not ok:
                    failures[signature] = failures.get(signature, 0) + 1
                    result["ok"] = False
                    feedback.annotate_error(result, error_kind)
                elif tool_registry.reusable(spec) and not result.get("reused") and signature not in reuse:
                    reuse[signature] = (step, {k: v for k, v in result.items() if not str(k).startswith("_")})
                artifact_events = []
                images = result.pop("_images", None)
                if images:
                    result.setdefault("images", f"{len(images)} image(s) attached" if vision else
                                      f"{len(images)} image(s) not shown: this model does not take images")
                single = result.pop("_artifact_event", None)
                artifact_events = [e for e in [single, *(result.pop("_artifact_events", None) or [])]
                                   if isinstance(e, dict)]
                for ae in artifact_events:
                    if str(ae.get("kind") or "").lower() in helios.VISUAL_KINDS:
                        orchestrator_visual_artifacts += 1
                helios_sig = result.pop("_helios_signal", None)
                if isinstance(helios_sig, dict) and ok:
                    h_act = str(helios_sig.get("action") or "")
                    if h_act == "suppress_turn":
                        helios_suppressed = True
                    elif h_act == "pause":
                        helios_suppressed = True
                        helios_mode = "off"
                    elif h_act == "resume":
                        helios_suppressed = False
                        helios_mode = "auto"
                    elif h_act == "refresh":
                        helios_suppressed = False
                        helios_force_refresh = True
                        if helios_sig.get("focus"):
                            helios_focus = str(helios_sig["focus"])
                new_packs = result.pop("load_packs", None) if ok else None
                totals["tool_calls"] += 1
                if not ok:
                    totals["tool_errors"] += 1
                monitor.record(step, name, signature, ok, result, category=spec.category if spec else "")
                content_for_model = store.trim_result(result)
                duration = elapsed_s if elapsed_s is not None else time.monotonic() - started
                outcome = "cached" if result.get("reused") else ("ok" if ok else "failed")
                tool_message = store.add_message(
                    db, chat["id"], "tool", content_for_model,
                    tool_call_id=call_id, name=name, action_id=action_id,
                    receipt={"duration_ms": int(duration * 1000), "state": outcome,
                             "error_kind": str(result.get("error_kind") or "")[:64],
                             "refs": runlog.refs_for(result, artifact_events)},
                )
                tool_entry = {
                    "role": "tool",
                    "tool_call_id": call_id,
                    "_name": name,
                    "content": content_for_model,
                }
                if images and vision:
                    tool_entry["_images"] = [img for img in images if isinstance(img, dict)][:4]
                messages.append(tool_entry)
                summary = result.get("summary") or result.get("error") or ""
                receipt = {"tool": name[:80], "step": step, "message_id": tool_message["id"],
                           "ok": ok, "summary": str(summary)[:160], "action_id": action_id,
                           "write": bool(spec and (spec.mutates or spec.write or spec.action))}
                if not ok:
                    receipt["error_kind"] = result["error_kind"]
                elif not result.get("reused"):
                    refs = feedback.result_refs(result)
                    if refs:
                        receipt["refs"] = refs
                last_calls.append(receipt)
                action = result.get("client_action")
                if isinstance(action, dict) and action.get("type") == "plan":
                    prefs = store.set_prefs(db, user["id"], chat["id"], {"plan": action.get("steps")})
                    yield {"type": "plan", "steps": action.get("steps") or []}
                    try:
                        pl_ge = _graph_event(session_graph.record_plan(
                            db, chat["id"], action.get("steps") or [], turn_index=graph_turn_index,
                        ))
                        if pl_ge:
                            yield pl_ge
                    except Exception:  # noqa: BLE001
                        db.rollback()
                    action = None
                if result.get("change_id") or result.get("files_changed") or result.get("files_deleted"):
                    yield {"type": "workspace_changed", "tool": name}
                if result.get("graph_changed"):
                    yield {"type": "graph_changed", "tool": name}
                elif ok and (scope is None or getattr(scope, "writable", False)):
                    try:
                        from . import graph as project_graph

                        kg_scope = project_graph.scope_key(
                            project_id=getattr(scope, "project_id", None),
                            user_id=int(user["id"]),
                        )
                        kg_out = project_graph.sync_from_tool_result(
                            db,
                            scope=kg_scope,
                            chat_id=chat["id"],
                            project_id=getattr(scope, "project_id", None),
                            project_name=getattr(scope, "name", "") or "",
                            tool_name=name,
                            arguments=parsed,
                            result=result,
                        )
                        if kg_out:
                            yield {"type": "graph_changed", "tool": name, "auto": True}
                    except Exception:  # noqa: BLE001
                        db.rollback()
                if ok and result.get("journal_changed"):
                    yield {"type": "journal_changed", "tool": name}
                if ok and spec is not None and spec.category == "Literature" and spec.mutates:
                    yield {"type": "library_changed", "tool": name}
                for artifact_event in artifact_events:
                    yield {**artifact_event, "call_id": call_id}
                dur_s = elapsed_s if elapsed_s is not None else (time.monotonic() - started)
                res_preview = store.preview(result)
                yield {
                    "type": "tool_result",
                    "id": call_id,
                    "name": name,
                    "ok": ok,
                    "summary": summary,
                    "preview": res_preview,
                    "client_action": action,
                    "message_id": tool_message["id"],
                    "duration_ms": int(dur_s * 1000),
                    "parallel": ran_parallel,
                }
                graph_fed_from.append(f"tool:{call_id}")
                try:
                    tr_ge = _graph_event(session_graph.record_tool_result(
                        db, chat["id"], call_id=call_id, name=name, arguments=parsed,
                        result=result, ok=ok, summary=str(summary or ""), preview=res_preview,
                        duration_s=round(dur_s, 2), turn_index=graph_turn_index,
                    ))
                    if tr_ge:
                        yield tr_ge
                except Exception:  # noqa: BLE001
                    db.rollback()
                if new_packs:
                    added = load_packs(new_packs)
                    if added:
                        yield {"type": "tools_loaded", "packs": added, "tool_count": len(tools)}
            if stopped:
                break
            if step % 5 == 0 or step == max_steps:
                save_progress("in_progress")
            # -- system feedback for the next step ------------------------------------------
            eff_budget = effective_budget()
            ratio = (total_size(messages) / eff_budget) if eff_budget > 0 else None
            notes = monitor.end_step(step, plan=prefs.get("plan"), context_ratio=ratio)
            if notes and step < max_steps:
                messages.append({"role": "user", "content": feedback.render(notes)})
                notes_sent += len(notes)
                yield {"type": "harness_feedback", "notes": [note.as_dict() for note in notes]}
            clock_note = turn_clock.note()
            if clock_note and step < max_steps and not wrap_up:
                messages.append({"role": "user", "content": clock_note})
        # -- finalize parallel Helios Session Visualizer (if active and not yielded to orchestrator) --
        if not stopped and not cancel_event.is_set() and helios_route is not None:
            h_ok, h_reason = helios.should_run(
                mode=helios_mode,
                orchestrator_visual_artifacts=orchestrator_visual_artifacts,
                suppressed=helios_suppressed,
                answer_text=helios_final_answer or full_text,
                tool_steps=step,
                tool_calls=totals["tool_calls"],
                force=helios_force_refresh,
                route_source=helios_route.source,
            )
            if not h_ok:
                if h_reason in ("orchestrator_handled_visuals", "suppressed_by_orchestrator"):
                    yield {
                        "type": "helios", "status": "deferred", "reason": h_reason,
                        "model": helios_route.model, "alias_name": helios_route.alias_name,
                    }
            else:
                final_fp = hindsight.answer_key(helios_final_answer or full_text)
                if helios_future is None or helios_future_fp != final_fp:
                    if _start_helios_bg(helios_final_answer or full_text, final_fp):
                        yield {
                            "type": "helios", "status": "running",
                            "model": helios_route.model, "alias_name": helios_route.alias_name,
                        }
                if helios_future is not None:
                    h_res = None
                    last_hping = time.monotonic()
                    while h_res is None:
                        if cancel_event.is_set():
                            break
                        try:
                            h_res = helios_future.result(timeout=0.5)
                        except FutureTimeout:
                            if time.monotonic() - last_hping >= PARALLEL_PING_S:
                                last_hping = time.monotonic()
                                yield {"type": "ping"}
                    if h_res is not None:
                        if h_res.usage:
                            _accumulate_usage("helios", h_res.usage, rounds_inc=1)
                            if last_assistant and last_assistant.get("id"):
                                try:
                                    existing_h = list((last_assistant.get("usage") or {}).get("_helios") or [])
                                    existing_h.append({"model": helios_route.model, **h_res.usage})
                                    store.update_message_usage(db, last_assistant["id"], {"_helios": existing_h})
                                    last_assistant["usage"] = {**(last_assistant.get("usage") or {}), "_helios": existing_h}
                                except Exception:  # noqa: BLE001
                                    db.rollback()
                        if h_res.status == "done" and h_res.html:
                            try:
                                existing_uid = str(prefs.get("helios_artifact_uid") or "").strip() or None
                                h_item, h_art_event = helios.save_canvas(
                                    db,
                                    user_id=user["id"],
                                    chat_id=chat["id"],
                                    project_id=getattr(scope, "project_id", None) if scope is not None else chat.get("project_id"),
                                    title=h_res.title,
                                    html_doc=h_res.html,
                                    model_label=h_res.alias_name or h_res.model,
                                    existing_uid=existing_uid,
                                )
                                h_res.uid = str(h_item.get("uid") or "")
                                h_res.version = int(h_item.get("version") or 1)
                                if h_res.uid and h_res.uid != existing_uid:
                                    prefs = store.set_prefs(db, user["id"], chat["id"], {"helios_artifact_uid": h_res.uid})
                                yield h_art_event
                            except Exception:  # noqa: BLE001
                                db.rollback()
                        yield h_res.as_event()
        if stopped:
            save_progress("stopped")
        elif wrap_up:
            save_progress("step_limit")
        elif had_checkpoint:
            prefs = store.set_prefs(db, user["id"], chat["id"], {"checkpoint": None})
        final_ctx_chars = total_size(messages) + (0 if text_tools else tools_size(tools))
        final_ctx_budget = budget
        final_ctx_pct = round((final_ctx_chars / final_ctx_budget) * 100.0, 1) if final_ctx_budget > 0 else None
        yield {
            "type": "done",
            "chat_id": chat["id"],
            "steps": min(step, max_steps),
            "stopped": stopped,
            "model": model,
            "step_limit": wrap_up,
            "resumed": resume,
            "verification_warnings": len(verification_warnings),
            "can_continue": wrap_up,
            "text_tools": text_tools,
            "fallback": using_fallback,
            **({"fallback_hops": fallback_hops} if fallback_hops else {}),
            "continuations": continuations,
            "extensions": extensions,
            "nudges": nudges,
            "recoveries": recoveries,
            "feedback_notes": notes_sent,
            "packs": sorted(packs_loaded) if tool_loading != "all" else [],
            "stats": {
                **totals,
                "by_role": role_totals,
                "duration_s": round(time.monotonic() - turn_started, 1),
                "context_chars": final_ctx_chars,
                "context_budget": final_ctx_budget,
                "context_pct": final_ctx_pct,
                "feedback_rounds": reviews_done,
                "heavy_task": turn_heavy,
                "tiers": tiers.describe(tier_plan),
            },
        }
    finally:
        if helios_pool is not None:
            try:
                helios_pool.shutdown(wait=False)
            except Exception:  # noqa: BLE001
                pass
        if live_model_key:
            try:
                session_graph.clear_live_model_step(db, chat["id"], live_model_key)
            except Exception:  # noqa: BLE001
                db.rollback()
        if stopped:
            if full_text and last_assistant is None:
                store.add_message(
                    db, chat["id"], "assistant", full_text,
                    model=model, interrupted=True,
                )
            elif last_assistant is not None:
                db.execute(
                    "UPDATE phonos_agent_messages SET interrupted = 1 WHERE id = %s",
                    (last_assistant["id"],),
                )
        store.touch(db, chat["id"])
        if scope is not None and not observe:
            try:
                from . import transcripts

                fresh = store.get_chat(db, user["id"], chat["id"]) or chat
                if transcripts.save(db, fresh, scope, user.get("username") or ""):
                    from . import chat_graph_sync

                    chat_graph_sync.sync_chat(db, fresh, turn=graph_turn_index)
            except Exception:  # noqa: BLE001 - the transcript must never break a turn
                db.rollback()
