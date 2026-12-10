"""Regression and unit tests for the 3D Molecular Visualizer Workbench & Protein-Ligand pipeline.

Verifies:
- templates/dashboard.html loads mol_visualizer.css (after brutalist.css) and mol_visualizer.js (after app.js)
- static/js/app.js, static/js/phonos_viewer.js, static/js/mol_visualizer.js pass Node JS syntax checking
- PhonosViewer exposes all required 3D workbench APIs (dihedral/label measurements, projection,
  clipping, camera snapshots/orientations, multi-model playback, chain visibility, coordinate export,
  exact coordinate-based 3D interaction bonds, and in-place structure replacement for Kabsch superposition)
- PhonosKabschAligner accurately recovers known 3D rigid rotations & translations on PDB and mmCIF
  with det(R) = +1 and RMSD < 1e-3 A
- Experimental X-ray B-factors are never misclassified as pLDDT confidence scores
- ligand_split.py accurately handles PDB multi-copy ligands, altLoc conformations, multi-model files,
  and mmCIF complexes with arbitrary column order or ATOM-tagged ligands (Boltz2 / OpenFold3 / Chai)
- interaction_analysis.py filters non-polymer ATOM records out of protein_atoms and emits
  ligand_coord / protein_coord for exact atom-to-atom 3D bond rendering
- Workbench shell HTML keeps every Copilot & app.js integration ID intact and preserves
  the `[hidden]` CSS safety rule
"""
import importlib.util
import json
import os
import shutil
import subprocess
import sys

import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


def _read(rel_path):
    with open(os.path.join(ROOT, rel_path), 'r', encoding='utf-8') as fh:
        return fh.read()


def _load_module(name, rel_path):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, rel_path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_dashboard_loads_visualizer_workbench_assets_in_order():
    html = _read('templates/dashboard.html')
    brutalist_pos = html.find("css/brutalist.css")
    mol_css_pos = html.find("css/mol_visualizer.css")
    app_js_pos = html.find("js/app.js")
    mol_js_pos = html.find("js/mol_visualizer.js")

    assert brutalist_pos != -1
    assert mol_css_pos != -1, 'dashboard.html must include static/css/mol_visualizer.css'
    assert mol_css_pos > brutalist_pos, 'mol_visualizer.css should load after brutalist.css'

    assert app_js_pos != -1
    assert mol_js_pos != -1, 'dashboard.html must include static/js/mol_visualizer.js'
    assert mol_js_pos > app_js_pos, 'mol_visualizer.js must load after app.js so window.Views exists'


def test_phonos_viewer_pro_apis_present():
    js = _read('static/js/phonos_viewer.js')
    required_methods = [
        'enableDistanceMeasurement',
        'enableAngleMeasurement',
        'enableDihedralMeasurement',
        'enableLabelMode',
        'getMeasurements',
        'removeMeasurement',
        'focusMeasurement',
        'addLabelForResidue',
        'addDistanceBetweenResidues',
        'setCameraMode',
        'getCameraMode',
        'setAxesVisible',
        'getCameraSnapshot',
        'setCameraSnapshot',
        'setCameraOrientation',
        'setSpinSpeed',
        'setClipping',
        'toggleMolstarNativeUI',
        'getModelCount',
        'getCurrentModelIndex',
        'setModelIndex',
        'replaceStructureData',
        'focusResiduesList',
        'setHiddenChains',
        'getHiddenChains',
        'exportCoordinates',
        '_buildAtomLociNearCoord',
        'showInteractionContacts3D',
        'clearInteractionContacts3D',
    ]
    for method in required_methods:
        assert f'PhonosViewer.prototype.{method}' in js, f'Missing PhonosViewer method: {method}'

    assert "this._doChargeColoring(true)" in js
    assert "this._doBFactorColoring(true)" in js
    assert "_interactionBondRefs" in js
    assert "inter.ligand_coord" in js


