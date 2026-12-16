// Issue #1353 (R3a PR 5): the Rooms panel on the Analysis tab. Runs the shipped nd_rooms.js in a vm with a stub of the
// shell (ND) and the real CAI18N: the table, the advice words, both seasons, learning, Celsius, escaping, the sparkline,
// the section hiding for a zone with no rooms and the load / failure paths.
// Usage: node tests/rooms_panel_1353.mjs
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import { loadRuntime, FRONTEND } from './i18n_node_shim.mjs';

let n = 0;
async function check(name, fn) {
  try { await fn(); n++; } catch (e) { console.error('FAIL ' + name + ': ' + (e && e.stack || e)); process.exit(1); }
}

async function boot(opts = {}) {
  const rt = loadRuntime({ hassLanguage: opts.lang });
  await rt.CAI18N.init({});
  const els = {};
  const el = (id) => (els[id] = els[id] || { id, innerHTML: '', textContent: '', hidden: false });
  const handlers = {};
  const ND = {
    active: 'analysis', unit: 'fahrenheit', zone: 'z1',
    $: el, esc: rt.CAI18N.esc,
    sym: (u) => (u === 'celsius' || u === '°C' ? '°C' : '°F'),
    num: (v, d) => rt.CAI18N.fmt.number(Number(v), { minimumFractionDigits: d, maximumFractionDigits: d, useGrouping: false }),
    on: (ev, fn) => { (handlers[ev] = handlers[ev] || []).push(fn); },
    api: async (p) => { if (opts.fail) throw opts.fail; ND.calls.push(p); return opts.payload; },
    calls: [],
  };
  const sb = rt.sandbox;
  sb.ND = ND; sb.window = sb; sb.CAI18N = rt.CAI18N;
  vm.runInContext(fs.readFileSync(path.join(FRONTEND, 'nd_rooms.js'), 'utf8'), sb, { filename: 'nd_rooms.js' });
  return { ND, els, handlers, rooms: ND.rooms, CAI18N: rt.CAI18N };
}
const plain = (html) => html.replace(/<[^>]+>/g, ' ').replace(/\s+/g, ' ').trim();

const block = (hours, offset, advice) => ({ hours, offset, advice });
const room = (over) => Object.assign({ id: 'r1', name: 'Office', state: 'satisfied', temperature: 68.4, heating: null, cooling: null, trend: [] }, over);
const payload = (rooms, over) => Object.assign({ unit: 'fahrenheit', window_days: 7, min_hours: 6, limit: 1.5, zone_hvac_action: 'heating', rooms }, over);

await check('the advice words match the guide: open the register more, close it a bit, balanced', async () => {
  const b = await boot();
  const text = plain(b.rooms.html(payload([
    room({ id: 'a', name: 'Office', heating: block(12.3, -2.1, 'open_more') }),
    room({ id: 'b', name: 'Den', heating: block(12.3, 2.0, 'close_a_bit') }),
    room({ id: 'c', name: 'Hall', heating: block(12.3, 0.4, 'balanced') }),
  ])));
  assert.match(text, /Heating: Open the register more \(more airflow\)/, text);
  assert.match(text, /Heating: Close the register a bit \(less airflow\)/, text);
  assert.match(text, /Heating: Balanced, leave it as it is/, text);
  assert.match(text, /-2\.1°F \(12\.3\s?h observed\)/, text);
  assert.match(text, /\+2\.0°F/, text);
});

await check('heating and cooling are shown separately, each with its own advice', async () => {
  const b = await boot();
  const text = plain(b.rooms.html(payload([room({ heating: block(8, -2, 'open_more'), cooling: block(7, -2, 'close_a_bit') })])));
  assert.match(text, /Heating: Open the register more/, text);
  assert.match(text, /Cooling: Close the register a bit/, text);
});

await check('under six hours the room is still learning, with the hours so far', async () => {
  const b = await boot();
  const text = plain(b.rooms.html(payload([room({ heating: block(2.5, -3, 'learning') })])));
  assert.match(text, /Heating: Still learning \(2\.5\s?h of 6\s?h\)/, text);
  assert.doesNotMatch(text, /Open the register/, text);
});

