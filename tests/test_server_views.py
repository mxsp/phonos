"""Server Settings panels inside the main app: /admin/fragment/<panel> and the split template.

    .venv/bin/python -m pytest tests/test_server_views.py -q
"""
import os
import re
import sys

import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)

from tests.test_container_manager import _client, flask_app  # noqa: E402,F401

PANELS = ("overview", "users", "access", "keys", "models", "containers", "endpoints", "network", "updates", "dependencies")


@pytest.mark.parametrize("panel", PANELS)
def test_fragment_serves_one_panel_with_dialogs(flask_app, panel):  # noqa: F811
    r = _client(flask_app, 1).get(f"/admin/fragment/{panel}")
    assert r.status_code == 200 and r.headers["Cache-Control"] == "no-store"
    html = r.get_data(as_text=True)
    assert f'data-hub-panel="{panel}"' in html
    assert re.findall(r'data-panel="(\w+)"', html) == [panel]  # exactly this panel
    assert 'id="toast"' in html and 'id="m-ct-remove"' in html  # dialogs come along
    assert re.search(r'data-csrf="[^"]+"', html) and 'data-me="1"' in html
    assert "<html" not in html and "<script" not in html  # a fragment, nothing executes on insert


def test_fragment_is_admin_only_and_whitelisted(flask_app):  # noqa: F811
    assert _client(flask_app, None).get("/admin/fragment/users").status_code in (302, 401)
    assert _client(flask_app, 2).get("/admin/fragment/users").status_code in (302, 403)
    assert _client(flask_app, 1).get("/admin/fragment/secrets").status_code == 404
    assert _client(flask_app, 1).get("/admin/fragment/..%2Fadmin_accounts").status_code == 404


def test_full_settings_page_still_has_every_panel_once(flask_app):  # noqa: F811
    html = _client(flask_app, 1).get("/admin/settings").get_data(as_text=True)
    assert sorted(re.findall(r'class="hub-panel" data-panel="(\w+)"', html)) == sorted(PANELS)
    assert html.count('id="m-deploy"') == 1 and html.count('id="toast"') == 1
    assert 'class="hub-shell"' in html  # standalone mode for admin_hub.js


def test_hub_scripts_are_embeddable():
    hub = open(os.path.join(ROOT, "static/js/admin_hub.js")).read()
    # standalone-only behaviour is guarded; panels can be mounted again after re-insertion
    assert "const STANDALONE = !!document.querySelector('.hub-shell');" in hub
    assert "mount(name)" in hub and "if (STANDALONE) {" in hub
    for f in ("admin_models.js", "admin_containers.js", "admin_endpoints.js", "admin_access.js"):
        src = open(os.path.join(ROOT, "static/js", f)).read()
        assert "panel.dataset.wired" in src and ".wired = true" not in src, f
    css = open(os.path.join(ROOT, "static/css/admin_hub.css")).read()
    assert "\n[hidden]" not in css and ", [hidden]" not in css  # no page-wide rule leaking into the main app


def test_main_app_knows_the_new_views():
    app_js = open(os.path.join(ROOT, "static/js/app.js")).read()
    views = open(os.path.join(ROOT, "static/js/server_views.js")).read()
    dash = open(os.path.join(ROOT, "templates/dashboard.html")).read()
    for v in ("containers", "model-library", "server-overview", "server-users", "server-access", "server-keys", "server-endpoints",
              "server-network", "server-updates"):
        assert f"'{v}':" in app_js, v  # breadcrumb label -> valid hash route
        assert f"'{v}'" in views or f"{v}:" in views, v
    assert 'data-view="containers"' in dash and 'data-view="model-library"' in dash
    assert "window.ServerViews.isView(viewName)" in app_js and "decorateSettings" in app_js


def test_no_native_dialogs_in_server_settings():
    """window.confirm/prompt are suppressed by some browsers and embedded views (they answer
    "cancel"), which made Model Library → Remove silently do nothing."""
    for f in ("admin_hub.js", "admin_models.js", "admin_containers.js", "admin_endpoints.js", "admin_access.js", "server_views.js"):
        src = open(os.path.join(ROOT, "static/js", f)).read()
        assert not re.search(r"(?<![\w.])(confirm|prompt)\(", src), f
    views = open(os.path.join(ROOT, "static/js/server_views.js")).read()
    page = open(os.path.join(ROOT, "templates/admin_accounts.html")).read()
    assert "'hub_dialog.js'" in views and "js/hub_dialog.js" in page


def test_server_settings_live_under_settings_and_copilot_has_no_floating_button():
    """One "Settings" entry (account + server tabs in one bar) and no round Copilot button bottom right."""
    read = lambda rel: open(os.path.join(ROOT, rel), encoding="utf-8").read()  # noqa: E731
    dash, app_js, views = read("templates/dashboard.html"), read("static/js/app.js"), read("static/js/server_views.js")
    assert 'data-view="server-overview"' not in dash and 'data-view="settings"' in dash
    assert "serverGroupHtml" in app_js and "serverGroupHtml" in views and "is-combined" in views and "is-combined" in app_js
    assert "admin-server-settings-card" not in app_js  # the card that only linked to the other page is gone
    agent_js, agent_css = read("static/js/agent.js"), read("static/css/agent.css")
    assert "pa-launcher" not in agent_js and "pa-launcher" not in agent_css
    # Copilot still opens from the sidebar entry and the header button (and Ctrl+Shift+A)
    assert dash.count("data-agent-open") >= 2 and "event.ctrlKey && event.shiftKey" in agent_js


def test_non_admin_dashboard_loads_server_views_and_custom_models_links_back_to_dashboard(flask_app):  # noqa: F811
    """Non-admins visiting /dashboard#model-library must not hit 'View not found', and
    /custom-models must not send non-admins into the admin-only #model-library hash."""
    non_admin_dash = _client(flask_app, 2).get("/dashboard").get_data(as_text=True)
    assert "js/server_views.js" in non_admin_dash
    assert 'data-view="model-library"' not in non_admin_dash

    admin_dash = _client(flask_app, 1).get("/dashboard").get_data(as_text=True)
    assert "js/server_views.js" in admin_dash
    assert 'data-view="model-library"' in admin_dash

    non_admin_cm = _client(flask_app, 2).get("/custom-models").get_data(as_text=True)
    assert 'href="/dashboard#model-library"' not in non_admin_cm
    assert 'href="/dashboard"' in non_admin_cm

    admin_cm = _client(flask_app, 1).get("/custom-models").get_data(as_text=True)
    assert 'href="/dashboard#model-library"' in admin_cm

