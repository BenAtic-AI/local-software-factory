import { expect, test, type Page } from '@playwright/test';
import type { Publication, RepairPayload, RunResponse } from '../src/types';

// Only the root SPA shell/assets are real. All fixture documents and APIs are
// intercepted; no repositories, GitHub requests, or live mutations are used.
const runId = 'a'.repeat(12);
const runPath = `/api/projects/fixture/runs/${runId}`;
const documentPath = `/projects/fixture/runs/${runId}`;
const previousCommit = 'c'.repeat(40);
const finalCommit = 'f'.repeat(40);
const target = 'b'.repeat(40);
const tree = 'd'.repeat(40);
const branch = `factory/${runId}`;
const repair = () => ({ id: 'repair-1', number: 1, previous_commit: previousCommit,
  expected_head: previousCommit,
  target_sha: target, pr_number: 17, reason: 'Handle the empty result from human review.',
  requested_at: '2026-11-02T12:02:00Z' });
const proposal = (): NonNullable<Publication['proposal']> => ({
  id: 'e'.repeat(32), repository: 'fixture-owner/product', repository_id: 123,
  target_branch: 'main', target_sha: target, branch, commit: previousCommit,
  candidate_tree: tree, created_at: '2026-11-02T12:00:00Z',
});
const updateProposal = (): NonNullable<Publication['proposal']> => ({ ...proposal(),
  id: '9'.repeat(32), operation: 'update', commit: finalCommit, pr_number: 17,
  expected_head: previousCommit, repair_id: repair().id,
});

function fixture(): RunResponse {
  return {
    active: false, error: null, allowed_actions: [],
    state: {
      run_id: runId, task: 'Repair one feature', status: 'completed', branch,
      final_commit: previousCommit, candidate_tree: tree,
      github: { provider: 'github', repository: 'fixture-owner/product', repository_id: 123,
        url: 'https://github.com/fixture-owner/product', target_branch: 'main', verified_target: target },
      publication: { status: 'pr_open', proposal: proposal(), published_commit: previousCommit,
        observed_at: '2026-11-02T12:01:00Z',
        pr: { number: 17, url: 'https://github.com/fixture-owner/product/pull/17',
          head_sha: previousCommit, base_sha: target, state: 'open', merged: false, mergeable: null } },
    },
    view: {
      schemaVersion: 1,
      run: { id: runId, project: 'fixture', title: 'Repair one feature', cycle: 'Feature delivery', profile: 'Python',
        provider: 'Mock provider', branch, candidate: tree, iteration: 1, roundAttempt: 1,
        maxAttempts: 3, status: 'completed', elapsed: '', createdAt: '', updatedAt: '',
        finalCommit: previousCommit, integrated: false },
      activeStep: null, activeEdge: null, activity: [], activityTruncated: false,
      steps: (['analyze', 'develop', 'evaluate', 'agent_review', 'human_review', 'commit'] as const).map(id => ({
        id, title: id, purpose: 'Recorded step', role: 'Workflow service', status: 'completed',
        statusLabel: 'Completed', duration: '', tools: [], highlights: [], evidence: [], attempts: [],
        summary: 'Recorded result', outputs: [],
      })),
      review: { readiness: 'approved', title: 'Review', summary: '', decisionReason: '', approvalAllowed: false,
        problem: { request: 'Repair one feature', analysis: '' }, changes: [], acceptance: [], files: [], diff: '',
        diffTruncated: false, checks: [], findings: [], history: [], limits: [], diagram: null, approvalRecord: null },
    },
  };
}

function startRound(run: RunResponse, reason: string, returnTo: RepairPayload['return_to'] = 'develop') {
  run.state.repair = { ...repair(), reason, return_to: returnTo };
  run.state.status = returnTo === 'analyze' ? 'analyzing' : 'developing';
  run.state.final_commit = undefined;
  run.state.active = true;
  run.active = true;
  run.state.publication!.repair_pending = true;
  run.view.run.status = run.state.status;
  run.view.run.finalCommit = '';
  run.view.activeStep = returnTo;
  run.view.review.readiness = 'incomplete';
}

async function openCommit(page: Page) {
  await page.getByTestId('node-commit').click();
  const dialog = page.getByTestId('stage-modal');
  await expect(dialog).toBeVisible();
  await dialog.getByRole('tab', { name: 'Publication & repair', exact: true }).click();
  return dialog;
}

