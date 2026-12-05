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
"""

from __future__ import annotations

import json
import time
from collections.abc import Iterator
from datetime import datetime, timezone

# ``tools`` must be imported before ``cowork_tools``: tools.py registers the
# cowork and science catalogs at its end.
from .tools import TOOLS, ToolContext, ToolError, execute_tool, schemas_for  # isort: skip
from . import approvals, harness, settings as agent_settings, store, subagents, toolcalls
from .concurrency import pause
from .context_budget import compact_history
from .cowork_tools import delegate_result, parse_delegate_args
from .llm import ProviderError, stream_completion
from .toolcalls import StreamFilter

MAX_STEPS_CAP = 30
APPROVAL_TIMEOUT_S = 600


def _now() -> datetime:
    return datetime.now(timezone.utc)


def resolve_profile(db, chat: dict, prefs: dict) -> str:
    """The chat's endpoint profile id (``default`` = main endpoint)."""
    candidate = str(prefs.get("profile") or chat.get("provider") or "").strip()
    if candidate and candidate != agent_settings.DEFAULT_PROFILE and agent_settings.get_profile(db, candidate):
        return candidate
    return agent_settings.DEFAULT_PROFILE


def permission_mode(settings: dict, prefs: dict) -> str:
    mode = str(prefs.get("permission") or settings.get("permission_default") or "ask")
    return mode if mode in agent_settings.PERMISSION_MODES else "ask"


def project_block(db, scope) -> str:
    return harness.project_block(db, scope)


def system_prompt(db, user: dict, chat: dict, context: dict | None, *, prefs: dict | None = None,
                  shell_ready: bool = False, scope=None, tools: list[dict] | None = None,
                  text_tools: bool = False, settings: dict | None = None, model: str = "") -> str:
    """The assembled system prompt (harness + session + rules + operator instruction)."""
    current = settings if settings is not None else agent_settings.read_settings(db)
    prefs = prefs or {}
    max_steps = max(1, min(agent_settings.numeric(current, "max_steps", 10, int), MAX_STEPS_CAP))
    return harness.build(
        db, user, chat, context, settings=current, prefs=prefs, shell_ready=shell_ready, scope=scope,
        mode=permission_mode(current, prefs), max_steps=max_steps, tools=tools, text_tools=text_tools,
        model=model,
    )