await check('with no heating or cooling seen at all the panel says advice waits, per room and overall', async () => {
  const b = await boot();
  const text = plain(b.rooms.html(payload([room({})])));
  assert.match(text, /No heating or cooling has been observed yet\. Advice appears after 6\s?h of heating or cooling\./, text);
  assert.match(text, /Still learning: no heating or cooling seen yet/, text);
});

await check('demand states are words, not colours alone, and an unknown one reads as no reading', async () => {
  const b = await boot();
  const text = plain(b.rooms.html(payload([
    room({ id: 'a', state: 'heat_needed' }), room({ id: 'b', state: 'cool_needed' }), room({ id: 'c', state: 'unavailable', temperature: null }), room({ id: 'd', state: 'weird' }),
  ])));
  for (const w of ['Heat needed', 'Cool needed', 'No reading']) assert.match(text, new RegExp(w), text);
});

await check('Celsius zones show the unit the API sent', async () => {
  const b = await boot();
  const text = plain(b.rooms.html(payload([room({ temperature: 20.5, heating: block(9, -0.9, 'open_more') })], { unit: 'celsius', limit: 0.8 })));
  assert.match(text, /20\.5°C/, text);
  assert.match(text, /-0\.9°C \(9\s?h observed\)/, text);
});

await check('table is accessible: caption, column and row headers, an aria-labelled sparkline', async () => {
  const b = await boot();
  const html = b.rooms.html(payload([room({ name: 'Office', trend: [60, 61, null, 63, 64] })]));
  assert.match(html, /<caption class="sr-only">Rooms in this zone/, html);
  assert.equal((html.match(/<th scope="col">/g) || []).length, 7);
  assert.match(html, /<th scope="row">Office<\/th>/, html);
  assert.match(html, /<svg class="spark"[^>]*role="img" aria-label="Office: temperature over the last 7 days, from 60\.0°F to 64\.0°F"/, html);
  assert.equal((html.match(/<polyline/g) || []).length, 2, 'a gap breaks the line');
});

await check('a one-point segment is a dot and an empty trend says no readings', async () => {
  const b = await boot();
  assert.match(b.rooms.sparkline(room({ trend: [null, 65, null] }), payload([])), /<circle/);
  assert.match(plain(b.rooms.sparkline(room({ trend: [] }), payload([]))), /No readings/);
  assert.doesNotMatch(b.rooms.sparkline(room({ trend: [65, 65, 65] }), payload([])), /NaN/);
});

await check('a room name is escaped', async () => {
  const b = await boot();
  const html = b.rooms.html(payload([room({ name: '<img src=x onerror=alert(1)>', trend: [60, 61] })]));
  assert.doesNotMatch(html, /<img/, html);
  assert.match(html, /&lt;img/, html);
});

await check('render shows the section for a zone with rooms and hides it for one without', async () => {
  const b = await boot();
  b.rooms.render(payload([room({ heating: block(8, -2, 'open_more') })]));
  assert.equal(b.els['analysis-rooms'].hidden, false);
  assert.equal(b.els['an-rooms-sub'].textContent, 'Last 7 days');
  assert.match(b.els['an-rooms-how'].textContent, /1\.5°F or more away from the main sensor.*6\s?h/);
  b.rooms.render(payload([]));
  assert.equal(b.els['analysis-rooms'].hidden, true);
});

await check('load asks for rooms only while the Analysis tab is open, and a 404 / 503 leaves the section hidden', async () => {
  const b = await boot({ payload: payload([room({})]) });
  b.ND.active = 'status';
  await b.rooms.load();
  assert.deepEqual(b.ND.calls, []);
  b.ND.active = 'analysis';
  await b.rooms.load();
  assert.deepEqual(b.ND.calls, ['rooms']);
  assert.equal(b.els['analysis-rooms'].hidden, false);
  for (const status of [404, 503]) {
    const f = await boot({ fail: Object.assign(new Error('x'), { status }) });
    await f.rooms.load();
    assert.equal(f.els['analysis-rooms'].hidden, true);
  }
});

await check('a failure after the panel was shown is reported in the panel', async () => {
  const b = await boot({ payload: payload([room({})]) });
  await b.rooms.load();
  const failing = await boot({ fail: Object.assign(new Error('boom'), { status: 500 }) });
  failing.rooms.render(payload([room({})]));
  await failing.rooms.load();
  assert.match(plain(failing.els['an-rooms'].innerHTML), /Could not load the rooms: boom/);
});

