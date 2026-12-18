// Issue #1775 (phase 3): the Analysis tab's headline "prediction error" tile and the read-only Settings tab follow the
// engine in force, including the radiator / underfloor model. Runs the shipped nd_analysis.js and nd_settings.js in a vm
// with a stub of the shell (ND) and the real CAI18N.
// Usage: node tests/engine_views_1775.mjs
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import { loadRuntime, FRONTEND, coreHelpers } from './i18n_node_shim.mjs';

let n = 0;
async function check(name, fn) {
  try { await fn(); n++; } catch (e) { console.error('FAIL ' + name + ': ' + (e && e.stack || e)); process.exit(1); }
}

function sink() {
  const store = { innerHTML: '', textContent: '', value: '', hidden: false, checked: false, disabled: false };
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

async function boot(file, payloads, unit) {
  const rt = loadRuntime({});
  await rt.CAI18N.init({});
  const els = {};
  const mods = {};
  const ND = {
    unit, mods, zone: 'z1', active: 'none', handlers: {}, status: {},
    $: (id) => (els[id] = els[id] || sink()),
    esc: rt.CAI18N.esc,
    sym: (u) => (u === 'celsius' || u === '°C' ? '°C' : '°F'),
    isC: () => unit === 'celsius',
    num: (v, d) => rt.CAI18N.fmt.number(Number(v), { minimumFractionDigits: d, maximumFractionDigits: d, useGrouping: false }),
    fToDisp: (f) => f,
    dFToDisp: (f) => f,
    fmtDateTime: (t) => String(t),
    register: (name, mod) => { mods[name] = mod; },
    on() {}, emit() {}, iso: (t) => rt.CAI18N.esc(String(t)), toast() {},
    api: async (p) => {
      const key = p.split('?')[0];
      if (!(key in payloads)) throw new Error('no payload for ' + key);
      return payloads[key];
    },
  };
  const sb = rt.sandbox;
  Object.assign(ND, coreHelpers(sb)); sb.ND = ND; sb.CAI18N = rt.CAI18N;
  sb.document = { getElementById: ND.$, querySelectorAll: () => [], createElement: () => sink(), addEventListener() {}, hidden: false,
    documentElement: { getAttribute: () => 'ltr' }, body: sink() };
  sb.window = sb; sb.setInterval = () => 0; sb.clearInterval = () => {}; sb.Blob = function () {}; sb.URL = { createObjectURL: () => '' };
  sb.localStorage = { getItem: () => null, setItem() {}, removeItem() {} }; sb.Node = function () {};
  vm.runInContext(fs.readFileSync(path.join(FRONTEND, file), 'utf8'), sb, { filename: file });
  return { ND, els, mods, sb };
}
const plain = (html) => html.replace(/<[^>]+>/g, '|').replace(/\|+/g, '| ');
const tick = () => new Promise((r) => setTimeout(r, 30));

// ---------------------------------------------------------------------------------------------- Analysis tab
const LEARNING = { compliance: { status: 'active', comfort_score: 0.9, days_recorded: 20, window_days: 14 }, unit: 'celsius' };
async function kpis(acc, engines) {
  const b = await boot('nd_analysis.js', { learning: LEARNING, engines, prediction_accuracy: acc }, 'celsius');
  b.mods.analysis.refresh();
  await tick();
  // the main model's 4 h miss is the summary line of the Prediction accuracy row (it used to be a headline tile)
  return b.els['an-acc-sum'].textContent;
}
const SCORES = { leads: { '4h': { n: 40, emitter_mae: 0.42, emitter_bias: 0.1, v4_mae: 0.5, v4_bias: -0.2 } } };

await check('the emitter primary headline miss is its own 4 h score, named as the radiator / underfloor model', async () => {
  const text = await kpis({ primary_engine: 'emitter', stats: { v4_mae: 0.9, v4_bias: 0.3 } }, { emitter: { scores: SCORES } });
  assert.match(text, /0\.4°/, text);
  assert.match(text, /Radiator \/ underfloor model/, text);
  assert.doesNotMatch(text, /0\.9°/, 'v4\'s number must not stand in for the emitter\'s');
});

await check('an emitter primary with nothing scored yet says so instead of showing another engine\'s number', async () => {
  for (const eng of [{}, { emitter: { scores: null } }, { emitter: { scores: { leads: { '4h': { n: 0, emitter_mae: null } } } } }]) {
    const text = await kpis({ primary_engine: 'emitter', stats: { v4_mae: 0.9, v4_bias: 0.3 } }, eng);
    assert.doesNotMatch(text, /0\.9°/, text);
    assert.match(text, /^not enough data yet$/, text);
  }
});

await check('a v4 primary still shows v4\'s own number', async () => {
  const text = await kpis({ primary_engine: 'v4', stats: { v4_mae: 0.9, v4_bias: 0.3 } }, { emitter: { scores: SCORES } });
  assert.match(text, /0\.9°/, text);
});

// ---------------------------------------------------------------------------------------------- Settings tab
// `effective` is what the server sends on the two engine rows (prediction_engines.primary_id / shadow_id)
const row = (key, value, effective) => (effective === undefined ? { key, value, label: key, description: '' } : { key, value, effective, label: key, description: '' });
async function settingsText(values, effective = {}) {
  const settings = Object.entries(values).map(([k, v]) => row(k, v, effective[k]));
  const b = await boot('nd_settings.js', { config: { settings }, settings_extra: { changed: {}, schedules: [] }, ai_status: {} }, 'celsius');
  b.mods.settings.refresh();
  await tick();
  return plain(b.els['set-groups'].innerHTML);
}

await check('a radiators home shows the saved emitter choice as it is, with no note', async () => {
  const text = await settingsText({ heating_system: 'radiators', primary_engine: 'emitter', shadow_engine: 'v4' }, { primary_engine: 'emitter', shadow_engine: 'v4' });
  assert.match(text, /Radiator \/ underfloor model/, text);
  assert.doesNotMatch(text, /In use:/, text);
});

await check('forced air with a stored emitter choice shows the engine in force and why', async () => {
  const text = await settingsText({ heating_system: 'forced_air', primary_engine: 'emitter', shadow_engine: 'v4' }, { primary_engine: 'v4', shadow_engine: 'none' });
  assert.match(text, /In use: Standard model \(v4\)\. Your saved choice \(Radiator \/ underfloor model\) applies again/, text);
  assert.match(text, /In use: None\. Your saved choice \(Standard model \(v4\)\) applies again/, 'the comparison that would equal the primary reads as none');
  assert.doesNotMatch(text, /same as the prediction engine/, text);
});

await check('forced air with a stored emitter comparison engine reads as none', async () => {
  const text = await settingsText({ heating_system: 'forced_air', primary_engine: 'v4', shadow_engine: 'emitter' }, { primary_engine: 'v4', shadow_engine: 'none' });
  assert.match(text, /In use: None\. Your saved choice \(Radiator \/ underfloor model\)/, text);
});

await check('ordinary settings (v4 + v3 on forced air) are shown as stored, with no note', async () => {
  const text = await settingsText({ heating_system: 'forced_air', primary_engine: 'v4', shadow_engine: 'v3' }, { primary_engine: 'v4', shadow_engine: 'v3' });
  assert.doesNotMatch(text, /In use:/, text);
});

await check('a saved comparison equal to the saved prediction engine says so, never "applies again" (M1)', async () => {
  for (const [hs, eng] of [['forced_air', 'v3'], ['forced_air', 'v4'], ['radiators', 'emitter'], ['radiators', 'v4']]) {
    const text = await settingsText({ heating_system: hs, primary_engine: eng, shadow_engine: eng }, { primary_engine: eng, shadow_engine: 'none' });
    assert.match(text, /Your saved comparison engine \(.+\) is the same as the prediction engine, so no comparison line is drawn\./, text);
    assert.doesNotMatch(text, /applies again/, text);
  }
});

await check('the settings view shows the server\'s effective engine and never re-derives it (an engine id it does not know)', async () => {
  const text = await settingsText({ heating_system: 'forced_air', primary_engine: 'v9', shadow_engine: 'none' }, { primary_engine: 'v4', shadow_engine: 'none' });
  assert.match(text, /Standard model \(v4\)/, text);
  assert.doesNotMatch(text, /applies again|In use:/, 'an unknown stored id is shown with no false promise');
});

await check('a payload without the effective field shows the stored values with no note', async () => {
  const text = await settingsText({ heating_system: 'forced_air', primary_engine: 'emitter', shadow_engine: 'v4' });
  assert.doesNotMatch(text, /In use:/, text);
});

await check('the emitter tile covers every scored heating day and does not depend on prediction_accuracy (I1)', async () => {
  const text = await kpis(null, { emitter: { scores: SCORES }, v4: { prediction_engines: { primary: 'emitter' } } });
  assert.match(text, /0\.4°/, text);
  assert.match(text, /every heating day scored so far/, text);
  assert.doesNotMatch(text, /last 24 h/, text);
  const v4 = await kpis({ primary_engine: 'v4', stats: { v4_mae: 0.9, v4_bias: 0.3 } }, { emitter: { scores: SCORES } });
  assert.match(v4, /last 24 h/, v4);
});

await check('the tile bias is a size and a direction, never a sign or a negative zero (I1)', async () => {
  const cool = await kpis({ primary_engine: 'v4', stats: { v4_mae: 0.9, v4_bias: -0.4 } }, {});
  assert.match(cool, /runs 0\.4° cool/, cool);
  const zero = await kpis({ primary_engine: 'v4', stats: { v4_mae: 0.9, v4_bias: -0.0 } }, {});
  assert.doesNotMatch(zero, /-0\.0/, zero);
});

console.log('engine_views_1775: ' + n + ' checks passed');
