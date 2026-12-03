// The one shared engine-name helper, CAI18N.engineName(id): v4 and the radiator / underfloor model have catalog names
// (the same text in every key family the pages used before), any other id is shown as sent.
// Usage: node tests/engine_name_f6.mjs
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { loadRuntime, FRONTEND } from './i18n_node_shim.mjs';

const cat = (lang) => JSON.parse(fs.readFileSync(path.join(FRONTEND, 'i18n', 'dashboard', lang + '.json'), 'utf8'));
const FAMILIES = {
  v4: ['dashboard.debug.engine_v4_name', 'dashboard.chart.series.engine_v4', 'dashboard.pa.engine.v4_name'],
  emitter: ['dashboard.debug.engine_emitter_name', 'dashboard.chart.series.engine_emitter', 'dashboard.pa.engine.emitter_name'],
};
const langs = JSON.parse(fs.readFileSync(path.join(FRONTEND, 'i18n', 'index.json'), 'utf8')).languages;

let n = 0;
for (const lang of langs) {
  const rt = loadRuntime({ hassLanguage: lang });
  await rt.CAI18N.init({});
  const c = cat(lang);
  for (const id of ['v4', 'emitter']) {
    const want = c[FAMILIES[id][0]];
    assert.ok(want, lang + ' ' + id + ' has a catalog name');
    assert.equal(rt.CAI18N.engineName(id), want, lang + ' ' + id);
    // the three key families the pages used to read separately carry the same text
    for (const k of FAMILIES[id]) assert.equal(c[k], want, lang + ' ' + k);
    n++;
  }
  for (const id of ['v3', 'v5', 'none', '', 'constructor', '__proto__', 'toString']) {
    assert.equal(rt.CAI18N.engineName(id), id, lang + ' unknown id "' + id + '" is shown as sent');
  }
  assert.equal(rt.CAI18N.engineName(undefined), undefined);
  assert.equal(rt.CAI18N.engineName(null), null);
}
// English: the exact wording the pages showed before the helper existed.
{
  const rt = loadRuntime({});
  await rt.CAI18N.init({});
  assert.equal(rt.CAI18N.engineName('v4'), 'Standard model (v4)');
  assert.equal(rt.CAI18N.engineName('emitter'), 'Radiator / underfloor model');
}
console.log('engine name helper: ' + n + ' language/engine checks ok');
