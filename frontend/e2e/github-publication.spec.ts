import { expect, test, type Page } from '@playwright/test';
import type { Publication, RunResponse } from '../src/types';

// All API and fixture document routes are mocked. Only the real root SPA shell
// and its assets are loaded; no demo, repository, commit, or GitHub is created.
const runId = 'a'.repeat(12);
const runPath = `/api/projects/fixture/runs/${runId}`;
const documentPath = `/projects/fixture/runs/${runId}`;
const proposal: NonNullable<Publication['proposal']> = {
  id: 'e'.repeat(32), repository: 'fixture-owner/product', repository_id: 123,
  target_branch: 'main', target_sha: 'b'.repeat(40), branch: `factory/${runId}`,
  commit: 'c'.repeat(40), candidate_tree: 'd'.repeat(40), created_at: '2026-11-02T12:00:00Z',
};
const prepared = (): Publication => ({ status: 'prepared', proposal: { ...proposal } });
const openPR = (): Publication => ({
  status: 'pr_open', proposal: { ...proposal }, observed_at: '2026-11-02T12:01:00Z',
  pr: { number: 17, url: 'https://github.com/fixture-owner/product/pull/17', head_sha: proposal.commit,
    base_sha: proposal.target_sha, state: 'open', merged: false, mergeable: null },
});

test('setup binds an existing GitHub repository with no token entry or baseline initialization', async ({ page }) => {
  const run = fixture();
  const mock = await mockFactory(page, run);
  await page.route('**/api/bootstrap', route => route.fulfill({ json: {
    version: 'fixture', profiles: [{ id: 'python', label: 'Python' }], default_profile: 'python',
    providers: [{ id: 'copilot', label: 'GitHub Copilot', description: 'Model access' }, { id: 'codex', label: 'Codex', description: 'Model access' }],
    default_provider: 'copilot', demo_task: '',
  } }));
  let submitted: unknown;
  await page.route(url => url.pathname === '/api/projects', route => {
    submitted = route.request().postDataJSON();
    return route.fulfill({ status: 201, json: { url: '/projects/fixture' } });
  });
  await page.goto('/projects/new');
  await expect(page.getByRole('heading', { name: 'Bind an existing GitHub repository.' })).toBeVisible();
  await page.getByLabel('Local project name').fill('fixture');
  await page.getByLabel('Existing GitHub repository').fill('fixture-owner/product');
  await page.getByLabel('Copilot model', { exact: true }).fill('old-model');
  await page.getByLabel('Model provider').selectOption('codex');
  await expect(page.getByLabel('Codex model', { exact: true })).toHaveValue('');
  await page.getByLabel('Project specification').fill('One bounded specification');
  await expect(page.locator('input[type=password]')).toHaveCount(0);
  await page.getByRole('button', { name: 'Bind repository', exact: true }).click();
  await expect(page).toHaveURL(/\/projects\/fixture$/);
  expect(submitted).toEqual({ slug: 'fixture', github_repository: 'fixture-owner/product', spec: 'One bounded specification', profile: 'python', provider: 'codex', model: '' });
  expect(mock.unexpected).toEqual([]);
  expect(mock.calls).toEqual([]);
});