await check('a zone switch hides the panel until the new zone answers; refresh events reload', async () => {
  const b = await boot({ payload: payload([room({})]) });
  await b.rooms.load();
  b.handlers.zone[0]();
  assert.equal(b.els['analysis-rooms'].hidden, true);
  for (const ev of ['refresh', 'state-changed', 'poll']) assert.equal(b.handlers[ev].length, 1);
});

await check('the panel renders in German and Arabic with no raw key', async () => {
  for (const lang of ['de', 'ar', 'ja']) {
    const b = await boot({ lang });
    const html = b.rooms.html(payload([room({ heating: block(8, -2, 'open_more'), cooling: block(2, 1, 'learning') })]));
    assert.doesNotMatch(html, /dashboard\.rooms/, lang + ': ' + html);
    assert.doesNotMatch(plain(html), /Open the register more/, lang + ' is translated');
  }
});

await check('a radiators or underfloor zone gets valve wording for heating; cooling and forced air keep the register words', async () => {
  const b = await boot();
  const rooms = [
    room({ id: 'a', name: 'Office', heating: block(12, -2.1, 'open_more'), cooling: block(8, -2, 'close_a_bit') }),
    room({ id: 'b', name: 'Den', heating: block(12, 2.0, 'close_a_bit') }),
  ];
  for (const system of ['radiators', 'underfloor']) {
    const text = plain(b.rooms.html(payload(rooms, { heating_system: system })));
    assert.match(text, /Heating: Turn this room.s radiator or floor-loop valve up a little/, system + text);
    assert.match(text, /Heating: Turn this room.s radiator or floor-loop valve down a little/, system + text);
    assert.match(text, /Cooling: Close the register a bit \(less airflow\)/, 'cooling keeps the register words: ' + text);
    assert.doesNotMatch(text, /Heating: (Open|Close) the register/, system + text);
  }
  for (const over of [{ heating_system: 'forced_air' }, {}]) {
    const text = plain(b.rooms.html(payload(rooms, over)));
    assert.match(text, /Heating: Open the register more \(more airflow\)/, text);
    assert.match(text, /Heating: Close the register a bit \(less airflow\)/, text);
    assert.doesNotMatch(text, /valve/, text);
  }
});

await check('balanced and learning read the same in every zone; the note names the valve only for radiators / underfloor', async () => {
  const b = await boot();
  const rooms = [room({ heating: block(12, 0.2, 'balanced'), cooling: block(2, 0, 'learning') })];
  for (const system of ['radiators', 'forced_air']) {
    const text = plain(b.rooms.html(payload(rooms, { heating_system: system })));
    assert.match(text, /Heating: Balanced, leave it as it is/, text);
    assert.match(text, /Cooling: Still learning/, text);
  }
  b.rooms.render(payload(rooms, { heating_system: 'underfloor' }));
  assert.match(b.els['an-rooms-note'].textContent, /never moves a valve, register or damper/);
  b.rooms.render(payload(rooms, { heating_system: 'forced_air' }));
  assert.match(b.els['an-rooms-note'].textContent, /never moves a register, vent or damper/);
});

await check('the valve wording is translated (no English left in German)', async () => {
  const b = await boot({ lang: 'de' });
  const html = b.rooms.html(payload([room({ heating: block(8, -2, 'open_more') })], { heating_system: 'radiators' }));
  assert.doesNotMatch(html, /dashboard\.rooms/, html);
  assert.doesNotMatch(plain(html), /valve/, plain(html));
  assert.match(plain(html), /ventil/i, plain(html));
});

await check('the table caption names valve advice for radiators / underfloor and register advice otherwise', async () => {
  const b = await boot();
  assert.match(b.rooms.html(payload([room({})], { heating_system: 'radiators' })), /<caption class="sr-only">[^<]*valve advice</);
  assert.match(b.rooms.html(payload([room({})], { heating_system: 'forced_air' })), /<caption class="sr-only">[^<]*register advice</);
});

