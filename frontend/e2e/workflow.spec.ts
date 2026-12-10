import { expect, test, type APIRequestContext, type Page } from '@playwright/test';

import type { RunResponse } from '../src/types';

type RunSnapshot = RunResponse;

async function reviewAction(page: Page) {
  const menu = page.getByTestId('more-actions');
  if (await menu.getAttribute('open') === null) await menu.locator('summary').click();
  return menu.getByTestId('open-review-header');
}

test('criterion evidence separates reviewer judgment, receipts, inspections and remaining work', async ({ page, request }) => {
  const errors = captureBrowserErrors(page);
  const created = await request.post('/api/demo', { data: {} });
  expect(created.status()).toBe(202);
  const demo = await created.json() as { url: string };
  const apiPath = `/api${demo.url}`;
  await expect.poll(async () => {
    const run = await readRun(request, apiPath);
    return run.state.status === 'awaiting_review' && !run.active && run.view.review.approvalAllowed;
  }).toBe(true);
  const original = await readRun(request, apiPath);
  const longId = `AC-${'a'.repeat(64)}`;
  const unsafeText = '<img src=x onerror="window.__criterionInjected=true">';
  const response: RunSnapshot = {
    ...original,
    view: { ...original.view, review: { ...original.view.review, acceptance: [
      { id: longId, label: 'Mapped behavior', status: 'reviewed', assessment: 'satisfied', evidence: 'Mapped rationale', rationale: 'Mapped rationale', requirementsRevision: 'revision-1', references: [
        { kind: 'check', reference: 'check-1', name: 'Unit checks', status: 'passed', scope: 'command', testsExecuted: 3 },
        { kind: 'inspection', reference: `src/${'long-path/'.repeat(12)}file.ts`, status: 'inspected', scope: 'file', digest: 'b'.repeat(64) },
        { kind: 'inspection', reference: 'src/full.ts', status: 'inspected', scope: 'file', digest: 'c'.repeat(64), fullRead: true, truncated: false, observedRanges: [{ startLine: 1, endLine: 12, characters: 300, characterTruncated: false }] },
        { kind: 'inspection', reference: 'src/excerpt.ts', status: 'inspected', scope: 'file', digest: 'd'.repeat(64), fullRead: false, truncated: true, observedRanges: [{ startLine: 4, endLine: 8, characters: 120, characterTruncated: false }] },
        { kind: 'inspection', reference: 'src/truncated.ts', status: 'inspected', scope: 'file', digest: 'e'.repeat(64), fullRead: false, truncated: true, observedRanges: [{ startLine: 1, endLine: 3, characters: 80, characterTruncated: true }] },
      ], gaps: [], manualVerification: [] },
      { id: 'AC-partial', label: 'Partial behavior', status: 'partial', assessment: 'partial', evidence: '', rationale: 'Only one branch was inspected.', gaps: ['The error branch remains unchecked.'] },
      { id: 'AC-not-satisfied', label: 'Unsatisfied behavior', status: 'not_satisfied', assessment: 'not_satisfied', evidence: '', rationale: 'The observed result differs from the requirement.', gaps: ['The required error message is missing.'] },
      { id: 'AC-unverified', label: 'Unverified behavior', status: 'unverified', assessment: 'unverified', evidence: '', rationale: unsafeText, gaps: ['No current receipt supports this behavior.'] },
      { id: 'AC-manual', label: 'Manual behavior', status: 'manual_verification', assessment: 'manual_verification', evidence: '', rationale: 'Requires human observation.', manualVerification: ['Check keyboard navigation with a screen reader.'] },
      { id: 'AC-legacy', label: 'Legacy behavior', status: 'not_mapped', evidence: 'No per-criterion verification mapping was recorded.' },
    ] } },
  };
  await page.route(`**${apiPath}`, route => route.fulfill({ json: response }));
  await page.goto(demo.url);
  await (await reviewAction(page)).click();
  const modal = page.getByTestId('review-modal');
  await modal.getByTestId('review-tab-evidence').click();
  const mapped = modal.locator('.fr-criterion').filter({ hasText: 'Mapped behavior' });
  await expect(mapped.getByText('Reviewer: satisfied', { exact: true })).toBeVisible();
  await expect(mapped.getByText('Reviewer rationale:', { exact: true })).toBeVisible();
  await expect(mapped).toContainText('Mapped rationale');
  await expect(mapped).toContainText('3 tests executed. Command-level result; it does not establish per-test coverage of this criterion.');
  await expect(mapped).toContainText('inspection may cover only an excerpt');
  await expect(mapped).toContainText('Read extent not recorded:');
  const fullRead = mapped.locator('.fr-criterion-references > li').filter({ has: page.getByText('src/full.ts', { exact: true }) });
  await expect(fullRead).toContainText('Full file read recorded.');
  await expect(fullRead).toContainText('Lines 1–12 (inclusive): 300 characters returned. No character truncation recorded for this range.');
  await expect(fullRead).not.toContainText('Truncated file coverage');
  const excerpt = mapped.locator('.fr-criterion-references > li').filter({ has: page.getByText('src/excerpt.ts', { exact: true }) });
  await expect(excerpt).toContainText('Excerpt read recorded; the full file was not observed.');
  await expect(excerpt).toContainText('Lines 4–8 (inclusive): 120 characters returned. No character truncation recorded for this range.');
  const truncated = mapped.locator('.fr-criterion-references > li').filter({ has: page.getByText('src/truncated.ts', { exact: true }) });
  await expect(truncated).toContainText('Truncated file coverage: the recorded reads do not cover the full file.');
  await expect(truncated).toContainText('Lines 1–3 (inclusive): 80 characters returned. Character-truncated:');
  await expect(truncated).not.toContainText('Full file read recorded.');
  await expect(mapped.locator('.fr-criterion-id')).toHaveAttribute('title', longId);
  await expect(mapped.locator('a')).toHaveCount(0);
  await expect(modal.getByText('The error branch remains unchecked.', { exact: true })).toBeVisible();
  await expect(modal.getByText('Reviewer: not satisfied', { exact: true })).toBeVisible();
  await expect(modal.getByText('The required error message is missing.', { exact: true })).toBeVisible();
  await expect(modal.getByText(unsafeText, { exact: false })).toBeVisible();
  await expect(modal.locator('.fr-criteria img')).toHaveCount(0);
  await expect(modal.getByText('No current receipt supports this behavior.', { exact: true })).toBeVisible();
  await expect(modal.getByText('Check keyboard navigation with a screen reader.', { exact: true })).toBeVisible();
  await expect(modal.getByText('Evidence not mapped', { exact: true })).toBeVisible();
  const approve = modal.getByTestId('review-approve');
  if (original.view.review.approvalAllowed && original.allowed_actions.includes('approve')) await expect(approve).toBeEnabled();
  else await expect(approve).toBeDisabled();
  await page.setViewportSize({ width: 390, height: 844 });
  expect(await modal.evaluate(element => element.scrollWidth <= element.clientWidth)).toBe(true);
  expect(await modal.locator('.fr-body').evaluate(element => element.scrollWidth <= element.clientWidth)).toBe(true);
  expect(errors).toEqual([]);
});

