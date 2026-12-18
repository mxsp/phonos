"""Provider, model and assistant settings for Phonos Pandora (Gimel AgentLab parity).

Secrets live in ``phonos_agent_settings`` sealed via ``data_crypto``; plaintext
keys are never returned to the browser.  Key resolution for an endpoint:

1. ``PHONOS_AGENT_API_KEY`` (environment override, main endpoint only),
2. the key stored on the endpoint itself (main settings or a profile),
3. the provider key saved under Settings → API keys (``key:<provider>`` rows),
4. the provider's own environment variable (``OPENAI_API_KEY`` …),
5. none – local inference servers (Ollama, LM Studio, vLLM, LAN) work keyless.
"""
from __future__ import annotations

import ipaddress
import json
import os
import re
import threading
import time
import urllib.parse

from ..helpers import data_crypto
from ..helpers.library_templates import ollama_port
from . import providers as _providers
from .db import as_dict, ensure_schema

GEMINI_BASE = "https://generativelanguage.googleapis.com/v1beta/openai"
GEMINI_MODELS = GEMINI_BASE + "/models"
# OpenCode Go: every Go text model is served through the OpenAI Chat Completions path.
OPENCODE_GO_BASE = "https://opencode.ai/inference/go/openai/v1"
OPENCODE_GO_MODELS = "https://opencode.ai/inference/go/v1/models"
LABEL = "phonos_agent.api_key"
VAULT_LABEL = "phonos_agent.vault_key"
VAULT_PREFIX = "key:"
MODEL_CACHE_SECONDS = 600
TOOL_MODES = ("auto", "native", "text")
EXEC_BACKENDS = ("sandbox", "shell")
TOOL_LOADING = ("deferred", "all")
MAX_STEPS_LIMIT = 60

DEFAULTS = {
    "provider_label": "Google Gemini",
    "base_url": GEMINI_BASE,
    "models_url": GEMINI_MODELS,
    "model": "gemini-3.5-flash",
    "temperature": "0.2",
    "max_steps": "10",
    "timeout_s": "180",
    "history_messages": "24",
    "context_chars": "160000",
    "web_enabled": "1",
    "system_prompt": "",
    # Cowork defaults
    # Thinking effort for new chats: "high" unless the admin picks another level ("off" sends none).
    "reasoning_effort": "high",
    "subagent_profile": "",
    "subagent_model": "",
    # Model routing: the orchestrator's default endpoint/model for new chats, and per-role agent models
    # ({"coder": {"profile": "local", "model": "qwen3:8b"}, …}, stored as JSON). See agent/routing.py.
    "orchestrator_profile": "",
    "orchestrator_model": "",
    "subagent_roles": "",
    "shell_enabled": "1",
    # Jobs, model runs and code start without a click (see agent/autonomy.py; irreversible steps still ask).
    "permission_default": "auto",
    # New chats start in Baller mode (full autonomy, larger budgets); "semi" or "interactive" switch it off.
    "work_mode_default": "baller",
    # Endpoint/provider names (labels, base URLs) shown to non-admin users: "0" hides them.
    "show_provider": "0",
    # Hindsight / Backpropagation judge: a second model reads each finished turn backwards
    # (finish -> root cause -> input) and runs a feedback loop on heavy tasks.
    "hindsight_review": "on",
    "hindsight_profile": "",
    "hindsight_model": "",
    "hindsight_heavy_steps": "4",
    "hindsight_max_loops": "2",
    # Helios parallel session visualizer: auto (runs unless orchestrator handles visuals), always, or off.
    "helios_visualizer": "auto",
    "helios_profile": "",
    "helios_model": "",
    # Two-tier model policy: Helios (economy, default worker tier) and Prometheus (frontier,
    # quota-limited). Empty tier fields auto-discover model aliases named Helios / Prometheus.
    "tier_policy": "on",
    "tier_helios": "",
    "tier_prometheus": "",
    "tier_frontier_calls": "2",
    "enabled": "0",
    # Harness
    "harness_prompt": "",
    "tool_mode": "auto",
    "max_tokens": "8192",
    # Model calling: optional fallback when the main model fails after N retries.
    "fallback_profile": "",
    "fallback_model": "",
    "fallback_after_retries": "3",
    # Long-horizon work
    "history_turns": "8",
    "auto_continue": "1",
    # Execution and browsing
    "exec_backend": "sandbox",
    "sandbox_network": "0",
    # Non-admins may run model-written code in the isolated sandbox (no network, no Phonos token,
    # read-only root, CPU/memory limits). The Phonos Shell and the phonos CLI stay admin-only.
    "sandbox_users": "1",
    "sandbox_users_network": "0",   # internet inside non-admins' sandboxes (admins: sandbox_network)
    # Pandora's code container (helpers/sandbox_container.py): "session" deploys it when a chat session
    # starts (downloading/building the image if needed), "on_demand" only with the first code run.
    "sandbox_deploy": "session",
    # Minutes without use after which the container and its storage are deleted.
    "sandbox_idle_minutes": "30",
    # "remove" also deletes the image once no sandbox is left (downloaded again next session); "keep".
    "sandbox_idle_image": "keep",
    # A registry image to download instead of building deploy/sandbox ("" = build).
    "sandbox_image": "",
    # Operator rules over what asks first and what runs by itself, per action group or tool name
    # (JSON {"code": "auto", "web": "ask", "run_models": "ask"}); see agent/autonomy.py.
    "tool_policy": "",
    # Privilege levels non-admin users may pick for their chats (JSON list; empty = all).
    "user_levels": "",
    "browser_enabled": "0",
    "tool_loading": "deferred",
    "vision": "auto",
    "library_context": "auto",
    "chat_summary": "auto",
    "background_runs": "on",
    # Speech output (Phonos Voice): auto = natural voice where the CPU keeps up, quality, speed.
    "voice_quality": "auto",
    # Models non-admin users may pick (JSON list of {"profile", "model"}; empty = all). See agent/llm_access.py.
    "user_models": "",
    # Admin-defined custom model aliases (JSON list of {"id", "name", "profile", "model", "description", "enabled"}).
    "model_aliases": "",
}
VOICE_QUALITY = ("auto", "quality", "speed")

DEFAULT_PROFILE = "default"
_IMAGE_REF = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/:@-]{0,254}$")
PROFILE_PREFIX = "profile:"
PROFILE_KEY_LABEL = "phonos_agent.profile_key"
# "" = the server default (``reasoning_effort``, itself "high" unless changed); "off" sends no effort.
EFFORTS = ("", "off", "low", "medium", "high")
DEFAULT_EFFORT = "high"
# "smart" is the ready-to-go default: see agent/autonomy.py for what runs by itself at each level.
PERMISSION_MODES = ("smart", "ask", "auto")
PRIVILEGE_LEVELS = ("smart", "ask", "auto", "ui_pilot")
WORK_MODES = ("interactive", "semi", "baller")
SANDBOX_DEPLOY = ("session", "on_demand")
SANDBOX_IDLE_IMAGE = ("keep", "remove")
# Operator policy values: "chat" follows the chat's level, "ask" always waits for a click, "auto" always runs.
POLICY_VALUES = ("chat", "ask", "auto")

