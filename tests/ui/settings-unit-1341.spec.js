const { test, expect } = require('@playwright/test');
const FIX = require('../fixtures/new_dashboard_api.json');

// Issue #1341 S3: REST `unit` is temperature-only; a time setting's unit rides in `time_unit`. Issue #1663: the labels
// are the options-flow labels and carry no "(minutes)", so the page shows `time_unit` after the number.
// (Was classic-settings-unit-1341.spec.js against the classic page, removed in Issue #1762.)
test('Settings: a time setting shows its time unit, a temperature has its symbol', async ({ page }) => {
  await page.route('**/api/climate_advisor/config*', (route) => route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(FIX.config) }));
  await page.goto('/new_dashboard.html?lang=en#settings');
  await page.waitForSelector('#set-groups .num', { timeout: 8000 });
  const value = (label) => page.locator('#set-groups div[style*="border-top"]', { has: page.locator('span', { hasText: label }) }).first().locator('.num').innerText();
  expect((await value('Sensor Debounce Delay')).trim()).toBe('10 min');
  expect((await value('Manual Change Pause')).trim()).toBe('3 h')  // 180 min, shown in hours from two hours up;
  expect((await value('Comfortable Heating Temperature')).trim()).toBe('68°F');
  // the fixture rows carry time_unit, never unit, for the time settings
  const row = FIX.config.settings.find((s) => s.key === 'sensor_debounce_seconds');
  expect(row.time_unit).toBe('min');
  expect(row.unit).toBeUndefined();
});
