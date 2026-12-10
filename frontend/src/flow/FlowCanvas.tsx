import { useCallback, useEffect, useId, useRef, useState } from "react";
import type { KeyboardEvent, PointerEvent } from "react";
import type { EdgeId, RunView, StepId, StepStatus } from "./types";
import { FlowIcon } from "./icons";

const positions: Array<{ id: StepId; x: number; y: number }> = [
  { id: "analyze", x: 42, y: 96 },
  { id: "develop", x: 346, y: 96 },
  { id: "evaluate", x: 650, y: 96 },
  { id: "agent_review", x: 650, y: 330 },
  { id: "human_review", x: 346, y: 330 },
  { id: "commit", x: 42, y: 330 },
];
const edges: Array<{ id: EdgeId; from: StepId; to: StepId; path: string; loop?: boolean; occasional?: boolean }> = [
  { id: "a_d", from: "analyze", to: "develop", path: "M270 159H340" },
  { id: "d_e", from: "develop", to: "evaluate", path: "M574 159H644" },
  { id: "e_r", from: "evaluate", to: "agent_review", path: "M762 222V324" },
  { id: "r_h", from: "agent_review", to: "human_review", path: "M646 393H576" },
  { id: "h_c", from: "human_review", to: "commit", path: "M342 393H272" },
  { id: "e_d", from: "evaluate", to: "develop", path: "M708 222V250Q708 268 691 268H475Q458 268 458 250V224", loop: true },
  { id: "h_d", from: "human_review", to: "develop", path: "M405 326V294Q405 282 421 282H437Q443 282 443 270V224", loop: true },
  { id: "r_d", from: "agent_review", to: "develop", path: "M690 326V305Q690 286 671 286H497Q478 286 478 267V224", loop: true, occasional: true },
  { id: "h_a", from: "human_review", to: "analyze", path: "M342 367H301Q282 367 282 348V253Q282 236 265 236H171Q154 236 154 224", loop: true, occasional: true },
];
const symbols: Record<StepStatus, string> = { completed: "✓", running: "", failed: "×", waiting: "Ⅱ", pending: "", stopped: "■" };
const legends = [["completed", "Completed"], ["running", "Running"], ["failed", "Failed"], ["waiting", "Waiting for input"], ["pending", "Pending"]] as const;
const clamp = (n: number, min: number, max: number) => Math.max(min, Math.min(max, n));

