// Issue #1775 (phase 2): the Debug tab shows the radiator / underfloor model in shadow beside v4 (diagnostics, scores,
// bias after a heating run starts / stops), only for a radiators / underfloor zone, all words from the catalog, no control.
// Runs the shipped nd_debug.js in a vm with a stub of the shell (ND) and the real CAI18N.
// Usage: node tests/emitter_display_1775.mjs
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import { loadRuntime, FRONTEND } from './i18n_node_shim.mjs';

let n = 0;
async function check(name, fn) {
  try { await fn(); n++; } catch (e) { console.error('FAIL ' + name + ': ' + (e && e.stack || e)); process.exit(1); }
}

// An element that accepts anything a render function does to it; innerHTML / textContent / value are kept.
function sink() {
  const store = { innerHTML: '', textContent: '', value: '', hidden: false };
  const fn = function () { return proxy; };
  const proxy = new Proxy(fn, {
    get(_t, k) {
      if (k in store) return store[k];
      if (k === 'style' || k === 'classList' || k === 'dataset') return sink();
      if (k === Symbol.toPrimitive) return () => '';
      if (typeof k === 'string' && /^\d+$/.test(k)) return proxy;
      return proxy;
    },
    set(_t, k, v) { store[k] = v; return true; },
    apply() { return proxy; },
  });
  return proxy;
}

async function boot(file, payloads, unit) {
  const rt = loadRuntime({});
  await rt.CAI18N.init({});
  const els = {};
  const mods = {};
  const ND = {
    unit, mods, zone: 'z1', active: 'none', handlers: {},
    $: (id) => (els[id] = els[id] || sink()),
    esc: rt.CAI18N.esc,
    sym: (u) => (u === 'celsius' || u === '°C' ? '°C' : '°F'),
    isC: () => unit === 'celsius',
    num: (v, d) => rt.CAI18N.fmt.number(Number(v), { minimumFractionDigits: d, maximumFractionDigits: d, useGrouping: false }),
    fToDisp: (f) => (unit === 'celsius' ? (f - 32) * 5 / 9 : f),
    dFToDisp: (f) => (unit === 'celsius' ? f * 5 / 9 : f),
    register: (name, mod) => { mods[name] = mod; },
    on() {}, emit() {}, iso: (t) => rt.CAI18N.esc(String(t)), toast() {},
    api: async (p) => {
      const key = p.split('?')[0];
      if (!(key in payloads)) throw new Error('no payload for ' + key);
      return payloads[key];
    },
  };
  const sb = rt.sandbox;
  sb.ND = ND; sb.CAI18N = rt.CAI18N;
  sb.document = { getElementById: ND.$, querySelectorAll: () => [], createElement: () => sink(), addEventListener() {}, hidden: false,
    documentElement: { getAttribute: () => 'ltr' }, body: sink() };
  sb.window = sb; sb.setInterval = () => 0; sb.clearInterval = () => {}; sb.Blob = function () {}; sb.URL = { createObjectURL: () => '' };
  sb.localStorage = { getItem: () => null, setItem() {}, removeItem() {} }; sb.Node = function () {};
  vm.runInContext(fs.readFileSync(path.join(FRONTEND, file), 'utf8'), sb, { filename: file });
  return { ND, els, mods, sb };
}