PRESETS = [
    {
        "id": "gemini",
        "label": "Google Gemini",
        "base_url": GEMINI_BASE,
        "models_url": GEMINI_MODELS,
        "model": "gemini-3.5-flash",
        "key_env": "GEMINI_API_KEY",
    },
    {
        "id": "openai",
        "label": "OpenAI",
        "base_url": "https://api.openai.com/v1",
        "models_url": "https://api.openai.com/v1/models",
        "model": "gpt-4.1-mini",
        "key_env": "OPENAI_API_KEY",
    },
    {
        "id": "anthropic",
        "label": "Anthropic Claude (native Messages API)",
        "base_url": "https://api.anthropic.com/v1",
        "models_url": "https://api.anthropic.com/v1/models",
        "model": "claude-opus-5-5",
        "key_env": "ANTHROPIC_API_KEY",
    },
    {
        "id": "openrouter",
        "label": "OpenRouter",
        "base_url": "https://openrouter.ai/api/v1",
        "models_url": "https://openrouter.ai/api/v1/models",
        "model": "google/gemini-2.5-flash",
        "key_env": "OPENROUTER_API_KEY",
    },
    {
        "id": "opencode-go",
        "label": "OpenCode Go",
        "base_url": OPENCODE_GO_BASE,
        "models_url": OPENCODE_GO_MODELS,
        "model": "kimi-k3",
        "key_env": "OPENCODE_API_KEY",
        "note": "OpenCode Go subscription (opencode.ai). Use a Console API key; usage limits apply per 5 h / week / month.",
    },
    {
        "id": "deepseek",
        "label": "DeepSeek",
        "base_url": "https://api.deepseek.com/v1",
        "models_url": "https://api.deepseek.com/v1/models",
        "model": "deepseek-chat",
        "key_env": "DEEPSEEK_API_KEY",
    },
    {
        "id": "groq",
        "label": "Groq",
        "base_url": "https://api.groq.com/openai/v1",
        "models_url": "https://api.groq.com/openai/v1/models",
        "model": "llama-3.3-70b-versatile",
        "key_env": "GROQ_API_KEY",
    },
    {
        "id": "mistral",
        "label": "Mistral AI",
        "base_url": "https://api.mistral.ai/v1",
        "models_url": "https://api.mistral.ai/v1/models",
        "model": "mistral-medium-latest",
        "key_env": "MISTRAL_API_KEY",
    },
    {
        "id": "xai",
        "label": "xAI Grok",
        "base_url": "https://api.x.ai/v1",
        "models_url": "https://api.x.ai/v1/models",
        "model": "grok-3-mini",
        "key_env": "XAI_API_KEY",
    },
    {
        "id": "ollama",
        "label": "Ollama (Local — Keyless)",
        "base_url": "http://127.0.0.1:11434/v1",
        "models_url": "http://127.0.0.1:11434/v1/models",
        "model": "qwen2.5:14b",
        "key_env": "",
        "keyless": True,
        "note": "Runs 100% locally via Ollama with no API key required.",
    },
    {
        "id": "phonos-ollama",
        "label": "Ollama in Phonos (Local — Keyless)",
        "base_url": f"http://127.0.0.1:{ollama_port()}/v1",
        "models_url": f"http://127.0.0.1:{ollama_port()}/v1/models",
        "model": "",
        "key_env": "",
        "keyless": True,
        "note": "The engine Phonos runs itself. Install it and download models in Model Library → Ollama.",
    },
    {
        "id": "lmstudio",
        "label": "LM Studio (Local — Keyless)",
        "base_url": "http://127.0.0.1:1234/v1",
        "models_url": "http://127.0.0.1:1234/v1/models",
        "model": "local-model",
        "key_env": "",
        "keyless": True,
        "note": "Connects to LM Studio local server on port 1234.",
    },
    {
        "id": "vllm",
        "label": "vLLM / llama.cpp (Local GPU — Keyless)",
        "base_url": "http://127.0.0.1:8000/v1",
        "models_url": "http://127.0.0.1:8000/v1/models",
        "model": "",
        "key_env": "",
        "keyless": True,
        "note": "Connects to local vLLM or llama.cpp OpenAI-compatible server.",
    },
]

_MODEL_CACHE: dict[str, tuple[float, list[dict]]] = {}
_CACHE_LOCK = threading.Lock()


class SettingsError(Exception):
    """A user-facing settings or provider error."""


def _strip(value: str | None) -> str:
    return str(value or "").strip()


def _env(name: str) -> str:
    return _strip(os.environ.get(name))


def _base_is_gemini(base_url: str) -> bool:
    host = urllib.parse.urlparse(base_url or "").hostname or ""
    return host.endswith("generativelanguage.googleapis.com")


def is_keyless_url(base_url: str) -> bool:
    """Return True if ``base_url`` points to a local/LAN keyless inference host."""
    host = (urllib.parse.urlparse(base_url or "").hostname or "").lower()
    if not host:
        return False
    if host in ("localhost", "127.0.0.1", "::1", "host.docker.internal", "ollama", "vllm"):
        return True
    if host.endswith((".local", ".lan")):
        return True
    try:
        ip = ipaddress.ip_address(host)
        return ip.is_loopback or ip.is_private
    except ValueError:
        return False


def validate_url(url: str, *, field: str = "Base URL", allow_private: bool = True) -> str:
    url = _strip(url).rstrip("/")
    if not url:
        raise SettingsError(f"{field} is empty.")
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise SettingsError(f"{field} must start with http:// or https://.")
    if parsed.username or parsed.password:
        raise SettingsError(f"{field} must not contain credentials.")
    host = (parsed.hostname or "").lower()
    if not host:
        raise SettingsError(f"{field} has no host.")
    if host in ("169.254.169.254", "metadata.google.internal"):
        raise SettingsError(f"{field} points to a blocked cloud metadata host.")
    if len(url) > 400:
        raise SettingsError(f"{field} is too long.")
    return url


def _seal_key(value: str) -> str:
    value = _strip(value)
    if not value:
        return ""
    try:
        return data_crypto.seal(LABEL, value)
    except Exception as exc:
        raise SettingsError(f"The API key could not be stored: {exc}") from exc


def _open_key(value: str) -> str:
    if not value:
        return ""
    try:
        return data_crypto.unseal(LABEL, value) or ""
    except Exception:
        return ""


def env_key(base_url: str) -> str:
    host = (urllib.parse.urlparse(base_url or "").hostname or "").lower()
    key = _env("PHONOS_AGENT_API_KEY") or _env("AGENT_API_KEY")
    if key:
        return key
    if "generativelanguage.googleapis.com" in host:
        return _env("GEMINI_API_KEY") or _env("GOOGLE_API_KEY")
    if "api.openai.com" in host:
        return _env("OPENAI_API_KEY")
    if "api.anthropic.com" in host:
        return _env("ANTHROPIC_API_KEY")
    if "openrouter.ai" in host:
        return _env("OPENROUTER_API_KEY")
    if host == "opencode.ai" or host.endswith(".opencode.ai"):
        return _env("OPENCODE_API_KEY")
    if "api.deepseek.com" in host:
        return _env("DEEPSEEK_API_KEY")
    if "api.groq.com" in host:
        return _env("GROQ_API_KEY")
    if "api.mistral.ai" in host:
        return _env("MISTRAL_API_KEY")
    if "api.x.ai" in host:
        return _env("XAI_API_KEY")
    return ""


def _override_key() -> str:
    """``PHONOS_AGENT_API_KEY`` forces one key for the main endpoint."""
    return _env("PHONOS_AGENT_API_KEY") or _env("AGENT_API_KEY")


def provider_env_key(base_url: str) -> str:
    """The provider's own environment variable (OPENAI_API_KEY …), ignoring the override."""
    preset = provider_for_url(base_url)
    if not preset or not preset.get("key_env"):
        return ""
    value = _env(preset["key_env"])
    if not value and preset["id"] == "gemini":
        value = _env("GOOGLE_API_KEY")
    return value


def provider_for_url(base_url: str) -> dict | None:
    """The cloud preset whose host matches ``base_url`` (None for local/custom hosts)."""
    host = _providers.host_of(base_url)
    if not host:
        return None
    for preset in PRESETS:
        if preset.get("keyless"):
            continue
        preset_host = _providers.host_of(preset["base_url"])
        if preset_host and (host == preset_host or host.endswith("." + preset_host)):
            return preset
    return None


def _key_hint(key: str) -> str:
    key = _strip(key)
    if not key:
        return ""
    return ("…" + key[-4:]) if len(key) > 8 else "set"


