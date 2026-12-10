import { expect, test, type Page } from '@playwright/test';
import type { RunResponse } from '../src/types';

// Real UI with intercepted DTOs only: no provider, repository or host writes.
const runId = '6'.repeat(12);
const documentPath = `/projects/workspace-fixture/runs/${runId}`;
const apiPath = `/api${documentPath}`;
const ids = ['analyze', 'develop', 'evaluate', 'agent_review', 'human_review', 'commit'] as const;
const titles = ['Analyze', 'Develop', 'Evaluate', 'Agent review', 'Human review', 'Commit'];

function fixture(clarification = false): RunResponse {
  const status = clarification ? 'awaiting_clarification' : 'developing';
  return {
    active: !clarification, error: null, allowed_actions: clarification ? ['answer', 'reject'] : [],
    state: {
      run_id: runId, status, task: 'Integrate recorded workspace evidence', branch: `factory/${runId}`,
      interrupts: clarification ? [{ kind: 'clarification', questions: ['How should mixed case be handled?'] }] : [],
      plan: { summary: 'Retain the requested behavior.', acceptance_criteria: ['Preserve input case'], plan: ['Inspect the normalizer'], questions: clarification ? ['How should mixed case be handled?'] : [] },
    },
    view: {
      schemaVersion: 1,
      run: { id: runId, project: 'workspace-fixture', title: 'Integrate recorded workspace evidence', cycle: 'Feature delivery', profile: 'Python', provider: 'Fixture provider', branch: `factory/${runId}`, candidate: '', iteration: 1, roundAttempt: 1, maxAttempts: 3, status, elapsed: '', createdAt: '', updatedAt: '', finalCommit: '', integrated: false },
      activeStep: clarification ? 'analyze' : 'develop', activeEdge: null, activity: [], activityTruncated: false,
      steps: ids.map((id, index) => ({
        id, title: titles[index], purpose: `Inspect ${titles[index]}`, role: 'Workflow service',
        status: clarification ? index === 0 ? 'waiting' : 'pending' : index === 0 ? 'completed' : index === 1 ? 'running' : 'pending',
        statusLabel: clarification ? index === 0 ? 'Waiting for input' : 'Pending' : index === 0 ? 'Completed' : index === 1 ? 'Running' : 'Pending',
        summary: `Recorded ${titles[index]} context`, duration: '', tools: [], highlights: [], evidence: [], attempts: [], outputs: [],
      })),
      review: { readiness: 'pending', title: 'Review', summary: 'No completed candidate.', decisionReason: '', approvalAllowed: false, problem: { request: 'Integrate recorded workspace evidence', analysis: 'Retain the requested behavior.' }, changes: [], acceptance: [], files: [], diff: '', diffTruncated: false, checks: [], findings: [], history: [], limits: [], diagram: null, approvalRecord: null },
    },
  };
}

async function mockFactory(page: Page, run: RunResponse, failAnswer = false) {
  const shell = await page.request.get('/');
  expect(shell.ok()).toBeTruthy();
  const posts: unknown[] = [];
  const errors: string[] = [];
  const unexpected: string[] = [];
  page.on('pageerror', error => errors.push(error.message));
  await page.route(url => url.pathname === documentPath, route => route.fulfill({ response: shell }));
  await page.route('**/api/**', route => {
    const request = route.request(); const path = new URL(request.url()).pathname;
    if (request.method() === 'GET' && path === '/api/bootstrap') return route.fulfill({ json: { version: 'fixture', profiles: [], providers: [], default_profile: 'python', default_provider: 'copilot', demo_task: '' } });
    if (request.method() === 'GET' && path === apiPath) return route.fulfill({ json: run });
    if (request.method() === 'POST' && path === `${apiPath}/actions`) {
      posts.push(request.postDataJSON());
      if (failAnswer) return route.fulfill({ status: 409, json: { detail: 'Uncertain answer response; refresh before retrying.' } });
      run.allowed_actions = [];
      run.active = true; run.state.status = 'analyzing'; run.view.run.status = 'analyzing';
      return route.fulfill({ json: { run_id: runId, url: documentPath } });
    }
    unexpected.push(`${request.method()} ${path}`); return route.abort();
  });
  return { posts, errors, unexpected };
}