async function openRepair(page: Page) {
  return (await openCommit(page)).getByRole('region', { name: 'Feature repair', exact: true });
}

async function closeCommit(page: Page) {
  await page.getByTestId('close-stage-dialog').click();
  await expect(page.getByTestId('stage-modal')).not.toBeVisible();
}

async function mockFactory(page: Page, run: RunResponse, options: {
  failRepair?: boolean; startedDespiteFailure?: boolean; observeOpenOnRefresh?: boolean; holdRepair?: Promise<void>;
} = {}) {
  const calls: Array<{ path: string; body: unknown }> = [];
  const unexpected: string[] = [];
  const errors: string[] = [];
  let reads = 0;
  page.on('pageerror', error => errors.push(error.message));
  const shell = await page.request.get('/');
  expect(shell.ok()).toBeTruthy();
  const origin = new URL(shell.url()).origin;
  await page.route('**/*', async route => {
    const request = route.request();
    const url = new URL(request.url());
    const path = url.pathname;
    if (url.origin !== origin) {
      unexpected.push(`External request: ${request.url()}`);
      return route.abort();
    }
    if (path.startsWith('/api/')) {
      if (request.method() === 'GET') {
        if (path === '/api/bootstrap') return route.fulfill({ json: { version: 'fixture', profiles: [], providers: [],
          default_profile: 'python', default_provider: 'copilot', demo_task: '' } });
        if (path === runPath) { reads++; return route.fulfill({ json: run }); }
      }
      if (request.method() === 'POST') {
        const body = request.postDataJSON();
        calls.push({ path, body });
        if (path === `${runPath}/actions`) {
          if (body.repair_id !== run.state.repair?.id) {
            return route.fulfill({ status: 409, json: { detail: 'Stale repair identity.' } });
          }
          return route.fulfill({ json: { url: documentPath, run_id: runId } });
        }
        if (path === `${runPath}/repair`) {
          if (options.holdRepair) await options.holdRepair;
          if (!options.failRepair || options.startedDespiteFailure) startRound(run, body.text, body.return_to);
          return options.failRepair
            ? route.fulfill({ status: 409, json: { detail: 'Repair response uncertain. Check the run.' } })
            : route.fulfill({ json: { url: documentPath, run_id: runId } });
        }
        if (path === `${runPath}/publication/prepare`) {
          run.state.publication = { ...run.state.publication!, status: 'prepared', proposal: updateProposal() };
          return route.fulfill({ json: { publication: run.state.publication } });
        }
        if (path === `${runPath}/publication/publish`) {
          const publication = run.state.publication!;
          publication.status = 'pr_open';
          publication.pr!.head_sha = finalCommit;
          publication.published_commit = finalCommit;
          publication.repair_pending = false;
          return route.fulfill({ json: { publication } });
        }
        if (path === `${runPath}/publication/refresh`) {
          if (options.observeOpenOnRefresh) {
            run.state.publication!.status = 'pr_open';
            run.state.publication!.pr!.state = 'open';
          }
          return route.fulfill({ json: { publication: run.state.publication } });
        }
      }
      unexpected.push(`${request.method()} ${path}`);
      return route.abort();
    }
    if (request.resourceType() === 'document') return route.fulfill({ response: shell });
    return route.continue();
  });
  return { calls, unexpected, errors, reads: () => reads };
}

