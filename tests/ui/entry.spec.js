const { test, expect } = require('@playwright/test');

// Issue #1230 R6a / Issue #1762: the panel's entry (frontend/entry.html) always opens the dashboard; the #hash and the
// query survive; an old '?classic=1' is dropped and a 'classic' choice an older version stored in this browser is
// ignored and cleared (the classic dashboard was removed), and the old index.html URL forwards, so nobody lands on a
// blank or missing page.

const KEY = 'climate_advisor_dashboard';
const setPref = (page, v) => page.addInitScript(([k, val]) => { try { localStorage.setItem(k, val); } catch (e) {} }, [KEY, v]);

test.describe('Panel entry', () => {
  test('the query rule (the real function from entry.html)', async ({ page, request }) => {
    const src = await (await request.get('/entry.html')).text();
    const fn = src.match(/function carryQuery\(search\) \{[\s\S]*?\n  \}\n/)[0];
    const cases = [
      ['', ''], ['?v=abc', '?v=abc'], ['?classic=1', ''], ['?v=abc&classic=1', '?v=abc'], ['?classic=1&zone=z1', '?zone=z1'],
      ['?classic=10', '?classic=10'], ['?v=abc&zone=z1', '?v=abc&zone=z1'],
    ];
    await page.goto('/prediction_accuracy.html');
    const got = await page.evaluate(([f, cs]) => { const carry = new Function(f + '; return carryQuery;')(); return cs.map(c => carry(c[0])); }, [fn, cases]);
    expect(got).toEqual(cases.map(c => c[1]));
  });
  test('opens the dashboard', async ({ page }) => {
    await page.goto('/entry.html');
    await page.waitForURL(/new_dashboard\.html/);
    await expect(page.locator('#health')).toBeVisible();
  });
  test('an older "classic" choice stored in this browser still opens the dashboard', async ({ page }) => {
    await setPref(page, 'classic');
    await page.goto('/entry.html');
    await page.waitForURL(/new_dashboard\.html/);
    await expect(page.locator('#health')).toBeVisible();
  });
  test('an old ?classic=1 link opens the dashboard and the flag is dropped', async ({ page }) => {
    await page.goto('/entry.html?classic=1&zone=mock-zone');
    await page.waitForURL(/new_dashboard\.html/);
    const u = new URL(page.url());
    expect(u.search).toBe('?zone=mock-zone');
    await expect(page.locator('#health')).toBeVisible();
  });
  test('storage that throws still opens the dashboard', async ({ page }) => {
    await page.addInitScript(() => {
      Object.defineProperty(window, 'localStorage', { get() { throw new Error('blocked'); } });
    });
    await page.goto('/entry.html');
    await page.waitForURL(/new_dashboard\.html/);
  });
  test('a deep link keeps its hash', async ({ page }) => {
    await page.goto('/entry.html#analysis');
    await page.waitForURL(/new_dashboard\.html#analysis/);
    await expect(page.locator('#tab-analysis, [data-tab="analysis"]').first()).toBeVisible();
  });
  test('index.html (an old bookmark) forwards to the dashboard, keeping query and #hash', async ({ page }) => {
    await page.goto('/index.html?x=1&classic=1#settings');
    await page.waitForURL(/new_dashboard\.html\?x=1#settings$/);
    await expect(page.locator('#panel-settings')).toBeVisible();
    await expect(page.locator('#tab-btn-settings')).toHaveAttribute('aria-selected', 'true');
  });
  test('a stored "classic" choice is cleared once the dashboard opens', async ({ page }) => {
    await setPref(page, 'classic');
    await page.goto('/new_dashboard.html');
    await expect(page.locator('#health')).toBeVisible();
    expect(await page.evaluate((k) => localStorage.getItem(k), KEY)).toBeNull();
  });
  test('the dashboard has no way back to a classic page and stores no choice', async ({ page }) => {
    await page.goto('/new_dashboard.html');
    await expect(page.locator('#health')).toBeVisible();
    await expect(page.locator('#back-classic')).toBeHidden(); // inert, kept for an older cached nd_core.js
    await expect(page.locator('a[href^="index.html"]')).toHaveCount(0);
    expect(await page.evaluate((k) => localStorage.getItem(k), KEY)).toBeNull();
  });
});
