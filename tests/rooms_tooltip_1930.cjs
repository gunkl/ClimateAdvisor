// Issue #1930: a tooltip inside the Rooms table floats above the page, so showing it never changes the size of its
// section or adds a scroll bar. Renders tests/fixtures/rooms_view_1930.json with the shipped i18n.js, ca_warn.js and
// ca_rooms_view.js in Chromium (Playwright), at a desktop and a phone width, in light and dark, and checks that
// hovering the "Learning" info icon and the Steering pill leaves the table's scroll container and the page the same
// size, that the tooltip shows inside the viewport, and that the page never scrolls sideways.
// Usage: node tests/rooms_tooltip_1930.cjs   (needs the playwright package and its Chromium; SHOT_DIR=dir saves
// screenshots)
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
const FIXTURE = fs.readFileSync(path.join(__dirname, 'fixtures', 'rooms_view_1930.json'), 'utf8');
const PAGE = `<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<style>body{margin:0;padding:12px 16px;font-family:system-ui,sans-serif;font-size:14px;background:var(--bg);color:var(--ink)}
:root{--bg:#f6f6f4;--panel:#fff;--ink:#0b0b0b;--ink2:#52514e;--muted:#6b6a66;--rule:#e4e3df;--chip:#f1f0ec;--s1:#1a64ba;--on-s1:#fff;
--heat:#c93a39;--warn:#8a4600;--warnbg:#fff4e5;--ok:#17703f;--okbg:#e8f5ec;--cold:#0e8f9e;--warm:#c25e0a}
:root[data-theme=dark]{--bg:#141413;--panel:#1f1f1d;--ink:#f0efec;--ink2:#c3c2b7;--muted:#a3a29b;--rule:#3a3936;--chip:#2c2c2a;
--s1:#5aa0f0;--on-s1:#08121f;--heat:#e66767;--warn:#f0a63c;--warnbg:#3a2a12;--ok:#4cc38a;--okbg:#14301f;--cold:#4cc7d4;--warm:#ff9a4a}
.card{background:var(--panel);border:1px solid var(--rule);border-radius:12px;padding:12px 14px}</style>
<script src="intl-messageformat.iife.js"></script><script src="i18n.js"></script><script src="ca_warn.js"></script><script src="ca_rooms_view.js"></script>
</head><body><section class="card"><h2>Rooms</h2><div id="rooms"></div></section>
<script>CAI18N.init({}).then(function(){ window.view = CARoomsView.render(document.getElementById('rooms'), ${FIXTURE}); window.ready = true; });</script></body></html>`;

function fail(msg) { console.error('FAIL ' + msg); process.exit(1); }

(async () => {
  const browser = await chromium.launch(LAUNCH);
  let checks = 0;
  try {
    for (const [width, theme] of [[900, 'light'], [390, 'dark'], [360, 'light']]) {
      const page = await browser.newPage({ viewport: { width, height: 800 } });
      await page.route('http://ca.test/**', (route) => {
        const rel = decodeURIComponent(new URL(route.request().url()).pathname.slice(1));
        if (rel === 'page.html') return route.fulfill({ body: PAGE, contentType: 'text/html' });
        const file = path.join(FE, rel);
        if (!file.startsWith(FE) || !fs.existsSync(file)) return route.fulfill({ status: 404, body: '' });
        return route.fulfill({ body: fs.readFileSync(file), contentType: rel.endsWith('.json') ? 'application/json' : 'text/javascript' });
      });
      await page.goto('http://ca.test/page.html');
      await page.evaluate((t) => document.documentElement.setAttribute('data-theme', t), theme);
      await page.waitForFunction(() => window.ready === true);
      const sizes = () => page.evaluate(() => {
        const sc = document.querySelector('.car-scroll');
        const d = document.scrollingElement;
        return { sw: sc.scrollWidth, sh: sc.scrollHeight, cw: sc.clientWidth, ch: sc.clientHeight, dw: d.scrollWidth, dh: d.scrollHeight, vw: d.clientWidth };
      });
      const before = await sizes();
      if (before.dw > before.vw) fail(`${width}px: the page scrolls sideways (${before.dw} > ${before.vw})`);
      checks++;
      for (const sel of ['.car-tbl .wi-info .wi-btn', '.car-ai .wi-tipw .wi-btn']) {
        const btn = page.locator(sel).first();
        await btn.scrollIntoViewIfNeeded();
        await btn.hover();
        const tip = page.locator(sel.replace(/ \.wi-btn$/, '') + '.open .wi-tip').first();
        await tip.waitFor({ state: 'visible', timeout: 3000 });
        const box = await tip.boundingBox();
        if (!box || box.x < 7.5 || box.x + box.width > width - 7.5) fail(`${width}px ${sel}: the tooltip leaves the viewport ${JSON.stringify(box)}`);
        const after = await sizes();
        for (const k of ['sw', 'sh', 'cw', 'ch', 'dw', 'dh']) {
          if (after[k] !== before[k]) fail(`${width}px ${sel}: hovering changed ${k} from ${before[k]} to ${after[k]}`);
        }
        checks++;
        if (process.env.SHOT_DIR && sel.includes('wi-info')) {
          await page.screenshot({ path: path.join(process.env.SHOT_DIR, `rooms_${width}_${theme}_tip.png`), fullPage: true });
        }
        await page.mouse.move(0, 0);
        await tip.waitFor({ state: 'hidden', timeout: 3000 });
      }
      if (process.env.SHOT_DIR) {
        await page.evaluate(() => document.querySelectorAll('.car details').forEach((d) => { d.open = true; }));
        await page.screenshot({ path: path.join(process.env.SHOT_DIR, `rooms_${width}_${theme}.png`), fullPage: true });
      }
      await page.close();
    }
  } finally {
    await browser.close();
  }
  console.log('rooms_tooltip_1930: ' + checks + ' checks passed');
})().catch((e) => fail(e && e.stack || e));
