import { useState } from "react";
import type { FormEvent } from "react";
import type { ActionPayload, RunResponse } from "../types";

export function RunDecision({ run, disabled, onAction, answerDraft }: {
  run: RunResponse;
  disabled: boolean;
  onAction: (payload: ActionPayload) => Promise<boolean>;
  answerDraft?: { value: string; onChange: (value: string) => void };
}) {
  // Drafts belong to this run and survive evidence refreshes or polling.
  const [localAnswer, setLocalAnswer] = useState("");
  const answer = answerDraft?.value ?? localAnswer;
  const setAnswer = (value: string) => answerDraft ? answerDraft.onChange(value) : setLocalAnswer(value);
  const [feedback, setFeedback] = useState("");
  const { state, active, allowed_actions: allowed } = run;
  const permits = (action: ActionPayload["action"]) => allowed.includes(action);
  const candidate = state.candidate_tree || "";

  const submitAnswer = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (disabled || !answer.trim()) return;
    if (await onAction({ action: "answer", text: answer })) setAnswer("");
  };
  const submitFeedback = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (disabled || !feedback.trim()) return;
    const submitter = (event.nativeEvent as SubmitEvent).submitter;
    const action = submitter instanceof HTMLButtonElement && submitter.value === "replan" ? "replan" : "changes";
    if (await onAction({ action, text: feedback, candidate_tree: state.candidate_tree || "" })) setFeedback("");
  };

  if (active) return null;
  if (!allowed.length) return null;

  const feedbackForm = <form onSubmit={(event) => { void submitFeedback(event); }}>
    <fieldset disabled={disabled}>
      <div className="field"><label htmlFor="feedback">{permits("approve") ? "Changes or scope clarification" : "New direction"}</label>
        <textarea id="feedback" name="text" value={feedback} onChange={(event) => setFeedback(event.target.value)} required maxLength={30000} rows={4} placeholder="Describe what needs to change and the result you expect." />
      </div>
      <div className="button-row">
        {permits("changes") && <button type="submit" className={permits("approve") ? "secondary" : undefined} name="action" value="changes">{permits("approve") ? "Request changes" : "Continue with feedback"}</button>}
        {permits("replan") && <button type="submit" className="secondary" name="action" value="replan">Revisit requirements</button>}
      </div>
    </fieldset>
  </form>;

  return <>
    {permits("answer") && <section className="card review-panel section"><h2>Provide the missing context</h2>
      {(state.interrupts?.find((item) => item.kind === "clarification")?.questions || state.plan?.questions || []).map((question, index) => <div className="question" key={index}>{question}</div>)}
      <form onSubmit={(event) => { void submitAnswer(event); }}><fieldset disabled={disabled}>
        <div className="field"><label htmlFor="answer">Your answer</label><textarea id="answer" name="text" value={answer} onChange={(event) => setAnswer(event.target.value)} required maxLength={30000} rows={4} /></div>
        <button type="submit">Save answer and continue</button>
      </fieldset></form>
    </section>}
    {permits("approve") && <section className="card review-panel section"><h2>Your decision</h2>
      <p className="muted small">Review the changes and evidence above. Approval applies to this exact candidate.</p><p className="mono candidate-id">{candidate}</p>
      <button type="button" disabled={disabled || !candidate} onClick={() => { void onAction({ action: "approve", candidate_tree: candidate }); }}>Approve this version</button>
      {(permits("changes") || permits("replan")) && <><div className="divider" />{feedbackForm}</>}
    </section>}
    {!permits("approve") && (permits("changes") || permits("replan")) && <section className="card review-panel section"><h2>Decide how to continue</h2>
      <p className="muted small">Give the agent new direction, revisit the requirements, or stop the work item. Available actions and the correction budget are determined by the saved workflow.</p>
      {feedbackForm}
    </section>}
    {permits("recheck") && <details className="section"><summary>Already edited the working files yourself?</summary>
      <p className="hint">Recheck your current files to produce new evidence and a new review before approving.</p>
      <button type="button" className="secondary" disabled={disabled} onClick={() => { void onAction({ action: "recheck", candidate_tree: state.candidate_tree || "" }); }}>Evaluate current changes</button>
    </details>}
    {permits("resume") && <section className="card section"><h2>Resume this run</h2>
      <p className="muted small">Resolve the reported problem, then continue from the saved state. Resuming preserves the review gates and correction budget.</p>
      <button type="button" disabled={disabled} onClick={() => { void onAction({ action: "resume" }); }}>Retry from saved state</button>
    </section>}
    {permits("reject") && <div className="section"><button type="button" className="danger" disabled={disabled} onClick={() => { void onAction({ action: "reject", candidate_tree: state.candidate_tree || "" }); }}>Stop this work item</button></div>}
  </>;
}
