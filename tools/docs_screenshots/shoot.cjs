// The README screenshots: the real dashboard page (custom_components/climate_advisor/frontend), served locally, with
// every API answer read from the JSON files payloads.py wrote (a made-up house, never real data). Dark theme, 1200 px
// wide, America/Chicago, the page clock frozen at the house's "now", so two runs give the same pictures.
//
// Usage (from the repository root):
//   python tools/docs_screenshots/payloads.py OUT_DIR
//   node tools/docs_screenshots/shoot.cjs custom_components/climate_advisor/frontend OUT_DIR docs/screenshots
//
// Writes status.png, forecast_3d.png, forecast_24h.png, ai.png, ai_investigation.png, rooms.png, schedule.png and
// schedule_card.png. Exits non-zero,
// naming the problem, when the page throws, asks for an API answer there is no file for, or a view does not render
// (an error box, a "Loading..." left behind, a raw message key on screen), so the nightly job notices.
// Locally the preinstalled `playwright`; in CI `playwright-core` with the runner's Chrome (CA_CHROME).
let chromium;
try { ({ chromium } = require('playwright')); } catch (e) { ({ chromium } = require('playwright-core')); }
// Software raster with whole-tile repaints: without these, rounded corners and line edges can differ by one shade
// between two runs of the same page.
const STEADY = ['--disable-gpu', '--disable-partial-raster', '--disable-skia-runtime-opts', '--force-color-profile=srgb'];
const LAUNCH = process.env.CA_CHROME ? { executablePath: process.env.CA_CHROME, args: ['--no-sandbox', ...STEADY] } : { args: STEADY };
const http = require('http');
const fs = require('fs');
const path = require('path');

const [FE_ARG, DATA_ARG, OUT_ARG] = process.argv.slice(2);
if (!FE_ARG || !DATA_ARG || !OUT_ARG) {
  console.error('usage: node shoot.cjs FRONTEND_DIR PAYLOAD_DIR SCREENSHOTS_DIR');
  process.exit(2);
}
const FE = path.resolve(FE_ARG), DATA = path.resolve(DATA_ARG), OUT = path.resolve(OUT_ARG);
const PORT = Number(process.env.CA_SHOTS_PORT) || 8766;
const W = 1200, H = 940;
const TYPES = { '.js': 'text/javascript; charset=utf-8', '.css': 'text/css; charset=utf-8', '.html': 'text/html; charset=utf-8',
  '.json': 'application/json; charset=utf-8', '.png': 'image/png', '.svg': 'image/svg+xml' };

const problems = [];
const missing = new Set();

// The house's "now" (the status payload's reading time): the page's Date is frozen there.
const NOW_ISO = JSON.parse(fs.readFileSync(path.join(DATA, 'status.json'), 'utf8')).indoor_sensors_now_at;

// GET /api/climate_advisor/<endpoint>?<query> -> DATA/<endpoint>.<key>-<value>....json (keys sorted, entry_id left
// out), else DATA/<endpoint>.json. Names are built from [a-z0-9_-] only, so no request reaches outside DATA.
function apiFile(endpoint, params) {
  if (!/^[a-z0-9_]+$/.test(endpoint)) return null;
  const keys = [...params.keys()].filter(k => k !== 'entry_id' && k !== 'v').sort();
  const parts = keys.map(k => (k + '-' + params.get(k)).replace(/[^a-z0-9_-]/gi, '_'));
  for (const name of [[endpoint, ...parts].join('.'), endpoint]) {
    const f = path.join(DATA, name + '.json');
    if (f.startsWith(DATA + path.sep) && fs.existsSync(f)) return f;
  }
  return null;
}