test('only explicit reason and consent start repair on the same run; polling never submits', async ({ page }) => {
  const run = fixture();
  const mock = await mockFactory(page, run);
  await page.goto(documentPath);
  const panel = await openRepair(page);
  const button = panel.getByRole('button', { name: 'Return to development', exact: true });
  const reason = panel.getByLabel('What needs to change?');
  const consent = panel.getByRole('checkbox', { name: /Start a new bounded development round/ });
  await expect(panel.getByRole('combobox', { name: 'Return to', exact: true })).toHaveValue('develop');
  await expect(reason).toHaveAttribute('maxlength', '50000');
  await expect(reason).toHaveAttribute('required', '');
  await expect(button).toBeDisabled();
  await consent.check();
  await reason.fill('   ');
  await consent.check();
  await expect(button).toBeDisabled();
  await reason.fill(repair().reason);
  await expect(button).toBeDisabled();
  await expect(panel).toContainText('Pasted review feedback is human-provided');
  await expect(panel).toContainText('Automatic comment ingestion is not included');
  await consent.check();
  expect(mock.calls).toEqual([]);
  // Even an unchanged GET snapshot invalidates consent, never the human draft.
  await page.getByTestId('stage-modal').getByRole('button', { name: 'Refresh run', exact: true }).click();
  await expect(consent).not.toBeChecked();
  await expect(reason).toHaveValue(repair().reason);
  await consent.check();
  await button.click();
  await expect(panel).toContainText('Development round 1');
  await expect(page).toHaveURL(new RegExp(`${documentPath}$`));
  await expect(panel.getByRole('group', { name: 'Recorded repair round' })).toContainText(previousCommit);
  await expect(panel).toContainText(target);
  await expect(panel).toContainText('Prior PR');
  await expect(panel).toContainText('#17');
  await expect(panel).toContainText(repair().reason);
  await expect(panel).toContainText('historical evidence');
  await expect(button).toHaveCount(0);
  const readsAfterStart = mock.reads();
  await expect.poll(mock.reads, { timeout: 10000 }).toBeGreaterThan(readsAfterStart);
  expect(mock.calls).toEqual([{ path: `${runPath}/repair`, body: {
    text: repair().reason, return_to: 'develop', expected_commit: previousCommit, expected_pr_number: '17',
  } }]);
  expect(mock.unexpected).toEqual([]);
  expect(mock.errors).toEqual([]);
});

for (const returnTo of [undefined, 'develop', 'analyze'] as const) {
  test(`recorded repair shows ${returnTo ?? 'legacy Develop'} entry stage and original human reason`, async ({ page }) => {
    const run = fixture();
    run.state.repair = { ...repair(), ...(returnTo ? { return_to: returnTo } : {}) };
    const mock = await mockFactory(page, run);
    await page.goto(documentPath);
    const panel = await openRepair(page);
    const recorded = panel.getByRole('group', { name: 'Recorded repair round' });
    await expect(recorded).toContainText('Entry stage');
    await expect(recorded).toContainText(returnTo === 'analyze' ? 'Analyze' : 'Develop');
    await expect(recorded).toContainText(repair().reason);
    await expect(recorded).toContainText('historical evidence, not approval');
    await expect(panel.getByRole('region', { name: 'Acceptance criteria changes', exact: true })).toHaveCount(0);
    expect(mock.calls).toEqual([]);
    expect(mock.unexpected).toEqual([]);
    expect(mock.errors).toEqual([]);
  });
}

for (const pending of [true, false]) {
  test(`criteria changes show added and removed text without approval${pending ? ' and remain provisional with questions' : ''}`, async ({ page }) => {
    const run = fixture();
    run.state.repair = { ...repair(), return_to: 'analyze' };
    const added = 'Show <strong>empty results</strong> safely.';
    const removed = 'Hide empty results.';
    const retained = 'Keep existing filters.';
    run.state.plan = {
      acceptance_criteria: [added, retained],
      questions: pending ? ['Which empty result message should appear?'] : [],
      criteria_changes: {
        previous: [removed, retained], current: [added, retained], added: [added], removed: [removed], retained: [retained],
        previous_context_revision: 'context-1', context_revision: 'context-2',
      },
    };
    if (pending) {
      run.state.status = 'needs_context';
      run.state.final_commit = undefined;
    }
    const mock = await mockFactory(page, run);
    await page.goto(documentPath);
    const panel = await openRepair(page);
    const changes = panel.getByRole('region', { name: 'Acceptance criteria changes', exact: true });
    await expect(changes.getByRole('heading', { name: 'Added', exact: true })).toBeVisible();
    await expect(changes.getByRole('heading', { name: 'Removed', exact: true })).toBeVisible();
    await expect(changes.getByRole('list').nth(0)).toHaveText(added);
    await expect(changes.getByRole('list').nth(1)).toHaveText(removed);
    await expect(changes.locator('strong')).toHaveCount(0);
    await expect(changes).toContainText('1 acceptance criteria unchanged');
    await expect(changes).toContainText('These changes do not imply approval');
    if (pending) await expect(changes).toContainText('Provisional: proposed criteria changes are not final');
    else await expect(changes).not.toContainText('Provisional');
    await expect(panel.getByRole('group', { name: 'Recorded repair round' })).toContainText(repair().reason);
    expect(mock.calls).toEqual([]);
    expect(mock.unexpected).toEqual([]);
    expect(mock.errors).toEqual([]);
  });
}

