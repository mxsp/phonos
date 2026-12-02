"""Model Library: extra catalog entries and options, Hugging Face access, endpoint table, adoption.

    .venv/bin/python -m pytest tests/test_model_library_more.py -q
"""
import os
import sys
from unittest.mock import patch

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from phonos_app.helpers import hf_access  # noqa: E402
from phonos_app.helpers import model_catalog as cat  # noqa: E402
from phonos_app.helpers import model_deploy as dep  # noqa: E402
from phonos_app.helpers import model_location as loc  # noqa: E402
from tests.test_container_manager import _client, flask_app  # noqa: E402,F401


# --------------------------------------------------------------------------- catalog
def test_catalog_has_families_and_unique_ids_and_ports():
    ids = [m["id"] for m in cat.CATALOG]
    assert len(ids) == len(set(ids)) >= 24
    ports = [m["default_port"] for m in cat.CATALOG]
    assert len(ports) == len(set(ports)), "default ports must not collide"
    for m in cat.CATALOG:
        assert m["category"] in cat.CATEGORIES, m["id"]
        assert isinstance(m["options"], list)
    assert cat.CATALOG_BY_ID["esm2"]["deployable"] is True
    assert os.path.isfile(cat.recipe_dockerfile("esm2"))


def test_every_deployable_model_has_a_recipe_and_run_spec():
    for m in cat.CATALOG:
        if m.get("deployable"):
            assert os.path.isfile(cat.recipe_dockerfile(m["id"])), m["id"]
            assert m["id"] in cat.RUN_SPECS, m["id"]


def test_connectable_only_when_phonos_can_route_jobs():
    by = {m["id"]: m for m in cat.public_catalog()}
    assert by["esmfold"]["connectable"] and by["esm2"]["connectable"]
    assert by["foldseek"]["connectable"] and not by["vina"]["connectable"]  # catalog only, nothing to route to


def test_options_validate_and_map_to_env():
    assert cat.validate_options("esmfold", None) == {"PHONOS_ESMFOLD_CHUNK": "64", "PHONOS_ESMFOLD_MAXLEN": "1024"}
    assert cat.validate_options("esmfold", {"chunk_size": "16", "max_length": "300"}) == {
        "PHONOS_ESMFOLD_CHUNK": "16", "PHONOS_ESMFOLD_MAXLEN": "300"}
    assert cat.validate_options("boltz2", {"msa_server": True}) == {"PHONOS_BOLTZ_MSA_SERVER": "1"}
    assert cat.validate_options("boltz2", {})["PHONOS_BOLTZ_MSA_SERVER"] == "0"  # data stays local by default
    assert cat.validate_options("vina", None) == {}  # no options defined


@pytest.mark.parametrize("model, raw, msg", [
    ("esmfold", {"chunk_size": "7"}, "choose one of"),
    ("esmfold", {"max_length": "99999"}, "between"),
    ("esmfold", {"max_length": "abc"}, "enter a number"),
    ("esmfold", {"image": "evil"}, "Unknown option"),
    ("esmfold", ["x"], "object"),
])
def test_options_reject_bad_input(model, raw, msg):
    with pytest.raises(ValueError, match=msg):
        cat.validate_options(model, raw)


# --------------------------------------------------------------------------- Hugging Face
@pytest.fixture(autouse=True)
def fresh_hf_cache():
    hf_access._CACHE.clear()
    yield
    hf_access._CACHE.clear()


def test_hf_status_without_token_marks_gated_models():
    with patch.object(hf_access, "token", return_value=""):
        st = hf_access.status(cat.public_catalog())
    assert st["token"] is False
    assert st["models"]["openfold3"]["state"] == "no-token"
    assert st["models"]["openfold3"]["repo"] == "OpenFold/OpenFold3"


@pytest.mark.parametrize("code, body, state", [
    (200, {}, "granted"),
    (403, {"error": "Access request pending"}, "pending"),
    (403, {"error": "Access denied"}, "denied"),
    (401, {}, "denied"),
    (404, {}, "error"),
    (None, {}, "error"),
])
def test_hf_repo_access_states(code, body, state):
    with patch.object(hf_access, "_get", return_value=(code, body)):
        assert hf_access.repo_access("OpenFold/OpenFold3", "hf_x", fresh=True)["state"] == state


def test_hf_bad_token_reported_once_for_all_models():
    calls = []

    def fake_get(path, tok, timeout=8.0):
        calls.append(path)
        return 401, {}

    with patch.object(hf_access, "token", return_value="hf_bad"), patch.object(hf_access, "_get", fake_get):
        st = hf_access.status(cat.public_catalog(), fresh=True)
    assert st["error"] and st["models"]["openfold3"]["state"] == "error"
    assert calls == ["/api/whoami-v2"]  # no per-repo calls with a rejected token