def _clean_key(value) -> str:
    key = _strip(value)
    if not key:
        return ""
    if any(ch.isspace() for ch in key):
        raise SettingsError("The API key must not contain spaces or line breaks.")
    if len(key) > 512:
        raise SettingsError("The API key is too long.")
    return key


def _vault_read(rows: dict, provider_id: str) -> str:
    sealed = rows.get(VAULT_PREFIX + provider_id) or ""
    if not sealed:
        return ""
    try:
        return data_crypto.unseal(VAULT_LABEL, sealed) or ""
    except Exception:  # noqa: BLE001
        return ""


def _vault_fallback_key(db, base_url: str, rows: dict | None = None) -> str:
    """The key saved under Settings → API keys for the provider of ``base_url``."""
    preset = provider_for_url(base_url)
    if not preset:
        return ""
    rows = rows if rows is not None else _read_rows(db)
    return _vault_read(rows, preset["id"])


def key_providers() -> list[dict]:
    """Cloud providers that take an API key."""
    return [p for p in PRESETS if not p.get("keyless")]


def key_status(db) -> list[dict]:
    """One row per cloud provider: where its key comes from, never the key itself."""
    rows = _read_rows(db)
    out = []
    for preset in key_providers():
        stored = _vault_read(rows, preset["id"])
        env = _env(preset.get("key_env") or "") or (_env("GOOGLE_API_KEY") if preset["id"] == "gemini" else "")
        out.append({
            "id": preset["id"],
            "label": preset["label"],
            "env_var": preset.get("key_env") or "",
            "base_url": preset["base_url"],
            "stored": bool(stored),
            "stored_hint": _key_hint(stored),
            "env": bool(env),
            "source": "database" if stored else ("environment" if env else "none"),
            "set": bool(stored or env),
        })
    return out


def save_vault_key(db, user_id: int, provider_id: str, api_key: str) -> dict:
    ensure_schema(db)
    if provider_id not in {p["id"] for p in key_providers()}:
        raise SettingsError("Unknown provider.")
    key = _clean_key(api_key)
    if not key:
        raise SettingsError("Paste an API key first.")
    try:
        sealed = data_crypto.seal(VAULT_LABEL, key)
    except Exception as exc:  # noqa: BLE001
        raise SettingsError(f"The API key could not be stored: {exc}") from exc
    _upsert_setting(db, VAULT_PREFIX + provider_id, sealed, user_id)
    db.commit()
    model_cache_clear()
    return next(row for row in key_status(db) if row["id"] == provider_id)


def delete_vault_key(db, provider_id: str) -> bool:
    ensure_schema(db)
    cursor = db.execute(
        "DELETE FROM phonos_agent_settings WHERE setting_key = %s", (VAULT_PREFIX + provider_id,)
    )
    db.commit()
    model_cache_clear()
    return bool(cursor.rowcount)


def test_vault_key(db, provider_id: str, api_key: str | None = None) -> dict:
    """List models of a cloud provider with its stored (or a just-typed) key."""
    preset = next((p for p in key_providers() if p["id"] == provider_id), None)
    if not preset:
        raise SettingsError("Unknown provider.")
    key = _clean_key(api_key) if api_key else ""
    if not key:
        key = _vault_read(_read_rows(db), provider_id) or provider_env_key(preset["base_url"])
    if not key:
        raise SettingsError("No key is stored for this provider yet.")
    info = {"base_url": preset["base_url"], "models_url": preset["models_url"], "api_key": key, "keyless": False}
    try:
        result = _providers.list_models(info)
    except _providers.ProviderHTTPError as exc:
        try:
            from ..helpers.model_providers import record_test_result

            record_test_result(db, provider_id, {"ok": False, "detail": str(exc.detail)})
        except Exception:  # noqa: BLE001
            pass
        raise SettingsError(exc.detail) from exc
    try:
        from ..helpers.model_providers import record_test_result

        record_test_result(db, provider_id, {"ok": True, "detail": f"{len(result['models'])} model(s)"})
    except Exception:  # noqa: BLE001
        pass
    return {"ok": True, "provider": provider_id, "models": len(result["models"]),
            "sample": [m["id"] for m in result["models"][:8]]}


def _read_rows(db) -> dict[str, str]:
    ensure_schema(db)
    rows = db.execute(
        "SELECT setting_key, setting_value FROM phonos_agent_settings"
    ).fetchall()
    out: dict[str, str] = {}
    for row in rows:
        item = as_dict(row) or {}
        key = item.get("setting_key")
        if key:
            out[str(key)] = item.get("setting_value") or ""
    return out


