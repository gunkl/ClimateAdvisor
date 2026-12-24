// Issue #2004: the 7-day schedule calendar in a real browser, from the shipped files and the real builder's data
// (tests/fixtures/schedule_week_2004.json). Two places: the Status tab's "Next 24 hours" card (the shipped
// new_dashboard.html) and the card custom:climate-advisor-schedule-card in its shadow root. Checks the switch, that a
// zone without a schedule keeps its card as it was, that a tooltip (hover, tap, keyboard) never changes the page's
// size, that the minute's refresh leaves an open tooltip alone, the narrow layouts, and right-to-left.
// Usage: node tests/week_view_2004.cjs   (needs playwright and its Chromium; SHOT_DIR=dir saves screenshots)
'use strict';
const assert = require('assert/strict');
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
const read = (name) => JSON.parse(fs.readFileSync(path.join(__dirname, 'fixtures', name), 'utf8'));
const WEEK = read('schedule_week_2004.json');
// Issue #2055: what awake_schedule_live.view sends; Thursday (3) and Friday (4) have a second sleep.
const wire = (key, params) => ({ key, params: params || {} });
const SLEEP_TIMES = {
  from_schedule: true, source_msg: wire('dashboard.week.source_schedule', { schedule: 'Family awake' }),
  own_times_msg: wire('dashboard.week.own_times_off', { wake: { $t: 'clock', at: '06:15' }, bed: { $t: 'clock', at: '20:30' } }),
  problems: [
    { days: [3, 4], msg: wire('dashboard.week.check_midnight_end', { days: { $t: 'msg', ...wire('dashboard.week.day_thu') } }) },
    { days: [], msg: wire('dashboard.week.check_no_sleep') },
  ],
};
const API = read('new_dashboard_api.json');
const SHOTS = process.env.SHOT_DIR;
const TYPES = { '.html': 'text/html', '.js': 'text/javascript', '.css': 'text/css', '.json': 'application/json' };

// A stand-in for a Home Assistant dashboard: a page with the card on it and a `hass` that answers the service.
const HA = `<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<style>body{margin:0;padding:12px;font-family:system-ui,sans-serif;font-size:14px;background:#fafafa}
body.dark{background:#111;--primary-text-color:#e1e1e1;--secondary-text-color:#9b9b9b;--card-background-color:#1c1c1c;--divider-color:#333;--secondary-background-color:#282828;color-scheme:dark}</style>
<script>customElements.define('ha-card', class extends HTMLElement { constructor() { super(); this.attachShadow({ mode: 'open' }).innerHTML =
'<style>:host{display:block;box-sizing:border-box;background:var(--card-background-color,#fff);border:1px solid var(--divider-color,#e0e0e0);border-radius:12px}</style><slot></slot>'; } });</script>
<script type="module" src="/fe/ca_rooms_card.js?v=9.9.9"></script></head><body><script type="module">
await customElements.whenDefined('climate-advisor-schedule-card');
window.answer = { week: ${JSON.stringify(WEEK)} };
const q = new URLSearchParams(location.search);
if (q.get('dark')) document.body.classList.add('dark');
document.documentElement.dir = q.get('lang') === 'ar' ? 'rtl' : 'ltr';
window.hass = { locale: { language: q.get('lang') || 'en' }, themes: { darkMode: !!q.get('dark') }, entities: {}, devices: {}, states: {},
  services: { climate_advisor: { get_schedule_week: {} } }, calls: [],
  callWS(m) { this.calls.push(m); return Promise.resolve({ response: window.answer }); } };
const card = document.createElement('climate-advisor-schedule-card');
card.setConfig({ type: 'custom:climate-advisor-schedule-card', entry_id: 'zone' });
document.body.appendChild(card);
card.hass = window.hass;
</script></body></html>`;

const flat = (s) => s.replace(/[\u2066-\u2069]/g, '').replace(/\u00a0/g, ' ');
const size = (page) => page.evaluate(() => {
  const d = document.scrollingElement;
  return [d.scrollWidth, d.scrollHeight, d.clientWidth, d.clientHeight].join();
});