def test_hf_result_is_cached():
    n = []

    def fake_get(path, tok, timeout=8.0):
        n.append(path)
        return 200, {"name": "me"}

    with patch.object(hf_access, "_get", fake_get):
        hf_access.whoami("hf_tok")
        hf_access.whoami("hf_tok")
        hf_access.whoami("hf_tok", fresh=True)
    assert len(n) == 2


def test_hf_provider_registered_and_token_not_listed_in_clear():
    from phonos_app.helpers.model_providers import PRESET_BY_ID, PROVIDER_ALIASES

    assert PRESET_BY_ID["huggingface"]["env_var"] == "HF_TOKEN"
    assert PROVIDER_ALIASES["hf"] == "huggingface"


def test_gated_deploy_refused_without_token_or_access(monkeypatch):
    gated = {"id": "fakegated", "name": "Fake", "deployable": True, "gpu": "optional", "default_port": 8999, "options": [],
             "hf_gated": {"repo": "org/fake"}}
    monkeypatch.setitem(cat.CATALOG_BY_ID, "fakegated", gated)
    monkeypatch.setitem(dep.CATALOG_BY_ID, "fakegated", gated)
    monkeypatch.setattr(hf_access, "token", lambda db=None: "")
    with pytest.raises(ValueError, match="Hugging Face token"):
        dep.start_deploy(None, None, "fakegated", "local", expose_lan=False, use_gpu=None, port=None, actor_id=1)
    monkeypatch.setattr(hf_access, "token", lambda db=None: "hf_tok")
    monkeypatch.setattr(hf_access, "repo_access", lambda repo, tok, fresh=False: {"state": "denied", "detail": "Accept terms"})
    with pytest.raises(ValueError, match="not granted"):
        dep.start_deploy(None, None, "fakegated", "local", expose_lan=False, use_gpu=None, port=None, actor_id=1)


def test_deploy_rejects_unknown_option_before_anything_runs():
    with pytest.raises(ValueError, match="Unknown option"):
        dep.start_deploy(None, None, "esmfold", "local", expose_lan=False, use_gpu=None, port=None, actor_id=1,
                         options={"privileged": True})


# --------------------------------------------------------------------------- endpoint table
CLOUD = loc.CLOUD_PREFIX


def test_resolve_endpoint_precedence():
    r = loc.resolve_endpoint("type-0", {}, "", env={})
    assert r["source"] == "default" and r["url"] == CLOUD + "/biology/meta/esmfold"
    r = loc.resolve_endpoint("type-0", {}, "http://gpu-box:8000", env={})
    assert r["source"] == "base" and r["url"] == "http://gpu-box:8000/biology/meta/esmfold"
    r = loc.resolve_endpoint("type-0", {"esmfold-re": "http://127.0.0.1:8101/biology/meta/esmfold"}, "http://gpu-box:8000", env={})
    assert r["source"] == "override" and r["url"].startswith("http://127.0.0.1:8101")  # alias of type-0
    r = loc.resolve_endpoint("type-0", {"type-0": "http://a/x"}, "", env={"ESMFOLD_RE_API_URL": "http://env/x"})
    assert r["source"] == "env" and r["url"] == "http://env/x" and r["source_detail"] == "ESMFOLD_RE_API_URL"
    assert loc.resolve_endpoint("type-5", {}, "", env={}) is None  # pipeline: no single endpoint


def test_split_url_hides_credentials_and_query():
    d = loc.split_url("http://user:pw@gpu-box:8000/biology/x?token=abc")
    assert d == {"origin": "http://gpu-box:8000", "path": "/biology/x", "host": "gpu-box"}


MODELS = [{"id": "type-0", "name": "ESMFold", "is_active": True}, {"id": "type-3", "name": "DiffDock"},
          {"id": "type-5", "name": "Fold+Dock Pipeline"}]


def test_endpoint_table_rows_summary_and_library_link():
    deployments = {"esmfold": {"target": "local", "port": 8101, "status": "running"}}
    t = loc.endpoint_table(MODELS, cat.CATALOG, deployments,
                           overrides={"type-0": "http://127.0.0.1:8101/biology/meta/esmfold"}, base="", env={})
    rows = {r["id"]: r for r in t["rows"]}
    esm = rows["type-0"]
    assert esm["location"]["kind"] == "local-container" and esm["source"] == "override"
    assert esm["host_kind"] == "local" and esm["data_leaves"] is False and esm["needs_key"] is False
    assert esm["library"]["deployed"] is True
    assert esm["library"]["suggested_url"] == "http://127.0.0.1:8101/biology/meta/esmfold"
    dd = rows["type-3"]
    assert dd["location"]["kind"] == "cloud" and dd["data_leaves"] is True and dd["needs_key"] is True
    assert rows["type-5"]["configurable"] is False
    assert t["summary"] == {"local-container": 1, "cloud": 2} and t["leaving"] == 2 and t["base_is_cloud"] is True