def read_settings(db) -> dict:
    rows = _read_rows(db)
    base_url = (
        _env("PHONOS_AGENT_BASE_URL")
        or rows.get("base_url")
        or DEFAULTS["base_url"]
    )
    model = _env("PHONOS_AGENT_MODEL") or rows.get("model") or DEFAULTS["model"]
    models_url = (
        _env("PHONOS_AGENT_MODELS_URL")
        or rows.get("models_url")
        or (base_url.rstrip("/") + "/models")
    )
    keyless = is_keyless_url(base_url)
    override = _override_key()
    main_key = _open_key(rows.get("api_key") or "")
    vault_key = _vault_fallback_key(db, base_url, rows)
    provider_env = provider_env_key(base_url)
    if override:
        key_source, active = "environment", override
    elif main_key:
        key_source, active = "database", main_key
    elif vault_key:
        key_source, active = "vault", vault_key
    elif provider_env:
        key_source, active = "environment", provider_env
    elif keyless:
        key_source, active = "keyless", ""
    else:
        key_source, active = "none", ""
    key_provider = provider_for_url(base_url)
    tool_mode = rows.get("tool_mode") or DEFAULTS["tool_mode"]

    return {
        "provider_label": rows.get("provider_label") or DEFAULTS["provider_label"],
        "base_url": base_url,
        "models_url": models_url,
        "model": model,
        "temperature": rows.get("temperature") or DEFAULTS["temperature"],
        "max_steps": rows.get("max_steps") or DEFAULTS["max_steps"],
        "timeout_s": rows.get("timeout_s") or DEFAULTS["timeout_s"],
        "history_messages": rows.get("history_messages") or DEFAULTS["history_messages"],
        "context_chars": rows.get("context_chars") or DEFAULTS["context_chars"],
        "web_enabled": rows.get("web_enabled", DEFAULTS["web_enabled"]) == "1",
        "system_prompt": rows.get("system_prompt") or "",
        "api_key_set": bool(active or keyless),
        "api_key_source": key_source,
        "api_key_hint": _key_hint(active),
        "main_key_stored": bool(main_key),
        "key_provider": key_provider["id"] if key_provider else "",
        "key_provider_label": key_provider["label"] if key_provider else "",
        "kind": _providers.kind_for(base_url),
        "keyless": keyless,
        "key_managed": False,
        "env_locked": bool(_env("PHONOS_AGENT_BASE_URL") or override),
        "harness_prompt": rows.get("harness_prompt") or "",
        "tool_mode": tool_mode if tool_mode in TOOL_MODES else "auto",
        "max_tokens": rows.get("max_tokens") or DEFAULTS["max_tokens"],
        "fallback_profile": rows.get("fallback_profile") or "",
        "fallback_model": rows.get("fallback_model") or "",
        "fallback_after_retries": max(0, min(10, _int_or(rows.get("fallback_after_retries"), int(DEFAULTS["fallback_after_retries"])))),
        "history_turns": rows.get("history_turns") or DEFAULTS["history_turns"],
        "auto_continue": rows.get("auto_continue", DEFAULTS["auto_continue"]) == "1",
        "exec_backend": rows.get("exec_backend") if rows.get("exec_backend") in EXEC_BACKENDS
        else DEFAULTS["exec_backend"],
        "sandbox_network": rows.get("sandbox_network", DEFAULTS["sandbox_network"]) == "1",
        "sandbox_users": rows.get("sandbox_users", DEFAULTS["sandbox_users"]) == "1",
        "sandbox_users_network": rows.get("sandbox_users_network", DEFAULTS["sandbox_users_network"]) == "1",
        "sandbox_deploy": rows.get("sandbox_deploy") if rows.get("sandbox_deploy") in SANDBOX_DEPLOY
        else DEFAULTS["sandbox_deploy"],
        "sandbox_idle_minutes": _int_or(rows.get("sandbox_idle_minutes"), int(DEFAULTS["sandbox_idle_minutes"])),
        "sandbox_idle_image": rows.get("sandbox_idle_image") if rows.get("sandbox_idle_image") in SANDBOX_IDLE_IMAGE
        else DEFAULTS["sandbox_idle_image"],
        "sandbox_image": rows.get("sandbox_image") or "",
        "tool_policy": load_tool_policy(rows.get("tool_policy")),
        "user_levels": load_user_levels(rows.get("user_levels")),
        "browser_enabled": rows.get("browser_enabled", DEFAULTS["browser_enabled"]) == "1",
        "tool_loading": rows.get("tool_loading") if rows.get("tool_loading") in TOOL_LOADING
        else DEFAULTS["tool_loading"],
        "vision": "off" if rows.get("vision") == "off" else "auto",
        "library_context": "off" if rows.get("library_context") == "off" else "auto",
        "chat_summary": "off" if rows.get("chat_summary") == "off" else "auto",
        "background_runs": "off" if rows.get("background_runs") == "off" else "on",
        "voice_quality": rows.get("voice_quality") if rows.get("voice_quality") in VOICE_QUALITY else "auto",
        # A stored "" (older installs, "provider default") now means the default effort, high.
        "reasoning_effort": rows.get("reasoning_effort") if rows.get("reasoning_effort") in EFFORTS[1:]
        else DEFAULT_EFFORT,
        "subagent_profile": rows.get("subagent_profile") or "",
        "subagent_model": rows.get("subagent_model") or "",
        "orchestrator_profile": rows.get("orchestrator_profile") or "",
        "orchestrator_model": rows.get("orchestrator_model") or "",
        "subagent_roles": load_agent_roles(rows.get("subagent_roles")),
        "shell_enabled": rows.get("shell_enabled", DEFAULTS["shell_enabled"]) == "1",
        "permission_default": rows.get("permission_default") if rows.get("permission_default") in PERMISSION_MODES
        else DEFAULTS["permission_default"],
        "work_mode_default": rows.get("work_mode_default") if rows.get("work_mode_default") in WORK_MODES
        else DEFAULTS["work_mode_default"],
        "show_provider": rows.get("show_provider", DEFAULTS["show_provider"]) == "1",
        "hindsight_review": rows.get("hindsight_review") if rows.get("hindsight_review") in ("on", "off")
        else DEFAULTS["hindsight_review"],
        "hindsight_profile": rows.get("hindsight_profile") or "",
        "hindsight_model": rows.get("hindsight_model") or "",
        "hindsight_heavy_steps": _int_or(rows.get("hindsight_heavy_steps"), int(DEFAULTS["hindsight_heavy_steps"])),
        "hindsight_max_loops": _int_or(rows.get("hindsight_max_loops"), int(DEFAULTS["hindsight_max_loops"])),
        "helios_visualizer": rows.get("helios_visualizer") if rows.get("helios_visualizer") in ("auto", "always", "off")
        else DEFAULTS["helios_visualizer"],
        "helios_profile": rows.get("helios_profile") or "",
        "helios_model": rows.get("helios_model") or "",
        "tier_policy": "off" if (rows.get("tier_policy") or DEFAULTS["tier_policy"]) == "off" else "on",
        "tier_helios": rows.get("tier_helios") or "",
        "tier_prometheus": rows.get("tier_prometheus") or "",
        "tier_frontier_calls": str(max(0, min(20, _int_or(
            rows.get("tier_frontier_calls"), int(DEFAULTS["tier_frontier_calls"]))))),
        "enabled": copilot_enabled(db, rows),
        "enabled_source": enabled_source(rows),
        "user_models": _user_models(rows.get("user_models")),
        "model_aliases": _model_aliases(rows.get("model_aliases")),
    }


def _int_or(raw, default: int) -> int:
    try:
        return int(raw)
    except (TypeError, ValueError):
        return default


