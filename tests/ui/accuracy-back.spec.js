const { test, expect } = require('@playwright/test');

// The "How each engine has scored" page (prediction_accuracy.html) has a "Back to dashboard" button (the shared .btn
// style) that returns to the dashboard via entry.html (Issue #1762: there is only one dashboard now).

const KEY = 'climate_advisor_dashboard';
const setPref = (page, v) => page.addInitScript(([k, val]) => { try { localStorage.setItem(k, val); } catch (e) {} }, [KEY, v]);

test.describe('Prediction accuracy: Back to dashboard', () => {
  test('is a button with the shared .btn style, pointing at the entry', async ({ page }) => {
    await page.goto('/prediction_accuracy.html');
    const b = page.locator('#back-link');
    await expect(b).toBeVisible();
    await expect(b).toHaveText('Back to dashboard');
    await expect(b).toHaveClass(/\bbtn\b/);
    await expect(b).toHaveAttribute('href', 'entry.html');
  });

  test('fits at phone width without horizontal scroll', async ({ page }) => {
    await page.setViewportSize({ width: 375, height: 740 });
    await page.goto('/prediction_accuracy.html');
    const b = page.locator('#back-link');
    await expect(b).toBeVisible();
    const box = await b.boundingBox();
    expect(box.x).toBeGreaterThanOrEqual(0);
    expect(box.x + box.width).toBeLessThanOrEqual(375);
    expect(box.height).toBeGreaterThanOrEqual(36);
    const overflow = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
    expect(overflow).toBeLessThanOrEqual(0);
  });

  test('opens the dashboard', async ({ page }) => {
    await page.goto('/prediction_accuracy.html');
    await page.locator('#back-link').click();
    await page.waitForURL(/new_dashboard\.html/);
    await expect(page.locator('#health')).toBeVisible();
  });

  test('opens the dashboard even when an older version stored "classic" in this browser', async ({ page }) => {
    await setPref(page, 'classic');
    await page.goto('/prediction_accuracy.html');
    await page.locator('#back-link').click();
    await page.waitForURL(/new_dashboard\.html/);
  });

  test('an old ?from=classic link still goes back to the dashboard', async ({ page }) => {
    await page.goto('/prediction_accuracy.html?from=classic&zone=abc');
    await expect(page.locator('#back-link')).toHaveAttribute('href', 'entry.html');
    await page.locator('#back-link').click();
    await page.waitForURL(/new_dashboard\.html/);
  });
});