function fixture(publication?: Publication): RunResponse {
  return {
    active: false, error: null, allowed_actions: [],
    state: {
      run_id: runId, task: 'One GitHub feature', status: 'completed', branch: proposal.branch,
      final_commit: proposal.commit, candidate_tree: proposal.candidate_tree, publication,
      github: { provider: 'github', repository: proposal.repository, repository_id: proposal.repository_id,
        url: 'https://github.com/fixture-owner/product', target_branch: 'main', verified_target: proposal.target_sha },
    },
    view: {
      schemaVersion: 1,
      run: { id: runId, project: 'fixture', title: 'One GitHub feature', cycle: 'Feature delivery', profile: 'Python',
        provider: 'Mock provider', branch: proposal.branch, candidate: proposal.candidate_tree, iteration: 1,
        roundAttempt: 1, maxAttempts: 3, status: 'completed', elapsed: '', createdAt: '', updatedAt: '',
        finalCommit: proposal.commit, integrated: false },
      activeStep: null, activeEdge: null, activity: [], activityTruncated: false,
      steps: (['analyze', 'develop', 'evaluate', 'agent_review', 'human_review', 'commit'] as const).map(id => ({
        id, title: id, purpose: 'Recorded step', role: 'Workflow service', status: 'completed',
        statusLabel: 'Completed', duration: '', tools: [], highlights: [], evidence: [], attempts: [],
        summary: 'Recorded result', outputs: [],
      })),
      review: { readiness: 'approved', title: 'Review', summary: '', decisionReason: '', approvalAllowed: false,
        problem: { request: 'One GitHub feature', analysis: '' }, changes: [], acceptance: [], files: [], diff: '',
        diffTruncated: false, checks: [], findings: [], history: [], limits: [], diagram: null, approvalRecord: null },
    },
  };
}

async function openPublication(page: Page) {
  await page.getByTestId('node-commit').click();
  const dialog = page.getByTestId('stage-modal');
  await expect(dialog).toBeVisible();
  await dialog.getByRole('tab', { name: 'Publication & repair', exact: true }).click();
  return dialog.getByRole('region', { name: 'GitHub publication', exact: true });
}

async function closeCommit(page: Page) {
  await page.getByTestId('close-stage-dialog').click();
  await expect(page.getByTestId('stage-modal')).not.toBeVisible();
}

async function mockFactory(page: Page, run: RunResponse, failPublish = false, holdPublish?: Promise<void>) {
  const calls: Array<{ path: string; body: unknown }> = [];
  const unexpected: string[] = [];
  const errors: string[] = [];
  let reads = 0;
  page.on('pageerror', error => errors.push(error.message));
  const shell = await page.request.get('/');
  expect(shell.ok()).toBeTruthy();
  await page.route(url => url.pathname.startsWith('/projects/fixture'), route => route.fulfill({ response: shell }));
  await page.route('**/api/**', async route => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (request.method() === 'GET') {
      if (path === '/api/bootstrap') return route.fulfill({ json: { version: 'fixture', profiles: [], providers: [],
        default_profile: 'python', default_provider: 'copilot', demo_task: '' } });
      if (path === runPath) { reads++; return route.fulfill({ json: run }); }
      if (path === '/api/projects/fixture') return route.fulfill({ json: {
        project: { slug: 'fixture', path: 'fixture', config: { profile: 'python' }, github: run.state.github }, runs: [run.state],
      } });
    }
    if (request.method() === 'POST') {
      calls.push({ path, body: request.postDataJSON() });
      if (path === `${runPath}/publication/prepare`) {
        run.state.publication = prepared();
        return route.fulfill({ json: { publication: run.state.publication } });
      }
      if (path === `${runPath}/publication/publish`) {
        if (holdPublish) await holdPublish;
        if (failPublish) return route.fulfill({ status: 409, json: { detail: 'Publication outcome uncertain; refresh required.' } });
        run.state.publication = openPR();
        return route.fulfill({ json: { publication: run.state.publication } });
      }
      if (path === `${runPath}/publication/refresh`) return route.fulfill({ json: { publication: run.state.publication } });
    }
    unexpected.push(`${request.method()} ${path}`);
    return route.abort();
  });
  return { calls, unexpected, errors, reads: () => reads };
}

