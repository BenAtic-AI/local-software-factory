import { expect, test, type APIRequestContext, type Locator, type Page } from '@playwright/test';
import { readFile } from 'node:fs/promises';
import type { ActivityEvent, DevelopmentDiagnostic, WorkflowStep } from '../src/flow/types';
import type { RunResponse } from '../src/types';

// Simulated operational DTOs over a real demo run. These do not assert that a
// provider ran these tools, and never mutate the workflow or approval contract.
const unsafe = '<img src=x onerror="window.__diagnosticInjected=true">';
const unrelated = 'UNRELATED_PRIVATE_FIXTURE_DATA';
const recordedOutputs = [
  { label: 'Implementation', detail: 'Stale output from an earlier invocation.' },
  { label: 'Context revision', detail: 'persisted-stage-context-revision-0' },
];
const diagnostic = (overrides: Partial<DevelopmentDiagnostic> = {}): DevelopmentDiagnostic => ({
  schema_version: 1, invocation_id: 'simulated-invocation-1', run_id: 'simulated-run',
  provider: 'simulated', attempt: 2, context_revision: 'context-revision-1',
  status: 'completed', category: 'completed', summary: 'Simulated: development completed.',
  next_action: 'Inspect evaluation separately.', final_output: 'Earlier invocation final output only.',
  error: '', candidate_before: 'a'.repeat(40), candidate_after: 'b'.repeat(40),
  baseline_tree: 'c'.repeat(40), preexisting_changes: true, net_changes: true,
  truncated: false, tools: [{ sequence: 1, name: 'write_file', path: 'src/example.ts',
    status: 'succeeded', changed: true, duration_seconds: 0.2, error: '' }],
  ...overrides,
});

function event(d: DevelopmentDiagnostic, index: number): ActivityEvent {
  return { id: `simulated-diagnostic-${index}`, stepId: 'develop', kind: 'development_diagnostic',
    attempt: d.attempt, status: d.status === 'interrupted' ? 'stopped' : d.status,
    title: `Simulated invocation ${index}`, summary: d.summary, detail: d.summary,
    time: '2026-11-01T12:00:00Z', candidate: d.candidate_after, evidence: [], legacy: false, diagnostic: d };
}

async function fixture(page: Page, request: APIRequestContext, diagnostics?: DevelopmentDiagnostic[], attached = true, stepOverrides: Partial<WorkflowStep> = {}) {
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
  const events = attached ? (diagnostics || []).map(event) : [];
  const response = {
    ...original!, auth: unrelated, context: unrelated, config: unrelated,
    state: { ...original!.state, task: unrelated },
    view: { ...original!.view, run: { ...original!.view.run, title: 'Simulated Develop diagnostics fixture' },
      activity: [...original!.view.activity, ...events],
      steps: original!.view.steps.map(step => step.id === 'develop' ? {
        ...step, diagnostics, attempts: events,
        summary: 'Simulated current Develop step summary.',
        currentDiagnosticId: diagnostics?.at(-1)?.invocation_id ?? null,
        outputs: recordedOutputs,
        ...stepOverrides,
      } : step),
    },
  };
  const errors: string[] = [];
  page.on('pageerror', error => errors.push(error.message));
  await page.route(`**${apiPath}`, route => route.fulfill({ json: response }));
  await page.goto(url);
  await page.getByTestId('node-develop').click();
  const stage = page.getByTestId('stage-modal');
  await expect(stage.getByRole('heading', { name: 'Implementation overview', exact: true })).toBeVisible();
  await expect(stage).toContainText('Persisted stage outputs may precede the latest invocation.');
  await stage.getByRole('button', { name: 'Inspect diagnostics & attempts', exact: true }).click();
  await expect(stage.getByRole('heading', { name: 'Diagnostics', exact: true })).toBeVisible();
  await page.getByRole('combobox', { name: 'Inspect stage', exact: true }).selectOption('develop');
  return { inspector: page.getByTestId('step-inspector'), errors, original: original! };
}

async function closeDiagnostics(page: Page) {
  await page.getByTestId('close-stage-dialog').click();
  await expect(page.getByTestId('stage-modal')).not.toBeVisible();
}

