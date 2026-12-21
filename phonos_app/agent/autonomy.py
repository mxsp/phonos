"""How freely Pandora acts in a chat: one place that decides level, budgets and approvals.

Levels (``prefs.privilege_level``):

* ``smart`` – every ability is there without picking a level.  Work that stays on this
  server and can be undone starts by itself (local bio-model jobs, code in the isolated sandbox,
  showing things on the page); anything that leaves the server, touches other people's data or
  clicks in the UI asks first.
* ``ask`` – every job, code run and other approval-gated tool waits for a click.
* ``auto`` (default) – jobs, model runs and code run without asking.
* ``ui_pilot`` – like ``auto``, and Pandora also clicks and types in the Phonos page.

The tools are the same at every level; only what waits for a click differs.  Showing things on the page is
always free, clicking and typing there asks first outside ``ui_pilot``.

**Baller mode** (``prefs.work_mode == "baller"``) is a switch on top: full autonomy plus a larger
step, extension and subagent budget.  New chats start with it on (setting ``work_mode_default``).
The stored level is not changed, so switching it off returns the chat to what it was.

``ALWAYS_CONFIRM`` names what is confirmed at *every* level because it cannot be undone.

**Operator rules** (setting ``tool_policy``, Pandora → Settings → Permissions) sit above the chat's level:
per action group (``POLICY_GROUPS``) or single tool name, ``ask`` always waits for a click and ``auto``
always runs, whatever level the chat uses; a tool name beats its group.  Even ``irreversible`` can be set
to ``auto`` by an operator who accepts that.  The guided tour ignores the rules (it never runs actions).
``user_levels`` limits the levels non-admins may pick; a chat on another level falls back to the server
default (or ``ask``).
"""

from __future__ import annotations

from dataclasses import dataclass

from . import settings as agent_settings

DEFAULT_LEVEL = "auto"

BALLER_STEPS = 32
BALLER_EXTENSIONS = 10
BALLER_CONTINUATIONS = 6
BALLER_PARALLEL = 8
BALLER_SUB_STEPS = 24

# Cannot be undone: confirmed at every level, Baller mode and Superadmin included.
ALWAYS_CONFIRM = {
    "graph_delete": "Deleting from the knowledge graph cannot be undone.",
    "superadmin_container_remove": "Removing a container cannot be undone.",
}
_REMOVING_ACTIONS = {"manage_library_model", "superadmin_model_lifecycle"}

# Changes the page itself: confirmed outside UI Pilot (a click can submit, save or switch settings).
_UI_ACTIONS = {"ui_click", "ui_input", "ui_fill_form"}
_SANDBOX_TOOLS = {"run_command", "run_python", "python_session"}
_CLOUD_BACKENDS = {"nvidia_nim", "google_cloud"}

# Operator rule groups: key -> (label, tool names). "server" covers every other approval-gated tool.
POLICY_GROUPS = {
    "jobs": ("Bio-model jobs and model runs", ("run_model", "run_models", "propose_job")),
    "code": ("Code in the sandbox or shell", tuple(sorted(_SANDBOX_TOOLS))),
    "notebook": ("Notebook edits and cells", ("notebook_edit", "notebook_run")),
    "cli": ("Phonos CLI with the user's account", ("phonos_cli",)),
    "web": ("Clicking and typing on outside websites", ("browser_click", "browser_type")),
    "page": ("Clicking and typing in the Phonos page", tuple(sorted(_UI_ACTIONS))),
    "server": ("Other server changes", ()),
    "irreversible": ("Steps that cannot be undone (deletes, removals)", ()),
}
_GROUP_OF = {tool: group for group, (_label, names) in POLICY_GROUPS.items() for tool in names}


@dataclass(frozen=True)
class Autonomy:
    """The resolved freedom of one turn."""

    level: str = DEFAULT_LEVEL
    work_mode: str = "semi"
    superadmin: bool = False
    # Operator rules as sorted (key, "ask"|"auto") pairs (hashable; see ``rule``).
    policy: tuple = ()

    def rule(self, *keys: str) -> str:
        """The operator's rule for the first key that has one ("ask", "auto" or "")."""
        rules = dict(self.policy)
        for key in keys:
            if key and rules.get(key):
                return rules[key]
        return ""

    @property
    def baller(self) -> bool:
        return self.work_mode == "baller"

    @property
    def permission(self) -> str:
        """``ask`` | ``smart`` | ``auto``: what happens with approval-gated tools."""
        return self.level if self.level in ("ask", "smart") else "auto"

    @property
    def auto_run(self) -> bool:
        return self.permission == "auto"


