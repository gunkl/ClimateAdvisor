const { test, expect } = require('@playwright/test');
const FIX = require('../fixtures/new_dashboard_api.json');

// Issues #2004/#2008: the Settings tab's "Next 7 days". A list of days that fits a phone; the page never scrolls sideways.
const DAYS = ['23', '24', '25', '26', '27', '28', '29'].map((d) => ({
  date: '2026-12-' + d, awake: [{ start: '06:30', end: '22:30' }], periods: [{ period: 0, start: '06:30', end: '08:30' }], taken: [],
  strip: [{ from: 0, to: 390, what: 'sleep' }, { from: 390, to: 510, what: 0 }, { from: 1350, to: 1440, what: 'sleep' }],
}));
const EXTRA = {
  ...FIX.settings_extra,
  comfort_periods: [{ name: 'Morning', entity: 'schedule.morning', heat: 70, cool: 76, unit: '°F' }],
  schedule_week: { minute: 860, days: DAYS, untimed: [{ period: 0, reason: 'unreadable' }] },
};

for (const width of [1200, 390]) {
  test(`the week fits at ${width}px, today is marked and the note opens from the keyboard`, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 });
    await page.route('**/api/climate_advisor/config*', (route) => route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(FIX.config) }));
    await page.route('**/api/climate_advisor/settings_extra*', (route) => route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(EXTRA) }));
    await page.goto('/new_dashboard.html?lang=en#settings');
    await expect(page.locator('.wk-day')).toHaveCount(7, { timeout: 8000 });
    await expect(page.locator('.wk-day[aria-current="date"]')).toContainText('Today, now 14:2');
    await expect(page.locator('.wk-bar b')).toHaveCount(1);
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
    await page.locator('#set-week .wi-btn').focus();
    await expect(page.locator('#set-week .wi-tip')).toContainText('normal comfort temperatures');
  });
}
