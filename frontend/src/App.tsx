import { useCallback, useEffect, useRef } from "react";
import { Link, NavLink, Route, Routes, useLocation, useParams } from "react-router-dom";
import { api } from "./api";
import { ErrorBanner, Loading } from "./components/common";
import { useResource } from "./hooks/useResource";
import { DashboardPage } from "./pages/DashboardPage";
import { NewProjectPage } from "./pages/NewProjectPage";
import { ProjectPage } from "./pages/ProjectPage";
import { RunPage } from "./pages/RunPage";
import type { Bootstrap } from "./types";

function ProjectRoute({ bootstrap }: { bootstrap: Bootstrap }) {
  const { slug = "" } = useParams();
  return <ProjectPage key={slug} slug={slug} bootstrap={bootstrap} />;
}

function RunRoute() {
  const { slug = "", runId = "" } = useParams();
  return <RunPage key={`${slug}/${runId}`} slug={slug} runId={runId} />;
}

export function App() {
  const loader = useCallback((signal: AbortSignal) => api.bootstrap(signal), []);
  const bootstrap = useResource("bootstrap", loader);
  const location = useLocation();
  const main = useRef<HTMLElement>(null);
  const isRun = /^\/projects\/[^/]+\/runs\/[^/]+\/?$/.test(location.pathname);

  useEffect(() => {
    main.current?.focus({ preventScroll: true });
    window.scrollTo(0, 0);
  }, [location.pathname]);

  return <>
    <a className="skip-link" href="#main-content">Skip to content</a>
    <div className={`app${isRun ? " app--flow" : ""}`}><aside className="sidebar">
      <Link className="brand" to="/" aria-label="Software Factory home"><span className="brand-mark" aria-hidden="true" /><span>Software<br />Factory<small>LOCAL WORKSPACE</small></span></Link>
      <nav className="nav" aria-label="Main navigation"><NavLink to="/" end>Projects</NavLink><NavLink to="/projects/new">New project</NavLink></nav>
      <div className="side-note"><span className="dot" />Private on your machine<br />Model access uses your chosen account.{bootstrap.data && <span className="version">Version {bootstrap.data.version}</span>}</div>
    </aside>
      {isRun && <header className="flow-shellbar"><Link to="/" className="flow-shell-brand"><span className="flow-shell-mark" aria-hidden="true" />Software Factory</Link><nav aria-label="Workspace navigation"><Link to="/">Projects</Link><Link to="/projects/new">New project</Link></nav><span className="flow-shell-private">Private workspace{bootstrap.data && <span> · {bootstrap.data.version}</span>}</span></header>}
      <main className="main" id="main-content" tabIndex={-1} ref={main}>
        <div className="topline"><span className="eyebrow">Your development workspace</span><span className="local-pill"><span className="dot" />Single user · Local hosting</span></div>
        {bootstrap.error && <ErrorBanner message={bootstrap.error} onRetry={() => { void bootstrap.reload(); }} retryLabel="Reconnect" busy={bootstrap.loading} />}
        {!bootstrap.data && bootstrap.loading && <Loading />}
        {bootstrap.data && <Routes>
          <Route path="/" element={<DashboardPage />} />
          <Route path="/projects/new" element={<NewProjectPage bootstrap={bootstrap.data} />} />
          <Route path="/projects/:slug" element={<ProjectRoute bootstrap={bootstrap.data} />} />
          <Route path="/projects/:slug/runs/:runId" element={<RunRoute />} />
          <Route path="*" element={<><h1>Page not found.</h1><p className="lede">Choose a project to continue your work.</p><Link className="button secondary" to="/">Back to projects</Link></>} />
        </Routes>}
      </main>
    </div>
  </>;
}
