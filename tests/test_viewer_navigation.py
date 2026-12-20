"""Exercise the browser viewer APIs with small in-memory camera and canvas doubles."""

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.skipif(not shutil.which("node"), reason="Node.js unavailable")


def run_node(body):
    script = """
        const assert = require('node:assert/strict');
        global.window = global;
        global.document = {addEventListener() {}};
        require('./static/js/mol_visualizer.js');
        require('./static/js/phonos_viewer.js');
        const proto = PhonosViewer.prototype;
        const workbench = PhonosVisualizerWorkbench;
        (async () => {
    """ + body + """
        })().catch(error => { console.error(error); process.exitCode = 1; });
    """
    subprocess.run(["node", "-e", script], cwd=ROOT, timeout=15, check=True)


def test_compare_handles_pan_scale_exact_mode_and_inactive_views():
    run_node("""
        function view(center, radius) {
            return {
                _hasLoadedStructure: true,
                instance: {plugin: {canvas3d: {boundingSphere: {center, radius}}}},
                getCameraSnapshot() {return this.snap},
                setCameraSnapshot(snap) {this.snap = snap},
                getCameraMode() {return this.mode},
                setCameraMode(mode) {this.mode = mode}
            };
        }
        const left = view([1, 2, 3], 10);
        const right = view([76, 2, 3], 20);
        left.snap = {position: [2, 2, 23], target: [2, 2, 3], up: [0, 1, 0],
                     radius: 8, radiusMax: 10, mode: 'orthographic'};
        Object.assign(workbench, {
            _views: {molecularVisualizerState: {viewer: left}},
            _splitViewer: right, _splitCompareOn: true, _splitLinked: true,
            _cameraSide: 'left', _exactLink: false
        });
        workbench._syncCamera('left');
        assert.deepEqual(right.snap.position, [78, 2, 43]);
        assert.deepEqual(right.snap.target, [78, 2, 3]);
        assert.equal(right.snap.radius, 16);
        assert.equal(right.snap.radiusMax, 20);
        assert.equal(right.mode, 'orthographic');
        workbench._exactLink = true;
        workbench._syncCamera('left');
        assert.deepEqual(right.snap, left.snap);
        right.snap = null;
        workbench._splitLinked = false;
        workbench._syncCamera('left');
        assert.equal(right.snap, null);
        workbench._splitLinked = true;
        right._hasLoadedStructure = false;
        workbench._syncCamera('left');
        assert.equal(right.snap, null);
        right._hasLoadedStructure = true;
        workbench._cameraSide = 'right';
        workbench._syncCamera('left');
        assert.equal(right.snap, null);
    """)


def test_isometric_keeps_focus_distance_and_orthogonal_up():
    run_node("""
        const target = [-3, 5, 6];
        proto.setCameraOrientation.call({
            getCameraSnapshot: () => ({target, position: [-3, 5, 18]}),
            setCameraSnapshot: s => {
                const d = s.position.map((x, i) => x - target[i]);
                assert.deepEqual(s.target, target);
                assert.ok(Math.abs(Math.hypot(...d) - 12) < 1e-8);
                assert.ok(d.every(x => Math.abs(x - d[0]) < 1e-8));
                assert.ok(Math.abs(d.reduce((sum,x,i) => sum + x*s.up[i],0)) < 1e-8);
            }
        }, 'iso');
    """)


def test_quality_switch_recreates_valid_occlusion_buffers():
    run_node("""
        const canvas3d = {props: {postprocessing: {occlusion: {name: 'off'}}},
                          setProps(p) {this.props = p}};
        for (const preset of ['flat', 'standard', 'flat', 'cinematic', 'illustrative']) {
            assert.ok(proto._applyRenderQuality.call({
                _renderQuality: preset, instance: {plugin: {canvas3d}}
            }));
            const ao = canvas3d.props.postprocessing.occlusion;
            if (preset === 'flat') assert.equal(ao.name, 'off');
            else assert.ok(ao.params.resolutionScale > 0);
        }
    """)


