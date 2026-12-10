import { expect, test, type APIRequestContext, type Page } from '@playwright/test';
import type { ReviewFinding } from '../src/flow/types';
import type { RunResponse } from '../src/types';

const findings: ReviewFinding[] = [
  { id: 'required-fixture', severity: 'blocking', title: 'Recorded required correction', message: 'Recorded blocking finding: required behavior is missing.', path: '' },
  { id: 'advisory-fixture', severity: 'warning', title: 'Retained warning finding', message: 'Legacy warning text is preserved, not reclassified.', path: '' },
  { id: 'information-fixture', severity: 'info', title: 'Recorded context', message: 'Additional review context.', path: '' },
];

async function openHumanDiagnostics(page: Page) {
  await page.getByTestId('diagnostics-action').click();
  await expect(page.getByTestId('stage-modal').getByRole('heading', { name: 'Diagnostics', exact: true })).toBeVisible();
  await page.getByRole('combobox', { name: 'Inspect stage', exact: true }).selectOption('human_review');
  return page.getByTestId('step-inspector');
}

async function fixture(page: Page, request: APIRequestContext, recorded: ReviewFinding[], approvalAllowed: boolean, approvePermitted = approvalAllowed) {
  // Overlay presentation fixtures on a disposable scripted demo. Never submit
  // decisions or infer backend classification policy from these simulated DTOs.
  const created = await request.post('/api/demo', { data: {} });
  expect(created.status()).toBe(202);
  const { url } = await created.json() as { url: string };
  const apiPath = `/api${url}`;
  let original: RunResponse;
  await expect.poll(async () => {
    const response = await request.get(apiPath);
    expect(response.ok()).toBeTruthy();
    original = await response.json() as RunResponse;
    return original.state.status === 'awaiting_review' && !original.active && original.view.review.approvalAllowed;
  }).toBe(true);
  const hasRequired = recorded.some(finding => finding.severity === 'blocking');
  const response: RunResponse = {
    ...original!,
    allowed_actions: approvePermitted ? original!.allowed_actions : original!.allowed_actions.filter(action => action !== 'approve'),
    view: { ...original!.view, activeStep: null,
      run: { ...original!.view.run, roundAttempt: hasRequired ? original!.view.run.maxAttempts : original!.view.run.roundAttempt },
      review: { ...original!.view.review, findings: recorded, approvalAllowed,
        readiness: hasRequired ? 'blocked' : 'ready',
        history: [{ id: 'legacy-review', attempt: 1, status: 'completed', title: 'Earlier review',
          summary: 'Historical warning and blocking finding text remains unchanged.', time: '', candidate: '', evidence: [], legacy: true }],
      },
    },
  };
  const errors: string[] = [];
  page.on('pageerror', error => errors.push(error.message));
  const actions: string[] = [];
  await page.route(`**${apiPath}/actions`, route => { actions.push(route.request().postData() || ''); return route.abort(); });
  await page.route(`**${apiPath}`, route => route.fulfill({ json: response }));
  await page.goto(url);
  const inspector = await openHumanDiagnostics(page);
  await expect(inspector.getByText('Required corrections', { exact: true })).toBeVisible();
  await expect(inspector.locator('.fi-review-facts')).toContainText(hasRequired ? '1 reported' : 'None reported');
  await inspector.getByTestId('open-review').click();
  await expect(page.getByTestId('stage-modal')).not.toBeVisible();
  const modal = page.getByTestId('review-modal');
  await modal.getByTestId('review-tab-findings').click();
  return { modal, errors, actions };
}

test('recorded severities show three presentation labels without changing blocked approval or historical text', async ({ page, request }) => {
  const { modal, errors, actions } = await fixture(page, request, findings, false);
  await expect(modal.locator('.fr-finding .fr-pill')).toHaveText(['Correction required', 'Advisory', 'Information']);
  await expect(modal.locator('.fr-finding .fr-pill.fr-failed')).toHaveText('Correction required');
  await expect(modal.locator('.fr-finding.fr-note')).toHaveCount(2);
  await expect(modal.getByRole('heading', { name: 'One required correction recorded' })).toBeVisible();
  await expect(modal).toContainText('Advisory and Information do not themselves block approval.');
  await expect(modal).toContainText('Labels reflect recorded severity, including earlier reviews.');
  await expect(modal).not.toContainText('before returning the candidate to development');
  for (const finding of findings) await expect(modal.getByText(finding.message, { exact: true })).toBeVisible();
  await expect(modal.getByTestId('review-approve')).toBeDisabled();
  await page.setViewportSize({ width: 390, height: 844 });
  expect(await modal.evaluate(element => element.scrollWidth <= element.clientWidth)).toBe(true);
  expect(await modal.locator('.fr-body').evaluate(element => element.scrollWidth <= element.clientWidth)).toBe(true);
  await modal.getByTestId('review-tab-history').click();
  await expect(modal.getByText('Historical warning and blocking finding text remains unchanged.', { exact: true })).toBeVisible();
  expect(actions).toEqual([]);
  expect(errors).toEqual([]);
});

test('advisory and information findings leave permitted approval enabled', async ({ page, request }) => {
  const { modal, errors, actions } = await fixture(page, request, findings.slice(1), true);
  await expect(modal.locator('.fr-finding .fr-pill')).toHaveText(['Advisory', 'Information']);
  await expect(modal.getByTestId('review-approve')).toBeEnabled();
  await modal.getByRole('button', { name: 'Close review' }).click();
  await expect(await openHumanDiagnostics(page)).toContainText('No required corrections remain.');
  expect(actions).toEqual([]);
  expect(errors).toEqual([]);
});

for (const gate of ['approvalAllowed', 'allowed_actions'] as const) {
  test(`advisory labels do not override the ${gate} approval restriction`, async ({ page, request }) => {
    const { modal, errors, actions } = await fixture(page, request, findings.slice(1), gate !== 'approvalAllowed', gate !== 'allowed_actions');
    await expect(modal.locator('.fr-finding .fr-pill')).toHaveText(['Advisory', 'Information']);
    await expect(modal.getByTestId('review-approve')).toBeDisabled();
    expect(actions).toEqual([]);
    expect(errors).toEqual([]);
  });
}
