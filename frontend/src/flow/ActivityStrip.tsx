import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import type { KeyboardEvent } from "react";
import { FlowIcon } from "./icons";
import type { ActivityEvent, RunView } from "./types";

const statusIcons: Record<string, string> = { completed: "check", failed: "failed", running: "clock", waiting: "waiting", pending: "pending", stopped: "stopped" };
const statusNames: Record<string, string> = { completed: "Done", failed: "Failed", running: "Running", waiting: "Your turn", pending: "Recorded", stopped: "Stopped" };
const timeLabel = (value: string) => { const date = new Date(value); return Number.isNaN(date.valueOf()) ? value : date.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" }); };

export function ActivityStrip({ view, selectedEventId, onSelectEvent }: { view: RunView; selectedEventId?: string; onSelectEvent: (event: ActivityEvent) => void }) {
  const row = useRef<HTMLOListElement>(null);
  const followTail = useRef(true);
  const [bounds, setBounds] = useState({ overflow: false, start: true, end: true });
  const updateBounds = useCallback(() => {
    const element = row.current;
    if (!element) return;
    const end = element.scrollLeft + element.clientWidth >= element.scrollWidth - 3;
    followTail.current = end;
    setBounds({ overflow: element.scrollWidth > element.clientWidth + 3, start: element.scrollLeft <= 3, end });
  }, []);
  const tail = view.activity.at(-1)?.id;
  useLayoutEffect(() => {
    const element = row.current;
    if (element && followTail.current) element.scrollLeft = element.scrollWidth;
    updateBounds();
  }, [tail, view.activity.length, updateBounds]);
  useEffect(() => {
    const element = row.current;
    if (!element) return;
    const observer = new ResizeObserver(updateBounds);
    observer.observe(element);
    return () => observer.disconnect();
  }, [updateBounds]);
  const behavior = () => matchMedia("(prefers-reduced-motion:reduce)").matches ? "auto" as const : "smooth" as const;
  function scroll(direction: number) { const element = row.current; if (element) element.scrollBy({ left: direction * Math.max(190, element.clientWidth * .7), behavior: behavior() }); }
  function keyboard(event: KeyboardEvent<HTMLButtonElement>, index: number) {
    if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
    event.preventDefault();
    const target = event.key === "Home" ? 0 : event.key === "End" ? view.activity.length - 1 : Math.max(0, Math.min(view.activity.length - 1, index + (event.key === "ArrowRight" ? 1 : -1)));
    const buttons = row.current?.querySelectorAll<HTMLButtonElement>("button[data-activity-event]");
    buttons?.[target]?.focus({ preventScroll: true });
    buttons?.[target]?.scrollIntoView({ block: "nearest", inline: "nearest", behavior: behavior() });
  }
  return <section className="fa-strip" aria-label="Run activity" data-testid="activity-strip"><div className="fa-heading"><h2 className="fa-title">Run activity</h2><p className="fa-subtitle">{view.run.elapsed && `${view.run.elapsed} · `}{view.activity.length} recorded events{view.activityTruncated ? " · latest available" : ""}</p><div className="fa-scroll-buttons" hidden={!bounds.overflow}><button type="button" className="fa-scroll-button" disabled={bounds.start} aria-label="Show earlier activity" onClick={() => scroll(-1)}><FlowIcon name="left" className="fa-icon" /></button><button type="button" className="fa-scroll-button" disabled={bounds.end} aria-label="Show later activity" onClick={() => scroll(1)}><FlowIcon name="right" className="fa-icon" /></button></div></div>
    <ol className="fa-events" ref={row} onScroll={updateBounds} aria-label="Recorded run events">{view.activity.length ? view.activity.map((event, index) => {
      const loop = event.stepId === "develop" && event.kind === "stage_started" && event.attempt > 1;
      return <li key={event.id}><button type="button" className="fa-event" data-activity-event={event.id} data-status={loop ? "loop" : event.status} data-testid={`activity-event-${event.id}`} aria-pressed={event.id === selectedEventId} aria-label={`${event.attempt > 0 ? `Attempt ${event.attempt}. ` : ""}${event.title}. ${event.detail || event.summary}. Inspect step history.`} onClick={() => onSelectEvent(event)} onKeyDown={(key) => keyboard(key, index)}><span className="fa-event-top"><span className="fa-event-kind"><FlowIcon name={loop ? "loop" : statusIcons[event.status] || "clock"} className="fa-icon" />{event.legacy ? "Earlier record" : loop ? "Loop" : statusNames[event.status] || "Recorded"}{event.attempt > 0 && ` · Attempt ${event.attempt}`}</span>{event.time && <time dateTime={event.time} title={event.time}>{timeLabel(event.time)}</time>}</span><span className="fa-event-title">{event.title}</span><span className="fa-event-detail">{event.detail || event.summary || "Inspect the recorded event"}</span></button></li>;
    }) : <li className="fa-empty">Activity will appear when the workflow starts.</li>}</ol>
  </section>;
}
