const { test, expect } = require('@playwright/test');

// Issue #1761: submitting a GitHub issue (the owner's stored token), AI Investigate (paid) and deleting a saved report
// are for Home Assistant administrators. For a household (non-admin) user the dashboard hides or disables them, even
// before the AI status has loaded (or when it fails); the server refuses them regardless (tests_ha/test_admin_auth_1761.py).
//
// The panel reads the signed-in user from its parent window's <home-assistant> element, as inside Home Assistant, so
// the dashboard is loaded in an iframe under a parent page that holds that element.
const REPORTS = [{ timestamp: '2026-11-29T08:00:00Z', report_type: 'investigation', result: { source: 'ai', data: { activity_summary: 'A saved report' } } }];

async function dashboardAs(page, baseURL, isAdmin, hash = 'analysis') {
  await page.route('**/api/climate_advisor/investigation_reports**', (route) => route.fulfill({
    status: 200, contentType: 'application/json', body: JSON.stringify(REPORTS),
  }));
  await page.goto(baseURL + '/entry.html?blank=1'); // same origin as the iframe; replaced below
  await page.setContent('<!doctype html><html><body></body></html>');
  await page.evaluate(({ admin, src }) => {
    const ha = document.createElement('home-assistant');
    ha.hass = { language: 'en', user: { is_admin: admin }, auth: { data: { access_token: 'test' } } };
    document.body.appendChild(ha);
    const f = document.createElement('iframe');
    f.id = 'panel'; f.src = src; f.style.width = '1200px'; f.style.height = '900px';
    document.body.appendChild(f);
  }, { admin: isAdmin, src: baseURL + '/new_dashboard.html#' + hash });
  const frame = page.frameLocator('#panel');
  await frame.locator('#run-report-btn').waitFor({ state: 'attached' });
  return frame;
}

test.describe('Admin-only actions on the dashboard (Issue #1761)', () => {
  test('a household user: no GitHub issue button, even if the AI status never loads', async ({ page, baseURL }) => {
    await page.route('**/api/climate_advisor/ai_status**', (route) => route.fulfill({ status: 500, body: '{}' }));
    const f = await dashboardAs(page, baseURL, false);
    await expect(f.locator('#rep-issue')).toHaveJSProperty('hidden', true);
  });

  test('a household user cannot run AI Investigate and sees no issue/delete on saved reports', async ({ page, baseURL }) => {
    const f = await dashboardAs(page, baseURL, false);
    await f.locator('#report-type').selectOption('investigation');
    await expect(f.locator('#run-report-btn')).toBeDisabled();
    await expect(f.locator('[data-h="open"]').first()).toBeAttached(); // the saved report is listed
    await expect(f.locator('[data-h="issue"], [data-h="del"]')).toHaveCount(0);
  });

  test('an administrator keeps all three', async ({ page, baseURL }) => {
    const f = await dashboardAs(page, baseURL, true);
    await expect(f.locator('#rep-issue')).toHaveJSProperty('hidden', false);
    await f.locator('#report-type').selectOption('investigation');
    await expect(f.locator('#run-report-btn')).toBeEnabled();
    await expect(f.locator('[data-h="issue"]').first()).toBeAttached();
    await expect(f.locator('[data-h="del"]').first()).toBeAttached();
  });

  // Issue #1774: say why Run report is greyed out for a household user.
  const AI_ON = { status: { status: 'active' } };
  async function aiStatus(page, body) {
    await page.route('**/api/climate_advisor/ai_status**', (route) => route.fulfill({
      status: 200, contentType: 'application/json', body: JSON.stringify(body),
    }));
  }
  const ADMIN_NOTICE = 'Only a Home Assistant administrator can run AI reports.';

  test('a household user picking an AI report sees why the button is disabled (#1774)', async ({ page, baseURL }) => {
    await aiStatus(page, AI_ON);
    const f = await dashboardAs(page, baseURL, false);
    await f.locator('#report-type').selectOption('investigation');
    await expect(f.locator('#run-report-btn')).toBeDisabled();
    await expect(f.locator('#ai-admin-notice')).toBeVisible();
    await expect(f.locator('#ai-admin-notice')).toHaveText(ADMIN_NOTICE);
    await expect(f.locator('#run-report-btn')).toHaveAttribute('title', ADMIN_NOTICE);
    await expect(f.locator('#run-report-btn')).toHaveAttribute('aria-describedby', 'ai-admin-notice');
    await expect(f.locator('#ai-disabled-notice')).toBeHidden();
  });

  test('Activity record shows no admin notice for a household user (#1774)', async ({ page, baseURL }) => {
    await aiStatus(page, AI_ON);
    const f = await dashboardAs(page, baseURL, false);
    await f.locator('#report-type').selectOption('investigation');
    await expect(f.locator('#ai-admin-notice')).toBeVisible();
    await f.locator('#report-type').selectOption('activity_record');
    await expect(f.locator('#ai-admin-notice')).toBeHidden();
    await expect(f.locator('#run-report-btn')).toBeEnabled();
    await expect(f.locator('#run-report-btn')).not.toHaveAttribute('title', /.+/);
    await expect(f.locator('#run-report-btn')).not.toHaveAttribute('aria-describedby', /.+/);
  });

  test('an administrator sees no admin notice (#1774)', async ({ page, baseURL }) => {
    await aiStatus(page, AI_ON);
    const f = await dashboardAs(page, baseURL, true);
    await f.locator('#report-type').selectOption('investigation');
    await expect(f.locator('#run-report-btn')).toBeEnabled();
    await expect(f.locator('#ai-admin-notice')).toBeHidden();
    await expect(f.locator('#run-report-btn')).not.toHaveAttribute('title', /.+/);
    await expect(f.locator('#run-report-btn')).not.toHaveAttribute('aria-describedby', /.+/);
  });

  test('AI off for a household user shows only the AI-off notice (#1774)', async ({ page, baseURL }) => {
    await aiStatus(page, { status: { status: 'disabled' } });
    const f = await dashboardAs(page, baseURL, false);
    await f.locator('#report-type').selectOption('investigation');
    await expect(f.locator('#ai-disabled-notice')).toBeVisible();
    await expect(f.locator('#ai-admin-notice')).toBeHidden();
    await expect(f.locator('#run-report-btn')).toBeDisabled();
  });
});