async function download(page: Page, scope: Locator) {
  const waiting = page.waitForEvent('download');
  await scope.getByRole('button', { name: 'Download diagnostics', exact: true }).click();
  const file = await waiting;
  expect(await file.failure()).toBeNull();
  const text = await readFile((await file.path())!, 'utf8');
  return { name: file.suggestedFilename(), text, json: JSON.parse(text) };
}

async function inspectRecordedOutputs(inspector: Locator) {
  const summary = inspector.getByText('Recorded stage outputs (may precede this invocation)', { exact: true });
  await expect(summary).toBeVisible();
  for (const output of recordedOutputs) {
    await expect(inspector.getByText(output.detail, { exact: true })).toBeHidden();
    await expect(inspector.locator('.fi-diagnostic').filter({ hasText: output.detail })).toHaveCount(0);
  }
  await summary.focus();
  await summary.press('Enter');
  await expect(inspector.getByText('These persisted stage outputs are retained for reference, not attributed to the latest invocation.', { exact: true })).toBeVisible();
  for (const output of recordedOutputs) {
    const item = inspector.locator('.fi-output').filter({ hasText: output.detail });
    await expect(item.getByText(output.label, { exact: true })).toBeVisible();
    await expect(item.getByText(output.detail, { exact: true })).toBeVisible();
  }
}

test('simulated Develop failure explains errors without borrowing prior output and shows actual receipts', async ({ page, request }) => {
  const previous = diagnostic();
  const latest = diagnostic({ invocation_id: 'simulated-retry-2', status: 'failed', category: 'provider_failure',
    summary: 'Simulated: provider stopped before completing.', error: `Provider failure: ${unsafe}`,
    cleanup_error: 'Simulated cleanup failed.', next_action: 'Check provider availability before retrying.',
    final_output: '', net_changes: false, truncated: true,
    tools: [
      { sequence: 1, name: 'read_file', path: unsafe, status: 'failed', changed: false, duration_seconds: 0, error: unsafe },
      { sequence: 2, name: 'write_file', path: `src/${'nested/'.repeat(35)}example.ts`, status: 'running', changed: null, duration_seconds: null, error: '' },
    ],
  });
  const { inspector, errors } = await fixture(page, request, [previous, latest]);
  await expect(inspector.getByRole('heading', { name: 'Develop outcome · failed' })).toBeVisible();
  await expect(inspector).toContainText('Failure explanation');
  await expect(inspector).toContainText(`Provider failure: ${unsafe}`);
  await expect(inspector).toContainText('Simulated cleanup failed.');
  await expect(inspector).toContainText(latest.next_action);
  await expect(inspector).toContainText('No final output was recorded for this invocation.');
  await expect(inspector).not.toContainText(previous.final_output);
  await inspectRecordedOutputs(inspector);
  await expect(inspector).toContainText('Simulated current Develop step summary.');
  await expect(inspector).toContainText('This invocation is attributed to the current Develop generation.');
  await expect(inspector).toContainText('not evaluation, acceptance, or approval');
  await expect(inspector).toContainText('Truncated:');
  await expect(inspector).toContainText('Snapshot / partial diagnostics:');
  await inspector.getByRole('tab', { name: /^Evidence/ }).click();
  await expect(inspector).toContainText('Outcome: Failed');
  await expect(inspector).toContainText('Unconfirmed — no terminal outcome recorded');
  await expect(inspector).toContainText('Changed: Unknown / unconfirmed');
  await expect(inspector).toContainText('Duration: 0 s');
  await expect(inspector).toContainText('Duration: Not recorded');
  await expect(inspector).toContainText('Present before this invocation; provenance unknown.');
  await expect(inspector).toContainText('No net changes recorded for this invocation.');
  for (const identity of [latest.candidate_before, latest.candidate_after, latest.baseline_tree]) {
    await expect(inspector.getByText(identity, { exact: true })).toBeVisible();
  }
  await expect(inspector.locator('img')).toHaveCount(0);
  expect(await page.evaluate(() => Object.prototype.hasOwnProperty.call(window, '__diagnosticInjected'))).toBe(false);
  await page.setViewportSize({ width: 390, height: 844 });
  expect(await inspector.evaluate(element => element.scrollWidth <= element.clientWidth)).toBe(true);
  expect(await inspector.locator('.fi-body').evaluate(element => element.scrollWidth <= element.clientWidth)).toBe(true);
  expect(errors).toEqual([]);
});