def test_workbench_css_contains_modal_ligand_and_hidden_rules():
    css = _read('static/css/mol_visualizer.css')
    for selector in (
        '#content-area.mol-vis-active',
        '.mv-workbench [hidden]',
        '.mv-topbar',
        '.mv-tool-rail',
        '.mv-seq-dock',
        '.mv-inspector',
        '.mv-legend-hud',
        '.mv-telemetry-bar',
        '.mv-model-bar',
        '.mol-vis-add-modal-backdrop',
        '.mol-vis-ligand-chips',
        '.mol-vis-int-typetoggles',
    ):
        assert selector in css, f'Missing CSS rule: {selector}'

    viewer_css = _read('static/css/phonos_viewer.css')
    assert ':not(.phonos-native-molstar-ui)' in viewer_css


def test_ligand_split_pdb_multicopy_altloc_and_multimodel():
    ls = _load_module('ligand_split_test', 'phonos_app/helpers/ligand_split.py')
    pdb = "\n".join([
        "MODEL        1",
        "ATOM      1  N   GLU A 353      10.000  10.000  10.000  1.00 20.00           N",
        "ATOM      2  CA  GLU A 353      11.400  10.000  10.000  1.00 20.00           C",
        # Copy A600 with an alternate conformation 'B' on C1 that must be ignored
        "HETATM  100  C1 AEST A 600      15.000  10.000  10.000  0.50 18.00           C",
        "HETATM  101  C1 BEST A 600      15.200  10.100  10.000  0.50 18.00           C",
        "HETATM  102  C2  EST A 600      16.400  10.000  10.000  1.00 18.00           C",
        "HETATM  103  O3  EST A 600      17.100  11.100  10.000  1.00 18.00           O",
        # Second copy on chain B
        "HETATM  200  C1  EST B 600      35.000  10.000  10.000  1.00 19.00           C",
        "HETATM  201  C2  EST B 600      36.400  10.000  10.000  1.00 19.00           C",
        "HETATM  202  O3  EST B 600      37.100  11.100  10.000  1.00 19.00           O",
        # Water and monatomic ion must be excluded
        "HETATM  300  O   HOH A 700      18.000  12.000  10.000  1.00 25.00           O",
        "HETATM  301 ZN    ZN A 701      19.000  12.000  10.000  1.00 25.00          ZN",
        "ENDMDL",
        "MODEL        2",
        "HETATM  400  C1  EST A 600      99.000  99.000  99.000  1.00 18.00           C",
        "HETATM  401  C2  EST A 600      98.000  99.000  99.000  1.00 18.00           C",
        "ENDMDL",
    ])

    ligs = ls.list_ligand_residues(pdb, 'pdb')
    assert len(ligs) == 2
    assert ligs[0] == {'chain': 'A', 'resnum': '600', 'resname': 'EST', 'atom_count': 3}
    assert ligs[1] == {'chain': 'B', 'resnum': '600', 'resname': 'EST', 'atom_count': 3}

    sdf_a = ls.extract_ligand_sdf(pdb, 'pdb', {'chain': 'A', 'resnum': 600, 'resname': 'EST'})
    assert sdf_a is not None
    counts_line = sdf_a.split('\n')[3]
    atom_count = int(counts_line[:3])
    bond_count = int(counts_line[3:6])
    assert atom_count == 3, f'Expected 3 deduplicated atoms (no altLoc B / model 2), got {atom_count}'
    assert bond_count >= 2, f'Expected covalent bonds perceived, got {bond_count}'


