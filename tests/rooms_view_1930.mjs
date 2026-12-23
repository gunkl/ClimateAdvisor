// Issue #1930: the shared Rooms renderer (ca_rooms_view.js) used by the Analysis tab and the Home Assistant card. Runs
// the shipped ca_warn.js + ca_rooms_view.js in a vm with the real CAI18N against tests/fixtures/rooms_view_1930.json
// (two seasons, a learning room, rooms steering by day, the bedroom sensor at night, a caution, a room not in use).
// Usage: node tests/rooms_view_1930.mjs
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import { loadRuntime, FRONTEND } from './i18n_node_shim.mjs';

const FIXTURE = JSON.parse(fs.readFileSync(new URL('./fixtures/rooms_view_1930.json', import.meta.url), 'utf8'));
const fixture = (over) => Object.assign(JSON.parse(JSON.stringify(FIXTURE)), over);

let n = 0;
async function check(name, fn) {
  try { await fn(); n++; } catch (e) { console.error('FAIL ' + name + ': ' + (e && e.stack || e)); process.exit(1); }
}
// Issue #1982: the page sits inside Home Assistant, whose zone (hass.config.time_zone) every clock time is shown in.
// The fixture's instants are written in UTC, so its Home Assistant is set to UTC: the checks then read the same
// whatever zone the host running them is in. zone null: no Home Assistant reachable.
async function boot(lang, zone = 'UTC') {
  const rt = loadRuntime({ hass: zone === null ? null : { language: lang || 'en', config: { time_zone: zone } } });
  await rt.CAI18N.init({});
  const sb = rt.sandbox;
  sb.CAI18N = rt.CAI18N;
  for (const f of ['ca_warn.js', 'ca_rooms_view.js']) vm.runInContext(fs.readFileSync(path.join(FRONTEND, f), 'utf8'), sb, { filename: f });
  return sb.CARoomsView;
}
// the visible text (tooltips are read with tipOf)
const plain = (html) => html.replace(/<span class="wi-tip"[^>]*>[^<]*<\/span>/g, '').replace(/<[^>]+>/g, ' ').replace(/&#39;/g, "'").replace(/\s+/g, ' ').trim();
// the markup of one suggestion line / one table row
const li = (html, id) => (html.match(new RegExp('<li class="car-ai" data-room="' + id + '">[\\s\\S]*?</li>')) || [''])[0];
const row = (html, label) => (html.match(new RegExp('<tr><th scope="row">' + label + '[\\s\\S]*?</tr>')) || [''])[0];
const tipOf = (html) => [...html.matchAll(/role="tooltip" id="[^"]+" hidden>([^<]*)</g)].map((m) => m[1].replace(/&#39;/g, "'"));

const V = await boot();

await check('the timeline: a heating-run row, one strip per room placed by time, the key right under it', async () => {
  const html = V.html(fixture());
  assert.equal((html.match(/<i class="car-run"/g) || []).length, 10, 'ten heating runs');
  assert.equal((html.match(/<div class="car-strip/g) || []).length, 5);
  assert.match(html, /aria-label="Livingroom, last 24 hours: below its target 9\s?h, in it 15\s?h, above it 0\s?min"/, html);
  assert.match(html, /<i class="car-s-below" style="inset-inline-start:25\.00%;width:12\.50%">/, 'the first stretch below its target is 6 am to 9 am');
  assert.ok(html.indexOf('class="car-key"') > html.indexOf('class="car-tl"') && html.indexOf('class="car-key"') < html.indexOf('<table'), 'the key sits under the chart');
  assert.match(plain(html.match(/class="car-key">[\s\S]*?<\/div>/)[0]), /Below its target In its target Above its target Not known Heating ran .*24-hour average Greyed: not in use now/);
  assert.match(html, /class="car-axis">.*Now<\/span><\/div>/);
});

await check('the steering line: red for a warmer push, blue for cooler, stronger for a bigger push, the amount on hover', async () => {
  const html = V.html(fixture());
  const liv = html.match(/data-room="liv"><span>Livingroom[\s\S]*?class="car-stl"[^>]*>([\s\S]*?)<\/div>/)[1];
  const segs = [...liv.matchAll(/<i class="(car-p[wc])" style="[^"]*opacity:([\d.]+)" title="([^"]*)"/g)].map((m) => [m[1], m[2], m[3]]);
  assert.deepEqual(segs.map((s) => s[0]), ['car-pw', 'car-pw', 'car-pc']);
  assert.ok(+segs[1][1] > +segs[0][1] && +segs[0][1] > +segs[2][1], 'a bigger push is darker: ' + segs);
  assert.equal(segs[1][1], '1.00');
  assert.match(segs[0][2], /12:00\s?AM to 4:00\s?AM: steering pushed the thermostat 1\.0°F warmer/);
  assert.match(segs[2][2], /0\.5°F cooler/);
});

await check('steering now: a bar beside each steering room and a Steering pill at the far right with why as its tooltip', async () => {
  const html = V.html(fixture());
  assert.deepEqual([...html.matchAll(/class="car-nm car-sn" data-room="(\w+)"/g)].map((m) => m[1]), ['liv', 'kit']);
  for (const id of ['liv', 'kit']) {
    const line = li(html, id);
    assert.match(line, /<\/span><span class="wi wi-tipw"><button type="button" class="wi-btn" aria-label="Steering: why this room steers now"[^>]*><span class="car-pill">Steering<\/span><\/button>/, line);
    assert.deepEqual(tipOf(line).slice(-1), ['Livingroom and Kitchen steer the thermostat now for heating. Their combined reading is 68.1°F, above the target of 68.0°F. The thermostat is set to 70.0°F, 2.0°F above its normal setting.']);
  }
  assert.doesNotMatch(li(html, 'bed'), /car-pill/);
  assert.doesNotMatch(html, /steer-now|Steering:<|outside its target today/, 'no blue steering box, no "outside its target today"');
});

await check('at night the bedroom steers: the bar and the pill move to the bedroom room, with the sleep reason', async () => {
  const html = V.html(fixture({ steering_now: { who: 'bedroom', room_ids: [], setting: 66.0, target: 65.0, push: 1.0, reading: 64.6, until: '06:30:00', reason: 'bedroom_sensor' },
    steering: Object.assign({}, FIXTURE.steering, { active: false, reason: 'bedroom_sensor' }) }));
  assert.deepEqual([...html.matchAll(/class="car-nm car-sn" data-room="(\w+)"/g)].map((m) => m[1]), ['bed']);
  assert.deepEqual(tipOf(li(html, 'bed')).filter((t) => t.startsWith('The bedroom')), ['The bedroom sensor steers while you sleep, until 6:30 AM. The bedroom reads 64.6°F against its target of 65.0°F. The thermostat is set to 66.0°F, 1.0°F above the sleep setting.']);
  assert.doesNotMatch(li(html, 'liv'), /car-pill/);
  // away / main sensor: nobody is marked
  const away = V.html(fixture({ steering_now: { who: 'away', room_ids: [], setting: 62, target: null, push: null, reading: null, until: null, reason: 'away' } }));
  assert.doesNotMatch(away, /car-sn|car-pill/);
});

await check('the table: between runs 24 h / 7 d, while heating and while cooling (7 d), hours steered, colour coded', async () => {
  const html = V.html(fixture());
  const heads = [...html.match(/<table class="car-tbl">[\s\S]*?<\/thead>/)[0].matchAll(/<th scope="col">([^<]*)</g)].map((m) => m[1]);
  assert.deepEqual(heads, ['Livingroom', 'Kitchen', 'Bedroom', 'Workout', 'Office']);
  const b24 = row(html, 'Between heating runs, 24 h');
  assert.match(b24, /<td><span class="car-c"><bdi>0\.9°F below<\/bdi><\/span><\/td><td><span class="car-c"><bdi>0\.1°F below<\/bdi>/, b24);
  assert.match(b24, /<td><span class="car-g">In target<\/span><\/td><td><span class="car-lrn">Learning<\/span><span class="wi wi-info">/, b24);
  assert.match(row(html, 'Between heating runs, 7 days'), /<span class="car-g">In target<\/span>[\s\S]*<span class="car-w"><bdi>0\.2°F above/);
  const wh = row(html, 'While heating, 7 days');
  assert.match(wh, /<span class="car-rs">compared with the main sensor<\/span>/);
  assert.match(plain(wh), /1\.8°F cooler About the same 1\.9°F warmer 1\.6°F warmer Learning/, plain(wh));
  assert.match(wh, /<span class="car-c"><bdi>1\.8°F cooler[\s\S]*<span class="car-w"><bdi>1\.9°F warmer/);
  assert.deepEqual(tipOf(wh), ['Still learning: 2.7h of heating seen so far; the comparison needs 6h.']);
  assert.match(plain(row(html, 'While cooling, 7 days')), /About the same Learning Learning Learning Learning/);
  assert.deepEqual(tipOf(row(html, 'Between heating runs, 7 days')), ['Still learning: 30h between runs seen so far; advice needs 6h.']);
  assert.match(plain(row(html, 'Steered, 24 h / 7 days')), /15\s?h \/ 98\s?h 15\s?h \/ 98\s?h 7\.5\s?h \/ 52\s?h — —/);
});

await check('suggestions: rooms needing a change first, the reason on a second line, a triangle when it would overheat', async () => {
  const html = V.html(fixture());
  const order = [...html.matchAll(/<li class="car-ai" data-room="(\w+)"/g)].map((m) => m[1]);
  assert.deepEqual(order, ['liv', 'bed', 'kit', 'gym', 'off']);
  const liv = plain(li(html, 'liv'));
  assert.match(liv, /^Livingroom Steering Heating: Open the register more \(more airflow\) Below its target between heating runs, by 0\.5°F on average over 7 days\. 1\.8°F cooler than the main sensor while heating \(40\s?h seen\) The gap grows on long runs.* Cooling: Balanced, leave it as it is$/, liv);
  const bed = li(html, 'bed');
  assert.match(bed, /<b>Bedroom<\/b>: <span class="car-act">Open the register more \(more airflow\)<span class="wi"><button type="button" class="wi-btn" aria-label="Warning"/, bed);
  assert.deepEqual(tipOf(bed), ['Careful: while heating it already runs 1.9°F warmer than the main sensor, so this change is likely to make it too warm whenever the system runs. A small change may suit better.']);
  assert.match(plain(bed), /Below its target between heating runs, by 0\.8°F on average over 7 days\./);
  assert.match(plain(li(html, 'kit')), /^Kitchen ?: Balanced, leave it as it is Steering/);
  const off = li(html, 'off');
  assert.match(plain(off), /^Office ?: Still learning/);
  assert.deepEqual(tipOf(off), ['Still learning: 30h between runs seen so far; advice needs 6h.']);
});

await check('valve words for radiators and underfloor (heating only)', async () => {
  const html = V.html(fixture({ heating_system: 'radiators' }));
  assert.match(plain(li(html, 'bed')), /Bedroom ?: Turn this room.s radiator or floor-loop valve up a little/);
  assert.match(plain(html), /Advice only\. Climate Advisor never moves a valve, register or damper/);
  assert.match(html, /<span class="car-tag car-tag-on">Turn its valve up<\/span>/, 'the damper signals say valve too');
});

await check('a room not in use: its strip is greyed and says so', async () => {
  const html = V.html(fixture());
  assert.match(html, /data-room="gym"><span>Workout<\/span><span class="car-nu">Not in use<\/span><\/div><div class="car-bar"><div class="car-strip car-off"/);
});

await check('the meter: target zone, 24-hour average and the reading now, labelled', async () => {
  const html = V.html(fixture());
  assert.match(html, /<div class="car-meter" role="img" aria-label="Livingroom: 67\.6°F now, target 68\.0°F to 74\.0°F, 24-hour average 68\.2°F"><span class="car-zone" style="inset-inline-start:20\.59%;width:58\.82%"><\/span><span class="car-avg" style="inset-inline-start:22\.55%"><\/span><span class="car-dot car-d-below" style="inset-inline-start:16\.67%"><\/span>/, html);
  assert.match(html, /<span class="car-t car-c"><bdi>67\.6°F<\/bdi>/);
});

await check('one heater without ducts (Issue #2009): cooler rooms explained, no valve, register or damper words', async () => {
  const one = (over) => {
    const p = fixture({ heating_system: 'room_heater', suggestions: [] });
    p.rooms.forEach((r) => {
      if (r.heating) { r.heating.caution = null; r.heating.advice = { open_more: 'cooler_is_normal', close_a_bit: 'warmer_is_normal' }[r.heating.advice] || r.heating.advice; }
      if (!over) r.cooling = null;
    });
    return p;
  };
  const html = V.html(one()), text = plain(html);
  assert.match(plain(li(html, 'bed')), /Bedroom ?: Cooler than its target, which is normal for a room away from a single heater\. If that suits you, lower its Target offset/);
  assert.match(plain(li(html, 'bed')), /Below its target between heating runs, by /, 'the measured gap stays');
  assert.doesNotMatch(li(html, 'bed'), /car-act/, 'nothing to act on');
  assert.match(text, /One heater can.t send its warmth to a particular room/);
  assert.match(text, /Room demand signals · 1 room asking/);
  assert.doesNotMatch(html, /register|valve|damper/i);
  // an air conditioner in the same zone keeps its register advice and the damper signals
  const both = V.html(one(true)), words = plain(both);
  assert.match(words, /One heater can.t send .* Advice only\. Climate Advisor never moves a register, vent or damper/);
  assert.match(words, /Damper and valve signals/);
  assert.doesNotMatch(words, /Turn its valve up|Open its damper/, 'heat asked for: no damper would help');
  for (const lang of ['de', 'ja', 'ar']) {
    const W = await boot(lang), out = plain(W.html(one()));
    assert.doesNotMatch(out, /dashboard\.rooms|Cooler than its target|One heater can/, lang);
  }
});

await check('collapsed sections: the blower, damper and valve signals, steering setup with the 24-hour setting chart, how', async () => {
  const html = V.html(fixture());
  const ids = [...html.matchAll(/<details class="car-d" id="([\w-]+)"/g)].map((m) => m[1]);
  assert.deepEqual(ids, ['rooms-blower', 'rooms-signals', 'rooms-steering', 'rooms-how']);
  assert.doesNotMatch(html, /<details[^>]* open/);
  const text = plain(html);
  assert.match(text, /Running the blower on its own · Right now \(heating season, doors and windows closed, 30 minutes to 2 hours after heating or cooling\): not known yet \(3 of 5 runs measured\)/);
  assert.match(text, /heating season, doors and windows closed, after-run fan: it helps: the rooms come 0\.8°F closer on average/);
  assert.match(text, /Damper and valve signals · 1 room asking for heating or cooling/);
  assert.match(html, /data-signal="heating"><span class="car-mute">Heating group demand<\/span><b class=""><bdi>68\.1°F<\/bdi><\/b><span class="car-mute">68\.1°F combined, target 68\.0°F/);
  assert.match(text, /Room steering active On Livingroom and Kitchen/);
  assert.match(text, /Blower would help balance Off/);
  assert.match(plain(html.match(/<table class="car-tbl car-sig">[\s\S]*?<\/table>/)[0]), /Livingroom Heat needed 0\.4°F below Open its damper Kitchen Satisfied In target Leave it as it is/);
  assert.match(text, /Steering setup and last 24 hours · 3 rooms/);
  assert.match(text, /Livingroom Heating High Yes 0\.0°F Steering/);
  assert.match(text, /Thermostat setting, last 24 hours · 67\.5°F to 70\.0°F/);
  assert.match(text, /How this is worked out Between runs: the room's reading against its own target/);
});

await check('a backend without the #1930 fields: unknown strips, no steering line, "Learning", steering from the snapshot', async () => {
  const p = fixture();
  for (const k of ['day', 'heating_runs', 'steering_now', 'steer_known_since']) delete p[k];
  for (const r of p.rooms) for (const k of ['strip', 'steered', 'between_runs', 'avg_24h']) delete r[k];
  const html = V.html(p);
  assert.equal((html.match(/class="car-strip car-unk/g) || []).length, 5);
  assert.match(html, /aria-label="Livingroom, last 24 hours: not known yet"/);
  assert.doesNotMatch(html, /class="car-p[wc]" style|NaN|undefined/);
  assert.match(plain(row(html, 'Between heating runs, 24 h')), /^Between heating runs, 24 h( Learning)+$/);
  assert.match(plain(row(html, 'Steered, 24 h / 7 days')), /^Steered, 24 h \/ 7 days( —)+$/);
  assert.deepEqual([...html.matchAll(/class="car-nm car-sn" data-room="(\w+)"/g)].map((m) => m[1]), ['liv', 'kit'], 'the steering snapshot names who steers');
  assert.match(tipOf(li(html, 'liv')).slice(-1)[0], /^Livingroom and Kitchen steer the thermostat now for heating\./);
  const night = fixture({ steering_now: undefined, steering: Object.assign({}, FIXTURE.steering, { active: false, reason: 'bedroom_sensor' }) });
  delete night.steering_now;
  assert.match(tipOf(li(V.html(night), 'bed')).slice(-1)[0], /^The bedroom sensor steers while you sleep, until 6:30\s?AM\.$/);
  assert.equal(V.html({ rooms: [] }), '');
});

await check('Celsius: the payload unit, a darker line at a smaller push', async () => {
  const p = fixture({ unit: 'celsius' });
  p.rooms[0].temperature = 19.8; p.rooms[0].target = { low: 20, high: 23 }; p.rooms[0].steered.segments = [{ from: p.day.start, to: p.day.end, push: 1.1 }];
  const html = V.html(p);
  assert.match(html, /<bdi>19\.8°C<\/bdi>/);
  assert.match(html, /class="car-pw" style="[^"]*opacity:1\.00" title="[^"]*1\.1°C warmer"/);
});

await check('names are escaped everywhere, and every language renders with no raw key and no English left', async () => {
  const p = fixture();
  p.rooms[0].name = '<img src=x onerror=alert(1)>';
  const html = V.html(p);
  assert.doesNotMatch(html, /<img/);
  for (const lang of ['de', 'ar', 'ja', 'zh-Hant', 'pl']) {
    const L = await boot(lang);
    const out = L.html(fixture());
    assert.doesNotMatch(out, /dashboard\.(rooms|core)\./, lang);
    assert.doesNotMatch(plain(out), /Between heating runs|Still learning|steer the thermostat|Damper and valve/, lang);
  }
});

await check('times follow Home Assistant\'s zone, not the browser\'s; a wake-time setting is shown as written (#1982)', async () => {
  const steerTitle = (html) => html.match(/data-room="liv"><span>Livingroom[\s\S]*?class="car-stl"[^>]*>[\s\S]*?title="([^"]*)"/)[1];
  const bedroomUntil = (L) => tipOf(li(L.html(fixture({ steering_now: { who: 'bedroom', room_ids: [], setting: 66.0, target: 65.0, push: 1.0, reading: 64.6, until: '06:30:00', reason: 'bedroom_sensor' },
    steering: Object.assign({}, FIXTURE.steering, { active: false, reason: 'bedroom_sensor' }) })), 'bed')).find((t) => t.startsWith('The bedroom'));
  // Chicago in January is UTC-6: the 00:00-04:00 UTC push is 6 PM to 10 PM there, whatever the browser's zone
  const chicago = await boot(undefined, 'America/Chicago');
  assert.match(steerTitle(chicago.html(fixture())), /^6:00\s?PM to 10:00\s?PM: /);
  for (const L of [chicago, await boot(undefined, 'Asia/Kolkata'), V]) assert.match(bedroomUntil(L), /until 6:30\s?AM\./);
  // no Home Assistant reachable: the wall clock the API wrote is shown, as on the rest of the dashboard
  const bare = await boot(undefined, null);
  assert.match(steerTitle(bare.html(fixture())), /^12:00\s?AM to 4:00\s?AM: /);
  assert.match(bedroomUntil(bare), /until 6:30\s?AM\./);
});

console.log('rooms_view_1930: ' + n + ' checks passed');