test('simulated same-attempt retries retain event diagnostics and export only the selected allowlisted DTO', async ({ page, request }) => {
  const previous = diagnostic({ final_output: `Previous output: ${unsafe}`,
    started_at: '2026-11-01T12:00:00Z', updated_at: '2026-11-01T12:00:02Z', finished_at: '2026-11-01T12:00:02Z' });
  // Extra fields deliberately model unrelated data accidentally added upstream.
  const augmented = { ...previous, auth: unrelated, context: unrelated, state: unrelated,
    tools: previous.tools.map(tool => ({ ...tool, config: unrelated })) };
  const latest = diagnostic({ invocation_id: 'simulated-retry-2', final_output: 'Latest output only.' });
  const { inspector, errors, original } = await fixture(page, request, [augmented, latest]);
  await expect(inspector).toContainText(latest.final_output);
  await expect(inspector).not.toContainText(previous.final_output);
  await closeDiagnostics(page);
  await page.locator('summary').filter({ hasText: /^Activity history/ }).click();
  await page.getByTestId('activity-event-simulated-diagnostic-0').click();
  await expect(page.getByRole('combobox', { name: 'Inspect stage', exact: true })).toHaveValue('develop');
  await expect(inspector.getByRole('tab', { name: /^Attempts/ })).toHaveAttribute('aria-selected', 'true');
  const prior = inspector.locator('[data-attempt-id="simulated-diagnostic-0"]');
  await expect(prior).toContainText(previous.final_output);
  await expect(prior).not.toContainText(latest.final_output);
  await expect(prior.locator('img')).toHaveCount(0);
  const exported = await download(page, prior);
  expect(exported.name).toBe('develop-diagnostics-simulated-run-simulated-invocation-1.json');
  expect(exported.json).toEqual(previous);
  expect(exported.text).not.toContain(unrelated);
  expect(exported.text).not.toContain(latest.final_output);
  for (const key of ['view', 'state', 'config', 'context', 'task', 'auth']) expect(exported.json).not.toHaveProperty(key);
  await closeDiagnostics(page);
  await page.getByTestId('activity-event-simulated-diagnostic-1').click();
  await expect(inspector.locator('[data-attempt-id="simulated-diagnostic-1"]')).toContainText(latest.final_output);
  await closeDiagnostics(page);
  await page.getByTestId('node-human_review').click();
  const approve = page.getByTestId('review-approve');
  if (original.view.review.approvalAllowed && original.allowed_actions.includes('approve')) await expect(approve).toBeEnabled();
  else await expect(approve).toBeDisabled();
  expect(errors).toEqual([]);
});

for (const status of ['running', 'interrupted'] as const) {
  test(`simulated ${status} invocation exports a clearly labelled partial snapshot with unknown evidence`, async ({ page, request }) => {
    const current = diagnostic({ status, invocation_id: `simulated-${status}`, final_output: '',
      category: status, summary: `Simulated: invocation ${status}.`, candidate_after: '',
      preexisting_changes: null, net_changes: null, tools: [] });
    const { inspector, errors } = await fixture(page, request, [current]);
    await expect(inspector).toContainText('Snapshot / partial diagnostics:');
    const exported = await download(page, inspector);
    expect(exported.name).toBe(`develop-diagnostics-simulated-run-simulated-${status}-partial-snapshot.json`);
    expect(exported.json).toEqual(current);
    await inspector.getByRole('tab', { name: /^Evidence/ }).click();
    await expect(inspector).toContainText('No tool receipts were recorded. This does not confirm that no tools ran.');
    await expect(inspector).toContainText('Unknown; preexisting change provenance is not established.');
    await expect(inspector).toContainText('Unknown / unconfirmed.');
    expect(errors).toEqual([]);
  });
}