# Endpoints/models that rejected native tools in this process: start them in text mode.
_TEXT_MODE: set[str] = set()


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
    if name == "run_python":
        return str(args.get("code") or "")
    if name == "phonos_cli":
        raw = args.get("args")
        return "phonos " + (" ".join(map(str, raw)) if isinstance(raw, list) else str(raw or ""))
    return json.dumps(args, ensure_ascii=False)[:4000]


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
    profile_id = resolve_profile(db, chat, prefs)
    model = (chat.get("model") or "").strip()
    if not model:
        if profile_id != agent_settings.DEFAULT_PROFILE:
            model = (agent_settings.get_profile(db, profile_id) or {}).get("model") or ""
        model = model or (settings.get("model") or "").strip()
    effort = str(prefs.get("effort") or settings.get("reasoning_effort") or "")
    mode = permission_mode(settings, prefs)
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
        context = dict(context or {})
        if not context.get("entity"):
            context["entity"] = {"type": "project", "id": scope.project_id, "label": scope.name}
    title = store.auto_title(chat, prompt)
    if title != chat.get("title"):
        db.execute(
            "UPDATE phonos_agent_chats SET title = %s, updated_at = CURRENT_TIMESTAMP WHERE id = %s",
            (title, chat["id"]),
        )
    user_message = store.add_message(db, chat["id"], "user", prompt)
    store.touch(db, chat["id"])
    db.commit()
    yield {
        "type": "start",
        "chat_id": chat["id"],
        "user_message_id": user_message["id"],
        "title": title,
        "model": model,
        "profile": profile_id,
        "permission": mode,
        "effort": effort,
    }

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
    shell_enabled = bool(settings.get("shell_enabled", True))
    shell_ready = False
    if is_admin and shell_enabled:
        from .shell_exec import availability

        shell_ready = bool(availability(True).get("available"))
    tools = schemas_for(web_enabled=web_enabled, is_admin=is_admin, shell_enabled=shell_enabled and shell_ready)
    known = {tool["function"]["name"] for tool in tools}
    tool_mode = str(settings.get("tool_mode") or "auto")
    text_key = _text_mode_key(profile_id + "@" + info.get("base_url", ""), model)
    text_tools = bool(tools) and (tool_mode == "text" or (tool_mode == "auto" and text_key in _TEXT_MODE))

    def build_system() -> str:
        return system_prompt(db, user, chat, context, prefs=prefs, shell_ready=shell_ready, scope=scope,
                             tools=tools, text_tools=text_tools, settings=settings, model=model)

    messages = [{"role": "system", "content": build_system()}]
    history = store.history(db, chat["id"], agent_settings.numeric(settings, "history_messages", 24, int))
    budget = agent_settings.numeric(settings, "context_chars", 160_000, int)
    history, dropped = compact_history(history, max(0, budget - len(messages[0]["content"])))
    messages.extend(history)
    db.commit()
    if dropped:
        yield {"type": "context", "dropped_messages": dropped,
               "detail": f"{dropped} older message(s) were left out to fit the context budget."}
    totals = {"prompt_tokens": 0, "completion_tokens": 0, "tool_calls": 0, "tool_errors": 0}
    turn_started = time.monotonic()

    max_steps = max(1, min(agent_settings.numeric(settings, "max_steps", 10, int), MAX_STEPS_CAP))
    temperature = agent_settings.numeric(settings, "temperature", 0.2, float)
    timeout_s = agent_settings.numeric(settings, "timeout_s", 180, int)
    max_tokens = agent_settings.numeric(settings, "max_tokens", 8192, int)
    sub_profile = str(settings.get("subagent_profile") or "") or profile_id
    sub_model = str(settings.get("subagent_model") or "")
    if not sub_model and sub_profile != profile_id and sub_profile != agent_settings.DEFAULT_PROFILE:
        sub_model = (agent_settings.get_profile(db, sub_profile) or {}).get("fast_model") or \
            (agent_settings.get_profile(db, sub_profile) or {}).get("model") or ""
    sub_model = sub_model or model
    sub_profile_arg = None if sub_profile == agent_settings.DEFAULT_PROFILE else sub_profile
    extras.update({
        "web_enabled": web_enabled,
        "shell_enabled": shell_enabled,
        "username": user.get("username"),
        "sub_profile": sub_profile_arg,
        "sub_model": sub_model,
        "should_stop": cancel_event.is_set,
        "scope": scope,
    })
    tool_ctx = ToolContext(
        db=db,
        user_id=user["id"],
        is_admin=is_admin,
        chat_id=chat["id"],
        context=context,
        auto_run=bool(chat.get("write_mode")),
        user=user,
        extras=extras,
    )
    full_text = ""
    last_assistant = None
    step = 0
    stopped = False
    wrap_up = False
    failures: dict[str, int] = {}

    try:
        for step in range(1, max_steps + 2):
            if cancel_event.is_set():
                stopped = True
                break
            if step > max_steps:
                # Step limit reached while the model still wanted tools: ask for a summary, no tools.
                wrap_up = True
                messages.append({"role": "user", "content": (
                    f"[harness] The step limit ({max_steps} tool steps) for this turn is reached. Do not call "
                    "tools. Summarize what you found and did so far, and say what is left to do."
                )})
            content_parts: list[str] = []
            calls: list[dict] = []
            usage: dict = {}
            raw_blocks = None
            finish_reason = ""
            hold = StreamFilter()
            send_tools = None if (wrap_up or text_tools or not tools) else tools
            send_messages = toolcalls.to_text_protocol(messages) if text_tools else messages
            switched = False
            try:
                for event in stream_completion(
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
                ):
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
                    elif kind == "done":
                        calls = event.get("tool_calls") or []
                        usage = event.get("usage") or {}
                        for key in ("prompt_tokens", "completion_tokens"):
                            try:
                                totals[key] += int((usage or {}).get(key) or 0)
                            except (TypeError, ValueError):
                                pass
                        raw_blocks = event.get("raw_blocks")
                        finish_reason = event.get("finish_reason") or ""
                if stopped:
                    break
            except ProviderError as exc:
                if (exc.code == "tools_unsupported" and send_tools and tool_mode == "auto"
                        and not content_parts):
                    # The endpoint/model has no native function calling: describe the tools in
                    # the prompt instead and repeat this step.
                    _TEXT_MODE.add(text_key)
                    text_tools = True
                    switched = True
                else:
                    text = "".join(content_parts)
                    detail = str(exc.detail if hasattr(exc, "detail") else exc)
                    stored = (text + "\n\nError: " + detail).strip() if text else detail
                    message = store.add_message(
                        db, chat["id"], "assistant", stored,
                        model=model, usage=usage, interrupted=True,
                    )
                    yield {"type": "error", "detail": detail, "code": getattr(exc, "code", ""),
                           "message_id": message["id"]}
                    return
            if switched:
                messages[0] = {"role": "system", "content": build_system()}
                yield {"type": "notice", "text": f"{model} has no native tool calling here; "
                                                 "Copilot switched to the text tool protocol."}
                continue

            content = "".join(content_parts)
            if not calls and not wrap_up and known and "<tool_call" in content:
                content, calls = toolcalls.extract_text_calls(content, known)
                raw_blocks = None
            tail = hold.flush() if calls else (hold.flush() + hold.release())
            if tail:
                full_text += tail
                yield {"type": "delta", "text": tail}
            if wrap_up:
                calls = []
            if finish_reason == "length" and not calls:
                note = "\n\n_(The answer was cut off at the output token limit.)_"
                content += note
                full_text += note
                yield {"type": "delta", "text": note}

            used_ids: set[str] = set()
            for call in calls:
                if isinstance(call, dict):
                    new_id = _unique_call_id(str(call.get("id") or ""), used_ids)
                    if new_id != call.get("id"):
                        raw_blocks = None  # ids changed: replaying raw blocks would mismatch
                    call["id"] = new_id
                    fn = call.setdefault("function", {})
                    fn["name"] = toolcalls.normalize_name(fn.get("name") or "", known) if known else fn.get("name")
            assistant = store.add_message(
                db, chat["id"], "assistant", content,
                tool_calls=calls, model=model, usage=usage,
            )
            last_assistant = assistant
            yield {
                "type": "assistant",
                "message_id": assistant["id"],
                "content": content,
                "tool_calls": calls,
                "usage": usage,
            }
            if not calls:
                break

            entry = {"role": "assistant", "content": content or "", "tool_calls": calls}
            if raw_blocks:
                entry["_raw"] = raw_blocks
            messages.append(entry)
            for call in calls:
                function = call.get("function") or {}
                name = str(function.get("name") or "")
                call_id = str(call.get("id"))
                spec = TOOLS.get(name)
                parsed: dict = {}
                problem = ""
                try:
                    parsed = toolcalls.parse_arguments(function.get("arguments"))
                except toolcalls.ArgumentError as exc:
                    problem = f"Your arguments for {name} could not be read ({exc}). Send a valid JSON object."
                if not problem and (spec is None or name not in known):
                    hints = toolcalls.suggest(name, known)
                    problem = f"There is no tool named '{name}' available here." + (
                        f" Did you mean: {', '.join(hints)}?" if hints else "")
                if not problem:
                    parsed, issues = toolcalls.validate(parsed, spec.parameters)
                    if issues:
                        problem = f"Invalid arguments for {name}: " + "; ".join(issues) + "."
                signature = toolcalls.call_signature(name, parsed)
                started = time.monotonic()
                if not problem and failures.get(signature, 0) >= 2:
                    problem = ("This exact call already failed twice in this turn. Do not repeat it; "
                               "change the approach or explain the problem to the user.")
                if cancel_event.is_set():
                    # Every announced call still needs a result so the history stays valid.
                    stopped = True
                    result, ok = {"ok": False, "error": "Stopped by the user before this tool ran."}, False
                elif problem:
                    yield {"type": "tool_call", "id": call_id, "name": name, "arguments": parsed,
                           "write": False, "approval": False}
                    result, ok = {"ok": False, "error": problem}, False
                else:
                    yield {
                        "type": "tool_call",
                        "id": call_id,
                        "name": name,
                        "arguments": parsed,
                        "write": bool(spec and spec.mutates),
                        "approval": bool(spec and spec.approval and mode != "auto"),
                    }
                    result = None
                    ok = True
                    # -- approval gate ------------------------------------------------
                    if spec is not None and spec.approval and mode != "auto":
                        approval_id = approvals.create(chat["id"])
                        yield {
                            "type": "approval",
                            "approval_id": approval_id,
                            "id": call_id,
                            "name": name,
                            "summary": _approval_summary(name, parsed),
                            "arguments": parsed,
                        }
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
                        yield {"type": "approval_result", "approval_id": approval_id, "id": call_id,
                               "decision": decision or ("stopped" if cancel_event.is_set() else "timeout")}
                        if decision != "approve":
                            reason = {
                                "deny": "The user denied this action. Do not retry it; ask what to do instead.",
                                None: "No decision was made in time; the action did not run.",
                            }.get(decision, "The action did not run.")
                            if cancel_event.is_set():
                                stopped = True
                                reason = "Stopped by the user before this tool ran."
                            result, ok = {"ok": False, "error": reason, "denied": decision == "deny"}, False
                    # -- subagents (streamed) ---------------------------------------
                    if result is None and spec is not None and spec.special == "delegate" and app is not None:
                        try:
                            tasks = parse_delegate_args(name, parsed)
                        except ToolError as exc:
                            result, ok = {"ok": False, "error": str(exc)}, False
                        else:
                            results: list[dict] = []
                            for event in subagents.run_many(
                                app=app, user=user, tasks=tasks, profile_id=sub_profile_arg, model=sub_model,
                                web_enabled=web_enabled, reasoning_effort=None,
                                should_stop=cancel_event.is_set, page_context=context,
                                id_prefix=f"{call_id}",
                            ):
                                if event.get("type") == "_results":
                                    results = event["results"]
                                else:
                                    yield {**event, "call_id": call_id}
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
                    # -- normal tools -----------------------------------------------
                    if result is None:
                        try:
                            result = execute_tool(tool_ctx, name, parsed, web_enabled=web_enabled)
                            ok = bool(result.get("ok", True))
                        except ToolError as exc:
                            result = {"ok": False, "error": str(exc)}
                            ok = False
                        except Exception as exc:  # noqa: BLE001 - a broken tool must not end the turn
                            db.rollback()
                            result = {"ok": False, "error": f"The tool crashed: {type(exc).__name__}: {exc}"}
                            ok = False
                if not ok:
                    failures[signature] = failures.get(signature, 0) + 1
                artifact_events = []
                if isinstance(result, dict):
                    single = result.pop("_artifact_event", None)
                    artifact_events = [e for e in [single, *(result.pop("_artifact_events", None) or [])]
                                       if isinstance(e, dict)]
                totals["tool_calls"] += 1
                if not ok:
                    totals["tool_errors"] += 1
                content_for_model = store.trim_result(result)
                tool_message = store.add_message(
                    db, chat["id"], "tool", content_for_model,
                    tool_call_id=call_id, name=name,
                )
                messages.append({
                    "role": "tool",
                    "tool_call_id": call_id,
                    "_name": name,
                    "content": content_for_model,
                })
                action = result.get("client_action")
                if isinstance(action, dict) and action.get("type") == "plan":
                    prefs = store.set_prefs(db, user["id"], chat["id"], {"plan": action.get("steps")})
                    yield {"type": "plan", "steps": action.get("steps") or []}
                    action = None
                if result.get("change_id") or result.get("files_changed") or result.get("files_deleted"):
                    yield {"type": "workspace_changed", "tool": name}
                if result.get("graph_changed"):
                    yield {"type": "graph_changed", "tool": name}
                for artifact_event in artifact_events:
                    yield {**artifact_event, "call_id": call_id}
                yield {
                    "type": "tool_result",
                    "id": call_id,
                    "name": name,
                    "ok": ok,
                    "summary": result.get("summary") or result.get("error") or "",
                    "preview": store.preview(result),
                    "client_action": action,
                    "message_id": tool_message["id"],
                    "duration_ms": int((time.monotonic() - started) * 1000),
                }
            if stopped:
                break
        yield {
            "type": "done",
            "chat_id": chat["id"],
            "steps": min(step, max_steps),
            "stopped": stopped,
            "model": model,
            "step_limit": wrap_up,
            "text_tools": text_tools,
            "stats": {**totals, "duration_s": round(time.monotonic() - turn_started, 1)},
        }
    finally:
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
                transcripts.save(db, fresh, scope, user.get("username") or "")
            except Exception:  # noqa: BLE001 - the transcript must never break a turn
                db.rollback()