test('unchanged criteria are recorded explicitly without implying approval', async ({ page }) => {
  const run = fixture();
  run.state.repair = { ...repair(), return_to: 'analyze' };
  run.state.plan = { questions: [], criteria_changes: {
    previous: ['Keep filters.'], current: ['Keep filters.'], added: [], removed: [], retained: ['Keep filters.'],
    previous_context_revision: 'context-1', context_revision: 'context-2',
  } };
  const mock = await mockFactory(page, run);
  await page.goto(documentPath);
  const changes = page.getByRole('region', { name: 'Acceptance criteria changes', exact: true });
  await openRepair(page);
  await expect(changes).toContainText('Acceptance criteria unchanged.');
  await expect(changes).toContainText('These changes do not imply approval.');
  await expect(changes.getByRole('list')).toHaveCount(0);
  expect(mock.calls).toEqual([]);
  expect(mock.unexpected).toEqual([]);
  expect(mock.errors).toEqual([]);
});

for (const returnTo of ['develop', 'analyze'] as const) {
  test(`closing Commit clears ${returnTo} consent but preserves the human draft and destination`, async ({ page }) => {
    const mock = await mockFactory(page, fixture());
    await page.goto(documentPath);
    const panel = await openRepair(page);
    const destination = panel.getByRole('combobox', { name: 'Return to', exact: true });
    const reason = panel.getByLabel('What needs to change?');
    const consent = panel.getByRole('checkbox');
    const button = panel.getByRole('button', { name: returnTo === 'analyze' ? 'Return to Analyze' : 'Return to development', exact: true });
    await destination.selectOption(returnTo);
    await reason.fill(repair().reason);
    await consent.check();
    await expect(button).toBeEnabled();
    await closeCommit(page);
    await openRepair(page);
    await expect(destination).toHaveValue(returnTo);
    await expect(reason).toHaveValue(repair().reason);
    await expect(consent).not.toBeChecked();
    await expect(button).toBeDisabled();
    expect(mock.calls).toEqual([]);
    expect(mock.reads()).toBe(1);
    expect(mock.unexpected).toEqual([]);
    expect(mock.errors).toEqual([]);
  });
}

test('an in-flight repair blocks duplicate submits and other run mutations', async ({ page }) => {
  let release!: () => void;
  const holdRepair = new Promise<void>(resolve => { release = resolve; });
  const mock = await mockFactory(page, fixture(), { holdRepair });
  await page.goto(documentPath);
  const panel = await openRepair(page);
  try {
    await panel.getByLabel('What needs to change?').fill(repair().reason);
    await panel.getByRole('checkbox').check();
    await panel.getByRole('button', { name: 'Return to development', exact: true }).click();
    await expect(panel).toHaveAttribute('aria-busy', 'true');
    await expect(panel.getByRole('button', { name: 'Starting development…', exact: true })).toBeDisabled();
    const dialog = page.getByTestId('stage-modal');
    await expect(dialog.getByRole('button', { name: 'Refresh publication', exact: true })).toBeDisabled();
    await expect(dialog.getByRole('button', { name: 'Refresh run', exact: true })).toBeDisabled();
    await expect(page.getByTestId('close-stage-dialog')).toBeDisabled();
    await expect(dialog.getByRole('button', { name: 'Return to run', exact: true })).toBeDisabled();
    await page.keyboard.press('Escape');
    await expect(dialog).toBeVisible();
    await dialog.getByRole('tab', { name: 'Publication history', exact: true }).click();
    await dialog.getByRole('tab', { name: 'Publication & repair', exact: true }).click();
    await expect(panel).toHaveAttribute('aria-busy', 'true');
    await expect(panel.getByRole('button', { name: 'Starting development…', exact: true })).toBeDisabled();
    // Even bypassing the disabled submit button must not issue a second POST.
    await panel.locator('form').dispatchEvent('submit');
    await expect.poll(() => mock.calls.length).toBe(1);
  } finally { release(); }
  await expect(panel).toContainText('Development round 1');
  await closeCommit(page);
  await openRepair(page);
  await expect(panel).toContainText('Development round 1');
  await expect(panel.getByLabel('What needs to change?')).toHaveCount(0);
  expect(mock.calls).toHaveLength(1);
  expect(mock.calls).toEqual([{ path: `${runPath}/repair`, body: {
    text: repair().reason, return_to: 'develop', expected_commit: previousCommit, expected_pr_number: '17',
  } }]);
  expect(mock.unexpected).toEqual([]);
  expect(mock.errors).toEqual([]);
});

