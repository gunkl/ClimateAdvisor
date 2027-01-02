const { test, expect } = require('@playwright/test');
const FIX = require('../fixtures/new_dashboard_api.json');

// Issue #2179: Debug starts with the features in use, Analysis says what they did in seven days. The payloads follow
// feature_states.features_now() and FeatureWatchLive.week().

const ago = (h) => new Date(Date.now() - h * 3600e3).toISOString();
const json = (body) => (route) => route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(body) });
const FEATURES = [
  { id: 'comfort_period', acting: true, since: ago(1), details: { comfort_period: { name: 'Evening', heat: '71°F', cool: '77°F' } } },
  { id: 'outdoor_limits', acting: false, since: null, details: {} },
  { id: 'two_thermostats', acting: null, since: null, details: { heat_source: { in_use: 'Heat pump' } } },
];
const WEEK = { since: ago(50), rows: [
  { id: 'high_cost', times: 5, now: true, minutes: 620, ran_min: 0 },
  { id: 'start_early', times: 4, now: false, minutes: 130, ran_min: 75, ready: 3, checked: 4 },
  { id: 'backup_takeover', times: 1, now: false },
] };

async function open(page, tab, learning) {
  await page.route('**/api/climate_advisor/automation_state**', json(Object.assign({}, FIX.automation_state, { features: FEATURES })));
  await page.route('**/api/climate_advisor/learning**', json(Object.assign({}, FIX.learning, learning || {})));
  await page.goto('/new_dashboard.html#' + tab);
}
const errors = (page) => { const e = []; page.on('pageerror', (x) => e.push(String(x))); return e; };

test('Debug: features first, engine details and Backtest lab closed, a search opens what it matches', async ({ page }) => {
  const seen = errors(page);
  await open(page, 'debug');
  const first = page.locator('#dbg-groups section').first();
  await expect(first.locator('h2')).toContainText('Features now');
  await expect(first).toContainText(/acting now since .* name Evening/);
  await expect(first).toContainText('not acting now');
  await expect(first).toContainText('in use Heat pump');
  await expect(page.locator('#dbg-more')).not.toHaveAttribute('open', /.*/);
  await expect(page.locator('#dbg-more > summary')).toHaveText('Prediction engine details');
  await expect(page.locator('#dbg-bt-box')).not.toHaveAttribute('open', /.*/);
  await page.fill('#dbg-search', 'Primary engine');
  await expect(page.locator('#dbg-more')).toHaveAttribute('open', /.*/);
  expect(seen).toEqual([]);
});

test('Debug: Download diagnostics saves what Home Assistant would', async ({ page }) => {
  await page.route('**/api/climate_advisor/diagnostics**', json({ config: { a: 1 }, debug_state: {} }));
  await open(page, 'debug');
  await page.waitForSelector('#dbg-groups section');
  const [file] = await Promise.all([page.waitForEvent('download'), page.click('#dbg-dl-diag')]);
  expect(JSON.parse(require('fs').readFileSync(await file.path(), 'utf8'))).toEqual({ config: { a: 1 }, debug_state: {} });
});

test('Analysis: what the features did, the second thermostat and the whole-house fan', async ({ page }) => {
  const seen = errors(page);
  const day = Object.assign({}, FIX.learning.yesterday_record, { fan_runtime_minutes: 95 });
  await open(page, 'analysis', { features_week: WEEK, whole_house_fan: true, yesterday_record: day, unit: 'fahrenheit',
    second_thermostat: { name: 'Furnace', rates: { heat: 3.4 } } });
  await expect(page.locator('#an-week-sum')).toHaveText('3 features');
  await page.click('#an-d-week > summary');
  const rows = page.locator('#an-week .kv');
  await expect(rows.nth(0)).toContainText('High-cost period');
  await expect(rows.nth(0)).toContainText('on now');
  await expect(rows.nth(0)).toContainText('5 times · 10.3h in all · heating and cooling stayed off');
  await expect(rows.nth(1)).toContainText('ready on time: 3 of 4');
  await expect(rows.nth(2)).toContainText('1 time');
  await expect(page.locator('#an-week-sub')).toContainText('Recorded since');
  await expect(page.locator('#an-model')).toContainText(/Furnace.*: heats by about 3\.4°F an hour/);
  await expect(page.locator('#an-days .days-desk')).toContainText('Whole-house fan runtime');
  expect(seen).toEqual([]);
});

test('Analysis: a home where nothing happened yet says so', async ({ page }) => {
  await open(page, 'analysis', { features_week: { since: ago(1), rows: [] }, whole_house_fan: false, second_thermostat: null });
  await expect(page.locator('#an-week-sum')).toHaveText('Nothing to show yet.');
  await expect(page.locator('#an-days')).not.toContainText('Whole-house fan runtime');
});

test('Debug: what was learned from the heater power sensor, and how it is used', async ({ page }) => {
  const seen = errors(page);
  const learned = { state: 'learned', engine: 'Standard model (v4)', in_use: true, learned_at: ago(8), unit: '°F', usual_w: 900, highest_w: 1450,
    settings: [{ watts: 900, hours: 12.1, per_hour: 1.8 }, { watts: 1450, hours: 2.1, per_hour: 3.1 }],
    counts_on: { watts: 1450, times_usual: 1.61, per_hour: 3.1 },
    recorded: { hours: 14.2, unread_hours: 1.1, idle_hours: 0, from: ago(200), to: ago(9) } };
  const show = async (value) => {
    await page.unrouteAll();
    await page.route('**/api/climate_advisor/automation_state**', json(Object.assign({}, FIX.automation_state, { features: FEATURES, heater_learning: value })));
    await page.goto('/new_dashboard.html#debug');
    await page.reload();
    await page.waitForSelector('#dbg-groups section');
  };
  const group = page.locator('#dbg-groups section', { hasText: 'Heater power, what it learned' });
  await show(learned);
  await expect(group).toContainText('learned and in use (Standard model (v4))');
  await expect(group).toContainText('14.2 h of heating with a power reading');
  await expect(group).toContainText('1.1 h left out, the sensor could not be read');
  await expect(group).toContainText(/Setting 900 W\s*warms the home 1\.8 °F\/h · 12\.1 h seen/);
  await expect(group).toContainText('1.61 × the usual');
  await expect(group).toContainText(/Heating demand 100%\s*1,?450 W/);
  await show({ state: 'learning', recorded: null, needs_hours: 0.5 });
  await expect(group).toContainText('no heating with a power reading yet');
  await show(null);
  await expect(page.locator('#dbg-groups')).not.toContainText('Heater power');
  expect(seen).toEqual([]);
});