export function FlowCanvas({ view, selected, onSelect, onOpenReview }: {
  view: RunView;
  selected: StepId;
  onSelect: (id: StepId) => void;
  onOpenReview: () => void;
}) {
  const viewport = useRef<HTMLDivElement>(null);
  const drag = useRef<{ id: number; x: number; y: number; originX: number; originY: number } | null>(null);
  const manual = useRef(false);
  const [position, setPosition] = useState({ x: 0, y: 0, scale: 1 });
  const [dragging, setDragging] = useState(false);
  const uid = useId().replace(/[^a-z0-9_-]/gi, "");
  const byId = new Map(view.steps.map((step) => [step.id, step]));
  const moving = view.activeStep !== null && byId.get(view.activeStep)?.status === "running";

  const fit = useCallback(() => {
    const element = viewport.current;
    if (!element) return;
    const bounds = { left: 26, top: 47, width: 880, height: 485 };
    const scale = clamp(Math.min((element.clientWidth - 46) / bounds.width, (element.clientHeight - 64) / bounds.height), .35, 1.1);
    manual.current = false;
    setPosition({ scale, x: (element.clientWidth - bounds.width * scale) / 2 - bounds.left * scale, y: (element.clientHeight - bounds.height * scale - 30) / 2 - bounds.top * scale });
  }, []);

  const zoom = useCallback((multiplier: number, point?: { x: number; y: number }) => {
    const element = viewport.current;
    if (!element) return;
    const anchor = point || { x: element.clientWidth / 2, y: element.clientHeight / 2 };
    manual.current = true;
    setPosition((previous) => {
      const scale = clamp(previous.scale * multiplier, .35, 1.7);
      return { scale, x: anchor.x - (anchor.x - previous.x) / previous.scale * scale, y: anchor.y - (anchor.y - previous.y) / previous.scale * scale };
    });
  }, []);

  useEffect(() => {
    const element = viewport.current;
    if (!element) return;
    fit();
    const observer = new ResizeObserver(() => { if (!manual.current) fit(); });
    observer.observe(element);
    const wheel = (event: WheelEvent) => {
      if (event.target instanceof Element && event.target.closest(".flow-canvas-toolbar")) return;
      if (!event.ctrlKey) return;
      event.preventDefault();
      const rect = element.getBoundingClientRect();
      zoom(event.deltaY < 0 ? 1.07 : 1 / 1.07, { x: event.clientX - rect.left, y: event.clientY - rect.top });
    };
    element.addEventListener("wheel", wheel, { passive: false });
    return () => { observer.disconnect(); element.removeEventListener("wheel", wheel); };
  }, [fit, zoom]);

  useEffect(() => {
    const element = viewport.current;
    const stage = positions.find((item) => item.id === selected);
    if (!element || !stage || !matchMedia("(max-width:900px)").matches) return;
    manual.current = true;
    setPosition((previous) => {
      const scale = Math.max(.9, previous.scale);
      return { scale, x: element.clientWidth / 2 - (stage.x + 112) * scale, y: (element.clientHeight - 30) / 2 - (stage.y + 63) * scale };
    });
  }, [selected]);

  function startPan(event: PointerEvent<HTMLDivElement>) {
    if (event.button !== 0 || event.target instanceof Element && event.target.closest("button")) return;
    drag.current = { id: event.pointerId, x: event.clientX, y: event.clientY, originX: position.x, originY: position.y };
    event.currentTarget.setPointerCapture(event.pointerId);
    manual.current = true;
    setDragging(true);
  }
  function pan(event: PointerEvent<HTMLDivElement>) {
    const origin = drag.current;
    if (!origin || origin.id !== event.pointerId) return;
    setPosition((previous) => ({ ...previous, x: origin.originX + event.clientX - origin.x, y: origin.originY + event.clientY - origin.y }));
  }
  function endPan() { drag.current = null; setDragging(false); }
  function keyboard(event: KeyboardEvent<HTMLDivElement>) {
    if (event.target !== event.currentTarget) return;
    if (["ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown"].includes(event.key)) {
      event.preventDefault(); manual.current = true;
      setPosition((previous) => ({ ...previous, x: previous.x + (event.key === "ArrowLeft" ? 40 : event.key === "ArrowRight" ? -40 : 0), y: previous.y + (event.key === "ArrowUp" ? 40 : event.key === "ArrowDown" ? -40 : 0) }));
    } else if (["+", "=", "-", "0", "f", "F"].includes(event.key)) {
      event.preventDefault();
      if (event.key === "-" || event.key === "+" || event.key === "=") zoom(event.key === "-" ? 1 / 1.2 : 1.2);
      else fit();
    }
  }

  return <section className="flow-canvas" aria-label="Development workflow">
    <header className="flow-canvas-header"><div><h2 className="flow-canvas-title">The path through this run</h2><p className="flow-canvas-description">Select a step to inspect its purpose and evidence.</p></div><span className="flow-iteration-pill"><FlowIcon name="loop" size={13} />{view.run.iteration > 0 ? <>Attempt <strong>{view.run.iteration}</strong></> : "Preparing"}</span></header>
    <div className="flow-legend" aria-label="Step states">{legends.map(([status, label]) => <span key={status}><i data-status={status} />{label}</span>)}</div>
    <div className={`flow-viewport${dragging ? " is-dragging" : ""}`} ref={viewport} tabIndex={0} aria-label="Process canvas. Drag to pan, hold Control while scrolling to zoom, use the zoom controls, or use arrow keys and plus or minus when the canvas is focused." onPointerDown={startPan} onPointerMove={pan} onPointerUp={endPan} onPointerCancel={endPan} onLostPointerCapture={endPan} onKeyDown={keyboard}>
      <div className="flow-scene" style={{ transform: `translate(${position.x}px,${position.y}px) scale(${position.scale})` }}>
        <svg className="flow-connections" viewBox="0 0 930 550" aria-hidden="true">
          <defs>{[["normal", "#b9c3d4"], ["active", "#5965db"], ["return", "#b3a6d0"]].map(([name, color]) => <marker key={name} id={`${uid}-${name}`} viewBox="0 0 8 8" refX="6.5" refY="4" markerWidth="6" markerHeight="6" orient="auto"><path d="m1 1 5 3-5 3" fill="none" stroke={color} strokeWidth="1.3" strokeLinecap="round" strokeLinejoin="round" /></marker>)}</defs>
          <text className="flow-lane-label" x="44" y="66">BUILD &amp; VALIDATE</text><text className="flow-lane-label" x="44" y="302">REVIEW &amp; DELIVER</text>
          {edges.map((edge) => {
            const active = moving && view.activeEdge === edge.id;
            if (edge.occasional && !active) return null;
            const done = !edge.loop && byId.get(edge.from)?.status === "completed" && byId.get(edge.to)?.status !== "pending";
            return <path key={edge.id} data-edge={edge.id} className={`flow-edge${edge.loop ? " is-return" : ""}${done ? " is-done" : ""}${active ? " is-active" : ""}`} d={edge.path} markerEnd={`url(#${uid}-${active ? "active" : edge.loop ? "return" : "normal"})`} />;
          })}
          <text className="flow-edge-label is-return" x="520" y="247">Checks failed · revise</text>
          <text className="flow-edge-label" x="421" y="314">Request changes</text>
          <text className="flow-edge-label" x="782" y="278">Checks passed</text>
          {moving && view.activeEdge === "r_d" && <text className="flow-edge-label is-return" x="527" y="307">Review feedback</text>}
          {moving && view.activeEdge === "h_a" && <text className="flow-edge-label is-return" x="169" y="258">Revisit requirements</text>}
        </svg>
        {positions.map((position, index) => {
          const step = byId.get(position.id);
          if (!step) return null;
          const repeated = ["develop", "evaluate", "agent_review"].includes(step.id) && view.run.iteration > 1;
          return <button type="button" key={step.id} className={`flow-node is-${step.status}${selected === step.id ? " is-selected" : ""}`} style={{ left: position.x, top: position.y }} data-testid={`node-${step.id}`} data-node={step.id} aria-pressed={selected === step.id} aria-label={`${step.title}, ${step.statusLabel}. ${step.id === "human_review" ? "Open full review." : "Inspect this step."}`} onClick={() => { onSelect(step.id); if (step.id === "human_review") onOpenReview(); }}>
            <span className="flow-node-head"><span className="flow-node-icon"><FlowIcon name={step.id} size={18} /></span><span className="flow-node-title">{step.title}</span><span className="flow-node-number">{String(index + 1).padStart(2, "0")}</span></span>
            <span className="flow-node-description" title={step.summary}>{step.id === "human_review" ? step.status === "waiting" ? "Open the full review brief" : step.status === "completed" ? "Decision recorded" : "Review context available" : step.summary}<span className="flow-review-mark">{step.id === "human_review" && <FlowIcon name="external" size={14} />}</span></span>
            <span className="flow-node-foot"><span className={`flow-status-pill is-${step.status}`}><span className={`flow-status-symbol is-${step.status}`} aria-hidden="true">{symbols[step.status]}</span>{step.statusLabel}</span>{step.duration && <span className="flow-node-duration">{step.duration}</span>}</span>
            {repeated && <span className="flow-node-iteration"><FlowIcon name="loop" size={10} />Attempt {view.run.iteration}</span>}
          </button>;
        })}
        <div className="flow-route-note"><FlowIcon name="loop" size={13} /><span>Return paths keep feedback with the next development attempt.</span></div>
      </div>
      <div className="flow-canvas-toolbar" role="group" aria-label="Canvas controls"><button type="button" aria-label="Zoom out" disabled={position.scale <= .35} onClick={() => zoom(1 / 1.2)}><FlowIcon name="minus" size={16} /></button><span className="flow-zoom-label">{Math.round(position.scale * 100)}%</span><button type="button" aria-label="Zoom in" disabled={position.scale >= 1.7} onClick={() => zoom(1.2)}><FlowIcon name="plus" size={16} /></button><span className="flow-tool-divider" /><button type="button" className="flow-fit-button" onClick={fit}><FlowIcon name="fit" size={15} />Fit view</button></div>
      <span className="flow-canvas-hint"><FlowIcon name="mouse" size={13} />Drag to pan · Ctrl + scroll to zoom</span>
    </div>
  </section>;
}