def load_tool_policy(raw) -> dict[str, str]:
    """``{group or tool name: "ask" | "auto"}``; "chat" entries and unknown values are dropped."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw) if raw.strip() else {}
        except ValueError:
            raw = {}
    if not isinstance(raw, dict):
        return {}
    out = {}
    for key, value in raw.items():
        key = str(key or "").strip().lower()[:80]
        value = str(value or "").strip().lower()
        if key and value in ("ask", "auto") and all(c.isalnum() or c == "_" for c in key):
            out[key] = value
    return out


def load_user_levels(raw) -> list[str]:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw) if raw.strip() else []
        except ValueError:
            raw = []
    if not isinstance(raw, list):
        return []
    return [lvl for lvl in PRIVILEGE_LEVELS if lvl in {str(x).strip().lower() for x in raw}]


def _user_models(raw) -> list[dict]:
    from .llm_access import parse  # late import: llm_access imports routing, which imports this module

    return parse(raw)


def _model_aliases(raw) -> list[dict]:
    from .model_aliases import parse

    return parse(raw)


def public_settings(db) -> dict:
    """Settings that are safe to send to every signed-in user."""
    data = read_settings(db)
    data.pop("api_key", None)
    return data


def save_settings(db, user_id: int, payload: dict) -> dict:
    ensure_schema(db)
    allowed = {
        "provider_label",
        "base_url",
        "models_url",
        "model",
        "temperature",
        "max_steps",
        "timeout_s",
        "history_messages",
        "context_chars",
        "web_enabled",
        "system_prompt",
        "reasoning_effort",
        "subagent_profile",
        "subagent_model",
        "orchestrator_profile",
        "orchestrator_model",
        "subagent_roles",
        "shell_enabled",
        "permission_default",
        "work_mode_default",
        "show_provider",
        "hindsight_review",
        "hindsight_profile",
        "hindsight_model",
        "hindsight_heavy_steps",
        "hindsight_max_loops",
        "helios_visualizer",
        "helios_profile",
        "helios_model",
        "tier_policy",
        "tier_helios",
        "tier_prometheus",
        "tier_frontier_calls",
        "enabled",
        "harness_prompt",
        "tool_mode",
        "max_tokens",
        "fallback_profile",
        "fallback_model",
        "fallback_after_retries",
        "history_turns",
        "auto_continue",
        "exec_backend",
        "sandbox_network",
        "sandbox_users",
        "sandbox_users_network",
        "sandbox_deploy",
        "sandbox_idle_minutes",
        "sandbox_idle_image",
        "sandbox_image",
        "tool_policy",
        "user_levels",
        "browser_enabled",
        "tool_loading",
        "vision",
        "library_context",
        "chat_summary",
        "background_runs",
        "voice_quality",
        "user_models",
        "model_aliases",
    }
    updates: dict[str, str] = {}
    if "user_models" in payload:
        if not isinstance(payload.get("user_models"), list):
            raise SettingsError("user_models must be a list of {profile, model}.")
        updates["user_models"] = json.dumps(_user_models(payload.get("user_models")))
    if "model_aliases" in payload:
        raw_aliases = payload.get("model_aliases")
        if not isinstance(raw_aliases, list):
            raise SettingsError("model_aliases must be a list of {name, profile, model}.")
        cleaned_aliases = _model_aliases(raw_aliases)
        for item in cleaned_aliases:
            pid = item.get("profile") or DEFAULT_PROFILE
            if pid != DEFAULT_PROFILE and not get_profile(db, pid):
                raise SettingsError(f"Alias '{item['name']}' points to an unknown endpoint profile ({pid}).")
        updates["model_aliases"] = json.dumps(cleaned_aliases, ensure_ascii=False)
    if "harness_prompt" in payload:
        updates["harness_prompt"] = str(payload.get("harness_prompt") or "").strip()[:32000]
    if "tool_mode" in payload:
        mode = _strip(payload.get("tool_mode")).lower() or "auto"
        if mode not in TOOL_MODES:
            raise SettingsError("Tool calling must be auto, native or text.")
        updates["tool_mode"] = mode
    if "reasoning_effort" in payload:
        effort = _strip(payload.get("reasoning_effort")).lower() or DEFAULT_EFFORT
        if effort not in EFFORTS:
            raise SettingsError("Thinking effort must be off, low, medium or high.")
        updates["reasoning_effort"] = effort
    if "subagent_profile" in payload:
        profile_id = _strip(payload.get("subagent_profile"))
        if profile_id and profile_id not in (DEFAULT_PROFILE, "alias") and not get_profile(db, profile_id):
            raise SettingsError("The subagent endpoint profile does not exist.")
        updates["subagent_profile"] = profile_id
    if "subagent_model" in payload:
        updates["subagent_model"] = _strip(payload.get("subagent_model"))[:160]
    if "orchestrator_profile" in payload:
        profile_id = _strip(payload.get("orchestrator_profile"))
        if profile_id and profile_id not in (DEFAULT_PROFILE, "alias") and not get_profile(db, profile_id):
            raise SettingsError("The orchestrator endpoint profile does not exist.")
        updates["orchestrator_profile"] = "" if profile_id == DEFAULT_PROFILE else profile_id
    if "orchestrator_model" in payload:
        updates["orchestrator_model"] = _strip(payload.get("orchestrator_model"))[:160]
    if "subagent_roles" in payload:
        updates["subagent_roles"] = json.dumps(clean_agent_roles(db, payload.get("subagent_roles")), sort_keys=True)
    if "fallback_profile" in payload:
        profile_id = _strip(payload.get("fallback_profile"))
        if profile_id and profile_id not in (DEFAULT_PROFILE, "alias") and not get_profile(db, profile_id):
            raise SettingsError("The fallback endpoint profile does not exist.")
        updates["fallback_profile"] = profile_id
    if "fallback_model" in payload:
        updates["fallback_model"] = _strip(payload.get("fallback_model"))[:160]
    if "fallback_after_retries" in payload:
        try:
            n_fb = int(payload.get("fallback_after_retries"))
        except (TypeError, ValueError) as exc:
            raise SettingsError("fallback_after_retries must be a whole number (0–10).") from exc
        updates["fallback_after_retries"] = str(max(0, min(10, n_fb)))
    for flag in ("auto_continue", "sandbox_network", "sandbox_users", "sandbox_users_network", "browser_enabled"):
        if flag in payload:
            updates[flag] = "1" if payload.get(flag) else "0"
    if "sandbox_deploy" in payload:
        deploy = _strip(payload.get("sandbox_deploy")).lower() or DEFAULTS["sandbox_deploy"]
        if deploy not in SANDBOX_DEPLOY:
            raise SettingsError("Sandbox deployment must be session or on_demand.")
        updates["sandbox_deploy"] = deploy
    if "sandbox_idle_image" in payload:
        keep = _strip(payload.get("sandbox_idle_image")).lower() or "keep"
        if keep not in SANDBOX_IDLE_IMAGE:
            raise SettingsError("The idle sandbox image must be kept or removed.")
        updates["sandbox_idle_image"] = keep
    if "sandbox_image" in payload:
        image = _strip(payload.get("sandbox_image"))
        if image and not _IMAGE_REF.match(image):
            raise SettingsError("The sandbox image must be a registry reference such as ghcr.io/org/sandbox:1.2.")
        updates["sandbox_image"] = image
    if "tool_policy" in payload:
        raw = payload.get("tool_policy")
        if not isinstance(raw, dict):
            raise SettingsError("tool_policy must be an object of {group or tool: chat|ask|auto}.")
        for key, value in raw.items():
            if str(value or "chat").strip().lower() not in POLICY_VALUES:
                raise SettingsError(f"The rule for {key} must be chat, ask or auto.")
        updates["tool_policy"] = json.dumps(load_tool_policy(raw), sort_keys=True)
    if "user_levels" in payload:
        raw = payload.get("user_levels")
        if not isinstance(raw, list):
            raise SettingsError("user_levels must be a list of privilege levels.")
        bad = [str(x) for x in raw if str(x).strip().lower() not in PRIVILEGE_LEVELS]
        if bad:
            raise SettingsError(f"Unknown privilege level: {', '.join(bad)}.")
        updates["user_levels"] = json.dumps(load_user_levels(raw))
    if "exec_backend" in payload:
        backend = _strip(payload.get("exec_backend")).lower() or "sandbox"
        if backend not in EXEC_BACKENDS:
            raise SettingsError("Code execution must use the sandbox or the shell.")
        updates["exec_backend"] = backend
    if "tool_loading" in payload:
        loading = _strip(payload.get("tool_loading")).lower() or "deferred"
        if loading not in TOOL_LOADING:
            raise SettingsError("Tool loading must be deferred or all.")
        updates["tool_loading"] = loading
    if "vision" in payload:
        vision = _strip(payload.get("vision")).lower() or "auto"
        if vision not in ("auto", "off"):
            raise SettingsError("Vision must be auto or off.")
        updates["vision"] = vision
    if "voice_quality" in payload:
        quality = _strip(payload.get("voice_quality")).lower() or "auto"
        if quality not in VOICE_QUALITY:
            raise SettingsError("Voice must be auto, quality or speed.")
        updates["voice_quality"] = quality
    if "library_context" in payload:
        lib = _strip(payload.get("library_context")).lower() or "auto"
        if lib not in ("auto", "off"):
            raise SettingsError("Library context must be auto or off.")
        updates["library_context"] = lib
    if "chat_summary" in payload:
        mode = _strip(payload.get("chat_summary")).lower() or "auto"
        if mode not in ("auto", "off"):
            raise SettingsError("Chat summary must be auto or off.")
        updates["chat_summary"] = mode
    if "background_runs" in payload:
        value = payload.get("background_runs")
        mode = ("on" if value else "off") if isinstance(value, bool) else (_strip(value).lower() or "on")
        if mode not in ("on", "off"):
            raise SettingsError("Background runs must be on or off.")
        updates["background_runs"] = mode
    if "shell_enabled" in payload:
        updates["shell_enabled"] = "1" if payload.get("shell_enabled") else "0"
    if "show_provider" in payload:
        updates["show_provider"] = "1" if payload.get("show_provider") else "0"
    if "work_mode_default" in payload:
        wm = _strip(payload.get("work_mode_default")).lower() or DEFAULTS["work_mode_default"]
        if wm not in WORK_MODES:
            raise SettingsError("The default work mode must be baller, semi or interactive.")
        updates["work_mode_default"] = wm
    if "hindsight_review" in payload:
        value = payload.get("hindsight_review")
        mode = ("on" if value else "off") if isinstance(value, bool) else (_strip(value).lower() or "on")
        if mode not in ("on", "off"):
            raise SettingsError("The hindsight reviewer must be on or off.")
        updates["hindsight_review"] = mode
    if "hindsight_profile" in payload:
        profile_id = _strip(payload.get("hindsight_profile"))
        if profile_id and profile_id not in (DEFAULT_PROFILE, "alias") and not get_profile(db, profile_id):
            raise SettingsError("The backpropagation judge's endpoint profile does not exist.")
        updates["hindsight_profile"] = profile_id
    if "hindsight_model" in payload:
        updates["hindsight_model"] = _strip(payload.get("hindsight_model"))[:160]
    if "helios_visualizer" in payload:
        value = payload.get("helios_visualizer")
        hmode = ("auto" if value else "off") if isinstance(value, bool) else (_strip(value).lower() or "auto")
        if hmode not in ("auto", "always", "off"):
            raise SettingsError("Helios visualizer must be auto, always or off.")
        updates["helios_visualizer"] = hmode
    if "helios_profile" in payload:
        profile_id = _strip(payload.get("helios_profile"))
        if profile_id and profile_id not in (DEFAULT_PROFILE, "alias") and not get_profile(db, profile_id):
            raise SettingsError("The Helios visualizer endpoint profile does not exist.")
        updates["helios_profile"] = profile_id
    if "helios_model" in payload:
        updates["helios_model"] = _strip(payload.get("helios_model"))[:160]
    if "tier_policy" in payload:
        value = payload.get("tier_policy")
        mode = ("on" if value else "off") if isinstance(value, bool) else (_strip(value).lower() or "on")
        if mode not in ("on", "off"):
            raise SettingsError("The tier policy must be on or off.")
        updates["tier_policy"] = mode
    if "tier_helios" in payload:
        updates["tier_helios"] = _strip(payload.get("tier_helios"))[:160]
    if "tier_prometheus" in payload:
        updates["tier_prometheus"] = _strip(payload.get("tier_prometheus"))[:160]
    if "tier_frontier_calls" in payload:
        try:
            calls = int(str(payload.get("tier_frontier_calls")).strip())
        except (TypeError, ValueError) as exc:
            raise SettingsError("Frontier-tier calls per turn must be a whole number (0-20).") from exc
        if not 0 <= calls <= 20:
            raise SettingsError("Frontier-tier calls per turn must be between 0 and 20.")
        updates["tier_frontier_calls"] = str(calls)
    if "hindsight_heavy_steps" in payload:
        try:
            heavy_steps = int(payload.get("hindsight_heavy_steps"))
        except (TypeError, ValueError) as exc:
            raise SettingsError("Heavy-task step threshold must be a whole number (1-40).") from exc
        if not 1 <= heavy_steps <= 40:
            raise SettingsError("Heavy-task step threshold must be between 1 and 40.")
        updates["hindsight_heavy_steps"] = str(heavy_steps)
    if "hindsight_max_loops" in payload:
        try:
            max_loops = int(payload.get("hindsight_max_loops"))
        except (TypeError, ValueError) as exc:
            raise SettingsError("Max heavy-task feedback loops must be a whole number (1-4).") from exc
        if not 1 <= max_loops <= 4:
            raise SettingsError("Max heavy-task feedback loops must be between 1 and 4.")
        updates["hindsight_max_loops"] = str(max_loops)
    if "permission_default" in payload:
        mode = _strip(payload.get("permission_default")).lower()
        if mode not in PERMISSION_MODES:
            raise SettingsError("Permission mode must be smart, ask or auto.")
        updates["permission_default"] = mode
    if "enabled" in payload:
        updates["enabled"] = "1" if payload.get("enabled") else "0"
        _ENABLED_CACHE.clear()
    if "base_url" in payload:
        updates["base_url"] = validate_url(payload.get("base_url"), field="Base URL")
    if "models_url" in payload:
        # Empty means "derive from the base URL" (<base>/models).
        raw_models = _strip(payload.get("models_url"))
        updates["models_url"] = validate_url(raw_models, field="Models URL") if raw_models else ""
    if "model" in payload:
        updates["model"] = _strip(payload.get("model"))[:160]
    if "provider_label" in payload:
        updates["provider_label"] = _strip(payload.get("provider_label"))[:80]
    if "temperature" in payload:
        try:
            temperature = float(payload.get("temperature"))
        except (TypeError, ValueError) as exc:
            raise SettingsError("Temperature must be a number.") from exc
        if not 0 <= temperature <= 2:
            raise SettingsError("Temperature must be between 0 and 2.")
        updates["temperature"] = str(temperature)
    for name, low, high in (("max_steps", 1, MAX_STEPS_LIMIT), ("history_turns", 1, 50), ("timeout_s", 15, 900), ("history_messages", 4, 100),
                            ("context_chars", 8000, 2_000_000),
                            ("max_tokens", 256, 128000), ("sandbox_idle_minutes", 1, 1440)):
        if name in payload:
            try:
                value = int(payload.get(name))
            except (TypeError, ValueError) as exc:
                raise SettingsError(f"{name} must be a whole number.") from exc
            if not low <= value <= high:
                raise SettingsError(f"{name} must be between {low} and {high}.")
            updates[name] = str(value)
    if "web_enabled" in payload:
        updates["web_enabled"] = "1" if payload.get("web_enabled") else "0"
    if "system_prompt" in payload:
        updates["system_prompt"] = _strip(payload.get("system_prompt"))[:4000]

    for key, value in updates.items():
        if key not in allowed:
            continue
        existing = db.execute(
            "SELECT setting_key FROM phonos_agent_settings WHERE setting_key = %s",
            (key,),
        ).fetchone()
        if existing:
            db.execute(
                "UPDATE phonos_agent_settings SET setting_value = %s, "
                "updated_by = %s, updated_at = CURRENT_TIMESTAMP WHERE setting_key = %s",
                (value, user_id, key),
            )
        else:
            db.execute(
                "INSERT INTO phonos_agent_settings (setting_key, setting_value, updated_by, updated_at) "
                "VALUES (%s, %s, %s, CURRENT_TIMESTAMP)",
                (key, value, user_id),
            )
    if payload.get("clear_api_key"):
        db.execute(
            "DELETE FROM phonos_agent_settings WHERE setting_key = %s", ("api_key",)
        )
    if _strip(payload.get("api_key")):
        sealed = _seal_key(_clean_key(payload.get("api_key")))
        existing = db.execute(
            "SELECT setting_key FROM phonos_agent_settings WHERE setting_key = %s",
            ("api_key",),
        ).fetchone()
        if existing:
            db.execute(
                "UPDATE phonos_agent_settings SET setting_value = %s, updated_by = %s, "
                "updated_at = CURRENT_TIMESTAMP WHERE setting_key = %s",
                (sealed, user_id, "api_key"),
            )
        else:
            db.execute(
                "INSERT INTO phonos_agent_settings (setting_key, setting_value, updated_by, updated_at) "
                "VALUES (%s, %s, %s, CURRENT_TIMESTAMP)",
                ("api_key", sealed, user_id),
            )
    db.commit()
    return public_settings(db)


def provider(db, profile_id: str | None = None) -> dict:
    """Connection details for the default endpoint or a named profile."""
    if profile_id and profile_id != DEFAULT_PROFILE:
        profile = get_profile(db, profile_id, with_key=True)
        if profile:
            return profile_provider(profile, db=db)
    settings = read_settings(db)
    base_url = validate_url(settings["base_url"])
    keyless = is_keyless_url(base_url)
    rows = _read_rows(db)
    key, source = _override_key(), "environment"
    if not key:
        key, source = _open_key(rows.get("api_key") or ""), "database"
    if not key:
        key, source = _vault_fallback_key(db, base_url, rows), "vault"
    if not key:
        key, source = provider_env_key(base_url), "environment"
    if not key:
        source = "keyless" if keyless else "none"
    models_url = settings.get("models_url") or (base_url + "/models")
    try:
        models_url = validate_url(models_url, field="Models URL")
    except SettingsError:
        models_url = base_url + "/models"
    return {
        "base_url": base_url,
        "model": _strip(settings.get("model")),
        "models_url": models_url,
        "api_key": key,
        "keyless": keyless,
        "api_key_source": source,
        "kind": _providers.kind_for(base_url),
    }


def fetch_models_full(db, *, refresh: bool = False, profile_id: str | None = None,
                      include_all: bool = False) -> dict:
    """The endpoint's models with metadata, cached for ten minutes per endpoint and key."""
    info = provider(db, profile_id)
    if not info.get("api_key") and not info.get("keyless"):
        raise SettingsError(
            "No API key for this endpoint. Add one under Settings → API keys "
            "(or pick a local, keyless preset such as Ollama)."
        )
    cache_key = "|".join([info["models_url"], info["base_url"], _key_hint(info.get("api_key") or ""),
                          "all" if include_all else "chat"])
    now = time.time()
    with _CACHE_LOCK:
        cached = _MODEL_CACHE.get(cache_key)
    if cached and not refresh and now - cached[0] < MODEL_CACHE_SECONDS:
        return cached[1]
    try:
        result = _providers.list_models(info, include_all=include_all)
    except _providers.ProviderHTTPError as exc:
        raise SettingsError(exc.detail) from exc
    result["kind"] = info.get("kind") or _providers.kind_for(info["base_url"])
    result["key_source"] = info.get("api_key_source")
    with _CACHE_LOCK:
        _MODEL_CACHE[cache_key] = (now, result)
    return result


