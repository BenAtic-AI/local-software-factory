import { expect, test } from '@playwright/test';
import type { DeliveryState, RunResponse } from '../src/types';

// Presentation-only fixtures. All API requests are intercepted: no demo setup,
// repository, commit, provider, recovery, publication or merge is executed.
const policy = 'Direct integration is disabled for managed products. Each work item requires its own pull request targeting product main, merged by a human on the host. PR publication, observation, and completed-run recovery are not available in this slice.';
type LocalDeliveryStatus = 'not_committed' | 'committed_local' | 'legacy_integrated' | 'unknown';
const labels: Record<LocalDeliveryStatus, string> = {
  not_committed: 'No local commit recorded',
  committed_local: 'Committed locally — delivery unverified',
  legacy_integrated: 'Legacy direct integration recorded',
  unknown: 'Delivery unknown — commit receipt missing',
};

function fixture(status: LocalDeliveryStatus): RunResponse {
  const delivery: DeliveryState = {
    status, label: labels[status], detail: status === 'legacy_integrated'
      ? 'A historical local integration receipt is retained. This is not evidence of a PR merge or verification of the current product main.'
      : 'Publication, PR status, and integration are unverified; run completion does not establish delivery.',
    commit: status === 'committed_local' || status === 'legacy_integrated' ? 'a'.repeat(40) : '',
    publication: 'unverified', pull_request: 'unverified',
    integration: status === 'legacy_integrated' ? 'legacy_direct' : 'unverified',
    direct_integration_allowed: false, policy,
  };
  const runStatus = status === 'not_committed' ? 'rejected' : 'completed';
  return {
    active: false, error: null, allowed_actions: [],
    state: { run_id: 'a'.repeat(12), task: 'One isolated feature', status: runStatus, final_commit: delivery.commit, delivery },
    view: {
      schemaVersion: 1,
      run: { id: 'a'.repeat(12), project: 'product', title: 'One isolated feature', cycle: 'Feature delivery', profile: 'Python',
        provider: 'Scripted fixture', branch: 'factory/feature', candidate: 'b'.repeat(40), iteration: 1, roundAttempt: 1,
        maxAttempts: 3, status: runStatus, elapsed: '', createdAt: '', updatedAt: '', finalCommit: delivery.commit,
        integrated: status === 'legacy_integrated', delivery },
      activeStep: null, activeEdge: null, activity: [], activityTruncated: false,
      steps: (['analyze', 'develop', 'evaluate', 'agent_review', 'human_review', 'commit'] as const).map(id => ({
        id, title: id === 'commit' ? 'Commit' : id, purpose: 'Recorded step', role: 'Workflow service',
        status: 'completed', statusLabel: 'Completed', duration: '', tools: [], highlights: [], evidence: [], attempts: [],
        summary: id === 'commit' ? `${delivery.label}. ${delivery.detail}` : 'Recorded result',
        outputs: id === 'commit' ? [{ label: 'Delivery policy', detail: policy }] : [],
      })),
      review: { readiness: 'pending', title: 'Review', summary: '', decisionReason: '', approvalAllowed: false,
        problem: { request: 'One isolated feature', analysis: '' }, changes: [], acceptance: [], files: [], diff: '',
        diffTruncated: false, checks: [], findings: [], history: [], limits: [], diagram: null, approvalRecord: null },
    },
  };
}

for (const status of Object.keys(labels) as LocalDeliveryStatus[]) {
  test(`delivery ${status} is distinct from run completion and offers no direct integration`, async ({ page }) => {
    const response = fixture(status);
    const unexpected: string[] = [];
    const errors: string[] = [];
    page.on('pageerror', error => errors.push(error.message));
    // The normal backend validates project/run document URLs before serving
    // the SPA. Serve its real root shell for fixture navigation (and reload),
    // so these tests also work with the default backend-backed harness.
    const shell = await page.request.get('/');
    expect(shell.ok()).toBeTruthy();
    await page.route(url => url.pathname.startsWith('/projects/product'), route => route.fulfill({ response: shell }));
    await page.route('**/api/**', route => {
      const path = new URL(route.request().url()).pathname;
      if (route.request().method() !== 'GET') {
        unexpected.push(path);
        return route.abort();
      }
      if (path === '/api/bootstrap') return route.fulfill({ json: { version: 'fixture', profiles: [], providers: [], default_profile: 'python', default_provider: 'copilot', demo_task: '' } });
      if (path.endsWith(`/runs/${response.state.run_id}`)) return route.fulfill({ json: response });
      if (path === '/api/projects/product') return route.fulfill({ json: { project: { slug: 'product', path: 'fixture', config: { profile: 'python' } }, runs: [response.state] } });
      unexpected.push(path);
      return route.abort();
    });
    await page.goto(`/projects/product/runs/${response.state.run_id}`);
    const delivery = page.getByLabel('Feature delivery');
    await expect(delivery).toContainText(labels[status]);
    await expect(page.getByRole('button', { name: /integrate|publish|repair|merge/i })).toHaveCount(0);
    await page.getByTestId('node-commit').click();
    const modal = page.getByTestId('stage-modal');
    await expect(modal).toContainText(labels[status]);
    await expect(modal).toContainText('merged by a human');
    await expect(modal).toContainText('recovery are not available');
    await expect(modal.getByRole('button', { name: /integrate|publish|repair|merge/i })).toHaveCount(0);
    await page.reload();
    await expect(delivery).toContainText(labels[status]);
    await page.setViewportSize({ width: 390, height: 844 });
    await expect(delivery).toBeVisible();
    expect(await delivery.evaluate(element => element.scrollWidth <= element.clientWidth)).toBe(true);
    await page.goto('/projects/product');
    await expect(page.getByRole('columnheader', { name: 'Delivery', exact: true })).toBeVisible();
    await expect(page.getByRole('cell', { name: labels[status], exact: true })).toBeVisible();
    expect(unexpected).toEqual([]);
    expect(errors).toEqual([]);
  });
}
