"""First-time Pandora setup: find a model, prove that it answers, then save it.

The old way was a form: pick a preset, save, add a key further down, load models, pick one, test the
model list, and find out in the first chat whether the model really answers.  ``connect`` does it in
one step and in the safe order: nothing is stored unless a real reply came back.

``detect`` looks for model servers on this machine (Ollama, LM Studio, vLLM / llama.cpp) at a fixed
list of addresses; nothing the browser sends is probed there.
"""

from __future__ import annotations

import re
import urllib.parse
from concurrent.futures import ThreadPoolExecutor

from . import providers as _providers
from . import settings as agent_settings

DETECT_TIMEOUT_S = 2.5
TEST_TIMEOUT_S = 45
MAX_TRIES = 3        # models tried when the user did not name one (an account may lack access to the first)
MAX_MODELS = 400


def status(db, user: dict) -> dict:
    """What is configured, for the setup dialog. Keys are never part of it."""
    from . import routing

    current = agent_settings.public_settings(db)
    admin = bool(user.get("is_admin"))
    # New chats start on the orchestrator default, which may be another endpoint than the main one.
    start = routing.orchestrator_default(db, current)
    if start.profile == agent_settings.DEFAULT_PROFILE:
        key_set = bool(current.get("api_key_set"))
    else:
        key_set = bool((agent_settings.get_profile(db, start.profile) or {}).get("api_key_set"))
    agents = routing.agent_default(db, current, start)
    out = {
        "ready": key_set and bool(start.model),
        "can_configure": admin,
        "provider_label": start.label.split(" · ")[0],
        "model": start.model,
        "agents": agents.public(),
        "work_mode_default": current.get("work_mode_default"),
        "enabled": bool(current.get("enabled")),
        "permission_default": current.get("permission_default"),
    }
    from .llm_access import hides_provider

    if not admin:
        out["model"] = start.alias_name or start.model
        out["agents"] = {
            "model": agents.alias_name or agents.model,
            "source": agents.source,
            **({"alias_id": agents.alias_id, "alias_name": agents.alias_name} if agents.alias_id else {}),
        }
        if start.alias_id:
            out["alias_id"] = start.alias_id
            out["alias_name"] = start.alias_name
    if hides_provider(current, user):
        out["provider_label"] = ""
    if admin:
        match = agent_settings.provider_for_url(current["base_url"])
        out.update({
            "provider": match["id"] if match else "",
            "base_url": current["base_url"],
            "enabled_source": current.get("enabled_source"),
            "env_locked": bool(current.get("env_locked")),
            "presets": agent_settings.preset_list(),
            "keys": agent_settings.key_status(db),
        })
    return out


# ---------------------------------------------------------------------------
# model servers on this machine
# ---------------------------------------------------------------------------
def _windows_host() -> str:
    """The Windows side when Phonos runs in WSL (NAT mode: the default gateway), else ""."""
    try:
        with open("/proc/version", encoding="utf-8") as handle:
            if "microsoft" not in handle.read().lower():
                return ""
        with open("/proc/net/route", encoding="utf-8") as handle:
            for line in handle.read().splitlines()[1:]:
                cells = line.split()
                if len(cells) > 2 and cells[1] == "00000000" and cells[2] != "00000000":
                    raw = bytes.fromhex(cells[2])[::-1]
                    return ".".join(str(b) for b in raw)
    except (OSError, ValueError):
        pass
    return ""


def _probe(preset: dict, host: str) -> dict | None:
    base = preset["base_url"].replace("127.0.0.1", host)
    info = {"base_url": base, "models_url": base + "/models", "api_key": "", "keyless": True}
    try:
        models = _providers.list_models(info, timeout=DETECT_TIMEOUT_S)["models"]
    except Exception:  # noqa: BLE001 - not running, or something else on that port
        return None
    if not models:
        return None
    return {"provider": preset["id"], "label": re.sub(r"\s*\(.*\)$", "", preset["label"]), "base_url": base,
            "where": "this server" if host == "127.0.0.1" else "the Windows host",
            "models": [m["id"] for m in models[:60]], "model": (choose(models, preset.get("model") or "") or [""])[0]}


def detect() -> list[dict]:
    hosts = [h for h in ("127.0.0.1", _windows_host()) if h]
    jobs = [(p, h) for h in hosts for p in agent_settings.PRESETS if p.get("keyless")]
    with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
        return [found for found in pool.map(lambda job: _probe(*job), jobs) if found]


# ---------------------------------------------------------------------------
# connecting
# ---------------------------------------------------------------------------
def choose(models: list[dict], *preferred: str) -> list[str]:
    """Model ids to try, best first: the preferred ones that exist, then models that can call tools."""
    ids = [str(m.get("id")) for m in models if m.get("id")]
    out = [p for p in preferred if p and p in ids]
    out += [str(m["id"]) for m in models if m.get("id") and m.get("tools") is not False and m["id"] not in out]
    out += [i for i in ids if i not in out]
    return out


