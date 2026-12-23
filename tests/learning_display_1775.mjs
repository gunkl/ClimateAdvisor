// Issue #1775: the Analysis house-model card and the Debug tab show learned rates in the install's unit, hide the legacy
// "Heating adds about" line when another engine drives, and call a normal end of a passive/ventilation stretch "ended",
// never "skipped". Runs the shipped nd_analysis.js / nd_debug.js in a vm with a stub of the shell (ND) and the real CAI18N.
// Usage: node tests/learning_display_1775.mjs
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import { loadRuntime, FRONTEND, coreHelpers } from './i18n_node_shim.mjs';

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
  Object.assign(ND, coreHelpers(sb)); sb.ND = ND; sb.CAI18N = rt.CAI18N;
  sb.document = { getElementById: ND.$, querySelectorAll: () => [], createElement: () => sink(), addEventListener() {}, hidden: false,
    documentElement: { getAttribute: () => 'ltr' }, body: sink() };
  sb.window = sb; sb.setInterval = () => 0; sb.clearInterval = () => {}; sb.Blob = function () {}; sb.URL = { createObjectURL: () => '' };
  sb.localStorage = { getItem: () => null, setItem() {}, removeItem() {} }; sb.Node = function () {};
  vm.runInContext(fs.readFileSync(path.join(FRONTEND, file), 'utf8'), sb, { filename: file });
  return { ND, els, mods, sb };
}

const ENGINES = (extra = {}) => Object.assign({
  unit: 'celsius', physics_eligible: true,
  k_passive: { active: true, value: -0.05, confidence: 'high' },
  k_active_hvac: { active: true, value: { heat: 7.498, cool: -6.0 }, confidence: 'high' },
  k_solar: { active: true, value: 3.6, confidence: 'medium' },
  decisions: [],
}, extra);
const THERMAL = (health) => ({ unit: 'celsius', observation_count_passive: 3, learning_health: health, confidence: 'high', confidence_k_passive: 'high' });

async function analysisCard(engines, health, unit = 'celsius') {
  const payloads = { learning: {}, engines, event_log: { events: [] }, chart_data: { thermal_model: THERMAL(health) } };
  const b = await boot('nd_analysis.js', payloads, unit);
  b.mods.analysis.refresh();
  await new Promise((r) => setTimeout(r, 20));
  return b.els['an-model'].innerHTML.replace(/<[^>]+>/g, ' ');
}

await check('learned rates stored in F per hour show in the install unit (C install: 7.498 F/h is 4.2 C/h)', async () => {
  const text = await analysisCard(ENGINES(), null);
  assert.match(text, /Heating adds about 4\.2°C an hour; cooling removes 3\.3°C/, text);
  // the measured detail is in plain words too (no field names on the Analysis page)
  assert.match(text, /Measured: heating 4\.17°C an hour, cooling 3\.33°C an hour/, text);
  assert.doesNotMatch(text, /k_active|k_solar|k_passive/, text);
  assert.doesNotMatch(text, /7\.5\s?°C/, text);
  assert.match(text, /2\.000°C an hour at its strongest/, text); // 3.6 F/h
  assert.match(text, /Sun adds up to 2\.0°C an hour/, text);
});

await check('linked zones (#1986): the hint about separate tests shows only while the server says so', async () => {
  const hint = async (learning) => {
    const b = await boot('nd_analysis.js', { learning, engines: ENGINES(), event_log: { events: [] }, chart_data: {} }, 'celsius');
    b.mods.analysis.refresh();
    await new Promise((r) => setTimeout(r, 20));
    const el = b.els['an-linked-hint'];
    return { hidden: el.hidden, textContent: el.textContent };
  };
  const shown = await hint({ linked_turns_hint: 4 });
  assert.equal(shown.hidden, false);
  assert.match(shown.textContent, /up to 4 tests a day/);
  for (const none of [{}, { linked_turns_hint: null }]) assert.equal((await hint(none)).hidden, true);
});

await check('a Fahrenheit install keeps the stored numbers', async () => {
  const text = await analysisCard(ENGINES({ unit: 'fahrenheit' }), null, 'fahrenheit');
  assert.match(text, /Heating adds about 7\.5°F an hour; cooling removes 6\.0°F/, text);
});

await check('the legacy heating line is hidden when another engine drives the decisions', async () => {
  const v4 = ENGINES({ decisions: [{ key: 'k_active_heat', kind: 'rate', value: 4.0, source: 'v4' }, { key: 'k_active_cool', kind: 'rate', value: -3.0, source: 'v4' }] });
  assert.doesNotMatch(await analysisCard(v4, null), /Heating adds about/);
  const v3 = ENGINES({ decisions: [{ key: 'k_active_heat', kind: 'rate', value: 4.2, source: 'v3' }] });
  assert.match(await analysisCard(v3, null), /Heating adds about/);
});

// the shape coordinator._build_learning_health(for_display=True) sends: the server already left the stretch ends out of skipped / last_skip
const H = (o) => Object.assign({ attempts: 0, committed: 0, rejections: {}, ended: 0, skips: {}, skipped: 0, last_rejection: null, last_skip: null }, o);

