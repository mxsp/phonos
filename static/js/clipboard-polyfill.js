/*!
 * Phonos clipboard fallback.
 * Browsers only expose navigator.clipboard on HTTPS or localhost. When Phonos is
 * reached over plain http://<server-ip>:5041 on the LAN, this provides a
 * writeText() that falls back to a hidden textarea + execCommand('copy').
 */
(function () {
    'use strict';
    function legacyCopy(text) {
        return new Promise(function (resolve, reject) {
            var ta = document.createElement('textarea');
            ta.value = String(text == null ? '' : text);
            ta.setAttribute('readonly', '');
            ta.style.position = 'fixed';
            ta.style.top = '-1000px';
            ta.style.opacity = '0';
            document.body.appendChild(ta);
            ta.select();
            var ok = false;
            try { ok = document.execCommand('copy'); } catch (e) { ok = false; }
            document.body.removeChild(ta);
            if (ok) { resolve(); } else { reject(new Error('Copy failed — select the text and press Ctrl+C.')); }
        });
    }
    window.phonosCopyText = function (text) {
        if (window.isSecureContext && navigator.clipboard && navigator.clipboard.writeText) {
            return navigator.clipboard.writeText(text).catch(function () { return legacyCopy(text); });
        }
        return legacyCopy(text);
    };
    if (!navigator.clipboard) {
        try {
            Object.defineProperty(navigator, 'clipboard', {
                configurable: true,
                value: { writeText: legacyCopy, readText: function () { return Promise.reject(new Error('Clipboard read needs HTTPS.')); } }
            });
        } catch (e) { /* read-only navigator: callers can use window.phonosCopyText */ }
    }
})();