def test_ligand_split_cif_reordered_columns_and_atom_tagged_ligand():
    ls = _load_module('ligand_split_cif_test', 'phonos_app/helpers/ligand_split.py')
    # Deliberately non-standard column order + ligand tagged as ATOM (Boltz2/OpenFold3 pattern)
    cif = "\n".join([
        "data_boltz_complex",
        "loop_",
        "_atom_site.Cartn_x",
        "_atom_site.Cartn_y",
        "_atom_site.Cartn_z",
        "_atom_site.group_PDB",
        "_atom_site.auth_asym_id",
        "_atom_site.label_asym_id",
        "_atom_site.auth_seq_id",
        "_atom_site.auth_comp_id",
        "_atom_site.auth_atom_id",
        "_atom_site.type_symbol",
        "10.000 10.000 10.000 ATOM A A 1 ALA N N",
        "11.400 10.000 10.000 ATOM A A 1 ALA CA C",
        "15.000 10.000 10.000 ATOM L B 1 ATP C1 C",
        "16.400 10.000 10.000 ATOM L B 1 ATP C2 C",
        "17.200 11.100 10.000 ATOM L B 1 ATP O1 O",
        "19.000 12.000 10.000 HETATM W C 10 HOH O O",
    ])

    assert ls.structure_has_ligand(cif, 'cif') is True
    ligs = ls.list_ligand_residues(cif, 'cif')
    assert ligs == [{'chain': 'L', 'resnum': '1', 'resname': 'ATP', 'atom_count': 3}]

    # Selector works using auth_asym_id ('L') or label_asym_id ('B')
    sdf = ls.extract_ligand_sdf(cif, 'cif', {'chain': 'L', 'resnum': '1', 'resname': 'ATP'})
    assert sdf is not None
    assert int(sdf.split('\n')[3][:3]) == 3
    assert int(sdf.split('\n')[3][3:6]) >= 2

    protein_only = ls.extract_protein_only(cif, 'cif')
    assert protein_only is not None
    assert 'ALA' in protein_only
    assert 'ATP' not in protein_only
    assert 'HOH' not in protein_only


def test_interaction_analysis_polymer_filter_and_coord_payload():
    ia = _load_module('interaction_analysis_test', 'phonos_app/helpers/interaction_analysis.py')
    src = _read('phonos_app/helpers/interaction_analysis.py')
    assert 'POLYMER_RESNAMES' in src
    assert 'ALA' in ia.POLYMER_RESNAMES
    assert 'EST' not in ia.POLYMER_RESNAMES
    assert 'LIG' not in ia.POLYMER_RESNAMES
    assert "'ligand_coord'" in src
    assert "'protein_coord'" in src
    assert "atom_coord_index" in src