test('Analyze requires explicit selection and renewed consent without automatic submission', async ({ page }) => {
  const mock = await mockFactory(page, fixture());
  await page.goto(documentPath);
  const panel = await openRepair(page);
  const destination = panel.getByRole('combobox', { name: 'Return to', exact: true });
  const reason = panel.getByLabel('What needs to change?');
  const consent = panel.getByRole('checkbox');
  await reason.fill(repair().reason);
  await consent.check();
  await destination.selectOption('analyze');
  await expect(consent).not.toBeChecked();
  const button = panel.getByRole('button', { name: 'Return to Analyze', exact: true });
  await expect(button).toBeDisabled();
  await expect(consent).toHaveAccessibleName(/Return to Analyze for re-analysis and refining acceptance criteria on this same run, branch, and PR/);
  await expect(consent).toHaveAccessibleName(/This does not publish or merge/);
  await consent.check();
  await destination.selectOption('develop');
  await expect(consent).not.toBeChecked();
  await expect(panel.getByRole('button', { name: 'Return to development', exact: true })).toBeDisabled();
  await destination.selectOption('analyze');
  await consent.check();
  expect(mock.calls).toEqual([]);
  await page.getByTestId('stage-modal').getByRole('button', { name: 'Refresh run', exact: true }).click();
  await expect(consent).not.toBeChecked();
  await expect(destination).toHaveValue('analyze');
  await expect(reason).toHaveValue(repair().reason);
  expect(mock.calls).toEqual([]);
  await consent.check();
  await button.click();
  await expect(panel).toContainText('Analysis round 1');
  await expect(panel.getByRole('group', { name: 'Recorded repair round' })).toContainText('Analyze');
  await expect(page).toHaveURL(new RegExp(`${documentPath}$`));
  expect(mock.calls).toEqual([{ path: `${runPath}/repair`, body: {
    text: repair().reason, return_to: 'analyze', expected_commit: previousCommit, expected_pr_number: '17',
  } }]);
  expect(mock.unexpected).toEqual([]);
  expect(mock.errors).toEqual([]);
});

for (const returnTo of ['develop', 'analyze'] as const) {
test(`${returnTo} repair failure preserves reason and destination, reloads evidence, and never automatically retries`, async ({ page }) => {
  const mock = await mockFactory(page, fixture(), { failRepair: true });
  await page.goto(documentPath);
  const panel = await openRepair(page);
  const destination = panel.getByRole('combobox', { name: 'Return to', exact: true });
  const button = panel.getByRole('button', { name: returnTo === 'analyze' ? 'Return to Analyze' : 'Return to development', exact: true });
  await destination.selectOption(returnTo);
  await panel.getByLabel('What needs to change?').fill(repair().reason);
  await panel.getByRole('checkbox').check();
  await button.click();
  await expect(panel.getByRole('alert')).toContainText('Repair response uncertain');
  await expect(panel.getByLabel('What needs to change?')).toHaveValue(repair().reason);
  await expect(destination).toHaveValue(returnTo);
  await expect(panel.getByRole('checkbox')).not.toBeChecked();
  await expect(button).toBeDisabled();
  await expect.poll(mock.reads).toBe(2);
  await closeCommit(page);
  await openRepair(page);
  await expect(panel.getByRole('alert')).toContainText('Repair response uncertain');
  await expect(panel.getByLabel('What needs to change?')).toHaveValue(repair().reason);
  await expect(destination).toHaveValue(returnTo);
  await expect(panel.getByRole('checkbox')).not.toBeChecked();
  await expect(panel.getByRole('checkbox')).toBeDisabled();
  await expect(button).toBeDisabled();
  await page.getByTestId('stage-modal').getByRole('button', { name: 'Refresh run', exact: true }).click();
  await expect.poll(mock.reads).toBe(3);
  await expect(panel.getByRole('checkbox')).toBeDisabled();
  await expect(button).toBeDisabled();
  expect(mock.calls).toHaveLength(1);
  await panel.getByRole('button', { name: 'Refresh repair status', exact: true }).click();
  await expect(panel.getByRole('checkbox')).toBeEnabled();
  await expect(panel.getByRole('checkbox')).not.toBeChecked();
  await expect(destination).toHaveValue(returnTo);
  await expect(panel.getByLabel('What needs to change?')).toHaveValue(repair().reason);
  expect(mock.calls).toEqual([{ path: `${runPath}/repair`, body: {
    text: repair().reason, return_to: returnTo, expected_commit: previousCommit, expected_pr_number: '17',
  } }]);
  expect(mock.unexpected).toEqual([]);
  expect(mock.errors).toEqual([]);
});
}

