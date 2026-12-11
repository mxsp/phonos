"""How freely Copilot acts in a chat: one place that decides level, budgets and approvals.

Levels (``prefs.privilege_level``):

* ``smart`` (default) – every ability is there without picking a level.  Work that stays on this
  server and can be undone starts by itself (local bio-model jobs, code in the isolated sandbox,
  showing things on the page); anything that leaves the server, touches other people's data or
  clicks in the UI asks first.
* ``ask`` – every job, code run and other approval-gated tool waits for a click.
* ``auto`` – jobs and code run without asking.
* ``ui_pilot`` – like ``auto``, and Copilot also clicks and types in the Phonos page.

The tools are the same at every level; only what waits for a click differs.  Showing things on the page is
always free, clicking and typing there asks first outside ``ui_pilot``.

**Baller mode** (``prefs.work_mode == "baller"``) is a switch on top: full autonomy plus a larger
step, extension and subagent budget.  The stored level is not changed, so switching it off returns
the chat to what it was.

``ALWAYS_CONFIRM`` names what is confirmed at *every* level because it cannot be undone.
"""

from __future__ import annotations

from dataclasses import dataclass

from . import settings as agent_settings

DEFAULT_LEVEL = "smart"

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


@dataclass(frozen=True)
class Autonomy:
    """The resolved freedom of one turn."""

    level: str = DEFAULT_LEVEL
    work_mode: str = "semi"
    superadmin: bool = False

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


def resolve(settings: dict | None, prefs: dict | None, chat: dict | None = None,
            user: dict | None = None) -> Autonomy:
    """Level, work mode and Superadmin of a chat. The guided tour never gets more than ``ask``."""
    prefs = prefs or {}
    if is_tour(prefs):
        return Autonomy("ask", "semi", False)
    mode = work_mode(prefs)
    level = "ui_pilot" if mode == "baller" else chosen_level(settings, prefs, chat)
    superadmin = bool((user or {}).get("is_admin")) and bool(prefs.get("superadmin"))
    return Autonomy(level, mode, superadmin)


TOUR_MODES = ("onboarding", "guide")


def tour_mode(prefs: dict | None) -> str:
    """"onboarding" (one-time walkthrough), "guide" (the dashboard widget: explain this page and move around it) or ""."""
    value = str((prefs or {}).get("tour_mode") or "").strip().lower()
    return value if value in TOUR_MODES else ""


def is_tour(prefs: dict | None) -> bool:
    """Both modes run with the lowered, visual-only toolset: look, explain, navigate, highlight; no clicks, jobs or code."""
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
            if not model:
                return ""  # unknown model: the tool rejects it and nothing runs
            runs_on = resolve_run_location(apply_runtime_status_to_models([model])[0])
            model_id = str(model.get("id") or model_id)
        from .model_runs import _endpoint_for

        # A worker in the lab can still call NVIDIA's cloud, so the endpoint counts too.
        if runs_on.get("data_leaves") is False and _endpoint_for(model_id)[0] != "nvidia_cloud":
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
    if ctx.auto_run:
        return True
    return ctx.privilege_level == "smart" and not _cloud_reason(ctx, model_id, params, runs_on or {})


def approval_reason(auto: Autonomy, spec, args: dict, ctx) -> str:
    """Why this call must wait for the user, or ``""`` when it may run now."""
    args = args if isinstance(args, dict) else {}
    final = _always(spec.name, args)
    if final:
        return final
    if spec.name in _UI_ACTIONS and auto.level != "ui_pilot":
        return "Copilot wants to use a control on your page."
    gated = bool(spec.approval)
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
        "notebook_edit": "This changes your notebook.",
        "notebook_run": "This runs code in your notebook's kernel.",
        "browser_click": "This acts on an outside website.",
        "browser_type": "This acts on an outside website.",
    }.get(spec.name, "This changes the server.")
