// Issue #1911: renders the shipped nd_settings.js (with the real CAI18N) for the settings_extra payloads the Python
// test builds, and prints the Settings tab's HTML for each as JSON, plus the tab's setting groups.
// Usage: node tests/settings_rooms_1911.mjs <input.json>
//   input: {"unit": "fahrenheit", "settings": [config rows], "cases": {"name": <settings_extra payload>}}
//   output: {"groups": [[id, [keys]]...], "html": {"name": "<set-groups innerHTML>"},
//            "week": {"name": {"hidden": bool, "html": "<set-week-body innerHTML>"}}}
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import { loadRuntime, FRONTEND } from './i18n_node_shim.mjs';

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

async function render(unit, settings, extra) {
  const rt = loadRuntime({});
  await rt.CAI18N.init({});
  const els = {};
  const mods = {};
  const payloads = { config: { settings }, settings_extra: extra, ai_status: {} };
  const ND = {
    unit, mods, zone: 'z1', active: 'none',
    $: (id) => (els[id] = els[id] || sink()),
    esc: rt.CAI18N.esc,
    warnIcon: (text) => '[!' + rt.CAI18N.esc(text) + ']',
    register: (name, mod) => { mods[name] = mod; },
    on() {}, emit() {},
    ls: { get: () => null, set() {} },
    api: async (p) => {
      const key = p.split('?')[0];
      if (!(key in payloads)) throw new Error('no payload for ' + key);
      return payloads[key];
    },
  };
  const sb = rt.sandbox;
  sb.ND = ND; sb.CAI18N = rt.CAI18N;
  sb.document = { getElementById: ND.$, querySelectorAll: () => [], createElement: () => sink(), addEventListener() {} };
  vm.runInContext(fs.readFileSync(path.join(FRONTEND, 'nd_settings.js'), 'utf8'), sb, { filename: 'nd_settings.js' });
  await mods.settings.refresh();
  const week = { hidden: els['set-week'].hidden, html: els['set-week-body'].innerHTML }; // Issues #2004/#2008
  return { html: els['set-groups'].innerHTML, groups: ND.SETTING_GROUPS, week };
}

const input = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));
const out = { html: {}, week: {}, groups: null };
for (const [name, extra] of Object.entries(input.cases)) {
  const r = await render(input.unit || 'fahrenheit', input.settings || [], extra);
  out.html[name] = r.html;
  out.week[name] = r.week;
  out.groups = r.groups;
}
process.stdout.write(JSON.stringify(out));
