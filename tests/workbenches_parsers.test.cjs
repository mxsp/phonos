// Run from the repository root with: node --test tests/workbenches_parsers.test.cjs
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const P = require('../static/js/workbenches_parsers.js');

test('TIFF/OME-TIFF header parser extracts dimensions, channels and pixel calibration', () => {
    const xml = '<OME><Pixels PhysicalSizeX="0.25"><Channel Name="DAPI"/><Channel Name="GFP"/></Pixels></OME>\0';
    const xmlBytes = Buffer.from(xml, 'utf8');
    // Minimal little-endian TIFF with 3 IFD entries: Width(256), Height(257), ImageDescription(270)
    const ifdOffset = 8;
    const descOffset = ifdOffset + 2 + 3 * 12 + 4;
    const buf = Buffer.alloc(descOffset + xmlBytes.length);
    buf.write('II', 0, 'ascii');
    buf.writeUInt16LE(42, 2);
    buf.writeUInt32LE(ifdOffset, 4);
    buf.writeUInt16LE(3, ifdOffset);
    // Tag 256 (ImageWidth = 512)
    buf.writeUInt16LE(256, ifdOffset + 2); buf.writeUInt16LE(4, ifdOffset + 4); buf.writeUInt32LE(1, ifdOffset + 6); buf.writeUInt32LE(512, ifdOffset + 10);
    // Tag 257 (ImageLength = 384)
    buf.writeUInt16LE(257, ifdOffset + 14); buf.writeUInt16LE(4, ifdOffset + 16); buf.writeUInt32LE(1, ifdOffset + 18); buf.writeUInt32LE(384, ifdOffset + 22);
    // Tag 270 (ImageDescription = xml)
    buf.writeUInt16LE(270, ifdOffset + 26); buf.writeUInt16LE(2, ifdOffset + 28); buf.writeUInt32LE(xmlBytes.length, ifdOffset + 30); buf.writeUInt32LE(descOffset, ifdOffset + 34);
    xmlBytes.copy(buf, descOffset);

    const meta = P.parseTiffMeta(new Uint8Array(buf));
    assert.equal(meta.width, 512);
    assert.equal(meta.height, 384);
    assert.equal(meta.isOme, true);
    assert.equal(meta.umPerPx, 0.25);
    assert.deepEqual(meta.channels, ['DAPI', 'GFP']);
});

test('BED, VCF and GFF parsers extract genomic intervals and variants', () => {
    const beds = P.parseBed('chr1\t100\t250\tGENE1\t900\t+\n');
    assert.equal(beds.length, 1);
    assert.equal(beds[0].name, 'GENE1');
    const vcfs = P.parseVcf('#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\nchr17\t7673802\trs1\tC\tT\t99\tPASS\tIMPACT=HIGH\n');
    assert.equal(vcfs.length, 1);
    assert.equal(vcfs[0].impact, 'HIGH');
    const gffs = P.parseGff('chr1\tref\texon\t10\t90\t.\t+\t.\tID=ex1;Name=TP53_ex1\n');
    assert.equal(gffs[0].name, 'TP53_ex1');
});

test('Transcriptomics differential expression computes log2FC and significant p-values', () => {
    const de = P.computeDifferentialExpression(
        [{ gene: 'IFIT1', c1: 10, c2: 12, c3: 11, t1: 120, t2: 125, t3: 118 }],
        ['c1', 'c2', 'c3'],
        ['t1', 't2', 't3'],
        'gene'
    );
    assert.equal(de.length, 1);
    assert.ok(de[0].log2FC > 3);
    assert.ok(de[0].pvalue < 0.01);
});

test('Proteomics MGF and Metabolomics chromatogram peak detection work accurately', () => {
    const mgf = P.parseMgf('BEGIN IONS\nPEPMASS=500.25 2+\n147.11 42 y1+\n461.27 100 y4+\nEND IONS');
    assert.equal(mgf.peaks.length, 2);
    assert.equal(mgf.peaks[1].ion, 'y4+');

    const pts = [
        { rt: 1.0, intensity: 10 }, { rt: 2.0, intensity: 50 }, { rt: 3.0, intensity: 200, compound: 'Citrate' },
        { rt: 4.0, intensity: 40 }, { rt: 5.0, intensity: 10 },
    ];
    const peaks = P.detectChromatogramPeaks(pts, 0.2);
    assert.equal(peaks.length, 1);
    assert.equal(peaks[0].compound, 'Citrate');
    assert.ok(peaks[0].area > 0);
});

test('Binary FCS 3.1 parser and population gate evaluation accurately count events', () => {
    const textSeg = '/$PAR/2/$TOT/2/$DATATYPE/F/$BYTEORD/1,2,3,4/$P1N/FSC-A/$P2N/SSC-A/';
    const textStart = 58;
    const textEnd = textStart + textSeg.length - 1;
    const dataStart = textEnd + 1;
    const dataEnd = dataStart + 2 * 2 * 4 - 1;
    const buf = Buffer.alloc(dataEnd + 1);
    const pad8 = (n) => String(n).padStart(8, ' ');
    buf.write(`FCS3.1    ${pad8(textStart)}${pad8(textEnd)}${pad8(dataStart)}${pad8(dataEnd)}${pad8(0)}${pad8(0)}`, 0, 'ascii');
    buf.write(textSeg, textStart, 'ascii');
    buf.writeFloatLE(100, dataStart); buf.writeFloatLE(200, dataStart + 4);
    buf.writeFloatLE(600, dataStart + 8); buf.writeFloatLE(700, dataStart + 12);

    const parsed = P.parseFcs(new Uint8Array(buf));
    assert.deepEqual(parsed.channels, ['FSC-A', 'SSC-A']);
    assert.equal(parsed.events.length, 2);
    const gate = P.evaluateGate(parsed.events, 'FSC-A', 'SSC-A', { xMin: 500, xMax: 800, yMin: 500, yMax: 800 });
    assert.equal(gate.count, 1);
    assert.equal(gate.pct, 50);
});

test('Ecology GeoJSON/biodiversity and Chemistry graph properties calculate accurately', () => {
    const rows = P.parseGeoJson({
        type: 'FeatureCollection',
        features: [
            { type: 'Feature', geometry: { type: 'Point', coordinates: [11.1, 47.4] }, properties: { species: 'A', count: 10 } },
            { type: 'Feature', geometry: { type: 'Point', coordinates: [11.2, 47.5] }, properties: { species: 'B', count: 10 } },
        ],
    });
    const bio = P.computeBiodiversity(rows);
    assert.equal(bio.richness, 2);
    assert.equal(bio.simpson, 0.5);

    const props = P.estimateGraphProperties([{ id: 1, el: 'C' }, { id: 2, el: 'O' }], [{ a: 1, b: 2, order: 1 }]);
    assert.equal(props.formula, 'CH4O');
    assert.equal(props.lipinski_pass, true);
});

test('dashboard loads Phase 4 workbenches and Phase 5 intelligence scripts and nav links', () => {
    const html = fs.readFileSync(require.resolve('../templates/dashboard.html'), 'utf8');
    assert.ok(html.includes('js/workbenches_parsers.js'));
    assert.ok(html.includes('js/workbenches.js'));
    assert.ok(html.includes('js/intelligence.js'));
    assert.match(html, /data-view="workbenches"/);
    assert.match(html, /data-view="intelligence"/);
});