test('publication requires separate explicit authorization of the exact proposal', async ({ page }) => {
  const mock = await mockFactory(page, fixture());
  await page.goto(documentPath);
  const panel = await openPublication(page);
  const publish = panel.getByRole('button', { name: 'Publish branch and open PR', exact: true });
  const authorize = panel.getByRole('checkbox');
  await expect(panel).toContainText('Not prepared for publication');
  await expect(publish).toBeDisabled();
  await expect(authorize).toBeDisabled();
  expect(mock.calls).toEqual([]);
  await panel.getByRole('button', { name: 'Prepare publication', exact: true }).click();
  await expect(authorize).toBeEnabled();
  const exact = panel.getByLabel('Exact publication proposal');
  for (const value of Object.values(proposal)) await expect(exact).toContainText(String(value));
  await expect(publish).toBeDisabled();
  expect(mock.calls).toEqual([{ path: `${runPath}/publication/prepare`, body: {} }]);
  expect(mock.reads()).toBe(2);
  await authorize.check();
  expect(mock.calls).toHaveLength(1);
  await publish.click();
  await expect(panel).toContainText('Pull request observed open');
  expect(mock.calls).toEqual([
    { path: `${runPath}/publication/prepare`, body: {} },
    { path: `${runPath}/publication/publish`, body: { authorization_id: proposal.id } },
  ]);
  expect(mock.reads()).toBe(3);
  await expect(panel.getByRole('link', { name: 'View pull request #17 on GitHub' })).toHaveAttribute('href', openPR().pr!.url);
  await expect(panel).toContainText('2026-11-02T12:01:00Z');
  await expect(panel).toContainText('Mergeability was unknown');
  await expect(panel.getByRole('button', { name: /merge|return to development/i })).toHaveCount(0);
  await page.reload();
  await openPublication(page);
  await expect(panel).toContainText('Pull request observed open');
  expect(mock.calls).toHaveLength(2);
  expect(mock.unexpected).toEqual([]);
  expect(mock.errors).toEqual([]);
});

test('failed publication requires read-only reconciliation and fresh consent, with no automatic retry', async ({ page }) => {
  const mock = await mockFactory(page, fixture(prepared()), true);
  await page.goto(documentPath);
  const panel = await openPublication(page);
  const authorize = panel.getByRole('checkbox');
  const publish = panel.getByRole('button', { name: 'Publish branch and open PR', exact: true });
  await authorize.check();
  await publish.click();
  await expect(panel.getByRole('alert')).toContainText('Publication outcome uncertain');
  await expect(authorize).not.toBeChecked();
  await expect(authorize).toBeDisabled();
  await expect(publish).toBeDisabled();
  await expect(panel.getByRole('button', { name: 'Prepare publication', exact: true })).toBeDisabled();
  expect(mock.calls).toHaveLength(1);
  await closeCommit(page);
  await openPublication(page);
  await expect(panel.getByRole('alert')).toContainText('Publication outcome uncertain');
  await expect(authorize).not.toBeChecked();
  await expect(authorize).toBeDisabled();
  await expect(publish).toBeDisabled();
  await expect(panel.getByRole('button', { name: 'Prepare publication', exact: true })).toBeDisabled();
  expect(mock.calls).toHaveLength(1);
  // A full run reload alone must not unlock an uncertain write.
  await page.getByTestId('stage-modal').getByRole('button', { name: 'Refresh run', exact: true }).click();
  await expect(authorize).toBeDisabled();
  await panel.getByRole('button', { name: 'Refresh publication', exact: true }).click();
  await expect(authorize).toBeEnabled();
  await expect(authorize).not.toBeChecked();
  await expect(publish).toBeDisabled();
  expect(mock.calls).toEqual([
    { path: `${runPath}/publication/publish`, body: { authorization_id: proposal.id } },
    { path: `${runPath}/publication/refresh`, body: {} },
  ]);
  expect(mock.reads()).toBe(3);
  expect(mock.unexpected).toEqual([]);
  expect(mock.errors).toEqual([]);
});

test('closing Commit clears publication consent without changing the exact proposal or publishing', async ({ page }) => {
  const mock = await mockFactory(page, fixture(prepared()));
  await page.goto(documentPath);
  const panel = await openPublication(page);
  const authorize = panel.getByRole('checkbox');
  const publish = panel.getByRole('button', { name: 'Publish branch and open PR', exact: true });
  await authorize.check();
  await expect(publish).toBeEnabled();
  await closeCommit(page);
  await openPublication(page);
  await expect(authorize).not.toBeChecked();
  await expect(publish).toBeDisabled();
  for (const value of Object.values(proposal)) {
    await expect(panel.getByLabel('Exact publication proposal')).toContainText(String(value));
  }
  expect(mock.calls).toEqual([]);
  expect(mock.reads()).toBe(1);
  expect(mock.unexpected).toEqual([]);
  expect(mock.errors).toEqual([]);
});