def fetch_models(db, *, refresh: bool = False, profile_id: str | None = None) -> list[dict]:
    """Return the endpoint's chat models (list form, kept for older callers)."""
    return fetch_models_full(db, refresh=refresh, profile_id=profile_id)["models"]


def test_provider(db, profile_id: str | None = None) -> dict:
    info = provider(db, profile_id)
    test_key = "llm" if not profile_id else f"llm:{profile_id}"
    try:
        result = fetch_models_full(db, refresh=True, profile_id=profile_id)
    except SettingsError as exc:
        try:
            from ..helpers.model_providers import record_test_result

            record_test_result(db, test_key, {"ok": False, "detail": str(exc)})
        except Exception:  # noqa: BLE001
            pass
        raise
    model = _strip(info.get("model"))
    ids = {m["id"] for m in result["models"]}
    payload = {
        "ok": True,
        "base_url": info["base_url"],
        "kind": result.get("kind"),
        "models": len(result["models"]),
        "key_source": info["api_key_source"],
        "model": model,
        "model_listed": (model in ids) if model and ids else None,
    }
    try:
        from ..helpers.model_providers import record_test_result

        record_test_result(db, test_key, {"ok": True, "detail": f"{len(result['models'])} model(s)"})
    except Exception:  # noqa: BLE001
        pass
    return payload


