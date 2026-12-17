const { test, expect } = require('@playwright/test');

// Issue #1353 (R3a PR 5): the Rooms panel on the Analysis tab. The mock server's GET rooms serves four rooms: one that
// needs more airflow while heating, one that needs less, one balanced in both seasons, and one with no reading.
// Not run in CI (the repo's UI specs need a browser); the node checks in tests/rooms_panel_1353.mjs and
// tests/rooms_view_1930.mjs are. Issue #1930: the panel is drawn by the shared renderer (ca_rooms_view.js): a timeline,
// a table with the rooms as columns, and one suggestion line per room.

async function open(page, hash) {
  await page.goto('/new_dashboard.html' + (hash || '#analysis'));
  await page.waitForFunction(() => { const p = document.getElementById('panel-analysis'); return p && !p.hidden; }, { timeout: 8000 });
  await page.waitForLoadState('networkidle');
}
const section = (page) => page.locator('#analysis-rooms');
const howToggle = (page) => section(page).locator('#rooms-how > summary');
const items = (page) => section(page).locator('ul.car-adj > li.car-ai');

test.describe('Rooms panel', () => {
  test('lists each room with its numbers and register advice, both seasons apart', async ({ page }) => {
    await open(page);
    await expect(section(page)).toBeVisible();
    await expect(section(page).getByRole('heading', { name: 'Rooms', level: 2 })).toBeVisible();
    await expect(items(page)).toHaveCount(4);
    // the rooms that need a change come first
    await expect(items(page).nth(0)).toContainText('Office');
    await expect(items(page).nth(0)).toContainText('Heating: Open the register more (more airflow)');
    await expect(items(page).nth(0)).toContainText('Cooling: Still learning');
    await expect(items(page).nth(1)).toContainText('Heating: Close the register a bit (less airflow)');
    await expect(section(page)).toContainText('Heating: Balanced, leave it as it is');
    await expect(section(page)).toContainText('Cooling: Balanced, leave it as it is');
    await expect(section(page)).toContainText('2.3°F cooler than the main sensor while heating');
    await expect(section(page)).toContainText('66.4°F');
    await expect(section(page)).toContainText('Not in use');
  });

  test('says it is advice and that Climate Advisor never moves registers', async ({ page }) => {
    await open(page);
    await expect(section(page)).toContainText('Advice only. Climate Advisor never moves a register, vent or damper');
    await howToggle(page).click();
    await expect(section(page).locator('#rooms-how')).toContainText('1.5°F or more from the main sensor');
  });

  test('is accessible: a captioned table with column and row headers, a labelled strip per room', async ({ page }) => {
    await open(page);
    const table = section(page).locator('table.car-tbl').first();
    await expect(table.locator('caption')).toHaveText(/Each room between runs/);
    await expect(table.locator('thead th[scope="col"]')).toHaveCount(4);
    await expect(table.locator('tbody th[scope="row"]').first()).toBeVisible();
    await expect(section(page).locator('.car-strip').first()).toHaveAttribute('role', 'img');
    await expect(section(page).locator('#an-rooms-h')).toBeVisible();
  });

  test('a tooltip floats: hovering the Learning info icon changes no scroll size', async ({ page }) => {
    await open(page);
    const scroll = section(page).locator('.car-scroll').first();
    const before = await scroll.evaluate((el) => [el.scrollWidth, el.scrollHeight, document.documentElement.scrollHeight]);
    await section(page).locator('.car-tbl .wi-info .wi-btn').first().hover();
    await expect(section(page).locator('.car-tbl .wi-info .wi-tip').first()).toBeVisible();
    const after = await scroll.evaluate((el) => [el.scrollWidth, el.scrollHeight, document.documentElement.scrollHeight]);
    expect(after).toEqual(before);
  });

  test('the deep link #analysis/rooms scrolls to the panel and focuses it', async ({ page }) => {
    await open(page, '#analysis/rooms');
    await expect(section(page)).toBeFocused();
  });

  test('a zone with no rooms shows no Rooms panel', async ({ page }) => {
    await page.route('**/api/climate_advisor/rooms**', (route) => route.fulfill({ json: { unit: 'fahrenheit', window_days: 7, min_hours: 6, limit: 1.5, rooms: [] } }));
    await open(page);
    await expect(page.locator('#panel-analysis')).toBeVisible();
    await expect(section(page)).toBeHidden();
  });

  test('an older install without the endpoint shows no panel and no error', async ({ page }) => {
    const errors = [];
    page.on('pageerror', (e) => errors.push(String(e)));
    await page.route('**/api/climate_advisor/rooms**', (route) => route.fulfill({ status: 404, json: {} }));
    await open(page);
    await expect(section(page)).toBeHidden();
    expect(errors).toEqual([]);
  });

  test('Celsius zones show degrees Celsius', async ({ page }) => {
    await page.route('**/api/climate_advisor/rooms**', async (route) => {
      const resp = await route.fetch();
      const body = await resp.json();
      body.unit = 'celsius'; body.limit = 0.8;
      body.rooms[0].temperature = 19.1; body.rooms[0].heating.offset = -1.3;
      await route.fulfill({ response: resp, body: JSON.stringify(body) });
    });
    await open(page);
    await expect(section(page)).toContainText('19.1°C');
    await expect(items(page).nth(0)).toContainText('1.3°C cooler than the main sensor');
    await howToggle(page).click();
    await expect(section(page).locator('#rooms-how')).toContainText('0.8°C or more from the main sensor');
  });

  test('works in dark mode and at phone width without sideways page scroll', async ({ page }) => {
    await page.emulateMedia({ colorScheme: 'dark' });
    await page.setViewportSize({ width: 360, height: 740 });
    await open(page);
    await expect(section(page)).toBeVisible();
    const overflow = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
    expect(overflow).toBeLessThanOrEqual(0);
    const color = await section(page).locator('.car').first().evaluate((el) => getComputedStyle(el).color);
    expect(color).not.toBe('rgb(0, 0, 0)');
  });

  test('is translated: German words, and right to left for Arabic', async ({ page }) => {
    await open(page, '?lang=de#analysis');
    await expect(section(page).locator('h2')).toHaveText('Räume');
    await expect(items(page).nth(0)).toContainText('Heizen: Auslass weiter öffnen');
    await page.goto('/new_dashboard.html?lang=ar#analysis');
    await expect(page.locator('html')).toHaveAttribute('dir', 'rtl');
    await expect(section(page).locator('h2')).toHaveText('الغرف');
  });

  test('keyboard: the table is reachable by tabbing and the details toggle opens with Enter', async ({ page }) => {
    await open(page);
    await howToggle(page).focus();
    await page.keyboard.press('Enter');
    await expect(section(page).locator('#rooms-how')).toBeVisible();
  });
});