const ENGINES = (extra = {}) => Object.assign({ unit: 'celsius', decisions: [] }, extra);
const SCORES = {
  at: '2026-01-25T12:00:00+00:00', window_days: 30, heating_days: 9, min_heating_days: 14,
  leads: {
    '1h': { n: 120, emitter_mae: 0.2, v4_mae: 0.3, flat_mae: 0.5, delta: -0.1, emitter_bias: 0.05, v4_bias: -0.1 },
    '4h': { n: 0, emitter_mae: null, v4_mae: null, flat_mae: null, delta: null, emitter_bias: null, v4_bias: null },
    '12h': { n: 80, emitter_mae: 0.9, v4_mae: null, flat_mae: 1.4, delta: null, emitter_bias: -0.2, v4_bias: null },
  },
  post_start: { n: 20, emitter_bias: -0.15, v4_bias: -0.4 },
  post_stop: { n: 0, emitter_bias: null, v4_bias: null },
};
const EMITTER = (extra = {}) => Object.assign({
  label: 'Radiator / underfloor model (shadow)', has_model: true, confidence: 'ok', fitted_at: '2026-01-24T03:15:00+00:00',
  unit: '°C', heating_system: 'radiators', fit_running: false, last_fit: { at: '2026-01-24T03:15:00+00:00', ok: true }, last_fit_error: null,
  diagnostics: { tau_e_h: 1.25, confidence: 'ok', cost_cut: 0.77, post_stop_rise_min: 18.4, post_stop_runs: 7 },
  scores: SCORES,
}, extra);

async function debugText(engines) {
  const payloads = { automation_state: { unit: 'celsius' }, engines, event_log: { events: [] }, backtest: {} };
  const b = await boot('nd_debug.js', payloads, 'celsius');
  b.mods.debug.refresh();
  await new Promise((r) => setTimeout(r, 20));
  return b.els['dbg-groups'].innerHTML.replace(/<[^>]+>/g, '|').replace(/\|+/g, '| ');
}

await check('a radiators zone shows the shadow model group with the diagnostics beside v4', async () => {
  const text = await debugText(ENGINES({ emitter: EMITTER() }));
  assert.match(text, /Radiator \/ underfloor model \(trial, not in use\)/, text);
  assert.doesNotMatch(text, /\(shadow\)/, text);
  assert.match(text, /Radiator \/ floor warm-up time\W+1\.25 h/, text);
  assert.match(text, /Gain from modelling the warm-up lag\W+77% less fit error/, text);
  assert.match(text, /Warming after heat stops\W+About 18 min \(median of 7 runs\)/, text);
  assert.match(text, /Fitted .*confidence good/, text);
  assert.doesNotMatch(text, /confidence ok/, text);
  assert.match(text, /Heating days scored\W+9 of the 14 needed/, text);
});

await check('scores show the emitter, Standard model (v4) and no change side by side; a missing number is a dash, never 0', async () => {
  const text = await debugText(ENGINES({ emitter: EMITTER() }));
  assert.match(text, /Average miss 1 h ahead\W+Radiator \/ underfloor model 0\.20 °C · Standard model \(v4\) 0\.30 °C · no change 0\.50 °C \(n=120\)/, text);
  assert.match(text, /Average miss 4 h ahead\W+Collecting: nothing scored yet/, text);
  assert.match(text, /Average miss 12 h ahead\W+Radiator \/ underfloor model 0\.90 °C · Standard model \(v4\) — · no change 1\.40 °C \(n=80\)/, text);
  assert.match(text, /Bias in the 2 h after heat starts\W+Radiator \/ underfloor model -0\.15 °C · Standard model \(v4\) -0\.40 °C \(n=20\)/, text);
  assert.match(text, /Bias in the 2 h after heat stops\W+Collecting/, text);
});

await check('no model yet, no scores yet, and a failed fit are said in words', async () => {
  const none = await debugText(ENGINES({ emitter: EMITTER({ has_model: false, diagnostics: null, scores: null }) }));
  assert.match(none, /Not fitted yet: it needs a few days of history/, none);
  assert.match(none, /Scores\W+Collecting: nothing scored yet/, none);
  const failed = await debugText(ENGINES({ emitter: EMITTER({ last_fit_error: 'fit failed; see the log', last_fit: { ok: false } }) }));
  assert.match(failed, /The last fit failed; the previous model is kept/, failed);
  const fewRuns = await debugText(ENGINES({ emitter: EMITTER({ diagnostics: { tau_e_h: 2, cost_cut: 0.5, post_stop_rise_min: null, post_stop_runs: 1 } }) }));
  assert.match(fewRuns, /Not enough heating runs yet/, fewRuns);
});

