const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const src = fs.readFileSync(require.resolve('../static/js/app.js'), 'utf8');
function section(start, end) {
    const i = src.indexOf(start);
    const j = src.indexOf(end, i);
    assert.ok(i >= 0 && j > i);
    return src.slice(i, j);
}
function setup(fetch) {
    const Views = {current: 'files', _loadSeq: 1, _fileManagerState: {currentPath: ['42']},
        load() { this.refreshed = true; }};
    const API = {get: fetch, invalidateCache() {}};
    const App = Function('fetch','Views','API','window','Toast','setTimeout', `
        const App = {
            ${section('MAX_UPLOAD_FILES: 20,','async _handleProjectDrop')}
            ${section('async submitJobForProject(', 'selectModelCard(cardElement, projectId) {')}
            ${section('parseFASTA(text) {','addOptimisticJob(optimisticJobData) {')}
        };
        return App;
    `)(fetch, Views, API, {}, {info(){},success(){},error(){}}, callback=>callback());
    return {App, Views};
}
const file = name => new File(['text'],name);
test('keep failures in selection order and refresh successful uploads',async()=>{
    const {App, Views} = setup(async (_,opts)=>{
        const form=opts.body;
        assert.equal(form.get('project_id'),'42');
        if(form.get('file').name==='login.txt') return new Response('<html>login</html>');
        if(form.get('file').name==='bad.txt') return Response.json({status:'error',message:'bad'});
        return Response.json({status:'success'},{status:201});
    });
    const files=['login.txt','ok.txt','bad.txt'].map(file);
    const result=await App.uploadFilesToProject(42,files,{view:'files'});
    assert.equal(result.uploaded,1);
    assert.deepEqual(result.failedFiles,[files[0],files[2]]);
    assert.equal(Views.refreshed,true);
    assert.deepEqual(Views._fmRestorePath,['42']);
});
test('a conflict after a gateway timeout is not proof of success',async()=>{
    let n=0;
    const {App}=setup(async()=>new Response('',{status:++n===1?504:409}));
    const result=await App.uploadFilesToProject(42,[file('existing.txt')]);
    assert.equal(n,2);
    assert.equal(result.uploaded,0);
    assert.match(result.errors[0],/409/);
});
test('navigation during an upload does not reopen the file manager',async()=>{
    const {App,Views}=setup(async()=>{Views._loadSeq++;return Response.json({status:'success'})});
    await App.uploadFilesToProject(42,[file('abc.txt')],{view:'files'});
    assert.equal(Views.refreshed,undefined);
});
test('clearing a project invalidates pending form requests',async()=>{
    const {App}=setup(async()=>[]);
    const card={isConnected:true};
    const pending=App.submitJobForProject('42',card);
    await App.submitJobForProject('',card);
    await pending;
    assert.match(card.innerHTML,/Select a project/);
});
test('single record preview agrees with the first record and keeps headers separate',()=>{
    const {App}=setup();
    const text='\ufeff> first note\rabc\r;comment\r> second\rdef';
    const records=App.parseMultiFASTA(text);
    assert.deepEqual(records.map(x=>x.name),['first','second']);
    assert.deepEqual(App.parseFASTA(text),records[0]);
});

let JSDOM;
try { ({JSDOM} = require('jsdom')); } catch { /* Optional DOM harness */ }
for (const project of [false, true]) {
    test((project ? 'project' : 'file manager') + ' retains only failed files on retry',
        {skip: !JSDOM}, async () => {
        const {window} = new JSDOM('<body></body>');
        const document = window.document;
        const method = project ? 'async uploadToProject(' : 'async uploadFiles(preFiles';
        const start = src.indexOf(method);
        const body = src.slice(start,src.indexOf('\n    },',start)+6);
        const Modal = {open(options){document.body.innerHTML = options.content; this.confirm = options.onConfirm;}};
        const {App,Views}=setup(async()=>Response.json({status:'success'}));
        const calls=[];
        App.uploadFilesToProject = async (id, files) => {
            calls.push(files.map(f=>f.name));
            return {failedFiles: calls.length===1 ? [files[1]] : []};
        };
        App.formatBytes=String;
        const dialog=Function('App','document','Modal','Views','API','escapeHtml','setTimeout','Toast',
            'return ({'+body+'})')(App,document,Modal,Views,{get:async()=>[{id:42,name:'Demo'}]},String,fn=>fn(),{error(){}});
        if(project) await dialog.uploadToProject(42);
        else await dialog.uploadFiles();
        assert.equal(await Modal.confirm(),false);
        const input=document.querySelector('input[type=file]');
        Object.defineProperty(input,'files',{value:[file('one.txt'),file('two.txt')]});
        input.dispatchEvent(new window.Event('change'));
        const pending=Modal.confirm();
        assert.equal(await Modal.confirm(),false);
        assert.equal(await pending,false);
        assert.doesNotMatch(document.body.textContent,/one\.txt/);
        assert.match(document.body.textContent,/two\.txt/);
        assert.equal(await Modal.confirm(),true);
        assert.deepEqual(calls,[['one.txt','two.txt'],['two.txt']]);
        window.close();
    });
}
