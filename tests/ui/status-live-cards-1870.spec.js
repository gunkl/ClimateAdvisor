const { test, expect } = require('@playwright/test');

// Issue #1870: the Status tab's indoor sensor cards show the reading now (the status payload's indoor_sensors_now),
// not the chart's last logged point, which can be 30 minutes old or more. On refresh the card used to show the right
// value first (before the chart data arrived) and then change to the older one.
//  - a card shows the live reading when the chart's last point differs;
//  - the chart's last point only when the sensor has no reading now (its tooltip says when it was logged);
//  - the first draw (no chart data yet) and the later draws show the same cards with the same values;
//  - a status refresh brings a new reading with no new chart row;
//  - the outdoor card's "Forecast" line is the payload's figure for this hour.
// The bedroom sensor is a line on the thermostat card (no Room steering card here), not a card of its own.

const SENSORS = [
  { id: 'climate.hall', name: 'Hallway', role: 'thermostat', role_code: 'thermostat', role_msg: { key: 'status.sensor_role.thermostat', params: {} }, primary: true },
  { id: 'sensor.bed', name: 'Bedroom', role: 'bedroom sensor', role_code: 'bedroom_sensor', role_msg: { key: 'status.sensor_role.bedroom_sensor', params: {} }, primary: false },
];
const OLD = '2026-12-10T08:00:00Z'; // the chart's last row: long before "now"

function status(over) {
  return Object.assign({
    unit: 'fahrenheit', day_type: 'mild', trend_direction: 'stable', trend_magnitude: 0,
    hvac_mode: 'heat', hvac_action: 'idle', current_setpoint: 68, ca_target_heat: 68,
    indoor_temp: 70.4, outdoor_temp: 47.8, automation_enabled: true, automation_status: 'active',
    status_code: 'active', automation_status_msg: { key: 'status.auto.active', params: {} },
    occupancy_mode: 'home', compliance_score: 0.9, contact_sensors: [],
    indoor_sensors_meta: SENSORS,
    indoor_sensors_now: { 'climate.hall': 70.4, 'sensor.bed': 66.1 },
    indoor_sensors_now_at: new Date().toISOString(),
    weather_service_now: 50.0,
  }, over || {});
}

// gate: a promise the chart response waits on (the first draw happens before it resolves).
async function route(page, st, gate) {
  await page.route('**/api/climate_advisor/status*', (r) => r.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(st.current) }));
  await page.route('**/api/climate_advisor/chart_data*', async (r) => {
    const resp = await r.fetch();
    const body = await resp.json();
    body.unit = 'fahrenheit';
    body.state_log = body.state_log.map((e) => Object.assign({}, e, { pred_outdoor: 54.0, pred_outdoor_avg: null }));
    body.indoor_sensors = SENSORS;
    body.actual_indoor_sensors = {
      'climate.hall': [{ time: '2026-12-10T07:30:00Z', temp: 66.0 }, { time: OLD, temp: 67.0 }],
      'sensor.bed': [{ time: '2026-12-10T07:30:00Z', temp: 64.0 }, { time: OLD, temp: 65.0 }],
    };
    if (gate) await gate;
    await r.fulfill({ response: resp, body: JSON.stringify(body) });
  });
}
const chartLoaded = (page) => page.waitForFunction(() => !!(window.CAChartV2 && CAChartV2.data() && CAChartV2.data().actual_indoor_sensors), null, { timeout: 8000 });
const cards = (page) => page.$$eval('#status-grid > .tile', (ts) => ts.map((t) => [t.id, t.querySelector('.v').innerText.trim(),
  [...t.querySelectorAll('.sensor-line')].map((n) => n.innerText.trim()).join('|')]));

test.describe('Status sensor cards show the reading now (Issue #1870)', () => {
  test('the live reading, not the chart\'s last point; the tooltip is the read time', async ({ page }) => {
    const st = { current: status() };
    await route(page, st);
    await page.goto('/new_dashboard.html');
    await chartLoaded(page);
    await expect(page.locator('#status-card-hallway .v')).toHaveText('70.4°F');
    await expect(page.locator('#status-bedroom-line')).toHaveText('Bedroom 66.1°F · read during sleep');
    await expect(page.locator('#status-card-bedroom')).toHaveCount(0);
    const title = await page.locator('#status-card-hallway').getAttribute('title');
    const oldTitle = await page.evaluate((t) => 'Logged ' + ND.fmtTime(t), OLD);
    expect(title).not.toBe(oldTitle);
  });

  test('no reading now: the chart\'s last point, with when it was logged', async ({ page }) => {
    const st = { current: status({ indoor_sensors_now: { 'climate.hall': 70.4, 'sensor.bed': null } }) };
    await route(page, st);
    await page.goto('/new_dashboard.html');
    await chartLoaded(page);
    await expect(page.locator('#status-bedroom-line')).toHaveText('Bedroom 65.0°F · read during sleep');
    const want = await page.evaluate((t) => 'Bedroom · bedroom sensor · Logged ' + ND.fmtTime(t), OLD);
    await expect(page.locator('#status-bedroom-line')).toHaveAttribute('title', want);
    await expect(page.locator('#status-card-hallway .v')).toHaveText('70.4°F');
  });

  test('before and after the chart data arrives: the same cards, the same values, no flash', async ({ page }) => {
    let release;
    const gate = new Promise((res) => { release = res; });
    const st = { current: status() };
    await route(page, st, gate);
    await page.goto('/new_dashboard.html');
    await page.waitForSelector('#status-card-outdoor');
    const before = await cards(page);
    expect(before.find((c) => c[0] === 'status-card-hallway')[2]).toBe('Bedroom 66.1°F · read during sleep');
    // every value the hallway card shows from here on
    await page.evaluate(() => {
      window.__hall = [];
      const grid = document.getElementById('status-grid');
      new MutationObserver(() => { const v = document.querySelector('#status-card-hallway .v'); window.__hall.push(v ? v.innerText.trim() : null); })
        .observe(grid, { childList: true, subtree: true, characterData: true });
    });
    release();
    await chartLoaded(page);
    await page.waitForFunction(() => window.__hall.length > 0);
    expect(await cards(page)).toEqual(before);
    expect([...new Set(await page.evaluate(() => window.__hall))]).toEqual(['70.4°F']);
  });

  test('a status refresh shows the new reading with no new chart row', async ({ page }) => {
    const st = { current: status() };
    await route(page, st);
    await page.goto('/new_dashboard.html');
    await chartLoaded(page);
    await expect(page.locator('#status-card-hallway .v')).toHaveText('70.4°F');
    st.current = status({ indoor_sensors_now: { 'climate.hall': 71.2, 'sensor.bed': 66.3 } });
    await page.evaluate(() => ND.loadStatus());
    await expect(page.locator('#status-card-hallway .v')).toHaveText('71.2°F');
    await expect(page.locator('#status-bedroom-line')).toHaveText('Bedroom 66.3°F · read during sleep');
  });

  test('the weather service says its figure for now, not the chart\'s newest logged one', async ({ page }) => {
    const st = { current: status() };
    await route(page, st);
    await page.goto('/new_dashboard.html');
    await chartLoaded(page);
    await expect(page.locator('#status-outdoor-forecast')).toContainText('Forecast 50.0°F');
  });
});