test('pending publication prevents dismissal and reopening after settlement never repeats the write', async ({ page }) => {
  let release!: () => void;
  const holdPublish = new Promise<void>(resolve => { release = resolve; });
  const mock = await mockFactory(page, fixture(prepared()), false, holdPublish);
  await page.goto(documentPath);
  const panel = await openPublication(page);
  const dialog = page.getByTestId('stage-modal');
  try {
    await panel.getByRole('checkbox').check();
    await panel.getByRole('button', { name: 'Publish branch and open PR', exact: true }).click();
    await expect.poll(() => mock.calls.length).toBe(1);
    await expect(panel).toHaveAttribute('aria-busy', 'true');
    await expect(panel.getByRole('button', { name: 'Publishing…', exact: true })).toBeDisabled();
    await expect(page.getByTestId('close-stage-dialog')).toBeDisabled();
    await expect(dialog.getByRole('button', { name: 'Return to run', exact: true })).toBeDisabled();
    await expect(dialog.getByRole('button', { name: 'Refresh run', exact: true })).toBeDisabled();
    await page.keyboard.press('Escape');
    await expect(dialog).toBeVisible();
    await dialog.getByRole('tab', { name: 'Publication history', exact: true }).click();
    await dialog.getByRole('tab', { name: 'Publication & repair', exact: true }).click();
    await expect(panel).toHaveAttribute('aria-busy', 'true');
    await expect(panel.getByRole('checkbox')).toBeDisabled();
    expect(mock.calls).toEqual([{ path: `${runPath}/publication/publish`, body: { authorization_id: proposal.id } }]);
  } finally { release(); }
  await expect(panel).toContainText('Pull request observed open');
  await closeCommit(page);
  await openPublication(page);
  await expect(panel).toContainText('Pull request observed open');
  await expect(panel.getByRole('button', { name: 'Publish branch and open PR', exact: true })).toHaveCount(0);
  expect(mock.calls).toEqual([{ path: `${runPath}/publication/publish`, body: { authorization_id: proposal.id } }]);
  expect(mock.reads()).toBe(2);
  expect(mock.unexpected).toEqual([]);
  expect(mock.errors).toEqual([]);
});

test('every new run snapshot invalidates consent, including an unchanged proposal ID', async ({ page }) => {
  const run = fixture(prepared());
  const mock = await mockFactory(page, run);
  await page.goto(documentPath);
  const panel = await openPublication(page);
  const authorize = panel.getByRole('checkbox');
  await authorize.check();
  await page.getByTestId('stage-modal').getByRole('button', { name: 'Refresh run', exact: true }).click();
  await expect(authorize).not.toBeChecked();
  await authorize.check();
  run.state.publication = { ...prepared(), proposal: { ...proposal, id: 'f'.repeat(32) } };
  await page.getByTestId('stage-modal').getByRole('button', { name: 'Refresh run', exact: true }).click();
  await expect(panel.getByLabel('Exact publication proposal')).toContainText('f'.repeat(32));
  await expect(authorize).not.toBeChecked();
  await expect(panel.getByRole('button', { name: 'Publish branch and open PR', exact: true })).toBeDisabled();
  expect(mock.calls).toEqual([]);
  expect(mock.unexpected).toEqual([]);
  expect(mock.errors).toEqual([]);
});

for (const status of ['unknown', 'publishing'] as const) {
  test(`${status} offers only remote read-only refresh, never publish`, async ({ page }) => {
    const mock = await mockFactory(page, fixture({ ...prepared(), status }));
    await page.goto(documentPath);
    const panel = await openPublication(page);
    await expect(panel.getByRole('button', { name: /publish branch|prepare publication/i })).toHaveCount(0);
    await expect(panel.getByRole('checkbox')).toBeDisabled();
    expect(mock.calls).toEqual([]);
    await panel.getByRole('button', { name: 'Refresh publication', exact: true }).click();
    await expect(panel).toHaveAttribute('aria-busy', 'false');
    expect(mock.calls).toEqual([{ path: `${runPath}/publication/refresh`, body: {} }]);
    expect(mock.reads()).toBe(2);
    expect(mock.unexpected).toEqual([]);
    expect(mock.errors).toEqual([]);
  });
}

