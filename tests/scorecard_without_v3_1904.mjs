// Issue #1904: with v3 turned off (or no v3 prediction in a row) the "How each model has scored" verdict and the Debug
// tab's backtest line judge the Standard model against "no change" only; where v3 ran for part of the period they say
// how many rows had v3; and a verdict never reads "0 of 4 scored rows (4 not scored yet)" or "0 of 0".
// Runs the shipped pa_view.js and nd_debug.js in a vm with the real CAI18N.
// Usage: node tests/scorecard_without_v3_1904.mjs
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import { loadRuntime, FRONTEND } from './i18n_node_shim.mjs';

let n = 0;
async function check(name, fn) {
  try { await fn(); n++; } catch (e) { console.error('FAIL ' + name + ': ' + (e && e.stack || e)); process.exit(1); }
}

function sink() {
  const store = { innerHTML: '', textContent: '', value: '', hidden: false };
  const fn = function () { return proxy; };
  const proxy = new Proxy(fn, {
    get(_t, k) {
      if (k in store) return store[k];
      if (k === 'style' || k === 'classList' || k === 'dataset') return sink();
      if (k === Symbol.toPrimitive) return () => '';
      return proxy;
    },
    set(_t, k, v) { store[k] = v; return true; },
    apply() { return proxy; },
  });
  return proxy;
}

async function boot(file, payloads) {
  const rt = loadRuntime({});
  await rt.CAI18N.init({});
  const els = {};
  const mods = {};
  const ND = {
    unit: 'fahrenheit', mods, zone: 'z1', active: 'none', handlers: {},
    $: (id) => (els[id] = els[id] || sink()),
    esc: rt.CAI18N.esc,
    sym: () => '°F', isC: () => false,
    num: (v, d) => rt.CAI18N.fmt.number(Number(v), { minimumFractionDigits: d, maximumFractionDigits: d, useGrouping: false }),
    fToDisp: (f) => f, dFToDisp: (f) => f,
    register: (name, mod) => { mods[name] = mod; },
    on() {}, emit() {}, iso: (t) => rt.CAI18N.esc(String(t)), toast() {}, fmtDateTime: (t) => String(t),
    api: async (p) => {
      const key = p.split('?')[0];
      if (!(key in payloads)) throw new Error('no payload for ' + key);
      return payloads[key];
    },
  };
  const sb = rt.sandbox;
  sb.ND = ND; sb.CAI18N = rt.CAI18N;
  sb.document = { getElementById: ND.$, querySelectorAll: () => [], createElement: () => sink(), addEventListener() {}, hidden: false,
    documentElement: { getAttribute: () => 'ltr' }, body: sink(), head: sink() };
  sb.window = sb; sb.setInterval = () => 0; sb.clearInterval = () => {}; sb.Blob = function () {}; sb.URL = { createObjectURL: () => '' };
  sb.localStorage = { getItem: () => null, setItem() {}, removeItem() {} }; sb.Node = function () {};
  vm.runInContext(fs.readFileSync(path.join(FRONTEND, file), 'utf8'), sb, { filename: file });
  return { ND, els, mods, sb };
}

async function debugLine(summary) {
  const payloads = {
    automation_state: { unit: 'fahrenheit' }, engines: { unit: 'fahrenheit', decisions: [] }, event_log: { events: [] },
    prediction_accuracy: { unit: '°F', stats: {}, model: {}, primary_engine: 'v4', gate_summary: summary },
  };
  const b = await boot('nd_debug.js', payloads);
  b.mods.debug.refresh();
  await new Promise((r) => setTimeout(r, 30));
  return b.els['dbg-bt'].innerHTML.replace(/<[^>]+>/g, '|').replace(/\|+/g, '| ').replace(/&quot;/g, '"');
}

async function verdict(summary, unscored) {
  const b = await boot('pa_view.js', {});
  assert.equal(typeof b.sb.CAPredictionAccuracy.gateVerdict, 'function');
  return b.sb.CAPredictionAccuracy.gateVerdict(summary, unscored);
}

const base = { live: true, window_days: 30, min_n: 72, total: 8 };

await check('v3 off: the verdict is against "no change" only and never says the Standard model lost to v3', async () => {
  const t = await verdict({ ...base, passed: 3, scored: 4, with_v3: 0 }, 4);
  assert.equal(t, 'The Standard model beats "no change" in 3 of 4 scored rows; 4 more rows not scored yet');
  assert.doesNotMatch(t, /v3/);
});

await check('4 scored and 4 not scored never reads as a contradiction', async () => {
  const t = await verdict({ ...base, passed: 0, scored: 4, with_v3: 4 }, 4);
  assert.equal(t, 'The Standard model beats both v3 and "no change" in 0 of 4 scored rows; 4 more rows not scored yet');
  assert.doesNotMatch(t, /\(4 not scored yet\)/);
});

await check('nothing scored: no "0 of 0" sentence, just how many rows are not scored yet', async () => {
  assert.equal(await verdict({ ...base, passed: 0, scored: 0, with_v3: 0 }, 8), '8 rows not scored yet');
  assert.match(await debugLine({ ...base, passed: 0, scored: 0, with_v3: 0 }), /Nothing has been scored yet\./);
});

await check('v3 ran for part of the period: the verdict says how many rows had v3 predictions', async () => {
  const t = await verdict({ ...base, passed: 2, scored: 4, with_v3: 1 }, 0);
  assert.equal(t, 'The Standard model beats "no change", and v3 where v3 made predictions, in 2 of 4 scored rows (v3 made predictions in 1 of them)');
});

await check('every scored row had v3: the verdict is unchanged; an older payload without with_v3 too', async () => {
  assert.equal(await verdict({ ...base, passed: 4, scored: 4, with_v3: 4 }, 0), 'The Standard model beats both v3 and "no change" in 4 of 4 scored rows');
  assert.equal(await verdict({ ...base, passed: 4, scored: 4 }, 0), 'The Standard model beats both v3 and "no change" in 4 of 4 scored rows');
});

await check('Debug tab backtest line: against "no change" only with v3 off, with the v3 row count when partial', async () => {
  const off = await debugLine({ ...base, passed: 3, scored: 4, with_v3: 0 });
  assert.match(off, /The Standard model beats "no change" in 3 of 4 scored rows over the last 30 days, live \(8 rows in all\)\./, off);
  assert.doesNotMatch(off, /beats both v3/, off);
  const part = await debugLine({ ...base, passed: 2, scored: 4, with_v3: 1 });
  assert.match(part, /v3 made predictions in 1 of them; 8 rows in all/, part);
  const all = await debugLine({ ...base, passed: 4, scored: 4, with_v3: 4 });
  assert.match(all, /beats both v3 and "no change" in 4 of 4 scored rows/, all);
});

console.log('scorecard_without_v3_1904: ' + n + ' checks passed');
