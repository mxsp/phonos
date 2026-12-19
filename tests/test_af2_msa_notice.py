"""AlphaFold2 uses the public ColabFold MSA server by default, and says so: an info popup before the job, and a record in the result.

2026-12-18: without an MSA the cloud container ran single-sequence (mean pLDDT 50 on ubiquitin; 95 with the ColabFold MSA).
The owner chose to include the third-party MSA, with an information popup. The sequence leaves FyreFly, so it must never be silent.
"""
import base64
import json
import re
import shutil
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

ROOT = Path(__file__).resolve().parent.parent
PDB = "ATOM      1  N   MET A   1      15.876  -2.016   0.695  1.00 90.00           N\nEND\n"


def _msa_field(fields):
    return next(f for f in fields if f["name"] == "msa_source")


def test_the_job_form_defaults_to_colabfold_and_only_that_option_carries_the_notice():
    from production.config import Config

    model = next(m for m in Config.SUPPORTED_MODELS if m["id"] == "alphafold2")
    field = _msa_field(model["custom_fields"])
    assert field["default"] == "colabfold"
    notices = {o["value"]: o.get("notice") for o in field["options"]}
    assert notices["none"] is None and notices["auto"] is None
    assert "api.colabfold.com" in notices["colabfold"] and "third party" in notices["colabfold"]
    assert "None" in notices["colabfold"]   # tells the user how to keep the sequence here


def test_the_model_library_form_matches():
    from phonos_app.helpers.model_catalog_more import INPUTS

    field = _msa_field(INPUTS["alphafold2"])
    assert field["default"] == "colabfold"
    assert any(o["value"] == "colabfold" and "api.colabfold.com" in (o.get("notice") or "") for o in field["options"])


def test_the_result_records_that_the_sequence_went_to_the_public_server():
    from production import alphafold2_re_worker as w

    def run(msa_mode):
        job = {"job_id": "j1", "params": {"sequence": "MQIFVKTLTGKTITLEVEPSDTIENVKAKIQDKEGIPPDQQRLIFAGKQLEDGRTLSDYNIQKESTLHLVLRLRGG",
                                          "msa_source": "colabfold" if msa_mode == "colabfold_server" else "none"}}
        with patch.object(w, "call_alphafold2_re_api", return_value={"pdbs": [PDB], "msa_mode": msa_mode, "model_type": "alphafold2_ptm"}):
            result = w.process_alphafold2_re_job(job, "w1")
        assert result["status"] == "success", result
        return json.loads(base64.b64decode(result["output_file_content"]))

    assert "api.colabfold.com" in run("colabfold_server")["msa_notice"]
    assert run("single_sequence")["msa_notice"] is None


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_the_popup_asks_once_per_browser_and_cancel_stops_the_job(tmp_path):
    js = (ROOT / "static/js/app.js").read_text()
    start = js.index("    confirmDataNotice(model, params) {")
    end = js.index("    collectCustomParams(projectId, model) {")
    method = js[start:end].strip().rstrip(",")
    script = f"""
const store = {{}};
global.localStorage = {{ getItem: k => (k in store ? store[k] : null), setItem: (k, v) => {{ store[k] = String(v); }} }};
const shown = [];
let answer = 'confirm';
global.ConfirmDialog = {{ show: o => {{ shown.push(o); (answer === 'confirm' ? o.onConfirm : o.onCancel)(); }} }};
const App = {{ {method} }};
const model = {{ id: 'alphafold2', custom_fields: [{{ name: 'msa_source', options: [
  {{ value: 'auto', label: 'Auto' }}, {{ value: 'colabfold', label: 'Public ColabFold', notice: 'Sequence goes to api.colabfold.com' }},
  {{ value: 'none', label: 'None' }}] }}] }};
(async () => {{
  const out = [];
  out.push(await App.confirmDataNotice(model, {{ msa_source: 'none' }}));      // no notice for this option
  out.push(shown.length);
  answer = 'cancel';
  out.push(await App.confirmDataNotice(model, {{ msa_source: 'colabfold' }}));  // cancelled: do not submit, do not remember
  out.push(shown.length, Object.keys(store).length);
  answer = 'confirm';
  out.push(await App.confirmDataNotice(model, {{ msa_source: 'colabfold' }}));  // confirmed: submit, remembered
  out.push(shown.length, Object.keys(store).length);
  out.push(await App.confirmDataNotice(model, {{ msa_source: 'colabfold' }}));  // second time: silent
  out.push(shown.length, shown[0].type, /colabfold/.test(shown[0].message));
  out.push(await App.confirmDataNotice({{ id: 'x' }}, undefined));               // no schema at all
  console.log(JSON.stringify(out));
}})();
"""
    f = tmp_path / "notice.js"
    f.write_text(script)
    done = subprocess.run(["node", str(f)], capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout.strip().splitlines()[-1]) == [True, 0, False, 1, 0, True, 2, 1, True, 2, "info", True, True]
