"""Model license facts, the terms-acceptance gate, container labels and the license docs.

    .venv/bin/python -m pytest tests/test_model_licenses.py -q
"""
import os
import re
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from phonos_app.helpers import model_catalog as cat  # noqa: E402
from phonos_app.helpers import model_deploy as dep  # noqa: E402
from phonos_app.helpers import model_licenses as lic  # noqa: E402
from tests.test_container_manager import _client, flask_app  # noqa: E402,F401

ROOT = Path(__file__).resolve().parents[1]
SPDX_WORD = re.compile(r"^(?:[A-Za-z0-9.+\-]+|LicenseRef-[A-Za-z0-9.\-]+)$")
SPDX_EXPR_OK = {"AND", "OR", "WITH"}


def _is_spdxish(text: str) -> bool:
    parts = text.split()
    return bool(parts) and all(p in SPDX_EXPR_OK or SPDX_WORD.match(p) for p in parts)


# --------------------------------------------------------------------------- catalog fields
def test_every_catalog_entry_has_structured_license_facts():
    for m in cat.CATALOG:
        mid = m["id"]
        assert mid in lic.INFO, f"{mid}: add it to model_licenses.INFO"
        assert m["license_code"] and m["license_weights"], mid
        assert m["commercial_use"] in lic.COMMERCIAL_VALUES, mid
        assert isinstance(m["requires_acceptance"], bool) and isinstance(m["license_verify"], bool), mid
        assert m["license"] and m["license_terms_version"] == lic.TERMS_VERSION, mid
        assert m["terms_url"].startswith("https://"), mid
        assert m["license_source"].startswith("https://"), mid
        assert m["citation"] and m["notes"], mid
        assert set(m["links"]) == set(lic.LINK_KEYS), mid


def test_every_model_links_its_original_sources():
    for m in cat.CATALOG:
        links = m["links"]
        for url in links.values():
            assert url == "" or url.startswith("https://"), (m["id"], url)
        assert links["code"] and links["code_license"], m["id"]
        assert links["paper"], m["id"]
        if m["requires_acceptance"] or m["commercial_use"] in ("no", "conditional"):
            assert links["terms"] or links["weights_license"], f"{m['id']}: needs a terms or weights-license link"
        if m["license_weights"] != "none":
            assert links["weights"], m["id"]


def test_models_without_stated_weights_terms_are_gated_conservatively():
    for mid in ("omegafold", "gnina", "chemberta", "dnabert2", "unimol-docking"):
        m = cat.CATALOG_BY_ID[mid]
        assert m["commercial_use"] == "unknown" and m["requires_acceptance"] and m["license_verify"], mid
    assert cat.CATALOG_BY_ID["protenix"]["commercial_use"] == "conditional"
    assert "protenix-v2" in cat.CATALOG_BY_ID["protenix"]["notes"]


def test_msa_server_terms_are_shown_next_to_the_option():
    for mid in ("boltz2", "alphafold2", "bioemu2"):
        opt = next(o for o in cat.CATALOG_BY_ID[mid]["options"] if o["key"] == "msa_server")
        assert "single IP" in opt["help"] and "api.colabfold.com" in opt["help"], mid


def test_rights_holder_is_consistent():
    holder = "FyreFlySystems GbR"
    for name in ("LICENSE", "NOTICE", "DISCLAIMER.md", "pyproject.toml", "packages/sdk/LICENSE", "packages/cli/LICENSE"):
        text = (ROOT / name).read_text(encoding="utf-8")
        assert holder in text, name
        assert "mxsp /" not in text and "FyreFly Systems" not in text, name
    assert "fyreflysystems.de" in (ROOT / "LICENSE").read_text(encoding="utf-8")
    assert (ROOT / "packages/cli/LICENSE").read_text(encoding="utf-8") == (ROOT / "packages/sdk/LICENSE").read_text(encoding="utf-8")
    for _m, text in _dockerfiles():
        assert 'org.opencontainers.image.vendor="FyreFlySystems GbR"' in text
        assert 'org.opencontainers.image.url="https://fyreflysystems.de"' in text