test('an uncertain response that started repair reveals the active round instead of another start', async ({ page }) => {
  const mock = await mockFactory(page, fixture(), { failRepair: true, startedDespiteFailure: true });
  await page.goto(documentPath);
  const panel = await openRepair(page);
  await panel.getByLabel('What needs to change?').fill(repair().reason);
  await panel.getByRole('checkbox').check();
  await panel.getByRole('button', { name: 'Return to development', exact: true }).click();
  await expect(panel).toContainText('Development round 1');
  await expect(panel.getByRole('alert')).toContainText('Repair response uncertain');
  await expect(panel.getByLabel('What needs to change?')).toHaveCount(0);
  expect(mock.calls).toHaveLength(1);
  expect(mock.unexpected).toEqual([]);
  expect(mock.errors).toEqual([]);
});

for (const status of ['pr_merged', 'pr_closed', 'unknown', 'publishing'] as const) {
  test(`${status} cannot start repair from historical PR evidence`, async ({ page }) => {
    const run = fixture();
    run.state.publication!.status = status;
    if (status === 'pr_merged' || status === 'pr_closed') run.state.publication!.pr!.state = 'closed';
    run.state.publication!.pr!.merged = status === 'pr_merged';
    const mock = await mockFactory(page, run);
    await page.goto(documentPath);
    const panel = await openRepair(page);
    await expect(panel.getByRole('button', { name: 'Return to development', exact: true })).toHaveCount(0);
    await expect(panel.getByRole('button', { name: 'Return to Analyze', exact: true })).toHaveCount(0);
    await expect(panel.getByRole('combobox', { name: 'Return to', exact: true })).toHaveCount(0);
    await expect(panel).toContainText(status === 'pr_merged' ? 'merged and terminal'
      : status === 'pr_closed' ? 'Reopen it on GitHub yourself' : 'Refresh publication');
    expect(mock.calls).toEqual([]);
    expect(mock.unexpected).toEqual([]);
    expect(mock.errors).toEqual([]);
  });
}

for (const condition of ['unbound', 'active', 'uncommitted', 'incomplete', 'no-pr'] as const) {
  test(`${condition} does not offer the repair form`, async ({ page }) => {
    const run = fixture();
    if (condition === 'unbound') run.state.github = undefined;
    if (condition === 'active') run.active = true;
    if (condition === 'uncommitted') run.state.final_commit = undefined;
    if (condition === 'incomplete') run.state.status = 'awaiting_review';
    if (condition === 'no-pr') run.state.publication!.pr = undefined;
    const mock = await mockFactory(page, run);
    await page.goto(documentPath);
    await expect(page.getByRole('heading', { name: 'Repair one feature', exact: true })).toBeVisible();
    await openCommit(page);
    await expect(page.getByLabel('What needs to change?')).toHaveCount(0);
    expect(mock.calls).toEqual([]);
    expect(mock.unexpected).toEqual([]);
    expect(mock.errors).toEqual([]);
  });
}

for (const status of ['unknown', 'pr_closed'] as const) {
test(`${status} needs explicit refresh observing an open PR before repair`, async ({ page }) => {
  const run = fixture();
  run.state.publication!.status = status;
  if (status === 'pr_closed') run.state.publication!.pr!.state = 'closed';
  // Refresh must also work when the historical PR has no prepared receipt.
  run.state.publication!.proposal = undefined;
  // Simulates a human reopening ON GITHUB, not a factory reopen operation.
  const mock = await mockFactory(page, run, { observeOpenOnRefresh: true });
  await page.goto(documentPath);
  await openCommit(page);
  await expect(page.getByLabel('What needs to change?')).toHaveCount(0);
  await page.getByRole('button', { name: 'Refresh publication', exact: true }).click();
  await expect(page.getByLabel('What needs to change?')).toBeVisible();
  expect(mock.calls).toEqual([{ path: `${runPath}/publication/refresh`, body: {} }]);
  expect(mock.unexpected).toEqual([]);
  expect(mock.errors).toEqual([]);
});
}

