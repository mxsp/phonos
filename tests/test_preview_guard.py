"""Preview tunnel guard: strict host-scoped rate limits."""
from flask import Flask

from phonos_app.helpers import preview_guard


def _app(monkeypatch, **env):
    for key, value in env.items():
        monkeypatch.setenv(key, str(value))
    app = Flask(__name__)

    @app.get("/")
    def index():
        return "ok"

    @app.post("/login")
    def login():
        return "login"

    @app.get("/static/app.js")
    def static_file():
        return "js"

    @app.get("/api/status")
    def api_status():
        return {"ok": True}

    preview_guard.register_preview_guard(app)
    return app


def _fake_limiter(monkeypatch):
    counts = {}

    def fake(identifier, limit, window_seconds, action):
        key = (identifier, action)
        counts[key] = counts.get(key, 0) + 1
        return counts[key] > limit, 7

    monkeypatch.setattr(preview_guard.RateLimiter, "is_rate_limited", fake)
    return counts


def test_guard_only_applies_to_preview_host(monkeypatch):
    app = _app(monkeypatch, PHONOS_PREVIEW_HOSTS="preview.example.test",
               PHONOS_PREVIEW_RATE_LIMIT=1, PHONOS_PREVIEW_GLOBAL_LIMIT=100)
    _fake_limiter(monkeypatch)
    client = app.test_client()
    local = {"Host": "localhost:5041", "CF-Connecting-IP": "1.2.3.4"}
    for _ in range(4):
        assert client.get("/", headers=local).status_code == 200


def test_guard_blocks_after_strict_limit(monkeypatch):
    app = _app(monkeypatch, PHONOS_PREVIEW_HOSTS="preview.example.test",
               PHONOS_PREVIEW_RATE_LIMIT=2, PHONOS_PREVIEW_GLOBAL_LIMIT=100)
    _fake_limiter(monkeypatch)
    client = app.test_client()
    headers = {"Host": "preview.example.test", "CF-Connecting-IP": "1.2.3.4"}
    assert client.get("/", headers=headers).status_code == 200
    assert client.get("/", headers=headers).status_code == 200
    blocked = client.get("/", headers=headers)
    assert blocked.status_code == 429
    assert blocked.headers["Retry-After"] == "7"


def test_guard_limits_login_posts(monkeypatch):
    app = _app(monkeypatch, PHONOS_PREVIEW_HOSTS="preview.example.test",
               PHONOS_PREVIEW_RATE_LIMIT=100, PHONOS_PREVIEW_LOGIN_LIMIT=1,
               PHONOS_PREVIEW_GLOBAL_LIMIT=100)
    _fake_limiter(monkeypatch)
    client = app.test_client()
    headers = {"Host": "preview.example.test", "CF-Connecting-IP": "1.2.3.4"}
    assert client.post("/login", headers=headers).status_code == 200
    assert client.post("/login", headers=headers).status_code == 429


def test_guard_skips_static_assets(monkeypatch):
    app = _app(monkeypatch, PHONOS_PREVIEW_HOSTS="preview.example.test",
               PHONOS_PREVIEW_RATE_LIMIT=1, PHONOS_PREVIEW_GLOBAL_LIMIT=100)
    _fake_limiter(monkeypatch)
    client = app.test_client()
    headers = {"Host": "preview.example.test", "CF-Connecting-IP": "1.2.3.4"}
    for _ in range(5):
        assert client.get("/static/app.js", headers=headers).status_code == 200


def test_client_ip_prefers_cloudflare_header(monkeypatch):
    app = Flask(__name__)

    @app.get("/")
    def index():
        return preview_guard.client_ip()

    client = app.test_client()
    resp = client.get("/", headers={
        "CF-Connecting-IP": "203.0.113.9",
        "X-Forwarded-For": "198.51.100.1, 10.0.0.1",
    })
    assert resp.get_data(as_text=True) == "203.0.113.9"