def test_removed_assets_are_not_referenced():
    assert not (ROOT / "static" / "sounds" / "notification.wav").exists()
    assert not (ROOT / "static" / "docs" / "Getting_Started_Wolfram_Notebooks.pdf").exists()
    assert "notification.wav" not in (ROOT / "static" / "js" / "notifications.js").read_text(encoding="utf-8")
    nb = (ROOT / "static" / "js" / "notebook.js").read_text(encoding="utf-8")
    assert "Getting_Started_Wolfram_Notebooks.pdf" not in nb
    assert "reference.wolfram.com/language/workflowguide/GettingStartedWithWolframNotebooks.html" in nb


def test_code_license_is_a_valid_spdx_like_expression_or_proprietary():
    for m in cat.CATALOG:
        code = m["license_code"]
        assert code in ("proprietary", "unknown") or _is_spdxish(code), f"{m['id']}: {code!r}"
    assert not any(m["license_code"] == "unknown" for m in cat.CATALOG), "an unreviewed model slipped in"


def test_non_commercial_weights_are_flagged_and_gated():
    for mid in ("alphafold3", "nucleotide-transformer", "molmim"):
        m = cat.CATALOG_BY_ID[mid]
        assert m["commercial_use"] == "no", mid
        assert m["requires_acceptance"] is True, mid
        assert m["open"] is False, mid
        assert "non-commercial" in m["license"].lower(), mid
    assert cat.CATALOG_BY_ID["genmol"]["requires_acceptance"] is True
    # anything that says non-commercial must not be silently ungated
    for m in cat.CATALOG:
        text = (m["license_code"] + " " + m["license_weights"]).lower()
        if "-nc" in text or "non-commercial" in text:
            assert m["requires_acceptance"] and m["commercial_use"] == "no", m["id"]


def test_permissive_models_need_no_gate():
    for mid in ("esmfold", "esm2", "proteinmpnn", "boltz2", "bioemu2", "evo2", "chai1", "rfdiffusion", "alphafold2", "p2rank"):
        m = cat.CATALOG_BY_ID[mid]
        assert m["requires_acceptance"] is False, mid
        assert m["commercial_use"] == "yes", mid
    assert cat.CATALOG_BY_ID["openfold3"]["terms_via"] == "huggingface"
    assert cat.CATALOG_BY_ID["openfold3"]["requires_acceptance"] is False
    assert cat.CATALOG_BY_ID["openfold3"]["hf_gated"]["repo"] == "OpenFold/OpenFold3"


def test_code_and_weights_licenses_that_differ_are_kept_apart():
    af3 = cat.CATALOG_BY_ID["alphafold3"]
    assert af3["license_code"] == "CC-BY-NC-SA-4.0" and "Terms of Use" in af3["license_weights"]
    assert cat.CATALOG_BY_ID["prott5"]["license_weights"] == "AFL-3.0"
    assert cat.CATALOG_BY_ID["esmfold"]["license_code"] == "MIT"
    for mid in ("foldseek", "gnina"):
        assert cat.CATALOG_BY_ID[mid]["license_copyleft"] is True, mid
    for mid in ("omegafold", "gnina", "rfdiffusion", "chemberta"):
        assert cat.CATALOG_BY_ID[mid]["license_verify"] is True, mid
    for mid in ("diffdock", "prott5"):  # confirmed against the upstream README in Dec 2026
        assert cat.CATALOG_BY_ID[mid]["license_verify"] is False, mid


def test_public_catalog_exposes_license_fields():
    row = next(m for m in cat.public_catalog() if m["id"] == "nucleotide-transformer")
    assert row["requires_acceptance"] and row["commercial_use"] == "no" and row["terms_url"]


