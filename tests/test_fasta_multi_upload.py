"""A FASTA file with several sequences, uploaded into the job form, becomes one job per sequence, and the file
preview is an editor whose edits go into the form.

The parser and batch helpers run in plain Node. The full form flow (dropzone -> preview editor -> sequence boxes
-> /api/batch/jobs payload) needs jsdom: found through NODE_PATH, else the test is skipped.
"""

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
APP_JS = ROOT / "static/js/app.js"
FUP_JS = ROOT / "static/js/file-upload-preview.js"

NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="Node.js unavailable")

MULTI = (
    ">sp|P69905|HBA_HUMAN Hemoglobin alpha\n"
    "MVLSPADKTNVKAAWGKVGAHAGEYGAEALERMFLSFPTTKTYFPHF\n"
    "DLSHGSAQVKGHGKKVADALTNAVAHVDDMPNALSALSDLHAHKL\n"
    "\n"
    "; a comment line\n"
    ">beta Hemoglobin beta\n"
    "MVHLTPEEKSAVTALWGKVNVDEVGGEALGRLLVVYPWTQRFFESFGDLST\n"
    ">third\n"
    "ACDEFGHIKLMNPQRSTVWY\n"
)


def _method(js: str, name: str, last: bool = False) -> str:
    """Source of one App method (`[async ]name(...) {` at four spaces up to its closing `    },`)."""
    hits = [m.start() + 1 for m in re.finditer(rf"\n    (?:async )?{re.escape(name)}\(", js)]
    assert hits, name
    start = hits[-1] if last else hits[0]
    end = js.index("\n    },\n", start)
    return js[start:end + len("\n    }")].strip()


def _app_methods(*names, last=()):
    js = APP_JS.read_text()
    return ",\n".join(_method(js, n, last=n in last) for n in names)


def _run(script: str, env=None) -> dict:
    proc = subprocess.run([NODE, "-e", script], cwd=ROOT, capture_output=True, text=True, timeout=60,
                          env={**os.environ, **(env or {})})
    assert proc.returncode == 0, proc.stderr or proc.stdout
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_parser_keeps_every_record_and_reads_sequence_type_as_fasta():
    out = _run(f"""
const FUP = require('./static/js/file-upload-preview.js');
const text = {json.dumps(MULTI)};
const p = FUP.parseContent(text, 'sequence', {{ name: 'x.fasta', size: text.length }});
const single = FUP.parseContent('>one\\nMKT\\nAAA\\n', 'sequence', null);
const plain = FUP.parsers.fasta('ACGT\\nACGT\\n');
const crOnly = FUP.parsers.fasta('>a\\rMKT\\r>b\\rGGG\\r');
const formatted = FUP.formatFasta(p.records);
console.log(JSON.stringify({{
  count: p.recordCount, names: p.records.map(r => r.name), lens: p.records.map(r => r.sequence.length),
  first: p.sequence, name: p.name, total: p.totalLength, single: [single.recordCount, single.sequence, single.name],
  plain: [plain.recordCount, plain.sequence, plain.name], crOnly: crOnly.records.map(r => r.sequence),
  roundTrip: FUP.splitFastaRecords(formatted).map(r => r.sequence).join('|') === p.records.map(r => r.sequence).join('|'),
  emptyErr: FUP.validateParsed(FUP.parsers.fasta('>only header\\n'), {{}}),
  badErr: FUP.validateParsed(FUP.parsers.fasta('>ok\\nMKT\\n>bad\\nMKJJ\\n'), {{ validateSequenceType: 'protein' }}),
}}));
""")
    assert out["count"] == 3
    assert out["names"] == ["sp|P69905|HBA_HUMAN", "beta", "third"]
    assert out["lens"] == [92, 51, 20]
    assert out["first"].startswith("MVLSPADK") and len(out["first"]) == 92  # not the three glued together
    assert out["name"] == "sp|P69905|HBA_HUMAN"
    assert out["total"] == 163
    assert out["single"] == [1, "MKTAAA", "one"]
    assert out["plain"] == [1, "ACGTACGT", "Sequence"]
    assert out["crOnly"] == ["MKT", "GGG"]
    assert out["roundTrip"] is True
    assert out["emptyErr"] == "No sequence found in the file"
    assert out["badErr"].startswith("bad: Invalid PROTEIN")


def test_pasted_multi_fasta_box_splits_into_one_entry_per_record():
    methods = _app_methods("parseFASTA", "parseMultiFASTA", "_batchEntriesFromText")
    out = _run(f"""
const App = {{ {methods} }};
const a = App._batchEntriesFromText({json.dumps(MULTI)}, '', 0);
const b = App._batchEntriesFromText({json.dumps(MULTI)}, 'Globins', 2);
const c = App._batchEntriesFromText('>one\\nMKT\\n', '', 0);
const d = App._batchEntriesFromText('MKTAYIAK', '', 0);
console.log(JSON.stringify({{ a: a.map(e => [e.name, e.sequence.length]), b: b.map(e => e.name), c, d }}));
""")
    assert out["a"] == [["sp|P69905|HBA_HUMAN", 92], ["beta", 51], ["third", 20]]
    assert out["b"] == ["Globins - sp|P69905|HBA_HUMAN", "Globins - beta", "Globins - third"]
    assert out["c"] is None and out["d"] is None  # one record: the box stays one job


