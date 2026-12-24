// Issue #2004: the Settings tab's Comfort Periods section fits a phone. Opens the real new_dashboard.html in Chromium
// (Playwright) at phone width with a stand-in API and two periods with long names, and checks that every value, the
// temperatures included, is on screen without scrolling sideways, in English and German (long words).
// Usage: node tests/settings_periods_2004.cjs   (needs the playwright package and its Chromium)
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
const TYPES = { '.html': 'text/html', '.js': 'text/javascript', '.css': 'text/css', '.json': 'application/json' };
const ORIGIN = 'http://ca.test';
// Issue #1984: what coming home during a high-cost period does; a Normal period has no such choice.
const PEAK = { days: ['mon'], start: '17:00', end: '20:00', cost_tag: 'high' };
const SCHEDULES = [
  { ...PEAK, id: 'a', name: 'Normal' },
  { ...PEAK, id: 'b', name: 'Off', during_period: 'off', on_arrival: 'comfort' },
  { ...PEAK, id: 'c', name: 'Lower', during_period: 'lower', lower_by: 4 },
];
const AWAKE = { key: 'awake_schedule_entity', value: 'schedule.family_awake', category: 'schedule', label: 'Awake Schedule', label_msg: { key: 'settings.awake_schedule_entity.label', params: {} } };
const ARRIVAL = { en: ['—', 'Go to comfort', 'Stay with the plan'], de: ['—', 'Auf Komfort gehen', 'Beim Plan bleiben'] };
const EXTRA = {
  changed: {}, schedules: SCHEDULES, rooms: [], github: { configured: false }, reload_needed: false, start_early_fixed_minutes: 45,
  sleep_times: { // Issue #2055
    own_times_msg: { key: 'dashboard.week.own_times_off', params: { wake: { $t: 'clock', at: '06:15' }, bed: { $t: 'clock', at: '20:30' } } },
    problems: [{ days: [], msg: { key: 'dashboard.week.check_no_sleep', params: {} } }],
  },
  comfort_periods: [
    { name: 'Working from home on weekdays', entity: 'schedule.home_office', heat: 71, cool: 76, start_early: true, unit: 'fahrenheit' },
    { name: 'Kids home', entity: 'input_boolean.kids_home_from_school', heat: 70, cool: 76, unit: 'fahrenheit' },
  ],
};

function fail(msg) { console.error('FAIL ' + msg); process.exit(1); }

(async () => {
  const browser = await chromium.launch(LAUNCH);
  try { for (const locale of ['en', 'de']) {
    const page = await browser.newPage({ viewport: { width: 360, height: 800 }, locale });
    await page.addInitScript(() => {
      try { localStorage.setItem('hassTokens', JSON.stringify({ access_token: 'mock-token' })); } catch (e) { /* none */ }
    });
    const STATUS = JSON.parse(fs.readFileSync(path.join(__dirname, 'fixtures', 'status_steering_1939.json'), 'utf8'));
    const API = { status: STATUS, automation_state: {}, settings_extra: EXTRA, config: { settings: [AWAKE] }, ai_status: {}, zones: { zones: [{ entry_id: 'z', title: 'House' }], zone_count: 1 } };
    await page.route(ORIGIN + '/**', (route) => {
      const u = new URL(route.request().url());
      if (u.pathname.startsWith('/api/')) {
        const body = API[u.pathname.replace('/api/climate_advisor/', '')];
        return route.fulfill({ status: body ? 200 : 503, contentType: 'application/json', body: JSON.stringify(body || { error: 'stand-in server' }) });
      }
      const rel = decodeURIComponent(u.pathname.slice(1));
      const file = path.join(FE, rel);
      if (!file.startsWith(FE + path.sep) || !fs.existsSync(file)) return route.fulfill({ status: 404, body: '' });
      return route.fulfill({ body: fs.readFileSync(file), contentType: TYPES[path.extname(rel)] || 'application/octet-stream' });
    });
    await page.goto(ORIGIN + '/new_dashboard.html?lang=' + locale + '#status');
    await page.waitForSelector('#status-grid .tile-link', { timeout: 15000 });
    await page.click('[href="#settings"], [data-tab="settings"], #tab-settings');
    await page.waitForSelector('#set-periods-body bdi', { timeout: 15000 });
    const got = await page.evaluate(() => {
      const card = document.getElementById('set-periods'), edge = card.getBoundingClientRect().right;
      const values = [...card.querySelectorAll('bdi')];
      return { title: card.querySelector('h2').innerText, text: values.map((v) => v.innerText), hint: (card.querySelector('.sub') || {}).innerText || '', over: values.filter((v) => v.getBoundingClientRect().right > edge).length, content: card.scrollWidth, shown: card.clientWidth };
    });
    if (got.text.length !== 10 || !got.text[3].startsWith('76') || got.text[4] === got.text[9]) fail('expected two periods with their name, entity, heating, cooling and Start early: ' + JSON.stringify(got));
    if (!got.hint.includes('45')) fail('the fixed Start early time is not shown: ' + JSON.stringify(got));
    if (got.over || got.content > got.shown) fail('a value is cut off on a phone: ' + JSON.stringify(got));
    const arrival = await page.$$eval('#set-tou-body tbody tr', (rows) => rows.map((row) => row.lastElementChild.innerText));
    if (JSON.stringify(arrival) !== JSON.stringify(ARRIVAL[locale])) fail('If someone comes home: ' + JSON.stringify(arrival));
    // Issue #2055: the awake schedule's row names the times it turned off and has a triangle for what looks wrong
    const row = page.locator('#set-groups > *').filter({ hasText: 'schedule.family_awake' }).last();
    const warn = row.locator('.wi-btn'), tip = row.locator('.wi-tip');
    if (await warn.count() !== 1) fail('the awake schedule has no triangle');
    const rowText = (await row.innerText()).replace(/\u00a0|\u202f/g, ' ');
    if (!rowText.includes(locale === 'en' ? '6:15 AM' : '6:15')) fail('the times that are turned off are not shown: ' + rowText);
    for (const how of ['hover', 'focus', 'click']) {
      await warn.scrollIntoViewIfNeeded();
      await warn[how]();
      await tip.waitFor({ state: 'visible', timeout: 3000 });
      if ((await tip.innerText()).length < 40) fail('the triangle says nothing on ' + how);
      await page.keyboard.press('Escape');
      await tip.waitFor({ state: 'hidden', timeout: 3000 });
      await page.mouse.move(0, 0);
    }
    console.log('OK the Comfort Periods section fits a phone: ' + got.title);
    await page.locator('#set-periods').screenshot({ path: path.join(process.env.SHOT_DIR || require('os').tmpdir(), 'periods_' + locale + '.png') });
    await page.close();
  } } finally { await browser.close(); }
})().catch((e) => fail(String(e && e.stack || e)));