const srv = http.createServer((q, r) => {
  const u = new URL(q.url, 'http://localhost');
  const p = decodeURIComponent(u.pathname);
  if (p.startsWith('/api/climate_advisor/')) {
    const ep = p.slice('/api/climate_advisor/'.length);
    const f = q.method === 'GET' ? apiFile(ep, u.searchParams) : null;
    if (f) { r.writeHead(200, { 'content-type': TYPES['.json'] }); return r.end(fs.readFileSync(f)); }
    missing.add(q.method + ' ' + ep + (u.search || ''));
    r.writeHead(404, { 'content-type': TYPES['.json'] }); return r.end('{}');
  }
  if (p === CARD_PAGE) { r.writeHead(200, { 'content-type': TYPES['.html'] }); return r.end(cardPage()); }
  // Serve only files inside the frontend folder (no "../" escapes from the request path).
  const f = path.resolve(FE, '.' + path.posix.normalize('/' + p.replace('/climate_advisor/frontend/', '')));
  if (!f.startsWith(FE + path.sep)) { r.writeHead(403); return r.end(); }
  if (fs.existsSync(f) && fs.statSync(f).isFile()) {
    r.writeHead(200, { 'content-type': TYPES[path.extname(f)] || 'application/octet-stream' });
    return r.end(fs.readFileSync(f));
  }
  r.writeHead(404); r.end();
});

// A stand-in for a Home Assistant dashboard (dark theme): the shipped card script, and a `hass` that answers the card's
// one service call with the same calendar the Status tab gets.
const CARD_PAGE = '/ha_dashboard.html';
const cardPage = () => `<!doctype html><html lang="en"><head><meta charset="utf-8"><style>
body{margin:0;padding:16px;width:420px;box-sizing:border-box;font-family:Roboto,system-ui,sans-serif;font-size:14px;background:#111;color-scheme:dark;
--primary-text-color:#e1e1e1;--secondary-text-color:#9b9b9b;--card-background-color:#1c1c1c;--divider-color:#333;--secondary-background-color:#282828}</style>
<script>customElements.define('ha-card', class extends HTMLElement { constructor() { super(); this.attachShadow({ mode: 'open' }).innerHTML =
'<style>:host{display:block;box-sizing:border-box;background:var(--card-background-color);border:1px solid var(--divider-color);border-radius:12px}</style><slot></slot>'; } });</script>
<script type="module" src="/climate_advisor/frontend/ca_rooms_card.js?v=docs"></script></head><body><script type="module">
await customElements.whenDefined('climate-advisor-schedule-card');
const week = ${JSON.stringify(JSON.parse(fs.readFileSync(path.join(DATA, 'settings_extra.json'), 'utf8')).schedule_week)};
const card = document.createElement('climate-advisor-schedule-card');
card.setConfig({ type: 'custom:climate-advisor-schedule-card', entry_id: 'main_floor' });
document.body.appendChild(card);
card.hass = { locale: { language: 'en' }, themes: { darkMode: true }, entities: {}, devices: {}, states: {},
  services: { climate_advisor: { get_schedule_week: {} } }, callWS: () => Promise.resolve({ response: { week } }) };
</script></body></html>`;

const PAGE = `http://localhost:${PORT}/climate_advisor/frontend/new_dashboard.html`;

async function openPage(browser, hash, height) {
  const ctx = await browser.newContext({ viewport: { width: W, height: height || H }, deviceScaleFactor: 1, colorScheme: 'dark',
    timezoneId: 'America/Chicago', locale: 'en-US' });
  const page = await ctx.newPage();
  page.on('pageerror', e => problems.push(`${hash}: page error: ${e.message}`));
  page.on('console', m => { if (m.type() === 'error' && !/Failed to load resource/.test(m.text())) problems.push(`${hash}: console error: ${m.text()}`); });
  await page.clock.setFixedTime(new Date(NOW_ISO));
  // a token, so the page does not wait for Home Assistant's login before its first call
  await page.addInitScript(() => { try { localStorage.setItem('hassTokens', JSON.stringify({ access_token: 'docs' })); } catch (e) { /* none */ } });
  await page.goto(PAGE + hash);
  await page.waitForFunction(() => window.ND && ND.status, null, { timeout: 20000 });
  return { ctx, page };
}