async function readRun(request: APIRequestContext, apiPath: string): Promise<RunSnapshot> {
  const response = await request.get(apiPath);
  expect(response.ok()).toBeTruthy();
  return response.json() as Promise<RunSnapshot>;
}

function captureBrowserErrors(page: Page, allowFailedAction = false): string[] {
  const errors: string[] = [];
  page.on('pageerror', (error) => errors.push(error.message));
  page.on('console', (message) => {
    if (message.type() !== 'error') return;
    if (allowFailedAction && message.text().includes('net::ERR_FAILED') && message.location().url.endsWith('/actions')) return;
    errors.push(message.text());
  });
  return errors;
}

test('real Flow demo retains failed evidence, rejects stale approval, and blocks direct integration', async ({
  page,
  request,
  baseURL,
}, testInfo) => {
  // Native fetch avoids Playwright's automatic test-context credentials.
  for (const path of ['/', '/api/bootstrap', '/assets/missing.js']) {
    const response = await fetch(new URL(path, baseURL));
    expect(response.status).toBe(401);
    expect(response.headers.get('www-authenticate')).toContain('Basic');
  }

  const errors = captureBrowserErrors(page);
  await page.goto('/');
  await expect(page.getByRole('heading', { name: 'Your projects.' })).toBeVisible();
  await expect(page.getByRole('button', { name: /^(Run the demo|Create a scripted demo project)$/ })).toBeVisible();
  await page.screenshot({ path: testInfo.outputPath('dashboard-desktop.png'), fullPage: true });
  await page.setViewportSize({ width: 390, height: 844 });
  await page.screenshot({ path: testInfo.outputPath('dashboard-mobile.png'), fullPage: true });
  await page.setViewportSize({ width: 1280, height: 720 });

  // Non-demo setup now binds GitHub. Inspect the form only; binding is covered
  // by mocked tests and this real-demo suite must never call a live Git host.
  await page.goto('/projects/new');
  await expect(page.getByLabel('Project profile')).toHaveValue('dotnet');
  await expect(page.getByLabel('Model provider')).toHaveValue('copilot');
  await expect(page.getByLabel('Existing GitHub repository')).toHaveAttribute('required', '');

  // Provider form selection still clears a provider-specific model ID.
  await page.getByLabel('Copilot model', { exact: true }).fill('copilot-specific-model');
  await page.getByLabel('Model provider').selectOption('codex');
  await expect(page.getByLabel('Codex model', { exact: true })).toHaveValue('');
  await expect(page.getByLabel('Codex model', { exact: true })).toHaveAttribute('placeholder', 'Codex default');
  await expect(page.getByText('docker compose exec factory factory login --provider codex', { exact: true })).toBeVisible();

  await page.goto('/');
  await page.getByRole('button', { name: /^(Run the demo|Create a scripted demo project)$/ }).click();
  await expect(page).toHaveURL(/\/projects\/demo-[a-z0-9]+\/runs\/[^/]+$/);
  await expect(await reviewAction(page)).toHaveText('Review candidate');
  await page.getByTestId('more-actions').locator('summary').click();
  await expect(page.locator('[data-node]')).toHaveCount(6);
  await expect(page.getByTestId('activity-strip')).toBeHidden();
  await page.locator('summary').filter({ hasText: /^Activity history/ }).click();
  await expect(page.getByTestId('activity-strip')).toBeVisible();
  await expect(page.getByTestId('step-inspector')).toHaveCount(0);
  await page.getByTestId('diagnostics-action').click();
  await expect(page.getByTestId('stage-modal')).toBeVisible();
  await page.getByRole('combobox', { name: 'Inspect stage', exact: true }).selectOption('human_review');
  await expect(page.getByTestId('step-inspector')).toBeVisible();
  await page.getByTestId('close-stage-dialog').click();
  await expect(page.getByTestId('stage-modal')).not.toBeVisible();
  const canvas = page.getByLabel(/Process canvas/);
  const zoomLabel = canvas.locator('.flow-zoom-label');
  const initialZoom = await zoomLabel.textContent();
  const ordinaryScroll = await canvas.evaluate((element) => {
    const event = new WheelEvent('wheel', { bubbles: true, cancelable: true, deltaY: -100, clientX: 100, clientY: 100 });
    return { allowed: element.dispatchEvent(event), defaultPrevented: event.defaultPrevented };
  });
  expect(ordinaryScroll).toEqual({ allowed: true, defaultPrevented: false });
  await expect(zoomLabel).toHaveText(initialZoom!);
  const ctrlScroll = await page.getByTestId('node-develop').evaluate((element) => {
    const event = new WheelEvent('wheel', { bubbles: true, cancelable: true, ctrlKey: true, deltaY: -100, clientX: 100, clientY: 100 });
    return { allowed: element.dispatchEvent(event), defaultPrevented: event.defaultPrevented };
  });
  expect(ctrlScroll).toEqual({ allowed: false, defaultPrevented: true });
  await expect(zoomLabel).not.toHaveText(initialZoom!);

  const runPath = new URL(page.url()).pathname;
  const apiPath = `/api${runPath}`;
  const snapshot = await readRun(request, apiPath);
  expect(snapshot.active).toBe(false);
  expect(snapshot.state.status).toBe('awaiting_review');
  expect(snapshot.state.attempt).toBe(2);
  expect(snapshot.state.evaluation?.passed).toBe(true);
  expect(snapshot.state.evaluation?.checks?.length).toBeGreaterThan(0);
  expect(snapshot.state.evaluation?.checks?.every((check) => check.passed)).toBe(true);
  expect(snapshot.allowed_actions).toContain('approve');
  expect(snapshot.state.candidate_tree).toMatch(/^[a-f0-9]{40,64}$/);
  expect(snapshot.view.review.approvalAllowed).toBe(true);

  const failedEvent = snapshot.view.activity.find((event) =>
    event.stepId === 'evaluate' && event.kind === 'stage_completed' && event.attempt === 1 && event.status === 'failed',
  );
  expect(failedEvent).toBeDefined();
  const failedCheck = failedEvent!.evidence.find((check) => check.status === 'failed');
  expect(failedCheck).toBeDefined();
  expect(failedCheck!.output).toMatch(/FAIL|AssertionError/);

  // A hard reload exercises the deep link and retains the first attempt's real failure.
  await page.reload();
  await expect(await reviewAction(page)).toHaveText('Review candidate');
  await page.getByTestId('more-actions').locator('summary').click();
  const afterReload = await readRun(request, apiPath);
  expect(afterReload.view.activity.some((event) => event.id === failedEvent!.id)).toBe(true);
  await page.locator('summary').filter({ hasText: /^Activity history/ }).click();
  await page.getByTestId(`activity-event-${failedEvent!.id}`).click();
  await expect(page.getByTestId('stage-modal').getByRole('heading', { name: 'Diagnostics', exact: true })).toBeVisible();
  await expect(page.getByRole('combobox', { name: 'Inspect stage', exact: true })).toHaveValue('evaluate');
  const inspector = page.getByTestId('step-inspector');
  await expect(inspector.getByRole('tab', { name: /^Attempts/ })).toHaveAttribute('aria-selected', 'true');
  const failedAttempt = inspector.locator(`[data-attempt-id="${failedEvent!.id}"]`);
  await expect(failedAttempt.getByRole('heading', { name: failedEvent!.title, exact: true })).toBeVisible();
  await failedAttempt.locator('summary').filter({ hasText: 'Evidence from this attempt' }).click();
  const failedCard = failedAttempt.locator('.fi-evidence-card').filter({ has: page.getByRole('heading', { name: failedCheck!.name, exact: true }) });
  await failedCard.getByText('Inspect recorded output', { exact: true }).click();
  await expect(failedCard.locator('pre')).toContainText(/FAIL|AssertionError/);
  await page.screenshot({ path: testInfo.outputPath('flow-desktop.png'), fullPage: true });

  await page.getByTestId('close-stage-dialog').click();
  await expect(page.getByTestId('stage-modal')).not.toBeVisible();
  await page.getByTestId('node-human_review').click();
  const modal = page.getByTestId('review-modal');
  await expect(modal).toBeVisible();
  await expect(modal.getByRole('heading', { name: 'The requested change', exact: true })).toBeVisible();
  await expect(modal.locator('.fr-header-meta code')).toHaveText(snapshot.state.candidate_tree!);
  await expect(modal.getByTestId('review-approve')).toBeEnabled();
  await modal.getByTestId('review-tab-evidence').click();
  await expect(modal.getByRole('heading', { name: 'The evidence behind the decision', exact: true })).toBeVisible();
  const demoCriterion = modal.locator('.fr-criterion').filter({ hasText: 'Strip leading and trailing whitespace and lowercase email text.' });
  await expect(demoCriterion.getByText('Reviewer: partial', { exact: true })).toBeVisible();
  await expect(demoCriterion).toContainText('Scripted review inspected the normalization helper; this is not an AI assessment or per-criterion executed test proof.');
  await expect(demoCriterion.getByText('File inspection', { exact: true })).toBeVisible();
  await expect(demoCriterion.locator('code').filter({ hasText: /^customer_email\.py$/ })).toBeVisible();
  await expect(demoCriterion).toContainText('Individual test outcomes are not recorded against this criterion.');
  // DemoWorker maps a real inspection, not a command receipt, to each criterion.
  // Assert executed command evidence separately rather than inventing an AC mapping.
  const executedCheck = afterReload.view.review.checks.find(check => check.command.length > 0 && check.status === 'passed');
  expect(executedCheck, 'The repaired demo must retain an executed passing command receipt').toBeDefined();
  const executedCard = modal.locator('.fr-check').filter({ has: page.locator('summary').getByText(executedCheck!.name, { exact: true }) });
  await expect(executedCard).toHaveCount(1);
  await expect(executedCard.locator('summary').getByText('Passed', { exact: true })).toBeVisible();
  await executedCard.locator('summary').click();
  await expect(executedCard.locator('.fr-command')).toHaveText(executedCheck!.command.map(part => /\s/.test(part) ? JSON.stringify(part) : part).join(' '));
  await modal.getByTestId('review-tab-changes').click();
  await expect(modal.getByRole('navigation', { name: 'Changed files' })).toBeVisible();
  await expect(modal.locator('.fr-diff')).toBeVisible();
  await modal.getByTestId('review-tab-history').click();
  const modalFailedAttempt = modal.locator('.fr-attempt').filter({ has: page.getByRole('heading', { name: failedEvent!.title, exact: true }) });
  await expect(modalFailedAttempt).toBeVisible();
  await modalFailedAttempt.locator('summary').filter({ hasText: 'Inspect retained evidence' }).click();
  await expect(modalFailedAttempt.locator('.fr-check[open] .fr-log')).toContainText(/FAIL|AssertionError/);
  await modal.getByTestId('review-tab-findings').click();
  await expect(modal.getByRole('heading', { name: 'No required corrections remain', exact: true })).toBeVisible();
  await expect(modal.getByRole('heading', { name: 'Why your review is still needed', exact: true })).toBeVisible();
  await page.screenshot({ path: testInfo.outputPath('review-desktop.png'), fullPage: true });

  const stale = await request.post(`${apiPath}/actions`, {
    data: { action: 'approve', candidate_tree: '0'.repeat(40) },
  });
  expect(stale.status()).toBe(409);
  expect((await readRun(request, apiPath)).state.status).toBe('awaiting_review');

  const approvalRequest = page.waitForRequest((outgoing) =>
    outgoing.method() === 'POST' && outgoing.url().endsWith(`${apiPath}/actions`),
  );
  await modal.getByTestId('review-approve').click();
  expect((await approvalRequest).postDataJSON()).toEqual({
    action: 'approve', candidate_tree: snapshot.state.candidate_tree,
  });
  await expect(modal).not.toBeVisible();
  await expect(page.getByLabel('Feature delivery')).toContainText('Committed locally — delivery unverified');
  await expect(page.getByRole('button', { name: 'Integrate approved change locally' })).toHaveCount(0);
  const completed = await readRun(request, apiPath);
  expect(completed.state.status).toBe('completed');
  expect(completed.state.final_commit).toMatch(/^[a-f0-9]{40,64}$/);
  expect(completed.view.review.approvalRecord?.candidate).toBe(snapshot.state.candidate_tree);
  expect(completed.view.run.integrated).toBe(false);

  await (await reviewAction(page)).click();
  await expect(modal.getByText('Decision recorded for this candidate', { exact: true })).toBeVisible();
  await expect(modal.getByTestId('review-approve')).toHaveCount(0);
  await modal.getByRole('button', { name: 'Close review', exact: true }).click();
  const denied = await request.post(`${apiPath}/actions`, { data: { action: 'integrate' } });
  expect(denied.status()).toBe(409);
  expect(await denied.text()).toContain('Direct integration is disabled');
  const retained = await readRun(request, apiPath);
  expect(retained.state.final_commit).toBe(completed.state.final_commit);
  expect(retained.state.delivery?.status).toBe('committed_local');
  expect(retained.allowed_actions).toEqual([]);
  expect(errors).toEqual([]);
});

