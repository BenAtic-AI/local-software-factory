import { useCallback, useState } from "react";
import type { FormEvent } from "react";
import { Link, useNavigate } from "react-router-dom";
import { api, errorMessage } from "../api";
import { ErrorBanner, Fact, Loading, RunTable } from "../components/common";
import { usePageTitle } from "../hooks/usePageTitle";
import { useResource } from "../hooks/useResource";
import { defaultModelLabel, loginCommand, projectProvider, providerLabels } from "../providers";
import type { Bootstrap, ProjectResponse } from "../types";

const pollProject = (value: ProjectResponse) => value.runs.some((run) => run.active);

export function ProjectPage({ slug, bootstrap }: { slug: string; bootstrap: Bootstrap }) {
  usePageTitle(slug);
  const navigate = useNavigate();
  const loader = useCallback((signal: AbortSignal) => api.project(slug, signal), [slug]);
  const resource = useResource(`project:${slug}`, loader, pollProject);
  const [task, setTask] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const project = resource.data?.project;
  const demo = !!project?.config.demo;
  const provider = projectProvider(project?.config || {});
  const currentTask = task ?? (demo ? bootstrap.demo_task : "");
  const bindingUnavailable = !!project && !demo && !project.github;
  const pendingFeatures = (resource.data?.runs || []).filter((run) =>
    run.final_commit && run.delivery?.integration !== "pr_merged" && run.delivery?.integration !== "legacy_direct",
  );

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busy || resource.loading || resource.error || !project || bindingUnavailable || !currentTask.trim()) return;
    setBusy(true);
    setError(null);
    try {
      const result = await api.startRun(slug, currentTask);
      navigate(result.url);
    } catch (failure) {
      setError(`${errorMessage(failure)} Refresh the work item list before trying again.`);
    } finally {
      setBusy(false);
    }
  }

  return <>
    <div className="heading"><div><p className="eyebrow"><Link to="/">Projects</Link> / {project?.config.profile === "dotnet" ? ".NET" : project?.config.profile || "Project"}</p><h1>{slug}</h1><p className="lede">One bounded work item at a time, with a complete record of its checks and decisions.</p></div></div>
    {resource.error && <ErrorBanner message={resource.error} onRetry={() => { void resource.reload(); }} retryLabel="Refresh project" busy={resource.loading} />}
    {error && <ErrorBanner message={error} onRetry={() => { void resource.reload(); }} retryLabel="Refresh work items" busy={resource.loading} />}
    {!resource.data && resource.loading && <Loading>Loading the project…</Loading>}
    {project && <>
      {demo && <div className="banner note"><strong>Scripted demo.</strong><p>Agent decisions are simulated. Build checks, Git changes, saved progress, and human approval use the real workflow.</p></div>}
      {project.github && <div className="banner note"><strong>Bound to {project.github.repository}.</strong><p>New work starts from verified remote main, not from pending feature branches. Each feature keeps its own factory/&lt;12hex&gt; branch and PR into main. Publication requires separate authorization; a human merges on GitHub.</p></div>}
      {bindingUnavailable && <div className="banner note"><strong>GitHub setup / binding unavailable.</strong><p>This legacy project has no GitHub binding. Starting a new non-demo run will be rejected. Existing work and evidence are retained; in-place binding is not available here.</p></div>}
      {pendingFeatures.length > 0 && <section className="banner note" aria-label="Features not observed merged"><strong>Some committed features have not been observed merged into main.</strong><p>New work uses verified remote main; pending branches are never imported automatically. This does not block starting another feature. Delivery observations are historical, not a live guarantee.</p><ul>{pendingFeatures.map((run) => <li key={run.run_id}><Link to={`/projects/${encodeURIComponent(slug)}/runs/${encodeURIComponent(run.run_id)}`}>{run.task || run.metadata?.task || run.run_id}</Link> — {run.delivery?.label || "Delivery unverified"}</li>)}</ul></section>}
      <div className="grid two"><section className="card"><h2>Start a work item</h2>
        <form onSubmit={(event) => { void submit(event); }}><fieldset disabled={busy || resource.loading || !!resource.error || bindingUnavailable}>
          <div className="field"><label htmlFor="task">What should this change achieve?</label><textarea id="task" name="task" value={currentTask} onChange={(event) => setTask(event.target.value)} required maxLength={30000} rows={5} placeholder="Describe one feature or fix and the behavior that will prove it works." /></div>
          <button type="submit">{busy ? "Starting work item…" : demo ? "Run scripted demo" : provider === "codex" ? "Start with Codex" : "Start with Copilot"}</button><p className="hint">Creates an isolated working branch. The workflow pauses for your review before finalizing.</p>
        </fieldset></form>
      </section>
        <aside className="card"><h2>Project setup</h2>
          <Fact label="Workflow" mono>{project.config.workflow_version || "delivery-v1"}</Fact>
          <Fact label="Model provider">{demo ? "Scripted demo worker" : providerLabels[provider]}</Fact>
          <Fact label="Model">{project.config.model?.name || defaultModelLabel(provider)}</Fact>
          <Fact label="Repository" mono>{project.path}</Fact>
          {project.github && <><Fact label="GitHub repository" mono>{project.github.repository}</Fact><Fact label="Target branch">main</Fact>{project.github.verified_target && <Fact label="Last verified main SHA" mono>{project.github.verified_target}</Fact>}</>}
          <p className="hint">{project.github ? <>The supplied specification is retained locally and included in feature candidates as <code>docs/project/factory-spec.md</code>. Existing project documents are preserved.</> : <>The project specification is in <code>docs/project/spec.md</code>.</>}</p>
          {!demo && <><div className="divider" /><h3>Sign in from your terminal</h3><pre>{loginCommand(provider)}</pre></>}
        </aside>
      </div>
      <section className="card section"><div className="spread"><h2>Work items</h2><button type="button" className="text-button" disabled={resource.loading} onClick={() => { void resource.reload(); }}>Refresh work items</button></div><RunTable slug={slug} runs={resource.data?.runs || []} /></section>
    </>}
  </>;
}