# --------------------------------------------------------------------------- the gate itself
class FakeDB:
    def __init__(self):
        self.rows = {}
        self.sql = []

    def execute(self, sql, params=()):
        self.sql.append(sql)
        if sql.lstrip().startswith("INSERT"):
            self.rows[params[0]] = params
        return self

    def fetchall(self):
        return [{"model_id": k, "terms_version": v[1], "accepted_by": v[3], "accepted_by_name": v[4], "accepted_at": "now"}
                for k, v in self.rows.items()]

    def commit(self):
        pass

    def rollback(self):
        pass


def test_gate_refuses_then_records_acceptance_once():
    db, m = FakeDB(), cat.CATALOG_BY_ID["nucleotide-transformer"]
    with patch("phonos_app.helpers.audit_log.log_audit_event") as audit:
        with pytest.raises(lic.LicenseNotAccepted) as err:
            lic.require_acceptance(db, m, False, 1, "admin")
        assert err.value.payload["license_required"] is True and err.value.payload["terms_url"] == m["terms_url"]
        assert not db.rows and not audit.called
        rec = lic.require_acceptance(db, m, True, 1, "admin")
        assert rec["by"] == "admin" and db.rows["nucleotide-transformer"][4] == "admin"
        assert audit.call_args.kwargs["resource_id"] == "nucleotide-transformer"
        assert lic.require_acceptance(db, m, False, 2, "other") is None  # already accepted for this terms version


def test_old_terms_version_has_to_be_accepted_again():
    db, m = FakeDB(), cat.CATALOG_BY_ID["alphafold3"]
    lic.require_acceptance(db, m, True, 1, "admin")
    db.rows["alphafold3"] = ("alphafold3", "2000-01", "", 1, "admin")
    with pytest.raises(lic.LicenseNotAccepted):
        lic.require_acceptance(db, m, False, 1, "admin")


def test_permissive_model_passes_without_touching_the_db():
    assert lic.require_acceptance(None, cat.CATALOG_BY_ID["esmfold"], False) is None


def test_unrecorded_acceptance_never_lets_a_deploy_through():
    class Broken(FakeDB):
        def execute(self, sql, params=()):
            if sql.lstrip().startswith("INSERT"):
                raise RuntimeError("disk full")
            return super().execute(sql, params)

    with pytest.raises(ValueError, match="nothing was deployed"):
        lic.require_acceptance(Broken(), cat.CATALOG_BY_ID["alphafold3"], True, 1, "admin")


# --------------------------------------------------------------------------- API
def test_deploy_api_refuses_restricted_model_until_terms_accepted(flask_app, monkeypatch):  # noqa: F811
    admin = _client(flask_app, 1)
    started = []
    monkeypatch.setattr(dep, "start_deploy", lambda *a, **k: started.append((a, k)) or "job123")
    r = admin.post("/api/admin/models/nucleotide-transformer/deploy", json={"target": "local"})
    assert r.status_code == 409 and not started
    body = r.get_json()
    assert body["license"]["license_required"] is True and body["license"]["commercial_use"] == "no"

    r = admin.post("/api/admin/models/nucleotide-transformer/deploy", json={"target": "local", "accept_license": "yes"})
    assert r.status_code == 409 and not started  # only a real boolean true counts

    r = admin.post("/api/admin/models/nucleotide-transformer/deploy", json={"target": "local", "accept_license": True})
    assert r.status_code == 200 and r.get_json()["job_id"] == "job123" and len(started) == 1

    listing = admin.get("/api/admin/models").get_json()
    row = next(m for m in listing["models"] if m["id"] == "nucleotide-transformer")
    assert row["license_accepted"]["current"] is True and row["license_accepted"]["by"] == "admin"
    assert listing["terms_version"] == lic.TERMS_VERSION

    # accepted once: a later redeploy needs no flag
    r = admin.post("/api/admin/models/nucleotide-transformer/deploy", json={"target": "local"})
    assert r.status_code == 200 and len(started) == 2