test('Flow renders model text safely and preserves feedback through polling and a failed action', async ({
  page,
  request,
}, testInfo) => {
  const errors = captureBrowserErrors(page, true);
  const created = await request.post('/api/demo', { data: {} });
  expect(created.status()).toBe(202);
  const demo = await created.json() as { url: string };
  const apiPath = `/api${demo.url}`;
  // The graph can publish the human-review checkpoint before the service has
  // released execution ownership. Do not freeze that transient active snapshot
  // (with no allowed actions) into this simulated polling fixture.
  await expect.poll(async () => {
    const run = await readRun(request, apiPath);
    return run.state.status === 'awaiting_review' && !run.active
      && run.view.review.readiness === 'ready' && run.allowed_actions.includes('changes');
  }).toBe(true);
  const snapshot = await readRun(request, apiPath);
  const unsafeTask = '<script>window.__factoryE2EInjected = true</script>';
  const unsafeDiff = '</pre><img id="factory-injected-image" src=x onerror="window.__factoryE2EInjected=true">';
  const patch = `diff --git a/unsafe.txt b/unsafe.txt\n--- a/unsafe.txt\n+++ b/unsafe.txt\n@@ -0,0 +1 @@\n+${unsafeDiff}\n`;
  let reads = 0;
  await page.route(`**${apiPath}`, async (route) => {
    reads += 1;
    const active = reads < 3;
    const response: RunSnapshot = {
      ...snapshot,
      active,
      allowed_actions: active ? [] : snapshot.allowed_actions,
      state: {
        ...snapshot.state, active, status: active ? 'developing' : 'awaiting_review',
        task: unsafeTask, diff: patch, current_diff: patch,
        interrupts: active ? [] : snapshot.state.interrupts,
      },
      view: {
        ...snapshot.view,
        activeStep: active ? 'develop' : null,
        activeEdge: active ? 'e_d' : null,
        run: { ...snapshot.view.run, title: unsafeTask, status: active ? 'developing' : 'awaiting_review' },
        steps: snapshot.view.steps.map((step) => active && step.id === 'develop'
          ? { ...step, status: 'running', statusLabel: 'Running' }
          : active && step.id === 'human_review' ? { ...step, status: 'pending', statusLabel: 'Pending' } : step),
        review: {
          ...snapshot.view.review,
          readiness: active ? 'pending' : 'ready', approvalAllowed: !active,
          problem: { ...snapshot.view.review.problem, request: unsafeTask },
          diff: patch,
          files: [{ path: 'unsafe.txt', status: 'added', additions: 1, deletions: 0, diff: patch }],
        },
      },
    };
    await route.fulfill({ json: response });
  });
  await page.goto(demo.url);
  await expect(page.getByTestId('node-develop')).toHaveClass(/is-running/);
  const reviewButton = await reviewAction(page);
  await expect(reviewButton).toHaveText('Review context');
  await expect(reviewButton).toHaveText('Review candidate');
  await page.getByTestId('more-actions').locator('summary').click();
  expect(reads).toBeGreaterThanOrEqual(3);
  await expect(page.getByRole('heading', { name: unsafeTask, exact: true })).toBeVisible();

  await page.getByTestId('node-human_review').click();
  const modal = page.getByTestId('review-modal');
  await expect(modal.getByText(unsafeTask, { exact: true })).toBeVisible();
  await modal.getByTestId('review-tab-changes').click();
  await expect(modal.getByText(unsafeDiff, { exact: true })).toBeVisible();
  await expect(page.locator('#factory-injected-image')).toHaveCount(0);
  expect(await page.evaluate(() => Object.prototype.hasOwnProperty.call(window, '__factoryE2EInjected'))).toBe(false);

  await modal.getByTestId('review-request-changes').click();
  const feedback = 'Keep this unsent review note intact when the request fails.';
  const field = modal.getByLabel('What should change before approval?');
  await field.fill(feedback);
  const beforePoll = reads;
  await expect.poll(() => reads).toBeGreaterThan(beforePoll);
  await expect(field).toHaveValue(feedback);
  await expect(modal.getByTestId('review-send-feedback')).toBeEnabled();

  await page.route(`**${apiPath}/actions`, async (route) => route.abort('failed'));
  await modal.getByTestId('review-send-feedback').click();
  await expect(modal.getByRole('alert')).toBeVisible();
  await expect(field).toHaveValue(feedback);
  await expect(modal.getByTestId('review-send-feedback')).toBeDisabled();
  await modal.getByRole('button', { name: 'Close review', exact: true }).click();
  await expect(modal).not.toBeVisible();
  await page.getByRole('alert').getByRole('button', { name: 'Refresh run', exact: true }).click();
  await expect(page.getByRole('alert')).toHaveCount(0);
  await (await reviewAction(page)).click();
  await modal.getByTestId('review-request-changes').click();
  await expect(field).toHaveValue(feedback);
  await expect(modal.getByTestId('review-send-feedback')).toBeEnabled();

  const reopenedReads = reads;
  await expect.poll(() => reads).toBeGreaterThan(reopenedReads);
  await expect(field).toHaveValue(feedback);
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(field).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
  await page.screenshot({ path: testInfo.outputPath('review-mobile.png'), fullPage: true });
  expect(errors).toEqual([]);
});