await check('the offset columns say what they are, and Advice comes right after Comfort', async () => {
  const b = await boot();
  const html = b.rooms.html(payload([room({})]));
  const heads = [...html.matchAll(/<th scope="col">([^<]*)<\/th>/g)].map((m) => m[1]);
  assert.deepEqual(heads, ['Room', 'Now', 'Comfort', 'Advice', 'Offset while heating', 'Offset while cooling', 'Trend']);
});

await check('a zero offset never shows a minus sign or a plus sign', async () => {
  const b = await boot();
  const text = plain(b.rooms.html(payload([room({ heating: block(8, -0.04, 'balanced'), cooling: block(8, 0.02, 'balanced') })])));
  assert.match(text, /0\.0°F \(8\s?h observed\)/, text);
  assert.doesNotMatch(text, /[-+]0\.0/, text);
});

await check('#1353 step 4: the changes to make first are listed above the table, with why when the runs tell', async () => {
  const b = await boot();
  const html = b.rooms.html(payload([room({ heating: block(12, -3.2, 'open_more') })], {
    suggestions: [
      { room_id: 'r1', room: 'Office <b>', season: 'heating', advice: 'open_more', offset: -3.2, pattern: 'grows_on_long_runs' },
      { room_id: 'r2', room: 'Den', season: 'cooling', advice: 'close_a_bit', offset: -2.0, pattern: 'steady' },
    ],
  }));
  const text = plain(html);
  assert.ok(html.indexOf('rooms-top') < html.indexOf('<table'), 'the list comes first');
  assert.match(text, /Start with these/, text);
  assert.match(text, /Office &lt;b&gt;, Heating: Open the register more \(more airflow\); offset -3\.2°F/, text);
  assert.match(text, /The gap grows on long runs/, text);
  assert.match(text, /Den, Cooling: Close the register a bit/, text);
  assert.match(text, /check the register, or look for something blocking it/, text);
  const none = b.rooms.html(payload([room({ heating: block(12, 0.2, 'balanced') })], { suggestions: [] }));
  assert.doesNotMatch(none, /rooms-top/);
  const noWhy = b.rooms.html(payload([room({})], { suggestions: [{ room: 'Hall', season: 'heating', advice: 'open_more', offset: -2, pattern: null }] }));
  assert.doesNotMatch(noWhy, /class="why"/);
});

await check('#1587 step 2: an empty room says so, and the minutes outside its own target today show when there are some', async () => {
  const b = await boot();
  const text = plain(b.rooms.html(payload([
    room({ id: 'a', name: 'Guest', state: 'satisfied', in_use: false, minutes_outside_target: 0 }),
    room({ id: 'b', name: 'Kids', state: 'heat_needed', in_use: true, minutes_outside_target: 95 }),
    room({ id: 'c', name: 'Hall' }),
  ])));
  assert.match(text, /Guest .*Satisfied Not in use/, text);
  assert.match(text, /Kids .*Heat needed 1\.6\s?h outside its target today/, text);
  assert.doesNotMatch(text, /Hall .*outside its target/, text);
  const de = await boot({ lang: 'de' });
  assert.match(plain(de.rooms.html(payload([room({ in_use: false, minutes_outside_target: 30 })]))), /Nicht in Benutzung Heute 30\s?Min\. außerhalb seines Ziels/);
});

// Issue #1587 step 4: the blower balancing section (whether running the blower on its own evens out the rooms).
const verdicts = (over) => {
  const out = {};
  for (const season of ['heating', 'cooling']) for (const w of ['closed', 'open']) for (const since of ['after_run', 'under_30', '30_120', 'longer']) {
    out[season + '|' + w + '|' + since] = { verdict: 'unknown', runs: 0, mean_f: null, vacation_only: false };
  }
  return Object.assign(out, over);
};
const blowerPayload = (bb) => payload([room({})], { blower_balance: bb });

