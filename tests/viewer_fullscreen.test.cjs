const assert = require('node:assert/strict');
const test = require('node:test');

global.window = global;
global.document = { addEventListener() {} };
require('../static/js/phonos_viewer.js');

function viewport() {
    const classes = new Set();
    return {
        classList: {
            contains: name => classes.has(name),
            remove: name => classes.delete(name),
            toggle(name) {
                if (classes.has(name)) classes.delete(name);
                else classes.add(name);
                return classes.has(name);
            }
        },
        addEventListener(name, handler) {
            assert.equal(name, 'fullscreenchange');
            this.changed = handler;
        }
    };
}

test('fullscreen remains reversible in an embedded browser', async () => {
    for (const mode of ['unavailable', 'denied', 'ignored']) {
        const element = viewport();
        const states = [];
        document.fullscreenEnabled = mode !== 'unavailable';
        element.requestFullscreen = async () => {
            if (mode === 'denied') throw new Error('Denied');
        };
        const toggle = PhonosViewer.bindFullscreen(element, active => states.push(active));
        await toggle();
        element.changed({ target: {} }); // Nested viewer event
        assert.equal(element.classList.contains('pfp-expanded'), true);
        await toggle();
        assert.equal(element.classList.contains('pfp-expanded'), false);
        assert.deepEqual(states, [true, false]);
    }
});

test('native exit clears fullscreen state and restores the original layout', async () => {
    const element = viewport();
    document.fullscreenEnabled = true;
    const change = target => {
        document.fullscreenElement = target;
        element.changed({ target: element });
    };
    element.requestFullscreen = async () => change(element);
    document.exitFullscreen = async () => change(null);
    let active;
    const toggle = PhonosViewer.bindFullscreen(element, value => { active = value; });
    await toggle();
    assert.equal(active, true);
    assert.equal(element.classList.contains('pfp-expanded'), false);
    await toggle();
    assert.equal(active, false);
    assert.equal(document.fullscreenElement, null);
});
