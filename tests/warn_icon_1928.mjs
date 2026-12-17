// Issue #1928: the one warning look. Runs the shipped nd_core.js in a vm with the real CAI18N and checks ND.warnIcon
// (a real button named "Warning", described by an escaped role="tooltip") and the decorative ND.warnMark.
// Usage: node tests/warn_icon_1928.mjs
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import { loadRuntime, FRONTEND } from './i18n_node_shim.mjs';

let n = 0;
async function check(name, fn) {
  try { await fn(); n++; } catch (e) { console.error('FAIL ' + name + ': ' + (e && e.stack || e)); process.exit(1); }
}

async function boot(lang) {
  const rt = loadRuntime({ hassLanguage: lang });
  await rt.CAI18N.init({});
  const sb = rt.sandbox;
  sb.addEventListener = () => {};
  sb.CAI18N = rt.CAI18N;
  // Issue #1930: the helper lives in ca_warn.js (the page loads it first); ND.warnIcon / ND.warnMark delegate to it
  for (const f of ['ca_warn.js', 'nd_core.js']) vm.runInContext(fs.readFileSync(path.join(FRONTEND, f), 'utf8'), sb, { filename: f });
  return sb.ND;
}

await check('warnIcon is a real button with a translated name, described by a tooltip', async () => {
  const ND = await boot();
  const h = ND.warnIcon('The report was cut short.');
  assert.match(h, /^<span class="wi"><button type="button" class="wi-btn" aria-label="Warning" aria-describedby="(wi-tip-\d+)">/, h);
  const id = h.match(/aria-describedby="([^"]+)"/)[1];
  assert.match(h, new RegExp('<span class="wi-tip" role="tooltip" id="' + id + '" hidden>The report was cut short\\.</span>'), h);
  assert.match(h, /<svg class="wi-svg"[^>]*aria-hidden="true"/, h);
  // every icon gets its own tooltip id
  const id2 = ND.warnIcon('x').match(/aria-describedby="([^"]+)"/)[1];
  assert.notEqual(id, id2);
});

await check('warnIcon escapes its text', async () => {
  const ND = await boot();
  const h = ND.warnIcon('<img src=x onerror="alert(1)"> & \'quoted\'');
  assert.ok(!h.includes('<img'), h);
  assert.ok(h.includes('&lt;img src=x onerror=&quot;alert(1)&quot;&gt; &amp; '), h);
  assert.ok(!/'quoted'/.test(h), h);
  assert.match(ND.warnIcon(null), /role="tooltip" id="[^"]+" hidden><\/span>/);
});

await check('the button name is in the viewer language', async () => {
  const ND = await boot('de');
  assert.match(ND.warnIcon('x'), /aria-label="Warnung"/);
});

await check('warnMark is decorative: hidden from assistive technology, no button', async () => {
  const ND = await boot();
  const h = ND.warnMark();
  assert.match(h, /^<span class="wi-mark" aria-hidden="true"><svg/, h);
  assert.ok(!h.includes('<button'), h);
});

await check('CAWarn.info and CAWarn.tip share the tooltip: a real button, an escaped role="tooltip"', async () => {
  const sb = (await (async () => { const rt = loadRuntime({}); await rt.CAI18N.init({}); rt.sandbox.addEventListener = () => {}; rt.sandbox.CAI18N = rt.CAI18N;
    vm.runInContext(fs.readFileSync(path.join(FRONTEND, 'ca_warn.js'), 'utf8'), rt.sandbox, { filename: 'ca_warn.js' }); return rt.sandbox; })());
  const info = sb.CAWarn.info('Still <learning>');
  assert.match(info, /^<span class="wi wi-info"><button type="button" class="wi-btn" aria-label="More information" aria-describedby="wi-tip-\d+">/, info);
  assert.match(info, /role="tooltip" id="wi-tip-\d+" hidden>Still &lt;learning&gt;<\/span>/, info);
  const tip = sb.CAWarn.tip('<span class="car-pill">Steering</span>', 'Steering: why', 'Because "x"');
  assert.match(tip, /^<span class="wi wi-tipw"><button type="button" class="wi-btn" aria-label="Steering: why" aria-describedby="[^"]+"><span class="car-pill">Steering<\/span><\/button>/, tip);
  assert.match(tip, /hidden>Because &quot;x&quot;<\/span>/, tip);
  assert.match(sb.CAWarn.css, /\.wi-tip\{position:fixed/);
});

console.log('warn_icon_1928: ' + n + ' checks passed');