// Every view must be drawn: no error box, no "Loading..." left, no raw catalog key, no "could not load" in the area shot.
async function check(page, name, selector) {
  const bad = await page.evaluate((sel) => {
    const root = document.querySelector(sel);
    if (!root) return ['missing ' + sel];
    const out = [];
    root.querySelectorAll('.err').forEach(e => { if (e.offsetParent && e.textContent.trim()) out.push('error box: ' + e.textContent.trim().slice(0, 120)); });
    const text = root.innerText || '';
    if (/Loading\.\.\.|Loading…/.test(text)) out.push('still loading');
    if (/could not load|failed to load|load_failed/i.test(text)) out.push('load failure text');
    const keys = text.match(/\b(dashboard|status|common|timeline|settings|errors)\.[a-z_]+\.[a-z_.]+\b/g);
    if (keys) out.push('raw message keys: ' + keys.slice(0, 5).join(', '));
    return out;
  }, selector);
  bad.forEach(b => problems.push(`${name}: ${b}`));
}

async function settle(page, ms) { await page.waitForTimeout(ms || 600); }
// an element's top / bottom edge in page (document) coordinates
function docTop(page, sel) { return page.$eval(sel, e => e.getBoundingClientRect().top + window.scrollY); }
function docBottom(page, sel) { return page.$eval(sel, e => e.getBoundingClientRect().bottom + window.scrollY); }
// One element, shot the same way every time: scrolled to a fixed whole-pixel position first (a scroll Playwright picks
// itself can differ by a fraction of a pixel between runs and change the anti-aliased edge).
async function shootElement(page, sel, file) {
  await page.$eval(sel, e => window.scrollTo(0, Math.max(0, Math.floor(e.getBoundingClientRect().top + window.scrollY) - 8)));
  await settle(page, 300);
  const r = await page.$eval(sel, e => { const b = e.getBoundingClientRect(); return { x: b.left, y: b.top, w: b.width, h: b.height }; });
  await page.screenshot({ path: path.join(OUT, file), clip: { x: Math.round(r.x), y: Math.round(r.y), width: Math.round(r.w), height: Math.round(r.h) } });
}

async function shootStatus(browser) {
  const { ctx, page } = await openPage(browser, '#status');
  await page.waitForSelector('#status-grid .tile', { timeout: 15000 });
  await page.waitForFunction(() => window.CAChartV2 && CAChartV2.data() && CAChartV2.timeline && CAChartV2.timeline(), null, { timeout: 15000 });
  await settle(page, 1200);
  await check(page, 'status.png', '#panel-status');
  await page.screenshot({ path: path.join(OUT, 'status.png'), clip: { x: 0, y: 0, width: W, height: H } });

  for (const range of ['24h', '3d']) {
    const name = range === '3d' ? 'forecast_3d.png' : 'forecast_24h.png';
    if (range !== '24h') {
      await page.evaluate(() => { window.__caChart = CAChartV2.data(); });
      await page.click(`.range-btn[data-range='${range}']`);
      await page.waitForFunction(() => CAChartV2.data() !== window.__caChart, null, { timeout: 15000 });
      await settle(page, 1200);
    }
    await check(page, name, '#status-chart');
    await shootElement(page, '#status-chart', name);
  }
  await ctx.close();
}

// schedule.png: the Status tab's week with one period's details open. schedule_card.png: the same calendar as the card
// for any dashboard, in one dashboard column (twice the pixels, so it stays sharp at that small size).
async function shootSchedule(browser) {
  const { ctx, page } = await openPage(browser, '#status');
  await page.waitForSelector('#status-plan [data-view="week"]', { timeout: 15000 });
  await page.click('#status-plan [data-view="week"]');
  await page.$eval('#status-plan', e => window.scrollTo(0, Math.max(0, Math.floor(e.getBoundingClientRect().top + window.scrollY) - 8)));
  await settle(page);
  await page.locator('#status-week .wi-btn', { hasText: 'Home office' }).hover();
  await settle(page);
  await check(page, 'schedule.png', '#status-plan');
  const r = await page.$eval('#status-plan', e => { const b = e.getBoundingClientRect(); return { x: b.left, y: b.top, width: b.width, height: b.height }; });
  await page.screenshot({ path: path.join(OUT, 'schedule.png'), clip: Object.fromEntries(Object.entries(r).map(([k, v]) => [k, Math.round(v)])) });
  await ctx.close();

  const card = await browser.newContext({ viewport: { width: 420, height: 700 }, deviceScaleFactor: 2, colorScheme: 'dark',
    timezoneId: 'America/Chicago', locale: 'en-US' });
  const cp = await card.newPage();
  cp.on('pageerror', e => problems.push(`schedule_card.png: page error: ${e.message}`));
  cp.on('console', m => { if (m.type() === 'error') problems.push('schedule_card.png: console error: ' + m.text()); });
  await cp.clock.setFixedTime(new Date(NOW_ISO));
  await cp.goto(`http://localhost:${PORT}${CARD_PAGE}`);
  const el = cp.locator('climate-advisor-schedule-card');
  await el.locator('.wi-btn').first().waitFor({ timeout: 15000 });
  await settle(cp);
  await el.locator('[data-day="2"]').click(); // Saturday: a slow morning, a film in the evening and a late night
  await cp.mouse.move(0, 0);
  await settle(cp);
  const text = await el.locator('ha-card').innerText();
  if (/dashboard\.[a-z_]+\.|could not|Loading/i.test(text)) problems.push('schedule_card.png: ' + text.slice(0, 120));
  await el.screenshot({ path: path.join(OUT, 'schedule_card.png') });
  await card.close();
}