test('simulated diagnostics remain accessible when their events are outside the bounded history', async ({ page, request }) => {
  const prior = diagnostic();
  const latest = diagnostic({ invocation_id: 'simulated-latest', final_output: 'Latest output only.' });
  const { inspector, errors } = await fixture(page, request, [prior, latest], false);
  await inspector.getByRole('tab', { name: /^Attempts/ }).click();
  await inspector.getByText(`Develop diagnostics · invocation ${prior.invocation_id}`, { exact: true }).click();
  await expect(inspector.getByText(prior.final_output, { exact: true })).toBeVisible();
  await inspector.getByText('Tool receipts and tree identities for this invocation', { exact: true }).first().click();
  const priorEvidence = inspector.locator(`[data-invocation-id="${prior.invocation_id}"]`).filter({ hasText: 'Recorded tool receipts' });
  await expect(priorEvidence.getByText('Outcome: Succeeded', { exact: true })).toBeVisible();
  await expect(priorEvidence.getByText('Changed: Yes (reported by tool)', { exact: true })).toBeVisible();
  expect(errors).toEqual([]);
});

test('simulated legacy run honestly reports absent diagnostics without changing approval controls', async ({ page, request }) => {
  const { inspector, errors, original } = await fixture(page, request);
  await expect(inspector).toContainText('No invocation diagnostics were recorded');
  await expect(inspector.getByRole('button', { name: 'Download diagnostics' })).toHaveCount(0);
  await inspectRecordedOutputs(inspector);
  await inspector.getByRole('tab', { name: /^Evidence/ }).click();
  await expect(inspector).toContainText('Tool outcomes and invocation-specific final output are unavailable.');
  await closeDiagnostics(page);
  await page.getByTestId('node-human_review').click();
  const approve = page.getByTestId('review-approve');
  if (original.view.review.approvalAllowed && original.allowed_actions.includes('approve')) await expect(approve).toBeEnabled();
  else await expect(approve).toBeDisabled();
  expect(errors).toEqual([]);
});

test('simulated complete failed diagnostic stays failed without a partial warning or filename suffix', async ({ page, request }) => {
  const failed = diagnostic({ invocation_id: 'simulated-complete-failure', status: 'failed',
    category: 'tool_failure', summary: 'Simulated: terminal tool failure with complete receipts.',
    final_output: '', error: 'Simulated write was denied.', net_changes: false,
    tools: [{ sequence: 1, name: 'write_file', path: 'src/example.ts', status: 'failed',
      changed: false, duration_seconds: 0.2, error: 'Simulated permission denied.' }],
  });
  const { inspector, errors } = await fixture(page, request, [failed]);
  await expect(inspector.getByRole('heading', { name: 'Develop outcome · failed' })).toBeVisible();
  await expect(inspector).toContainText(failed.error);
  await expect(inspector).not.toContainText('Snapshot / partial diagnostics:');
  await expect(inspector).not.toContainText('Truncated:');
  await expect(inspector).toContainText('not evaluation, acceptance, or approval');
  const exported = await download(page, inspector);
  expect(exported.name).toBe('develop-diagnostics-simulated-run-simulated-complete-failure.json');
  expect(exported.json).toEqual(failed);
  await inspector.getByRole('tab', { name: /^Evidence/ }).click();
  await expect(inspector).toContainText('Outcome: Failed');
  await expect(inspector).not.toContainText('Snapshot / partial diagnostics:');
  expect(errors).toEqual([]);
});

test('simulated retry failure before diagnostics keeps its step summary and does not attribute an older completed invocation', async ({ page, request }) => {
  const previous = diagnostic();
  const { inspector, errors } = await fixture(page, request, [previous], true, {
    currentDiagnosticId: null, status: 'failed', statusLabel: 'Failed',
    summary: 'Simulated retry failed before a diagnostic could be recorded.',
  });
  await expect(inspector).toContainText('Simulated retry failed before a diagnostic could be recorded.');
  await expect(inspector).toContainText('Latest retained invocation.');
  await expect(inspector).toContainText('must not be treated as the current outcome');
  await expect(inspector).not.toContainText('This invocation is attributed to the current Develop generation.');
  await expect(inspector.locator(`[data-invocation-id="${previous.invocation_id}"]`)).toContainText(previous.final_output);
  await inspector.getByRole('tab', { name: /^Evidence/ }).click();
  await expect(inspector).toContainText('latest retained invocation only');
  await expect(inspector).toContainText('must not be treated as the current outcome');
  const exported = await download(page, inspector);
  expect(exported.json).toEqual(previous);
  expect(errors).toEqual([]);
});