def say_hello(info: dict, model: str) -> None:
    """Send one tiny message; raises ``SettingsError`` with the provider's reason when no reply comes back."""
    from .llm import ProviderError, stream_completion

    answered = False
    try:
        for event in stream_completion(db=None, model=model, info=info, temperature=0.2, timeout_s=TEST_TIMEOUT_S,
                                       deadline_s=TEST_TIMEOUT_S, max_tokens=1024, session_id="phonos-setup",
                                       messages=[{"role": "user", "content": "Reply with the single word: ready"}]):
            answered = answered or event.get("type") in ("text", "reasoning")
    except ProviderError as exc:
        raise agent_settings.SettingsError(str(getattr(exc, "detail", "") or exc)) from exc
    if not answered:
        raise agent_settings.SettingsError(f"{model} sent an empty reply.")


def _target(db, payload: dict) -> tuple[dict, dict | None, str]:
    """``(connection info, cloud preset or None, label)`` for what the user picked."""
    wanted = str(payload.get("provider") or "").strip()
    preset = next((p for p in agent_settings.PRESETS if p["id"] == wanted), None)
    if wanted and wanted != "custom" and preset is None:
        raise agent_settings.SettingsError("Unknown provider.")
    if preset and not preset.get("keyless"):
        base, models_url, label = preset["base_url"], preset["models_url"], preset["label"]
    else:
        base = agent_settings.validate_url(payload.get("base_url") or (preset or {}).get("base_url") or "",
                                           field="Server address")
        models_url = base + "/models"
        label = (re.sub(r"\s*\(.*\)$", "", preset["label"]) if preset
                 else f"Custom ({urllib.parse.urlparse(base).hostname})")
    cloud = agent_settings.provider_for_url(base)
    key = agent_settings._clean_key(payload.get("api_key"))
    if not key:
        rows = agent_settings._read_rows(db)
        current = agent_settings.provider(db)
        if cloud:
            key = agent_settings._vault_read(rows, cloud["id"]) or agent_settings.provider_env_key(base)
        if not key and current["base_url"].rstrip("/") == base.rstrip("/"):
            key = current.get("api_key") or ""   # only ever sent to the endpoint it was stored for
    keyless = agent_settings.is_keyless_url(base)
    if not key and not keyless:
        raise agent_settings.SettingsError(f"Paste your {label} API key first.")
    return ({"base_url": base, "models_url": models_url, "api_key": key, "keyless": keyless,
             "kind": _providers.kind_for(base)}, cloud, label)


def connect(db, user_id: int, payload: dict) -> dict:
    """Check the key, pick a model, get a real reply, and only then save everything."""
    before = agent_settings.read_settings(db)
    if before.get("env_locked"):
        raise agent_settings.SettingsError(
            "The endpoint is set in the server environment (PHONOS_AGENT_BASE_URL / PHONOS_AGENT_API_KEY); change it there.")
    info, cloud, label = _target(db, payload)
    same_endpoint = before["base_url"].rstrip("/") == info["base_url"].rstrip("/")
    named = str(payload.get("model") or "").strip()[:160]
    models: list[dict] = []
    try:
        models = _providers.list_models(info)["models"]
    except _providers.ProviderHTTPError as exc:
        # Some servers have no model list; with a model id the test message below decides.
        if not named or exc.status in (401, 403) or not exc.status:
            raise agent_settings.SettingsError(exc.detail) from exc
    if named:
        candidates = [named]
    else:
        preset_model = next((p["model"] for p in agent_settings.PRESETS
                             if p["base_url"] == info["base_url"]), "")
        candidates = choose(models, before["model"] if same_endpoint else "", preset_model)[:MAX_TRIES]
    if not candidates:
        raise agent_settings.SettingsError("The server answered but offers no chat model.")

    problem: Exception | None = None
    model = ""
    for candidate in candidates:
        try:
            say_hello(info, candidate)
            model = candidate
            break
        except agent_settings.SettingsError as exc:
            problem = exc
    if not model:
        raise agent_settings.SettingsError(f"Connected to {label}, but {candidates[-1]} did not answer: {problem}")

    typed = agent_settings._clean_key(payload.get("api_key"))
    changes: dict = {"provider_label": label, "base_url": info["base_url"], "models_url": info["models_url"],
                     "model": model, "orchestrator_profile": "", "orchestrator_model": ""}
    if typed and cloud:
        agent_settings.save_vault_key(db, user_id, cloud["id"], typed)
        changes["clear_api_key"] = True      # an older key on the endpoint would win over the new one
    elif typed:
        changes["api_key"] = typed
    elif not same_endpoint:
        changes["clear_api_key"] = True      # never send the old endpoint's key to the new one
    if "sub_model" in payload:
        sub_model = str(payload.get("sub_model") or "").strip()
        changes.update({"subagent_profile": agent_settings.DEFAULT_PROFILE if sub_model else "",
                        "subagent_model": sub_model})
    elif not same_endpoint and before.get("subagent_profile") in ("", agent_settings.DEFAULT_PROFILE):
        changes["subagent_model"] = ""       # that model id belongs to the previous endpoint
    agent_settings.save_settings(db, user_id, changes)
    agent_settings.model_cache_clear()
    return {"model": model, "provider_label": label,
            "models": [{"id": m["id"], "name": m.get("name") or "", "tools": m.get("tools")}
                       for m in models[:MAX_MODELS] if m.get("id")]}
