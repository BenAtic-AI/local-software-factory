import type { ReactNode } from "react";

const paths: Record<string, ReactNode> = {
  analyze: <><rect x="5" y="3.5" width="14" height="17" rx="2.5" /><path d="M8.5 8h7M8.5 12h7M8.5 16h4" /></>,
  develop: <path d="m8.5 6-6 6 6 6m7-12 6 6-6 6M14 3l-4 18" />,
  evaluate: <><path d="M9 3h6M10 3v6L5 18a2 2 0 0 0 1.8 3h10.4A2 2 0 0 0 19 18l-5-9V3M8 14h8" /><path d="m10 17 1.5 1.5L15 15" /></>,
  agent_review: <><path d="M12 3 4 6v5c0 5 4 8.5 8 10 4-1.5 8-5 8-10V6l-8-3Z" /><path d="m8.5 11.5 2.5 2.5 4.5-5" /></>,
  human_review: <><circle cx="10" cy="7" r="3.5" /><path d="M3.5 20v-2.5A6.5 6.5 0 0 1 10 11h1M15 17l2 2 4-5" /></>,
  commit: <><path d="M2 12h6m8 0h6" /><circle cx="12" cy="12" r="4" /></>,
  loop: <path d="M20 9a8 8 0 0 0-13-3L3 9m0-5v5h5M4 15a8 8 0 0 1 13 3l4-3m0 5v-5h-5" />,
  arrow: <path d="M4 12h15m-6-6 6 6-6 6" />,
  external: <path d="M6 18 18 6M7 6h11v11" />,
  chevron: <path d="m9 5 7 7-7 7" />,
  left: <path d="m14 5-7 7 7 7" />,
  right: <path d="m10 5 7 7-7 7" />,
  check: <path d="m5 12 4 4L19 6" />,
  failed: <><circle cx="12" cy="12" r="9" /><path d="m9 9 6 6m0-6-6 6" /></>,
  clock: <><circle cx="12" cy="12" r="9" /><path d="M12 7v5l3 2" /></>,
  waiting: <><circle cx="12" cy="12" r="9" /><path d="M9 8v8m6-8v8" /></>,
  pending: <circle cx="12" cy="12" r="6" />,
  stopped: <><circle cx="12" cy="12" r="9" /><path d="M8 8h8v8H8z" /></>,
  file: <><path d="M14 3H6a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V9Z" /><path d="M14 3v6h6M8 13h8M8 17h5" /></>,
  person: <><circle cx="12" cy="7" r="3.5" /><path d="M5 21v-3a7 7 0 0 1 14 0v3" /></>,
  fit: <><path d="M9 3H3v6m12-6h6v6M3 15v6h6m12-6v6h-6" /><rect x="8" y="8" width="8" height="8" rx="1" /></>,
  plus: <path d="M12 5v14M5 12h14" />,
  minus: <path d="M5 12h14" />,
  mouse: <><rect x="6" y="2" width="12" height="20" rx="6" /><path d="M12 5v5" /></>,
  history: <><path d="M3 5v5h5" /><path d="M3.8 10a9 9 0 1 1-.3 5M12 7v5l4 2" /></>,
};

export function FlowIcon({ name, className = "", size = 18 }: { name: string; className?: string; size?: number }) {
  return <svg className={`flow-icon ${className}`} width={size} height={size} viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">{paths[name] || paths.clock}</svg>;
}
