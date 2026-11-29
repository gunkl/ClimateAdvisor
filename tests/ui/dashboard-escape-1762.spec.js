const { test, expect } = require('@playwright/test');

const XSS_NAME = '<img src=x onerror="window.__xss=1">';
const QUOTE_NAME = 'Patio" data-pwn-sensor="1\' onmouseover="window.__xss=2';
const QUOTE_ZONE_ID = 'zone1" data-pwn-zone="1';

test('classic Debug tab escapes sensor friendly_name and quote-bearing names', async ({ page }) => {
  await page.route('**/api/climate_advisor/automation_state**', async (route) => {
    const resp = await route.fetch();
    const body = await resp.json();
    body.door_window_sensors = {
      'binary_sensor.xss': { friendly_name: XSS_NAME, open: true },
      'binary_sensor.quote': { friendly_name: QUOTE_NAME, open: false },
    };
    await route.fulfill({ response: resp, body: JSON.stringify(body) });
  });

  await page.goto('/?classic=1');
  await page.click('.tab-btn[data-tab="debug"]');
  await page.waitForFunction(
    () => (document.getElementById('automation-state')?.textContent || '').includes('Patio'),
    null,
    { timeout: 10000 }
  );

  const result = await page.evaluate(() => ({
    xssFlag: window.__xss || null,
    imgs: document.querySelectorAll('#automation-state img').length,
    injected: document.querySelectorAll('#automation-state [data-pwn-sensor],[onmouseover],[onerror]').length,
    text: document.getElementById('automation-state')?.textContent || '',
  }));
  expect(result.xssFlag).toBeNull();
  expect(result.imgs).toBe(0);
  expect(result.injected).toBe(0);
  expect(result.text).toContain(XSS_NAME);
  expect(result.text).toContain(QUOTE_NAME);
});

test('classic zone selector escapes quote-bearing entry_id in data-entry-id', async ({ page }) => {
  await page.route('**/api/climate_advisor/zones**', async (route) => {
    await route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        zones: [
          { entry_id: QUOTE_ZONE_ID, title: 'Living Room' },
          { entry_id: 'zone2', title: 'Bedroom' },
        ],
      }),
    });
  });

  await page.goto('/?classic=1');
  await page.waitForFunction(
    () => document.querySelectorAll('#zone-selector-row button').length === 2,
    null,
    { timeout: 10000 }
  );

  const result = await page.evaluate(() => ({
    injected: document.querySelectorAll('[data-pwn-zone]').length,
    firstId: document.querySelector('#zone-selector-row button')?.getAttribute('data-entry-id') || '',
  }));
  expect(result.injected).toBe(0);
  expect(result.firstId).toBe(QUOTE_ZONE_ID);
});

for (const [label, url, tabSel, openModal, titleSel, submitSel, statusSel] of [
  ['classic', '/?classic=1', '.tab-btn[data-tab="ai"]', 'window.openGithubIssueModal({ skipCurrentReport: true })', '#github-issue-title', '#github-submit-btn', '#github-issue-status'],
  ['new dashboard', '/new_dashboard.html?lang=en', '#tab-btn-analysis', null, '#github-issue-title', '#github-submit-btn', '#github-issue-status'],
]) {
  test(`javascript: and http:// issue_url do not become links (${label})`, async ({ page }) => {
    for (const badUrl of ['javascript:alert(1)', 'http://evil.example/issues/1']) {
      await page.unroute('**/api/climate_advisor/submit_github_issue**');
      await page.route('**/api/climate_advisor/submit_github_issue**', async (route) => {
        await route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify({ success: true, issue_url: badUrl, issue_number: 42 }),
        });
      });

      await page.goto(url);
      if (openModal) {
        await page.click(tabSel);
        await page.evaluate(openModal);
      } else {
        await page.click(tabSel);
        await page.waitForSelector('#gh-modal', { state: 'attached' });
        await page.evaluate(() => {
          const m = document.getElementById('gh-modal');
          if (m && m.showModal) m.showModal();
          else if (m) m.setAttribute('open', '');
        });
      }
      await page.fill(titleSel, 'Test issue');
      await page.click(submitSel);
      await page.waitForFunction(
        (sel) => (document.querySelector(sel)?.textContent || '').includes('#42'),
        statusSel,
        { timeout: 10000 }
      );

      const anchors = await page.locator(`${statusSel} a`).count();
      expect(anchors).toBe(0);
    }
  });
}
