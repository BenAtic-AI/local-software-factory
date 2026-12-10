import { useCallback, useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import { api, errorMessage } from "../api";
import { ErrorBanner, Loading } from "../components/common";
import { usePageTitle } from "../hooks/usePageTitle";
import { useResource } from "../hooks/useResource";
import { loginCommand, projectProvider, providerLabels } from "../providers";
import type { Project } from "../types";

const pollProjects = (value: { projects: Project[] }) => value.projects.some((project) => (project.active_count || 0) > 0);

export function DashboardPage() {
  usePageTitle("Projects");
  const navigate = useNavigate();
  const loader = useCallback((signal: AbortSignal) => api.projects(signal), []);
  const resource = useResource("projects", loader, pollProjects);
  const [creatingDemo, setCreatingDemo] = useState(false);
  const [actionError, setActionError] = useState<string | null>(null);

  async function createDemo() {
    if (creatingDemo) return;
    setCreatingDemo(true);
    setActionError(null);
    try {
      const result = await api.createDemo();
      navigate(result.url);
    } catch (error) {
      setActionError(`${errorMessage(error)} Check your project list before creating another demo.`);
    } finally {
      setCreatingDemo(false);
    }
  }

  const projects = resource.data?.projects || [];
  const totalWaiting = projects.reduce((count, project) => count + (project.awaiting_input || 0), 0);
  return <>
    <div className="heading"><div><h1>Your projects.</h1><p className="lede">A shared workflow for turning requirements into checked, reviewed changes.</p></div><Link className="button" to="/projects/new">+ New project</Link></div>
    {resource.error && <ErrorBanner message={resource.error} onRetry={() => { void resource.reload(); }} retryLabel="Refresh projects" busy={resource.loading} />}
    {actionError && <ErrorBanner message={actionError} onRetry={() => { void resource.reload(); }} retryLabel="Refresh projects" busy={resource.loading} />}
    {!resource.data && resource.loading && <Loading>Loading your projects…</Loading>}
    {resource.data && <>
      {totalWaiting > 0 && <div className="banner"><strong>{totalWaiting} work {totalWaiting === 1 ? "item needs" : "items need"} your input.</strong><p>Open a project to review a candidate or provide missing context.</p></div>}
      {projects.length ? <div className="grid cards">{projects.map((project) => <Link className="card card-link" key={project.slug} to={`/projects/${encodeURIComponent(project.slug)}`}>
        <div className="spread"><span className="badge">{project.config.profile === "dotnet" ? ".NET" : project.config.profile || "Project"}</span>{!!project.active_count && <span className="working-label"><span className="dot" />Working</span>}</div>
        <h2>{project.slug}</h2><p className="muted small">{project.config.demo ? "Scripted demo" : providerLabels[projectProvider(project.config)]}</p>
        <div className="card-footer"><span>{project.run_count || 0} work {(project.run_count || 0) === 1 ? "item" : "items"}</span><span>{project.awaiting_input || 0} awaiting input</span></div>
      </Link>)}</div> : <div className="empty"><h2>Start with one complete loop.</h2><p>Create a repository from your specification, or try the scripted demo to see checks, revision, and human review without calling a model.</p>
        <div className="button-row centered"><Link className="button" to="/projects/new">Create a project</Link><button className="secondary" type="button" disabled={creatingDemo} onClick={() => { void createDemo(); }}>{creatingDemo ? "Creating demo…" : "Run the demo"}</button></div>
      </div>}
    </>}
    <div className="grid two section"><section className="card"><h2>One process, clear decisions</h2><p className="muted small">Analyze the task. Develop code, tests, and documentation. Evaluate the candidate. Review the findings. You decide whether the exact candidate is ready.</p><div className="step-list compact"><span className="step">Analyze</span><span className="step">Develop</span><span className="step">Evaluate</span><span className="step">Review</span><span className="step">Approve</span></div></section>
      <section className="card"><h2>Connect your model provider</h2><p className="muted small">Choose a provider for each project and sign in from your terminal.</p><h3>GitHub Copilot</h3><pre>{loginCommand("copilot")}</pre><h3 className="section">ChatGPT subscription through Codex</h3><pre>{loginCommand("codex")}</pre><p className="hint">The harness and repositories stay local. Model requests use your selected account. The demo uses no model service.</p></section>
    </div>
    {projects.length > 0 && <div className="footnote"><button type="button" className="secondary" disabled={creatingDemo} onClick={() => { void createDemo(); }}>{creatingDemo ? "Creating demo…" : "Create a scripted demo project"}</button></div>}
  </>;
}