(async () => {
  const browser = await chromium.launch(LAUNCH);
  let n = 0;
  async function open(url, opts, extra) {
    const page = await browser.newPage(Object.assign({ deviceScaleFactor: SHOTS ? 2 : 1 }, opts));
    page.errors = [];
    page.on('pageerror', (e) => page.errors.push(e.message));
    await page.route('http://ca.test/**', (route) => {
      const p = decodeURIComponent(new URL(route.request().url()).pathname);
      const json = (body) => route.fulfill({ body: JSON.stringify(body), contentType: 'application/json' });
      if (p === '/ha.html') return route.fulfill({ body: HA, contentType: 'text/html' });
      if (p.startsWith('/api/climate_advisor/')) {
        const name = p.split('/').pop();
        if (name === 'zones') return json({ zones: [{ entry_id: 'zone', title: 'Home' }] });
        if (name === 'settings_extra') return json(Object.assign({}, API.settings_extra, extra.now));
        return name in API ? json(API[name]) : route.fulfill({ status: 404, body: '{}' });
      }
      const file = path.join(FE, p.replace(/^\/fe\//, ''));
      if (!file.startsWith(FE) || !fs.existsSync(file)) return route.fulfill({ status: 404, body: '' });
      return route.fulfill({ body: fs.readFileSync(file), contentType: TYPES[path.extname(file)] || 'application/octet-stream' });
    });
    await page.addInitScript(() => { try { localStorage.setItem('hassTokens', JSON.stringify({ access_token: 'test' })); } catch (e) { /* none */ } });
    await page.goto('http://ca.test' + url);
    return page;
  }
  // Every way to a tooltip shows it inside the window and leaves the page's size alone.
  async function tooltip(page, block, want, how) {
    const btn = block.locator('.wi-btn'), tip = block.locator('.wi-tip');
    await btn.scrollIntoViewIfNeeded();
    const before = await size(page);
    if (how === 'tap') await btn.tap(); else if (how === 'focus') await btn.focus(); else await btn.hover();
    await tip.waitFor({ state: 'visible', timeout: 3000 });
    const text = flat(await tip.textContent());
    for (const w of want) assert.ok(text.includes(w), `${how}: "${w}" not in "${text}"`);
    const box = await tip.boundingBox(), v = page.viewportSize();
    assert.ok(box.x >= 7 && box.x + box.width <= v.width - 7 && box.y >= 0 && box.y + box.height <= v.height, JSON.stringify(box));
    assert.equal(await size(page), before, how + ' changed the size of the page');
    n++;
  }
  const shot = async (page, sel, name) => { await page.mouse.move(0, 0); if (SHOTS) await page.locator(sel).screenshot({ path: path.join(SHOTS, name + '.png') }); };

  try {
    // ---------- the Status tab ----------
    for (const [name, opts, lang] of [['desk', { viewport: { width: 1200, height: 900 }, colorScheme: 'light' }, 'en'],
      ['desk-dark', { viewport: { width: 1200, height: 900 }, colorScheme: 'dark' }, 'de'],
      ['phone', { viewport: { width: 390, height: 844 }, colorScheme: 'light', hasTouch: true, isMobile: true }, 'en'],
      ['phone-dark-ar', { viewport: { width: 390, height: 844 }, colorScheme: 'dark', hasTouch: true, isMobile: true }, 'ar']]) {
      const phone = opts.viewport.width < 500, extra = { now: { schedule_week: WEEK } };
      const page = await open('/new_dashboard.html?lang=' + lang + '#status', opts, extra);
      const card = page.locator('#status-plan'), view = (v) => card.locator(`[data-view="${v}"]`);
      await view('week').waitFor({ timeout: 8000 });
      // the list is still what opens
      assert.equal(await view('list').getAttribute('aria-pressed'), 'true');
      assert.ok(await page.locator('#status-plan-24h').isVisible() && !(await card.locator('.wk-cal').count()));
      await shot(page, '#status-plan', name + '-list');
      await view('week').click();
      assert.ok(!(await page.locator('#status-plan-24h').isVisible()));
      assert.equal(await card.locator('.wk-col').count(), 7);
      assert.equal(await card.locator('.wk-now').count(), 1);
      assert.equal(await card.locator('.wk-t bdi').first().isVisible(), !phone, 'names in the week only where they fit');
      assert.equal(await page.evaluate(() => document.scrollingElement.scrollWidth <= innerWidth), true, 'scrolls sideways');
      await shot(page, '#status-plan', name + '-week');
      const thursday = card.locator('.wk-col').nth(1).locator('.wk-b');
      if (lang === 'en') {
        // Thursday: the night, Morning (05:30, cut by the night) over Working from home, then the evening
        const how = phone ? 'tap' : 'hover';
        await tooltip(page, thursday.nth(1), ['Morning', 'Thursday, December 24, 6:00 AM to 9:00 AM', 'Heat 71°F, cool 77°F',
          'Morning 5:30 AM to 6:00 AM: sleep hours come first', 'Working from home 8:00 AM to 9:00 AM: Morning comes first'], how);
        await tooltip(page, thursday.nth(0), ['Asleep', '9:30 PM to 6:00 AM', 'Heat 64°F, cool 72°F'], 'focus');
        // the minute's refresh with the same schedule leaves the tooltip and the page alone
        await page.evaluate(() => window.ND.loadExtra());
        assert.ok(await thursday.nth(0).locator('.wi-tip').isVisible(), 'the refresh closed the tooltip');
        const foot = flat(await card.locator('.wk-foot').textContent());
        for (const w of ['Guests follows an on/off entity', 'Garden party: its schedule can’t be read', 'Other times: 68 / 74°F.']) assert.ok(foot.includes(w), foot);
        assert.equal(await card.locator('.wk-foot .wi-svg').count(), 1, 'one triangle, for the unreadable schedule');
        await page.keyboard.press('Escape');
      }
      // a day's name opens that day, with the times in the blocks
      await card.locator('[data-day="1"]').click();
      assert.equal(await card.locator('.wi.open').count(), 0, 'opening a day opens no tooltip');
      assert.equal(await view('day').getAttribute('aria-pressed'), 'true');
      assert.equal(await card.locator('.wk-col').count(), 1);
      assert.equal(await page.evaluate(() => document.activeElement.getAttribute('data-day')), '1', 'the keyboard stays on the day');
      if (lang === 'en') {
        const text = flat(await card.locator('.wk-col').textContent());
        assert.ok(text.includes('Working from home 9:00 AM to 5:00 PM, 69 / 75°F'), text);
      }
      await shot(page, '#status-plan', name + '-day');
      // Issue #2055: what looks wrong in the awake schedule: a triangle on its days, the rest under the calendar
      extra.now = { schedule_week: WEEK, sleep_times: SLEEP_TIMES };
      await page.evaluate(() => window.ND.loadExtra());
      await view('week').click();
      const cell = (i) => card.locator('.wk-dc').nth(i);
      assert.deepEqual(await card.locator('.wk-dc').evaluateAll((all) => all.map((c) => c.querySelectorAll('.wi-btn').length)), [0, 1, 1, 0, 0, 0, 0]);
      assert.equal(await card.locator('button .wi-btn').count(), 0, 'a button inside a button');
      if (lang === 'en') {
        const want = ['Thursday: bedtime is midnight.'];
        await page.mouse.move(0, 0);
        await tooltip(page, cell(1), want, phone ? 'tap' : 'hover');
        assert.equal(await view('week').getAttribute('aria-pressed'), 'true', 'the triangle does not open the day');
        await page.keyboard.press('Escape');
        await tooltip(page, cell(2), want, 'focus');
        await page.keyboard.press('Escape');
        const src = card.locator('.wk-foot .wk-src');
        assert.equal(flat(await src.evaluate((e) => e.firstChild.textContent)).trim(), 'Wake-up time and bedtime: from Family awake');
        await tooltip(page, src, ['No gap of 3 hours or more'], phone ? 'tap' : 'hover');
        await page.keyboard.press('Escape');
      }
      assert.equal(await page.evaluate(() => document.scrollingElement.scrollWidth <= innerWidth), true, 'scrolls sideways');
      await shot(page, '#status-plan', name + '-warned');
      await view('list').click(); // the list has no days, so its one triangle says everything
      const line = page.locator('#status-sleep-source');
      assert.equal(await line.locator('.wi-btn').count(), 1);
      if (lang === 'en') await tooltip(page, line, ['Thursday: bedtime is midnight.', 'No gap of 3 hours or more'], phone ? 'tap' : 'hover');
      await page.evaluate(() => window.ND.loadExtra());
      if (lang === 'en') assert.ok(await line.locator('.wi-tip').isVisible(), 'the refresh closed the tooltip');
      await page.keyboard.press('Escape');
      // a zone with no schedule: the card as it always was
      extra.now = { schedule_week: null };
      await page.evaluate(() => window.ND.loadExtra());
      assert.equal(await card.locator('[data-view]').count(), 0);
      assert.equal(await line.textContent(), '');
      assert.ok(await page.locator('#status-plan-24h').isVisible());
      const h = await page.locator('#status-plan-h').textContent();
      assert.equal(h, await page.evaluate(() => window.ND.t('dashboard.core.plan_title')));
      assert.deepEqual(page.errors, []);
      await page.close();
      n++;
    }

    // ---------- the card for any dashboard ----------
    for (const [name, width, dark, lang] of [['card-wide', 900, '', 'en'], ['card-narrow', 380, '1', 'en'], ['card-ar', 700, '', 'ar']]) {
      const page = await open(`/ha.html?lang=${lang}&dark=${dark}`, { viewport: { width, height: 800 } }, {});
      await page.locator('.wk-cal').waitFor({ timeout: 8000 });
      const narrow = width < 500;
      assert.equal(await page.locator('.wk-col').count(), narrow ? 1 : 7, 'a narrow card opens on the day');
      assert.equal(await page.locator('[data-view]').count(), 2, 'Day and Week only');
      assert.equal(await page.evaluate(() => document.scrollingElement.scrollWidth <= innerWidth), true, 'scrolls sideways');
      await shot(page, 'ha-card', name);
      if (lang === 'en') await tooltip(page, page.locator('.wk-b').nth(1), ['Morning', 'Heat 71°F, cool 77°F'], 'hover');
      await page.locator('[data-view="week"]').click();
      assert.equal(await page.locator('.wk-col').count(), 7);
      if (narrow) await shot(page, 'ha-card', name + '-week');
      await page.evaluate((times) => { window.answer = { week: window.answer.week, sleep_times: times }; const c = document.querySelector('climate-advisor-schedule-card'); c.setConfig({ entry_id: 'warned' }); }, SLEEP_TIMES);
      await page.locator('.wk-src').waitFor({ timeout: 3000 }); // Issue #2055: the same triangles as the dashboard
      await page.locator('[data-view="week"]').click();
      assert.equal(await page.locator('.wk-dc .wi-btn').count(), 2);
      if (lang === 'en') await tooltip(page, page.locator('.wk-dc').nth(1), ['Thursday: bedtime is midnight.'], 'hover');
      await shot(page, 'ha-card', name + '-warned');
      // a zone with no schedule says so plainly
      await page.evaluate(() => { window.answer = { week: null }; const c = document.querySelector('climate-advisor-schedule-card'); c.setConfig({ entry_id: 'other' }); });
      await page.waitForFunction(() => !document.querySelector('climate-advisor-schedule-card').shadowRoot.querySelector('.wk-cal'));
      if (lang === 'en') await page.locator('.msg', { hasText: 'This zone has no weekly schedule' }).waitFor({ timeout: 3000 });
      assert.equal(await page.locator('[data-view]').count(), 0);
      assert.deepEqual(page.errors, []);
      await page.close();
      n++;
    }
  } finally { await browser.close(); }
  console.log('week_view_2004: ' + n + ' checks passed');
})().catch((e) => { console.error('FAIL', e); process.exit(1); });