def test_exports_are_bounded_serialized_and_restore_settings_after_failure():
    run_node("""
        const original = {transparent: false, resolution: {name: 'viewport'}};
        const values = {value: original, next(v) {this.value = v}};
        const helper = {behaviors: {values}, async getImageDataUri() {
            const start = values.value;
            await new Promise(resolve => setTimeout(resolve, 5));
            assert.equal(values.value, start);
            return [start.resolution.params.width, start.transparent];
        }};
        const viewer = Object.assign(Object.create(proto), {
            instance: {plugin: {helpers: {viewportScreenshot: helper},
                canvas3d: {webgl: {maxTextureSize: 4096}}}},
            getCanvas: () => ({width: 1200, height: 600}),
            _canvasDataUri: () => 'opaque'
        });
        assert.deepEqual(viewer.getImageSize(4), {width: 2048, height: 1024});
        const result = await Promise.all([
            viewer._renderImageDataUri({scale: 1, transparent: true}),
            viewer._renderImageDataUri({scale: 2})
        ]);
        assert.deepEqual(result, [[1200, true], [2048, false]]);
        assert.equal(values.value, original);
        helper.getImageDataUri = async () => {throw Error('capture failed')};
        assert.equal(await viewer._renderImageDataUri({transparent: true}), null);
        assert.equal(values.value, original);
        assert.equal(await viewer._renderImageDataUri({}), 'opaque');
    """)


def test_remove_only_one_copy_and_preserve_scene_on_failure():
    run_node("""
        const entries = [{id:'base', isPrimary:true}, {id:'one'}, {id:'two'}];
        const viewer = Object.assign(Object.create(proto), {
            _initialized:true, instance:{}, _activeEntryId:'two', _sceneEntries:entries,
            _appendedRaw:[{data:'same', entryId:'one'}, {data:'same', entryId:'two'}],
            _syncSceneStructureIndexes() {},
            _resolveMolstarStructure(id) {
                const entry = this.getSceneEntry(id);
                const hierarchy = {async remove() {
                    if (entry.id === 'one') throw Error('failed removal');
                }};
                return {entry, struct:{}, plugin:{managers:{structure:{hierarchy}}}};
            }
        });
        assert.equal(await viewer.removeStructure('one'), false);
        assert.equal(viewer.getSceneEntries().length,3);
        assert.equal(viewer.getActiveEntryId(),'two');
        assert.equal(await viewer.removeStructure('two'), true);
        assert.deepEqual(viewer._appendedRaw.map(i => i.entryId),['one']);
        assert.deepEqual(viewer.getSceneEntries().map(i => i.id),['base','one']);
        assert.equal(viewer.getActiveEntryId(),'base');
        assert.equal(await viewer.removeStructure('base'),false);
    """)


def test_late_bond_draw_is_cleared_in_order():
    run_node("""
        const removed = [];
        const viewer = Object.assign(Object.create(proto), {
            _initialized:true, instance:{}, _interactionBondRefs:[],
            _deleteStateRefs(refs) { removed.push(...refs); return true; }
        });
        viewer._queueVisualUpdate(async () => {
            await Promise.resolve();
            viewer._interactionBondRefs = ['late-contact'];
        }, false);
        await viewer.clearInteractionContacts3D();
        assert.deepEqual(removed, ['late-contact']);
        assert.deepEqual(viewer._interactionBondRefs, []);
    """)


def test_layer_rebuild_does_not_clear_deleted_refs_or_touch_other_files():
    run_node("""
        const entry = {id:'base',isPrimary:true};
        const calls = [];
        const plugin = {
            managers:{structure:{component:{async clear(){ calls.push('clear'); }}}},
            builders:{structure:{
                async tryCreateComponentStatic(){return {};},
                representation:{async addRepresentation(){ calls.push('add');return {ref:'new'}; }}
            }}
        };
        const viewer = Object.assign(Object.create(proto),{
            instance:{plugin,visual:{clearSelection(){calls.push('stale-clear');}}},
            _sceneEntries:[entry,{id:'overlay'}], supportsDisplayLayers:()=>true,
            _resolveMolstarStructure:()=>({entry,struct:{cell:{}},index:0}),
            _restoreOtherEntryAppearance(){calls.push('unrelated');return Promise.resolve();},
            _fireLoaded(){}
        });
        await viewer._applyDisplayLayers([{type:'cartoon',on:true}],null,'chainid','base');
        assert.deepEqual(calls,['clear','add']);
        assert.equal(entry._layerReps.cartoon.ref,'new');
    """)
