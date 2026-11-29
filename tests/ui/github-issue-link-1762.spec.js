const { test, expect } = require('@playwright/test');

// Issue #1762: after "Submit as GitHub issue" the dashboard links the new issue only when its address is on github.com
// (the server drops any other address; the page checks again). Anything else, including a javascript: URL, shows the
// plain issue number.
async function submit(page, issueUrl) {
  await page.route('**/api/climate_advisor/submit_github_issue**', (route) => route.fulfill({
    status: 200, contentType: 'application/json', body: JSON.stringify({ success: true, issue_url: issueUrl, issue_number: 42 }),
  }));
  await page.goto('/new_dashboard.html#analysis');
  await page.waitForSelector('#gh-modal', { state: 'attached' });
  await page.evaluate(() => document.getElementById('gh-modal').showModal());
  await page.fill('#github-issue-title', 'A title');
  await page.click('#github-submit-btn');
  await expect(page.locator('#github-issue-status')).toContainText('#42');
}

test.describe('GitHub issue link (Issue #1762)', () => {
  test('a github.com address is linked', async ({ page }) => {
    await submit(page, 'https://github.com/o/r/issues/42');
    const a = page.locator('#github-issue-status a');
    await expect(a).toHaveAttribute('href', 'https://github.com/o/r/issues/42');
    await expect(a).toHaveText('#42');
  });
  for (const bad of ['javascript:alert(1)', 'http://github.com/o/r/issues/42', 'https://github.com.evil.example/x', '']) {
    test(`"${bad}" is shown as a plain number, no link`, async ({ page }) => {
      await submit(page, bad);
      await expect(page.locator('#github-issue-status a')).toHaveCount(0);
      await expect(page.locator('#github-issue-status bdi')).toHaveText('#42');
    });
  }
});
