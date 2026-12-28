const { test, expect } = require('@playwright/test');

// Issue #1985: while every thermostat is off and starts again past a safe temperature, the chart shows those
// temperatures as lines (no band), in the past and until the next hour with a band.
const H = 3600000;

async function open(page, { limits, off }) {
  await page.route('**/api/climate_advisor/chart_data**', async (route) => {
    const resp = await route.fetch(), body = await resp.json(), now = Date.now();
    body.state_log.forEach(e => {
      if (now - Date.parse(e.ts) > 4 * H) return;
      e.band_off = true;
      if (off === 'restart') Object.assign(e, limits.lower != null ? { hold_lower: limits.lower } : {}, limits.upper != null ? { hold_upper: limits.upper } : {});
    });
    body.band_off = true;
    body.restart_limits = off === 'restart' ? limits : { lower: null, upper: null };
    body.target_band = (body.target_band || []).filter(e => Date.parse(e.ts) > now + 6 * H);
    await route.fulfill({ response: resp, body: JSON.stringify(body) });
  });
  await page.goto('/new_dashboard.html');
  await page.waitForFunction(() => typeof Chart !== 'undefined' && !!Chart.getChart(document.getElementById('temp-chart')), { timeout: 8000 });
}

const lines = page => page.evaluate(() => {
  const now = Date.now(), ds = Chart.getChart(document.getElementById('temp-chart')).data.datasets;
  const out = {};
  ds.filter(d => d.caId === 'ov:band').forEach(d => {
    const near = d.data.filter(p => p.x > now - 3 * 3600000 && p.x < now + 5 * 3600000);
    out[d.caPart] = { hidden: d.hidden, label: d.label, values: [...new Set(near.map(p => p.y))], end: Math.max(...d.data.filter(p => p.y != null).map(p => p.x)) - now };
  });
  return out;
});

test('both restart temperatures are drawn and there is no band', async ({ page }) => {
  await open(page, { off: 'restart', limits: { lower: 61, upper: 86 } });
  const l = await lines(page);
  expect(l.restart_low.values).toEqual([61]);
  expect(l.restart_high.values).toEqual([86]);
  expect(l.restart_low.label).toBe('Restarts below');
  expect(l.restart_low.end).toBeGreaterThan(5 * H);
  expect(l.lower.values.filter(v => v != null)).toEqual([]);
  await expect(page.locator('#chart-hover-panel')).toContainText('Restarts below');
});

test('a thermostat that only heats has one line', async ({ page }) => {
  await open(page, { off: 'restart', limits: { lower: 61, upper: null } });
  const l = await lines(page);
  expect(l.restart_low.values).toEqual([61]);
  expect(l.restart_high).toBeUndefined();
});

test('completely off has no lines', async ({ page }) => {
  await open(page, { off: 'full', limits: {} });
  expect((await lines(page)).restart_low).toBeUndefined();
});

test('the band button hides and shows them', async ({ page }) => {
  await open(page, { off: 'restart', limits: { lower: 61, upper: 86 } });
  await page.evaluate(() => toggleSeries('ov:band'));
  expect((await lines(page)).restart_low.hidden).toBe(true);
  await page.evaluate(() => toggleSeries('ov:band'));
  expect((await lines(page)).restart_low.hidden).toBe(false);
});
