// Analysis -> "How it ran, last 24 hours" with no history yet: the control-quality numbers are null, and the card says
// "not enough history" instead of showing text keys. Runs the shipped nd_analysis.js in a vm with the real CAI18N.
// Usage: node tests/analysis_no_history_1475.mjs
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import { loadRuntime, FRONTEND } from './i18n_node_shim.mjs';

const src = fs.readFileSync(path.join(FRONTEND, 'nd_analysis.js'), 'utf8');
const from = src.indexOf('function renderControl()');
const body = src.slice(from, src.indexOf('// ---------- promises missed', from));
assert.ok(from > 0 && body.length > 500);

const rt = loadRuntime({});
await rt.CAI18N.init({});
const T = (k, p) => rt.CAI18N.t('dashboard.analysis.' + k, p);

function run(q) {
  const els = {};
  const $ = (id) => (els[id] = els[id] || { innerHTML: '', textContent: '' });
  const sandbox = {
    $, T, cq24: () => q, D: { errs: [], acc: null, engines: null }, esc: String, iso: String, engLabel: String,
    setSum: (id, text) => { $(id).textContent = text; }, mins: (m) => String(m), ni: String, nf: (v) => String(v),
    ND: { dFToDisp: (f) => f }, Math,
  };
  vm.runInNewContext(body + '\nrenderControl();', sandbox);
  return Object.values(els).map((e) => e.innerHTML + e.textContent).join('\n');
}

const side = (v) => ({ minutes: v, runs: v, median_run_minutes: v, short_runs_lt_10m: v });
const quality = (v) => ({
  runtime: { heating: side(v), cooling: side(v) }, mode_changes: { count: v }, misarmed: { minutes: v },
  run_context: { heating_minutes_house_losing_heat: v }, would_have_deferred: { heating_minutes: v },
  settling_guard: { hold_episodes: v }, prediction_error: { horizons: {}, archive_lead: null },
});

const empty = run(quality(null));
assert.ok(!/dashboard\.|cq\./.test(empty), empty);
assert.ok(empty.includes(T('cq.not_enough')) && empty.includes(T('cq.not_available')), empty);
const ran = run(quality(0));  // a day on which nothing ran is history
assert.ok(!/dashboard\.|cq\./.test(ran), ran);
assert.ok(!ran.includes(T('cq.not_enough')) && ran.includes('plain-list'), ran);
console.log('ok');
