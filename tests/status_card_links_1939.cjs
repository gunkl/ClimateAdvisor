// Issue #1939: the Status tab's Room steering card and "the card is the link". Opens the real new_dashboard.html in
// Chromium (Playwright) with a stand-in API (tests/fixtures/status_steering_1939.json for /status, the Rooms fixture of
// #1930 for /rooms, a small event log) and checks: the Room steering card shows who steers and the push, with the blue
// bar; it is hidden without steering rooms; paused and bedroom read in plain words; every linking Status card is one
// focusable <a> with a chevron and an accessible name saying where it goes; clicking the steering card opens the
// Analysis tab's Rooms section, highlights it, and Back returns to Status at the same scroll position; the Outdoor · Today
// card opens Analysis › Days; the Doors & windows card opens the Debug event log showing door, window and fan events.
// Fewer cards (owner feedback after #1939): one card per thermostat with the zone's other indoor sensors as short lines
// (only when they read differently), the bedroom sensor's reading on the Room steering card (on the thermostat card when
// there is none), outdoor and today on one card: five cards in one row.
// Usage: node tests/status_card_links_1939.cjs   (needs the playwright package and its Chromium)
'use strict';
const fs = require('fs');
const path = require('path');
// Locally: the preinstalled `playwright`. In CI: `playwright-core` with the runner's Chrome (CA_CHROME), see validate.yml.
let chromium;
try {
  ({ chromium } = require('playwright'));
} catch (e) {
  ({ chromium } = require('playwright-core'));
}
const LAUNCH = process.env.CA_CHROME ? { executablePath: process.env.CA_CHROME, args: ['--no-sandbox'] } : {};

const FE = path.join(__dirname, '..', 'custom_components', 'climate_advisor', 'frontend');
const STATUS = JSON.parse(fs.readFileSync(path.join(__dirname, 'fixtures', 'status_steering_1939.json'), 'utf8'));
const ROOMS = fs.readFileSync(path.join(__dirname, 'fixtures', 'rooms_view_1930.json'), 'utf8');
const EVENTS = {
  events: [
    { time: '2026-01-15T15:00:00-06:00', type: 'hvac_action_changed', from_action: 'idle', to_action: 'heating' },
    { time: '2026-01-15T15:10:00-06:00', type: 'door_window_pause', sensor: 'binary_sensor.back_door' },
    { time: '2026-01-15T15:20:00-06:00', type: 'fan_on', reason: 'circulate' },
  ],
  total: 3, hours: 2, is_truncated: false, oldest_available: null, diagnostics: {},
};
const TYPES = { '.html': 'text/html', '.js': 'text/javascript', '.css': 'text/css', '.json': 'application/json' };
const ORIGIN = 'http://ca.test';

function fail(msg) { console.error('FAIL ' + msg); process.exit(1); }

async function open(browser, steering, height, over) {
  const page = await browser.newPage({ viewport: { width: 1100, height: height || 520 }, locale: 'en-US' });
  const errors = [];
  page.on('pageerror', (e) => errors.push(String(e && e.message || e)));
  await page.addInitScript(() => {
    try { localStorage.setItem('hassTokens', JSON.stringify({ access_token: 'mock-token' })); } catch (e) { /* none */ }
  });
  const status = Object.assign({}, STATUS, { steering }, over || {});
  await page.route(ORIGIN + '/**', (route) => {
    const u = new URL(route.request().url());
    const api = (body) => route.fulfill({ contentType: 'application/json', body: typeof body === 'string' ? body : JSON.stringify(body) });
    if (u.pathname.startsWith('/api/')) {
      const ep = u.pathname.replace('/api/climate_advisor/', '');
      if (ep === 'status') return api(status);
      if (ep === 'rooms') return api(ROOMS);
      if (ep === 'event_log') return api(EVENTS);
      if (ep === 'automation_state') return api({});
      if (ep === 'zones') return api({ zones: [{ entry_id: 'main_floor', title: 'Main floor' }], zone_count: 1 });
      return route.fulfill({ status: 503, contentType: 'application/json', body: '{"error":"stand-in server"}' });
    }
    const rel = decodeURIComponent(u.pathname.slice(1));
    const file = path.join(FE, rel);
    if (!file.startsWith(FE + path.sep) || !fs.existsSync(file)) return route.fulfill({ status: 404, body: '' });
    return route.fulfill({ body: fs.readFileSync(file), contentType: TYPES[path.extname(rel)] || 'application/octet-stream' });
  });
  await page.goto(ORIGIN + '/new_dashboard.html#status');
  await page.waitForFunction(() => document.querySelector('#status-grid #status-card-outdoor, #status-grid .tile-link'), null, { timeout: 15000 });
  await page.waitForTimeout(300);
  return { page, errors };
}

