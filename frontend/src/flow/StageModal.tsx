import { useEffect, useId, useRef } from "react";
import type { KeyboardEvent, ReactNode } from "react";
import { FlowIcon } from "./icons";
import "./review.css";

/** Children stay mounted when closed: closing is not a mutation-controller reset. */
export function StageModal({ open, title, stage, description, tabs, tab, onTab, busy, onClose, onRefresh, refreshing, children, footer }: {
  open: boolean;
  title: string;
  stage: string;
  description: string;
  tabs: ReadonlyArray<readonly [string, string]>;
  tab: string;
  onTab: (tab: string) => void;
  busy: boolean;
  onClose: () => void;
  onRefresh: () => void;
  refreshing: boolean;
  children: ReactNode;
  footer?: ReactNode;
}) {
  const uid = useId();
  const dialogRef = useRef<HTMLDialogElement>(null);
  const bodyRef = useRef<HTMLElement>(null);
  useEffect(() => {
    const dialog = dialogRef.current;
    if (!open || !dialog) return;
    const opener = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    const overflow = document.body.style.overflow;
    document.body.style.overflow = "hidden";
    if (!dialog.open) dialog.showModal();
    dialog.querySelector<HTMLButtonElement>("[data-testid=close-stage-dialog]")?.focus({ preventScroll: true });
    return () => {
      if (dialog.open) dialog.close();
      document.body.style.overflow = overflow;
      if (opener?.isConnected && opener.getClientRects().length) opener.focus({ preventScroll: true });
    };
  }, [open]);
  useEffect(() => { if (bodyRef.current) bodyRef.current.scrollTop = 0; }, [stage, tab]);
  function keyTabs(event: KeyboardEvent<HTMLButtonElement>, index: number) {
    const next = event.key === "ArrowRight" ? (index + 1) % tabs.length : event.key === "ArrowLeft" ? (index + tabs.length - 1) % tabs.length : event.key === "Home" ? 0 : event.key === "End" ? tabs.length - 1 : -1;
    if (next < 0) return;
    event.preventDefault(); onTab(tabs[next][0]);
    document.getElementById(`${uid}-tab-${tabs[next][0]}`)?.focus();
  }
  function containFocus(event: KeyboardEvent<HTMLDialogElement>) {
    if (event.key !== "Tab") return;
    const items = Array.from(event.currentTarget.querySelectorAll<HTMLElement>(
      'button:not(:disabled),a[href],input:not(:disabled),select:not(:disabled),textarea:not(:disabled),summary,[tabindex="0"]',
    )).filter(item => item.tabIndex >= 0 && item.getClientRects().length > 0 && !item.closest('[hidden]'));
    const first = items[0]; const last = items.at(-1);
    if (!first) { event.preventDefault(); return; }
    const current = document.activeElement;
    if (!items.includes(current as HTMLElement) || (!event.shiftKey && current === last) || (event.shiftKey && current === first)) {
      event.preventDefault(); (event.shiftKey ? last : first)?.focus();
    }
  }
  return <dialog ref={dialogRef} className="fr-modal fs-modal" data-testid="stage-modal" aria-labelledby={`${uid}-title`} aria-describedby={`${uid}-description`}
    onKeyDown={containFocus} onCancel={event => { event.preventDefault(); if (!busy) onClose(); }}>
    <header className="fr-header"><span className="fr-header-mark"><FlowIcon name={stage} size={23} /></span><div className="fr-heading"><p className="fr-eyebrow">{title}</p><h2 id={`${uid}-title`}>{title}</h2><p className="fr-header-meta" id={`${uid}-description`}>{description}</p></div><button type="button" className="fr-close" data-testid="close-stage-dialog" aria-label="Close stage dialog" disabled={busy} onClick={onClose}>×</button></header>
    {!!tabs.length && <nav className="fr-tabs" role="tablist" aria-label={`${title} information`}>{tabs.map(([key, label], index) => <button type="button" className="fr-tab" key={key} id={`${uid}-tab-${key}`} role="tab" aria-selected={tab === key} aria-controls={`${uid}-panel`} tabIndex={tab === key ? 0 : -1} onClick={() => onTab(key)} onKeyDown={event => keyTabs(event, index)}>{label}</button>)}</nav>}
    <section className="fr-body" ref={bodyRef} id={`${uid}-panel`} role={tabs.length ? "tabpanel" : undefined} aria-labelledby={tabs.length ? `${uid}-tab-${tab}` : undefined} tabIndex={0}>{children}</section>
    <footer className="fr-footer"><div className="fr-decision-info">{footer || <p>Recorded evidence only. Opening a stage does not advance the workflow.</p>}</div><div className="fr-decision-actions"><button type="button" className="fr-button" disabled={busy || refreshing} onClick={onRefresh}>Refresh run</button><button type="button" className="fr-button" disabled={busy} onClick={onClose}>Return to run</button></div></footer>
  </dialog>;
}