await check('a stored model graded "none" is not a fitted model: the not-fitted text, with the fit reason in words', async () => {
  const none = await debugText(ENGINES({ emitter: EMITTER({ confidence: 'none', reason: 'under 3 days of samples', reason_code: 'under_min_days' }) }));
  assert.match(none, /Model\W+Not fitted yet: it needs at least 3 days of history/, none);
  assert.doesNotMatch(none, /Fitted .*confidence none/, none);
  assert.doesNotMatch(none, /few days of history/, none);
  const bare = await debugText(ENGINES({ emitter: EMITTER({ confidence: 'none' }) }));
  assert.match(bare, /Model\W+Not fitted yet: it needs a few days of history\W/, bare);
});

await check('every fit reason code has its own sentence; the backend English text is never shown', async () => {
  const want = {
    under_min_days: /Not fitted yet: it needs at least 3 days of history/,
    diverged: /Not fitted yet: the last fit did not settle/,
    no_skill: /Not fitted yet: it does not yet beat .no change. 4 hours ahead by 10 %/,
  };
  for (const [code, rx] of Object.entries(want)) {
    const t = await debugText(ENGINES({ emitter: EMITTER({ confidence: 'none', reason: 'RAW ENGLISH ' + code, reason_code: code }) }));
    assert.match(t, rx, code);
    assert.doesNotMatch(t, /RAW ENGLISH/, code);
  }
  const unknown = await debugText(ENGINES({ emitter: EMITTER({ confidence: 'none', reason: 'RAW ENGLISH', reason_code: 'from_the_future' }) }));
  assert.match(unknown, /Not fitted yet: it needs a few days of history\W/, unknown);
  assert.doesNotMatch(unknown, /RAW ENGLISH/, unknown);
});

await check('a low-confidence fit shows its grade and its reason in words', async () => {
  const cases = { under_ok_days: 'it is still short of 10 days of history', no_heat: 'no heating seen yet', few_starts: 'too few heating starts seen yet' };
  for (const [code, words] of Object.entries(cases)) {
    const t = await debugText(ENGINES({ emitter: EMITTER({ confidence: 'low', reason: 'RAW ENGLISH', reason_code: code }) }));
    assert.match(t, new RegExp('Fitted .*confidence low \\(' + words + '\\)'), t);
    assert.doesNotMatch(t, /RAW ENGLISH/, code);
  }
  const ok = await debugText(ENGINES({ emitter: EMITTER({ confidence: 'ok', reason: null, reason_code: null }) }));
  assert.match(ok, /Fitted [^|]*confidence good\W/, ok);
});

await check('the scores line names the model for both heating systems, never just "radiator"', async () => {
  const text = await debugText(ENGINES({ emitter: EMITTER({ heating_system: 'underfloor' }) }));
  assert.match(text, /Radiator \/ underfloor model 0\.20 °C/, text);
  assert.doesNotMatch(text, /\| radiator model/, text);
});

await check('a forced-air zone (no emitter in the payload) shows no such group, and v4 is untouched', async () => {
  const text = await debugText(ENGINES());
  assert.doesNotMatch(text, /underfloor model/, text);
  assert.doesNotMatch(text, /warm-up time/, text);
});

await check('the group is a shadow: it is labelled as such and offers no control', async () => {
  const payloads = { automation_state: { unit: 'celsius' }, engines: ENGINES({ emitter: EMITTER() }), event_log: { events: [] }, backtest: {} };
  const b = await boot('nd_debug.js', payloads, 'celsius');
  b.mods.debug.refresh();
  await new Promise((r) => setTimeout(r, 20));
  const html = b.els['dbg-groups'].innerHTML;
  assert.doesNotMatch(html, /<(button|select|input)/i, html);
});

console.log('emitter_display_1775: ' + n + ' checks passed');
