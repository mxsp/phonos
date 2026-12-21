const assert = require('node:assert/strict');
const test = require('node:test');
global.window = global;
global.document = {addEventListener() {}};
require('../static/js/phonos_viewer.js');

// Use the real queue and scene lookup with a small asynchronous Mol* adapter.
function fixture(count = 1) {
    const entries = Array.from({length:count}, (_,i) => ({
        id:'file'+i, isPrimary:i===0, structureRef:'ref'+i
    }));
    const structures = entries.map(e => ({cell:{transform:{ref:e.structureRef}, reps:[]}}));
    const plugin = {
        managers:{structure:{hierarchy:{current:{structures}}, component:{
            async clear([s]) { s.cell.reps.length = 0; }
        }}},
        builders:{structure:{
            async tryCreateComponentStatic(cell, kind) { return kind==='polymer' ? cell : null; },
            representation:{async addRepresentation(cell, rep) { cell.reps.push(rep); return rep; }}
        }},
        async dataTransaction(fn) { await fn(); }
    };
    const scores = [{chain:'A',resi:1,score:91,rawB:50,resn:'ASP'}];
    const viewer = Object.assign(Object.create(PhonosViewer.prototype), {
        _initialized:true, _sceneEntries:entries, _fireLoaded() {},
        confidenceData:{scores,byChain:{A:scores}},
        instance:{plugin,visual:{async select() { viewer.paints++; }}}, paints:0,
        async _updateRepTransform(rep, mutate) { rep.edited = mutate({}); }
    });
    const types = (i=0) => structures[i].cell.reps.map(r=>r.type);
    const apply = (type, scheme='chainid') => viewer.setDisplayLayers([{type,on:true}],null,scheme);
    return {viewer,entries,types,apply};
}

for (const scheme of ['plddt','charge','bfactor']) {
    test(scheme+' does not block the next style', {timeout:1500}, async () => {
        const {apply,types,viewer} = fixture();
        await apply('cartoon',scheme);
        assert.equal(viewer.paints,1);
        await apply('line');
        assert.deepEqual(types(),['line']);
    });
}

test('rapid replacements are scoped to the file selected at submission', async () => {
    const {apply,viewer,types} = fixture(2);
    const old = apply('surface');
    const latest = apply('backbone');
    viewer.setActiveEntry('file1');
    const other = apply('spacefill');
    assert.deepEqual(await Promise.all([old,latest,other]),[false,true,true]);
    assert.deepEqual(types(),['backbone']);
    assert.deepEqual(types(1),['spacefill']);
    await viewer.setDisplayLayers([],null,'chainid');
    assert.deepEqual(types(1),[]);
    assert.deepEqual(types(),['backbone']);
});

test('unedited files cannot borrow refs and edits survive overpaint restoration', async () => {
    const {viewer,apply,entries,types} = fixture(2);
    await apply('cartoon');
    viewer.setActiveEntry('file1');
    assert.equal(viewer.hasDisplayLayer('cartoon'),false);
    await apply('line');
    const edit = viewer.updateDisplayLayerOpacity('line',0.35);
    viewer.setActiveEntry('file0');
    await edit;
    await apply('cartoon','charge');
    assert.deepEqual(types(1),['line']);
    assert.equal(entries[1]._layerReps.line.typeParams.alpha,0.35);
    assert.equal(entries[0]._layerReps.cartoon.typeParams.alpha,1);
});

test('a removed target never falls back to the remaining file', async () => {
    const {apply,viewer,entries,types} = fixture(2);
    viewer.setActiveEntry('file1');
    const pending = apply('surface');
    entries.pop();
    assert.equal(await pending,false);
    assert.deepEqual(types(),[]);
});