for (const status of ['pr_closed', 'pr_merged'] as const) {
  test(`${status} remains a distinct historical observation and does not offer more writes`, async ({ page }) => {
    const publication = openPR();
    publication.status = status;
    publication.pr!.state = 'closed';
    publication.pr!.merged = status === 'pr_merged';
    const mock = await mockFactory(page, fixture(publication));
    await page.goto(documentPath);
    const panel = await openPublication(page);
    await expect(panel).toContainText(status === 'pr_closed' ? 'Pull request observed closed without merge' : 'Pull request observed merged');
    if (status === 'pr_closed') await expect(panel).toContainText('No factory reopen or replacement action is available');
    await expect(panel.getByRole('button')).toHaveCount(1);
    await expect(panel).toContainText('as of');
    expect(mock.calls).toEqual([]);
    expect(mock.unexpected).toEqual([]);
    expect(mock.errors).toEqual([]);
  });
}

for (const url of [
  'javascript:alert(1)', 'https://github.com.evil.example/fixture-owner/product/pull/17',
  'https://github.com/other/product/pull/17', 'https://github.com/fixture-owner/product/pull/not-a-number',
  'https://github.com/fixture-owner/product/pull/18',
]) {
  test(`does not link an untrusted PR URL: ${url}`, async ({ page }) => {
    const publication = openPR();
    publication.pr!.url = url;
    const mock = await mockFactory(page, fixture(publication));
    await page.goto(documentPath);
    const panel = await openPublication(page);
    await expect(panel).toContainText('PR link unavailable');
    await expect(panel.getByRole('link')).toHaveCount(0);
    expect(mock.calls).toEqual([]);
    expect(mock.unexpected).toEqual([]);
    expect(mock.errors).toEqual([]);
  });
}

test('pending features warn and link without blocking new bound work; unbound legacy work cannot start', async ({ page }) => {
  const run = fixture(prepared());
  const mock = await mockFactory(page, run);
  await page.goto('/projects/fixture');
  const warning = page.getByRole('region', { name: 'Features not observed merged', exact: true });
  await expect(warning.getByRole('link', { name: 'One GitHub feature' })).toHaveAttribute('href', documentPath);
  await expect(page.getByRole('button', { name: 'Start with Copilot' })).toBeEnabled();
  await expect(page.getByText('New work starts from verified remote main', { exact: false })).toBeVisible();
  run.state.github = undefined;
  await page.reload();
  await expect(page.getByText('GitHub setup / binding unavailable.', { exact: true })).toBeVisible();
  await expect(page.getByRole('button', { name: 'Start with Copilot' })).toBeDisabled();
  await expect(warning.getByRole('link', { name: 'One GitHub feature' })).toBeVisible();
  expect(mock.calls).toEqual([]);
  expect(mock.unexpected).toEqual([]);
  expect(mock.errors).toEqual([]);
});

for (const condition of ['active', 'unbound', 'uncommitted', 'incomplete'] as const) {
  test(`publication is unavailable for ${condition} runs`, async ({ page }) => {
    const run = fixture(prepared());
    if (condition === 'active') run.active = true;
    if (condition === 'unbound') run.state.github = undefined;
    if (condition === 'uncommitted') run.state.final_commit = undefined;
    if (condition === 'incomplete') run.state.status = 'awaiting_review';
    const mock = await mockFactory(page, run);
    await page.goto(documentPath);
    await expect(page.getByRole('heading', { name: 'One GitHub feature', exact: true })).toBeVisible();
    await openPublication(page);
    await expect(page.getByRole('region', { name: 'GitHub publication', exact: true })).toHaveCount(0);
    expect(mock.calls).toEqual([]);
    expect(mock.unexpected).toEqual([]);
    expect(mock.errors).toEqual([]);
  });
}
