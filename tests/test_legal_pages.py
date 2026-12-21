"""Public notices must distinguish hosted and independently operated instances."""
import pytest

from production.main import app
from phonos_app.routes import pages


@pytest.mark.parametrize("host", ["preview.fyreflysystems.de", "app.fyreflysystems.de", "independent.example"])
@pytest.mark.parametrize("lang", ["en", "de"])
def test_notice_scope_and_language(host, lang):
    for path, view, marker in [
        ("/impressum", pages.impressum, "DE370197687"),
        ("/datenschutz", pages.datenschutz, "/scientific/privacy/#phonos"),
        ("/terms-of-service", pages.terms_of_service, "/scientific/terms/#phonos"),
    ]:
        with app.test_request_context(path + "?lang=" + lang, base_url="https://" + host):
            response = view()
            body = response.get_data(as_text=True)
            assert (marker in body) == (host != "independent.example")
            assert response.headers["Content-Language"] == lang
            assert 'lang="' + lang + '"' in body
            assert "Zero Telemetry" not in body and "Keine Telemetrie" not in body
            assert "phonos-language=" + lang in response.headers["Set-Cookie"]
            assert "Secure" in response.headers["Set-Cookie"]
            if path == "/datenschutz":
                assert "phonos_remember" in body and "phonos_2fa_trust" in body
            if path == "/terms-of-service":
                assert "Non-Commercial Source License" in body and "MIT" in body


def test_reading_privacy_notice_does_not_save_language():
    with app.test_request_context("/datenschutz", headers={"Accept-Language": "de"}):
        response = pages.datenschutz()
        assert response.headers["Content-Language"] == "de"
        assert "phonos-language" not in response.headers.get("Set-Cookie", "")


@pytest.mark.parametrize("value", ["false", "0", ""])
def test_registration_rejects_negative_terms_values(value, monkeypatch):
    monkeypatch.setattr(pages, "gate_enabled", lambda: False)
    data = dict(username="example", email="test@example.org", legal_name="Example",
                password="test-value", confirm_password="test-value", accept_tos=value)
    with app.test_request_context("/register", method="POST", data=data):
        html = app.view_functions["register"]()
        assert "You must accept the Terms of Service" in html
        assert "Privacy Notice" in html


@pytest.mark.parametrize("host", ["preview.fyreflysystems.de", "app.fyreflysystems.de", "independent.example"])
@pytest.mark.parametrize("lang,heading", [
    ("de", "Externe Dienste und Nutzungsrechte"),
    ("en", "External services and usage rights"),
])
def test_provider_notices(host, lang, heading):
    with app.test_client() as client:
        def read(path):
            response = client.get(path, query_string={"lang": lang}, base_url=f"https://{host}")
            assert response.status_code == 200
            assert response.headers["Content-Language"] == lang
            return response.get_data(as_text=True)

        for path in ("/terms-of-service", "/licenses"):
            body = read(path)
            assert heading in body
            assert body.count('id="provider-terms"') == 1
            for marker in ("NVIDIA NIM", "MolMIM", "ai.google.dev/gemini-api/terms",
                           "alphagenome/model-terms", "OUTPUT_TERMS_OF_USE.md", "OpenRouter"):
                assert marker in body
            if path == "/licenses":
                assert "redis-py" in body and "redis:7-alpine" in body
                assert "Metal3D" not in body
                assert "for all AI/ML models" not in body
                assert "für alle KI/ML-Modelle" not in body
        privacy = read("/datenschutz")
        assert f"/licenses?lang={lang}#provider-terms" in privacy
        assert "Google" in privacy and "policies.google.com/privacy" in privacy


@pytest.mark.parametrize("accepted", [False, "true", 1, None])
def test_google_registration_requires_explicit_acceptance(accepted, monkeypatch):
    from phonos_app.routes import oauth
    monkeypatch.setattr(oauth, "google_enabled", lambda: True)
    monkeypatch.setattr(oauth, "verify_google_token", lambda _: pytest.fail("unexpected token exchange"))
    with app.test_client() as client:
        response = client.post("/auth/google/token", json={
            "credential": "test", "is_register": True, "accept_tos": accepted,
        })
        assert response.status_code == 400
        assert "Terms of Service" in response.json["error"]
        assert client.get("/auth/google/register").location.endswith("/register")


def test_google_account_creation_requires_registration(monkeypatch):
    from unittest.mock import MagicMock
    from phonos_app.routes import oauth
    db = MagicMock()
    db.execute.return_value.fetchone.return_value = None
    monkeypatch.setattr(oauth, "get_db", lambda: db)
    monkeypatch.setattr(oauth, "google_enabled", lambda: True)
    monkeypatch.setattr(oauth, "verify_google_token", lambda _: {})
    monkeypatch.setattr(oauth, "serialize_userinfo", lambda _: {"google_id": "test", "email": "test@example.org"})
    monkeypatch.setattr(oauth, "_finalise_login", lambda *args, **kwargs: "signed in")
    with app.test_client() as client:
        body = {"credential": "test", "is_register": False, "accept_tos": True}
        assert client.post("/auth/google/token", json=body).status_code == 400
        assert not db.commit.called
        body["is_register"] = True
        assert client.post("/auth/google/token", json=body).status_code == 200
        statements = [call.args[0] for call in db.execute.call_args_list]
        assert any("INSERT INTO user_credentials" in sql and "1, CURRENT_TIMESTAMP, NULL" in sql
                   for sql in statements)


def test_returning_google_user_can_sign_in_without_registration(monkeypatch):
    from unittest.mock import MagicMock
    from phonos_app.routes import oauth
    db = MagicMock()
    db.execute.return_value.fetchone.return_value = {"id": 4, "username": "existing", "is_admin": 0}
    monkeypatch.setattr(oauth, "get_db", lambda: db)
    monkeypatch.setattr(oauth, "_finalise_login", lambda db, uid, name, admin: name)
    with app.test_request_context("/auth/google/token", method="POST"):
        info = {"google_id": "test", "email": "test@example.org"}
        assert oauth._handle_google_user(info, is_register=False) == "existing"
        assert not db.commit.called


@pytest.mark.parametrize("host,internal", [
    ("preview.fyreflysystems.de", True),
    ("app.fyreflysystems.de", False),
    ("independent.example", False),
    ("preview.fyreflysystems.de.example", False),
])
@pytest.mark.parametrize("lang", ["en", "de"])
def test_internal_preview_scope(host, internal, lang):
    from flask import render_template
    for template in ("login.html", "register.html", "register_success.html"):
        with app.test_request_context("/", base_url="https://" + host):
            body = render_template(template, lang=lang, user_language=lang, trusted_tester_mode=True)
            assert ('class="internal-preview-notice"' in body) == internal
            if internal:
                assert "Apply for Early Access" not in body
    with app.test_client() as client:
        for path in ("/terms-of-service", "/licenses", "/datenschutz", "/impressum"):
            response = client.get(path, query_string={"lang": lang}, base_url="https://" + host)
            assert response.status_code == 200
            body = response.get_data(as_text=True)
            assert ('class="internal-preview-notice"' in body) == internal
            if path in ("/terms-of-service", "/licenses"):
                assert ("selbst betriebenen NIM-Endpunkten" if lang == "de"
                        else "independently operated NIM endpoints") in body
