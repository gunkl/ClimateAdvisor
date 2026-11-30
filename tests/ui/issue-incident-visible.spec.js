const { test, expect } = require('@playwright/test');

// Security hardening (audit item C1): the incident package that "Submit as GitHub issue" publishes is shown in the
// editable issue text before submitting, never appended silently after the person has reviewed it. What is in the text
// box when "Submit" is pressed is exactly what is sent.
const REPORTS = [{ timestamp: '2026-11-29T08:00:00Z', report_type: 'investigation', result: { source: 'ai', data: { activity_summary: 'A saved report' } } }];
const INCIDENT = { type: 'incident_detected', incident_marker: 'SECRET-LOOKING-DIAGNOSTIC-1234', ts: '2026-11-29T07:59:00Z' };

async function openIssueForm(page, baseURL) {
  await page.route('**/api/climate_advisor/investigation_reports**', (route) => route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(REPORTS) }));
  await page.route('**/api/climate_advisor/event_log**', (route) => route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ events: [INCIDENT] }) }));
  const posted = [];
  await page.route('**/api/climate_advisor/submit_github_issue**', (route) => {
    posted.push(JSON.parse(route.request().postData()));
    route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ success: true, issue_url: 'https://github.com/o/r/issues/9', issue_number: 9 }) });
  });
  await page.goto(baseURL + '/entry.html?blank=1');
  await page.setContent('<!doctype html><html><body></body></html>');
  await page.evaluate((src) => {
    const ha = document.createElement('home-assistant');
    ha.hass = { language: 'en', user: { is_admin: true }, auth: { data: { access_token: 'test' } } };
    document.body.appendChild(ha);
    const f = document.createElement('iframe');
    f.id = 'panel'; f.src = src; f.style.width = '1200px'; f.style.height = '900px';
    document.body.appendChild(f);
  }, baseURL + '/new_dashboard.html#analysis');
  const frame = page.frameLocator('#panel');
  await frame.locator('[data-h="issue"]').first().click();
  return { frame, posted };
}

test.describe('Incident package is visible before submitting (audit C1)', () => {
  test('the incident is in the editable text box and is exactly what is sent', async ({ page, baseURL }) => {
    const { frame, posted } = await openIssueForm(page, baseURL);
    const body = frame.locator('#github-issue-body');
    await expect(body).toHaveValue(/## Incident Package/);
    await expect(body).toHaveValue(/SECRET-LOOKING-DIAGNOSTIC-1234/);
    const shown = await body.inputValue();
    await frame.locator('#github-submit-btn').click();
    await expect.poll(() => posted.length).toBe(1);
    expect(posted[0].body).toBe(shown.trim());
  });

  test('removing the block from the text box removes it from what is sent', async ({ page, baseURL }) => {
    const { frame, posted } = await openIssueForm(page, baseURL);
    const body = frame.locator('#github-issue-body');
    await expect(body).toHaveValue(/## Incident Package/);
    const text = await body.inputValue();
    await body.fill(text.slice(0, text.indexOf('## Incident Package')));
    await frame.locator('#github-submit-btn').click();
    await expect.poll(() => posted.length).toBe(1);
    expect(posted[0].body).not.toContain('Incident Package');
    expect(posted[0].body).not.toContain('SECRET-LOOKING-DIAGNOSTIC-1234');
  });
});
