"""Provider adapters shared by model listing and the chat client.

Two wire formats are supported:

* ``openai``    – any OpenAI-compatible ``/v1`` endpoint (OpenAI, Gemini's
  OpenAI layer, OpenRouter, OpenCode Go, Groq, DeepSeek, Mistral, xAI, Ollama,
  LM Studio, vLLM, llama.cpp …).
* ``anthropic`` – Anthropic's native Messages API (``/v1/messages``), used
  automatically for ``api.anthropic.com`` so tool calls, effort and thinking
  blocks work without the OpenAI compatibility layer.

Everything here is stdlib only, never follows redirects and never sends a key
to a host other than the configured one.
"""

from __future__ import annotations

import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

from ..helpers.library_templates import ollama_port

ANTHROPIC_VERSION = "2023-06-01"
USER_AGENT = "phonos-copilot/2.0"


class ProviderHTTPError(Exception):
    """A readable provider failure with the HTTP status (0 = not reached)."""

    def __init__(self, detail: str, status: int = 0, body: str = "", headers: dict | None = None):
        super().__init__(detail)
        self.detail = detail
        self.status = status
        self.body = body
        # Lower-cased response headers (Retry-After …); empty when the server was not reached.
        self.headers = headers or {}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


OPENER = urllib.request.build_opener(_NoRedirect)


# ---------------------------------------------------------------------------
# detection
# ---------------------------------------------------------------------------
def host_of(url: str) -> str:
    return (urllib.parse.urlparse(url or "").hostname or "").lower()


def kind_for(base_url: str) -> str:
    """``anthropic`` for Anthropic's own API, else ``openai``."""
    return "anthropic" if host_of(base_url).endswith("api.anthropic.com") else "openai"


def flavor_for(base_url: str) -> str:
    """A finer label used for model-list quirks."""
    host = host_of(base_url)
    port = urllib.parse.urlparse(base_url or "").port
    if host.endswith("api.anthropic.com"):
        return "anthropic"
    if host.endswith("generativelanguage.googleapis.com"):
        return "gemini"
    if host.endswith("openrouter.ai"):
        return "openrouter"
    if host == "opencode.ai" or host.endswith(".opencode.ai"):
        return "opencode"
    if port in (11434, ollama_port()) or host == "ollama":
        return "ollama"
    return "openai"


def anthropic_root(base_url: str) -> str:
    """``https://api.anthropic.com/v1`` whatever the admin typed."""
    base = (base_url or "").rstrip("/")
    for suffix in ("/messages", "/chat/completions"):
        if base.endswith(suffix):
            base = base[: -len(suffix)]
    if not base.endswith("/v1"):
        base = base + "/v1"
    return base


def chat_url(base_url: str) -> str:
    if kind_for(base_url) == "anthropic":
        return anthropic_root(base_url) + "/messages"
    base = (base_url or "").rstrip("/")
    if base.endswith("/chat/completions"):
        return base
    return base + "/chat/completions"


def responses_url(base_url: str) -> str:
    """The OpenAI Responses endpoint next to an OpenAI-compatible ``/v1`` base."""
    base = (base_url or "").rstrip("/")
    for suffix in ("/chat/completions", "/responses"):
        if base.endswith(suffix):
            base = base[: -len(suffix)]
    return base + "/responses"


# ---------------------------------------------------------------------------
# OpenCode: the API each model speaks natively
# ---------------------------------------------------------------------------
# OpenCode serves every model through every API and translates when the model speaks another one.
# Its translation into the Responses API drops tool results (HTTP 400 "input/N/output: must be
# string"), so Responses-native models are called through /responses directly.
OPENCODE_API_TTL = 600.0
OPENCODE_API_RETRY = 60.0
_OPENCODE_APIS: dict[str, tuple[float, dict[str, list[str]]]] = {}
_OPENCODE_APIS_LOCK = threading.Lock()


def opencode_models_url(info: dict) -> str:
    if info.get("models_url"):
        return str(info["models_url"])
    base = (info.get("base_url") or "").rstrip("/")
    if base.endswith("/openai/v1"):
        return base[: -len("/openai/v1")] + "/v1/models"
    return base + "/models"


