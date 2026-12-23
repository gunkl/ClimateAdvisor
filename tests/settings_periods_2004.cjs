// Issue #2004: the Settings tab's Comfort Periods table fits a phone. Opens the real new_dashboard.html in Chromium
// (Playwright) at phone width with a stand-in API and two periods with long names, and checks that every column (the
// cooling temperature is the last one) is on screen without scrolling sideways.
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
const EXTRA = {
  changed: {}, schedules: [], rooms: [], github: { configured: false }, reload_needed: false,
  comfort_periods: [
    { name: 'Working from home on weekdays', entity: 'schedule.home_office', heat: 71, cool: 76, unit: 'fahrenheit' },
    { name: 'Kids home', entity: 'input_boolean.kids_home_from_school', heat: 70, cool: 76, unit: 'fahrenheit' },
  ],
};

function fail(msg) { console.error('FAIL ' + msg); process.exit(1); }

(async () => {
  const browser = await chromium.launch(LAUNCH);
  try {
    const page = await browser.newPage({ viewport: { width: 390, height: 844 }, locale: 'en-US' });
    await page.addInitScript(() => {
      try { localStorage.setItem('hassTokens', JSON.stringify({ access_token: 'mock-token' })); } catch (e) { /* none */ }
    });
    const STATUS = JSON.parse(fs.readFileSync(path.join(__dirname, 'fixtures', 'status_steering_1939.json'), 'utf8'));
    const API = { status: STATUS, automation_state: {}, settings_extra: EXTRA, config: { settings: [] }, ai_status: {}, zones: { zones: [{ entry_id: 'z', title: 'House' }], zone_count: 1 } };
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
    await page.goto(ORIGIN + '/new_dashboard.html#status');
    await page.waitForSelector('#status-grid .tile-link', { timeout: 15000 });
    await page.getByText('Settings', { exact: true }).last().click();
    await page.waitForSelector('#set-periods-body tbody tr', { timeout: 15000 });
    const got = await page.evaluate(() => {
      const box = document.querySelector('#set-periods .scroll-x');
      const last = [...document.querySelectorAll('#set-periods tr')].map((r) => r.lastElementChild.getBoundingClientRect().right);
      return { rows: last.length, right: Math.max(...last), edge: box.getBoundingClientRect().right, content: box.scrollWidth, shown: box.clientWidth };
    });
    if (got.rows !== 3) fail('expected a header and two periods: ' + JSON.stringify(got));
    if (got.content > got.shown || got.right > got.edge + 1) fail('the cooling temperature is cut off on a phone: ' + JSON.stringify(got));
    console.log('OK the Comfort Periods table fits a phone');
  } finally { await browser.close(); }
})().catch((e) => fail(String(e && e.stack || e)));
