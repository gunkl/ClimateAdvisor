// Analysis tab redesign (a weekly check-in with detail on demand): the headline tiles, the Days row (all three days,
// a row hidden only when empty on all three, a stacked list per day for phones), Promises missed listing every miss of
// the last 30 days with what the household can do, the row summaries, and the Rooms card's one steering sentence that
// follows the same numbers as the Status tab (sleep, away, rooms steering). Runs the shipped nd_analysis.js and
// nd_rooms.js (with the shared rooms renderer, ca_rooms_view.js) in a vm with a stub of the shell (ND) and the real CAI18N.
// Usage: node tests/analysis_redesign.mjs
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
  const store = { innerHTML: '', textContent: '', value: '', hidden: false, checked: false, disabled: false, open: false, title: '' };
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
const plain = (html) => html.replace(/<[^>]+>/g, ' ').replace(/&#39;/g, "'").replace(/\s+/g, ' ').trim();
const tick = () => new Promise((r) => setTimeout(r, 30));

async function bootAnalysis(payloads, status, lang) {
  const rt = loadRuntime({ hassLanguage: lang });
  await rt.CAI18N.init({});
  const els = {};
  const mods = {};
  const ND = {
    unit: 'fahrenheit', mods, zone: 'z1', active: 'analysis', status: status || {},
    $: (id) => (els[id] = els[id] || sink()),
    esc: rt.CAI18N.esc,
    sym: (u) => (u === 'celsius' || u === '°C' ? '°C' : '°F'),
    isC: () => false,
    num: (v, d) => rt.CAI18N.fmt.number(Number(v), { minimumFractionDigits: d, maximumFractionDigits: d, useGrouping: false }),
    fToDisp: (f) => f, dFToDisp: (f) => f,
    fmtDateTime: (t) => 'AT ' + String(t).slice(0, 16),
    register: (name, mod) => { mods[name] = mod; },
    on() {}, emit() {}, iso: (t) => rt.CAI18N.esc(String(t)), toast() {}, isAdmin: () => true,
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
  vm.runInContext(fs.readFileSync(path.join(FRONTEND, 'nd_analysis.js'), 'utf8'), sb, { filename: 'nd_analysis.js' });
  mods.analysis.refresh();
  await tick();
  return { els, ND };
}

const LEARNING = {
  unit: 'fahrenheit',
  compliance: { status: 'active', comfort_score: 0.7, window_compliance: 0.69, window_compliance_denominator: 13, days_recorded: 20, window_days: 14,
    avg_daily_hvac_runtime_minutes: 90, avg_daily_thermostat_fan_only_runtime_minutes: 12, total_manual_overrides: 33 },
  yesterday_record: { date: '2026-11-01', day_type: 'cool', hvac_runtime_minutes: 143, comfort_violations_minutes: 230, manual_overrides: 1 },
  today_record: { date: '2026-11-02', day_type: 'cool', hvac_runtime_minutes: 20 },
  tomorrow_plan: { day_type: 'cold', hvac_mode: 'heat', pre_condition: true },
  suggestions: [],
};
const PS = {
  total_hits: 4, window_days: 30,
  promises: [{ promise: 'comfort_kept', hits: 3, last_hit: '2026-11-02T00:17:00' }, { promise: 'whf_sealed', hits: 1, last_hit: '2026-11-01T15:04:00' }],
  misses: [
    { promise: 'comfort_kept', ts: '2026-11-02T00:17:00', date: '2026-11-02', count: 1,
      msg: { key: 'notify.promise_p7_comfort_kept', params: { worst: '2°F', minutes: 52 } } },  // gitleaks:allow (i18n message key, not a secret)
    { promise: 'whf_sealed', ts: '2026-11-01T15:04:00', date: '2026-11-01', count: 1, msg: { key: 'notify.promise_p9_whf_sealed', params: { seconds: 177 } } },  // gitleaks:allow (i18n message key, not a secret)
    { promise: 'comfort_kept', ts: '2026-10-30T06:00:00', date: '2026-10-30', count: 1, msg: null },
    { promise: 'comfort_kept', ts: null, date: '2026-10-20', count: 1, msg: null },
  ],
  misses_not_listed: 0,
};

await check('five headline tiles; comfort over the last 14 days; the promises tile opens its row on this page', async () => {
  const { els } = await bootAnalysis({ learning: LEARNING }, { promise_summary: PS });
  const html = els['an-kpis'].innerHTML;
  assert.equal((html.match(/class="tile tile-link"/g) || []).length, 5, html);
  const text = plain(html);
  assert.match(text, /Comfort score, last 14 days 70% of the time in your comfort range · 20 days recorded/, text);
  assert.match(text, /Runtime per day 90 min heating and cooling, last 14 days · fan only 12 min/, text);
  // Issue #1939: every tile is one link to its detail (the shared ND.cardLink)
  assert.match(html, /<a class="tile tile-link" id="an-kpi-promises" href="#analysis\/an-d-prom" data-go-tab="analysis" data-go="an-d-prom"/, html);
  assert.match(html, /id="an-kpi-comfort" href="#analysis\/an-d-days"/, html);
  assert.match(html, /id="an-kpi-window" href="#analysis\/an-d-days"/, html);
  assert.match(html, /id="an-kpi-runtime" href="#analysis\/an-d-ran"/, html);
  assert.match(html, /id="an-kpi-manual" href="#debug\/debug-events" data-go-tab="debug" data-go="debug-events" data-go-filter="manual"/, html);
  assert.match(text, /Promises missed 4 last 30 days Promises missed Opens Promises missed on the Analysis tab/, text);
  assert.doesNotMatch(text, /see which/, 'the whole tile is the link: no link words in it');
  assert.doesNotMatch(text, /Prediction error/, 'the 4 h miss moved to the Prediction accuracy row');
});

await check('before any day is recorded the tiles name the 14-day window, never "last 0 days"', async () => {
  const fresh = { ...LEARNING, compliance: { status: 'collecting', days_recorded: 0 } };
  const { els } = await bootAnalysis({ learning: fresh }, { promise_summary: null });
  const text = plain(els['an-kpis'].innerHTML);
  assert.doesNotMatch(text, /last 0 days/, text);
  assert.match(text, /Comfort score, last 14 days/, text);
});

await check('Promises missed lists every miss of the last 30 days with its time, what happened and what to do', async () => {
  const { els } = await bootAnalysis({ learning: LEARNING }, { promise_summary: PS });
  const html = els['an-promises'].innerHTML;
  const text = plain(html);
  assert.match(text, /Keep the house in your comfort range missed 3 times/, text);
  assert.match(text, /AT 2026-11-02T00:17 — The house stayed 2°F outside your comfort range for 52 minutes while Climate Advisor was in control\./, text);
  assert.match(text, /AT 2026-10-30T06:00 — No details were recorded\./, text);
  assert.match(text, /Oct 20: missed once \(the time was not recorded\)/, text);
  assert.match(text, /What you can do: if this happens often, check that doors and windows were closed/, text);
  assert.match(text, /Whole-house fan off when every door and window is closed missed once/, text);
  assert.match(text, /The whole-house fan ran 177 seconds with every door and window closed\./, text);
  assert.match(text, /check that each door and window sensor reads correctly/, text);
  assert.equal((html.match(/<li><span class="when">/g) || []).length, 3, 'every timed miss is a line: ' + html);
  assert.ok(text.indexOf('Keep the house') < text.indexOf('Whole-house fan off'), 'newest miss first');
  assert.match(text, /Kept in the last 30 days · 7 promises/, text);
  assert.doesNotMatch(text, /The AC never runs/, 'the AC / fan overlap has its own alert path and is not counted here');
  assert.doesNotMatch(html, /notify\.|comfort_kept missed|entity|sensor\.\w/, html);
  assert.match(els['an-prom-sum'].textContent, /^4 misses in the last 30 days · last AT 2026-11-02T00:17$/);
});

await check('a miss of a promise that is Climate Advisor\'s own mistake says there is nothing to change', async () => {
  const ps = { total_hits: 1, promises: [{ promise: 'override_respected', hits: 1 }],
    misses: [{ promise: 'override_respected', ts: '2026-11-02T08:00:00', date: '2026-11-02', count: 1,
      msg: { key: 'notify.promise_p4_early_end', params: { target: 'thermostat', minutes: 20 } } }], misses_not_listed: 2 };  // gitleaks:allow (i18n message key, not a secret)
  const { els } = await bootAnalysis({ learning: LEARNING }, { promise_summary: ps });
  const text = plain(els['an-promises'].innerHTML);
  assert.match(text, /Your manual change is not undone before its grace time ends/, text);
  assert.match(text, /Nothing for you to change: this is Climate Advisor['’]s own mistake\./, text);
  assert.match(text, /2 older misses are not listed\./, text);
});

await check('no misses: the row says none and every promise is listed as kept', async () => {
  const { els } = await bootAnalysis({ learning: LEARNING }, { promise_summary: null });
  assert.match(plain(els['an-promises'].innerHTML), /None missed in the last 30 days\..*Kept in the last 30 days · 9 promises/);
  assert.equal(els['an-prom-sum'].textContent, 'none in the last 30 days');
});

await check('Days: all three days, a row hidden only when empty on all three, a list per day for phones, a summary', async () => {
  const { els } = await bootAnalysis({ learning: LEARNING }, {});
  const html = els['an-days'].innerHTML;
  assert.match(html, /<div class="days-desk"><table class="days3">/, html);
  assert.equal((html.match(/<section class="day4">/g) || []).length, 3, 'one stacked list per day');
  const desk = html.slice(0, html.indexOf('days-phone'));
  assert.match(plain(desk), /Plan for the system/, desk);
  assert.match(plain(desk), /Warm-up or cool-down ahead of time/, desk);
  assert.doesNotMatch(plain(desk), /Away minutes/, 'empty on all three days: hidden');
  assert.match(plain(desk), /Estimated cost/, desk);
  // the phone list leaves out a value that is empty that day, but keeps the row on the days that have it
  const tomorrow = html.slice(html.lastIndexOf('<section class="day4">'));
  assert.doesNotMatch(plain(tomorrow), /HVAC runtime|Heating and cooling runtime/i, tomorrow);
  assert.equal(els['an-days-sum'].textContent,
    'Yesterday: 143 min of heating or cooling, outside your comfort range 16% of the day · tomorrow: warm-up or cool-down ahead of time planned');
});

await check('the row summaries: How it ran, Your house, Reports', async () => {
  const events = { diagnostics: { control_quality: { windows: { '24h': {
    runtime: { heating: { minutes: 99, runs: 6, median_run_minutes: 13, short_runs_lt_10m: 3 }, cooling: { minutes: 0 } },
    mode_changes: { count: 8 }, misarmed: { minutes: 0 }, run_context: { heating_minutes_house_losing_heat: 99 },
    would_have_deferred: { heating_minutes: 0 }, settling_guard: { hold_episodes: 0 },
    prediction_error: { horizons: { '30m': { mean_abs_f: 1.0, mean_signed_f: 0.4 } }, archive_lead: null } } } } } };
  const engines = { unit: 'fahrenheit', k_passive: { active: true, value: 0.0235, confidence: 'high' }, decisions: [] };
  const reports = [{ timestamp: '2026-10-30T17:25:00Z', report_type: 'investigation', result: {} }, { timestamp: '2026-10-21T14:18:00Z', result: {} }];
  const { els } = await bootAnalysis({ learning: LEARNING, event_log: events, engines, investigation_reports: reports }, {});
  const q = els['an-cq-sum'].textContent;
  assert.equal(q, 'Heating 99 min in 6 runs · 3 short runs · never in the wrong mode');
  assert.match(plain(els['an-cq'].innerHTML), /Time in the wrong mode cooling set while the house was too cool, or heating while too warm 0 min/);
  assert.match(plain(els['an-pe'].innerHTML), /30 min 1\.0° \(runs 0\.4° warm\)/);
  assert.match(els['an-model-sum'].textContent, /^Holds heat well/);
  assert.match(plain(els['an-model'].innerHTML), /Drift toward outdoors with everything closed: 2\.35% of the gap an hour/);
  assert.match(els['an-rep-sum'].textContent, /^2 saved · last Oct 30$/);
});

// ------------------------------------------------------------------------------------------------- Rooms card
async function bootRooms(status) {
  const rt = loadRuntime({});
  await rt.CAI18N.init({});
  const els = {};
  const ND = {
    active: 'analysis', unit: 'fahrenheit', zone: 'z1', status,
    $: (id) => (els[id] = els[id] || { id, innerHTML: '', textContent: '', hidden: false }),
    esc: rt.CAI18N.esc,
    sym: (u) => (u === 'celsius' || u === '°C' ? '°F' : '°F'),
    num: (v, d) => rt.CAI18N.fmt.number(Number(v), { minimumFractionDigits: d, maximumFractionDigits: d, useGrouping: false }),
    text: (o, f) => (o && o[f]) || '',
    on() {}, api: async () => ({}),
  };
  const sb = rt.sandbox;
  Object.assign(ND, coreHelpers(sb)); sb.ND = ND; sb.window = sb; sb.CAI18N = rt.CAI18N;
  for (const f of ['ca_warn.js', 'ca_rooms_view.js', 'nd_rooms.js']) vm.runInContext(fs.readFileSync(path.join(FRONTEND, f), 'utf8'), sb, { filename: f });
  return ND.rooms;
}
const roomsPayload = (steering) => ({
  unit: 'fahrenheit', window_days: 7, min_hours: 6, limit: 1.5, zone_hvac_action: 'heating', bedroom_room_id: 'bed', wake_time: '06:04',
  rooms: [
    { id: 'liv', name: 'Living', state: 'satisfied', temperature: 69, heating: null, cooling: null, trend: [] },
    { id: 'bed', name: 'Bedroom', state: 'satisfied', temperature: 66, heating: null, cooling: null, trend: [] },
  ],
  steering,
});
const steering = (over) => Object.assign({
  active: false, reason: 'bedroom_sensor', loop_state: null, group: 'heating', comfort_target: 66, setpoint: 70, offset: 0,
  groups: { heating: { average: 67, target: 68, active_ids: ['liv'], used_ids: ['liv'] } },
  rooms: [{ id: 'liv', drives: 'heat' }], history: { hours: 24, start: '2026-01-14T14:00:00Z', end: '2026-01-15T14:00:00Z', points: [] },
}, over);

// Issue #1930: the blue "Steering:" box is gone. Who steers now is a bar beside the room's name and a Steering pill on
// its suggestion, whose tooltip carries the reason and the numbers (from the payload's steering_now, or worked out
// from the steering snapshot on an older backend).
const tipText = (html) => [...html.matchAll(/<span class="wi-tip"[^>]*>([^<]*)<\/span>/g)].map((m) => m[1]).join(' | ');
await check('at night the bedroom is marked as steering, with the sleep reason in the pill tooltip', async () => {
  const rooms = await bootRooms({ sleep_indoor_sensor_active: true });
  const html = rooms.html(roomsPayload(steering()));
  assert.doesNotMatch(html, /steer-now|in-charge/, html);
  assert.match(html, /class="car-nm car-sn" data-room="bed"/, html);
  assert.doesNotMatch(html, /class="car-nm car-sn" data-room="liv"/, 'no room steers while the bedroom sensor is in charge');
  assert.match(tipText(html), /bedroom sensor|sleep/i, tipText(html));
  assert.doesNotMatch(plain(html).replace(/target offset/gi, ''), /offset/i, '"offset" names only the room\'s Target offset');
});

await check('away: no room is marked as steering and there is no pill', async () => {
  const rooms = await bootRooms({ current_setpoint: 62 });
  const html = rooms.html(roomsPayload(steering({ reason: 'away', setpoint: 62 })));
  assert.doesNotMatch(html, /steer-now|car-sn|car-pill|data-status=/, html);
});

await check('rooms steering: the steering rooms carry the bar and the pill; they count in the setup table', async () => {
  const rooms = await bootRooms({});
  const html = rooms.html(roomsPayload(steering({ active: true, reason: null, loop_state: 'tracking', comfort_target: 68, setpoint: 70, offset: 2 })));
  assert.match(html, /class="car-nm car-sn" data-room="liv"/, html);
  assert.match(tipText(html), /Living steers the thermostat now for heating\. Its reading is 67\.0°F, below the target of 68\.0°F\. The thermostat is set to 70\.0°F, 2\.0°F above its normal setting\./, tipText(html));
  assert.match(html, /data-status="counts"/, html);
});

console.log(`analysis_redesign: ${n} checks passed`);
