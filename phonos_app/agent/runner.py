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
from . import approvals, autonomy, boundary, feedback, harness, routing, session_graph, settings as agent_settings, store, subagents, toolcalls
from . import tools as tool_registry
from .concurrency import pause
from .context_budget import compact_history, compact_turn, total_size
from .cowork_tools import delegate_result, parse_delegate_args
from . import llm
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
    """No error streak, and one of the last two steps produced new information."""
    if monitor.streak >= feedback.STREAK:
        return False
    recent = sorted(monitor.step_new)[-2:]
    return any(monitor.step_new.get(s) for s in recent)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def permission_mode(settings: dict, prefs: dict) -> str:
    """``ask`` | ``smart`` | ``auto`` for approval-gated tools (see ``autonomy``)."""
    return autonomy.resolve(settings, prefs).permission


def resolve_privilege_level(settings: dict, prefs: dict, chat: dict | None = None) -> str:
    return autonomy.resolve(settings, prefs, chat).level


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
                  packs_loaded: set[str] | None = None, browser_ready: bool = False, knowledge: str = "",
                  extra_session: str = "", max_steps: int | None = None) -> str:
    """The assembled system prompt (harness + session + rules + operator instruction)."""
    current = settings if settings is not None else agent_settings.read_settings(db)
    prefs = prefs or {}
    free = autonomy.resolve(current, prefs, chat, user)
    if max_steps is None:
        max_steps = turn_steps(current, free)
    return harness.build(
        db, user, chat, context, settings=current, prefs=prefs, shell_ready=shell_ready, scope=scope,
        mode=free.permission, max_steps=max_steps, tools=tools, text_tools=text_tools,
        model=model, packs_loaded=packs_loaded, browser_ready=browser_ready, knowledge=knowledge,
        extra_session=extra_session,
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


def _summary_writer(db, *, model: str, info: dict, profile_arg):
    """A ``complete(system, text)`` callable for chat summaries using the chat's own endpoint."""
    from . import llm

    def complete(system: str, text: str) -> str | None:
        parts: list[str] = []
        for event in llm.stream_completion(db=db, model=model, info=info, profile_id=profile_arg,
                                           messages=[{"role": "system", "content": system},
                                                     {"role": "user", "content": text}],
                                           temperature=0.1, timeout_s=60, max_tokens=900, deadline_s=60):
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
    """Drop provider-specific replay blocks (thinking signatures) before switching models."""
    return [{k: v for k, v in m.items() if k != "_raw"} if "_raw" in m else m for m in messages]


def _checkpoint(steps: int, plan, last_calls: list[dict], reason: str) -> dict:
    return {
        "reason": reason,
        "steps": steps,
        "open_steps": [str(p.get("step"))[:200] for p in feedback.open_plan_steps(plan)][:12],
        "last_calls": last_calls[-8:],
        "ts": _now().isoformat(timespec="seconds"),
    }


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
    settings = agent_settings.read_settings(db)
    prefs = store.get_prefs(db, chat["id"])
    orchestrator = routing.chat_route(db, settings, chat, prefs)  # chat's choice, else the admin default
    profile_id, model = orchestrator.profile, orchestrator.model
    effort = str(prefs.get("effort") or settings.get("reasoning_effort") or "")
    free = autonomy.resolve(settings, prefs, chat, user)
    mode = free.permission
    settings = routing.with_chat_agents(db, settings, prefs)
    scope = None
    if chat.get("project_id"):
        from . import project_scope

        try:
            scope = project_scope.resolve(db, user, chat["project_id"])
        except project_scope.ScopeError as exc:
            yield {"type": "error", "detail": f"This chat's project is not available: {exc}"}
            return
        # Tools default to the open entity: make the chat's project that entity unless the
        # page already points at something inside it (a job or file).
        context = dict(boundary.page(db, scope.project_id, context) or {})
        settings = {**settings, "exec_backend": "sandbox"}  # the project's own container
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
    title = store.auto_title(chat, prompt)
    if title != chat.get("title"):
        db.execute(
            "UPDATE phonos_agent_chats SET title = %s, updated_at = CURRENT_TIMESTAMP WHERE id = %s",
            (title, chat["id"]),
        )
    stored_prompt = prompt
    if attached:
        from .attachments import block as attachment_block

        stored_prompt = prompt + attachment_block(attached)
    user_message = store.add_message(db, chat["id"], "user", stored_prompt)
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
        detail = "No model is selected. Pick one in the composer, or an administrator can set one in Copilot settings."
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
    shell_enabled = bool(settings.get("shell_enabled", True))
    shell_ready = False
    if is_admin and shell_enabled and not onboarding_mode:
        from .shell_exec import availability

        shell_ready = bool(availability(True).get("available"))
    browser_ready = False
    if settings.get("browser_enabled") and web_enabled and not onboarding_mode:
        from . import browser as browser_mod

        browser_ready = bool(browser_mod.availability(is_admin).get("available"))
    tool_loading = str(settings.get("tool_loading") or "deferred")
    packs_loaded: set[str] = set(prefs.get("tools_loaded") or []) | tool_registry.packs_for_turn(prompt, context)
    if (privilege_level == "ui_pilot" and not is_baller) or onboarding_mode:
        packs_loaded.add("ui_pilot")  # smart and Baller chats load it when the message or the model asks for it
    if superadmin:
        packs_loaded.add("admin")
    packs_loaded &= set(tool_registry.PACKS)
    available_specs = tool_registry.available_specs(
        web_enabled=web_enabled, is_admin=is_admin, shell_enabled=shell_enabled and shell_ready,
        browser_enabled=browser_ready, privilege_level=privilege_level, superadmin=superadmin,
        onboarding_mode=onboarding_mode, exclude=boundary.hidden_tools(scope))
    available = {spec.name for spec in available_specs}

    def offered_tools() -> list[dict]:
        return schemas_for(web_enabled=web_enabled, is_admin=is_admin, shell_enabled=shell_enabled and shell_ready,
                           packs=None if (tool_loading == "all" or onboarding_mode) else packs_loaded,
                           browser_enabled=browser_ready, privilege_level=privilege_level, superadmin=superadmin,
                           onboarding_mode=onboarding_mode, exclude=boundary.hidden_tools(scope))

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
            _summary_writer(db, model=model, info=info, profile_arg=profile_arg))
        if chat_digest and chat_digest.get("upto") != before:
            yield {"type": "context", "summarized": True, "detail": "Earlier turns of this chat were summarized."}
    except Exception:  # noqa: BLE001 - a summary must never block the turn
        db.rollback()

    def build_system() -> str:
        return system_prompt(db, user, chat, context, prefs=prefs, shell_ready=shell_ready, scope=scope,
                             tools=tools, text_tools=text_tools, settings=settings, model=model,
                             packs_loaded=None if tool_loading == "all" else packs_loaded,
                             browser_ready=browser_ready, knowledge=knowledge,
                             extra_session=journal_text + chat_summary.prompt_block(chat_digest),
                             max_steps=prompt_steps)

    messages = [{"role": "system", "content": build_system()}]
    history = store.history(db, chat["id"], agent_settings.numeric(settings, "history_messages", 24, int),
                            turns=history_turns)
    budget = agent_settings.numeric(settings, "context_chars", 160_000, int)
    history, dropped = compact_history(history, max(0, budget - len(messages[0]["content"])))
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
    db.commit()
    if dropped:
        yield {"type": "context", "dropped_messages": dropped,
               "detail": f"{dropped} older message(s) were left out to fit the context budget."}
    totals = {"prompt_tokens": 0, "completion_tokens": 0, "cache_read_tokens": 0, "cache_write_tokens": 0,
              "reasoning_tokens": 0, "tool_calls": 0, "tool_errors": 0, "retries": 0}
    turn_started = time.monotonic()

    temperature = agent_settings.numeric(settings, "temperature", 0.2, float)
    timeout_s = agent_settings.numeric(settings, "timeout_s", 180, int)
    max_tokens = agent_settings.numeric(settings, "max_tokens", 8192, int)
    auto_continue = True if is_baller else bool(settings.get("auto_continue", True))
    max_extensions = autonomy.BALLER_EXTENSIONS if is_baller else MAX_EXTENSIONS
    max_continuations = autonomy.BALLER_CONTINUATIONS if is_baller else MAX_CONTINUATIONS
    sub_max_parallel = autonomy.BALLER_PARALLEL if is_baller else subagents.MAX_PARALLEL
    sub_max_steps = autonomy.BALLER_SUB_STEPS if is_baller else subagents.SUB_MAX_STEPS
    # Agents: each role runs on its own endpoint + model (see ``routing``); a failing agent endpoint
    # retries on the orchestrator's route.
    sub_extras = routing.tool_extras(db, settings, orchestrator)
    sub_profile_arg, sub_model = sub_extras["sub_profile"], sub_extras["sub_model"]

    # Optional fallback endpoint/model for overload, rate limits and server errors.
    fb_profile = str(settings.get("fallback_profile") or "") or profile_id
    fb_model = str(settings.get("fallback_model") or "")
    if not fb_model and fb_profile != profile_id and fb_profile != agent_settings.DEFAULT_PROFILE:
        fb_model = (agent_settings.get_profile(db, fb_profile) or {}).get("model") or ""
    has_fallback = bool(fb_model) and (fb_model != model or fb_profile != profile_id)
    using_fallback = False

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
        "packs_loaded": sorted(packs_loaded),
        "username": user.get("username"),
        **sub_extras,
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
        extras=extras,
    )
    full_text = ""
    last_assistant = None
    step = 0             # tool steps executed
    model_calls = 0
    continuations = 0
    extensions = 0
    nudges = 0
    recoveries = 0
    empty_retried = False
    block_steps = max_steps
    plan_reminded = False
    stopped = False
    wrap_up = False
    failures: dict[str, int] = {}
    reuse: dict[str, tuple[int, dict]] = {}  # identical read-only calls in this turn
    monitor = feedback.TurnMonitor(max_steps=max_steps)
    notes_sent = 0
    last_calls: list[dict] = []
    had_checkpoint = bool(prefs.get("checkpoint"))

    def load_packs(new_packs) -> list[str]:
        """Load tool packs for this chat; returns the packs that were new."""
        nonlocal tools, known
        added = [p for p in new_packs if p in tool_registry.PACKS and p not in packs_loaded]
        if not added or tool_loading == "all":
            return []
        packs_loaded.update(added)
        extras["packs_loaded"] = sorted(packs_loaded)
        tools = offered_tools()
        known = {tool["function"]["name"] for tool in tools}
        store.set_prefs(db, user["id"], chat["id"], {"tools_loaded": sorted(packs_loaded)})
        messages[0] = {"role": "system", "content": build_system()}
        return added

    live_model_key: str | None = None
    graph_fed_from: list[str] = []
    try:
        while True:
            if cancel_event.is_set():
                stopped = True
                break
            if model_calls >= max_steps + EXTRA_MODEL_CALLS and not wrap_up:
                step = max(step, max_steps)
            if (step >= max_steps and not wrap_up and auto_continue and extensions < max_extensions
                    and model_calls < max_steps + EXTRA_MODEL_CALLS and _making_progress(monitor)):
                # Long-horizon: the work is still moving, so keep going instead of stopping.
                extensions += 1
                max_steps += block_steps
                monitor.max_steps = max_steps
                yield {"type": "notice", "text": (
                    f"Step limit reached while the work is still progressing; Copilot continues with "
                    f"{block_steps} more steps (extension {extensions} of {max_extensions}).")}
            if step >= max_steps and not wrap_up:
                # Step limit reached while the model still wanted tools: ask for a summary, no tools.
                wrap_up = True
                messages.append({"role": "user", "content": (
                    f"[harness] The step limit ({max_steps} tool steps) for this turn is reached. Do not call "
                    "tools. Reply with: **Done** (what you did), **Findings** (with exact ids and numbers), "
                    "**Remaining** (what is left) and **Next** (the first call you would make). The user can "
                    "say 'continue' to resume from there."
                )})
            elif model_calls >= max_steps + EXTRA_MODEL_CALLS + 1:
                break
            # Keep the growing tool loop inside the context budget (older results are elided).
            if budget > 0:
                messages, elided = compact_turn(messages, budget)
                if elided:
                    yield {"type": "context", "elided_results": elided,
                           "detail": f"{elided} older tool result(s) were shortened to fit the context budget."}
            content_parts: list[str] = []
            calls: list[dict] = []
            usage: dict = {}
            raw_blocks = None
            finish_reason = ""
            hold = StreamFilter()
            context_retried = False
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
                content_parts, calls, usage, raw_blocks, finish_reason = [], [], {}, None, ""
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
                            totals["retries"] += 1
                            yield event
                        elif kind == "done":
                            calls = event.get("tool_calls") or []
                            usage = event.get("usage") or {}
                            for key in ("prompt_tokens", "completion_tokens", "cache_read_tokens",
                                        "cache_write_tokens", "reasoning_tokens"):
                                try:
                                    totals[key] += int((usage or {}).get(key) or 0)
                                except (TypeError, ValueError):
                                    pass
                            raw_blocks = event.get("raw_blocks")
                            finish_reason = event.get("finish_reason") or ""
                except ProviderError as exc:
                    code = getattr(exc, "code", "")
                    nothing_yet = not content_parts
                    if (vision and nothing_yet and llm.has_images(messages) and code not in ("auth", "context")
                            and _IMAGE_ERROR.search(str(getattr(exc, "detail", exc)))):
                        # The endpoint does not take images: drop them, remember it, repeat the step.
                        vision = False
                        _NO_VISION.add(text_key)
                        messages = llm.strip_images(messages)
                        yield {"type": "notice", "text": f"{model} does not accept images here; Copilot continues "
                                                         "with the text descriptions of tool images."}
                        retry_reason = "no_vision"
                    elif code == "tools_unsupported" and send_tools and tool_mode == "auto" and nothing_yet:
                        # The endpoint/model has no native function calling: describe the tools in
                        # the prompt instead and repeat this step.
                        _TEXT_MODE.add(text_key)
                        text_tools = True
                        messages[0] = {"role": "system", "content": build_system()}
                        yield {"type": "notice", "text": f"{model} has no native tool calling here; "
                                                         "Copilot switched to the text tool protocol."}
                        retry_reason = "text_tools"
                    elif code == "context" and nothing_yet and not context_retried:
                        # Too long for the model: drop older turns and elide more tool results, once.
                        context_retried = True
                        half = max(8000, (budget or 160_000) // 2)
                        rest, more_dropped = compact_history(messages[1:], half)
                        messages = [messages[0], *rest]
                        messages, elided = compact_turn(messages, half, keep_recent=2)
                        yield {"type": "context", "dropped_messages": more_dropped, "elided_results": elided,
                               "detail": "The model's context window was exceeded; older messages and tool "
                                         "results were shortened and the step was retried."}
                        retry_reason = "context"
                    elif (has_fallback and not using_fallback and nothing_yet and code not in
                          ("auth", "context", "tools_unsupported", "not_found")
                          and (code in ("overloaded", "rate_limit", "timeout") or exc.status >= 500)):
                        fb_arg = None if fb_profile == agent_settings.DEFAULT_PROFILE else fb_profile
                        try:
                            fb_info = agent_settings.provider(db, fb_arg)
                        except agent_settings.SettingsError:
                            fb_info = None
                        if fb_info is not None:
                            using_fallback = True
                            previous = model
                            model, info, profile_arg = fb_model, fb_info, fb_arg
                            # Agents that fail now retry on the endpoint this turn is actually running on.
                            extras["sub_fallback"] = routing.route_for(
                                db, settings, fb_profile, fb_model, "fallback endpoint").call()
                            # Thinking signatures belong to one model: never replay them to another.
                            messages = _strip_raw(messages)
                            yield {"type": "notice", "text": f"{previous} is unavailable ({exc.detail[:160]}); "
                                                             f"this turn continues with the fallback model {model}."}
                            retry_reason = "fallback"
                    if not retry_reason and _transient(exc) and recoveries < MAX_RECOVERIES:
                        recoveries += 1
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
                                                             "Copilot asks it to continue where it stopped."}
                            break
                    if not retry_reason:
                        text = "".join(content_parts)
                        detail = str(exc.detail if hasattr(exc, "detail") else exc)
                        stored = (text + "\n\nError: " + detail).strip() if text else detail
                        message = store.add_message(
                            db, chat["id"], "assistant", stored,
                            model=model, usage=usage, interrupted=True,
                        )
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
            continue_cut = (finish_reason in ("length", "interrupted") and not calls and not wrap_up
                            and (auto_continue or interrupted) and continuations < max_continuations + (
                                MAX_RECOVERIES if interrupted else 0))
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
                    if content.strip():
                        messages.append({"role": "assistant", "content": content})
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
                    messages.append({"role": "assistant", "content": content})
                    reminder = feedback.Note("plan_open", "info", (
                        f"You are ending the turn while the plan has {len(open_steps)} open step(s): "
                        + "; ".join(str(p.get("step"))[:80] for p in open_steps[:4])
                        + ". Continue with them, or mark them done/skipped with update_plan and say why."))
                    messages.append({"role": "user", "content": feedback.render([reminder])})
                    notes_sent += 1
                    yield {"type": "harness_feedback", "notes": [reminder.as_dict()]}
                    continue
                break

            step += 1
            graph_source_key = model_node_key
            graph_fed_from = []
            entry = {"role": "assistant", "content": content or "", "tool_calls": calls}
            if raw_blocks:
                entry["_raw"] = raw_blocks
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
                elapsed_s = None
                ran_parallel = False
                if call_id in truncated_ids:
                    problem = (f"Your call to {name} was cut off at the output token limit (max_tokens="
                               f"{max_tokens}), so its arguments are incomplete and it did not run.")
                    error_kind = "truncated"
                if not problem:
                    try:
                        parsed = toolcalls.parse_arguments(function.get("arguments"))
                    except toolcalls.ArgumentError as exc:
                        problem = f"Your arguments for {name} could not be read ({exc}). Send a valid JSON object."
                        error_kind = "invalid_args"
                if not problem and (spec is None or name not in available):
                    hints = toolcalls.suggest(name, known)
                    problem = f"There is no tool named '{name}' available here." + (
                        f" Did you mean: {', '.join(hints)}?" if hints else " tool_search can find more tools.")
                    error_kind = "unknown_tool"
                if not problem and name not in known:
                    # A deferred tool called by name: load its pack and run it.
                    added = load_packs([tool_registry.pack_of(spec)])
                    if added:
                        yield {"type": "tools_loaded", "packs": added, "tool_count": len(tools)}
                if not problem:
                    parsed, issues = toolcalls.validate(parsed, spec.parameters)
                    if issues:
                        problem = f"Invalid arguments for {name}: " + "; ".join(issues) + "."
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
                            result = delegate_result(results, ctx=tool_ctx,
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
                        while done is None:
                            try:
                                done = future.result(timeout=PARALLEL_PING_S)
                            except FutureTimeout:
                                if cancel_event.is_set():
                                    break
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
                if not ok:
                    failures[signature] = failures.get(signature, 0) + 1
                    result["ok"] = False
                    feedback.annotate_error(result, error_kind)
                elif spec is not None and (spec.mutates or spec.approval):
                    reuse.clear()  # something changed: earlier reads may be stale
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
                new_packs = result.pop("load_packs", None) if ok else None
                totals["tool_calls"] += 1
                if not ok:
                    totals["tool_errors"] += 1
                monitor.record(step, name, signature, ok, result, category=spec.category if spec else "")
                content_for_model = store.trim_result(result)
                tool_message = store.add_message(
                    db, chat["id"], "tool", content_for_model,
                    tool_call_id=call_id, name=name,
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
                last_calls.append({"tool": name, "ok": ok, "summary": str(summary)[:160]})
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
            # -- system feedback for the next step ------------------------------------------
            ratio = (total_size(messages) / budget) if budget > 0 else None
            notes = monitor.end_step(step, plan=prefs.get("plan"), context_ratio=ratio)
            if notes and step < max_steps:
                messages.append({"role": "user", "content": feedback.render(notes)})
                notes_sent += len(notes)
                yield {"type": "harness_feedback", "notes": [note.as_dict() for note in notes]}
        if wrap_up:
            prefs = store.set_prefs(db, user["id"], chat["id"], {
                "checkpoint": _checkpoint(step, prefs.get("plan"), last_calls, "step_limit")})
        elif had_checkpoint and not stopped:
            prefs = store.set_prefs(db, user["id"], chat["id"], {"checkpoint": None})
        yield {
            "type": "done",
            "chat_id": chat["id"],
            "steps": min(step, max_steps),
            "stopped": stopped,
            "model": model,
            "step_limit": wrap_up,
            "can_continue": wrap_up,
            "text_tools": text_tools,
            "fallback": using_fallback,
            "continuations": continuations,
            "extensions": extensions,
            "nudges": nudges,
            "recoveries": recoveries,
            "feedback_notes": notes_sent,
            "packs": sorted(packs_loaded) if tool_loading != "all" else [],
            "stats": {**totals, "duration_s": round(time.monotonic() - turn_started, 1)},
        }
    finally:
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
        if scope is not None:
            try:
                from . import transcripts

                fresh = store.get_chat(db, user["id"], chat["id"]) or chat
                if transcripts.save(db, fresh, scope, user.get("username") or ""):
                    from . import chat_graph_sync

                    chat_graph_sync.sync_chat(db, fresh, turn=graph_turn_index)
            except Exception:  # noqa: BLE001 - the transcript must never break a turn
                db.rollback()