def opencode_native_api(info: dict, model: str, *, timeout: float = 15) -> str:
    """``responses`` for a model that only speaks the Responses API, else ``chat-completions``.

    Reads the ``api`` map of OpenCode's model list (cached for ten minutes). When the list
    cannot be read, Chat Completions is used, as before.
    """
    url = opencode_models_url(info)
    now = time.monotonic()
    with _OPENCODE_APIS_LOCK:
        cached = _OPENCODE_APIS.get(url)
    if cached is None or now >= cached[0]:
        apis: dict[str, list[str]] = {}
        expires = now + OPENCODE_API_TTL
        try:
            data = get_json(url, auth_headers(info.get("base_url") or "", info.get("api_key") or ""),
                            timeout=timeout)
            rows = data.get("data") if isinstance(data, dict) else data
            for row in rows or []:
                if isinstance(row, dict) and row.get("id") and isinstance(row.get("api"), dict):
                    apis[str(row["id"])] = [str(name) for name in row["api"]]
        except ProviderHTTPError:
            apis = cached[1] if cached else {}
            expires = now + OPENCODE_API_RETRY
        with _OPENCODE_APIS_LOCK:
            _OPENCODE_APIS[url] = (expires, apis)
        names = apis.get(model or "", [])
    else:
        names = cached[1].get(model or "", [])
    if "responses" in names and "chat-completions" not in names:
        return "responses"
    return "chat-completions"


def opencode_session(session: str = "") -> str:
    """A header-safe ``x-opencode-session`` value.

    OpenCode Go only serves its models to clients that send one stable session id
    per conversation; calls without a conversation (model tests, one-shot helpers)
    get a fresh random id.
    """
    clean = re.sub(r"[^A-Za-z0-9._:-]", "", str(session or ""))[:128]
    return clean or ("phonos-" + uuid.uuid4().hex)


def auth_headers(base_url: str, api_key: str, *, keyless: bool = False, stream: bool = False,
                 session: str = "") -> dict[str, str]:
    headers = {
        "Content-Type": "application/json",
        "Accept": "text/event-stream" if stream else "application/json",
        "User-Agent": USER_AGENT,
    }
    if kind_for(base_url) == "anthropic":
        headers["anthropic-version"] = ANTHROPIC_VERSION
        if api_key:
            headers["x-api-key"] = api_key
        return headers
    if api_key:
        headers["Authorization"] = "Bearer " + api_key
    elif keyless:
        headers["Authorization"] = "Bearer local"
    flavor = flavor_for(base_url)
    if flavor == "openrouter":
        headers["X-Title"] = "Phonos Pandora"
    elif flavor == "opencode":
        headers["x-opencode-session"] = opencode_session(session)
    return headers


# ---------------------------------------------------------------------------
# errors
# ---------------------------------------------------------------------------
def _error_message(body: str) -> str:
    try:
        data = json.loads(body)
    except (ValueError, TypeError):
        return body.strip()[:400]
    if isinstance(data, list) and data:
        data = data[0]
    if isinstance(data, dict):
        err = data.get("error", data)
        if isinstance(err, dict):
            return str(err.get("message") or err.get("type") or err)[:400]
        if isinstance(err, str):
            return err[:400]
        if data.get("message"):
            return str(data["message"])[:400]
    return body.strip()[:400]


def explain_http(status: int, body: str, *, what: str = "The provider") -> str:
    message = _error_message(body)
    if status in (401, 403):
        hint = "The API key is missing, wrong or lacks access. Check it under Settings → API keys."
    elif status == 404:
        hint = "Not found: check the base URL and the model id."
    elif status == 429:
        hint = "Rate limit or quota reached; try again shortly or check your plan."
    elif status >= 500:
        hint = "The provider had a server error; try again."
    else:
        hint = ""
    parts = [f"{what} answered HTTP {status}."]
    if message:
        parts.append(message)
    if hint:
        parts.append(hint)
    return " ".join(parts)


def open_request(request: urllib.request.Request, *, timeout: float, what: str = "The provider"):
    try:
        return OPENER.open(request, timeout=timeout)
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read(8000).decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            pass
        headers = {}
        try:
            headers = {str(k).lower(): str(v) for k, v in (exc.headers or {}).items()}
        except Exception:  # noqa: BLE001
            pass
        if 300 <= exc.code < 400:
            raise ProviderHTTPError(
                f"{what} redirected (HTTP {exc.code}). Use the final URL as the base URL.", exc.code, body, headers
            ) from exc
        raise ProviderHTTPError(explain_http(exc.code, body, what=what), exc.code, body, headers) from exc
    except Exception as exc:  # noqa: BLE001
        reason = getattr(exc, "reason", exc)
        raise ProviderHTTPError(f"{what} is not reachable: {reason}", 0) from exc


