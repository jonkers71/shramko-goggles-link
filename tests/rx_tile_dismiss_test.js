#!/usr/bin/env node
// The share-tile warning Dismiss in gui/ui/shell.html (gl-wp3-fix1, T5). Runs the window's own render fragment and its
// own Dismiss click handler under Node with a mock DOM and a mock `receive` API, so the behaviour under test is the
// shell's, not a re-implementation. Run by tests/test_gui_share_tile_dismiss.py with Node.
// No browser, no goggles, no network.
//
// Checks:
//   1. a new warning, same or different text, is shown after a Dismiss even when no empty state was rendered between;
//   2. a failed Dismiss leaves the card.
'use strict';
const fs = require('fs');
const assert = require('assert');

const shell = process.argv[2];
const html = fs.readFileSync(shell, 'utf8');

// -- the shell's own tile-warning render lines and its own Dismiss handler --------------------------------------------
const RENDER = "const tw = typeof s.tile_warning === 'string' && s.tile_warning;";
const RENDER_END = "if (tw) $('rx-tile-warn-why').textContent = tw;";
const r0 = html.indexOf(RENDER);
assert(r0 >= 0, 'the tile-warning render line was not found in shell.html');
const r1 = html.indexOf(RENDER_END, r0);
assert(r1 >= 0, 'the tile-warning text line was not found after the render line');
const renderBody = html.slice(r0, r1 + RENDER_END.length);

const DISMISS = "$('rx-tile-warn-ok').addEventListener('click'";
const d0 = html.indexOf(DISMISS);
assert(d0 >= 0, 'the Dismiss click handler was not found in shell.html');
const CLOSE = '\n  });';
const d1 = html.indexOf(CLOSE, d0);
assert(d1 > d0, 'the Dismiss click handler end was not found');
const dismissBody = html.slice(d0, d1 + CLOSE.length);

// -- a tiny DOM, the latched flag, and a controllable receive.dismiss_tile_warning -------------------------------------
const els = {};
const listeners = {};
globalThis.$ = (id) => (els[id] || (els[id] = {
    id: id,
    hidden: true,
    textContent: '',
    addEventListener: (ev, fn) => { listeners[id + ':' + ev] = fn; },
}));
globalThis.rxWarnGone = false;                      // the flag gl-wp3-fix2 removes; the old code still writes it
let dismissed;
let dismissOutcome = () => Promise.resolve();
const api = { receive: { dismiss_tile_warning: (n) => { dismissed = n; return dismissOutcome(); } } };
globalThis.ggl = { ready: Promise.resolve(api) };

const render = new Function('s', renderBody);       // the shell's render lines, verbatim
new Function(dismissBody)();                         // the shell's Dismiss handler, verbatim: registers the click
const clickDismiss = () => listeners['rx-tile-warn-ok:click']();

const warn = () => $('rx-tile-warn');
const warnWhy = () => $('rx-tile-warn-why');
const tick = () => new Promise((resolve) => setImmediate(resolve));

(async () => {
    // 1. a new warning (same text, then different text) is shown after a Dismiss, no empty state in between
    for (const b of ['warning A', 'warning B']) {
        globalThis.rxWarnGone = false;
        warn().hidden = true;
        dismissOutcome = () => Promise.resolve();
        render({ tile_warning: 'warning A', tile_warn_seq: 41 });
        assert.strictEqual(warn().hidden, false, 'the first warning must show');
        assert.strictEqual(warnWhy().textContent, 'warning A');
        clickDismiss();
        render({ tile_warning: b, tile_warn_seq: 42 }); // the API answers after the next render
        await tick();
        assert.strictEqual(dismissed, 41);
        render({ tile_warning: b });                // a later incident, same or different text, no empty state seen
        assert.strictEqual(warn().hidden, false,
            'a new warning (' + b + ') must show after a Dismiss without an empty state');
        assert.strictEqual(warnWhy().textContent, b);
    }

    // 2. a failed Dismiss leaves the card
    globalThis.rxWarnGone = false;
    warn().hidden = true;
    dismissOutcome = () => Promise.resolve();
    render({ tile_warning: 'warning A' });
    assert.strictEqual(warn().hidden, false);
    dismissOutcome = () => Promise.reject(new Error('the backend is gone'));
    clickDismiss();
    await tick();
    assert.strictEqual(warn().hidden, false, 'a failed Dismiss must leave the card shown');

    console.log('rx_tile_dismiss_test: ok');
})().catch((err) => {
    console.error(err && err.message ? err.message : String(err));
    process.exit(1);
});