def work_mode(prefs: dict | None) -> str:
    value = str((prefs or {}).get("work_mode") or "semi").strip().lower()
    return value if value in agent_settings.WORK_MODES else "semi"


def chosen_level(settings: dict | None, prefs: dict | None, chat: dict | None = None) -> str:
    """The level picked for the chat, else the older per-chat switches, else the server default."""
    prefs = prefs or {}
    level = str(prefs.get("privilege_level") or "").strip().lower()
    if level in agent_settings.PRIVILEGE_LEVELS:
        return level
    if (chat or {}).get("write_mode"):
        return "auto"
    for value in (prefs.get("permission"), (settings or {}).get("permission_default")):
        value = str(value or "").strip().lower()
        if value in agent_settings.PERMISSION_MODES:
            return value
    return DEFAULT_LEVEL


def allowed_levels(settings: dict | None, user: dict | None) -> tuple:
    """Levels this user may run a chat at: all for admins, else the operator's ``user_levels`` (empty = all)."""
    if (user or {}).get("is_admin"):
        return agent_settings.PRIVILEGE_LEVELS
    chosen = agent_settings.load_user_levels((settings or {}).get("user_levels"))
    return tuple(chosen) or agent_settings.PRIVILEGE_LEVELS


def _within(level: str, settings: dict | None, user: dict | None) -> str:
    allowed = allowed_levels(settings, user)
    if level in allowed:
        return level
    fallback = str((settings or {}).get("permission_default") or "")
    if fallback in allowed:
        return fallback
    for candidate in ("ask", "smart", "auto", "ui_pilot"):
        if candidate in allowed:
            return candidate
    return "ask"


def policy_pairs(settings: dict | None) -> tuple:
    return tuple(sorted(agent_settings.load_tool_policy((settings or {}).get("tool_policy")).items()))


def resolve(settings: dict | None, prefs: dict | None, chat: dict | None = None,
            user: dict | None = None) -> Autonomy:
    """Level, work mode, Superadmin and operator rules of a chat. The guided tour never gets more than ``ask``."""
    prefs = prefs or {}
    if is_tour(prefs):
        return Autonomy("ask", "semi", False)
    mode = work_mode(prefs)
    level = "ui_pilot" if mode == "baller" else chosen_level(settings, prefs, chat)
    if user is not None:
        level = _within(level, settings, user)
        if level != "ui_pilot" and mode == "baller":
            mode = "semi"  # Baller means UI Pilot, which the operator did not allow this user
    superadmin = bool((user or {}).get("is_admin")) and bool(prefs.get("superadmin"))
    return Autonomy(level, mode, superadmin, policy_pairs(settings))


# The "guide" mode (a temporary, explain-only dashboard chat) was removed on 2026-12-18: chats that still carry it
# are normal chats.
TOUR_MODES = ("onboarding",)


def tour_mode(prefs: dict | None) -> str:
    """"onboarding" (one-time walkthrough) or ""."""
    value = str((prefs or {}).get("tour_mode") or "").strip().lower()
    return value if value in TOUR_MODES else ""


def is_tour(prefs: dict | None) -> bool:
    """The onboarding tour runs with the lowered, visual-only toolset: look, explain, navigate, highlight; no clicks, jobs or code."""
    return bool(tour_mode(prefs))


# ---------------------------------------------------------------------------
# approvals
# ---------------------------------------------------------------------------
def _always(name: str, args: dict) -> str:
    if name in ALWAYS_CONFIRM:
        return ALWAYS_CONFIRM[name]
    if name in _REMOVING_ACTIONS and str(args.get("action") or "").strip().lower() == "remove":
        return "Removing a deployed model cannot be undone."
    return ""