async function shootAnalysis(browser) {
  const { ctx, page } = await openPage(browser, '#analysis');
  await page.waitForSelector('#an-kpis .tile', { timeout: 15000 });
  await page.waitForSelector('#analysis-rooms:not([hidden]) .car', { timeout: 15000 });
  await page.waitForSelector('#unified-history-list .hist-row', { state: 'attached', timeout: 15000 });
  await settle(page, 1000);

  // rooms.png: the Rooms section as it is
  await check(page, 'rooms.png', '#analysis-rooms');
  await shootElement(page, '#analysis-rooms', 'rooms.png');

  // ai.png: the Analysis tab from the top: the headline numbers, the suggestion, and the More detail card with the Days
  // table and what the features did this week open; the closed rows below it show their one-line summaries down to "Your house" (what it has learned). The
  // Rooms section has its own picture (rooms.png), so it is hidden here.
  await page.evaluate(() => {
    document.getElementById('analysis-rooms').hidden = true;
    document.getElementById('an-d-days').open = true;
    document.getElementById('an-d-week').open = true;
    window.scrollTo(0, 0);
  });
  await settle(page);
  await check(page, 'ai.png', '#panel-analysis');
  const houseBottom = await docBottom(page, '#an-d-house > summary');
  await page.screenshot({ path: path.join(OUT, 'ai.png'), fullPage: true, clip: { x: 0, y: 0, width: W, height: Math.round(houseBottom + 14) } });

  // ai_investigation.png: the Reports row with the week's AI investigation opened from the saved reports
  await page.evaluate(() => {
    document.getElementById('an-d-days').open = false;
    document.getElementById('an-d-rep').open = true;
  });
  await page.selectOption('#report-type', 'investigation');
  await page.click('#unified-history-list .hist-row button[data-h="open"]');
  await page.waitForSelector('#report-content details', { timeout: 10000 });
  await settle(page);
  await check(page, 'ai_investigation.png', '#an-d-rep');
  const top = await docTop(page, '#an-d-rep'), pageH = await page.evaluate(() => document.documentElement.scrollHeight);
  const y = Math.max(0, Math.min(Math.round(top - 12), pageH - H));
  await page.screenshot({ path: path.join(OUT, 'ai_investigation.png'), fullPage: true, clip: { x: 0, y, width: W, height: H } });
  await ctx.close();
}

srv.listen(PORT, async () => {
  let browser;
  try {
    fs.mkdirSync(OUT, { recursive: true });
    browser = await chromium.launch(LAUNCH);
    await shootStatus(browser);
    await shootSchedule(browser);
    await shootAnalysis(browser);
  } catch (e) {
    problems.push('failed: ' + (e && e.stack || e));
  } finally {
    if (browser) await browser.close();
    srv.close();
  }
  missing.forEach(m => problems.push('no answer for API call: ' + m + ' (add it to payloads.py)'));
  if (problems.length) {
    console.error('Screenshots NOT ok:\n  ' + problems.join('\n  '));
    process.exitCode = 1;
  } else {
    console.log('Screenshots written to ' + OUT);
  }
});