@pytest.mark.skipif(shutil.which('node') is None, reason='node executable not available')
def test_js_syntax_valid():
    for rel in ('static/js/app.js', 'static/js/phonos_viewer.js', 'static/js/mol_visualizer.js', 'static/js/ligand_diagram.js'):
        proc = subprocess.run(
            ['node', '--check', os.path.join(ROOT, rel)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f'Syntax check failed for {rel}: {proc.stderr}'


@pytest.mark.skipif(shutil.which('node') is None, reason='node executable not available')
def test_kabsch_aligner_and_workbench_shell_contract():
    node_script = r"""
const fs = require('fs');
const vm = require('vm');
const path = require('path');

const code = fs.readFileSync(path.join(process.argv[1], 'static/js/mol_visualizer.js'), 'utf8');
const ctx = {
  document: { addEventListener() {}, querySelector() { return null; }, getElementById() { return null; } },
  console, Math, Array, Object, Map, Set, Number, String, RegExp, Date, JSON, Error,
  parseInt, parseFloat, isFinite, isNaN, setTimeout, clearTimeout, setInterval, clearInterval
};
ctx.window = ctx;
vm.runInNewContext(code, ctx);

const K = ctx.PhonosKabschAligner;
const W = ctx.PhonosVisualizerWorkbench;
if (!K || !W) throw new Error('Exports missing');

// 1. Kabsch 3D superposition on PDB & mmCIF
const pts = [
  [0.0, 0.0, 0.0], [3.8, 0.2, 0.1], [5.4, 3.4, 1.2], [2.5, 5.1, 3.1],
  [1.1, 2.2, 5.8], [4.6, 1.0, 7.2], [6.9, 4.1, 8.0], [4.0, 6.8, 9.9]
];
const a = 0.73, b = -0.42, g = 1.15;
const ca = Math.cos(a), sa = Math.sin(a), cb = Math.cos(b), sb = Math.sin(b), cg = Math.cos(g), sg = Math.sin(g);
const R = [
  [ca*cb, ca*sb*sg - sa*cg, ca*sb*cg + sa*sg],
  [sa*cb, sa*sb*sg + ca*cg, sa*sb*cg - ca*sg],
  [-sb,   cb*sg,            cb*cg]
];
const t = [24.5, -13.2, 41.8];
const moved = pts.map(([x,y,z]) => [
  R[0][0]*x + R[0][1]*y + R[0][2]*z + t[0],
  R[1][0]*x + R[1][1]*y + R[1][2]*z + t[1],
  R[2][0]*x + R[2][1]*y + R[2][2]*z + t[2]
]);
const fmtPdb = (coords) => coords.map((p, i) =>
  `ATOM  ${String(i+1).padStart(5)}  CA  ALA A${String(i+1).padStart(4)}    ${p[0].toFixed(3).padStart(8)}${p[1].toFixed(3).padStart(8)}${p[2].toFixed(3).padStart(8)}  1.00 85.00           C`
).join('\n');
const fmtCif = (coords) => [
  'data_test', 'loop_', '_atom_site.group_PDB', '_atom_site.id',
  '_atom_site.auth_atom_id', '_atom_site.auth_comp_id', '_atom_site.auth_asym_id',
  '_atom_site.auth_seq_id', '_atom_site.Cartn_x', '_atom_site.Cartn_y', '_atom_site.Cartn_z'
].concat(coords.map((p, i) => `ATOM ${i+1} CA ALA A ${i+1} ${p[0].toFixed(3)} ${p[1].toFixed(3)} ${p[2].toFixed(3)}`)).join('\n');

const pdbRes = K.alignTexts(fmtPdb(pts), fmtPdb(moved));
const cifRes = K.alignTexts(fmtCif(pts), fmtCif(moved));

// 2. Shell HTML contains every legacy & new contract ID
const html = W._buildShellHTML({ renderMolVisAppearanceControls: () => '<div id="mol-vis-color-scheme"></div>' }, [{ id: 1, name: 'Demo' }], 385);
const requiredIds = [
  'mv-workbench', 'mol-vis-viewport', 'mol-vis-viewport-2', 'mol-vis-main',
  'mol-vis-sidebar', 'mol-vis-resize-handle', 'mol-vis-scene-tree',
  'mol-vis-appearance-body', 'mol-vis-seq-body', 'mol-vis-diagram-split',
  'mol-vis-diagram-host', 'mol-vis-interaction-diagram', 'mol-vis-project-select',
  'mol-vis-job-select', 'mol-vis-file-select', 'mol-vis-upload-select',
  'mol-vis-ligand-select', 'mol-vis-ligand-list', 'mol-vis-structure-ligands',
  'ramachandranCanvas', 'contactMapCanvas', 'heatstripCanvas',
  'ramachandranOverlay', 'contactMapOverlay', 'heatstripOverlay',
  'mv-plots-split', 'mv-plots-3d-sync', 'mv-heatstrip-paint-3d',
  'mv-run-deep-btn', 'mv-legend-hud', 'mv-telemetry-bar', 'mv-model-bar'
];
const missingIds = requiredIds.filter((id) => !html.includes(`id="${id}"`));

console.log(JSON.stringify({
  pdbRmsd: pdbRes.rmsd,
  cifRmsd: cifRes.rmsd,
  det: K.det3(pdbRes.R),
  pairs: pdbRes.pairs,
  missingIds
}));
"""
    proc = subprocess.run(
        ['node', '-e', node_script, ROOT],
        capture_output=True,
        text=True,
        check=True,
    )
    res = json.loads(proc.stdout.strip())
    assert res['pairs'] == 8
    assert res['pdbRmsd'] < 1e-3
    assert res['cifRmsd'] < 1e-3
    assert abs(res['det'] - 1.0) < 1e-5
    assert res['missingIds'] == [], f"Missing contract DOM IDs: {res['missingIds']}"


@pytest.mark.skipif(shutil.which('node') is None, reason='node executable not available')
def test_experimental_xray_bfactor_not_treated_as_plddt():
    node_script = r"""
const fs = require('fs');
const vm = require('vm');
const path = require('path');

const code = fs.readFileSync(path.join(process.argv[1], 'static/js/phonos_viewer.js'), 'utf8');
const ctx = {
  window: {}, document: { createElement() { return {}; }, addEventListener() {} },
  navigator: {}, localStorage: { getItem() { return null; }, setItem() {} },
  console, Math, Array, Object, Map, Set, Number, String, RegExp, Date, JSON, Error,
  parseInt, parseFloat, isFinite, isNaN, setTimeout, clearTimeout
};
ctx.window = ctx;
vm.runInNewContext(code, ctx);

const PV = ctx.PhonosViewer;
const xrayPdb = [
  'EXPDTA    X-RAY DIFFRACTION',
  'REMARK   2 RESOLUTION.    2.10 ANGSTROMS.',
  'ATOM      1  CA  SER A 305      10.000  10.000  10.000  1.00 90.00           C',
  'ATOM      2  CA  LEU A 306      13.800  10.000  10.000  1.00 35.00           C',
  'ATOM      3  CA  ALA A 307      17.600  10.000  10.000  1.00 42.00           C'
].join('\n');

const afPdb = [
  'ATOM      1  CA  SER A   1      10.000  10.000  10.000  1.00 95.40           C',
  'ATOM      2  CA  LEU A   2      13.800  10.000  10.000  1.00 72.10           C',
  'ATOM      3  CA  ALA A   3      17.600  10.000  10.000  1.00 45.20           C'
].join('\n');

const xrayConf = PV.parseConfidence(xrayPdb, 'pdb');
const afConf = PV.parseConfidence(afPdb, 'pdb');
console.log(JSON.stringify({
  xrayHasScores: xrayConf.hasScores,
  xrayRawB0: xrayConf.scores[0].rawB,
  afHasScores: afConf.hasScores,
  afScore0: afConf.scores[0].score
}));
"""
    proc = subprocess.run(
        ['node', '-e', node_script, ROOT],
        capture_output=True,
        text=True,
        check=True,
    )
    res = json.loads(proc.stdout.strip())
    assert res['xrayHasScores'] is False, 'X-ray crystal B-factors must NOT be marked as pLDDT confidence'
    assert res['xrayRawB0'] == 90.0
    assert res['afHasScores'] is True, 'Predicted model pLDDT scores must be recognized'
    assert res['afScore0'] == 95.4


def test_ligand_diagram_css_does_not_override_theme_svg_fills():
    css = _read('static/css/ligand_diagram.css')
    # Ensure dark-mode CSS rules do not override Maestro light SVG presentation fills
    assert '.lid-atom-bg {\n    fill:' not in css
    assert '.lid-residue-name {\n    font-size: 11px;\n    font-weight: 700;\n    fill:' not in css
    assert '.lid-toolbar-btn.active' in css
    assert '.lid-svg.has-hover-focus' in css


def test_ligand_diagram_kekulized_depiction_and_geometric_triple_bond():
    rdkit = pytest.importorskip('rdkit')
    from rdkit import Chem
    from rdkit.Chem import AllChem

    ld = _load_module('ligand_diagram_test', 'phonos_app/helpers/ligand_diagram.py')

    # 1. Aromatic benzene + terminal alkyne depicted with Kekule alternating bonds and triple bond
    mol = Chem.MolFromSmiles('C#Cc1ccccc1')
    AllChem.EmbedMolecule(mol, randomSeed=42)
    dep = ld._build_2d_depiction(mol)
    orders = [b['order'] for b in dep['bonds']]
    assert orders.count(3) == 1, f'Expected 1 triple bond, got {orders}'
    assert orders.count(2) == 3, f'Expected 3 Kekule double bonds in phenyl ring, got {orders}'
    assert any(b.get('kekulized') for b in dep['bonds'])
    assert len(dep['aromatic_rings']) == 1
    # Horizontal PCA orientation: span X >= span Y
    b = dep['bounds']
    assert (b['max_x'] - b['min_x']) >= (b['max_y'] - b['min_y'])

    # 2. Offline geometric perception recovers planar aromatic ring + linear triple bond
    # Build a single-bond-only copy retaining the 3D conformer
    rw = Chem.RWMol(mol)
    for bond in rw.GetBonds():
        bond.SetIsAromatic(False)
        bond.SetBondType(Chem.BondType.SINGLE)
    for atom in rw.GetAtoms():
        atom.SetIsAromatic(False)
    single_sdf = Chem.MolToMolBlock(rw.GetMol(), kekulize=False) + '$$$$\n'
    perceived_sdf, n_rings = ld.perceive_aromatic_rings(single_sdf)
    assert n_rings == 1
    pmol = Chem.MolFromMolBlock(perceived_sdf, sanitize=True, removeHs=False)
    assert pmol is not None
    assert sum(1 for bd in pmol.GetBonds() if bd.GetBondType() == Chem.BondType.TRIPLE) == 1
    assert sum(1 for bd in pmol.GetBonds() if bd.GetIsAromatic()) == 6


@pytest.mark.skipif(shutil.which('node') is None, reason='node executable not available')
def test_ligand_diagram_collision_solver_and_exports():
    node_script = r"""
const fs = require('fs');
const vm = require('vm');
const path = require('path');

const code = fs.readFileSync(path.join(process.argv[1], 'static/js/ligand_diagram.js'), 'utf8');
const ctx = {
  document: { createElementNS() { return { setAttribute() {}, appendChild() {}, querySelectorAll() { return []; } }; } },
  localStorage: { getItem() { return null; }, setItem() {}, removeItem() {} },
  console, Math, Array, Object, Number, String, RegExp, Date, JSON, Error,
  parseInt, parseFloat, isFinite, isNaN, setTimeout, clearTimeout
};
ctx.window = ctx;
vm.runInNewContext(code, ctx);

const LD = ctx.PhonosLigandDiagram;
if (!LD || !LD.THEMES || !LD.THEMES.maestro || !LD.THEMES.dark) throw new Error('Themes missing');
const inst = LD.create(null, { theme: 'maestro' });

// Verify collision solver separates overlapping pills and pushes off atom obstacles
const pills = [
  { x: 0, y: 0, anchorX: 0, anchorY: 0, w: 30, h: 13 },
  { x: 1, y: 1, anchorX: 1, anchorY: 1, w: 30, h: 13 }
];
const obstacles = [{ x: 0, y: 0, r: 16 }];
inst._resolveLabelCollisions(pills, obstacles);
const distBetween = Math.hypot(pills[1].x - pills[0].x, pills[1].y - pills[0].y);
const dist0 = Math.hypot(pills[0].x, pills[0].y);
const dist1 = Math.hypot(pills[1].x, pills[1].y);
console.log(JSON.stringify({ distBetween, dist0, dist1 }));
"""
    proc = subprocess.run(
        ['node', '-e', node_script, ROOT],
        capture_output=True,
        text=True,
        check=True,
    )
    res = json.loads(proc.stdout.strip())
    assert res['distBetween'] >= 13.0, f"Overlapping pills not separated: {res}"
    assert max(res['dist0'], res['dist1']) >= 12.0, f"Pills stayed on top of atom obstacle: {res}"