const card = (page, id) => page.evaluate((id) => {
  const el = document.getElementById(id);
  if (!el) return null;
  const line = el.querySelector('#status-steering-line');
  return {
    tag: el.tagName, href: el.getAttribute('href'), cls: el.className, text: el.innerText.replace(/\s+/g, ' ').trim(),
    name: el.textContent.replace(/\s+/g, ' ').trim(), chevron: !!el.querySelector('.go-chev-w svg'),
    line: line ? line.innerText.replace(/\s+/g, ' ').trim() : null,
    bar: getComputedStyle(el, '::before').width,
  };
}, id);

(async () => {
  const browser = await chromium.launch(LAUNCH);
  let checks = 0;
  try {
    // ---- Issue #1985: the Away banner never claims the away temperatures while every thermostat is off ----
    for (const [code, claims] of [['active_away', true], ['away_full_off_sources', true], ['away_full_off', false], ['away_off_hold', false], ['arrival', false]]) {
      const { page } = await open(browser, STATUS.steering, 520, { occupancy_mode: 'away', status_code: code });
      const text = await page.evaluate(() => document.getElementById('banners').innerText);
      if (!/Away/.test(text) || /using the away temperatures/.test(text) !== claims) fail('Away banner with ' + code + ': ' + text);
      await page.close();
      checks++;
    }

    // ---- Issue #1985: the triangle on the thermostat card is beside the link: a click shows the warning, never the
    // Analysis tab, and a redraw of the cards leaves the open tooltip alone ----
    {
      const { page, errors } = await open(browser, STATUS.steering, 700, { occupancy_mode: 'away', status_code: 'away_full_off',
        automation_status_msg: { key: 'status.hold.full_off_all_lc', params: { gap: 'both' } },
        away_off_warnings: [{ key: 'status.hold.warn_full_off', params: { side: 'both' } }] });
      const n = await page.evaluate(() => [document.querySelectorAll('#status-grid a button').length, document.querySelectorAll('#status-grid .tile-wrap > .tile-aside .wi-btn').length]);
      if (n.join() !== '0,1') fail('the triangle is not beside the card link: ' + n);
      await page.click('#status-grid .tile-aside .wi-btn');
      await page.evaluate(() => ND.emit('status', ND.status));
      await page.waitForTimeout(200);
      const tip = await page.evaluate(() => { const t = document.querySelector('#status-grid .wi-tip'); return t.hidden ? '' : t.textContent; });
      if (tip !== 'The system will not protect the home from freezing or overheating while nobody is home.') fail('the triangle\'s warning: ' + tip);
      if (/analysis/.test(page.url())) fail('the triangle followed the card link: ' + page.url());
      if (errors.length) fail('page errors: ' + errors.join(' | '));
      await page.close();
      checks++;
    }

    // ---- the rooms steer: the card, the links, Back ----
    {
      const { page, errors } = await open(browser, STATUS.steering);
      const st = await card(page, 'status-card-steering');
      if (!st) fail('no Room steering card while the rooms steer');
      if (st.tag !== 'A' || st.href !== '#analysis/analysis-rooms') fail('the steering card is not a link to Rooms: ' + JSON.stringify(st));
      if (!/Room steering\s*Living room, Kitchen/.test(st.text)) fail('steering card value: ' + st.text);
      if (!/^▲\s*\+1\.5°F( warmer)? · rooms 67\.4°F, target 68°F$/.test(st.line)) fail('steering card line: ' + st.line);
      if (!/\bsteer-on\b/.test(st.cls) || st.bar !== '4px') fail('no blue bar while the rooms steer: ' + st.cls + ' ' + st.bar);
      if (!/Opens Rooms on the Analysis tab/.test(st.name)) fail('no accessible name saying where it goes: ' + st.name);
      checks++;
      // every reading card that has a detail elsewhere is one link with a chevron; the Room steering card follows the
      // thermostat; five cards, one row
      const tiles = await page.evaluate(() => [...document.querySelectorAll('#status-grid > *')].map((t) => ({
        id: t.id, tag: t.tagName, href: t.getAttribute('href'), chev: !!t.querySelector('.go-chev-w'),
        nested: t.querySelectorAll('a, button').length,
      })));
      const ids = tiles.map((t) => t.id);
      if (ids.join() !== 'status-card-hallway,status-card-steering,status-card-outdoor,status-card-doors,status-card-occupancy') fail('cards: ' + ids);
      const tops = await page.evaluate(() => [...new Set([...document.querySelectorAll('#status-grid > *')].map((t) => Math.round(t.getBoundingClientRect().top)))]);
      if (tops.length !== 1) fail('the five cards are not one row at 1100 px: ' + tops);
      for (const id of ids) {
        const t = tiles.find((x) => x.id === id);
        if (!t || t.tag !== 'A' || !t.href || !t.chev || t.nested) fail('not a whole-card link: ' + JSON.stringify(t));
      }
      const next = await page.evaluate(() => ['status-for-you-card', 'status-ca-next-card'].map((id) => {
        const el = document.getElementById(id); return el && el.tagName + ' ' + el.getAttribute('href');
      }));
      if (next[0] !== 'A #analysis/an-d-days' || next[1] !== 'A #status/status-plan') fail('For you / CA next links: ' + next);
      checks++;
      // shorter text: no repeat of what the steering card says, one forecast line
      const thermo = await page.evaluate(() => document.getElementById('status-grid').firstElementChild.innerText);
      if (/reads this sensor|following today's plan|Rooms 68/.test(thermo)) fail('thermostat card repeats the steering card: ' + thermo);
      const outdoor = await card(page, 'status-card-outdoor');
      if (!/Forecast 41\.7°F/.test(outdoor.text) || /weather service says/.test(outdoor.text)) fail('outdoor line: ' + outdoor.text);
      if (!/^Outdoor · Today 39\.7°F Forecast 41\.7°F .*Cold day · ↓ Tomorrow 2\.6° cooler System ran 455 min Days Opens Days on the Analysis tab$/.test(outdoor.text)) fail('Outdoor · Today: ' + outdoor.text);
      if (outdoor.href !== '#analysis/an-d-days') fail('outdoor link: ' + outdoor.href);
      checks++;
      // keyboard: the card takes focus and Enter follows it
      await page.focus('#status-card-steering');
      const ring = await page.evaluate(() => document.activeElement.id + ' ' + getComputedStyle(document.activeElement).outlineStyle);
      if (!/^status-card-steering /.test(ring)) fail('the steering card does not take focus: ' + ring);
      checks++;
      // click: the Analysis tab, the Rooms section in view and highlighted; Back: Status at the same scroll
      await page.evaluate(() => window.scrollTo(0, 120));
      await page.waitForTimeout(150);
      const y0 = await page.evaluate(() => window.scrollY);
      if (y0 < 100) fail('the Status page does not scroll in this test (' + y0 + ')');
      await page.click('#status-card-steering');
      await page.waitForFunction(() => location.hash === '#analysis/analysis-rooms' && !document.getElementById('panel-analysis').hidden, null, { timeout: 5000 });
      await page.waitForFunction(() => { const s = document.getElementById('analysis-rooms'); return s && !s.hidden && s.classList.contains('go-flash'); }, null, { timeout: 8000 });
      const inView = await page.evaluate(() => { const r = document.getElementById('analysis-rooms').getBoundingClientRect(); return r.top >= -2 && r.top < innerHeight; });
      if (!inView) fail('the Rooms section is not scrolled into view');
      checks++;
      await page.goBack();
      await page.waitForFunction(() => !document.getElementById('panel-status').hidden, null, { timeout: 5000 });
      await page.waitForTimeout(500);
      const y1 = await page.evaluate(() => window.scrollY);
      if (Math.abs(y1 - y0) > 2) fail('Back did not return to the same place: ' + y0 + ' -> ' + y1);
      checks++;
      // Outdoor · Today: Analysis › Days (today's row), opened
      await page.click('#status-card-outdoor');
      await page.waitForFunction(() => location.hash === '#analysis/an-d-days' && document.getElementById('an-d-days').open, null, { timeout: 5000 });
      checks++;
      await page.goBack();
      await page.waitForFunction(() => !document.getElementById('panel-status').hidden, null, { timeout: 5000 });
      // Doors & windows · Fan: the Debug event log, door / window / fan events only
      await page.click('#status-card-doors');
      await page.waitForFunction(() => location.hash === '#debug/debug-events' && document.querySelector('#dbg-ev-types .pill'), null, { timeout: 8000 });
      const pills = await page.evaluate(() => Object.fromEntries([...document.querySelectorAll('#dbg-ev-types .pill')].map((b) => [b.dataset.type, b.getAttribute('aria-pressed')])));
      if (pills.door_window_pause !== 'true' || pills.fan_on !== 'true' || pills.hvac_action_changed !== 'false') fail('event log filter: ' + JSON.stringify(pills));
      checks++;
      if (errors.length) fail('page errors: ' + errors.join(' | '));
      await page.close();
    }
    // ---- other states ----
    {
      const { page } = await open(browser, null);
      if (await card(page, 'status-card-steering')) fail('the Room steering card shows without steering rooms');
      await page.close();
      checks++;
    }
    {
      const { page } = await open(browser, { state: 'paused', rooms: [], push: null, reading: null, target: null, until: null, reason: 'window_open' });
      const st = await card(page, 'status-card-steering');
      if (!st || !/Room steering\s*Paused/.test(st.text) || st.line !== 'A window or door is open' || /steer-on/.test(st.cls)) fail('paused: ' + JSON.stringify(st));
      await page.close();
      checks++;
    }
    {
      const { page } = await open(browser, { state: 'main', rooms: [], push: null, reading: null, target: null, until: null, reason: 'no_room_counts' });
      const st = await card(page, 'status-card-steering');
      if (!st || !/Room steering\s*Main sensor/.test(st.text) || st.line !== 'No room counts right now' || /steer-on/.test(st.cls)) fail('main sensor: ' + JSON.stringify(st));
      await page.close();
      checks++;
    }
    {
      const { page } = await open(browser, { state: 'bedroom', rooms: ['Bedroom'], push: -1.0, reading: 65.8, target: 65.0, until: '06:30:00', reason: null });
      const st = await card(page, 'status-card-steering');
      if (!st || !/Room steering\s*Bedroom/.test(st.text) || !/^▼\s*−1(\.0)?°F( cooler)? · during sleep, until 6:30\sAM$/.test(st.line) || !/steer-on/.test(st.cls)) fail('bedroom: ' + JSON.stringify(st));
      await page.close();
      checks++;
    }
    // ---- fewer cards: the zone's other sensors fold into the thermostat and Room steering cards ----
    const THERMO = { id: 'climate.hall', name: 'Hallway', role: 'thermostat', role_code: 'thermostat', primary: false };
    const INDOOR = { id: 'sensor.hall_temp', name: 'Hallway Current Temperature', role: 'room sensor', role_code: 'room_sensor', primary: true };
    const BEDROOM = { id: 'sensor.bed', name: 'Primary Bedroom Sensor', role: 'bedroom sensor', role_code: 'bedroom_sensor', primary: false };
    const sensors = (now, extra) => Object.assign({ indoor_sensors_meta: [THERMO, INDOOR, BEDROOM], indoor_sensors_now: now }, extra || {});
    const lines = (page, id) => page.evaluate((id) => {
      const el = document.getElementById(id);
      return el ? [...el.querySelectorAll('.n')].map((n) => n.innerText.replace(/\s+/g, ' ').trim()) : null;
    }, id);
    const gridIds = (page) => page.evaluate(() => [...document.querySelectorAll('#status-grid > *')].map((t) => t.id).join());
    {
      // the rooms steer: the indoor sensor reads 0.2° apart (a line on the thermostat card), the bedroom is a line on
      // the Room steering card; no card of their own
      const { page, errors } = await open(browser, STATUS.steering, 520,
        sensors({ 'climate.hall': 69.9, 'sensor.hall_temp': 70.1, 'sensor.bed': 66.8 }));
      const ids = await gridIds(page);
      if (ids !== 'status-card-hallway,status-card-steering,status-card-outdoor,status-card-doors,status-card-occupancy') fail('merged cards: ' + ids);
      const th = await lines(page, 'status-card-hallway');
      if (th.indexOf('Indoor sensor 70.1°F') < 0 || th.some((l) => /Bedroom|reads/.test(l))) fail('thermostat card lines: ' + JSON.stringify(th));
      const st = await lines(page, 'status-card-steering');
      if (st[st.length - 1] !== 'Bedroom 66.8°F') fail('steering card bedroom line: ' + JSON.stringify(st));
      const tip = await page.getAttribute('#status-bedroom-line', 'title');
      if (!/^Primary Bedroom Sensor · bedroom sensor/.test(tip || '')) fail('bedroom line tooltip: ' + tip);
      if (errors.length) fail('page errors: ' + errors.join(' | '));
      await page.close();
      checks++;
    }
    {
      // the indoor sensor reads what the thermostat reads: nothing extra
      const { page } = await open(browser, STATUS.steering, 520, sensors({ 'climate.hall': 69.9, 'sensor.hall_temp': 69.94, 'sensor.bed': 66.8 }));
      const th = await lines(page, 'status-card-hallway');
      if (th.some((l) => /Indoor sensor/.test(l))) fail('an indoor sensor line for the same reading: ' + JSON.stringify(th));
      await page.close();
      checks++;
    }
    {
      // no Room steering card: the bedroom reading is a line on the thermostat card, saying when Climate Advisor reads it
      const { page } = await open(browser, null, 520, sensors({ 'climate.hall': 69.9, 'sensor.hall_temp': 70.1, 'sensor.bed': 66.8 }));
      const ids = await gridIds(page);
      if (ids !== 'status-card-hallway,status-card-outdoor,status-card-doors,status-card-occupancy') fail('no steering, cards: ' + ids);
      const th = await lines(page, 'status-card-hallway');
      if (th.indexOf('Indoor sensor 70.1°F · Climate Advisor reads it') < 0 || th.indexOf('Bedroom 66.8°F · read during sleep') < 0) fail('no steering, thermostat lines: ' + JSON.stringify(th));
      await page.close();
      const sleep = await open(browser, null, 520, sensors({ 'climate.hall': 69.9, 'sensor.hall_temp': 70.1, 'sensor.bed': 66.8 }, { sleep_indoor_sensor_active: true }));
      const th2 = await lines(sleep.page, 'status-card-hallway');
      if (th2.indexOf('Indoor sensor 70.1°F') < 0 || th2.indexOf('Bedroom 66.8°F · Climate Advisor reads it') < 0) fail('sleep window, thermostat lines: ' + JSON.stringify(th2));
      await sleep.page.close();
      checks++;
    }
    {
      // the bedroom steers: the Room steering card already names it, so only its reading
      const { page } = await open(browser, { state: 'bedroom', rooms: ['Bedroom'], push: -1.0, reading: 65.8, target: 65.0, until: '06:30:00', reason: null }, 520,
        sensors({ 'climate.hall': 69.9, 'sensor.hall_temp': 70.1, 'sensor.bed': 66.8 }));
      const st = await lines(page, 'status-card-steering');
      if (st[st.length - 1] !== 'Now 66.8°F' || st.some((l) => /^Bedroom/.test(l))) fail('bedroom steers, lines: ' + JSON.stringify(st));
      const th = await lines(page, 'status-card-hallway');
      if (th.some((l) => /Bedroom/.test(l))) fail('bedroom steers, thermostat card repeats it: ' + JSON.stringify(th));
      await page.close();
      checks++;
    }
    {
      // a cooling lock while the thermostat heats does not matter now; a heating lock while it heats does
      const { page } = await open(browser, STATUS.steering, 520, {
        zone_lockout_status: 'Cooling off: outdoor 40°F (below 60°F)',
        zone_lockout_status_msg: { key: 'status.zone_lockout.cool_outdoor', params: {} },
      });
      if (await page.$('#status-zone-lockout')) fail('the cooling lock shows while the thermostat heats');
      const m = await page.evaluate(() => [
        ND.statusWords.lockoutMatters({ hvac_mode: 'heat', zone_lockout_status_msg: { key: 'status.zone_lockout.heat_outdoor' } }),
        ND.statusWords.lockoutMatters({ hvac_mode: 'cool', zone_lockout_status_msg: { key: 'status.zone_lockout.heat_season' } }),
        ND.statusWords.lockoutMatters({ hvac_mode: 'heat_cool', zone_lockout_status_msg: { key: 'status.zone_lockout.cool_outdoor' } }),
      ]);
      if (m.join() !== 'true,false,true') fail('lockoutMatters: ' + m);
      await page.close();
      checks++;
    }
    {
      // Issue #1956: Radiant overshoot control lets the stored heat coast: one short line on the thermostat card, and
      // none while nothing acts
      const plain = await open(browser, STATUS.steering);
      if (await plain.page.$('#status-coast-line')) fail('a coast line while nothing acts');
      await plain.page.close();
      const over = await open(browser, STATUS.steering, 520,
        { coast_adjusted: { reason: 'overshoot', lowered_by: 1.0, until: '2026-01-15T20:35:00Z' } });
      const line = await over.page.evaluate(() => document.getElementById('status-coast-line').innerText.trim());
      if (!/^Letting the stored heat coast: target 1(\.0)?°F lower until \d{1,2}:\d{2}\s?[AP]M$/.test(line)) fail('coast line: ' + line);
      const th = await lines(over.page, 'status-card-hallway');
      if (th.filter((l) => /coast/.test(l)).length !== 1) fail('coast said more than once: ' + JSON.stringify(th));
      const words = await over.page.evaluate(() => [
        ND.statusWords.coastSentence({ coast_adjusted: { reason: 'overshoot', lowered_by: 0.6, until: null } }, '°C'),
        ND.statusWords.coastSentence({ coast_adjusted: { reason: 'overshoot', lowered_by: null, until: null } }, '°F'),
        ND.statusWords.coastSentence({ coast_adjusted: null }, '°F'),
      ]);
      if (words[0] !== 'Letting the stored heat coast: target 0.6°C lower' || !/target — lower$/.test(words[1]) || words[2] !== '') fail('coastSentence: ' + JSON.stringify(words));
      if (over.errors.length) fail('page errors: ' + over.errors.join(' | '));
      await over.page.close();
      const bed = await open(browser, STATUS.steering, 520, { coast_adjusted: { reason: 'bedtime', lowered_by: 4.0, until: '2026-01-16T04:30:00Z' } });
      const bedLine = await bed.page.evaluate(() => document.getElementById('status-coast-line').innerText.trim());
      if (bedLine !== 'Stopped early for bedtime: the stored heat keeps the room warm') fail('bedtime coast line: ' + bedLine);
      await bed.page.close();
      checks++;
    }
  } finally {
    await browser.close();
  }
  console.log('status_card_links_1939: ' + checks + ' checks passed');
})().catch((e) => fail(e && e.stack || e));
