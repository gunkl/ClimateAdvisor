// Issue #1934: after an update the dashboard loads its new files together. Opens entry.html?v=abc (as Home Assistant's
// panel does) from a local stand-in server in Chromium (Playwright) and checks that it lands on new_dashboard.html?v=abc,
// that every script, stylesheet and translation file it asks for carries v=abc, and that CAI18N and ND start with no
// page error. Then the same page without ?v= (still works, files unversioned), and that CAPage refuses to write a tag
// once the page is parsed. Usage: node tests/page_versions_1934.cjs   (needs the playwright package and its Chromium)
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

function fail(msg) { console.error('FAIL ' + msg); process.exit(1); }

async function open(browser, address) {
  const page = await browser.newPage();
  const errors = [];
  const files = []; // every request for a file in the frontend folder (not the API)
  page.on('pageerror', (e) => errors.push(String(e && e.message || e)));
  await page.addInitScript(() => {
    try { localStorage.setItem('hassTokens', JSON.stringify({ access_token: 'mock-token' })); } catch (e) { /* none */ }
  });
  await page.route(ORIGIN + '/**', (route) => {
    const req = route.request(), u = new URL(req.url());
    if (u.pathname.startsWith('/api/')) {
      return route.fulfill({ status: 503, contentType: 'application/json', body: '{"error":"stand-in server"}' });
    }
    const rel = decodeURIComponent(u.pathname.slice(1));
    const file = path.join(FE, rel);
    files.push({ rel, v: u.searchParams.get('v'), type: req.resourceType() });
    if (!file.startsWith(FE + path.sep) || !fs.existsSync(file)) return route.fulfill({ status: 404, body: '' });
    return route.fulfill({ body: fs.readFileSync(file), contentType: TYPES[path.extname(rel)] || 'application/octet-stream' });
  });
  await page.goto(ORIGIN + address);
  await page.waitForURL(/new_dashboard\.html/);
  await page.waitForFunction(() => window.ND && window.CAI18N && window.CAI18N.ready);
  await page.evaluate(() => window.CAI18N.ready);
  await page.waitForLoadState('networkidle');
  return { page, errors, files };
}

(async () => {
  const browser = await chromium.launch(LAUNCH);
  let checks = 0;
  try {
    // ---- with the panel's version ----
    {
      const { page, errors, files } = await open(browser, '/entry.html?v=abc');
      if (!/\/new_dashboard\.html\?v=abc(#|$)/.test(page.url())) fail('entry.html did not carry ?v=abc on: ' + page.url());
      checks++;
      const loaded = files.filter((f) => f.rel !== 'entry.html');
      const want = (rel) => loaded.some((f) => f.rel === rel);
      for (const rel of ['new_dashboard.html', 'chart_v2.css', 'i18n.js', 'nd_rooms.js', 'ca_rooms_view.js', 'nd_core.js', 'i18n/index.json', 'i18n/dashboard/en.json']) {
        if (!want(rel)) fail('never requested ' + rel);
      }
      checks++;
      const bare = loaded.filter((f) => f.v !== 'abc');
      if (bare.length) fail('requested without v=abc: ' + JSON.stringify(bare));
      for (const kind of ['script', 'stylesheet', 'fetch']) {
        if (!loaded.some((f) => f.type === kind)) fail('no ' + kind + ' request seen');
      }
      checks++;
      if (errors.length) fail('page errors: ' + errors.join(' | '));
      const state = await page.evaluate(() => ({ v: window.CAPage.v, lang: window.CAI18N.lang, nd: typeof window.ND.start, tabs: !!document.querySelector('#panel-analysis') }));
      if (state.v !== 'abc' || state.lang !== 'en' || state.nd !== 'function' || !state.tabs) fail('did not start: ' + JSON.stringify(state));
      checks++;
      // links to the other pages keep the version
      const href = await page.evaluate(() => document.getElementById('dbg-bt-link').getAttribute('href'));
      if (!/^prediction_accuracy\.html(\?zone=[^&]*)?[?&]v=abc$/.test(href)) fail('backtest link without v=abc: ' + href);
      checks++;
      // once parsed, CAPage writes nothing (document.write would wipe the page)
      const refused = await page.evaluate(() => { try { window.CAPage.script('nd_rooms.js'); return false; } catch (e) { return true; } });
      if (!refused) fail('CAPage.script() wrote a tag after the page was parsed');
      if (!(await page.evaluate(() => !!document.getElementById('panel-analysis')))) fail('the page was wiped');
      checks++;
      await page.close();
    }
    // ---- opened without a version: still works, files unversioned ----
    {
      const { page, errors, files } = await open(browser, '/new_dashboard.html');
      if (errors.length) fail('without ?v=: page errors: ' + errors.join(' | '));
      const versioned = files.filter((f) => f.v !== null);
      if (versioned.length) fail('without ?v=: a file asked with a version: ' + JSON.stringify(versioned));
      if (!files.some((f) => f.rel === 'nd_rooms.js')) fail('without ?v=: nd_rooms.js never loaded');
      if (!(await page.evaluate(() => window.CAPage.v === '' && typeof window.ND.start === 'function'))) fail('without ?v=: did not start');
      checks++;
      await page.close();
    }
    // ---- a version that could break out of the written tag is ignored ----
    {
      const { page, errors, files } = await open(browser, '/new_dashboard.html?v=a%22%3E%3Cb');
      if (errors.length) fail('odd ?v=: page errors: ' + errors.join(' | '));
      if (files.some((f) => f.v !== null && f.rel !== 'new_dashboard.html')) fail('odd ?v= was used');
      checks++;
      await page.close();
    }
  } finally {
    await browser.close();
  }
  console.log('page_versions_1934: ' + checks + ' checks passed');
})().catch((e) => fail(e && e.stack || e));