test('completed repair requires a fresh exact same-PR update proposal and separate consent', async ({ page }) => {
  const run = fixture();
  run.state.repair = repair();
  run.state.final_commit = finalCommit;
  run.state.publication!.repair_pending = true;
  const mock = await mockFactory(page, run);
  await page.goto(documentPath);
  const panel = (await openCommit(page)).getByRole('region', { name: 'GitHub publication', exact: true });
  const publish = panel.getByRole('button', { name: 'Publish update to existing PR', exact: true });
  await expect(panel).toContainText('historical until a separately authorized update');
  await expect(panel.getByRole('checkbox')).toBeDisabled();
  await expect(publish).toBeDisabled();
  await expect(panel.getByRole('button', { name: 'Publish branch and open PR', exact: true })).toHaveCount(0);
  expect(mock.calls).toEqual([]);
  await panel.getByRole('button', { name: 'Prepare PR update', exact: true }).click();
  const exact = panel.getByRole('group', { name: 'Exact publication proposal' });
  for (const value of [finalCommit, tree, target, branch, previousCommit, repair().id, '#17']) {
    await expect(exact).toContainText(value);
  }
  const consent = panel.getByRole('checkbox', { name: /same repository fixture-owner\/product/ });
  await expect(consent).toBeEnabled();
  await expect(panel).toContainText('does not create, reopen, or merge a PR');
  await expect(publish).toBeDisabled();
  await consent.check();
  await publish.click();
  await expect(panel).toContainText('Pull request observed open');
  await expect(publish).toHaveCount(0);
  await expect(panel).not.toContainText('does not match the bound feature and local commit');
  await expect(panel.getByRole('button', { name: 'Prepare PR update', exact: true })).toHaveCount(0);
  await expect(page).toHaveURL(new RegExp(`${documentPath}$`));
  expect(mock.calls).toEqual([
    { path: `${runPath}/publication/prepare`, body: {} },
    { path: `${runPath}/publication/publish`, body: { authorization_id: updateProposal().id } },
  ]);
  expect(mock.unexpected).toEqual([]);
  expect(mock.errors).toEqual([]);
});

for (const mismatch of ['create', 'repair-id', 'pr-number', 'expected-head', 'repair-head', 'commit'] as const) {
  test(`repair rejects a prepared proposal with mismatched ${mismatch}`, async ({ page }) => {
    const run = fixture();
    run.state.repair = repair();
    run.state.final_commit = finalCommit;
    const prepared = updateProposal();
    if (mismatch === 'create') prepared.operation = 'create';
    if (mismatch === 'repair-id') prepared.repair_id = 'old-round';
    if (mismatch === 'pr-number') prepared.pr_number = 18;
    if (mismatch === 'expected-head') prepared.expected_head = '0'.repeat(40);
    if (mismatch === 'repair-head') run.state.repair.expected_head = '0'.repeat(40);
    if (mismatch === 'commit') prepared.commit = previousCommit;
    run.state.publication = { ...run.state.publication!, status: 'prepared', proposal: prepared };
    const mock = await mockFactory(page, run);
    await page.goto(documentPath);
    const panel = (await openCommit(page)).getByRole('region', { name: 'GitHub publication', exact: true });
    await expect(panel.getByRole('checkbox')).toBeDisabled();
    await expect(panel.getByRole('button', { name: 'Publish update to existing PR', exact: true })).toBeDisabled();
    await expect(panel).toContainText('does not match the bound feature and local commit');
    expect(mock.calls).toEqual([]);
    expect(mock.unexpected).toEqual([]);
    expect(mock.errors).toEqual([]);
  });
}

for (const status of ['pr_open', 'prepared', 'blocked'] as const) {
  test(`completed unpublished repair can explicitly return from ${status} with a different published head`, async ({ page }) => {
    const run = fixture();
    run.state.repair = { ...repair(), previous_commit: '8'.repeat(40) };
    run.state.final_commit = finalCommit;
    run.state.publication!.status = status;
    run.state.publication!.repair_pending = true;
    if (status === 'blocked') {
      run.state.publication!.stale = true;
      run.state.publication!.error = 'Target main changed; return to development.';
    }
    const mock = await mockFactory(page, run);
    await page.goto(documentPath);
    const panel = await openRepair(page);
    await expect(panel).toContainText('Expected published PR head');
    await expect(panel).toContainText(previousCommit);
    await panel.getByLabel('What needs to change?').fill('Reconcile the new target drift.');
    await panel.getByRole('checkbox').check();
    await panel.getByRole('button', { name: 'Return to development', exact: true }).click();
    await expect(panel.getByLabel('What needs to change?')).toHaveCount(0);
    expect(mock.calls).toEqual([{ path: `${runPath}/repair`, body: {
      text: 'Reconcile the new target drift.', return_to: 'develop', expected_commit: finalCommit, expected_pr_number: '17',
    } }]);
    expect(mock.unexpected).toEqual([]);
    expect(mock.errors).toEqual([]);
  });
}

