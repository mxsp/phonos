// Run from the repository root with: node --test tests/dynamic_ui.test.cjs
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const {
    clampZoom,
    reorderWidgetIds,
    computeBoxZoomRange,
    serializeLayout,
    parseLayout,
} = require('../static/js/dynamic-ui.js');

test('clampZoom bounds zoom levels and rejects non-finite input', () => {
    assert.equal(clampZoom(1), 1);
    assert.equal(clampZoom(0.2), 0.75);
    assert.equal(clampZoom(5), 2.25);
    assert.equal(clampZoom(NaN), 1);
    assert.equal(clampZoom(1.3333), 1.33);
});

test('reorderWidgetIds moves widgets cleanly before or after targets', () => {
    assert.deepEqual(
        reorderWidgetIds(['copilot', 'activity', 'trends', 'results'], 'results', 'copilot', 'before'),
        ['results', 'copilot', 'activity', 'trends']
    );
    assert.deepEqual(
        reorderWidgetIds(['copilot', 'activity', 'trends', 'results'], 'copilot', 'trends', 'after'),
        ['activity', 'trends', 'copilot', 'results']
    );
    assert.deepEqual(
        reorderWidgetIds(['a', 'b'], 'a', 'a', 'before'),
        ['a', 'b']
    );
});

test('computeBoxZoomRange maps pixel marquee to data range and ignores tiny clicks', () => {
    assert.equal(computeBoxZoomRange(100, 103, 0, 400, 0, 100), null);
    const range = computeBoxZoomRange(100, 300, 0, 400, 10, 50);
    assert.deepEqual(range, { min: 20, max: 40 });
    const reversed = computeBoxZoomRange(300, 100, 0, 400, 10, 50);
    assert.deepEqual(reversed, { min: 20, max: 40 });
});

test('layout serialization round-trips valid zones and ignores malformed input', () => {
    const raw = serializeLayout({ top: ['shortcuts', 'kpis'], main: ['activity', 'trends'], rail: ['projects'] });
    assert.deepEqual(parseLayout(raw), {
        top: ['shortcuts', 'kpis'],
        main: ['activity', 'trends'],
        rail: ['projects'],
    });
    assert.equal(parseLayout('not-json'), null);
    assert.equal(parseLayout('{}'), null);
});

test('dashboard and analytics templates load dynamic-ui assets in order', () => {
    for (const tpl of ['../templates/dashboard.html', '../templates/analytics.html']) {
        const html = fs.readFileSync(require.resolve(tpl), 'utf8');
        const brutalist = html.indexOf('css/brutalist.css');
        const dynamicCss = html.indexOf('css/dynamic-ui.css');
        assert.ok(brutalist >= 0 && dynamicCss > brutalist, `${tpl} loads dynamic-ui.css after brutalist.css`);
        assert.ok(html.includes('js/dynamic-ui.js'), `${tpl} loads dynamic-ui.js`);
    }
});