def test_deploy_api_does_not_gate_permissive_models(flask_app, monkeypatch):  # noqa: F811
    monkeypatch.setattr(dep, "start_deploy", lambda *a, **k: "jobabc")
    r = _client(flask_app, 1).post("/api/admin/models/esmfold/deploy", json={"target": "local"})
    assert r.status_code == 200


def test_deploy_api_still_admin_only(flask_app):  # noqa: F811
    assert _client(flask_app, 2).post("/api/admin/models/alphafold3/deploy", json={}).status_code == 403


def test_containers_create_is_gated_for_restricted_models(flask_app):  # noqa: F811
    r = _client(flask_app, 1).post("/api/admin/containers", json={"template": "model-alphafold3",
                                                                   "name": "af3-test"})
    assert r.status_code == 409 and r.get_json()["license"]["license_required"] is True


def test_licenses_page_lists_catalog_licenses(flask_app):  # noqa: F811
    for lang in ("en", "de"):
        html = _client(flask_app, None).get(f"/licenses?lang={lang}").get_data(as_text=True)
        assert "CC-BY-NC-SA-4.0" in html and "Nucleotide Transformer" in html and "AFL-3.0" in html
        assert "WEIGHTS_TERMS_OF_USE.md" in html and "Ollama" in html and "api.colabfold.com" in html


# --------------------------------------------------------------------------- recipes and docs
def _dockerfiles():
    for m in cat.CATALOG:
        p = Path(cat.recipe_dockerfile(m["id"]))
        if p.is_file():
            yield m, p.read_text(encoding="utf-8")
    yield None, (ROOT / "deploy" / "databases" / "colabfold" / "Dockerfile").read_text(encoding="utf-8")


def test_every_dockerfile_has_oci_license_labels():
    seen = 0
    for m, text in _dockerfiles():
        assert "org.opencontainers.image.licenses=" in text and "org.opencontainers.image.source=" in text
        assert "LicenseRef-Phonos-NC-1.0" in text
        if m:
            seen += 1
            assert f'io.phonos.model.id="{m["id"]}"' in text
            assert f'io.phonos.license.code="{m["license_code"]}"' in text, f"{m['id']}: label out of sync with the catalog"
            assert f'io.phonos.license.commercial-use="{m["commercial_use"]}"' in text, m["id"]
    assert seen >= 19


def test_third_party_licenses_cover_every_model_and_copyleft_component():
    text = (ROOT / "THIRD_PARTY_LICENSES.md").read_text(encoding="utf-8")
    for m in cat.CATALOG:
        assert m["links"]["code"] in text or m["terms_url"] in text or m["links"]["weights"] in text,             f"{m['id']}: missing from THIRD_PARTY_LICENSES.md"
    for needle in ("psycopg2", "OpenBabel", "GPL-3.0", "Inter", "IBM Plex Mono", "Chart.js", "AlphaFold 3", "FyreFlySystems GbR",
                   "api.colabfold.com", "reference.wolfram.com"):
        assert needle in text, needle


def test_notice_and_font_licenses_ship():
    assert (ROOT / "NOTICE").is_file()
    assert "SIL OPEN FONT LICENSE" in (ROOT / "static" / "fonts" / "Inter-OFL.txt").read_text(encoding="utf-8")
    assert "SIL OPEN FONT LICENSE" in (ROOT / "static" / "fonts" / "IBMPlex-OFL.txt").read_text(encoding="utf-8", errors="replace")
    header = (ROOT / "static" / "vendor" / "chart.min.js").read_text(encoding="utf-8")[:600]
    assert "MIT License" in header


def test_project_license_metadata_agrees():
    py = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert 'license = { file = "LICENSE" }' in py and "Other/Proprietary" in py
    for doc in ("README.md", "DISCLAIMER.md"):
        text = (ROOT / doc).read_text(encoding="utf-8")
        assert "LICENSE" in text or "Non-Commercial" in text, doc
    assert "Non-Commercial Source License" in (ROOT / "LICENSE").read_text(encoding="utf-8")
