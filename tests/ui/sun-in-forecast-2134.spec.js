const { test, expect } = require('@playwright/test');
const FIX = require('../fixtures/new_dashboard_api.json');

// Issue #2134: "Your house" shows today's sun and says which sun the forecast has learned to use.
const SUN = { sunrise: '2026-12-29T07:12:00-07:00', sunset: '2026-12-29T16:58:00-07:00', expected_share: 0.6, uses: 'forecast', closer_pct: 17, compared: true };

async function open(page, sun) {
  await page.route('**/api/climate_advisor/engines**', (route) => route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(Object.assign({}, FIX.engines, { sun })) }));
  await page.goto('/new_dashboard.html#analysis');
  await page.waitForSelector('#an-days table.days3', { state: 'attached', timeout: 8000 });
}

test('today\'s sun and which sun the forecast uses', async ({ page }) => {
  await open(page, SUN);
  const body = page.locator('body');
  await expect(body).toContainText(/Today's sun: 7:12 AM to 4:58 PM; the rest of the day about 60% of a clear sky/);
  await expect(body).toContainText('The forecast uses your sunlight sensor: 17% closer than with a fixed sun');
});

test('no source, a polar night, and no location', async ({ page }) => {
  await open(page, Object.assign({}, SUN, { expected_share: null, uses: 'fixed', closer_pct: null }));
  await expect(page.locator('body')).toContainText(/Today's sun: 7:12 AM to 4:58 PM(?!;)/);
  await open(page, Object.assign({}, SUN, { sunrise: null, sunset: null, expected_share: null }));
  await expect(page.locator('body')).toContainText('No sunrise or sunset today');
  await open(page, null);
  await expect(page.locator('body')).not.toContainText("Today's sun");
});