await check('stretch ends read "ended normally", not skipped; genuine rejections stay skipped', async () => {
  const health = {
    passive_decay: H({ attempts: 0, committed: 5, ended: 100, rejections: { stretch_ended: 100 }, last_rejection: { reason_code: 'stretch_ended' } }),
    hvac_heat: H({ attempts: 3, committed: 1, rejections: { cycle_too_short: 2 }, skipped: 2, last_rejection: { reason_code: 'cycle_too_short' }, last_skip: { reason_code: 'cycle_too_short' } }),
  };
  const text = await analysisCard(ENGINES(), health);
  assert.match(text, /Passive windows\s+ended normally: 100/, text);
  assert.doesNotMatch(text, /Passive windows[^A-Z]*skipped/, text);
  assert.match(text, /Heating cycles\s+1 kept, 2 skipped/, text);
  assert.match(text, /Measurements by type · 2 skipped/, text);
});

await check('an old stored "abandoned" end on a passive type is an end too, and an old payload without ended still renders', async () => {
  const health = { passive_decay: H({ attempts: 4, committed: 5, ended: 4, rejections: { abandoned: 4 }, last_rejection: { reason_code: 'abandoned' } }) };
  assert.match(await analysisCard(ENGINES(), health), /Passive windows\s+ended normally: 4/);
  const old = { passive_decay: { attempts: 4, committed: 5, rejections: { abandoned: 4 }, last_rejection: { reason_code: 'abandoned' } } };
  assert.match(await analysisCard(ENGINES(), old), /Passive windows/);
});

await check('the legacy line is also hidden while another engine is still learning (its row has no number, source "default")', async () => {
  const learning = ENGINES({ decisions: [{ key: 'k_active_heat', kind: 'rate', value: null, source: 'default' }] });
  assert.doesNotMatch(await analysisCard(learning, null), /Heating adds about/);
});

await check('a v3 zone that has only learned cooling still shows the legacy line (heat row source "none")', async () => {
  const coolOnly = ENGINES({ decisions: [{ key: 'k_active_heat', kind: 'rate', value: null, source: 'none' }, { key: 'k_active_cool', kind: 'rate', value: -3.0, source: 'v3' }] });
  assert.match(await analysisCard(coolOnly, null), /Heating adds about/);
});

await check('a new "abandoned" entry (it has a reason: cut short before any fit) is a skip, not an end', async () => {
  const health = { passive_decay: H({ attempts: 1, committed: 5, ended: 0, rejections: { abandoned: 1 }, skipped: 1, last_rejection: { reason_code: 'abandoned', reason: 'hvac_started' }, last_skip: { reason_code: 'abandoned', reason: 'hvac_started' } }) };
  const text = await analysisCard(ENGINES(), health);
  assert.match(text, /Passive windows\s+ended normally: 0 · skipped: 1 · last skipped: Measurement interrupted/, text);
});

await check('the last reason shown is the last real skip even when the newest event is an end (F3)', async () => {
  const health = { passive_decay: H({ attempts: 2, committed: 5, ended: 3, rejections: { stretch_ended: 3, ols_bad_fit: 1 }, skips: { ols_bad_fit: 1 }, skipped: 1,
    last_rejection: { reason_code: 'stretch_ended' }, last_skip: { reason_code: 'ols_bad_fit' } }) };
  const text = await analysisCard(ENGINES(), health);
  assert.match(text, /Passive windows\s+ended normally: 3 · skipped: 1 · last skipped: Reading was too noisy to trust/, text);
  assert.doesNotMatch(text, /last skipped: stretch_ended/, text);
});

await check('the skipped total comes from the server (the page does not subtract the ends)', async () => {
  const health = { hvac_heat: H({ attempts: 9, committed: 1, rejections: { cycle_too_short: 8 }, ended: 5, skipped: 3, last_skip: { reason_code: 'cycle_too_short' } }) };
  assert.match(await analysisCard(ENGINES(), health), /Heating cycles\s+1 kept, 3 skipped/);
});

async function debugText(engines, pipeline) {
  const payloads = { automation_state: { thermal_pipeline: pipeline, unit: 'celsius' }, engines, event_log: { events: [] }, backtest: {} };
  const b = await boot('nd_debug.js', payloads, 'celsius');
  b.mods.debug.refresh();
  await new Promise((r) => setTimeout(r, 20));
  return b.els['dbg-groups'].innerHTML.replace(/<[^>]+>/g, '|').replace(/\|+/g, '| ');
}

await check('Debug: v3 rows carry their unit and the degree rates are converted', async () => {
  const text = await debugText(ENGINES(), { pending: [], rejection_log_counts: {} });
  assert.match(text, /v3 k_solar.*?\| 2 °C\/h \(medium\)/s, text);
  assert.match(text, /heat 4\.166 · cool -3\.333 °C\/h \(high\)/, text);
  assert.match(text, /v3 k_passive.*?\| -0\.05 \/h \(high\)/s, text);
});

await check('Debug: the rolling list is not a lifetime count; stretch ends are "ended", not "skipped"', async () => {
  const text = await debugText(ENGINES(), { pending: [], rejection_log_counts: { passive_decay: 100, hvac_heat: 3 }, rejection_log_ended: { passive_decay: 100 }, rejection_log_cap: 100 });
  assert.match(text, /ended passive_decay/, text);
  assert.doesNotMatch(text, /skipped passive_decay/, text);
  assert.match(text, /skipped hvac_heat.*?\| 3\|/s, text);
  assert.match(text, /\| 100 or more\|/, text);
  assert.match(text, /not a lifetime total/, text);
});

await check('Debug: a missing degree rate stays a dash, never "0"', async () => {
  const e = ENGINES({ k_active_hvac: { active: true, value: { heat: null, cool: -6.0 }, confidence: 'low' } });
  const text = await debugText(e, { pending: [], rejection_log_counts: {} });
  assert.match(text, /heat — · cool -3\.333 °C\/h/, text);
});

console.log('learning_display_1775: ' + n + ' checks passed');
