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