test('canvas stays central and each stage opens its own read-only detail without side effects', async ({ page }) => {
  const mock = await mockFactory(page, fixture());
  await page.goto(documentPath);
  await expect(page.locator('[data-node]')).toHaveCount(6);
  await expect(page.getByTestId('step-inspector')).not.toBeVisible();
  await expect(page.getByRole('region', { name: 'GitHub publication', exact: true })).not.toBeVisible();
  const tabSets: string[] = [];
  for (const id of ids) {
    const opener = page.getByTestId(`node-${id}`);
    await opener.click();
    const modal = page.locator('dialog[open]');
    await expect(modal).toHaveCount(1);
    await expect(modal).toHaveClass(/fr-modal/);
    const tabs = modal.getByRole('tab');
    tabSets.push((await tabs.allTextContents()).join('|'));
    for (const approve of await modal.getByRole('button', { name: /Approve candidate|Approve this version/, exact: true }).all()) await expect(approve).toBeDisabled();
    await page.keyboard.press('Escape');
    await expect(page.locator('dialog[open]')).toHaveCount(0);
    await expect(opener).toBeFocused();
  }
  expect(new Set(tabSets).size).toBeGreaterThanOrEqual(5);
  await page.getByTestId('diagnostics-action').click();
  await expect(page.locator('dialog[open]')).toHaveCount(1);
  await expect(page.getByTestId('step-inspector')).toBeVisible();
  expect(mock.posts).toEqual([]);
  expect(mock.unexpected).toEqual([]);
  expect(mock.errors).toEqual([]);
});

test('clarification is contextual and its draft survives closing without submitting', async ({ page }) => {
  const run = fixture(true);
  const mock = await mockFactory(page, run);
  await page.goto(documentPath);
  await expect(page.getByLabel('Your answer', { exact: true })).not.toBeVisible();
  await page.getByTestId('primary-action').click();
  const modal = page.locator('dialog[open]');
  await expect(modal).toContainText('How should mixed case be handled?');
  const note = 'Preserve case <img src=x onerror="window.injected=true">';
  await modal.getByLabel('Your answer', { exact: true }).fill(note);
  await page.keyboard.press('Escape');
  expect(mock.posts).toEqual([]);
  await page.getByTestId('primary-action').click();
  await expect(modal.getByLabel('Your answer', { exact: true })).toHaveValue(note);
  await modal.getByRole('button', { name: 'Save answer and continue', exact: true }).click();
  await expect.poll(() => mock.posts.length).toBe(1);
  expect(mock.posts[0]).toEqual({ action: 'answer', text: note });
  expect(await page.evaluate(() => (window as Window & { injected?: boolean }).injected)).toBeUndefined();
  expect(mock.unexpected).toEqual([]);
  expect(mock.errors).toEqual([]);
});

test('uncertain clarification response cannot be retried by closing and reopening', async ({ page }) => {
  const mock = await mockFactory(page, fixture(true), true);
  await page.goto(documentPath);
  await page.getByTestId('primary-action').click();
  let modal = page.locator('dialog[open]');
  await modal.getByLabel('Your answer', { exact: true }).fill('Preserve case with regression coverage.');
  await modal.getByRole('button', { name: 'Save answer and continue', exact: true }).click();
  await expect(modal).toContainText('Uncertain answer response');
  await page.keyboard.press('Escape');
  await page.getByTestId('node-analyze').click();
  modal = page.locator('dialog[open]');
  await expect(modal.getByLabel('Your answer', { exact: true })).toHaveValue('Preserve case with regression coverage.');
  await expect(modal.getByRole('button', { name: 'Save answer and continue', exact: true })).toBeDisabled();
  expect(mock.posts).toHaveLength(1);
  await modal.getByRole('button', { name: 'Refresh run', exact: true }).click();
  await expect(modal.getByRole('button', { name: 'Save answer and continue', exact: true })).toBeEnabled();
  expect(mock.posts).toHaveLength(1);
  expect(mock.unexpected).toEqual([]);
  expect(mock.errors).toEqual([]);
});

test('a changed clarification question does not inherit the previous question draft', async ({ page }) => {
  const run = fixture(true);
  const mock = await mockFactory(page, run);
  await page.goto(documentPath);
  await page.getByTestId('primary-action').click();
  const modal = page.locator('dialog[open]');
  await modal.getByLabel('Your answer', { exact: true }).fill('Answer meant for the old question only.');
  run.state.interrupts = [{ kind: 'clarification', questions: ['How should empty input be handled?'] }];
  run.state.plan!.questions = ['How should empty input be handled?'];
  await modal.getByRole('button', { name: 'Refresh run', exact: true }).click();
  await expect(modal).toContainText('This stage context is no longer current.');
  await expect(modal.getByRole('button', { name: 'Save answer and continue', exact: true })).toBeDisabled();
  await expect(modal.getByLabel('Your answer', { exact: true })).toHaveValue('Answer meant for the old question only.');
  await page.keyboard.press('Escape');
  await page.getByTestId('primary-action').click();
  await expect(modal).toContainText('How should empty input be handled?');
  await expect(modal.getByLabel('Your answer', { exact: true })).toHaveValue('');
  await modal.getByText('Retained answer drafts', { exact: true }).click();
  await expect(modal.getByText('Answer meant for the old question only.', { exact: true })).toBeVisible();
  await expect(modal.getByText('How should mixed case be handled?', { exact: true })).toBeVisible();
  expect(mock.posts).toEqual([]);
  expect(mock.errors).toEqual([]);
});