def _cloud_reason(ctx, model_id: str, params, runs_on: dict | None = None) -> str:
    """Why a run needs a click in smart mode ("" when it stays on this server or the lab network)."""
    backend = str((params or {}).get("execution_backend") or "").strip().lower() if isinstance(params, dict) else ""
    if backend in _CLOUD_BACKENDS:
        return "This run uses a cloud service, so the input leaves this server."
    try:
        if runs_on is None:
            from ..helpers.model_location import resolve_run_location
            from ..helpers.worker_runtime import apply_runtime_status_to_models
            from .tools import _model_def

            model = _model_def(model_id)
            if model:
                runs_on = resolve_run_location(apply_runtime_status_to_models([model])[0])
                model_id = str(model.get("id") or model_id)
            else:
                # Check deployed Model Library / Custom BYOM models so local containers stay auto in smart mode
                from . import model_tools

                custom = model_tools.resolve_custom_model(ctx, model_id, include_inactive=False)
                if not custom:
                    return ""  # unknown/undeployed model: the tool rejects it and nothing runs
                runs_on = custom.get("runs_on") or {}
                model_id = str(custom.get("agent_model_id") or model_id)
        from .model_runs import _endpoint_for

        # A worker in the lab can still call a cloud API, so the endpoint counts too.
        if runs_on.get("data_leaves") is False and _endpoint_for(model_id)[0] not in ("nvidia_cloud", "google_cloud"):
            return ""
        where = str(runs_on.get("label") or "an outside service")
    except Exception:  # noqa: BLE001 - when in doubt, ask
        return "Phonos could not tell where this run goes."
    return f"This run goes to {where}, so the input may leave this server."


def job_reason(ctx, args: dict) -> str:
    runs = args.get("runs")
    items = [r for r in runs if isinstance(r, dict)] if isinstance(runs, list) else [args]
    for item in items:
        merged = {**{k: v for k, v in args.items() if k != "runs"}, **item}
        reason = _cloud_reason(ctx, str(merged.get("model_id") or ""), merged.get("custom_params"))
        if reason:
            return reason
    return ""


def may_auto_submit(ctx, model_id: str, params, runs_on: dict | None) -> bool:
    """Whether a proposed job (``propose_job`` …) is submitted without the user's click."""
    rule = dict(getattr(ctx, "policy", ()) or ()).get("jobs", "")
    if rule:
        return rule == "auto"
    if ctx.auto_run:
        return True
    return ctx.privilege_level == "smart" and not _cloud_reason(ctx, model_id, params, runs_on or {})


def policy_text(auto: Autonomy) -> str:
    """One prompt line naming the operator's rules, so the model knows what will ask and what runs."""
    if not auto.policy:
        return ""
    parts = []
    for key, value in auto.policy:
        label = POLICY_GROUPS[key][0] if key in POLICY_GROUPS else f"`{key}`"
        parts.append(f"{label}: {'runs without asking' if value == 'auto' else 'always asks first'}")
    return ("- Operator rules (they override the chat's level): " + "; ".join(parts) + ".")


def approval_reason(auto: Autonomy, spec, args: dict, ctx) -> str:
    """Why this call must wait for the user, or ``""`` when it may run now."""
    args = args if isinstance(args, dict) else {}
    gated = bool(spec.approval)
    final = _always(spec.name, args)
    if final:
        return "" if auto.rule(spec.name, "irreversible") == "auto" else final
    group = _GROUP_OF.get(spec.name) or ("server" if gated else "")
    rule = auto.rule(spec.name, group)
    if rule == "auto":
        return ""
    if rule == "ask":
        label = POLICY_GROUPS[group][0].lower() if group in POLICY_GROUPS else spec.name
        return f"Your operator asks before this ({label})."
    if spec.name in _UI_ACTIONS and auto.level != "ui_pilot":
        return "Pandora wants to use a control on your page."
    if auto.permission == "auto":
        return ""
    if auto.permission == "ask":
        return "This chat asks before every action." if gated else ""
    # smart
    if not gated:
        return ""
    if spec.name in ("run_model", "run_models"):
        return job_reason(ctx, args)
    if spec.name in _SANDBOX_TOOLS:
        extras = ctx.extras or {}
        if str(extras.get("exec_backend") or "sandbox") != "sandbox":
            return "This runs in your Phonos Shell, which can act with your account."
        if extras.get("sandbox_network"):
            return "The code sandbox has network access on this server."
        return ""
    return {
        "phonos_cli": "The Phonos CLI acts with your account.",
        "registry_save": "This saves a sample or experiment to the shared project registry.",
        "workbench_save": "This saves a biological workbench record to the shared project.",
        "memory_save": "This saves a persistent scientific memory or claim to the shared project.",
        "notebook_edit": "This changes your notebook.",
        "notebook_run": "This runs code in your notebook's kernel.",
        "browser_click": "This acts on an outside website.",
        "browser_type": "This acts on an outside website.",
    }.get(spec.name, "This changes the server.")