for (const change of ['candidate', 'acceptance evidence'] as const) {
test(`an open review keeps its snapshot and disables decisions when ${change} changes`, async ({ page, request }) => {
  const errors = captureBrowserErrors(page);
  const created = await request.post('/api/demo', { data: {} });
  expect(created.status()).toBe(202);
  const demo = await created.json() as { url: string };
  const apiPath = `/api${demo.url}`;
  await expect.poll(async () => {
    const run = await readRun(request, apiPath);
    return run.state.status === 'awaiting_review' && !run.active && run.view.review.approvalAllowed
      && run.allowed_actions.includes('changes');
  }).toBe(true);
  const original = await readRun(request, apiPath);
  let changed = false;
  await page.route(`**${apiPath}`, async (route) => {
    if (!changed) { await route.fulfill({ json: original }); return; }
    const response: RunSnapshot = change === 'acceptance evidence' ? {
      ...original,
      view: {
        ...original.view,
        review: {
          ...original.view.review,
          acceptance: [{ id: 'AC1', label: 'Updated criterion', status: 'not_mapped', evidence: 'New acceptance evidence must not overwrite the open review.' }],
        },
      },
    } : {
      ...original, active: true, allowed_actions: [],
      state: { ...original.state, active: true, status: 'developing', candidate_tree: '0'.repeat(40), interrupts: [] },
      view: {
        ...original.view, activeStep: 'develop', activeEdge: 'h_d',
        run: { ...original.view.run, candidate: '0'.repeat(40), status: 'developing' },
        review: { ...original.view.review, readiness: 'pending', approvalAllowed: false, changes: ['A newer candidate must not overwrite the open review.'] },
      },
    };
    await route.fulfill({ json: response });
  });
  await page.goto(demo.url);
  await expect(await reviewAction(page)).toHaveText('Review candidate');
  await page.getByTestId('more-actions').locator('summary').click();
  await page.getByTestId('node-human_review').click();
  const modal = page.getByTestId('review-modal');
  await expect(modal.locator('.fr-header-meta code')).toHaveText(original.view.run.candidate);
  await modal.getByTestId('review-request-changes').click();
  const feedback = 'This note belongs to the candidate I opened.';
  const field = modal.getByLabel('What should change before approval?');
  await field.fill(feedback);
  changed = true;
  await expect(modal.getByText('This review is no longer current', { exact: true })).toBeVisible();
  await expect(modal.locator('.fr-header-meta code')).toHaveText(original.view.run.candidate);
  await expect(modal.getByText('A newer candidate must not overwrite the open review.', { exact: true })).toHaveCount(0);
  await modal.getByTestId('review-tab-evidence').click();
  await expect(modal.getByText('New acceptance evidence must not overwrite the open review.', { exact: true })).toHaveCount(0);
  await expect(field).toHaveValue(feedback);
  await expect(modal.getByTestId('review-send-feedback')).toBeDisabled();
  await expect(field).toBeDisabled();
  await modal.getByRole('button', { name: 'Close review', exact: true }).click();
  await expect(modal).not.toBeVisible();
  expect(errors).toEqual([]);
});
}