def get_json(url: str, headers: dict, *, timeout: float = 20, what: str = "The model endpoint"):
    request = urllib.request.Request(url, headers=headers, method="GET")
    with open_request(request, timeout=timeout, what=what) as response:
        body = response.read(4 * 1024 * 1024)
    try:
        return json.loads(body.decode("utf-8", "replace"))
    except ValueError as exc:
        raise ProviderHTTPError(f"{what} did not return JSON (is the URL right?).", 200) from exc


# ---------------------------------------------------------------------------
# model listing
# ---------------------------------------------------------------------------
# Ids that are not chat models (embeddings, audio, images, moderation …).
_NON_CHAT = re.compile(
    r"(^|[-_/.:])(embed|embedding|embeddings|whisper|tts|transcribe|dall-e|davinci-002|babbage-002|"
    r"moderation|imagen|veo|aqa|rerank|image-generation|gpt-image|sora|lyria|clip)([-_/.:]|$)",
    re.IGNORECASE,
)


def is_chat_model(model_id: str) -> bool:
    return not _NON_CHAT.search(model_id or "")


def _norm(row, flavor: str) -> dict | None:
    if isinstance(row, str):
        return {"id": row[:200]}
    if not isinstance(row, dict):
        return None
    ident = row.get("id") or row.get("name") or row.get("model")
    if not ident:
        return None
    ident = str(ident)
    if flavor == "gemini" and ident.startswith("models/"):
        ident = ident[len("models/"):]
    item: dict = {"id": ident[:200]}
    label = row.get("display_name") or row.get("displayName") or row.get("name")
    if label and str(label) != ident and not str(label).startswith("models/"):
        item["name"] = str(label)[:200]
    ctx = (row.get("context_length") or row.get("max_input_tokens") or row.get("inputTokenLimit")
           or row.get("context_window") or (row.get("top_provider") or {}).get("context_length"))
    if isinstance(ctx, (int, float)) and ctx > 0:
        item["context"] = int(ctx)
    out = row.get("max_tokens") or row.get("outputTokenLimit") or row.get("max_output_tokens")
    if isinstance(out, (int, float)) and out > 0:
        item["max_output"] = int(out)
    params = row.get("supported_parameters")
    if isinstance(params, list):
        item["tools"] = "tools" in params
    caps = row.get("capabilities")
    if isinstance(caps, list):  # Ollama /api/show style
        item["tools"] = "tools" in caps
    if row.get("owned_by"):
        item["owned_by"] = str(row["owned_by"])[:80]
    return item


def list_models(info: dict, *, include_all: bool = False, timeout: float = 20) -> dict:
    """Fetch the endpoint's models.

    Returns ``{"models": [...], "hidden": n, "source": url}``.  ``hidden`` counts
    non-chat models filtered out unless ``include_all``.
    """
    base_url = info["base_url"]
    flavor = flavor_for(base_url)
    headers = auth_headers(base_url, info.get("api_key") or "", keyless=bool(info.get("keyless")))
    rows: list = []
    source = info.get("models_url") or (base_url.rstrip("/") + "/models")

    if flavor == "anthropic":
        source = anthropic_root(base_url) + "/models"
        after = ""
        for _ in range(10):
            url = source + "?limit=1000" + (f"&after_id={urllib.parse.quote(after)}" if after else "")
            data = get_json(url, headers, timeout=timeout)
            page = data.get("data") or [] if isinstance(data, dict) else []
            rows.extend(page)
            if not (isinstance(data, dict) and data.get("has_more") and data.get("last_id")):
                break
            after = str(data["last_id"])
    else:
        try:
            data = get_json(source, headers, timeout=timeout)
        except ProviderHTTPError:
            if flavor != "ollama":
                raise
            data = None
        if data is not None:
            if isinstance(data, dict):
                rows = data.get("data") or data.get("models") or data.get("items") or []
            elif isinstance(data, list):
                rows = data
        if flavor == "ollama" and not rows:
            # Native Ollama listing works even when /v1/models is missing.
            parsed = urllib.parse.urlparse(base_url)
            root = f"{parsed.scheme}://{parsed.netloc}"
            data = get_json(root + "/api/tags", headers, timeout=timeout)
            rows = (data or {}).get("models") or []
            source = root + "/api/tags"

    seen: set[str] = set()
    models: list[dict] = []
    hidden = 0
    for row in rows or []:
        item = _norm(row, flavor)
        if not item or item["id"] in seen:
            continue
        seen.add(item["id"])
        if not include_all and not is_chat_model(item["id"]):
            hidden += 1
            continue
        models.append(item)
    models.sort(key=lambda item: item["id"].lower())
    return {"models": models, "hidden": hidden, "source": source}