def _jsdom_env():
    probe = subprocess.run([NODE, "-e", "require.resolve('jsdom')"], cwd=ROOT, capture_output=True, text=True)
    if probe.returncode == 0:
        return {}
    hermes = Path.home() / ".hermes/hermes-agent/node_modules"
    for extra in filter(None, [os.environ.get("NODE_PATH"), str(hermes)]):
        probe = subprocess.run([NODE, "-e", "require.resolve('jsdom')"], cwd=ROOT, capture_output=True, text=True,
                               env={**os.environ, "NODE_PATH": extra})
        if probe.returncode == 0:
            return {"NODE_PATH": extra}
    return None


def test_upload_fills_one_box_per_sequence_edits_follow_and_submit_makes_one_job_each():
    env = _jsdom_env()
    if env is None:
        pytest.skip("jsdom unavailable (set NODE_PATH to a node_modules that has it)")
    methods = _app_methods(
        "parseFASTA", "parseMultiFASTA", "_batchEntriesFromText", "fillBatchFromUpload", "_renumberBatchItems",
        "_renderUploadSplitNote", "addBatchSequence", "removeBatchSequence", "validateBatchSequenceInput",
        "updateBatchSequenceValidation", "getInlineSequenceTypeConfig", "collectBatchSequences",
        "submitBatchFromInlineJob", last=("collectBatchSequences",))
    out = _run(f"""
const {{ JSDOM }} = require('jsdom');
const dom = new JSDOM(`<!DOCTYPE html><body>
  <div id="inline-job-form-7"></div>
  <input id="inline-job-name-7" value="">
  <div id="sequence-dropzone-container-7"></div>
  <div id="batch-sequences-container-7">
    <div class="batch-sequence-item" data-index="0">
      <span>Sequence 1</span><span class="batch-sequence-badge">Primary</span>
      <textarea class="batch-sequence-input" data-index="0"></textarea>
      <div class="form-validation batch-sequence-validation" data-index="0"></div>
      <input class="batch-sequence-name" data-index="0">
    </div>
  </div>
  <input type="checkbox" id="inline-batch-mode-7">
  <div id="sequence-validation-7"></div>
</body>`);
global.window = dom.window; global.document = dom.window.document;
global.Event = dom.window.Event;
global.escapeHtml = s => String(s).replace(/[&<>"]/g, c => ({{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}})[c]);
const toasts = []; global.Toast = {{ success: m => toasts.push(m), error: m => toasts.push('ERR ' + m), warning: m => toasts.push('WARN ' + m) }};
const posts = []; global.API = {{ post: async (url, body) => {{ posts.push({{ url, body }}); return {{ jobs_count: body.items.length }}; }} }};
global.Views = {{ current: 'x', load() {{}} }};
global.sessionStorage = {{ getItem: () => null }};
const FileUploadPreview = require('./static/js/file-upload-preview.js');
global.FileUploadPreview = FileUploadPreview;
const App = {{ {methods}, closeInlineJobForm() {{}} }};
global.App = App;
window._inlineJobData = {{ 7: {{ selectedModel: 'esmfold', models: [{{ id: 'esmfold', task: 'protein_structure', short_name: 'ESMFold' }}] }} }};
const sleep = ms => new Promise(r => setTimeout(r, ms));
const boxes = () => Array.from(document.querySelectorAll('#batch-sequences-container-7 .batch-sequence-item')).map(it => ({{
  seq: it.querySelector('.batch-sequence-input').value, name: it.querySelector('.batch-sequence-name').value,
  idx: it.dataset.index, up: it.dataset.fromUpload || '' }}));

(async () => {{
  const r = {{}};
  const fup = FileUploadPreview.create(document.getElementById('sequence-dropzone-container-7'), {{
    accept: '.fasta,.fa,.faa,.fna,.fas,.txt,.seq', previewType: 'sequence', validateSequenceType: null,
    onFileSelected: (file, p) => {{ r.placed = App.fillBatchFromUpload(7, p.records, file.name); }},
    onFileEdited: (file, p) => App.fillBatchFromUpload(7, p.records, file.name),
    onError: e => {{ r.error = e.message; }},
  }});
  const panel = document.querySelector('.file-upload-preview-panel');
  const file = new dom.window.File([{json.dumps(MULTI)}], 'globins.fasta', {{ type: '' }});
  file.text = async () => {json.dumps(MULTI)};   // jsdom's FileReader is enough too; keep it deterministic
  await FileUploadPreview.handleFile(file, FileUploadPreview.instances.values().next().value.config,
                                     panel, document.querySelector('.file-upload-dropzone'));
  r.afterUpload = boxes();
  r.note = document.getElementById('upload-split-note-7')?.textContent;
  r.summary = document.getElementById('sequence-validation-7').textContent;
  r.status = panel.querySelector('.fup-editor-status').textContent;
  r.listed = panel.querySelectorAll('.fup-editor-records li').length;

  // The user types their own sequence into box 2: an edit in the preview must not overwrite it.
  const ta2 = document.querySelectorAll('.batch-sequence-input')[1];
  ta2.value = 'MKTAYIAKQRQISFVKSHFSRQ';
  ta2.dispatchEvent(new dom.window.Event('input'));

  // Edit in the preview: drop the third record, change the first one's residues.
  const editor = panel.querySelector('.fup-editor-text');
  editor.value = '>alpha\\nMVLSPADKTNVK\\n>beta\\nMVHLTPEEKSAV\\n';
  editor.dispatchEvent(new dom.window.Event('input'));
  await sleep(450);
  r.afterEdit = boxes();
  r.editStatus = panel.querySelector('.fup-editor-status').textContent;

  // Invalid edit (no residues): reported in the preview, the form keeps the last good state.
  editor.value = '>nothing\\n';
  editor.dispatchEvent(new dom.window.Event('input'));
  await sleep(450);
  r.badStatus = panel.querySelector('.fup-editor-status').className;
  r.afterBad = boxes().length;

  // Undo edits restores the file as uploaded.
  panel.querySelector('.fup-editor-reset').click();
  r.afterUndo = boxes().map(b => b.name);

  r.collected = App.collectBatchSequences(7).map(s => [s.name, s.sequence.length]);
  await App.submitBatchFromInlineJob(7, window._inlineJobData[7].models[0], {{ project_id: 7, model: 'esmfold', input_type: 'sequence', custom_params: {{}} }},
                                     App.collectBatchSequences(7));
  r.post = {{ url: posts[0].url, mode: posts[0].body.batch_mode, items: posts[0].body.items.map(i => i.name) }};

  document.getElementById('inline-batch-mode-7').checked = true;
  document.getElementById('inline-batch-mode-7').dispatchEvent(new dom.window.Event('change'));
  r.noteCombined = document.getElementById('upload-split-note-7').textContent;
  r.toasts = toasts;
  console.log(JSON.stringify(r));
}})().catch(e => {{ console.error(e.stack || e); process.exit(1); }});
""", env=env)
    assert "error" not in out, out.get("error")
    assert out["placed"] == 3
    assert [b["name"] for b in out["afterUpload"]] == ["sp|P69905|HBA_HUMAN", "beta", "third"]
    assert [len(b["seq"]) for b in out["afterUpload"]] == [92, 51, 20]
    assert [b["idx"] for b in out["afterUpload"]] == ["0", "1", "2"]
    assert all(b["up"] == "1" for b in out["afterUpload"])
    assert out["note"] == "3 sequences from globins.fasta: each becomes its own job (3 jobs)."
    assert "3 sequences ready" in out["summary"]
    assert out["status"].startswith("3 sequences")
    assert out["listed"] == 3

    # Box 2 was typed over by the user and stays; the edited file now has two records.
    seqs = [b["seq"] for b in out["afterEdit"]]
    assert "MKTAYIAKQRQISFVKSHFSRQ" in seqs
    assert "MVLSPADKTNVK" in seqs and "MVHLTPEEKSAV" in seqs
    assert len(out["afterEdit"]) == 3 and not any(len(s) == 20 for s in seqs)  # "third" is gone
    assert [b["idx"] for b in out["afterEdit"]] == ["0", "1", "2"]
    assert "edited" in out["editStatus"]

    assert "error" in out["badStatus"]
    assert out["afterBad"] == 3

    # The typed-over box keeps the name the upload gave it; the file's three records are back.
    assert sorted(out["afterUndo"]) == sorted(["sp|P69905|HBA_HUMAN", "beta", "beta", "third"])
    assert len(out["collected"]) == 4
    assert out["post"]["url"] == "/api/batch/jobs"
    assert out["post"]["mode"] is False  # one job per sequence
    assert len(out["post"]["items"]) == 4
    assert out["noteCombined"].endswith("submitted together as one multi-sequence job.")


def test_inline_form_hands_records_to_the_batch_boxes():
    """The job form's dropzone must pass every record on, not parsedData.sequence into box 1 only."""
    js = APP_JS.read_text()
    start = js.index("FileUploadPreview.create(dropzoneContainer, {")
    block = js[start:js.index("});", start)]
    assert "App.fillBatchFromUpload(projectId, parsedData.records, file.name)" in block
    assert "onFileEdited" in block
    assert "sequenceTextarea.value = parsedData.sequence" not in block
