// Python / JS agreement (DRY review B): a payload built by the real Python code (passed as a JSON file) is rendered by the
// shipped nd_analysis.js (the learning-outcomes lines) or nd_settings.js (the engine rows), and the visible text is printed
// as JSON for the Python test to compare with. No rule is re-implemented here.
// Usage: node tests/py_js_agreement_dryb.mjs <payload.json>   ({ "mode": "health" | "settings" | "kpis", ... })
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import { loadRuntime, FRONTEND, coreHelpers } from './i18n_node_shim.mjs';

function sink() {
  const store = { innerHTML: '', textContent: '', value: '', hidden: false, checked: false };
  const proxy = new Proxy(function () { return proxy; }, {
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
    unit: 'fahrenheit', mods, zone: 'z1', active: 'none', handlers: {}, status: {},
    $: (id) => (els[id] = els[id] || sink()),
    esc: rt.CAI18N.esc,
    sym: () => '°F', isC: () => false,
    num: (v, d) => rt.CAI18N.fmt.number(Number(v), { minimumFractionDigits: d, maximumFractionDigits: d, useGrouping: false }),
    fToDisp: (f) => f, dFToDisp: (f) => f, fmtDateTime: (t) => String(t),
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
  return { els, mods };
}
const plain = (html) => html.replace(/<[^>]+>/g, '|').replace(/\|+/g, '| ');
const tick = () => new Promise((r) => setTimeout(r, 30));

const req = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));
if (req.mode === 'health') {
  const thermal = { unit: 'fahrenheit', observation_count_passive: 3, learning_health: req.health, confidence: 'high', confidence_k_passive: 'high' };
  const b = await boot('nd_analysis.js', { learning: {}, engines: { unit: 'fahrenheit', physics_eligible: true, decisions: [] }, event_log: { events: [] }, chart_data: { thermal_model: thermal } });
  b.mods.analysis.refresh();
  await tick();
  console.log(JSON.stringify({ text: plain(b.els['an-model'].innerHTML) }));
} else if (req.mode === 'settings') {
  const b = await boot('nd_settings.js', { config: { settings: req.settings }, settings_extra: { changed: {}, schedules: [] }, ai_status: {} });
  b.mods.settings.refresh();
  await tick();
  console.log(JSON.stringify({ text: plain(b.els['set-groups'].innerHTML) }));
} else {
  throw new Error('unknown mode ' + req.mode);
}