def llm_key_health(db, settings: dict | None = None) -> dict:
    """Key presence/source/masked hint and last connection-test health for the chat LLM endpoint."""
    current = settings if isinstance(settings, dict) else read_settings(db)
    last: dict = {}
    try:
        from ..helpers.model_providers import get_last_test

        last = get_last_test(db, "llm")
    except Exception:  # noqa: BLE001
        last = {}
    has_key = bool(current.get("api_key_set"))
    working = bool(last.get("ok")) if (has_key and isinstance(last, dict) and "ok" in last) else None
    keyless = bool(current.get("keyless"))
    if keyless:
        status = "keyless"
    elif not has_key:
        status = "missing"
    elif working is True:
        status = "working"
    elif working is False:
        status = "failing"
    else:
        status = "configured_untested"
    return {
        "has_key": has_key,
        "key_source": current.get("api_key_source") or "none",
        "key_hint": current.get("api_key_hint") or "",
        "keyless": keyless,
        "working": working,
        "status": status,
        "last_test": {
            "ok": last.get("ok") if isinstance(last, dict) else None,
            "at": last.get("at") if isinstance(last, dict) else None,
            "latency_ms": last.get("latency_ms") if isinstance(last, dict) else None,
            "detail": str((last or {}).get("detail") or "")[:240] if isinstance(last, dict) else "",
        } if last else {},
        "provider_label": current.get("provider_label"),
        "model": current.get("model"),
    }


def preset_list() -> list[dict]:
    return [
        {
            "id": item["id"],
            "label": item["label"],
            "base_url": item["base_url"],
            "models_url": item["models_url"],
            "model": item["model"],
            "key_env": item["key_env"],
            "keyless": bool(item.get("keyless")),
            "hidden_key": bool(item.get("hidden_key")),
            "note": item.get("note") or "",
        }
        for item in PRESETS
    ]


def numeric(settings: dict, key: str, default, cast=float):
    try:
        return cast(settings.get(key))
    except (TypeError, ValueError):
        return default


def model_cache_clear() -> None:
    with _CACHE_LOCK:
        _MODEL_CACHE.clear()


def build_chat_url(base_url: str) -> str:
    return _providers.chat_url(base_url)


# ---------------------------------------------------------------------------
# Enable switch (environment wins; otherwise the admin toggle in the UI)
# ---------------------------------------------------------------------------
_ENABLED_CACHE: dict[str, tuple[float, bool]] = {}


def _env_enabled() -> bool | None:
    try:
        from flask import current_app

        if "ENABLE_COPILOT_ENV" in current_app.config:
            # Read once at startup (routes/__init__.py); None means "not set".
            value = current_app.config.get("ENABLE_COPILOT_ENV")
            return None if value is None else bool(value)
    except RuntimeError:
        pass
    raw = os.environ.get("ENABLE_COPILOT")
    if raw is None or not raw.strip():
        return None
    return raw.strip().lower() in ("1", "true", "yes", "on")


def enabled_source(rows: dict | None = None) -> str:
    return "environment" if _env_enabled() is not None else "settings"


def copilot_ui_visible() -> bool:
    """Whether Phonos shows Pandora's entry points (sidebar, panel, project tab, buttons).

    Shown by default; ``PHONOS_SHOW_COPILOT=0`` (or false/no/off) hides them. Users only
    see them once Pandora is enabled; administrators also see them while it is off, to set
    it up. ``/agent`` and its API do not depend on this switch.
    """
    raw = os.environ.get("PHONOS_SHOW_COPILOT", "").strip().lower()
    return raw not in ("0", "false", "no", "off")


def copilot_enabled(db=None, rows: dict | None = None) -> bool:
    """Whether Pandora is switched on for every signed-in user."""
    env = _env_enabled()
    if env is not None:
        return env
    if rows is not None:
        return rows.get("enabled") == "1"
    now = time.time()
    cached = _ENABLED_CACHE.get("value")
    if cached and now - cached[0] < 5:
        return cached[1]
    try:
        from ..helpers import get_db

        value = _read_rows(db or get_db()).get("enabled") == "1"
    except Exception:  # noqa: BLE001
        value = False
    _ENABLED_CACHE["value"] = (now, value)
    return value


# ---------------------------------------------------------------------------
# Endpoint profiles (mxgpt-style: several named endpoints, one per chat)
# ---------------------------------------------------------------------------
def _profile_id(value) -> str:
    text = "".join(ch for ch in _strip(value).lower() if ch.isalnum() or ch in "-_")[:40]
    if not text:
        raise SettingsError("A profile id (letters, digits, - or _) is required.")
    if text == DEFAULT_PROFILE:
        raise SettingsError('"default" is reserved for the main endpoint.')
    return text


def _upsert_setting(db, key: str, value: str, user_id: int | None) -> None:
    existing = db.execute(
        "SELECT setting_key FROM phonos_agent_settings WHERE setting_key = %s", (key,)
    ).fetchone()
    if existing:
        db.execute(
            "UPDATE phonos_agent_settings SET setting_value = %s, updated_by = %s, "
            "updated_at = CURRENT_TIMESTAMP WHERE setting_key = %s",
            (value, user_id, key),
        )
    else:
        db.execute(
            "INSERT INTO phonos_agent_settings (setting_key, setting_value, updated_by, updated_at) "
            "VALUES (%s, %s, %s, CURRENT_TIMESTAMP)",
            (key, value, user_id),
        )


def agent_roles() -> tuple[str, ...]:
    """The agent and Team Lead roles a model can be assigned to.

    Leaf roles come from ``subagents.ROLES``; the Tier-1 Team Lead roles are included so an
    administrator can pin a specific lead (e.g. a red-team or modeling lead) in
    ``subagent_roles`` without disabling the two-tier policy for everyone else.
    """
    from .subagents import ROLES

    try:
        from .teams import LEAD_ROLES
    except Exception:  # noqa: BLE001 - defensive during partial imports
        LEAD_ROLES = {}
    return tuple(ROLES) + tuple(LEAD_ROLES)


