import type { RunState } from "../types";
import { Fact, ItemList } from "./common";
import { defaultModelLabel, projectProvider, providerLabels } from "../providers";
import { reviewFindingGuidance, reviewFindingLabel } from "../reviewFindingLabels";

export function RunEvidence({ state }: { state: RunState }) {
  const plan = state.plan;
  const evaluation = state.evaluation;
  const review = state.review;
  const checks = evaluation?.checks || [];
  const diff = state.current_diff ?? state.diff;
  return <>
    <div className="grid two">
      <section className="card"><h2>Implementation plan</h2>
        {plan?.summary && <p>{plan.summary}</p>}
        <h3>Acceptance criteria</h3><ItemList items={plan?.acceptance_criteria} />
        <h3 className="section">Planned work</h3><ItemList items={plan?.plan} ordered />
      </section>
      <aside className="card"><h2>Run details</h2>
        <Fact label="Run" mono>{state.run_id}</Fact>
        <Fact label="Model provider">{state.worker === "demo" ? "Scripted demo" : providerLabels[projectProvider(state.config || {})]}</Fact>
        {state.worker !== "demo" && <Fact label="Model">{state.config?.model?.name || defaultModelLabel(projectProvider(state.config || {}))}</Fact>}
        <Fact label="Total implementation attempts">{state.attempt || 0}</Fact>
        <Fact label="Current cycle budget">{state.round_attempt || 0} / {state.config?.max_attempts ?? "—"}</Fact>
        <Fact label="Working branch" mono>{state.branch || "Preparing…"}</Fact>
        <Fact label="Candidate" mono>{state.candidate_tree || "Not evaluated yet"}</Fact>
        {state.final_commit && <Fact label="Final commit" mono>{state.final_commit}</Fact>}
      </aside>
    </div>
    <section className="card section"><div className="spread"><h2>Evaluation evidence</h2>
      {evaluation?.passed !== undefined && <span className={`badge ${evaluation.passed ? "good" : "bad"}`}>{evaluation.passed ? "Checks passed" : "Checks need work"}</span>}
    </div>
      {evaluation?.summary && <p className="muted small">{evaluation.summary}</p>}
      {!checks.length && <p className="muted small">Actual build and test results will appear here.</p>}
      {checks.map((check, index) => <div className="fact" key={`${index}-${check.name}`}>
        <div className="spread"><h3>{check.name}</h3><span className={`badge ${check.passed ? "good" : "bad"}`}>{check.passed ? "Passed" : "Failed"} · exit {check.exit_code ?? "—"}</span></div>
        <p className="mono muted">{check.argv?.join(" ")}</p>
        {check.tests_executed != null && <p className="small">{check.tests_executed} tests executed</p>}
        {check.summary && <p className="small preserve-lines">{check.summary}</p>}
        {check.log_excerpt && <details><summary>View command output</summary><pre>{check.log_excerpt}</pre></details>}
        {check.log_path && <p className="hint">Full log: <span className="mono">{check.log_path}</span></p>}
      </div>)}
    </section>
    <section className="card section"><div className="spread"><h2>Agent review</h2>
      {review?.passed !== undefined && <span className={`badge ${review.passed ? "good" : "bad"}`}>{review.passed ? "Review passed" : "Changes requested"}</span>}
    </div>
      {review?.summary ? <>
        <p>{review.summary}</p>
        {!!review.findings?.length && <p className="small muted">{reviewFindingGuidance}</p>}
        {review.findings?.map((finding, index) => <div className="fact" key={index}>
          <span className={`badge ${finding.severity === "blocking" ? "bad" : finding.severity === "warning" ? "attention" : "blue"}`}>{reviewFindingLabel(finding.severity)}</span>
          <p className="small finding-message">{finding.message}</p>
          {finding.path && <span className="mono muted">{finding.path}</span>}
        </div>)}
        {!review.findings?.length && <p className="small muted">No findings were recorded.</p>}
      </> : <p className="small muted">The reviewer examines the candidate after its required checks pass.</p>}
    </section>
    {diff && <section className="card section"><h2>Candidate changes</h2><details open><summary>Inspect the diff</summary><pre className="diff">{diff}</pre></details></section>}
  </>;
}
