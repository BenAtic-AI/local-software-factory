import { useState } from "react";
import type { FormEvent } from "react";
import { Link, useNavigate } from "react-router-dom";
import { api, errorMessage } from "../api";
import { ErrorBanner } from "../components/common";
import { usePageTitle } from "../hooks/usePageTitle";
import { defaultModelLabel, loginCommand, providerLabels } from "../providers";
import type { Bootstrap, NewProject, ProfileId, ProviderId } from "../types";

export function NewProjectPage({ bootstrap }: { bootstrap: Bootstrap }) {
  usePageTitle("New project");
  const navigate = useNavigate();
  const [form, setForm] = useState<NewProject>({ slug: "", github_repository: "", spec: "", profile: bootstrap.default_profile, provider: bootstrap.default_provider, model: "" });
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busy) return;
    setBusy(true);
    setError(null);
    try {
      const result = await api.createProject(form);
      navigate(result.url);
    } catch (failure) {
      setError(errorMessage(failure));
    } finally {
      setBusy(false);
    }
  }

  return <>
    <div className="heading"><div><h1>Bind an existing GitHub repository.</h1><p className="lede">Clone an existing repository with a main branch and give the agent the context it needs to begin.</p></div></div>
    {error && <ErrorBanner message={error} />}
    <div className="grid two"><section className="card"><form onSubmit={(event) => { void submit(event); }}><fieldset disabled={busy}>
      <div className="field"><label htmlFor="slug">Local project name</label><input id="slug" name="slug" value={form.slug} onChange={(event) => setForm({ ...form, slug: event.target.value })} required maxLength={64} pattern={String.raw`[a-z0-9](?:[a-z0-9\-]{0,62}[a-z0-9])?`} placeholder="my-project" autoComplete="off" aria-describedby="slug-hint" /><p id="slug-hint" className="hint">Lowercase letters, numbers, and interior hyphens. Names the local clone, not a new GitHub repository.</p></div>
      <div className="field"><label htmlFor="github-repository">Existing GitHub repository</label><input id="github-repository" name="github_repository" value={form.github_repository} onChange={(event) => setForm({ ...form, github_repository: event.target.value })} required pattern={String.raw`[A-Za-z0-9\-]+/[A-Za-z0-9_.\-]+`} placeholder="owner/repository" autoComplete="off" aria-describedby="github-repository-hint" /><p id="github-repository-hint" className="hint">Use owner/name. The repository must already exist and have a main branch. Setup does not create a remote repository or initialize main.</p></div>
      <div className="form-columns"><div className="field"><label htmlFor="profile">Project profile</label><select id="profile" name="profile" value={form.profile} onChange={(event) => setForm({ ...form, profile: event.target.value as ProfileId })}>{bootstrap.profiles.map((profile) => <option key={profile.id} value={profile.id}>{profile.label}</option>)}</select></div>
        <div className="field"><label htmlFor="provider">Model provider</label><select id="provider" name="provider" value={form.provider} onChange={(event) => setForm({ ...form, provider: event.target.value as ProviderId, model: "" })} aria-describedby="provider-hint">{bootstrap.providers.map((provider) => <option key={provider.id} value={provider.id}>{provider.label}</option>)}</select><p id="provider-hint" className="hint">{bootstrap.providers.find((provider) => provider.id === form.provider)?.description}</p></div>
      </div>
      <div className="field"><label htmlFor="model">{form.provider === "codex" ? "Codex model" : "Copilot model"}</label><input id="model" name="model" value={form.model} onChange={(event) => setForm({ ...form, model: event.target.value })} maxLength={120} placeholder={defaultModelLabel(form.provider)} autoComplete="off" aria-describedby="model-hint" /><p id="model-hint" className="hint">Optional model ID available to your selected account. Leave empty to use its default.</p></div>
      <div className="field"><label htmlFor="spec">Project specification</label><textarea id="spec" name="spec" value={form.spec} onChange={(event) => setForm({ ...form, spec: event.target.value })} rows={13} required maxLength={200000} placeholder="Describe the project, its users, expected behavior, requirements, and constraints." aria-describedby="spec-hint" /><p id="spec-hint" className="hint">Specification and workflow setup stay local until included in a feature candidate. Setup creates no baseline commit.</p></div>
      <div className="button-row"><button type="submit">{busy ? "Binding repository…" : "Bind repository"}</button><Link className="button secondary" to="/">Cancel</Link></div>
    </fieldset></form></section>
      <aside className="card"><h2>What setup does</h2><ul><li>Binds and clones your existing GitHub repository.</li><li>Verifies its remote main branch.</li><li>Keeps specification and workflow setup local until a future feature candidate, without a baseline commit.</li></ul><div className="divider" /><h3>Then start one work item</h3><p className="muted small">Each feature keeps its own factory/&lt;12hex&gt; branch and pull request into main. Candidate approval and GitHub publication authorization are separate. A human merges on GitHub; the factory never auto-merges.</p><h3>GitHub access</h3><p className="muted small">Configure GitHub credentials on the server using the runtime file referenced by <code>FACTORY_GITHUB_TOKEN_FILE</code>. No token is entered here.</p><h3>Connect {providerLabels[form.provider]}</h3><p className="muted small">Model login is separate from GitHub access. Sign in from your terminal before starting the first run.</p><pre>{loginCommand(form.provider)}</pre><h3 className="section">Local workspace</h3><p className="muted small">Repositories, evidence, and progress live in your Docker data volume. Authorized publication writes the feature branch and PR to GitHub. Model inference uses your selected provider.</p></aside>
    </div>
  </>;
}