def load_agent_roles(raw) -> dict[str, dict]:
    """Stored per-role agent models, tolerant of old or hand-edited rows (never raises)."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw) if raw.strip() else {}
        except ValueError:
            raw = {}
    out: dict[str, dict] = {}
    known = agent_roles()
    for role, entry in (raw.items() if isinstance(raw, dict) else []):
        if role in known and isinstance(entry, dict):
            profile, model = _strip(entry.get("profile")), _strip(entry.get("model"))[:160]
            if profile or model:
                out[role] = {"profile": profile, "model": model}
    return out


def clean_agent_roles(db, value) -> dict[str, dict]:
    """Validate a ``{role: {profile, model}}`` payload; an empty entry means "use the default agent"."""
    if value in (None, ""):
        return {}
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError as exc:
            raise SettingsError("Agent models must be a role → {profile, model} map.") from exc
    if not isinstance(value, dict):
        raise SettingsError("Agent models must be a role → {profile, model} map.")
    known = agent_roles()
    out: dict[str, dict] = {}
    for key, entry in value.items():
        role = _strip(key).lower()
        if role not in known:
            raise SettingsError(f"Unknown agent role “{role[:40]}”. Use one of: {', '.join(known)}.")
        if entry in (None, ""):
            continue
        if not isinstance(entry, dict):
            raise SettingsError(f"The {role} agent model must be an object with profile and model.")
        profile = _strip(entry.get("profile"))
        if profile and profile not in (DEFAULT_PROFILE, "alias") and not get_profile(db, profile):
            raise SettingsError(f"The endpoint profile of the {role} agent does not exist.")
        model = _strip(entry.get("model"))[:160]
        if profile or model:
            out[role] = {"profile": profile, "model": model}
    return out


def _profile_public(item: dict, rows: dict | None = None) -> dict:
    base_url = item.get("base_url") or ""
    sealed = item.get("api_key") or ""
    env = provider_env_key(base_url) if item.get("use_env_key", True) else ""
    keyless = is_keyless_url(base_url)
    preset = provider_for_url(base_url)
    vault = bool(preset and rows is not None and rows.get(VAULT_PREFIX + preset["id"]))
    return {
        "id": item.get("id"),
        "label": item.get("label") or item.get("id"),
        "base_url": base_url,
        "models_url": item.get("models_url") or (base_url.rstrip("/") + "/models" if base_url else ""),
        "model": item.get("model") or "",
        "fast_model": item.get("fast_model") or "",
        "api_key_set": bool(sealed or vault or env or keyless),
        "api_key_source": "database" if sealed else ("vault" if vault else ("environment" if env else ("keyless" if keyless else "none"))),
        "keyless": keyless,
        "kind": _providers.kind_for(base_url) if base_url else "openai",
    }


def list_profiles(db) -> list[dict]:
    """The main endpoint (``default``) plus every saved profile, without keys."""
    rows = _read_rows(db)
    current = read_settings(db)
    out = [{
        "id": DEFAULT_PROFILE,
        "label": (current.get("provider_label") or "Main endpoint") + " (main)",
        "base_url": current.get("base_url"),
        "models_url": current.get("models_url"),
        "model": current.get("model"),
        "fast_model": rows.get("subagent_model") or "",
        "api_key_set": bool(current.get("api_key_set")),
        "api_key_source": current.get("api_key_source"),
        "keyless": bool(current.get("keyless")),
        "main": True,
    }]
    for key in sorted(rows):
        if not key.startswith(PROFILE_PREFIX):
            continue
        try:
            item = json.loads(rows[key] or "{}")
        except ValueError:
            continue
        if isinstance(item, dict) and item.get("id"):
            out.append(_profile_public(item, rows))
    return out


def get_profile(db, profile_id: str, *, with_key: bool = False) -> dict | None:
    if not profile_id or profile_id == DEFAULT_PROFILE:
        return None
    rows = _read_rows(db)
    raw = rows.get(PROFILE_PREFIX + str(profile_id))
    if not raw:
        return None
    try:
        item = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(item, dict):
        return None
    if with_key:
        item = dict(item)
        sealed = item.get("api_key") or ""
        try:
            item["api_key_plain"] = data_crypto.unseal(PROFILE_KEY_LABEL, sealed) if sealed else ""
        except Exception:  # noqa: BLE001
            item["api_key_plain"] = ""
        return item
    return _profile_public(item, rows)


def profile_provider(item: dict, db=None) -> dict:
    base_url = validate_url(item.get("base_url") or "")
    key = item.get("api_key_plain") or ""
    vault = _vault_fallback_key(db, base_url) if (not key and db is not None) else ""
    key = key or vault or provider_env_key(base_url)
    keyless = is_keyless_url(base_url)
    models_url = item.get("models_url") or (base_url + "/models")
    try:
        models_url = validate_url(models_url, field="Models URL")
    except SettingsError:
        models_url = base_url + "/models"
    source = "database" if item.get("api_key_plain") else (
        "vault" if vault else ("environment" if key else ("keyless" if keyless else "none")))
    return {
        "base_url": base_url,
        "model": _strip(item.get("model")),
        "models_url": models_url,
        "api_key": key,
        "keyless": keyless,
        "api_key_source": source,
        "profile": item.get("id"),
        "kind": _providers.kind_for(base_url),
    }


def save_profile(db, user_id: int, payload: dict) -> dict:
    ensure_schema(db)
    profile_id = _profile_id(payload.get("id") or payload.get("label"))
    existing = get_profile(db, profile_id, with_key=True) or {}
    base_url = validate_url(payload.get("base_url") or existing.get("base_url") or "", field="Base URL")
    models_url = _strip(payload.get("models_url"))
    item = {
        "id": profile_id,
        "label": _strip(payload.get("label") or existing.get("label") or profile_id)[:80],
        "base_url": base_url,
        "models_url": validate_url(models_url, field="Models URL") if models_url else base_url + "/models",
        "model": _strip(payload.get("model") if "model" in payload else existing.get("model"))[:160],
        "fast_model": _strip(payload.get("fast_model") if "fast_model" in payload else existing.get("fast_model"))[:160],
        "api_key": existing.get("api_key") or "",
    }
    if payload.get("clear_api_key"):
        item["api_key"] = ""
    if _strip(payload.get("api_key")):
        try:
            item["api_key"] = data_crypto.seal(PROFILE_KEY_LABEL, _clean_key(payload.get("api_key")))
        except Exception as exc:  # noqa: BLE001
            raise SettingsError(f"The API key could not be stored: {exc}") from exc
    _upsert_setting(db, PROFILE_PREFIX + profile_id, json.dumps(item), user_id)
    db.commit()
    model_cache_clear()
    return _profile_public(item, _read_rows(db))


def delete_profile(db, profile_id: str) -> bool:
    ensure_schema(db)
    if not profile_id or profile_id == DEFAULT_PROFILE:
        return False
    cursor = db.execute(
        "DELETE FROM phonos_agent_settings WHERE setting_key = %s", (PROFILE_PREFIX + profile_id,)
    )
    rows = _read_rows(db)
    # Every setting that points at the profile lapses with it; a model id belongs to its endpoint,
    # so it goes too (otherwise it would be sent to a different provider).
    for key, model_key in (("subagent_profile", "subagent_model"), ("orchestrator_profile", "orchestrator_model"),
                           ("fallback_profile", "fallback_model"), ("hindsight_profile", "hindsight_model"),
                           ("helios_profile", "helios_model")):
        if rows.get(key) == profile_id:
            _upsert_setting(db, key, "", None)
            if rows.get(model_key):
                _upsert_setting(db, model_key, "", None)
    roles = load_agent_roles(rows.get("subagent_roles"))
    kept = {role: entry for role, entry in roles.items() if entry.get("profile") != profile_id}
    if kept != roles:
        _upsert_setting(db, "subagent_roles", json.dumps(kept, sort_keys=True), None)
    db.commit()
    model_cache_clear()
    return bool(cursor.rowcount)