function readyForReview(run: RunResponse) {
  run.state.status = 'awaiting_review';
  run.state.final_commit = undefined;
  run.view.run.status = 'awaiting_review';
  run.view.run.finalCommit = '';
  run.view.review.readiness = 'ready';
  run.view.review.approvalAllowed = true;
  run.allowed_actions = ['approve'];
}

for (const withRepair of [false, true]) {
  test(`review approval ${withRepair ? 'includes the captured repair ID' : 'omits repair ID for an original run'}`, async ({ page }) => {
    const run = fixture();
    readyForReview(run);
    if (withRepair) run.state.repair = repair();
    const mock = await mockFactory(page, run);
    await page.goto(documentPath);
    await page.getByTestId('primary-action').click();
    await page.getByTestId('review-approve').click();
    await expect(page.getByTestId('review-modal')).toHaveCount(0);
    expect(mock.calls).toEqual([{ path: `${runPath}/actions`, body: {
      action: 'approve', candidate_tree: tree, ...(withRepair ? { repair_id: repair().id } : {}),
    } }]);
    expect(mock.unexpected).toEqual([]);
    expect(mock.errors).toEqual([]);
  });
}

for (const action of ['answer', 'resume'] as const) {
  test(`${action} in its stage modal includes the captured repair identity`, async ({ page }) => {
    const run = fixture();
    run.state.repair = repair();
    run.state.status = action === 'answer' ? 'needs_context' : 'blocked';
    run.state.final_commit = undefined;
    run.allowed_actions = [action];
    const mock = await mockFactory(page, run);
    await page.goto(documentPath);
    await page.getByTestId('primary-action').click();
    const dialog = page.getByTestId('stage-modal');
    await expect(dialog).toBeVisible();
    if (action === 'answer') await dialog.getByLabel('Your answer', { exact: true }).fill('Human clarification.');
    await dialog.getByRole('button', { name: action === 'answer' ? 'Save answer and continue' : 'Retry from saved state', exact: true }).click();
    await expect.poll(() => mock.calls.length).toBe(1);
    expect(mock.calls).toEqual([{ path: `${runPath}/actions`, body: {
      action, repair_id: repair().id, ...(action === 'answer' ? { text: 'Human clarification.' } : {}),
    } }]);
    expect(mock.unexpected).toEqual([]);
    expect(mock.errors).toEqual([]);
  });
}

for (const originalReview of [false, true]) {
  test(`an ${originalReview ? 'original' : 'earlier repair'} review cannot approve a new round with an identical tree`, async ({ page }) => {
    const run = fixture();
    readyForReview(run);
    if (!originalReview) run.state.repair = repair();
    const mock = await mockFactory(page, run);
    await page.goto(documentPath);
    await page.getByTestId('primary-action').click();
    await expect(page.getByTestId('review-approve')).toBeEnabled();
    // All review evidence and candidate bytes stay identical; only the round changes.
    run.state.repair = { ...repair(), id: 'repair-2', number: 2 };
    await expect(page.getByTestId('review-modal')).toContainText('different development round', { timeout: 10000 });
    await expect(page.getByTestId('review-approve')).toBeDisabled();
    expect(mock.calls).toEqual([]);
    await page.getByRole('button', { name: 'Close review', exact: true }).click();
    await page.getByTestId('primary-action').click();
    await page.getByTestId('review-approve').click();
    await expect(page.getByTestId('review-modal')).toHaveCount(0);
    expect(mock.calls).toEqual([{ path: `${runPath}/actions`, body: {
      action: 'approve', candidate_tree: tree, repair_id: 'repair-2',
    } }]);
    expect(mock.unexpected).toEqual([]);
    expect(mock.errors).toEqual([]);
  });
}
