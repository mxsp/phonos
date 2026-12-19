"""Regression checks for asynchronous database drawer updates."""

import shutil
import subprocess
from pathlib import Path

import pytest


@pytest.mark.skipif(not shutil.which("node"), reason="Node.js unavailable")
def test_drawer_ignores_stale_data_and_waits_for_render():
    subprocess.run(
        ["node", "-e", """
        const assert = require('node:assert/strict');
        global.window = global;
        require('./static/js/databases.js');
        const db = DatabasesModule;
        const tick = () => new Promise(resolve => setImmediate(resolve));
        const pending = [];
        const rendered = [];
        global.API = { get: () => new Promise(resolve => pending.push(resolve)) };
        global.PhonosViewer = { create: () => ({
            destroy() {},
            loadData(data) {
                rendered.push(data);
                return new Promise(resolve => pending.push(resolve));
            },
        }) };
        const controls = {style: {display: 'none'}};
        let canvas;
        global.document = {
            getElementById(id) {
                if (id === 'db-viewer-canvas') return canvas;
                if (id === 'db-viewer-controls') return controls;
                return {style: {}, appendChild() {}};
            },
            createElement() { return {}; },
            querySelector() { return null; },
        };
        function open(id) {
            canvas = {isConnected: true, setAttribute() {}};
            return db.loadViewer(id, 'pdb');
        }
        (async () => {
            const first = open('first');
            db.destroyViewer();
            const second = open('second');
            pending.shift()({status: 'success', content: 'old'});
            await first;
            assert.deepEqual(rendered, []);
            pending.shift()({status: 'success', content: 'new'});
            await tick();
            assert.deepEqual(rendered, ['new']);
            assert.equal(controls.style.display, 'none');
            pending.shift()();
            await second;
            assert.equal(controls.style.display, 'flex');
        })().catch(error => { console.error(error); process.exitCode = 1; });
        """],
        cwd=Path(__file__).resolve().parents[1],
        check=True,
        timeout=10,
    )