test('recovery and stop remain reachable from the contextual action without automatic submission', async ({ page }) => {
  const run = fixture();
  run.active = false; run.state.status = 'failed'; run.view.run.status = 'failed';
  run.allowed_actions = ['resume', 'reject'];
  run.view.steps[1].status = 'failed';
  const mock = await mockFactory(page, run);
  await page.goto(documentPath);
  await page.getByTestId('primary-action').click();
  const modal = page.locator('dialog[open]');
  await expect(modal.getByRole('button', { name: 'Retry from saved state', exact: true })).toBeVisible();
  await expect(modal.getByRole('button', { name: 'Stop this work item', exact: true })).toBeVisible();
  expect(mock.posts).toEqual([]);
  await modal.getByRole('button', { name: 'Retry from saved state', exact: true }).click();
  await expect.poll(() => mock.posts.length).toBe(1);
  expect(mock.posts).toEqual([{ action: 'resume' }]);
  expect(mock.unexpected).toEqual([]);
  expect(mock.errors).toEqual([]);
});

test('stage dialogs support keyboard tabs, contained focus and mobile scrolling', async ({ page }) => {
  const run = fixture();
  run.view.run.title = 'A long recorded work request '.repeat(300);
  const mock = await mockFactory(page, run);
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto(documentPath);
  const opener = page.getByTestId('node-evaluate');
  await opener.click();
  const modal = page.locator('dialog[open]');
  const tabs = modal.getByRole('tab');
  await tabs.first().focus();
  await page.keyboard.press('End');
  await expect(tabs.last()).toHaveAttribute('aria-selected', 'true');
  await page.keyboard.press('Home');
  await expect(tabs.first()).toHaveAttribute('aria-selected', 'true');
  for (let i = 0; i < 12; i++) {
    await page.keyboard.press('Tab');
    expect(await modal.evaluate(element => element.contains(document.activeElement))).toBe(true);
  }
  expect(await modal.evaluate(element => element.scrollWidth <= element.clientWidth + 1)).toBe(true);
  const footer = await modal.locator('.fr-footer').boundingBox();
  expect(footer).not.toBeNull();
  expect(footer!.y).toBeGreaterThanOrEqual(0);
  expect(footer!.y + footer!.height).toBeLessThanOrEqual(845);
  await page.keyboard.press('Escape');
  await expect(opener).toBeFocused();
  await page.getByTestId('jump-stage').focus();
  await page.getByTestId('jump-stage').selectOption('analyze');
  await expect(page.locator('dialog[open]').getByRole('tab', { name: 'Questions & answers', exact: true })).toBeVisible();
  await page.keyboard.press('Escape');
  await expect(page.getByTestId('jump-stage')).toBeFocused();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
  expect(mock.posts).toEqual([]);
  expect(mock.errors).toEqual([]);
});

for (const candidate of ['', 'a'.repeat(40)]) for (const action of ['changes', 'replan', 'recheck', 'reject'] as const) {
  test(`secondary ${action} decision pins ${candidate ? 'the displayed candidate' : 'absence of a candidate'}, never a newer unseen tree`, async ({ page }) => {
    const run = fixture();
    run.active = false; run.state.status = 'awaiting_review'; run.view.run.status = 'awaiting_review';
    run.state.candidate_tree = candidate || undefined; run.view.run.candidate = candidate;
    run.allowed_actions = [action];
    const mock = await mockFactory(page, run);
    await page.goto(documentPath);
    await page.getByTestId('more-actions').locator('summary').click();
    await page.getByRole('button', { name: /^Run actions/ }).click();
    const modal = page.locator('dialog[open]');
    if (action === 'changes' || action === 'replan') await modal.getByLabel('New direction', { exact: true }).fill('Keep the recorded scope and repair the regression.');
    if (action === 'recheck') await modal.getByText('Already edited the working files yourself?', { exact: true }).click();
    // Advance only the mocked server DTO, without fetching it into this dialog.
    run.state.candidate_tree = 'b'.repeat(40);
    const label = { changes: 'Continue with feedback', replan: 'Revisit requirements', recheck: 'Evaluate current changes', reject: 'Stop this work item' }[action];
    await modal.getByRole('button', { name: label, exact: true }).click();
    await expect.poll(() => mock.posts.length).toBe(1);
    expect(mock.posts[0]).toEqual({ action, candidate_tree: candidate, ...(['changes', 'replan'].includes(action) ? { text: 'Keep the recorded scope and repair the regression.' } : {}) });
    expect(mock.unexpected).toEqual([]);
    expect(mock.errors).toEqual([]);
  });
}