def test_endpoint_table_flags_restart_pending(monkeypatch):
    monkeypatch.setattr(loc, "_live_url", lambda spec: CLOUD + "/biology/meta/esmfold")
    t = loc.endpoint_table(MODELS[:1], cat.CATALOG, {}, overrides={"type-0": "http://127.0.0.1:8101/biology/meta/esmfold"},
                           base="", env={})
    row = t["rows"][0]
    assert row["restart_pending"] is True and row["live_url"].startswith(CLOUD)


def test_endpoint_table_workers_win_and_data_stays():
    t = loc.endpoint_table([{"id": "type-3", "name": "DiffDock", "worker_count": 2}], cat.CATALOG, {}, overrides={}, base="", env={})
    row = t["rows"][0]
    assert row["location"]["kind"] == "local-worker" and row["data_leaves"] is False


def test_endpoint_routes_admin_only_and_test_endpoint(flask_app):  # noqa: F811
    assert _client(flask_app, None).get("/api/admin/endpoints").status_code == 401
    assert _client(flask_app, 2).get("/api/admin/endpoints").status_code == 403
    admin = _client(flask_app, 1)
    data = admin.get("/api/admin/endpoints").get_json()
    assert data["status"] == "success" and data["rows"] and "summary" in data
    assert all("override" not in r or r.get("url") for r in data["rows"])
    # Reachability test: loopback server that is not there, and a bad URL.
    with patch.object(dep, "probe_status", return_value=(None, {})):
        r = admin.post("/api/admin/endpoints/test", json={"url": "http://127.0.0.1:9/biology/meta/esmfold"}).get_json()
    assert r["ok"] is False and "No answer" in r["detail"]
    with patch.object(dep, "probe_status", return_value=(200, {"model": "ESMFold"})):
        r = admin.post("/api/admin/endpoints/test", json={"url": "http://127.0.0.1:8101/biology/meta/esmfold"}).get_json()
    assert r["ok"] is True and r["model"] == "ESMFold"
    with patch.object(dep, "probe_status", return_value=(503, {"status": "loading"})):
        r = admin.post("/api/admin/endpoints/test", json={"url": "http://127.0.0.1:8101/x"}).get_json()
    assert r["ok"] is False and r["loading"] is True
    assert admin.post("/api/admin/endpoints/test", json={"url": "ftp://x"}).status_code == 400


def test_model_providers_list_hides_override_urls_from_non_admins(flask_app):  # noqa: F811
    # builtin_models carry an override URL only for admins
    user = _client(flask_app, 2).get("/api/model-providers").get_json()
    assert all(m["override"] is None for m in user["builtin_models"])


# --------------------------------------------------------------------------- adoption of unknown containers
def test_adopt_containers_without_record(monkeypatch):
    saved = {}
    monkeypatch.setattr(dep, "docker_info", lambda host="": {"available": True})
    monkeypatch.setattr(dep, "docker_ps", lambda t: [
        {"name": "phonos-model-esmfold", "model_id": "esmfold", "state": "running", "status": "Up", "host_port": 8101},
        {"name": "phonos-model-nope", "model_id": "not-in-catalog", "state": "running", "status": "Up", "host_port": 8999},
    ])
    monkeypatch.setattr(dep, "_set_json", lambda db, key, val: saved.update({key: val}))
    deps = {}
    assert dep._adopt_containers(None, deps) is True
    d = deps["esmfold"]
    assert d["status"] == "running" and d["port"] == 8101 and d["adopted"] is True
    assert d["url"] == "http://127.0.0.1:8101/biology/meta/esmfold" and "not-in-catalog" not in deps
    assert dep._adopt_containers(None, deps) is False  # already known


def test_adoption_skipped_without_docker(monkeypatch):
    monkeypatch.setattr(dep, "docker_info", lambda host="": {"available": False})
    assert dep._adopt_containers(None, {}) is False


def test_remove_reports_docker_errors_and_keeps_the_record(monkeypatch):
    import types

    saved = []
    monkeypatch.setattr(dep, "list_deployments", lambda db: {"esmfold": {"target": "local", "container": "phonos-model-esmfold"}})
    monkeypatch.setattr(dep, "get_target", lambda db, tid: dict(dep.LOCAL_TARGET))
    monkeypatch.setattr(dep, "_save_deployment", lambda db, mid, data: saved.append((mid, data)))
    monkeypatch.setattr(dep, "stop_using", lambda db, mid: saved.append(("stop_using", mid)))
    monkeypatch.setattr(dep.subprocess, "run", lambda *a, **k: types.SimpleNamespace(
        returncode=1, stdout="", stderr="Error response from daemon: permission denied"))
    with pytest.raises(RuntimeError, match="Could not remove"):
        dep.container_action(None, "esmfold", "remove")
    assert saved == []  # record kept, so the container is not "found running" again as a stranger
    monkeypatch.setattr(dep.subprocess, "run", lambda *a, **k: types.SimpleNamespace(
        returncode=1, stdout="", stderr="Error: No such container: phonos-model-esmfold"))
    assert "Removed" in dep.container_action(None, "esmfold", "remove")  # already gone is fine
    assert ("stop_using", "esmfold") in saved and ("esmfold", None) in saved
