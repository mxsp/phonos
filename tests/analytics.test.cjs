// Run from the repository root with node --test tests/analytics.test.cjs
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const {delimited, sequences, segments, components, summarize, molecular} = require('../static/js/analytics.js');

test('CSV preserves quoted data and rejects ambiguous rows', () => {
    assert.deepEqual(delimited('a,b\n"one, two","a""b"\n"two\nlines",3\n', ','), [
        {a:'one, two', b:'a"b'}, {a:'two\nlines', b:'3'}
    ]);
    assert.throws(() => delimited('a,a\n1,2', ','));
    assert.throws(() => delimited('a,b\n1', ','));
    assert.equal(delimited('x\ty\n1\t2', '\t')[0].y, '2');
});

test('sample statistics handle empty and constant series', () => {
    assert.equal(summarize([]).mean, null);
    assert.equal(summarize([1]).sd, null);
    assert.equal(summarize([1,1]).sd, 0);
    assert.deepEqual(summarize([1,2,3]), {n:3, mean:2, sd:1, min:1, max:3});
});

test('FASTA windows respect record boundaries, overlap and partial tails', () => {
    const rows = segments(sequences('>first\nACGTAC\n>second\nMFL-'), 4, 3, 'Auto');
    assert.deepEqual(rows.map(r => [r.Start,r.End,r.Sequence]), [[1,4,'ACGT'],[4,6,'TAC'],[1,4,'MFL-']]);
    assert.equal(rows[0]['GC %'], 50);
    assert.equal(rows[2]['Hydrophobic %'], 75);
    assert.equal(rows[2].Gaps, 1);
    assert.throws(() => sequences('>empty\n'));
});

test('image segmentation separates diagonals, drops specks and ignores transparent pixels', () => {
    const gray = [150, 200, 0, 0, -1, 200];
    const {rows, labels} = components(gray,3,150,false,2);
    assert.deepEqual(rows,[{Region:1,Area:2,Mean:175,X:0.5,Y:0}]);
    assert.deepEqual([...labels],[1,1,0,0,0,0]);
    assert.equal(components(gray,3,0,true,1).rows.length,2);
});

test('visualizer and analytics agree on PDB and mmCIF residues and SDF records', () => {
    const source = fs.readFileSync(require.resolve('../static/js/app.js'),'utf8');
    const context = {window:{}, localStorage:{getItem:()=>null}};
    vm.runInNewContext(source.slice(source.indexOf('const Views = {'),source.indexOf('// Main Application\nconst App =')),context);
    const views = context.window.Views;
    const pdb = 'ATOM      1  CA  ALA A   1      11.104  13.207  10.321  1.00 20.00           C';
    const fields = 'group_PDB id type_symbol label_atom_id label_comp_id label_asym_id label_seq_id Cartn_x Cartn_y Cartn_z B_iso_or_equiv';
    const cif = 'data_x\nloop_\n'+fields.split(' ').map(k=>'_atom_site.'+k+'\n').join('')+
        'ATOM 1 C CA ALA A 1 11.104 13.207 10.321 20.0\n#';
    for (const [file, text] of [['one.pdb',pdb],['one.cif',cif]]) {
        const {Residues,Atoms} = molecular(text,file,views);
        assert.equal(Residues[0].Residue,'ALA');
        assert.equal(Residues[0]['B factor'],20);
        assert.equal(Atoms[0].x,11.104);
    }
    const sdf='test\nPhonos\n\n  1  0  0  0  0  0  0  0  0  0999 V2000\n    1.1234    2.1234    3.1234 C   0  0  0  0  0  0\nM  END\n> <Weight>\n12\n\n$$$$\n';
    const {Molecules,Atoms} = molecular(sdf.repeat(2),'two.sdf',views);
    assert.equal(Molecules[1]['SD Weight'],'12');
    assert.equal(Atoms[1].resi,2);
});


const sheet = require('../static/js/worksheet.js');

test('worksheet formulas recalculate forward references, nested expressions and ranges', () => {
    const rows = [
        ['=SUM(B1:C2)', '10', '=B1*2', '=AVERAGE(B1:B2)'],
        ['=MEDIAN(B1:C2)', '4', 'text', '=(B1-B2)/2+1'],
        ['=COUNT(B1:C2)', '=MIN(B1:C2)', '=MAX(B1:C2)', '=SUM(A1,A2,-1)']
    ];
    assert.deepEqual(sheet.calculate(rows), [[34,10,20,7],[10,4,'text',4],[3,4,20,43]]);
    rows[0][1]='2';
    assert.equal(sheet.calculate(rows)[0][0],10);
    assert.equal(sheet.column(26),'AA');
});

test('formula errors propagate, invalid syntax is inert and oversized ranges are bounded', () => {
    assert.deepEqual(sheet.calculate([
        ['=B1','=A1','=A1+1','=1/0'],
        ['=SUM(A2:Z9)','=1+','=process.exit(1)','=SUM(A1:A5)'],
        ['=A5','=VAR.S(2)','=1E999','=SUM(B3:C3)']
    ]),[
        ['#CYCLE!','#CYCLE!','#CYCLE!','#DIV/0!'],
        ['#CYCLE!','#ERROR!','#ERROR!','#CYCLE!'],
        ['#REF!','#DIV/0!','#ERROR!','#DIV/0!']
    ]);
    assert.equal(sheet.calculate([['=SUM(B1:B999999999)']])[0][0],'#REF!');
});

test('copying measurements preserves source text and sheet edits can be undone', () => {
    const original=[{a:'=1+1', b:17}];
    const book=sheet.create(['a','b'],original);
    assert.equal(sheet.calculate(book.raw)[0][0],'=1+1');
    sheet.edit(book,[['3','5'],['4','=A2+B1']]);
    assert.equal(sheet.calculate(book.raw)[1][1],9);
    sheet.history(book,'undo');
    assert.equal(sheet.calculate(book.raw)[0][1],17);
    sheet.history(book,'redo');
    assert.equal(sheet.calculate(book.raw)[1][1],9);
    assert.deepEqual(original,[{a:'=1+1',b:17}]);
    assert.throws(()=>sheet.edit(book,[['1']],10000,0));
});

test('statistics use inclusive quartiles, sample variance and paired linear fits', () => {
    const s=sheet.statistics([4,1,3,2]);
    assert.equal(s.Median,2.5);
    assert.equal(s.Q1,1.75);
    assert.equal(s.Q3,3.25);
    assert.equal(s['Sample variance'],5/3);
    const fit=sheet.regression([[2,1],[4,5],[6,9]]);
    assert.equal(fit.Slope,2);
    assert.equal(fit.Intercept,-3);
    assert.ok(Math.abs(fit['Pearson r']-1)<1e-12);
    assert.equal(sheet.regression([[1,1],[1,2]]).Slope,null);
    assert.equal(sheet.regression([])['R²'],null);
    assert.deepEqual(sheet.calculate([['1','=STDEV.S(A1:A3)'],['3','=VAR.S(A1:A3)'],['5','']]),
        [[1,2],[3,4],[5,'']]);
});

test('dashboard loads worksheet calculations before the analytics view', () => {
    const html = fs.readFileSync(require.resolve('../templates/dashboard.html'), 'utf8');
    const worksheet = html.indexOf('js/worksheet.js');
    assert.ok(worksheet >= 0 && worksheet < html.indexOf('js/analytics.js'));
    assert.match(html, /data-view="analytics"/);
    for (const locale of ['de','en']) {
        const labels = require('../static/locales/'+locale+'.json');
        assert.ok(labels.nav.dataAnalytics);
    }
});