await check('blower section: the situation now, each measured situation and its verdict', async () => {
  const b = await boot();
  const text = plain(b.rooms.html(blowerPayload({
    learning: true, context: 'heating|closed|longer', trial: null, trials_today: 0, runs_needed: 5,
    verdicts: verdicts({
      'heating|closed|longer': { verdict: 'helps', runs: 6, mean_f: 0.9, vacation_only: false },
      'heating|open|after_run': { verdict: 'no_help', runs: 5, mean_f: 0.1, vacation_only: false },
      'cooling|closed|30_120': { verdict: 'unknown', runs: 2, mean_f: 0.4, vacation_only: true },
    }),
  })));
  assert.match(text, /Running the blower on its own/, text);
  assert.match(text, /Right now \(heating season, doors and windows closed, over 2 hours after heating or cooling\): it helps: the rooms come 0\.9°F closer on average/, text);
  assert.match(text, /heating season, a door or window open, after-run fan: it doesn(&#39;|')t help/, text);
  assert.match(text, /cooling season, doors and windows closed, 30 minutes to 2 hours after heating or cooling: not known yet \(2 of 5 runs measured\) \(learned on vacation only\)/, text);
  assert.doesNotMatch(text, /under 30 minutes/, 'situations never measured are not listed: ' + text);
});

await check('blower section: a test running, nothing measured, learning off, no forced-air thermostat, Celsius', async () => {
  const b = await boot();
  let text = plain(b.rooms.html(blowerPayload({
    learning: true, context: null, trial: { since: '2026-01-15T12:00:00+00:00', until: '2026-01-15T12:15:00+00:00', context: 'heating|closed|longer' },
    trials_today: 1, runs_needed: 5, verdicts: verdicts({}),
  })));
  assert.match(text, /A blower test is running until \S/, text);
  assert.match(text, /No blower runs measured yet\./, text);
  assert.doesNotMatch(text, /Right now/, text);
  text = plain(b.rooms.html(blowerPayload({ learning: false })));
  assert.match(text, /Blower balancing learning is off\./, text);
  text = plain(b.rooms.html(blowerPayload(null)));
  assert.doesNotMatch(text, /blower/i, text);
  const html = b.rooms.html(payload([room({})], { unit: 'celsius', blower_balance: {
    learning: true, context: 'heating|closed|longer', trial: null, trials_today: 0, runs_needed: 5,
    verdicts: verdicts({ 'heating|closed|longer': { verdict: 'helps', runs: 5, mean_f: 1.8, vacation_only: false } }),
  } }));
  assert.match(plain(html), /1\.0°C closer/, html);
});

await check('blower section renders in German, Arabic and Japanese with no raw key', async () => {
  for (const lang of ['de', 'ar', 'ja']) {
    const b = await boot({ lang });
    const html = b.rooms.html(blowerPayload({
      learning: true, context: 'cooling|open|under_30', trial: null, trials_today: 0, runs_needed: 5,
      verdicts: verdicts({ 'cooling|open|under_30': { verdict: 'unknown', runs: 1, mean_f: 0.2, vacation_only: false } }),
    }));
    assert.doesNotMatch(html, /dashboard\.rooms/, lang + ': ' + html);
    assert.doesNotMatch(plain(html), /Running the blower/, lang + ' is translated');
  }
});

// Issue #1587 step 5: Climate Advisor's balancing runs on the panel.
await check('blower section: balancing runs on or off, a balancing run running, the blower would help now', async () => {
  const b = await boot();
  const base = { learning: true, context: 'heating|closed|longer', trial: null, trials_today: 0, runs_needed: 5, verdicts: verdicts({}) };
  let text = plain(b.rooms.html(blowerPayload(Object.assign({}, base, {
    runs: true, would_help: true,
    balancing: { since: '2026-01-15T12:00:00+00:00', until: '2026-01-15T12:30:00+00:00', context: 'heating|closed|longer' },
  }))));
  assert.match(text, /Where it helps, Climate Advisor runs the blower while you are home when the rooms drift apart\./, text);
  assert.match(text, /The blower is running to even out the rooms, until \S+.* at the latest\./, text);
  assert.doesNotMatch(text, /would even out/, 'the running line replaces the would-help line: ' + text);
  text = plain(b.rooms.html(blowerPayload(Object.assign({}, base, { runs: false, would_help: true, balancing: null }))));
  assert.match(text, /Blower balancing runs are off: Climate Advisor only learns\./, text);
  assert.match(text, /Running the blower now would even out the rooms\./, text);
  text = plain(b.rooms.html(blowerPayload(Object.assign({}, base, { runs: true, would_help: false, balancing: null }))));
  assert.doesNotMatch(text, /would even out|is running to even/, text);
  text = plain(b.rooms.html(blowerPayload(base)));  // a step 4 payload: no runs line
  assert.doesNotMatch(text, /Blower balancing runs|Where it helps/, text);
  for (const lang of ['de', 'ar', 'ja']) {
    const t = await boot({ lang });
    const html = t.rooms.html(blowerPayload(Object.assign({}, base, {
      runs: false, would_help: true, balancing: null,
    })));
    assert.doesNotMatch(html, /dashboard\.rooms/, lang + ': ' + html);
    assert.doesNotMatch(plain(html), /would even out|only learns/, lang + ' is translated');
  }
});

// Issue #1903: the Steering section (display only), for a zone with at least one steering room.
const steerRooms = [
  room({ id: 'a', name: 'Living', in_use: true, settings: { target_offset: 0, priority: 'high', in_use_entity: null, balance: true, balance_entity: null } }),
  room({ id: 'b', name: 'Kitchen', in_use: false, settings: { target_offset: -2, priority: 'normal', in_use_entity: 'binary_sensor.k', balance: true, balance_entity: null } }),
  room({ id: 'c', name: 'Upstairs', in_use: null, settings: { target_offset: 1.5, priority: 'low', in_use_entity: null, balance: true, balance_entity: null } }),
];
const group = (average, target, active, used) => ({ average, target, active_ids: active, used_ids: used });
const history = (points) => ({ hours: 24, start: '2026-01-14T14:00:00+00:00', end: '2026-01-15T14:00:00+00:00', points });
const steer = (over) => Object.assign({
  active: true, reason: null, loop_state: 'clamped', group: 'heating',
  comfort_target: 68.0, setpoint: 72.0, offset: 4.0,
  groups: { heating: group(64.0, 68.0, ['a', 'b'], ['a']), cooling: group(74.0, 76.0, ['c'], ['c']) },
  rooms: [{ id: 'a', drives: 'heat' }, { id: 'b', drives: 'heat' }, { id: 'c', drives: 'cool' }],
  history: history([
    { ts: '2026-01-14T14:00:00+00:00', setpoint: 68.0, push: 0 },
    { ts: '2026-01-15T12:00:00+00:00', setpoint: 70.0, push: 2.0 },
    { ts: '2026-01-15T12:30:00+00:00', setpoint: 72.0, push: 4.0 },
  ]),
}, over);

await check('steering on: the group, the rooms that count, the combined reading, the push and the 24-hour lines', async () => {
  const b = await boot();
  const html = b.rooms.html(payload(steerRooms, { steering: steer() }));
  const text = plain(html);
  assert.match(text, /Steering the thermostat/, text);
  assert.match(text, /On: the heating group is steering the thermostat\./, text);
  assert.match(text, /Pushed as far as it is allowed to go\./, text);
  assert.match(text, /Heating group: 64\.0°F combined, target 68\.0°F/, text);
  assert.doesNotMatch(text, /Cooling group:/, 'only the group steering is shown: ' + text);
  assert.match(text, /Thermostat set to 72\.0°F, normal comfort target 68\.0°F: pushed \+4\.0°F/, text);
  assert.match(text, /Living Heating High Yes 0\.0°F Counts/, text);
  assert.match(text, /Kitchen Heating Normal No -2\.0°F Not counted now/, text);
  assert.match(text, /Upstairs Cooling Low — \+1\.5°F In the other group/, text);
  assert.match(html, /data-room="a" data-status="counts"/);
  assert.match(text, /Push, last 24 hours 0\.0°F to \+4\.0°F/, text);
  assert.match(text, /Thermostat setting, last 24 hours 68\.0°F to 72\.0°F/, text);
  assert.match(html, /id="rooms-steer-push-line"[\s\S]*aria-label="How far the thermostat was pushed from the normal target over the last 24 hours, from 0\.0°F to \+4\.0°F"/);
  assert.match(html, /<path [^>]*d="M0\.0 [\d.]+ H220\.0 V[\d.]+ H225\.0 V[\d.]+ H240"/, 'a stepped line placed by time: ' + html);
  assert.match(text.replace(/&#39;/g, "'"), /The push shows only the rooms' steering, not the bedroom sensor's at night/, text);
  assert.doesNotMatch(html, /rooms-steer-history-gap/, 'every point recorded: no gap note ' + html);
});

// Issue #1903 follow-up: points from before the rooms' push was recorded (push null) are a gap, never 0.
await check("steering: the rooms' push before it was recorded is a gap with a note; none yet keeps the setting line", async () => {
  const b = await boot();
  const html = b.rooms.html(payload(steerRooms, { steering: steer({ history: history([
    { ts: '2026-01-14T14:00:00+00:00', setpoint: 70.0, push: null },
    { ts: '2026-01-15T12:00:00+00:00', setpoint: 70.0, push: 2.0 },
    { ts: '2026-01-15T12:30:00+00:00', setpoint: 72.0, push: 4.0 },
  ]) }) }));
  const text = plain(html).replace(/&#39;/g, "'");
  assert.match(html, /id="rooms-steer-push-line"[\s\S]*?<path [^>]*d="M220\.0 [\d.]+ H225\.0 V[\d.]+ H240"/, 'the push starts at its first recorded point: ' + html);
  assert.match(text, /Push, last 24 hours 0\.0°F to \+4\.0°F/, "the range is the recorded values and 0: " + text);
  assert.match(html, /id="rooms-steer-setpoint-line"[\s\S]*?d="M0\.0 /, 'the setting line still starts at the window start: ' + html);
  assert.match(text, /Times before the rooms' push was recorded are left blank\./, text);
  // a gap in the middle ends the line and starts it again
  const mid = b.rooms.html(payload(steerRooms, { steering: steer({ history: history([
    { ts: '2026-01-14T14:00:00+00:00', setpoint: 68.0, push: 0 },
    { ts: '2026-01-15T12:00:00+00:00', setpoint: 70.0, push: null },
    { ts: '2026-01-15T12:30:00+00:00', setpoint: 72.0, push: 4.0 },
  ]) }) }));
  assert.match(mid, /id="rooms-steer-push-line"[\s\S]*?d="M0\.0 [\d.]+ H220\.0 M225\.0 [\d.]+ H240"/, mid);
  // nothing recorded yet: the push figure says so, the setting line is still drawn
  const none = b.rooms.html(payload(steerRooms, { steering: steer({ history: history([
    { ts: '2026-01-14T14:00:00+00:00', setpoint: 68.0, push: null },
    { ts: '2026-01-15T12:30:00+00:00', setpoint: 72.0, push: null },
  ]) }) }));
  const noneText = plain(none).replace(/&#39;/g, "'");
  assert.match(noneText, /The rooms' push has not been recorded yet\./, noneText);
  assert.match(noneText, /Thermostat setting, last 24 hours 68\.0°F to 72\.0°F/, noneText);
  assert.doesNotMatch(noneText, /No thermostat settings were recorded/, noneText);
  for (const lang of ['de', 'ar', 'ja', 'zh-Hant']) {
    const t = await boot({ lang });
    const out = t.rooms.html(payload(steerRooms, { steering: steer({ history: history([
      { ts: '2026-01-14T14:00:00+00:00', setpoint: 68.0, push: null },
      { ts: '2026-01-15T12:30:00+00:00', setpoint: 72.0, push: null },
    ]) }) }));
    assert.doesNotMatch(out, /dashboard\.rooms/, lang + ': ' + out);
    assert.doesNotMatch(plain(out), /has not been recorded|left blank|shows only the rooms/, lang + ' is translated');
  }
});

await check('steering off: every reason reads as a plain sentence, never a code', async () => {
  const b = await boot();
  const expected = {
    automation_off: /Off now: Climate Advisor's automation is turned off\./,
    observe_only: /Off now: this zone is set to observe only\./,
    thermostat_mode: /Off now: the thermostat is not set to heat or cool\./,
    occupant_change: /you changed the thermostat/, override: /a manual override is on/, away: /away or vacation/,
    door_window_pause: /paused for an open window or door/, fan: /a fan or open windows/, window_open: /a window or door is open/,
    debounce: /has just opened/, fireplace: /the fireplace is burning/, stand_down: /something else has the thermostat/,
    no_reading: /the room sensors are not reporting/, ending: /being taken off the thermostat/,
    bedroom_sensor: /the bedroom sensor steers during sleep/, no_room_now: /no room is set to steer at this time/,
    no_room_counts: /no room counts right now/, starting: /waiting for Climate Advisor's next heating or cooling setting/,
    some_new_code: /something else has the thermostat/,
  };
  for (const [reason, re] of Object.entries(expected)) {
    const text = plain(b.rooms.html(payload(steerRooms, { steering: steer({ active: false, reason, loop_state: null, offset: 0, setpoint: 68.0 }) })));
    assert.match(text.replace(/&#39;/g, "'"), re, reason + ': ' + text);
    assert.doesNotMatch(text, /On: the/, text);
  }
  const text = plain(b.rooms.html(payload(steerRooms, { steering: steer({ active: false, reason: 'away', loop_state: 'gated', offset: 0, setpoint: 68.0 }) })));
  assert.match(text, /Thermostat at the normal comfort target, 68\.0°F: not pushed/, text);
});

await check('steering off with no mode yet shows both groups; a room outside its hours is "not steering"', async () => {
  const b = await boot();
  const s = steer({ active: false, reason: 'starting', loop_state: null, group: null, comfort_target: null, setpoint: null, offset: 0,
    groups: { heating: group(null, 68.0, [], []), cooling: group(74.0, 76.0, ['c'], ['c']) } });
  const text = plain(b.rooms.html(payload(steerRooms, { steering: s })));
  assert.match(text, /Heating group: no combined reading now, target 68\.0°F/, text);
  assert.match(text, /Cooling group: 74\.0°F combined, target 76\.0°F/, text);
  assert.match(text, /Living Heating High Yes 0\.0°F Not steering at this time/, text);
  assert.match(text, /Upstairs Cooling Low — \+1\.5°F Counts/, text);
  assert.doesNotMatch(text, /Thermostat set to|normal comfort target,/, 'no comfort target yet: no push line ' + text);
});

await check('steering: no history, Celsius, no section without steering, translated with no raw key', async () => {
  const b = await boot();
  let text = plain(b.rooms.html(payload(steerRooms, { steering: steer({ history: history([]) }) })));
  assert.match(text, /No thermostat settings were recorded in the last 24 hours\./, text);
  const html = b.rooms.html(payload(steerRooms, { unit: 'celsius', steering: steer({ comfort_target: 20.0, setpoint: 22.0, offset: 2.0,
    groups: { heating: group(18.0, 20.0, ['a'], ['a']), cooling: group(null, 24.0, [], []) } }) }));
  assert.match(plain(html), /Heating group: 18\.0°C combined, target 20\.0°C/, html);
  assert.match(plain(html), /Thermostat set to 22\.0°C, normal comfort target 20\.0°C: pushed \+2\.0°C/, html);
  text = plain(b.rooms.html(payload(steerRooms, { steering: null })));
  assert.doesNotMatch(text, /Steering the thermostat/, text);
  text = plain(b.rooms.html(payload(steerRooms)));
  assert.doesNotMatch(text, /Steering the thermostat/, 'an older backend without the field: ' + text);
  for (const lang of ['de', 'ar', 'ja', 'zh-Hant']) {
    const t = await boot({ lang });
    for (const s of [steer(), steer({ active: false, reason: 'fireplace', loop_state: 'gated', offset: 0 }), steer({ history: history([]) })]) {
      const out = t.rooms.html(payload(steerRooms, { steering: s }));
      assert.doesNotMatch(out, /dashboard\.rooms/, lang + ': ' + out);
      assert.doesNotMatch(plain(out), /Steering the thermostat|Off now|Thermostat set to/, lang + ' is translated');
    }
  }
});

await check('steering: room names from the payload are escaped', async () => {
  const b = await boot();
  const rooms = [room({ id: 'x', name: '<img src=x onerror=alert(1)>', settings: { target_offset: 0, priority: 'normal' } })];
  const html = b.rooms.html(payload(rooms, { steering: steer({ rooms: [{ id: 'x', drives: 'both' }] }) }));
  assert.doesNotMatch(html, /<img/, html);
  assert.match(plain(html), /Heating and cooling/, html);
});

console.log('rooms_panel_1353: ' + n + ' checks passed');
