/*!
 * Phonos Add-on SDK v1
 *
 * Load it in your add-on page:
 *     <script src="/addons/sdk/phonos-addon.js"></script>
 *
 * Your page runs in a sandboxed iframe inside the Phonos dashboard. It cannot
 * reach the Phonos server directly; every call goes through this SDK to the
 * host page, which forwards it to the add-on API (/api/addons/v1) with a
 * short-lived token scoped to the project and to the permissions the project
 * manager granted at install time.
 *
 *     const ctx = await phonos.ready();          // {user, project, role, permissions, addon}
 *     const { jobs } = await phonos.jobs.list();
 *     await phonos.storage.set('notes', {text: 'hello'});
 *
 * Full reference: packages/addon-sdk/README.md
 */
(function (global) {
    'use strict';

    var VERSION = 1;
    var host = global.parent;
    var pending = {};
    var seq = 0;
    var listeners = {};
    var readyPromise = null;
    var context = null;

    function PhonosError(message, status, code, data) {
        var err = new Error(message || 'Request failed');
        err.name = 'PhonosError';
        err.status = status || 0;
        err.code = code || 'error';
        err.data = data;
        return err;
    }

    function send(op, payload, transfer) {
        if (!host || host === global) {
            return Promise.reject(PhonosError('This page is not running inside Phonos.', 0, 'no_host'));
        }
        return new Promise(function (resolve, reject) {
            var id = ++seq;
            pending[id] = { resolve: resolve, reject: reject };
            var msg = { __phonosAddon: VERSION, id: id, op: op };
            for (var k in payload) if (Object.prototype.hasOwnProperty.call(payload, k)) msg[k] = payload[k];
            // The sandboxed page has an opaque origin, so '*' is the only target the host accepts;
            // the host checks that the message comes from this frame's window.
            host.postMessage(msg, '*', transfer || []);
        });
    }

    function emit(event, data) {
        (listeners[event] || []).slice().forEach(function (cb) {
            try { cb(data); } catch (e) { console.error('[phonos] listener for "' + event + '" failed', e); }
        });
    }

    function applyTheme(theme) {
        if (!theme) return;
        var root = document.documentElement;
        root.setAttribute('data-theme', theme.mode || 'dark');
        var vars = theme.vars || {};
        Object.keys(vars).forEach(function (name) { root.style.setProperty('--ph-' + name, vars[name]); });
    }

    global.addEventListener('message', function (event) {
        if (event.source !== host) return;
        var m = event.data;
        if (!m || m.__phonosHost !== VERSION) return;
        if (m.id && pending[m.id]) {
            var p = pending[m.id];
            delete pending[m.id];
            if (m.ok) p.resolve(m.data);
            else p.reject(PhonosError(m.error && m.error.message, m.status, m.error && m.error.code, m.data));
            return;
        }
        if (m.event) {
            if (m.event === 'theme') applyTheme(m.data);
            if (m.event === 'context') context = m.data;
            emit(m.event, m.data);
        }
    });

    function request(method, path, opts) {
        opts = opts || {};
        var payload = {
            method: String(method || 'GET').toUpperCase(),
            path: path,
            query: opts.query || null,
            body: opts.body === undefined ? null : opts.body,
            responseType: opts.responseType || 'json'
        };
        if (opts.file) payload.file = { blob: opts.file, name: opts.fileName || opts.file.name || 'upload.bin', fields: opts.fields || {} };
        return send('api', payload);
    }

    function enc(v) { return encodeURIComponent(String(v)); }

    var phonos = {
        version: VERSION,
        PhonosError: PhonosError,

        /** Wait for the host; resolves with the context (user, project, role, permissions, addon). */
        ready: function () {
            if (!readyPromise) {
                readyPromise = send('hello', { sdk: VERSION }).then(function (r) {
                    context = r.context;
                    applyTheme(r.theme);
                    return context;
                });
            }
            return readyPromise;
        },
        /** The context once ready() resolved (null before). */
        get context() { return context; },
        /** True if the add-on holds a permission in this project for this user. */
        can: function (permission) { return !!(context && context.permissions.indexOf(permission) !== -1); },

        api: {
            request: request,
            get: function (path, query) { return request('GET', path, { query: query }); },
            post: function (path, body) { return request('POST', path, { body: body }); },
            put: function (path, body) { return request('PUT', path, { body: body }); },
            delete: function (path) { return request('DELETE', path); }
        },

        project: {
            get: function () { return request('GET', '/project').then(function (r) { return r.project; }); },
            members: function () { return request('GET', '/members').then(function (r) { return r.members; }); }
        },

        models: {
            list: function () { return request('GET', '/models').then(function (r) { return r.models; }); }
        },

        jobs: {
            /** {jobs, pagination}; query: {limit, offset, status} */
            list: function (query) { return request('GET', '/jobs', { query: query }); },
            get: function (id) { return request('GET', '/jobs/' + enc(id)).then(function (r) { return r.job; }); },
            status: function (id) { return request('GET', '/jobs/' + enc(id) + '/status'); },
            /** {model, sequence, name?, params?} -> the queued job */
            submit: function (job) { return request('POST', '/jobs', { body: job }).then(function (r) { return r.job; }); },
            cancel: function (id) { return request('POST', '/jobs/' + enc(id) + '/cancel'); },
            /** The output artifact as a Blob. */
            output: function (id) { return request('GET', '/jobs/' + enc(id) + '/output', { responseType: 'blob' }); }
        },

        files: {
            list: function () { return request('GET', '/files').then(function (r) { return r.files; }); },
            download: function (id) { return request('GET', '/files/' + enc(id) + '/download', { responseType: 'blob' }); },
            /** Upload a File/Blob into the project; name is the display name. */
            upload: function (file, name) {
                return request('POST', '/files/upload', { file: file, fileName: (file && file.name) || name, fields: name ? { name: name } : {} })
                    .then(function (r) { return r.file; });
            }
        },

        /** Key/value data kept per add-on and project (JSON values up to 256 KB). */
        storage: {
            keys: function () { return request('GET', '/storage').then(function (r) { return r.keys; }); },
            get: function (key, fallback) {
                return request('GET', '/storage/' + enc(key)).then(function (r) { return r.value; }, function (e) {
                    if (e.status === 404) return fallback === undefined ? null : fallback;
                    throw e;
                });
            },
            set: function (key, value) { return request('PUT', '/storage/' + enc(key), { body: { value: value } }); },
            remove: function (key) { return request('DELETE', '/storage/' + enc(key)); }
        },

        ui: {
            /** Show a toast in the dashboard. kind: info | success | warning | error */
            toast: function (message, kind) { return send('toast', { message: String(message), kind: kind || 'info' }); },
            /** Ask the host to size the frame to this height (px); 'auto' fills the page. */
            resize: function (height) { return send('resize', { height: height }); },
            /** Open a dashboard view: 'jobs', 'files', 'projects' or {job: '<job id>'}. */
            open: function (target) { return send('open', { target: target }); }
        },

        /** Events: 'theme' (theme changed), 'context' (permissions changed). */
        on: function (event, cb) { (listeners[event] = listeners[event] || []).push(cb); return function () { phonos.off(event, cb); }; },
        off: function (event, cb) { listeners[event] = (listeners[event] || []).filter(function (f) { return f !== cb; }); }
    };

    global.phonos = phonos;
})(window);
